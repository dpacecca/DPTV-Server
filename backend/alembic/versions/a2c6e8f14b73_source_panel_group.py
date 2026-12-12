"""add source panel_group

Revision ID: a2c6e8f14b73
Revises: f7d3a9b25c61
Create Date: 2026-12-12 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a2c6e8f14b73'
down_revision: Union[str, None] = 'f7d3a9b25c61'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('sources', sa.Column('panel_group', sa.String(length=100), nullable=True))


def downgrade() -> None:
    op.drop_column('sources', 'panel_group')
