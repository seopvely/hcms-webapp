# backend/alembic/versions/d1a3c5e7f9b2_add_onboarding.py
"""add_onboarding (고객 온보딩 체크리스트 — 사이트당 1건, manual 단계 처리 기록)

Revision ID: d1a3c5e7f9b2
Revises: c9e1f3a5b7d2
Create Date: 2026-10-24 18:00:00

incident-hub JOB-2026-10-24-022. auto 단계는 저장하지 않는다(읽을 때 계산). 비밀번호·초대 링크·토큰 컬럼 없음.
진행 중 온보딩은 사이트당 1건: provision_run 과 같이 생성 컬럼(active_site, STORED)에 UNIQUE.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd1a3c5e7f9b2'
down_revision: Union[str, Sequence[str], None] = 'c9e1f3a5b7d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIVE_SITE_EXPR = "CASE WHEN status <> 'cancelled' THEN site_name ELSE NULL END"


def upgrade() -> None:
    op.create_table(
        'onboarding',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('contract_seq', sa.Integer(), nullable=True),
        sa.Column('site_name', sa.String(253), nullable=True),
        sa.Column('hosting', sa.String(1), nullable=True),
        sa.Column('db_type', sa.String(16), nullable=True),
        sa.Column('ext_db', sa.JSON(), nullable=True),
        sa.Column('memo', sa.Text(), nullable=True),
        sa.Column('provision_run_id', sa.String(36), nullable=True),
        sa.Column('status', sa.String(12), nullable=False),
        sa.Column('active_site', sa.String(253), sa.Computed(ACTIVE_SITE_EXPR, persisted=True), nullable=True),
        sa.Column('cancel_reason', sa.String(255), nullable=True),
        sa.Column('cancelled_at', sa.DateTime(), nullable=True),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('contract_seq', name='uq_onboarding_contract_seq'),
        sa.UniqueConstraint('provision_run_id', name='uq_onboarding_provision_run_id'),
        sa.UniqueConstraint('active_site', name='uq_onboarding_active_site'),
    )
    op.create_index('ix_onboarding_company_id', 'onboarding', ['company_id'])
    op.create_index('ix_onboarding_status_created', 'onboarding', ['status', 'created_at'])
    op.create_table(
        'onboarding_step',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('onboarding_id', sa.Integer(), nullable=False),
        sa.Column('step_no', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(10), nullable=False),
        sa.Column('note', sa.String(500), nullable=True),
        sa.Column('done_by', sa.Integer(), nullable=True),
        sa.Column('done_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('onboarding_id', 'step_no', name='uq_onboarding_step_no'),
    )


def downgrade() -> None:
    op.drop_table('onboarding_step')
    op.drop_index('ix_onboarding_status_created', table_name='onboarding')
    op.drop_index('ix_onboarding_company_id', table_name='onboarding')
    op.drop_table('onboarding')
