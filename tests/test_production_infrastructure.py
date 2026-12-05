import os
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

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestPortfolioInfrastructure(unittest.IsolatedAsyncioTestCase):
    """
    Portfolio Edition — Infrastructure, Health Probes, OCR Limits & Render Dockerfile Validation.
    """

    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)

    async def asyncTearDown(self):
        await async_engine.dispose()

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
        self.assertEqual(ok_data["checks"], {"database": "ok", "storage": "ok"})
        self.assertNotIn("redis", ok_data["checks"])

        # Simulated storage outage -> HTTP 503 degraded, no secret leaked
        fake_storage = MagicMock()
        fake_storage.health_check.side_effect = RuntimeError("secret_service_role_key_12345 failed")
        with patch("src.services.storage_service.get_storage_service", return_value=fake_storage):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                deg_resp = await ac.get("/ready")
        self.assertEqual(deg_resp.status_code, 503)
        deg_data = deg_resp.json()
        self.assertEqual(deg_data["status"], "degraded")
        self.assertEqual(deg_data["checks"]["storage"], "error")
        self.assertNotIn("secret_service_role_key_12345", deg_resp.text)

    def test_03_ocr_enforces_page_and_dpi_limits(self):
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

    def test_04_dockerfile_render_free_and_security_baseline(self):
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("AS builder", dockerfile)
        self.assertIn("AS runtime", dockerfile)
        self.assertIn("USER appuser", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("tesseract-ocr", dockerfile)
        self.assertIn("poppler-utils", dockerfile)
        self.assertIn("${PORT:-8000}", dockerfile)
        self.assertIn("--workers 1", dockerfile)
        self.assertIn(
            "--forwarded-allow-ips=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
            dockerfile,
        )
        self.assertNotIn("--forwarded-allow-ips=*", dockerfile)
        self.assertNotIn("celery", dockerfile.lower())
        self.assertNotIn("redis", dockerfile.lower())

    def test_05_requirements_exclude_redis_celery_requests_and_gemini(self):
        reqs = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        for removed in ("celery", "redis", "requests", "google-generativeai"):
            self.assertNotIn(removed, reqs)
        for required in ("fastapi", "uvicorn", "sqlalchemy", "asyncpg", "psycopg", "httpx", "argon2-cffi", "pytesseract"):
            self.assertIn(required, reqs)


if __name__ == "__main__":
    unittest.main()
