"""Bounded financial state-machine campaigns with retained replay and reduction."""

import argparse
import hashlib
import json
import platform
import random
import sqlite3
import subprocess
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from settlementlab.assurance.durable_data import CHECKER, MAKER, approved_trade
from settlementlab.bootstrap import create_application
from settlementlab.configuration import Settings
from settlementlab.core.validation import DomainError

ACTIONS = (
    "amend",
    "approve",
    "execute",
    "cancel",
    "compensate",
    "observe",
    "replay",
    "stale",
    "wrong-role",
)


class Mismatch(AssertionError):
    def __init__(self, control, detail):
        self.control = control
        self.signature = (control, detail.get("field") if isinstance(detail, dict) else None)
        super().__init__(control + ": " + str(detail))


@dataclass
class Model:
    """Expected economics from requested inputs; no application policy imports."""

    quantity: int = 20
    cents: int = 125
    authorized: bool = True
    state: str = "AFFIRMED"
    slices: list = field(default_factory=list)
    reversed: list = field(default_factory=list)

    @property
    def gross(self):
        return sum(self.slices)

    @property
    def reversed_quantity(self):
        return sum(self.slices[i] for i in self.reversed)

    def transition(self, action):
        name = action["action"]
        closed = self.state in ("CANCELLED", "SETTLED", "REVERSED", "CORRECTION_REVIEW")
        if name == "amend" and not closed and not self.gross:
            self.quantity, self.cents = action["quantity"], action["cents"]
            self.authorized, self.state = False, "RECEIVED"
        elif name == "approve" and not closed and not self.authorized:
            self.authorized, self.state = True, "AFFIRMED"
        elif (
            name == "execute"
            and not closed
            and self.authorized
            and 0 < action["quantity"] <= self.quantity - self.gross
        ):
            self.slices.append(action["quantity"])
            self.state = "SETTLED" if self.gross == self.quantity else "PARTIALLY_SETTLED"
        elif name == "cancel" and not closed:
            self.state = "CANCELLED"
        elif name == "compensate" and len(self.reversed) < len(self.slices):
            self.reversed.append(next(i for i in range(len(self.slices)) if i not in self.reversed))
            self.state = "REVERSED" if self.reversed_quantity == self.gross else "CORRECTION_REVIEW"
        elif name == "observe" or (name == "replay" and self.slices):
            pass
        else:
            return False
        return True


def trace(seed, steps):
    rng = random.Random(seed)
    # Each seed exercises fresh approval and partial execution before randomized interleavings.
    prefix = ["amend", "approve", "execute", "execute", "observe"]
    actions = [
        dict(
            action=prefix[i] if i < len(prefix) else rng.choice(ACTIONS),
            quantity=rng.randint(1, 9),
            cents=rng.randint(50, 500),
        )
        for i in range(steps)
    ]
    # Ensure the two prefix slices are valid while keeping their quantities randomized.
    actions[0]["quantity"] += 20
    return actions


def validate(actions):
    if not isinstance(actions, list) or not 1 <= len(actions) <= 64:
        raise ValueError("A replay requires 1–64 actions")
    for step in actions:
        if (
            not isinstance(step, dict)
            or set(step) != {"action", "quantity", "cents"}
            or step["action"] not in ACTIONS
        ):
            raise ValueError("Invalid replay action")
        if (
            type(step["quantity"]) is not int
            or not 1 <= step["quantity"] <= 40
            or type(step["cents"]) is not int
            or not 1 <= step["cents"] <= 1000
        ):
            raise ValueError("Invalid bounded replay terms")


def current(service, trade_id):
    return next(t for t in service.snapshot()["trades"] if t["id"] == trade_id)


def balances(database):
    with closing(sqlite3.connect(database)) as db:
        return {
            (p, a): value
            for p, a, value in db.execute("SELECT participant_id,asset,balance FROM balances")
        }


def check_model(app, trade_id, model, initial, parties):
    actual = current(app.service, trade_id)
    fields = dict(
        quantity=model.quantity,
        price_cents=model.cents,
        settled_quantity=model.gross,
        settled_amount_cents=model.gross * model.cents,
        reversed_quantity=model.reversed_quantity,
        reversed_amount_cents=model.reversed_quantity * model.cents,
        net_settled_quantity=model.gross - model.reversed_quantity,
        net_settled_amount_cents=(model.gross - model.reversed_quantity) * model.cents,
        state=model.state,
    )
    for key, expected in fields.items():
        if actual[key] != expected:
            raise Mismatch("model_fields", dict(field=key, expected=expected, actual=actual[key]))
    net = model.gross - model.reversed_quantity
    buyer, seller = parties
    moves = {
        (buyer, "CASH:USD"): -net * model.cents,
        (seller, "CASH:USD"): net * model.cents,
        (buyer, "SEC:NOVA"): net,
        (seller, "SEC:NOVA"): -net,
    }
    with closing(sqlite3.connect(app.settings.database)) as db:
        observed = dict(
            ((p, a), amount)
            for p, a, amount in db.execute(
                "SELECT l.participant_id,l.asset,SUM(l.delta) FROM journal_lines l JOIN journal_batches b ON b.id=l.batch_id WHERE b.kind IN ('DVP_PARTIAL','DVP_REVERSAL') GROUP BY l.participant_id,l.asset"
            )
        )
        counts = db.execute("SELECT COUNT(*) FROM settlement_slices").fetchone()[0]
    if counts != len(model.slices) or any(
        observed.get(k, 0) != moves.get(k, 0) for k in observed.keys() | moves.keys()
    ):
        raise Mismatch("journal_economics", dict(slices=counts, expected_slices=len(model.slices)))
    actual_balances = balances(app.settings.database)
    if any(
        actual_balances.get(k, 0) != initial.get(k, 0) + moves.get(k, 0)
        for k in actual_balances.keys() | initial.keys() | moves.keys()
    ):
        raise Mismatch(
            "balance_economics", "Participant balances differ from independent net movements"
        )
    if model.gross:
        position = app.positions.snapshot(trade_id)
        if (
            position["authoritative"]["net_quantity"] != net
            or position["authoritative"]["net_amount_cents"] != net * model.cents
        ):
            raise Mismatch("position_truth", position["authoritative"])


def run_case(actions, database):
    validate(actions)
    app = create_application(Settings(database=str(database), model="", business_date="2026-11-09"))
    service = app.service
    trade = approved_trade(service, quantity=20, price="1.25")
    parties = trade["buyer_id"], trade["seller_id"]
    for party, asset in ((parties[0], "CASH:USD"), (parties[1], "SEC:NOVA")):
        service.fund_participant(
            dict(participant_id=party, asset=asset, amount=10**8), "campaign-" + asset, CHECKER
        )
    initial, model, batches, replay = balances(database), Model(), [], None
    outcomes = Counter()
    for index, action in enumerate(actions):
        name, key = action["action"], "step-" + str(index)
        expected = model.transition(action)
        trade = current(service, trade["id"])
        data = dict(version=trade["version"], request_key=key)
        accepted = True
        try:
            if name == "amend":
                terms = dict(
                    symbol="NOVA",
                    side="BUY",
                    currency="USD",
                    quantity=action["quantity"],
                    price=f"{action['cents'] // 100}.{action['cents'] % 100:02d}",
                    trade_date="2026-11-06",
                    settlement_date="2026-11-09",
                )
                service.command(
                    trade["id"],
                    "amend",
                    dict(data, terms=terms, reason="Synthetic campaign amendment"),
                    principal=MAKER,
                )
            elif name == "approve":
                if trade["state"] != "RECEIVED":
                    raise DomainError("No pending campaign amendment")
                terms = dict(
                    symbol="NOVA",
                    side="BUY",
                    currency="USD",
                    quantity=model.quantity,
                    price=f"{model.cents // 100}.{model.cents % 100:02d}",
                    trade_date="2026-11-06",
                    settlement_date="2026-11-09",
                )
                matched = service.command(
                    trade["id"],
                    "manager",
                    dict(
                        terms,
                        version=trade["version"],
                        submission_key=key,
                        allocations=[dict(account="SYN-FUND", quantity=model.quantity)],
                    ),
                    principal=MAKER,
                )
                pending = service.command(
                    trade["id"],
                    "request-affirmation",
                    dict(version=matched["version"], instruction="SYN-CUSTODY", request_key=key),
                    principal=MAKER,
                )
                service.command(
                    trade["id"],
                    "approve",
                    dict(version=pending["version"], approval_id=pending["pending_approval"]["id"]),
                    principal=CHECKER,
                )
            elif name in ("execute", "wrong-role", "stale"):
                payload = dict(data, quantity=action["quantity"])
                if name == "stale":
                    payload["version"] = 0
                result = service.command(
                    trade["id"],
                    "settle-partial",
                    payload,
                    principal=MAKER if name == "wrong-role" else CHECKER,
                )
                batches.append(result["execution_slices"][-1]["batch_id"])
                replay = payload
            elif name == "replay":
                service.command(
                    trade["id"],
                    "settle-partial",
                    replay or dict(data, quantity=0),
                    principal=CHECKER,
                )
            elif name == "cancel":
                service.command(
                    trade["id"],
                    "cancel",
                    dict(data, reason="Synthetic cancellation review"),
                    principal=CHECKER,
                )
            elif name == "compensate":
                chosen = model.reversed[-1] if expected else None
                request = service.command(
                    trade["id"],
                    "request-reversal",
                    dict(
                        data,
                        original_batch=batches[chosen] if chosen is not None else "missing",
                        reason="Synthetic compensation review",
                    ),
                    principal=MAKER,
                )
                pending = current(service, trade["id"])
                service.command(
                    trade["id"],
                    "approve-reversal",
                    dict(
                        version=pending["version"],
                        reversal_id=request["id"],
                        reason="Independent synthetic checker review",
                    ),
                    principal=CHECKER,
                )
            else:
                while app.positions.deliver_one("campaign-observer"):
                    pass
        except DomainError:
            accepted = False
        if accepted != expected:
            raise Mismatch(
                "action_acceptance",
                dict(index=index, action=name, expected=expected, accepted=accepted),
            )
        outcomes[name + ":" + ("accepted" if accepted else "rejected")] += 1
        if (not accepted or name in ("observe", "replay")) and current(service, trade["id"])[
            "version"
        ] != trade["version"]:
            raise Mismatch("rejected_or_read_only_mutation", dict(index=index, action=name))
        try:
            check_model(app, trade["id"], model, initial, parties)
        except Mismatch as error:
            error.index = index
            raise
        if name == "observe" and model.gross:
            position = app.positions.snapshot(trade["id"])
            if (
                position["status"] != "CURRENT"
                or position["observed"]["net_quantity"] != model.gross - model.reversed_quantity
                or position["observed"]["net_amount_cents"]
                != (model.gross - model.reversed_quantity) * model.cents
            ):
                raise Mismatch("projection", position)
    return dict(status="passed", steps=len(actions), outcomes=dict(outcomes))


def minimize(actions, reproduces, budget=32):
    """Bounded deletion reduction; does not promise a globally minimal trace."""
    candidate, attempts, index = list(actions), 0, 0
    while len(candidate) > 1 and index < len(candidate) and attempts < budget:
        trial = candidate[:index] + candidate[index + 1 :]
        attempts += 1
        if reproduces(trial):
            candidate, index = trial, 0
        else:
            index += 1
    return candidate, attempts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=4600)
    parser.add_argument("--seeds", type=int, default=8)
    parser.add_argument("--steps", type=int, default=32)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--output", type=Path, default=Path("artifacts/v46/stateful"))
    args = parser.parse_args(argv)
    if not 1 <= args.seeds <= 16 or not 5 <= args.steps <= 64:
        parser.error("Use 1–16 seeds and 5–64 steps")
    cases = (
        [(args.seed, json.loads(args.replay.read_text())["actions"])]
        if args.replay
        else [(s, trace(s, args.steps)) for s in range(args.seed, args.seed + args.seeds)]
    )
    for _, actions in cases:
        validate(actions)
    args.output.mkdir(parents=True, exist_ok=False)
    results = []
    for seed, actions in cases:
        case = args.output / str(seed)
        case.mkdir()
        (case / "trace.json").write_text(
            json.dumps(dict(seed=seed, actions=actions), indent=2) + "\n"
        )
        try:
            result = dict(seed=seed, **run_case(actions, case / "workload.db"))
        except Mismatch as error:
            control = error.control
            signature = error.signature

            def reproduces(trial):
                with tempfile.TemporaryDirectory() as temp:
                    try:
                        run_case(trial, Path(temp) / "replay.db")
                    except Mismatch as found:
                        return found.signature == signature
                    except Exception:
                        return False
                return False

            reduced, attempts = minimize(actions, reproduces)
            (case / "minimized.json").write_text(
                json.dumps(dict(seed=seed, actions=reduced), indent=2) + "\n"
            )
            result = dict(
                seed=seed,
                status="failed",
                control=control,
                signature=signature,
                failing_index=getattr(error, "index", None),
                detail=str(error),
                reduction_attempts=attempts,
            )
        except Exception as error:
            result = dict(
                seed=seed, status="error", detail=type(error).__name__ + ": " + str(error)
            )
        results.append(result)
    report = dict(
        status="passed" if all(r["status"] == "passed" for r in results) else "failed",
        cases=results,
        python=platform.python_version(),
        sqlite=sqlite3.sqlite_version,
        model_version=1,
        campaign_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        scope="Bounded synthetic single-trade USD model; seeded coverage, not exhaustive proof. Failed original databases and traces are retained; reduction is capped at 32 replays.",
    )
    try:
        root = Path(__file__).resolve().parents[1]
        report["source_commit"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=5
        ).strip()
        report["source_dirty"] = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=root, text=True, timeout=5
            ).strip()
        )
    except (OSError, subprocess.SubprocessError):
        report["source_commit"] = None
        report["source_dirty"] = None
    (args.output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
