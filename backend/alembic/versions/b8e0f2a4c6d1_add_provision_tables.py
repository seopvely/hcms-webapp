# backend/alembic/versions/b8e0f2a4c6d1_add_provision_tables.py
"""add_provision_tables (고객 온보딩 사이트 생성 run — 맥미니 러너)

Revision ID: b8e0f2a4c6d1
Revises: 0d2357cadcad
Create Date: 2026-10-24 00:00:00

같은 사이트에 진행 중 run 1건만: MySQL/MariaDB 는 부분 UNIQUE 가 없어 생성 컬럼(active_site, STORED)에 UNIQUE.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8e0f2a4c6d1'
down_revision: Union[str, Sequence[str], None] = '0d2357cadcad'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIVE_SITE_EXPR = "CASE WHEN status IN ('queued','running','waiting','answered') THEN site ELSE NULL END"


def upgrade() -> None:
    op.create_table(
        'provision_run',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('onboarding_seq', sa.Integer(), nullable=True),
        sa.Column('mode', sa.String(10), nullable=False),
        sa.Column('target', sa.String(10), nullable=False),
        sa.Column('site', sa.String(253), nullable=False),
        sa.Column('status', sa.String(12), nullable=False),
        sa.Column('active_site', sa.String(253), sa.Computed(ACTIVE_SITE_EXPR, persisted=True), nullable=True),
        sa.Column('preflight_only', sa.Boolean(), nullable=False),
        sa.Column('last_completed_step', sa.Integer(), nullable=False),
        sa.Column('pending_step', sa.Integer(), nullable=True),
        sa.Column('pending_question', sa.Text(), nullable=True),
        sa.Column('pending_options', sa.JSON(), nullable=True),
        sa.Column('pending_answer_rule', sa.String(32), nullable=True),
        sa.Column('pending_answer', sa.String(255), nullable=True),
        sa.Column('pending_output', sa.Text(), nullable=True),
        sa.Column('params', sa.JSON(), nullable=False),
        sa.Column('secret_blob', sa.Text(), nullable=True),
        sa.Column('secrets_expires_at', sa.DateTime(), nullable=True),
        sa.Column('result', sa.JSON(), nullable=True),
        sa.Column('error_code', sa.String(64), nullable=True),
        sa.Column('claimed_at', sa.DateTime(), nullable=True),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('active_site', name='uq_provision_run_active_site'),
    )
    op.create_index('ix_provision_run_onboarding_seq', 'provision_run', ['onboarding_seq'])
    op.create_index('ix_provision_run_status_created', 'provision_run', ['status', 'created_at'])
    op.create_index('ix_provision_run_site_created', 'provision_run', ['site', 'created_at'])
    op.create_table(
        'provision_event',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('run_id', sa.String(36), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('type', sa.String(32), nullable=False),
        sa.Column('step', sa.Integer(), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('run_id', 'seq', name='uq_provision_event_run_seq'),
    )
    op.create_index('ix_provision_event_run_id', 'provision_event', ['run_id'])
    op.create_table(
        'provision_nonce',
        sa.Column('key_id', sa.String(32), nullable=False),
        sa.Column('nonce', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('key_id', 'nonce'),
    )
    op.create_index('ix_provision_nonce_created_at', 'provision_nonce', ['created_at'])


def downgrade() -> None:
    op.drop_index('ix_provision_nonce_created_at', table_name='provision_nonce')
    op.drop_table('provision_nonce')
    op.drop_index('ix_provision_event_run_id', table_name='provision_event')
    op.drop_table('provision_event')
    op.drop_index('ix_provision_run_site_created', table_name='provision_run')
    op.drop_index('ix_provision_run_status_created', table_name='provision_run')
    op.drop_index('ix_provision_run_onboarding_seq', table_name='provision_run')
    op.drop_table('provision_run')
