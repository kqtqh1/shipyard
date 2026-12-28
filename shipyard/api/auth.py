"""Dashboard sign-in: named users with scrypt password hashes, server-side sessions, an HttpOnly cookie.

- Users come from `SHIPYARD_DASHBOARD_USERS` (`name:hash,name:hash`). `shipyard hash-password NAME`
  prompts for a password and prints the line to put in `.env`; the password itself is never stored.
  No users configured: nobody can sign in, and every dashboard endpoint answers 401.
- A session is a random token kept in memory (a restart signs everyone out). The cookie is HttpOnly
  and SameSite=Strict, and `Secure` when SHIPYARD_DASHBOARD_SECURE_COOKIE=1 (behind HTTPS).
- Writes also need the `X-Shipyard-Request: 1` header: a cross-site form can't send it, and a
  cross-site script would need CORS, which the server never allows.
- Failed sign-ins are throttled per user name and per client address. Unknown names cost the same
  scrypt work as known ones, so the timing doesn't tell which names exist.
- Who approved or rejected is the signed-in user, never a value from the request.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Mapping

COOKIE = "shipyard_session"
CSRF_HEADER = "x-shipyard-request"
SESSION_TTL = 8 * 3600
MAX_FAILURES = 5
LOCKOUT = 60.0
SCRYPT = {"n": 2**14, "r": 8, "p": 1}
NAME_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-@")


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **SCRYPT)
    return "scrypt${n}${r}${p}${salt}${digest}".format(
        **SCRYPT, salt=base64.b64encode(salt).decode(), digest=base64.b64encode(digest).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(digest)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, base64.b64decode(digest))


_DUMMY = hash_password("not a real password", salt=b"\0" * 16)


def valid_name(name: str) -> bool:
    return 0 < len(name) <= 64 and set(name) <= NAME_OK


def parse_users(value: str | None) -> dict[str, str]:
    """`name:hash,name:hash` -> {name: hash}. Malformed entries are ignored."""
    users: dict[str, str] = {}
    for entry in (value or "").split(","):
        name, _, stored = entry.strip().partition(":")
        if valid_name(name) and stored.startswith("scrypt$"):
            users[name] = stored
    return users


@dataclass
class Session:
    user: str
    expires: float


@dataclass
class Auth:
    users: Mapping[str, str]
    secure_cookie: bool = False
    clock: object = time.monotonic
    sessions: dict[str, Session] = field(default_factory=dict)
    failures: dict[str, list[float]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Auth":
        return cls(users=parse_users(env.get("SHIPYARD_DASHBOARD_USERS")),
                   secure_cookie=env.get("SHIPYARD_DASHBOARD_SECURE_COOKIE") == "1")

    def _now(self) -> float:
        return self.clock()  # type: ignore[operator]

    def locked_out(self, *keys: str) -> bool:
        now = self._now()
        with self.lock:
            for key in keys:
                recent = [t for t in self.failures.get(key, []) if now - t < LOCKOUT]
                self.failures[key] = recent
                if len(recent) >= MAX_FAILURES:
                    return True
        return False

    def sign_in(self, name: str, password: str, client: str) -> str | None:
        """A new session token, or None. Callers check `locked_out` first."""
        stored = self.users.get(name) if valid_name(name) else None
        ok = verify_password(password, stored or _DUMMY) and stored is not None
        if not ok:
            with self.lock:
                for key in (f"user:{name[:64]}", f"client:{client}"):
                    self.failures.setdefault(key, []).append(self._now())
            return None
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.failures.pop(f"user:{name}", None)
            self.sessions[_digest(token)] = Session(user=name, expires=self._now() + SESSION_TTL)
        return token

    def user_for(self, token: str | None) -> str | None:
        if not token:
            return None
        key = _digest(token)
        with self.lock:
            session = self.sessions.get(key)
            if session is None:
                return None
            if session.expires <= self._now() or session.user not in self.users:
                del self.sessions[key]
                return None
            return session.user

    def sign_out(self, token: str | None) -> None:
        if token:
            with self.lock:
                self.sessions.pop(_digest(token), None)


def _digest(token: str) -> str:
    """Sessions are kept by the token's hash, so a memory dump doesn't hand out live cookies."""
    return hashlib.sha256(token.encode()).hexdigest()
