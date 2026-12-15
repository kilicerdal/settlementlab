"""Exercise a genuine V4.1 database upgrade and refusal to downgrade in place."""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from settlementlab.bootstrap import create_application
from settlementlab.configuration import Settings
from settlementlab.infrastructure.backup import backup as online_backup
from settlementlab.infrastructure.schema import SCHEMA_VERSION

ROOT = Path(__file__).resolve().parents[1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="artifacts/v42/compatibility")
    parser.add_argument(
        "--source-release", choices=("v4.1.0", "v4.2.0", "v4.3.0", "v4.4.2"), default="v4.1.0"
    )
    args = parser.parse_args(argv)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="settlementlab-upgrade-") as directory:
        root = Path(directory)
        archive = root / "v41.zip"
        subprocess.run(
            ["git", "archive", "--format=zip", "-o", str(archive), args.source_release, "src"],
            cwd=ROOT,
            check=True,
        )
        with zipfile.ZipFile(archive) as zipped:
            zipped.extractall(root / "old")
        env = dict(os.environ, PYTHONPATH=str(root / "old/src"))
        database = root / "upgrade.db"
        setup = """import sys
from settlementlab.bootstrap import create_application
from settlementlab.configuration import Settings
from settlementlab.infrastructure.schema import SCHEMA_VERSION
from settlementlab.assurance.durable_data import approved_trade, CHECKER, entry
app=create_application(Settings(database=sys.argv[1],model='',business_date='2026-11-09'))
trade=approved_trade(app.service)
app.operations.enqueue_batch([entry(trade)],'legacy-batch',CHECKER)
app.operations.claim('old-worker',0.1)
settled=approved_trade(app.service,'already-posted')
app.service.command(settled['id'],'settle',dict(version=settled['version']),principal=CHECKER)
if SCHEMA_VERSION>=6:
    from settlementlab.application.reconciliation import Reconciliation
    Reconciliation(app.service).import_statement([],'before-upgrade',CHECKER)
if SCHEMA_VERSION>=8:
    def fail(phase):
        if phase == 'before-projection-commit':
            raise RuntimeError('Synthetic pre-upgrade observer failure')
    for _ in range(8):
        result=app.positions.deliver_one('old-position-worker',fault=fail)
    assert result['status']=='BLOCKED'

"""
        subprocess.run([sys.executable, "-c", setup, str(database)], cwd=root, env=env, check=True)
        from contextlib import closing

        with closing(sqlite3.connect(database)) as db:
            before = dict(
                version=db.execute("PRAGMA user_version").fetchone()[0],
                balances=db.execute(
                    "SELECT * FROM balances ORDER BY participant_id,asset"
                ).fetchall(),
                journal=db.execute("SELECT * FROM journal_lines ORDER BY batch_id,line").fetchall(),
                position_events=db.execute(
                    "SELECT event_id,payload,status,attempts FROM position_outbox ORDER BY seq"
                ).fetchall()
                if args.source_release == "v4.4.2"
                else [],
            )
        backup = root / "pre-upgrade.db"
        online_backup(database, backup)
        app = create_application(
            Settings(database=str(database), model="", business_date="2026-11-09")
        )
        with app.service.store.transaction() as repo:
            after_balances = [
                tuple(r)
                for r in repo.db.execute("SELECT * FROM balances ORDER BY participant_id,asset")
            ]
            after_journal = [
                tuple(r)
                for r in repo.db.execute("SELECT * FROM journal_lines ORDER BY batch_id,line")
            ]
            version = repo.db.execute("PRAGMA user_version").fetchone()[0]
        assert (
            before["version"]
            == ({"v4.1.0": 5, "v4.2.0": 6, "v4.3.0": 7, "v4.4.2": 8}[args.source_release])
            and version == SCHEMA_VERSION
        )
        assert before["balances"] == after_balances and before["journal"] == after_journal
        recovery_preserved = None
        if args.source_release == "v4.4.2":
            from settlementlab.assurance.durable_data import CHECKER

            with app.service.store.read_transaction() as repo:
                after_events = [
                    tuple(row)
                    for row in repo.db.execute(
                        "SELECT event_id,payload,status,attempts FROM position_outbox ORDER BY seq"
                    )
                ]
            assert before["position_events"] == after_events
            event_id = after_events[0][0]
            review = app.positions.review(event_id, CHECKER)
            assert review["eligible"] and review["event"]["attempts"] == 8
            app.positions.redrive(
                event_id,
                8,
                review["payload_sha256"],
                "upgrade-reviewed-redrive",
                "Reviewed pre-upgrade observer failure",
                CHECKER,
            )
            assert app.positions.deliver_one("upgraded-observer")["event_id"] == event_id
            assert app.positions.review(event_id, CHECKER)["event"]["status"] == "DELIVERED"
            recovery_preserved = True
        # Expired legacy lease is reclaimed and settled once under the upgraded application.
        import time

        time.sleep(0.15)
        assert app.operations.process_one("new-worker")["status"] == "SUCCEEDED"
        assert app.operations.process_one("second-worker") is None
        open_code = "from settlementlab.bootstrap import create_application; from settlementlab.configuration import Settings; import sys; create_application(Settings(database=sys.argv[1],model=''))"
        downgrade = subprocess.run(
            [sys.executable, "-c", open_code, str(database)],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert downgrade.returncode != 0 and "newer" in downgrade.stderr.lower(), downgrade.stderr
        restored = subprocess.run(
            [sys.executable, "-c", open_code, str(backup)],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert restored.returncode == 0, restored.stderr
        report = dict(
            status="passed",
            source_release=args.source_release,
            schema_before=before["version"],
            schema_after=version,
            financial_rows_unchanged=True,
            blocked_event_preserved_and_recovered=recovery_preserved,
            legacy_claim_recovered_once=True,
            downgrade_refused=True,
            pre_upgrade_backup_opens_in_old_release=True,
            scope="Populated "
            + args.source_release
            + " database and claimed job; restore backup for rollback, never overwrite newer data",
        )
        (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
        shutil.copyfile(backup, output / ("synthetic-" + args.source_release + "-backup.db"))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
