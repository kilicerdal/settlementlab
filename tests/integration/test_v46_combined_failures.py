"""Real overlapping abandoned claims, compensation and out-of-order recovery."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from settlementlab.application.positions import PositionObserver
from settlementlab.assurance.durable_data import CHECKER, MAKER, approved_trade, entry
from settlementlab.bootstrap import create_application
from settlementlab.configuration import Settings


class CombinedFailures(unittest.TestCase):
    def test_abandoned_settlement_and_observer_claims_survive_compensation(self):
        for phase in ("before-projection-commit", "after-projection-commit"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temp:
                root = Path(__file__).resolve().parents[2]
                database = Path(temp) / "combined.db"
                app = create_application(
                    Settings(database=str(database), model="", business_date="2026-11-09")
                )
                trade = approved_trade(app.service)
                app.operations.enqueue_batch([dict(entry(trade), quantity=40)], "first", CHECKER)
                self.assertEqual(app.operations.process_one("first")["status"], "SUCCEEDED")
                trade = app.service.snapshot()["trades"][0]
                batch = trade["execution_slices"][0]["batch_id"]
                app.operations.enqueue_batch([dict(entry(trade), quantity=30)], "second", CHECKER)
                env = dict(os.environ, PYTHONPATH=str(root / "src"))
                observer = """import os,sys
from settlementlab.bootstrap import create_application
from settlementlab.configuration import Settings
app=create_application(Settings(database=sys.argv[1],model='',business_date='2026-11-09'))
def interrupt(phase):
    if phase==sys.argv[2]: os._exit(73)
app.positions.deliver_one('interrupted-position',lease=30,fault=interrupt)
raise SystemExit('Checkpoint was not reached')
"""
                commands = [
                    [
                        sys.executable,
                        "-m",
                        "settlementlab.worker",
                        "--db",
                        str(database),
                        "--business-date",
                        "2026-11-09",
                        "--mode",
                        "process",
                        "--once",
                        "--fault",
                        "after-claim",
                        "--lease",
                        "30",
                    ],
                    [sys.executable, "-c", observer, str(database), phase],
                ]
                children = []
                try:
                    for command in commands:
                        children.append(
                            subprocess.Popen(
                                command,
                                cwd=root,
                                env=env,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                            )
                        )
                    for child in children:
                        stdout, stderr = child.communicate(timeout=20)
                        self.assertEqual(child.returncode, 73, stdout + stderr)
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.kill()
                        child.wait(timeout=5)
                with app.service.store.read_transaction() as repo:
                    old_job = dict(
                        repo.db.execute("SELECT * FROM ops_jobs WHERE status='RUNNING'").fetchone()
                    )
                    old_event = dict(
                        repo.db.execute(
                            "SELECT * FROM position_outbox WHERE status='LEASED'"
                        ).fetchone()
                    )
                    self.assertEqual(
                        repo.db.execute("SELECT COUNT(*) FROM position_inbox").fetchone()[0],
                        int(phase == "after-projection-commit"),
                    )
                before = app.service.snapshot()["trades"][0]
                self.assertEqual(before["settled_quantity"], 40)
                request = app.service.command(
                    trade["id"],
                    "request-reversal",
                    dict(
                        version=before["version"],
                        original_batch=batch,
                        request_key="correction",
                        reason="Synthetic interruption compensation review",
                    ),
                    principal=MAKER,
                )
                pending = app.service.snapshot()["trades"][0]
                app.service.command(
                    trade["id"],
                    "approve-reversal",
                    dict(
                        version=pending["version"],
                        reversal_id=request["id"],
                        reason="Independent synthetic checker review",
                    ),
                    principal=CHECKER,
                )
                self.assertEqual(app.operations.apply_claim(old_job)["status"], "FENCED")
                financial = app.service.snapshot()
                # The old execution is still leased; the newer compensation is observed first.
                newer = app.positions.deliver_one("compensation-first")
                self.assertEqual(newer["status"], "DELIVERED")
                self.assertNotEqual(newer["event_id"], old_event["event_id"])
                self.assertEqual(app.positions.snapshot(trade["id"])["observed"]["net_quantity"], 0)
                # Advance observer time only; no wall-clock sleep or database lease edits.
                recovery = PositionObserver(app.service, now=lambda: time.time() + 31)
                older = recovery.deliver_one("execution-late")
                self.assertEqual(older["event_id"], old_event["event_id"])
                self.assertFalse(older["applied"])
                self.assertEqual(app.positions.snapshot(trade["id"])["status"], "CURRENT")
                self.assertEqual(app.operations.deliver_one("history")["status"], "DELIVERED")
                self.assertEqual(app.service.snapshot(), financial)
                with closing(sqlite3.connect(database)) as db:
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM settlement_slices").fetchone()[0], 1
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM ops_receipts").fetchone()[0], 1
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM position_inbox").fetchone()[0], 2
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) FROM ops_jobs WHERE status='RUNNING'"
                        ).fetchone()[0],
                        0,
                    )
                    sums = db.execute(
                        "SELECT l.participant_id,l.asset,SUM(l.delta) FROM journal_lines l JOIN journal_batches b ON b.id=l.batch_id WHERE b.kind IN ('DVP_PARTIAL','DVP_REVERSAL') GROUP BY l.participant_id,l.asset"
                    ).fetchall()
                    self.assertTrue(sums)
                    self.assertTrue(all(total == 0 for _, _, total in sums))
                history = app.operations.snapshot()["observer"]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["state"], "PARTIALLY_SETTLED")
                self.assertEqual(financial["trades"][0]["settled_quantity"], 40)
                self.assertEqual(financial["trades"][0]["net_settled_quantity"], 0)


if __name__ == "__main__":
    unittest.main()
