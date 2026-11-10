"""reconcile historical test artifacts and add unique invoice identity indexes

Revision ID: e502_unique_invoice_identity
Revises: d401_add_normalized_columns
Create Date: 2026-11-09 19:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e502_unique_invoice_identity'
down_revision: Union[str, None] = 'd401_add_normalized_columns'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    authorized_ids = [
        '9d1c7133-a902-45f9-aae5-72ee455111d2',
        '61883e9f-fc9c-4865-8d0a-915002d16dff',
        '272c09e2-22c4-4e55-9c50-b41f398da576',
        'ae012e8d-bcad-490c-a53b-8b572746a421',
    ]

    # 1. Assert pre-conditions within the migration transaction
    # Confirm no jobs reference the 4 artifact IDs
    job_check = conn.execute(
        sa.text("SELECT COUNT(*) FROM jobs WHERE invoice_id::text = ANY(:ids)"),
        {"ids": authorized_ids}
    ).scalar()
    if job_check != 0:
        raise RuntimeError(f"Migration aborted: {job_check} jobs still reference authorized artifact IDs!")

    # Confirm canonical invoice exists
    canonical_id = '8c55dcde-e043-443b-9e12-c9f0cf12f583'
    canonical_exists = conn.execute(
        sa.text("SELECT COUNT(*) FROM invoices WHERE id::text = :cid"),
        {"cid": canonical_id}
    ).scalar()
    if canonical_exists != 1:
        raise RuntimeError("Migration aborted: Canonical invoice 8c55dcde-e043-443b-9e12-c9f0cf12f583 not found!")

    # 2. Delete the four authorized historical test artifacts
    deleted_result = conn.execute(
        sa.text("DELETE FROM invoices WHERE id::text = ANY(:ids)"),
        {"ids": authorized_ids}
    )
    if deleted_result.rowcount != 4:
        raise RuntimeError(f"Migration aborted: Expected 4 deleted rows, got {deleted_result.rowcount}")

    # 3. Create Index A: Fiscal Identity
    op.execute(
        """
        CREATE UNIQUE INDEX uq_invoices_vat_invoice
        ON invoices (
            normalized_vat_number,
            normalized_invoice_number
        )
        WHERE normalized_vat_number IS NOT NULL
          AND normalized_invoice_number IS NOT NULL;
        """
    )

    # 4. Create Index B: Company Identity Fallback
    op.execute(
        """
        CREATE UNIQUE INDEX uq_invoices_company_invoice
        ON invoices (
            normalized_company_name,
            normalized_invoice_number
        )
        WHERE normalized_vat_number IS NULL
          AND normalized_company_name IS NOT NULL
          AND normalized_invoice_number IS NOT NULL;
        """
    )


def downgrade() -> None:
    # 1. Drop both partial unique indexes
    op.execute("DROP INDEX IF EXISTS uq_invoices_company_invoice;")
    op.execute("DROP INDEX IF EXISTS uq_invoices_vat_invoice;")

    # 2. Recovery instructions:
    # Dropping the partial unique indexes does NOT automatically restore the 4 historical test artifacts:
    # ('9d1c7133-a902-45f9-aae5-72ee455111d2', '61883e9f-fc9c-4865-8d0a-915002d16dff',
    #  '272c09e2-22c4-4e55-9c50-b41f398da576', 'ae012e8d-bcad-490c-a53b-8b572746a421').
    # To restore these records, import from the audit JSON snapshot located at:
    # backups/stage_5_5_7_20261109_190040/deleted_artifacts_snapshot.json
    # or restore from the full pre-execution database backup:
    # backups/stage_5_5_7_20261109_190040/invoice_db_20261109_190040.dump

