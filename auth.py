"""Password hashing, session cookies and attempt throttling for webchat.

Stdlib only (hashlib.scrypt / hmac / secrets) so the plugin adds no dependency
to the gateway process. Credentials live in ``<hermes_home>/webchat/auth.json``
with 0600 perms; the file never leaves the host and is never logged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("gateway.platforms.webchat.auth")

_SCRYPT_N = 2 ** 14  # 16 MiB working set: ~50ms/hash on this box, brute-force hostile
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 32

COOKIE_NAME = "webchat_session"
COOKIE_MAX_AGE = 12 * 3600  # seconds; mirrors the token TTL below
SESSION_TTL_S = 12 * 3600

MAX_FAILURES = 8  # per client IP inside FAILURE_WINDOW_S
FAILURE_WINDOW_S = 300
# A fixed hash used to burn the same CPU time on an unknown username, so login
# timing does not disclose whether the account exists.
_DUMMY_HASH = ("scrypt$16384$8$1$AAAAAAAAAAAAAAAAAAAAAA$"
               "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


def hash_password(password: str) -> str:
    """``scrypt$N$r$p$salt$hash`` — self-describing so parameters can change later."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N,
                        r=_SCRYPT_R, p=_SCRYPT_P, dklen=_DKLEN)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64e(salt)}${_b64e(dk)}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time verification; any malformed record is a plain False."""
    try:
        algo, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt, expected = _b64d(salt_b64), _b64d(dk_b64)
        calc = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n),
                              r=int(r), p=int(p), dklen=len(expected))
        return hmac.compare_digest(calc, expected)
    except Exception:
        return False


class AuthStore:
    """Credential record + signed session tokens.

    The token is ``payload.signature`` where signature = HMAC-SHA256(secret,
    payload) and payload = ``username|issued_epoch|nonce``. Rotating the secret
    (password change / logout-everywhere) invalidates every issued token.
    """

    def __init__(self, data_dir: Path, *, username: str = "admin",
                 password: Optional[str] = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        self.path = self.data_dir / "auth.json"
        self._failures: Dict[str, List[float]] = {}
        self._data: Dict[str, Any] = self._load()
        if password and not self._data:
            self.ensure(username, password)

    # ── persistence ──────────────────────────────────────────────────────
    def _load(self) -> Dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            logger.error("webchat: cannot read auth store: %s", exc)
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            logger.error("webchat: auth store is not valid JSON; refusing to use it")
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2)
                fh.write("\n")
        finally:
            os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # ── lifecycle ────────────────────────────────────────────────────────
    @property
    def username(self) -> str:
        return str(self._data.get("username") or "")

    @property
    def configured(self) -> bool:
        return bool(self._data.get("password_hash"))

    def ensure(self, username: str, password: str) -> None:
        """Create the record on first run; never overwrite an existing one."""
        if self.configured:
            return
        self._data = {
            "username": username,
            "password_hash": hash_password(password),
            "secret": _b64e(secrets.token_bytes(32)),
            "updated": int(time.time()),
        }
        self._save()
        logger.info("webchat: created credential record for %r", username)

    def set_password(self, new_password: str, *, keep_sessions: bool = False) -> None:
        """Rotate the password; by default also rotates the secret (logs everyone out)."""
        if not new_password:
            raise ValueError("empty password")
        self._data["password_hash"] = hash_password(new_password)
        self._data["updated"] = int(time.time())
        if not keep_sessions:
            self._data["secret"] = _b64e(secrets.token_bytes(32))
        self._save()

    def rotate_secret(self) -> None:
        self._data["secret"] = _b64e(secrets.token_bytes(32))
        self._save()

    def check_password(self, username: str, password: str) -> bool:
        stored = str(self._data.get("password_hash") or "")
        if not stored or str(username or "").strip().casefold() != self.username.casefold():
            verify_password(password, _DUMMY_HASH)  # equalize timing
            return False
        return verify_password(password, stored)

    # ── throttling ───────────────────────────────────────────────────────
    def note_failure(self, key: str) -> None:
        now = time.time()
        bucket = [t for t in self._failures.get(key, []) if now - t < FAILURE_WINDOW_S]
        bucket.append(now)
        self._failures[key] = bucket

    def clear_failures(self, key: str) -> None:
        self._failures.pop(key, None)

    def is_locked_out(self, key: str) -> int:
        """Seconds until the caller may retry; 0 when not locked out."""
        now = time.time()
        bucket = [t for t in self._failures.get(key, []) if now - t < FAILURE_WINDOW_S]
        self._failures[key] = bucket
        if len(bucket) < MAX_FAILURES:
            return 0
        return max(1, int(FAILURE_WINDOW_S - (now - bucket[0])))

    # ── tokens ───────────────────────────────────────────────────────────
    def _secret(self) -> bytes:
        secret = str(self._data.get("secret") or "")
        if not secret:
            self.rotate_secret()
            secret = str(self._data.get("secret"))
        return _b64d(secret)

    def make_token(self, *, ttl: int = SESSION_TTL_S) -> str:
        payload = f"{self.username}|{int(time.time())}|{secrets.token_hex(8)}"
        sig = hmac.new(self._secret(), payload.encode("utf-8"), hashlib.sha256).digest()
        return f"{_b64e(payload.encode('utf-8'))}.{_b64e(sig)}"

    def verify_token(self, token: str) -> Optional[str]:
        """Return the token's username when valid and unexpired, else None."""
        try:
            payload_b64, sig_b64 = str(token).split(".", 1)
            payload = _b64d(payload_b64).decode("utf-8")
            expected = hmac.new(self._secret(), payload.encode("utf-8"), hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _b64d(sig_b64)):
                return None
            username, issued, _nonce = payload.split("|", 2)
            if time.time() - int(issued) > SESSION_TTL_S:
                return None
            return username
        except Exception:
            return None
