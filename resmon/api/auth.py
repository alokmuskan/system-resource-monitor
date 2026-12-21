"""Owner login, signed sessions, CSRF helpers and request access modes (v2 Phase 1).

Auth is off unless ``RESMON_AUTH_PASSWORD`` is set. The password is hashed in memory with
PBKDF2-HMAC; sessions live in memory with an expiry and a signed cookie value. The public
demo setting is ``api.public_demo`` (``"off"`` or ``"sample"``). Demo mode is active only when
auth is enabled, so local single-user behaviour stays unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import secrets
import time
from collections.abc import Callable, Mapping
from typing import Any

from fastapi import Request

log = logging.getLogger("resmon.auth")

SESSION_COOKIE = "resmon_session"
CSRF_HEADER = "X-Resmon-CSRF"
MIN_PASSWORD_LENGTH = 8
MIN_SESSION_SECRET_LENGTH = 32
PBKDF2_ITERATIONS = 120_000
SESSION_TTL_S = 7 * 24 * 3600
FAILED_LOGIN_LIMIT = 10
FAILED_LOGIN_WINDOW_S = 60


class AuthConfigError(ValueError):
    """Invalid auth environment settings; the CLI prints the message and exits with code 2."""

    exit_code = 2


class AuthManager:
    """Single-owner password auth with in-memory sessions and login rate limiting."""

    def __init__(
        self,
        *,
        password: str | None = None,
        session_secret: str | None = None,
        ttl_s: int = SESSION_TTL_S,
        clock: Callable[[], float] | None = None,
        iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        self.enabled = bool(password)
        self._ttl_s = ttl_s
        self._clock = clock or time.time
        self._iterations = iterations
        self._sessions: dict[str, dict[str, Any]] = {}
        self._failures: dict[str, list[float]] = {}

        if password:
            if len(password) < MIN_PASSWORD_LENGTH:
                raise AuthConfigError(
                    f"RESMON_AUTH_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters"
                )
            self._salt = secrets.token_bytes(16)
            self._password_digest = self._derive(password)
        else:
            self._salt = b""
            self._password_digest = b""

        if session_secret:
            if self.enabled and len(session_secret) < MIN_SESSION_SECRET_LENGTH:
                raise AuthConfigError(
                    "RESMON_SESSION_SECRET must be at least "
                    f"{MIN_SESSION_SECRET_LENGTH} characters when auth is enabled"
                )
            self._secret = session_secret.encode("utf-8")
        else:
            if self.enabled:
                log.warning(
                    "RESMON_SESSION_SECRET is not set; a random secret is used and sessions "
                    "end when the process restarts"
                )
            self._secret = secrets.token_bytes(32)

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> AuthManager:
        env = os.environ if environ is None else environ
        password = env.get("RESMON_AUTH_PASSWORD") or None
        session_secret = env.get("RESMON_SESSION_SECRET") or None
        return cls(password=password, session_secret=session_secret, **kwargs)

    @property
    def ttl_s(self) -> int:
        return self._ttl_s

    def _derive(self, password: str) -> bytes:
        return hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), self._salt, self._iterations
        )

    def verify_password(self, password: str) -> bool:
        if not self.enabled:
            return False
        return hmac.compare_digest(self._derive(password), self._password_digest)

    # ------------------------------------------------------------------ rate limiting
    def retry_after(self, client: str) -> int:
        """Seconds until this client may try again; 0 means allowed."""
        now = self._clock()
        recent = [t for t in self._failures.get(client, []) if now - t < FAILED_LOGIN_WINDOW_S]
        if recent:
            self._failures[client] = recent
        else:
            self._failures.pop(client, None)
        if len(recent) < FAILED_LOGIN_LIMIT:
            return 0
        return max(1, math.ceil(FAILED_LOGIN_WINDOW_S - (now - recent[0])))

    def record_failure(self, client: str) -> None:
        now = self._clock()
        recent = [t for t in self._failures.get(client, []) if now - t < FAILED_LOGIN_WINDOW_S]
        recent.append(now)
        self._failures[client] = recent

    def clear_failures(self, client: str) -> None:
        self._failures.pop(client, None)

    # ------------------------------------------------------------------ sessions
    def _sign(self, sid: str) -> str:
        return hmac.new(self._secret, sid.encode("utf-8"), hashlib.sha256).hexdigest()

    def create_session(self) -> tuple[str, str, int]:
        """Return ``(signed_cookie_value, csrf_token, max_age_s)`` and store the session."""
        now = self._clock()
        for sid, session in list(self._sessions.items()):
            if session["expires"] <= now:
                self._sessions.pop(sid, None)
        sid = secrets.token_urlsafe(24)
        csrf = secrets.token_urlsafe(24)
        self._sessions[sid] = {"expires": now + self._ttl_s, "csrf": csrf}
        return f"{sid}.{self._sign(sid)}", csrf, self._ttl_s

    def _parse(self, cookie: str | None) -> tuple[str, dict[str, Any]] | None:
        if not cookie or "." not in cookie:
            return None
        sid, signature = cookie.split(".", 1)
        if not sid or not hmac.compare_digest(signature, self._sign(sid)):
            return None
        session = self._sessions.get(sid)
        if session is None:
            return None
        if session["expires"] <= self._clock():
            self._sessions.pop(sid, None)
            return None
        return sid, session

    def session_for_cookie(self, cookie: str | None) -> dict[str, Any] | None:
        parsed = self._parse(cookie)
        return None if parsed is None else parsed[1]

    def revoke_cookie(self, cookie: str | None) -> bool:
        parsed = self._parse(cookie)
        if parsed is None:
            return False
        self._sessions.pop(parsed[0], None)
        return True

    def csrf_matches(self, cookie: str | None, header: str | None) -> bool:
        session = self.session_for_cookie(cookie)
        if session is None or not header:
            return False
        return hmac.compare_digest(header, session["csrf"])


# ---------------------------------------------------------------------- request helpers


def session_cookie(request: Request) -> str | None:
    return request.cookies.get(SESSION_COOKIE)


def request_session(request: Request) -> dict[str, Any] | None:
    auth: AuthManager = request.app.state.auth
    return auth.session_for_cookie(session_cookie(request))


def request_mode(request: Request) -> str:
    """Return ``open``, ``owner``, ``demo`` or ``locked`` for this request."""
    auth: AuthManager = request.app.state.auth
    if not auth.enabled:
        return "open"
    if request_session(request) is not None:
        return "owner"
    return "demo" if request.app.state.demo_enabled else "locked"


def cookie_is_secure(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"
