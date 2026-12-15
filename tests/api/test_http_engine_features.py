"""Real HTTP regressions for reusable methods, authentication, assertions and polling."""

import json
import os
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from settlementlab.assurance.catalogs import validate_external
from settlementlab.assurance.external_runner import main, run_case
from settlementlab.assurance.fixtures import HTTPEnvironment
from settlementlab.assurance.http_steps import StepFailure, execute_http
from settlementlab.assurance.transport import JsonClient, TransportError

SECRET = "synthetic-api-secret-8675309&/=+"


class EngineFeatures(unittest.TestCase):
    def setUp(self):
        self.calls = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_request(self):
                method, path = self.command, self.path
                owner.calls.append((method, path))
                auth = self.headers.get("Authorization") or self.headers.get("X-API-Key")
                status = 200
                if auth not in (SECRET, "Bearer " + SECRET):
                    status, body = 401, dict(error="Unauthorized")
                elif path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/stolen")
                    self.end_headers()
                    return
                elif path == "/reflect":
                    body = {SECRET: SECRET, "token": SECRET, "encoded": quote(SECRET, safe="")}
                elif path == "/job":
                    count = sum(p == path for _, p in owner.calls)
                    status = 202 if count < 3 else 200
                    body = dict(state="ready" if count >= 3 else "pending", count=count)
                elif path == "/never":
                    body = dict(state="pending")
                elif method == "DELETE":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                else:
                    length = int(self.headers.get("Content-Length", "0"))
                    data = json.loads(self.rfile.read(length)) if length else None
                    body = dict(method=method, data=data, items=[1, 2], label="synthetic job")
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_request

        self.env = HTTPEnvironment(Handler).__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.client = JsonClient(
            self.env.base_url, auth_headers={"Authorization": "Bearer " + SECRET}
        )

    def test_methods_checks_and_empty_delete_response(self):
        for method in ("PUT", "PATCH", "DELETE"):
            step = dict(
                action="http",
                method=method,
                path="/resource",
                status=204 if method == "DELETE" else 200,
            )
            if method != "DELETE":
                step.update(
                    data=dict(value=42),
                    check=[
                        dict(path="body.method", op="eq", value=method),
                        dict(path="body.items", op="length", value=2),
                        dict(path="body.items", op="contains", value=2),
                        dict(path="body.data.value", op="gte", value=40),
                        dict(path="body.data.value", op="lte", value=45),
                        dict(path="body.label", op="contains", value="job"),
                        dict(path="body.items", op="type", value="array"),
                        dict(path="body.absent", op="exists", value=False),
                        dict(path="body.method", op="ne", value="POST"),
                    ],
                )
            view = execute_http(self.client, step, {})
            if method == "DELETE":
                self.assertIsNone(view["body"])
        self.assertEqual([m for m, _ in self.calls], ["PUT", "PATCH", "DELETE"])

    def test_polling_reaches_ready_with_one_alias_commit_and_trace(self):
        context = {}
        result = execute_http(
            self.client,
            dict(
                action="http",
                path="/job",
                status=200,
                save="ready",
                **{
                    "assert": {"body.state": "ready"},
                    "poll": dict(max_attempts=4, interval=0.01, deadline=1, pending_statuses=[202]),
                },
            ),
            context,
        )
        self.assertEqual(result["body"]["state"], "ready")
        self.assertEqual(context["ready"]["count"], 3)
        self.assertEqual(self.client.last_exchange["poll_attempts"], 3)
        self.assertEqual(
            [r["status"] for r in self.client.last_exchange["poll_history"]], [202, 202, 200]
        )
        self.assertEqual(self.client.timeout, 10)

    def test_polling_failure_never_saves_partial_alias_or_retries_unexpected_status(self):
        context = {}
        step = dict(
            action="http",
            path="/never",
            save="ready",
            poll=dict(max_attempts=2, interval=0.01, deadline=1),
            **{"assert": {"body.state": "ready"}},
        )
        with self.assertRaises(StepFailure) as error:
            execute_http(self.client, step, context)
        self.assertEqual(error.exception.evidence["kind"], "poll_exhausted")
        self.assertNotIn("ready", context)
        self.assertEqual(len(self.calls), 2)
        unauthorized = JsonClient(self.env.base_url)
        with self.assertRaises(StepFailure) as error:
            execute_http(unauthorized, step, {})
        self.assertEqual(error.exception.evidence["kind"], "http_status")
        self.assertEqual(len(self.calls), 3)

    def test_poll_deadline_and_transport_failure_do_not_hide_extra_requests(self):
        now = [0.0]

        def clock():
            return now[0]

        def sleep(seconds):
            now[0] += seconds

        step = dict(
            action="http",
            path="/never",
            poll=dict(max_attempts=20, interval=1, deadline=0.05),
            **{"assert": {"body.state": "ready"}},
        )
        with self.assertRaises(StepFailure):
            execute_http(self.client, step, {}, clock=clock, sleep=sleep)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(now[0], 0.05)
        with patch.object(
            self.client, "request", side_effect=TransportError("connection")
        ) as request:
            with self.assertRaises(TransportError):
                execute_http(self.client, step, {})
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self.client.timeout, 10)

    def test_invalid_pack_is_rejected_before_any_request_including_write_poll(self):
        variants = [
            dict(method="POST", poll=dict(max_attempts=2, interval=0.01, deadline=1)),
            dict(poll=dict(max_attempts=True, interval=0.01, deadline=1)),
            dict(poll=dict(max_attempts=100, interval=0.01, deadline=1)),
            dict(check=[dict(path="body.x", op="python", value="execute")]),
            dict(check=[dict(path="body.x", op="exists", value=1)]),
        ]
        for change in variants:
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_external(
                    dict(
                        id="invalid",
                        title="Bad contract",
                        steps=[dict(action="http", path="/job", **change)],
                    ),
                    "owned-api",
                    "test",
                )
        self.assertEqual(self.calls, [])

    def test_auth_env_cli_redacts_reflected_secrets_in_all_reports(self):
        for auth_args in (
            ["--auth-bearer-env", "SL_TEST_API_KEY"],
            ["--auth-value-env", "SL_TEST_API_KEY", "--auth-header", "X-API-Key"],
        ):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                pack = root / "pack"
                pack.mkdir()
                (pack / "case.json").write_text(
                    json.dumps(
                        dict(
                            id="auth",
                            title="Reflected error",
                            steps=[
                                dict(
                                    action="http",
                                    path="/reflect",
                                    **{"assert": {"body": {"unexpected": "value"}}},
                                )
                            ],
                        )
                    )
                )
                with patch.dict(os.environ, {"SL_TEST_API_KEY": SECRET}):
                    code = main(
                        [
                            "--scenario-dir",
                            str(pack),
                            "--target",
                            "owned-api",
                            "--base-url",
                            self.env.base_url,
                            "--report-dir",
                            str(root / "reports"),
                            *auth_args,
                        ]
                    )
                self.assertEqual(code, 1)
                for file in (root / "reports").iterdir():
                    text = file.read_text()
                    self.assertNotIn(SECRET, text)
                    self.assertNotIn(quote(SECRET, safe=""), text)
                result = json.loads((root / "reports/results.json").read_text())
                self.assertIn("[REDACTED]", json.dumps(result))
                self.assertEqual(result["cases"][0]["steps"][0]["request"]["status"], 200)

    def test_check_types_remain_strict_and_common_secret_fields_are_sanitized(self):
        step = dict(
            action="http", path="/resource", check=[dict(path="body.items.0", op="eq", value=True)]
        )
        with self.assertRaises(StepFailure):
            execute_http(self.client, step, {})
        hidden = self.client.redact(
            dict(
                password="server-generated-value",
                nested={"Access-Token": "different-server-secret"},
            )
        )
        self.assertEqual(hidden["password"], "[REDACTED]")
        self.assertEqual(hidden["nested"]["Access-Token"], "[REDACTED]")

    def test_invalid_later_step_prevents_any_pack_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            pack = Path(directory) / "pack"
            pack.mkdir()
            (pack / "a.json").write_text(
                json.dumps(
                    dict(
                        id="first",
                        title="Would write",
                        steps=[dict(action="http", method="PUT", path="/resource")],
                    )
                )
            )
            (pack / "b.json").write_text(
                json.dumps(
                    dict(
                        id="second",
                        title="Invalid poll",
                        steps=[
                            dict(
                                action="http",
                                method="DELETE",
                                path="/resource",
                                poll=dict(max_attempts=2, interval=0.01, deadline=1),
                            )
                        ],
                    )
                )
            )
            with self.assertRaises(ValueError):
                main(
                    [
                        "--scenario-dir",
                        str(pack),
                        "--target",
                        "owned-api",
                        "--base-url",
                        self.env.base_url,
                        "--report-dir",
                        str(Path(directory) / "reports"),
                    ]
                )
        self.assertEqual(self.calls, [])

    def test_missing_auth_configuration_fails_before_network(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ),
            patch("sys.stderr"),
        ):
            os.environ.pop("SL_MISSING_TOKEN_FOR_TEST", None)
            with self.assertRaises(SystemExit):
                main(
                    [
                        "--scenario-dir",
                        directory,
                        "--target",
                        "owned-api",
                        "--base-url",
                        self.env.base_url,
                        "--auth-bearer-env",
                        "SL_MISSING_TOKEN_FOR_TEST",
                    ]
                )
        self.assertEqual(self.calls, [])

    def test_credentials_and_redirect_boundaries(self):
        for name in ("Host", "Cookie", "Content-Length"):
            with self.assertRaises(ValueError):
                JsonClient(self.env.base_url, auth_headers={name: SECRET})
        with self.assertRaises(ValueError):
            JsonClient("http://example.com", auth_headers={"Authorization": SECRET})
        with self.assertRaises(ValueError):
            JsonClient(self.env.base_url, auth_headers={"Authorization": "token\r\nInjected: bad"})
        result = run_case(
            dict(
                id="redirect",
                title="Do not redirect",
                target="owned-api",
                steps=[dict(action="http", path="/redirect")],
            ),
            self.env.base_url,
            auth_headers={"Authorization": "Bearer " + SECRET},
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.calls, [("GET", "/redirect")])
