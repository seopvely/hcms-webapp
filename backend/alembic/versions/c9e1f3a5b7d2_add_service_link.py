# backend/alembic/versions/c9e1f3a5b7d2_add_service_link.py
"""add_service_link (외부 서비스 개통 연결 — WealthReach 회사·트래커·초대·수신 확인)

Revision ID: c9e1f3a5b7d2
Revises: b8e0f2a4c6d1
Create Date: 2026-10-24 12:00:00

incident-hub JOB-2026-10-24-020. invite_url·이메일 원문은 저장하지 않는다(invite_email_hash 만).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c9e1f3a5b7d2'
down_revision: Union[str, Sequence[str], None] = 'b8e0f2a4c6d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'service_link',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('service', sa.String(32), nullable=False),
        sa.Column('run_id', sa.CHAR(36), nullable=True),
        sa.Column('site', sa.String(253), nullable=False),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('external_ids', sa.JSON(), nullable=False),
        sa.Column('params', sa.JSON(), nullable=False),
        sa.Column('invite_email_hash', sa.String(64), nullable=True),
        sa.Column('reissue_attempt', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('last_diagnostics', sa.JSON(), nullable=True),
        sa.Column('last_error', sa.String(255), nullable=True),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('service', 'site', name='uq_service_link_service_site'),
    )
    op.create_index('ix_service_link_run_id', 'service_link', ['run_id'])


def downgrade() -> None:
    op.drop_index('ix_service_link_run_id', table_name='service_link')
    op.drop_table('service_link')
