"""At-least-once delivery of financial positions, including approved compensation."""

import re
import time

from ..core.durable import LeaseLost, bounded_integer, bounded_seconds, fingerprint, identifier
from ..core.identity import require
from ..core.validation import DomainError


class PositionObserver:
    def __init__(self, service, now=time.time):
        self.service = service
        self.store = service.store
        self.now = now

    def deliver_one(self, worker, lease=30, fault=lambda phase: None):
        identifier(worker, 80)
        bounded_seconds(lease, 0.1, 300)
        with self.store.transaction() as repo:
            event = repo.position_claim(worker, self.now(), lease)
        if not event:
            return None
        try:
            with self.store.transaction() as repo:
                current = repo.position_owned(event["event_id"], event["lease_token"], self.now())
                applied = repo.position_consume(current, self.now())
                fault("before-projection-commit")
            fault("after-projection-commit")
            with self.store.transaction() as repo:
                repo.position_ack(event, self.now())
            return dict(event_id=event["event_id"], status="DELIVERED", applied=applied)
        except LeaseLost:
            return dict(event_id=event["event_id"], status="FENCED")
        except Exception as error:
            with self.store.transaction() as repo:
                status = repo.position_fail(event, self.now(), error)
            return dict(event_id=event["event_id"], status=status)

    def review(self, event_id, principal):
        require(principal, "checker")
        identifier(event_id)
        with self.store.read_transaction() as repo:
            return repo.position_review(event_id)

    def redrive(self, event_id, expected_attempts, payload_sha256, key, reason, principal):
        require(principal, "checker")
        identifier(event_id)
        identifier(key)
        bounded_integer(expected_attempts, 0, 64, "Expected attempts")
        if (
            not isinstance(reason, str)
            or not 8 <= len(reason.strip()) <= 500
            or any(ord(c) < 32 for c in reason)
        ):
            raise DomainError("A review reason of 8–500 characters is required")
        if not isinstance(payload_sha256, str) or not re.fullmatch("[0-9a-f]{64}", payload_sha256):
            raise DomainError("Review requires the exact payload SHA-256")
        digest = fingerprint(
            dict(
                event_id=event_id,
                attempts=expected_attempts,
                payload_sha256=payload_sha256,
                reason=reason,
                actor=principal.id,
            )
        )
        with self.store.transaction() as repo:
            return repo.position_redrive(
                event_id,
                expected_attempts,
                payload_sha256,
                key,
                digest,
                principal.id,
                reason,
                self.now(),
            )

    def snapshot(self, trade_id):
        identifier(trade_id)
        with self.store.read_transaction() as repo:
            return repo.position_view(trade_id)
