"""hidden company display name and time

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-28 09:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('hidden_companies', schema=None) as batch_op:
        batch_op.add_column(sa.Column('company', sa.String(length=256), nullable=True))
        batch_op.add_column(sa.Column('created_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('hidden_companies', schema=None) as batch_op:
        batch_op.drop_column('created_at')
        batch_op.drop_column('company')
