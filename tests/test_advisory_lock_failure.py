import asyncio
import io
import os
import sys
import unittest
import uuid
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, SessionLocal, async_engine
from src.main import app
from src.worker.tasks import process_invoice_task


def generate_invoice_pdf(
    company: str,
    vat: str,
    invoice_number: str,
    total: str = "100,00",
) -> bytes:
    """Generate a valid PDF invoice in memory using ReportLab."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, height - 50, "FAKTUUR / INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(50, height - 80, f"Leverancier: {company}")
    if vat:
        c.drawString(50, height - 100, f"BTW-nummer: {vat}")
    if invoice_number:
        c.drawString(50, height - 120, f"Factuurnummer: {invoice_number}")
    c.drawString(50, height - 140, "Factuurdatum: 2026-07-01")
    c.drawString(50, height - 160, f"Totaal: {total}")

    c.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


class TestAdvisoryLockFailureSafety(unittest.IsolatedAsyncioTestCase):
    """
    Stage 5.5.10.2 — Advisory Lock Failure Safety Integration Tests.
    Validates fail-closed behavior across both synchronous and asynchronous processing:
    1. Synchronous upload aborts persistence on lock failure:
       - Transaction is safely rolled back.
       - Returns HTTP 500 (Internal Server Error), NEVER HTTP 409 (Conflict).
       - Uploaded PDF file is cleaned up from disk.
       - No invoice record is created in PostgreSQL.
    2. Asynchronous Celery task handles lock failure cleanly:
       - Transaction is safely rolled back.
       - Job status is marked as FAILED with diagnostic error message.
       - Job is NOT marked COMPLETED and NOT classified as duplicate.
       - No invoice record is modified or linked as duplicate.
       - Manual retry endpoint (/jobs/{id}/retry) successfully accepts the FAILED job.
    3. Multi-key partial lock failure rolls back cleanly:
       - Failure during second key acquisition rolls back first key and aborts safely.
    """

    async def asyncSetUp(self):
        self.created_invoice_ids = []
        self.created_job_ids = []
        self.created_files = []
        self.transport = ASGITransport(app=app)

    async def asyncTearDown(self):
        # 1. Clean up database records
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

        # 2. Clean up files on disk
        for file_path in self.created_files:
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass

        await async_engine.dispose()

    def _track_invoice(self, inv_id):
        if inv_id and inv_id not in self.created_invoice_ids:
            self.created_invoice_ids.append(uuid.UUID(str(inv_id)))

    def _track_job(self, job_id):
        if job_id and job_id not in self.created_job_ids:
            self.created_job_ids.append(uuid.UUID(str(job_id)))

    def _track_file(self, filename):
        if filename:
            path = os.path.abspath(os.path.join(settings.UPLOAD_DIR, filename))
            if path not in self.created_files:
                self.created_files.append(path)

    async def test_01_sync_upload_lock_failure_fail_closed(self):
        """
        Test that an advisory lock failure during synchronous upload:
        - Returns HTTP 500 with 'Database concurrency lock failure.'
        - Does NOT return HTTP 409
        - Does NOT persist the invoice in the database
        - Cleans up the uploaded file from disk
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"LF-SYNC-{uid}"
        company = "Lock Fail B.V."
        vat = "NL999000111B01"

        pdf_bytes = generate_invoice_pdf(company, vat, inv_num, "250,00")
        filename = f"lockfail_sync_{uid}.pdf"

        original_async_execute = AsyncSession.execute

        async def failing_async_execute(session_self, statement, *args, **kwargs):
            if "pg_advisory_xact_lock" in str(statement):
                raise RuntimeError("Simulated advisory lock acquisition failure in PostgreSQL")
            return await original_async_execute(session_self, statement, *args, **kwargs)

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            with patch.object(AsyncSession, "execute", new=failing_async_execute):
                resp = await ac.post(
                    "/api/v1/upload-invoice",
                    files={"file": (filename, pdf_bytes, "application/pdf")},
                )

        # 1. Assert response is HTTP 500, NOT 409
        self.assertEqual(
            resp.status_code,
            500,
            f"Expected HTTP 500 on lock failure, got {resp.status_code}: {resp.text}",
        )
        self.assertIn("Database concurrency lock failure", resp.json().get("detail", ""))

        # 2. Verify no invoice created in PostgreSQL
        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).where(Invoice.invoice_number == inv_num)
            rows = (await session.execute(stmt)).scalars().all()
            self.assertEqual(len(rows), 0, "No invoice should be persisted when lock fails!")

        # 3. Verify file was deleted from disk
        upload_path = os.path.join(settings.UPLOAD_DIR, filename)
        self.assertFalse(os.path.exists(upload_path), "Uploaded file should be removed on lock failure!")

    async def test_02_async_celery_task_lock_failure_fail_closed(self):
        """
        Test that an advisory lock failure during Celery async task execution:
        - Transaction is rolled back
        - Job status transitions to FAILED
        - Error message is 'Database concurrency lock failure.'
        - Job is NOT marked COMPLETED and NOT classified as duplicate
        - No invoice is modified or persisted
        - Manual retry via /jobs/{id}/retry is allowed and transitions job to PENDING
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"LF-ASYNC-{uid}"
        company = "Lock Fail Async Corp"
        vat = "NL888000222B01"

        pdf_bytes = generate_invoice_pdf(company, vat, inv_num, "450,00")
        filename = f"lockfail_async_{uid}.pdf"

        # 1. Dispatch asynchronous upload
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            with patch("src.api.router.process_invoice_task.delay"):
                resp = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (filename, pdf_bytes, "application/pdf")},
                )
            self.assertEqual(resp.status_code, 202)
            job_id = resp.json()["job_id"]
            stored_filename = resp.json()["filename"]
            self._track_job(job_id)
            self._track_file(stored_filename)

        # 2. Execute Celery task with simulated advisory lock failure
        original_sync_execute = Session.execute

        def failing_sync_execute(session_self, statement, *args, **kwargs):
            if "pg_advisory_xact_lock" in str(statement):
                raise RuntimeError("Simulated Celery advisory lock failure in PostgreSQL")
            return original_sync_execute(session_self, statement, *args, **kwargs)

        with patch.object(Session, "execute", new=failing_sync_execute):
            result = process_invoice_task(str(job_id))

        self.assertIn("failed: advisory lock error", result)

        # 3. Verify job state in database
        async with AsyncSessionLocal() as session:
            job = await session.get(Job, uuid.UUID(job_id))
            self.assertIsNotNone(job)
            self.assertEqual(job.status, JobStatus.FAILED, "Job must be in FAILED status")
            self.assertIn("Database concurrency lock failure", job.error_message or "")
            self.assertNotIn("DUPLICATE", job.error_message or "", "Must not be classified as duplicate")
            self.assertIsNone(job.lease_expires_at, "Lease must be cleared on failure")

            # Check that placeholder invoice was NOT updated with extracted data
            if job.invoice_id:
                self._track_invoice(job.invoice_id)
                placeholder_inv = await session.get(Invoice, job.invoice_id)
                self.assertIsNotNone(placeholder_inv)
                self.assertIsNone(placeholder_inv.total_amount, "Placeholder invoice should not have extracted total amount")

        # 4. Verify that manual retry is permitted for this FAILED job
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            with patch("src.api.router.process_invoice_task.delay"):
                retry_resp = await ac.post(f"/api/v1/jobs/{job_id}/retry")
            self.assertEqual(
                retry_resp.status_code,
                200,
                f"Failed job should be retriable, got {retry_resp.status_code}: {retry_resp.text}",
            )
            self.assertEqual(retry_resp.json()["status"], "PENDING")

        # 5. Verify database reflects PENDING status after manual retry
        async with AsyncSessionLocal() as session:
            job_after = await session.get(Job, uuid.UUID(job_id))
            self.assertEqual(job_after.status, JobStatus.PENDING)

    async def test_03_multi_lock_second_key_failure_rolls_back_cleanly(self):
        """
        Test that when an invoice has both Company and VAT lock keys (2 keys),
        if failure occurs on the second key, the entire transaction rolls back cleanly:
        - HTTP 500 returned
        - No invoice record created
        - Uploaded file removed
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"LF-MULTI-{uid}"
        company = "Multi Lock B.V."
        vat = "NL777000333B01"

        pdf_bytes = generate_invoice_pdf(company, vat, inv_num, "350,00")
        filename = f"lockfail_multi_{uid}.pdf"

        original_async_execute = AsyncSession.execute
        lock_call_count = 0

        async def fail_on_second_lock(session_self, statement, *args, **kwargs):
            nonlocal lock_call_count
            if "pg_advisory_xact_lock" in str(statement):
                lock_call_count += 1
                if lock_call_count == 2:
                    raise RuntimeError("Simulated lock timeout on second key")
            return await original_async_execute(session_self, statement, *args, **kwargs)

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            with patch.object(AsyncSession, "execute", new=fail_on_second_lock):
                resp = await ac.post(
                    "/api/v1/upload-invoice",
                    files={"file": (filename, pdf_bytes, "application/pdf")},
                )

        self.assertEqual(resp.status_code, 500)
        self.assertIn("Database concurrency lock failure", resp.json().get("detail", ""))
        self.assertGreaterEqual(lock_call_count, 2)

        # Verify no invoice was created
        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).where(Invoice.invoice_number == inv_num)
            rows = (await session.execute(stmt)).scalars().all()
            self.assertEqual(len(rows), 0, "No invoice should be persisted when second lock fails!")

        # Verify file was deleted from disk
        upload_path = os.path.join(settings.UPLOAD_DIR, filename)
        self.assertFalse(os.path.exists(upload_path), "Uploaded file should be removed on lock failure!")


if __name__ == "__main__":
    unittest.main()
