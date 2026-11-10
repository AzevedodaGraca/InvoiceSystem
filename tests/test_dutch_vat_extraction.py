import os
import sys
import unittest
from decimal import Decimal

# Ensure src is in python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.services.invoice_parser_service import InvoiceParserService
from src.services.pdf_service import PDFService


class TestDutchVATExtractionAndFinancialReconciliation(unittest.TestCase):
    """
    Test suite for Stage 5.5.9:
    Invoice Financial Extraction Improvement (Dutch VAT Labels & Reconciliation).
    """

    def setUp(self):
        self.van_der_hout_raw_text = (
            "--<s-\n\n-_—_--\n\nVAN DER HOUT\n\nHOUT & PLAATMATERIALEN\n\n"
            "Hoofdvestiging\n\nHavenstraat 55 Losadres Factuuradres\n\n"
            "3331 LC Zwijndrecht BOUW & FIX B.V. BOUW & FIX B.V.\n"
            "T: 078 - 620 33 44 Industrieweg 5 Postbus 1023\n\n"
            "E: verkoop@vanderhout.nl 4562 NA Waspingen 4380 CA Vlissingen\n\n"
            "W: www.vanderhout.nl\n\nIBAN: NL11 INGB 0007 6543 21\nBIC: INGBNL2A\n\n"
            "BTW: NL8125.45.678.B01\n\nKvK: 23011235 Dordrecht\n\n"
            "Orderbevestiging\n\nNummer: VH2026-11876 Datum: 24-06-2026 Afdrukdatum: 24-06-2026\n"
            "Pagina: 1(1)\n\nValuta: EUR\n\nVerkoper: Peter Jansen\n\n"
            "Levering vanaf: Week 26\n\nLeveringsconditie: Franco geleverd\n\n"
            "Geachte mevrouw/heer,\n\n"
            "Wij verzoeken u deze orderbevestiging zorgvuldig te controleren en eventuele geconstateerde afwijkingen\n"
            "direct aan ons te melden. Nabestellingen van hout en plaatmaterialen kunnen afwijken van kaliber en tint en\n"
            "worden voor de normale dozenprijzen berekend (eventueel vermeerderd met extra vrachtkosten).\n\n"
            "De te bestellen hoeveelhedenullen, indien van toepassing, door ons naar boven worden afgerond op volle\n\n"
            "platen, pakken of stuks.\n\nBetalingsconditie: 14 dagen netto\n\n"
            "Aantal Omschrijving Prijs Per Totaal\n"
            "15,00 VUREN RABAT 18x135MM 4200MM 3,85 M1 57,75\n"
            "20,00 OSB 3 18MM 1220x2440 21,60 M2 432,00\n"
            "10,00 STEIGERPLANK 53x200 4000MM 7,95 ST 79,50\n\n"
            "2,00 BEVESTIGINGSSET RVS A2 42,50 ST 85,00\n\n"
            "(St.) Levering vanaf: 26-06-2026 (week 26)\n\n"
            "Goederenbedrag Afleverings-\nkosten\n\n| 137,39\n\n"
            "* Speciaal voor u besteld artikel: deze kunnen niet retour genomen worden\n\n"
            "* Uitsluitend artikel\n\n"
            "Kosten: eventuele kosten i.v.m. levering op afwijkend losadres kunnen nog worden naberekend\n\n"
            "Retourneren: alleen volle pakken waarvan de sluiting en etiket nog aanwezig is, en binnen 1 maand na levering aangemeld,\n\n"
            "worden in behandeling genomen. Bij retourzending geldt een herbevoorradingskosten van 15%.\n"
            "Van toepassing zijn de algemene leverings- en betalingsvoorwaarden van Van der Hout B.V., gedeponeerd bij de Kamer\n"
            "van Koophandel onder nummer: 2301 1235."
        )

    def test_01_van_der_hout_financial_extraction_and_derivation(self):
        """
        Verify that VAN DER HOUT invoice extracts:
        - Subtotal: 654.25 (recovered from line items)
        - VAT Amount: 137.39 (from VAT block)
        - Total Amount: 791.64 (derived via 654.25 + 137.39 = 791.64)
        - Currency: EUR
        """
        parsed = InvoiceParserService.parse_invoice_text(self.van_der_hout_raw_text)

        self.assertEqual(parsed["company_name"], "VAN DER HOUT")
        self.assertEqual(parsed["invoice_number"], "2301")
        self.assertEqual(parsed["currency"], "EUR")
        self.assertEqual(parsed["subtotal"], "654.25")
        self.assertEqual(parsed["vat_amount"], "137.39")
        self.assertEqual(parsed["total_amount"], "791.64")

        # Confirm mathematical integrity
        s = Decimal(parsed["subtotal"])
        v = Decimal(parsed["vat_amount"])
        t = Decimal(parsed["total_amount"])
        self.assertEqual(s + v, t)

    def test_02_dutch_composite_labels_with_comma_decimals(self):
        """Verify recognition of Dutch financial labels with European comma formatting."""
        text = """
Factuur: F2026-9901
Datum: 15-08-2026
Totaal excl. BTW: 654,25
BTW 21%: 137,39
Totaal incl. BTW: 791,64
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "654.25")
        self.assertEqual(parsed["vat_amount"], "137.39")
        self.assertEqual(parsed["total_amount"], "791.64")

    def test_03_dutch_variant_labels_exclusief_inclusief_btw_bedrag(self):
        """Verify alternative Dutch labels: Totaal exclusief BTW, BTW bedrag, Eindbedrag."""
        text = """
Factuur: F2026-9902
Totaal exclusief BTW: € 1.250,50
BTW bedrag: € 262,61
Eindbedrag: € 1.513,11
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "1250.50")
        self.assertEqual(parsed["vat_amount"], "262.61")
        self.assertEqual(parsed["total_amount"], "1513.11")

    def test_04_standard_english_labels_dot_decimals(self):
        """Verify standard English labels with period decimals are 100% supported."""
        text = """
Invoice: INV-2026-789
Subtotal: $654.25
Tax: $137.39
Total: $791.64
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "654.25")
        self.assertEqual(parsed["vat_amount"], "137.39")
        self.assertEqual(parsed["total_amount"], "791.64")

    def test_05_missing_vat_derived_from_subtotal_and_total(self):
        """Derive vat_amount when only subtotal and total are present."""
        text = """
Factuur: INV-001
Subtotaal: 500,00
Totaal: 605,00
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "500.00")
        self.assertEqual(parsed["vat_amount"], "105.00")
        self.assertEqual(parsed["total_amount"], "605.00")

    def test_06_missing_total_derived_from_subtotal_and_vat(self):
        """Derive total_amount when only subtotal and vat are present."""
        text = """
Factuur: INV-002
Totaal excl. BTW: 1000,00
BTW bedrag: 210,00
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "1000.00")
        self.assertEqual(parsed["vat_amount"], "210.00")
        self.assertEqual(parsed["total_amount"], "1210.00")

    def test_07_missing_subtotal_derived_from_total_and_vat(self):
        """Derive subtotal when only total and vat are present."""
        text = """
Factuur: INV-003
BTW (21%): 21,00
Te betalen: 121,00
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "100.00")
        self.assertEqual(parsed["vat_amount"], "21.00")
        self.assertEqual(parsed["total_amount"], "121.00")

    def test_08_zero_vat_exempt_handling(self):
        """Handle 0% VAT or tax-exempt invoices safely."""
        text = """
Factuur: EXEMPT-01
Subtotaal: 750,00
0% BTW (vrijgesteld van BTW)
Totaal: 750,00
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "750.00")
        self.assertEqual(parsed["vat_amount"], "0.00")
        self.assertEqual(parsed["total_amount"], "750.00")

    def test_09_table_column_header_not_mistaken_for_invoice_total(self):
        """
        Ensure column header 'Totaal' followed by line item quantity
        is not extracted as the invoice grand total.
        """
        text = """
Aantal Omschrijving Prijs Per Totaal
15,00 PLANKEN 10,00 ST 150,00
20,00 BALKEN 15,00 ST 300,00

Subtotaal: 450,00
BTW: 94,50
Totaal: 544,50
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertEqual(parsed["subtotal"], "450.00")
        self.assertEqual(parsed["vat_amount"], "94.50")
        self.assertEqual(parsed["total_amount"], "544.50")

    def test_10_ambiguous_single_amount_not_hallucinated(self):
        """
        When only an ambiguous single total is present without VAT or subtotal context,
        the parser must NOT invent arbitrary subtotal or VAT amounts.
        """
        text = """
Company: Unknown Corp
Amount: 123.45
        """
        parsed = InvoiceParserService.parse_invoice_text(text)
        self.assertIsNone(parsed["subtotal"])
        self.assertIsNone(parsed["vat_amount"])
        self.assertEqual(parsed["total_amount"], "123.45")

    def test_11_empty_text_returns_none_financials(self):
        """Empty or unparseable text returns None for all financial values."""
        parsed = InvoiceParserService.parse_invoice_text("")
        self.assertIsNone(parsed["subtotal"])
        self.assertIsNone(parsed["vat_amount"])
        self.assertIsNone(parsed["total_amount"])

    def test_12_physical_van_der_hout_pdf_ocr_and_parse(self):
        """
        Test end-to-end OCR extraction and parsing on the physical PDF file
        uploads/f78edde2-ad5a-4943-bc6f-de0ac4c28486.pdf.
        """
        pdf_path = os.path.join("uploads", "f78edde2-ad5a-4943-bc6f-de0ac4c28486.pdf")
        if os.path.exists(pdf_path):
            text, ocr_used = PDFService.extract_text(pdf_path)
            self.assertTrue(ocr_used)
            parsed = InvoiceParserService.parse_invoice_text(text)
            self.assertEqual(parsed["company_name"], "VAN DER HOUT")
            self.assertEqual(parsed["invoice_number"], "2301")
            self.assertEqual(parsed["subtotal"], "654.25")
            self.assertEqual(parsed["vat_amount"], "137.39")
            self.assertEqual(parsed["total_amount"], "791.64")
            self.assertEqual(parsed["currency"], "EUR")


if __name__ == "__main__":
    unittest.main()
