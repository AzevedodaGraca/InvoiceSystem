import logging
import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Dict, List, Optional

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import and_, or_, update, delete, text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import get_sync_db
from src.services.invoice_parser_service import InvoiceParserService
from src.services.pdf_service import OCRError, PDFService, PDFServiceError
from src.services.deduplication_service import (
    compute_normalized_identity,
    compute_invoice_lock_key,
    compute_invoice_lock_keys,
    find_duplicate_invoice,
)
from src.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


def _parse_date_safe(date_str: Optional[str]) -> Optional[date]:
    """Parse dates in ISO or standard European formats safely."""
    if not date_str:
        return None
    try:
        return date.fromisoformat(str(date_str).strip())
    except (ValueError, TypeError):
        pass
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d-%m-%y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(date_str).strip(), fmt).date()
        except (ValueError, TypeError):
            pass
    return None


def _parse_decimal_safe(amount_str: Optional[object]) -> Optional[Decimal]:
    """Parse decimal values supporting comma and dot decimal separators."""
    if amount_str is None:
        return None
    if isinstance(amount_str, Decimal):
        return amount_str
    if isinstance(amount_str, (int, float)):
        return Decimal(str(amount_str))
    s = str(amount_str).strip()
    s = re.sub(r"[^\d.,-]", "", s)
    if not s:
        return None
    try:
        if "." in s and "," in s:
            if s.rfind(".") < s.rfind(","):
                cleaned = s.replace(".", "").replace(",", ".")
            else:
                cleaned = s.replace(",", "")
        elif "," in s:
            cleaned = s.replace(",", ".")
        else:
            cleaned = s
        return Decimal(cleaned)
    except Exception:
        try:
            return Decimal(str(amount_str))
        except Exception:
            return None


def renew_lease(
    db: Session,
    job_id: uuid.UUID,
    fencing_token: int,
    extension_minutes: int = 10,
) -> bool:
    """
    Renews the lease of an active job atomically only if:
    1. Job.id matches
    2. Job.status is PROCESSING
    3. Job.retry_count matches the active fencing token
    4. Job.lease_expires_at >= now (an expired lease CANNOT be renewed)
    """
    now = datetime.utcnow()
    stmt = (
        update(Job)
        .where(
            Job.id == job_id,
            Job.status == JobStatus.PROCESSING,
            Job.retry_count == fencing_token,
            Job.lease_expires_at >= now,  # A lease already expired CANNOT be renewed
        )
        .values(
            lease_expires_at=now + timedelta(minutes=extension_minutes),
            updated_at=now,
        )
    )
    result = db.execute(stmt)
    db.commit()
    return result.rowcount > 0


def _fail_job(
    db: Session,
    job_id: uuid.UUID,
    fencing_token: int,
    error_message: str,
) -> bool:
    """
    Conditionally marks a job as FAILED only if:
    1. Job.id matches
    2. Job.status is PROCESSING
    3. Job.retry_count matches the active fencing token
    4. Job.lease_expires_at >= now (worker with expired lease cannot alter job state)
    """
    now = datetime.utcnow()
    try:
        stmt = (
            update(Job)
            .where(
                Job.id == job_id,
                Job.status == JobStatus.PROCESSING,
                Job.retry_count == fencing_token,
                Job.lease_expires_at >= now,  # Stale worker with expired lease cannot alter state
            )
            .values(
                status=JobStatus.FAILED,
                error_message=error_message,
                lease_expires_at=None,
                updated_at=now,
            )
        )
        result = db.execute(stmt)
        db.commit()
        return result.rowcount > 0
    except Exception as fe:
        logger.error(f"Error marking job {job_id} as FAILED: {str(fe)}")
        db.rollback()
        return False


class BackgroundHeartbeat:
    """
    Runs a background daemon thread that periodically calls renew_lease
    using independent database sessions.
    Guarantees clean shutdown even if OCR or parsing raises exceptions.
    """

    def __init__(
        self,
        job_id: uuid.UUID,
        fencing_token: int,
        interval_seconds: float = 120.0,
        extension_minutes: int = 10,
    ):
        self.job_id = job_id
        self.fencing_token = fencing_token
        self.interval_seconds = interval_seconds
        self.extension_minutes = extension_minutes
        self.stop_event = threading.Event()
        self.lease_lost_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval_seconds):
            try:
                with get_sync_db() as db:
                    renewed = renew_lease(
                        db=db,
                        job_id=self.job_id,
                        fencing_token=self.fencing_token,
                        extension_minutes=self.extension_minutes,
                    )
                    if not renewed:
                        logger.warning(
                            f"Background heartbeat: lease lost for Job {self.job_id} (token={self.fencing_token})."
                        )
                        self.lease_lost_event.set()
                        break
                    logger.debug(
                        f"Background heartbeat: successfully renewed lease for Job {self.job_id}."
                    )
            except Exception as e:
                logger.error(f"Background heartbeat DB error for Job {self.job_id}: {str(e)}")

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"heartbeat-{self.job_id}")
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def __enter__(self) -> "BackgroundHeartbeat":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.stop()
        return False

    @property
    def is_lease_lost(self) -> bool:
        return self.lease_lost_event.is_set()


@celery_app.task(name="src.worker.tasks.process_invoice_task")
def process_invoice_task(job_id_str: str) -> str:
    """
    Celery background worker task to process an uploaded invoice.
    Uses atomic claim, monotonically increasing fencing token, background heartbeat,
    strict path traversal validation, and a transactional write barrier.
    """
    job_id = uuid.UUID(job_id_str)
    task_start = time.monotonic()
    logger.info(f"Starting async invoice processing for Job ID: {job_id}")

    with get_sync_db() as db:
        now = datetime.utcnow()
        lease_duration = timedelta(minutes=10)
        new_lease_expiration = now + lease_duration

        # 1. Claim Atómico: Transita PENDING -> PROCESSING ou recupera lease expirado
        claim_stmt = (
            update(Job)
            .where(
                Job.id == job_id,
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
                retry_count=Job.retry_count + 1,  # Fencing token incrementado
                lease_expires_at=new_lease_expiration,
                error_message=None,
                updated_at=now,
            )
            .returning(Job.retry_count)
        )
        res = db.execute(claim_stmt)
        fencing_token = res.scalar_one_or_none()
        db.commit()

        if fencing_token is None:
            logger.warning(
                f"Job {job_id} could not be claimed: active lease held or already processed."
            )
            return f"Job {job_id} skipped: lease not acquired."

        logger.info(f"Job {job_id} claimed successfully with fencing token {fencing_token}.")

        # 2. Resolução e Validação de Segurança do Ficheiro PDF (Path Traversal Protection)
        job = (
            db.query(Job)
            .options(joinedload(Job.invoice))
            .filter(Job.id == job_id)
            .first()
        )
        if not job or not job.invoice:
            logger.error(f"Job {job_id} has no associated Invoice record.")
            _fail_job(db, job_id, fencing_token, "Invoice record not found for job.")
            return f"Job {job_id} failed: missing invoice."

        raw_stored_name = (job.invoice.stored_filename or "").strip()
        if not raw_stored_name or "/" in raw_stored_name or "\\" in raw_stored_name or ".." in raw_stored_name:
            logger.warning(f"Security alert: Malicious or invalid stored_filename '{job.invoice.stored_filename}' for Job {job_id}.")
            _fail_job(db, job_id, fencing_token, "Invalid stored filename.")
            return f"Job {job_id} failed: invalid stored_filename."

        base_dir = os.path.abspath(settings.UPLOAD_DIR)
        file_path = os.path.abspath(os.path.join(base_dir, raw_stored_name))

        # Strict containment check: file_path must be directly within base_dir
        if os.path.dirname(file_path) != base_dir or os.path.commonpath([base_dir, file_path]) != base_dir:
            logger.warning(f"Security alert: Path traversal detected for Job {job_id} (path: '{file_path}').")
            _fail_job(db, job_id, fencing_token, "Invalid file path.")
            return f"Job {job_id} failed: path traversal."

        if not os.path.isfile(file_path):
            logger.error(f"Original PDF file '{file_path}' not found on disk for Job {job_id}.")
            _fail_job(db, job_id, fencing_token, "Original PDF file not found on disk.")
            return f"Job {job_id} failed: file missing on disk."

        # 3. Processamento Protegido por Heartbeat Periódico em Segundo Plano
        with BackgroundHeartbeat(job_id=job_id, fencing_token=fencing_token, interval_seconds=120.0) as heartbeat:
            # 3.1 Extracção de Texto (OCR / Digital)
            try:
                raw_text, ocr_used = PDFService.extract_text(file_path)
                logger.info(
                    f"Job {job_id} (invoice={job.invoice_id}): Text extracted successfully "
                    f"(OCR used: {ocr_used}, elapsed_s={time.monotonic() - task_start:.2f})."
                )
            except SoftTimeLimitExceeded:
                elapsed = time.monotonic() - task_start
                logger.error(
                    f"Job {job_id} (invoice={job.invoice_id}) exceeded soft time limit during OCR "
                    f"(elapsed_s={elapsed:.2f})."
                )
                _fail_job(db, job_id, fencing_token, "Invoice processing timed out.")
                return f"Job {job_id} failed: soft time limit exceeded."
            except (PDFServiceError, OCRError, Exception) as ocr_err:
                logger.error(
                    f"OCR/text extraction failed for Job {job_id} (invoice={job.invoice_id}, "
                    f"elapsed_s={time.monotonic() - task_start:.2f}): {str(ocr_err)}"
                )
                sanitized_err = f"Text extraction error: {str(ocr_err)}"
                _fail_job(db, job_id, fencing_token, sanitized_err)
                return f"Job {job_id} failed: OCR error."

            # Validação do lease pós-OCR
            if heartbeat.is_lease_lost:
                logger.warning(f"Job {job_id} lease lost during/after OCR. Aborting.")
                return f"Job {job_id} aborted: lease lost."

            # 3.2 Parsing da Factura com InvoiceParserService
            try:
                parsed_dict = InvoiceParserService.parse_invoice_text(raw_text)
                logger.info(
                    f"Job {job_id} (invoice={job.invoice_id}): Text parsed successfully "
                    f"(elapsed_s={time.monotonic() - task_start:.2f})."
                )
            except SoftTimeLimitExceeded:
                elapsed = time.monotonic() - task_start
                logger.error(
                    f"Job {job_id} (invoice={job.invoice_id}) exceeded soft time limit during parsing "
                    f"(elapsed_s={elapsed:.2f})."
                )
                _fail_job(db, job_id, fencing_token, "Invoice processing timed out.")
                return f"Job {job_id} failed: soft time limit exceeded."
            except Exception as parse_err:
                logger.error(
                    f"Invoice parsing failed for Job {job_id} (invoice={job.invoice_id}, "
                    f"elapsed_s={time.monotonic() - task_start:.2f}): {str(parse_err)}"
                )
                sanitized_err = f"Invoice parsing error: {str(parse_err)}"
                _fail_job(db, job_id, fencing_token, sanitized_err)
                return f"Job {job_id} failed: parsing error."

            # Validação do lease pós-parsing
            if heartbeat.is_lease_lost:
                logger.warning(f"Job {job_id} lease lost during/after parsing. Aborting.")
                return f"Job {job_id} aborted: lease lost."

            # 3.3 Normalização segura dos campos extraídos
            c_name = parsed_dict.get("company_name")
            v_num = parsed_dict.get("vat_number")
            i_num = parsed_dict.get("invoice_number")
            norm_c, norm_v, norm_i = compute_normalized_identity(c_name, v_num, i_num)

            inv_date = _parse_date_safe(parsed_dict.get("invoice_date"))
            d_date = _parse_date_safe(parsed_dict.get("due_date"))
            sub_amt = _parse_decimal_safe(parsed_dict.get("subtotal"))
            vat_amt = _parse_decimal_safe(parsed_dict.get("vat_amount"))
            tot_amt = _parse_decimal_safe(parsed_dict.get("total_amount"))

            # 3.4 Concurrency & Deduplicação: acquire transaction-scoped advisory locks in deterministic sorted order
            lock_keys = compute_invoice_lock_keys(c_name, v_num, i_num)
            if lock_keys:
                try:
                    if db.get_bind().dialect.name == "postgresql":
                        for k in lock_keys:
                            db.execute(sa_text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": k})
                except Exception as lock_err:
                    db.rollback()
                    logger.error(f"Failed to acquire advisory lock in task for Job {job_id}: {lock_err}")
                    sanitized_err = "Database concurrency lock failure."
                    _fail_job(db, job_id, fencing_token, sanitized_err)
                    return f"Job {job_id} failed: advisory lock error."

            # Check for duplicate invoice (excluding current placeholder invoice)
            canonical = find_duplicate_invoice(
                db,
                company_name=c_name,
                vat_number=v_num,
                invoice_number=i_num,
                exclude_id=job.invoice_id,
            )
            if not canonical and job.invoice and job.invoice.file_hash:
                canonical = db.query(Invoice).filter(
                    Invoice.file_hash == job.invoice.file_hash,
                    Invoice.id != job.invoice_id,
                ).first()

            if canonical:
                logger.warning(
                    f"Job {job_id}: Duplicate invoice detected (company='{c_name}', vat='{v_num}', inv='{i_num}') "
                    f"matching canonical invoice {canonical.id}."
                )
                try:
                    # Step A: Update Job with COMPLETED status, pointing to canonical.id and duplicate message
                    job_update = db.execute(
                        update(Job)
                        .where(
                            Job.id == job_id,
                            Job.status == JobStatus.PROCESSING,
                            Job.retry_count == fencing_token,
                            Job.lease_expires_at >= datetime.utcnow(),
                        )
                        .values(
                            status=JobStatus.COMPLETED,
                            invoice_id=canonical.id,
                            error_message=f"DUPLICATE: This invoice is already registered (Invoice ID: {canonical.id}).",
                            lease_expires_at=None,
                            updated_at=datetime.utcnow(),
                        )
                    )
                    if job_update.rowcount == 0:
                        db.rollback()
                        logger.warning(
                            f"Job {job_id} fencing token validation failed upon duplicate completion (token={fencing_token})."
                        )
                        return f"Job {job_id} aborted: fenced out on completion."

                    # Step B: Reassign relationship and delete the temporary placeholder invoice
                    ph_inv = job.invoice
                    job.invoice = canonical
                    db.flush()
                    if ph_inv and ph_inv.id != canonical.id:
                        db.delete(ph_inv)

                    # Step C: Commit transaction atomically
                    db.commit()

                    # Step D: Remove newly uploaded duplicate file from disk (never delete canonical PDF)
                    canonical_filename = canonical.stored_filename
                    canonical_path = os.path.abspath(os.path.join(base_dir, canonical_filename)) if canonical_filename else None
                    if file_path and os.path.exists(file_path):
                        if canonical_path is None or file_path != canonical_path:
                            try:
                                os.remove(file_path)
                                logger.info(f"Cleaned up duplicate upload file '{file_path}' for Job {job_id}.")
                            except Exception as rm_err:
                                logger.error(f"Failed to remove duplicate file '{file_path}': {rm_err}")
                        else:
                            logger.warning(f"Skipping duplicate removal: path matches canonical path '{file_path}'.")

                    logger.info(f"Job {job_id} resolved as duplicate of invoice {canonical.id}.")
                    return f"Job {job_id} completed: duplicate of invoice {canonical.id}."

                except Exception as dup_err:
                    db.rollback()
                    logger.exception(f"Error handling duplicate for job {job_id}: {str(dup_err)}")
                    _fail_job(db, job_id, fencing_token, "Failed to resolve duplicate invoice.")
                    raise

            # 3.5 Conclusão Transaccional e Barreira de Escrita (Write Barrier)
            try:
                # Passo A: Actualiza a Invoice existente com os dados extraídos e colunas normalizadas
                db.execute(
                    update(Invoice)
                    .where(Invoice.id == job.invoice_id)
                    .values(
                        company_name=c_name,
                        invoice_number=i_num,
                        delivery_type=parsed_dict.get("delivery_type"),
                        delivery_address=parsed_dict.get("delivery_address"),
                        billing_address=parsed_dict.get("billing_address"),
                        purchase_order=parsed_dict.get("purchase_order"),
                        vat_number=v_num,
                        invoice_date=inv_date,
                        due_date=d_date,
                        subtotal=sub_amt,
                        vat_amount=vat_amt,
                        total_amount=tot_amt,
                        currency=parsed_dict.get("currency"),
                        raw_text=raw_text,
                        normalized_company_name=norm_c,
                        normalized_vat_number=norm_v,
                        normalized_invoice_number=norm_i,
                    )
                )

                # Passo B: Validação estrita do Fencing Token e Lease activo no Job
                job_update = db.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.status == JobStatus.PROCESSING,
                        Job.retry_count == fencing_token,
                        Job.lease_expires_at >= datetime.utcnow(),
                    )
                    .values(
                        status=JobStatus.COMPLETED,
                        lease_expires_at=None,
                        error_message=None,
                        updated_at=datetime.utcnow(),
                    )
                )

                # Passo C: Barreira de Escrita - Se o Job não for actualizado, ROLLBACK imediato
                if job_update.rowcount == 0:
                    db.rollback()
                    logger.warning(
                        f"Job {job_id} fencing token validation failed upon completion (token={fencing_token}). "
                        "Rolling back transaction. No Invoice updates were persisted."
                    )
                    return f"Job {job_id} aborted: fenced out on completion."

                # Passo D: Sucesso - Commit único atómico
                db.commit()
                logger.info(
                    f"Job {job_id} (invoice={job.invoice_id}) completed successfully "
                    f"(token={fencing_token}, duration_s={time.monotonic() - task_start:.2f})."
                )
                return f"Job {job_id} completed successfully"

            except IntegrityError as ie:
                db.rollback()
                err_msg = str(ie.orig) if hasattr(ie, "orig") else str(ie)
                is_dup_constraint = any(idx in err_msg for idx in [
                    "uq_invoices_vat_invoice",
                    "uq_invoices_company_invoice",
                    "ix_invoices_file_hash",
                ])
                if is_dup_constraint:
                    logger.warning(f"Job {job_id}: Unique constraint race condition hit: {err_msg}. Resolving as duplicate.")
                    canonical = find_duplicate_invoice(
                        db,
                        company_name=c_name,
                        vat_number=v_num,
                        invoice_number=i_num,
                        exclude_id=job.invoice_id,
                    )
                    if not canonical and job.invoice and job.invoice.file_hash:
                        canonical = db.query(Invoice).filter(
                            Invoice.file_hash == job.invoice.file_hash,
                            Invoice.id != job.invoice_id,
                        ).first()
                    if canonical:
                        job_update = db.execute(
                            update(Job)
                            .where(
                                Job.id == job_id,
                                Job.status == JobStatus.PROCESSING,
                                Job.retry_count == fencing_token,
                                Job.lease_expires_at >= datetime.utcnow(),
                            )
                            .values(
                                status=JobStatus.COMPLETED,
                                invoice_id=canonical.id,
                                error_message=f"DUPLICATE: This invoice is already registered (Invoice ID: {canonical.id}).",
                                lease_expires_at=None,
                                updated_at=datetime.utcnow(),
                            )
                        )
                        ph_inv = job.invoice
                        job.invoice = canonical
                        db.flush()
                        if ph_inv and ph_inv.id != canonical.id:
                            db.delete(ph_inv)
                        db.commit()
                        canonical_filename = canonical.stored_filename
                        canonical_path = os.path.abspath(os.path.join(base_dir, canonical_filename)) if canonical_filename else None
                        if file_path and os.path.exists(file_path):
                            if canonical_path is None or file_path != canonical_path:
                                try:
                                    os.remove(file_path)
                                except Exception:
                                    pass
                        return f"Job {job_id} completed: duplicate of invoice {canonical.id}."

                logger.exception(f"IntegrityError in Job {job_id}: {str(ie)}")
                _fail_job(db, job_id, fencing_token, "Database integrity error persisting invoice.")
                raise
            except Exception as commit_err:
                db.rollback()
                logger.exception(f"Error persisting completed job {job_id}: {str(commit_err)}")
                _fail_job(db, job_id, fencing_token, "Failed to persist completed invoice data.")
                raise


def recover_stale_jobs(
    db: Session,
    max_retries: int = 3,
    pending_timeout_minutes: int = 10,
) -> Dict[str, object]:
    """
    Recovers orphaned and stale jobs atomically:
    1. PROCESSING jobs whose lease has expired.
    2. PENDING jobs older than pending_timeout_minutes (addressing crash before Redis publish).
    
    Guarantees:
    - Never increments retry_count during recovery (invalida old worker by setting status=PENDING & lease=None).
    - If retry_count >= max_retries, transitions job to FAILED.
    - Uses FOR UPDATE SKIP LOCKED to prevent duplicate recovery runs.
    - Single commit for state change before Redis enqueue.
    - If Celery dispatch fails, conditionally marks job as FAILED with a sanitized error message.
    """
    now = datetime.utcnow()
    pending_threshold = now - timedelta(minutes=pending_timeout_minutes)

    recovered_ids: List[str] = []
    failed_limit_ids: List[str] = []
    failed_publish_ids: List[str] = []
    to_publish: List[uuid.UUID] = []

    # FASE 1: Selecção e Reclamação Atómica com SKIP LOCKED
    stale_jobs = (
        db.query(Job)
        .filter(
            or_(
                and_(
                    Job.status == JobStatus.PROCESSING,
                    Job.lease_expires_at < now,
                ),
                and_(
                    Job.status == JobStatus.PENDING,
                    Job.updated_at < pending_threshold,
                ),
            )
        )
        .with_for_update(skip_locked=True)
        .all()
    )

    for job in stale_jobs:
        if job.retry_count >= max_retries:
            job.status = JobStatus.FAILED
            job.lease_expires_at = None
            job.error_message = (
                f"Exceeded maximum automatic retry attempts ({max_retries}). "
                "Manual retry required."
            )
            job.updated_at = now
            failed_limit_ids.append(str(job.id))
        else:
            job.status = JobStatus.PENDING
            job.lease_expires_at = None
            job.error_message = "Recovered from stale lease / orphaned state."
            job.updated_at = now
            to_publish.append(job.id)

    db.commit()

    # FASE 2: Publicação no Celery / Redis após commit
    for job_id in to_publish:
        try:
            process_invoice_task.delay(str(job_id))
            recovered_ids.append(str(job_id))
        except Exception as broker_err:
            logger.error(
                f"Failed to enqueue recovered Job {job_id} to broker: {broker_err}",
                exc_info=True,
            )
            sanitized_err = "Failed to enqueue task: message broker temporarily unavailable."
            stmt = (
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status == JobStatus.PENDING,
                )
                .values(
                    status=JobStatus.FAILED,
                    error_message=sanitized_err,
                    lease_expires_at=None,
                    updated_at=datetime.utcnow(),
                )
            )
            res = db.execute(stmt)
            db.commit()
            if res.rowcount > 0:
                failed_publish_ids.append(str(job_id))

    total_failed = failed_limit_ids + failed_publish_ids
    return {
        "recovered_count": len(recovered_ids),
        "failed_count": len(total_failed),
        "recovered_job_ids": recovered_ids,
        "failed_job_ids": total_failed,
    }

