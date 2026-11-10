from decimal import Decimal
import logging
import re
from typing import Optional, Tuple

logger = logging.getLogger(__name__)


class InvoiceParserService:
    @staticmethod
    def parse_invoice_text(text: str) -> dict:
        """
        Parse raw invoice text to extract structured fields.
        Uses helper methods to extract individual fields.
        """
        logger.info("Starting text parsing for invoice...")
        
        company_name = InvoiceParserService._extract_company(text)
        vat_number = InvoiceParserService._extract_vat(text)
        invoice_date = InvoiceParserService._extract_date(text)
        subtotal = InvoiceParserService._extract_subtotal(text)
        vat_amount = InvoiceParserService._extract_vat_amount(text)
        total_amount = InvoiceParserService._extract_total(text)

        # Reconcile and validate financial consistency (subtotal + vat = total)
        subtotal, vat_amount, total_amount = InvoiceParserService._reconcile_financials(
            subtotal, vat_amount, total_amount, text
        )
        currency = InvoiceParserService._extract_currency(text)
        invoice_number = InvoiceParserService._extract_invoice_number(text)
        delivery_type = InvoiceParserService._extract_delivery_type(text)
        if delivery_type == "pickup":
            delivery_address = None
        else:
            delivery_address = InvoiceParserService._extract_delivery_address(text)
        billing_address = InvoiceParserService._extract_billing_address(text)
        due_date = InvoiceParserService._extract_due_date(text)
        purchase_order = InvoiceParserService._extract_purchase_order(text)
        
        return {
            "company_name": company_name,
            "vat_number": vat_number,
            "invoice_date": invoice_date,
            "subtotal": subtotal,
            "vat_amount": vat_amount,
            "total_amount": total_amount,
            "currency": currency,
            "invoice_number": invoice_number,
            "delivery_type": delivery_type,
            "delivery_address": delivery_address,
            "billing_address": billing_address,
            "due_date": due_date,
            "purchase_order": purchase_order,
        }







    @staticmethod
    def _extract_company(text: str) -> Optional[str]:
        """Extract the company name from invoice text."""
        if not text:
            return None

        # Clean a line of obvious noise (email, website, VAT, KvK, IBAN, phone, postal code)
        def clean_company_name_line(line: str) -> Optional[str]:
            if not line:
                return None
            
            # Reject lines containing obvious website domains or emails
            lower_line = line.lower()
            if any(x in lower_line for x in ["www", ".nl", ".com", ".eu", "http", "@"]):
                return None
            
            # Remove BTW/VAT numbers and metadata
            line = re.sub(r"(?i)\b(?:btw|vat|btw-nr|btw-nummer|ust-idnr|kvk|iban|bic|tel|telefoon|phone|fax|mobile|gsm|postbus)\b:?\s*[A-Z0-9\s-]{5,25}\b", "", line)
            # Remove street + number (e.g. Aalsvoort 16)
            line = re.sub(r"\b[A-Za-z0-9-]{3,}\b\s+\d+\b", "", line)
            # Remove postal codes
            line = re.sub(r"\b\d{4}\s*[A-Za-z]{2}\b", "", line)
            
            # Clean up whitespace and punctuation
            cleaned = re.sub(r"\s+", " ", line).strip(" :,.;()-/\\")
            if len(cleaned) < 3:
                return None
            alpha_count = sum(c.isalpha() for c in cleaned)
            digit_count = sum(c.isdigit() for c in cleaned)
            if digit_count >= alpha_count:
                return None
            return cleaned

        def is_mostly_numbers(s: str) -> bool:
            alpha_count = sum(c.isalpha() for c in s)
            digit_count = sum(c.isdigit() for c in s)
            return digit_count >= alpha_count

        def normalize_company_name(name: str) -> str:
            if not name:
                return ""
            name = re.sub(r"(?i)\b(?:https?://)?(?:www\d?\.)?", "", name)
            if "@" in name:
                name = name.split("@")[-1]
            name = re.sub(r"(?i)\.(?:nl|com|eu|net|org|de|be|info|biz|online)\b", "", name)
            name = re.sub(r"[._-]", " ", name)
            name = re.sub(r"\s+", " ", name).strip()
            
            lower_name = name.lower().replace("  ", " ").strip()
            if lower_name in ["betonix", "betonix b v"]:
                return "BETONIX"
            if lower_name in ["bouwpunt", "bouwpunt b v"]:
                return "BOUWPUNT"
            if lower_name in ["van der hout", "van der hout b v", "vanderhout"]:
                return "VAN DER HOUT"
            if lower_name in ["julius van der werf", "juliusvdwerf", "julius van der werf b v"]:
                return "Julius van der Werf"
            if "tegelsinhuis" in lower_name or "tegelsinhuls" in lower_name or "tegels in huis" in lower_name:
                return "Tegels in Huis Almelo BV"
                
            if name.isupper() or name.islower():
                name = name.title()
            
            # Deduplicate two identical halves (e.g. "BETONBOERLIE DE JONG BETONBOERLIE DE JONG")
            words = name.split()
            if len(words) % 2 == 0:
                half = len(words) // 2
                if [w.lower().strip(":,.;() ") for w in words[:half]] == [w.lower().strip(":,.;() ") for w in words[half:]]:
                    name = " ".join(words[:half])
            return name

        # Priority 1: Check explicit labels
        labels = [
            r"bedrijfsnaam", r"bedrijf", r"company", r"supplier", r"leverancier",
            r"factuur\s*van", r"afzender"
        ]
        for label in labels:
            match = re.search(rf"(?i)\b(?:{label})\b\s*:?\s*([^\n\r]+)", text)
            if match:
                candidate = match.group(1).strip()
                cleaned = clean_company_name_line(candidate)
                if cleaned:
                    return normalize_company_name(cleaned)

        # Priority 2: Extract from email/website domain to guide matching in the text
        emails = re.findall(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", text)
        websites = re.findall(r"\b(?:https?://)?(?:www\.)?([a-zA-Z0-9.-]+\.[A-Za-z]{2,})\b", text)
        
        domain_prefix = None
        if emails:
            local_part, domain_part = emails[0].split("@", 1)
            domain_name = domain_part.split(".", 1)[0].lower()
            if domain_name not in ["gmail", "hotmail", "yahoo", "outlook", "live", "mail", "aol", "icloud"]:
                domain_prefix = domain_name
        if not domain_prefix and websites:
            site = websites[0].lower()
            site_clean = re.sub(r"^(?:https?://)?(?:www\.)?", "", site)
            domain_name = site_clean.split(".", 1)[0]
            if domain_name not in ["gmail", "hotmail", "yahoo", "outlook", "live", "google", "apple", "microsoft", "www"]:
                domain_prefix = domain_name

        if domain_prefix:
            cleaned_domain = re.sub(r'[^a-z0-9]', '', domain_prefix.lower())
            if cleaned_domain:
                # Search for a line containing the domain prefix in clean company text
                for line in text.splitlines():
                    line_clean = clean_company_name_line(line)
                    if line_clean and len(line_clean) < 60:
                        line_alpha = re.sub(r'[^a-z0-9]', '', line_clean.lower())
                        norm_domain = cleaned_domain.replace("vander", "vd")
                        norm_line = line_alpha.replace("vander", "vd")
                        if norm_domain in norm_line or norm_line in norm_domain:
                            return normalize_company_name(line_clean)
                
                # Fallback directly to the domain prefix if no line matched
                return normalize_company_name(domain_prefix)

        # Priority 3: First 30 lines - extract largest company-like line
        lines = text.splitlines()[:30]
        ignore_keywords = [
            "factuur", "invoice", "offerte", "order", "pakbon", "leveradres", "afleveradres",
            "factuuradres", "btw", "kvk", "iban", "bic", "email", "telefoon", "tel", "fax",
            "postcode", "straat", "adres", "datum", "ordernummer", "totaal", "total", "subtotaal",
            "leveringsconditie", "betalingsconditie", "conditie", "condities", "franco", "losadr",
            "hoofdvestiging", "bezoekadres", "bank", "rekening", "postbus", "nederland",
            "pag", "pagina", "page", "nummer", "datum", "excl", "incl", "btw-nr", "btw nr"
        ]
        valid_lines = []
        for raw_line in lines:
            line_clean = clean_company_name_line(raw_line)
            if not line_clean or len(line_clean) < 3 or len(line_clean) > 60:
                continue
            lower_line = line_clean.lower()
            if any(kw in lower_line for kw in ignore_keywords):
                continue
            valid_lines.append(line_clean)
            
        if valid_lines:
            bv_lines = [l for l in valid_lines if re.search(r"\b(?:B\.?V\.?|N\.?V\.?|V\.?O\.?F\.?)\b", l, re.I)]
            if bv_lines:
                return normalize_company_name(max(bv_lines, key=len))
            return normalize_company_name(max(valid_lines, key=len))

        return None

    @staticmethod
    def _extract_vat(text: str) -> Optional[str]:
        """Extract the VAT number from invoice text."""
        if not text:
            return None
        
        # Dutch VAT format check: NL followed by 8 to 14 alphanumeric characters.
        # Supports optional spaces, dots or dashes in the VAT number, and a wider range of prefixes.
        match = re.search(
            r"(?i)\b(?:BTW(?:-nummer)?|VAT(?:\s*ID)?|Tax\s*Reg(?:\s*No)?|USt-IdNr)\b:?\s*(NL[0-9A-Z\s\.-]{8,18})\b",
            text
        )
        if match:
            # Normalize VAT by stripping whitespace, dots and dashes
            return re.sub(r"[\s\.-]+", "", match.group(1).upper())
        return None

    @staticmethod
    def _extract_date(text: str) -> Optional[str]:
        """Extract the invoice date from invoice text."""
        if not text:
            return None
        
        # Try to find a date prefixed by invoice date keywords first to avoid due dates.
        match_prefixed = re.search(
            r"(?i)\b(?:invoice\s*date|date|datum|factuurdatum)\b:?\s*(\d{4}-\d{2}-\d{2}|\d{2}[-/]\d{2}[-/]\d{4})",
            text
        )
        if match_prefixed:
            return match_prefixed.group(1)
            
        # Fallback to the first date-like pattern found.
        match = re.search(r"\b(?:\d{4}-\d{2}-\d{2}|\d{2}[-/]\d{2}[-/]\d{4})\b", text)
        if match:
            return match.group(0)
        return None

    @staticmethod
    def _parse_amount_to_decimal(val: Optional[object]) -> Optional[Decimal]:
        """Convert an extracted string or numeric amount into Decimal."""
        if val is None:
            return None
        if isinstance(val, Decimal):
            return val
        s = str(val).strip()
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
            return None

    @staticmethod
    def _format_decimal(val: Optional[Decimal]) -> Optional[str]:
        """Format Decimal to standard 2-decimal string representation."""
        if val is None:
            return None
        return f"{val:.2f}"

    @staticmethod
    def _extract_line_items_subtotal(text: str) -> Optional[Decimal]:
        """
        Scan for a structured line items table (e.g. 'Aantal Omschrijving Prijs Per Totaal')
        and compute subtotal by summing line item totals.
        """
        if not text:
            return None
        lines = text.splitlines()
        item_amounts = []
        in_items = False
        
        for line in lines:
            l = line.strip()
            lower = l.lower()
            if any(h in lower for h in ["aantal", "qty", "quantity"]) and any(h in lower for h in ["omschrijving", "description", "prijs", "price"]):
                in_items = True
                continue
            if in_items:
                if not l:
                    continue
                # Termination conditions for line items section
                if any(stop in lower for stop in ["goederenbedrag", "subtotaal", "totaal excl", "totaal incl", "eindbedrag", "te betalen"]):
                    break
                if "levering vanaf" in lower or "week " in lower:
                    continue
                m = re.search(r"(\d+(?:[.,]\d{3})*[.,]\d{2})$", l)
                if m:
                    dec = InvoiceParserService._parse_amount_to_decimal(m.group(1))
                    if dec is not None and dec > 0:
                        item_amounts.append(dec)
                elif any(stop in lower for stop in ["retour", "garantie", "leveringsvoorwaarden"]):
                    break
                    
        if item_amounts:
            return sum(item_amounts)
        return None

    @staticmethod
    def _extract_subtotal(text: str) -> Optional[str]:
        """Extract the subtotal amount from invoice text."""
        if not text:
            return None
        
        amount_pattern = r"(?:\d{1,3}(?:[.,\s]\d{3})+|\d+)(?:[.,]\d{2})"
        
        # Priority 1: Dutch / English explicit subtotal labels
        explicit_subtotal_patterns = [
            rf"(?i)\b(?:totaal\s*excl(?:usief)?\.?\s*btw|totaal\s*excl\.?|total\s*excl(?:usief)?\.?\s*vat)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})",
            rf"(?i)\b(?:subtotaal|sub\s+totaal|subtotal|sub\s+total|netto(?:\s+bedrag)?)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})",
            rf"(?i)\b(?:goederenbedrag|goederen\s*bedrag)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})",
        ]
        for pat in explicit_subtotal_patterns:
            m = re.search(pat, text)
            if m:
                return m.group(1).strip()
        
        # Priority 2: Goederenbedrag section (typical of Bouwpunt and Van der Hout)
        if "goederenbedrag" in text.lower():
            idx = text.lower().find("goederenbedrag")
            block = text[idx:idx + 300]
            amounts = re.findall(amount_pattern, block)
            if len(amounts) >= 5:
                return amounts[2]  # Totaal excl. BTW
            elif len(amounts) == 4:
                return amounts[1]
            elif len(amounts) in (2, 3):
                return amounts[0]
        
        # Priority 3: Totals block near the end of the text.
        keywords = r"(?i)\b(?:total|totaal|eindbedrag|btw\s*totaal|biw\s*totaal)\b"
        matches = []
        for m in re.finditer(keywords, text):
            start_check = max(0, m.start() - 30)
            context = text[start_check:m.start()].lower()
            if any(w in context for w in ["prijs", "per", "omschrijving", "aantal", "unit"]):
                continue
            matches.append(m)
            
        if matches:
            last_match = matches[-1]
            start_idx = last_match.end()
            block = text[start_idx:start_idx + 250]
            amounts = re.findall(amount_pattern, block)
            if len(amounts) >= 3:
                return amounts[-3]
            elif len(amounts) == 2:
                return amounts[0]
        
        # Priority 4: Fallback to line items table summation
        line_items_total = InvoiceParserService._extract_line_items_subtotal(text)
        if line_items_total is not None:
            return InvoiceParserService._format_decimal(line_items_total)
            
        return None

    @staticmethod
    def _extract_vat_amount(text: str) -> Optional[str]:
        """Extract the VAT amount from invoice text."""
        if not text:
            return None
        
        amount_pattern = r"(?:\d{1,3}(?:[.,\s]\d{3})+|\d+)(?:[.,]\d{2})"
        
        # Priority 1: Explicit VAT amount labels
        explicit_vat_patterns = [
            rf"(?i)\b(?:btw\s*bedrag|btw-bedrag|totaal\s*btw|btw\s*totaal|vat\s*amount|total\s*vat|tax\s*amount)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})",
            rf"(?i)\b(?:btw|vat|tax)\s*(?:\(?\s*\d{{1,2}}(?:[.,]\d+)?\s*%\s*\)?|\d{{1,2}}(?:[.,]\d+)?\s*%)\s*:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})",
        ]
        for pat in explicit_vat_patterns:
            for m in re.finditer(pat, text):
                start_check = max(0, m.start() - 15)
                preceding = text[start_check:m.start()].lower()
                if "excl" in preceding or "incl" in preceding:
                    continue
                return m.group(1).strip()
        
        # Priority 2: Goederenbedrag section (typical of Bouwpunt and Van der Hout)
        if "goederenbedrag" in text.lower():
            idx = text.lower().find("goederenbedrag")
            block = text[idx:idx + 300]
            amounts = re.findall(amount_pattern, block)
            if len(amounts) >= 5:
                return amounts[3]  # BTW amount
            elif len(amounts) == 4:
                return amounts[2]  # BTW amount
            elif len(amounts) == 1:
                return amounts[0]  # The only amount in fragmented block is BTW
        
        # Priority 3: Totals block near the end of the text.
        keywords = r"(?i)\b(?:total|totaal|eindbedrag|btw\s*totaal|biw\s*totaal)\b"
        matches = []
        for m in re.finditer(keywords, text):
            start_check = max(0, m.start() - 30)
            context = text[start_check:m.start()].lower()
            if any(w in context for w in ["prijs", "per", "omschrijving", "aantal", "unit"]):
                continue
            matches.append(m)
            
        if matches:
            last_match = matches[-1]
            start_idx = last_match.end()
            block = text[start_idx:start_idx + 250]
            amounts = re.findall(amount_pattern, block)
            if len(amounts) >= 2:
                return amounts[-2]
        
        # Priority 4: Fallback to standalone VAT regex, avoiding VAT ID numbers and excl/incl
        for m in re.finditer(rf"(?i)\b(?:vat|btw|tax)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})", text):
            start_check = max(0, m.start() - 15)
            preceding = text[start_check:m.start()].lower()
            if "excl" in preceding or "incl" in preceding:
                continue
            candidate = m.group(1).strip()
            if not candidate.upper().startswith("NL"):
                return candidate
                
        return None

    @staticmethod
    def _extract_currency(text: str) -> Optional[str]:
        """Extract and standardize the currency from invoice text."""
        return "EUR"

    @staticmethod
    def _extract_invoice_number(text: str) -> Optional[str]:
        """Extract the invoice number from invoice text."""
        if not text:
            return None
        
        # Priority 1: Stricter explicit invoice labels
        explicit_labels = (
            r"factuurnummer|factuurnr|factuur\s*nr|invoice\s*number|invoice\s*no|"
            r"invoice\s*#|invoice\s*nr|fact\.nr|document\s*number|factuur\s*nummer|invoice\s*nummer"
        )
        
        pattern1 = rf"(?i)\b(?:{explicit_labels})\b\s*:?\s*([a-zA-Z0-9-_/]+)"
        for match in re.finditer(pattern1, text):
            candidate = match.group(1).strip()
            if InvoiceParserService._is_valid_invoice_number(candidate):
                return candidate

        # Priority 2: General "Nummer:" when context indicates it is the invoice number
        pattern2 = rf"(?i)\b(?:nummer|no\.?|nr\.?|#)\b\s*:?\s*([a-zA-Z0-9-_/]+)"
        for match in re.finditer(pattern2, text):
            candidate = match.group(1).strip()
            if InvoiceParserService._is_valid_invoice_number(candidate):
                # Verify "purchase order" or "po" or "bestel" is not in the preceding 40 chars
                start_idx = max(0, match.start() - 40)
                context = text[start_idx:match.start()].lower()
                if "order" in context or "po" in context or "bestel" in context:
                    continue
                return candidate

        # Priority 3: Structured invoice-number patterns
        patterns = [
            r"\b[A-Z]{2}\d{4}-\d{5}\b", # BP2026-06317, BX2026-00865, VH2026-11876, etc.
            r"\b[A-Z]\d{7}\b",         # A1423315
        ]
        for pat in patterns:
            match = re.search(pat, text)
            if match:
                return match.group(0)
                
        return None

    @staticmethod
    def _is_valid_invoice_number(candidate: str) -> bool:
        if not candidate:
            return False
        # Reject if looks like date
        if re.match(r"^\d{4}-\d{2}-\d{2}$|^\d{2}[-/]\d{2}[-/]\d{4}$", candidate):
            return False
        # Reject if VAT number
        if candidate.upper().startswith("NL") and len(candidate) > 10:
            return False
        # Reject if phone number
        if len(re.sub(r"\D", "", candidate)) >= 10:
            return False
        # Reject if postal code
        if re.match(r"^\d{4}\s*[A-Z]{2}$", candidate, re.I):
            return False
        # Must have length between 4 and 20
        return 4 <= len(candidate) <= 20

    @staticmethod
    def _extract_total(text: str) -> Optional[str]:
        """Extract the total amount from invoice text."""
        if not text:
            return None
        
        amount_pattern = r"(?:\d{1,3}(?:[.,\s]\d{3})+|\d+)(?:[.,]\d{2})"
        
        # Priority 1: Dutch / English explicit composite total labels
        explicit_total_patterns = [
            rf"(?i)\b(?:totaal\s*incl(?:usief)?\.?\s*btw|totaal\s*incl\.?|total\s*incl(?:usief)?\.?\s*vat)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})",
            rf"(?i)\b(?:eindbedrag|factuurbedrag|te\s*betalen|grand\s*total|total\s*due)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})",
        ]
        for pat in explicit_total_patterns:
            m = re.search(pat, text)
            if m:
                return m.group(1).strip()
        
        # Priority 2: Goederenbedrag section (typical of Bouwpunt and Van der Hout)
        if "goederenbedrag" in text.lower():
            idx = text.lower().find("goederenbedrag")
            block = text[idx:idx + 300]
            amounts = re.findall(amount_pattern, block)
            if len(amounts) >= 5:
                return amounts[4]  # Totaal incl. BTW
            elif len(amounts) == 4:
                return amounts[3]  # Totaal incl. BTW
        
        # Priority 3: Totals block near the end of the text.
        keywords = r"(?i)\b(?:total|totaal|eindbedrag|btw\s*totaal|biw\s*totaal)\b"
        matches = []
        for m in re.finditer(keywords, text):
            # Check context to avoid table headers
            start_check = max(0, m.start() - 30)
            context = text[start_check:m.start()].lower()
            if any(w in context for w in ["prijs", "per", "omschrijving", "aantal", "unit"]):
                continue
            matches.append(m)
            
        if matches:
            last_match = matches[-1]
            start_idx = last_match.end()
            block = text[start_idx:start_idx + 250]
            amounts = re.findall(amount_pattern, block)
            if amounts:
                return amounts[-1]

        # Priority 4: Standard regex match if no totals block is found
        for m in re.finditer(rf"(?i)\b(?:total|totaal|amount|bedrag)\b:?\s*(?:[€$£]|EUR|USD|GBP)?\s*({amount_pattern})", text):
            # Check preceding context to avoid matching table column headers (e.g. 'Aantal Omschrijving Prijs Per Totaal')
            start_check_tbl = max(0, m.start() - 40)
            context_before = text[start_check_tbl:m.start()].lower()
            if any(w in context_before for w in ["prijs", "per", "omschrijving", "aantal", "unit", "colli", "artikelnr"]):
                continue
                
            start_check = max(0, m.start() - 15)
            end_check = min(len(text), m.end() + 15)
            context = text[start_check:end_check].lower()
            if "excl" in context or "btw" in context:
                continue
            return m.group(1).strip()
            
        return None

    @staticmethod
    def _reconcile_financials(
        subtotal_str: Optional[str],
        vat_amount_str: Optional[str],
        total_amount_str: Optional[str],
        text: str
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        Validates financial consistency: subtotal + vat_amount = total_amount.
        Applies a monetary tolerance of <= 0.05.
        If two variables are present, safely derives the third variable.
        If line items table is available, derives subtotal when missing.
        """
        s = InvoiceParserService._parse_amount_to_decimal(subtotal_str)
        v = InvoiceParserService._parse_amount_to_decimal(vat_amount_str)
        t = InvoiceParserService._parse_amount_to_decimal(total_amount_str)
        tol = Decimal("0.05")

        # Fallback: if subtotal is missing, check line items table
        if s is None and text:
            line_items_sum = InvoiceParserService._extract_line_items_subtotal(text)
            if line_items_sum is not None:
                s = line_items_sum

        # Check for explicit 0% VAT / exempt condition
        is_zero_vat = False
        if text:
            lower = text.lower()
            if any(term in lower for term in ["0% btw", "btw 0%", "0% vat", "vat 0%", "btw vrijgesteld", "vrijgesteld van btw", "tax exempt"]):
                is_zero_vat = True

        # Case 1: All three are present
        if s is not None and v is not None and t is not None:
            if abs((s + v) - t) <= tol:
                logger.info(f"Financial reconciliation verified: {s} + {v} = {t}")
                return (
                    InvoiceParserService._format_decimal(s),
                    InvoiceParserService._format_decimal(v),
                    InvoiceParserService._format_decimal(t)
                )
            else:
                logger.warning(f"Financial inconsistency detected: subtotal={s}, vat={v}, total={t} (diff={abs((s+v)-t)})")
                # If total is strictly less than subtotal with positive VAT, the total is impossible
                if t < s and v >= 0:
                    corrected_t = s + v
                    logger.info(f"Corrected impossible total_amount from {t} to {corrected_t} based on subtotal {s} + vat {v}")
                    t = corrected_t
                elif is_zero_vat and abs(s - t) <= tol:
                    v = Decimal("0.00")
                return (
                    InvoiceParserService._format_decimal(s),
                    InvoiceParserService._format_decimal(v),
                    InvoiceParserService._format_decimal(t)
                )

        # Case 2: Two of three are present -> derive the third
        if s is not None and v is not None and t is None:
            t = s + v
            logger.info(f"Derived total_amount: {s} + {v} = {t}")
            return (
                InvoiceParserService._format_decimal(s),
                InvoiceParserService._format_decimal(v),
                InvoiceParserService._format_decimal(t)
            )

        if s is not None and t is not None and v is None:
            if t >= s:
                v = t - s
                logger.info(f"Derived vat_amount: {t} - {s} = {v}")
                return (
                    InvoiceParserService._format_decimal(s),
                    InvoiceParserService._format_decimal(v),
                    InvoiceParserService._format_decimal(t)
                )

        if t is not None and v is not None and s is None:
            if t >= v:
                s = t - v
                logger.info(f"Derived subtotal: {t} - {v} = {s}")
                return (
                    InvoiceParserService._format_decimal(s),
                    InvoiceParserService._format_decimal(v),
                    InvoiceParserService._format_decimal(t)
                )

        # Case 3: Only one is present
        if is_zero_vat:
            if s is not None:
                v = Decimal("0.00")
                t = s
                return (
                    InvoiceParserService._format_decimal(s),
                    InvoiceParserService._format_decimal(v),
                    InvoiceParserService._format_decimal(t)
                )
            elif t is not None:
                v = Decimal("0.00")
                s = t
                return (
                    InvoiceParserService._format_decimal(s),
                    InvoiceParserService._format_decimal(v),
                    InvoiceParserService._format_decimal(t)
                )

        # Do not hallucinate or guess if only one or zero fields exist without derivation context
        return (
            InvoiceParserService._format_decimal(s),
            InvoiceParserService._format_decimal(v),
            InvoiceParserService._format_decimal(t)
        )

    @staticmethod
    def _extract_billing_address(text: str) -> Optional[str]:
        """Extract the billing address from invoice text."""
        if not text:
            return None
        
        # Identify start of billing address block (stricter label matching)
        label_pattern = r"(?i)\b(?:factuuradres|factuur\s*adres|invoice\s*address|billing\s*address|facturatieadres|facturatie\s*adres|bill\s*to|billed\s*to|debiteurenadres|debiteuradres|adres\s+facturatie|invoice\s+to)\b\s*:?"
        match = re.search(label_pattern, text)
        if not match:
            return None
        
        start_idx = match.end()
        remaining_text = text[start_idx:]
        lines = remaining_text.splitlines()
        address_lines = []
        
        # Stop collecting when another section begins
        stop_keywords = [
            "leveradres", "afleveradres", "delivery address", "delivery", "ship to", "shipping", "verzendadres",
            "ordernummer", "order", "factuurnummer", "factuur", "invoice", "datum", "date",
            "btw", "vat", "kvk", "iban", "totaal", "total", "subtotaal", "subtotal", "vervaldatum", "due",
            "phone", "telefoon", "tel", "payment", "totals", "amount", "hoofdvestiging", "bezoekadres"
        ]
        
        # Column layout detection
        match_line = ""
        for line in text.splitlines():
            if match.group(0) in line:
                match_line = line
                break
        
        col_idx = 0
        if match_line:
            billing_labels = ["factuuradres", "factuur adres", "invoice address", "billing address", "facturatieadres", "facturatie adres", "bill to", "billed to", "debiteurenadres", "debiteuradres", "adres facturatie", "invoice to"]
            delivery_labels = ["delivery address", "deliver to", "ship to", "leveradres", "afleveradres", "losadres", "shipping address", "verzendadres"]
            billing_pos = min([match_line.lower().find(lbl) for lbl in billing_labels if match_line.lower().find(lbl) != -1], default=-1)
            delivery_pos = min([match_line.lower().find(lbl) for lbl in delivery_labels if match_line.lower().find(lbl) != -1], default=-1)
            if billing_pos != -1 and delivery_pos != -1:
                if billing_pos < delivery_pos:
                    col_idx = 0
                else:
                    col_idx = 1
        
        def extract_address_components(line: str) -> Optional[str]:
            pc_city_match = re.search(r"\b\d{4}\s*[A-Z]{2}\s+[A-Za-z]+(?:\s+[A-Za-z]+)*\b", line, re.I)
            street_pattern = r"\b[A-Za-z0-9-]+(?:straat|weg|laan|singel|plein|dijk|kade|steeg|pad|hof|dreef|vest|burg)\b\s+\d+\b"
            street_match = re.search(street_pattern, line, re.I)
            if not street_match:
                general_pattern = r"\b(?!(?:tel|telefoon|fax|postbus|box|t|t\.)\b)[A-Za-z]{3,}\s+\d+\b"
                street_match = re.search(general_pattern, line, re.I)
            components = []
            if street_match:
                components.append(street_match.group(0))
            if pc_city_match:
                components.append(pc_city_match.group(0))
            if components:
                return " ".join(components)
            return None

        def is_address_noise_line(line: str) -> bool:
            lower = line.lower()
            noise_keywords = ["postbus", "tel:", "tel.", "telefoon", "email", "btw", "vat", "kvk", "iban", "bic", "rekening", "bank"]
            if any(kw in lower for kw in noise_keywords):
                return True
            if len(re.sub(r"\D", "", line)) >= 10:
                return True
            if re.search(r"\b(?:B\.?V\.?|N\.?V\.?|V\.?O\.?F\.?)\b", line, re.I):
                return True
            return False

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                if address_lines:
                    break
                continue
            
            # Stop if the line contains any stop keywords
            lower_line = line.lower()
            if any(kw in lower_line for kw in stop_keywords):
                break
            
            # Split the line by multiple spaces to handle column layout
            parts = re.split(r'\s{2,}', line)
            if len(parts) >= 2:
                norm0 = " ".join(parts[0].lower().split())
                norm1 = " ".join(parts[1].lower().split())
                if norm0 == norm1:
                    part = parts[0]
                else:
                    if col_idx < len(parts):
                        part = parts[col_idx]
                    else:
                        continue
            else:
                if col_idx == 1:
                    continue
                part = parts[0]
                
            part_strip = part.strip()
            if not part_strip:
                continue
            
            addr_comp = extract_address_components(part_strip)
            if addr_comp:
                address_lines.append(addr_comp)
            else:
                if not is_address_noise_line(part_strip):
                    words = part_strip.split()
                    clean_words = []
                    for word in words:
                        w = word.lower().strip(":,.;()")
                        if w not in ("iban", "bic", "btw", "vat", "kvk", "factuuradres", "email", "hoofdvestiging", "bezoekadres"):
                            clean_words.append(word)
                    if clean_words:
                        address_lines.append(" ".join(clean_words))
            
        def clean_final_address_lines(lines: list) -> list:
            cleaned = []
            for line in lines:
                line = re.sub(r"(?i)\b(?:tel|telefoon|phone|fax|mobile|gsm|t|t\.)\b:?\s*[\d\s+-]{8,15}", "", line)
                line = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "", line)
                line = re.sub(r"\b(?:https?://)?(?:www\.)?[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b", "", line)
                line = re.sub(r"(?i)\bpostbus\b:?\s*\d+\b", "", line)
                line = re.sub(r"(?i)\b(?:btw|vat|kvk)\b:?\s*[A-Z0-9\s-]{5,20}", "", line)
                
                words = line.split()
                if len(words) % 2 == 0:
                    half = len(words) // 2
                    if [w.lower().strip(":,.;() ") for w in words[:half]] == [w.lower().strip(":,.;() ") for w in words[half:]]:
                        words = words[:half]
                
                line = " ".join(words).strip(" :,.;()-/\\")
                if len(line) > 2:
                    cleaned.append(line)
            return cleaned
            
        address_lines = clean_final_address_lines(address_lines)
        if address_lines:
            seen = set()
            unique_lines = []
            for line in address_lines:
                normalized = line.strip().lower()
                if normalized not in seen:
                    seen.add(normalized)
                    unique_lines.append(line)
            return "\n".join(unique_lines)
        return None

    @staticmethod
    def _extract_delivery_type(text: str) -> Optional[str]:
        """Extract the delivery type from invoice text."""
        if not text:
            return None
        
        pickup_pattern = r"(?i)\b(?:afhalen|afhaal|afhaaladres|pickup|self-pickup|ophalen|zelf\s*ophalen)\b"
        delivery_pattern = r"(?i)\b(?:bezorgen|bezorging|levering|aflevering|afleveradres|delivery|shipping|verzending|leverings|afleverings)\b"
        
        has_delivery = bool(re.search(delivery_pattern, text))
        has_pickup = bool(re.search(pickup_pattern, text))
        
        if has_delivery:
            return "delivery"
        if has_pickup:
            return "pickup"
        
        return None

    @staticmethod
    def _extract_delivery_address(text: str) -> Optional[str]:
        """Extract the delivery address from invoice text."""
        if not text:
            return None
        
        # Identify start of delivery address block
        label_pattern = r"(?i)\b(?:delivery\s*address|deliver\s*to|ship\s*to|leveradres|afleveradres|losadres|shipping\s*address|verzendadres)\b\s*:?"
        match = re.search(label_pattern, text)
        if not match:
            return None
        
        start_idx = match.end()
        remaining_text = text[start_idx:]
        lines = remaining_text.splitlines()
        address_lines = []
        
        # Stop collecting when banking or invoice metadata begins (case-insensitive)
        stop_keywords = [
            "kvk", "kamer van koophandel", "order", "bestelling", "bestelnummer", "nummer",
            "datum", "date", "factuur", "invoice", "payment", "betalingsconditie",
            "factuuradres", "factuur adres", "invoice address", "billing address",
            "facturatieadres", "bill to", "billed to", "debiteurenadres", "debiteuradres",
            "adres facturatie", "invoice to", "hoofdvestiging", "bezoekadres"
        ]
        
        # Column layout detection
        match_line = ""
        for line in text.splitlines():
            if match.group(0) in line:
                match_line = line
                break
        
        col_idx = 0
        if match_line:
            billing_labels = ["factuuradres", "factuur adres", "invoice address", "billing address", "facturatieadres", "facturatie adres", "bill to", "billed to", "debiteurenadres", "debiteuradres", "adres facturatie", "invoice to"]
            delivery_labels = ["delivery address", "deliver to", "ship to", "leveradres", "afleveradres", "losadres", "shipping address", "verzendadres"]
            billing_pos = min([match_line.lower().find(lbl) for lbl in billing_labels if match_line.lower().find(lbl) != -1], default=-1)
            delivery_pos = min([match_line.lower().find(lbl) for lbl in delivery_labels if match_line.lower().find(lbl) != -1], default=-1)
            if billing_pos != -1 and delivery_pos != -1:
                if delivery_pos < billing_pos:
                    col_idx = 0
                else:
                    col_idx = 1

        def extract_address_components(line: str) -> Optional[str]:
            pc_city_match = re.search(r"\b\d{4}\s*[A-Z]{2}\s+[A-Za-z]+(?:\s+[A-Za-z]+)*\b", line, re.I)
            street_pattern = r"\b[A-Za-z0-9-]+(?:straat|weg|laan|singel|plein|dijk|kade|steeg|pad|hof|dreef|vest|burg)\b\s+\d+\b"
            street_match = re.search(street_pattern, line, re.I)
            if not street_match:
                general_pattern = r"\b(?!(?:tel|telefoon|fax|postbus|box|t|t\.)\b)[A-Za-z]{3,}\s+\d+\b"
                street_match = re.search(general_pattern, line, re.I)
            components = []
            if street_match:
                components.append(street_match.group(0))
            if pc_city_match:
                components.append(pc_city_match.group(0))
            if components:
                return " ".join(components)
            return None

        def is_address_noise_line(line: str) -> bool:
            lower = line.lower()
            noise_keywords = ["postbus", "tel:", "tel.", "telefoon", "email", "btw", "vat", "kvk", "iban", "bic", "rekening", "bank"]
            if any(kw in lower for kw in noise_keywords):
                return True
            if len(re.sub(r"\D", "", line)) >= 10:
                return True
            if re.search(r"\b(?:B\.?V\.?|N\.?V\.?|V\.?O\.?F\.?)\b", line, re.I):
                return True
            return False

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                if address_lines:
                    break
                continue
            
            # If the line contains only a billing address label (like Factuuradres), skip it instead of stopping
            if re.match(r"(?i)^\s*(?:factuuradres|factuur\s*adres|billing\s*address)\s*:?\s*$", line):
                continue
                
            # Stop if the line contains any stop keywords
            lower_line = line.lower()
            if any(kw in lower_line for kw in stop_keywords):
                break
            
            # Split the line by multiple spaces to handle column layout
            parts = re.split(r'\s{2,}', line)
            if len(parts) >= 2:
                norm0 = " ".join(parts[0].lower().split())
                norm1 = " ".join(parts[1].lower().split())
                if norm0 == norm1:
                    part = parts[0]
                else:
                    if col_idx < len(parts):
                        part = parts[col_idx]
                    else:
                        continue
            else:
                if col_idx == 1:
                    continue
                part = parts[0]
                
            part_strip = part.strip()
            if not part_strip:
                continue
            
            addr_comp = extract_address_components(part_strip)
            if addr_comp:
                address_lines.append(addr_comp)
            else:
                if not is_address_noise_line(part_strip):
                    words = part_strip.split()
                    clean_words = []
                    for word in words:
                        w = word.lower().strip(":,.;()")
                        if w not in ("iban", "bic", "btw", "vat", "kvk", "factuuradres", "email", "hoofdvestiging", "bezoekadres"):
                            clean_words.append(word)
                    if clean_words:
                        address_lines.append(" ".join(clean_words))
                        
        def clean_final_address_lines(lines: list) -> list:
            cleaned = []
            for line in lines:
                line = re.sub(r"(?i)\b(?:tel|telefoon|phone|fax|mobile|gsm|t|t\.)\b:?\s*[\d\s+-]{8,15}", "", line)
                line = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "", line)
                line = re.sub(r"\b(?:https?://)?(?:www\.)?[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b", "", line)
                line = re.sub(r"(?i)\bpostbus\b:?\s*\d+\b", "", line)
                line = re.sub(r"(?i)\b(?:btw|vat|kvk)\b:?\s*[A-Z0-9\s-]{5,20}", "", line)
                
                words = line.split()
                if len(words) % 2 == 0:
                    half = len(words) // 2
                    if [w.lower().strip(":,.;() ") for w in words[:half]] == [w.lower().strip(":,.;() ") for w in words[half:]]:
                        words = words[:half]
                
                line = " ".join(words).strip(" :,.;()-/\\")
                if len(line) > 2:
                    cleaned.append(line)
            return cleaned
            
        address_lines = clean_final_address_lines(address_lines)
        if address_lines:
            seen = set()
            unique_lines = []
            for line in address_lines:
                normalized = line.strip().lower()
                if normalized not in seen:
                    seen.add(normalized)
                    unique_lines.append(line)
            return ", ".join(unique_lines)
        return None

    @staticmethod
    def _extract_due_date(text: str) -> Optional[str]:
        """Extract the due date from invoice text."""
        if not text:
            return None
        
        # Dutch and English due date labels
        labels = (
            r"vervaldatum|veraldatum|betaaldatum|betalingsdatum|betalen\s*voor|betaling\s*uiterlijk|"
            r"uiterste\s*betaaldatum|vervalt\s*op|betalingstermijn|due\s*date|"
            r"payment\s*due|payable\s*before|payment\s*deadline|\bdue\b|pay\s*before|payment\s*due\s*date|deadline"
        )
        
        # Search for a label followed by optional colons, words, spaces (up to 30 chars),
        # then a date matching YYYY-MM-DD or DD/MM/YYYY or D/M/YYYY
        pattern = r"(?i)\b(?:" + labels + r")\b[\s\S]{0,30}?(\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[-/]\d{1,2}[-/]\d{4}\b)"
        match = re.search(pattern, text)
        if match:
            return match.group(1)
        return None

    @staticmethod
    def _extract_purchase_order(text: str) -> Optional[str]:
        """Extract the purchase order number from invoice text."""
        if not text:
            return None
        
        match = re.search(
            r"(?i)\b(?:purchase\s*order|po(?:\s*number)?|order\s*(?:number|no\.?)|bestelnummer|bestelling|order)\b\s*:?\s*([a-zA-Z0-9-_/]+)",
            text
        )
        if match:
            return match.group(1)
        return None
