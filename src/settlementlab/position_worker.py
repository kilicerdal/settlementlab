"""Deliver financial-position events separately from historical settlement receipts."""

import argparse
import json
import sqlite3
import time

from .bootstrap import create_application
from .configuration import Settings
from .core.validation import DomainError
from .infrastructure.demo_sessions import PERSONAS


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--worker-id", default="position-observer")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--inspect", metavar="EVENT_ID", help="Inspect a blocked event and its review history"
    )
    mode.add_argument(
        "--redrive",
        metavar="EVENT_ID",
        help="Request a reviewed redrive; does not deliver or post funds",
    )
    parser.add_argument(
        "--actor",
        choices=tuple(PERSONAS),
        help="Freely switchable demo identity; not production authentication",
    )
    parser.add_argument("--expected-attempts", type=int)
    parser.add_argument("--payload-sha256")
    parser.add_argument("--request-key")
    parser.add_argument("--reason")
    args = parser.parse_args(argv)
    if (args.inspect or args.redrive) and (args.once or not args.actor):
        parser.error("Recovery mode requires --actor and cannot be combined with --once")
    app = create_application(Settings(database=args.db, model=""))
    if args.inspect or args.redrive:
        try:
            principal = PERSONAS[args.actor]
            result = (
                app.positions.review(args.inspect, principal)
                if args.inspect
                else app.positions.redrive(
                    args.redrive,
                    args.expected_attempts,
                    args.payload_sha256,
                    args.request_key,
                    args.reason,
                    principal,
                )
            )
            print(json.dumps(result, indent=2))
            return 0
        except DomainError as error:
            parser.exit(2, "Position recovery failed: " + str(error) + "\n")
    try:
        while True:
            try:
                result = app.positions.deliver_one(args.worker_id)
            except sqlite3.OperationalError as error:
                if "locked" not in str(error).lower() and "busy" not in str(error).lower():
                    raise
                print(json.dumps(dict(status="STORAGE_BUSY", retryable=True)), flush=True)
                if args.once:
                    return 75
                time.sleep(0.25)
                continue
            if result or args.once:
                print(json.dumps(result), flush=True)
            if args.once:
                return 0
            if not result or result.get("status") == "PENDING":
                time.sleep(0.25)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
