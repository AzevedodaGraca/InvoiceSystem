import os
import sys
import unittest
import uuid
from datetime import date, datetime
from decimal import Decimal

# Ensure src is in python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, delete

from src.main import app
from src.database.models import Invoice
from src.database.session import AsyncSessionLocal, async_engine
from src.config import settings


class TestInvoicePDFDownload(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)
        self.created_invoice_ids = []
        self.created_files = []
        os.makedirs(settings.UPLOAD_DIR, exist_ok=True)

    async def asyncTearDown(self):
        # 1. Clean up created database records
        if self.created_invoice_ids:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    delete(Invoice).where(Invoice.id.in_(self.created_invoice_ids))
                )
                await db.commit()

        # 2. Clean up created files on disk
        for file_path in self.created_files:
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass

        await async_engine.dispose()

    async def _create_invoice_with_file(
        self,
        pdf_bytes=b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF",
        original_filename="factura_original.pdf",
        stored_filename=None,
    ) -> Invoice:
        if not stored_filename:
            stored_filename = f"test_download_{uuid.uuid4()}.pdf"

        file_path = os.path.join(settings.UPLOAD_DIR, stored_filename)
        # Only write file if stored_filename is a safe relative filename in UPLOAD_DIR
        if "/" not in stored_filename and "\\" not in stored_filename:
            with open(file_path, "wb") as f:
                f.write(pdf_bytes)
            self.created_files.append(file_path)

        invoice = Invoice(
            company_name="Download Test Corp",
            invoice_number="INV-DL-001",
            invoice_date=date(2026, 6, 1),
            total_amount=Decimal("123.45"),
            currency="EUR",
            original_filename=original_filename,
            stored_filename=stored_filename,
            file_hash="dummy_hash_for_download_test",
            created_at=datetime.utcnow(),
        )

        async with AsyncSessionLocal() as db:
            db.add(invoice)
            await db.commit()
            await db.refresh(invoice)

        self.created_invoice_ids.append(invoice.id)
        return invoice

    async def test_download_existing_invoice_pdf_success(self):
        """GET /api/v1/invoice/{id}/pdf returns 200, Content-Type application/pdf, and Content-Disposition."""
        pdf_content = b"%PDF-1.4\n% Authentic Test PDF Content for Download\n%%EOF"
        orig_name = "factura_cliente_123.pdf"
        invoice = await self._create_invoice_with_file(
            pdf_bytes=pdf_content,
            original_filename=orig_name,
        )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/invoice/{invoice.id}/pdf")

            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("content-type"), "application/pdf")

            content_disp = resp.headers.get("content-disposition", "")
            self.assertIn("attachment", content_disp)
            self.assertIn(orig_name, content_disp)

            self.assertEqual(resp.content, pdf_content)

    async def test_download_fallback_filename_when_original_filename_empty(self):
        """When original_filename is None, download filename falls back safely to invoice_{id}.pdf."""
        invoice = await self._create_invoice_with_file(
            original_filename=None,
        )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/invoice/{invoice.id}/pdf")

            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("content-type"), "application/pdf")

            content_disp = resp.headers.get("content-disposition", "")
            expected_fallback = f"invoice_{invoice.id}.pdf"
            self.assertIn(expected_fallback, content_disp)

    async def test_download_invoice_not_found(self):
        """GET /api/v1/invoice/{id}/pdf returns HTTP 404 when the invoice ID does not exist in DB."""
        non_existent_id = uuid.uuid4()
        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/invoice/{non_existent_id}/pdf")

            self.assertEqual(resp.status_code, 404)
            data = resp.json()
            self.assertIn("detail", data)
            self.assertIn("No invoice found matching ID", data["detail"])

    async def test_download_record_exists_but_file_missing_on_disk(self):
        """When the DB record exists but the PDF file is missing on disk, return 404 without altering DB."""
        missing_filename = f"missing_disk_file_{uuid.uuid4()}.pdf"
        # Create record without creating the actual file on disk
        invoice = Invoice(
            company_name="Missing File Corp",
            invoice_number="INV-MISSING-001",
            stored_filename=missing_filename,
            original_filename="document.pdf",
            created_at=datetime.utcnow(),
        )
        async with AsyncSessionLocal() as db:
            db.add(invoice)
            await db.commit()
            await db.refresh(invoice)
        self.created_invoice_ids.append(invoice.id)

        # Confirm the file is not on disk
        disk_path = os.path.join(settings.UPLOAD_DIR, missing_filename)
        self.assertFalse(os.path.exists(disk_path))

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/invoice/{invoice.id}/pdf")

            self.assertEqual(resp.status_code, 404)
            data = resp.json()
            self.assertIn("detail", data)
            self.assertIn("not found on the server", data["detail"].lower())

            # Verify absolute path was NOT exposed in error response
            self.assertNotIn("/Users/", resp.text)
            self.assertNotIn("/home/", resp.text)

        # Confirm DB record was NOT deleted or altered
        async with AsyncSessionLocal() as db:
            res = await db.execute(select(Invoice).filter(Invoice.id == invoice.id))
            db_record = res.scalar_one_or_none()
            self.assertIsNotNone(db_record)
            self.assertEqual(db_record.stored_filename, missing_filename)

    async def test_download_path_traversal_protection(self):
        """Filenames with path traversal characters are rejected securely without exposing paths."""
        traversal_attempts = [
            "../../etc/passwd",
            "..\\..\\windows\\win.ini",
            "../secret.pdf",
            "foo/../../bar.pdf",
        ]

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            for malicious_filename in traversal_attempts:
                invoice = Invoice(
                    company_name="Attacker Corp",
                    stored_filename=malicious_filename,
                    original_filename="malicious.pdf",
                    created_at=datetime.utcnow(),
                )
                async with AsyncSessionLocal() as db:
                    db.add(invoice)
                    await db.commit()
                    await db.refresh(invoice)
                self.created_invoice_ids.append(invoice.id)

                resp = await client.get(f"/api/v1/invoice/{invoice.id}/pdf")
                self.assertEqual(resp.status_code, 400)
                self.assertIn("Invalid", resp.json().get("detail", ""))

                # Ensure absolute server paths are not leaked
                self.assertNotIn("/Users/", resp.text)
                self.assertNotIn("/home/", resp.text)
                self.assertNotIn(os.path.abspath(settings.UPLOAD_DIR), resp.text)


if __name__ == "__main__":
    unittest.main()
