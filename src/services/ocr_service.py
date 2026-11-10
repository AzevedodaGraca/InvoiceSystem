import logging
import os
from typing import Tuple
import anyio

from src.config import settings
from src.services.pdf_service import PDFService, PDFServiceError, OCRError
from src.services.invoice_parser_service import InvoiceParserService

logger = logging.getLogger(__name__)


class OCRService:
    @staticmethod
    async def extract_invoice_text(filename: str) -> Tuple[str, bool, dict]:
        """
        Locate the file in the upload directory and extract text using PDFService.
        Runs the extraction in a worker thread to keep the endpoint non-blocking.
        """
        # 1. Resolve path and verify it exists
        file_path = os.path.join(settings.UPLOAD_DIR, filename)
        if not os.path.exists(file_path):
            logger.error(f"File not found for OCR: {file_path}")
            raise FileNotFoundError(f"File '{filename}' does not exist in the uploads directory.")
 
        logger.info(f"Enqueuing async text extraction task for: {filename}")
 
        # 2. Execute PDFService.extract_text asynchronously in a separate thread
        try:
            text, ocr_used = await anyio.to_thread.run_sync(
                PDFService.extract_text, file_path
            )
            parsed_invoice = InvoiceParserService.parse_invoice_text(text)
            return text, ocr_used, parsed_invoice
        except PDFServiceError as pe:
            logger.error(f"PDFService error during extraction of '{filename}': {str(pe)}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error during extraction of '{filename}': {str(e)}")
            raise PDFServiceError(f"Unexpected extraction error: {str(e)}")
