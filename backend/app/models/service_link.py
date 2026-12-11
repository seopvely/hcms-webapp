# backend/app/models/service_link.py
"""외부 서비스 개통 연결 (HCMS 소유 테이블, incident-hub JOB-2026-10-24-020).

사이트 1개 = 서비스별 활성 연결 1행. service='wealthreach'(JOB-020), 'createsite'(JOB-2026-10-24-031 — status 는
pending → site_registered → key_issued → key_installed → ssh_ok → customer_linked → invited, 같은 컬럼을 쓰므로 마이그레이션 없음).
run_id 는 처음 연결을 만든 provision_run.id(FK 없음) — WealthReach Idempotency-Key 의 onboarding_id 로 계속 쓴다.
저장하지 않는 것: invite_url(토큰 평문), 이메일 원문(정규화한 값의 sha256 만), 비밀값.

연결 해제(JOB-2026-10-24-025): 행을 지우지 않고 status='unlinked' + unlinked_at/by/reason 을 남긴다(hcms 기록만 분리,
WealthReach 쪽 회사·트래커는 그대로). 해제된 행은 조회·온보딩 단계에서 빠지고 같은 사이트에 새 연결을 만들 수 있어야 하므로
provision_run·onboarding 과 같은 방식으로 활성일 때만 site 를 갖는 생성 컬럼(active_site)에 UNIQUE 를 건다
(MariaDB 에는 부분 UNIQUE 가 없다, NULL 은 여러 개 허용).
"""
from datetime import datetime

from sqlalchemy import CHAR, JSON, Column, Computed, DateTime, Integer, String, UniqueConstraint

from app.db.session import Base

LINK_STATUSES = ("pending", "company_created", "tracker_issued", "invited", "receiving", "error", "unlinked")
CREATESITE_LINK_STATUSES = ("pending", "site_registered", "key_issued", "key_installed", "ssh_ok", "customer_linked",
                            "invited", "error")  # 문서용(컬럼에 CHECK 없음)
UNLINKED = "unlinked"
ACTIVE_SITE_EXPR = "CASE WHEN status <> 'unlinked' THEN site ELSE NULL END"


class ServiceLink(Base):
    __tablename__ = "service_link"
    __table_args__ = (UniqueConstraint("service", "active_site", name="uq_service_link_service_active_site"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    service = Column(String(32), nullable=False)  # 'wealthreach' / 'createsite'
    run_id = Column(CHAR(36), nullable=True, index=True)
    site = Column(String(253), nullable=False)
    status = Column(String(32), nullable=False, default="pending")
    active_site = Column(String(253), Computed(ACTIVE_SITE_EXPR, persisted=True), nullable=True)
    # company_id, workspace_id, property_id, installation_id, invitation_id, public_key, snippet_html,
    # tracker_script_url, invite_sent_at, invite_expires_at — invite_url·이메일은 넣지 않는다
    external_ids = Column(JSON, nullable=False, default=dict)
    params = Column(JSON, nullable=False, default=dict)  # company_name, company_type, plan_mode, plan_code, workspace_name
    invite_email_hash = Column(String(64), nullable=True)
    reissue_attempt = Column(Integer, nullable=False, default=0)
    last_diagnostics = Column(JSON, nullable=True)
    last_error = Column(String(255), nullable=True)  # 오류 코드만(상대 메시지·본문 없음)
    unlinked_at = Column(DateTime, nullable=True)
    unlinked_by = Column(Integer, nullable=True)  # 해제한 직원 id
    unlink_reason = Column(String(200), nullable=True)  # 직원이 쓴 사유(비밀값 금지 — 화면에서 안내)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
