# backend/app/services/wealthreach_link.py
"""사이트 run → WealthReach 개통 (incident-hub JOB-2026-10-24-020, 계약 = 인계 문서 §3.2~3.7).

단계(hcms 설계 8·9·13·14):
  ① 회사 만들기(3.2) → ② 추적 스크립트(3.3 property → 3.4 installation) → ③ 초대 메일(3.6/3.7 + hcms 메일)
  → ④ 수신 확인(3.5)
- onboarding 테이블이 아직 없어 onboarding_id 자리에 provision_run.id(uuid)를 쓴다. 연결(service_link)은 사이트당 1행이고
  그 행을 만든 run 에만 속한다 — 같은 사이트의 다른 run(재생성·다른 고객일 수 있음)은 409 wealthreach_link_other_run 으로
  막고 조회에도 연결을 보여 주지 않는다(다른 고객 회사의 스니펫·초대를 섞지 않도록).
- 결과가 불확실한 호출(시간 초과·5xx 뒤 실패)은 WealthReach 가 이미 처리했을 수 있다 → 그때 보낸 값(회사 입력·초대 이메일)을
  고정한다. 같은 Idempotency-Key 로 다른 내용을 보내면 1시간 안엔 422, 그 뒤엔 처음 리소스가 재생되기 때문이다.
- 단계마다 받은 id 를 바로 연결 행에 넣는다 — 중간에 실패해도(property 는 됐는데 installation 실패) 다음 시도가 이어서 한다.
  호출자(직원 API)는 실패해도 commit 한다.
- invite_url(토큰 평문)은 지역 변수로만 다룬다: DB·감사·로그·응답·예외 메시지에 넣지 않고 메일 함수에만 넘긴다.
- 이메일 원문은 저장하지 않는다(정규화한 값의 HMAC-SHA256(SECRET_KEY 파생 키) 만, 같은 주소로 다시 보낼 때 비교용).
- invite_url 은 https + WEALTHREACH_INVITE_HOSTS 호스트 + /invite + #t= 조각일 때만 메일에 넣는다.
- 연결 해제(JOB-2026-10-24-025, unlink): WealthReach 를 부르지 않고 hcms 행만 status='unlinked' 로 남긴다(지우지 않음).
  get_link 가 해제된 행을 빼므로 조회·온보딩 단계 8/9/14·다른 run 판정에서 모두 사라지고 같은 사이트에 새 연결을 만들 수 있다.
  주의: 같은 run 으로 다시 연결하면 Idempotency-Key(onb-<run_id>-…)가 같아 WealthReach 는 provision_refs 영구 재생으로
  앞 회사·property·installation·초대를 그대로 돌려준다(200 created:false) — 실수로 해제한 것을 되돌리는 데는 맞지만,
  다른 회사로 새로 만들려면 새 run(새 키)에서 진행해야 한다. 그래서 새 행은 앞 행의 회사 입력을 replay_locked 로 이어받고
  ① 회사 만들기는 그 값으로만 받는다(다른 값이면 409 company_params_locked — hcms 기록·초대 메일·역할이 실제 회사와 어긋나지 않게).
"""
import hashlib
import hmac
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.provision import ProvisionRun
from app.models.service_link import UNLINKED, ServiceLink
from app.services import email as email_service
from app.services import provision_runs as pr
from app.services.wealthreach_client import WealthreachClient, WealthreachError

logger = logging.getLogger(__name__)

SERVICE = "wealthreach"
API = "/api/internal/provision"
STATUS_RANK = {"error": -1, "pending": 0, "company_created": 1, "tracker_issued": 2, "invited": 3, "receiving": 4}
DIAG_STATUSES = ("receiving", "stale", "never_received", "disabled")
ROLE_BY_TYPE = {"advertiser": "advertiser_admin", "agency": "agency_admin"}
MAX_REISSUE_TRIES = 3
SNIPPET_MAX, SCRIPT_URL_MAX = 4000, 500
# 이 오류가 남아 있으면 초대 단계는 끝난 상태 — 다른 단계가 성공해도 last_error 를 지우지 않는다
STICKY_ERRORS = frozenset({"provision.company_already_claimed", "invite_not_reissuable"})
# 4xx 지만 WealthReach 가 같은 키를 이미 받았다는 뜻 — 보낸 값을 풀어 주지 않는다
AMBIGUOUS_4XX = frozenset({"idempotency_request_in_progress", "idempotency_key_reused"})
# ① 회사 입력 — 결과가 불확실하거나(pending_retry) 해제 뒤 재연결(replay_locked)이면 이 값으로 고정한다
COMPANY_KEYS = ("company_name", "company_type", "workspace_name", "plan_mode", "plan_code")

EXT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # 경로에 넣는 값 — 그 밖의 문자는 거부
PLAN_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PUBLIC_KEY_RE = re.compile(r"^trk_[A-Za-z0-9_-]{1,128}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,63}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f<>]")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})?$")
KST = timezone(timedelta(hours=9))

# wealthreach 오류 코드 → 직원 화면 문구(상대 message 는 쓰지 않는다)
ERROR_MESSAGES = {
    "wealthreach_unreachable": "WealthReach 에 연결할 수 없습니다. 잠시 뒤 다시 시도하세요.",
    "wealthreach_bad_response": "WealthReach 응답 형식이 올바르지 않습니다.",
    "wealthreach_error": "WealthReach 가 알 수 없는 오류를 돌려줬습니다.",
    "wealthreach_secret_missing": "WealthReach 연동 키 파일이 없어 호출할 수 없습니다(관리자에게 문의).",
    "provision.disabled": "WealthReach 쪽 연동이 꺼져 있습니다.",
    "provision.ip_not_allowed": "WealthReach 가 hcms 출발지를 허용하지 않습니다.",
    "provision.unknown_key": "WealthReach 가 연동 키 이름을 모릅니다.",
    "provision.stale_timestamp": "서버 시계가 맞지 않아 WealthReach 가 거부했습니다.",
    "provision.bad_signature": "연동 키가 WealthReach 와 다릅니다.",
    "provision.nonce_reused": "WealthReach 가 중복 요청으로 거부했습니다. 다시 시도하세요.",
    "provision.invite_scope_invalid": "초대 범위가 올바르지 않습니다.",
    "provision.company_already_claimed": "고객이 이미 가입함 — 이후 초대는 고객 관리자가 직접 합니다.",
    "idempotency_key_required": "요청 키가 빠졌습니다(hcms 오류).",
    "idempotency_key_invalid": "요청 키 형식이 올바르지 않습니다(hcms 오류).",
    "idempotency_key_reused": "같은 단계가 다른 내용으로 이미 전송됐습니다. 처음 입력한 값으로 다시 시도하세요.",
    "idempotency_request_in_progress": "같은 요청을 WealthReach 가 처리 중입니다. 잠시 뒤 다시 시도하세요.",
    "validation_error": "WealthReach 가 입력값을 거부했습니다(요금제 코드 등 확인).",
    "service_unavailable": "WealthReach 설정이 아직 준비되지 않았습니다(기본 요금제·초대 주소 등).",
    "plan.limit_reached": "요금제 한도를 넘었습니다.",
    "properties.name_conflict": "같은 이름의 사이트가 WealthReach 에 이미 있습니다.",
    "properties.domain_conflict": "같은 도메인이 WealthReach 에 이미 등록돼 있습니다.",
    "members.already_member": "이 이메일은 이미 회사 구성원입니다.",
    "invitations.already_pending": "대기 중인 초대가 이미 있습니다.",
    "invite_mail_failed": "초대 메일을 보내지 못했습니다. 다시 보내면 새 링크로 보냅니다.",
    "invite_url_missing": "WealthReach 가 새 초대 링크를 주지 않았습니다. 다시 시도하세요.",
    "wealthreach_state_mismatch": "WealthReach 에 이 회사·리소스가 없습니다(hcms 기록과 다름 — 관리자 확인 필요).",
    "invite_not_reissuable": "초대가 이미 수락됐거나 취소됨 — 고객이 가입했는지 WealthReach 에서 확인하세요.",
}


# ── 입력 ────────────────────────────────────────────────────────────────

def _clean_text(v: str, what: str, max_len: int = 100) -> str:
    v = (v or "").strip() if isinstance(v, str) else ""
    if not v or len(v) > max_len or CONTROL_RE.search(v):
        raise ValueError(f"{what}을(를) 1~{max_len}자로 입력하세요(제어문자·<> 불가).")
    return v


class CompanyIn(pr._In):
    company_name: str
    company_type: Literal["advertiser", "agency"]
    workspace_name: str
    plan_mode: Literal["trial", "contract"]
    plan_code: str | None = Field(None, max_length=64)

    @field_validator("company_name")
    @classmethod
    def check_company(cls, v: str) -> str:
        return _clean_text(v, "회사명")

    @field_validator("workspace_name")
    @classmethod
    def check_workspace(cls, v: str) -> str:
        return _clean_text(v, "워크스페이스명")

    @field_validator("plan_code")
    @classmethod
    def check_plan(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if not v:
            return None
        if not PLAN_CODE_RE.fullmatch(v):
            raise ValueError("요금제 코드 형식이 올바르지 않습니다.")
        return v


class InviteIn(pr._In):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if len(v) > 254 or not EMAIL_RE.fullmatch(v):
            raise ValueError("이메일 형식이 올바르지 않습니다.")
        return v


def email_hash(normalized: str) -> str:
    """정규화한 이메일의 HMAC-SHA256(키 = SECRET_KEY 에서 용도 이름으로 파생). DB 만으로는 사전 대입이 안 된다."""
    key = hmac.new(settings.SECRET_KEY.encode("utf-8"), b"wealthreach-invite-email", hashlib.sha256).digest()
    return hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


# ── 공통 ────────────────────────────────────────────────────────────────

def get_client() -> WealthreachClient:
    """테스트에서 바꿔 끼운다."""
    return WealthreachClient()


def require_enabled() -> None:
    if not settings.WEALTHREACH_PROVISION_ENABLED:
        raise pr.ProvisionError(409, "wealthreach_disabled",
                                "WealthReach 연동 준비 중입니다(wealthreach 쪽 API 배포 후 켜짐).")


def _wr_error(e: WealthreachError) -> pr.ProvisionError:
    if e.code == "provision.not_found":
        err = pr.ProvisionError(409, "wealthreach_state_mismatch", ERROR_MESSAGES["wealthreach_state_mismatch"])
    elif e.code == "provision.company_already_claimed":
        err = pr.ProvisionError(409, e.code, ERROR_MESSAGES[e.code])
    elif e.code == "wealthreach_secret_missing":
        err = pr.ProvisionError(503, e.code, ERROR_MESSAGES[e.code])
    else:
        err = pr.ProvisionError(502, e.code, ERROR_MESSAGES.get(e.code, "WealthReach 호출에 실패했습니다."))
    err.wr_definitive = _definitive(e)
    err.wr_details = e.details
    return err


def _definitive(e: WealthreachError) -> bool:
    """WealthReach 가 이 요청을 처리하지 않았다고 확신할 수 있나(그러면 보낸 값을 바꿔도 된다)."""
    if e.code == "wealthreach_secret_missing":
        return True  # 요청을 보내지도 않았다
    return 400 <= e.http_status < 500 and e.code not in AMBIGUOUS_4XX


def _bump(link: ServiceLink, status: str) -> None:
    """상태는 앞으로만 간다(수신 확인이 나중에 stale 이어도 되돌리지 않는다)."""
    if STATUS_RANK.get(status, 0) > STATUS_RANK.get(link.status, 0):
        link.status = status


def _set_ids(link: ServiceLink, **values: Any) -> None:
    ids = dict(link.external_ids or {})  # 새 dict 로 바꿔야 JSON 변경이 저장된다
    ids.update(values)
    link.external_ids = ids


def _ext_id(data: dict, key: str) -> str:
    v = data.get(key)
    if not isinstance(v, str) or not EXT_ID_RE.fullmatch(v):
        raise WealthreachError("wealthreach_bad_response", 200)
    return v


def _opt_str(data: Any, key: str, max_len: int) -> str | None:
    """선택 문자열. 길이를 넘으면 자르지 않고 거부한다(잘린 HTML 스니펫은 고장 난 코드)."""
    v = data.get(key) if isinstance(data, dict) else None
    if not isinstance(v, str):
        return None
    if len(v) > max_len:
        raise WealthreachError("wealthreach_bad_response", 200)
    return v


def _iso_or_none(v: Any) -> str | None:
    return v if isinstance(v, str) and ISO_RE.fullmatch(v) else None


def _key(link: ServiceLink, suffix: str) -> str:
    return f"onb-{link.run_id}-{suffix}"


def get_link(db: Session, site: str, lock: bool = False) -> ServiceLink | None:
    """사이트의 활성 연결(해제된 행은 뺀다 — 조회·온보딩 단계·다른 run 판정 모두 이 함수를 거친다)."""
    q = db.query(ServiceLink).filter(ServiceLink.service == SERVICE, ServiceLink.site == site,
                                     ServiceLink.status != UNLINKED)
    if lock:
        q = q.with_for_update()
    return q.first()


def _eligible_run(db: Session, run_id: str) -> ProvisionRun:
    run = pr.get_run(db, run_id)
    if run.mode not in pr.SITE_MODES:
        # SSH 키 설치(pubkey) 등 후속 run — 연결은 부모 사이트 run 화면에서(JOB-2026-10-24-031)
        raise pr.ProvisionError(409, "run_not_site", "사이트 생성/가져오기 run 에서만 연결할 수 있습니다.")
    if run.preflight_only or run.status != "done":
        raise pr.ProvisionError(409, "run_not_done", "사이트 생성이 끝난 run 에서만 연결할 수 있습니다.")
    if (run.params or {}).get("dry_run"):
        raise pr.ProvisionError(409, "dry_run_run", "dry-run 실행이라 연결할 수 없습니다(실제 사이트가 없음).")
    pr.require_not_removed(db, run)  # 제거됨·제거 중(JOB-2026-10-26-012) — TI(crawling_link)도 이 함수를 쓴다
    return run


def _other_run_error(link: ServiceLink) -> pr.ProvisionError:
    name = (link.params or {}).get("company_name") or "-"
    return pr.ProvisionError(409, "wealthreach_link_other_run",
                             f"이 사이트는 다른 run({link.run_id}, 회사 {name})에서 이미 WealthReach 에 연결됐습니다 — "
                             "그 run 화면에서 진행하세요(다른 고객이면 관리자 확인).")


def _prev_unlinked(db: Session, run: ProvisionRun) -> ServiceLink | None:
    """이 run 이 만들었다가 해제한 연결 중 가장 최근 것."""
    return (db.query(ServiceLink)
            .filter(ServiceLink.service == SERVICE, ServiceLink.site == run.site,
                    ServiceLink.run_id == run.id, ServiceLink.status == UNLINKED)
            .order_by(ServiceLink.id.desc()).first())


def _replay_company(prev: ServiceLink | None) -> dict | None:
    """해제된 행에서 WealthReach 가 재생할 회사 입력. 회사를 만들었거나 결과가 불확실했던 때만(그 밖엔 키에 리소스가 없다)."""
    if prev is None:
        return None
    params = prev.params or {}
    if not params.get("company_name") or not ((prev.external_ids or {}).get("company_id") or params.get("pending_retry")):
        return None
    return {k: params.get(k) for k in COMPANY_KEYS}


def _lock_link(db: Session, run: ProvisionRun, staff_id: int | None, create: bool) -> ServiceLink:
    """사이트 연결 행을 잠가서 가져온다(동시에 두 번 누르면 두 번째는 첫 번째가 끝난 상태를 본다).

    연결 행은 만든 run 의 것이다 — 같은 사이트의 다른 run 이면 409(다른 고객 회사를 이어 쓰지 않는다)."""
    link = get_link(db, run.site, lock=True)
    if link is None and create:
        now = datetime.now()
        # 같은 run 의 해제된 연결이 있으면 키가 같아 WealthReach 는 앞 리소스를 재생한다 → 그 행에서 이어받는다:
        # 재발급 시도 번호(13-reissue-<n> 키를 다시 쓰지 않도록), 초대 이메일 고정(3.6 재생은 처음 주소의 초대다),
        # 회사 입력 고정(3.2 재생은 앞 회사다 — 다른 값을 받으면 hcms 기록·초대 메일·역할이 실제 회사와 어긋난다)
        prev = _prev_unlinked(db, run)
        replay = _replay_company(prev)
        params = dict(replay, pending_retry=True, replay_locked=True) if replay else {}
        link = ServiceLink(service=SERVICE, run_id=run.id, site=run.site, status="pending", external_ids={},
                           params=params, reissue_attempt=int(prev.reissue_attempt or 0) if prev else 0,
                           invite_email_hash=prev.invite_email_hash if prev else None, created_by=staff_id,
                           created_at=now, updated_at=now)
        db.add(link)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            link = get_link(db, run.site, lock=True)
    if link is not None and link.run_id != run.id:
        raise _other_run_error(link)
    if link is None:
        raise pr.ProvisionError(409, "company_required", "먼저 ① 회사 만들기를 하세요.")
    return link


def _call(link: ServiceLink, method: str, path: str, template: str, payload: Any | None = None,
          idem: str | None = None) -> tuple[dict, bool]:
    try:
        data, created = get_client().request(method, path, payload, idempotency_key=idem, template=template)
    except WealthreachError as e:
        err = _wr_error(e)
        link.last_error = err.code[:255]  # hcms 쪽 코드(provision.not_found → wealthreach_state_mismatch)
        if link.status == "pending":
            link.status = "error"
        raise err from None
    if link.last_error not in STICKY_ERRORS:
        link.last_error = None
    return data, created


# ── ① 회사 (3.2) ────────────────────────────────────────────────────────

def create_company(db: Session, run_id: str, staff_id: int | None, body: Any) -> ServiceLink:
    require_enabled()
    run = _eligible_run(db, run_id)
    req = pr.parse_model(CompanyIn, body)
    plan_code = req.plan_code if req.plan_mode == "contract" else None  # 체험은 기본 체험 요금제(코드 안 보냄)
    if req.plan_mode == "contract" and not plan_code:
        plan_code = (settings.WEALTHREACH_DEFAULT_PLAN_CODE or "").strip() or None
        if not plan_code:
            raise pr.ProvisionError(422, "invalid", "요금제 '계약'은 plan code 가 필요합니다.")
        if not PLAN_CODE_RE.fullmatch(plan_code):
            raise pr.ProvisionError(422, "invalid", "기본 요금제 코드(WEALTHREACH_DEFAULT_PLAN_CODE) 형식이 올바르지 않습니다.")
    link = _lock_link(db, run, staff_id, create=True)
    if (link.external_ids or {}).get("company_id"):
        return link  # 이미 만들었다 — 다시 부르지 않는다(입력 변경은 WealthReach 에서 직접)
    values = {"company_name": req.company_name, "company_type": req.company_type,
              "workspace_name": req.workspace_name, "plan_mode": req.plan_mode, "plan_code": plan_code}
    prev = link.params or {}
    replay_locked = bool(prev.get("replay_locked"))
    if prev.get("pending_retry") and {k: prev.get(k) for k in values} != values:
        if replay_locked:
            # 해제 뒤 같은 run 으로 재연결 — 같은 키라 WealthReach 는 앞 회사를 돌려준다. 다른 회사는 새 run 에서
            raise pr.ProvisionError(409, "company_params_locked",
                                    "같은 run 으로 다시 연결하면 WealthReach 가 앞 회사를 그대로 돌려줍니다 — 앞 회사 값으로만 "
                                    "보낼 수 있습니다(다른 회사로 만들려면 새 run 에서 진행하세요).")
        # 앞 3.2 결과가 불확실 — WealthReach 에 그 값으로 회사가 생겼을 수 있다. 같은 값으로만 다시 보낸다
        raise pr.ProvisionError(409, "company_params_locked",
                                "앞 시도의 결과가 불확실해 처음 입력한 값으로만 다시 보낼 수 있습니다(화면에 채워진 값 그대로 다시 누르세요).")
    locked_flags = {"pending_retry": True, "replay_locked": True} if replay_locked else {}

    plan: dict[str, Any] = {"mode": req.plan_mode}
    if req.plan_mode == "contract":
        plan["plan_code"] = plan_code
    payload = {
        "onboarding_id": link.run_id,
        "company_type": req.company_type,
        "company_name": req.company_name,
        "workspace": {"name": req.workspace_name, "timezone": "Asia/Seoul", "locale": "ko-KR", "currency": "KRW",
                      "industry_template": None},
        "plan": plan,
    }
    link.params = dict(values, pending_retry=True)  # 실패해도 commit 된다 — 결과가 불확실하면 이 값으로 고정
    db.flush()
    try:
        data, _ = _call(link, "POST", f"{API}/companies", f"{API}/companies", payload, _key(link, "8-company"))
    except pr.ProvisionError as e:
        if getattr(e, "wr_definitive", False):
            # WealthReach 가 처리하지 않았다 — 다른 값으로 고쳐 보내도 된다(재연결이면 키에 앞 회사가 있어 고정 유지)
            link.params = dict(values, **locked_flags)
        raise
    link.params = values
    try:
        company_id, workspace_id = _ext_id(data, "company_id"), _ext_id(data, "workspace_id")
    except WealthreachError as e:
        link.last_error = e.code
        raise _wr_error(e) from None
    _set_ids(link, company_id=company_id, workspace_id=workspace_id)
    _bump(link, "company_created")
    return link


# ── ② 추적 스크립트 (3.3 → 3.4) ─────────────────────────────────────────

def issue_tracker(db: Session, run_id: str, staff_id: int | None) -> ServiceLink:
    require_enabled()
    run = _eligible_run(db, run_id)
    link = _lock_link(db, run, staff_id, create=False)
    ids = link.external_ids or {}
    company_id, workspace_id = ids.get("company_id"), ids.get("workspace_id")
    if not company_id or not workspace_id:
        raise pr.ProvisionError(409, "company_required", "먼저 ① 회사 만들기를 하세요.")
    base = f"{API}/companies/{company_id}/workspaces/{workspace_id}"
    tmpl = f"{API}/companies/{{company_id}}/workspaces/{{workspace_id}}"

    if not ids.get("property_id"):
        domains = [{"domain": link.site, "is_primary": True}]
        if (run.params or {}).get("tls_www") and not link.site.startswith("www."):
            domains.append({"domain": f"www.{link.site}"})
        data, _ = _call(link, "POST", f"{base}/properties", f"{tmpl}/properties",
                        {"name": link.site, "domains": domains}, _key(link, "9-property"))
        try:
            _set_ids(link, property_id=_ext_id(data, "property_id"))
        except WealthreachError as e:
            link.last_error = e.code
            raise _wr_error(e) from None
        db.flush()  # installation 이 실패해도 property_id 는 남는다(호출자가 commit)

    ids = link.external_ids or {}
    if not ids.get("installation_id") or not ids.get("public_key"):
        name = "usersite" if run.mode == "create" else "site"  # 러너가 만든 사이트 = createsite usersite
        data, _ = _call(link, "POST", f"{base}/installations", f"{tmpl}/installations",
                        {"property_id": ids["property_id"], "name": name, "install_method": "html"},
                        _key(link, "9-installation"))
        try:
            installation_id = _ext_id(data, "installation_id")
            public_key = data.get("public_key")
            if not isinstance(public_key, str) or not PUBLIC_KEY_RE.fullmatch(public_key):
                raise WealthreachError("wealthreach_bad_response", 200)
            snippet = data.get("snippet") if isinstance(data.get("snippet"), dict) else {}
            snippet_html = _opt_str(snippet, "html", SNIPPET_MAX)
            script_url = _opt_str(snippet, "tracker_script_url", SCRIPT_URL_MAX)
        except WealthreachError as e:
            link.last_error = e.code
            raise _wr_error(e) from None
        _set_ids(link, installation_id=installation_id, public_key=public_key,
                 snippet_html=snippet_html, tracker_script_url=script_url)
    _bump(link, "tracker_issued")
    return link


# ── ③ 초대 메일 (3.6 / 3.7 + hcms 메일) ─────────────────────────────────

def _expires_label(expires_at: str | None) -> str:
    if not expires_at:
        return "-"
    try:
        d = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return "-"
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(KST).strftime("%Y-%m-%d %H:%M") + " (한국 시간)"


def _invite_url_ok(url: str) -> bool:
    """메일에 넣어도 되는 초대 링크인가: https, 허용 호스트(WEALTHREACH_INVITE_HOSTS), 기본 포트, /invite, #t=<토큰>.

    잘못 설정되거나 침해된 WealthReach 가 준 평문 http·다른 호스트 링크를 한결랩 이름으로 보내지 않는다."""
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    return (u.scheme == "https" and (u.hostname or "") in settings.wealthreach_invite_hosts and port in (None, 443)
            and not u.username and not u.password and u.path == "/invite" and u.fragment.startswith("t=")
            and len(u.fragment) > 2 and not CONTROL_RE.search(url))


def issue_invite_url(db: Session, link: ServiceLink, email: str) -> tuple[str, str | None]:
    """초대 링크만 새로 받는다(메일은 보내지 않는다) — (invite_url, expires_at). 개별 발송(send_invite)과
    온보딩 13단계 통합 안내 메일(onboarding_welcome)이 같이 쓴다(JOB-2026-10-26-003 에서 send_invite 에서 떼어 냄).

    email 은 정규화한 주소(InviteIn 과 같은 규칙), link 는 호출자가 잠근 이 run 의 연결 행이다.
    3.6 첫 응답에 링크가 없거나 이미 초대가 있으면 3.7 재발급 — 3.7 은 이전 링크를 바로 무효화한다.
    실패는 ProvisionError(3.7 의 404 = invite_not_reissuable). 돌려준 링크는 호출자가 메일에만 넣고 바로 버린다.
    오류 표시(통합 안내 메일이 '이전 링크가 죽었나'를 고르는 데 쓴다): WealthReach 를 부르기 전 확인 실패는
    wr_definitive=True(아무것도 보내지 않음), 3.7 이 성공 응답을 준 뒤의 실패(링크 없음·형식 거부)는 wr_reissued=True."""
    ids = link.external_ids or {}
    company_id = ids.get("company_id")
    if not company_id:
        raise _not_sent(pr.ProvisionError(409, "company_required", "먼저 ① 회사 만들기를 하세요."))
    h = email_hash(email)
    if link.invite_email_hash and not hmac.compare_digest(link.invite_email_hash, h):
        # 3.6 키는 run 마다 하나라 다른 주소로 바꿔도 WealthReach 는 처음 초대(처음 주소)를 재생한다 → 수락 불가
        raise _not_sent(pr.ProvisionError(409, "invite_email_changed",
                                          "처음 초대한 이메일로만 다시 보낼 수 있습니다(주소를 바꾸려면 WealthReach 에서 초대를 취소한 뒤 관리자에게 문의)."))
    company_type = (link.params or {}).get("company_type")
    role_code = ROLE_BY_TYPE.get(company_type or "")
    if role_code is None:
        raise _not_sent(pr.ProvisionError(409, "company_required", "회사 유형을 알 수 없습니다(① 회사 만들기 기록 확인)."))
    cpath, ctmpl = f"{API}/companies/{company_id}", f"{API}/companies/{{company_id}}"

    invite_url: str | None = None
    expires_at: str | None = None
    if not ids.get("invitation_id"):
        payload = {"email": email, "role_code": role_code, "workspace_id": None, "send_email": False}
        # 3.6 을 보내기 전에 주소를 고정한다 — 응답을 못 받아도 WealthReach 에는 이 주소로 초대가 생겼을 수 있다
        had_hash = bool(link.invite_email_hash)
        link.invite_email_hash = h
        db.flush()
        try:
            data, _ = _call(link, "POST", f"{cpath}/invitations", f"{ctmpl}/invitations", payload,
                            _key(link, "13-invitation"))
        except pr.ProvisionError as e:
            if getattr(e, "wr_definitive", False) and not had_hash:
                link.invite_email_hash = None  # 처리되지 않았다(4xx) — 다른 주소로 고쳐 보내도 된다
            if e.code != "invitations.already_pending":
                raise
            pending_id = (getattr(e, "wr_details", None) or {}).get("invitation_id")
            if not (had_hash and pending_id and EXT_ID_RE.fullmatch(pending_id)):
                # details.invitation_id 없음 = 3.6 이 아닌 경로(고객)가 만든 초대. 있어도 처음 보내는 주소면
                # WealthReach 는 이메일이 달라도 409 를 주므로(회사당 대기 초대 1개) 앞 주소의 초대를 재발급하게 된다
                raise pr.ProvisionError(409, "invitations.already_pending",
                                        "WealthReach 에 대기 중인 초대가 이미 있습니다(hcms 가 이 주소로 만든 초대가 아님 — 관리자 확인).") from None
            # hcms 가 이 주소로 만든 대기 초대(다른 키로 다시 부른 경우) — 그 ID 로 3.7 재발급
            link.invite_email_hash = h
            _set_ids(link, invitation_id=pending_id)
            db.flush()
        else:
            try:
                invitation_id = _ext_id(data, "invitation_id")
            except WealthreachError as e:
                link.last_error = e.code
                raise _wr_error(e) from None
            _set_ids(link, invitation_id=invitation_id)
            db.flush()
            invite_url = data.get("invite_url") if isinstance(data.get("invite_url"), str) else None
            expires_at = _iso_or_none(data.get("expires_at"))
            data = None  # 응답 dict 에 남은 링크 참조를 끊는다

    reissued = False  # 3.7 이 성공 응답을 줬다 = 이전 링크는 이미 무효
    if not invite_url:
        # 재생(invite_url:null)이거나 이미 초대가 있음 → 시도 번호를 올려 새 링크. 번호는 호출 전에 저장한다
        invitation_id = (link.external_ids or {})["invitation_id"]
        for _ in range(MAX_REISSUE_TRIES):
            link.reissue_attempt = int(link.reissue_attempt or 0) + 1
            db.flush()
            try:
                data, _ = _call(link, "POST", f"{cpath}/invitations/{invitation_id}/reissue",
                                f"{ctmpl}/invitations/{{invitation_id}}/reissue", {},
                                _key(link, f"13-reissue-{link.reissue_attempt}"))
            except pr.ProvisionError as e:
                if e.code == "wealthreach_state_mismatch":
                    # 3.7 의 404 = 없음·이미 수락됨·취소됨(구분 안 됨). 보통은 고객이 이미 수락한 경우다
                    link.last_error = "invite_not_reissuable"
                    raise pr.ProvisionError(409, "invite_not_reissuable",
                                            ERROR_MESSAGES["invite_not_reissuable"]) from None
                e.wr_reissued = reissued  # 앞 시도가 성공했으면 이전 링크는 이미 죽었다
                raise
            reissued = True
            invite_url = data.get("invite_url") if isinstance(data.get("invite_url"), str) else None
            expires_at = _iso_or_none(data.get("expires_at")) or expires_at
            data = None
            if invite_url:
                break
        if not invite_url:
            link.last_error = "invite_url_missing"
            err = pr.ProvisionError(502, "invite_url_missing", ERROR_MESSAGES["invite_url_missing"])
            err.wr_reissued = reissued
            raise err
    if not _invite_url_ok(invite_url):
        invite_url = None
        link.last_error = "wealthreach_bad_response"
        err = pr.ProvisionError(502, "wealthreach_bad_response", ERROR_MESSAGES["wealthreach_bad_response"])
        err.wr_reissued = reissued
        raise err
    return invite_url, expires_at


def _not_sent(err: pr.ProvisionError) -> pr.ProvisionError:
    """WealthReach 를 부르기 전에 멈춘 오류 — 처리된 것이 없다(이전 링크는 살아 있다)."""
    err.wr_definitive = True
    return err


def mark_invite_sent(link: ServiceLink, expires_at: str | None) -> None:
    """메일을 보낸 뒤에만 부른다 — 보낸 시각·만료만 남긴다(링크 없음)."""
    _set_ids(link, invite_sent_at=datetime.now().isoformat(timespec="seconds"), invite_expires_at=expires_at)
    link.last_error = None
    _bump(link, "invited")


def send_invite(db: Session, run_id: str, staff_id: int | None, body: Any) -> ServiceLink:
    """첫 관리자 초대. 메일에 넣는 링크는 매번 새로 받는다(3.6 첫 응답 또는 3.7 재발급)."""
    require_enabled()
    run = _eligible_run(db, run_id)
    req = pr.parse_model(InviteIn, body)
    link = _lock_link(db, run, staff_id, create=False)
    invite_url, expires_at = issue_invite_url(db, link, req.email)
    try:
        email_service.send_wealthreach_invite(req.email, (link.params or {}).get("company_name"), invite_url,
                                              _expires_label(expires_at))
    except Exception as e:  # noqa: BLE001 — 예외 문구에 주소·링크가 섞일 수 있어 종류만 남긴다
        logger.warning("wealthreach invite mail failed: %s", type(e).__name__)
        link.last_error = "invite_mail_failed"
        raise pr.ProvisionError(502, "invite_mail_failed",
                                "초대 메일을 보내지 못했습니다. 다시 보내면 새 링크로 보냅니다.") from None
    finally:
        invite_url = None
    mark_invite_sent(link, expires_at)
    return link


# ── ④ 수신 확인 (3.5) ───────────────────────────────────────────────────

def check_diagnostics(db: Session, run_id: str, staff_id: int | None) -> ServiceLink:
    require_enabled()
    run = _eligible_run(db, run_id)
    link = _lock_link(db, run, staff_id, create=False)
    ids = link.external_ids or {}
    if not ids.get("installation_id"):
        raise pr.ProvisionError(409, "tracker_required", "먼저 ② 추적 스크립트를 발급하세요.")
    path = (f"{API}/companies/{ids['company_id']}/workspaces/{ids['workspace_id']}"
            f"/installations/{ids['installation_id']}/diagnostics")
    tmpl = f"{API}/companies/{{company_id}}/workspaces/{{workspace_id}}/installations/{{installation_id}}/diagnostics"
    data, _ = _call(link, "GET", path, tmpl)
    status = data.get("status") if data.get("status") in DIAG_STATUSES else "unknown"
    accepted = data.get("accepted_24h")
    link.last_diagnostics = {
        "status": status,
        "first_seen_at": _iso_or_none(data.get("first_seen_at")),
        "last_seen_at": _iso_or_none(data.get("last_seen_at")),
        "accepted_24h": accepted if isinstance(accepted, int) and not isinstance(accepted, bool) else None,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }
    if status == "receiving":
        _bump(link, "receiving")
    return link


# ── 연결 해제 (hcms 기록만) ─────────────────────────────────────────────

class UnlinkIn(pr._In):
    reason: str
    confirm_site: str = Field(max_length=253)
    password: str = Field(max_length=256)  # 본인 비밀번호 재확인(step-up) — 저장·감사·로그에 넣지 않는다

    @field_validator("reason")
    @classmethod
    def check_reason(cls, v: str) -> str:
        v = " ".join(v.split()) if isinstance(v, str) else ""  # 줄바꿈·연속 공백은 한 칸으로(감사 로그 한 줄)
        if len(v) < 2 or len(v) > 200 or CONTROL_RE.search(v):
            raise ValueError("사유를 2~200자로 입력하세요(제어문자·<> 불가).")
        return v

    @field_validator("confirm_site")
    @classmethod
    def check_confirm(cls, v: str) -> str:
        return (v or "").strip().lower() if isinstance(v, str) else ""


def unlink(db: Session, run_id: str, staff_id: int | None, req: UnlinkIn) -> ServiceLink:
    """이 run 의 활성 연결을 해제한다. WealthReach 는 부르지 않는다(원격 삭제 없음) — 연동이 꺼져 있어도 된다.

    run 상태(done·dry-run 등)와 관계없이 이 run 이 만든 연결이면 해제할 수 있다. 다른 run 의 연결은 그 run 화면에서."""
    run = pr.get_run(db, run_id)
    if not req.confirm_site or req.confirm_site != (run.site or "").lower():
        raise pr.ProvisionError(422, "confirm_site_mismatch", "확인용 사이트 이름이 이 run 의 사이트와 다릅니다.")
    link = get_link(db, run.site, lock=True)
    if link is None:
        raise pr.ProvisionError(409, "not_linked", "이 run 에는 해제할 WealthReach 연결이 없습니다.")
    if link.run_id != run.id:
        raise _other_run_error(link)
    mark_unlinked(link, staff_id, req.reason)
    db.flush()
    return link


def mark_unlinked(link: ServiceLink, staff_id: int | None, reason: str, now: datetime | None = None) -> None:
    """연결 행을 해제 상태로(행은 지우지 않는다). WealthReach·createsite·TI 해제와 사이트 제거 정리(site_remove)가 같이 쓴다."""
    now = now or datetime.now()
    link.status = UNLINKED
    link.unlinked_at = now
    link.unlinked_by = staff_id
    link.unlink_reason = reason[:200]
    link.updated_at = now


# ── 응답 모양 ───────────────────────────────────────────────────────────

PUBLIC_IDS = ("company_id", "workspace_id", "property_id", "installation_id", "invitation_id", "public_key",
              "snippet_html", "tracker_script_url")


def link_view(link: ServiceLink | None) -> dict | None:
    if link is None:
        return None
    ids = link.external_ids or {}
    return {
        "status": link.status,
        "run_id": link.run_id,
        "external_ids": {k: ids.get(k) for k in PUBLIC_IDS},
        "params": link.params or {},
        "last_diagnostics": link.last_diagnostics,
        "last_error": link.last_error,
        "last_error_message": ERROR_MESSAGES.get(link.last_error or "") if link.last_error else None,
        "reissue_attempt": int(link.reissue_attempt or 0),
        "invite_sent_at": ids.get("invite_sent_at"),
        "invite_expires_at": ids.get("invite_expires_at"),
        "created_at": pr._iso(link.created_at),
        "updated_at": pr._iso(link.updated_at),
    }


def status_view(db: Session, run_id: str) -> dict:
    run = pr.get_run(db, run_id)
    link = get_link(db, run.site)
    own = link is not None and link.run_id == run.id
    return {
        "enabled": bool(settings.WEALTHREACH_PROVISION_ENABLED),
        "run_status": run.status,
        "dry_run": bool((run.params or {}).get("dry_run")),
        "preflight_only": bool(run.preflight_only),
        "link": link_view(link) if own else None,
        # 이 run 이 해제한 연결을 다시 만들 때 ① 에 채울 값(WealthReach 가 앞 회사를 재생하므로 이 값으로만 받는다)
        "relink_company": _replay_company(_prev_unlinked(db, run)) if link is None else None,
        # 같은 사이트를 다른 run 이 연결했으면 그 run 만 알려 준다(회사 id·스니펫 등은 보여 주지 않는다)
        "other_run": None if link is None or own else {
            "run_id": link.run_id, "company_name": (link.params or {}).get("company_name"), "status": link.status},
    }
