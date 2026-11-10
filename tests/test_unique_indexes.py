import os
import sys
import unittest
from decimal import Decimal
import uuid

# Add src to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy.exc import IntegrityError
from sqlalchemy import select, delete

from src.database.models import Invoice
from src.database.session import AsyncSessionLocal, async_engine


class TestUniqueInvoiceIdentityIndexes(unittest.IsolatedAsyncioTestCase):
    """
    Targeted tests for Stage 5.5.7 Migration B:
    - Index A: uq_invoices_vat_invoice (fiscal identity)
    - Index B: uq_invoices_company_invoice (company fallback when VAT is NULL)
    - Partial index behavior ensuring unnumbered invoices and distinct VATs are allowed.
    """

    async def asyncSetUp(self):
        self.created_invoice_ids = []

    async def asyncTearDown(self):
        if self.created_invoice_ids:
            async with AsyncSessionLocal() as session:
                for inv_id in self.created_invoice_ids:
                    inv = await session.get(Invoice, inv_id)
                    if inv:
                        await session.delete(inv)
                await session.commit()
        await async_engine.dispose()

    async def test_duplicate_vat_and_invoice_number_rejected_by_index_a(self):
        """Index A must reject identical (normalized_vat_number, normalized_invoice_number)."""
        unique_suffix = uuid.uuid4().hex[:6].upper()
        vat = f"NL{unique_suffix}B01"
        inv_num = f"INV-VAT-{unique_suffix}"

        inv1 = Invoice(
            company_name="Alpha Corp",
            normalized_company_name="ALPHA CORP",
            vat_number=vat,
            normalized_vat_number=vat,
            invoice_number=inv_num,
            normalized_invoice_number=inv_num,
            total_amount=Decimal("100.00"),
            currency="EUR",
        )

        async with AsyncSessionLocal() as session:
            session.add(inv1)
            await session.commit()
            self.created_invoice_ids.append(inv1.id)

        # Attempt to insert second invoice with same VAT and invoice number, even different company name
        inv2 = Invoice(
            company_name="Beta Corp (Acquired)",
            normalized_company_name="BETA CORP",
            vat_number=vat,
            normalized_vat_number=vat,
            invoice_number=inv_num,
            normalized_invoice_number=inv_num,
            total_amount=Decimal("200.00"),
            currency="EUR",
        )

        async with AsyncSessionLocal() as session:
            session.add(inv2)
            with self.assertRaises(IntegrityError) as ctx:
                await session.commit()
            await session.rollback()

        self.assertIn("uq_invoices_vat_invoice", str(ctx.exception).lower())

    async def test_duplicate_company_and_invoice_number_when_vat_null_rejected_by_index_b(self):
        """Index B must reject identical (normalized_company_name, normalized_invoice_number) when VAT is NULL."""
        unique_suffix = uuid.uuid4().hex[:6].upper()
        comp = f"SMALLBIZ {unique_suffix}"
        inv_num = f"SB-{unique_suffix}"

        inv1 = Invoice(
            company_name=comp,
            normalized_company_name=comp,
            vat_number=None,
            normalized_vat_number=None,
            invoice_number=inv_num,
            normalized_invoice_number=inv_num,
            total_amount=Decimal("50.00"),
            currency="EUR",
        )

        async with AsyncSessionLocal() as session:
            session.add(inv1)
            await session.commit()
            self.created_invoice_ids.append(inv1.id)

        # Second invoice with same company and invoice number, VAT is NULL
        inv2 = Invoice(
            company_name=comp,
            normalized_company_name=comp,
            vat_number=None,
            normalized_vat_number=None,
            invoice_number=inv_num,
            normalized_invoice_number=inv_num,
            total_amount=Decimal("75.00"),
            currency="EUR",
        )

        async with AsyncSessionLocal() as session:
            session.add(inv2)
            with self.assertRaises(IntegrityError) as ctx:
                await session.commit()
            await session.rollback()

        self.assertIn("uq_invoices_company_invoice", str(ctx.exception).lower())

    async def test_different_vat_identities_not_rejected_by_index_b(self):
        """
        Cross-border supplier with same company name and invoice number but different VATs
        must NOT collide with Index B because normalized_vat_number IS NOT NULL.
        """
        unique_suffix = uuid.uuid4().hex[:6].upper()
        comp = f"MULTINATIONAL {unique_suffix}"
        inv_num = f"INV-CROSS-{unique_suffix}"
        vat_be = f"BE{unique_suffix}01"
        vat_fr = f"FR{unique_suffix}02"

        inv_be = Invoice(
            company_name=comp,
            normalized_company_name=comp,
            vat_number=vat_be,
            normalized_vat_number=vat_be,
            invoice_number=inv_num,
            normalized_invoice_number=inv_num,
            total_amount=Decimal("1500.00"),
            currency="EUR",
        )
        inv_fr = Invoice(
            company_name=comp,
            normalized_company_name=comp,
            vat_number=vat_fr,
            normalized_vat_number=vat_fr,
            invoice_number=inv_num,
            normalized_invoice_number=inv_num,
            total_amount=Decimal("1500.00"),
            currency="EUR",
        )

        async with AsyncSessionLocal() as session:
            session.add(inv_be)
            await session.commit()
            self.created_invoice_ids.append(inv_be.id)

            session.add(inv_fr)
            await session.commit()
            self.created_invoice_ids.append(inv_fr.id)

        # Both persisted cleanly
        self.assertIsNotNone(inv_be.id)
        self.assertIsNotNone(inv_fr.id)

    async def test_unnumbered_invoices_allowed_multiple_records(self):
        """Unnumbered invoices (normalized_invoice_number IS NULL) must never trigger index collisions."""
        unique_suffix = uuid.uuid4().hex[:6].upper()
        comp = f"TICKET VENDOR {unique_suffix}"
        vat = f"NL{unique_suffix}99"

        inv1 = Invoice(
            company_name=comp,
            normalized_company_name=comp,
            vat_number=vat,
            normalized_vat_number=vat,
            invoice_number=None,
            normalized_invoice_number=None,
            total_amount=Decimal("25.00"),
            currency="EUR",
        )
        inv2 = Invoice(
            company_name=comp,
            normalized_company_name=comp,
            vat_number=vat,
            normalized_vat_number=vat,
            invoice_number=None,
            normalized_invoice_number=None,
            total_amount=Decimal("35.00"),
            currency="EUR",
        )
        inv3 = Invoice(
            company_name=comp,
            normalized_company_name=comp,
            vat_number=None,
            normalized_vat_number=None,
            invoice_number=None,
            normalized_invoice_number=None,
            total_amount=Decimal("45.00"),
            currency="EUR",
        )

        async with AsyncSessionLocal() as session:
            session.add_all([inv1, inv2, inv3])
            await session.commit()
            self.created_invoice_ids.extend([inv1.id, inv2.id, inv3.id])

        self.assertIsNotNone(inv1.id)
        self.assertIsNotNone(inv2.id)
        self.assertIsNotNone(inv3.id)


if __name__ == "__main__":
    unittest.main()

