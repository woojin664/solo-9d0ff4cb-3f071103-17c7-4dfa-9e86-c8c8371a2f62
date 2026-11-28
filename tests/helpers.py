"""A stdlib-only upstream server for the self-tests."""

from __future__ import annotations

import json
import socket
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


class RawFaultyServer:
    """Raw-socket upstream that can send malformed/partial HTTP answers.

    ``http.server`` always writes complete responses, so the truncation and
    chunk-cut cases are scripted byte by byte here.  Every accepted connection
    is handled on its own daemon thread.
    """

    def __init__(self, behavior: str, *, drip_interval: float = 0.2) -> None:
        self.behavior = behavior
        self.drip_interval = drip_interval
        self.httpd = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.httpd.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.httpd.bind(("127.0.0.1", 0))
        self.httpd.listen(8)
        self.thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.getsockname()[:2]
        return f"http://{host}:{port}"

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.httpd.accept()
            except OSError:
                return
            threading.Thread(
                target=self._handle, args=(conn,), daemon=True
            ).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.recv(4096)
            if self.behavior == "truncated":
                payload = b"x" * 40
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n"
                )
                conn.sendall(payload[: len(payload) // 2])
            elif self.behavior == "truncated-404":
                payload = b"half-sent error page" * 4
                conn.sendall(
                    b"HTTP/1.1 404 Not Found\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n"
                )
                conn.sendall(payload[: len(payload) // 2])
            elif self.behavior == "chunked-cut":
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                for piece in (b"hello ", b"world"):
                    conn.sendall(
                        f"{len(piece):x}\r\n".encode() + piece + b"\r\n"
                    )
                # No terminating zero-length chunk.
            elif self.behavior == "slow-drip":
                total = 30
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: " + str(total).encode() + b"\r\n\r\n"
                )
                for _ in range(total):
                    conn.sendall(b"a")
                    time.sleep(self.drip_interval)
                conn.sendall(b"")  # unreachable within the test timeout
            elif self.behavior == "complete-404":
                payload = b'{"detail":"full 404 body"}'
                conn.sendall(
                    b"HTTP/1.1 404 Not Found\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n"
                    + payload
                )
        except OSError:
            pass
        finally:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.httpd.close()
        self.thread.join(timeout=5)
