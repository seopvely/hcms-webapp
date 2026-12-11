# backend/app/services/crawling_link.py
"""사이트 run → TI(crawling) 고객사·사용자 개통 (incident-hub JOB-2026-10-25-009, 계약 = TI todevelope.md §0-3·§6-1~6-3).

단계(온보딩 11·13):
  ① TI 고객사 연결 = 테넌트(POST /tenants) → 사용자(POST /tenants/{id}/users, role tenant_admin)
  → ② 상태 확인(GET /tenants/{id}) → ③ 비밀번호 설정 메일(POST .../users/{id}/reinvite + hcms 메일)
- 연결 행은 service_link(service='crawling') — WealthReach·createsite 연결과 같은 테이블·같은 규칙이다:
  사이트당 활성 1행, 그 행을 만든 run 에만 속한다(같은 사이트의 다른 run 은 409 crawling_link_other_run).
- TI 테넌트 = hcms 고객 회사. external_ref = 'hcms-company-<company.seq>' 이고 회사는 run 에 연결된 온보딩의 company_id 다
  (WealthReach 는 run 마다 회사를 만들지만 TI 는 고객사마다 자기 프로젝트만 보게 하는 것이 목적 — 같은 회사의 두 번째 사이트도
  같은 테넌트). TI 는 external_ref 로 멱등이라 다른 run(다른 Idempotency-Key)에서 보내도 같은 tenant_id 를 created:false 로 준다.
  회사 id·이름·external_ref 는 처음 보낼 때 연결 행 params 에 고정한다.
- Idempotency-Key = onb-<run_id>-<단계>(기존 연결과 같은 방식 — onboarding_id 자리에 run.id). 같은 키+다른 본문은 TI 가
  422 idempotency_mismatch 를 주므로 결과가 불확실한 사용자 호출은 그때 보낸 이메일(해시)·이름을 고정한다.
  사용자 키는 onb-<run>-11-user(세대 0) → 확실한 거부(DEFINITIVE_CODES) 뒤 값을 풀 때마다 세대를 올려 onb-<run>-11-user-<n>
  (params.user_key_gen, 호출자가 실패해도 commit) — TI 가 실패 응답도 멱등 기록에 남겨도 고친 값은 새 키로 가서 막히지 않는다.
  reinvite 는 누를 때마다 새 키(onb-<run>-13-reinvite-<무작위 10 hex>, 63자 고정 — TI 키 칸 64자 안) — 같은 키 재전송은
  TI 가 링크 null 로 재생한다. 시도 번호는 reissue_attempt·감사 로그에만 둔다.
- password_setup_url(비밀번호 설정 토큰 평문)은 지역 변수로만 다룬다: DB·감사·로그·응답·예외 메시지에 넣지 않는다.
  사용자 생성 첫 응답의 링크는 버린다(계약 §6-3 '링크 전달 흐름' — 첫 응답이 사라져도 문제없게 메일 링크는 reinvite 로만 받는다).
  reinvite 링크는 https + CRAWLING_INVITE_HOSTS 호스트 + /password-setup + token= 하나(#token= 조각 또는 ?token= 쿼리 — 계약 Q13
  ①/②·③ 어느 쪽이든)일 때만 메일 함수에 넘긴다. 거부하면 TI 가 이전 링크를 이미 폐기했으므로 invite_url_rejected 로 알린다.
- 이메일 원문은 저장하지 않는다(정규화한 값의 HMAC-SHA256 과 화면용 가린 주소만). 메일을 보낼 때 직원이 같은 주소를 다시 넣는다.
  상태 확인(GET)은 테넌트의 모든 사용자 이메일을 돌려주지만 이 연결의 user_id 한 명의 상태만 남긴다(다른 사용자·이메일은 버린다).
- 상태는 앞으로만 간다(error 는 last_error 로). 온보딩 11단계는 tenant_id·user_id 가 모두 있으면 끝이다.
"""
import hashlib
import hmac
import logging
import secrets
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.company import Company
from app.models.onboarding import Onboarding
from app.models.provision import ProvisionRun
from app.models.service_link import ServiceLink
from app.services import crawling_client
from app.services import email as email_service
from app.services import provision_runs as pr
from app.services import wealthreach_link as wl
from app.services.crawling_client import CrawlingError

logger = logging.getLogger(__name__)

SERVICE = "crawling"
STATUS_RANK = {"error": -1, "pending": 0, "tenant_linked": 1, "user_linked": 2, "invited": 3}
ROLE = "tenant_admin"
MAX_INVITE_TRIES = 3
NAME_MAX = 100
EXTERNAL_REF_PREFIX = "hcms-company-"
ID_RE = crawling_client.ID_RE
EMAIL_RE = wl.EMAIL_RE
CONTROL_RE = wl.CONTROL_RE

# TI 오류 코드 → 직원 화면 문구(상대 message 는 쓰지 않는다)
ERROR_MESSAGES = {
    "crawling_unreachable": "TI 에 연결할 수 없습니다. 잠시 뒤 다시 시도하세요.",
    "crawling_bad_response": "TI 응답 형식이 올바르지 않습니다.",
    "crawling_error": "TI 가 알 수 없는 오류를 돌려줬습니다.",
    "crawling_secret_missing": "TI 연동 키 파일이 없어 호출할 수 없습니다(관리자에게 문의).",
    "crawling_invalid_id": "hcms 에 저장된 TI 식별자 형식이 올바르지 않습니다(관리자 확인 필요).",
    "crawling_state_mismatch": "TI 에 이 고객사·사용자가 없습니다(hcms 기록과 다름 — 관리자 확인 필요).",
    "provision_not_configured": "TI 쪽 연동 키가 아직 설정되지 않았습니다.",
    "ip_not_allowed": "TI 가 hcms 출발지를 허용하지 않습니다.",
    "missing_auth": "TI 가 연동 키 이름을 모르거나 인증 헤더가 빠졌습니다.",
    "stale_timestamp": "서버 시계가 맞지 않아 TI 가 거부했습니다.",
    "bad_signature": "연동 키가 TI 와 다릅니다.",
    "replayed_nonce": "TI 가 중복 요청으로 거부했습니다. 다시 시도하세요.",
    "idempotency_mismatch": "같은 단계가 다른 내용으로 이미 전송됐습니다(관리자 확인 필요).",
    "invalid_request": "TI 가 입력값을 거부했습니다(이메일·이름 형식 확인).",
    "email_in_other_tenant": "이 이메일은 TI 의 다른 고객사에 이미 있습니다 — 다른 주소를 쓰거나 관리자에게 문의하세요.",
    "already_activated": "고객이 이미 비밀번호를 설정했습니다 — 메일을 보내지 않습니다.",
    "tenant_inactive": "TI 고객사가 비활성 상태라 사용자를 추가할 수 없습니다(관리자 확인 필요).",
    "invite_mail_failed": "비밀번호 설정 메일을 보내지 못했습니다. 다시 보내면 새 링크로 보냅니다.",
    "invite_url_missing": "TI 가 비밀번호 설정 링크를 주지 않았습니다. 다시 시도하세요.",
    "invite_url_rejected": "TI 가 준 비밀번호 설정 링크 형식을 hcms 가 받지 않아 메일을 보내지 않았습니다 — 이전에 보낸 링크도 "
                           "TI 에서 폐기됐을 수 있습니다(관리자 확인 필요).",
}
# TI 가 업무 테이블을 바꾸지 않고 거부한 것이 확실한 코드(계약 §6-2 '변경 0') + 보내지도 않은 hcms 코드.
# 이것만 '처리되지 않음'으로 보고 보낸 값을 풀어 준다 — 그 밖의 4xx(idempotency_mismatch, 계약 밖 코드, 봉투 없는 응답)는 불확실
DEFINITIVE_CODES = frozenset({"ip_not_allowed", "missing_auth", "stale_timestamp", "bad_signature", "replayed_nonce",
                              "invalid_request", "not_found", "email_in_other_tenant", "tenant_inactive",
                              "crawling_secret_missing", "crawling_invalid_id"})


# ── 입력 ────────────────────────────────────────────────────────────────

def _check_email(v: Any) -> str:
    v = (v or "").strip().lower() if isinstance(v, str) else ""
    if len(v) > 254 or not EMAIL_RE.fullmatch(v):
        raise ValueError("이메일 형식이 올바르지 않습니다.")
    return v


class ConnectIn(pr._In):
    email: str = Field(max_length=254)
    display_name: str = Field(max_length=200)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _check_email(v)

    @field_validator("display_name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return wl._clean_text(v, "담당자 이름", NAME_MAX)


class InviteIn(pr._In):
    """메일은 ① 에서 연결한 이메일로만(원문을 저장하지 않으므로 다시 받는다) — 해시가 같아야 보낸다."""
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _check_email(v)


def email_hash(normalized: str) -> str:
    """정규화한 이메일의 HMAC-SHA256(키 = SECRET_KEY 에서 용도 이름으로 파생). WealthReach·createsite 해시와 용도가 다르다."""
    key = hmac.new(settings.SECRET_KEY.encode("utf-8"), b"crawling-tenant-user-email", hashlib.sha256).digest()
    return hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def mask_email(normalized: str) -> str:
    """화면 표시용(누구에게 보냈는지 알아볼 정도만): 앞 1글자 + *** @도메인."""
    local, _, domain = normalized.partition("@")
    return f"{local[:1]}***@{domain}"


def external_ref(company_id: int) -> str:
    return f"{EXTERNAL_REF_PREFIX}{int(company_id)}"


# ── 공통 ────────────────────────────────────────────────────────────────

def get_client() -> crawling_client.CrawlingClient:
    """테스트에서 바꿔 끼운다."""
    return crawling_client.get_client()


def require_enabled() -> None:
    if not settings.CRAWLING_PROVISION_ENABLED:
        raise pr.ProvisionError(409, "crawling_disabled", "TI 연동 준비 중입니다(TI 프로비저닝 API 배포 후 켜짐).")


def _definitive(e: CrawlingError) -> bool:
    """TI 가 이 요청을 처리하지 않았다고 확신할 수 있나(그러면 보낸 값을 바꿔도 된다)."""
    if e.code in ("crawling_secret_missing", "crawling_invalid_id"):
        return True  # 요청을 보내지도 않았다
    return 400 <= e.http_status < 500 and e.code in DEFINITIVE_CODES


def _ti_error(e: CrawlingError) -> pr.ProvisionError:
    if e.code == "not_found":
        err = pr.ProvisionError(409, "crawling_state_mismatch", ERROR_MESSAGES["crawling_state_mismatch"])
    elif e.code == "crawling_secret_missing":
        err = pr.ProvisionError(503, e.code, ERROR_MESSAGES[e.code])
    elif e.code == "crawling_invalid_id":
        err = pr.ProvisionError(409, e.code, ERROR_MESSAGES[e.code])
    elif 400 <= e.http_status < 500 and e.code in ERROR_MESSAGES:
        err = pr.ProvisionError(409, e.code, ERROR_MESSAGES[e.code])  # 업무 거부(같은 값으로 다시 보내도 같다)
    else:
        err = pr.ProvisionError(502, e.code, ERROR_MESSAGES.get(e.code, "TI 호출에 실패했습니다."))
    err.ti_definitive = _definitive(e)
    return err


def _bump(link: ServiceLink, status: str) -> None:
    """상태는 앞으로만 간다."""
    if STATUS_RANK.get(status, 0) > STATUS_RANK.get(link.status, 0):
        link.status = status


def _set_ids(link: ServiceLink, **values: Any) -> None:
    ids = dict(link.external_ids or {})  # 새 dict 로 바꿔야 JSON 변경이 저장된다
    ids.update(values)
    link.external_ids = ids


def _key(link: ServiceLink, suffix: str) -> str:
    return f"onb-{link.run_id}-{suffix}"


def _user_key(link: ServiceLink) -> str:
    """사용자 생성 키. 세대 0 = onb-<run>-11-user, 확실한 거부 뒤 값을 풀 때마다 세대가 올라 onb-<run>-11-user-<n>."""
    gen = int((link.params or {}).get("user_key_gen") or 0)
    return _key(link, "11-user" if gen <= 0 else f"11-user-{gen}")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_link(db: Session, site: str, lock: bool = False) -> ServiceLink | None:
    """사이트의 활성 TI 연결(해제된 행은 뺀다 — unlink·사이트 제거가 status='unlinked' 로 남긴다)."""
    q = db.query(ServiceLink).filter(ServiceLink.service == SERVICE, ServiceLink.site == site,
                                     ServiceLink.status != "unlinked")
    if lock:
        q = q.with_for_update()
    return q.first()


def _other_run_error(link: ServiceLink) -> pr.ProvisionError:
    name = (link.params or {}).get("company_name") or "-"
    return pr.ProvisionError(409, "crawling_link_other_run",
                             f"이 사이트는 다른 run({link.run_id}, 고객사 {name})에서 이미 TI 에 연결됐습니다 — "
                             "그 run 화면에서 진행하세요(다른 고객이면 관리자 확인).")


def company_of(db: Session, run: ProvisionRun) -> tuple[int, str]:
    """run 에 연결된 온보딩의 고객 회사(id, 이름). TI 테넌트의 기준이라 없으면 진행하지 않는다."""
    ob = db.get(Onboarding, run.onboarding_seq) if run.onboarding_seq else None
    if ob is None or ob.status == "cancelled" or not ob.company_id:
        raise pr.ProvisionError(409, "onboarding_required",
                                "이 run 이 연결된 온보딩(고객 회사)이 없습니다 — 온보딩 화면에서 이 run 을 연결한 뒤 진행하세요.")
    company = db.get(Company, ob.company_id)
    name = " ".join((company.name or "").split()) if company is not None else ""
    if not name or len(name) > NAME_MAX or CONTROL_RE.search(name):
        raise pr.ProvisionError(409, "company_name_invalid",
                                f"고객 회사 이름이 비었거나 형식이 맞지 않습니다(1~{NAME_MAX}자, 제어문자·<> 불가) — 업체 정보를 고치세요.")
    return company.seq, name


def _lock_link(db: Session, run: ProvisionRun, staff_id: int | None, create: bool) -> ServiceLink:
    """사이트 연결 행을 잠가서 가져온다. 연결 행은 만든 run 의 것이다 — 같은 사이트의 다른 run 이면 409."""
    link = get_link(db, run.site, lock=True)
    if link is None and create:
        now = datetime.now()
        link = ServiceLink(service=SERVICE, run_id=run.id, site=run.site, status="pending", external_ids={},
                           params={}, reissue_attempt=0, created_by=staff_id, created_at=now, updated_at=now)
        db.add(link)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            link = get_link(db, run.site, lock=True)
    if link is not None and link.run_id != run.id:
        raise _other_run_error(link)
    if link is None and create:
        raise pr.ProvisionError(409, "crawling_link_conflict", "동시에 다른 요청이 연결을 만들고 있습니다. 다시 시도하세요.")
    if not create and (link is None or not (link.external_ids or {}).get("tenant_id")):
        raise pr.ProvisionError(409, "tenant_required", "먼저 ① TI 고객사 연결을 하세요.")
    return link


def _call(link: ServiceLink, fn) -> tuple[dict, bool]:
    try:
        data, created = fn(get_client())
    except CrawlingError as e:
        err = _ti_error(e)
        link.last_error = err.code[:255]
        if link.status == "pending":
            link.status = "error"
        raise err from None
    link.last_error = None
    return data, created


def _bad_response(link: ServiceLink, code: str = "crawling_bad_response") -> pr.ProvisionError:
    link.last_error = code
    return pr.ProvisionError(502, code, ERROR_MESSAGES[code])


# ── ① TI 고객사 연결(테넌트 → 사용자) ───────────────────────────────────

def _link_tenant(db: Session, run: ProvisionRun, link: ServiceLink) -> None:
    params = link.params or {}
    if params.get("company_id"):
        company_id, name = int(params["company_id"]), params["company_name"]  # 처음 보낸 값 그대로(드리프트 방지)
    else:
        company_id, name = company_of(db, run)
        link.params = dict(params, company_id=company_id, company_name=name, external_ref=external_ref(company_id))
        db.flush()
    ref = external_ref(company_id)
    data, _ = _call(link, lambda c: c.create_tenant(name, ref, _key(link, "11-tenant")))
    tenant_id = data.get("tenant_id")
    if not isinstance(tenant_id, str) or not ID_RE.fullmatch(tenant_id) or data.get("external_ref") not in (None, ref):
        raise _bad_response(link)
    _set_ids(link, tenant_id=tenant_id, tenant_active=data.get("is_active") is not False)
    _bump(link, "tenant_linked")
    db.flush()  # 사용자 연결이 실패해도 tenant_id 는 남는다(호출자가 commit)


def _link_user(db: Session, link: ServiceLink, req: ConnectIn) -> None:
    h = email_hash(req.email)
    params = link.params or {}
    if link.invite_email_hash and (not hmac.compare_digest(link.invite_email_hash, h)
                                   or params.get("display_name") not in (None, req.display_name)):
        # 같은 세대의 사용자 키로 다른 본문을 보내면 422 idempotency_mismatch
        raise pr.ProvisionError(409, "user_params_locked",
                                "앞 시도의 결과가 불확실해 처음 입력한 이메일·이름으로만 다시 보낼 수 있습니다"
                                "(바꾸려면 관리자에게 문의).")
    # 보내기 전에 주소·이름을 고정한다 — 응답을 못 받아도 TI 에는 이 값으로 사용자가 생겼을 수 있다
    link.invite_email_hash = h
    link.params = dict(params, display_name=req.display_name)
    _set_ids(link, user_email_masked=mask_email(req.email))
    db.flush()
    tenant_id = (link.external_ids or {})["tenant_id"]
    try:
        data, created = _call(link, lambda c: c.create_user(tenant_id, req.email, req.display_name, ROLE,
                                                            _user_key(link)))
    except pr.ProvisionError as e:
        if getattr(e, "ti_definitive", False):
            # 처리되지 않았다(업무 변경 0) — 다른 주소·이름으로 고쳐 보내도 된다. 앞 시도가 불확실했어도 같은 키·같은 본문에
            # 확실한 거부가 왔으면 앞 시도도 처리되지 않은 것이다. 세대를 올려 다음 값은 새 키로 보낸다
            # (TI 가 실패 응답을 멱등 기록에 남겨도 422 idempotency_mismatch 로 막히지 않게). 같은 값을 다시 보내도
            # TI 는 이메일 기준으로 created:false 를 주므로 새 키여도 안전하다.
            rest = {k: v for k, v in (link.params or {}).items() if k != "display_name"}
            link.invite_email_hash = None
            link.params = dict(rest, user_key_gen=int(rest.get("user_key_gen") or 0) + 1)
            _set_ids(link, user_email_masked=None)
        raise
    # 첫 응답의 password_setup_url 은 버린다(계약 §6-3) — 아래에서 data 의 다른 키만 읽고 참조를 끊는다
    user_id = data.get("user_id")
    must_set = data.get("must_set_password")
    role = data.get("role")
    data = None
    if not isinstance(user_id, str) or not ID_RE.fullmatch(user_id) or role not in (None, *crawling_client.ROLES):
        raise _bad_response(link)
    # 같은 테넌트에 이미 있던 사용자면(created:false) role 이 tenant_viewer 일 수 있다 — 받아서 그대로 저장하고 화면에서 경고한다
    _set_ids(link, user_id=user_id, role=role or ROLE, must_set_password=must_set is not False,
             user_created=bool(created), user_linked_at=_now())
    _bump(link, "user_linked")


def connect(db: Session, run_id: str, staff_id: int | None, body: Any) -> ServiceLink:
    """테넌트(없으면) → 사용자(없으면). 이미 둘 다 있으면 TI 를 부르지 않는다."""
    require_enabled()
    run = wl._eligible_run(db, run_id)
    req = pr.parse_model(ConnectIn, body)
    company_of(db, run)  # 온보딩·회사가 없으면 연결 행도 만들지 않는다
    link = _lock_link(db, run, staff_id, create=True)
    if not (link.external_ids or {}).get("tenant_id"):
        _link_tenant(db, run, link)
    if not (link.external_ids or {}).get("user_id"):
        _link_user(db, link, req)
    return link


# ── ② 상태 확인 ─────────────────────────────────────────────────────────

def refresh_status(db: Session, run_id: str, staff_id: int | None) -> ServiceLink:
    """TI GET /tenants/{id} → 이 연결의 사용자 한 명 상태만 남긴다(다른 사용자·이메일은 버린다)."""
    require_enabled()
    run = wl._eligible_run(db, run_id)
    link = _lock_link(db, run, staff_id, create=False)
    ids = link.external_ids or {}
    data, _ = _call(link, lambda c: c.get_tenant(ids["tenant_id"]))
    if data.get("tenant_id") not in (None, ids["tenant_id"]):
        raise _bad_response(link)
    users = data.get("users") if isinstance(data.get("users"), list) else []
    me = next((u for u in users if isinstance(u, dict) and ids.get("user_id") and u.get("user_id") == ids["user_id"]),
              None)
    diag: dict[str, Any] = {
        "tenant_active": data.get("is_active") is not False,
        "user_found": me is not None,
        "user_active": (me.get("is_active") is not False) if me is not None else None,
        "must_set_password": (me.get("must_set_password") is not False) if me is not None else None,
        "last_login_at": wl._iso_or_none(me.get("last_login_at")) if me is not None else None,
        "users_count": len(users),
        "checked_at": _now(),
    }
    users = me = data = None
    link.last_diagnostics = diag
    _set_ids(link, tenant_active=diag["tenant_active"])
    if diag["must_set_password"] is False:
        _set_ids(link, must_set_password=False)
    elif diag["must_set_password"] is True and (ids.get("must_set_password") is False or ids.get("invite_already_active")):
        # TI 관리자가 비밀번호를 초기화했다 — 다시 메일을 보낼 수 있게 표식을 되돌린다
        _set_ids(link, must_set_password=True, invite_already_active=None)
    return link


# ── ③ 비밀번호 설정 메일 ────────────────────────────────────────────────

def _token_part(part: str) -> bool:
    """'token=<값>' 하나뿐인가(다른 인자·& 없음)."""
    return part.startswith("token=") and len(part) > len("token=") and "&" not in part


def _setup_url_ok(url: Any) -> bool:
    """메일에 넣어도 되는 링크인가: https, 허용 호스트(CRAWLING_INVITE_HOSTS), 기본 포트, /password-setup,
    토큰은 #token=<토큰>(Q13 ①) 또는 ?token=<토큰>(Q13 ②·③) 중 정확히 하나. Q13 이 정해지지 않아 둘 다 받는다."""
    if not isinstance(url, str) or CONTROL_RE.search(url):
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    if not (u.scheme == "https" and (u.hostname or "") in settings.crawling_invite_hosts and port in (None, 443)
            and not u.username and not u.password and u.path == "/password-setup"):
        return False
    if u.fragment and not u.query:
        return _token_part(u.fragment)
    if u.query and not u.fragment and "#" not in url:
        return _token_part(u.query)
    return False


def _reinvite_key(link: ServiceLink) -> str:
    """누를 때마다 새 키(무작위 10 hex, 길이 63자 고정). 같은 키는 TI 가 링크 null 로 재생한다."""
    return _key(link, f"13-reinvite-{secrets.token_hex(5)}")


def issue_setup_url(db: Session, link: ServiceLink, email: str) -> tuple[str | None, str | None]:
    """reinvite 로 비밀번호 설정 링크만 새로 받는다(메일은 보내지 않는다) — (setup_url, expires_at).
    개별 발송(send_invite)과 온보딩 13단계 통합 안내 메일(onboarding_welcome)이 같이 쓴다(JOB-2026-10-26-003 에서 떼어 냄).

    email 은 정규화한 주소, link 는 호출자가 잠근 이 run 의 연결 행이다. reinvite 는 이전 링크를 바로 무효화한다.
    (None, None) = 409 already_activated(고객이 이미 비밀번호를 설정함 — 표식만 남기고 메일은 보내지 않는다).
    그 밖의 실패는 ProvisionError. 돌려준 링크는 호출자가 메일에만 넣고 바로 버린다.
    오류 표시(통합 안내 메일이 '이전 링크가 죽었나'를 고르는 데 쓴다): TI 를 부르기 전 확인 실패는 ti_definitive=True,
    reinvite 가 이 사용자에 대해 성공 응답을 준 뒤의 실패(링크 없음·형식 거부)는 ti_reissued=True."""
    ids = link.external_ids or {}
    if not ids.get("user_id"):
        raise _not_sent(pr.ProvisionError(409, "user_required", "먼저 ① TI 고객사 연결(사용자)을 끝내세요."))
    if not link.invite_email_hash or not hmac.compare_digest(link.invite_email_hash, email_hash(email)):
        raise _not_sent(pr.ProvisionError(409, "user_email_changed", "① 에서 연결한 이메일과 다릅니다(같은 주소로 보내세요)."))
    tenant_id, user_id = ids["tenant_id"], ids["user_id"]

    setup_url: str | None = None
    expires_at: str | None = None
    reissued = False  # 이 사용자의 reinvite 가 성공 응답을 줬다 = 이전 링크는 이미 무효
    for _ in range(MAX_INVITE_TRIES):
        # 번호는 호출 전에 저장한다 — 응답을 못 받아도 다음 시도는 새 키
        link.reissue_attempt = int(link.reissue_attempt or 0) + 1
        db.flush()
        idem = _reinvite_key(link)
        try:
            data, _ = _call(link, lambda c: c.reinvite(tenant_id, user_id, idem))
        except pr.ProvisionError as e:
            if e.code == "already_activated":
                # 고객이 이미 비밀번호를 정했다 — 실패가 아니다(메일을 보내지 않고 표시만)
                link.last_error = None
                _set_ids(link, invite_already_active=True, must_set_password=False)
                _bump(link, "invited")
                return None, None
            e.ti_reissued = reissued  # 앞 시도가 성공했으면 이전 링크는 이미 죽었다
            raise
        setup_url = data.get("password_setup_url") if isinstance(data.get("password_setup_url"), str) else None
        expires_at = wl._iso_or_none(data.get("expires_at")) or expires_at
        other_user = data.get("user_id") not in (None, user_id)
        data = None  # 응답 dict 에 남은 링크 참조를 끊는다
        if other_user:
            # 다른 사용자의 링크를 이 연결의 이메일로 보내지 않는다(이 사용자의 링크가 바뀌었는지는 알 수 없다)
            setup_url = None
            raise _bad_response(link)
        reissued = True
        if setup_url:
            break
    if not setup_url:
        err = _bad_response(link, "invite_url_missing")
        err.ti_reissued = reissued
        raise err
    if not _setup_url_ok(setup_url):
        setup_url = None
        logger.warning("crawling invite url rejected (format)")  # 링크 값은 남기지 않는다
        err = _bad_response(link, "invite_url_rejected")
        err.ti_reissued = reissued
        raise err
    return setup_url, expires_at


def _not_sent(err: pr.ProvisionError) -> pr.ProvisionError:
    """TI 를 부르기 전에 멈춘 오류 — 처리된 것이 없다(이전 링크는 살아 있다)."""
    err.ti_definitive = True
    return err


def mark_invite_sent(link: ServiceLink, expires_at: str | None) -> None:
    """메일을 보낸 뒤에만 부른다 — 보낸 시각·만료만 남긴다(링크 없음)."""
    _set_ids(link, invite_sent_at=_now(), invite_expires_at=expires_at)
    link.last_error = None
    _bump(link, "invited")


def send_invite(db: Session, run_id: str, staff_id: int | None, body: Any) -> ServiceLink:
    """reinvite 로 새 링크를 받아 hcms 메일로만 보내고 버린다. 409 already_activated = 이미 비밀번호를 설정함(메일 안 보냄)."""
    require_enabled()
    run = wl._eligible_run(db, run_id)
    req = pr.parse_model(InviteIn, body)
    link = _lock_link(db, run, staff_id, create=False)
    setup_url, expires_at = issue_setup_url(db, link, req.email)
    if setup_url is None:
        return link  # 이미 비밀번호를 설정함 — 메일을 보내지 않는다
    try:
        email_service.send_ti_invite(req.email, (link.params or {}).get("company_name"), setup_url,
                                     wl._expires_label(expires_at))
    except Exception as e:  # noqa: BLE001 — 예외 문구에 주소·링크가 섞일 수 있어 종류만 남긴다
        logger.warning("crawling invite mail failed: %s", type(e).__name__)
        link.last_error = "invite_mail_failed"
        raise pr.ProvisionError(502, "invite_mail_failed", ERROR_MESSAGES["invite_mail_failed"]) from None
    finally:
        setup_url = None
    mark_invite_sent(link, expires_at)
    return link


# ── 연결 해제 (hcms 기록만) ─────────────────────────────────────────────

def unlink(db: Session, run_id: str, staff_id: int | None, req: wl.UnlinkIn) -> ServiceLink:
    """이 run 의 활성 TI 연결을 해제한다(wealthreach_link.unlink 와 같은 모양, JOB-2026-10-26-012).

    TI 는 부르지 않는다(원격 비활성 API 가 아직 없다 — 설계 D1). 행은 지우지 않고 status='unlinked' 로 남긴다.
    직원용 개별 해제 API·버튼은 아직 없고 사이트 제거 정리(site_remove)가 쓴다 — 비밀번호 확인은 부르는 쪽 몫이다."""
    run = pr.get_run(db, run_id)
    if not req.confirm_site or req.confirm_site != (run.site or "").lower():
        raise pr.ProvisionError(422, "confirm_site_mismatch", "확인용 사이트 이름이 이 run 의 사이트와 다릅니다.")
    link = get_link(db, run.site, lock=True)
    if link is None:
        raise pr.ProvisionError(409, "not_linked", "이 run 에는 해제할 TI 연결이 없습니다.")
    if link.run_id != run.id:
        raise _other_run_error(link)
    wl.mark_unlinked(link, staff_id, req.reason)
    db.flush()
    return link


# ── 응답 모양 ───────────────────────────────────────────────────────────

PUBLIC_IDS = ("tenant_id", "tenant_active", "user_id", "role", "user_email_masked", "must_set_password",
              "user_created", "user_linked_at", "invite_sent_at", "invite_expires_at", "invite_already_active")
PUBLIC_PARAMS = ("company_id", "company_name", "external_ref", "display_name")


def link_view(link: ServiceLink | None) -> dict | None:
    if link is None:
        return None
    ids = link.external_ids or {}
    params = link.params or {}
    return {
        "status": link.status,
        "run_id": link.run_id,
        "external_ids": {k: ids.get(k) for k in PUBLIC_IDS},
        "params": {k: params.get(k) for k in PUBLIC_PARAMS},
        "last_diagnostics": link.last_diagnostics,
        "last_error": link.last_error,
        "last_error_message": ERROR_MESSAGES.get(link.last_error or "") if link.last_error else None,
        "reissue_attempt": int(link.reissue_attempt or 0),
        "created_at": pr._iso(link.created_at),
        "updated_at": pr._iso(link.updated_at),
    }


def status_view(db: Session, run_id: str) -> dict:
    run = pr.get_run(db, run_id)
    link = get_link(db, run.site)
    own = link is not None and link.run_id == run.id
    company: dict | None = None
    company_error: str | None = None
    try:
        cid, name = company_of(db, run)
        company = {"company_id": cid, "company_name": name, "external_ref": external_ref(cid)}
    except pr.ProvisionError as e:
        company_error = e.code
    return {
        "enabled": bool(settings.CRAWLING_PROVISION_ENABLED),
        "run_status": run.status,
        "dry_run": bool((run.params or {}).get("dry_run")),
        "preflight_only": bool(run.preflight_only),
        # 테넌트 기준 회사(온보딩 업체). 연결을 만든 뒤에는 link.params 의 고정값이 기준이다
        "company": company,
        "company_error": company_error,
        "link": link_view(link) if own else None,
        "other_run": None if link is None or own else {
            "run_id": link.run_id, "company_name": (link.params or {}).get("company_name"), "status": link.status},
    }
