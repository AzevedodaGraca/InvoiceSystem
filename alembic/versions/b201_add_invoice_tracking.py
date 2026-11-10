"""add invoice number and file tracking

Revision ID: b201_add_invoice_tracking
Revises: afc8b975b79d
Create Date: 2026-10-24 21:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b201_add_invoice_tracking'
down_revision: Union[str, None] = 'afc8b975b79d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('invoices', sa.Column('invoice_number', sa.String(length=100), nullable=True))
    op.add_column('invoices', sa.Column('original_filename', sa.String(length=255), nullable=True))
    op.add_column('invoices', sa.Column('stored_filename', sa.String(length=255), nullable=True))
    op.add_column('invoices', sa.Column('file_hash', sa.String(length=64), nullable=True))
    op.create_index(op.f('ix_invoices_file_hash'), 'invoices', ['file_hash'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_invoices_file_hash'), table_name='invoices')
    op.drop_column('invoices', 'file_hash')
    op.drop_column('invoices', 'stored_filename')
    op.drop_column('invoices', 'original_filename')
    op.drop_column('invoices', 'invoice_number')
