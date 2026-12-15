"""Preflight validation for bounded, non-executable HTTP contracts."""

import math
from typing import Any

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
OPERATORS = ("eq", "ne", "contains", "gte", "lte", "length", "type", "exists")
JSON_TYPES = ("object", "array", "string", "number", "integer", "boolean", "null")


def validate_features(step: dict[str, Any]) -> None:
    if step.get("method", "GET") not in METHODS:
        raise ValueError("Unsupported HTTP method")
    checks = step.get("check", [])
    if not isinstance(checks, list) or len(checks) > 50:
        raise ValueError("check requires at most 50 declarative assertions")
    for rule in checks:
        if not isinstance(rule, dict) or set(rule) != {"path", "op", "value"}:
            raise ValueError("Each check requires only path, op and value")
        if not isinstance(rule["path"], str) or not rule["path"] or rule["op"] not in OPERATORS:
            raise ValueError("Invalid check path or operator")
        value, op = rule["value"], rule["op"]
        if op == "exists" and type(value) is not bool:
            raise ValueError("exists requires a boolean")
        if op == "type" and value not in JSON_TYPES:
            raise ValueError("type requires a JSON type name")
        if op == "length" and (type(value) is not int or not 0 <= value <= 1000000):
            raise ValueError("length requires a bounded nonnegative integer")
        if (
            op in ("gte", "lte")
            and not (isinstance(value, dict) and set(value) == {"$ref"})
            and (
                type(value) not in (int, float)
                or (type(value) is float and not math.isfinite(value))
            )
        ):
            raise ValueError("Numeric comparisons require finite numbers or references")
    if "poll" not in step:
        return
    poll = step["poll"]
    if step.get("method", "GET") != "GET" or step.get("data") is not None:
        raise ValueError("Polling is restricted to GET requests without a body")
    if not isinstance(poll, dict) or set(poll) - {
        "max_attempts",
        "interval",
        "deadline",
        "pending_statuses",
    }:
        raise ValueError("Unknown polling configuration")
    if type(poll.get("max_attempts")) is not int or not 1 <= poll["max_attempts"] <= 20:
        raise ValueError("Polling requires 1–20 attempts")
    for key, lower, upper in (("interval", 0.01, 5), ("deadline", 0.05, 60)):
        value = poll.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not lower <= value <= upper
            or (type(value) is float and not math.isfinite(value))
        ):
            raise ValueError("Invalid polling " + key)
    pending = poll.get("pending_statuses", [])
    if (
        not isinstance(pending, list)
        or len(pending) > 10
        or any(type(s) is not int or not 100 <= s <= 599 for s in pending)
    ):
        raise ValueError("Invalid pending HTTP statuses")
