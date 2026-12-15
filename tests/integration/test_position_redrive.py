"""Reviewed recovery never edits event payloads or financial postings."""

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from settlementlab.application.investigation import Investigation
from settlementlab.assurance.client import APIError
from settlementlab.assurance.durable_data import CHECKER, MAKER, approved_trade
from settlementlab.assurance.fixtures import LocalEnvironment
from settlementlab.assurance.incident_export import export, verify
from settlementlab.core.durable import LeaseLost
from settlementlab.core.validation import DomainError


class PositionRedriveControls(unittest.TestCase):
    def setUp(self):
        self.env = LocalEnvironment().__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.app = self.env.app
        self.trade = approved_trade(self.app.service)
        self.trade = self.app.service.command(
            self.trade["id"],
            "settle-partial",
            dict(version=self.trade["version"], quantity=40, request_key="redrive-slice"),
            principal=CHECKER,
        )
        self.event_id = self.app.positions.snapshot(self.trade["id"])["event_history"][0][
            "event_id"
        ]

    def block(self, after_commit=False):
        def fail(phase):
            if phase == ("after-projection-commit" if after_commit else "before-projection-commit"):
                raise RuntimeError("Injected observer interruption")

        for _ in range(8):
            result = self.app.positions.deliver_one("failed-worker", fault=fail)
            if result and result["status"] == "BLOCKED":
                break
        self.assertEqual(result["status"], "BLOCKED")
        return self.app.positions.review(self.event_id, CHECKER)

    def redrive(self, review, key="reviewed-redrive", actor=CHECKER):
        return self.app.positions.redrive(
            self.event_id,
            review["event"]["attempts"],
            review["payload_sha256"],
            key,
            "Reviewed transient observer failure and retained source",
            actor,
        )

    def test_redrive_retains_failure_and_attempts_without_duplicate_financial_posting(self):
        before = self.app.service.snapshot()
        review = self.block()
        result = self.redrive(review)
        self.assertEqual(result["attempts"], 8)
        self.assertEqual(result["retry_limit"], 16)
        self.assertEqual(self.app.service.snapshot(), before)
        delivered = self.app.positions.deliver_one("recovery-worker")
        self.assertEqual(delivered["status"], "DELIVERED")
        self.assertTrue(delivered["applied"])
        after = self.app.positions.review(self.event_id, CHECKER)
        self.assertEqual(after["event"]["payload"], review["event"]["payload"])
        self.assertEqual(after["event"]["attempts"], 9)
        self.assertEqual(after["redrives"][0]["error_before"], "RuntimeError")
        self.assertEqual(after["redrives"][0]["actor"], CHECKER.id)
        self.assertEqual(self.app.service.snapshot(), before)
        self.assertEqual(self.app.positions.snapshot(self.trade["id"])["status"], "CURRENT")
        self.assertEqual(self.redrive(review), result)  # Stored response replay after delivery.
        self.assertEqual(len(self.app.positions.review(self.event_id, CHECKER)["redrives"]), 1)
        graph = Investigation(self.app.service).snapshot(self.trade["id"])
        self.assertEqual(len(graph["records"]["position_redrives"]), 1)
        self.assertTrue(any(n["id"].startswith("position-redrive:") for n in graph["timeline"]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovered.zip"
            path.write_bytes(export(self.app.service, self.trade["id"]))
            self.assertEqual(verify(path)["status"], "passed")

    def test_post_projection_block_redelivers_without_reapplying_effects(self):
        review = self.block(after_commit=True)
        self.redrive(review)
        result = self.app.positions.deliver_one("recovery-worker")
        self.assertEqual(result["status"], "DELIVERED")
        self.assertFalse(result["applied"])
        with self.app.service.store.read_transaction() as repo:
            self.assertEqual(
                repo.db.execute("SELECT COUNT(*) FROM position_inbox").fetchone()[0], 1
            )

    def test_roles_stale_review_and_conflicting_key_fail_without_mutation(self):
        review = self.block()
        for action in (
            lambda: self.app.positions.review(self.event_id, MAKER),
            lambda: self.redrive(review, actor=MAKER),
            lambda: self.app.positions.redrive(
                self.event_id,
                7,
                review["payload_sha256"],
                "stale",
                "Reviewed failure evidence",
                CHECKER,
            ),
            lambda: self.app.positions.redrive(
                self.event_id, 8, "0" * 64, "changed", "Reviewed failure evidence", CHECKER
            ),
        ):
            with self.assertRaises(DomainError):
                action()
        self.assertEqual(
            self.app.positions.review(self.event_id, CHECKER)["event"]["status"], "BLOCKED"
        )
        self.redrive(review)
        with self.assertRaises(DomainError):
            self.app.positions.redrive(
                self.event_id,
                8,
                review["payload_sha256"],
                "reviewed-redrive",
                "Different review reason",
                CHECKER,
            )
        with self.assertRaises(DomainError):
            self.redrive(review, key="second-stale-review")

    def test_poison_envelope_and_wrong_source_journal_cannot_be_redriven(self):
        self.block()
        with self.app.service.store.transaction() as repo:
            repo.db.execute(
                "UPDATE position_outbox SET payload='not-json' WHERE event_id=?", (self.event_id,)
            )
        review = self.app.positions.review(self.event_id, CHECKER)
        self.assertFalse(review["eligible"])
        with self.assertRaises(DomainError):
            self.redrive(review)
        self.assertEqual(review["event"]["payload"], "not-json")
        # A structurally valid envelope still needs its correctly typed financial source.
        with self.app.service.store.transaction() as repo:
            payload = repo.position_truth(self.trade["id"])
            repo.db.execute(
                "UPDATE position_outbox SET payload=?,event_type='CompensationPosted' WHERE event_id=?",
                (json.dumps(payload), self.event_id),
            )
        review = self.app.positions.review(self.event_id, CHECKER)
        self.assertFalse(review["eligible"])
        with self.assertRaises(DomainError):
            self.redrive(review)

    def test_active_claim_is_not_redriven_and_old_capability_stays_fenced(self):
        with self.app.service.store.transaction() as repo:
            old = repo.position_claim("old-worker", 100, 0.1)
        review = self.app.positions.review(self.event_id, CHECKER)
        self.assertFalse(review["eligible"])
        with self.assertRaises(DomainError):
            self.redrive(review)
        self.block()  # Real-time worker expires the synthetic old lease, then exhausts retries.
        self.redrive(self.app.positions.review(self.event_id, CHECKER))
        with self.app.service.store.transaction() as repo:
            with self.assertRaises(LeaseLost):
                repo.position_ack(old, 100.01)

    def test_concurrent_same_review_enqueues_only_one_redrive(self):
        review = self.block()

        def recover(index):
            try:
                return self.redrive(review, key="race-" + str(index))["status"]
            except DomainError:
                return "REJECTED"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(recover, (1, 2)))
        self.assertEqual(sorted(results), ["PENDING", "REJECTED"])
        self.assertEqual(len(self.app.positions.review(self.event_id, CHECKER)["redrives"]), 1)

    def test_recovering_older_execution_after_compensation_cannot_regress_net_position(self):
        review = self.block()
        with self.app.service.store.read_transaction() as repo:
            trade = self.app.service.get(repo, self.trade["id"])
        requested = self.app.service.command(
            trade["id"],
            "request-reversal",
            dict(
                version=trade["version"],
                original_batch=trade["execution_slices"][0]["batch_id"],
                request_key="correction",
                reason="Synthetic correction before observer recovery",
            ),
            principal=MAKER,
        )
        with self.app.service.store.read_transaction() as repo:
            trade = self.app.service.get(repo, self.trade["id"])
        self.app.service.command(
            trade["id"],
            "approve-reversal",
            dict(
                version=trade["version"],
                reversal_id=requested["id"],
                reason="Confirmed inverse financial postings",
            ),
            principal=CHECKER,
        )
        self.assertTrue(self.app.positions.deliver_one("newer-compensation-observer")["applied"])
        self.assertEqual(self.app.positions.snapshot(trade["id"])["observed"]["net_quantity"], 0)
        before = self.app.service.snapshot()
        self.redrive(review)
        recovered = self.app.positions.deliver_one("older-execution-observer")
        self.assertFalse(recovered["applied"])
        self.assertEqual(self.app.positions.snapshot(trade["id"])["status"], "CURRENT")
        self.assertEqual(self.app.positions.snapshot(trade["id"])["observed"]["net_quantity"], 0)
        self.assertEqual(self.app.service.snapshot(), before)

    def test_failed_review_transaction_rolls_back_audit_and_event_state_together(self):
        from unittest.mock import patch

        from settlementlab.infrastructure.position_repository import PositionRepository

        review = self.block()
        original = PositionRepository.position_redrive

        def fail(repo, *args):
            original(repo, *args)
            raise RuntimeError("Injected commit-boundary failure")

        with (
            patch.object(PositionRepository, "position_redrive", fail),
            self.assertRaises(RuntimeError),
        ):
            self.redrive(review)
        after = self.app.positions.review(self.event_id, CHECKER)
        self.assertEqual(after["event"], review["event"])
        self.assertEqual(after["redrives"], [])

    def test_http_requires_checker_and_exact_review_fields(self):
        review = self.block()
        path = "/api/positions/" + self.event_id
        self.env.client.use_persona("maker-alex")
        with self.assertRaises(APIError) as error:
            self.env.client.request(path)
        self.assertEqual(error.exception.status, 403)
        self.env.client.use_persona("checker-sam")
        inspected = self.env.client.request(path)
        self.assertNotIn("lease_token", inspected["event"])
        data = dict(
            attempts=8,
            payload_sha256=review["payload_sha256"],
            reason="Checked source and transient delivery failure",
        )
        with self.assertRaises(APIError):
            self.env.client.request(path + "/redrive", dict(data, actor="spoofed"), "http-recovery")
        result = self.env.client.request(path + "/redrive", data, "http-recovery")
        self.assertEqual(result["status"], "PENDING")
        self.assertEqual(self.env.client.request(path + "/redrive", data, "http-recovery"), result)

    def test_cli_inspection_and_review_share_application_policy(self):
        review = self.block()
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "settlementlab.position_worker",
                "--db",
                self.env.database,
                "--redrive",
                self.event_id,
                "--actor",
                "checker-sam",
                "--expected-attempts",
                "8",
                "--payload-sha256",
                review["payload_sha256"],
                "--request-key",
                "cli-review",
                "--reason",
                "Checked source and transient failure",
            ],
            env=dict(os.environ, PYTHONPATH=str(Path("src").resolve())),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "PENDING")

    def test_lifetime_budget_is_bounded(self):
        self.block()
        with self.app.service.store.transaction() as repo:
            repo.db.execute(
                "UPDATE position_outbox SET attempts=64,retry_limit=64 WHERE event_id=?",
                (self.event_id,),
            )
        review = self.app.positions.review(self.event_id, CHECKER)
        self.assertFalse(review["eligible"])
        with self.assertRaises(DomainError):
            self.redrive(review)
