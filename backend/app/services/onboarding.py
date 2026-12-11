"""고객 온보딩 체크리스트 (incident-hub JOB-2026-10-24-022, 설계서 Phase 2).

온보딩 1건 = 고객 사이트 1개. 14단계는 이미 있는 기능(계약·담당자·사이트 run·WealthReach 연결)으로 이어 준다.
- auto    : 기존 테이블에서 읽을 때마다 계산한다(onboarding_step 에 복사하지 않는다).
- manual  : 직원이 완료/건너뜀 처리(메모 선택) — onboarding_step 에 행 1개.
- pending : 연동 기능이 아직 없어 '준비 중'으로만 보여 준다(처리 불가).
전체 상태: draft / in_progress / cancelled 는 저장하고, done 은 처리할 단계가 모두 완료·건너뜀이면 읽을 때 계산한다.
이 모듈은 외부 서비스를 부르지 않는다 — createsite·TI 연동은 각 연결 서비스(아래)가 하고, 여기서는 그 기록만 읽는다.
createsite 연동(JOB-2026-10-24-031): CREATESITE_PROVISION_ENABLED 가 켜지면 5·6·7단계는 사이트 run 의 createsite 연결
(service_link service='createsite')에서 계산하는 auto 가 된다(5=사이트 등록, 6=SSH 확인 통과, 7=비밀번호 설정 메일).
꺼져 있으면 예전과 같다(5·6 manual, 7 준비 중). 10단계는 createsite 가 트래커를 반영(pushed)했으면 자동 완료로 보인다.
켜기 전에 직원이 5·6 을 직접 완료·건너뛰기한 기록은 그대로 우선한다(되돌리기 가능). createsite API 로 사이트를 등록하기
전(연결에 site_id 없음)에는 5·6·7 을 직접 완료 처리할 수도 있다(createsite 에 손으로 만든 사이트는 API 로 다시 못 만든다).
외부 사이트: 러너가 run 결과에 host key 형식을 남기면(JOB-2026-11-05-022) 5·7 은 내부와 같이 계산한다. 형식이 없는 예전 run 은
5·7 준비 중(세지 않음). 6(SSH 키 설치)은 맥미니가 아는 외부 서버(alias)면 내부와 같이 계산하고(JOB-2026-11-05-023),
직접 입력한 서버면 준비 중이다.
TI 연동(JOB-2026-10-25-009): CRAWLING_PROVISION_ENABLED 가 켜지면 11단계는 사이트 run 의 TI 연결(service_link
service='crawling')에서 계산하는 auto 가 된다(tenant_id·user_id 가 있으면 완료). 꺼져 있으면 예전처럼 준비 중이다.
13단계(안내 메일) hint 에 TI 비밀번호 설정 메일 상태를 덧붙인다.
통합 안내 메일(JOB-2026-10-26-003, services/onboarding_welcome): ONBOARDING_WELCOME_MAIL_ENABLED 가 켜지면 13단계에서
hcms 고객 포털·WealthReach·TI 링크를 메일 1통으로 보내고, 성공하면 13단계를 done 으로 남긴다(note 가 WELCOME_NOTE_PREFIX 로
시작 — 링크 없음). 13단계는 그대로 manual 이라 직원이 직접 완료·되돌리기도 할 수 있다.
"""
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.company import Company
from app.models.customer import CustomAuthUser, Estimate, EstimateContract
from app.models.manager import Manager
from app.models.onboarding import Onboarding, OnboardingStep
from app.models.provision import ProvisionRun
from app.models.service_link import ServiceLink
from app.services import crawling_link as tl
from app.services import createsite_link as cl
from app.services import notify
from app.services import provision_runs as pr
from app.services import wealthreach_link as wl

# (번호, 키, 이름, 종류)
STEP_DEFS: list[tuple[int, str, str, str]] = [
    (1, "site_info", "사이트 정보 등록", "auto"),
    (2, "contact", "담당자 등록(초대 안 보냄)", "auto"),
    (3, "conn_test", "접속 확인(외부만)", "auto"),
    (4, "site_run", "사이트 준비(생성/가져오기)", "auto"),
    (5, "cs_site", "createsite 사이트 등록", "manual"),  # createsite C3 전까지
    (6, "cs_ssh", "createsite SSH 키 등록", "manual"),
    (7, "cs_customer", "createsite 고객 계정", "pending"),  # createsite C1 배포 전
    (8, "wr_company", "WealthReach 회사", "auto"),
    (9, "wr_tracker", "추적 스크립트 발급", "auto"),
    (10, "wr_install", "추적 스크립트 설치", "manual"),
    (11, "ti_tenant", "TI 테넌트·사용자", "pending"),  # CRAWLING_PROVISION_ENABLED 면 auto(step_kind)
    (12, "privacy", "개인정보처리방침 반영", "manual"),
    (13, "welcome", "안내 메일(초대)", "manual"),  # WealthReach 초대 상태는 hint 로만
    (14, "receiving", "수신 확인", "auto"),
]
STEP_BY_NO = {d[0]: d for d in STEP_DEFS}
STEP_STATUSES = ("todo", "in_progress", "waiting", "done", "error", "skipped", "not_applicable", "pending")
FINISHED = ("done", "skipped")
NOT_COUNTED = ("pending", "not_applicable")

# provision_run.status → 단계 상태(queued 는 러너가 아직 안 가져간 상태라 todo)
RUN_STEP_STATUS = {"queued": "todo", "running": "in_progress", "answered": "in_progress", "waiting": "waiting",
                   "done": "done", "error": "error", "cancelled": "todo"}
HOSTING_LABELS = {"I": "내부", "E": "외부"}
DRAFT_CONTRACT_STATUSES = ("4", "6")  # 서명완료(갑) / 쌍방서명완료
DRAFT_LOOKBACK = timedelta(days=30)  # 기능을 켠 날 예전 계약 전부가 초안·알림으로 쏟아지지 않게
NOTE_MAX = 500
MEMO_MAX = 2000
CS_AUTO_KEYS = ("cs_site", "cs_ssh", "cs_customer")  # createsite 연동이 켜지면 auto
TI_AUTO_KEY = "ti_tenant"  # TI 연동이 켜지면 auto
WELCOME_STEP_NO = 13
WELCOME_NOTE_PREFIX = "통합 안내 메일 발송"  # onboarding_welcome 이 남기는 13단계 note 머리(이걸로 통합 발송 기록을 알아본다)


def step_kind(d: tuple[int, str, str, str]) -> str:
    """단계 종류 — createsite 연동이 켜져 있으면 5·6·7, TI 연동이 켜져 있으면 11 은 연결 상태에서 계산한다."""
    if d[1] in CS_AUTO_KEYS and settings.CREATESITE_PROVISION_ENABLED:
        return "auto"
    if d[1] == TI_AUTO_KEY and settings.CRAWLING_PROVISION_ENABLED:
        return "auto"
    return d[3]


# ── 입력 검증 ───────────────────────────────────────────────────────────

class _In(BaseModel):
    model_config = ConfigDict(extra="ignore")


def _check_site(v: str | None) -> str | None:
    return None if v is None else pr._check(pr.SITE_RE, v, "사이트명")


class CreateIn(_In):
    company_id: int = Field(ge=1)
    contract_seq: int | None = Field(None, ge=1)
    site_name: str
    hosting: Literal["I", "E"]
    db_type: Literal["postgresql", "mysql", "none"]
    ext_db: pr.DbConnIn | None = None  # host/port/name/user 만(비밀번호 등 다른 키는 버린다)
    memo: str | None = Field(None, max_length=MEMO_MAX)

    @field_validator("site_name")
    @classmethod
    def check_site(cls, v: str) -> str:
        return _check_site(v)


class PatchIn(_In):
    contract_seq: int | None = Field(None, ge=1)
    site_name: str | None = None
    hosting: Literal["I", "E"] | None = None
    db_type: Literal["postgresql", "mysql", "none"] | None = None
    ext_db: pr.DbConnIn | None = None
    memo: str | None = Field(None, max_length=MEMO_MAX)

    @field_validator("site_name")
    @classmethod
    def check_site(cls, v: str | None) -> str | None:
        return _check_site(v)


class NoteIn(_In):
    note: str | None = Field(None, max_length=NOTE_MAX)


class LinkRunIn(_In):
    run_id: str


class CancelIn(_In):
    reason: str | None = Field(None, max_length=255)


def parse(model: type[BaseModel], body: Any):
    """입력값을 되돌려 주지 않는 422(위치·사유만)."""
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="JSON 객체가 필요합니다.")
    try:
        return model.model_validate(body)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=pr._validation_message(e)) from None


def require_enabled() -> None:
    if not settings.ONBOARDING_ENABLED:
        raise HTTPException(status_code=409, detail="고객 온보딩 기능이 꺼져 있습니다(disabled: ONBOARDING_ENABLED).")


# ── 조회 도우미 ─────────────────────────────────────────────────────────

def get(db: Session, onboarding_id: int, lock: bool = False) -> Onboarding:
    q = db.query(Onboarding).filter(Onboarding.id == onboarding_id)
    if lock:
        q = q.with_for_update()
    ob = q.first()
    if ob is None:
        raise HTTPException(status_code=404, detail="온보딩을 찾을 수 없습니다.")
    return ob


def contract_company_id(db: Session, c: EstimateContract) -> int | None:
    """계약서 업체 — 비어 있으면 견적 업체(managed/contracts._company_id 와 같은 규칙)."""
    if c.company_id:
        return c.company_id
    e = db.query(Estimate.company_id).filter(Estimate.seq == c.estimate_id).first() if c.estimate_id else None
    return e[0] if e else None


def _require_open(ob: Onboarding) -> None:
    if ob.status == "cancelled":
        raise HTTPException(status_code=409, detail="취소된 온보딩입니다.")


def _touch(ob: Onboarding, now: datetime) -> None:
    if ob.status == "draft":
        ob.status = "in_progress"  # 직원이 손대면 초안에서 진행 중으로
    ob.updated_at = now


def _check_site_free(db: Session, site: str, exclude_id: int | None = None) -> None:
    q = db.query(Onboarding.id).filter(Onboarding.site_name == site, Onboarding.status != "cancelled")
    if exclude_id:
        q = q.filter(Onboarding.id != exclude_id)
    other = q.first()
    if other is not None:
        raise HTTPException(status_code=409, detail=f"이 사이트의 온보딩이 이미 있습니다(#{other[0]}).")


def _check_contract(db: Session, contract_seq: int, company_id: int, exclude_id: int | None = None) -> None:
    c = db.query(EstimateContract).filter(EstimateContract.seq == contract_seq).first()
    if c is None:
        raise HTTPException(status_code=404, detail="계약서를 찾을 수 없습니다.")
    if contract_company_id(db, c) not in (None, company_id):
        raise HTTPException(status_code=422, detail="계약서 업체와 온보딩 업체가 다릅니다.")
    q = db.query(Onboarding.id).filter(Onboarding.contract_seq == contract_seq)
    if exclude_id:
        q = q.filter(Onboarding.id != exclude_id)
    other = q.first()
    if other is not None:
        raise HTTPException(status_code=409, detail=f"이 계약서의 온보딩이 이미 있습니다(#{other[0]}).")


def _check_ext_db(hosting: str | None, db_type: str | None, ext_db) -> None:
    if ext_db is not None and hosting != "E":
        raise HTTPException(status_code=422, detail="내부 서버에는 ext_db 를 쓰지 않습니다.")
    if ext_db is not None and db_type == "none":
        raise HTTPException(status_code=422, detail="DB 없음(none)에는 ext_db 를 쓰지 않습니다.")


def _flush(db: Session) -> None:
    """UNIQUE(사이트·계약서·run) 경합은 409 — 사전 확인을 지나쳐 동시에 들어온 경우."""
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="같은 사이트·계약서·run 의 온보딩이 이미 있습니다.") from None


# ── 직원 동작 ───────────────────────────────────────────────────────────

def create(db: Session, staff_id: int | None, body: Any, now: datetime | None = None) -> Onboarding:
    require_enabled()
    now = now or datetime.now()
    req = parse(CreateIn, body)
    if db.query(Company.seq).filter(Company.seq == req.company_id).first() is None:
        raise HTTPException(status_code=404, detail="업체를 찾을 수 없습니다.")
    _check_ext_db(req.hosting, req.db_type, req.ext_db)
    if req.contract_seq is not None:
        _check_contract(db, req.contract_seq, req.company_id)
    _check_site_free(db, req.site_name)
    ob = Onboarding(
        company_id=req.company_id, contract_seq=req.contract_seq, site_name=req.site_name, hosting=req.hosting,
        db_type=req.db_type, ext_db=req.ext_db.model_dump() if req.ext_db is not None else None,
        memo=(req.memo or None), status="in_progress", created_by=staff_id, created_at=now, updated_at=now,
    )
    db.add(ob)
    _flush(db)
    return ob


def update(db: Session, onboarding_id: int, body: Any, now: datetime | None = None) -> tuple[Onboarding, list[str]]:
    """보낸 필드만 바꾼다(company_id 는 바꾸지 않는다). 돌려주는 두 번째 값은 바뀐 필드 이름(감사 로그용)."""
    require_enabled()
    now = now or datetime.now()
    req = parse(PatchIn, body)
    ob = get(db, onboarding_id, lock=True)
    _require_open(ob)
    sent = req.model_fields_set
    for name in ("site_name", "hosting", "db_type"):
        if name in sent and getattr(req, name) is None:
            raise HTTPException(status_code=422, detail=f"{name} 는 비울 수 없습니다.")
    if "site_name" in sent and req.site_name != ob.site_name:
        if ob.provision_run_id:
            run_site = db.query(ProvisionRun.site).filter(ProvisionRun.id == ob.provision_run_id).scalar()
            if run_site and run_site != req.site_name:
                raise HTTPException(status_code=422, detail="연결된 사이트 run 과 사이트명이 다릅니다.")
        _check_site_free(db, req.site_name, exclude_id=ob.id)
    if "hosting" in sent and req.hosting != ob.hosting and ob.provision_run_id:
        run_target = db.query(ProvisionRun.target).filter(ProvisionRun.id == ob.provision_run_id).scalar()
        if run_target and _run_hosting(run_target) != req.hosting:
            raise HTTPException(status_code=422, detail="연결된 사이트 run 과 호스팅(내부/외부)이 다릅니다.")
    if "contract_seq" in sent and req.contract_seq != ob.contract_seq:
        # 초안 job 은 '계약서 → 온보딩' 연결로 이미 처리한 계약인지 본다 — 떼거나 바꾸면 그 계약 초안·알림이 또 생긴다
        if ob.contract_seq is not None:
            raise HTTPException(status_code=409, detail="연결된 계약서는 바꾸거나 뗄 수 없습니다(잘못 연결했으면 취소 후 새로 만드세요).")
        _check_contract(db, req.contract_seq, ob.company_id, exclude_id=ob.id)

    hosting = req.hosting if "hosting" in sent else ob.hosting
    db_type = req.db_type if "db_type" in sent else ob.db_type
    if "ext_db" in sent:
        _check_ext_db(hosting, db_type, req.ext_db)
        ext_db = req.ext_db.model_dump() if req.ext_db is not None else None
    else:
        # 내부로 바꾸거나 DB 없음으로 바꾸면 남은 외부 DB 접속 정보는 지운다
        ext_db = ob.ext_db if hosting == "E" and db_type != "none" else None

    changed = []
    values = {"contract_seq": req.contract_seq, "site_name": req.site_name, "hosting": hosting, "db_type": db_type,
              "memo": (req.memo or None)}
    for name, value in values.items():
        if (name in sent or name in ("hosting", "db_type")) and getattr(ob, name) != value:
            setattr(ob, name, value)
            changed.append(name)
    if ob.ext_db != ext_db:
        ob.ext_db = ext_db
        changed.append("ext_db")
    _touch(ob, now)
    _flush(db)
    return ob, changed


def _manual_def(no: int, cs_auto_ok: bool = False) -> tuple[int, str, str, str]:
    d = STEP_BY_NO.get(no)
    if d is None:
        raise HTTPException(status_code=404, detail="없는 단계입니다.")
    kind = step_kind(d)
    if kind == "auto" and cs_auto_ok and d[1] in CS_AUTO_KEYS:
        return d  # createsite 5·6·7 — 등록 전인지는 호출자가 본다(_cs_started)
    if kind != "manual":
        what = "준비 중인" if kind == "pending" else "자동으로 계산되는"
        raise HTTPException(status_code=409, detail=f"{d[0]}단계({d[2]})는 {what} 단계라 직접 처리할 수 없습니다.")
    return d


def _cs_started(db: Session, ob: Onboarding) -> bool:
    """이 온보딩 사이트가 createsite API 로 등록됐나(어느 run 이든 연결에 site_id) — 그 뒤로는 5·6·7 을 연결 상태로만 본다."""
    run = db.query(ProvisionRun).filter(ProvisionRun.id == ob.provision_run_id).first() if ob.provision_run_id else None
    cs = cl.get_link(db, run.site) if run is not None else None
    return bool(cs is not None and (cs.external_ids or {}).get("site_id"))


def mark_step(db: Session, onboarding_id: int, no: int, status: Literal["done", "skipped"], body: Any,
              staff_id: int | None, now: datetime | None = None) -> Onboarding:
    require_enabled()
    now = now or datetime.now()
    req = parse(NoteIn, body)
    d = _manual_def(no, cs_auto_ok=True)
    ob = get(db, onboarding_id, lock=True)
    _require_open(ob)
    if step_kind(d) == "auto" and _cs_started(db, ob):
        raise HTTPException(status_code=409, detail=f"{d[0]}단계({d[2]})는 createsite 연동으로 진행 중이라 직접 처리할 수 없습니다"
                                                    "(사이트 run 화면에서 진행).")
    row = db.query(OnboardingStep).filter(OnboardingStep.onboarding_id == ob.id, OnboardingStep.step_no == no).first()
    if row is None:
        row = OnboardingStep(onboarding_id=ob.id, step_no=no)
        db.add(row)
    row.status, row.note, row.done_by, row.done_at = status, (req.note or None), staff_id, now
    _touch(ob, now)
    _flush(db)
    return ob


def reopen_step(db: Session, onboarding_id: int, no: int, now: datetime | None = None) -> Onboarding:
    require_enabled()
    now = now or datetime.now()
    _manual_def(no, cs_auto_ok=True)  # createsite 5·6·7 은 직접 처리한 기록이 있을 때만 지운다(없으면 아래 409)
    ob = get(db, onboarding_id, lock=True)
    _require_open(ob)
    n = (db.query(OnboardingStep).filter(OnboardingStep.onboarding_id == ob.id, OnboardingStep.step_no == no)
         .delete(synchronize_session=False))
    if n == 0:
        raise HTTPException(status_code=409, detail="처리하지 않은 단계입니다.")
    _touch(ob, now)
    db.flush()
    return ob


def _run_hosting(target: str | None) -> str:
    """provision_run.target → 온보딩 hosting(I/E)."""
    return "E" if target == "external" else "I"


def _hosting_mismatch(ob: Onboarding, run: ProvisionRun) -> bool:
    """호스팅을 정했는데 run 대상(내부/외부)이 다르면 3단계(접속 확인)가 맞지 않아 완료될 수 없다."""
    return bool(ob.hosting) and _run_hosting(run.target) != ob.hosting


def _replaceable(run: ProvisionRun | None) -> bool:
    """연결을 새 run 으로 바꿔도 되는 run — 취소·오류, 또는 실제 사이트를 만들지 않은 dry-run 완료."""
    if run is None:
        return True
    return run.status in ("cancelled", "error") or (run.status == "done" and bool((run.params or {}).get("dry_run")))


def _attach(db: Session, ob: Onboarding, run: ProvisionRun) -> None:
    """run ↔ 온보딩 연결(run.onboarding_seq 도 맞춘다). 예전 run 은 이 온보딩에서 떼어 낸다."""
    if ob.provision_run_id and ob.provision_run_id != run.id:
        db.query(ProvisionRun).filter(ProvisionRun.id == ob.provision_run_id, ProvisionRun.onboarding_seq == ob.id) \
            .update({ProvisionRun.onboarding_seq: None}, synchronize_session=False)
    ob.provision_run_id = run.id
    run.onboarding_seq = ob.id
    if not ob.site_name:
        ob.site_name = run.site
    if not ob.hosting:
        ob.hosting = _run_hosting(run.target)
    if not ob.db_type:
        ob.db_type = (run.params or {}).get("db_type")


def link_run(db: Session, onboarding_id: int, body: Any, now: datetime | None = None) -> Onboarding:
    require_enabled()
    now = now or datetime.now()
    req = parse(LinkRunIn, body)
    ob = get(db, onboarding_id, lock=True)
    _require_open(ob)
    run = db.query(ProvisionRun).filter(ProvisionRun.id == req.run_id).first() if pr.is_uuid(req.run_id) else None
    if run is None:
        raise HTTPException(status_code=404, detail="사이트 run 을 찾을 수 없습니다.")
    if run.preflight_only:
        raise HTTPException(status_code=422, detail="접속 테스트 run 은 연결하지 않습니다(사이트 생성/가져오기 run 을 고르세요).")
    if run.mode not in pr.SITE_MODES:
        raise HTTPException(status_code=422, detail="SSH 키 설치 등 후속 run 은 연결하지 않습니다(사이트 생성/가져오기 run 을 고르세요).")
    try:
        pr.require_not_removed(db, run)  # 제거됨·제거 중(JOB-2026-10-26-012)
    except pr.ProvisionError as e:
        raise HTTPException(status_code=409, detail=e.message) from None
    other =(db.query(Onboarding.id).filter(Onboarding.provision_run_id == run.id, Onboarding.id != ob.id).first())
    if other is not None or (run.onboarding_seq and run.onboarding_seq != ob.id
                             and db.query(Onboarding.id).filter(Onboarding.id == run.onboarding_seq).first()):
        raise HTTPException(status_code=409, detail="이 run 은 다른 온보딩에 연결돼 있습니다.")
    if ob.site_name and run.site != ob.site_name:
        raise HTTPException(status_code=422, detail="run 의 사이트와 온보딩 사이트명이 다릅니다.")
    if _hosting_mismatch(ob, run):
        raise HTTPException(status_code=422, detail="run 대상(내부/외부)과 온보딩 호스팅이 다릅니다.")
    if not ob.site_name:
        _check_site_free(db, run.site, exclude_id=ob.id)
    _attach(db, ob, run)
    _touch(ob, now)
    _flush(db)
    return ob


def link_from_site_run(db: Session, onboarding_id: int, run: ProvisionRun, attach: bool = True,
                       now: datetime | None = None) -> Onboarding:
    """site-runs 생성 본문의 onboarding_id 로 바로 연결. 그 라우터 형식(ProvisionError)으로 거부한다.

    attach=False(접속 테스트)는 온보딩이 있는지·사이트가 같은지만 확인한다 — run.onboarding_seq 로 3단계에 잡힌다."""
    ob = db.query(Onboarding).filter(Onboarding.id == onboarding_id).with_for_update().first()
    if ob is None:
        raise pr.ProvisionError(404, "onboarding_not_found", "온보딩을 찾을 수 없습니다.")
    if ob.status == "cancelled":
        raise pr.ProvisionError(409, "onboarding_cancelled", "취소된 온보딩입니다.")
    if ob.site_name and ob.site_name != run.site:
        raise pr.ProvisionError(422, "invalid", "온보딩 사이트명과 run 사이트가 다릅니다.")
    if _hosting_mismatch(ob, run):
        raise pr.ProvisionError(422, "invalid", "온보딩 호스팅(내부/외부)과 run 대상이 다릅니다.")
    if not attach:
        return ob
    if ob.provision_run_id:
        # 취소·오류·dry-run 으로 끝난 run 은 새 run 으로 바꿔 연결한다(_attach 가 예전 run 을 떼어 낸다)
        old = db.query(ProvisionRun).filter(ProvisionRun.id == ob.provision_run_id).first()
        if not _replaceable(old):
            raise pr.ProvisionError(409, "onboarding_linked", "이 온보딩에는 이미 사이트 run 이 연결돼 있습니다.")
    if not ob.site_name and db.query(Onboarding.id).filter(
            Onboarding.site_name == run.site, Onboarding.status != "cancelled", Onboarding.id != ob.id).first():
        raise pr.ProvisionError(409, "onboarding_site_taken", "이 사이트의 다른 온보딩이 이미 있습니다.")
    _attach(db, ob, run)
    _touch(ob, now or datetime.now())
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise pr.ProvisionError(409, "onboarding_linked", "이 온보딩에는 이미 사이트 run 이 연결돼 있습니다.") from None
    return ob


def cancel(db: Session, onboarding_id: int, body: Any, now: datetime | None = None) -> Onboarding:
    require_enabled()
    now = now or datetime.now()
    req = parse(CancelIn, body)
    ob = get(db, onboarding_id, lock=True)
    _require_open(ob)
    ob.status, ob.cancel_reason, ob.cancelled_at, ob.updated_at = "cancelled", (req.reason or None), now, now
    # run 자체는 그대로 두고 연결만 푼다 — 같은 사이트로 새로 만든 온보딩에 그 run 을 다시 연결할 수 있게
    ob.provision_run_id = None
    db.query(ProvisionRun).filter(ProvisionRun.onboarding_seq == ob.id) \
        .update({ProvisionRun.onboarding_seq: None}, synchronize_session=False)
    db.flush()
    return ob


# ── 단계 계산 ───────────────────────────────────────────────────────────

class _Ctx:
    """온보딩 1건의 단계 계산에 필요한 행을 한 번씩만 읽는다."""

    def __init__(self, db: Session, ob: Onboarding):
        self.run = (db.query(ProvisionRun).filter(ProvisionRun.id == ob.provision_run_id).first()
                    if ob.provision_run_id else None)
        link = wl.get_link(db, self.run.site) if self.run is not None else None
        # 같은 사이트를 다른 run 이 연결했으면 이 온보딩 것이 아니다(status_view 와 같은 규칙)
        self.link: ServiceLink | None = link if link is not None and link.run_id == self.run.id else None
        self.other_link = link is not None and self.link is None
        cs = cl.get_link(db, self.run.site) if self.run is not None else None
        self.cs_link: ServiceLink | None = cs if cs is not None and cs.run_id == self.run.id else None
        self.cs_other = cs is not None and self.cs_link is None
        self.cs_started = bool(cs is not None and (cs.external_ids or {}).get("site_id"))  # _cs_started 와 같은 기준
        self.cs_pubkey = cl.pubkey_run_of(db, self.cs_link) if self.cs_link is not None else None
        ti = tl.get_link(db, self.run.site) if self.run is not None else None
        self.ti_link: ServiceLink | None = ti if ti is not None and ti.run_id == self.run.id else None
        self.ti_other = ti is not None and self.ti_link is None
        self.has_contact = db.query(Manager.seq).filter(Manager.company_id == ob.company_id).first() is not None
        self.manual = {r.step_no: r for r in
                       db.query(OnboardingStep).filter(OnboardingStep.onboarding_id == ob.id).all()}
        ids = {r.done_by for r in self.manual.values() if r.done_by}
        self.names = ({u.id: (u.name or u.username) for u in
                       db.query(CustomAuthUser).filter(CustomAuthUser.id.in_(ids)).all()} if ids else {})
        self.preflight = self._preflight(db, ob) if ob.hosting == "E" else None

    def _preflight(self, db: Session, ob: Onboarding) -> ProvisionRun | None:
        conds = [ProvisionRun.onboarding_seq == ob.id]
        if ob.site_name:
            conds.append(ProvisionRun.site == ob.site_name)
        return (db.query(ProvisionRun).filter(ProvisionRun.preflight_only.is_(True), or_(*conds))
                .order_by(ProvisionRun.created_at.desc(), ProvisionRun.id).first())


def _step(d, status: str, hint: str | None = None, link: dict | None = None, row: OnboardingStep | None = None,
          names: dict | None = None, kind: str | None = None) -> dict:
    out = {"no": d[0], "key": d[1], "label": d[2], "kind": kind or d[3], "status": status,
           "note": row.note if row else None,
           "done_by_name": (names or {}).get(row.done_by) if row and row.done_by else None,
           "done_at": pr._iso(row.done_at) if row else None}
    if link:
        out["link"] = link
    if hint:
        out["hint"] = hint
    return out


def _run_link(run: ProvisionRun | None) -> dict | None:
    return {"type": "site_run", "id": run.id} if run is not None else None


def _auto(ob: Onboarding, c: _Ctx, key: str) -> tuple[str, str | None, dict | None]:
    run, link = c.run, c.link
    ids = (link.external_ids or {}) if link is not None else {}
    if key == "site_info":
        ok = bool(ob.site_name and ob.hosting and ob.db_type)
        lk = {"type": "contract", "id": ob.contract_seq} if ob.contract_seq else None
        return ("done" if ok else "todo"), (None if ok else "사이트명·호스팅·DB 종류를 입력하세요."), lk
    if key == "contact":
        lk = {"type": "company", "id": ob.company_id}
        return ("done", None, lk) if c.has_contact else ("todo", "업체 담당자를 등록하세요(초대는 보내지 않습니다).", lk)
    if key == "conn_test":
        if ob.hosting == "I":
            return "not_applicable", "내부 서버는 접속 확인이 필요 없습니다.", None
        if ob.hosting != "E":
            return "todo", "호스팅(내부/외부)을 먼저 정하세요.", None
        if run is not None and (run.params or {}).get("host_fingerprint"):
            return "done", None, _run_link(run)  # 본 실행은 24시간 안에 통과한 접속 테스트가 있어야 만들어진다
        pre = c.preflight
        if pre is None:
            return "todo", "사이트 run 화면에서 [접속 테스트]를 실행하세요.", None
        if pre.status == "done":
            # 본 실행 생성(create_run)과 같은 기준 — 24시간 안 + 호스트 지문
            fp = (pre.result or {}).get("host_fingerprint")
            if not (isinstance(fp, str) and fp):
                return "todo", "접속 테스트 결과에 호스트 지문이 없습니다 — 다시 실행하세요.", _run_link(pre)
            if pre.updated_at is None or pre.updated_at < datetime.now() - pr.PREFLIGHT_VALID:
                return "todo", "접속 테스트가 24시간이 지나 만료됐습니다 — 다시 실행하세요.", _run_link(pre)
            return "done", None, _run_link(pre)
        st = RUN_STEP_STATUS.get(pre.status, "todo")
        if pre.status == "queued":
            st = "in_progress"
        hint = f"오류: {pre.error_code}" if pre.status == "error" and pre.error_code else None
        return st, hint, _run_link(pre)
    if key == "site_run":
        if run is None:
            return "todo", "사이트 run 을 만들거나 연결하세요.", None
        st = RUN_STEP_STATUS.get(run.status, "todo")
        hint = None
        if run.status == "error":
            hint = f"오류: {run.error_code}" if run.error_code else None
        elif run.status == "cancelled":
            hint = "연결된 run 이 취소됐습니다 — 새 run 을 연결하세요."
        elif run.status == "waiting":
            hint = "직원 답변을 기다립니다."
        elif run.status == "done" and (run.params or {}).get("dry_run"):
            # 실제 사이트가 없으므로 완료로 세지 않는다(전체 done·진행률에서 빠진다)
            st, hint = "todo", "dry-run 실행이라 실제 사이트는 만들어지지 않았습니다 — 실제 실행 run 을 연결하세요."
        return st, hint, _run_link(run)
    if key in CS_AUTO_KEYS:
        return _cs_auto(c, key)
    if key == TI_AUTO_KEY:
        return _ti_auto(c)
    # WealthReach — 연결 행은 run 단위(사이트 run 화면에서 진행)
    if run is None:
        return "todo", "사이트 run 연결 후 run 화면에서 진행합니다.", None
    if c.other_link:
        return "error", "이 사이트는 다른 run 에서 WealthReach 에 연결됐습니다.", _run_link(run)
    rank = wl.STATUS_RANK.get(link.status, 0) if link is not None else None
    if key == "wr_company":
        if link is None:
            return "todo", None, _run_link(run)
        if ids.get("company_id") or (rank or 0) >= wl.STATUS_RANK["company_created"]:
            return "done", (link.params or {}).get("company_name"), _run_link(run)
        return ("error" if link.last_error else "in_progress"), link.last_error, _run_link(run)
    if key == "wr_tracker":
        if link is not None and (ids.get("installation_id") or (rank or 0) >= wl.STATUS_RANK["tracker_issued"]):
            return "done", None, _run_link(run)
        if link is not None and ids.get("company_id") and link.last_error:
            return "error", link.last_error, _run_link(run)
        return "todo", None, _run_link(run)
    if key == "receiving":
        diag = (link.last_diagnostics or {}) if link is not None else {}
        if link is not None and (diag.get("status") == "receiving" or link.status == "receiving"):
            return "done", None, _run_link(run)
        if diag.get("status"):
            return "waiting", f"최근 진단: {diag['status']}", _run_link(run)
        return "todo", None, _run_link(run)
    return "todo", None, None


def _cs_auto(c: _Ctx, key: str) -> tuple[str, str | None, dict | None]:
    """createsite 5·6·7 — 상태 순위가 아니라 단계 표식(site_id·ssh_ok_at·invite_sent_at)으로 본다."""
    run, cs = c.run, c.cs_link
    if run is None:
        return "todo", "사이트 run 연결 후 run 화면에서 진행합니다.", None
    lk = _run_link(run)
    # Vite 프론트 스택도 createsite 에 등록한다(코드 배포 없이, JOB-2026-12-08-009) — 기본 스택과 같은 단계 계산
    if c.cs_other:
        return "error", "이 사이트는 다른 run 에서 createsite 에 등록됐습니다.", lk
    ids = (cs.external_ids or {}) if cs is not None else {}
    err = cs.last_error if cs is not None else None
    external = run.target != "internal"
    if key == "cs_site":
        if ids.get("site_id"):
            return "done", None, lk
        if external and cl.external_host_key_type(run) is None:
            # 외부 사이트 등록(POST /sites)에는 host key 형식이 필요하다(register 409 host_key_type_unknown).
            # 러너 수정(JOB-2026-11-05-022) 전 run 은 결과에 없다 — 준비 중으로 세지 않아야 온보딩이 끝날 수 있다
            return "pending", "이 run 결과에 host key 형식이 없어 createsite 에 등록할 수 없습니다(관리자 확인).", lk
        return ("error", err, lk) if err else ("todo", None, lk)
    if key == "cs_ssh":
        if ids.get("ssh_ok_at"):
            return "done", None, lk
        if external and cl.external_key_server(run) is None:
            # 직접 입력한 외부 서버는 키 설치를 못 한다(알려진 서버만, JOB-2026-11-05-023) — 준비 중으로 세지 않아야 온보딩이 끝날 수 있다
            return "pending", "직접 입력한 외부 서버는 키 등록을 지원하지 않습니다(준비 중).", lk
        if not ids.get("site_id"):
            return "todo", None, lk
        prun = c.cs_pubkey
        if prun is not None and prun.status in pr.ACTIVE_STATUSES:
            return "in_progress", "SSH 키 설치 run 진행 중", {"type": "site_run", "id": prun.id}
        # ③ 실패는 키가 설치된 뒤에만 생긴다(ssh-test 는 key_installed_at 이 있어야 부른다) → 설치 여부보다 먼저 본다
        if err in ("host_key_mismatch", "ssh_failed", "ssh_key_not_registered"):
            return "error", err, lk
        if cl.key_installed(cs, prun):
            return "in_progress", "키 설치됨 — run 화면에서 SSH 확인을 누르세요.", lk
        if prun is not None and prun.status == "error":
            return "error", f"SSH 키 설치 실패: {prun.error_code}" if prun.error_code else "SSH 키 설치 실패", lk
        if prun is not None and prun.status == "done" and (prun.params or {}).get("dry_run"):
            # ONBOARDING_DRY_RUN 이 켜져 있으면 설치 run 도 dry-run 이라 '키 설치됨'이 될 수 없다
            return "todo", ("dry-run 설치라 실제 키는 들어가지 않았습니다 — ONBOARDING_DRY_RUN 을 끈 뒤 run 화면에서 "
                            "다시 설치하세요."), lk
        return "todo", None, lk
    # cs_customer — 비밀번호 설정 메일을 보냈거나 고객이 이미 설정했으면 끝
    if external and not ids.get("site_id") and cl.external_host_key_type(run) is None:
        return "pending", "외부 사이트 createsite 등록(5단계)을 할 수 없는 run 이라 고객 계정도 만들 수 없습니다.", lk
    if not settings.CREATESITE_CUSTOMER_ACCOUNTS_ENABLED:
        # 2026-10-25 사용자 결정: 고객 개인 계정을 만들지 않는다 — 사이트가 등록되면 한결랩 관리 계정으로 끝
        if ids.get("site_id"):
            return "done", "고객 계정 미발급 — 한결랩 관리 계정(kks@hankyeul.com)이 관리합니다.", lk
        return "todo", "5단계(사이트 등록)가 끝나면 자동 완료됩니다(고객 계정은 발급하지 않음).", lk
    if ids.get("invite_sent_at") or ids.get("invite_already_active"):
        return "done", ("고객이 이미 비밀번호를 설정함" if ids.get("invite_already_active") and not ids.get("invite_sent_at")
                        else None), lk
    if ids.get("admin_id"):
        return ("error", err, lk) if err else ("in_progress", "고객 계정 연결됨 — 비밀번호 설정 메일을 보내세요.", lk)
    return "todo", None, lk


def _ti_auto(c: _Ctx) -> tuple[str, str | None, dict | None]:
    """TI 11단계 — 고객사(tenant_id)와 사용자(user_id)가 둘 다 연결되면 끝(메일은 13단계)."""
    run, ti = c.run, c.ti_link
    if run is None:
        return "todo", "사이트 run 연결 후 run 화면에서 진행합니다.", None
    lk = _run_link(run)
    if c.ti_other:
        return "error", "이 사이트는 다른 run 에서 TI 에 연결됐습니다.", lk
    ids = (ti.external_ids or {}) if ti is not None else {}
    if ids.get("tenant_id") and ids.get("user_id"):
        return "done", (ti.params or {}).get("company_name"), lk
    if ti is not None and ti.last_error:
        return "error", ti.last_error, lk
    if ids.get("tenant_id"):
        return "in_progress", "TI 고객사 연결됨 — 사용자 연결을 마치세요.", lk
    return "todo", "run 화면의 TI 카드에서 [TI 고객사 연결]을 누르세요.", lk


def _ti_hint(c: _Ctx) -> str | None:
    """13단계에 덧붙이는 TI 초대 상태(짧게). 연동이 꺼져 있고 연결도 없으면 붙이지 않는다."""
    ids = (c.ti_link.external_ids or {}) if c.ti_link is not None else {}
    # 설정 여부는 run 화면 ② 상태 확인(또는 메일 보내기 409 already_activated) 때 갱신된다 — 발송보다 먼저 본다
    if ids.get("must_set_password") is False or ids.get("invite_already_active"):
        return "TI 비밀번호 설정 완료(고객 로그인 가능)"
    if ids.get("invite_sent_at"):
        exp = f", 만료 {ids['invite_expires_at']}" if ids.get("invite_expires_at") else ""
        return f"TI 비밀번호 설정 메일 발송됨({ids['invite_sent_at']}{exp}) — 설정 여부는 run 화면 ② 상태 확인으로 갱신"
    if ids.get("user_id"):
        return "TI 비밀번호 설정 메일은 사이트 run 화면에서 보냅니다"
    return "TI 연결 전" if settings.CRAWLING_PROVISION_ENABLED else None


def _welcome_sent_hint(c: _Ctx) -> str | None:
    """통합 안내 메일 발송 기록(13단계 행 note 머리로 알아본다). 직원이 손으로 완료한 기록이면 None."""
    row = c.manual.get(WELCOME_STEP_NO)
    if row is None or row.status != "done" or not (row.note or "").startswith(WELCOME_NOTE_PREFIX):
        return None
    when = row.done_at.strftime("%Y-%m-%d %H:%M") if row.done_at else "-"
    what = row.note[len(WELCOME_NOTE_PREFIX):].strip(" —")  # 서비스별 링크/로그인 주소 · 가린 수신 주소(링크 없음)
    return f"통합 안내 메일 보냄({when}{', ' + what if what else ''}) — 다시 보내면 모든 링크를 새로 발급합니다"


def _welcome_hint(c: _Ctx) -> str:
    sent = _welcome_sent_hint(c)
    if sent:  # 통합 발송이 개별 발송 안내를 대신한다
        return sent
    ids = (c.link.external_ids or {}) if c.link is not None else {}
    if ids.get("invite_sent_at"):
        exp = f", 만료 {ids['invite_expires_at']}" if ids.get("invite_expires_at") else ""
        hint = f"WealthReach 초대 발송됨({ids['invite_sent_at']}{exp}) — 확인 후 완료 처리하세요."
    else:
        hint = "WealthReach 초대는 사이트 run 화면에서 보냅니다(발송 후 완료 처리)."
    ti = _ti_hint(c)
    return f"{hint} / {ti}." if ti else hint


MANUAL_HINTS = {
    "cs_site": "createsite C3 배포 전까지 직접 등록하고 완료 처리합니다.",
    "cs_ssh": "createsite C3 배포 전까지 직접 등록하고 완료 처리합니다.",
    "wr_install": "고객 사이트에 추적 스크립트를 넣은 뒤 완료 처리합니다.",
}
CS_MANUAL_HINT = "createsite 연동 전에 직원이 직접 처리한 기록입니다."
PENDING_HINTS = {
    "cs_customer": "준비 중 — createsite C1 배포 후 사용할 수 있습니다.",
    "ti_tenant": "준비 중 — TI 연동 준비 중(TI 프로비저닝 API 배포 후 켜짐).",
}


def steps(db: Session, ob: Onboarding) -> list[dict]:
    c = _Ctx(db, ob)
    out = []
    cs_ids = (c.cs_link.external_ids or {}) if c.cs_link is not None else {}
    for d in STEP_DEFS:
        no, key, _ = d[0], d[1], d[2]
        kind = step_kind(d)
        if kind == "pending":
            out.append(_step(d, "pending", PENDING_HINTS.get(key), kind=kind))
        elif kind == "manual":
            row = c.manual.get(no)
            hint = _welcome_hint(c) if key == "welcome" else MANUAL_HINTS.get(key)
            lk = _run_link(c.run) if key in ("welcome", "wr_install") else None
            status = row.status if row else "todo"
            if key == "wr_install" and row is None and cs_ids.get("tracking_pushed"):
                # createsite 가 트래커 키를 저장하고 사이트에 반영했다(usersite 자동 삽입) — 직접 처리하지 않아도 완료.
                # 화면에 완료·되돌리기 버튼이 뜨지 않게 이때만 auto 로 보낸다(직원이 처리한 기록이 있으면 그것이 우선)
                status, hint, kind = "done", "createsite 가 추적 스크립트를 자동 반영했습니다.", "auto"
            elif key == "wr_install" and row is None and cs_ids.get("tracking_saved"):
                # 키는 createsite 에 저장됐는데 사이트에 못 넣었다 — 새로 만든 사이트는 첫 코드 배포 전이라 /api/sync 가 없다
                hint = "createsite 에 키만 저장됨 — run 화면에서 ④ 코드 배포 후 ⑦ 트래커 반영을 다시 누르세요."
            out.append(_step(d, status, hint, lk, row, c.names, kind=kind))
        elif key in CS_AUTO_KEYS:
            row = c.manual.get(no)
            if row is not None and row.status in FINISHED:
                # 연동을 켜기 전(또는 등록 전)에 직원이 직접 처리한 기록이 우선한다(wr_install 과 같음) — 되돌릴 수 있게 manual
                out.append(_step(d, row.status, CS_MANUAL_HINT, None, row, c.names, kind="manual"))
                continue
            status, hint, lk = _auto(ob, c, key)
            s = _step(d, status, hint, lk, kind=kind)
            if not c.cs_started:
                s["manual_ok"] = True  # createsite API 로 등록하기 전 — 손으로 등록했으면 직접 완료 처리할 수 있다
            out.append(s)
        else:
            status, hint, lk = _auto(ob, c, key)
            out.append(_step(d, status, hint, lk, kind=kind))
    return out


def progress(step_list: list[dict]) -> dict:
    counted = [s for s in step_list if s["status"] not in NOT_COUNTED]
    return {"done": sum(1 for s in counted if s["status"] in FINISHED), "total": len(counted)}


def overall_status(ob: Onboarding, step_list: list[dict]) -> str:
    if ob.status == "cancelled":
        return "cancelled"
    p = progress(step_list)
    if p["total"] and p["done"] == p["total"]:
        return "done"
    return ob.status if ob.status in ("draft", "in_progress") else "in_progress"


# ── 응답 모양 ───────────────────────────────────────────────────────────

def _company_names(db: Session, company_ids) -> dict[int, str | None]:
    ids = {i for i in company_ids if i}
    return {c.seq: c.name for c in db.query(Company.seq, Company.name).filter(Company.seq.in_(ids))} if ids else {}


def summary(ob: Onboarding, step_list: list[dict], company_name: str | None) -> dict:
    return {
        "id": ob.id, "company_id": ob.company_id, "company_name": company_name, "contract_seq": ob.contract_seq,
        "site_name": ob.site_name, "hosting": ob.hosting, "db_type": ob.db_type,
        "status": overall_status(ob, step_list), "progress": progress(step_list),
        "created_at": pr._iso(ob.created_at), "updated_at": pr._iso(ob.updated_at),
    }


def detail(db: Session, ob: Onboarding) -> dict:
    step_list = steps(db, ob)
    return {
        **summary(ob, step_list, _company_names(db, [ob.company_id]).get(ob.company_id)),
        "memo": ob.memo, "ext_db": ob.ext_db, "provision_run_id": ob.provision_run_id,
        "cancel_reason": ob.cancel_reason, "cancelled_at": pr._iso(ob.cancelled_at),
        "welcome_mail_enabled": bool(settings.ONBOARDING_WELCOME_MAIL_ENABLED),  # 13단계 [통합 안내 메일] 버튼
        "steps": step_list,
    }


def list_view(db: Session, status: str | None, q: str | None, page: int, size: int) -> tuple[list[dict], int]:
    """done 은 계산 값이라 저장 상태로 먼저 거른 뒤 계산 상태로 다시 거른다(건수가 적은 표)."""
    query = db.query(Onboarding)
    if status == "cancelled":
        query = query.filter(Onboarding.status == "cancelled")
    elif status in ("draft", "in_progress", "done"):
        query = query.filter(Onboarding.status != "cancelled")
    if q:
        like = f"%{q.strip()}%"
        company_ids = [c.seq for c in db.query(Company.seq).filter(Company.name.like(like)).limit(500)]
        query = query.filter(or_(Onboarding.site_name.like(like), Onboarding.company_id.in_(company_ids)))
    rows = query.order_by(Onboarding.created_at.desc(), Onboarding.id.desc()).all()
    names = _company_names(db, [r.company_id for r in rows])
    items = [summary(r, steps(db, r), names.get(r.company_id)) for r in rows]
    if status:
        items = [i for i in items if i["status"] == status]
    total = len(items)
    start = (page - 1) * size
    return items[start:start + size], total


# ── 초안 job ────────────────────────────────────────────────────────────

def _signed_at(c: EstimateContract) -> datetime | None:
    """서명 시각(갑·을 중 늦은 쪽). 서명 시각이 없는 옛 행만 수정·생성 시각으로 본다."""
    signed = [d for d in (c.customer_signed_at, c.manager_signed_at) if d]
    return max(signed) if signed else (c.updated_at or c.created_at)


def create_drafts(db: Session, now: datetime, dry_run: bool = False, log=None) -> list[Onboarding]:
    """서명된(4·6) 계약서 중 온보딩이 없는 것마다 초안 1건 + 알림 1건. contract_seq UNIQUE 라 몇 번 돌려도 같다."""
    log = log or (lambda msg: None)
    used = {s for (s,) in db.query(Onboarding.contract_seq).filter(Onboarding.contract_seq.isnot(None))}
    contracts = (db.query(EstimateContract).filter(EstimateContract.status.in_(DRAFT_CONTRACT_STATUSES))
                 .order_by(EstimateContract.seq).all())
    created: list[Onboarding] = []
    for c in contracts:
        if c.seq in used:
            continue
        signed = _signed_at(c)
        if signed is None or signed < now - DRAFT_LOOKBACK:
            continue
        company_id = contract_company_id(db, c)
        if not company_id:
            log(f"  계약 {c.contract_number or c.seq}: 업체가 없어 건너뜀")
            continue
        if dry_run:
            log(f"  (dry-run) 계약 {c.contract_number or c.seq} → 온보딩 초안")
            continue
        sp = db.begin_nested()
        ob = Onboarding(company_id=company_id, contract_seq=c.seq, status="draft", created_at=now, updated_at=now)
        db.add(ob)
        try:
            db.flush()
            sp.commit()
        except IntegrityError:  # 다른 실행이 먼저 만들었다
            sp.rollback()
            continue
        title = c.contract_title or c.contract_number or f"계약 #{c.seq}"
        notify.emit(db, "onboarding.draft", f"[온보딩 초안] {title} — 사이트 정보를 입력하세요.",
                    ref_table="onboarding", ref_id=ob.id, contract_seq=c.seq, company_id=company_id)
        created.append(ob)
        log(f"  계약 {c.contract_number or c.seq} → 온보딩 #{ob.id} 초안")
    return created
