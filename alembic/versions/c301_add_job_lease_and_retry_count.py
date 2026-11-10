"""add job lease and retry count

Revision ID: c301_add_job_lease_retry_count
Revises: b201_add_invoice_tracking
Create Date: 2026-11-01 12:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c301_add_job_lease_retry_count'
down_revision: Union[str, None] = 'b201_add_invoice_tracking'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('retry_count', sa.Integer(), server_default='0', nullable=False))
    op.add_column('jobs', sa.Column('lease_expires_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column('jobs', 'lease_expires_at')
    op.drop_column('jobs', 'retry_count')

