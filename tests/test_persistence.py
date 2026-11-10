import asyncio
import unittest
import sys
import os
from decimal import Decimal
from datetime import date

# Add src to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.database.models import Invoice
from src.database.session import AsyncSessionLocal, async_engine
from sqlalchemy import select

class TestPersistenceFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await async_engine.dispose()

    
    async def test_invoice_persistence(self):
        # 1. Create a mock parsed invoice with tracking fields
        db_invoice = Invoice(
            company_name="BOUWPUNT",
            invoice_number="BP2026-06317",
            delivery_type="delivery",
            delivery_address="Parallelweg 25, 3951 GG Maarn",
            billing_address="Postbus 505, 3950 AM Maarn",
            purchase_order="BP-1234",
            vat_number="NL857621987B01",
            invoice_date=date(2026, 6, 25),
            due_date=date(2026, 7, 25),
            subtotal=Decimal("943.75"),
            vat_amount=Decimal("198.19"),
            total_amount=Decimal("1141.94"),
            currency="EUR",
            original_filename="bouwpunt_factuur.pdf",
            stored_filename="70a18ec0-f1d8-4e03-a001-431f1bb1c308.pdf",
            file_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            raw_text="BOUWPUNT oS BOUWMATERIALEN... Goederenbedrag 893,75 50,00 943,75 | 198,19 1.141,94",
        )
        
        # 2. Insert into the database
        async with AsyncSessionLocal() as db:
            db.add(db_invoice)
            await db.commit()
            invoice_id = db_invoice.id
            
        # 3. Retrieve and assert
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Invoice).filter(Invoice.id == invoice_id))
            retrieved = result.scalar_one_or_none()
            
            self.assertIsNotNone(retrieved)
            self.assertEqual(retrieved.company_name, "BOUWPUNT")
            self.assertEqual(retrieved.invoice_number, "BP2026-06317")
            self.assertEqual(retrieved.delivery_type, "delivery")
            self.assertEqual(retrieved.delivery_address, "Parallelweg 25, 3951 GG Maarn")
            self.assertEqual(retrieved.billing_address, "Postbus 505, 3950 AM Maarn")
            self.assertEqual(retrieved.purchase_order, "BP-1234")
            self.assertEqual(retrieved.vat_number, "NL857621987B01")
            self.assertEqual(retrieved.invoice_date, date(2026, 6, 25))
            self.assertEqual(retrieved.due_date, date(2026, 7, 25))
            self.assertEqual(retrieved.subtotal, Decimal("943.75"))
            self.assertEqual(retrieved.vat_amount, Decimal("198.19"))
            self.assertEqual(retrieved.total_amount, Decimal("1141.94"))
            self.assertEqual(retrieved.currency, "EUR")
            self.assertEqual(retrieved.original_filename, "bouwpunt_factuur.pdf")
            self.assertEqual(retrieved.stored_filename, "70a18ec0-f1d8-4e03-a001-431f1bb1c308.pdf")
            self.assertEqual(retrieved.file_hash, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
            self.assertEqual(retrieved.raw_text, "BOUWPUNT oS BOUWMATERIALEN... Goederenbedrag 893,75 50,00 943,75 | 198,19 1.141,94")
            
            # Cleanup
            await db.delete(retrieved)
            await db.commit()

    async def test_invoice_persistence_nullable_fields(self):
        # Verify backward compatibility: records with NULL in the new columns persist and retrieve cleanly
        db_invoice = Invoice(
            company_name="LEGACY VENDOR",
            invoice_number=None,
            original_filename=None,
            stored_filename=None,
            file_hash=None,
            total_amount=Decimal("100.00"),
        )

        async with AsyncSessionLocal() as db:
            db.add(db_invoice)
            await db.commit()
            invoice_id = db_invoice.id

        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Invoice).filter(Invoice.id == invoice_id))
            retrieved = result.scalar_one_or_none()

            self.assertIsNotNone(retrieved)
            self.assertEqual(retrieved.company_name, "LEGACY VENDOR")
            self.assertIsNone(retrieved.invoice_number)
            self.assertIsNone(retrieved.original_filename)
            self.assertIsNone(retrieved.stored_filename)
            self.assertIsNone(retrieved.file_hash)

            # Cleanup
            await db.delete(retrieved)
            await db.commit()

if __name__ == "__main__":
    unittest.main()
