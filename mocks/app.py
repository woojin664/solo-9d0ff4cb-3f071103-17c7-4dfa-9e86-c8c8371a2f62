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

    def _faulty(self) -> None:
        """Fault-injection upstream, selected by request path.

        All cases keep the connection open until the response head (and any
        advertised prefix) is flushed, so the gateway has already received
        headers when the fault happens.

        * /truncated        200 + Content-Length, then only half the body and
                            a hard close (Content-Length not satisfied).
        * /truncated-404    404 + Content-Length, half the body and close
                            (half-sent error page must become a gateway 502).
        * /chunked-cut      200 + Transfer-Encoding: chunked, two chunks then
                            close with no terminating zero-length chunk.
        * /slow-drip        200 + Content-Length, one byte every
                            MOCK_DRIP_INTERVAL seconds: data never stops but
                            the full body cannot arrive inside the forward
                            timeout.
        * /not-found        a complete, well-formed 404 with a full body.
        * /server-error     a complete, well-formed 500 with a full body.
        * anything else     a normal 200 answer.
        """

        path = self.path.split("?", 1)[0]
        self.close_connection = True  # every fault case tears the socket down

        if path == "/truncated":
            payload = b"x" * 40
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[: len(payload) // 2])
            self.wfile.flush()
            return

        if path == "/truncated-404":
            payload = b"error page that will be cut in half" * 4
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[: len(payload) // 2])
            self.wfile.flush()
            return

        if path == "/chunked-cut":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for piece in (b"hello ", b"world"):
                self.wfile.write(
                    f"{len(piece):x}\r\n".encode() + piece + b"\r\n"
                )
            # Deliberately no "0\r\n\r\n" terminating chunk.
            self.wfile.flush()
            return

        if path == "/slow-drip":
            total = int(os.environ.get("MOCK_SLOW_BYTES", "40"))
            interval = float(os.environ.get("MOCK_DRIP_INTERVAL", "0.5"))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            for _ in range(total):
                self.wfile.write(b"a")
                self.wfile.flush()
                time.sleep(interval)
            return

        if path == "/not-found":
            self._respond(404, b'{"mock":"faulty","detail":"complete 404"}', "application/json")
            return

        if path == "/server-error":
            self._respond(500, b'{"mock":"faulty","detail":"complete 500"}', "application/json")
            return

        self.close_connection = False
        payload = json.dumps(
            {
                "mock": MODE,
                "method": self.command,
                "path": self.path,
                "ts": time.time(),
            },
            ensure_ascii=False,
        ).encode()
        self._respond(200, payload, "application/json")

    def _handle(self) -> None:
        body = b""
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            body = self.rfile.read(length)
        if MODE == "mock-faulty":
            self._faulty()
            return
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
