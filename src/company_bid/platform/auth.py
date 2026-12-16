"""Password and browser session contracts for named platform accounts."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import unicodedata
from collections import OrderedDict, deque
from contextlib import contextmanager
from threading import BoundedSemaphore, Lock
from time import monotonic, time
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError


SESSION_COOKIE = "company_bid_session"
SESSION_DURATION = 8 * 60 * 60
MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_LENGTH = 128
DEFAULT_LEGACY_PBKDF2_ITERATIONS = 120_000
_USERNAME = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbfa-z0-9][\u4e00-\u9fff\u3400-\u4dbfa-z0-9_.\-·]{1,63}")
_LEGACY_PBKDF2_RAW = re.compile(r"pbkdf2\$([0-9a-fA-F]{32})\$([0-9a-fA-F]{64})")
_LEGACY_PBKDF2_ITER = re.compile(r"legacy_pbkdf2_sha256\$([1-9][0-9]{2,7})\$([0-9a-fA-F]{32})\$([0-9a-fA-F]{64})")
_SIGNED_COOKIE = re.compile(r"v1\.([0-9a-f]{32})\.([0-9]{1,12})\.([0-9a-f]{32})\.([0-9a-f]{64})")
_PASSWORD_HASHER = PasswordHasher()


def canonical_username(username: str) -> str:
    normalized = unicodedata.normalize("NFKC", username).strip().lower()
    if not _USERNAME.fullmatch(normalized):
        raise ValueError("INVALID_USERNAME")
    return normalized


def new_password_hash(password: str) -> str:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValueError("INVALID_PASSWORD_LENGTH")
    return _PASSWORD_HASHER.hash(password)


def format_legacy_pbkdf2_hash(raw_stored: str, *, iterations: int | None = None) -> str:
    """Validate and optionally pin the iteration count of a legacy tenderparse pbkdf2 hash."""
    cleaned = (raw_stored or "").strip()
    match_iter = _LEGACY_PBKDF2_ITER.fullmatch(cleaned)
    if match_iter is not None:
        return cleaned
    match_raw = _LEGACY_PBKDF2_RAW.fullmatch(cleaned)
    if match_raw is None:
        raise ValueError("INVALID_LEGACY_PBKDF2_HASH")
    salt, digest = match_raw.group(1), match_raw.group(2)
    if iterations is None:
        return f"pbkdf2${salt}${digest}"
    if not 1000 <= int(iterations) <= 10_000_000:
        raise ValueError("INVALID_PBKDF2_ITERATIONS")
    return f"legacy_pbkdf2_sha256${int(iterations)}${salt}${digest}"


def _configured_legacy_pbkdf2_iterations() -> int:
    raw = (os.environ.get("COMPANY_BID_LEGACY_PBKDF2_ITERATIONS") or "").strip()
    if not raw:
        return DEFAULT_LEGACY_PBKDF2_ITERATIONS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_LEGACY_PBKDF2_ITERATIONS
    return value if 1000 <= value <= 10_000_000 else DEFAULT_LEGACY_PBKDF2_ITERATIONS


def _verify_legacy_pbkdf2(password: str, stored: str) -> bool | None:
    match_iter = _LEGACY_PBKDF2_ITER.fullmatch(stored)
    if match_iter is not None:
        iterations = int(match_iter.group(1))
        salt, digest = match_iter.group(2), match_iter.group(3)
    else:
        match_raw = _LEGACY_PBKDF2_RAW.fullmatch(stored)
        if match_raw is None:
            return None
        iterations = _configured_legacy_pbkdf2_iterations()
        salt, digest = match_raw.group(1), match_raw.group(2)
    try:
        check = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    except (ValueError, UnicodeEncodeError):
        return False
    return hmac.compare_digest(check, digest)


class PasswordVerifier:
    def __init__(self) -> None:
        self._unknown_account_hash = _PASSWORD_HASHER.hash(secrets.token_hex(32))

    def verify(self, password: str, password_hash: str | None) -> bool:
        if password_hash is not None:
            legacy_match = _verify_legacy_pbkdf2(password, password_hash)
            if legacy_match is not None:
                return legacy_match
        try:
            matches = _PASSWORD_HASHER.verify(password_hash or self._unknown_account_hash, password)
        except (InvalidHashError, VerificationError, UnicodeEncodeError):
            return False
        return matches and password_hash is not None

    @staticmethod
    def needs_rehash(password_hash: str | None) -> bool:
        if not password_hash:
            return False
        if _LEGACY_PBKDF2_ITER.fullmatch(password_hash) or _LEGACY_PBKDF2_RAW.fullmatch(password_hash):
            return True
        try:
            return _PASSWORD_HASHER.check_needs_rehash(password_hash)
        except InvalidHashError:
            return False

    @staticmethod
    def upgrade_hash(password: str) -> str:
        """Hash an already-verified password directly to Argon2id during transparent login migration."""
        return _PASSWORD_HASHER.hash(password)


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
