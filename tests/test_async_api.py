import asyncio
import io
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import select

from src.api.router import sanitize_error_message
from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, async_engine, get_sync_db
from src.main import app
from src.worker.tasks import process_invoice_task


def generate_test_pdf_bytes(invoice_num: str = "ASYNC-TEST-001") -> bytes:
    """Generate a valid, compact PDF invoice in memory using ReportLab."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    c.setFont("Helvetica-Bold", 16)
    c.drawString(100, height - 100, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(100, height - 130, "Bedrijfsnaam: TEST CORP")
    c.drawString(100, height - 150, "BTW-nummer: NL123456789B01")
    c.drawString(100, height - 170, f"Factuurnummer: {invoice_num}")
    c.drawString(100, height - 190, "Factuurdatum: 2026-06-25")
    c.drawString(100, height - 210, "Subtotaal: 200,00")
    c.drawString(100, height - 230, "BTW 21%: 42,00")
    c.drawString(100, height - 250, "Totaal incl. BTW: 242,00")

    c.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


def create_test_file_on_disk(filename: str, content: bytes = b"%PDF-1.4 test") -> str:
    """Create a temporary test file in settings.UPLOAD_DIR."""
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    file_path = os.path.join(settings.UPLOAD_DIR, filename)
    with open(file_path, "wb") as f:
        f.write(content)
    return file_path


class TestAsyncAPIEndpoints(unittest.IsolatedAsyncioTestCase):
    """
    Test suite for Etapa 3 — Asynchronous Architecture API Integration:
    1. Synchronous upload default behavior (201 Created, full parsed invoice, no regression).
    2. Asynchronous upload (?async_process=true -> 202 Accepted, PENDING Job, Celery dispatch).
    3. Asynchronous upload with message broker failure (503 Service Unavailable, Job FAILED, file preserved).
    4. Query Job details (GET /jobs/{job_id}) across various states (PENDING, PROCESSING, COMPLETED, FAILED).
    5. Query non-existent Job details (404 Not Found).
    6. Error message sanitization preventing sensitive internal path leakage.
    7. Manual retry on FAILED job (200 OK, transitions to PENDING, re-enqueued to Celery).
    8. Manual retry rejected on COMPLETED job (409 Conflict).
    9. Manual retry rejected on PROCESSING job with active lease (409 Conflict).
    10. Manual retry allowed on job exceeding max automatic retries (retry_count >= 3).
    11. Manual retry on job with missing physical file returns 410 Gone and marks Job FAILED.
    12. Manual retry with broker failure returns 503 Service Unavailable and marks Job FAILED.
    13. Stale / orphaned jobs recovery endpoint (POST /jobs/recover-stale).
    14. Concurrent stale recovery calls (atomic SKIP LOCKED execution).
    """

    async def asyncSetUp(self):
        self.created_files = []
        self.created_job_ids = []
        self.created_invoice_ids = []
        self.transport = ASGITransport(app=app)

    async def asyncTearDown(self):
        # Clean up database records
        async with AsyncSessionLocal() as session:
            for job_id in self.created_job_ids:
                job = await session.get(Job, job_id)
                if job:
                    await session.delete(job)
            for inv_id in self.created_invoice_ids:
                inv = await session.get(Invoice, inv_id)
                if inv:
                    await session.delete(inv)
            await session.commit()

        # Clean up created files on disk
        for file_path in self.created_files:
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass

        await async_engine.dispose()

    async def test_01_sync_upload_default_behavior(self):
        """Verify default upload (async_process=False) preserves synchronous 201 behavior."""
        unique_num = f"SYNC-{uuid.uuid4().hex[:6]}"
        pdf_bytes = generate_test_pdf_bytes(unique_num)
        filename = f"invoice_{unique_num}.pdf"

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertIn("filename", data)
        self.assertIn("invoice", data)
        self.assertIsNotNone(data["invoice"])
        self.assertEqual(data["invoice"]["invoice_number"], unique_num)
        self.assertIsNone(data.get("job_id"))

        # Track for cleanup
        self.created_invoice_ids.append(uuid.UUID(data["invoice"]["id"]))
        self.created_files.append(os.path.join(settings.UPLOAD_DIR, data["filename"]))

    async def test_02_async_upload_success(self):
        """Verify async upload returns 202 Accepted, creates PENDING Job, and dispatches Celery task."""
        unique_num = f"ASYNC-{uuid.uuid4().hex[:6]}"
        pdf_bytes = generate_test_pdf_bytes(unique_num)
        filename = f"invoice_{unique_num}.pdf"

        with patch.object(process_invoice_task, "delay") as mock_delay:
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (filename, pdf_bytes, "application/pdf")},
                )

            self.assertEqual(response.status_code, 202)
            data = response.json()
            self.assertIn("job_id", data)
            self.assertIsNotNone(data["job_id"])
            self.assertIn("invoice", data)
            self.assertIsNotNone(data["invoice"])

            job_id = uuid.UUID(data["job_id"])
            inv_id = uuid.UUID(data["invoice"]["id"])
            self.created_job_ids.append(job_id)
            self.created_invoice_ids.append(inv_id)
            self.created_files.append(os.path.join(settings.UPLOAD_DIR, data["filename"]))

            # Verify Celery dispatch called with job_id string
            mock_delay.assert_called_once_with(str(job_id))

        # Verify Job in database
        async with AsyncSessionLocal() as session:
            job = await session.get(Job, job_id)
            self.assertIsNotNone(job)
            self.assertEqual(job.status, JobStatus.PENDING)
            self.assertEqual(job.retry_count, 0)
            self.assertIsNone(job.lease_expires_at)
            self.assertEqual(job.invoice_id, inv_id)

    async def test_03_async_upload_broker_failure(self):
        """Verify broker dispatch failure returns 503, fails Job conditionally, and preserves physical PDF."""
        unique_num = f"ASYNC-FAIL-{uuid.uuid4().hex[:6]}"
        pdf_bytes = generate_test_pdf_bytes(unique_num)
        filename = f"invoice_{unique_num}.pdf"

        with patch.object(
            process_invoice_task, "delay", side_effect=Exception("Redis connection refused")
        ):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (filename, pdf_bytes, "application/pdf")},
                )

            self.assertEqual(response.status_code, 503)
            self.assertIn("broker temporarily unavailable", response.json()["detail"].lower())

        # Inspect database for failed Job and invoice
        async with AsyncSessionLocal() as session:
            res = await session.execute(
                select(Invoice).where(Invoice.original_filename == filename)
            )
            inv = res.scalar_one_or_none()
            self.assertIsNotNone(inv)
            self.created_invoice_ids.append(inv.id)

            saved_file_path = os.path.join(settings.UPLOAD_DIR, inv.stored_filename)
            self.created_files.append(saved_file_path)

            # CRITICAL: Confirm file on disk was NOT deleted
            self.assertTrue(os.path.exists(saved_file_path), "Uploaded PDF must remain on disk.")

            job_res = await session.execute(
                select(Job).where(Job.invoice_id == inv.id)
            )
            job = job_res.scalar_one_or_none()
            self.assertIsNotNone(job)
            self.created_job_ids.append(job.id)
            self.assertEqual(job.status, JobStatus.FAILED)
            self.assertIn("broker temporarily unavailable", job.error_message.lower())

    async def test_04_get_job_details_various_states(self):
        """Verify GET /jobs/{job_id} returns accurate details for PENDING, PROCESSING, COMPLETED, FAILED."""
        # Setup test invoices and jobs
        async with AsyncSessionLocal() as session:
            # 1. PENDING job
            inv1 = Invoice(original_filename="pending.pdf", stored_filename="pending.pdf")
            session.add(inv1)
            await session.flush()
            job1 = Job(status=JobStatus.PENDING, retry_count=0, invoice_id=inv1.id)
            session.add(job1)

            # 2. PROCESSING job
            inv2 = Invoice(original_filename="processing.pdf", stored_filename="processing.pdf")
            session.add(inv2)
            await session.flush()
            lease_exp = datetime.utcnow() + timedelta(minutes=10)
            job2 = Job(
                status=JobStatus.PROCESSING,
                retry_count=1,
                lease_expires_at=lease_exp,
                invoice_id=inv2.id,
            )
            session.add(job2)

            # 3. COMPLETED job
            inv3 = Invoice(
                original_filename="completed.pdf",
                stored_filename="completed.pdf",
                company_name="ACME BV",
                invoice_number="INV-COMPLETED-101",
                total_amount=Decimal("150.00"),
            )
            session.add(inv3)
            await session.flush()
            job3 = Job(status=JobStatus.COMPLETED, retry_count=1, invoice_id=inv3.id)
            session.add(job3)

            # 4. FAILED job
            inv4 = Invoice(original_filename="failed.pdf", stored_filename="failed.pdf")
            session.add(inv4)
            await session.flush()
            job4 = Job(
                status=JobStatus.FAILED,
                retry_count=3,
                error_message="OCR engine error: Corrupted stream in PDF",
                invoice_id=inv4.id,
            )
            session.add(job4)

            await session.commit()
            for j in (job1, job2, job3, job4):
                self.created_job_ids.append(j.id)
            for i in (inv1, inv2, inv3, inv4):
                self.created_invoice_ids.append(i.id)

        # Query and assert each job via API
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # Test PENDING
            r1 = await ac.get(f"/api/v1/jobs/{job1.id}")
            self.assertEqual(r1.status_code, 200)
            d1 = r1.json()
            self.assertEqual(d1["status"], "PENDING")
            self.assertEqual(d1["retry_count"], 0)
            self.assertIsNone(d1["error_message"])

            # Test PROCESSING
            r2 = await ac.get(f"/api/v1/jobs/{job2.id}")
            self.assertEqual(r2.status_code, 200)
            d2 = r2.json()
            self.assertEqual(d2["status"], "PROCESSING")
            self.assertIsNotNone(d2["lease_expires_at"])

            # Test COMPLETED
            r3 = await ac.get(f"/api/v1/jobs/{job3.id}")
            self.assertEqual(r3.status_code, 200)
            d3 = r3.json()
            self.assertEqual(d3["status"], "COMPLETED")
            self.assertIsNotNone(d3["invoice"])
            self.assertEqual(d3["invoice"]["company_name"], "ACME BV")
            self.assertEqual(float(d3["invoice"]["total_amount"]), 150.00)

            # Test FAILED with sanitized error
            r4 = await ac.get(f"/api/v1/jobs/{job4.id}")
            self.assertEqual(r4.status_code, 200)
            d4 = r4.json()
            self.assertEqual(d4["status"], "FAILED")
            self.assertEqual(d4["retry_count"], 3)
            self.assertIn("Failed to extract text from PDF document.", d4["error_message"])

    async def test_05_get_job_details_not_found(self):
        """Verify GET /jobs/{job_id} returns 404 for non-existent job ID."""
        random_id = uuid.uuid4()
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/jobs/{random_id}")
        self.assertEqual(response.status_code, 404)
        self.assertIn("not found", response.json()["detail"].lower())

    async def test_06_error_sanitization(self):
        """Verify error message sanitization does not leak internal server paths or stack traces."""
        raw_error_with_paths = "Traceback (most recent call last):\n  File '/var/www/internal/src/worker.py', line 45\nOCR Error: Failed"
        sanitized = sanitize_error_message(raw_error_with_paths)
        self.assertNotIn("/var/www/internal", sanitized)

        # Test path traversal alert
        self.assertEqual(
            sanitize_error_message("Security alert: Path traversal detected"),
            "Invalid or unauthorized file path.",
        )
        # Test broker unavailable
        self.assertEqual(
            sanitize_error_message("Error: message broker temporarily unavailable"),
            "Failed to enqueue task: message broker temporarily unavailable.",
        )

    async def test_07_retry_job_failed_success(self):
        """Verify manual retry on FAILED job transitions to PENDING, resets lease/error, and re-enqueues."""
        filename = f"retry_test_{uuid.uuid4().hex[:6]}.pdf"
        file_path = create_test_file_on_disk(filename)
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="orig.pdf", stored_filename=filename)
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.FAILED,
                retry_count=1,
                error_message="Simulated past failure",
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        with patch.object(process_invoice_task, "delay") as mock_delay:
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "PENDING")
            self.assertIsNone(data["error_message"])
            self.assertIsNone(data["lease_expires_at"])
            mock_delay.assert_called_once_with(str(target_job_id))

        # Check DB state
        async with AsyncSessionLocal() as session:
            updated_job = await session.get(Job, target_job_id)
            self.assertEqual(updated_job.status, JobStatus.PENDING)
            self.assertIsNone(updated_job.error_message)
            self.assertIsNone(updated_job.lease_expires_at)

    async def test_08_retry_job_completed_rejected(self):
        """Verify manual retry on COMPLETED job is rejected with 409 Conflict."""
        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="comp.pdf", stored_filename="comp.pdf")
            session.add(inv)
            await session.flush()
            job = Job(status=JobStatus.COMPLETED, retry_count=1, invoice_id=inv.id)
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

        self.assertEqual(response.status_code, 409)
        self.assertIn("already completed", response.json()["detail"].lower())

    async def test_09_retry_job_active_lease_rejected(self):
        """Verify manual retry on PROCESSING job with active lease is rejected with 409 Conflict."""
        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="active.pdf", stored_filename="active.pdf")
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.PROCESSING,
                retry_count=1,
                lease_expires_at=datetime.utcnow() + timedelta(minutes=5),
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

        self.assertEqual(response.status_code, 409)
        self.assertIn("only failed jobs can be retried", response.json()["detail"].lower())

    async def test_10_retry_job_exceeded_max_retries_allowed_manually(self):
        """Verify manual retry is permitted even when automatic retries are exhausted (retry_count >= 3)."""
        filename = f"manual_override_{uuid.uuid4().hex[:6]}.pdf"
        file_path = create_test_file_on_disk(filename)
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="exhausted.pdf", stored_filename=filename)
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.FAILED,
                retry_count=3,
                error_message="Exceeded maximum automatic retry attempts (3). Manual retry required.",
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        with patch.object(process_invoice_task, "delay") as mock_delay:
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "PENDING")
            mock_delay.assert_called_once_with(str(target_job_id))

    async def test_11_retry_job_missing_physical_file_returns_410(self):
        """Verify manual retry on job whose file was deleted from disk returns 410 Gone and marks FAILED."""
        missing_filename = f"deleted_{uuid.uuid4().hex[:6]}.pdf"

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="deleted.pdf", stored_filename=missing_filename)
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.FAILED,
                retry_count=1,
                error_message="Old error",
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

        self.assertEqual(response.status_code, 410)
        self.assertIn("not found on server disk", response.json()["detail"].lower())

        # Verify job is kept FAILED in database
        async with AsyncSessionLocal() as session:
            updated_job = await session.get(Job, target_job_id)
            self.assertEqual(updated_job.status, JobStatus.FAILED)
            self.assertIn("not found on disk", updated_job.error_message.lower())

    async def test_12_retry_job_broker_failure_returns_503(self):
        """Verify manual retry fails gracefully with 503 if broker is down, keeping Job FAILED."""
        filename = f"retry_broker_fail_{uuid.uuid4().hex[:6]}.pdf"
        file_path = create_test_file_on_disk(filename)
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="broker_fail.pdf", stored_filename=filename)
            session.add(inv)
            await session.flush()
            job = Job(status=JobStatus.FAILED, retry_count=1, invoice_id=inv.id)
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        with patch.object(
            process_invoice_task, "delay", side_effect=Exception("Broker connection error")
        ):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

            self.assertEqual(response.status_code, 503)

        async with AsyncSessionLocal() as session:
            updated_job = await session.get(Job, target_job_id)
            self.assertEqual(updated_job.status, JobStatus.FAILED)
            self.assertIn("broker temporarily unavailable", updated_job.error_message.lower())

    async def test_13_recover_stale_jobs_endpoint(self):
        """Verify POST /jobs/recover-stale recovers expired PROCESSING and orphaned PENDING jobs."""
        now = datetime.utcnow()
        past_lease = now - timedelta(minutes=5)
        old_pending_time = now - timedelta(minutes=15)

        async with AsyncSessionLocal() as session:
            # 1. Expired PROCESSING job (retry_count=1) -> should be recovered to PENDING
            inv1 = Invoice(original_filename="stale1.pdf", stored_filename="stale1.pdf")
            session.add(inv1)
            await session.flush()
            job1 = Job(
                status=JobStatus.PROCESSING,
                retry_count=1,
                lease_expires_at=past_lease,
                invoice_id=inv1.id,
            )
            session.add(job1)

            # 2. Orphaned PENDING job (older than 10 mins) -> should be recovered
            inv2 = Invoice(original_filename="stale2.pdf", stored_filename="stale2.pdf")
            session.add(inv2)
            await session.flush()
            job2 = Job(
                status=JobStatus.PENDING,
                retry_count=0,
                updated_at=old_pending_time,
                invoice_id=inv2.id,
            )
            session.add(job2)

            # 3. Expired PROCESSING job with retry_count >= 3 -> should fail permanently
            inv3 = Invoice(original_filename="stale3.pdf", stored_filename="stale3.pdf")
            session.add(inv3)
            await session.flush()
            job3 = Job(
                status=JobStatus.PROCESSING,
                retry_count=3,
                lease_expires_at=past_lease,
                invoice_id=inv3.id,
            )
            session.add(job3)

            await session.commit()
            for j in (job1, job2, job3):
                self.created_job_ids.append(j.id)
            for i in (inv1, inv2, inv3):
                self.created_invoice_ids.append(i.id)

        admin_headers = {"X-Admin-Key": "test_admin_secret_key_2026"}
        with patch.object(process_invoice_task, "delay") as mock_delay:
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post("/api/v1/jobs/recover-stale", headers=admin_headers)

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertGreaterEqual(data["recovered_count"], 2)
            self.assertGreaterEqual(data["failed_count"], 1)
            self.assertIn(str(job1.id), data["recovered_job_ids"])
            self.assertIn(str(job2.id), data["recovered_job_ids"])
            self.assertIn(str(job3.id), data["failed_job_ids"])

        # Check DB states
        async with AsyncSessionLocal() as session:
            j1 = await session.get(Job, job1.id)
            j2 = await session.get(Job, job2.id)
            j3 = await session.get(Job, job3.id)

            self.assertEqual(j1.status, JobStatus.PENDING)
            self.assertIsNone(j1.lease_expires_at)
            self.assertEqual(j1.retry_count, 1)  # NOT incremented during recovery!

            self.assertEqual(j2.status, JobStatus.PENDING)
            self.assertEqual(j2.retry_count, 0)

            self.assertEqual(j3.status, JobStatus.FAILED)
            self.assertIn("Exceeded maximum automatic retry attempts", j3.error_message)

    async def test_14_concurrent_recover_stale_jobs(self):
        """Verify concurrent requests to /jobs/recover-stale do not double-enqueue jobs."""
        now = datetime.utcnow()
        past_lease = now - timedelta(minutes=5)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="concurrent.pdf", stored_filename="concurrent.pdf")
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.PROCESSING,
                retry_count=1,
                lease_expires_at=past_lease,
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        enqueued_call_count = 0
        def counting_delay(jid):
            nonlocal enqueued_call_count
            if str(jid) == str(target_job_id):
                enqueued_call_count += 1

        admin_headers = {"X-Admin-Key": "test_admin_secret_key_2026"}
        with patch.object(process_invoice_task, "delay", side_effect=counting_delay):
            # Fire 3 concurrent requests to /jobs/recover-stale
            async def call_endpoint():
                async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                    return await ac.post("/api/v1/jobs/recover-stale", headers=admin_headers)

            responses = await asyncio.gather(
                call_endpoint(),
                call_endpoint(),
                call_endpoint(),
            )

            for r in responses:
                self.assertEqual(r.status_code, 200)

            # Target job should have been enqueued EXACTLY once across all concurrent calls
            self.assertEqual(enqueued_call_count, 1)

    async def test_15_recover_stale_without_admin_key_returns_403(self):
        """Verify POST /jobs/recover-stale without X-Admin-Key returns HTTP 403 Forbidden."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post("/api/v1/jobs/recover-stale")
        self.assertEqual(response.status_code, 403)
        self.assertIn("missing x-admin-key", response.json()["detail"].lower())

    async def test_16_recover_stale_with_invalid_admin_key_returns_403(self):
        """Verify POST /jobs/recover-stale with invalid X-Admin-Key returns HTTP 403 Forbidden."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/jobs/recover-stale",
                headers={"X-Admin-Key": "invalid_unauthorized_token"},
            )
        self.assertEqual(response.status_code, 403)
        self.assertIn("invalid administrative credentials", response.json()["detail"].lower())

    async def test_17_recover_stale_with_valid_admin_key_succeeds(self):
        """Verify POST /jobs/recover-stale with valid X-Admin-Key returns HTTP 200 OK."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/jobs/recover-stale",
                headers={"X-Admin-Key": "test_admin_secret_key_2026"},
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("recovered_count", data)
        self.assertIn("failed_count", data)

    async def test_18_concurrent_retry_job_atomic_transition_and_single_dispatch(self):
        """
        Verify real parallel calls to POST /jobs/{job_id}/retry on a FAILED job:
        - Atomic UPDATE exclusively succeeds for 1 call (HTTP 200).
        - Concurrent call fails rowcount check and returns HTTP 409 Conflict.
        - Exactly one task is published to Celery.
        """
        filename = f"concurrent_retry_{uuid.uuid4().hex[:6]}.pdf"
        file_path = create_test_file_on_disk(filename)
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="failed_retry.pdf", stored_filename=filename)
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.FAILED,
                retry_count=1,
                error_message="Simulated past failure",
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        enqueued_call_count = 0
        def counting_delay(jid):
            nonlocal enqueued_call_count
            if str(jid) == str(target_job_id):
                enqueued_call_count += 1

        with patch.object(process_invoice_task, "delay", side_effect=counting_delay):
            async def call_retry():
                async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                    return await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

            # Fire 2 simultaneous parallel requests to retry the exact same FAILED job
            resp1, resp2 = await asyncio.gather(call_retry(), call_retry())

            status_codes = sorted([resp1.status_code, resp2.status_code])
            # Exactly one request must succeed (200) and the other must be rejected with Conflict (409)
            self.assertEqual(
                status_codes,
                [200, 409],
                f"Expected [200, 409], got [{resp1.status_code}, {resp2.status_code}]. Details: {resp1.text} | {resp2.text}",
            )

            # Celery task must have been dispatched EXACTLY once
            self.assertEqual(enqueued_call_count, 1)

        # Database state must be PENDING
        async with AsyncSessionLocal() as session:
            final_job = await session.get(Job, target_job_id)
            self.assertEqual(final_job.status, JobStatus.PENDING)
            self.assertIsNone(final_job.lease_expires_at)
            self.assertIsNone(final_job.error_message)

    async def test_19_retry_job_broker_failure_does_not_overwrite_claimed_job(self):
        """
        Verify that if broker dispatch fails on retry, the compensatory update to FAILED
        does not overwrite a Job that has already been claimed by a Worker (status != PENDING).
        """
        filename = f"broker_fail_race_{uuid.uuid4().hex[:6]}.pdf"
        file_path = create_test_file_on_disk(filename)
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="race.pdf", stored_filename=filename)
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.FAILED,
                retry_count=1,
                error_message="Simulated error",
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(inv.id)
            target_job_id = job.id

        # Simulate a worker claiming the job in the background right as delay is invoked
        def delay_side_effect(jid):
            with get_sync_db() as sync_session:
                worker_job = sync_session.get(Job, uuid.UUID(jid))
                if worker_job:
                    worker_job.status = JobStatus.PROCESSING
                    worker_job.lease_expires_at = datetime.utcnow() + timedelta(minutes=10)
                    worker_job.retry_count += 1
                    sync_session.commit()
            raise Exception("Broker connection lost during task publish")

        with patch.object(process_invoice_task, "delay", side_effect=delay_side_effect):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

            self.assertEqual(response.status_code, 503)

        # Inspect database: Job status must remain PROCESSING (worker's claim protected)
        async with AsyncSessionLocal() as session:
            protected_job = await session.get(Job, target_job_id)
            self.assertEqual(
                protected_job.status,
                JobStatus.PROCESSING,
                "Job claimed by worker must NOT be overwritten to FAILED by retry broker failure.",
            )
            self.assertEqual(protected_job.retry_count, 2)


