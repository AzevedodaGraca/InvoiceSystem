"""
Automated tests for Portfolio Edition — Phase 2:
- StorageService abstraction (LocalStorageBackend & SupabaseStorageBackend)
- Path traversal protection & secret redaction
- PostgreSQL / Supabase connection pool & SSL configuration
- Compatibility with OCRService and FastAPI download/upload flows

All Supabase Storage HTTP interactions are mocked locally via httpx.MockTransport;
no real network requests or Supabase resources are ever created.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from unittest.mock import patch

import httpx
import pytest

from src.config import Settings
from src.database.session import (
    build_async_connect_args,
    build_engine_kwargs,
    build_sync_connect_args,
)
from src.services.ocr_service import OCRService
from src.services.pdf_service import PDFServiceError
from src.services.storage_service import (
    InvalidStorageFilenameError,
    LocalStorageBackend,
    StorageConfigurationError,
    StorageError,
    StorageNotFoundError,
    SupabaseStorageBackend,
    get_storage_service,
    validate_storage_filename,
)

FAKE_SUPABASE_URL = "https://demo-project.supabase.co"
FAKE_SERVICE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.super_secret_service_role_key_1234567890"
FAKE_BUCKET = "invoices-private"
SAMPLE_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def _make_settings(**overrides) -> Settings:
    """Build an isolated Settings instance without reading local .env."""
    defaults = {
        "APP_ENV": "development",
        "STORAGE_BACKEND": "local",
        "SUPABASE_URL": None,
        "SUPABASE_SERVICE_ROLE_KEY": None,
        "SUPABASE_STORAGE_BUCKET": "invoices",
        "DB_POOL_SIZE": 10,
        "DB_MAX_OVERFLOW": 20,
        "DB_SSL_MODE": None,
        "DB_STATEMENT_CACHE_SIZE": None,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


# ---------------------------------------------------------------------------
# 1. Default selection & local storage backend
# ---------------------------------------------------------------------------


def test_default_storage_backend_is_local_without_supabase_credentials(tmp_path):
    cfg = _make_settings(UPLOAD_DIR=str(tmp_path))
    storage = get_storage_service(cfg)

    assert isinstance(storage, LocalStorageBackend)
    assert storage.backend_name == "local"
    assert storage.base_dir == os.path.abspath(str(tmp_path))


def test_local_storage_save_read_exists_delete_and_health(tmp_path):
    storage = LocalStorageBackend(str(tmp_path))
    filename = f"{uuid.uuid4()}.pdf"

    ok, msg = storage.health_check()
    assert ok is True
    assert "writable" in msg

    assert storage.exists(filename) is False
    saved = storage.save(filename, SAMPLE_PDF)
    assert saved == filename
    assert storage.exists(filename) is True
    assert storage.get_local_path(filename) == os.path.join(os.path.abspath(str(tmp_path)), filename)
    assert storage.read(filename) == SAMPLE_PDF

    assert storage.delete(filename) is True
    assert storage.exists(filename) is False
    assert storage.delete(filename) is False

    with pytest.raises(StorageNotFoundError):
        storage.read(filename)


def test_local_storage_save_from_path_atomic(tmp_path):
    storage = LocalStorageBackend(str(tmp_path / "uploads"))
    src_file = tmp_path / "source.pdf"
    src_file.write_bytes(SAMPLE_PDF)

    filename = "invoice-atomic.pdf"
    storage.save_from_path(filename, str(src_file))
    assert storage.read(filename) == SAMPLE_PDF


# ---------------------------------------------------------------------------
# 2. Path traversal prevention across both backends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "../secret.pdf",
        "..\\secret.pdf",
        "sub/dir.pdf",
        "sub\\dir.pdf",
        "/etc/passwd",
        "invoice..pdf",
        "bad\x00name.pdf",
        ".",
        "..",
    ],
)
def test_path_traversal_rejected_on_all_backends(tmp_path, bad_name):
    with pytest.raises(InvalidStorageFilenameError):
        validate_storage_filename(bad_name)

    local = LocalStorageBackend(str(tmp_path))
    with pytest.raises(InvalidStorageFilenameError):
        local.save(bad_name, SAMPLE_PDF)
    with pytest.raises(InvalidStorageFilenameError):
        local.read(bad_name)
    with pytest.raises(InvalidStorageFilenameError):
        local.delete(bad_name)
    with pytest.raises(InvalidStorageFilenameError):
        local.exists(bad_name)

    supa = SupabaseStorageBackend(FAKE_SUPABASE_URL, FAKE_SERVICE_KEY, FAKE_BUCKET)
    with pytest.raises(InvalidStorageFilenameError):
        supa.save(bad_name, SAMPLE_PDF)
    with pytest.raises(InvalidStorageFilenameError):
        supa.read(bad_name)
    with pytest.raises(InvalidStorageFilenameError):
        supa.delete(bad_name)
    with pytest.raises(InvalidStorageFilenameError):
        supa.exists(bad_name)


# ---------------------------------------------------------------------------
# 3. Supabase backend selection & configuration validation
# ---------------------------------------------------------------------------


def test_supabase_storage_selection_when_configured():
    cfg = _make_settings(
        STORAGE_BACKEND="supabase",
        SUPABASE_URL=FAKE_SUPABASE_URL,
        SUPABASE_SERVICE_ROLE_KEY=FAKE_SERVICE_KEY,
        SUPABASE_STORAGE_BUCKET=FAKE_BUCKET,
    )
    storage = get_storage_service(cfg)

    assert isinstance(storage, SupabaseStorageBackend)
    assert storage.backend_name == "supabase"
    assert storage.bucket == FAKE_BUCKET
    assert storage.get_local_path("sample.pdf") is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"STORAGE_BACKEND": "invalid_backend"},
        {
            "STORAGE_BACKEND": "supabase",
            "SUPABASE_URL": None,
            "SUPABASE_SERVICE_ROLE_KEY": FAKE_SERVICE_KEY,
            "SUPABASE_STORAGE_BUCKET": FAKE_BUCKET,
        },
        {
            "STORAGE_BACKEND": "supabase",
            "SUPABASE_URL": "http://insecure.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": FAKE_SERVICE_KEY,
            "SUPABASE_STORAGE_BUCKET": FAKE_BUCKET,
        },
        {
            "STORAGE_BACKEND": "supabase",
            "SUPABASE_URL": FAKE_SUPABASE_URL,
            "SUPABASE_SERVICE_ROLE_KEY": None,
            "SUPABASE_STORAGE_BUCKET": FAKE_BUCKET,
        },
        {
            "STORAGE_BACKEND": "supabase",
            "SUPABASE_URL": FAKE_SUPABASE_URL,
            "SUPABASE_SERVICE_ROLE_KEY": "replace_with_supabase_service_role_key",
            "SUPABASE_STORAGE_BUCKET": FAKE_BUCKET,
        },
        {
            "STORAGE_BACKEND": "supabase",
            "SUPABASE_URL": FAKE_SUPABASE_URL,
            "SUPABASE_SERVICE_ROLE_KEY": FAKE_SERVICE_KEY,
            "SUPABASE_STORAGE_BUCKET": "../bad-bucket",
        },
    ],
)
def test_missing_or_invalid_supabase_config_fails_closed_without_leaking_secrets(overrides):
    cfg = _make_settings(**overrides)
    with pytest.raises(StorageConfigurationError) as exc_info:
        get_storage_service(cfg)

    err_msg = str(exc_info.value)
    assert FAKE_SERVICE_KEY not in err_msg


# ---------------------------------------------------------------------------
# 4. Supabase Storage mocked HTTP operations (upload, download, delete, exists, health)
# ---------------------------------------------------------------------------


def test_supabase_upload_download_exists_delete_and_health_mocked():
    recorded_requests = []
    bucket_store = {}

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append(request)
        # Verify private API auth headers are always sent and public URLs are never used
        assert "/object/public/" not in str(request.url)
        assert request.headers.get("Authorization") == f"Bearer {FAKE_SERVICE_KEY}"
        assert request.headers.get("apikey") == FAKE_SERVICE_KEY

        path = request.url.path
        if request.method == "GET" and path == f"/storage/v1/bucket/{FAKE_BUCKET}":
            return httpx.Response(200, json={"id": FAKE_BUCKET, "public": False})

        prefix = f"/storage/v1/object/{FAKE_BUCKET}/"
        assert path.startswith(prefix)
        obj_name = path[len(prefix):]

        if request.method == "POST":
            assert request.headers.get("Content-Type") == "application/pdf"
            assert request.headers.get("x-upsert") == "false"
            bucket_store[obj_name] = request.content
            return httpx.Response(200, json={"Key": f"{FAKE_BUCKET}/{obj_name}"})

        if request.method == "HEAD":
            return httpx.Response(200 if obj_name in bucket_store else 404)

        if request.method == "GET":
            if obj_name not in bucket_store:
                return httpx.Response(404, json={"statusCode": "404", "error": "not_found"})
            return httpx.Response(
                200,
                content=bucket_store[obj_name],
                headers={"Content-Type": "application/pdf"},
            )

        if request.method == "DELETE":
            if obj_name not in bucket_store:
                return httpx.Response(404, json={"statusCode": "404", "error": "not_found"})
            del bucket_store[obj_name]
            return httpx.Response(200, json={"message": "Successfully deleted"})

        return httpx.Response(405)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    storage = SupabaseStorageBackend(
        supabase_url=FAKE_SUPABASE_URL,
        service_role_key=FAKE_SERVICE_KEY,
        bucket=FAKE_BUCKET,
        timeout_seconds=5.0,
        client=client,
    )

    filename = f"{uuid.uuid4()}.pdf"

    ok, msg = storage.health_check()
    assert ok is True
    assert "reachable" in msg

    assert storage.exists(filename) is False
    assert storage.save(filename, SAMPLE_PDF) == filename
    assert storage.exists(filename) is True
    assert storage.read(filename) == SAMPLE_PDF
    assert storage.delete(filename) is True
    assert storage.exists(filename) is False
    assert storage.delete(filename) is False

    with pytest.raises(StorageNotFoundError):
        storage.read(filename)

    client.close()


# ---------------------------------------------------------------------------
# 5. Supabase HTTP errors, timeouts, and zero secret/PDF leakage
# ---------------------------------------------------------------------------


def test_supabase_http_errors_and_timeouts_never_leak_service_key_or_pdf_bytes(caplog):
    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            text=f"Internal failure echoing secret={FAKE_SERVICE_KEY}",
        )

    client = httpx.Client(transport=httpx.MockTransport(error_handler))
    storage = SupabaseStorageBackend(
        supabase_url=FAKE_SUPABASE_URL,
        service_role_key=FAKE_SERVICE_KEY,
        bucket=FAKE_BUCKET,
        timeout_seconds=2.0,
        client=client,
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StorageError) as save_exc:
            storage.save("error-case.pdf", SAMPLE_PDF)
        with pytest.raises(StorageError) as read_exc:
            storage.read("error-case.pdf")
        with pytest.raises(StorageError) as del_exc:
            storage.delete("error-case.pdf")
        ok, health_msg = storage.health_check()

    client.close()

    assert ok is False
    combined = " ".join(
        [str(save_exc.value), str(read_exc.value), str(del_exc.value), health_msg, caplog.text]
    )
    assert FAKE_SERVICE_KEY not in combined
    assert "%PDF-1.4" not in combined


def test_supabase_timeout_handled_cleanly_without_secret_leak(caplog):
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"Timed out with key {FAKE_SERVICE_KEY}")

    client = httpx.Client(transport=httpx.MockTransport(timeout_handler))
    storage = SupabaseStorageBackend(
        supabase_url=FAKE_SUPABASE_URL,
        service_role_key=FAKE_SERVICE_KEY,
        bucket=FAKE_BUCKET,
        timeout_seconds=1.5,
        client=client,
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StorageError) as exc_info:
            storage.save("timeout.pdf", SAMPLE_PDF)

    client.close()

    assert "timed out" in str(exc_info.value).lower()
    assert FAKE_SERVICE_KEY not in str(exc_info.value)
    assert FAKE_SERVICE_KEY not in caplog.text


@pytest.mark.parametrize(
    "status_code,payload",
    [
        (404, {"statusCode": "404", "error": "not_found", "message": "Object not found"}),
        (400, {"error": "not_found", "message": "Object not found"}),
        (400, {"statusCode": "404", "message": "The resource was not found"}),
    ],
)
def test_supabase_delete_returns_false_on_404_or_400_not_found(status_code, payload):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        return httpx.Response(status_code, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    storage = SupabaseStorageBackend(
        supabase_url=FAKE_SUPABASE_URL,
        service_role_key=FAKE_SERVICE_KEY,
        bucket=FAKE_BUCKET,
        timeout_seconds=5.0,
        client=client,
    )

    assert storage.delete("missing.pdf") is False
    client.close()


def test_supabase_delete_raises_storage_error_on_other_http_400_without_leaking_key(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        return httpx.Response(
            400,
            json={
                "statusCode": "400",
                "error": "invalid_request",
                "message": f"Bad request echoing {FAKE_SERVICE_KEY}",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    storage = SupabaseStorageBackend(
        supabase_url=FAKE_SUPABASE_URL,
        service_role_key=FAKE_SERVICE_KEY,
        bucket=FAKE_BUCKET,
        timeout_seconds=5.0,
        client=client,
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StorageError) as exc_info:
            storage.delete("bad-request.pdf")

    client.close()
    assert "HTTP 400" in str(exc_info.value)
    assert FAKE_SERVICE_KEY not in str(exc_info.value)
    assert FAKE_SERVICE_KEY not in caplog.text


# ---------------------------------------------------------------------------
# 6. PostgreSQL / Supabase pool & SSL configuration builders
# ---------------------------------------------------------------------------


def test_db_engine_defaults_preserve_local_non_ssl_postgres():
    cfg = _make_settings()
    async_kwargs = build_engine_kwargs(cfg, is_async=True)
    sync_kwargs = build_engine_kwargs(cfg, is_async=False)

    assert async_kwargs["pool_size"] == 10
    assert async_kwargs["max_overflow"] == 20
    assert async_kwargs["pool_pre_ping"] is True
    assert "connect_args" not in async_kwargs

    assert sync_kwargs["pool_size"] == 10
    assert sync_kwargs["max_overflow"] == 20
    assert "connect_args" not in sync_kwargs


def test_db_engine_supabase_pool_and_ssl_configuration():
    cfg = _make_settings(
        DB_POOL_SIZE=3,
        DB_MAX_OVERFLOW=5,
        DB_SSL_MODE="require",
        DB_STATEMENT_CACHE_SIZE=0,
    )
    async_args = build_async_connect_args(cfg)
    sync_args = build_sync_connect_args(cfg)
    async_kwargs = build_engine_kwargs(cfg, is_async=True)
    sync_kwargs = build_engine_kwargs(cfg, is_async=False)

    assert async_args == {"ssl": "require", "statement_cache_size": 0}
    assert sync_args == {"sslmode": "require"}

    assert async_kwargs["pool_size"] == 3
    assert async_kwargs["max_overflow"] == 5
    assert async_kwargs["connect_args"] == {"ssl": "require", "statement_cache_size": 0}

    assert sync_kwargs["pool_size"] == 3
    assert sync_kwargs["max_overflow"] == 5
    assert sync_kwargs["connect_args"] == {"sslmode": "require"}


def test_db_engine_rejects_invalid_ssl_mode():
    cfg = _make_settings(DB_SSL_MODE="bogus-mode")
    with pytest.raises(ValueError, match="Invalid DB_SSL_MODE"):
        build_async_connect_args(cfg)
    with pytest.raises(ValueError, match="Invalid DB_SSL_MODE"):
        build_sync_connect_args(cfg)


# ---------------------------------------------------------------------------
# 7. Compatibility with OCRService (local & remote temp file cleanup)
# ---------------------------------------------------------------------------


def test_ocr_service_with_supabase_backend_cleans_up_temp_file_on_success_and_error():
    filename = "remote-invoice.pdf"
    captured_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith(filename):
            return httpx.Response(200, content=SAMPLE_PDF)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    storage = SupabaseStorageBackend(
        supabase_url=FAKE_SUPABASE_URL,
        service_role_key=FAKE_SERVICE_KEY,
        bucket=FAKE_BUCKET,
        client=client,
    )

    def fake_extract_success(path: str):
        captured_paths.append(path)
        assert os.path.isfile(path)
        with open(path, "rb") as f:
            assert f.read() == SAMPLE_PDF
        return ("ACME Corp\nInvoice Number: INV-2026-001\nTotal: 120.00 EUR", False)

    with patch("src.services.ocr_service.PDFService.extract_text", side_effect=fake_extract_success):
        text, ocr_used, parsed = asyncio.run(
            OCRService.extract_invoice_text(filename, storage=storage)
        )

    assert "INV-2026-001" in text
    assert ocr_used is False
    assert isinstance(parsed, dict)
    assert len(captured_paths) == 1
    # Temp file must be deleted after extraction
    assert not os.path.exists(captured_paths[0])

    # Now verify temp file is also deleted if PDFService raises an error
    def fake_extract_failure(path: str):
        captured_paths.append(path)
        assert os.path.isfile(path)
        raise PDFServiceError("corrupted pdf")

    with patch("src.services.ocr_service.PDFService.extract_text", side_effect=fake_extract_failure):
        with pytest.raises(PDFServiceError):
            asyncio.run(OCRService.extract_invoice_text(filename, storage=storage))

    assert len(captured_paths) == 2
    assert not os.path.exists(captured_paths[1])
    client.close()


def test_ocr_service_with_local_storage_backend(tmp_path):
    storage = LocalStorageBackend(str(tmp_path))
    filename = "local-invoice.pdf"
    storage.save(filename, SAMPLE_PDF)

    with patch(
        "src.services.ocr_service.PDFService.extract_text",
        return_value=("Local Supplier\nInvoice #LOC-42\nTotal: 50.00", False),
    ) as mock_extract:
        text, ocr_used, parsed = asyncio.run(
            OCRService.extract_invoice_text(filename, storage=storage)
        )

    assert "LOC-42" in text
    assert ocr_used is False
    assert isinstance(parsed, dict)
    mock_extract.assert_called_once_with(os.path.join(os.path.abspath(str(tmp_path)), filename))
    # Local file remains intact
    assert storage.exists(filename) is True
