"""
=============================================================================
InvoiceSystem — Portfolio Edition Authentication Service (Zero Redis)
=============================================================================
Provides:
- Argon2id password hashing and verification (via argon2-cffi)
- Constant-time username verification with dummy-hash timing equalization
- Stateless HMAC-SHA256 signed session tokens using Python standard library
  only (hmac, hashlib, base64, json, time, secrets, threading)
- Configurable session TTL (default 12 hours) enforced via signed `exp` claim
- Bounded, thread-safe in-memory logout revocation set (prunes expired JTIs)
- Bounded, thread-safe in-memory per-IP login rate limiter (prunes expired IPs)

Operational limitation (documented intentionally for Render Free):
- In-memory logout revocation and login rate-limit counters do NOT persist
  across process restarts or across multiple independent worker processes.
  This is mitigated by running a single Uvicorn worker on Render Free,
  clearing the HttpOnly cookie on logout, and enforcing a 12-hour token TTL.
=============================================================================
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import secrets
import threading
import time
from typing import Dict, Optional, Tuple

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from src.config import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "invoice_session"
MAX_REVOKED_TOKENS = 10_000
MAX_RATE_LIMIT_IPS = 10_000

_PASSWORD_HASHER = PasswordHasher()
# Pre-computed dummy hash for timing equalization when username does not match
_DUMMY_ARGON2_HASH = _PASSWORD_HASHER.hash("invoice-system-timing-equalization-dummy")

# Thread-safe, bounded in-memory stores (zero external dependencies)
_AUTH_LOCK = threading.Lock()
_REVOKED_JTIS: Dict[str, float] = {}  # jti -> exp unix timestamp
_LOGIN_ATTEMPTS: Dict[str, Tuple[int, float]] = {}  # client_ip -> (count, expires_at)


class AuthConfigurationError(Exception):
    """Raised when required authentication or session secrets are missing or invalid."""


class SessionStoreError(Exception):
    """Retained for API caller compatibility; unused in stateless signed mode."""


def clear_in_memory_auth_state() -> None:
    """Clear in-memory revocation and rate-limit stores (primarily for unit tests)."""
    with _AUTH_LOCK:
        _REVOKED_JTIS.clear()
        _LOGIN_ATTEMPTS.clear()


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _PASSWORD_HASHER.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against an Argon2id hash without raising."""
    if not plain_password or not password_hash:
        return False
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, plain_password))
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False
    except Exception:
        return False


def _get_session_secret_bytes() -> bytes:
    """Return validated SESSION_SECRET_KEY bytes or fail closed."""
    secret = (settings.SESSION_SECRET_KEY or "").strip()
    if len(secret) < 32 or settings._is_placeholder(secret):
        raise AuthConfigurationError(
            "SESSION_SECRET_KEY is not configured, is a placeholder, or is shorter than 32 characters."
        )
    return secret.encode("utf-8")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def _sign_segment(payload_b64: str, secret_bytes: bytes) -> str:
    sig_bytes = hmac.new(
        secret_bytes,
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return _b64url_encode(sig_bytes)


def _prune_revoked_locked(now: float) -> None:
    """Remove expired JTIs and enforce hard memory bound (caller holds _AUTH_LOCK)."""
    expired = [jti for jti, exp in _REVOKED_JTIS.items() if exp <= now]
    for jti in expired:
        del _REVOKED_JTIS[jti]

    if len(_REVOKED_JTIS) >= MAX_REVOKED_TOKENS:
        # Evict oldest-expiring entries to guarantee bounded memory
        overflow = len(_REVOKED_JTIS) - MAX_REVOKED_TOKENS + 1
        by_exp = sorted(_REVOKED_JTIS.items(), key=lambda item: item[1])
        for jti, _ in by_exp[:overflow]:
            del _REVOKED_JTIS[jti]


def _prune_rate_limits_locked(now: float) -> None:
    """Remove expired IP rate-limit windows and enforce hard memory bound (caller holds _AUTH_LOCK)."""
    expired = [ip for ip, (_, exp) in _LOGIN_ATTEMPTS.items() if exp <= now]
    for ip in expired:
        del _LOGIN_ATTEMPTS[ip]

    if len(_LOGIN_ATTEMPTS) >= MAX_RATE_LIMIT_IPS:
        overflow = len(_LOGIN_ATTEMPTS) - MAX_RATE_LIMIT_IPS + 1
        by_exp = sorted(_LOGIN_ATTEMPTS.items(), key=lambda item: item[1][1])
        for ip, _ in by_exp[:overflow]:
            del _LOGIN_ATTEMPTS[ip]


def _decode_and_verify_token(raw_token: Optional[str]) -> Optional[dict]:
    """
    Verify token structure, HMAC-SHA256 signature, and claim types.
    Returns decoded payload dict or None on any failure.
    Never logs the raw token or signing key.
    """
    if not raw_token or not isinstance(raw_token, str):
        return None

    token = raw_token.strip()
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None

    payload_b64, provided_sig = parts

    try:
        secret_bytes = _get_session_secret_bytes()
    except AuthConfigurationError:
        logger.error("Session validation failed: SESSION_SECRET_KEY is missing or invalid.")
        return None

    expected_sig = _sign_segment(payload_b64, secret_bytes)
    if not hmac.compare_digest(expected_sig, provided_sig):
        return None

    try:
        payload_raw = _b64url_decode(payload_b64)
        payload = json.loads(payload_raw.decode("utf-8"))
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None

    username = payload.get("u")
    iat = payload.get("iat")
    exp = payload.get("exp")
    jti = payload.get("jti")

    if (
        not isinstance(username, str)
        or not username.strip()
        or isinstance(iat, bool)
        or isinstance(exp, bool)
        or not isinstance(iat, (int, float))
        or not isinstance(exp, (int, float))
        or not math.isfinite(iat)
        or not math.isfinite(exp)
        or not isinstance(jti, str)
        or not jti.strip()
        or exp <= iat
    ):
        return None

    return payload


def authenticate_user(username: str, password: str) -> bool:
    """
    Verify single-user administrator credentials safely.
    - Fails closed if APP_ADMIN_USERNAME or APP_ADMIN_PASSWORD_HASH is unconfigured.
    - Uses constant-time username comparison and always runs Argon2id verification
      to prevent timing-based username enumeration.
    - Never logs passwords or hashes.
    """
    expected_username = (settings.APP_ADMIN_USERNAME or "").strip()
    expected_hash = (settings.APP_ADMIN_PASSWORD_HASH or "").strip()

    if not expected_username or not expected_hash:
        logger.error(
            "Authentication attempted but APP_ADMIN_USERNAME or APP_ADMIN_PASSWORD_HASH is not configured."
        )
        verify_password(password or "", _DUMMY_ARGON2_HASH)
        return False

    provided_username = (username or "").strip()
    username_ok = secrets.compare_digest(provided_username, expected_username)

    target_hash = expected_hash if username_ok else _DUMMY_ARGON2_HASH
    password_ok = verify_password(password or "", target_hash)

    return bool(username_ok and password_ok)


def create_session(username: str) -> str:
    """
    Create an HMAC-SHA256 signed session token valid for SESSION_TTL_HOURS (default 12h).
    Payload contains username (`u`), issued-at (`iat`), expiration (`exp`), and unique `jti`.
    """
    secret_bytes = _get_session_secret_bytes()
    now = int(time.time())
    ttl_seconds = max(60, int(settings.SESSION_TTL_HOURS) * 3600)

    payload = {
        "u": username.strip(),
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(16),
    }
    payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_json)
    sig_b64 = _sign_segment(payload_b64, secret_bytes)
    return f"{payload_b64}.{sig_b64}"


def validate_session(raw_token: Optional[str]) -> Optional[str]:
    """
    Validate a signed session token (signature, expiration, and in-memory revocation).
    Returns the authenticated username if valid, or None (fail closed).
    """
    payload = _decode_and_verify_token(raw_token)
    if payload is None:
        return None

    now = time.time()
    if now >= float(payload["exp"]):
        return None
    if float(payload["iat"]) > now + 60:
        return None

    jti = payload["jti"]
    with _AUTH_LOCK:
        _prune_revoked_locked(now)
        if jti in _REVOKED_JTIS:
            return None

    return payload["u"]


def invalidate_session(raw_token: Optional[str]) -> bool:
    """
    Revoke a validly signed session token in the bounded in-memory revocation set.
    Only genuinely signed tokens are recorded so untrusted inputs cannot fill memory.
    Note: in-memory revocation does not survive process restarts.
    """
    payload = _decode_and_verify_token(raw_token)
    if payload is None:
        return False

    now = time.time()
    exp = float(payload["exp"])
    if exp <= now:
        return False

    jti = payload["jti"]
    with _AUTH_LOCK:
        _prune_revoked_locked(now)
        if jti in _REVOKED_JTIS:
            return False
        _REVOKED_JTIS[jti] = exp
        return True


def check_login_rate_limit(client_ip: str) -> Tuple[bool, int]:
    """
    Check whether the client IP is allowed to attempt login using a bounded,
    thread-safe in-memory window. Returns (is_allowed, retry_after_seconds).
    """
    max_attempts = max(1, int(settings.LOGIN_RATE_LIMIT_MAX_ATTEMPTS))
    ip_key = (client_ip or "unknown").strip() or "unknown"
    now = time.time()

    with _AUTH_LOCK:
        _prune_rate_limits_locked(now)
        entry = _LOGIN_ATTEMPTS.get(ip_key)
        if entry is None:
            return True, 0
        count, expires_at = entry
        if expires_at <= now:
            del _LOGIN_ATTEMPTS[ip_key]
            return True, 0
        if count >= max_attempts:
            retry_after = max(1, int(expires_at - now))
            return False, retry_after
        return True, 0


def record_failed_login(client_ip: str) -> None:
    """Increment the failed login attempt counter for the client IP in memory."""
    window_seconds = max(10, int(settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS))
    ip_key = (client_ip or "unknown").strip() or "unknown"
    now = time.time()

    with _AUTH_LOCK:
        _prune_rate_limits_locked(now)
        entry = _LOGIN_ATTEMPTS.get(ip_key)
        if entry is None or entry[1] <= now:
            _LOGIN_ATTEMPTS[ip_key] = (1, now + window_seconds)
        else:
            count, expires_at = entry
            _LOGIN_ATTEMPTS[ip_key] = (count + 1, expires_at)


def reset_login_rate_limit(client_ip: str) -> None:
    """Clear failed login counter for the client IP after a successful login."""
    ip_key = (client_ip or "unknown").strip() or "unknown"
    with _AUTH_LOCK:
        _LOGIN_ATTEMPTS.pop(ip_key, None)
