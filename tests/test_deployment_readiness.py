import io
import json
import os
import ssl
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.backup_encrypt import (
    BackupEncryptionError,
    decrypt_and_verify_archive,
    encrypt_backup_set,
    validate_age_recipient,
)
from scripts.smoke_test import run_smoke_test
from src.config import Settings
from src.services.auth_service import hash_password
from tests.test_backup_reliability import _make_valid_managed_backup

VALID_AGE_RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"


class _FakeHTTPResponse:
    def __init__(self, status: int, body: dict, headers: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")
        self.headers = headers

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestStage65BDeploymentReadiness(unittest.TestCase):
    """
    Stage 6.5B — Deployment Preparation Automated Tests:
    1. Production configuration validation (Argon2id format, placeholders, Compose '$' corruption).
    2. `age` backup encryption & decrypt-verify workflow (mocked `age` CLI on isolated temp dirs).
    3. Post-deployment HTTPS smoke test flow, TLS/network failures, and zero secret leakage.
    """

    # -------------------------------------------------------------------------
    # 1. Production Configuration Validation
    # -------------------------------------------------------------------------

    def test_01_valid_production_config_passes(self):
        cfg = Settings(
            APP_ENV="production",
            APP_ADMIN_USERNAME="owner_admin",
            APP_ADMIN_PASSWORD_HASH=hash_password("SuperSecure!Prod2026"),
            SESSION_SECRET_KEY="x" * 48,
            ADMIN_API_KEY="a" * 32,
            SESSION_TTL_HOURS=24,
        )
        cfg.validate_security_config()

    def test_02_production_config_rejects_compose_interpolated_argon2_hash_and_placeholders(self):
        # Simulated Docker Compose unquoted '$' interpolation corruption:
        corrupted_hash = "=19=65536,t=3,p=4"
        cfg_bad_hash = Settings(
            APP_ENV="production",
            APP_ADMIN_USERNAME="admin",
            APP_ADMIN_PASSWORD_HASH=corrupted_hash,
            SESSION_SECRET_KEY="x" * 48,
            ADMIN_API_KEY="a" * 32,
        )
        with self.assertRaises(RuntimeError) as ctx:
            cfg_bad_hash.validate_security_config()
        msg = str(ctx.exception)
        self.assertIn("APP_ADMIN_PASSWORD_HASH", msg)
        self.assertIn("single quotes", msg)
        # Never leak raw secret values in error messages
        self.assertNotIn(corrupted_hash, msg)

        # Reject placeholder values for SESSION_SECRET_KEY and ADMIN_API_KEY
        cfg_placeholders = Settings(
            APP_ENV="production",
            APP_ADMIN_USERNAME="admin",
            APP_ADMIN_PASSWORD_HASH=hash_password("ValidPass!2026"),
            SESSION_SECRET_KEY="replace_with_at_least_32_random_characters_secret_key",
            ADMIN_API_KEY="replace_with_new_random_admin_api_key",
        )
        with self.assertRaises(RuntimeError) as ctx2:
            cfg_placeholders.validate_security_config()
        msg2 = str(ctx2.exception)
        self.assertIn("SESSION_SECRET_KEY", msg2)
        self.assertIn("ADMIN_API_KEY", msg2)
        self.assertNotIn("replace_with_at_least_32", msg2)

    def test_03_development_mode_does_not_fail_startup_validation(self):
        dev_cfg = Settings(
            APP_ENV="development",
            APP_ADMIN_USERNAME="",
            APP_ADMIN_PASSWORD_HASH="",
            SESSION_SECRET_KEY="",
            ADMIN_API_KEY="",
        )
        dev_cfg.validate_security_config()

    # -------------------------------------------------------------------------
    # 2. Encrypted Offsite Backup (`age`) Tests
    # -------------------------------------------------------------------------

    def test_04_encrypt_and_decrypt_verify_backup_set_with_mocked_age(self):
        with tempfile.TemporaryDirectory(prefix="invoicesystem_enc_test_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            backup_root = tmp_root / "backups"
            backup_root.mkdir()
            bdir = _make_valid_managed_backup(backup_root, "invoicesystem_backup_20261205_100000")

            # Fake `age` command: XOR-reversible transform for testing without requiring `age` binary
            def fake_age_run(cmd, capture_output=True, text=True):
                out_idx = cmd.index("-o") + 1
                out_path = Path(cmd[out_idx])
                in_path = Path(cmd[-1])
                raw = in_path.read_bytes()
                transformed = bytes(b ^ 0x5A for b in raw)
                out_path.write_bytes(transformed)
                return MagicMock(returncode=0, stderr="")

            with patch("scripts.backup_encrypt.shutil.which", return_value="/usr/bin/age"), \
                 patch("scripts.backup_encrypt.subprocess.run", side_effect=fake_age_run):
                enc_path = encrypt_backup_set(bdir, recipient=VALID_AGE_RECIPIENT)

            self.assertTrue(enc_path.is_file())
            self.assertTrue(enc_path.with_name(f"{enc_path.name}.sha256").is_file())
            # Original Stage 6.2 backup set remains completely intact
            self.assertTrue((bdir / "manifest.json").is_file())

            # External identity file (outside backups/)
            identity_file = tmp_root / "external_age_key.txt"
            identity_file.write_text("AGE-SECRET-KEY-TEST", encoding="utf-8")

            with patch("scripts.backup_encrypt.shutil.which", return_value="/usr/bin/age"), \
                 patch("scripts.backup_encrypt.subprocess.run", side_effect=fake_age_run):
                verified_id = decrypt_and_verify_archive(enc_path, identity_file)
            self.assertEqual(verified_id, "invoicesystem_backup_20261205_100000")

            # Corrupt encrypted file -> SHA-256 sidecar detects tampering
            enc_path.write_bytes(b"corrupted-ciphertext")
            with patch("scripts.backup_encrypt.shutil.which", return_value="/usr/bin/age"):
                with self.assertRaises(BackupEncryptionError) as err:
                    decrypt_and_verify_archive(enc_path, identity_file)
            self.assertIn("SHA-256 mismatch", str(err.exception))

    def test_05_backup_encrypt_rejects_missing_age_bad_key_and_incomplete_backup(self):
        with tempfile.TemporaryDirectory(prefix="invoicesystem_enc_err_") as tmp_dir:
            backup_root = Path(tmp_dir) / "backups"
            backup_root.mkdir()
            inc_dir = _make_valid_managed_backup(
                backup_root,
                "invoicesystem_backup_20261205_110000",
                status="INCOMPLETE",
            )

            # Missing `age` binary
            with patch("scripts.backup_encrypt.shutil.which", return_value=None):
                with self.assertRaises(BackupEncryptionError) as e1:
                    encrypt_backup_set(inc_dir, recipient=VALID_AGE_RECIPIENT)
            self.assertIn("age", str(e1.exception))

            # Invalid recipient format
            with self.assertRaises(BackupEncryptionError):
                validate_age_recipient("not-an-age-key")

            # Incomplete backup set refused
            with patch("scripts.backup_encrypt.shutil.which", return_value="/usr/bin/age"):
                with self.assertRaises(BackupEncryptionError) as e2:
                    encrypt_backup_set(inc_dir, recipient=VALID_AGE_RECIPIENT)
            self.assertIn("incomplete or invalid", str(e2.exception))

    # -------------------------------------------------------------------------
    # 3. Post-Deployment HTTPS Smoke Test
    # -------------------------------------------------------------------------

    def test_06_smoke_test_full_https_flow_and_no_secret_leakage(self):
        sec_headers = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Content-Security-Policy": "default-src 'self'",
            "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        }
        state = {"logged_in": False}

        class FakeOpener:
            def open(self, req, timeout=10.0):
                url = req.full_url
                method = req.get_method()
                if url.endswith("/health"):
                    return _FakeHTTPResponse(200, {"status": "ok"}, sec_headers)
                if url.endswith("/ready"):
                    return _FakeHTTPResponse(200, {"status": "ready"}, sec_headers)
                if url.endswith("/api/v1/invoices"):
                    raise urllib.error.HTTPError(url, 401, "Unauthorized", sec_headers, io.BytesIO(b'{"detail":"Authentication required."}'))
                if url.endswith("/api/v1/auth/login") and method == "POST":
                    state["logged_in"] = True
                    return _FakeHTTPResponse(200, {"authenticated": True, "username": "admin"}, sec_headers)
                if url.endswith("/api/v1/auth/me"):
                    if state["logged_in"]:
                        return _FakeHTTPResponse(200, {"authenticated": True, "username": "admin"}, sec_headers)
                    raise urllib.error.HTTPError(url, 401, "Unauthorized", sec_headers, io.BytesIO(b'{"detail":"Authentication required."}'))
                if url.endswith("/api/v1/dashboard/summary"):
                    return _FakeHTTPResponse(200, {"total_invoices_count": 7}, sec_headers)
                if url.endswith("/api/v1/auth/logout") and method == "POST":
                    state["logged_in"] = False
                    return _FakeHTTPResponse(200, {"message": "Logged out"}, sec_headers)
                raise AssertionError(f"Unexpected request: {method} {url}")

        secret_pw = "MyUltraSecret!Password999"
        ok, logs = run_smoke_test(
            target_url="https://invoices.example.com",
            username="admin",
            password=secret_pw,
            opener=FakeOpener(),
        )
        self.assertTrue(ok, f"Smoke test failed: {logs}")
        joined = "\n".join(logs)
        self.assertIn("GET /health -> 200", joined)
        self.assertIn("GET /ready -> 200", joined)
        self.assertIn("401 Unauthorized", joined)
        self.assertIn("session invalidated", joined)
        # Never leak password in output logs
        self.assertNotIn(secret_pw, joined)

    def test_07_smoke_test_rejects_plain_http_and_handles_tls_errors(self):
        ok_http, logs_http = run_smoke_test(
            target_url="http://invoices.example.com",
            username="admin",
            password="secret",
            allow_http=False,
        )
        self.assertFalse(ok_http)
        self.assertIn("Refusing non-HTTPS URL", logs_http[0])

        class FailingTLSOpener:
            def open(self, req, timeout=10.0):
                raise ssl.SSLError("certificate verify failed")

        ok_tls, logs_tls = run_smoke_test(
            target_url="https://invoices.example.com",
            username="admin",
            password="secret",
            opener=FailingTLSOpener(),
        )
        self.assertFalse(ok_tls)
        self.assertIn("TLS certificate verification error", logs_tls[-1])


if __name__ == "__main__":
    unittest.main()
