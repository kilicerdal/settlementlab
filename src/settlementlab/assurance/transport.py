"""Target-independent JSON transport with bounded, metadata-only diagnostics."""

import json
import re
import socket
import time
from http.client import IncompleteRead
from http.cookiejar import CookieJar
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, quote_plus, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener


def reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON response")


class APIError(Exception):
    def __init__(self, status: int, body: Any) -> None:
        self.status, self.body = status, body
        super().__init__("HTTP " + str(status))


class TransportError(Exception):
    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__("Transport failure: " + kind)


def validate_base_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Base URL must be a string")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid base URL")
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Base URL must be HTTP(S), without credentials, query or fragment")
    if port is not None and not 0 < port < 65536:
        raise ValueError("Invalid base URL port")
    return value.rstrip("/")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class JsonClient:
    def __init__(
        self, base_url: str, timeout: float = 10, auth_headers: Optional[dict[str, str]] = None
    ) -> None:
        self.base_url = validate_base_url(base_url)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= 60
        ):
            raise ValueError("Timeout must be greater than zero and at most 60 seconds")
        self.auth_headers = dict(auth_headers or {})
        reserved = {
            "host",
            "content-type",
            "content-length",
            "transfer-encoding",
            "connection",
            "cookie",
            "idempotency-key",
            "proxy-authorization",
        }
        for name, value in self.auth_headers.items():
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", name)
                or name.lower() in reserved
            ):
                raise ValueError("Invalid or reserved authentication header name")
            if (
                not isinstance(value, str)
                or not value
                or len(value) > 4096
                or any(not 32 <= ord(c) <= 126 for c in value)
            ):
                raise ValueError("Invalid authentication header value")
        if (
            self.auth_headers
            and urlsplit(self.base_url).scheme != "https"
            and urlsplit(self.base_url).hostname not in ("localhost", "127.0.0.1", "::1")
        ):
            raise ValueError("Authenticated non-loopback targets require HTTPS")
        self._secrets = {
            variant
            for value in self.auth_headers.values()
            for secret in (value, value.removeprefix("Bearer "))
            for variant in (secret, quote(secret, safe=""), quote_plus(secret))
            if secret
        }
        self.timeout = timeout
        self.cookies = CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.cookies), NoRedirect())
        self.last_exchange: Optional[dict[str, Any]] = None

    def redact(self, value: Any) -> Any:
        """Sanitize response-derived diagnostics, including reflected JSON keys."""
        if isinstance(value, str):
            for secret in sorted(self._secrets, key=len, reverse=True):
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        if isinstance(value, dict):
            sensitive = {
                "authorization",
                "token",
                "access_token",
                "refresh_token",
                "password",
                "api_key",
                "apikey",
                "secret",
                "cookie",
                "set_cookie",
            }
            return {
                self.redact(key): "[REDACTED]"
                if isinstance(key, str) and key.lower().replace("-", "_") in sensitive
                else self.redact(item)
                for key, item in value.items()
            }
        return value

    def request(
        self, path: str, data: Any = None, key: Optional[str] = None, method: Optional[str] = None
    ) -> Any:
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise ValueError("Request path must be relative to the configured target")
        verb = method or ("GET" if data is None else "POST")
        if verb not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise ValueError("Unsupported HTTP method")
        headers = {"Content-Type": "application/json", **self.auth_headers}
        if key:
            headers["Idempotency-Key"] = key
        request = Request(
            self.base_url + path,
            data=None if data is None else json.dumps(data).encode(),
            headers=headers,
            method=verb,
        )
        start = time.perf_counter()
        self.last_exchange = dict(method=verb, path=urlsplit(path).path, status=None)
        try:
            try:
                response = self.opener.open(request, timeout=self.timeout)
            except HTTPError as error:
                response = error
            with response:
                self.last_exchange["status"] = response.code
                advertised = response.headers.get("Content-Length")
                length = int(advertised) if advertised and advertised.isdigit() else None
                if length is not None and length > 1048576:
                    raise TransportError("response_too_large")
                raw = response.read(1048577)
                if length is not None and len(raw) < length:
                    raise TransportError("incomplete_response")
            if len(raw) > 1048576:
                raise TransportError("response_too_large")
            try:
                body = json.loads(raw, parse_constant=reject_constant)
            except (ValueError, UnicodeError):
                if self.last_exchange["status"] >= 300:
                    body = {"error": "Non-JSON error response"}
                else:
                    if self.last_exchange["status"] == 204 and not raw:
                        body = None
                    else:
                        raise TransportError("invalid_json")
            if self.last_exchange["status"] >= 300:
                raise APIError(self.last_exchange["status"], body)
            return body
        except IncompleteRead:
            raise TransportError("incomplete_response")
        except (TimeoutError, socket.timeout):
            raise TransportError("timeout")
        except URLError as error:
            raise TransportError(
                "timeout"
                if isinstance(error.reason, (TimeoutError, socket.timeout))
                else "connection"
            )
        except OSError:
            raise TransportError("connection")
        finally:
            self.last_exchange["duration"] = time.perf_counter() - start
