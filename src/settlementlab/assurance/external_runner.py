"""Standalone declarative HTTP runner with no reference-application dependency."""

import argparse
import os
import platform
import time
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

from .catalogs import load_external
from .http_steps import StepFailure, execute_http
from .reporting import write_reports
from .transport import JsonClient, TransportError


def run_case(
    spec: dict[str, Any],
    base_url: str,
    timeout: float = 10,
    auth_headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    client = JsonClient(base_url, timeout, auth_headers)
    context = {"run_id": uuid4().hex.upper()}
    result = dict(
        id=spec["id"],
        name=spec["title"],
        suite="scenarios",
        target=spec["target"],
        status="passed",
        steps=[],
    )
    started = time.perf_counter()
    for index, step in enumerate(spec["steps"], 1):
        item: dict[str, Any] = dict(index=index, action="http", status="passed")
        tick = time.perf_counter()
        try:
            execute_http(client, step, context)
            item["assertions"] = len(step.get("assert", {})) + len(step.get("check", []))
        except Exception as error:
            item.update(status="failed", detail=client.redact(str(error)))
            if isinstance(error, StepFailure):
                item["failure"] = {
                    k: v if k == "kind" else client.redact(v) for k, v in error.evidence.items()
                }
            elif isinstance(error, TransportError):
                item["failure"] = dict(kind=error.kind)
            result["status"] = "failed"
        finally:
            if client.last_exchange:
                item["request"] = dict(client.last_exchange)
                item["request"]["path"] = client.redact(item["request"]["path"])
            item["duration"] = time.perf_counter() - tick
            result["steps"].append(item)
        if item["status"] == "failed":
            break
    result["duration"] = time.perf_counter() - started
    return result


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario-dir", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--report-dir", default="artifacts/http-assurance")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument(
        "--auth-bearer-env", help="Name of an environment variable containing a bearer token"
    )
    auth.add_argument(
        "--auth-value-env",
        help="Name of an environment variable containing an API-key header value",
    )
    parser.add_argument("--auth-header", help="API-key header name, used with --auth-value-env")
    args = parser.parse_args(argv)
    if bool(args.auth_header) != bool(args.auth_value_env):
        parser.error("--auth-header and --auth-value-env are required together")
    auth_headers: dict[str, str] = {}
    if args.auth_bearer_env or args.auth_value_env:
        value = os.environ.get(args.auth_bearer_env or args.auth_value_env)
        if not value:
            parser.error("Authentication environment variable is missing or empty")
        auth_headers["Authorization" if args.auth_bearer_env else args.auth_header] = (
            "Bearer " + value if args.auth_bearer_env else value
        )
    # Validate credentials/target before loading or executing any scenario.
    JsonClient(args.base_url, args.timeout, auth_headers)
    from .targets import TargetProfile

    profile = TargetProfile(target=args.target, base_url=args.base_url, timeout=args.timeout)
    specs = load_external(args.scenario_dir, profile.target)
    if not specs:
        parser.error("Scenario pack is empty")
    cases = [run_case(spec, profile.base_url, profile.timeout, auth_headers) for spec in specs]
    report = dict(
        version=1,
        target=profile.target,
        generated_at=datetime.now(timezone.utc).isoformat(),
        python=platform.python_version(),
        status="passed" if all(c["status"] == "passed" for c in cases) else "failed",
        duration=sum(c["duration"] for c in cases),
        cases=cases,
    )
    write_reports(report, args.report_dir)
    print(report["status"].upper() + ": " + str(len(cases)) + " HTTP scenarios")
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
