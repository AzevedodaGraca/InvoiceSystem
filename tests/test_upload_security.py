import io
import os
import sys
import unittest
import hashlib
from decimal import Decimal
from datetime import date

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select
from starlette.datastructures import UploadFile as StarletteUploadFile

from src.main import app
from src.database.models import Invoice
from src.database.session import AsyncSessionLocal, async_engine
from src.config import settings
from src.api.router import FileSizeExceededError, InvalidPDFSignatureError


def generate_sample_pdf_bytes(invoice_num: str = "SEC-2026-001") -> bytes:
    """Generate a valid, compact PDF invoice in memory using ReportLab."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    c.setFont("Helvetica-Bold", 16)
    c.drawString(100, height - 100, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(100, height - 130, "Bedrijfsnaam: BOUWPUNT")
    c.drawString(100, height - 150, "BTW-nummer: NL857621987B01")
    c.drawString(100, height - 170, f"Factuurnummer: {invoice_num}")
    c.drawString(100, height - 190, "Factuurdatum: 2026-06-25")
    c.drawString(100, height - 220, "Subtotaal: 100,00")
    c.drawString(100, height - 240, "BTW 21%: 21,00")
    c.drawString(100, height - 260, "Totaal incl. BTW: 121,00")

    c.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


class TestUploadSecurityAndIntegrity(unittest.IsolatedAsyncioTestCase):

    async def asyncTearDown(self):
        await async_engine.dispose()

    async def test_valid_pdf_upload_under_10mb(self):
        """Test happy-path: upload of valid PDF < 10MB succeeds with 201."""
        pdf_bytes = generate_sample_pdf_bytes("SEC-OK-001")
        filename = "valid_invoice.pdf"

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        self.assertEqual(response.status_code, 201, f"Response: {response.text}")
        data = response.json()
        invoice_id = data["invoice"]["id"]
        saved_filename = data["filename"]

        # Verify persistence and cleanup
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Invoice).filter(Invoice.id == invoice_id))
            inv = result.scalar_one_or_none()
            self.assertIsNotNone(inv)
            self.assertEqual(inv.invoice_number, "SEC-OK-001")
            await db.delete(inv)
            await db.commit()

        saved_path = os.path.join(settings.UPLOAD_DIR, saved_filename)
        if os.path.exists(saved_path):
            os.remove(saved_path)

    async def test_reject_invalid_pdf_signature(self):
        """Test that a non-PDF file (e.g. text file renamed to .pdf) is rejected with 400 and cleaned up."""
        fake_content = b"This is plain text content pretending to be a PDF."
        filename = "fake_document.pdf"

        files_before = set(os.listdir(settings.UPLOAD_DIR)) if os.path.exists(settings.UPLOAD_DIR) else set()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, fake_content, "application/pdf")},
            )

        self.assertEqual(response.status_code, 400, f"Expected 400, got: {response.status_code}")
        data = response.json()
        self.assertIn("Invalid PDF file", data.get("detail", ""))

        # Verify no file remained or leaked in uploads/
        files_after = set(os.listdir(settings.UPLOAD_DIR)) if os.path.exists(settings.UPLOAD_DIR) else set()
        new_files = files_after - files_before
        self.assertEqual(len(new_files), 0, f"Leaked files in uploads: {new_files}")

    async def test_reject_file_exceeding_10mb_e2e(self):
        """Test that an uploaded file > 10MB is rejected with 413 and leaves no partial file."""
        # 10.5 MB payload starting with valid %PDF- magic signature
        oversized_content = b"%PDF-1.4\n" + b"0" * (10500000)
        filename = "too_large.pdf"

        files_before = set(os.listdir(settings.UPLOAD_DIR)) if os.path.exists(settings.UPLOAD_DIR) else set()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, oversized_content, "application/pdf")},
            )

        self.assertEqual(response.status_code, 413, f"Expected 413, got: {response.status_code}")
        data = response.json()
        self.assertIn("10 MB limit", data.get("detail", ""))

        # Verify no partial file remained in uploads/
        files_after = set(os.listdir(settings.UPLOAD_DIR)) if os.path.exists(settings.UPLOAD_DIR) else set()
        new_files = files_after - files_before
        self.assertEqual(len(new_files), 0, f"Partial file was not removed: {new_files}")

    async def test_streaming_chunk_limit_enforced_when_size_is_unreliable(self):
        """Test that write_file_and_hash enforces 10MB during streaming even if upload_file.size is None."""
        from src.api.router import write_file_and_hash

        oversized_stream = io.BytesIO(b"%PDF-1.4\n" + b"A" * (10500000))
        starlette_file = StarletteUploadFile(file=oversized_stream, filename="stream_unreliable.pdf")
        starlette_file.size = None  # Explicitly simulate missing / unreliable size

        target_test_path = os.path.join(settings.UPLOAD_DIR, "test_partial_cleanup.pdf")
        if os.path.exists(target_test_path):
            os.remove(target_test_path)

        with self.assertRaises(FileSizeExceededError):
            write_file_and_hash(target_test_path, starlette_file)

        # Confirm partial file was deleted by write_file_and_hash
        self.assertFalse(os.path.exists(target_test_path), "Partial file was not cleaned up!")

    async def test_reject_duplicate_invoice_upload_with_409(self):
        """Test that uploading the same PDF content twice returns 409 Conflict and cleans up the second file."""
        pdf_bytes = generate_sample_pdf_bytes("SEC-DUP-001")
        filename = "invoice_original.pdf"
        filename_dup = "invoice_duplicate.pdf"

        files_before = set(os.listdir(settings.UPLOAD_DIR)) if os.path.exists(settings.UPLOAD_DIR) else set()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. First upload: must succeed with 201
            resp1 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )
            self.assertEqual(resp1.status_code, 201)
            data1 = resp1.json()
            first_invoice_id = data1["invoice"]["id"]
            first_saved_filename = data1["filename"]

            files_after_first = set(os.listdir(settings.UPLOAD_DIR))
            # Exactly 1 new file should exist
            self.assertEqual(len(files_after_first - files_before), 1)

            # 2. Second upload: identical bytes must be rejected with 409 Conflict
            resp2 = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename_dup, pdf_bytes, "application/pdf")},
            )
            self.assertEqual(resp2.status_code, 409, f"Expected 409, got: {resp2.status_code}")
            data2 = resp2.json()
            self.assertIn("identical content has already been uploaded", data2.get("detail", ""))

            # 3. Verify no extra file was left on disk after 409
            files_after_second = set(os.listdir(settings.UPLOAD_DIR))
            self.assertEqual(
                files_after_second,
                files_after_first,
                "A duplicate file was erroneously left on disk after 409 rejection!"
            )

            # 4. Verify in DB that only 1 invoice exists with this hash
            expected_hash = hashlib.sha256(pdf_bytes).hexdigest()
            async with AsyncSessionLocal() as db:
                result = await db.execute(select(Invoice).filter(Invoice.file_hash == expected_hash))
                matching_invoices = result.scalars().all()
                self.assertEqual(len(matching_invoices), 1, "Duplicate records found in database!")

                # Cleanup the first record
                await db.delete(matching_invoices[0])
                await db.commit()

            # Cleanup first file
            first_filepath = os.path.join(settings.UPLOAD_DIR, first_saved_filename)
            if os.path.exists(first_filepath):
                os.remove(first_filepath)


if __name__ == "__main__":
    unittest.main()
