import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import io
import os
import sys
import unittest
import uuid
from unittest.mock import patch

# Add project root to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import select

from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, async_engine
from src.main import app


def generate_test_pdf(invoice_num: str = "UI-TEST-001") -> bytes:
    """Generate a valid test PDF in memory."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    c.drawString(100, 700, "INVOICE")
    c.drawString(100, 680, f"Factuurnummer: {invoice_num}")
    c.drawString(100, 660, "Bedrijfsnaam: BOUWPUNT")
    c.drawString(100, 640, "Totaal: 250.00 EUR")
    c.save()
    val = buf.getvalue()
    buf.close()
    return val


class TestUIFlowAndAPIInteractions(unittest.IsolatedAsyncioTestCase):
    """
    Test suite for Etapa 5.3:
    End-to-end verification of interactions and API flows driven by api.js & app.js.
    """

    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)
        self.created_invoice_ids = []
        self.created_job_ids = []
        self.created_files = []

    async def asyncTearDown(self):
        async with AsyncSessionLocal() as session:
            for job_id in self.created_job_ids:
                j = await session.get(Job, job_id)
                if j:
                    await session.delete(j)
            for inv_id in self.created_invoice_ids:
                i = await session.get(Invoice, inv_id)
                if i:
                    await session.delete(i)
            await session.commit()

        for f_path in self.created_files:
            if os.path.exists(f_path):
                try:
                    os.remove(f_path)
                except Exception:
                    pass

        await async_engine.dispose()

    async def test_01_upload_async_and_job_status_polling(self):
        """
        Simulates the frontend upload flow:
        1. POST /upload-invoice?async_process=true
        2. Receive 202 Accepted + job_id
        3. Poll GET /jobs/{job_id} until processed
        """
        tag = uuid.uuid4().hex[:6]
        pdf_bytes = generate_test_pdf(f"UI-FLOW-{tag}")

        with patch("src.worker.tasks.process_invoice_task.delay") as mock_delay:
            mock_delay.return_value = None

            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                resp = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (f"invoice_{tag}.pdf", pdf_bytes, "application/pdf")},
                )

            self.assertEqual(resp.status_code, 202)
            data = resp.json()
            self.assertIn("job_id", data)
            self.assertIn("invoice", data)

            job_id = uuid.UUID(data["job_id"])
            inv_id = uuid.UUID(data["invoice"]["id"])
            self.created_job_ids.append(job_id)
            self.created_invoice_ids.append(inv_id)
            self.created_files.append(os.path.join(settings.UPLOAD_DIR, data["filename"]))

            # Polling GET /jobs/{job_id} as done by startJobPolling in app.js
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                job_resp = await ac.get(f"/api/v1/jobs/{job_id}")

            self.assertEqual(job_resp.status_code, 200)
            job_data = job_resp.json()
            self.assertEqual(job_data["status"], "PENDING")
            self.assertEqual(job_data["retry_count"], 0)
            self.assertIsNone(job_data["error_message"])

    async def test_02_failed_job_retry_flow(self):
        """
        Simulates UI retry flow on FAILED job:
        1. Job is in FAILED state.
        2. User clicks 'Tentar Novamente (Retry)' -> POST /jobs/{job_id}/retry.
        3. Job transitions to PENDING and error is cleared.
        """
        tag = uuid.uuid4().hex[:6]
        filename = f"failed_inv_{tag}.pdf"
        file_path = os.path.join(settings.UPLOAD_DIR, filename)

        with open(file_path, "wb") as f:
            f.write(generate_test_pdf())
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name="Fail Test Corp",
                invoice_number=f"FAIL-{tag}",
                stored_filename=filename,
                original_filename=filename,
            )
            session.add(inv)
            await session.commit()
            await session.refresh(inv)
            self.created_invoice_ids.append(inv.id)

            job = Job(
                status=JobStatus.FAILED,
                error_message="Simulated OCR engine timeout",
                retry_count=1,
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            self.created_job_ids.append(job.id)

        with patch("src.worker.tasks.process_invoice_task.delay") as mock_delay:
            mock_delay.return_value = None

            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                retry_resp = await ac.post(f"/api/v1/jobs/{job.id}/retry")

            self.assertEqual(retry_resp.status_code, 200)
            data = retry_resp.json()
            self.assertEqual(data["status"], "PENDING")
            self.assertIsNone(data["error_message"])
            self.assertIsNone(data["lease_expires_at"])

    async def test_03_invoices_search_and_pagination_flow(self):
        """
        Simulates the frontend filters and pagination:
        - Filters by company_name
        - Filters by invoice_number
        - Filters by date range
        - Tests limit and offset pagination
        """
        tag = uuid.uuid4().hex[:6]
        now = datetime.utcnow()

        invoices = [
            Invoice(
                company_name=f"Alpha Logistics {tag}",
                invoice_number=f"ALPHA-01-{tag}",
                invoice_date=date(2026, 7, 10),
                subtotal=Decimal("100.00"),
                vat_amount=Decimal("21.00"),
                total_amount=Decimal("121.00"),
                currency="EUR",
                created_at=now - timedelta(minutes=5),
            ),
            Invoice(
                company_name=f"Alpha Retail {tag}",
                invoice_number=f"ALPHA-02-{tag}",
                invoice_date=date(2026, 7, 15),
                subtotal=Decimal("200.00"),
                vat_amount=Decimal("42.00"),
                total_amount=Decimal("242.00"),
                currency="EUR",
                created_at=now - timedelta(minutes=3),
            ),
            Invoice(
                company_name=f"Beta Wholesale {tag}",
                invoice_number=f"BETA-01-{tag}",
                invoice_date=date(2026, 7, 20),
                subtotal=Decimal("300.00"),
                vat_amount=Decimal("63.00"),
                total_amount=Decimal("363.00"),
                currency="EUR",
                created_at=now - timedelta(minutes=1),
            ),
        ]

        async with AsyncSessionLocal() as session:
            for inv in invoices:
                session.add(inv)
            await session.commit()
            for inv in invoices:
                await session.refresh(inv)
                self.created_invoice_ids.append(inv.id)

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # 1. Filter by company substring "Alpha"
            r_comp = await ac.get(f"/api/v1/invoices?company_name=Alpha&limit=10")
            self.assertEqual(r_comp.status_code, 200)
            items_comp = [i for i in r_comp.json() if tag in i["company_name"]]
            self.assertEqual(len(items_comp), 2)

            # 2. Filter by invoice number
            r_num = await ac.get(f"/api/v1/invoices?invoice_number=BETA-01-{tag}")
            self.assertEqual(r_num.status_code, 200)
            self.assertEqual(len(r_num.json()), 1)
            self.assertEqual(r_num.json()[0]["invoice_number"], f"BETA-01-{tag}")

            # 3. Filter by date interval
            r_date = await ac.get(
                f"/api/v1/invoices?start_date=2026-07-12&end_date=2026-07-18&company_name={tag}"
            )
            self.assertEqual(r_date.status_code, 200)
            self.assertEqual(len(r_date.json()), 1)
            self.assertEqual(r_date.json()[0]["invoice_number"], f"ALPHA-02-{tag}")

            # 4. Pagination (limit=1, offset=1)
            r_page = await ac.get(f"/api/v1/invoices?company_name={tag}&limit=1&offset=1")
            self.assertEqual(r_page.status_code, 200)
            self.assertEqual(len(r_page.json()), 1)

    async def test_04_detail_modal_data_and_pdf_download(self):
        """
        Simulates opening the detail modal:
        - GET /invoice/{id}
        - GET /invoice/{id}/pdf
        """
        tag = uuid.uuid4().hex[:6]
        pdf_bytes = generate_test_pdf(f"MODAL-{tag}")
        filename = f"modal_doc_{tag}.pdf"
        file_path = os.path.join(settings.UPLOAD_DIR, filename)

        with open(file_path, "wb") as f:
            f.write(pdf_bytes)
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name=f"Detail Modal Corp {tag}",
                invoice_number=f"MODAL-{tag}",
                vat_number="NL123456789B01",
                invoice_date=date(2026, 9, 1),
                due_date=date(2026, 9, 30),
                subtotal=Decimal("500.00"),
                vat_amount=Decimal("105.00"),
                total_amount=Decimal("605.00"),
                currency="EUR",
                billing_address="Keizersgracht 100, Amsterdam",
                delivery_address="Prinsengracht 200, Amsterdam",
                purchase_order="PO-2026-999",
                delivery_type="STANDARD",
                original_filename=f"original_modal_{tag}.pdf",
                stored_filename=filename,
                file_hash=hashlib.sha256(pdf_bytes).hexdigest(),
                raw_text="Sample digital text for testing modal text display",
                created_at=datetime.utcnow(),
            )
            session.add(inv)
            await session.commit()
            await session.refresh(inv)
            self.created_invoice_ids.append(inv.id)

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # 1. Fetch details
            resp_det = await ac.get(f"/api/v1/invoice/{inv.id}")
            self.assertEqual(resp_det.status_code, 200)
            data = resp_det.json()
            inv_data = data["invoice"]
            self.assertEqual(inv_data["company_name"], f"Detail Modal Corp {tag}")
            self.assertEqual(inv_data["vat_number"], "NL123456789B01")
            self.assertEqual(inv_data["purchase_order"], "PO-2026-999")
            self.assertEqual(inv_data["billing_address"], "Keizersgracht 100, Amsterdam")
            self.assertEqual(float(inv_data["total_amount"]), 605.00)
            self.assertEqual(inv_data["raw_text"], "Sample digital text for testing modal text display")

            # 2. Download original PDF
            resp_pdf = await ac.get(f"/api/v1/invoice/{inv.id}/pdf")
            self.assertEqual(resp_pdf.status_code, 200)
            self.assertEqual(resp_pdf.headers.get("content-type"), "application/pdf")
            self.assertEqual(resp_pdf.content, pdf_bytes)


if __name__ == "__main__":
    unittest.main()

