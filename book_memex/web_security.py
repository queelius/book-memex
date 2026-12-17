"""Request guards for the local `book-memex serve` web server (audit book-B-B5).

The REST API has no authentication and includes destructive routes (hard
delete with file unlink, uploads, metadata writes). It is meant for one user on
one machine, so two browser-borne attacks matter:

* **DNS rebinding.** A web page whose host name resolves to 127.0.0.1 talks to
  the server as a same-origin page. The Host header still carries the attacker's
  name, so only loopback host names are accepted unless the user opted into
  remote access with ``--allow-remote``.
* **Cross-site request forgery.** CORS only hides responses; a cross-origin
  "simple" request (a form POST, a multipart upload) still runs. Every
  state-changing request that carries an ``Origin`` header must therefore come
  from the server's own origin (or an explicitly trusted one). Browsers always
  send ``Origin`` on POST/PUT/PATCH/DELETE; requests without it come from
  non-browser clients (curl, scripts, e-reader OPDS clients) and pass.

GET/HEAD/OPTIONS are never origin-checked, so OPDS feeds and downloads keep
working for clients that cannot send custom headers.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Optional, Set, Tuple
from urllib.parse import urlsplit

__all__ = [
    "GuardConfig",
    "LocalRequestGuard",
    "is_loopback_host",
    "normalize_bind_host",
    "split_host",
]

LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def is_loopback_host(host: Optional[str]) -> bool:
    """True for ``localhost``, ``*.localhost`` and loopback IP literals.

    The empty string is *not* loopback: uvicorn binds ``""`` to every
    interface (book-B-B11). Unknown names are not resolved; they count as
    non-loopback.
    """
    if not host:
        return False
    h = host.strip().lower().strip("[]")
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def normalize_bind_host(host: Optional[str]) -> str:
    """Map an empty or missing bind host to ``127.0.0.1``."""
    if host is None or not host.strip():
        return "127.0.0.1"
    return host.strip()


def split_host(value: str, default_port: Optional[int] = None) -> Tuple[str, Optional[int]]:
    """Split a Host header value into ``(hostname, port)``.

    The hostname is lower-cased and IPv6 brackets are removed.
    """
    value = (value or "").strip().lower()
    if value.startswith("["):
        end = value.find("]")
        host = value[1:end] if end != -1 else value[1:]
        rest = value[end + 1:] if end != -1 else ""
        port = rest[1:] if rest.startswith(":") else ""
    elif value.count(":") == 1:
        host, port = value.split(":", 1)
    else:
        host, port = value, ""
    try:
        return host, int(port) if port else default_port
    except ValueError:
        return host, default_port


@dataclass
class GuardConfig:
    """Mutable guard settings; ``create_app`` adjusts them per launch."""

    allowed_hosts: Set[str] = field(default_factory=lambda: set(LOOPBACK_NAMES))
    any_host: bool = False
    trusted_origins: Set[str] = field(default_factory=set)
    # Host names added by an embedding application (the test suite admits
    # Starlette's TestClient default, "testserver"). Not reset per launch.
    extra_hosts: Set[str] = field(default_factory=set)

    def host_allowed(self, hostname: str) -> bool:
        return (
            self.any_host
            or hostname in self.allowed_hosts
            or hostname in self.extra_hosts
            or is_loopback_host(hostname)
        )


class LocalRequestGuard:
    """Pure ASGI middleware enforcing :class:`GuardConfig`."""

    def __init__(self, app, config: GuardConfig):
        self.app = app
        self.config = config

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers") or []
        }
        scheme = scope.get("scheme", "http")
        # Behind a TLS-terminating proxy (only reachable with --allow-remote)
        # the app sees http while the browser's Origin says https. A browser
        # cannot set X-Forwarded-Proto on a cross-origin request without a
        # CORS preflight, so trusting it here does not help an attacker.
        forwarded = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if forwarded in _DEFAULT_PORTS:
            scheme = forwarded
        host_header = headers.get("host", "")
        hostname, port = split_host(host_header, _DEFAULT_PORTS.get(scheme))

        if not self.config.any_host and (not hostname or not self.config.host_allowed(hostname)):
            await _reject(scope, send, 400, "Invalid host header")
            return

        method = scope.get("method", "GET").upper()
        if scope["type"] == "http" and method not in SAFE_METHODS:
            reason = self._cross_origin_reason(headers, hostname, port)
            if reason:
                await _reject(scope, send, 403, reason)
                return

        await self.app(scope, receive, send)

    def _cross_origin_reason(self, headers, hostname, port) -> Optional[str]:
        origin = headers.get("origin")
        if origin is None:
            # No Origin: a non-browser client, or a browser navigation. A
            # browser that labels the request cross-site is still refused.
            if headers.get("sec-fetch-site") == "cross-site":
                return "Cross-site request rejected"
            return None
        origin = origin.strip()
        if origin in self.config.trusted_origins:
            return None
        if origin.lower() == "null":
            return "Cross-origin request rejected (opaque origin)"
        parts = urlsplit(origin)
        o_host = (parts.hostname or "").lower()
        try:
            o_port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
        except ValueError:
            return "Cross-origin request rejected (malformed origin)"
        if o_host == hostname and o_port == port:
            return None
        return "Cross-origin request rejected"


async def _reject(scope, send, status: int, message: str) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    body = ('{"detail": "%s"}' % message).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})
