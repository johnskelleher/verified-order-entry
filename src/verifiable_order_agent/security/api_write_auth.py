"""Session or bearer authentication for local API reads and writes."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

READ_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
WRITE_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SAFE_ROUTES: frozenset[str] = frozenset(
    {"/api/launch/pause-everything", "/api/launch/return-to-sandbox"}
)
COOKIE_NAME = "voa_operator_session"
CODE_TTL_SECONDS = 300
DEFAULT_KEYRING_SERVICE = "verifiable-order-agent-api"
DEFAULT_KEYRING_USER = "write-token"


class InMemoryKeyring:
    """Minimal in-memory keyring backend for deterministic tests and sandbox demos."""

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._store.pop((service, username), None)


class TokenStore:
    """Loads or initializes a single persistent loopback API write token."""

    def __init__(
        self,
        *,
        backend: Any | None = None,
        service: str = DEFAULT_KEYRING_SERVICE,
        username: str = DEFAULT_KEYRING_USER,
    ) -> None:
        self._backend = backend if backend is not None else InMemoryKeyring()
        self._service = service
        self._username = username
        self._lock = threading.Lock()
        self._cached_token = ""

    def get_or_create(self) -> str:
        with self._lock:
            if self._cached_token:
                return self._cached_token
            # A keychain read failure must never be mistaken for an absent token.
            existing = self._backend.get_password(self._service, self._username)
            if existing:
                self._cached_token = str(existing)
                return self._cached_token
            token = secrets.token_urlsafe(32)
            self._backend.set_password(self._service, self._username, token)
            self._cached_token = token
            return token


class ApiWriteAuth:
    """Evaluates write-route authorization and manages one-time session codes."""

    def __init__(
        self,
        token_store: TokenStore,
        *,
        safe_routes: frozenset[str] = SAFE_ROUTES,
        code_ttl_seconds: int = CODE_TTL_SECONDS,
    ) -> None:
        self.token_store = token_store
        self.safe_routes = safe_routes
        self.code_ttl_seconds = code_ttl_seconds
        self._codes: dict[str, float] = {}
        self._lock = threading.Lock()

    def derive_cookie_value(self) -> str:
        token = self.token_store.get_or_create().encode("utf-8")
        return hmac.new(token, b"operator-session-v1", hashlib.sha256).hexdigest()

    def verify_bearer(self, auth_header: str | None) -> bool:
        if not auth_header or not auth_header.startswith("Bearer "):
            return False
        candidate = auth_header[7:].strip()
        expected = self.token_store.get_or_create()
        return bool(candidate) and candidate.isascii() and hmac.compare_digest(candidate, expected)

    def verify_cookie(self, cookie_value: str | None) -> bool:
        if not cookie_value or not cookie_value.isascii():
            return False
        expected = self.derive_cookie_value()
        return hmac.compare_digest(cookie_value, expected)

    def issue_one_time_code(self, *, now: float | None = None) -> str:
        current = time.monotonic() if now is None else now
        code = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_expired_locked(current)
            self._codes[code] = current + self.code_ttl_seconds
        return code

    def redeem_one_time_code(self, code: str, *, now: float | None = None) -> str | None:
        current = time.monotonic() if now is None else now
        with self._lock:
            self._prune_expired_locked(current)
            expiry = self._codes.pop(code, None)
        if expiry is None or expiry < current:
            return None
        return self.derive_cookie_value()

    def _prune_expired_locked(self, now: float) -> None:
        expired = [k for k, exp in self._codes.items() if exp < now]
        for key in expired:
            self._codes.pop(key, None)

    @staticmethod
    def _origin_matches_host(origin: str | None, host: str | None) -> bool:
        if not origin:
            return True
        if not host:
            return False
        parsed = urlparse(origin)
        return parsed.netloc.lower() == host.lower()

    def authorize_request(
        self,
        *,
        method: str,
        path: str,
        headers: Mapping[str, str],
        cookies: Mapping[str, str],
        host: str,
    ) -> tuple[bool, str]:
        upper = method.upper()

        origin = headers.get("Origin")
        if upper == "POST" and path in self.safe_routes and origin:
            if self._origin_matches_host(origin, host):
                return True, "safe_route"
            return False, "Cross-origin request to emergency route refused."

        if self.verify_bearer(headers.get("Authorization")):
            return True, "bearer_token"

        if self.verify_cookie(cookies.get(COOKIE_NAME)):
            if self._origin_matches_host(origin, host):
                return True, "session_cookie"
            return False, "Cross-origin write with session cookie refused."

        return (
            False,
            "API request requires an operator session cookie or Authorization: Bearer token.",
        )
