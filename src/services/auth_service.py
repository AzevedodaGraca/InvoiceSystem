"""
=============================================================================
InvoiceSystem — Single-User Authentication & Session Service (Stage 6.1)
=============================================================================
Provides:
- Argon2id password hashing and verification (via argon2-cffi)
- Constant-time username verification with timing equalization
- Redis-backed opaque session tokens bound via HMAC-SHA256 to SESSION_SECRET_KEY
- Configurable session TTL and immediate server-side logout invalidation
- Redis-backed per-IP login rate limiting
=============================================================================
"""

import hashlib
import hmac
import json
import logging
import secrets
from datetime import datetime
from typing import Optional, Tuple

import redis
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from src.config import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "invoice_session"
SESSION_KEY_PREFIX = "invoice_sys:session:"
LOGIN_RL_KEY_PREFIX = "invoice_sys:login_rl:"

_PASSWORD_HASHER = PasswordHasher()
# Pre-computed dummy hash for timing equalization when username does not match
_DUMMY_ARGON2_HASH = _PASSWORD_HASHER.hash("invoice-system-timing-equalization-dummy")


class AuthConfigurationError(Exception):
    """Raised when required authentication or session secrets are missing or invalid."""
    pass


class SessionStoreError(Exception):
    """Raised when the Redis session store is unavailable."""
    pass


def _get_redis_client() -> redis.Redis:
    """Create a Redis client using the configured broker URL with bounded timeouts."""
    return redis.from_url(
        settings.CELERY_BROKER_URL,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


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
    if len(secret) < 32:
        raise AuthConfigurationError(
            "SESSION_SECRET_KEY is not configured or is shorter than 32 characters."
        )
    return secret.encode("utf-8")


def _hash_session_token(raw_token: str) -> str:
    """Derive a keyed HMAC-SHA256 digest for storing/looking up a session in Redis."""
    secret_bytes = _get_session_secret_bytes()
    return hmac.new(secret_bytes, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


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
        logger.error("Authentication attempted but APP_ADMIN_USERNAME or APP_ADMIN_PASSWORD_HASH is not configured.")
        # Equalize timing even when unconfigured
        verify_password(password or "", _DUMMY_ARGON2_HASH)
        return False

    provided_username = (username or "").strip()
    username_ok = secrets.compare_digest(provided_username, expected_username)

    # Always run Argon2id verification regardless of username match
    target_hash = expected_hash if username_ok else _DUMMY_ARGON2_HASH
    password_ok = verify_password(password or "", target_hash)

    return bool(username_ok and password_ok)


def create_session(username: str) -> str:
    """
    Create a new opaque random session in Redis with configured TTL.
    Returns the raw opaque token to be set in an HttpOnly cookie.
    """
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_session_token(raw_token)
    ttl_seconds = max(60, int(settings.SESSION_TTL_HOURS) * 3600)

    payload = json.dumps(
        {
            "username": username,
            "created_at": datetime.utcnow().isoformat(),
        }
    )

    try:
        client = _get_redis_client()
        client.set(f"{SESSION_KEY_PREFIX}{token_hash}", payload, ex=ttl_seconds)
    except Exception as exc:
        logger.error(f"Failed to persist session in Redis: {type(exc).__name__}")
        raise SessionStoreError("Session store temporarily unavailable.") from exc

    return raw_token


def validate_session(raw_token: Optional[str]) -> Optional[str]:
    """
    Validate an opaque session token against Redis.
    Returns the authenticated username if valid, or None (fail closed).
    """
    if not raw_token or not raw_token.strip():
        return None

    try:
        token_hash = _hash_session_token(raw_token.strip())
    except AuthConfigurationError:
        logger.error("Session validation failed: SESSION_SECRET_KEY is missing or invalid.")
        return None

    try:
        client = _get_redis_client()
        raw_payload = client.get(f"{SESSION_KEY_PREFIX}{token_hash}")
        if not raw_payload:
            return None
        data = json.loads(raw_payload)
        username = data.get("username")
        if not username or not isinstance(username, str):
            return None
        return username
    except Exception as exc:
        logger.error(f"Session validation failed due to Redis error: {type(exc).__name__}")
        return None


def invalidate_session(raw_token: Optional[str]) -> bool:
    """
    Immediately revoke a session in Redis.
    Returns True if a session key was deleted, False otherwise.
    """
    if not raw_token or not raw_token.strip():
        return False

    try:
        token_hash = _hash_session_token(raw_token.strip())
    except AuthConfigurationError:
        return False

    try:
        client = _get_redis_client()
        deleted = client.delete(f"{SESSION_KEY_PREFIX}{token_hash}")
        return bool(deleted and deleted > 0)
    except Exception as exc:
        logger.error(f"Failed to invalidate session in Redis: {type(exc).__name__}")
        return False


def check_login_rate_limit(client_ip: str) -> Tuple[bool, int]:
    """
    Check whether the client IP is allowed to attempt login.
    Returns (is_allowed, retry_after_seconds).
    """
    max_attempts = max(1, int(settings.LOGIN_RATE_LIMIT_MAX_ATTEMPTS))
    window_seconds = max(10, int(settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS))
    key = f"{LOGIN_RL_KEY_PREFIX}{client_ip or 'unknown'}"

    try:
        client = _get_redis_client()
        current = client.get(key)
        if current is not None and int(current) >= max_attempts:
            ttl = client.ttl(key)
            retry_after = ttl if ttl and ttl > 0 else window_seconds
            return False, int(retry_after)
        return True, 0
    except Exception as exc:
        logger.warning(f"Login rate limit check skipped (Redis error): {type(exc).__name__}")
        return True, 0


def record_failed_login(client_ip: str) -> None:
    """Increment failed login attempt counter for the client IP in Redis."""
    window_seconds = max(10, int(settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS))
    key = f"{LOGIN_RL_KEY_PREFIX}{client_ip or 'unknown'}"

    try:
        client = _get_redis_client()
        pipe = client.pipeline()
        pipe.incr(key)
        pipe.expire(key, window_seconds, nx=True)
        pipe.execute()
    except Exception as exc:
        logger.warning(f"Failed to record login rate-limit counter (Redis error): {type(exc).__name__}")


def reset_login_rate_limit(client_ip: str) -> None:
    """Clear failed login counter for the client IP after a successful login."""
    key = f"{LOGIN_RL_KEY_PREFIX}{client_ip or 'unknown'}"

    try:
        client = _get_redis_client()
        client.delete(key)
    except Exception as exc:
        logger.warning(f"Failed to reset login rate-limit counter (Redis error): {type(exc).__name__}")
