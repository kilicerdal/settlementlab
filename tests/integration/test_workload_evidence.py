"""Failed synthetic campaigns retain inspectable state without becoming successes."""

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.v42_workload import main, workload_database


class WorkloadFailureEvidence(unittest.TestCase):
    def test_failed_oracle_retains_database_and_never_replaces_earlier_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            findings = dict(status="failed", findings=[dict(control="synthetic-oracle-fault")])
            with patch("scripts.v42_workload.audit_slices", return_value=findings):
                for _ in range(2):
                    with self.assertRaisesRegex(AssertionError, "synthetic-oracle-fault"):
                        main(["--trades", "1", "--workers", "1", "--output", str(output)])
            failures = list(output.glob("failure-*/failure.json"))
            self.assertEqual(len(failures), 2)
            self.assertFalse((output / "results.json").exists())
            for path in failures:
                report = json.loads(path.read_text())
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["error"]["type"], "AssertionError")
                self.assertEqual(report["queue_totals"], {"SUCCEEDED": 1})
                database = path.parent / "workload.db"
                self.assertEqual(
                    hashlib.sha256(database.read_bytes()).hexdigest(), report["backup"]["sha256"]
                )
                with sqlite3.connect(database) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
                    self.assertEqual(
                        db.execute("SELECT SUM(quantity) FROM settlement_slices").fetchone()[0], 40
                    )
                self.assertFalse(Path(str(database) + "-wal").exists())

    def test_backup_failure_is_recorded_without_masking_original_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            original = AssertionError("original workload failure")
            with patch("scripts.v42_workload.backup", side_effect=OSError("synthetic disk error")):
                with self.assertRaises(AssertionError) as raised:
                    with workload_database(output) as source:
                        source.write_bytes(b"synthetic")
                        raise original
            self.assertIs(raised.exception, original)
            self.assertFalse(source.exists())
            report = json.loads(next(output.glob("failure-*/failure.json")).read_text())
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["capture_error"]["type"], "OSError")
            self.assertNotIn("backup", report)

    def test_successful_campaign_retains_result_contract_without_failure_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self.assertEqual(main(["--trades", "1", "--output", str(output)]), 0)
            report = json.loads((output / "results.json").read_text())
            self.assertEqual(report["status"], "passed")
            self.assertEqual(report["rows"]["settlement_slices"], 1)
            self.assertEqual(list(output.glob("failure-*")), [])


if __name__ == "__main__":
    unittest.main()
