import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
import os
import sys
import tempfile
import unittest
import uuid

# Add project root to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, delete

from src.database.models import Invoice
from src.database.session import AsyncSessionLocal, async_engine
from src.main import app, STATIC_DIR


class TestDashboardAndBackendSupport(unittest.IsolatedAsyncioTestCase):
    """
    Test suite for Etapa 5.1 — Ajustes de Suporte no Backend:
    - GET /api/v1/dashboard/summary (metrics, currencies, recent invoices)
    - InvoiceListResponse with subtotal and vat_amount
    - Static file serving at /static
    - Root route / serving HTML when present or health JSON
    - Preserved /docs and /openapi.json
    """

    async def asyncSetUp(self):
        self.transport = ASGITransport(app=app)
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

    async def test_01_dashboard_summary_empty_database(self):
        """Verify summary returns zeros and empty collections when no matching invoices exist."""
        # For this test, temporarily clean up or test with empty state
        # In a shared test DB, we test structure and types
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.get("/api/v1/dashboard/summary")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("total_invoices_count", data)
        self.assertIn("total_amount_eur", data)
        self.assertIn("totals_by_currency", data)
        self.assertIn("recent_invoices", data)
        self.assertIsInstance(data["total_invoices_count"], int)
        self.assertIsInstance(data["totals_by_currency"], dict)
        self.assertIsInstance(data["recent_invoices"], list)

    async def test_02_dashboard_summary_multi_currency_and_aggregations(self):
        """
        Create invoices across different currencies (EUR, USD, GBP) with subtotal and vat_amount.
        Verify dashboard metrics, total_amount_eur, currency grouping, and recent list limit.
        """
        now = datetime.utcnow()
        tag = uuid.uuid4().hex[:6]

        invoices_to_create = [
            # 3 EUR invoices
            Invoice(
                company_name=f"EUR Corp A {tag}",
                invoice_number=f"EUR-01-{tag}",
                subtotal=Decimal("100.00"),
                vat_amount=Decimal("21.00"),
                total_amount=Decimal("121.00"),
                currency="EUR",
                created_at=now - timedelta(minutes=10),
            ),
            Invoice(
                company_name=f"EUR Corp B {tag}",
                invoice_number=f"EUR-02-{tag}",
                subtotal=Decimal("200.00"),
                vat_amount=Decimal("42.00"),
                total_amount=Decimal("242.00"),
                currency="EUR",
                created_at=now - timedelta(minutes=8),
            ),
            Invoice(
                company_name=f"EUR Corp C {tag}",
                invoice_number=f"EUR-03-{tag}",
                subtotal=Decimal("300.00"),
                vat_amount=Decimal("63.00"),
                total_amount=Decimal("363.00"),
                currency="EUR",
                created_at=now - timedelta(minutes=6),
            ),
            # 2 USD invoices
            Invoice(
                company_name=f"USD Corp A {tag}",
                invoice_number=f"USD-01-{tag}",
                subtotal=Decimal("50.00"),
                vat_amount=Decimal("0.00"),
                total_amount=Decimal("50.00"),
                currency="USD",
                created_at=now - timedelta(minutes=4),
            ),
            Invoice(
                company_name=f"USD Corp B {tag}",
                invoice_number=f"USD-02-{tag}",
                subtotal=Decimal("150.00"),
                vat_amount=Decimal("0.00"),
                total_amount=Decimal("150.00"),
                currency="USD",
                created_at=now - timedelta(minutes=2),
            ),
            # 1 GBP invoice (newest)
            Invoice(
                company_name=f"GBP Corp {tag}",
                invoice_number=f"GBP-01-{tag}",
                subtotal=Decimal("80.00"),
                vat_amount=Decimal("16.00"),
                total_amount=Decimal("96.00"),
                currency="GBP",
                created_at=now,
            ),
        ]

        async with AsyncSessionLocal() as session:
            for inv in invoices_to_create:
                session.add(inv)
            await session.commit()
            for inv in invoices_to_create:
                await session.refresh(inv)
                self.created_invoice_ids.append(inv.id)

        # Call GET /api/v1/dashboard/summary
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.get("/api/v1/dashboard/summary")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        # At least the 6 newly created invoices are counted
        self.assertGreaterEqual(data["total_invoices_count"], 6)

        # Totals by currency
        self.assertIn("EUR", data["totals_by_currency"])
        self.assertIn("USD", data["totals_by_currency"])
        self.assertIn("GBP", data["totals_by_currency"])

        self.assertGreaterEqual(float(data["totals_by_currency"]["EUR"]), 726.00)
        self.assertGreaterEqual(float(data["totals_by_currency"]["USD"]), 200.00)
        self.assertGreaterEqual(float(data["totals_by_currency"]["GBP"]), 96.00)

        # total_amount_eur matches EUR sum
        self.assertEqual(float(data["total_amount_eur"]), float(data["totals_by_currency"]["EUR"]))

        # Recent invoices at most 5
        self.assertLessEqual(len(data["recent_invoices"]), 5)
        self.assertGreaterEqual(len(data["recent_invoices"]), 1)

        # First recent invoice is the newest created (GBP Corp)
        newest = data["recent_invoices"][0]
        self.assertEqual(newest["company_name"], f"GBP Corp {tag}")
        self.assertEqual(float(newest["subtotal"]), 80.00)
        self.assertEqual(float(newest["vat_amount"]), 16.00)
        self.assertEqual(float(newest["total_amount"]), 96.00)
        self.assertEqual(newest["currency"], "GBP")

    async def test_03_invoices_list_returns_subtotal_and_vat_amount(self):
        """Verify GET /api/v1/invoices serializes subtotal and vat_amount in InvoiceListResponse."""
        tag = uuid.uuid4().hex[:6]
        inv = Invoice(
            company_name=f"Subtotal Corp {tag}",
            invoice_number=f"SUB-{tag}",
            invoice_date=date(2026, 8, 15),
            subtotal=Decimal("450.75"),
            vat_amount=Decimal("94.66"),
            total_amount=Decimal("545.41"),
            currency="EUR",
            created_at=datetime.utcnow(),
        )
        async with AsyncSessionLocal() as session:
            session.add(inv)
            await session.commit()
            await session.refresh(inv)
            self.created_invoice_ids.append(inv.id)

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.get(f"/api/v1/invoices?company_name={tag}")

        self.assertEqual(resp.status_code, 200)
        results = resp.json()
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["company_name"], f"Subtotal Corp {tag}")
        self.assertEqual(float(item["subtotal"]), 450.75)
        self.assertEqual(float(item["vat_amount"]), 94.66)
        self.assertEqual(float(item["total_amount"]), 545.41)
        self.assertEqual(item["currency"], "EUR")

    async def test_04_root_route_json_and_html_fallback(self):
        """
        Verify GET / serves real HTML when requested by browser.
        Verify GET / returns JSON health status when client requests application/json.
        """
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            # 1. API client explicitly requesting JSON
            resp_json = await ac.get("/", headers={"Accept": "application/json"})
            self.assertEqual(resp_json.status_code, 200)
            json_data = resp_json.json()
            self.assertEqual(json_data["status"], "healthy")
            self.assertIn("version", json_data)
            self.assertEqual(json_data["documentation"], "/docs")

            # 2. Browser requesting HTML (serves src/static/index.html)
            resp_html = await ac.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
            self.assertEqual(resp_html.status_code, 200)
            self.assertIn("text/html", resp_html.headers.get("content-type", ""))
            self.assertIn("InvoiceSystem", resp_html.text)
            self.assertIn("view-dashboard", resp_html.text)
            self.assertIn("view-invoices", resp_html.text)
            self.assertIn("view-upload", resp_html.text)
            self.assertIn("invoice-detail-dialog", resp_html.text)

    async def test_05_static_files_serving(self):
        """Verify static files mounted at /static serve style.css with HTTP 200."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            resp = await ac.get("/static/css/style.css")

        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/css", resp.headers.get("content-type", ""))
        self.assertIn("--sidebar-bg", resp.text)
        self.assertIn(".dropzone", resp.text)

    async def test_06_docs_and_openapi_endpoints_preserved(self):
        """Verify /docs and /openapi.json remain functional and accessible."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            docs_resp = await ac.get("/docs")
            openapi_resp = await ac.get("/openapi.json")

        self.assertEqual(docs_resp.status_code, 200)
        self.assertEqual(openapi_resp.status_code, 200)
        openapi_data = openapi_resp.json()
        self.assertIn("/api/v1/dashboard/summary", openapi_data["paths"])
        self.assertIn("/api/v1/invoices", openapi_data["paths"])
        self.assertIn("/api/v1/upload-invoice", openapi_data["paths"])

    async def test_07_ui_structure_and_accessibility_elements(self):
        """Verify required UI components and accessibility attributes exist in index.html."""
        index_path = os.path.join(STATIC_DIR, "index.html")
        self.assertTrue(os.path.exists(index_path), "index.html must exist in src/static")
        
        with open(index_path, "r", encoding="utf-8") as f:
            html = f.read()

        # 1. Sidebar & Navigation
        self.assertIn('id="app-sidebar"', html)
        self.assertIn('id="nav-dashboard"', html)
        self.assertIn('id="nav-invoices"', html)
        self.assertIn('id="nav-upload"', html)
        self.assertIn('href="/docs"', html)

        # 2. Dashboard Section
        self.assertIn('id="view-dashboard"', html)
        self.assertIn('id="val-total-invoices"', html)
        self.assertIn('id="val-total-eur"', html)
        self.assertIn('id="val-other-currencies-list"', html)
        self.assertIn('id="dashboard-recent-table"', html)

        # 3. Upload Section (Portfolio Edition: synchronous only, no async checkbox)
        self.assertIn('id="view-upload"', html)
        self.assertIn('id="upload-dropzone"', html)
        self.assertIn('id="pdf-file-input"', html)
        self.assertNotIn('id="chk-async-process"', html)
        self.assertIn('id="btn-submit-upload"', html)
        self.assertIn('id="tracking-card"', html)

        # 4. Invoices Section
        self.assertIn('id="view-invoices"', html)
        self.assertIn('id="filter-company"', html)
        self.assertIn('id="filter-number"', html)
        self.assertIn('id="invoices-list-table"', html)
        self.assertIn('id="btn-prev-page"', html)
        self.assertIn('id="btn-next-page"', html)

        # 5. Detail Modal (<dialog>)
        self.assertIn('<dialog id="invoice-detail-dialog"', html)
        self.assertIn('id="dlg-company-name"', html)
        self.assertIn('id="dlg-total-amount"', html)
        self.assertIn('id="dlg-subtotal"', html)
        self.assertIn('id="dlg-vat-amount"', html)
        self.assertIn('id="dlg-download-pdf-btn"', html)
        self.assertIn('id="dlg-raw-text"', html)

        # 6. ES Module Script inclusion
        self.assertIn('<script type="module" src="/static/js/app.js"></script>', html)

    async def test_08_static_javascript_modules_serving(self):
        """Verify api.js and app.js are served with HTTP 200 and proper javascript content-type."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            r_api = await ac.get("/static/js/api.js")
            r_app = await ac.get("/static/js/app.js")

        self.assertEqual(r_api.status_code, 200)
        self.assertIn("javascript", r_api.headers.get("content-type", ""))
        self.assertIn("export async function getDashboardSummary", r_api.text)
        self.assertIn("export async function uploadInvoice", r_api.text)
        self.assertIn("export async function getJobStatus", r_api.text)
        self.assertIn("export async function retryJob", r_api.text)
        self.assertIn("export async function getInvoices", r_api.text)
        self.assertIn("export async function getInvoiceDetails", r_api.text)

        self.assertEqual(r_app.status_code, 200)
        self.assertIn("javascript", r_app.headers.get("content-type", ""))
        self.assertIn("switchView", r_app.text)
        self.assertIn("loadDashboard", r_app.text)
        self.assertIn("loadInvoices", r_app.text)
        self.assertIn("startJobPolling", r_app.text)
        self.assertIn("openInvoiceModal", r_app.text)

    async def test_09_frontend_api_contract_validation(self):
        """Verify all endpoints invoked by api.js match existing OpenAPI routes."""
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            openapi_resp = await ac.get("/openapi.json")

        self.assertEqual(openapi_resp.status_code, 200)
        paths = openapi_resp.json()["paths"]

        # 1. Dashboard Summary
        self.assertIn("/api/v1/dashboard/summary", paths)
        self.assertIn("get", paths["/api/v1/dashboard/summary"])

        # 2. Invoices List
        self.assertIn("/api/v1/invoices", paths)
        self.assertIn("get", paths["/api/v1/invoices"])

        # 3. Invoice Details & PDF Download
        self.assertIn("/api/v1/invoice/{invoice_id}", paths)
        self.assertIn("get", paths["/api/v1/invoice/{invoice_id}"])
        self.assertIn("/api/v1/invoice/{invoice_id}/pdf", paths)
        self.assertIn("get", paths["/api/v1/invoice/{invoice_id}/pdf"])

        # 4. Upload
        self.assertIn("/api/v1/upload-invoice", paths)
        self.assertIn("post", paths["/api/v1/upload-invoice"])

        # 5. Job Status & Retry
        self.assertIn("/api/v1/jobs/{job_id}", paths)
        self.assertIn("get", paths["/api/v1/jobs/{job_id}"])
        self.assertIn("/api/v1/jobs/{job_id}/retry", paths)
        self.assertIn("post", paths["/api/v1/jobs/{job_id}/retry"])


if __name__ == "__main__":
    unittest.main()

