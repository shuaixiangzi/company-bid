"""Password and browser session contracts for named platform accounts."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections import OrderedDict, deque
from contextlib import contextmanager
from threading import BoundedSemaphore, Lock
from time import monotonic, time
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError


SESSION_COOKIE = "company_bid_session"
SESSION_DURATION = 8 * 60 * 60
_USERNAME = re.compile(r"[a-z0-9][a-z0-9_.-]{2,63}")
_SIGNED_COOKIE = re.compile(r"v1\.([0-9a-f]{32})\.([0-9]{1,12})\.([0-9a-f]{32})\.([0-9a-f]{64})")
_PASSWORD_HASHER = PasswordHasher()


def canonical_username(username: str) -> str:
    normalized = username.strip().lower()
    if not _USERNAME.fullmatch(normalized):
        raise ValueError("INVALID_USERNAME")
    return normalized


def new_password_hash(password: str) -> str:
    if not 12 <= len(password) <= 128:
        raise ValueError("INVALID_PASSWORD_LENGTH")
    return _PASSWORD_HASHER.hash(password)


class PasswordVerifier:
    def __init__(self) -> None:
        self._unknown_account_hash = _PASSWORD_HASHER.hash(secrets.token_hex(32))

    def verify(self, password: str, password_hash: str | None) -> bool:
        try:
            matches = _PASSWORD_HASHER.verify(password_hash or self._unknown_account_hash, password)
        except (InvalidHashError, VerificationError, UnicodeEncodeError):
            return False
        return matches and password_hash is not None


class SessionSigner:
    def __init__(self, key: bytes) -> None:
        if len(key) < 32:
            raise ValueError("SESSION_SECRET_TOO_SHORT")
        self._key = key

    def _sign(self, payload: str) -> str:
        return hmac.digest(self._key, payload.encode("ascii"), hashlib.sha256).hex()

    def issue(self, user_id: UUID, *, now: int | None = None) -> str:
        issued = int(time()) if now is None else now
        payload = f"v1.{user_id.hex}.{issued + SESSION_DURATION}.{secrets.token_hex(16)}"
        return f"{payload}.{self._sign(payload)}"

    def identify(self, cookie: str | None, *, now: int | None = None) -> UUID | None:
        if cookie is None or len(cookie) > 150:
            return None
        match = _SIGNED_COOKIE.fullmatch(cookie)
        if match is None:
            return None
        payload, signature = cookie.rsplit(".", 1)
        if not hmac.compare_digest(self._sign(payload), signature):
            return None
        expires = int(match.group(2))
        current = int(time()) if now is None else now
        if not current < expires <= current + SESSION_DURATION:
            return None
        return UUID(hex=match.group(1))


class LoginGate:
    """Bound the number and memory cost of Argon2 attempts per service process."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._slots = BoundedSemaphore(4)
        self._key = secrets.token_bytes(32)
        self._global: deque[float] = deque()
        self._per_peer: OrderedDict[bytes, deque[float]] = OrderedDict()

    @staticmethod
    def _prune(history: deque[float], now: float) -> None:
        while history and history[0] <= now - 60:
            history.popleft()

    def _admit(self, peer: str) -> bool:
        peer_key = hmac.digest(self._key, peer.encode("utf-8"), "sha256")
        with self._lock:
            now = monotonic()
            self._prune(self._global, now)
            if len(self._global) >= 60:
                return False
            history = self._per_peer.get(peer_key)
            if history is None:
                history = self._per_peer[peer_key] = deque()
                if len(self._per_peer) > 512:
                    self._per_peer.popitem(last=False)
            self._per_peer.move_to_end(peer_key)
            self._prune(history, now)
            if len(history) >= 12:
                return False
            history.append(now)
            self._global.append(now)
            return True

    @contextmanager
    def attempt(self, peer: str):
        if not self._admit(peer) or not self._slots.acquire(blocking=False):
            yield False
            return
        try:
            yield True
        finally:
            self._slots.release()
