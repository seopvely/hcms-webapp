"""estimate_item_free (견적 항목 무상 표시 — estimate_item 이 Django 소유라 hcms 별도 테이블, FK 없음)

Revision ID: c6dea81b766b
Revises: e2b4d6f8a0c3
Create Date: 2026-11-03 18:01:46.954020

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c6dea81b766b'
down_revision: Union[str, Sequence[str], None] = 'e2b4d6f8a0c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'estimate_item_free',
        sa.Column('item_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('item_id'),
    )


def downgrade() -> None:
    op.drop_table('estimate_item_free')
