"""HTTP forwarding helpers used by both live proxying and trial probes."""

from __future__ import annotations

import logging
import time
import urllib.error
import urllib.parse
import urllib.request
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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Do not chase upstream redirects.

    A gateway should relay the actual 3xx answer to the operator (and a trial
    probe should judge the trial target itself, not whatever a redirect points
    at).  Returning ``None`` makes urllib raise the 3xx as an HTTPError, which
    :func:`request_upstream` records as a normal response.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def request_upstream(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
) -> UpstreamResponse:
    """Perform one HTTP request and always return a structured result."""

    started = time.perf_counter()
    response = UpstreamResponse(url=url)
    request = urllib.request.Request(
        url=url,
        data=body if body else None,
        headers=dict(headers or {}),
        method=method.upper(),
    )
    try:
        with _OPENER.open(request, timeout=timeout) as upstream:
            response.status = int(upstream.status)
            response.headers = [
                (str(key), str(value)) for key, value in upstream.headers.items()
            ]
            response.body = upstream.read()
    except urllib.error.HTTPError as exc:
        # An HTTP error status is still a real answer from the target.
        response.status = int(exc.code)
        try:
            response.headers = [
                (str(key), str(value)) for key, value in exc.headers.items()
            ]
            response.body = exc.read()
        except Exception:
            logger.debug("读取上游错误响应体失败", exc_info=True)
            response.body = b""
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or str(exc)
        response.error = str(reason)
    finally:
        response.latency_ms = (time.perf_counter() - started) * 1000.0
    return response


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
