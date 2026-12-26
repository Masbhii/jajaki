"""Argon2 password hashing, HMAC-signed session cookies, and login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections import defaultdict, deque
from collections.abc import Callable

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

_HASHER = PasswordHasher()
SESSION_COOKIE = "jajaki_session"
SESSION_TTL_SECONDS = 24 * 3600


def hash_password(plain: str) -> str:
    return _HASHER.hash(plain)


def verify_password(password_hash: str, plain: str) -> bool:
    try:
        return _HASHER.verify(password_hash, plain)
    except (VerifyMismatchError, ValueError):
        return False


def make_session_token(
    username: str,
    secret: str,
    *,
    now_fn: Callable[[], float] = time.time,
) -> str:
    exp = int(now_fn()) + SESSION_TTL_SECONDS
    payload = f"{username}:{exp}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(
    token: str,
    secret: str,
    *,
    now_fn: Callable[[], float] = time.time,
) -> str | None:
    parts = token.split(":")
    if len(parts) != 3:
        return None
    username, raw_exp, sig = parts
    if not username or not raw_exp.isdigit():
        return None
    if int(raw_exp) < int(now_fn()):
        return None
    payload = f"{username}:{raw_exp}"
    expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return username


class LoginRateLimiter:
    """Sliding-window rate limiter per client IP to throttle login brute force."""

    def __init__(
        self,
        *,
        max_attempts: int = 5,
        window_seconds: float = 300.0,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._now = now_fn
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        bucket = self._attempts[key]
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        return bucket

    def is_limited(self, key: str) -> bool:
        now = self._now()
        return len(self._prune(key, now)) >= self.max_attempts

    def record_failure(self, key: str) -> None:
        now = self._now()
        bucket = self._prune(key, now)
        bucket.append(now)

    def reset(self, key: str) -> None:
        self._attempts.pop(key, None)
