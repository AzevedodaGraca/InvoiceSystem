import hashlib
import logging
import os
import secrets
import tempfile
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional

from fastapi import APIRouter, Cookie, Depends, File, Header, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select, update, delete, and_, or_, func, text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.schemas import (
    InvoiceListResponse,
    DashboardSummaryResponse,
    JobResponse,
    JobDetailResponse,
    UploadInvoiceResponse,
    RecoverStaleJobsResponse,
    ExtractTextRequest,
    ExtractTextResponse,
    ParseInvoiceRequest,
    ParseInvoiceResponse,
    ParsedInvoice,
    InvoiceResponse,
    DuplicateInvoiceInfo,
    DuplicateInvoiceResponse,
    LoginRequest,
    AuthStatusResponse,
    LogoutResponse,
)
from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import get_db, get_sync_db
from src.worker.tasks import process_invoice_task, recover_stale_jobs
from src.services.auth_service import (
    SESSION_COOKIE_NAME,
    AuthConfigurationError,
    SessionStoreError,
    authenticate_user,
    check_login_rate_limit,
    create_session,
    invalidate_session,
    record_failed_login,
    reset_login_rate_limit,
    validate_session,
)
from src.services.ocr_service import OCRService
from src.services.ops_service import collect_operational_status
from src.services.pdf_service import PDFServiceError, OCRError
from src.services.storage_service import (
    InvalidStorageFilenameError,
    StorageError,
    StorageNotFoundError,
    get_storage_service,
    validate_storage_filename,
)
from src.services.deduplication_service import (
    compute_normalized_identity,
    compute_invoice_lock_key,
    compute_invoice_lock_keys,
    find_duplicate_invoice_async,
)


import re
import anyio

logger = logging.getLogger(__name__)


async def require_authenticated_user(
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> str:
    """
    Shared authentication dependency protecting all InvoiceSystem API routes.
    Validates the HttpOnly opaque session cookie against Redis (fail-closed).
    """
    username = await anyio.to_thread.run_sync(validate_session, session_cookie)
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    return username


auth_router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])
admin_router = APIRouter(prefix="/api/v1")
router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_authenticated_user)])


@auth_router.post(
    "/login",
    response_model=AuthStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Administrator Login",
    description="Authenticates the single administrator account and sets an HttpOnly session cookie.",
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
):
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = await anyio.to_thread.run_sync(check_login_rate_limit, client_ip)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    is_valid = await anyio.to_thread.run_sync(
        authenticate_user, payload.username, payload.password
    )
    if not is_valid:
        await anyio.to_thread.run_sync(record_failed_login, client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    await anyio.to_thread.run_sync(reset_login_rate_limit, client_ip)
    username = (settings.APP_ADMIN_USERNAME or payload.username).strip()

    try:
        session_token = await anyio.to_thread.run_sync(create_session, username)
    except AuthConfigurationError:
        logger.error("Login succeeded credential check but SESSION_SECRET_KEY is not configured properly.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is not configured.",
        )
    except SessionStoreError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable.",
        )

    max_age = max(60, int(settings.SESSION_TTL_HOURS) * 3600)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        max_age=max_age,
        path="/",
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
    )
    return AuthStatusResponse(authenticated=True, username=username)


@auth_router.post(
    "/logout",
    response_model=LogoutResponse,
    status_code=status.HTTP_200_OK,
    summary="Logout",
    description="Invalidates the active server-side session and clears the authentication cookie.",
)
async def logout(
    response: Response,
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
):
    if session_cookie:
        await anyio.to_thread.run_sync(invalidate_session, session_cookie)

    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
    )
    return LogoutResponse(message="Logged out successfully.")


@auth_router.get(
    "/me",
    response_model=AuthStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Current Authentication State",
    description="Returns minimal authentication state for the active session, or 401 if unauthenticated.",
)
async def auth_me(
    username: str = Depends(require_authenticated_user),
):
    return AuthStatusResponse(authenticated=True, username=username)


class FileSizeExceededError(Exception):
    """Raised when an uploaded file exceeds the maximum allowed size during streaming."""
    pass


class InvalidPDFSignatureError(Exception):
    """Raised when an uploaded file does not start with a valid PDF magic signature."""
    pass


MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
CHUNK_SIZE = 1024 * 1024          # 1 MB chunk size


def write_file_and_hash(target_path: str, upload_file: UploadFile) -> str:
    """
    Write file to target_path in chunks, validating the PDF magic signature,
    enforcing the maximum file size, and calculating the SHA-256 hash.
    Cleans up any partial file if an exception occurs.
    """
    hasher = hashlib.sha256()
    total_bytes = 0
    first_chunk = True

    try:
        with open(target_path, "wb") as buffer:
            upload_file.file.seek(0)
            while chunk := upload_file.file.read(CHUNK_SIZE):
                if first_chunk:
                    first_chunk = False
                    # Validate PDF magic signature (%PDF-)
                    if not chunk.lstrip().startswith(b"%PDF-"):
                        raise InvalidPDFSignatureError(
                            "Invalid PDF file. The file header does not begin with '%PDF-'."
                        )

                total_bytes += len(chunk)
                if total_bytes > MAX_FILE_SIZE:
                    raise FileSizeExceededError(
                        f"File size exceeds the {MAX_FILE_SIZE // (1024 * 1024)} MB limit."
                    )

                buffer.write(chunk)
                hasher.update(chunk)

        if total_bytes == 0:
            raise InvalidPDFSignatureError("File is empty (0 bytes).")

        return hasher.hexdigest()

    except Exception:
        # Guarantee removal of partial or rejected file from disk
        if os.path.exists(target_path):
            try:
                os.remove(target_path)
            except Exception as rm_err:
                logger.error(f"Failed to remove partial file '{target_path}': {str(rm_err)}")
        raise


def sanitize_filename(filename: str) -> str:
    """Sanitize the filename to prevent security issues like path traversal."""
    if not filename:
        return "unnamed"
    base = os.path.basename(filename)
    # Allow alphanumeric, dots, underscores, hyphens
    cleaned = re.sub(r'[^a-zA-Z0-9_\-\.]', '', base)
    return cleaned or "unnamed"


def make_duplicate_response(existing_invoice: Invoice, detail: Optional[str] = None) -> JSONResponse:
    """Constructs a standard HTTP 409 Conflict response for a duplicate invoice."""
    info = DuplicateInvoiceInfo.model_validate(existing_invoice)
    msg = "This invoice is already registered."
    det = detail or f"An invoice with identical number and supplier has already been registered (Invoice ID: {existing_invoice.id})."
    data = DuplicateInvoiceResponse(
        status="duplicate",
        message=msg,
        detail=det,
        existing_invoice=info,
    ).model_dump(mode="json")
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=data)


@router.post(
    "/upload-invoice",
    response_model=UploadInvoiceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload PDF Invoice",
    description="Uploads a PDF invoice, extracts text via OCR, parses invoice data, persists to database, and returns structured invoice details.",
)
async def upload_invoice(
    response: Response,
    file: UploadFile = File(...),
    async_process: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
):
    # 1. Sanitize original filename for logging and validation
    original_filename = sanitize_filename(file.filename)
    
    # 2. Validate File Extension
    if not original_filename.lower().endswith(".pdf"):
        logger.warning(
            f"Validation failed: File '{original_filename}' has invalid extension. Rejecting upload."
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file extension. Only .pdf files are allowed."
        )

    # 3. Validate MIME/Content Type
    if file.content_type != "application/pdf":
        logger.warning(
            f"Validation failed: File '{original_filename}' has invalid MIME type '{file.content_type}'. Rejecting upload."
        )
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Unsupported media type. Only application/pdf is allowed."
        )

    # 4. Preliminary check on declared file size (10 MB limit)
    if file.size is not None and file.size > MAX_FILE_SIZE:
        logger.warning(
            f"Validation failed: File '{original_filename}' declared size ({file.size} bytes) exceeds 10MB limit. Rejecting upload."
        )
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="File size exceeds the 10 MB limit."
        )

    # 5. Resolve configured StorageService (local filesystem or private Supabase Storage)
    try:
        storage = get_storage_service()
    except StorageError as storage_cfg_err:
        logger.error(f"Storage backend configuration error: {storage_cfg_err}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error configuring upload storage.",
        )

    # 6. Generate unique filename
    unique_filename = f"{uuid.uuid4()}.pdf"
    saved_to_storage = False

    async def _cleanup_stored_file() -> None:
        if not saved_to_storage:
            return
        try:
            await anyio.to_thread.run_sync(storage.delete, unique_filename)
        except Exception as rm_err:
            logger.error(
                f"Failed to remove stored file '{unique_filename}' during cleanup: {type(rm_err).__name__}"
            )

    logger.info(
        f"Validation passed for '{original_filename}' ({file.size or 'unknown'} bytes). "
        f"Persisting via '{storage.backend_name}' storage as '{unique_filename}'."
    )

    # 7. Stream upload into a temporary file, validating PDF signature, size limit, and SHA-256
    fd, temp_upload_path = tempfile.mkstemp(prefix="upload_", suffix=".pdf")
    os.close(fd)
    try:
        try:
            file_hash = await anyio.to_thread.run_sync(write_file_and_hash, temp_upload_path, file)
        except InvalidPDFSignatureError as pe:
            logger.warning(f"Validation failed for '{original_filename}': {str(pe)}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid PDF file. The file content does not match a valid PDF signature.",
            )
        except FileSizeExceededError as fe:
            logger.warning(f"Validation failed for '{original_filename}': {str(fe)}")
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="File size exceeds the 10 MB limit.",
            )
        except Exception as e:
            logger.error(f"Failed to buffer uploaded file: {type(e).__name__}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to save uploaded file.",
            )

        # 8. Check for duplicate invoice using computed SHA-256 before persisting to storage
        try:
            dup_query = select(Invoice).filter(Invoice.file_hash == file_hash)
            dup_result = await db.execute(dup_query)
            existing_invoice = dup_result.scalar_one_or_none()
            if existing_invoice:
                logger.warning(
                    f"Duplicate invoice detected for '{original_filename}' with hash '{file_hash}' "
                    f"matching invoice {existing_invoice.id}. Rejecting upload."
                )
                return make_duplicate_response(
                    existing_invoice,
                    detail=f"An invoice with identical content has already been uploaded (Invoice ID: {existing_invoice.id}).",
                )
        except HTTPException:
            raise
        except Exception as db_check_err:
            logger.error(f"Database error during duplicate check: {str(db_check_err)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Database error validating invoice uniqueness.",
            )

        # 8b. Persist validated PDF to configured storage backend
        try:
            await anyio.to_thread.run_sync(
                storage.save_from_path,
                unique_filename,
                temp_upload_path,
                "application/pdf",
            )
            saved_to_storage = True
        except StorageError as st_err:
            logger.error(f"Storage backend error saving '{unique_filename}': {st_err}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to save uploaded file.",
            )
    finally:
        if os.path.exists(temp_upload_path):
            try:
                os.remove(temp_upload_path)
            except OSError:
                pass

    # 9. Branch: Asynchronous processing vs Synchronous processing
    if async_process:
        # Asynchronous processing path:
        # 1. Create Invoice with initial metadata
        try:
            db_invoice = Invoice(
                original_filename=original_filename,
                stored_filename=unique_filename,
                file_hash=file_hash,
            )
            db.add(db_invoice)
            await db.flush()

            db_job = Job(
                status=JobStatus.PENDING,
                retry_count=0,
                invoice_id=db_invoice.id,
            )
            db.add(db_job)
            await db.commit()
            await db.refresh(db_job)
            await db.refresh(db_invoice)
        except Exception as db_err:
            await db.rollback()
            await _cleanup_stored_file()
            logger.error(f"Database error while saving async invoice/job: {str(db_err)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist initial invoice record in database."
            )

        # 2. Enqueue background task to Celery
        try:
            process_invoice_task.delay(str(db_job.id))
        except Exception as celery_err:
            logger.error(f"Failed to enqueue Celery task for job {db_job.id}: {str(celery_err)}")
            await db.execute(
                update(Job)
                .where(Job.id == db_job.id, Job.status == JobStatus.PENDING)
                .values(
                    status=JobStatus.FAILED,
                    error_message="Failed to enqueue task: message broker temporarily unavailable.",
                    updated_at=datetime.utcnow(),
                )
            )
            await db.commit()
            # NEVER delete the original PDF on Celery dispatch failure!
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Message broker temporarily unavailable. Job marked as FAILED."
            )

        response.status_code = status.HTTP_202_ACCEPTED
        logger.info(f"Asynchronously enqueued invoice {db_invoice.id} with Job {db_job.id} for '{unique_filename}'.")
        return UploadInvoiceResponse(
            filename=unique_filename,
            message="Invoice uploaded and enqueued for background processing.",
            invoice=db_invoice,
            job_id=db_job.id,
        )

    # 10. Perform text extraction and OCR parsing (Synchronous path)
    try:
        text, ocr_used, parsed_dict = await OCRService.extract_invoice_text(unique_filename)
    except FileNotFoundError as fnf:
        logger.error(f"Uploaded file missing during extraction for '{original_filename}': {str(fnf)}")
        await _cleanup_stored_file()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Uploaded file could not be found for processing.",
        )
    except OCRError as oe:
        logger.error(f"OCR engine error during sync upload for '{original_filename}': {str(oe)}")
        await _cleanup_stored_file()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to extract text from PDF document using OCR.",
        )
    except PDFServiceError as pe:
        logger.error(f"PDFService error during sync upload for '{original_filename}': {str(pe)}")
        await _cleanup_stored_file()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process and extract text from PDF document.",
        )
    except Exception as e:
        logger.exception(f"Unexpected error during sync extraction for '{original_filename}': {str(e)}")
        await _cleanup_stored_file()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred during invoice extraction.",
        )

    if not parsed_dict:
        parsed_dict = {}

    c_name = parsed_dict.get("company_name")
    v_num = parsed_dict.get("vat_number")
    i_num = parsed_dict.get("invoice_number")
    norm_c, norm_v, norm_i = compute_normalized_identity(c_name, v_num, i_num)

    # Concurrency control: acquire transaction-scoped advisory locks in deterministic sorted order
    lock_keys = compute_invoice_lock_keys(c_name, v_num, i_num)
    if lock_keys:
        try:
            bind = db.get_bind()
            if bind.dialect.name == "postgresql":
                for k in lock_keys:
                    await db.execute(sa_text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": k})
        except Exception as lock_err:
            await db.rollback()
            await _cleanup_stored_file()
            logger.error(f"Failed to acquire advisory lock for invoice concurrency protection: {lock_err}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Database concurrency lock failure.",
            )

    # Check for semantic duplicate
    duplicate_inv = await find_duplicate_invoice_async(
        db,
        company_name=c_name,
        vat_number=v_num,
        invoice_number=i_num,
    )
    if duplicate_inv:
        logger.warning(
            f"Duplicate invoice detected for '{original_filename}' "
            f"(company='{c_name}', vat='{v_num}', inv='{i_num}') "
            f"matching existing invoice {duplicate_inv.id}."
        )
        await _cleanup_stored_file()
        return make_duplicate_response(
            duplicate_inv,
            detail=f"An invoice with identical number and supplier has already been registered (Invoice ID: {duplicate_inv.id}).",
        )

    # 10. Persist the parsed invoice into PostgreSQL
    try:
        inv_date = _parse_date_safe(parsed_dict.get("invoice_date"))
        d_date = _parse_date_safe(parsed_dict.get("due_date"))
        sub_amt = _parse_decimal_safe(parsed_dict.get("subtotal"))
        vat_amt = _parse_decimal_safe(parsed_dict.get("vat_amount"))
        tot_amt = _parse_decimal_safe(parsed_dict.get("total_amount"))

        db_invoice = Invoice(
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
            original_filename=original_filename,
            stored_filename=unique_filename,
            file_hash=file_hash,
            raw_text=text,
            normalized_company_name=norm_c,
            normalized_vat_number=norm_v,
            normalized_invoice_number=norm_i,
        )
        db.add(db_invoice)
        await db.commit()
        await db.refresh(db_invoice)
    except IntegrityError as ie:
        await db.rollback()
        await _cleanup_stored_file()
        err_msg = str(ie.orig) if hasattr(ie, "orig") else str(ie)
        is_dup_constraint = any(idx in err_msg for idx in [
            "uq_invoices_vat_invoice",
            "uq_invoices_company_invoice",
            "ix_invoices_file_hash",
        ])
        if is_dup_constraint:
            logger.warning(f"IntegrityError unique constraint race condition hit: {err_msg}")
            canonical = await find_duplicate_invoice_async(
                db,
                company_name=c_name,
                vat_number=v_num,
                invoice_number=i_num,
            )
            if not canonical and file_hash:
                res = await db.execute(select(Invoice).filter(Invoice.file_hash == file_hash))
                canonical = res.scalar_one_or_none()
            if canonical:
                return make_duplicate_response(canonical)
            else:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "status": "duplicate",
                        "message": "This invoice is already registered.",
                        "detail": "An invoice with identical attributes was registered concurrently.",
                        "existing_invoice": None,
                    }
                )
        else:
            logger.error(f"Database IntegrityError while saving invoice: {str(ie)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Database integrity error saving invoice.",
            )
    except Exception as db_err:
        await db.rollback()
        await _cleanup_stored_file()
        logger.error(f"Database error while saving invoice: {str(db_err)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to persist parsed invoice in database."
        )

    logger.info(f"Successfully uploaded, parsed, and persisted invoice {db_invoice.id} for '{unique_filename}'.")
    return UploadInvoiceResponse(
        filename=unique_filename,
        message="Invoice uploaded, parsed, and saved successfully.",
        invoice=db_invoice,
    )



@router.get(
    "/invoice/{invoice_id}",
    response_model=JobResponse,
    summary="Get Invoice Details",
    description="Retrieves the invoice details by its unique identifier (or tracking job status).",
)
async def get_invoice(
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    # 1. Look up by direct Invoice ID first
    invoice_query = select(Invoice).filter(Invoice.id == invoice_id)
    result = await db.execute(invoice_query)
    invoice = result.scalar_one_or_none()

    if invoice:
        return JobResponse(
            job_id=invoice.id,
            status=JobStatus.COMPLETED.value,
            invoice=invoice,
        )

    # 2. Check if the provided ID belongs to a tracking Job
    job_query = (
        select(Job)
        .filter(Job.id == invoice_id)
        .options(selectinload(Job.invoice))
    )
    result = await db.execute(job_query)
    job = result.scalar_one_or_none()

    if job:
        is_dup = bool(job.error_message and "DUPLICATE:" in job.error_message)
        existing_inv = InvoiceResponse.model_validate(job.invoice) if (is_dup and job.invoice) else None
        return JobResponse(
            job_id=job.id,
            status=job.status.value,
            error_message=job.error_message,
            invoice=job.invoice,
            is_duplicate=is_dup,
            existing_invoice=existing_inv,
        )

    # 3. Not found
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"No invoice or job found matching ID '{invoice_id}'.",
    )


@router.get(
    "/invoice/{invoice_id}/pdf",
    response_class=FileResponse,
    summary="Download Original Invoice PDF",
    description="Securely downloads the original PDF file of an invoice.",
)
async def download_invoice_pdf(
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    # 1. Look up invoice by direct ID first
    query = select(Invoice).filter(Invoice.id == invoice_id)
    result = await db.execute(query)
    invoice = result.scalar_one_or_none()

    # 2. Check if the provided ID belongs to a tracking Job
    if not invoice:
        job_query = (
            select(Job)
            .filter(Job.id == invoice_id)
            .options(selectinload(Job.invoice))
        )
        job_result = await db.execute(job_query)
        job = job_result.scalar_one_or_none()
        if job and job.invoice:
            invoice = job.invoice

    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No invoice found matching ID '{invoice_id}'.",
        )

    # 3. Validate stored_filename against path traversal
    if not invoice.stored_filename:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No stored PDF file associated with this invoice.",
        )

    try:
        safe_stored_name = validate_storage_filename(invoice.stored_filename)
    except InvalidStorageFilenameError:
        logger.warning(
            f"Security alert: Malicious or invalid stored_filename '{invoice.stored_filename}' for invoice {invoice.id}."
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid stored filename.",
        )

    try:
        storage = get_storage_service()
    except StorageError as storage_cfg_err:
        logger.error(f"Storage backend configuration error: {storage_cfg_err}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error configuring upload storage.",
        )

    # 4. Determine safe download filename for Content-Disposition
    download_filename = None
    if invoice.original_filename:
        cleaned_orig = sanitize_filename(invoice.original_filename)
        if cleaned_orig and cleaned_orig != "unnamed":
            if not cleaned_orig.lower().endswith(".pdf"):
                cleaned_orig = f"{cleaned_orig}.pdf"
            download_filename = cleaned_orig

    if not download_filename:
        download_filename = f"invoice_{invoice.id}.pdf"

    # 5. Serve from local filesystem or private remote storage (always via authenticated API)
    try:
        local_path = storage.get_local_path(safe_stored_name)
    except InvalidStorageFilenameError:
        logger.warning(
            f"Security alert: Path traversal resolution failure for invoice {invoice.id}."
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file path.",
        )

    if local_path is not None:
        if not os.path.isfile(local_path):
            logger.warning(
                f"File not found on disk for invoice {invoice.id} (stored filename: {safe_stored_name})."
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="The requested invoice PDF file was not found on the server.",
            )
        return FileResponse(
            path=local_path,
            media_type="application/pdf",
            filename=download_filename,
        )

    try:
        pdf_bytes = await anyio.to_thread.run_sync(storage.read, safe_stored_name)
    except StorageNotFoundError:
        logger.warning(
            f"File not found in remote storage for invoice {invoice.id} (stored filename: {safe_stored_name})."
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The requested invoice PDF file was not found on the server.",
        )
    except StorageError as st_err:
        logger.error(
            f"Remote storage error downloading invoice {invoice.id}: {st_err}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Storage service temporarily unavailable.",
        )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{download_filename}"'},
    )


@router.delete(
    "/invoice/{invoice_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete Invoice",
    description="Deletes an invoice from the database while preserving physical PDF files and job history.",
)
async def delete_invoice(
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """
    Deletes an invoice by its unique ID.
    - Validates that the invoice exists (404 if missing).
    - Checks whether an associated job is currently active or processing (409 if active).
    - Preserves physical PDF files in uploads/ (no file deletion).
    - Preserves job records: foreign key constraint ON DELETE SET NULL disassociates linked jobs.
    - Updates dashboard metrics via transactional deletion.
    """
    # 1. Fetch invoice to ensure it exists
    query = select(Invoice).filter(Invoice.id == invoice_id)
    result = await db.execute(query)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Invoice with ID '{invoice_id}' not found.",
        )

    # 2. Check for active or processing jobs associated with this invoice
    active_job_query = select(Job).filter(
        Job.invoice_id == invoice_id,
        Job.status.in_([JobStatus.PENDING, JobStatus.PROCESSING]),
    ).limit(1)
    active_job_res = await db.execute(active_job_query)
    active_job = active_job_res.scalar_one_or_none()

    if active_job:
        logger.warning(
            f"Deletion rejected for invoice {invoice_id}: active job {active_job.id} with status {active_job.status.value}"
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot delete invoice '{invoice_id}': an associated background job is currently active or processing (Job ID: {active_job.id}, Status: {active_job.status.value}).",
        )

    # 3. Perform transactional deletion
    try:
        # Note: jobs table has ForeignKey('invoices.id', ondelete='SET NULL').
        # Any completed/failed jobs referencing this invoice will have invoice_id set to NULL by PostgreSQL.
        # Physical PDF files in uploads/ are intentionally preserved.
        await db.delete(invoice)
        await db.commit()
        logger.info(f"Successfully deleted invoice record {invoice_id} from database (PDF preserved).")
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except Exception as e:
        await db.rollback()
        logger.exception(f"Unexpected database error while deleting invoice '{invoice_id}': {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected database error occurred while deleting the invoice.",
        )


@router.get(
    "/invoices",
    response_model=List[InvoiceListResponse],
    summary="List Invoices",
    description="Retrieves a paginated list of invoices with optional filters, ordered by creation date and ID descending.",
)
async def list_invoices(
    limit: int = Query(default=20, ge=1, le=100, description="Maximum number of invoices to return (1-100)"),
    offset: int = Query(default=0, ge=0, description="Number of invoices to skip"),
    company_name: Optional[str] = Query(None, description="Filter by company name (case-insensitive substring)"),
    supplier: Optional[str] = Query(None, description="Filter by supplier name (alias for company name, case-insensitive substring)"),
    invoice_number: Optional[str] = Query(None, description="Filter by invoice number (case-insensitive substring)"),
    invoice_date: Optional[date] = Query(None, description="Filter by exact invoice date (YYYY-MM-DD)"),
    start_date: Optional[date] = Query(None, description="Filter invoices on or after this date (YYYY-MM-DD)"),
    end_date: Optional[date] = Query(None, description="Filter invoices on or before this date (YYYY-MM-DD)"),
    db: AsyncSession = Depends(get_db),
):
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start_date cannot be after end_date.",
        )

    query = select(Invoice)

    safe_company = company_name.strip() if (company_name and company_name.strip()) else None
    safe_supplier = supplier.strip() if (supplier and supplier.strip()) else None

    if safe_company and safe_supplier and safe_company.lower() == safe_supplier.lower():
        escaped = safe_company.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(Invoice.company_name.ilike(f"%{escaped}%", escape="\\"))
    else:
        if safe_company:
            escaped_comp = safe_company.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            query = query.filter(Invoice.company_name.ilike(f"%{escaped_comp}%", escape="\\"))

        if safe_supplier:
            escaped_sup = safe_supplier.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            query = query.filter(Invoice.company_name.ilike(f"%{escaped_sup}%", escape="\\"))

    if invoice_number and invoice_number.strip():
        safe_inv_num = invoice_number.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(Invoice.invoice_number.ilike(f"%{safe_inv_num}%", escape="\\"))

    if invoice_date:
        query = query.filter(Invoice.invoice_date == invoice_date)

    if start_date:
        query = query.filter(Invoice.invoice_date >= start_date)

    if end_date:
        query = query.filter(Invoice.invoice_date <= end_date)

    # Stable descending ordering: newest creation first, broke by ID descending
    query = query.order_by(Invoice.created_at.desc(), Invoice.id.desc()).offset(offset).limit(limit)
    result = await db.execute(query)
    invoices = result.scalars().all()
    return invoices


@router.get(
    "/dashboard/summary",
    response_model=DashboardSummaryResponse,
    summary="Get Dashboard Summary",
    description="Returns aggregate metrics: total invoice count, EUR sum, breakdown by currency, and 5 most recent invoices.",
)
async def get_dashboard_summary(
    db: AsyncSession = Depends(get_db),
):
    # 1. Total invoices count
    count_query = select(func.count(Invoice.id))
    count_result = await db.execute(count_query)
    total_count = count_result.scalar() or 0

    # 2. Aggregations by currency
    currency_query = (
        select(
            Invoice.currency,
            func.coalesce(func.sum(Invoice.total_amount), Decimal("0.00")).label("total_amount"),
        )
        .group_by(Invoice.currency)
    )
    curr_result = await db.execute(currency_query)
    curr_rows = curr_result.all()

    totals_by_currency = {}
    total_amount_eur = Decimal("0.00")
    for row in curr_rows:
        c_name = str(row.currency) if row.currency else "UNKNOWN"
        c_sum = Decimal(str(row.total_amount))
        totals_by_currency[c_name] = c_sum
        if c_name.upper() == "EUR":
            total_amount_eur += c_sum

    # 3. 5 most recent invoices
    recent_query = (
        select(Invoice)
        .order_by(Invoice.created_at.desc(), Invoice.id.desc())
        .limit(5)
    )
    recent_result = await db.execute(recent_query)
    recent_invoices = recent_result.scalars().all()

    return DashboardSummaryResponse(
        total_invoices_count=total_count,
        total_amount_eur=total_amount_eur,
        totals_by_currency=totals_by_currency,
        recent_invoices=recent_invoices,
    )


@router.post(
    "/extract-text",
    response_model=ExtractTextResponse,
    status_code=status.HTTP_200_OK,
    summary="Extract Text from PDF",
    description="Extracts raw text from a previously uploaded PDF invoice stored in the uploads directory.",
)
async def extract_text(
    payload: ExtractTextRequest,
):
    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This legacy endpoint is disabled in production.",
        )

    # 1. Sanitize the filename to prevent security issues/path traversal
    sanitized_filename = sanitize_filename(payload.filename)

    # 2. Call the OCR service
    try:
        text, ocr_used, parsed_invoice = await OCRService.extract_invoice_text(sanitized_filename)
        return ExtractTextResponse(
            filename=sanitized_filename,
            text=text,
            ocr_used=ocr_used,
        )
    except FileNotFoundError as fnf:
        logger.warning(f"extract-text file not found '{sanitized_filename}': {str(fnf)}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested PDF file not found.",
        )
    except OCRError as oe:
        logger.error(f"OCR engine error in extract-text for '{sanitized_filename}': {str(oe)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to extract text from PDF document using OCR.",
        )
    except PDFServiceError as pe:
        logger.error(f"PDFService error in extract-text for '{sanitized_filename}': {str(pe)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process and extract text from PDF document.",
        )
    except Exception as e:
        logger.exception(f"Unexpected error in extract-text for '{sanitized_filename}': {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred during text extraction.",
        )


def _parse_date_safe(date_str: Optional[str]) -> Optional[date]:
    if not date_str:
        return None
    try:
        return date.fromisoformat(date_str)
    except ValueError:
        pass
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d-%m-%y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str, fmt).date()
        except ValueError:
            pass
    return None


def _parse_decimal_safe(amount_str: Optional[str]) -> Optional[Decimal]:
    if not amount_str:
        return None
    if isinstance(amount_str, (int, float, Decimal)):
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


@router.post(
    "/parse-invoice",
    response_model=ParseInvoiceResponse,
    status_code=status.HTTP_200_OK,
    summary="Parse Invoice Text",
    description="Parses invoice text, stores it in the database, and returns the parsed data.",
)
async def parse_invoice(
    payload: ParseInvoiceRequest,
    db: AsyncSession = Depends(get_db),
):
    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This legacy endpoint is disabled in production.",
        )

    # 1. Sanitize the filename to prevent security issues/path traversal
    sanitized_filename = sanitize_filename(payload.filename)

    # 2. Call the OCR service
    try:
        text, ocr_used, parsed_dict = await OCRService.extract_invoice_text(sanitized_filename)
    except FileNotFoundError as fnf:
        logger.warning(f"parse-invoice file not found '{sanitized_filename}': {str(fnf)}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested PDF file not found.",
        )
    except OCRError as oe:
        logger.error(f"OCR engine error in parse-invoice for '{sanitized_filename}': {str(oe)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to extract text from PDF document using OCR.",
        )
    except PDFServiceError as pe:
        logger.error(f"PDFService error in parse-invoice for '{sanitized_filename}': {str(pe)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process and extract text from PDF document.",
        )
    except Exception as e:
        logger.exception(f"Unexpected error in parse-invoice for '{sanitized_filename}': {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred during invoice parsing.",
        )

    if not parsed_dict:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to parse invoice text."
        )

    # 3. Persist the parsed invoice in the database
    try:
        inv_date = _parse_date_safe(parsed_dict.get("invoice_date"))
        d_date = _parse_date_safe(parsed_dict.get("due_date"))
        sub_amt = _parse_decimal_safe(parsed_dict.get("subtotal"))
        vat_amt = _parse_decimal_safe(parsed_dict.get("vat_amount"))
        tot_amt = _parse_decimal_safe(parsed_dict.get("total_amount"))

        db_invoice = Invoice(
            company_name=parsed_dict.get("company_name"),
            invoice_number=parsed_dict.get("invoice_number"),
            delivery_type=parsed_dict.get("delivery_type"),
            delivery_address=parsed_dict.get("delivery_address"),
            billing_address=parsed_dict.get("billing_address"),
            purchase_order=parsed_dict.get("purchase_order"),
            vat_number=parsed_dict.get("vat_number"),
            invoice_date=inv_date,
            due_date=d_date,
            subtotal=sub_amt,
            vat_amount=vat_amt,
            total_amount=tot_amt,
            currency=parsed_dict.get("currency"),
            stored_filename=sanitized_filename,
            raw_text=text,
        )
        db.add(db_invoice)
        await db.commit()
    except Exception as db_err:
        await db.rollback()
        logger.error(f"Database error while saving invoice: {str(db_err)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to persist parsed invoice in database."
        )

    parsed_invoice = ParsedInvoice(**parsed_dict)

    return ParseInvoiceResponse(
        filename=sanitized_filename,
        message="Invoice parsed and saved successfully",
        parsed_invoice=parsed_invoice
    )


def sanitize_error_message(raw_error: Optional[str]) -> Optional[str]:
    """Sanitizes internal error messages before exposing them via the public API."""
    if not raw_error:
        return None
    lower_err = raw_error.lower()
    if "duplicate" in lower_err:
        return raw_error
    if "broker temporarily unavailable" in lower_err:
        return "Failed to enqueue task: message broker temporarily unavailable."
    if "not found on disk" in lower_err or "file missing" in lower_err:
        return "Invoice PDF file not found on disk."
    if "path traversal" in lower_err or "malicious or invalid" in lower_err:
        return "Invalid or unauthorized file path."
    if "text extraction error" in lower_err or "ocr" in lower_err:
        return "Failed to extract text from PDF document."
    if "invoice parsing error" in lower_err or "parsing" in lower_err:
        return "Failed to parse structured invoice data from document."
    if "exceeded maximum automatic retry" in lower_err:
        return "Exceeded maximum automatic retry attempts (3). Manual retry required."
    if "timed out" in lower_err or "soft time limit" in lower_err:
        return "Invoice processing timed out."

    # Generic sanitization: strip filesystem paths and limit length
    clean = re.sub(r'(/[a-zA-Z0-9_\.\-]+)+', '[path]', raw_error)
    clean = clean.split("\n")[0].strip()
    if len(clean) > 200:
        clean = clean[:197] + "..."
    return clean or "An error occurred during invoice processing."


@router.get(
    "/jobs/{job_id}",
    response_model=JobDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Job Details",
    description="Retrieve the processing status, retry count, and details of an invoice processing job.",
)
async def get_job_details(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(Job)
        .options(selectinload(Job.invoice))
        .where(Job.id == job_id)
    )
    result = await db.execute(query)
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job with ID '{job_id}' not found.",
        )

    clean_error = sanitize_error_message(job.error_message)
    is_dup = bool(job.error_message and "DUPLICATE:" in job.error_message)
    existing_inv = InvoiceResponse.model_validate(job.invoice) if (is_dup and job.invoice) else None

    return JobDetailResponse(
        job_id=job.id,
        id=job.id,
        status=job.status.value if hasattr(job.status, "value") else str(job.status),
        retry_count=job.retry_count,
        error_message=clean_error,
        created_at=job.created_at,
        updated_at=job.updated_at,
        lease_expires_at=job.lease_expires_at,
        invoice_id=job.invoice_id,
        invoice=InvoiceResponse.model_validate(job.invoice) if job.invoice else None,
        is_duplicate=is_dup,
        existing_invoice=existing_inv,
    )


async def verify_admin_api_key(
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
) -> str:
    """
    Validates administrative credentials provided via X-Admin-Key header.
    Fails closed (HTTP 403) if ADMIN_API_KEY is not configured or if key is invalid.
    Does not log or expose the secret key.
    """
    expected_key = settings.ADMIN_API_KEY
    if not expected_key or not expected_key.strip():
        logger.error("Admin endpoint accessed but ADMIN_API_KEY is not configured on the server.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Admin access not configured or denied.",
        )
    if not x_admin_key:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Missing X-Admin-Key header.",
        )
    if not secrets.compare_digest(x_admin_key.strip(), expected_key.strip()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Invalid administrative credentials.",
        )
    return x_admin_key


@router.post(
    "/jobs/{job_id}/retry",
    response_model=JobDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Retry Failed Job",
    description="Manually trigger a retry for a FAILED job. Uses atomic conditional update to eliminate race conditions.",
)
async def retry_job(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(Job)
        .options(selectinload(Job.invoice))
        .where(Job.id == job_id)
    )
    result = await db.execute(query)
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job with ID '{job_id}' not found.",
        )

    # 1. Permite exclusivamente Jobs com estado FAILED (rejeita COMPLETED ou PROCESSING)
    if job.status == JobStatus.COMPLETED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot retry a job that has already completed successfully.",
        )
    if job.status != JobStatus.FAILED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot retry a job in status '{job.status.value if hasattr(job.status, 'value') else job.status}'. Only FAILED jobs can be retried.",
        )

    # 2. Verificar se a Invoice associada existe
    if not job.invoice or not job.invoice.stored_filename:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Associated invoice record or filename is missing.",
        )

    stored_filename = job.invoice.stored_filename

    # 3. Validações Anti-path traversal
    try:
        safe_stored_name = validate_storage_filename(stored_filename)
    except InvalidStorageFilenameError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid stored filename format.",
        )

    try:
        storage = get_storage_service()
        file_exists = await anyio.to_thread.run_sync(storage.exists, safe_stored_name)
    except InvalidStorageFilenameError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path traversal attempt detected.",
        )
    except StorageError as st_err:
        logger.error(f"Storage backend error checking file for retry_job {job_id}: {st_err}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Storage service temporarily unavailable.",
        )

    # 4. Validar se o ficheiro existe no storage. Se não existir, falhar Job e devolver 410 Gone.
    if not file_exists:
        job.status = JobStatus.FAILED
        job.error_message = "Invoice PDF file not found on disk."
        job.lease_expires_at = None
        job.updated_at = datetime.utcnow()
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail=f"Original PDF file '{stored_filename}' not found on server disk.",
        )

    # 5. Transição Atómica FAILED -> PENDING via UPDATE condicional (elimina race conditions)
    now = datetime.utcnow()
    atomic_update_stmt = (
        update(Job)
        .where(
            Job.id == job_id,
            Job.status == JobStatus.FAILED,  # Garantia atómica: exclusivamente FAILED
        )
        .values(
            status=JobStatus.PENDING,
            error_message=None,
            lease_expires_at=None,
            updated_at=now,
        )
    )
    update_res = await db.execute(atomic_update_stmt)
    await db.commit()

    # 6. Se rowcount != 1, outra chamada concorrente já alterou o estado ou o Job já não está FAILED
    if update_res.rowcount != 1:
        logger.warning(
            f"Atomic retry update rejected for Job {job_id}: rowcount was {update_res.rowcount}."
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conflict: Job retry already initiated or job is no longer in FAILED state.",
        )

    # 7. Apenas a chamada que obteve rowcount == 1 publica a tarefa no Celery
    try:
        process_invoice_task.delay(str(job.id))
    except Exception as celery_err:
        logger.error(f"Failed to enqueue task for retried job {job.id}: {str(celery_err)}")
        # UPDATE condicional compensatório: apenas se o Job continuar em PENDING
        # (se um worker entretanto já tiver reclamado o Job, o status é PROCESSING e não é alterado)
        await db.execute(
            update(Job)
            .where(
                Job.id == job.id,
                Job.status == JobStatus.PENDING,
            )
            .values(
                status=JobStatus.FAILED,
                error_message="Failed to enqueue task: message broker temporarily unavailable.",
                updated_at=datetime.utcnow(),
            )
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Message broker temporarily unavailable. Retry failed.",
        )

    await db.refresh(job)
    return JobDetailResponse(
        job_id=job.id,
        id=job.id,
        status=job.status.value if hasattr(job.status, "value") else str(job.status),
        retry_count=job.retry_count,
        error_message=sanitize_error_message(job.error_message),
        created_at=job.created_at,
        updated_at=job.updated_at,
        lease_expires_at=job.lease_expires_at,
        invoice_id=job.invoice_id,
        invoice=InvoiceResponse.model_validate(job.invoice) if job.invoice else None,
    )


async def verify_admin_or_session(
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> str:
    """
    Allows operational recovery via X-Admin-Key (preserving fail-closed 403 semantics)
    or via a valid authenticated administrator session cookie.
    """
    if session_cookie:
        username = await anyio.to_thread.run_sync(validate_session, session_cookie)
        if username:
            return username
    return await verify_admin_api_key(x_admin_key=x_admin_key)


@admin_router.post(
    "/jobs/recover-stale",
    response_model=RecoverStaleJobsResponse,
    status_code=status.HTTP_200_OK,
    summary="Recover Stale and Orphaned Jobs",
    description="Admin endpoint to recover PROCESSING jobs with expired leases and PENDING jobs older than timeout. Protected by X-Admin-Key or authenticated admin session.",
)
async def recover_stale_jobs_endpoint(
    max_retries: int = Query(default=3, ge=1, le=10),
    pending_timeout_minutes: int = Query(default=10, ge=1, le=1440),
    _admin: str = Depends(verify_admin_or_session),
):
    def _run_recover():
        with get_sync_db() as sync_db:
            return recover_stale_jobs(
                sync_db,
                max_retries=max_retries,
                pending_timeout_minutes=pending_timeout_minutes,
            )

    result_dict = await anyio.to_thread.run_sync(_run_recover)
    return RecoverStaleJobsResponse(**result_dict)


@admin_router.get(
    "/ops/status",
    status_code=status.HTTP_200_OK,
    summary="Operational Health & Monitoring Status",
    description="Returns sanitized DB, Redis, Celery worker, queue, job, disk, and backup telemetry. Protected by X-Admin-Key or admin session.",
)
async def get_ops_status(
    _admin: str = Depends(verify_admin_or_session),
):
    return await anyio.to_thread.run_sync(collect_operational_status)







