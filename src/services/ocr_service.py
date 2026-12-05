import logging
import os
import tempfile
from typing import Optional, Tuple

import anyio

from src.services.invoice_parser_service import InvoiceParserService
from src.services.pdf_service import OCRError, PDFService, PDFServiceError
from src.services.storage_service import (
    InvalidStorageFilenameError,
    StorageBackend,
    StorageError,
    StorageNotFoundError,
    get_storage_service,
)

logger = logging.getLogger(__name__)


class OCRService:
    @staticmethod
    async def extract_invoice_text(
        filename: str,
        storage: Optional[StorageBackend] = None,
    ) -> Tuple[str, bool, dict]:
        """
        Retrieve the PDF via StorageService (local disk or remote bucket) and
        extract text using PDFService in a worker thread.

        When backed by a remote storage provider (e.g. Supabase Storage), the PDF
        is materialized into a secure temporary file for OCR/pdfplumber and
        unconditionally deleted in a finally block.
        """
        backend = storage or get_storage_service()
        temp_file_path: Optional[str] = None

        try:
            local_path = backend.get_local_path(filename)
        except InvalidStorageFilenameError as exc:
            logger.error("Invalid filename passed to OCRService: %s", exc)
            raise FileNotFoundError(f"Invalid filename '{filename}'.") from exc

        try:
            if local_path is not None:
                if not os.path.isfile(local_path):
                    logger.error(f"File not found for OCR: {local_path}")
                    raise FileNotFoundError(
                        f"File '{filename}' does not exist in the uploads directory."
                    )
                extract_path = local_path
            else:
                try:
                    pdf_bytes = await anyio.to_thread.run_sync(backend.read, filename)
                except StorageNotFoundError as exc:
                    logger.error(f"File not found in remote storage for OCR: {filename}")
                    raise FileNotFoundError(
                        f"File '{filename}' does not exist in storage."
                    ) from exc
                except StorageError as exc:
                    logger.error(
                        f"Storage error retrieving '{filename}' for OCR: {type(exc).__name__}"
                    )
                    raise PDFServiceError("Failed to retrieve PDF from storage.") from exc

                fd, temp_file_path = tempfile.mkstemp(prefix="ocr_", suffix=".pdf")
                with os.fdopen(fd, "wb") as handle:
                    handle.write(pdf_bytes)
                extract_path = temp_file_path

            logger.info(f"Enqueuing async text extraction task for: {filename}")

            text, ocr_used = await anyio.to_thread.run_sync(
                PDFService.extract_text, extract_path
            )
            parsed_invoice = InvoiceParserService.parse_invoice_text(text)
            return text, ocr_used, parsed_invoice

        except (FileNotFoundError, PDFServiceError):
            raise
        except Exception as e:
            logger.error(f"Unexpected error during extraction of '{filename}': {str(e)}")
            raise PDFServiceError(f"Unexpected extraction error: {str(e)}")
        finally:
            if temp_file_path and os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except OSError as rm_err:
                    logger.warning(
                        "Failed to remove temporary OCR file '%s': %s",
                        temp_file_path,
                        type(rm_err).__name__,
                    )
