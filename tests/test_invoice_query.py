import os
import sys
import unittest
import uuid
from datetime import date, datetime
from decimal import Decimal

# Ensure src is in python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, delete

from src.main import app
from src.database.models import Invoice
from src.database.session import AsyncSessionLocal, async_engine


class TestInvoiceQueryAndManagement(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)
        self.created_invoice_ids = []

    async def asyncTearDown(self):
        # Clean up any test records created during tests
        if self.created_invoice_ids:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    delete(Invoice).where(Invoice.id.in_(self.created_invoice_ids))
                )
                await db.commit()
        await async_engine.dispose()

    async def _create_invoice(
        self,
        company_name="Test Corp",
        invoice_number="INV-2026-001",
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        total_amount=Decimal("150.00"),
        currency="EUR",
        original_filename="test_invoice.pdf",
        stored_filename="stored_test_invoice.pdf",
        file_hash="dummy_hash_1234567890abcdef",
        created_at=None,
    ) -> Invoice:
        invoice = Invoice(
            company_name=company_name,
            invoice_number=invoice_number,
            delivery_type="delivery",
            delivery_address="Teststraat 1, 1000 AB Amsterdam",
            billing_address="Factuuradres 2, 1000 AB Amsterdam",
            purchase_order="PO-9999",
            vat_number="NL123456789B01",
            invoice_date=invoice_date,
            due_date=due_date,
            subtotal=Decimal("123.97"),
            vat_amount=Decimal("26.03"),
            total_amount=total_amount,
            currency=currency,
            original_filename=original_filename,
            stored_filename=stored_filename,
            file_hash=file_hash,
            raw_text="Sample text for test invoice",
            created_at=created_at or datetime.utcnow(),
        )
        async with AsyncSessionLocal() as db:
            db.add(invoice)
            await db.commit()
            await db.refresh(invoice)
        self.created_invoice_ids.append(invoice.id)
        return invoice

    async def test_get_invoice_by_id_success(self):
        """GET /api/v1/invoice/{invoice_id} returns 200 with full invoice details when it exists."""
        invoice = await self._create_invoice(
            company_name="Lookup Test Corp",
            invoice_number="LOOKUP-2026-001",
            total_amount=Decimal("250.50"),
            currency="EUR",
            file_hash="hash_lookup_test_12345",
        )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/invoice/{invoice.id}")

            self.assertEqual(resp.status_code, 200)
            data = resp.json()

            self.assertEqual(data["job_id"], str(invoice.id))
            self.assertEqual(data["status"], "COMPLETED")
            self.assertIsNotNone(data["invoice"])

            inv_data = data["invoice"]
            self.assertEqual(inv_data["id"], str(invoice.id))
            self.assertEqual(inv_data["company_name"], "Lookup Test Corp")
            self.assertEqual(inv_data["invoice_number"], "LOOKUP-2026-001")
            self.assertEqual(inv_data["currency"], "EUR")
            self.assertEqual(Decimal(str(inv_data["total_amount"])), Decimal("250.50"))
            self.assertEqual(inv_data["file_hash"], "hash_lookup_test_12345")
            self.assertEqual(inv_data["original_filename"], "test_invoice.pdf")
            self.assertEqual(inv_data["stored_filename"], "stored_test_invoice.pdf")

    async def test_get_invoice_by_id_not_found(self):
        """GET /api/v1/invoice/{invoice_id} returns HTTP 404 when ID does not exist."""
        non_existent_id = uuid.uuid4()
        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/invoice/{non_existent_id}")

            self.assertEqual(resp.status_code, 404)
            data = resp.json()
            self.assertIn("detail", data)
            self.assertIn("No invoice or job found matching ID", data["detail"])

    async def test_list_invoices_pagination(self):
        """GET /api/v1/invoices respects limit and offset for deterministic pagination."""
        prefix = f"PAG_{uuid.uuid4().hex[:6]}"
        for i in range(5):
            await self._create_invoice(
                company_name=f"{prefix} Vendor {i}",
                invoice_number=f"{prefix}-INV-{i}",
                file_hash=f"{prefix}_hash_{i}",
            )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            # Page 1: limit 2, offset 0
            resp_p1 = await client.get(f"/api/v1/invoices?company_name={prefix}&limit=2&offset=0")
            self.assertEqual(resp_p1.status_code, 200)
            p1_items = resp_p1.json()
            self.assertEqual(len(p1_items), 2)

            # Page 2: limit 2, offset 2
            resp_p2 = await client.get(f"/api/v1/invoices?company_name={prefix}&limit=2&offset=2")
            self.assertEqual(resp_p2.status_code, 200)
            p2_items = resp_p2.json()
            self.assertEqual(len(p2_items), 2)

            # IDs from Page 1 and Page 2 must not overlap
            p1_ids = {item["id"] for item in p1_items}
            p2_ids = {item["id"] for item in p2_items}
            self.assertTrue(p1_ids.isdisjoint(p2_ids))

            # Page 3: limit 2, offset 4
            resp_p3 = await client.get(f"/api/v1/invoices?company_name={prefix}&limit=2&offset=4")
            self.assertEqual(resp_p3.status_code, 200)
            p3_items = resp_p3.json()
            self.assertEqual(len(p3_items), 1)

    async def test_list_invoices_limit_maximum_and_bounds_validation(self):
        """GET /api/v1/invoices rejects invalid limit (>100 or <1) and negative offset with 422."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            # Limit exceeding max of 100
            resp_too_high = await client.get("/api/v1/invoices?limit=101")
            self.assertEqual(resp_too_high.status_code, 422)

            # Limit below min of 1
            resp_too_low = await client.get("/api/v1/invoices?limit=0")
            self.assertEqual(resp_too_low.status_code, 422)

            # Negative offset
            resp_neg_offset = await client.get("/api/v1/invoices?offset=-1")
            self.assertEqual(resp_neg_offset.status_code, 422)

            # Limit exactly at maximum 100 is valid
            resp_max_valid = await client.get("/api/v1/invoices?limit=100")
            self.assertEqual(resp_max_valid.status_code, 200)

    async def test_list_invoices_filters_company_name_and_supplier(self):
        """GET /api/v1/invoices filters by company_name and supplier (case-insensitive substring)."""
        tag = uuid.uuid4().hex[:6]
        inv_alpha = await self._create_invoice(
            company_name=f"Alpha Logistics Services {tag}",
            invoice_number=f"ALPHA-{tag}",
            file_hash=f"hash_alpha_{tag}",
        )
        inv_beta = await self._create_invoice(
            company_name=f"Beta Wholesale Groceries {tag}",
            invoice_number=f"BETA-{tag}",
            file_hash=f"hash_beta_{tag}",
        )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            # 1. Filter by company_name lowercase substring
            resp1 = await client.get(f"/api/v1/invoices?company_name=logistics")
            self.assertEqual(resp1.status_code, 200)
            found1 = [item for item in resp1.json() if item["id"] == str(inv_alpha.id)]
            self.assertEqual(len(found1), 1)

            # 2. Filter by company_name uppercase substring
            resp2 = await client.get(f"/api/v1/invoices?company_name=SERVICES")
            self.assertEqual(resp2.status_code, 200)
            found2 = [item for item in resp2.json() if item["id"] == str(inv_alpha.id)]
            self.assertEqual(len(found2), 1)

            # 3. Filter using supplier alias
            resp3 = await client.get(f"/api/v1/invoices?supplier=wholesale")
            self.assertEqual(resp3.status_code, 200)
            found3 = [item for item in resp3.json() if item["id"] == str(inv_beta.id)]
            self.assertEqual(len(found3), 1)
            found3_alpha = [item for item in resp3.json() if item["id"] == str(inv_alpha.id)]
            self.assertEqual(len(found3_alpha), 0)

    async def test_list_invoices_filters_invoice_number(self):
        """GET /api/v1/invoices filters by invoice_number (case-insensitive substring)."""
        tag = uuid.uuid4().hex[:6]
        inv = await self._create_invoice(
            company_name=f"Number Filter Corp {tag}",
            invoice_number=f"FACT-XYZ-{tag}-999",
            file_hash=f"hash_num_{tag}",
        )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            # Match partial case-insensitive
            resp = await client.get(f"/api/v1/invoices?invoice_number=xyz-{tag}")
            self.assertEqual(resp.status_code, 200)
            matching = [item for item in resp.json() if item["id"] == str(inv.id)]
            self.assertEqual(len(matching), 1)

            # Non-matching
            resp_empty = await client.get(f"/api/v1/invoices?invoice_number=NOTEXISTING_{tag}")
            self.assertEqual(resp_empty.status_code, 200)
            matching_empty = [item for item in resp_empty.json() if item["id"] == str(inv.id)]
            self.assertEqual(len(matching_empty), 0)

    async def test_list_invoices_filters_date_and_interval(self):
        """GET /api/v1/invoices filters by exact date and date intervals, rejecting start > end with 400."""
        tag = uuid.uuid4().hex[:6]
        inv_early = await self._create_invoice(
            company_name=f"Date Corp {tag}",
            invoice_number=f"DATE-1-{tag}",
            invoice_date=date(2026, 4, 10),
            file_hash=f"hash_d1_{tag}",
        )
        inv_mid = await self._create_invoice(
            company_name=f"Date Corp {tag}",
            invoice_number=f"DATE-2-{tag}",
            invoice_date=date(2026, 5, 15),
            file_hash=f"hash_d2_{tag}",
        )
        inv_late = await self._create_invoice(
            company_name=f"Date Corp {tag}",
            invoice_number=f"DATE-3-{tag}",
            invoice_date=date(2026, 6, 20),
            file_hash=f"hash_d3_{tag}",
        )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            # 1. Exact invoice_date
            resp_exact = await client.get(f"/api/v1/invoices?invoice_date=2026-05-15&company_name={tag}")
            self.assertEqual(resp_exact.status_code, 200)
            items_exact = resp_exact.json()
            self.assertEqual(len(items_exact), 1)
            self.assertEqual(items_exact[0]["id"], str(inv_mid.id))

            # 2. Date interval (May 1 to June 30) -> matches mid and late
            resp_range = await client.get(
                f"/api/v1/invoices?start_date=2026-05-01&end_date=2026-06-30&company_name={tag}"
            )
            self.assertEqual(resp_range.status_code, 200)
            range_ids = {item["id"] for item in resp_range.json()}
            self.assertIn(str(inv_mid.id), range_ids)
            self.assertIn(str(inv_late.id), range_ids)
            self.assertNotIn(str(inv_early.id), range_ids)

            # 3. Invalid range (start_date > end_date) -> returns HTTP 400
            resp_invalid = await client.get(
                f"/api/v1/invoices?start_date=2026-07-01&end_date=2026-01-01"
            )
            self.assertEqual(resp_invalid.status_code, 400)
            self.assertIn("start_date cannot be after end_date", resp_invalid.json()["detail"])

    async def test_list_invoices_stable_ordering(self):
        """GET /api/v1/invoices applies stable ordering (created_at DESC, id DESC)."""
        tag = uuid.uuid4().hex[:6]
        fixed_time = datetime(2026, 3, 15, 10, 30, 0)

        invoices = []
        for i in range(4):
            inv = await self._create_invoice(
                company_name=f"Stable Ordering Corp {tag}",
                invoice_number=f"STABLE-{i}-{tag}",
                created_at=fixed_time,
                file_hash=f"hash_stable_{i}_{tag}",
            )
            invoices.append(inv)

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/invoices?company_name={tag}&limit=10")
            self.assertEqual(resp.status_code, 200)
            returned_ids = [item["id"] for item in resp.json()]

            # Expected order: id DESC among identical created_at
            expected_ids = [str(inv.id) for inv in sorted(invoices, key=lambda x: str(x.id), reverse=True)]
            self.assertEqual(returned_ids, expected_ids)

    async def test_no_sensitive_metadata_leakage(self):
        """Verify that endpoints do not expose absolute filesystem paths or secret credentials."""
        tag = uuid.uuid4().hex[:6]
        invoice = await self._create_invoice(
            company_name=f"Security Leak Check Corp {tag}",
            invoice_number=f"SEC-{tag}",
            file_hash=f"hash_sec_{tag}",
        )

        async with AsyncClient(transport=self.transport, base_url="http://test") as client:
            # 1. Detail endpoint
            detail_resp = await client.get(f"/api/v1/invoice/{invoice.id}")
            self.assertEqual(detail_resp.status_code, 200)
            detail_text = detail_resp.text

            # 2. List endpoint
            list_resp = await client.get(f"/api/v1/invoices?company_name={tag}")
            self.assertEqual(list_resp.status_code, 200)
            list_text = list_resp.text

            for payload_text in (detail_text, list_text):
                self.assertNotIn("/Users/", payload_text)
                self.assertNotIn("/home/", payload_text)
                self.assertNotIn("postgresql://", payload_text)
                self.assertNotIn("password", payload_text.lower())


if __name__ == "__main__":
    unittest.main()
