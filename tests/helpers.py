"""A stdlib-only upstream server for the self-tests."""

from __future__ import annotations

import json
import threading
import time
from http import server
from typing import Self


class _Handler(server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "normal"
    delay = 0.0

    def _handle(self):
        if self.mode == "fail":
            self.send_response(500)
            payload = b'{"mock":"fail"}'
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.delay:
            time.sleep(self.delay)
        payload = json.dumps(
            {"mock": self.mode, "method": self.command, "path": self.path}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Mock", self.mode)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args):
        pass


class MockServer:
    def __init__(self, mode: str = "normal", delay: float = 0.0) -> None:
        handler = type(
            f"Handler_{mode}_{id(self)}",
            (_Handler,),
            {"mode": mode, "delay": delay},
        )
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
