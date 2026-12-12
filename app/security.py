"""Password gate, signed session cookies and secret-at-rest encryption."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken

SESSION_COOKIE = "musehub_session"

# Key/value keys used when a Database is supplied as the password store.
PASSWORD_HASH_KEY = "auth.password_hash"
PASSWORD_CHANGED_KEY = "auth.password_changed_at"

MIN_PASSWORD_LENGTH = 6
PBKDF2_ITERATIONS = 200_000
_HASH_PREFIX = "pbkdf2_sha256"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS,
                  salt: bytes | None = None) -> str:
    """Hash a password for storage: pbkdf2_sha256$iterations$salt$digest."""
    if not password:
        raise ValueError("密碼不能是空白。")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_HASH_PREFIX}${iterations}${_b64(salt)}${_b64(digest)}"


def verify_password_hash(password: str, stored: str) -> bool:
    """Check a password against a stored hash; malformed hashes never match."""
    if not password or not stored:
        return False
    try:
        algo, iterations, salt_b64, digest_b64 = stored.split("$")
        if algo != _HASH_PREFIX:
            return False
        rounds = int(iterations)
        if not 10_000 <= rounds <= 2_000_000:
            return False
        salt = _unb64(salt_b64)
        expected = _unb64(digest_b64)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return hmac.compare_digest(actual, expected)


class Security:
    def __init__(self, password: str, secret: str, session_days: int = 30,
                 cookie_secure: bool = False, store=None):
        self.password = password
        self.session_seconds = max(3600, session_days * 86400)
        self.cookie_secure = cookie_secure
        self._sign_key = hashlib.sha256(("session|" + secret).encode()).digest()
        key = base64.urlsafe_b64encode(hashlib.sha256(("secrets|" + secret).encode()).digest())
        self._fernet = Fernet(key)
        self._failures: dict[str, deque[float]] = defaultdict(deque)
        # Optional Database (get_kv/set_kv). When present, a password changed
        # from the settings screen is stored hashed there and wins over the
        # HUB_PASSWORD from the environment.
        self._store = store
        self._hash_cache = ""

    # -- password ----------------------------------------------------------
    def _read(self, key: str, default: str = "") -> str:
        if self._store is None:
            return default
        try:
            return self._store.get_kv(key, default) or default
        except Exception:  # a broken store must not lock the app out
            return default

    def _write(self, key: str, value: str) -> None:
        if self._store is None:
            raise RuntimeError("目前沒有可寫入的密碼儲存區。")
        self._store.set_kv(key, value)

    def stored_hash(self) -> str:
        """The hashed password from the database, or '' to use HUB_PASSWORD."""
        stored = self._read(PASSWORD_HASH_KEY)
        if stored:
            self._hash_cache = stored
        return stored or self._hash_cache

    def is_password_enabled(self) -> bool:
        """Is there a login password at all?

        A fresh desktop install has neither a ``HUB_PASSWORD`` in ``.env`` nor
        a hash in the database, and is meant to open straight into the app;
        ``False`` is what tells the gate to stay out of the way.
        """
        return bool(self.stored_hash() or self.password)

    @property
    def password_source(self) -> str:
        if self.stored_hash():
            return "database"
        return "environment" if self.password else "none"

    @property
    def password_changed_at(self) -> str:
        return self._read(PASSWORD_CHANGED_KEY)

    def check_password(self, supplied: str) -> bool:
        stored = self.stored_hash()
        if stored:
            return verify_password_hash(supplied, stored)
        if not self.password or not supplied:
            # No password configured: nothing may match, not even an empty one.
            return False
        return hmac.compare_digest(supplied.encode("utf-8"), self.password.encode("utf-8"))

    def _store_hash(self, new: str) -> str:
        stored = hash_password(new)
        changed_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        self._write(PASSWORD_HASH_KEY, stored)
        self._write(PASSWORD_CHANGED_KEY, changed_at)
        self._hash_cache = stored
        return changed_at

    def set_password(self, new: str) -> str:
        """Set the first password of an instance that had none. Returns the time."""
        if self.is_password_enabled():
            raise ValueError("已經有登入密碼，請用修改密碼。")
        if len(new) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"新密碼至少需要 {MIN_PASSWORD_LENGTH} 碼。")
        return self._store_hash(new)

    def change_password(self, current: str, new: str) -> str:
        """Verify ``current`` and store ``new`` hashed. Returns the change time."""
        if not self.check_password(current):
            raise ValueError("目前密碼不正確。")
        if len(new) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"新密碼至少需要 {MIN_PASSWORD_LENGTH} 碼。")
        if hmac.compare_digest(new.encode("utf-8"), current.encode("utf-8")):
            raise ValueError("新密碼與目前密碼相同，請換一組。")
        return self._store_hash(new)

    def rate_limited(self, client: str, limit: int = 8, window: int = 600) -> bool:
        now = time.time()
        q = self._failures[client]
        while q and now - q[0] > window:
            q.popleft()
        return len(q) >= limit

    def note_failure(self, client: str) -> None:
        self._failures[client].append(time.time())

    def clear_failures(self, client: str) -> None:
        self._failures.pop(client, None)

    # -- session cookie ----------------------------------------------------
    def issue_session(self) -> str:
        payload = {"exp": int(time.time()) + self.session_seconds, "n": secrets.token_hex(6)}
        raw = json.dumps(payload, separators=(",", ":")).encode()
        body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        sig = hmac.new(self._sign_key, body.encode(), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def verify_session(self, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        body, sig = token.rsplit(".", 1)
        expected = hmac.new(self._sign_key, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        try:
            padded = body + "=" * (-len(body) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded))
            return int(payload.get("exp", 0)) > time.time()
        except (ValueError, TypeError):
            return False

    # -- secrets at rest ---------------------------------------------------
    def encrypt(self, value: str) -> str:
        if not value:
            return ""
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, blob: str) -> str:
        if not blob:
            return ""
        try:
            return self._fernet.decrypt(blob.encode()).decode()
        except (InvalidToken, ValueError):
            return ""
