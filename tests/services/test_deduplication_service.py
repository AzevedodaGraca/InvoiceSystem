"""
=============================================================================
InvoiceSystem — Unit Tests for Deduplication Normalization Service
Stage 5.5.2: Pure Unit Tests (Zero External Dependencies)
=============================================================================
"""

import os
import sys
import unittest

# Add project root to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.services.deduplication_service import (
    can_invoices_match,
    compute_normalized_identity,
    normalize_company_name,
    normalize_invoice_number,
    normalize_vat_number,
    strip_accents,
)


class TestNormalizeCompanyName(unittest.TestCase):
    """Unit tests for normalize_company_name."""

    def test_none_empty_and_whitespace(self):
        self.assertIsNone(normalize_company_name(None))
        self.assertIsNone(normalize_company_name(""))
        self.assertIsNone(normalize_company_name("   "))
        self.assertIsNone(normalize_company_name("\t\n\r"))

    def test_whitespace_and_case_standardization(self):
        self.assertEqual(normalize_company_name("  bouwpunt  "), "BOUWPUNT")
        self.assertEqual(normalize_company_name("BETONIX"), "BETONIX")
        self.assertEqual(normalize_company_name("betonix amsterdam"), "BETONIX AMSTERDAM")
        self.assertEqual(normalize_company_name("BouwPunt   Nederland"), "BOUWPUNT NEDERLAND")

    def test_punctuation_handling(self):
        self.assertEqual(normalize_company_name("Bouwpunt, B.V."), "BOUWPUNT BV")
        self.assertEqual(normalize_company_name("Betonix (Amsterdam)"), "BETONIX AMSTERDAM")
        self.assertEqual(normalize_company_name("Van der Hout - Den Haag"), "VAN DER HOUT DEN HAAG")
        self.assertEqual(normalize_company_name("A&B Materialen"), "A & B MATERIALEN")
        self.assertEqual(normalize_company_name("A & B Materialen"), "A & B MATERIALEN")

    def test_portuguese_company_names_and_accents(self):
        # Accents and cedillas normalized to standard base letters
        self.assertEqual(
            normalize_company_name("Construções Silva, Lda."),
            "CONSTRUCOES SILVA LDA",
        )
        self.assertEqual(
            normalize_company_name("José dos Santos & Irmãos, S.A."),
            "JOSE DOS SANTOS & IRMAOS SA",
        )
        self.assertEqual(
            normalize_company_name("Aço & Cimento de Portugal"),
            "ACO & CIMENTO DE PORTUGAL",
        )
        self.assertEqual(
            normalize_company_name("ÀLEX - Comércio Geral, E.U.R.L."),
            "ALEX COMERCIO GERAL EURL",
        )

    def test_dutch_company_names_and_legal_suffixes(self):
        # Legal suffixes are preserved (not stripped) but standardized
        self.assertEqual(normalize_company_name("Bouwpunt B.V."), "BOUWPUNT BV")
        self.assertEqual(normalize_company_name("Bouwpunt BV"), "BOUWPUNT BV")
        self.assertEqual(normalize_company_name("Van der Hout V.O.F."), "VAN DER HOUT VOF")
        self.assertEqual(normalize_company_name("Tegels in Huis Almelo BV"), "TEGELS IN HUIS ALMELO BV")
        self.assertEqual(normalize_company_name("Julius van der Werf"), "JULIUS VAN DER WERF")

    def test_international_suffixes_preserved(self):
        self.assertEqual(normalize_company_name("Siemens AG"), "SIEMENS AG")
        self.assertEqual(normalize_company_name("BASF SE"), "BASF SE")
        self.assertEqual(normalize_company_name("Acme Supplies Ltd."), "ACME SUPPLIES LTD")
        self.assertEqual(normalize_company_name("Global Tech GmbH"), "GLOBAL TECH GMBH")
        self.assertEqual(normalize_company_name("Enterprise LLC"), "ENTERPRISE LLC")

    def test_alphanumerics_and_numbers(self):
        self.assertEqual(normalize_company_name("Kerastone 8V"), "KERASTONE 8V")
        self.assertEqual(normalize_company_name("3M Portugal"), "3M PORTUGAL")
        self.assertEqual(normalize_company_name("A-Z Materiais"), "A Z MATERIAIS")

    def test_noise_and_punctuation_only_rejected(self):
        self.assertIsNone(normalize_company_name("---"))
        self.assertIsNone(normalize_company_name("..."))
        self.assertIsNone(normalize_company_name(" ,;:. "))


class TestNormalizeVatNumber(unittest.TestCase):
    """Unit tests for normalize_vat_number."""

    def test_none_empty_and_whitespace(self):
        self.assertIsNone(normalize_vat_number(None))
        self.assertIsNone(normalize_vat_number(""))
        self.assertIsNone(normalize_vat_number("   "))

    def test_vat_spaces_dots_dashes(self):
        self.assertEqual(normalize_vat_number("NL 8576.21.987-B01"), "NL857621987B01")
        self.assertEqual(normalize_vat_number("nl 857621987b01"), "NL857621987B01")
        self.assertEqual(normalize_vat_number("PT 501 234 567"), "PT501234567")
        self.assertEqual(normalize_vat_number("BE 0123.456.789"), "BE0123456789")
        self.assertEqual(normalize_vat_number("DE 123 456 789"), "DE123456789")
        self.assertEqual(normalize_vat_number("CHE-123.456.789 MWST"), "CHE123456789MWST")

    def test_vat_prefixes_stripped(self):
        self.assertEqual(normalize_vat_number("BTW: NL857621987B01"), "NL857621987B01")
        self.assertEqual(normalize_vat_number("VAT# PT501234567"), "PT501234567")
        self.assertEqual(normalize_vat_number("BTW-NR: NL857621987B01"), "NL857621987B01")
        self.assertEqual(normalize_vat_number("NIF: 501234567"), "501234567")
        self.assertEqual(normalize_vat_number("USTIDNR: DE123456789"), "DE123456789")

    def test_vat_placeholders_and_invalid_noise(self):
        self.assertIsNone(normalize_vat_number("N/A"))
        self.assertIsNone(normalize_vat_number("None"))
        self.assertIsNone(normalize_vat_number("null"))
        self.assertIsNone(normalize_vat_number("UNKNOWN"))
        self.assertIsNone(normalize_vat_number("00000000"))
        self.assertIsNone(normalize_vat_number("0"))
        self.assertIsNone(normalize_vat_number("TEST"))
        self.assertIsNone(normalize_vat_number("XXX"))
        self.assertIsNone(normalize_vat_number("ISENTO"))
        self.assertIsNone(normalize_vat_number("--"))

    def test_vat_without_digits_rejected(self):
        # Legitimate tax numbers contain numeric digits
        self.assertIsNone(normalize_vat_number("ABCDEF"))
        self.assertIsNone(normalize_vat_number("INVALID"))

    def test_vat_length_bounds(self):
        self.assertIsNone(normalize_vat_number("12"))  # Too short (< 4)
        self.assertEqual(normalize_vat_number("1234"), "1234")  # Minimum valid length (4)


class TestNormalizeInvoiceNumber(unittest.TestCase):
    """Unit tests for normalize_invoice_number."""

    def test_none_empty_and_whitespace(self):
        self.assertIsNone(normalize_invoice_number(None))
        self.assertIsNone(normalize_invoice_number(""))
        self.assertIsNone(normalize_invoice_number("   "))

    def test_case_and_internal_spacing(self):
        self.assertEqual(normalize_invoice_number("bp2026-06317"), "BP2026-06317")
        self.assertEqual(normalize_invoice_number("BP2026 - 06317"), "BP2026-06317")
        self.assertEqual(normalize_invoice_number("INV / 2026 / 001"), "INV/2026/001")
        self.assertEqual(normalize_invoice_number("  SEC - DUP - 001  "), "SEC-DUP-001")

    def test_preserves_leading_zeros(self):
        # CRITICAL: Leading zeros must NOT be stripped or converted to int
        self.assertEqual(normalize_invoice_number("01041375"), "01041375")
        self.assertEqual(normalize_invoice_number("002301"), "002301")
        self.assertEqual(normalize_invoice_number("001"), "001")
        self.assertEqual(normalize_invoice_number("00045-A"), "00045-A")

    def test_strips_noise_labels(self):
        self.assertEqual(normalize_invoice_number("Invoice # 2026-001"), "2026-001")
        self.assertEqual(normalize_invoice_number("Factuurnr: 34177888"), "34177888")
        self.assertEqual(normalize_invoice_number("Fact. Nr. BP2026-06317"), "BP2026-06317")
        self.assertEqual(normalize_invoice_number("Doc: 99482"), "99482")
        self.assertEqual(normalize_invoice_number("#INV-100."), "INV-100")

    def test_rejects_dates_and_placeholders(self):
        # Dates should not be treated as invoice numbers
        self.assertIsNone(normalize_invoice_number("2026-10-31"))
        self.assertIsNone(normalize_invoice_number("31-10-2026"))
        self.assertIsNone(normalize_invoice_number("31/10/2026"))
        self.assertIsNone(normalize_invoice_number("N/A"))
        self.assertIsNone(normalize_invoice_number("None"))
        self.assertIsNone(normalize_invoice_number("NULL"))
        self.assertIsNone(normalize_invoice_number("UNKNOWN"))
        self.assertIsNone(normalize_invoice_number("-"))
        self.assertIsNone(normalize_invoice_number("0"))
        self.assertIsNone(normalize_invoice_number("INVOICE"))
        self.assertIsNone(normalize_invoice_number("FACTUUR"))

    def test_meaningful_letters_and_numbers(self):
        self.assertEqual(normalize_invoice_number("BP2026-06317"), "BP2026-06317")
        self.assertEqual(normalize_invoice_number("BX2026-00865"), "BX2026-00865")
        self.assertEqual(normalize_invoice_number("VH2026-11876"), "VH2026-11876")
        self.assertEqual(normalize_invoice_number("A1423315"), "A1423315")
        self.assertEqual(normalize_invoice_number("2301"), "2301")


class TestCanInvoicesMatch(unittest.TestCase):
    """Unit tests for the can_invoices_match semantic matching helper."""

    def test_missing_invoice_numbers_never_match(self):
        # Missing or empty invoice numbers must NEVER match
        self.assertFalse(can_invoices_match("BOUWPUNT", "NL1", None, "BOUWPUNT", "NL1", None))
        self.assertFalse(can_invoices_match("BOUWPUNT", None, None, "BOUWPUNT", None, None))
        self.assertFalse(can_invoices_match("BOUWPUNT", "NL1", "INV-1", "BOUWPUNT", "NL1", None))
        self.assertFalse(can_invoices_match("BOUWPUNT", "NL1", None, "BOUWPUNT", "NL1", "INV-1"))

    def test_different_invoice_numbers_never_match(self):
        self.assertFalse(can_invoices_match("BOUWPUNT", "NL1", "INV-1", "BOUWPUNT", "NL1", "INV-2"))

    def test_same_vat_and_same_invoice_number_matches(self):
        # Direct fiscal match
        self.assertTrue(
            can_invoices_match(
                company_a="BOUWPUNT",
                vat_a="NL857621987B01",
                inv_num_a="BP2026-06317",
                company_b="BOUWPUNT",
                vat_b="NL857621987B01",
                inv_num_b="BP2026-06317",
            )
        )

    def test_same_vat_with_different_company_names_matches(self):
        # OCR supplier variations with identical VAT represent the same legal issuer
        self.assertTrue(
            can_invoices_match(
                company_a="BOUWPUNT",
                vat_a="NL857621987B01",
                inv_num_a="BP2026-06317",
                company_b="BOUWPUNT BOUWMATERIALEN BV",
                vat_b="NL857621987B01",
                inv_num_b="BP2026-06317",
            )
        )

    def test_different_vat_with_same_company_name_fails(self):
        # CRITICAL RULE: If both have VAT and they differ, they MUST NOT match
        self.assertFalse(
            can_invoices_match(
                company_a="ATLAS",
                vat_a="NL111111111B01",
                inv_num_a="INV-100",
                company_b="ATLAS",
                vat_b="BE222222222",
                inv_num_b="INV-100",
            )
        )

    def test_one_vat_missing_with_matching_company_matches(self):
        # Invoice A has no VAT, Invoice B has VAT. Same company and invoice number -> Match
        self.assertTrue(
            can_invoices_match(
                company_a="BOUWPUNT",
                vat_a=None,
                inv_num_a="BP2026-06317",
                company_b="BOUWPUNT",
                vat_b="NL857621987B01",
                inv_num_b="BP2026-06317",
            )
        )
        # Reverse order
        self.assertTrue(
            can_invoices_match(
                company_a="BOUWPUNT",
                vat_a="NL857621987B01",
                inv_num_a="BP2026-06317",
                company_b="BOUWPUNT",
                vat_b=None,
                inv_num_b="BP2026-06317",
            )
        )

    def test_one_vat_missing_with_different_company_fails(self):
        self.assertFalse(
            can_invoices_match(
                company_a="BOUWPUNT",
                vat_a=None,
                inv_num_a="100",
                company_b="BETONIX",
                vat_b="NL857621987B01",
                inv_num_b="100",
            )
        )

    def test_both_vat_missing_with_matching_company_matches(self):
        # Both lack VAT, but have identical company name and invoice number -> Match
        self.assertTrue(
            can_invoices_match(
                company_a="BETONIX",
                vat_a=None,
                inv_num_a="34177888",
                company_b="BETONIX",
                vat_b=None,
                inv_num_b="34177888",
            )
        )

    def test_both_vat_missing_with_different_company_fails(self):
        self.assertFalse(
            can_invoices_match(
                company_a="BETONIX",
                vat_a=None,
                inv_num_a="34177888",
                company_b="BOUWPUNT",
                vat_b=None,
                inv_num_b="34177888",
            )
        )

    def test_raw_inputs_with_normalize_flag(self):
        # End-to-end integration test of can_invoices_match with raw, unnormalized strings
        self.assertTrue(
            can_invoices_match(
                company_a="  Bouwpunt, B.V.  ",
                vat_a="NL 8576.21.987-B01",
                inv_num_a="bp2026 - 06317",
                company_b="BOUWPUNT BV",
                vat_b="nl857621987b01",
                inv_num_b="BP2026-06317",
                normalize=True,
            )
        )

        # Portuguese company names with accents
        self.assertTrue(
            can_invoices_match(
                company_a="Construções Silva, Lda.",
                vat_a="PT 501 234 567",
                inv_num_a="FT 2026/001",
                company_b="Construcoes Silva Lda",
                vat_b="pt501234567",
                inv_num_b="FT 2026/001",
                normalize=True,
            )
        )


class TestComputeNormalizedIdentity(unittest.TestCase):
    """Unit tests for compute_normalized_identity helper."""

    def test_compute_identity(self):
        identity = compute_normalized_identity(
            company_name="  Bouwpunt B.V.  ",
            vat_number="NL 8576.21.987-B01",
            invoice_number="bp2026 - 06317",
        )
        self.assertEqual(identity.company_name, "BOUWPUNT BV")
        self.assertEqual(identity.vat_number, "NL857621987B01")
        self.assertEqual(identity.invoice_number, "BP2026-06317")


if __name__ == "__main__":
    unittest.main()
