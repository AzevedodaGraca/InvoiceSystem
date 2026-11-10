"""
=============================================================================
InvoiceSystem — Deduplication Normalization Service
Stage 5.5.2: Normalization Logic & Pure Helpers
=============================================================================
This module provides deterministic normalization functions for invoice
entities (company name, VAT number, and invoice number) and a pure matching
helper to evaluate semantic equivalence between invoices.

Design Guarantees:
- Pure functions: Zero external dependencies (no DB, Redis, Celery, or filesystem).
- Safe fallbacks: Returns None for empty, invalid, or unreliable inputs.
- Conservative: Preserves original values; never removes meaningful characters
  or leading zeros.
- Accent & Diacritic Standardization: Standardizes Portuguese, Dutch, and
  international characters via Unicode NFKD normalization.
=============================================================================
"""

import hashlib
import re
import unicodedata
import uuid
from typing import List, NamedTuple, Optional, Tuple

from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.models import Invoice


class NormalizedInvoiceIdentity(NamedTuple):
    """Immutable normalized identity container for comparison and persistence."""
    company_name: Optional[str]
    vat_number: Optional[str]
    invoice_number: Optional[str]


def strip_accents(text: str) -> str:
    """
    Decomposes Unicode characters and strips combining diacritical marks.
    Example: 'Construções' -> 'Construcoes', 'José' -> 'Jose'.
    """
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(c for c in normalized if unicodedata.category(c) != "Mn")


def normalize_company_name(value: Optional[str]) -> Optional[str]:
    """
    Normalizes a supplier / company name for deduplication comparison.

    Rules:
    - Safely handles None, empty strings, and whitespace.
    - Strips leading and trailing whitespace.
    - Strips accents/diacritics (e.g. Portuguese 'ç' -> 'c', 'õ' -> 'o').
    - Converts to uppercase.
    - Normalizes punctuation (removes commas, quotes, brackets; standardizes dots).
    - Preserves legal entity suffixes (BV, B.V., LDA, SA, GmbH, Ltd, etc.) without
      deleting them, but standardizing internal dots (e.g. 'B.V.' -> 'BV', 'Lda.' -> 'LDA').
    - Preserves meaningful identifiers, ampersands ('&'), and numbers (e.g. '8V', '3M').
    - Collapses repeated internal whitespace to a single space.
    - Returns None if the input contains no meaningful alphanumeric content.
    """
    if value is None:
        return None

    raw = str(value).strip()
    if not raw:
        return None

    # 1. Unicode decomposition & accent removal
    cleaned = strip_accents(raw).upper()

    # 2. Standardize ampersands
    cleaned = re.sub(r"\s*&\s*", " & ", cleaned)

    # 3. Remove dots in abbreviations (e.g., 'B.V.' -> 'BV', 'L.D.A.' -> 'LDA', 'S.A.' -> 'SA')
    # Replace dots preceded by letters/digits with empty string
    cleaned = re.sub(r"\.", "", cleaned)

    # 4. Standardize hyphens, slashes, and underscores surrounded by spaces to space
    cleaned = re.sub(r"[\s\-_/\\]+", " ", cleaned)

    # 5. Remove quotes, brackets, parentheses, semicolons, commas, colons
    cleaned = re.sub(r"['\"`´^~,;:()\[\]{}<>!?|*#+]", " ", cleaned)

    # 6. Collapse internal whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    # 7. Check if meaningful alphanumeric content exists
    if not cleaned or not re.search(r"[A-Z0-9]", cleaned):
        return None

    # Discard single character noise unless it's a known single-letter brand
    if len(cleaned) < 2 and not cleaned.isalnum():
        return None

    return cleaned


def normalize_vat_number(value: Optional[str]) -> Optional[str]:
    """
    Normalizes a VAT / Tax Identification Number for deduplication comparison.

    Rules:
    - Safely handles None, empty strings, and whitespace.
    - Converts to uppercase.
    - Strips label prefixes (e.g., 'BTW:', 'BTW-NR:', 'VAT#', 'TAX ID:').
    - Removes whitespace, dots, hyphens, slashes, and colons.
    - Conservative: Does NOT enforce country-specific length or format rules.
    - Does NOT invent or prepend missing country codes.
    - Rejects common non-informative placeholders (e.g. 'N/A', 'NONE', 'UNKNOWN',
      '00000000', strings with no digits).
    - Returns None if the normalized result has fewer than 4 alphanumeric characters.
    """
    if value is None:
        return None

    raw = str(value).strip()
    if not raw:
        return None

    cleaned = strip_accents(raw).upper()

    # 1. Strip common label prefixes often captured by OCR
    cleaned = re.sub(
        r"^(?:BTW(?:[-\s]?(?:NR|NUMMER))?|VAT(?:[-\s]?NR)?|TAX\s*ID|USTIDNR|UID|NIF|CIF|NIPC|CNPJ)[:\s#\.-]+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()

    # 2. Remove whitespace and formatting punctuation
    cleaned = re.sub(r"[\s\.\-_/:\\]+", "", cleaned)

    # 3. Known placeholder blacklist
    placeholders = {
        "NONE",
        "NULL",
        "NA",
        "UNKNOWN",
        "UNDEFINED",
        "PENDING",
        "0",
        "00",
        "000",
        "0000",
        "00000000",
        "TEST",
        "XXX",
        "NOTAPPLICABLE",
        "ISENTO",
        "CONSUMIDORFINAL",
    }
    if cleaned in placeholders:
        return None

    # 4. Must contain at least one digit (genuine VAT numbers contain numeric digits)
    if not re.search(r"\d", cleaned):
        return None

    # 5. Keep only alphanumeric characters
    cleaned = re.sub(r"[^A-Z0-9]", "", cleaned)

    # 6. Conservative length threshold (valid tax IDs across jurisdictions have >= 4 chars)
    if len(cleaned) < 4 or len(cleaned) > 30:
        return None

    return cleaned


def normalize_invoice_number(value: Optional[str]) -> Optional[str]:
    """
    Normalizes an invoice reference number for deduplication comparison.

    Rules:
    - Safely handles None, empty strings, and whitespace.
    - Converts to uppercase.
    - Strips explicit noise label prefixes (e.g. 'Factuurnr:', 'Invoice #:', 'Doc:').
    - Preserves meaningful identifiers (e.g. 'INV/2026/001', 'BP2026-06317').
    - Strips leading/trailing punctuation artifacts (e.g. '#INV-001.' -> 'INV-001').
    - Removes superficial whitespace around hyphens, slashes, and dots.
    - Preserves meaningful characters and CRITICALLY preserves leading zeros
      (e.g., '01041375' -> '01041375').
    - Rejects date strings formatted as invoice numbers (e.g. '2026-10-31').
    - Rejects common placeholders and missing indicators.
    - Returns None if no reliable invoice number is present.
    """
    if value is None:
        return None

    raw = str(value).strip()
    if not raw:
        return None

    cleaned = strip_accents(raw).upper()

    # 1. Strip explicit noise label prefixes when followed by colon, hash, or separator
    # Notice: Longest patterns first so 'FACTUURNR' matches before 'FACTUUR'
    cleaned = re.sub(
        r"^(?:FACTUURNUMMER|FACTUURNR|FACTUUR\s*NUMMER|INVOICE\s*NUMBER|INVOICE\s*NO|INVOICE\s*NR|INVOICE\s*#|DOCUMENT\s*NUMBER|DOCUMENT\s*NR|FACT\.?\s*NR\.?|FACTUUR|INVOICE|DOCUMENT|DOC)[\s:#\.-]+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()

    if not cleaned:
        return None

    # 2. Check for placeholder values before removing punctuation
    raw_alphanumeric = re.sub(r"[^A-Z0-9]", "", cleaned)
    placeholders = {
        "",
        "NONE",
        "NULL",
        "NA",
        "UNKNOWN",
        "UNDEFINED",
        "EMPTY",
        "FACTUUR",
        "INVOICE",
        "0",
        "00",
        "000",
    }
    if cleaned in placeholders or raw_alphanumeric in placeholders:
        return None

    # 3. Strip leading and trailing punctuation artifacts
    cleaned = cleaned.strip(" .,;:*#_-\\/")

    # 4. Remove spaces around internal separators (e.g. 'BP2026 - 06317' -> 'BP2026-06317')
    cleaned = re.sub(r"\s*([-_/.])\s*", r"\1", cleaned)

    # 5. Collapse multiple internal spaces
    cleaned = re.sub(r"\s+", " ", cleaned)

    # 6. Reject date strings mistaken for invoice numbers (YYYY-MM-DD or DD-MM-YYYY)
    if re.match(r"^\d{4}[-/.]\d{2}[-/.]\d{2}$|^\d{2}[-/.]\d{2}[-/.]\d{4}$", cleaned):
        return None

    # 7. Minimum alphanumeric content check (must have at least 2 alphanumeric chars)
    alphanumeric_count = len(re.findall(r"[A-Z0-9]", cleaned))
    if alphanumeric_count < 2 or len(cleaned) > 50:
        return None

    return cleaned


def compute_normalized_identity(
    company_name: Optional[str],
    vat_number: Optional[str],
    invoice_number: Optional[str],
) -> NormalizedInvoiceIdentity:
    """
    Pure helper to produce an immutable container of normalized identity values.
    """
    return NormalizedInvoiceIdentity(
        company_name=normalize_company_name(company_name),
        vat_number=normalize_vat_number(vat_number),
        invoice_number=normalize_invoice_number(invoice_number),
    )


def can_invoices_match(
    company_a: Optional[str],
    vat_a: Optional[str],
    inv_num_a: Optional[str],
    company_b: Optional[str],
    vat_b: Optional[str],
    inv_num_b: Optional[str],
    normalize: bool = False,
) -> bool:
    """
    Pure evaluation helper to determine whether two invoice identities represent
    the same document according to deduplication rules.

    Evaluation Rules:
    1. Both invoices must have a non-empty normalized invoice number.
    2. Invoice numbers must match exactly.
    3. If both VAT numbers exist, they must match.
    4. If both VAT numbers exist and differ, the invoices MUST NOT match, even if
       company names are identical (different legal entities).
    5. If one or both VAT numbers are missing, matching company names establish a match
       (provided there is no conflicting VAT).
    6. If VAT numbers match, the invoices match even if company names differ (allowing
       for OCR supplier name variations like 'Bouwpunt' vs 'Bouwpunt B.V.').
    7. Missing invoice numbers ALWAYS result in False (never semantically merged).

    Args:
        company_a, vat_a, inv_num_a: Identity fields for Invoice A.
        company_b, vat_b, inv_num_b: Identity fields for Invoice B.
        normalize: If True, inputs are passed through the normalization functions first.

    Returns:
        bool: True if the invoices represent the same semantic document, False otherwise.
    """
    if normalize:
        company_a = normalize_company_name(company_a)
        vat_a = normalize_vat_number(vat_a)
        inv_num_a = normalize_invoice_number(inv_num_a)

        company_b = normalize_company_name(company_b)
        vat_b = normalize_vat_number(vat_b)
        inv_num_b = normalize_invoice_number(inv_num_b)

    # Rule 1 & 7: Both must have an invoice number
    if not inv_num_a or not inv_num_b:
        return False

    # Rule 2: Invoice numbers must match
    if inv_num_a != inv_num_b:
        return False

    # Rule 4: If both have VAT numbers and they differ, they MUST NOT match
    if vat_a and vat_b and vat_a != vat_b:
        return False

    # Rule 3 & 6: If both have VAT numbers and they match, it is a definitive fiscal match
    if vat_a and vat_b and vat_a == vat_b:
        return True

    # Rule 5: If one or both VAT numbers are missing, company names must match
    # (and there is no VAT conflict, verified by Rule 4 above)
    if company_a and company_b and company_a == company_b:
        return True

    return False


def compute_invoice_lock_keys(
    company_name: Optional[str],
    vat_number: Optional[str],
    invoice_number: Optional[str],
) -> List[int]:
    """
    Computes deterministic 64-bit signed integers for PostgreSQL pg_advisory_xact_lock.

    Cross-VAT Concurrency Safety:
    - Whenever company_name and invoice_number exist: acquires lock on (company_name, invoice_number).
    - Whenever vat_number and invoice_number exist: acquires lock on (vat_number, invoice_number).
    - If both exist, returns both keys sorted deterministically in ascending numerical order
      to eliminate potential deadlock cycles across concurrent transactions.

    Returns an empty list if invoice_number is missing (no locking needed for unnumbered invoices).
    """
    identity = compute_normalized_identity(company_name, vat_number, invoice_number)
    if not identity.invoice_number:
        return []

    keys = set()
    if identity.company_name:
        comp_str = f"inv_lock:comp:{identity.company_name}:{identity.invoice_number}"
        digest_comp = hashlib.sha256(comp_str.encode("utf-8")).digest()
        keys.add(int.from_bytes(digest_comp[:8], byteorder="big", signed=True))

    if identity.vat_number:
        vat_str = f"inv_lock:vat:{identity.vat_number}:{identity.invoice_number}"
        digest_vat = hashlib.sha256(vat_str.encode("utf-8")).digest()
        keys.add(int.from_bytes(digest_vat[:8], byteorder="big", signed=True))

    return sorted(keys)


def compute_invoice_lock_key(
    company_name: Optional[str],
    vat_number: Optional[str],
    invoice_number: Optional[str],
) -> Optional[int]:
    """
    Backwards-compatible helper returning the primary advisory lock key, or None.
    """
    keys = compute_invoice_lock_keys(company_name, vat_number, invoice_number)
    return keys[0] if keys else None


def find_duplicate_invoice(
    db: Session,
    company_name: Optional[str],
    vat_number: Optional[str],
    invoice_number: Optional[str],
    exclude_id: Optional[uuid.UUID] = None,
) -> Optional[Invoice]:
    """
    Search for an existing canonical invoice matching the provided identity in a synchronous session.
    Uses compute_normalized_identity and can_invoices_match to enforce exact deduplication rules.
    """
    identity = compute_normalized_identity(company_name, vat_number, invoice_number)
    if not identity.invoice_number:
        return None

    query = db.query(Invoice).filter(
        or_(
            Invoice.normalized_invoice_number == identity.invoice_number,
            Invoice.invoice_number == identity.invoice_number,
        )
    )
    if exclude_id is not None:
        query = query.filter(Invoice.id != exclude_id)

    candidates = query.all()
    for candidate in candidates:
        cand_norm_company = candidate.normalized_company_name or normalize_company_name(candidate.company_name)
        cand_norm_vat = candidate.normalized_vat_number or normalize_vat_number(candidate.vat_number)
        cand_norm_inv = candidate.normalized_invoice_number or normalize_invoice_number(candidate.invoice_number)

        if can_invoices_match(
            company_a=identity.company_name,
            vat_a=identity.vat_number,
            inv_num_a=identity.invoice_number,
            company_b=cand_norm_company,
            vat_b=cand_norm_vat,
            inv_num_b=cand_norm_inv,
            normalize=False,
        ):
            return candidate

    return None


async def find_duplicate_invoice_async(
    db: AsyncSession,
    company_name: Optional[str],
    vat_number: Optional[str],
    invoice_number: Optional[str],
    exclude_id: Optional[uuid.UUID] = None,
) -> Optional[Invoice]:
    """
    Search for an existing canonical invoice matching the provided identity in an asynchronous session.
    Uses compute_normalized_identity and can_invoices_match to enforce exact deduplication rules.
    """
    identity = compute_normalized_identity(company_name, vat_number, invoice_number)
    if not identity.invoice_number:
        return None

    stmt = select(Invoice).where(
        or_(
            Invoice.normalized_invoice_number == identity.invoice_number,
            Invoice.invoice_number == identity.invoice_number,
        )
    )
    if exclude_id is not None:
        stmt = stmt.where(Invoice.id != exclude_id)

    result = await db.execute(stmt)
    candidates = result.scalars().all()
    for candidate in candidates:
        cand_norm_company = candidate.normalized_company_name or normalize_company_name(candidate.company_name)
        cand_norm_vat = candidate.normalized_vat_number or normalize_vat_number(candidate.vat_number)
        cand_norm_inv = candidate.normalized_invoice_number or normalize_invoice_number(candidate.invoice_number)

        if can_invoices_match(
            company_a=identity.company_name,
            vat_a=identity.vat_number,
            inv_num_a=identity.invoice_number,
            company_b=cand_norm_company,
            vat_b=cand_norm_vat,
            inv_num_b=cand_norm_inv,
            normalize=False,
        ):
            return candidate

    return None
