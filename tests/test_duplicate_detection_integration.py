import asyncio
import io
import os
import sys
import unittest
import uuid
from decimal import Decimal
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import select, func, text as sa_text
from sqlalchemy.exc import IntegrityError

from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, async_engine
from src.main import app
from src.services.deduplication_service import (
    compute_normalized_identity,
    compute_invoice_lock_key,
    find_duplicate_invoice,
    find_duplicate_invoice_async,
    normalize_company_name,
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


class TestDuplicateDetectionIntegration(unittest.IsolatedAsyncioTestCase):
    """
    Stage 5.5.10 Integration Test Suite:
    Tests synchronous and asynchronous duplicate detection, concurrency advisory locks,
    unique constraint collision handling, disk file cleanup, and frontend response schemas.
    """

    async def asyncSetUp(self):
        self.created_invoice_ids = []
        self.created_job_ids = []
        self.created_files = []
        self.transport = ASGITransport(app=app)

    async def asyncTearDown(self):
        # 1. Clean up jobs and invoices from DB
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

    # =========================================================================
    # Synchronous Uploads (Tests 1 - 10)
    # =========================================================================

    async def test_01_sync_new_invoice_success(self):
        """1. New invoice upload succeeds (201 Created) and populates normalized columns."""
        unique_id = uuid.uuid4().hex[:6].upper()
        inv_num = f"SYNC-{unique_id}"
        pdf_bytes = generate_invoice_pdf("Gamma Industries B.V.", "NL987654321B01", inv_num, "250,00")
        filename = f"gamma_{unique_id}.pdf"

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        inv_data = data.get("invoice")
        self.assertIsNotNone(inv_data)
        inv_id = uuid.UUID(inv_data["id"])
        self._track_invoice(inv_id)
        self._track_file(inv_data["stored_filename"])

        # Check DB directly to ensure normalized columns were populated
        async with AsyncSessionLocal() as session:
            inv = await session.get(Invoice, inv_id)
            self.assertIsNotNone(inv)
            self.assertEqual(inv.normalized_company_name, "GAMMA INDUSTRIES B V")
            self.assertEqual(inv.normalized_vat_number, "NL987654321B01")
            self.assertEqual(inv.normalized_invoice_number, inv_num)

    async def test_02_sync_exact_pdf_duplicate(self):
        """2. Exact PDF duplicate returns 409 Conflict with duplicate response schema."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"EXACT-{unique_id}"
        pdf_bytes = generate_invoice_pdf("Exact Match N.V.", "NL112233445B01", inv_num, "500,00")
        filename = f"exact_{unique_id}.pdf"

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # 1st upload
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            inv1 = resp1.json()["invoice"]
            self._track_invoice(inv1["id"])
            self._track_file(inv1["stored_filename"])

            # 2nd upload (same exact PDF bytes)
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        self.assertEqual(resp2.status_code, 409)
        data2 = resp2.json()
        self.assertEqual(data2.get("status"), "duplicate")
        self.assertEqual(data2.get("message"), "This invoice is already registered.")
        self.assertIn("identical content has already been uploaded", data2.get("detail", ""))
        self.assertIsNotNone(data2.get("existing_invoice"))
        self.assertEqual(data2["existing_invoice"]["id"], inv1["id"])

    async def test_03_sync_semantic_duplicate_with_vat_and_invoice_num(self):
        """3. Semantic duplicate with same VAT and invoice number returns 409 Conflict."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"SEM-VAT-{unique_id}"
        vat = "NL857621987B01"

        # 1st upload: "Bouwpunt Maarn"
        pdf1 = generate_invoice_pdf("Bouwpunt Maarn", vat, inv_num, "100,00", comment="First copy")
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"bp1_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            inv1 = resp1.json()["invoice"]
            self._track_invoice(inv1["id"])
            self._track_file(inv1["stored_filename"])

            # 2nd upload: Different layout / comment, but same VAT and invoice number
            pdf2 = generate_invoice_pdf("Bouwpunt Bouwmaterialen B.V.", "NL 857.621.987.B01", inv_num, "100,00", comment="Second copy revised")
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"bp2_{unique_id}.pdf", pdf2, "application/pdf")},
            )

        self.assertEqual(resp2.status_code, 409)
        data2 = resp2.json()
        self.assertEqual(data2.get("status"), "duplicate")
        self.assertEqual(data2.get("message"), "This invoice is already registered.")
        self.assertIsNotNone(data2.get("existing_invoice"))
        self.assertEqual(data2["existing_invoice"]["id"], inv1["id"])

    async def test_04_sync_semantic_duplicate_company_and_invoice_num_missing_vat(self):
        """4. Semantic duplicate with same company and invoice number (when VAT is missing) returns 409."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"SEM-NOVAT-{unique_id}"

        # 1st upload: No VAT
        pdf1 = generate_invoice_pdf("Delta Solutions", "", inv_num, "300,00", comment="Original")
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"delta1_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            inv1 = resp1.json()["invoice"]
            self._track_invoice(inv1["id"])
            self._track_file(inv1["stored_filename"])

            # 2nd upload: No VAT, same company name
            pdf2 = generate_invoice_pdf("Delta Solutions", "", inv_num, "300,00", comment="Copy revised")
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"delta2_{unique_id}.pdf", pdf2, "application/pdf")},
            )

        self.assertEqual(resp2.status_code, 409)
        data2 = resp2.json()
        self.assertEqual(data2.get("status"), "duplicate")
        self.assertEqual(data2["existing_invoice"]["id"], inv1["id"])

    async def test_05_sync_same_invoice_num_different_vat_allowed(self):
        """5. Invoices with same invoice number but different VAT numbers are permitted as separate invoices."""
        unique_id = uuid.uuid4().hex[:6]
        shared_inv_num = f"DIFF-{unique_id}"

        pdf1 = generate_invoice_pdf("Supplier A B.V.", "NL111111111B01", shared_inv_num, "150,00")
        pdf2 = generate_invoice_pdf("Supplier B B.V.", "NL222222222B01", shared_inv_num, "250,00")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"supA_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"supB_{unique_id}.pdf", pdf2, "application/pdf")},
            )

        self.assertEqual(resp1.status_code, 201)
        self.assertEqual(resp2.status_code, 201)
        inv1 = resp1.json()["invoice"]
        inv2 = resp2.json()["invoice"]
        self._track_invoice(inv1["id"])
        self._track_invoice(inv2["id"])
        self._track_file(inv1["stored_filename"])
        self._track_file(inv2["stored_filename"])
        self.assertNotEqual(inv1["id"], inv2["id"])

    async def test_06_sync_same_supplier_different_invoice_num_allowed(self):
        """6. Invoices with same supplier but different invoice numbers are permitted."""
        unique_id = uuid.uuid4().hex[:6]
        vat = "NL333333333B01"

        pdf1 = generate_invoice_pdf("Supplier C B.V.", vat, f"INVA-{unique_id}", "100,00")
        pdf2 = generate_invoice_pdf("Supplier C B.V.", vat, f"INVB-{unique_id}", "200,00")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"supC1_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"supC2_{unique_id}.pdf", pdf2, "application/pdf")},
            )

        self.assertEqual(resp1.status_code, 201)
        self.assertEqual(resp2.status_code, 201)
        inv1 = resp1.json()["invoice"]
        inv2 = resp2.json()["invoice"]
        self._track_invoice(inv1["id"])
        self._track_invoice(inv2["id"])
        self._track_file(inv1["stored_filename"])
        self._track_file(inv2["stored_filename"])
        self.assertNotEqual(inv1["id"], inv2["id"])

    async def test_07_sync_leading_zeros_preserved_and_distinguished(self):
        """7. Normalization preserves leading zeros; '00123' and '123' are distinguished."""
        unique_id = uuid.uuid4().hex[:4]
        vat = "NL444444444B01"

        pdf1 = generate_invoice_pdf("Leading Zero Corp", vat, f"00{unique_id}", "100,00")
        pdf2 = generate_invoice_pdf("Leading Zero Corp", vat, f"{unique_id}", "100,00")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"zero1_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"zero2_{unique_id}.pdf", pdf2, "application/pdf")},
            )

        self.assertEqual(resp1.status_code, 201)
        self.assertEqual(resp2.status_code, 201)
        inv1 = resp1.json()["invoice"]
        inv2 = resp2.json()["invoice"]
        self._track_invoice(inv1["id"])
        self._track_invoice(inv2["id"])
        self._track_file(inv1["stored_filename"])
        self._track_file(inv2["stored_filename"])
        self.assertNotEqual(inv1["id"], inv2["id"])

    async def test_08_sync_unnumbered_invoices_never_matched(self):
        """8. Invoices without invoice numbers are never matched as duplicates against each other."""
        unique_id = uuid.uuid4().hex[:6]
        vat = "NL555555555B01"

        pdf1 = generate_invoice_pdf("Unnumbered Supplier", vat, "", "120,00", comment=f"Receipt 1 {unique_id}")
        pdf2 = generate_invoice_pdf("Unnumbered Supplier", vat, "", "120,00", comment=f"Receipt 2 {unique_id}")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"unnum1_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"unnum2_{unique_id}.pdf", pdf2, "application/pdf")},
            )

        self.assertEqual(resp1.status_code, 201)
        self.assertEqual(resp2.status_code, 201)
        inv1 = resp1.json()["invoice"]
        inv2 = resp2.json()["invoice"]
        self._track_invoice(inv1["id"])
        self._track_invoice(inv2["id"])
        self._track_file(inv1["stored_filename"])
        self._track_file(inv2["stored_filename"])
        self.assertNotEqual(inv1["id"], inv2["id"])

    async def test_09_sync_duplicate_rejection_no_new_db_record(self):
        """9. Rejection of duplicate ensures no new invoice record is added to PostgreSQL."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"COUNT-{unique_id}"
        vat = "NL666666666B01"

        pdf1 = generate_invoice_pdf("Count Corp", vat, inv_num, "100,00", comment="Original")
        pdf2 = generate_invoice_pdf("Count Corp", vat, inv_num, "100,00", comment="Duplicate attempt")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"count1_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            inv1 = resp1.json()["invoice"]
            self._track_invoice(inv1["id"])
            self._track_file(inv1["stored_filename"])

            # Check DB count before
            async with AsyncSessionLocal() as session:
                count_before = (await session.execute(select(func.count(Invoice.id)))).scalar()

            # Upload duplicate
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"count2_{unique_id}.pdf", pdf2, "application/pdf")},
            )
            self.assertEqual(resp2.status_code, 409)

            # Check DB count after
            async with AsyncSessionLocal() as session:
                count_after = (await session.execute(select(func.count(Invoice.id)))).scalar()

        self.assertEqual(count_before, count_after)

    async def test_10_sync_duplicate_rejection_cleans_temp_file_preserves_canonical(self):
        """10. Rejected upload deletes temporary PDF while preserving canonical PDF."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"FCLEAN-{unique_id}"
        vat = "NL777777777B01"

        pdf1 = generate_invoice_pdf("File Clean B.V.", vat, inv_num, "100,00", comment="Original")
        pdf2 = generate_invoice_pdf("File Clean B.V.", vat, inv_num, "100,00", comment="Copy")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"orig_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            inv1 = resp1.json()["invoice"]
            self._track_invoice(inv1["id"])
            self._track_file(inv1["stored_filename"])
            canonical_path = os.path.join(settings.UPLOAD_DIR, inv1["stored_filename"])

            # Verify canonical file exists
            self.assertTrue(os.path.isfile(canonical_path))

            # List files in upload dir before duplicate attempt
            files_before = set(os.listdir(settings.UPLOAD_DIR))

            # Upload duplicate
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"dup_{unique_id}.pdf", pdf2, "application/pdf")},
            )
            self.assertEqual(resp2.status_code, 409)

            # List files after duplicate attempt
            files_after = set(os.listdir(settings.UPLOAD_DIR))

        # The canonical file must still exist
        self.assertTrue(os.path.isfile(canonical_path))
        # No extra file should remain in uploads directory
        self.assertEqual(files_before, files_after)

    # =========================================================================
    # Asynchronous Celery Uploads (Tests 11 - 16)
    # =========================================================================

    async def test_11_async_new_invoice_success(self):
        """11. New async invoice upload completes with JobStatus.COMPLETED and normalized columns."""
        unique_id = uuid.uuid4().hex[:6].upper()
        inv_num = f"A1-{unique_id}"
        pdf_bytes = generate_invoice_pdf("Async Works B.V.", "NL888888888B01", inv_num, "350,00")
        filename = f"async_new_{unique_id}.pdf"

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            with patch("src.api.router.process_invoice_task.delay"):
                resp = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (filename, pdf_bytes, "application/pdf")},
                )

        self.assertEqual(resp.status_code, 202)
        data = resp.json()
        job_id = data["job_id"]
        inv_id = data["invoice"]["id"]
        self._track_job(job_id)
        self._track_invoice(inv_id)
        self._track_file(data["filename"])

        # Execute Celery task synchronously
        task_res = process_invoice_task(str(job_id))
        self.assertIn("completed successfully", task_res)

        # Verify Job state
        async with AsyncSessionLocal() as session:
            job = await session.get(Job, uuid.UUID(job_id))
            self.assertEqual(job.status, JobStatus.COMPLETED)
            self.assertIsNone(job.error_message)

            inv = await session.get(Invoice, uuid.UUID(inv_id))
            self.assertIsNotNone(inv)
            self.assertEqual(inv.normalized_company_name, "ASYNC WORKS B V")
            self.assertEqual(inv.normalized_vat_number, "NL888888888B01")
            self.assertEqual(inv.normalized_invoice_number, inv_num)

    async def test_12_async_duplicate_detection_terminal_outcome(self):
        """12. Duplicate async invoice completes with COMPLETED, error_message pointing to canonical.id."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"A2-{unique_id}"
        vat = "NL999999999B01"

        # 1. Create canonical invoice
        pdf1 = generate_invoice_pdf("Canonical Async B.V.", vat, inv_num, "400,00", comment="Canonical")
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"can_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            canonical = resp1.json()["invoice"]
            self._track_invoice(canonical["id"])
            self._track_file(canonical["stored_filename"])

            # 2. Upload duplicate async
            pdf2 = generate_invoice_pdf("Canonical Async B.V.", vat, inv_num, "400,00", comment="Duplicate copy")
            with patch("src.api.router.process_invoice_task.delay"):
                resp2 = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (f"dup_{unique_id}.pdf", pdf2, "application/pdf")},
                )
            self.assertEqual(resp2.status_code, 202)
            dup_job_id = resp2.json()["job_id"]
            self._track_job(dup_job_id)

        # 3. Process Celery task for the duplicate
        task_res = process_invoice_task(str(dup_job_id))
        self.assertIn("duplicate of invoice", task_res)
        self.assertIn(canonical["id"], task_res)

        # 4. Verify Job state
        async with AsyncSessionLocal() as session:
            job = await session.get(Job, uuid.UUID(dup_job_id))
            self.assertEqual(job.status, JobStatus.COMPLETED)
            self.assertEqual(str(job.invoice_id), canonical["id"])
            self.assertIsNotNone(job.error_message)
            self.assertTrue(job.error_message.startswith("DUPLICATE:"))
            self.assertIn(canonical["id"], job.error_message)
            self.assertIsNone(job.lease_expires_at)

    async def test_13_async_duplicate_cleans_placeholder_invoice(self):
        """13. Duplicate async invoice cleans up placeholder invoice created at dispatch."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"A3-{unique_id}"
        vat = "NL101010101B01"

        pdf1 = generate_invoice_pdf("Placeholder Corp", vat, inv_num, "100,00", comment="Canonical")
        pdf2 = generate_invoice_pdf("Placeholder Corp", vat, inv_num, "100,00", comment="Duplicate")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"can_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            canonical = resp1.json()["invoice"]
            self._track_invoice(canonical["id"])
            self._track_file(canonical["stored_filename"])

            with patch("src.api.router.process_invoice_task.delay"):
                resp2 = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (f"dup_{unique_id}.pdf", pdf2, "application/pdf")},
                )
            dup_job_id = resp2.json()["job_id"]
            placeholder_inv_id = resp2.json()["invoice"]["id"]
            self._track_job(dup_job_id)

        # Execute task
        process_invoice_task(str(dup_job_id))

        # Check that placeholder_inv_id no longer exists in DB
        async with AsyncSessionLocal() as session:
            ph_inv = await session.get(Invoice, uuid.UUID(placeholder_inv_id))
            self.assertIsNone(ph_inv)

            # Canonical invoice still exists
            can_inv = await session.get(Invoice, uuid.UUID(canonical["id"]))
            self.assertIsNotNone(can_inv)

    async def test_14_async_duplicate_not_marked_failed_no_retries(self):
        """14. Duplicate async invoice is not marked FAILED and does not trigger retry attempts."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"A4-{unique_id}"
        vat = "NL121212121B01"

        pdf1 = generate_invoice_pdf("No Fail B.V.", vat, inv_num, "200,00", comment="Canonical")
        pdf2 = generate_invoice_pdf("No Fail B.V.", vat, inv_num, "200,00", comment="Duplicate")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"can_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            canonical = resp1.json()["invoice"]
            self._track_invoice(canonical["id"])
            self._track_file(canonical["stored_filename"])

            with patch("src.api.router.process_invoice_task.delay"):
                resp2 = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (f"dup_{unique_id}.pdf", pdf2, "application/pdf")},
                )
            dup_job_id = resp2.json()["job_id"]
            self._track_job(dup_job_id)

        # Run task
        process_invoice_task(str(dup_job_id))

        # Attempt manual retry via API
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            retry_resp = await ac.post(f"/api/v1/jobs/{dup_job_id}/retry")

        # Retry MUST be rejected because status is COMPLETED
        self.assertEqual(retry_resp.status_code, 409)
        self.assertIn("Cannot retry", retry_resp.json().get("detail", ""))

    async def test_15_async_duplicate_cleans_uploaded_pdf_preserves_canonical(self):
        """15. Duplicate async upload deletes temporary duplicate PDF and preserves canonical PDF."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"A5-{unique_id}"
        vat = "NL131313131B01"

        pdf1 = generate_invoice_pdf("Async Clean B.V.", vat, inv_num, "300,00", comment="Canonical")
        pdf2 = generate_invoice_pdf("Async Clean B.V.", vat, inv_num, "300,00", comment="Duplicate")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"can_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            canonical = resp1.json()["invoice"]
            self._track_invoice(canonical["id"])
            self._track_file(canonical["stored_filename"])
            canonical_path = os.path.join(settings.UPLOAD_DIR, canonical["stored_filename"])

            with patch("src.api.router.process_invoice_task.delay"):
                resp2 = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (f"dup_{unique_id}.pdf", pdf2, "application/pdf")},
                )
            dup_filename = resp2.json()["filename"]
            dup_job_id = resp2.json()["job_id"]
            self._track_job(dup_job_id)
            dup_path = os.path.join(settings.UPLOAD_DIR, dup_filename)

        # Before Celery task runs, both files exist on disk
        self.assertTrue(os.path.isfile(canonical_path))
        self.assertTrue(os.path.isfile(dup_path))

        # Run task
        process_invoice_task(str(dup_job_id))

        # After task runs: canonical must still exist, duplicate file must be deleted
        self.assertTrue(os.path.isfile(canonical_path))
        self.assertFalse(os.path.exists(dup_path))

    async def test_16_async_job_history_and_api_representation(self):
        """16. GET /jobs/{job_id} returns is_duplicate=True and existing_invoice for duplicate job."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"A6-{unique_id}"
        vat = "NL141414141B01"

        pdf1 = generate_invoice_pdf("History Corp", vat, inv_num, "450,00", comment="Canonical")
        pdf2 = generate_invoice_pdf("History Corp", vat, inv_num, "450,00", comment="Duplicate")

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"can_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            canonical = resp1.json()["invoice"]
            self._track_invoice(canonical["id"])
            self._track_file(canonical["stored_filename"])

            with patch("src.api.router.process_invoice_task.delay"):
                resp2 = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (f"dup_{unique_id}.pdf", pdf2, "application/pdf")},
                )
            dup_job_id = resp2.json()["job_id"]
            self._track_job(dup_job_id)

        process_invoice_task(str(dup_job_id))

        # Query GET /jobs/{job_id}
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            job_resp = await ac.get(f"/api/v1/jobs/{dup_job_id}")

        self.assertEqual(job_resp.status_code, 200)
        job_data = job_resp.json()
        self.assertEqual(job_data["status"], "COMPLETED")
        self.assertTrue(job_data.get("is_duplicate"))
        self.assertIsNotNone(job_data.get("existing_invoice"))
        self.assertEqual(job_data["existing_invoice"]["id"], canonical["id"])
        self.assertIn("DUPLICATE:", job_data.get("error_message", ""))

    # =========================================================================
    # Concurrency & Edge Cases (Tests 17 - 20)
    # =========================================================================

    async def test_17_concurrency_advisory_lock_serialization(self):
        """17. Advisory lock key generation and PostgreSQL advisory lock execution."""
        company = "Advisory Test B.V."
        vat = "NL151515151B01"
        inv_num = "LOCK-001"

        key = compute_invoice_lock_key(company, vat, inv_num)
        self.assertIsNotNone(key)
        self.assertIsInstance(key, int)
        # Must fit within signed 64-bit integer
        self.assertGreaterEqual(key, -2**63)
        self.assertLess(key, 2**63)

        # Test acquiring pg_advisory_xact_lock in Postgres
        async with AsyncSessionLocal() as session:
            bind = session.get_bind()
            if bind.dialect.name == "postgresql":
                res = await session.execute(sa_text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
                self.assertIsNotNone(res)

    def test_18_concurrency_different_suppliers_non_blocking(self):
        """18. Different suppliers or invoice numbers produce different advisory lock keys."""
        inv_num = "SHARED-NUM"
        key1 = compute_invoice_lock_key("Supplier 1", "NL111111111B01", inv_num)
        key2 = compute_invoice_lock_key("Supplier 2", "NL222222222B01", inv_num)
        self.assertNotEqual(key1, key2)

        # Same supplier, different invoice numbers
        key3 = compute_invoice_lock_key("Supplier 1", "NL111111111B01", "INV-100")
        key4 = compute_invoice_lock_key("Supplier 1", "NL111111111B01", "INV-200")
        self.assertNotEqual(key3, key4)

    async def test_19_concurrency_unique_index_collision_resolution(self):
        """19. Unique index collision during commit is caught and resolved as duplicate (409 Conflict)."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"RC-{unique_id}"
        vat = "NL161616161B01"

        # 1. Create canonical invoice
        pdf1 = generate_invoice_pdf("Collision Corp", vat, inv_num, "100,00")
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (f"col1_{unique_id}.pdf", pdf1, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            canonical = resp1.json()["invoice"]
            self._track_invoice(canonical["id"])
            self._track_file(canonical["stored_filename"])

        # 2. Simulate race: mock db.commit to raise IntegrityError on the first commit inside upload_invoice
        simulated_ie = IntegrityError(
            "duplicate key value violates unique constraint 'uq_invoices_vat_invoice'",
            params=None,
            orig=Exception("duplicate key value violates unique constraint 'uq_invoices_vat_invoice'"),
        )

        pdf2 = generate_invoice_pdf("Collision Corp", vat, inv_num, "100,00", comment="Race second")
        
        async with AsyncSessionLocal() as session:
            canonical_obj = await session.get(Invoice, uuid.UUID(canonical["id"]))

        with patch("src.api.router.find_duplicate_invoice_async", side_effect=[None, canonical_obj]):
            with patch("sqlalchemy.ext.asyncio.AsyncSession.commit", side_effect=[simulated_ie, None, None, None]):
                async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                    resp2 = await ac.post(
                        "/api/v1/upload-invoice",
                        files={"file": (f"col2_{unique_id}.pdf", pdf2, "application/pdf")},
                    )

        self.assertEqual(resp2.status_code, 409)
        data = resp2.json()
        self.assertEqual(data.get("status"), "duplicate")
        self.assertIsNotNone(data.get("existing_invoice"))
        self.assertEqual(data["existing_invoice"]["id"], canonical["id"])

    async def test_20_unrelated_db_integrity_error_raises_500(self):
        """20. Unrelated database errors during persistence return 500 without masking as duplicate."""
        unique_id = uuid.uuid4().hex[:6]
        inv_num = f"ERR-{unique_id}"
        pdf = generate_invoice_pdf("Error Corp", "NL171717171B01", inv_num, "100,00")

        simulated_unrelated_ie = IntegrityError(
            "null value in column 'some_unrelated_col' violates not-null constraint",
            params=None,
            orig=Exception("null value in column 'some_unrelated_col' violates not-null constraint"),
        )

        with patch("sqlalchemy.ext.asyncio.AsyncSession.commit", side_effect=[simulated_unrelated_ie, None, None, None]):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                resp = await ac.post(
                    "/api/v1/upload-invoice",
                    files={"file": (f"err_{unique_id}.pdf", pdf, "application/pdf")},
                )

        self.assertEqual(resp.status_code, 500)
        self.assertIn("Database integrity error", resp.json().get("detail", ""))
