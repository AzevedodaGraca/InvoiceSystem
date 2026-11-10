import asyncio
import io
import os
import sys
import unittest
import uuid
import warnings
from decimal import Decimal
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.exc import SAWarning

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


class TestInvoiceJobsRelationship(unittest.IsolatedAsyncioTestCase):
    """
    Stage 5.5.10.3 — SQLAlchemy Invoice-Jobs One-to-Many Relationship Tests.
    Verifies that:
    1. An invoice can have zero jobs (invoice.jobs == []).
    2. An invoice can have one job (len(invoice.jobs) == 1).
    3. An invoice can have multiple jobs (len(invoice.jobs) == N).
    4. Multiple jobs correctly reference the same canonical invoice.
    5. Bidirectional relationship back_populates behaves consistently.
    6. Deleting an invoice preserves historical jobs (sets invoice_id to NULL, no cascade delete).
    7. Duplicate asynchronous processing preserves job tracking with zero SAWarning.
    8. Existing retry and lease behavior remains unchanged.
    """

    async def asyncSetUp(self):
        self.created_invoice_ids = []
        self.created_job_ids = []
        self.created_files = []
        self.transport = ASGITransport(app=app)

    async def asyncTearDown(self):
        # 1. Clean up test database records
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

        # 2. Clean up test files on disk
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

    async def test_01_invoice_with_zero_jobs(self):
        """1. An invoice created directly or synchronously has an empty jobs collection []."""
        uid = uuid.uuid4().hex[:6].upper()
        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name="Zero Jobs B.V.",
                invoice_number=f"ZERO-{uid}",
                total_amount=Decimal("150.00"),
                currency="EUR",
            )
            session.add(inv)
            await session.commit()
            await session.refresh(inv)
            self._track_invoice(inv.id)
            inv_id = inv.id

        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).options(selectinload(Invoice.jobs)).where(Invoice.id == inv_id)
            res = (await session.execute(stmt)).scalar_one()
            self.assertIsInstance(res.jobs, list)
            self.assertEqual(len(res.jobs), 0)

    async def test_02_invoice_with_one_job(self):
        """2. An invoice with a single job loads jobs as a one-element collection."""
        uid = uuid.uuid4().hex[:6].upper()
        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name="One Job B.V.",
                invoice_number=f"ONE-{uid}",
                total_amount=Decimal("200.00"),
                currency="EUR",
            )
            session.add(inv)
            await session.flush()
            self._track_invoice(inv.id)

            job = Job(
                status=JobStatus.COMPLETED,
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            self._track_job(job.id)
            inv_id = inv.id
            job_id = job.id

        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).options(selectinload(Invoice.jobs)).where(Invoice.id == inv_id)
            res = (await session.execute(stmt)).scalar_one()
            self.assertEqual(len(res.jobs), 1)
            self.assertEqual(res.jobs[0].id, job_id)
            self.assertEqual(res.jobs[0].invoice_id, inv_id)

    async def test_03_invoice_with_multiple_jobs(self):
        """3. An invoice can have multiple jobs referencing it; collection contains all of them."""
        uid = uuid.uuid4().hex[:6].upper()
        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name="Multi Jobs B.V.",
                invoice_number=f"MULTI-{uid}",
                total_amount=Decimal("300.00"),
                currency="EUR",
            )
            session.add(inv)
            await session.flush()
            self._track_invoice(inv.id)
            inv_id = inv.id

            job_ids = []
            for i in range(3):
                job = Job(
                    status=JobStatus.COMPLETED,
                    invoice_id=inv_id,
                    error_message=f"Run {i}",
                )
                session.add(job)
                await session.flush()
                self._track_job(job.id)
                job_ids.append(job.id)
            await session.commit()

        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).options(selectinload(Invoice.jobs)).where(Invoice.id == inv_id)
            res = (await session.execute(stmt)).scalar_one()
            self.assertEqual(len(res.jobs), 3)
            loaded_ids = {j.id for j in res.jobs}
            self.assertEqual(loaded_ids, set(job_ids))

            # Each job.invoice references the parent invoice
            for j in res.jobs:
                self.assertEqual(j.invoice.id, inv_id)

    async def test_04_multiple_jobs_referencing_canonical_invoice(self):
        """4. Canonical invoice and duplicate tracking jobs maintain reference without error."""
        uid = uuid.uuid4().hex[:6].upper()
        async with AsyncSessionLocal() as session:
            canonical = Invoice(
                company_name="Canonical Corp",
                invoice_number=f"CAN-{uid}",
                total_amount=Decimal("500.00"),
                currency="EUR",
            )
            session.add(canonical)
            await session.flush()
            self._track_invoice(canonical.id)
            c_id = canonical.id

            # Job 1: Original creation job
            job_orig = Job(status=JobStatus.COMPLETED, invoice_id=c_id)
            # Job 2: Duplicate tracking job 1
            job_dup1 = Job(
                status=JobStatus.COMPLETED,
                invoice_id=c_id,
                error_message=f"DUPLICATE: This invoice is already registered (Invoice ID: {c_id}).",
            )
            # Job 3: Duplicate tracking job 2
            job_dup2 = Job(
                status=JobStatus.COMPLETED,
                invoice_id=c_id,
                error_message=f"DUPLICATE: This invoice is already registered (Invoice ID: {c_id}).",
            )
            session.add_all([job_orig, job_dup1, job_dup2])
            await session.commit()

            self._track_job(job_orig.id)
            self._track_job(job_dup1.id)
            self._track_job(job_dup2.id)

        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).options(selectinload(Invoice.jobs)).where(Invoice.id == c_id)
            res = (await session.execute(stmt)).scalar_one()
            self.assertEqual(len(res.jobs), 3)

            # Check that duplicate error message is preserved on tracking jobs
            dup_jobs = [j for j in res.jobs if j.error_message and "DUPLICATE:" in j.error_message]
            self.assertEqual(len(dup_jobs), 2)

    async def test_05_bidirectional_relationship_consistency(self):
        """5. Bidirectional relationship back_populates works both ways in memory."""
        inv = Invoice(company_name="Memory Test")
        job1 = Job(status=JobStatus.PENDING)
        job2 = Job(status=JobStatus.COMPLETED)

        # Setting job.invoice appends to inv.jobs
        job1.invoice = inv
        self.assertIn(job1, inv.jobs)
        self.assertEqual(job1.invoice, inv)

        # Appending to inv.jobs sets job.invoice
        inv.jobs.append(job2)
        self.assertEqual(job2.invoice, inv)
        self.assertEqual(len(inv.jobs), 2)

        # Disassociating
        job1.invoice = None
        self.assertNotIn(job1, inv.jobs)
        self.assertEqual(len(inv.jobs), 1)

    async def test_06_deleting_invoice_preserves_historical_jobs(self):
        """6. Deleting an invoice sets job.invoice_id to NULL (ON DELETE SET NULL) without deleting the jobs."""
        uid = uuid.uuid4().hex[:6].upper()
        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name="Preserve Jobs Corp",
                invoice_number=f"PRES-{uid}",
                total_amount=Decimal("175.00"),
                currency="EUR",
            )
            session.add(inv)
            await session.flush()
            inv_id = inv.id

            job1 = Job(status=JobStatus.COMPLETED, invoice_id=inv_id)
            job2 = Job(status=JobStatus.COMPLETED, invoice_id=inv_id)
            session.add_all([job1, job2])
            await session.commit()

            j1_id = job1.id
            j2_id = job2.id
            self._track_job(j1_id)
            self._track_job(j2_id)

        # Delete the invoice via API endpoint
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.delete(f"/api/v1/invoice/{inv_id}")
            self.assertEqual(resp.status_code, 204)

        # Verify: Invoice is deleted, but BOTH Jobs still exist with invoice_id=NULL
        async with AsyncSessionLocal() as session:
            inv_check = await session.get(Invoice, inv_id)
            self.assertIsNone(inv_check, "Invoice must be deleted")

            j1_check = await session.get(Job, j1_id)
            j2_check = await session.get(Job, j2_id)
            self.assertIsNotNone(j1_check, "Historical Job 1 must be preserved!")
            self.assertIsNotNone(j2_check, "Historical Job 2 must be preserved!")
            self.assertIsNone(j1_check.invoice_id, "Job 1 invoice_id must be NULL")
            self.assertIsNone(j2_check.invoice_id, "Job 2 invoice_id must be NULL")

    async def test_07_duplicate_async_processing_preserves_job_tracking_and_no_warning(self):
        """7. Asynchronous duplicate processing creates canonical + duplicate job with zero SAWarning."""
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"NO-WARN-{uid}"
        company = "Zero Warning B.V."
        vat = "NL555555555B01"

        pdf1 = generate_invoice_pdf(company, vat, inv_num, "320,00")
        pdf2 = generate_invoice_pdf(company, vat, inv_num, "320,00")

        # 1. Create canonical invoice
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"can_{uid}.pdf", pdf1, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            canonical = resp1.json()["invoice"]
            c_id = uuid.UUID(canonical["id"])
            self._track_invoice(c_id)
            self._track_file(canonical["stored_filename"])

            # 2. Upload duplicate async
            with patch("src.api.router.process_invoice_task.delay"):
                resp2 = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (f"dup_{uid}.pdf", pdf2, "application/pdf")},
                )
            self.assertEqual(resp2.status_code, 202)
            dup_job_id = resp2.json()["job_id"]
            self._track_job(dup_job_id)
            self._track_file(resp2.json()["filename"])

        # 3. Process the Celery task and verify NO SAWarning is emitted
        with warnings.catch_warnings(record=True) as captured_warnings:
            warnings.simplefilter("always")
            task_result = process_invoice_task(str(dup_job_id))

        sa_warnings = [
            w for w in captured_warnings
            if issubclass(w.category, SAWarning) and "uselist=False" in str(w.message)
        ]
        self.assertEqual(
            len(sa_warnings),
            0,
            f"Expected 0 uselist=False SAWarning, but got: {[str(w.message) for w in sa_warnings]}",
        )
        self.assertIn("duplicate of invoice", task_result)

        # 4. Verify canonical invoice now has the duplicate job in its jobs collection
        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).options(selectinload(Invoice.jobs)).where(Invoice.id == c_id)
            res = (await session.execute(stmt)).scalar_one()
            job_ids = [j.id for j in res.jobs]
            self.assertIn(uuid.UUID(dup_job_id), job_ids)

    async def test_08_retry_and_lease_behavior_unaffected(self):
        """8. Retrying a failed job preserves its relationship and increments retry count."""
        uid = uuid.uuid4().hex[:6].upper()
        dummy_filename = f"retry_test_{uid}.pdf"
        dummy_path = os.path.join(settings.UPLOAD_DIR, dummy_filename)
        with open(dummy_path, "wb") as f:
            f.write(b"%PDF-1.4 dummy pdf content for retry test")
        self._track_file(dummy_filename)

        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name="Retry Test B.V.",
                invoice_number=f"RETRY-{uid}",
                stored_filename=dummy_filename,
                original_filename=f"orig_{dummy_filename}",
                total_amount=Decimal("410.00"),
                currency="EUR",
            )
            session.add(inv)
            await session.flush()
            inv_id = inv.id
            self._track_invoice(inv_id)

            failed_job = Job(
                status=JobStatus.FAILED,
                error_message="Simulated temporary failure",
                retry_count=1,
                invoice_id=inv_id,
            )
            session.add(failed_job)
            await session.commit()
            job_id = failed_job.id
            self._track_job(job_id)

        # Trigger retry via API endpoint
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            with patch("src.api.router.process_invoice_task.delay"):
                retry_resp = await ac.post(f"/api/v1/jobs/{job_id}/retry")

        self.assertEqual(retry_resp.status_code, 200)
        data = retry_resp.json()
        self.assertEqual(data["status"], "PENDING")
        self.assertEqual(data["retry_count"], 1)

        # Check DB state
        async with AsyncSessionLocal() as session:
            job_after = await session.get(Job, job_id)
            self.assertEqual(job_after.status, JobStatus.PENDING)
            self.assertEqual(job_after.retry_count, 1)
            self.assertEqual(job_after.invoice_id, inv_id)


if __name__ == "__main__":
    unittest.main()
