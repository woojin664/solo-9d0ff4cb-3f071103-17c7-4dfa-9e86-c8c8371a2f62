"""HTTP forwarding helpers used by both live proxying and trial probes."""

from __future__ import annotations

import http.client
import logging
import socket
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

PROBE_PREVIEW_CHARS = 4000

# Bounded per-read size so the wall-clock deadline check runs regularly even
# on a very large upstream body.
_READ_CHUNK_SIZE = 64 * 1024

# Cap framing lines (chunk size lines, trailers) so a malicious upstream cannot
# grow our line buffer without bound; 64 KiB dwarfs any legitimate value.
_MAX_LINE_SIZE = 64 * 1024


@dataclass
class UpstreamResponse:
    url: str
    status: int | None = None
    # A list of pairs preserves repeated headers such as Set-Cookie.
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    latency_ms: float = 0.0
    error: str | None = None

    def header(self, name: str) -> str | None:
        lowered = name.lower()
        for key, value in self.headers:
            if key.lower() == lowered:
                return value
        return None

    @property
    def ok(self) -> bool:
        return (
            self.error is None
            and self.status is not None
            and 200 <= self.status < 400
        )

    def body_text(self, limit: int = PROBE_PREVIEW_CHARS) -> str:
        text = self.body.decode("utf-8", errors="replace")
        if len(text) > limit:
            return text[:limit] + f"\n…（已截断，共 {len(text)} 字符）"
        return text

    def public(self) -> dict:
        return {
            "url": self.url,
            "status": self.status,
            "ok": self.ok,
            "latency_ms": round(self.latency_ms, 1),
            "error": self.error,
            "body_preview": self.body_text(),
            "content_type": self.header("Content-Type"),
        }


def _open_connection(parts: urllib.parse.SplitResult, timeout: float):
    if parts.scheme == "https":
        return http.client.HTTPSConnection(
            host=parts.hostname, port=parts.port, timeout=timeout
        )
    if parts.scheme == "http":
        return http.client.HTTPConnection(
            host=parts.hostname, port=parts.port, timeout=timeout
        )
    raise ValueError(f"不支持的 URL 协议: {parts.scheme!r}")


def _read_full_body(
    conn: http.client.HTTPConnection,
    response: http.client.HTTPResponse,
    timeout: float,
) -> bytes:
    """Read the whole upstream body under one wall-clock deadline.

    The deadline starts *after the response headers have arrived*: the complete
    body must be received within ``timeout`` seconds from that moment, even if
    small chunks keep arriving.  A socket timeout alone cannot guarantee this,
    because ``SO_RCVTIMEO`` is an *idle* timeout that resets whenever any byte
    lands.  We therefore:

    1. keep a monotonic deadline and check it before every read;
    2. shrink the socket timeout to the remaining budget as well, so a
       completely silent connection is interrupted at the same deadline;
    3. use ``BufferedReader.read1`` -- one call performs at most one underlying
       recv (and returns bytes already buffered while parsing the headers),
       which is what makes the per-read deadline check meaningful.

    Completeness is enforced explicitly:

    * a Content-Length body that ends before the declared number of bytes
      raises :class:`http.client.IncompleteRead`;
    * a chunked body is parsed here on the same read1 primitive, so a
      connection that closes before the terminating zero-length chunk raises
      the same error mid-parse.

    Callers map both kinds of failure (and the deadline timeout) to a 502.
    """

    deadline = time.monotonic() + float(timeout)
    reader = response.fp  # BufferedReader created by http.client
    # read1 can return more bytes than asked for (the chunk-size line plus the
    # first body bytes in one recv); spillover keeps the surplus for the next
    # read without seeking on the non-seekable socket stream.
    spillover = b""

    def arm_and_read1(amount: int) -> bytes:
        nonlocal spillover
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("读取上游正文超过 FORWARD_TIMEOUT_SECONDS 总时限")
        if spillover:
            piece, spillover = spillover[:amount], spillover[amount:]
            return piece
        if conn.sock is None:
            raise http.client.RemoteDisconnected("上游连接已关闭")
        # A read that blocks without any data gives up at the same deadline.
        conn.sock.settimeout(remaining)
        return reader.read1(amount)

    def read_line() -> bytes:
        # Read one CRLF-terminated line through bounded read1 calls, so the
        # deadline is re-checked on every underlying socket operation.  The
        # terminating CRLF may itself be split across recv calls.
        nonlocal spillover
        line = b""
        while True:
            piece = arm_and_read1(1)
            if not piece:
                raise http.client.IncompleteRead(line)
            line += piece
            if len(line) > _MAX_LINE_SIZE:
                raise http.client.LineTooLong("上游分块帧行超长")
            if piece == b"\n":
                if not line.endswith(b"\r\n"):
                    raise http.client.BadStatusLine(line)
                return line

    def read_exact(amount: int) -> bytes:
        chunks: list[bytes] = []
        remaining = amount
        while remaining > 0:
            piece = arm_and_read1(min(_READ_CHUNK_SIZE, remaining))
            if not piece:
                raise http.client.IncompleteRead(b"".join(chunks), remaining)
            chunks.append(piece)
            remaining -= len(piece)
        return b"".join(chunks)

    def read_chunked() -> bytes:
        body: list[bytes] = []
        while True:
            size_line = read_line()
            size_token = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_token, 16)
            except ValueError as exc:
                raise http.client.BadStatusLine(size_line) from exc
            if chunk_size < 0:
                raise http.client.BadStatusLine(size_line)
            if chunk_size == 0:
                # Terminating chunk: optional trailers, then an empty line.
                while True:
                    line = read_line()
                    if line in (b"\r\n", b"\n"):
                        return b"".join(body)
            body.append(read_exact(chunk_size))
            read_line()  # CRLF closing the chunk

    # HEAD responses and 204/304 carry no body.
    if response.chunked is None and not response.length:
        return b""

    if response.chunked:
        return read_chunked()

    expected = response.length  # declared Content-Length, or None
    if expected is not None:
        chunks: list[bytes] = []
        received = 0
        while received < expected:
            piece = arm_and_read1(min(_READ_CHUNK_SIZE, expected - received))
            if not piece:
                raise http.client.IncompleteRead(b"".join(chunks), expected - received)
            chunks.append(piece)
            received += len(piece)
        return b"".join(chunks)

    # No framing at all: read until the upstream closes the connection.
    chunks = []
    while True:
        piece = arm_and_read1(_READ_CHUNK_SIZE)
        if not piece:
            return b"".join(chunks)
        chunks.append(piece)


def request_upstream(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
) -> UpstreamResponse:
    """Perform one HTTP request and always return a structured result.

    The full request (connection, headers and body) is bounded by ``timeout``.
    Any transport failure -- refused connection, header/body timeout,
    truncated Content-Length body or unterminated chunked body -- is reported
    via ``UpstreamResponse.error`` instead of escaping, so callers can answer
    502 rather than 500.  Complete answers are captured as-is including 4xx/5xx
    statuses and their bodies.
    """

    started = time.perf_counter()
    result = UpstreamResponse(url=url)
    parts = urllib.parse.urlsplit(url)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"

    conn: http.client.HTTPConnection | None = None
    phase = "建立连接"
    try:
        conn = _open_connection(parts, timeout)
        phase = "发送请求"
        conn.request(
            method.upper(),
            target,
            body=body if body else None,
            headers=dict(headers or {}),
        )
        phase = "等待响应头"
        response = conn.getresponse()
        result.status = int(response.status)
        result.headers = list(response.getheaders())
        phase = "读取响应正文"
        result.body = _read_full_body(conn, response, timeout)
    except TimeoutError as exc:
        # socket.timeout is an alias of TimeoutError; covers connect/header
        # timeouts and our own wall-clock body deadline.
        result.error = f"上游超时（{phase}）: {exc}"
    except http.client.HTTPException as exc:
        # IncompleteRead (short Content-Length / chunked response without a
        # terminating chunk), RemoteDisconnected, BadStatusLine, ...
        result.error = f"上游协议错误（{phase}）: {exc}"
    except (OSError, ValueError) as exc:
        # Connection refused/reset and malformed target URLs.
        result.error = f"上游请求失败（{phase}）: {exc}"
    finally:
        result.latency_ms = (time.perf_counter() - started) * 1000.0
        if conn is not None:
            # Every failure closes this upstream connection; a half-read body
            # must never be reused.
            conn.close()
    return result


def _requote_path(path: str) -> str:
    """Percent-encode a decoded path so urllib accepts it.

    Flask hands us a decoded path (``%E4%B8%AD`` becomes ``中`` and ``%20``
    becomes a space).  urllib refuses control characters, so quote each
    segment while keeping existing ``/`` boundaries and any stray ``%``.
    """

    if not path:
        return ""
    quoted = urllib.parse.quote(path, safe="/%:@!$&'()*+,;=~-._")
    # A literal '%' that was not part of a valid escape is now '%25'; that is
    # acceptable, while a valid escape stays intact.
    return quoted


def _requote_query(query: str) -> str:
    """Make a raw query string safe for urllib without changing separators."""

    if not query:
        return ""
    return urllib.parse.quote(query, safe="=&%+;:@!$'()*,/~-._[]")


def build_upstream_url(target: str, suffix: str, query_string: str = "") -> str:
    """Append a proxied path/query to a configured target URL.

    ``target`` may itself carry a path prefix and query string, both of which
    are preserved.  ``suffix`` is a decoded path from Flask and is re-quoted;
    ``query_string`` is already percent-encoded and is used as-is.  Request
    headers such as ``Host`` are not propagated, so a redirect from an upstream
    is returned to the caller rather than followed.
    """

    parts = urllib.parse.urlsplit(target)
    path = parts.path or ""
    cleaned_suffix = suffix or ""
    if cleaned_suffix:
        path = path.rstrip("/") + "/" + cleaned_suffix.lstrip("/")
    path = _requote_path(path)
    query = query_string if query_string else parts.query
    query = _requote_query(query)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, path, query, "")
    )


def request_headers_for_forwarding(headers: Mapping[str, str]) -> dict[str, str]:
    forwarded: dict[str, str] = {}
    for key, value in headers.items():
        lower = key.lower()
        if lower in HOP_BY_HOP_HEADERS or lower in {
            "host",
            "content-length",
            "accept-encoding",
        }:
            continue
        forwarded[key] = value
    return forwarded
