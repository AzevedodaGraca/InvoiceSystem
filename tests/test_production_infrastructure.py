import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient

from src.api.router import require_authenticated_user
from src.config import settings
from src.database.session import async_engine
from src.main import app
from src.services.pdf_service import PDFService
from src.worker.celery_app import celery_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestProductionInfrastructure(unittest.IsolatedAsyncioTestCase):
    """
    Stage 6.3 — Production Infrastructure, Health Probes, Celery/OCR Limits & Compose Validation Tests.
    """

    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)

    async def asyncTearDown(self):
        await async_engine.dispose()

    # -------------------------------------------------------------------------
    # 1. Health & Readiness Endpoints
    # -------------------------------------------------------------------------

    async def test_01_health_liveness_unauthenticated_and_safe(self):
        app.dependency_overrides.pop(require_authenticated_user, None)
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})

    async def test_02_readiness_probe_ok_and_degraded_without_secret_leak(self):
        app.dependency_overrides.pop(require_authenticated_user, None)
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            ok_resp = await ac.get("/ready")
        self.assertEqual(ok_resp.status_code, 200)
        ok_data = ok_resp.json()
        self.assertEqual(ok_data["status"], "ready")
        self.assertEqual(ok_data["checks"]["database"], "ok")
        self.assertEqual(ok_data["checks"]["redis"], "ok")
        self.assertEqual(ok_data["checks"]["storage"], "ok")

        # Simulated Redis outage -> HTTP 503 degraded, no secret/URL leaked
        with patch("src.main.redis.from_url", side_effect=ConnectionError("redis://:secretpass@redis:6379/0 refused")):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                deg_resp = await ac.get("/ready")
        self.assertEqual(deg_resp.status_code, 503)
        deg_data = deg_resp.json()
        self.assertEqual(deg_data["status"], "degraded")
        self.assertEqual(deg_data["checks"]["redis"], "error")
        self.assertNotIn("secretpass", deg_resp.text)

    # -------------------------------------------------------------------------
    # 2. Celery & OCR Resource Limits
    # -------------------------------------------------------------------------

    def test_03_celery_production_reliability_settings(self):
        conf = celery_app.conf
        self.assertTrue(conf.task_acks_late)
        self.assertTrue(conf.task_reject_on_worker_lost)
        self.assertEqual(conf.worker_prefetch_multiplier, 1)
        self.assertEqual(conf.worker_max_tasks_per_child, 50)
        self.assertTrue(conf.broker_connection_retry_on_startup)
        self.assertGreater(conf.task_soft_time_limit, 0)
        self.assertGreater(conf.task_time_limit, conf.task_soft_time_limit)

    def test_04_ocr_enforces_page_and_dpi_limits(self):
        fake_image = MagicMock()
        with patch("os.path.exists", return_value=True), \
             patch("src.services.pdf_service.pdfplumber.open", side_effect=Exception("force ocr")), \
             patch("src.services.pdf_service.pytesseract.get_tesseract_version", return_value="5.3.0"), \
             patch("src.services.pdf_service.convert_from_path", return_value=[fake_image]) as mock_convert, \
             patch("src.services.pdf_service.pytesseract.image_to_string", return_value="Invoice 12345 Total 100.00"):
            text, ocr_used = PDFService.extract_text("/tmp/fake.pdf")

        self.assertTrue(ocr_used)
        self.assertIn("Invoice 12345", text)
        mock_convert.assert_called_once_with(
            "/tmp/fake.pdf",
            dpi=settings.OCR_DPI,
            first_page=1,
            last_page=settings.OCR_MAX_PAGES,
        )

    # -------------------------------------------------------------------------
    # 3. Docker Compose, Dockerfile & Caddyfile Validation
    # -------------------------------------------------------------------------

    def test_05_docker_compose_prod_and_dev_config_valid(self):
        if not shutil.which("docker"):
            self.skipTest("Docker CLI not installed in test environment")

        prod_proc = subprocess.run(
            [
                "docker", "compose",
                "-f", str(PROJECT_ROOT / "docker-compose.prod.yml"),
                "--env-file", str(PROJECT_ROOT / ".env.example"),
                "config",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            prod_proc.returncode,
            0,
            f"docker-compose.prod.yml validation failed: {prod_proc.stderr}",
        )
        rendered = prod_proc.stdout
        # Verify required services exist
        for svc in ("postgres:", "redis:", "api:", "worker:", "caddy:"):
            self.assertIn(svc, rendered)
        # Verify internal backend network and Redis AOF + password
        self.assertIn("internal: true", rendered)
        self.assertIn("--appendonly yes", rendered)
        self.assertIn("--requirepass", rendered)
        # Verify dev compose remains valid
        dev_proc = subprocess.run(
            [
                "docker", "compose",
                "-f", str(PROJECT_ROOT / "docker-compose.yml"),
                "--env-file", str(PROJECT_ROOT / ".env.example"),
                "config", "-q",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(dev_proc.returncode, 0, f"dev docker-compose.yml invalid: {dev_proc.stderr}")

    def test_06_dockerfile_and_caddyfile_security_baseline(self):
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("AS builder", dockerfile)
        self.assertIn("AS runtime", dockerfile)
        self.assertIn("USER appuser", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)

        caddyfile = (PROJECT_ROOT / "Caddyfile").read_text(encoding="utf-8")
        self.assertIn("{$APP_DOMAIN}", caddyfile)
        self.assertIn("max_size 12MB", caddyfile)
        self.assertIn("reverse_proxy api:8000", caddyfile)

        prod_compose = (PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
        # Ensure postgres and redis sections do not expose ports publicly
        pg_section = prod_compose.split("  postgres:")[1].split("  redis:")[0]
        redis_section = prod_compose.split("  redis:")[1].split("  api:")[0]
        self.assertNotIn("ports:", pg_section)
        self.assertNotIn("ports:", redis_section)


if __name__ == "__main__":
    unittest.main()
