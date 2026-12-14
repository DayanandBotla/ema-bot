"""
Dashboard access control.

- HTTP Basic auth on every page, API endpoint and the websocket, from DASHBOARD_USER /
  DASHBOARD_PASSWORD (constant-time compare). Browsers resend the credentials for the
  page's fetch() and websocket calls automatically.
- Without credentials only direct loopback clients are served. A request carrying proxy
  headers (X-Forwarded-For / X-Real-IP / Forwarded) is treated as remote, so a reverse proxy
  on the same host cannot expose an unauthenticated dashboard.
- State-changing POSTs must carry `X-Requested-With: ema-dashboard` (a cross-site form or
  image cannot set it), which blocks CSRF against the logged-in browser.
- Failed logins are counted per client as DISTINCT wrong credentials within a 5-minute window
  (a stale browser tab retrying the same old password counts once, and does not extend the
  window). 10 distinct wrong credentials lock the client out until the window expires. While
  locked, every request gets 429, correct credentials included, so the lock cannot be used to
  tell a right guess from a wrong one.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import secrets
import time
from collections import defaultdict
from typing import Any, Optional

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
PROXY_HEADERS = (b"x-forwarded-for", b"x-real-ip", b"forwarded")
CSRF_HEADER = b"x-requested-with"
CSRF_VALUE = b"ema-dashboard"
MAX_FAILURES = 10
FAILURE_WINDOW_SEC = 300.0
MIN_PASSWORD_LEN = 12          # default; override with DASHBOARD_MIN_PASSWORD_LENGTH
MIN_PASSWORD_LEN_FLOOR = 8     # the override can never go below this


def min_password_length() -> int:
    raw = os.getenv("DASHBOARD_MIN_PASSWORD_LENGTH", "").strip()
    if not raw:
        return MIN_PASSWORD_LEN
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit("DASHBOARD_MIN_PASSWORD_LENGTH must be a whole number.")
    return max(MIN_PASSWORD_LEN_FLOOR, value)


def dashboard_credentials() -> Optional[tuple[str, str]]:
    user = os.getenv("DASHBOARD_USER", "").strip()
    password = os.getenv("DASHBOARD_PASSWORD", "")
    if user and password:
        return user, password
    return None


def check_bind_allowed(host: str) -> None:
    """Refuse to serve on a non-loopback address unless strong dashboard credentials are set."""
    creds = dashboard_credentials()
    min_len = min_password_length()
    if host.strip().lower() in LOOPBACK_HOSTS:
        if creds and len(creds[1]) < min_len:
            raise SystemExit(f"DASHBOARD_PASSWORD must be at least {min_len} characters.")
        return
    if creds is None:
        raise SystemExit(
            f"Refusing to bind {host}: set DASHBOARD_USER and DASHBOARD_PASSWORD before exposing the dashboard."
        )
    if len(creds[1]) < min_len:
        raise SystemExit(f"DASHBOARD_PASSWORD must be at least {min_len} characters.")


class DashboardAuthMiddleware:
    def __init__(self, app: Any):
        self.app = app
        # client -> {hmac(credential): first-seen monotonic time}
        self._failures: dict[str, dict[str, float]] = defaultdict(dict)
        self._hash_key = secrets.token_bytes(32)  # per-process; raw credentials are never stored

    def _client_key(self, scope: dict, headers: dict[bytes, bytes]) -> str:
        fwd = headers.get(b"x-forwarded-for") or headers.get(b"x-real-ip")
        if fwd:
            return fwd.decode("latin-1").split(",")[0].strip()
        client = scope.get("client")
        return client[0] if client else "unknown"

    def _prune(self, key: str) -> dict[str, float]:
        seen = self._failures[key]
        now = time.monotonic()
        for h in [h for h, t in seen.items() if now - t > FAILURE_WINDOW_SEC]:
            del seen[h]
        return seen

    def _locked(self, key: str) -> bool:
        return len(self._prune(key)) >= MAX_FAILURES

    def _record_failure(self, key: str, raw_auth: bytes) -> None:
        digest = hmac.new(self._hash_key, raw_auth, hashlib.sha256).hexdigest()
        # setdefault: a repeat of the same wrong credential neither counts again nor refreshes its time
        self._prune(key).setdefault(digest, time.monotonic())

    def _authorized(self, headers: dict[bytes, bytes], creds: tuple[str, str]) -> bool:
        raw = headers.get(b"authorization", b"")
        if not raw.lower().startswith(b"basic "):
            return False
        try:
            decoded = base64.b64decode(raw[6:].strip(), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return False
        user, sep, password = decoded.partition(":")
        if not sep:
            return False
        ok_user = secrets.compare_digest(user.encode(), creds[0].encode())
        ok_pass = secrets.compare_digest(password.encode(), creds[1].encode())
        return ok_user and ok_pass

    async def _deny(self, scope: dict, send: Any, status: int, detail: str, challenge: bool = False) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = [(b"content-type", b"application/json")]
        if challenge:
            headers.append((b"www-authenticate", b'Basic realm="EMA bot", charset="UTF-8"'))
        body = ('{"detail": "%s"}' % detail).encode()
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        creds = dashboard_credentials()
        key = self._client_key(scope, headers)

        if creds is None:
            client = scope.get("client")
            direct_loopback = (
                client is not None
                and client[0] in LOOPBACK_HOSTS
                and not any(h in headers for h in PROXY_HEADERS)
            )
            if not direct_loopback:
                await self._deny(scope, send, 403, "Dashboard credentials are not configured; local access only.")
                return
        else:
            if self._locked(key):
                await self._deny(scope, send, 429, "Too many failed logins; try again later.")
                return
            if not self._authorized(headers, creds):
                if b"authorization" in headers:
                    self._record_failure(key, headers[b"authorization"])
                await self._deny(scope, send, 401, "Authentication required.", challenge=True)
                return
            self._failures.pop(key, None)

        if scope["type"] == "http" and scope.get("method", "GET").upper() not in ("GET", "HEAD", "OPTIONS"):
            if headers.get(CSRF_HEADER) != CSRF_VALUE:
                await self._deny(scope, send, 403, "Missing X-Requested-With header.")
                return
        await self.app(scope, receive, send)
