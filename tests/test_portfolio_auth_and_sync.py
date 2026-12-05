"""
Portfolio Edition — Phase 3B Automated Test Suite
Covers:
- Zero-Redis HMAC-SHA256 signed sessions (creation, validation, tampering,
  invalid signature, expiration, 12-hour TTL, logout revocation, secret validation)
- Bounded, thread-safe in-memory login rate limiting & revocation memory bounds
- Zero-Redis/Zero-Celery API runtime (/ready, /ops/status, no redis/celery imports)
- Explicit rejection of async_process=true (400), 501 on job retry & stale recovery
- Historical read-only job lookup (GET /api/v1/jobs/{job_id})
- Synchronous invoice upload (success, invalid PDF, oversized PDF, duplicate detection,
  authenticated PDF download without Redis, Supabase Storage cleanup on failure)
"""

from __future__ import annotations

import base64
import json
import sys
import time
import uuid
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.config import Settings, settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import get_db, get_sync_db
from src.main import app, create_app
from src.services import auth_service
from src.services.auth_service import (
    AuthConfigurationError,
    SESSION_COOKIE_NAME,
    check_login_rate_limit,
    clear_in_memory_auth_state,
    create_session,
    hash_password,
    invalidate_session,
    record_failed_login,
    reset_login_rate_limit,
    validate_session,
)
from src.services.storage_service import SupabaseStorageBackend

TEST_SECRET = "a_very_strong_test_session_secret_key_for_portfolio_phase_3b_123456"
TEST_ADMIN_KEY = "test_admin_key_portfolio_phase_3b_987654"
SAMPLE_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


@pytest.fixture(autouse=True)
def _clean_auth_state(monkeypatch):
    clear_in_memory_auth_state()
    monkeypatch.setattr(settings, "SESSION_SECRET_KEY", TEST_SECRET)
    monkeypatch.setattr(settings, "SESSION_TTL_HOURS", 12)
    monkeypatch.setattr(settings, "ADMIN_API_KEY", TEST_ADMIN_KEY)
    monkeypatch.setattr(settings, "APP_ADMIN_USERNAME", "portfolio_admin")
    monkeypatch.setattr(
        settings, "APP_ADMIN_PASSWORD_HASH", hash_password("PortfolioStrongPass!2026")
    )

    # Use NullPool async engine per test to prevent cross-event-loop asyncpg pool reuse
    test_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    test_session_factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )

    async def _override_get_db():
        async with test_session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    prev_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _override_get_db
    yield
    if prev_override is not None:
        app.dependency_overrides[get_db] = prev_override
    else:
        app.dependency_overrides.pop(get_db, None)
    clear_in_memory_auth_state()


def _decode_token_payload(token: str) -> dict:
    payload_b64 = token.split(".")[0]
    padding = "=" * (-len(payload_b64) % 4)
    return json.loads(base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. Authentication — Signed Sessions, Expiration, Revocation, Rate Limiting
# ---------------------------------------------------------------------------


def test_signed_session_creation_validation_and_12_hour_ttl():
    assert Settings(_env_file=None).SESSION_TTL_HOURS == 12
    assert Settings(_env_file=None).SESSION_BACKEND == "signed"
    assert Settings(_env_file=None).ASYNC_PROCESSING_ENABLED is False

    token = create_session("portfolio_admin")
    assert "." in token
    assert TEST_SECRET not in token

    payload = _decode_token_payload(token)
    assert payload["u"] == "portfolio_admin"
    assert isinstance(payload["iat"], int)
    assert isinstance(payload["exp"], int)
    assert payload["exp"] - payload["iat"] == 12 * 3600
    assert isinstance(payload["jti"], str) and len(payload["jti"]) >= 16

    assert validate_session(token) == "portfolio_admin"


def test_signed_session_rejects_invalid_signature_tampered_and_malformed_tokens():
    token = create_session("portfolio_admin")
    payload_b64, sig_b64 = token.split(".")

    # Invalid signature
    bad_sig = ("A" if sig_b64[0] != "A" else "B") + sig_b64[1:]
    assert validate_session(f"{payload_b64}.{bad_sig}") is None

    # Tampered payload (privilege / username modification)
    tampered_payload = _decode_token_payload(token)
    tampered_payload["u"] = "other_admin"
    tampered_b64 = base64.urlsafe_b64encode(
        json.dumps(tampered_payload, separators=(",", ":")).encode("utf-8")
    ).rstrip(b"=").decode("ascii")
    assert validate_session(f"{tampered_b64}.{sig_b64}") is None

    # Malformed tokens
    for bad in ("", "   ", "not-a-token", "a.b.c", ".sig", "payload.", None):
        assert validate_session(bad) is None


def test_signed_session_rejects_expired_token(monkeypatch):
    base_time = 1_800_000_000
    monkeypatch.setattr(auth_service.time, "time", lambda: base_time)
    token = create_session("portfolio_admin")
    assert validate_session(token) == "portfolio_admin"

    # Just before 12h expiry -> still valid
    monkeypatch.setattr(auth_service.time, "time", lambda: base_time + (12 * 3600) - 5)
    assert validate_session(token) == "portfolio_admin"

    # At/after 12h expiry -> rejected
    monkeypatch.setattr(auth_service.time, "time", lambda: base_time + (12 * 3600) + 1)
    assert validate_session(token) is None


def test_signed_session_rejects_boolean_and_non_finite_timestamps():
    now = int(time.time())
    secret_bytes = TEST_SECRET.encode("utf-8")

    def _forge_with_real_secret(raw_json: str) -> str:
        payload_b64 = auth_service._b64url_encode(raw_json.encode("utf-8"))
        sig_b64 = auth_service._sign_segment(payload_b64, secret_bytes)
        return f"{payload_b64}.{sig_b64}"

    # Boolean iat and exp must be rejected even with a valid HMAC signature
    bool_iat = _forge_with_real_secret(
        json.dumps({"u": "portfolio_admin", "iat": True, "exp": now + 3600, "jti": "jti-bool-iat"})
    )
    bool_exp = _forge_with_real_secret(
        json.dumps({"u": "portfolio_admin", "iat": 0, "exp": True, "jti": "jti-bool-exp"})
    )
    assert validate_session(bool_iat) is None
    assert validate_session(bool_exp) is None

    # Non-finite float timestamps (Infinity, -Infinity, NaN) must be rejected
    inf_exp = _forge_with_real_secret(
        f'{{"u":"portfolio_admin","iat":{now},"exp":Infinity,"jti":"jti-inf-exp"}}'
    )
    neg_inf_iat = _forge_with_real_secret(
        f'{{"u":"portfolio_admin","iat":-Infinity,"exp":{now + 3600},"jti":"jti-neginf-iat"}}'
    )
    nan_exp = _forge_with_real_secret(
        f'{{"u":"portfolio_admin","iat":{now},"exp":NaN,"jti":"jti-nan-exp"}}'
    )
    assert validate_session(inf_exp) is None
    assert validate_session(neg_inf_iat) is None
    assert validate_session(nan_exp) is None

    # Valid integer timestamps are accepted
    valid_int = _forge_with_real_secret(
        json.dumps({"u": "portfolio_admin", "iat": now, "exp": now + 3600, "jti": "jti-valid-int"})
    )
    assert validate_session(valid_int) == "portfolio_admin"


def test_sanitize_error_message_hides_internal_details_and_paths():
    from src.api.router import sanitize_error_message

    assert sanitize_error_message(None) is None
    assert sanitize_error_message("") is None

    # Internal OCR details & paths must not leak
    ocr_err = sanitize_error_message("Tesseract OCR failed on /var/app/uploads/secret.pdf (exit 1)")
    assert ocr_err == "Failed to extract text from PDF document."
    assert "/var/app" not in ocr_err

    # Path traversal details sanitized
    trav_err = sanitize_error_message("Path traversal attempt detected: ../../etc/passwd")
    assert trav_err == "Invalid or unauthorized file path."
    assert "/etc/passwd" not in trav_err

    # Generic internal path + multiline traceback stripped and length-bounded
    tb_err = sanitize_error_message(
        "Unexpected error reading /Users/admin/private/config.py\nTraceback (most recent call last):\n  File ..."
    )
    assert tb_err is not None
    assert "/Users/admin" not in tb_err
    assert "Traceback" not in tb_err
    assert "[path]" in tb_err

    # Overlong error truncated safely
    long_err = sanitize_error_message("E" * 350)
    assert long_err is not None
    assert len(long_err) <= 200
    assert long_err.endswith("...")

    # Timeout sanitized cleanly
    assert sanitize_error_message("Soft time limit exceeded") == "Invoice processing timed out."


def test_signed_session_logout_revocation_and_forged_token_ignored():
    token = create_session("portfolio_admin")
    assert validate_session(token) == "portfolio_admin"

    assert invalidate_session(token) is True
    assert validate_session(token) is None
    # Second invalidation returns False (already revoked)
    assert invalidate_session(token) is False

    # Forged tokens must not pollute the revocation store
    before_len = len(auth_service._REVOKED_JTIS)
    assert invalidate_session("forged.token") is False
    assert len(auth_service._REVOKED_JTIS) == before_len


def test_session_secret_validation_fails_closed(monkeypatch):
    for bad_secret in (None, "", "short", "replace_with_at_least_32_random_characters_secret_key"):
        monkeypatch.setattr(settings, "SESSION_SECRET_KEY", bad_secret)
        with pytest.raises(AuthConfigurationError):
            create_session("portfolio_admin")

    # Production config validation also fails closed
    bad_prod = Settings(
        _env_file=None,
        APP_ENV="production",
        APP_ADMIN_USERNAME="admin",
        APP_ADMIN_PASSWORD_HASH=hash_password("ValidPass!123"),
        SESSION_BACKEND="signed",
        SESSION_SECRET_KEY="short",
        ADMIN_API_KEY="valid_admin_api_key_123456",
    )
    with pytest.raises(RuntimeError, match="SESSION_SECRET_KEY"):
        bad_prod.validate_security_config()


def test_in_memory_login_rate_limiting_and_reset(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(auth_service.time, "time", lambda: now)
    monkeypatch.setattr(settings, "LOGIN_RATE_LIMIT_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "LOGIN_RATE_LIMIT_WINDOW_SECONDS", 120)

    ip = "203.0.113.42"
    for _ in range(3):
        allowed, _ = check_login_rate_limit(ip)
        assert allowed is True
        record_failed_login(ip)

    allowed, retry_after = check_login_rate_limit(ip)
    assert allowed is False
    assert 1 <= retry_after <= 120

    # Reset clears block immediately
    reset_login_rate_limit(ip)
    allowed, _ = check_login_rate_limit(ip)
    assert allowed is True


def test_bounded_memory_for_revoked_tokens_and_rate_limit_ips(monkeypatch):
    monkeypatch.setattr(auth_service, "MAX_REVOKED_TOKENS", 5)
    monkeypatch.setattr(auth_service, "MAX_RATE_LIMIT_IPS", 5)

    for i in range(12):
        tok = create_session("portfolio_admin")
        invalidate_session(tok)
        record_failed_login(f"198.51.100.{i}")

    assert len(auth_service._REVOKED_JTIS) <= 5
    assert len(auth_service._LOGIN_ATTEMPTS) <= 5


# ---------------------------------------------------------------------------
# 2. API & Runtime — Zero Redis / Zero Celery
# ---------------------------------------------------------------------------


def test_no_redis_or_celery_imported_by_portfolio_runtime():
    """Confirm core runtime modules do not depend on redis or celery."""
    import inspect
    import src.api.router as router_mod
    import src.main as main_mod
    import src.services.auth_service as auth_mod
    import src.services.ops_service as ops_mod

    for mod in (router_mod, main_mod, auth_mod, ops_mod):
        source = inspect.getsource(mod)
        assert "import redis" not in source
        assert "from redis" not in source
        assert "import celery" not in source
        assert "from celery" not in source
        assert "src.worker" not in source


def test_ready_and_ops_status_succeed_without_redis(tmp_path):
    cfg = Settings(
        _env_file=None,
        APP_ENV="development",
        STORAGE_BACKEND="local",
        UPLOAD_DIR=str(tmp_path),
        ADMIN_API_KEY=TEST_ADMIN_KEY,
        SESSION_SECRET_KEY=TEST_SECRET,
    )
    portfolio_app = create_app(cfg)
    client = TestClient(portfolio_app)

    res = client.get("/ready")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ready"
    assert body["checks"] == {"database": "ok", "storage": "ok"}
    assert "redis" not in body["checks"]

    ops_res = client.get("/api/v1/ops/status", headers={"X-Admin-Key": TEST_ADMIN_KEY})
    assert ops_res.status_code == 200
    ops_body = ops_res.json()
    assert ops_body["mode"] == "synchronous"
    assert ops_body["checks"]["database"] == "ok"
    assert ops_body["checks"]["storage"] == "ok"
    assert "redis" not in ops_body["checks"]
    assert "celery_worker" not in ops_body["checks"]


def test_async_upload_rejected_and_job_retry_recovery_return_501():
    client = TestClient(app)
    token = create_session("portfolio_admin")
    client.cookies.set(SESSION_COOKIE_NAME, token)

    # async_process=true must be explicitly rejected (400), never silently run sync
    res_async = client.post(
        "/api/v1/upload-invoice?async_process=true",
        files={"file": ("test.pdf", SAMPLE_PDF, "application/pdf")},
    )
    assert res_async.status_code == 400
    assert "synchronous" in res_async.json()["detail"].lower()

    # Job retry -> 501 Not Implemented
    random_job_id = str(uuid.uuid4())
    res_retry = client.post(f"/api/v1/jobs/{random_job_id}/retry")
    assert res_retry.status_code == 501

    # Stale job recovery -> 501 Not Implemented (when authenticated)
    res_recover = client.post(
        "/api/v1/jobs/recover-stale",
        headers={"X-Admin-Key": TEST_ADMIN_KEY},
    )
    assert res_recover.status_code == 501

    # Stale job recovery without auth -> still 403 fail-closed
    unauth_client = TestClient(app)
    res_unauth = unauth_client.post("/api/v1/jobs/recover-stale")
    assert res_unauth.status_code == 403


def test_historical_job_lookup_remains_functional_read_only():
    client = TestClient(app)
    token = create_session("portfolio_admin")
    client.cookies.set(SESSION_COOKIE_NAME, token)

    inv_id = uuid.uuid4()
    job_id = uuid.uuid4()
    with get_sync_db() as db:
        inv = Invoice(
            id=inv_id,
            company_name="Portfolio History BV",
            invoice_number=f"HIST-{uuid.uuid4().hex[:6]}",
            original_filename="history.pdf",
            stored_filename=f"{uuid.uuid4()}.pdf",
            file_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        )
        db.add(inv)
        db.flush()
        job = Job(id=job_id, status=JobStatus.COMPLETED, retry_count=0, invoice_id=inv_id)
        db.add(job)
        db.commit()

    try:
        res = client.get(f"/api/v1/jobs/{job_id}")
        assert res.status_code == 200
        data = res.json()
        assert data["id"] == str(job_id)
        assert data["status"] == "COMPLETED"
    finally:
        with get_sync_db() as db:
            db.query(Job).filter(Job.id == job_id).delete()
            db.query(Invoice).filter(Invoice.id == inv_id).delete()
            db.commit()


# ---------------------------------------------------------------------------
# 3. Invoice Processing — Sync Upload, Validation, Dedup, Private Download & Cleanup
# ---------------------------------------------------------------------------


def test_sync_upload_validation_dedup_and_authenticated_pdf_download(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    client = TestClient(app)

    # 1. Login via real /api/v1/auth/login endpoint (zero Redis)
    login_res = client.post(
        "/api/v1/auth/login",
        json={"username": "portfolio_admin", "password": "PortfolioStrongPass!2026"},
    )
    assert login_res.status_code == 200
    assert SESSION_COOKIE_NAME in login_res.cookies

    # 2. Invalid PDF signature rejected (400)
    bad_pdf_res = client.post(
        "/api/v1/upload-invoice?async_process=false",
        files={"file": ("fake.pdf", b"NOT_A_PDF_CONTENT", "application/pdf")},
    )
    assert bad_pdf_res.status_code == 400

    # 3. Oversized PDF rejected (413)
    oversized = b"%PDF-1.4\n" + (b"0" * (10 * 1024 * 1024 + 64))
    big_res = client.post(
        "/api/v1/upload-invoice?async_process=false",
        files={"file": ("huge.pdf", oversized, "application/pdf")},
    )
    assert big_res.status_code == 413

    # 4. Valid synchronous upload succeeds (201)
    unique_pdf = b"%PDF-1.4\n% " + uuid.uuid4().hex.encode() + b"\n%%EOF\n"
    inv_num = f"PORT-{uuid.uuid4().hex[:8]}"
    created_id = None

    try:
        with patch(
            "src.api.router.OCRService.extract_invoice_text",
            return_value=(
                f"Portfolio Supplier BV\nInvoice: {inv_num}\nTotal: 99.50 EUR",
                False,
                {
                    "company_name": "Portfolio Supplier BV",
                    "invoice_number": inv_num,
                    "vat_number": "NL123456789B01",
                    "total_amount": "99.50",
                    "currency": "EUR",
                },
            ),
        ):
            ok_res = client.post(
                "/api/v1/upload-invoice?async_process=false",
                files={"file": ("invoice.pdf", unique_pdf, "application/pdf")},
            )
            assert ok_res.status_code == 201
            created_id = ok_res.json()["invoice"]["id"]

            # 5. Exact duplicate upload rejected (409)
            dup_res = client.post(
                "/api/v1/upload-invoice?async_process=false",
                files={"file": ("invoice.pdf", unique_pdf, "application/pdf")},
            )
            assert dup_res.status_code == 409

        # 6. Authenticated PDF download works without Redis
        dl_res = client.get(f"/api/v1/invoice/{created_id}/pdf")
        assert dl_res.status_code == 200
        assert dl_res.headers["content-type"] == "application/pdf"
        assert dl_res.content == unique_pdf

        # Unauthenticated download still rejected (401) when real auth dependency is active
        from src.api.router import require_authenticated_user

        prev_auth_override = app.dependency_overrides.pop(require_authenticated_user, None)
        try:
            unauth_client = TestClient(app)
            assert unauth_client.get(f"/api/v1/invoice/{created_id}/pdf").status_code == 401
            # And valid signed cookie works with real auth dependency
            auth_client = TestClient(app)
            auth_client.cookies.set(SESSION_COOKIE_NAME, login_res.cookies[SESSION_COOKIE_NAME])
            assert auth_client.get(f"/api/v1/invoice/{created_id}/pdf").status_code == 200
        finally:
            if prev_auth_override is not None:
                app.dependency_overrides[require_authenticated_user] = prev_auth_override
    finally:
        if created_id:
            with get_sync_db() as db:
                db.query(Invoice).filter(Invoice.id == uuid.UUID(created_id)).delete()
                db.commit()


def test_supabase_storage_cleanup_after_ocr_failure_in_sync_upload():
    uploaded = []
    deleted = []

    def handler(request: httpx.Request) -> httpx.Response:
        obj = request.url.path.rsplit("/", 1)[-1]
        if request.method == "POST":
            uploaded.append(obj)
            return httpx.Response(200, json={"Key": f"invoices/{obj}"})
        if request.method == "DELETE":
            deleted.append(obj)
            return httpx.Response(200, json={"message": "deleted"})
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    fake_supabase = SupabaseStorageBackend(
        supabase_url="https://demo.supabase.co",
        service_role_key="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.test_key_1234567890",
        bucket="invoices",
        client=http_client,
    )

    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_NAME, create_session("portfolio_admin"))
    unique_pdf = b"%PDF-1.4\n% " + uuid.uuid4().hex.encode() + b"\n%%EOF\n"

    with patch("src.api.router.get_storage_service", return_value=fake_supabase), patch(
        "src.api.router.OCRService.extract_invoice_text",
        side_effect=RuntimeError("simulated OCR failure"),
    ):
        res = client.post(
            "/api/v1/upload-invoice?async_process=false",
            files={"file": ("broken.pdf", unique_pdf, "application/pdf")},
        )

    http_client.close()
    assert res.status_code == 500
    assert len(uploaded) == 1
    assert deleted == uploaded
