"""고객 온보딩 체크리스트 (HCMS 소유 테이블, incident-hub JOB-2026-10-24-022 · 설계서 Phase 2).

onboarding 1건 = 고객 사이트 1개. 14단계 체크리스트는 services/onboarding.STEP_DEFS 에 있고
auto 단계(계약·담당자·사이트 run·WealthReach 연결)는 읽을 때마다 기존 테이블에서 계산한다 — 여기에 복사하지 않는다.
onboarding_step 에는 직원이 직접 처리한 manual 단계 상태(done/skipped)만 남긴다.
저장하지 않는 것: 비밀번호(외부 DB 포함)·초대 링크·토큰 — ext_db 는 host/port/name/user 만.
진행 중(취소 아님) 온보딩은 사이트당 1건 — provision_run 과 같은 방식으로 생성 컬럼(active_site)에 UNIQUE 를 건다.
"""
from datetime import datetime

from sqlalchemy import JSON, Column, Computed, DateTime, Index, Integer, String, Text, UniqueConstraint

from app.db.session import Base

ONBOARDING_STATUSES = ("draft", "in_progress", "cancelled")  # 저장 값 — done 은 읽을 때 계산
ACTIVE_SITE_EXPR = "CASE WHEN status <> 'cancelled' THEN site_name ELSE NULL END"


class Onboarding(Base):
    __tablename__ = "onboarding"
    __table_args__ = (
        UniqueConstraint("contract_seq", name="uq_onboarding_contract_seq"),
        UniqueConstraint("provision_run_id", name="uq_onboarding_provision_run_id"),
        UniqueConstraint("active_site", name="uq_onboarding_active_site"),
        Index("ix_onboarding_status_created", "status", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, nullable=False, index=True)  # company.seq (pacms 테이블이라 FK 없음)
    contract_seq = Column(Integer, nullable=True)  # estimate_contract.seq — 초안 job 이 계약당 1건만 만든다
    site_name = Column(String(253), nullable=True)  # 초안은 비어 있을 수 있다
    hosting = Column(String(1), nullable=True)  # I 내부 / E 외부
    db_type = Column(String(16), nullable=True)  # postgresql / mysql / none
    ext_db = Column(JSON, nullable=True)  # {host, port, name, user} — 비밀번호 없음
    memo = Column(Text, nullable=True)
    provision_run_id = Column(String(36), nullable=True)  # provision_run.id (FK 없음, run.onboarding_seq 와 짝)
    status = Column(String(12), nullable=False, default="in_progress")
    active_site = Column(String(253), Computed(ACTIVE_SITE_EXPR, persisted=True), nullable=True)
    cancel_reason = Column(String(255), nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    created_by = Column(Integer, nullable=True)  # 초안 job 이 만들면 NULL
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)


class OnboardingStep(Base):
    """manual 단계 처리 기록. 행이 없으면 todo — 다시 열기(reopen)는 행을 지운다."""
    __tablename__ = "onboarding_step"
    __table_args__ = (UniqueConstraint("onboarding_id", "step_no", name="uq_onboarding_step_no"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    onboarding_id = Column(Integer, nullable=False)
    step_no = Column(Integer, nullable=False)
    status = Column(String(10), nullable=False)  # done / skipped
    note = Column(String(500), nullable=True)
    done_by = Column(Integer, nullable=True)
    done_at = Column(DateTime, nullable=True)
