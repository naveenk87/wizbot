"""Password hashing, session tokens and login rate limiting.

Purpose:
    The security primitives behind admin sign-in: Argon2id password hashes, random session
    tokens stored only as an HMAC, and a sliding-window rate limiter.

How it is used:
    wizbot_admin.auth hashes and checks passwords and tokens; wizbot_admin.main.create_app
    makes the per-account and per-IP RateLimiter instances. Tested in tests/test_auth.py.

Contents:
    hash_password(password), verify_password(password_hash, password), needs_rehash(hash):
    Argon2id hashing; verify_password takes as long for an unknown user as for a wrong password.
    new_session_token(), hash_session_token(token, secret): cookie tokens and their stored HMAC.
    RateLimiter: in-memory sliding-window limiter with hit(key) and reset(key).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()  # Argon2id with the library's recommended parameters
# Verified against when the email is unknown, so a miss takes as long as a wrong password.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def hash_password(password: str) -> str:
    """Hash a password with Argon2id."""
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    """True if `password` matches. With no hash, checks a dummy one so timing gives nothing away."""
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """True if the hash was made with older Argon2 parameters."""
    return _hasher.check_needs_rehash(password_hash)


def new_session_token() -> str:
    """A new random session token for the cookie."""
    return secrets.token_urlsafe(32)


def hash_session_token(token: str, secret: str) -> str:
    """The HMAC-SHA256 of a session token, which is what the database stores."""
    return hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()


class RateLimiter:
    """Sliding-window limiter kept in process memory.

    Good enough for a single admin instance. When the admin app runs on more than one
    instance, move this to a shared store (Redis or Postgres) so limits apply across them.
    """

    def __init__(self, max_attempts: int, window_seconds: int, clock=time.monotonic):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> float | None:
        """Record an attempt. Returns None if allowed, or seconds to wait if over the limit."""
        now = self._clock()
        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= now - self.window_seconds:
                hits.popleft()
            if len(hits) >= self.max_attempts:
                return max(1.0, hits[0] + self.window_seconds - now)
            hits.append(now)
            return None

    def reset(self, key: str) -> None:
        """Forget the attempts recorded for `key`."""
        with self._lock:
            self._hits.pop(key, None)
