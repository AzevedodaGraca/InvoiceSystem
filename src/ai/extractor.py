import json
import logging
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field
import google.generativeai as genai

from src.config import settings

logger = logging.getLogger(__name__)


class ExtractedInvoiceSchema(BaseModel):
    company_name: Optional[str] = Field(
        default=None, 
        description="Name of the vendor/company issuing the invoice. If not found, use null."
    )
    invoice_date: Optional[str] = Field(
        default=None, 
        description="Date the invoice was issued in ISO format (YYYY-MM-DD). If not found or cannot be parsed, use null."
    )
    total_amount: Optional[float] = Field(
        default=None, 
        description="Total monetary amount of the invoice, as a floating point number. If not found or cannot be parsed, use null."
    )


class ExtractionError(Exception):
    pass


class InvoiceExtractor:
    def __init__(self):
        # Configure the Google Gemini SDK using the API key from settings
        if not settings.GEMINI_API_KEY or settings.GEMINI_API_KEY == "PLACEHOLDER_REQUIRED":
            logger.warning("GEMINI_API_KEY is not set or has placeholder value. API calls will fail.")
        genai.configure(api_key=settings.GEMINI_API_KEY)
        # Use gemini-1.5-flash as the standard, fast model for structured extraction
        self.model_name = "gemini-1.5-flash"

    def extract(self, raw_text: str) -> ExtractedInvoiceSchema:
        """
        Send raw invoice text to Gemini API and extract structured fields.
        If the API key is not set, or if the API call fails, falls back to a regex-based extractor.
        """
        if not settings.GEMINI_API_KEY or settings.GEMINI_API_KEY == "PLACEHOLDER_REQUIRED":
            logger.warning("GEMINI_API_KEY is not set or has placeholder value. Using regex-based fallback parser.")
            return self._fallback_extract(raw_text)

        logger.info(f"Initiating Gemini structured extraction using model {self.model_name}")

        prompt = (
            "You are an expert AI financial analyst. Analyze the following invoice text "
            "and extract: the company (vendor) name, the invoice date, and the total invoice amount.\n\n"
            "Here is the raw text extracted from the invoice:\n"
            f"--- START INVOICE TEXT ---\n{raw_text}\n--- END INVOICE TEXT ---"
        )

        try:
            model = genai.GenerativeModel(self.model_name)
            
            # Configure generative model with structured JSON response mapping to Pydantic schema
            response = model.generate_content(
                prompt,
                generation_config=genai.types.GenerationConfig(
                    response_mime_type="application/json",
                    response_schema=ExtractedInvoiceSchema,
                    temperature=0.1,  # Low temperature for highly deterministic output
                )
            )

            response_text = response.text
            logger.debug(f"Gemini raw response: {response_text}")

            if not response_text:
                raise ExtractionError("Gemini returned an empty response.")

            # Validate the JSON output matches the expected Pydantic model
            extracted_data = ExtractedInvoiceSchema.model_validate_json(response_text)
            logger.info("Successfully parsed and validated Gemini response.")
            return extracted_data

        except Exception as e:
            logger.error(f"Failed to extract structured invoice data via Gemini API: {str(e)}")
            logger.warning("Falling back to regex-based parser due to API error.")
            return self._fallback_extract(raw_text)

    def _fallback_extract(self, raw_text: str) -> ExtractedInvoiceSchema:
        """
        Regex-based fallback extraction when Gemini API is not available/configured or fails.
        """
        import re
        company_name = None
        invoice_date = None
        total_amount = None

        # Regex search for company name
        company_match = re.search(r"Company\s+Name:\s*([^\n]+)", raw_text, re.IGNORECASE)
        if company_match:
            company_name = company_match.group(1).strip()
        else:
            company_match = re.search(r"Vendor(?:\s+Details)?:\s*([^\n]+)", raw_text, re.IGNORECASE)
            if company_match:
                company_name = company_match.group(1).strip()

        # Regex search for invoice date
        date_match = re.search(r"Invoice\s+Date:\s*(\d{4}-\d{2}-\d{2})", raw_text, re.IGNORECASE)
        if date_match:
            invoice_date = date_match.group(1).strip()
        else:
            date_match = re.search(r"(\d{4}-\d{2}-\d{2})", raw_text)
            if date_match:
                invoice_date = date_match.group(1)

        # Regex search for total amount
        amount_match = re.search(r"Total\s+Amount(?:\s+Due)?:\s*\$?([\d\.,]+)", raw_text, re.IGNORECASE)
        if amount_match:
            try:
                total_amount = float(amount_match.group(1).replace(",", ""))
            except ValueError:
                pass
        else:
            # Fallback search for any decimal number preceded by a dollar sign
            amount_match = re.search(r"\$?(\d+\.\d{2})", raw_text)
            if amount_match:
                try:
                    total_amount = float(amount_match.group(1))
                except ValueError:
                    pass

        return ExtractedInvoiceSchema(
            company_name=company_name,
            invoice_date=invoice_date,
            total_amount=total_amount,
        )

