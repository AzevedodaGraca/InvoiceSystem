import concurrent.futures
import io
import os
import sys
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import and_, or_, select, update

from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import get_sync_db
from src.services.pdf_service import PDFServiceError
from src.worker.tasks import BackgroundHeartbeat, _fail_job, process_invoice_task, renew_lease


def create_sample_pdf_on_disk(filename: str) -> str:
    """Creates a sample valid PDF invoice directly on disk for worker testing."""
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    file_path = os.path.join(settings.UPLOAD_DIR, filename)

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter
    c.setFont("Helvetica-Bold", 16)
    c.drawString(100, height - 100, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(100, height - 130, "Bedrijfsnaam: BOUWPUNT")
    c.drawString(100, height - 150, "Factuurnummer: BP2026-999")
    c.drawString(100, height - 170, "Factuurdatum: 2026-06-25")
    c.drawString(100, height - 190, "Vervaldatum: 2026-07-25")
    c.drawString(100, height - 210, "Subtotaal: 500.00")
    c.drawString(100, height - 230, "BTW 21%: 105.00")
    c.drawString(100, height - 250, "Totaal incl. BTW: 605.00")
    c.save()

    with open(file_path, "wb") as f:
        f.write(buffer.getvalue())
    buffer.close()
    return file_path


class TestWorkerCeleryAsyncJobs(unittest.TestCase):
    """
    Unit and integration tests for Celery Worker tasks:
    - Real concurrent claim with ThreadPoolExecutor & Barrier
    - Fencing Token & Write Barrier
    - Lease Heartbeat (renew_lease and BackgroundHeartbeat)
    - Expired Lease Rejection on renew_lease & _fail_job
    - Path Traversal Security
    - OCR and Parsing Error Handling
    - Idempotency & Re-execution Protection
    - PDF File Preservation
    - Stale Lease Recovery
    """

    def setUp(self):
        self.created_job_ids = []
        self.created_invoice_ids = []
        self.created_files = []

    def tearDown(self):
        # Clean up database records
        with get_sync_db() as db:
            for j_id in self.created_job_ids:
                job = db.query(Job).filter(Job.id == j_id).first()
                if job:
                    db.delete(job)
            for inv_id in self.created_invoice_ids:
                inv = db.query(Invoice).filter(Invoice.id == inv_id).first()
                if inv:
                    db.delete(inv)
            db.commit()

        # Clean up files on disk
        for fp in self.created_files:
            if os.path.exists(fp):
                try:
                    os.remove(fp)
                except Exception:
                    pass

    def _create_test_job_and_invoice(
        self,
        status: JobStatus = JobStatus.PENDING,
        retry_count: int = 0,
        lease_expires_at: datetime = None,
        create_file: bool = True,
    ) -> tuple[Job, Invoice, str]:
        unique_filename = f"test_{uuid.uuid4()}.pdf"
        file_path = ""
        if create_file:
            file_path = create_sample_pdf_on_disk(unique_filename)
            self.created_files.append(file_path)

        with get_sync_db() as db:
            invoice = Invoice(
                stored_filename=unique_filename,
                original_filename="sample_invoice.pdf",
                file_hash=f"hash_{uuid.uuid4().hex}",
            )
            db.add(invoice)
            db.flush()

            job = Job(
                status=status,
                retry_count=retry_count,
                lease_expires_at=lease_expires_at,
                invoice_id=invoice.id,
            )
            db.add(job)
            db.commit()

            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(invoice.id)
            return job, invoice, file_path

    def test_successful_worker_processing_flow(self):
        """Worker successfully processes an invoice and updates fields in place without creating another invoice."""
        job, invoice, file_path = self._create_test_job_and_invoice()

        result = process_invoice_task(str(job.id))
        self.assertIn("completed successfully", result)

        with get_sync_db() as db:
            refreshed_job = db.query(Job).filter(Job.id == job.id).first()
            refreshed_invoice = db.query(Invoice).filter(Invoice.id == invoice.id).first()

            self.assertEqual(refreshed_job.status, JobStatus.COMPLETED)
            self.assertEqual(refreshed_job.retry_count, 1)
            self.assertIsNone(refreshed_job.lease_expires_at)
            self.assertIsNone(refreshed_job.error_message)

            # Invoice fields were updated in place
            self.assertEqual(refreshed_invoice.company_name, "BOUWPUNT")
            self.assertEqual(refreshed_invoice.invoice_number, "BP2026-999")
            self.assertEqual(float(refreshed_invoice.total_amount), 605.00)

            # Confirm no duplicate invoice was created
            total_invoices = db.query(Invoice).filter(Invoice.stored_filename == invoice.stored_filename).count()
            self.assertEqual(total_invoices, 1)

        # PDF file remains preserved on disk
        self.assertTrue(os.path.exists(file_path), "PDF file must remain on disk after successful processing.")

    def test_concurrent_claim_real_parallelism(self):
        """
        Two independent worker threads running simultaneous transactions against PostgreSQL:
        synchronized by a Barrier, exactly one acquires the claim and the other gets None.
        """
        job, invoice, file_path = self._create_test_job_and_invoice()
        barrier = threading.Barrier(2)

        def worker_attempt():
            # Open an independent DB session in each thread
            with get_sync_db() as thread_db:
                # Synchronize threads at barrier to guarantee simultaneous execution
                barrier.wait(timeout=5)
                now = datetime.utcnow()
                stmt = (
                    update(Job)
                    .where(
                        Job.id == job.id,
                        or_(
                            Job.status == JobStatus.PENDING,
                            and_(
                                Job.status == JobStatus.PROCESSING,
                                Job.lease_expires_at < now,
                            ),
                        ),
                    )
                    .values(
                        status=JobStatus.PROCESSING,
                        retry_count=Job.retry_count + 1,
                        lease_expires_at=now + timedelta(minutes=10),
                        updated_at=now,
                    )
                    .returning(Job.retry_count)
                )
                res = thread_db.execute(stmt).scalar_one_or_none()
                thread_db.commit()
                return res

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futs = [executor.submit(worker_attempt), executor.submit(worker_attempt)]
            results = [f.result() for f in futs]

        # Exactly one thread got token 1; the other got None
        acquired = [r for r in results if r is not None]
        rejected = [r for r in results if r is None]

        self.assertEqual(len(acquired), 1)
        self.assertEqual(acquired[0], 1)
        self.assertEqual(len(rejected), 1)

    def test_fencing_token_write_barrier_discards_stale_worker(self):
        """If a worker's lease expired and a newer worker claimed token 2, the old worker (token 1) is blocked from committing."""
        job, invoice, file_path = self._create_test_job_and_invoice()

        with get_sync_db() as db:
            # Simulate Worker 1 claimed token 1
            db.execute(
                update(Job)
                .where(Job.id == job.id)
                .values(
                    status=JobStatus.PROCESSING,
                    retry_count=1,
                    lease_expires_at=datetime.utcnow() - timedelta(minutes=1),  # expired lease
                )
            )
            # Simulate Worker 2 took over and bumped token to 2
            db.execute(
                update(Job)
                .where(Job.id == job.id)
                .values(
                    status=JobStatus.PROCESSING,
                    retry_count=2,
                    lease_expires_at=datetime.utcnow() + timedelta(minutes=10),
                )
            )
            db.commit()

            # Worker 1 wakes up and attempts to commit with stale token=1
            stale_token = 1
            # 1. Update Invoice (in transaction)
            db.execute(
                update(Invoice)
                .where(Invoice.id == invoice.id)
                .values(company_name="STALE_WORKER_DATA")
            )
            # 2. Write barrier on Job checking token=1 and active lease
            job_upd = db.execute(
                update(Job)
                .where(
                    Job.id == job.id,
                    Job.status == JobStatus.PROCESSING,
                    Job.retry_count == stale_token,
                    Job.lease_expires_at >= datetime.utcnow(),
                )
                .values(status=JobStatus.COMPLETED)
            )
            # Must match 0 rows
            self.assertEqual(job_upd.rowcount, 0)
            # Rollback transaction
            db.rollback()

            # Verify that STALE_WORKER_DATA was rolled back and never persisted
            refreshed_inv = db.query(Invoice).filter(Invoice.id == invoice.id).first()
            self.assertNotEqual(refreshed_inv.company_name, "STALE_WORKER_DATA")

    def test_renew_lease_heartbeat_behaviour(self):
        """renew_lease extends lease for active worker with correct token, fails if token changed."""
        job, invoice, _ = self._create_test_job_and_invoice(
            status=JobStatus.PROCESSING,
            retry_count=1,
            lease_expires_at=datetime.utcnow() + timedelta(minutes=5),
        )

        with get_sync_db() as db:
            # 1. Valid token renewal succeeds
            success = renew_lease(db, job.id, fencing_token=1, extension_minutes=15)
            self.assertTrue(success)

            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertGreater(refreshed.lease_expires_at, datetime.utcnow() + timedelta(minutes=10))

            # 2. Stale token renewal fails
            failure = renew_lease(db, job.id, fencing_token=999, extension_minutes=15)
            self.assertFalse(failure)

    def test_renew_lease_rejects_expired_lease(self):
        """renew_lease must reject renewal if lease_expires_at < now (cannot resurrect expired leases)."""
        job, invoice, _ = self._create_test_job_and_invoice(
            status=JobStatus.PROCESSING,
            retry_count=1,
            lease_expires_at=datetime.utcnow() - timedelta(seconds=10),  # ALREADY EXPIRED
        )

        with get_sync_db() as db:
            success = renew_lease(db, job.id, fencing_token=1, extension_minutes=10)
            self.assertFalse(success, "renew_lease must return False when the current lease is already expired.")

    def test_fail_job_rejects_expired_lease(self):
        """_fail_job must reject updating job to FAILED if the worker's lease has already expired."""
        job, invoice, _ = self._create_test_job_and_invoice(
            status=JobStatus.PROCESSING,
            retry_count=1,
            lease_expires_at=datetime.utcnow() - timedelta(seconds=10),  # ALREADY EXPIRED
        )

        with get_sync_db() as db:
            success = _fail_job(db, job.id, fencing_token=1, error_message="Belated failure after expiration")
            self.assertFalse(success, "_fail_job must return False when worker lease is expired.")

            # Status must NOT be FAILED
            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertEqual(refreshed.status, JobStatus.PROCESSING)

    def test_path_traversal_rejected(self):
        """Worker strictly rejects stored_filename with path traversal sequences and marks job FAILED."""
        malicious_filename = "../../etc/passwd"
        with get_sync_db() as db:
            invoice = Invoice(
                stored_filename=malicious_filename,
                original_filename="malicious.pdf",
                file_hash=f"hash_{uuid.uuid4().hex}",
            )
            db.add(invoice)
            db.flush()

            job = Job(
                status=JobStatus.PENDING,
                retry_count=0,
                invoice_id=invoice.id,
            )
            db.add(job)
            db.commit()

            self.created_job_ids.append(job.id)
            self.created_invoice_ids.append(invoice.id)

        result = process_invoice_task(str(job.id))
        self.assertIn("failed", result)

        with get_sync_db() as db:
            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertEqual(refreshed.status, JobStatus.FAILED)
            self.assertIn("Invalid", refreshed.error_message)

    def test_background_heartbeat_renews_during_slow_operation(self):
        """BackgroundHeartbeat periodically extends lease_expires_at while work is in progress."""
        job, invoice, _ = self._create_test_job_and_invoice(
            status=JobStatus.PROCESSING,
            retry_count=1,
            lease_expires_at=datetime.utcnow() + timedelta(seconds=10),
        )

        # Run heartbeat with short interval of 0.2s extending by 5 minutes
        with BackgroundHeartbeat(job_id=job.id, fencing_token=1, interval_seconds=0.2, extension_minutes=5) as hb:
            time.sleep(0.5)  # Let it fire at least twice
            self.assertFalse(hb.is_lease_lost)

        with get_sync_db() as db:
            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertGreater(refreshed.lease_expires_at, datetime.utcnow() + timedelta(minutes=3))

    def test_background_heartbeat_terminates_cleanly_on_exception(self):
        """BackgroundHeartbeat thread terminates cleanly even when an exception is raised inside the context block."""
        job, invoice, _ = self._create_test_job_and_invoice(
            status=JobStatus.PROCESSING,
            retry_count=1,
            lease_expires_at=datetime.utcnow() + timedelta(minutes=5),
        )
        hb_ref = None
        try:
            with BackgroundHeartbeat(job_id=job.id, fencing_token=1, interval_seconds=0.2) as hb:
                hb_ref = hb
                self.assertTrue(hb._thread.is_alive())
                raise ValueError("Simulated unexpected processing crash")
        except ValueError:
            pass

        # Verify thread stopped cleanly
        self.assertFalse(hb_ref._thread.is_alive())

    def test_ocr_failure_handling(self):
        """When OCR / text extraction fails, the job is marked as FAILED with a sanitized error."""
        job, invoice, file_path = self._create_test_job_and_invoice()

        with patch("src.worker.tasks.PDFService.extract_text") as mock_extract:
            mock_extract.side_effect = PDFServiceError("Corrupted stream in PDF document.")

            result = process_invoice_task(str(job.id))
            self.assertIn("failed: OCR error", result)

        with get_sync_db() as db:
            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertEqual(refreshed.status, JobStatus.FAILED)
            self.assertIn("Text extraction error", refreshed.error_message)
            self.assertIsNone(refreshed.lease_expires_at)

        # PDF file is still preserved
        self.assertTrue(os.path.exists(file_path))

    def test_parsing_failure_handling(self):
        """When InvoiceParserService fails, the job is marked as FAILED and error is recorded safely."""
        job, invoice, file_path = self._create_test_job_and_invoice()

        with patch("src.worker.tasks.InvoiceParserService.parse_invoice_text") as mock_parser:
            mock_parser.side_effect = RuntimeError("Parser regex stack overflow simulation")

            result = process_invoice_task(str(job.id))
            self.assertIn("failed: parsing error", result)

        with get_sync_db() as db:
            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertEqual(refreshed.status, JobStatus.FAILED)
            self.assertIn("Invoice parsing error", refreshed.error_message)

    def test_idempotent_completed_job_skipped(self):
        """If a job is already in COMPLETED status, subsequent task execution safely skips it."""
        job, invoice, _ = self._create_test_job_and_invoice(status=JobStatus.COMPLETED, retry_count=1)

        result = process_invoice_task(str(job.id))
        self.assertIn("skipped: lease not acquired", result)

        with get_sync_db() as db:
            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertEqual(refreshed.status, JobStatus.COMPLETED)
            self.assertEqual(refreshed.retry_count, 1)

    def test_recovery_after_worker_loss_stale_lease(self):
        """If a worker crashes leaving job in PROCESSING with expired lease, a new worker safely takes over."""
        expired_lease = datetime.utcnow() - timedelta(minutes=15)
        job, invoice, file_path = self._create_test_job_and_invoice(
            status=JobStatus.PROCESSING,
            retry_count=1,
            lease_expires_at=expired_lease,
        )

        result = process_invoice_task(str(job.id))
        self.assertIn("completed successfully", result)

        with get_sync_db() as db:
            refreshed = db.query(Job).filter(Job.id == job.id).first()
            self.assertEqual(refreshed.status, JobStatus.COMPLETED)
            # Retry count incremented from 1 to 2
            self.assertEqual(refreshed.retry_count, 2)
            self.assertIsNone(refreshed.lease_expires_at)


if __name__ == "__main__":
    unittest.main()
