# backend/app/models/provision.py
"""고객 사이트 생성 run (HCMS 소유 테이블, incident-hub 설계서 2026-10-24-hcms-onboarding-design §7-3).

provision_run 1건 = 맥미니 러너가 실행하는 claude 세션 1개(id = session id).
onboarding 테이블이 아직 없어 onboarding_seq 는 FK 없는 선택 값이다.
같은 사이트에 진행 중(queued/running/waiting/answered) run 은 1건만 — MySQL/MariaDB 에는 부분 UNIQUE 가 없어서
진행 중일 때만 site 를 갖는 생성 컬럼(active_site)에 UNIQUE 를 건다(NULL 은 여러 개 허용).
"""
from datetime import datetime

from sqlalchemy import (JSON, BigInteger, Boolean, Column, Computed, DateTime, Index, Integer, String, Text,
                        UniqueConstraint)

from app.db.session import Base

ACTIVE_STATUSES = ("queued", "running", "waiting", "answered")
ACTIVE_SITE_EXPR = "CASE WHEN status IN ('queued','running','waiting','answered') THEN site ELSE NULL END"


class ProvisionRun(Base):
    __tablename__ = "provision_run"
    __table_args__ = (
        UniqueConstraint("active_site", name="uq_provision_run_active_site"),
        Index("ix_provision_run_status_created", "status", "created_at"),
        Index("ix_provision_run_site_created", "site", "created_at"),
    )

    id = Column(String(36), primary_key=True)  # uuid 소문자 = claude --session-id
    onboarding_seq = Column(Integer, nullable=True, index=True)
    mode = Column(String(10), nullable=False)  # create / import
    target = Column(String(10), nullable=False)  # internal / external
    site = Column(String(253), nullable=False)
    status = Column(String(12), nullable=False, default="queued")
    active_site = Column(String(253), Computed(ACTIVE_SITE_EXPR, persisted=True), nullable=True)
    preflight_only = Column(Boolean, nullable=False, default=False)
    last_completed_step = Column(Integer, nullable=False, default=-1)
    pending_step = Column(Integer, nullable=True)
    pending_question = Column(Text, nullable=True)
    pending_options = Column(JSON, nullable=True)
    pending_answer_rule = Column(String(32), nullable=True)
    pending_answer = Column(String(255), nullable=True)  # 검증을 통과한 값만
    pending_output = Column(Text, nullable=True)  # 출력 꼬리 4000자
    params = Column(JSON, nullable=False)  # 비밀값 없음
    secret_blob = Column(Text, nullable=True)  # 러너 공개키로 암호화한 base64 — 평문은 저장하지 않는다
    secrets_expires_at = Column(DateTime, nullable=True)
    result = Column(JSON, nullable=True)
    error_code = Column(String(64), nullable=True)
    claimed_at = Column(DateTime, nullable=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)


class ProvisionEvent(Base):
    """러너가 보낸 단계 기록. SSE 재생용 — (run_id, seq) 가 같으면 중복으로 보고 무시한다."""
    __tablename__ = "provision_event"
    __table_args__ = (UniqueConstraint("run_id", "seq", name="uq_provision_event_run_seq"),)

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    run_id = Column(String(36), nullable=False, index=True)
    seq = Column(Integer, nullable=False)
    type = Column(String(32), nullable=False)
    step = Column(Integer, nullable=False, default=0)
    payload = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class ProvisionNonce(Base):
    """러너 요청 nonce — 10분 안 재사용을 막는다. 10분 지난 행은 요청 때마다 지운다."""
    __tablename__ = "provision_nonce"

    key_id = Column(String(32), primary_key=True)
    nonce = Column(String(64), primary_key=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now, index=True)
