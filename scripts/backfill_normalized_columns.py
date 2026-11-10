#!/usr/bin/env python3
"""
=============================================================================
InvoiceSystem — Historical Normalized Data Backfill Script
Stage 5.5.5: Populate Normalized Identity Columns
=============================================================================
This script safely populates:
- normalized_company_name
- normalized_vat_number
- normalized_invoice_number

for the 17 existing invoices using the pure normalization service.

SAFETY GUARANTEES:
- Transactional execution: All 17 rows updated in a single atomic transaction.
- Preserves all original invoice data (amounts, dates, OCR text, filenames).
- Invoices without invoice numbers retain normalized_invoice_number = NULL.
- Automatic rollback on any discrepancy or error.
=============================================================================
"""

import os
import sys
import psycopg

# Add workspace root to sys.path
WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, WORKSPACE_ROOT)

from src.config import settings
from src.services.deduplication_service import compute_normalized_identity


def run_backfill() -> None:
    db_url = settings.SYNC_DATABASE_URL.replace("postgresql+psycopg://", "postgresql://")
    print(f"Connecting to database: {db_url}")

    conn = psycopg.connect(db_url)

    with conn.transaction():
        cur = conn.cursor()

        # 1. Preconditions verification
        cur.execute("SELECT version_num FROM alembic_version;")
        alembic_ver = cur.fetchone()[0]
        if alembic_ver != "d401_add_normalized_columns":
            raise RuntimeError(f"Expected alembic revision d401_add_normalized_columns, got {alembic_ver}")

        cur.execute("SELECT COUNT(*) FROM invoices;")
        inv_count = cur.fetchone()[0]
        if inv_count != 17:
            raise RuntimeError(f"Expected 17 invoices, got {inv_count}")

        cur.execute("SELECT COUNT(*) FROM jobs;")
        job_count = cur.fetchone()[0]
        if job_count != 4:
            raise RuntimeError(f"Expected 4 jobs, got {job_count}")

        # 2. Fetch all 17 invoices
        cur.execute("""
            SELECT id, company_name, vat_number, invoice_number,
                   total_amount, currency, original_filename, stored_filename
            FROM invoices
            ORDER BY created_at ASC;
        """)
        invoices = cur.fetchall()

        print(f"Beginning backfill for {len(invoices)} invoices...")
        updated_count = 0

        for inv in invoices:
            inv_id, comp, vat, inv_num, total, curr, orig_fn, stored_fn = inv

            identity = compute_normalized_identity(
                company_name=comp,
                vat_number=vat,
                invoice_number=inv_num,
            )

            cur.execute("""
                UPDATE invoices
                SET normalized_company_name = %s,
                    normalized_vat_number = %s,
                    normalized_invoice_number = %s
                WHERE id = %s;
            """, (
                identity.company_name,
                identity.vat_number,
                identity.invoice_number,
                inv_id,
            ))
            updated_count += cur.rowcount

        if updated_count != 17:
            raise RuntimeError(f"Expected 17 updates, performed {updated_count}")
        print(f"Successfully updated all {updated_count} invoice records.")

        # 3. Post-backfill validations inside transaction
        cur.execute("SELECT COUNT(*) FROM invoices;")
        if cur.fetchone()[0] != 17:
            raise RuntimeError("Invoice count changed!")

        cur.execute("SELECT COUNT(*) FROM jobs;")
        if cur.fetchone()[0] != 4:
            raise RuntimeError("Job count changed!")

        cur.execute("""
            SELECT 
                COUNT(*) AS total,
                COUNT(normalized_company_name) AS norm_company_count,
                COUNT(normalized_vat_number) AS norm_vat_count,
                COUNT(normalized_invoice_number) AS norm_inv_count
            FROM invoices;
        """)
        total, norm_comp_cnt, norm_vat_cnt, norm_inv_cnt = cur.fetchone()

        print("Verification inside transaction:")
        print(f"  Total Invoices:                     {total}")
        print(f"  Normalized Company Name Populated:  {norm_comp_cnt} / 17")
        print(f"  Normalized VAT Number Populated:    {norm_vat_cnt} / 17")
        print(f"  Normalized Invoice Number Populated:{norm_inv_cnt} / 17")
        print(f"  Unnumbered Invoices (NULL Inv#):    {total - norm_inv_cnt} / 17")

        if norm_comp_cnt != 17:
            raise RuntimeError(f"Expected 17 normalized_company_name values, got {norm_comp_cnt}")
        if norm_inv_cnt != 11:
            raise RuntimeError(f"Expected 11 normalized_invoice_number values, got {norm_inv_cnt}")
        if (total - norm_inv_cnt) != 6:
            raise RuntimeError(f"Expected 6 unnumbered invoices, got {total - norm_inv_cnt}")

    print("Transaction successfully committed! Backfill complete.")


if __name__ == "__main__":
    run_backfill()

