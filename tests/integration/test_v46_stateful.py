"""Independent model economics, deterministic replay and bounded failure reduction."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from scripts.v46_stateful import (
    Mismatch,
    Model,
    balances,
    check_model,
    main,
    minimize,
    run_case,
    trace,
)
from settlementlab.bootstrap import create_application
from settlementlab.configuration import Settings


class StatefulCampaign(unittest.TestCase):
    def test_generated_sequences_and_replay_compare_every_transition(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for seed in (4600, 4601, 4603, 4607):
                actions = trace(seed, 32)
                self.assertEqual(actions, trace(seed, 32))
                first = run_case(actions, root / (str(seed) + ".db"))
                replayed = run_case(
                    json.loads(json.dumps(actions)), root / (str(seed) + "-replay.db")
                )
                self.assertEqual(first, replayed)
                self.assertGreaterEqual(first["outcomes"]["execute:accepted"], 2)

    def test_independent_oracle_rejects_balanced_cash_assigned_to_wrong_party(self):
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "economic.db"
            actions = [dict(action="execute", quantity=q, cents=125) for q in (3, 4)]
            run_case(actions, database)
            app = create_application(
                Settings(database=str(database), model="", business_date="2026-11-09")
            )
            trade = app.service.snapshot()["trades"][0]
            model = Model(slices=[3, 4], state="PARTIALLY_SETTLED")
            buyer, seller = trade["buyer_id"], trade["seller_id"]
            initial = balances(database)
            for party, asset, delta in [
                (buyer, "CASH:USD", -875),
                (seller, "CASH:USD", 875),
                (buyer, "SEC:NOVA", 7),
                (seller, "SEC:NOVA", -7),
            ]:
                initial[(party, asset)] -= delta
            check_model(app, trade["id"], model, initial, (buyer, seller))
            with closing(sqlite3.connect(database)) as db:
                db.execute(
                    "UPDATE journal_lines SET participant_id=? WHERE participant_id=? AND asset='CASH:USD' AND batch_id IN (SELECT id FROM journal_batches WHERE kind='DVP_PARTIAL')",
                    (seller, buyer),
                )
                db.commit()
                self.assertEqual(
                    db.execute(
                        "SELECT SUM(delta) FROM journal_lines WHERE asset='CASH:USD'"
                    ).fetchone()[0],
                    0,
                )
            with self.assertRaises(Mismatch) as raised:
                check_model(app, trade["id"], model, initial, (buyer, seller))
            self.assertEqual(raised.exception.control, "journal_economics")

    def test_reduction_preserves_failure_signature_with_bounded_replays(self):
        actions = [
            dict(action=a, quantity=1, cents=125)
            for a in ("observe", "execute", "stale", "cancel", "observe")
        ]
        calls = []

        def reproduces(candidate):
            calls.append(candidate)
            return any(a["action"] == "execute" for a in candidate) and any(
                a["action"] == "cancel" for a in candidate
            )

        reduced, attempts = minimize(actions, reproduces, budget=16)
        self.assertEqual([a["action"] for a in reduced], ["execute", "cancel"])
        self.assertEqual(attempts, len(calls))
        self.assertLessEqual(attempts, 16)
        self.assertEqual(minimize(actions, reproduces, budget=0), (actions, 0))

    def test_failed_campaign_retains_original_trace_and_replayable_reduction(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "failure"
            with patch(
                "scripts.v46_stateful.check_model",
                side_effect=Mismatch("injected", "synthetic model fault"),
            ):
                self.assertEqual(main(["--seeds", "1", "--steps", "5", "--output", str(output)]), 1)
            report = json.loads((output / "results.json").read_text())
            self.assertEqual(report["cases"][0]["control"], "injected")
            self.assertEqual(
                len(json.loads((output / "4600/trace.json").read_text())["actions"]), 5
            )
            self.assertEqual(
                len(json.loads((output / "4600/minimized.json").read_text())["actions"]), 1
            )
            self.assertTrue((output / "4600/workload.db").is_file())
            with self.assertRaises(FileExistsError):
                main(["--output", str(output)])

    def test_invalid_replay_is_rejected_before_creating_campaign_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            replay = root / "invalid.json"
            replay.write_text(
                json.dumps(dict(actions=[dict(action="execute", quantity=True, cents=125)]))
            )
            with self.assertRaises(ValueError):
                main(["--replay", str(replay), "--output", str(root / "new")])
            self.assertFalse((root / "new").exists())

    def test_reduction_refuses_other_field_mismatches_and_unrelated_errors(self):
        for unrelated_error in (False, True):
            with (
                self.subTest(unrelated_error=unrelated_error),
                tempfile.TemporaryDirectory() as temp,
            ):
                output = Path(temp) / "signature"

                def fail(actions, database):
                    if len(actions) == 1:
                        if unrelated_error:
                            raise RuntimeError("Unrelated execution error")
                        raise Mismatch("model_fields", dict(field="price_cents"))
                    raise Mismatch("model_fields", dict(field="quantity"))

                with patch("scripts.v46_stateful.run_case", side_effect=fail):
                    self.assertEqual(
                        main(["--seeds", "1", "--steps", "5", "--output", str(output)]), 1
                    )
                reduced = json.loads((output / "4600/minimized.json").read_text())["actions"]
                self.assertEqual(len(reduced), 2)
                report = json.loads((output / "results.json").read_text())
                self.assertEqual(report["cases"][0]["signature"], ["model_fields", "quantity"])


if __name__ == "__main__":
    unittest.main()
