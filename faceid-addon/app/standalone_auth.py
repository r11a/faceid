"""Access1 standalone login for the FaceID UI (standalone edition only).

Access1 issues the browser session (cookie __Host-access1: Secure, HttpOnly,
SameSite=Strict, path /). The cookie is host-only and path /, so the browser sends it
to FaceID whether FaceID is served by Access1 at /faceid/ (FACEID_UI=access1) or on the
same host name at port 8600 (FACEID_UI=direct). FaceID never stores or logs the token: it
asks Access1 who the session belongs to (GET /standalone/session through Access1's own
HTTPS listener) and admits Access1 administrators only.

Rules:
- Every path except GET /api/health needs a live Access1 administrator session.
- Changes (any method other than GET/HEAD/OPTIONS) must come from FaceID's own origin
  (Access1's origin when served at /faceid/); a page on another port of the same host is
  same-site and would otherwise carry the cookie.
- Identity headers sent by the client are removed; the verified Access1 user is passed on.
- A session check is reused for at most CACHE_SECONDS (an Access1 sign-out takes effect
  within that time).
"""
import hashlib
import http.client
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse, RedirectResponse

log = logging.getLogger("faceid.standalone")

COOKIE = "__Host-access1"
TOKEN = re.compile(r"[A-Za-z0-9_-]{64}")
ADMIN_ROLE = "system_admin"
CACHE_SECONDS = 10
CACHE_MAX = 128
OPEN = {("GET", "/api/health"), ("HEAD", "/api/health")}
SAFE = {"GET", "HEAD", "OPTIONS"}
# Identity headers only Home Assistant ingress may set; never trusted from a browser.
STRIPPED = {b"x-remote-user-id", b"x-remote-user-name", b"x-remote-user-display-name",
            b"x-forwarded-user", b"x-ingress-path"}

ACCESS1_CONFIG = os.environ.get("FACEID_ACCESS1_CONFIG", "/access1/standalone.json")
ACCESS1_CA = os.environ.get("FACEID_ACCESS1_CA", "/access1-tls/ca.pem")
TLS_CERT = os.environ.get("FACEID_TLS_CERT", "/access1-tls/live/server.pem")
TLS_KEY = os.environ.get("FACEID_TLS_KEY", "/access1-tls/live/server-key.pem")


class Unavailable(Exception):
    """Access1 could not answer; fixed text only, never a remote response."""


def access1_origin(path=None) -> str:
    """The origin configured for Access1 (same validation as Access1's auth.config)."""
    value = json.loads(Path(path or ACCESS1_CONFIG).read_text(encoding="utf-8"))
    origin = value.get("origin", "") if isinstance(value, dict) else ""
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or parsed.port not in (None, 443)
            or not re.fullmatch(r"https://[a-z0-9.-]+", origin)):
        raise ValueError("Access1 standalone origin is not configured")
    return origin


class SessionVerifier:
    """Asks Access1 whose session a cookie belongs to. Connects to 127.0.0.1 and
    verifies Access1's certificate for its configured host name."""

    def __init__(self, origin: str, ca_file: str, *, address: str = "127.0.0.1",
                 port: int = 443, timeout: float = 3.0, fetch=None):
        self.host = urlsplit(origin).hostname
        self.address, self.port, self.timeout = address, port, timeout
        self.context = ssl.create_default_context(cafile=ca_file) if fetch is None else None
        self.fetch = fetch or self._fetch
        self.cache: dict[str, tuple[float, dict]] = {}
        self.lock = threading.Lock()

    def check(self, token):
        """Verified {'username', 'role'} or None. Raises Unavailable when Access1 cannot answer."""
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return None
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        with self.lock:
            hit = self.cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        user = self.fetch(token)
        if user is not None:
            with self.lock:
                if len(self.cache) >= CACHE_MAX:
                    for stale in [k for k, (until, _) in self.cache.items() if until <= now] or list(self.cache)[:1]:
                        self.cache.pop(stale, None)
                self.cache[key] = (now + CACHE_SECONDS, user)
        return user

    def _fetch(self, token):
        connection = _PinnedHTTPS(self.host, self.port, self.address, self.context, self.timeout)
        try:
            connection.request("GET", "/standalone/session",
                               headers={"Host": self.host, "Cookie": COOKIE + "=" + token})
            response = connection.getresponse()
            raw = response.read(65537)
            if response.status in (401, 403):
                return None
            if response.status != 200 or len(raw) > 65536:
                raise Unavailable("session_check_failed")
            value = json.loads(raw)
            username, role = value.get("username"), value.get("role")
            if not isinstance(username, str) or not isinstance(role, str):
                raise Unavailable("session_check_failed")
            return {"username": username, "role": role}
        except Unavailable:
            raise
        except Exception:
            raise Unavailable("access1_unreachable") from None
        finally:
            connection.close()


class _PinnedHTTPS(http.client.HTTPSConnection):
    """TCP to a fixed local address; TLS still verifies the Access1 host name."""

    def __init__(self, host, port, address, context, timeout):
        super().__init__(host, port, timeout=timeout, context=context)
        self.pinned = address
        self.verify_context = context

    def connect(self):
        sock = socket.create_connection((self.pinned, self.port), self.timeout)
        self.sock = self.verify_context.wrap_socket(sock, server_hostname=self.host)


class Access1Boundary:
    """ASGI wrapper around the whole FaceID app (pages, API, media, live frames)."""

    def __init__(self, app, verifier: SessionVerifier, *, faceid_origin: str, login_url: str):
        self.app, self.verifier = app, verifier
        self.faceid_origin, self.login_url = faceid_origin, login_url

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        method = scope.get("method", "GET")
        headers = [(k, v) for k, v in scope.get("headers", []) if k.lower() not in STRIPPED]
        scope = dict(scope, headers=headers)
        if scope["type"] == "http" and (method, scope["path"]) in OPEN:
            return await self.app(scope, receive, send)
        values = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in headers}
        token = cookie_parser(values.get("cookie", "")).get(COOKIE)
        try:
            user = await run_in_threadpool(self.verifier.check, token)
        except Unavailable as error:
            log.warning("Access1 session check unavailable: %s", error)
            return await self._deny(scope, receive, send, 503, "Access1 sign-in check unavailable")
        if not user:
            if scope["type"] == "http" and method == "GET" and scope["path"] in ("/", "/index.html"):
                return await RedirectResponse(self.login_url, 303)(scope, receive, send)
            return await self._deny(scope, receive, send, 401, "Sign in to Access1 first")
        if user["role"] != ADMIN_ROLE:
            return await self._deny(scope, receive, send, 403, "Access1 administrator required")
        if (scope["type"] == "websocket" or method not in SAFE) and values.get("origin") != self.faceid_origin:
            return await self._deny(scope, receive, send, 403, "Same-origin request required")
        scope["headers"] = headers + [
            (b"x-remote-user-id", ("access1:" + user["username"]).encode("utf-8")),
            (b"x-remote-user-name", user["username"].encode("utf-8")),
        ]
        scope["state"] = {**scope.get("state", {}), "access1_user": user}
        return await self.app(scope, receive, send)

    @staticmethod
    async def _deny(scope, receive, send, status, detail):
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 4000 + status})
        return await JSONResponse({"detail": detail}, status)(scope, receive, send)


async def require_admin(request: Request, confirm_header: str, purpose: str):
    """Standalone counterpart of access1_admin.require_admin (setup and pairing).
    The boundary has already verified the session; this re-checks it and keeps the
    JSON-only confirm-header rule of the Home Assistant edition."""
    user = (request.scope.get("state") or {}).get("access1_user")
    if not user or user.get("role") != ADMIN_ROLE:
        raise HTTPException(403, "Access1 administrator required")
    if request.method not in ("GET", "HEAD"):
        if (request.headers.get(confirm_header) != "1"
                or request.headers.get("content-type", "").split(";")[0] != "application/json"):
            raise HTTPException(403, f"{purpose} confirmation required")
    return "access1:" + user["username"]


def hostname() -> str:
    """FaceID's private host name for the Access1 directory listener (port 8601)."""
    host = os.environ.get("FACEID_HOSTNAME", "local-faceid")
    return host if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host) else ""


def ui_mode() -> str:
    """'access1': Access1's HTTPS front end serves FaceID at /faceid/ and forwards to
    127.0.0.1:<port> (plain HTTP on loopback; Access1's private key is not needed).
    'direct': FaceID serves HTTPS itself on :<port> with Access1's browser certificate (S1)."""
    mode = os.environ.get("FACEID_UI", "direct")
    if mode not in ("access1", "direct"):
        raise ValueError("FACEID_UI must be 'access1' or 'direct'")
    return mode


def serve(app, port: int):
    """Run the UI behind the Access1 login, in the mode chosen by FACEID_UI."""
    import uvicorn
    origin = access1_origin()
    host = urlsplit(origin).hostname
    login_url = origin + "/standalone/login"
    if ui_mode() == "access1":
        wrapped = Access1Boundary(app, SessionVerifier(origin, ACCESS1_CA),
                                  faceid_origin=origin, login_url=login_url)
        log.info("Standalone edition: UI at %s/faceid/ through Access1 (local port %d)", origin, port)
        uvicorn.run(wrapped, host="127.0.0.1", port=port, log_level="warning",
                    proxy_headers=False)
        return
    wrapped = Access1Boundary(app, SessionVerifier(origin, ACCESS1_CA),
                              faceid_origin=f"https://{host}:{port}", login_url=login_url)
    log.info("Standalone edition: UI at https://%s:%d behind the Access1 login", host, port)
    # As in the add-on (7.1.0): never take the client address from forwarded headers.
    uvicorn.run(wrapped, host="0.0.0.0", port=port, log_level="warning",
                ssl_certfile=TLS_CERT, ssl_keyfile=TLS_KEY, proxy_headers=False)
