import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from celery.exceptions import SoftTimeLimitExceeded
from httpx import ASGITransport, AsyncClient

from scripts.ops_check import run_ops_check, send_webhook_alert
from src.api.router import sanitize_error_message
from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, SessionLocal, async_engine
from src.main import app
from src.services.ops_service import collect_operational_status
from src.worker.tasks import process_invoice_task

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestStage64OpsMonitoring(unittest.IsolatedAsyncioTestCase):
    """
    Stage 6.4 — Monitoring & Operational Reliability Test Suite.
    """

    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)
        self._orig_admin_key = settings.ADMIN_API_KEY
        self.created_job_ids = []
        self.created_invoice_ids = []
        self.created_files = []

    async def asyncTearDown(self):
        settings.ADMIN_API_KEY = self._orig_admin_key

        if self.created_job_ids or self.created_invoice_ids:
            async with AsyncSessionLocal() as session:
                for jid in self.created_job_ids:
                    j = await session.get(Job, jid)
                    if j:
                        await session.delete(j)
                for iid in self.created_invoice_ids:
                    inv = await session.get(Invoice, iid)
                    if inv:
                        await session.delete(inv)
                await session.commit()

        for fp in self.created_files:
            if os.path.exists(fp):
                try:
                    os.remove(fp)
                except OSError:
                    pass

        await async_engine.dispose()

    # -------------------------------------------------------------------------
    # 1. Operational Status Endpoint Auth & Secret-Free Response
    # -------------------------------------------------------------------------

    async def test_01_ops_status_requires_admin_auth_and_exposes_no_secrets(self):
        settings.ADMIN_API_KEY = "super-secret-ops-admin-key-64"

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # Unauthenticated request rejected with 403
            r_unauth = await ac.get("/api/v1/ops/status")
            self.assertEqual(r_unauth.status_code, 403)

            # Invalid X-Admin-Key rejected with 403
            r_bad = await ac.get("/api/v1/ops/status", headers={"X-Admin-Key": "wrong"})
            self.assertEqual(r_bad.status_code, 403)

            # Valid X-Admin-Key succeeds
            with patch("src.services.ops_service._check_celery_workers", return_value={"status": "ok", "workers_online": 1}):
                r_ok = await ac.get(
                    "/api/v1/ops/status",
                    headers={"X-Admin-Key": "super-secret-ops-admin-key-64"},
                )
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertIn("status", body)
            self.assertIn("checks", body)
            self.assertIn("jobs", body)
            self.assertIn("queue", body)
            self.assertIn("workers", body)
            self.assertIn("storage", body)
            self.assertIn("backup", body)
            self.assertIn("alerts", body)

            # Verify zero secret/credential/path leakage
            raw_text = r_ok.text
            self.assertNotIn("super-secret-ops-admin-key-64", raw_text)
            self.assertNotIn("postgresql://", raw_text)
            self.assertNotIn("redis://", raw_text)
            self.assertNotIn("/Users/", raw_text)

    # -------------------------------------------------------------------------
    # 2. Telemetry Checks: Offline Worker, Stale Jobs, Disk, Backup, Redis Mem
    # -------------------------------------------------------------------------

    def test_02_collect_status_detects_offline_worker_disk_backup_and_redis_memory(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            uploads = tmp_path / "uploads"
            backups = tmp_path / "backups"
            uploads.mkdir()
            backups.mkdir()

            # Write a stale backup manifest (48h old)
            bdir = backups / "invoicesystem_backup_20261101_000000"
            bdir.mkdir()
            old_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (bdir / "manifest.json").write_text(
                json.dumps({
                    "backup_id": bdir.name,
                    "created_at_utc": old_ts,
                    "status": "COMPLETE",
                    "database": {"size_bytes": 100},
                    "documents": {"size_bytes": 200},
                }),
                encoding="utf-8",
            )

            fake_redis = MagicMock()
            fake_redis.ping.return_value = True
            fake_redis.llen.return_value = 3
            fake_redis.info.return_value = {
                "used_memory": 190 * 1024 * 1024,
                "maxmemory": 200 * 1024 * 1024,  # 95% -> triggers warning
            }

            fake_usage = shutil._ntuple_diskusage(
                total=100 * 1024 * 1024 * 1024,
                used=90 * 1024 * 1024 * 1024,  # 90% -> triggers warning
                free=10 * 1024 * 1024 * 1024,
            )

            with patch("src.services.ops_service.redis.from_url", return_value=fake_redis), \
                 patch("src.services.ops_service._check_celery_workers", return_value={"status": "offline", "workers_online": 0}), \
                 patch("src.services.ops_service.shutil.disk_usage", return_value=fake_usage):
                report = collect_operational_status(
                    disk_warn_percent=80,
                    backup_max_age_hours=36,
                    upload_dir=str(uploads),
                    backup_dir=str(backups),
                )

            self.assertEqual(report["status"], "degraded")
            self.assertEqual(report["workers"]["workers_online"], 0)
            self.assertEqual(report["queue"]["celery_length"], 3)
            self.assertEqual(report["queue"]["redis_memory_used_percent"], 95.0)
            self.assertTrue(report["storage"]["disk_warning"])
            self.assertTrue(report["backup"]["is_stale"])
            alerts_joined = " | ".join(report["alerts"])
            self.assertIn("No Celery workers online", alerts_joined)
            self.assertIn("Disk usage exceeds threshold", alerts_joined)
            self.assertIn("Redis memory usage high", alerts_joined)
            self.assertIn("Latest backup is older than 36h", alerts_joined)

    async def test_03_stale_job_detection_matches_lease_semantics(self):
        old_time = datetime.utcnow() - timedelta(minutes=25)
        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="stale_ops.pdf", stored_filename=f"stale_{uuid.uuid4().hex[:6]}.pdf")
            session.add(inv)
            await session.flush()
            self.created_invoice_ids.append(inv.id)

            stale_proc = Job(
                status=JobStatus.PROCESSING,
                retry_count=1,
                lease_expires_at=old_time,
                invoice_id=inv.id,
            )
            stale_pend = Job(
                status=JobStatus.PENDING,
                retry_count=0,
                updated_at=old_time,
                invoice_id=inv.id,
            )
            session.add_all([stale_proc, stale_pend])
            await session.commit()
            self.created_job_ids.extend([stale_proc.id, stale_pend.id])

        with patch("src.services.ops_service._check_celery_workers", return_value={"status": "ok", "workers_online": 1}):
            report = collect_operational_status(stale_pending_minutes=10)

        self.assertGreaterEqual(report["jobs"]["stale_processing"], 1)
        self.assertGreaterEqual(report["jobs"]["stale_pending"], 1)
        self.assertGreaterEqual(report["jobs"]["stale_total"], 2)
        self.assertTrue(any("stale background job" in a for a in report["alerts"]))

    # -------------------------------------------------------------------------
    # 3. Request-ID Correlation Middleware
    # -------------------------------------------------------------------------

    async def test_04_request_id_accepted_generated_and_malformed_rejected(self):
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # 1. Valid incoming X-Request-ID preserved
            r1 = await ac.get("/health", headers={"X-Request-ID": "req-abc_123.test"})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.headers.get("x-request-id"), "req-abc_123.test")

            # 2. Missing X-Request-ID -> generated automatically
            r2 = await ac.get("/health")
            self.assertEqual(r2.status_code, 200)
            gen_id = r2.headers.get("x-request-id")
            self.assertTrue(gen_id and len(gen_id) == 16)

            # 3. Malformed / overlong incoming X-Request-ID rejected and replaced
            r3 = await ac.get("/health", headers={"X-Request-ID": "bad\nheader <script>" + "x" * 100})
            self.assertEqual(r3.status_code, 200)
            safe_id = r3.headers.get("x-request-id")
            self.assertTrue(safe_id and len(safe_id) == 16)
            self.assertNotIn("<script>", safe_id)

    # -------------------------------------------------------------------------
    # 4. Celery SoftTimeLimitExceeded & Task Duration Logging
    # -------------------------------------------------------------------------

    async def test_05_celery_soft_time_limit_handled_safely_and_sanitized(self):
        fname = f"timeout_test_{uuid.uuid4().hex[:6]}.pdf"
        fpath = os.path.join(settings.UPLOAD_DIR, fname)
        with open(fpath, "wb") as f:
            f.write(b"%PDF-1.4 dummy timeout test")
        self.created_files.append(fpath)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename=fname, stored_filename=fname)
            session.add(inv)
            await session.flush()
            job = Job(status=JobStatus.PENDING, retry_count=0, invoice_id=inv.id)
            session.add(job)
            await session.commit()
            job_id = job.id
            self.created_job_ids.append(job_id)
            self.created_invoice_ids.append(inv.id)

        with patch("src.worker.tasks.PDFService.extract_text", side_effect=SoftTimeLimitExceeded()):
            result = process_invoice_task(str(job_id))

        self.assertIn("soft time limit exceeded", result)

        async with AsyncSessionLocal() as session:
            j = await session.get(Job, job_id)
            self.assertEqual(j.status, JobStatus.FAILED)
            self.assertEqual(j.error_message, "Invoice processing timed out.")
            self.assertIsNone(j.lease_expires_at)

        self.assertEqual(sanitize_error_message("Invoice processing timed out."), "Invoice processing timed out.")

    # -------------------------------------------------------------------------
    # 5. Operational CLI Exit Codes, Opt-In Recovery & Webhook Failures
    # -------------------------------------------------------------------------

    def test_06_ops_cli_exit_codes_and_webhook_failure_handling(self):
        healthy_report = {
            "status": "healthy",
            "checked_at_utc": "2026-12-03T20:00:00Z",
            "checks": {"database": "ok", "redis": "ok", "storage": "ok", "celery_worker": "ok", "backup": "ok"},
            "jobs": {"PENDING": 0, "PROCESSING": 0, "COMPLETED": 4, "FAILED": 0, "stale_total": 0},
            "queue": {"celery_length": 0, "redis_used_memory_mb": 2.5},
            "workers": {"status": "ok", "workers_online": 1},
            "storage": {"disk_used_percent": 30.0, "disk_free_mb": 50000.0},
            "backup": {"latest_backup_id": "b1", "status": "COMPLETE", "age_hours": 1.0},
            "alerts": [],
        }
        degraded_report = dict(healthy_report, status="degraded", alerts=["No Celery workers online."])

        # Healthy -> exit 0, recover_stale_jobs NOT called
        with patch("scripts.ops_check.collect_operational_status", return_value=healthy_report), \
             patch("scripts.ops_check.recover_stale_jobs") as mock_rec:
            rc = run_ops_check(do_recover_stale=False, webhook_url="", output_json=True)
            self.assertEqual(rc, 0)
            mock_rec.assert_not_called()

        # Degraded with failing webhook -> exit 1, does not crash
        with patch("scripts.ops_check.collect_operational_status", return_value=degraded_report), \
             patch("scripts.ops_check.urllib.request.urlopen", side_effect=ConnectionError("webhook unreachable")):
            rc = run_ops_check(do_recover_stale=False, webhook_url="https://hooks.example.com/secret", output_json=True)
            self.assertEqual(rc, 1)

        # Direct webhook HTTP 500 returns False gracefully
        bad_resp = MagicMock()
        bad_resp.__enter__.return_value.status = 500
        with patch("scripts.ops_check.urllib.request.urlopen", return_value=bad_resp):
            self.assertFalse(send_webhook_alert("https://hooks.example.com/secret", degraded_report))

    # -------------------------------------------------------------------------
    # 6. Production Docker Compose Resource Limits Validation
    # -------------------------------------------------------------------------

    def test_07_prod_compose_resource_limits_and_redis_maxmemory_valid(self):
        if not shutil.which("docker"):
            self.skipTest("Docker CLI not installed")

        proc = subprocess.run(
            [
                "docker", "compose",
                "-f", str(PROJECT_ROOT / "docker-compose.prod.yml"),
                "--env-file", str(PROJECT_ROOT / ".env.example"),
                "config",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"Prod compose invalid: {proc.stderr}")
        rendered = proc.stdout
        self.assertIn("--maxmemory 200mb", rendered)
        self.assertIn("--maxmemory-policy noeviction", rendered)
        self.assertIn("cpus:", rendered)
        self.assertIn("mem_limit:", rendered)


if __name__ == "__main__":
    unittest.main()
