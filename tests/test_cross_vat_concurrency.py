import asyncio
import io
import os
import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import select

from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, async_engine
from src.main import app
from src.services.deduplication_service import (
    compute_invoice_lock_key,
    compute_invoice_lock_keys,
)
from src.worker.tasks import process_invoice_task


def generate_invoice_pdf(
    company: str,
    vat: str,
    invoice_number: str,
    total: str = "100,00",
    comment: str = "",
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
    if comment:
        c.drawString(50, height - 180, comment)

    c.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


class TestCrossVATConcurrencySafety(unittest.IsolatedAsyncioTestCase):
    """
    Stage 5.5.10.1 — Cross-VAT Concurrency Safety Integration Tests
    Validates that:
    1. Simultaneous uploads for the same invoice where one has VAT and the other lacks VAT
       are safely serialized and one is rejected as duplicate (409 Conflict).
    2. The reverse ordering produces the exact same serialized duplicate outcome.
    3. Simultaneous uploads sharing the same VAT but different OCR company names are serialized.
    4. Simultaneous uploads for different suppliers with the same invoice number are not blocked.
    5. Asynchronous Celery background processing handles cross-VAT concurrent jobs safely.
    6. compute_invoice_lock_keys returns deterministic, numerically sorted 64-bit integer keys.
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

    async def test_01_cross_vat_concurrency_vat_and_no_vat_serialized(self):
        """
        Scenario 1: Two concurrent uploads for the same invoice (Upload A with VAT, Upload B without VAT).
        The multi-lock strategy serializes both requests on the company+invoice lock key.
        One must return 201 Created and the other must return 409 Conflict.
        Exactly 1 invoice record must exist in PostgreSQL.
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"CONC1-{uid}"
        company = "Bouwpunt"
        vat = "NL857621987B01"

        pdfA = generate_invoice_pdf(company, vat, inv_num, "150,00", comment="Copy with VAT")
        pdfB = generate_invoice_pdf(company, "", inv_num, "150,00", comment="Copy without VAT")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            async def uploadA():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"a_{uid}.pdf", pdfA, "application/pdf")})
            async def uploadB():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"b_{uid}.pdf", pdfB, "application/pdf")})

            resA, resB = await asyncio.gather(uploadA(), uploadB())

        statuses = {resA.status_code, resB.status_code}
        self.assertEqual(statuses, {201, 409}, f"Expected one 201 and one 409, got {statuses}")

        # Track created records
        for res in (resA, resB):
            if res.status_code == 201:
                inv = res.json()["invoice"]
                self._track_invoice(inv["id"])
                self._track_file(inv["stored_filename"])

        # Verify database has exactly 1 row for this invoice number
        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).where(Invoice.invoice_number == inv_num)
            rows = (await session.execute(stmt)).scalars().all()
            self.assertEqual(len(rows), 1, "Exactly one invoice record must be persisted!")

    async def test_02_cross_vat_concurrency_reverse_order(self):
        """
        Scenario 2: Reverse order submission (Upload B without VAT dispatched simultaneously with Upload A with VAT).
        Guarantees that whichever executes first, the second is caught and rejected as duplicate.
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"CONC2-{uid}"
        company = "Betonix"
        vat = "NL123456789B01"

        pdf_no_vat = generate_invoice_pdf(company, "", inv_num, "200,00", comment="No VAT")
        pdf_with_vat = generate_invoice_pdf(company, vat, inv_num, "200,00", comment="With VAT")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            async def upload_no_vat():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"novat_{uid}.pdf", pdf_no_vat, "application/pdf")})
            async def upload_with_vat():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"withvat_{uid}.pdf", pdf_with_vat, "application/pdf")})

            res_novat, res_withvat = await asyncio.gather(upload_no_vat(), upload_with_vat())

        statuses = {res_novat.status_code, res_withvat.status_code}
        self.assertEqual(statuses, {201, 409}, f"Expected one 201 and one 409, got {statuses}")

        for res in (res_novat, res_withvat):
            if res.status_code == 201:
                inv = res.json()["invoice"]
                self._track_invoice(inv["id"])
                self._track_file(inv["stored_filename"])

        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).where(Invoice.invoice_number == inv_num)
            rows = (await session.execute(stmt)).scalars().all()
            self.assertEqual(len(rows), 1)

    async def test_03_same_vat_different_company_names_serialized(self):
        """
        Scenario 3: Simultaneous uploads with identical VAT and invoice number, but different company names
        (e.g. OCR variant 'Bouwpunt Maarn' vs 'Bouwpunt Bouwmaterialen B.V.').
        Both requests share the VAT lock key, serializing execution and rejecting the second as duplicate.
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"CONC3-{uid}"
        vat = "NL857621987B01"

        pdf1 = generate_invoice_pdf("Bouwpunt Maarn", vat, inv_num, "100,00")
        pdf2 = generate_invoice_pdf("Bouwpunt Bouwmaterialen B.V.", vat, inv_num, "100,00")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            async def upload1():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"c1_{uid}.pdf", pdf1, "application/pdf")})
            async def upload2():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"c2_{uid}.pdf", pdf2, "application/pdf")})

            res1, res2 = await asyncio.gather(upload1(), upload2())

        statuses = {res1.status_code, res2.status_code}
        self.assertEqual(statuses, {201, 409})

        for res in (res1, res2):
            if res.status_code == 201:
                inv = res.json()["invoice"]
                self._track_invoice(inv["id"])
                self._track_file(inv["stored_filename"])

        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).where(Invoice.invoice_number == inv_num)
            rows = (await session.execute(stmt)).scalars().all()
            self.assertEqual(len(rows), 1)

    async def test_04_different_suppliers_same_invoice_num_concurrent_success(self):
        """
        Scenario 4: Simultaneous uploads for different suppliers with the SAME invoice number.
        Lock keys are disjoint, allowing non-blocking concurrent execution where both succeed (201 Created).
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"SHARED-{uid}"

        pdf1 = generate_invoice_pdf("Supplier Alpha B.V.", "NL111111111B01", inv_num, "100,00")
        pdf2 = generate_invoice_pdf("Supplier Beta B.V.", "NL222222222B01", inv_num, "200,00")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            async def upload1():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"diff1_{uid}.pdf", pdf1, "application/pdf")})
            async def upload2():
                return await ac.post("/api/v1/upload-invoice", files={"file": (f"diff2_{uid}.pdf", pdf2, "application/pdf")})

            res1, res2 = await asyncio.gather(upload1(), upload2())

        self.assertEqual(res1.status_code, 201)
        self.assertEqual(res2.status_code, 201)

        inv1 = res1.json()["invoice"]
        inv2 = res2.json()["invoice"]
        self._track_invoice(inv1["id"])
        self._track_invoice(inv2["id"])
        self._track_file(inv1["stored_filename"])
        self._track_file(inv2["stored_filename"])

        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).where(Invoice.invoice_number == inv_num)
            rows = (await session.execute(stmt)).scalars().all()
            self.assertEqual(len(rows), 2, "Both distinct supplier invoices must be persisted!")

    async def test_05_cross_vat_celery_async_concurrency(self):
        """
        Scenario 5: Two Celery asynchronous background jobs processing cross-VAT uploads concurrently.
        Both jobs serialize on the company lock; one completes as the canonical invoice,
        the other completes as duplicate (is_duplicate=True, placeholder deleted, duplicate PDF cleaned up).
        """
        uid = uuid.uuid4().hex[:6].upper()
        inv_num = f"ASYNC-CONC-{uid}"
        company = "Async Cross Corp"
        vat = "NL333333333B01"

        pdfA = generate_invoice_pdf(company, vat, inv_num, "300,00", comment="Async with VAT")
        pdfB = generate_invoice_pdf(company, "", inv_num, "300,00", comment="Async no VAT")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # Dispatch both asynchronously (bypassing Celery broker enqueue)
            with patch("src.api.router.process_invoice_task.delay"):
                respA = await ac.post("/api/v1/upload-invoice?async_process=true", files={"file": (f"asyncA_{uid}.pdf", pdfA, "application/pdf")})
                respB = await ac.post("/api/v1/upload-invoice?async_process=true", files={"file": (f"asyncB_{uid}.pdf", pdfB, "application/pdf")})

            self.assertEqual(respA.status_code, 202)
            self.assertEqual(respB.status_code, 202)

            job_id_A = respA.json()["job_id"]
            job_id_B = respB.json()["job_id"]
            self._track_job(job_id_A)
            self._track_job(job_id_B)
            self._track_file(respA.json()["filename"])
            self._track_file(respB.json()["filename"])

        # Execute both Celery tasks concurrently using a ThreadPoolExecutor
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=2) as executor:
            futA = loop.run_in_executor(executor, process_invoice_task, str(job_id_A))
            futB = loop.run_in_executor(executor, process_invoice_task, str(job_id_B))
            results = await asyncio.gather(futA, futB)

        # One should complete successfully as new, one as duplicate
        has_new = any("completed successfully" in r for r in results)
        has_dup = any("duplicate of invoice" in r for r in results)
        self.assertTrue(has_new, f"One job should complete normally, got: {results}")
        self.assertTrue(has_dup, f"One job should resolve as duplicate, got: {results}")

        # Check database: exactly 1 invoice persisted
        async with AsyncSessionLocal() as session:
            stmt = select(Invoice).where(Invoice.invoice_number == inv_num)
            rows = (await session.execute(stmt)).scalars().all()
            self.assertEqual(len(rows), 1, "Only 1 invoice should remain in DB (placeholder deleted)!")
            canonical_id = rows[0].id
            self._track_invoice(canonical_id)

            # Both jobs must have status COMPLETED
            jobA = await session.get(Job, uuid.UUID(job_id_A))
            jobB = await session.get(Job, uuid.UUID(job_id_B))
            self.assertEqual(jobA.status, JobStatus.COMPLETED)
            self.assertEqual(jobB.status, JobStatus.COMPLETED)

            # One job has error_message=None, one has DUPLICATE
            errs = [jobA.error_message, jobB.error_message]
            self.assertTrue(any(e is None for e in errs))
            self.assertTrue(any(e and "DUPLICATE:" in e for e in errs))

    def test_06_compute_invoice_lock_keys_deterministic_order(self):
        """
        Scenario 6: Unit verification of compute_invoice_lock_keys properties:
        - When VAT exists: returns 2 keys sorted in numerical order (k1 < k2).
        - When VAT is missing: returns 1 key for company.
        - When Company is missing: returns 1 key for VAT.
        - When invoice number is missing: returns [].
        - compute_invoice_lock_key returns the first key or None.
        """
        # Both company and VAT
        keys_both = compute_invoice_lock_keys("BOUWPUNT", "NL857621987B01", "INV-100")
        self.assertEqual(len(keys_both), 2)
        self.assertEqual(keys_both, sorted(keys_both))
        self.assertLess(keys_both[0], keys_both[1])

        # Company only
        keys_comp = compute_invoice_lock_keys("BOUWPUNT", None, "INV-100")
        self.assertEqual(len(keys_comp), 1)

        # Cross-VAT sharing: keys_comp[0] MUST be in keys_both
        self.assertIn(keys_comp[0], keys_both)

        # VAT only
        keys_vat = compute_invoice_lock_keys(None, "NL857621987B01", "INV-100")
        self.assertEqual(len(keys_vat), 1)
        self.assertIn(keys_vat[0], keys_both)

        # Missing invoice number
        self.assertEqual(compute_invoice_lock_keys("BOUWPUNT", "NL857621987B01", None), [])
        self.assertEqual(compute_invoice_lock_keys("BOUWPUNT", "NL857621987B01", ""), [])

        # Backward compatibility
        single_key = compute_invoice_lock_key("BOUWPUNT", "NL857621987B01", "INV-100")
        self.assertEqual(single_key, keys_both[0])
        self.assertIsNone(compute_invoice_lock_key("BOUWPUNT", "NL857621987B01", None))
