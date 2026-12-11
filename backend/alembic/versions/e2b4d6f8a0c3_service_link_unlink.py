# backend/alembic/versions/e2b4d6f8a0c3_service_link_unlink.py
"""service_link_unlink (WealthReach 연결 해제 — 행은 남기고 status='unlinked' + 해제 기록, 활성 행만 UNIQUE)

Revision ID: e2b4d6f8a0c3
Revises: d1a3c5e7f9b2
Create Date: 2026-10-24 21:00:00

incident-hub JOB-2026-10-24-025. 해제는 hcms 기록만 분리한다(WealthReach 호출 없음).
UNIQUE(service, site) → UNIQUE(service, active_site): active_site 는 status <> 'unlinked' 일 때만 site 인 생성 컬럼(STORED).
기존 행은 모두 활성(active_site = site)이고 이미 (service, site) 가 유일하므로 새 UNIQUE 를 먼저 걸어도 충돌하지 않는다.
downgrade 는 같은 사이트에 해제된 행이 남아 있으면 옛 UNIQUE 를 다시 걸 수 없다 — 그 행을 먼저 정리해야 한다.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e2b4d6f8a0c3'
down_revision: Union[str, Sequence[str], None] = 'd1a3c5e7f9b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIVE_SITE_EXPR = "CASE WHEN status <> 'unlinked' THEN site ELSE NULL END"


def upgrade() -> None:
    op.add_column('service_link', sa.Column('unlinked_at', sa.DateTime(), nullable=True))
    op.add_column('service_link', sa.Column('unlinked_by', sa.Integer(), nullable=True))
    op.add_column('service_link', sa.Column('unlink_reason', sa.String(200), nullable=True))
    op.add_column('service_link', sa.Column('active_site', sa.String(253),
                                            sa.Computed(ACTIVE_SITE_EXPR, persisted=True), nullable=True))
    op.create_unique_constraint('uq_service_link_service_active_site', 'service_link', ['service', 'active_site'])
    op.drop_constraint('uq_service_link_service_site', 'service_link', type_='unique')


def downgrade() -> None:
    op.create_unique_constraint('uq_service_link_service_site', 'service_link', ['service', 'site'])
    op.drop_constraint('uq_service_link_service_active_site', 'service_link', type_='unique')
    op.drop_column('service_link', 'active_site')
    op.drop_column('service_link', 'unlink_reason')
    op.drop_column('service_link', 'unlinked_by')
    op.drop_column('service_link', 'unlinked_at')
