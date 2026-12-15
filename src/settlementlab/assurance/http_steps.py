"""Reusable HTTP scenario operations; no financial application imports."""

import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .http_contracts import validate_features
from .transport import APIError, JsonClient


def lookup(value: Any, path: str) -> Any:
    for part in path.split("."):
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def equal_json(actual: Any, expected: Any) -> bool:
    """JSON assertions distinguish booleans from numbers, including nested values."""
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            equal_json(v, expected[k]) for k, v in actual.items()
        )
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(
            equal_json(a, e) for a, e in zip(actual, expected)
        )
    return bool(actual == expected)


def resolve(value: Any, context: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$ref"}:
            return lookup(context, value["$ref"])
        return {key: resolve(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, context) for item in value]
    if isinstance(value, str):
        return re.sub(
            r"\$\{([A-Za-z0-9_.]+)\}", lambda match: str(lookup(context, match.group(1))), value
        )
    return value


@dataclass
class ExternalEnvironment:
    client: JsonClient


@contextmanager
def external_environment(base_url: str, timeout: float) -> Iterator[ExternalEnvironment]:
    yield ExternalEnvironment(JsonClient(base_url, timeout))


class StepFailure(AssertionError):
    def __init__(self, message: str, **evidence: Any) -> None:
        super().__init__(message)
        self.evidence = evidence


def check_view(view: dict[str, Any], step: dict[str, Any], context: dict[str, Any]) -> None:
    for path, expected in step.get("assert", {}).items():
        try:
            actual = lookup(view, path)
        except (KeyError, IndexError, TypeError, ValueError):
            raise StepFailure(
                "Assertion path is absent",
                kind="assertion",
                path=path,
                actual=None,
                expected=resolve(expected, context),
            )
        expected = resolve(expected, context)
        if not equal_json(actual, expected):
            raise StepFailure(
                "Assertion differs from contract",
                kind="assertion",
                path=path,
                expected=expected,
                actual=actual,
            )
    for rule in step.get("check", []):
        path, op, expected = rule["path"], rule["op"], resolve(rule["value"], context)
        present = True
        try:
            actual = lookup(view, path)
        except (KeyError, IndexError, TypeError, ValueError):
            present, actual = False, None
        if op == "exists":
            passed = present == expected
        elif not present:
            passed = False
        elif op == "eq":
            passed = equal_json(actual, expected)
        elif op == "ne":
            passed = not equal_json(actual, expected)
        elif op == "contains":
            passed = (
                (isinstance(actual, str) and isinstance(expected, str) and expected in actual)
                or (isinstance(actual, list) and any(equal_json(item, expected) for item in actual))
                or (isinstance(actual, dict) and isinstance(expected, str) and expected in actual)
            )
        elif op in ("gte", "lte"):
            numeric = type(actual) in (int, float) and type(expected) in (int, float)
            passed = numeric and (actual >= expected if op == "gte" else actual <= expected)
        elif op == "length":
            passed = isinstance(actual, (str, list, dict)) and len(actual) == expected
        else:
            types = {
                "object": dict,
                "array": list,
                "string": str,
                "integer": int,
                "boolean": bool,
                "null": type(None),
            }
            passed = (
                type(actual) in (int, float)
                if expected == "number"
                else type(actual) is types.get(expected)
            )
        if not passed:
            raise StepFailure(
                "Declarative check failed",
                kind="check",
                path=path,
                operator=op,
                expected=expected,
                actual=actual,
                present=present,
            )


def execute_http(
    client: JsonClient,
    step: dict[str, Any],
    context: dict[str, Any],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    client.last_exchange = None
    validate_features(step)
    path = resolve(step["path"], context)
    payload = resolve(step.get("data"), context)
    key = resolve(step.get("key"), context)
    method, expected = step.get("method", "GET"), step.get("status", 200)
    if type(expected) is not int or not 100 <= expected <= 599:
        raise ValueError("Invalid expected HTTP status")
    if "save" in step and (
        not re.fullmatch("[A-Za-z][A-Za-z0-9_]*", step["save"]) or step["save"] == "run_id"
    ):
        raise ValueError("Invalid response alias")
    poll = step.get("poll")
    attempts = poll["max_attempts"] if poll else 1
    start = clock()
    deadline = start + poll["deadline"] if poll else None
    original_timeout = client.timeout
    last_failure: dict[str, Any] = {}
    history: list[dict[str, Any]] = []
    for attempt in range(1, attempts + 1):
        if deadline is not None:
            remaining = deadline - clock()
            if remaining <= 0:
                break
            client.timeout = min(original_timeout, remaining)
        try:
            try:
                body = client.request(path, payload, key, method)
            except APIError as error:
                body = error.body
        finally:
            client.timeout = original_timeout
        if client.last_exchange is None:
            raise RuntimeError("Transport returned without request metadata")
        if poll:
            history.append(
                dict(
                    attempt=attempt,
                    status=client.last_exchange["status"],
                    duration=client.last_exchange.get("duration"),
                )
            )
            client.last_exchange["poll_history"] = list(history)
            client.last_exchange["poll_attempts"] = attempt
            client.last_exchange["poll_elapsed"] = clock() - start
        status = client.last_exchange["status"]
        view = dict(status=status, body=body)
        try:
            if status != expected:
                raise StepFailure(
                    "HTTP status differs from contract",
                    kind="http_status",
                    expected=expected,
                    actual=status,
                )
            check_view(view, step, context)
            if deadline is not None and clock() > deadline:
                raise StepFailure("Polling deadline exceeded", kind="deadline")
            if "save" in step:
                context[step["save"]] = body
            return view
        except StepFailure as error:
            if not poll or (status != expected and status not in poll.get("pending_statuses", [])):
                raise
            last_failure = error.evidence
        if attempt < attempts and deadline is not None:
            remaining = deadline - clock()
            if remaining > 0:
                sleep(min(poll["interval"], remaining))
    raise StepFailure(
        "Polling readiness contract was not met",
        kind="poll_exhausted",
        attempts=client.last_exchange.get("poll_attempts", 0) if client.last_exchange else 0,
        last_failure=last_failure,
    )
