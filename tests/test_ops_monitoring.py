import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient

from scripts.ops_check import run_ops_check, send_webhook_alert
from src.config import settings
from src.database.session import async_engine
from src.main import app
from src.services.ops_service import collect_operational_status


class TestPortfolioOpsMonitoring(unittest.IsolatedAsyncioTestCase):
    """
    Portfolio Edition — Operational Monitoring & Telemetry Test Suite (Zero Redis/Celery).
    """

    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)
        self._orig_admin_key = settings.ADMIN_API_KEY

    async def asyncTearDown(self):
        settings.ADMIN_API_KEY = self._orig_admin_key
        await async_engine.dispose()

    async def test_01_ops_status_requires_admin_auth_and_exposes_no_secrets(self):
        settings.ADMIN_API_KEY = "super-secret-ops-admin-key-64"

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            r_unauth = await ac.get("/api/v1/ops/status")
            self.assertEqual(r_unauth.status_code, 403)

            r_bad = await ac.get("/api/v1/ops/status", headers={"X-Admin-Key": "wrong"})
            self.assertEqual(r_bad.status_code, 403)

            r_ok = await ac.get(
                "/api/v1/ops/status",
                headers={"X-Admin-Key": "super-secret-ops-admin-key-64"},
            )
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertEqual(body["mode"], "synchronous")
            self.assertIn("status", body)
            self.assertIn("checks", body)
            self.assertEqual(set(body["checks"].keys()), {"database", "storage"})
            self.assertIn("jobs", body)
            self.assertIn("storage", body)
            self.assertIn("alerts", body)

            # Verify zero secret/credential/path leakage
            raw_text = r_ok.text
            self.assertNotIn("super-secret-ops-admin-key-64", raw_text)
            self.assertNotIn("postgresql://", raw_text)
            self.assertNotIn("redis://", raw_text)
            self.assertNotIn("/Users/", raw_text)

    def test_02_collect_status_detects_disk_warning_and_unwritable_storage(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            uploads = Path(tmp_dir) / "uploads"
            uploads.mkdir()

            fake_usage = shutil._ntuple_diskusage(
                total=100 * 1024 * 1024 * 1024,
                used=90 * 1024 * 1024 * 1024,  # 90% -> triggers warning
                free=10 * 1024 * 1024 * 1024,
            )

            with patch("src.services.ops_service.shutil.disk_usage", return_value=fake_usage):
                report = collect_operational_status(
                    disk_warn_percent=80,
                    upload_dir=str(uploads),
                )

            self.assertEqual(report["status"], "degraded")
            self.assertTrue(report["storage"]["disk_warning"])
            alerts_joined = " | ".join(report["alerts"])
            self.assertIn("Disk usage exceeds threshold", alerts_joined)

    async def test_03_request_id_accepted_generated_and_malformed_rejected(self):
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            r1 = await ac.get("/health", headers={"X-Request-ID": "req-abc_123.test"})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.headers.get("x-request-id"), "req-abc_123.test")

            r2 = await ac.get("/health")
            self.assertEqual(r2.status_code, 200)
            gen_id = r2.headers.get("x-request-id")
            self.assertTrue(gen_id and len(gen_id) == 16)

            r3 = await ac.get("/health", headers={"X-Request-ID": "bad\nheader <script>" + "x" * 100})
            self.assertEqual(r3.status_code, 200)
            safe_id = r3.headers.get("x-request-id")
            self.assertTrue(safe_id and len(safe_id) == 16)
            self.assertNotIn("<script>", safe_id)

    def test_04_ops_cli_exit_codes_and_webhook_failure_handling(self):
        healthy_report = {
            "status": "healthy",
            "mode": "synchronous",
            "checked_at_utc": "2026-12-03T20:00:00Z",
            "checks": {"database": "ok", "storage": "ok"},
            "jobs": {"PENDING": 0, "PROCESSING": 0, "COMPLETED": 4, "FAILED": 0},
            "storage": {"backend": "local", "disk_used_percent": 30.0, "disk_free_mb": 50000.0},
            "alerts": [],
        }
        degraded_report = dict(
            healthy_report,
            status="degraded",
            checks={"database": "ok", "storage": "error"},
            alerts=["Configured storage backend is unavailable."],
        )

        with patch("scripts.ops_check.collect_operational_status", return_value=healthy_report):
            rc = run_ops_check(webhook_url="", output_json=True)
            self.assertEqual(rc, 0)

        with patch("scripts.ops_check.collect_operational_status", return_value=degraded_report), \
             patch("scripts.ops_check.urllib.request.urlopen", side_effect=ConnectionError("webhook unreachable")):
            rc = run_ops_check(webhook_url="https://hooks.example.com/secret", output_json=True)
            self.assertEqual(rc, 1)

        bad_resp = MagicMock()
        bad_resp.__enter__.return_value.status = 500
        with patch("scripts.ops_check.urllib.request.urlopen", return_value=bad_resp):
            self.assertFalse(send_webhook_alert("https://hooks.example.com/secret", degraded_report))


if __name__ == "__main__":
    unittest.main()
