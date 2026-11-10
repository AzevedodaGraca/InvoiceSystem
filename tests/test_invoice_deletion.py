import os
import sys
import unittest
from decimal import Decimal
import uuid
from datetime import datetime, date
from unittest.mock import patch

# Add src to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.main import app, STATIC_DIR
from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, async_engine


class TestInvoiceDeletionFeature(unittest.IsolatedAsyncioTestCase):
    """
    Comprehensive test suite for the Invoice Deletion Feature:
    1. Successful invoice deletion (HTTP 204).
    2. Deletion of a non-existent invoice returns HTTP 404.
    3. The selected invoice is removed from the database.
    4. Other invoices remain unchanged.
    5. Physical PDFs in uploads/ remain untouched on disk.
    6. Associated jobs are preserved with invoice_id set to NULL.
    7. Active jobs (PENDING, PROCESSING) prevent deletion with HTTP 409.
    8. Database errors result in safe rollback (HTTP 500).
    9. Dashboard totals update after deletion.
    10. Frontend UI elements and confirmation dialog exist in index.html and app.js.
    """

    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)
        self.created_invoice_ids = []
        self.created_job_ids = []
        self.created_files = []

    async def asyncTearDown(self):
        # Clean up any leftover jobs
        if self.created_job_ids:
            async with AsyncSessionLocal() as session:
                for j_id in self.created_job_ids:
                    job = await session.get(Job, j_id)
                    if job:
                        await session.delete(job)
                await session.commit()

        # Clean up any leftover invoices
        if self.created_invoice_ids:
            async with AsyncSessionLocal() as session:
                for inv_id in self.created_invoice_ids:
                    inv = await session.get(Invoice, inv_id)
                    if inv:
                        await session.delete(inv)
                await session.commit()

        # Clean up any test files created on disk
        for fpath in self.created_files:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

        await async_engine.dispose()

    async def test_01_successful_invoice_deletion_and_pdf_preservation(self):
        """Deleting an invoice returns 204, removes the DB row, and preserves the PDF on disk."""
        unique_tag = uuid.uuid4().hex[:6]
        dummy_filename = f"test_delete_{unique_tag}.pdf"
        dummy_path = os.path.join(settings.UPLOAD_DIR, dummy_filename)

        # Create dummy physical PDF file
        with open(dummy_path, "wb") as f:
            f.write(b"%PDF-1.4 dummy invoice test content for deletion verification")
        self.created_files.append(dummy_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name=f"Delete Test Corp {unique_tag}",
                invoice_number=f"DEL-{unique_tag}",
                stored_filename=dummy_filename,
                original_filename=f"original_{dummy_filename}",
                total_amount=Decimal("125.50"),
                currency="EUR",
            )
            session.add(inv)
            await session.commit()
            await session.refresh(inv)
            inv_id = inv.id
            self.created_invoice_ids.append(inv_id)

        # Execute DELETE via API client
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.delete(f"/api/v1/invoice/{inv_id}")

        self.assertEqual(resp.status_code, 204)

        # Verify invoice is removed from DB
        async with AsyncSessionLocal() as session:
            db_check = await session.get(Invoice, inv_id)
            self.assertIsNone(db_check)

        # Verify physical PDF STILL EXISTS on disk (File Preservation Policy)
        self.assertTrue(os.path.exists(dummy_path))

    async def test_02_delete_non_existent_invoice_returns_404(self):
        """Deleting a non-existent invoice returns HTTP 404."""
        non_existent_id = uuid.uuid4()
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.delete(f"/api/v1/invoice/{non_existent_id}")

        self.assertEqual(resp.status_code, 404)
        data = resp.json()
        self.assertIn("not found", data["detail"].lower())

    async def test_03_selected_invoice_removed_others_remain_unchanged(self):
        """Deleting invoice A removes only invoice A; invoice B remains completely unchanged."""
        tag = uuid.uuid4().hex[:6]
        async with AsyncSessionLocal() as session:
            inv_a = Invoice(
                company_name=f"Company A {tag}",
                invoice_number=f"INV-A-{tag}",
                total_amount=Decimal("100.00"),
                currency="EUR",
            )
            inv_b = Invoice(
                company_name=f"Company B {tag}",
                invoice_number=f"INV-B-{tag}",
                total_amount=Decimal("200.00"),
                currency="EUR",
            )
            session.add_all([inv_a, inv_b])
            await session.commit()
            await session.refresh(inv_a)
            await session.refresh(inv_b)
            id_a, id_b = inv_a.id, inv_b.id
            self.created_invoice_ids.extend([id_a, id_b])

        # Delete invoice A
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.delete(f"/api/v1/invoice/{id_a}")
        self.assertEqual(resp.status_code, 204)

        # Verify A is gone, B remains unchanged
        async with AsyncSessionLocal() as session:
            check_a = await session.get(Invoice, id_a)
            check_b = await session.get(Invoice, id_b)

            self.assertIsNone(check_a)
            self.assertIsNotNone(check_b)
            self.assertEqual(check_b.company_name, f"Company B {tag}")
            self.assertEqual(check_b.total_amount, Decimal("200.00"))

    async def test_04_associated_jobs_preserved_with_null_invoice_id(self):
        """Completed and failed jobs are preserved in the DB with invoice_id set to NULL."""
        tag1 = uuid.uuid4().hex[:6]
        tag2 = uuid.uuid4().hex[:6]
        async with AsyncSessionLocal() as session:
            inv1 = Invoice(
                company_name=f"Job Test Vendor 1 {tag1}",
                invoice_number=f"JOB-INV-1-{tag1}",
                total_amount=Decimal("300.00"),
                currency="EUR",
            )
            inv2 = Invoice(
                company_name=f"Job Test Vendor 2 {tag2}",
                invoice_number=f"JOB-INV-2-{tag2}",
                total_amount=Decimal("400.00"),
                currency="EUR",
            )
            session.add_all([inv1, inv2])
            await session.commit()
            await session.refresh(inv1)
            await session.refresh(inv2)
            inv1_id, inv2_id = inv1.id, inv2.id
            self.created_invoice_ids.extend([inv1_id, inv2_id])

            job_completed = Job(
                status=JobStatus.COMPLETED,
                retry_count=1,
                error_message=None,
                invoice_id=inv1_id,
            )
            job_failed = Job(
                status=JobStatus.FAILED,
                retry_count=2,
                error_message="Test failure reason",
                invoice_id=inv2_id,
            )
            session.add_all([job_completed, job_failed])
            await session.commit()
            await session.refresh(job_completed)
            await session.refresh(job_failed)
            j_comp_id, j_fail_id = job_completed.id, job_failed.id
            self.created_job_ids.extend([j_comp_id, j_fail_id])

        # Delete invoices
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp1 = await ac.delete(f"/api/v1/invoice/{inv1_id}")
            resp2 = await ac.delete(f"/api/v1/invoice/{inv2_id}")
        self.assertEqual(resp1.status_code, 204)
        self.assertEqual(resp2.status_code, 204)

        # Verify both jobs still exist, are not deleted, and invoice_id is now NULL
        async with AsyncSessionLocal() as session:
            res_comp = await session.get(Job, j_comp_id)
            res_fail = await session.get(Job, j_fail_id)

            self.assertIsNotNone(res_comp)
            self.assertIsNotNone(res_fail)
            self.assertIsNone(res_comp.invoice_id)
            self.assertIsNone(res_fail.invoice_id)
            self.assertEqual(res_comp.status, JobStatus.COMPLETED)
            self.assertEqual(res_fail.status, JobStatus.FAILED)
            self.assertEqual(res_fail.error_message, "Test failure reason")

    async def test_05_active_jobs_prevent_deletion_with_http_409(self):
        """Active jobs (PENDING or PROCESSING) reject invoice deletion with HTTP 409."""
        tag = uuid.uuid4().hex[:6]
        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name=f"Active Job Vendor {tag}",
                invoice_number=f"ACT-INV-{tag}",
                total_amount=Decimal("450.00"),
                currency="EUR",
            )
            session.add(inv)
            await session.commit()
            await session.refresh(inv)
            inv_id = inv.id
            self.created_invoice_ids.append(inv_id)

            active_job = Job(
                status=JobStatus.PENDING,
                invoice_id=inv_id,
            )
            session.add(active_job)
            await session.commit()
            await session.refresh(active_job)
            job_id = active_job.id
            self.created_job_ids.append(job_id)

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # 1. PENDING status -> HTTP 409
            resp_pending = await ac.delete(f"/api/v1/invoice/{inv_id}")
            self.assertEqual(resp_pending.status_code, 409)
            self.assertIn("active or processing", resp_pending.json()["detail"].lower())

            # 2. Transition to PROCESSING -> HTTP 409
            async with AsyncSessionLocal() as session:
                job_ref = await session.get(Job, job_id)
                job_ref.status = JobStatus.PROCESSING
                await session.commit()

            resp_proc = await ac.delete(f"/api/v1/invoice/{inv_id}")
            self.assertEqual(resp_proc.status_code, 409)

            # 3. Transition to COMPLETED -> Deletion succeeds (HTTP 204)
            async with AsyncSessionLocal() as session:
                job_ref = await session.get(Job, job_id)
                job_ref.status = JobStatus.COMPLETED
                await session.commit()

            resp_ok = await ac.delete(f"/api/v1/invoice/{inv_id}")
            self.assertEqual(resp_ok.status_code, 204)

        # Invoice confirmed deleted
        async with AsyncSessionLocal() as session:
            check_inv = await session.get(Invoice, inv_id)
            self.assertIsNone(check_inv)

    async def test_06_database_error_causes_safe_rollback_and_500(self):
        """Unexpected database commit failure causes safe rollback and returns HTTP 500."""
        tag = uuid.uuid4().hex[:6]
        async with AsyncSessionLocal() as session:
            inv = Invoice(
                company_name=f"Rollback Corp {tag}",
                invoice_number=f"RB-{tag}",
                total_amount=Decimal("75.00"),
                currency="EUR",
            )
            session.add(inv)
            await session.commit()
            await session.refresh(inv)
            inv_id = inv.id
            self.created_invoice_ids.append(inv_id)

        # Patch commit on AsyncSession to raise an unexpected database exception
        with patch.object(AsyncSessionLocal(), "commit", side_effect=Exception("Simulated DB connection failure")):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                with patch("src.api.router.AsyncSession.commit", side_effect=Exception("Simulated commit crash")):
                    resp = await ac.delete(f"/api/v1/invoice/{inv_id}")

            self.assertEqual(resp.status_code, 500)
            data = resp.json()
            self.assertIn("unexpected database error", data["detail"].lower())

        # Verify invoice still exists due to rollback
        async with AsyncSessionLocal() as session:
            check_inv = await session.get(Invoice, inv_id)
            self.assertIsNotNone(check_inv)

    async def test_07_dashboard_summary_totals_update_after_deletion(self):
        """Dashboard count and EUR totals decrement accurately upon invoice deletion."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            summary_before = (await ac.get("/api/v1/dashboard/summary")).json()
            initial_count = summary_before["total_invoices_count"]
            initial_eur = Decimal(str(summary_before["total_amount_eur"]))

            # Create test invoice
            tag = uuid.uuid4().hex[:6]
            added_amount = Decimal("350.00")
            async with AsyncSessionLocal() as session:
                inv = Invoice(
                    company_name=f"Metrics Corp {tag}",
                    invoice_number=f"METRICS-{tag}",
                    total_amount=added_amount,
                    currency="EUR",
                )
                session.add(inv)
                await session.commit()
                await session.refresh(inv)
                inv_id = inv.id
                self.created_invoice_ids.append(inv_id)

            # Summary after insert
            summary_mid = (await ac.get("/api/v1/dashboard/summary")).json()
            self.assertEqual(summary_mid["total_invoices_count"], initial_count + 1)
            self.assertEqual(Decimal(str(summary_mid["total_amount_eur"])), initial_eur + added_amount)

            # Delete invoice
            del_resp = await ac.delete(f"/api/v1/invoice/{inv_id}")
            self.assertEqual(del_resp.status_code, 204)

            # Summary after delete
            summary_after = (await ac.get("/api/v1/dashboard/summary")).json()
            self.assertEqual(summary_after["total_invoices_count"], initial_count)
            self.assertEqual(Decimal(str(summary_after["total_amount_eur"])), initial_eur)

    def test_08_frontend_html_and_js_elements_integrity(self):
        """Verify confirmation dialog structure and frontend deletion functions exist."""
        # Check index.html
        html_path = os.path.join(STATIC_DIR, "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        self.assertIn('id="invoice-delete-dialog"', html)
        self.assertIn('Delete Invoice?', html)
        self.assertIn('id="del-modal-company"', html)
        self.assertIn('id="del-modal-number"', html)
        self.assertIn('id="del-modal-total"', html)
        self.assertIn('id="btn-cancel-delete"', html)
        self.assertIn('id="btn-confirm-delete"', html)

        # Check api.js
        api_js_path = os.path.join(STATIC_DIR, "js", "api.js")
        with open(api_js_path, "r", encoding="utf-8") as f:
            api_js = f.read()
        self.assertIn("export async function deleteInvoice", api_js)
        self.assertIn("method: 'DELETE'", api_js)

        # Check app.js
        app_js_path = os.path.join(STATIC_DIR, "js", "app.js")
        with open(app_js_path, "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("openDeleteModal", app_js)
        self.assertIn("closeDeleteModal", app_js)
        self.assertIn("handleConfirmDelete", app_js)
        self.assertIn("btn-danger", app_js)


if __name__ == "__main__":
    unittest.main()
