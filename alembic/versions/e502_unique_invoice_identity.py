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
    canonical_id = '8c55dcde-e043-443b-9e12-c9f0cf12f583'

    # 1. Inspect database state within the migration transaction
    total_invoices = conn.execute(
        sa.text("SELECT COUNT(*) FROM invoices")
    ).scalar()
    artifact_count = conn.execute(
        sa.text("SELECT COUNT(*) FROM invoices WHERE id::text = ANY(:ids)"),
        {"ids": authorized_ids},
    ).scalar()
    canonical_exists = conn.execute(
        sa.text("SELECT COUNT(*) FROM invoices WHERE id::text = :cid"),
        {"cid": canonical_id},
    ).scalar()

    if artifact_count == 0:
        if total_invoices == 0:
            # Fresh, empty database (e.g. new Supabase instance):
            # no historical test artifacts to reconcile; proceed directly to index creation.
            pass
        elif canonical_exists == 1:
            # Previously reconciled historical database (e.g. downgrade followed by re-upgrade):
            # the 4 authorized artifacts were already removed; proceed to recreate unique indexes.
            pass
        else:
            raise RuntimeError(
                f"Migration aborted: Unexpected invoice records found ({total_invoices} row(s)) "
                "without expected historical artifact or canonical state."
            )
    elif artifact_count == len(authorized_ids):
        # Historical database containing all 4 authorized test artifacts:
        # enforce original safety assertions before deleting ONLY the 4 authorized IDs.
        job_check = conn.execute(
            sa.text("SELECT COUNT(*) FROM jobs WHERE invoice_id::text = ANY(:ids)"),
            {"ids": authorized_ids},
        ).scalar()
        if job_check != 0:
            raise RuntimeError(
                f"Migration aborted: {job_check} jobs still reference authorized artifact IDs!"
            )

        if canonical_exists != 1:
            raise RuntimeError(
                "Migration aborted: Canonical invoice 8c55dcde-e043-443b-9e12-c9f0cf12f583 not found!"
            )

        # Delete exclusively the four authorized historical test artifacts
        deleted_result = conn.execute(
            sa.text("DELETE FROM invoices WHERE id::text = ANY(:ids)"),
            {"ids": authorized_ids},
        )
        if deleted_result.rowcount != len(authorized_ids):
            raise RuntimeError(
                f"Migration aborted: Expected 4 deleted rows, got {deleted_result.rowcount}"
            )
    else:
        raise RuntimeError(
            f"Migration aborted: Partial historical artifacts detected "
            f"({artifact_count}/{len(authorized_ids)} authorized IDs present)."
        )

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
