import asyncio
import io
import os
import sys
import unittest
from decimal import Decimal
from datetime import date

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from src.main import app
from src.database.models import Invoice
from src.database.session import AsyncSessionLocal, async_engine
import hashlib
from src.config import settings


def generate_test_pdf_bytes() -> bytes:
    """Generate a sample PDF invoice in memory using ReportLab."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    # Header
    c.setFont("Helvetica-Bold", 20)
    c.drawString(100, height - 100, "INVOICE")

    # Vendor & Customer Information
    c.setFont("Helvetica-Bold", 12)
    c.drawString(100, height - 140, "Bedrijfsnaam: BOUWPUNT")
    c.setFont("Helvetica", 10)
    c.drawString(100, height - 160, "BTW-nummer: NL857621987B01")
    c.drawString(100, height - 180, "Factuurdatum: 2026-06-25")
    c.drawString(100, height - 200, "Due Date: 2026-07-25")
    c.drawString(100, height - 220, "Order: BP-1234")
    c.drawString(100, height - 235, "Factuurnummer: BP2026-06317")

    c.drawString(100, height - 250, "Factuuradres:")
    c.drawString(100, height - 265, "Postbus 505, 3950 AM Maarn")
    c.drawString(100, height - 290, "Afleveradres:")
    c.drawString(100, height - 305, "Parallelweg 25, 3951 GG Maarn")

    # Financial details
    c.drawString(100, height - 350, "Subtotaal: 943,75")
    c.drawString(100, height - 370, "BTW 21%: 198,19")
    c.drawString(100, height - 390, "Totaal incl. BTW: 1141,94")

    c.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


class TestEndToEndInvoiceFlow(unittest.IsolatedAsyncioTestCase):

    async def asyncTearDown(self):
        await async_engine.dispose()


    async def test_end_to_end_upload_invoice_flow(self):
        # 1. Generate in-memory PDF
        pdf_bytes = generate_test_pdf_bytes()
        expected_hash = hashlib.sha256(pdf_bytes).hexdigest()
        filename = "test_e2e_invoice.pdf"

        # 2. Call POST /api/v1/upload-invoice via AsyncClient
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        # 3. Assert HTTP status code 201 Created
        self.assertEqual(response.status_code, 201, f"Response text: {response.text}")
        data = response.json()

        # 4. Assert response payload structure
        self.assertIn("filename", data)
        self.assertIn("message", data)
        self.assertIn("invoice", data)
        self.assertIsNotNone(data["invoice"])

        inv_data = data["invoice"]
        self.assertIsNotNone(inv_data["id"])
        self.assertEqual(inv_data["company_name"], "BOUWPUNT")
        self.assertEqual(inv_data["invoice_number"], "BP2026-06317")
        self.assertEqual(inv_data["vat_number"], "NL857621987B01")
        self.assertEqual(inv_data["invoice_date"], "2026-06-25")
        self.assertEqual(inv_data["due_date"], "2026-07-25")
        self.assertEqual(inv_data["purchase_order"], "BP-1234")
        self.assertEqual(float(inv_data["subtotal"]), 943.75)
        self.assertEqual(float(inv_data["vat_amount"]), 198.19)
        self.assertEqual(float(inv_data["total_amount"]), 1141.94)
        self.assertEqual(inv_data["original_filename"], filename)
        self.assertEqual(inv_data["stored_filename"], data["filename"])
        self.assertEqual(inv_data["file_hash"], expected_hash)

        invoice_id = inv_data["id"]
        saved_filename = data["filename"]

        # 6. Verify GET /api/v1/invoice/{id} returns the new fields
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            get_resp = await ac.get(f"/api/v1/invoice/{invoice_id}")
            self.assertEqual(get_resp.status_code, 200)
            get_data = get_resp.json()
            self.assertIsNotNone(get_data["invoice"])
            self.assertEqual(get_data["invoice"]["invoice_number"], "BP2026-06317")
            self.assertEqual(get_data["invoice"]["original_filename"], filename)
            self.assertEqual(get_data["invoice"]["stored_filename"], saved_filename)
            self.assertEqual(get_data["invoice"]["file_hash"], expected_hash)

        # 7. Verify GET /api/v1/invoices includes the invoice with invoice_number and original_filename
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            list_resp = await ac.get("/api/v1/invoices")
            self.assertEqual(list_resp.status_code, 200)
            list_data = list_resp.json()
            matching = [inv for inv in list_data if inv["id"] == invoice_id]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0]["invoice_number"], "BP2026-06317")
            self.assertEqual(matching[0]["original_filename"], filename)

        # 8. Query PostgreSQL directly to verify persistence
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Invoice).filter(Invoice.id == invoice_id))
            db_invoice = result.scalar_one_or_none()

            self.assertIsNotNone(db_invoice)
            self.assertEqual(db_invoice.company_name, "BOUWPUNT")
            self.assertEqual(db_invoice.invoice_number, "BP2026-06317")
            self.assertEqual(db_invoice.vat_number, "NL857621987B01")
            self.assertEqual(db_invoice.invoice_date, date(2026, 6, 25))
            self.assertEqual(db_invoice.due_date, date(2026, 7, 25))
            self.assertEqual(db_invoice.subtotal, Decimal("943.75"))
            self.assertEqual(db_invoice.vat_amount, Decimal("198.19"))
            self.assertEqual(db_invoice.total_amount, Decimal("1141.94"))
            self.assertEqual(db_invoice.original_filename, filename)
            self.assertEqual(db_invoice.stored_filename, saved_filename)
            self.assertEqual(db_invoice.file_hash, expected_hash)

            # Cleanup DB record
            await db.delete(db_invoice)
            await db.commit()

        # Cleanup saved uploaded file
        saved_filepath = os.path.join(settings.UPLOAD_DIR, saved_filename)
        if os.path.exists(saved_filepath):
            os.remove(saved_filepath)


if __name__ == "__main__":
    unittest.main()
