import logging
import os
from typing import Tuple

import pdfplumber
from pdf2image import convert_from_path
import pytesseract

from src.config import settings

logger = logging.getLogger(__name__)


class PDFServiceError(Exception):
    pass


class OCRError(PDFServiceError):
    pass


class PDFService:
    @staticmethod
    def extract_text(file_path: str) -> Tuple[str, bool]:
        """
        Extract text from a PDF file.
        First tries digital extraction. If the resulting text is empty or very short,
        falls back to OCR.
        
        Returns:
            Tuple[str, bool]: The extracted text and a boolean flag indicating if OCR was used.
        """
        if not os.path.exists(file_path):
            raise PDFServiceError(f"PDF file not found at path: {file_path}")

        # 1. Attempt digital text extraction
        logger.info(f"Attempting digital text extraction for: {file_path}")
        digital_text = ""
        try:
            with pdfplumber.open(file_path) as pdf:
                pages_text = []
                for i, page in enumerate(pdf.pages):
                    text = page.extract_text()
                    if text:
                        pages_text.append(text)
                digital_text = "\n".join(pages_text).strip()
        except Exception as e:
            logger.warning(f"Digital text extraction failed or encountered error: {str(e)}")

        # If we successfully extracted a reasonable amount of text, return it
        if len(digital_text) > 50:
            logger.info(f"Successfully extracted text digitally ({len(digital_text)} chars)")
            return digital_text, False

        # 2. Fall back to OCR if digital text is empty/insufficient
        logger.info("Digital text was empty or too short. Falling back to OCR...")
        ocr_text = ""
        try:
            # Check if tesseract binary is available by calling a simple pytesseract cmd
            try:
                pytesseract.get_tesseract_version()
            except pytesseract.TesseractNotFoundError:
                raise OCRError(
                    "Tesseract OCR binary is not installed or not in PATH. "
                    "On macOS, run 'brew install tesseract' to enable scanned PDF processing."
                )

            # Convert PDF pages to PIL images (bounded by OCR_MAX_PAGES and OCR_DPI to prevent OOM)
            max_pages = max(1, int(settings.OCR_MAX_PAGES))
            ocr_dpi = max(72, min(400, int(settings.OCR_DPI)))
            try:
                images = convert_from_path(
                    file_path,
                    dpi=ocr_dpi,
                    first_page=1,
                    last_page=max_pages,
                )
            except Exception as e:
                logger.error(f"Failed to convert PDF pages to images: {str(e)}")
                raise OCRError(
                    f"Failed to convert PDF to images for OCR. "
                    f"Ensure 'poppler' is installed ('brew install poppler' on macOS). Details: {str(e)}"
                )

            # Run OCR on each page image
            pages_ocr = []
            for i, image in enumerate(images):
                logger.info(f"Performing OCR on page {i + 1}/{len(images)}")
                text = pytesseract.image_to_string(image)
                if text:
                    # If tabular invoice summary structures are detected that often suffer from
                    # PSM 3 layout column fragmentation (e.g. Dutch summary tables with 'goederenbedrag'
                    # or 'totaal excl'), run a secondary uniform block OCR pass (PSM 6) to recover
                    # horizontal tabular numbers.
                    lower_text = text.lower()
                    if "goederenbedrag" in lower_text or "totaal excl" in lower_text:
                        try:
                            text_psm6 = pytesseract.image_to_string(image, config="--psm 6")
                            if text_psm6:
                                text = text + "\n\n" + text_psm6
                        except Exception as psm_err:
                            logger.warning(f"Secondary PSM 6 OCR pass failed: {str(psm_err)}")
                    pages_ocr.append(text)
            
            ocr_text = "\n".join(pages_ocr).strip()

        except OCRError as oe:
            logger.error(f"OCR Configuration Error: {str(oe)}")
            # If we had some digital text, return it even if short, otherwise raise the config error
            if digital_text:
                logger.warning("OCR configuration failed; returning short digital text as best effort.")
                return digital_text, False
            raise oe
        except Exception as e:
            logger.error(f"Unexpected error during OCR processing: {str(e)}")
            if digital_text:
                return digital_text, False
            raise OCRError(f"Unexpected error during OCR: {str(e)}")

        if not ocr_text:
            raise PDFServiceError("Unable to extract any text from the PDF (both digital and OCR returned no results).")

        logger.info(f"Successfully extracted text via OCR ({len(ocr_text)} chars)")
        return ocr_text, True
