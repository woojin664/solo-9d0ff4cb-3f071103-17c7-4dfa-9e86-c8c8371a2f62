"""Tiny preset upstream used by docker compose and the self-tests.

Role is chosen by container hostname (mock-normal / mock-slow /
mock-unreachable) or by the MOCK_MODE environment variable.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from http import server

MODE = os.environ.get("MOCK_MODE") or socket.gethostname().split(".")[0]


class Handler(server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Mock-Mode", MODE)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _handle(self) -> None:
        body = b""
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            body = self.rfile.read(length)
        if MODE == "mock-unreachable":
            # Name resolves, nothing listens on that port.
            self._respond(502, b'{"mock":"unreachable"}', "application/json")
            return
        if MODE == "mock-slow":
            time.sleep(float(os.environ.get("MOCK_SLOW_SECONDS", "5")))
        payload = json.dumps(
            {
                "mock": MODE,
                "method": self.command,
                "path": self.path,
                "body": body.decode("utf-8", errors="replace"),
                "ts": time.time(),
            },
            ensure_ascii=False,
        ).encode()
        self._respond(200, payload, "application/json")

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle
    do_HEAD = _handle

    def log_message(self, fmt, *args):  # quieter compose logs
        sys.stderr.write(f"{MODE} - {fmt % args}\n")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    server.ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
