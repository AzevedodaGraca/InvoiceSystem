"""add nullable normalized columns to invoices

Revision ID: d401_add_normalized_columns
Revises: c301_add_job_lease_retry_count
Create Date: 2026-11-08 23:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd401_add_normalized_columns'
down_revision: Union[str, None] = 'c301_add_job_lease_retry_count'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add exactly three nullable columns to invoices for deduplication
    op.add_column('invoices', sa.Column('normalized_company_name', sa.String(length=255), nullable=True))
    op.add_column('invoices', sa.Column('normalized_vat_number', sa.String(length=50), nullable=True))
    op.add_column('invoices', sa.Column('normalized_invoice_number', sa.String(length=100), nullable=True))


def downgrade() -> None:
    # Remove the three normalized columns in reverse order
    op.drop_column('invoices', 'normalized_invoice_number')
    op.drop_column('invoices', 'normalized_vat_number')
    op.drop_column('invoices', 'normalized_company_name')

