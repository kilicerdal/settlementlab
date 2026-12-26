"""Execute guarded source mutants in isolated temporary copies against real tests."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST = "tests.integration.test_v42_workflows.WorkflowControls."
MUTANTS = [
    (
        "overfill",
        "application/lifecycle.py",
        'bounded_integer(quantity, 1, trade["remaining_quantity"], "Execution quantity")',
        'bounded_integer(quantity, 1, 10**9, "Execution quantity")',
        "test_overfill_stale_version_and_wrong_role_do_not_post",
    ),
    (
        "replay-conflict",
        "application/lifecycle.py",
        'previous["fingerprint"] != digest',
        "False",
        "test_partial_replay_remaining_and_final_receipt",
    ),
    (
        "cash-economics",
        "infrastructure/lifecycle_repository.py",
        'amount = quantity * trade["price_cents"]',
        'amount = quantity * trade["price_cents"] + 1',
        "test_partial_replay_remaining_and_final_receipt",
    ),
    (
        "revision-approval",
        "infrastructure/lifecycle_repository.py",
        "AND r.revision=? AND a.maker_id<>a.decided_by",
        "AND r.revision<=? AND a.maker_id<>a.decided_by",
        "test_amend_fences_claimed_worker_and_invalidates_old_approval",
    ),
    (
        "cutoff",
        "core/deadlines.py",
        "today == due",
        "today < due",
        "test_cutoff_uses_explicit_utc_timestamp",
    ),
    (
        "statement-evidence",
        "application/reconciliation.py",
        'if any(c["trade_id"] == case["trade_id"] for c in current):',
        "if False:",
        "test_statement_break_requires_distinct_corrected_evidence",
    ),
    (
        "reversal-identity",
        "application/corrections.py",
        'if request["maker_id"] == principal.id:',
        "if False:",
        "tests.integration.test_v43_investigation.InvestigationControls.test_same_person_cannot_approve_even_with_checker_role",
    ),
    (
        "compensation-sign",
        "infrastructure/investigation_repository.py",
        '[(party, asset, -delta) for party, asset, delta in original["lines"]]',
        '[(party, asset, delta) for party, asset, delta in original["lines"]]',
        "tests.integration.test_v43_investigation.InvestigationControls.test_compensation_preserves_gross_receipts_and_exact_inverse_lines",
    ),
    (
        "correction-fencing",
        "application/corrections.py",
        "repository.lifecycle_fence(",
        "(lambda *args: None)(",
        "tests.integration.test_v43_investigation.InvestigationControls.test_request_fences_claim_and_pauses_remaining_execution",
    ),
]

MUTANTS.extend(
    [
        (
            "redrive-stale-hash",
            "infrastructure/position_repository.py",
            'event["attempts"] != expected_attempts or review["payload_sha256"] != payload_sha256',
            'event["attempts"] != expected_attempts and review["payload_sha256"] != payload_sha256',
            "tests.integration.test_position_redrive.PositionRedriveControls.test_roles_stale_review_and_conflicting_key_fail_without_mutation",
        ),
        (
            "redrive-retry-budget",
            "infrastructure/position_repository.py",
            'limit = min(64, event["attempts"] + 8)',
            "limit = 64",
            "tests.integration.test_position_redrive.PositionRedriveControls.test_redrive_retains_failure_and_attempts_without_duplicate_financial_posting",
        ),
        (
            "redrive-eligibility",
            "infrastructure/position_repository.py",
            'if not review["eligible"]:',
            "if False:",
            "tests.integration.test_position_redrive.PositionRedriveControls.test_active_claim_is_not_redriven_and_old_capability_stays_fenced",
        ),
        (
            "redrive-replay-conflict",
            "infrastructure/position_repository.py",
            'if replay["fingerprint"] != digest:',
            "if False:",
            "tests.integration.test_position_redrive.PositionRedriveControls.test_roles_stale_review_and_conflicting_key_fail_without_mutation",
        ),
        (
            "poll-attempt-cap",
            "assurance/http_steps.py",
            'attempts = poll["max_attempts"] if poll else 1',
            'attempts = poll["max_attempts"] + 1 if poll else 1',
            "tests.api.test_http_engine_features.EngineFeatures.test_polling_failure_never_saves_partial_alias_or_retries_unexpected_status",
        ),
        (
            "poll-deadline-sleep",
            "assurance/http_steps.py",
            'sleep(min(poll["interval"], remaining))',
            'sleep(poll["interval"])',
            "tests.api.test_http_engine_features.EngineFeatures.test_poll_deadline_and_transport_failure_do_not_hide_extra_requests",
        ),
        (
            "write-poll-prohibition",
            "assurance/http_contracts.py",
            'if step.get("method", "GET") != "GET" or step.get("data") is not None:',
            "if False:",
            "tests.api.test_http_engine_features.EngineFeatures.test_invalid_pack_is_rejected_before_any_request_including_write_poll",
        ),
        (
            "credential-redaction",
            "assurance/transport.py",
            'value = value.replace(secret, "[REDACTED]")',
            "value = value.replace(secret, secret)",
            "tests.api.test_http_engine_features.EngineFeatures.test_auth_env_cli_redacts_reflected_secrets_in_all_reports",
        ),
        (
            "position-version-order",
            "infrastructure/position_repository.py",
            "WHERE excluded.source_version>position_projection.source_version",
            "WHERE excluded.source_version<position_projection.source_version",
            "tests.integration.test_v44_consistency.ConsistencyControls.test_out_of_order_and_duplicate_events_cannot_regress_position",
        ),
    ]
)


def execute(source, test):
    env = dict(os.environ, PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-m", "unittest", test],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="artifacts/v42/mutations")
    args = parser.parse_args(argv)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=False)
    results = []
    for name, relative, old, new, test in MUTANTS:
        test_id = test if test.startswith("tests.") else TEST + test
        baseline = execute(ROOT / "src", test_id)
        (output / (name + "-baseline.log")).write_text(baseline.stdout + baseline.stderr)
        if baseline.returncode:
            raise RuntimeError(
                "Baseline must pass before mutation: " + test + "\n" + baseline.stderr
            )
        with tempfile.TemporaryDirectory(prefix="settlementlab-mutant-") as directory:
            source = Path(directory) / "src"
            shutil.copytree(
                ROOT / "src", source, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info")
            )
            target = source / "settlementlab" / relative
            original = target.read_text()
            if original.count(old) != 1:
                raise RuntimeError("Mutation anchor drift: " + name)
            target.write_text(original.replace(old, new))
            result = execute(source, test_id)
            log = result.stdout + result.stderr
            # Import/setup errors are invalid; only an assertion failure detects a mutant.
            status = (
                "survived"
                if result.returncode == 0
                else "killed"
                if "FAIL:" in log and "ERROR:" not in log
                else "invalid"
            )
            (output / (name + ".log")).write_text(log)
            results.append(
                dict(
                    id=name,
                    status=status,
                    source=relative,
                    original_sha256=hashlib.sha256(original.encode()).hexdigest(),
                    mutated_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
                    returncode=result.returncode,
                    test=test_id,
                )
            )
    valid = [r for r in results if r["status"] != "invalid"]
    report = dict(
        status="passed" if all(r["status"] == "killed" for r in results) else "failed",
        mutants=results,
        killed=sum(r["status"] == "killed" for r in results),
        valid=len(valid),
        score=sum(r["status"] == "killed" for r in valid) / len(valid) if valid else None,
        scope="Targeted financial workflow, position recovery, polling and credential-redaction mutants; not exhaustive mutation coverage. Import/setup errors are invalid, never kills.",
    )
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
