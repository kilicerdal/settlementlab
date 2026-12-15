"""Loopback synthetic job API; no financial framework imports or real job execution."""

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock


def handler(token):
    jobs, lock = {}, Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=None):
            raw = b"" if status == 204 else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def handle_request(self):
            if self.headers.get("Authorization") != "Bearer " + token:
                return self.reply(401, dict(error="Synthetic demo authorization required"))
            parts = self.path.strip("/").split("/")
            if len(parts) != 2 or parts[0] != "jobs" or not parts[1].isalnum():
                return self.reply(404, dict(error="Unknown demo route"))
            identifier = parts[1]
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 4096:
                    return self.reply(413, dict(error="Demo payload too large"))
                data = json.loads(self.rfile.read(length)) if length else None
            except (ValueError, UnicodeError):
                return self.reply(400, dict(error="Invalid JSON"))
            with lock:
                if self.command == "PUT":
                    if (
                        not isinstance(data, dict)
                        or set(data) != {"title"}
                        or not isinstance(data["title"], str)
                        or not 1 <= len(data["title"]) <= 200
                    ):
                        return self.reply(422, dict(error="A bounded title is required"))
                    status = 200 if identifier in jobs else 201
                    jobs[identifier] = dict(
                        id=identifier,
                        title=data["title"],
                        state="DRAFT",
                        polls=0,
                        labels=["synthetic", "workflow"],
                    )
                    return self.reply(status, jobs[identifier])
                if identifier not in jobs:
                    return self.reply(404, dict(error="Job not found"))
                job = jobs[identifier]
                if self.command == "PATCH":
                    if data != {"state": "QUEUED"} or job["state"] != "DRAFT":
                        return self.reply(409, dict(error="Only draft jobs can be queued"))
                    job["state"] = "PENDING"
                    return self.reply(202, job)
                if self.command == "GET":
                    if job["state"] == "PENDING":
                        job["polls"] += 1
                        if job["polls"] >= 3:
                            job["state"] = "READY"
                    return self.reply(202 if job["state"] == "PENDING" else 200, job)
                if self.command == "DELETE":
                    del jobs[identifier]
                    return self.reply(204)
                return self.reply(405, dict(error="Unsupported demo method"))

        do_GET = do_PUT = do_PATCH = do_DELETE = handle_request

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--token-env", default="SL_DEMO_API_KEY")
    args = parser.parse_args()
    token = os.environ.get(args.token_env)
    if not token:
        parser.error("Set the demo token environment variable first")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler(token))
    print("Synthetic workflow API: http://127.0.0.1:" + str(server.server_port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
