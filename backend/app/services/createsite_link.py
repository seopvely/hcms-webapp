# backend/app/services/createsite_link.py
"""사이트 run → createsite 등록 (incident-hub JOB-2026-10-24-031, 설계서 createsite_spec §1·§2).

단계(온보딩 5·6·7·10):
  ① 사이트 등록(POST /sites) → ② SSH 키 발급(POST /sites/{id}/ssh-keypair) + 설치(맥미니 러너 pubkey run)
  → ③ SSH 확인(POST /sites/{id}/ssh-test) → ④ usersite 첫 코드 배포(POST /sites/{id}/code-deploy + 상태 GET)
  → ⑤ 고객 계정(POST /customers + /sites/{id}/members)
  → ⑥ 비밀번호 설정 메일(POST /customers/{admin_id}/invite + hcms 메일) → ⑦ 트래커 반영(PUT /sites/{id}/tracking)
- ④ 코드 배포(createsite todevelope.md 추가 요청 E): add.sh 스캐폴드에는 /api/sync 가 없어 배포 전 트래커 push 는 늘
  push_failed 다. createsite 가 백그라운드로 배포하고(202 + deploy_id) hcms 는 연결 조회 때 상태를 다시 읽는다.
- 연결 행은 service_link(service='createsite') — WealthReach 연결(wealthreach_link)과 같은 테이블·같은 규칙이다:
  사이트당 활성 1행, 그 행을 만든 run 에만 속한다(같은 사이트의 다른 run 은 409 createsite_link_other_run).
- hcms_ref = run.id, Idempotency-Key = onb-<run_id>-<단계>. 같은 키+같은 본문은 createsite 가 처음 응답을 재생하고
  같은 키+다른 본문은 422 idempotency_conflict 다. 그래서 결과가 불확실한 고객 계정 호출은 그때 보낸 이메일(해시)을 고정한다.
- 내부(web2) 사이트의 배포 공개키 설치에는 web2 sudo 가 필요하고 그것은 맥미니 러너만 가진다 → hcms 가 후속 run
  (mode='pubkey', 단계 1개 'SSH 키 설치')을 만든다. 그 run 이 dry-run 아닌 done 이고 지문이 같으면 '키 설치됨'으로 본다
  (조회 때 계산 — status_view·온보딩 단계). 외부 서버 키 등록(ssh-provision-key)은 러너 키 전용이라 아직 지원하지 않는다.
- setup_url(비밀번호 설정 토큰 평문)은 지역 변수로만 다룬다: DB·감사·로그·응답·예외 메시지에 넣지 않고 메일 함수에만 넘긴다.
  https + CREATESITE_INVITE_HOSTS 호스트 + /password-setup + #token= 조각일 때만 메일에 넣는다.
- 이메일 원문은 저장하지 않는다(정규화한 값의 HMAC-SHA256 과 화면용 가린 주소만). createsite 에 보내는 hcms_customer_ref 는
  'hcms-email-' + sha256(정규화 이메일)[:24] — 같은 고객이 여러 사이트를 가져도 createsite 계정은 하나다.
  이 값은 키 없는 해시라 추측한 주소로 맞춰 볼 수 있다 → hcms 에는 저장·응답하지 않고 ④ 에서 받은 이메일로 그때 계산한다.
- 상태는 앞으로만 간다(error 는 last_error 로). 단계 완료 판단(온보딩)은 상태 순위가 아니라 external_ids 의 표식으로 한다
  (③ 을 건너뛰고 ④ 를 해도 '③ 끝남'으로 보이지 않게).
"""
import base64
import hashlib
import hmac
import logging
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.provision import ACTIVE_STATUSES, ProvisionRun
from app.models.service_link import ServiceLink
from app.services import createsite_client
from app.services import email as email_service
from app.services import provision_runs as pr
from app.services import wealthreach_link as wl
from app.services.createsite_client import CreatesiteError

logger = logging.getLogger(__name__)

SERVICE = "createsite"
API = "/api/internal/provision"
STATUS_RANK = {"error": -1, "pending": 0, "site_registered": 1, "key_issued": 2, "key_installed": 3, "ssh_ok": 4,
               "customer_linked": 5, "invited": 6}
MAX_INVITE_TRIES = 3
INVITE_EXPIRES_HOURS = 72
# 내부 호스팅 대상 = web2 하나(createsite provision_validation.INTERNAL_HOST 와 같다 — 그 밖의 IP 는 외부로 판정된다)
INTERNAL_SERVER_IP = "192.168.0.12"
APP_PORT_MIN, APP_PORT_MAX = 8000, 10000  # createsite app_port 와 같은 범위
DB_TYPES = {"postgresql": "postgresql", "mysql": "mysql", "mariadb": "mysql"}
PUBKEY_ACTIONS = ("added", "replaced", "skipped")  # 러너 완료 result.action(addsite install-pubkey 결과)

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
FINGERPRINT_RE = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}$")
HOST_KEY_TYPES = frozenset({"ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
                            "ssh-rsa", "rsa-sha2-256", "rsa-sha2-512"})  # createsite HOST_KEY_TYPES 와 같다


def external_key_server(run: ProvisionRun) -> dict | None:
    """외부 사이트 키 설치(JOB-2026-11-05-023)를 할 수 있으면 설치 run 에 넘길 ext(ip·port·user·alias), 아니면 None.

    맥미니가 비밀번호를 아는 서버(KNOWN_EXT_SERVERS alias)만 — 직접 입력한 서버는 키 설치 때 비밀번호를 다시 받지 않으므로 안 된다.
    설치 run 은 부모 run 의 host key 지문으로 접속 전에 다시 확인한다."""
    p = run.params or {}
    ext, fp = p.get("ext"), p.get("host_fingerprint")
    if run.target == "internal" or not isinstance(ext, dict) or not isinstance(fp, str) or not FINGERPRINT_RE.fullmatch(fp):
        return None
    alias = ext.get("alias")
    if not isinstance(alias, str) or alias not in pr.KNOWN_EXT_SERVERS:
        return None
    return {k: ext[k] for k in ("alias", "ip", "port", "user") if k in ext}


def external_host_key_type(run: ProvisionRun) -> str | None:
    """외부 사이트 run 의 host key 형식(러너가 addsite preflight 기록에서 옮긴 값, JOB-2026-11-05-022). 없거나 모르는 형식이면 None."""
    kt = (run.result or {}).get("host_key_type") or (run.params or {}).get("host_key_type")
    return kt if isinstance(kt, str) and kt in HOST_KEY_TYPES else None
# ed25519 공개키 blob = 길이(4)+"ssh-ed25519"(11)+길이(4)+키(32) = 51바이트 → base64 68자(채움 없음).
# 앞 25자는 blob 앞부분(형식 이름·키 길이 0x20)이라 고정이다. 주석은 createsite 사이트 uuid
PUBKEY_LINE_RE = re.compile(r"^ssh-ed25519 (AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}) "
                            r"templatesite-deploy-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
PUBKEY_BLOB_PREFIX = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
MARKER_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
PUSH_DETAIL_RE = re.compile(r"^[A-Za-z0-9 _.:-]{1,40}$")  # createsite 고정 코드(sync_disabled, HTTP 200 ...)만 저장
EMAIL_RE = wl.EMAIL_RE
CONTROL_RE = wl.CONTROL_RE

# createsite 오류 코드 → 직원 화면 문구(상대 message 는 쓰지 않는다)
ERROR_MESSAGES = {
    "createsite_unreachable": "createsite 에 연결할 수 없습니다. 잠시 뒤 다시 시도하세요.",
    "createsite_bad_response": "createsite 응답 형식이 올바르지 않습니다.",
    "createsite_error": "createsite 가 알 수 없는 오류를 돌려줬습니다.",
    "createsite_secret_missing": "createsite 연동 키 파일이 없어 호출할 수 없습니다(관리자에게 문의).",
    "createsite_state_mismatch": "createsite 에 이 사이트·계정이 없습니다(hcms 기록과 다름 — 관리자 확인 필요).",
    "disabled": "createsite 쪽 내부 API 가 꺼져 있습니다.",
    "ip_not_allowed": "createsite 가 hcms 출발지를 허용하지 않습니다.",
    "endpoint_not_allowed": "createsite 가 이 연동 키로는 이 호출을 허용하지 않습니다.",
    "stale_timestamp": "서버 시계가 맞지 않아 createsite 가 거부했습니다.",
    "bad_signature": "연동 키가 createsite 와 다릅니다.",
    "nonce_replay": "createsite 가 중복 요청으로 거부했습니다. 다시 시도하세요.",
    "idempotency_conflict": "같은 단계가 다른 내용으로 이미 전송됐습니다(관리자 확인 필요).",
    "idempotency_reissue_required": "초대 링크 발급 요청 키가 이미 쓰였습니다. 다시 누르면 새 링크로 보냅니다.",
    "validation_error": "createsite 가 입력값을 거부했습니다(사이트 run 결과 확인).",
    "conflict": "createsite 에 같은 사이트·도메인·계정이 다른 값으로 이미 있습니다(관리자 확인 필요).",
    "rate_limited": "createsite 요청이 너무 많습니다. 잠시 뒤 다시 시도하세요.",
    "ssh_failed": "createsite 가 사이트 서버에 SSH 로 접속하지 못했습니다.",
    "host_key_mismatch": "서버 host key 가 등록한 지문과 다릅니다(서버 재설치·중간자 여부 확인 필요).",
    "internal_error": "createsite 처리 중 오류가 났습니다.",
    "email_in_use_by_staff": "직원 계정이 이미 쓰는 이메일입니다 — 고객용 다른 주소를 쓰세요.",
    "not_customer": "createsite 계정이 고객 계정이 아닙니다(관리자 확인 필요).",
    "ssh_key_not_registered": "createsite 에 SSH 키가 아직 등록되지 않았습니다(② 를 먼저 하세요).",
    "pubkey_line_invalid": "createsite 가 준 공개키 형식이 올바르지 않습니다.",
    "invite_mail_failed": "비밀번호 설정 메일을 보내지 못했습니다. 다시 보내면 새 링크로 보냅니다.",
    "invite_url_missing": "createsite 가 비밀번호 설정 링크를 주지 않았습니다. 다시 시도하세요.",
    "code_deploy_disabled": "가져온 사이트·Vite 스택 사이트는 createsite 가 코드를 배포하지 않습니다.",
    "deploy_running": "이 사이트에 다른 배포·트래커 반영이 진행 중입니다. 끝난 뒤 다시 시도하세요.",
    "deploy_in_progress": "이 사이트에 코드 배포가 진행 중입니다. 끝난 뒤 다시 시도하세요.",
    # 사이트 제거(createsite 추가 요청 F, JOB-2026-10-28-014)
    "site_deactivated": "createsite 에서 비활성화된 사이트입니다.",
    "purge_requires_deactivated": "createsite 는 비활성화한 사이트만 영구 삭제할 수 있습니다.",
    "purge_not_allowed": "createsite 가 이 사이트의 영구 삭제를 허용하지 않습니다(시험 사이트·허용 목록 확인).",
    "site_purged": "createsite 에서 이미 영구 삭제된 사이트입니다.",
}
# 코드 배포 상태 조회 값(createsite 고정 코드) — 이 밖의 값은 저장하지 않는다
CODE_DEPLOY_STATUSES = ("queued", "running", "succeeded", "failed")
CODE_DEPLOY_ACTIVE = ("queued", "running")
CODE_DEPLOY_STEP_STATUSES = ("ok", "skipped", "failed", "pending")
CODE_DEPLOY_MAX_STEPS = 30
# 이 코드는 createsite 가 요청을 처리하지 않았다는 확신이 없다(서버 쪽 처리 중 오류) — 보낸 값을 풀어 주지 않는다
AMBIGUOUS_CODES = frozenset({"internal_error"})


# ── 입력 ────────────────────────────────────────────────────────────────

def _check_email(v: str) -> str:
    v = (v or "").strip().lower() if isinstance(v, str) else ""
    if len(v) > 254 or not EMAIL_RE.fullmatch(v):
        raise ValueError("이메일 형식이 올바르지 않습니다.")
    return v


class CustomerIn(pr._In):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        return _check_email(v)


class InviteIn(CustomerIn):
    """⑤ 는 ④ 와 같은 이메일을 다시 받는다(원문을 저장하지 않으므로) — 해시가 같아야 보낸다."""


class TrackingIn(pr._In):
    push: bool = True


def email_hash(normalized: str) -> str:
    """정규화한 이메일의 HMAC-SHA256(키 = SECRET_KEY 에서 용도 이름으로 파생). WealthReach 초대 해시와 용도가 다르다."""
    key = hmac.new(settings.SECRET_KEY.encode("utf-8"), b"createsite-customer-email", hashlib.sha256).digest()
    return hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def customer_ref(normalized: str) -> str:
    """createsite hcms_customer_ref — 이메일이 같으면 사이트가 달라도 같은 값(같은 createsite 계정)."""
    return "hcms-email-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


def mask_email(normalized: str) -> str:
    """화면 표시용(누구에게 보냈는지 알아볼 정도만): 앞 1글자 + *** @도메인."""
    local, _, domain = normalized.partition("@")
    return f"{local[:1]}***@{domain}"


def check_pubkey_line(line: Any, site_id: str) -> str:
    """createsite 공개키 한 줄 검사 → OpenSSH 형식 지문(SHA256:<base64 43자>). 틀리면 ValueError.

    정규식 + base64 해독한 blob 구조 + 주석의 사이트 uuid 가 이 연결의 site_id 와 같은지까지 본다."""
    m = PUBKEY_LINE_RE.fullmatch(line) if isinstance(line, str) else None
    if m is None or m.group(2) != (site_id or "").lower():
        raise ValueError("공개키 형식")
    try:
        blob = base64.b64decode(m.group(1), validate=True)
    except ValueError:
        raise ValueError("공개키 형식") from None
    if len(blob) != 51 or not blob.startswith(PUBKEY_BLOB_PREFIX):
        raise ValueError("공개키 형식")
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")


# ── 공통 ────────────────────────────────────────────────────────────────

def get_client(**kw: Any) -> createsite_client.CreatesiteClient:
    """테스트에서 바꿔 끼운다. kw(timeout·max_retries)가 있으면 그 값으로 만든다(사이트 제거 정리의 짧은 호출)."""
    return createsite_client.CreatesiteClient(**kw) if kw else createsite_client.get_client()


def require_enabled() -> None:
    if not settings.CREATESITE_PROVISION_ENABLED:
        raise pr.ProvisionError(409, "createsite_disabled",
                                "createsite 연동 준비 중입니다(createsite 내부 API 확인 후 켜짐).")


def _definitive(e: CreatesiteError) -> bool:
    """createsite 가 이 요청을 처리하지 않았다고 확신할 수 있나(그러면 보낸 값을 바꿔도 된다)."""
    if e.code == "createsite_secret_missing":
        return True  # 요청을 보내지도 않았다
    return 400 <= e.http_status < 500 and e.code not in AMBIGUOUS_CODES


def _cs_error(e: CreatesiteError) -> pr.ProvisionError:
    if e.code == "not_found":
        err = pr.ProvisionError(409, "createsite_state_mismatch", ERROR_MESSAGES["createsite_state_mismatch"])
    elif e.code == "createsite_secret_missing":
        err = pr.ProvisionError(503, e.code, ERROR_MESSAGES[e.code])
    elif 400 <= e.http_status < 500 and e.code in ERROR_MESSAGES:
        err = pr.ProvisionError(409, e.code, ERROR_MESSAGES[e.code])  # 업무 거부(같은 값으로 다시 보내도 같다)
    else:
        err = pr.ProvisionError(502, e.code, ERROR_MESSAGES.get(e.code, "createsite 호출에 실패했습니다."))
    err.cs_definitive = _definitive(e)
    err.cs_details = e.details  # ERROR_DETAIL_KEYS 만(deploy_running 의 deploy_id 등)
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


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_link(db: Session, site: str, lock: bool = False) -> ServiceLink | None:
    """사이트의 활성 createsite 연결(해제된 행은 뺀다 — unlink·사이트 제거가 status='unlinked' 로 남긴다)."""
    q = db.query(ServiceLink).filter(ServiceLink.service == SERVICE, ServiceLink.site == site,
                                     ServiceLink.status != "unlinked")
    if lock:
        q = q.with_for_update()
    return q.first()


def _eligible_run(db: Session, run_id: str) -> ProvisionRun:
    run = pr.get_run(db, run_id)
    if run.mode not in pr.SITE_MODES:
        raise pr.ProvisionError(409, "run_not_site", "사이트 생성/가져오기 run 에서만 연결할 수 있습니다.")
    if run.preflight_only or run.status != "done":
        raise pr.ProvisionError(409, "run_not_done", "사이트 생성이 끝난 run 에서만 연결할 수 있습니다.")
    if (run.params or {}).get("dry_run"):
        raise pr.ProvisionError(409, "dry_run_run", "dry-run 실행이라 연결할 수 없습니다(실제 사이트가 없음).")
    pr.require_not_removed(db, run)  # 제거됨·제거 중(JOB-2026-10-26-012) — 지워진 계정에 키 설치 run 을 만들지 않는다
    # Vite 프론트 스택(Rust·Java·Python·Go)도 등록한다(JOB-2026-12-08-009, createsite 터미널용). 템플릿 코드가 그 사이트를
    # 덮어쓰지 않게 site_payload 가 code_deploy=false 로 보낸다(가져온 사이트와 같은 방식 — createsite 가 배포·동기화를 409 로 막는다)
    return run


def _other_run_error(link: ServiceLink) -> pr.ProvisionError:
    return pr.ProvisionError(409, "createsite_link_other_run",
                             f"이 사이트는 다른 run({link.run_id})에서 이미 createsite 에 등록됐습니다 — "
                             "그 run 화면에서 진행하세요(다른 고객이면 관리자 확인).")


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
    if link is None or not (link.external_ids or {}).get("site_id"):
        raise pr.ProvisionError(409, "site_required", "먼저 ① 사이트 등록을 하세요.")
    return link


def _call(link: ServiceLink, method: str, path: str, template: str, payload: Any | None = None,
          idem: str | None = None, client_kw: dict | None = None) -> tuple[dict, bool]:
    try:
        data, created = get_client(**(client_kw or {})).request(method, path, payload, idempotency_key=idem, template=template,
                                             allow_no_key=idem is None)
    except CreatesiteError as e:
        err = _cs_error(e)
        link.last_error = err.code[:255]
        if link.status == "pending":
            link.status = "error"
        raise err from None
    link.last_error = None
    return data, created


def _bad_response(link: ServiceLink, code: str = "createsite_bad_response") -> pr.ProvisionError:
    link.last_error = code
    return pr.ProvisionError(502, code, ERROR_MESSAGES[code])


def pubkey_run_of(db: Session, link: ServiceLink | None) -> ProvisionRun | None:
    """연결의 SSH 키 설치 run(없으면 None). 온보딩 단계 계산도 쓴다."""
    rid = ((link.external_ids or {}) if link is not None else {}).get("pubkey_run_id")
    return db.get(ProvisionRun, rid) if isinstance(rid, str) and pr.is_uuid(rid) else None


def key_installed(link: ServiceLink | None, prun: ProvisionRun | None) -> bool:
    """키 설치 run 이 실제로(dry-run 아님) 끝났고 결과 지문이 이 연결의 공개키 지문과 같은가."""
    if link is None:
        return False
    ids = link.external_ids or {}
    if ids.get("key_installed_at"):
        return True
    if prun is None or prun.status != "done" or (prun.params or {}).get("dry_run"):
        return False
    res = prun.result or {}
    if res.get("dry_run") is not False:  # 러너 결과의 dry_run 도 본다(params 와 다르면 결과를 믿지 않는다)
        return False
    fp = ids.get("public_key_fingerprint")
    return bool(fp) and res.get("public_key_fingerprint") == fp and res.get("action") in PUBKEY_ACTIONS


def _sync_key(db: Session, link: ServiceLink) -> ProvisionRun | None:
    """동작 전에 설치 run 결과를 연결 행에 옮긴다(조회는 계산만 한다)."""
    prun = pubkey_run_of(db, link)
    if key_installed(link, prun) and not (link.external_ids or {}).get("key_installed_at"):
        _set_ids(link, key_installed_at=_now())
        _bump(link, "key_installed")
    return prun


# ── ① 사이트 등록 ────────────────────────────────────────────────────────

def _result_error(what: str) -> pr.ProvisionError:
    return pr.ProvisionError(409, "run_result_invalid", f"사이트 run 결과의 {what} 값이 없거나 형식이 다릅니다.")


def _port(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not APP_PORT_MIN <= v <= APP_PORT_MAX:
        raise _result_error(what)
    return v


def site_payload(run: ProvisionRun) -> dict:
    """run.result(러너 완료 결과)·params 에서 POST /sites 본문을 만든다. createsite 가 거부할 값은 여기서 먼저 막는다."""
    r = run.result or {}
    p = run.params or {}
    server_ip = r.get("server_ip")
    try:
        pr._check_ipv4(server_ip if isinstance(server_ip, str) else "")
    except ValueError:
        raise _result_error("server_ip") from None
    backend, frontend = _port(r.get("backend_port"), "backend_port"), _port(r.get("frontend_port"), "frontend_port")
    if backend == frontend:
        raise _result_error("backend_port·frontend_port")
    user = r.get("ssh_username") or r.get("user")
    if not isinstance(user, str) or not pr.USER_RE.fullmatch(user):
        raise _result_error("ssh_username")
    deploy_path = r.get("ssh_deploy_path") or f"/home/{user}"
    if deploy_path != f"/home/{user}":  # createsite 는 정확히 /home/<ssh_username> 만 받는다(code_deploy 가 덮어쓴다)
        raise _result_error("ssh_deploy_path")
    engine = r.get("db_engine") or p.get("db_type")
    engine = engine.strip().lower() if isinstance(engine, str) else ""
    if engine == "none":
        raise pr.ProvisionError(409, "db_none", "DB 없는 사이트는 createsite 에 등록할 수 없습니다(createsite 사이트 등록에 DB 종류가 필요).")
    if engine not in DB_TYPES:
        raise _result_error("db_engine")

    ssh_port = 22
    if run.target == "internal":
        if server_ip != INTERNAL_SERVER_IP:
            raise _result_error("server_ip(내부 사이트는 web2)")
        fp, key_type = settings.CREATESITE_INTERNAL_HOST_FINGERPRINT, settings.CREATESITE_INTERNAL_HOST_KEY_TYPE
    else:
        if server_ip == INTERNAL_SERVER_IP:
            raise _result_error("server_ip(외부 사이트인데 web2)")
        fp = p.get("host_fingerprint")
        key_type = r.get("host_key_type") or p.get("host_key_type")
        if not key_type:
            raise pr.ProvisionError(409, "host_key_type_unknown",
                                    "외부 사이트 host key 형식 미확인 — 이 run 결과에 host key 형식이 없어 등록할 수 없습니다"
                                    "(2026-11-05 러너 수정 전 실행이면 관리자 확인).")
        port = (p.get("ext") or {}).get("port")
        if isinstance(port, int) and not isinstance(port, bool):
            ssh_port = port
        if not (ssh_port == 22 or 1024 <= ssh_port <= 65535):
            raise _result_error("SSH 포트(22 또는 1024~65535)")
    if not isinstance(fp, str) or not FINGERPRINT_RE.fullmatch(fp):
        raise pr.ProvisionError(409, "host_key_unknown", "host key 지문이 없거나 형식이 다릅니다(SHA256:...).")
    if key_type not in HOST_KEY_TYPES:
        raise pr.ProvisionError(409, "host_key_type_unknown", "지원하지 않는 host key 형식입니다.")
    return {
        "hcms_ref": run.id, "name": run.site, "domain": run.site, "server_ip": server_ip,
        "server_port": backend, "frontend_port": frontend, "ssh_username": user, "ssh_port": ssh_port,
        "ssh_deploy_path": deploy_path, "db_type": DB_TYPES[engine], "host_fingerprint": fp,
        # 코드 배포는 새로 만든 기본 스택(Next.js+FastAPI usersite)만. 가져온 사이트·Vite 스택은 등록만 한다
        "host_key_type": key_type, "code_deploy": run.mode == "create" and pr.run_stack(run) == pr.DEFAULT_STACK,
    }


def register_site(db: Session, run_id: str, staff_id: int | None) -> ServiceLink:
    require_enabled()
    run = _eligible_run(db, run_id)
    link = get_link(db, run.site, lock=True)
    if link is not None and link.run_id != run.id:
        raise _other_run_error(link)
    if link is not None and (link.external_ids or {}).get("site_id"):
        return link  # 이미 등록했다 — 다시 부르지 않는다
    payload = site_payload(run)
    if link is None:
        now = datetime.now()
        link = ServiceLink(service=SERVICE, run_id=run.id, site=run.site, status="pending", external_ids={},
                           params={}, reissue_attempt=0, created_by=staff_id, created_at=now, updated_at=now)
        db.add(link)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            link = get_link(db, run.site, lock=True)
            if link is None or link.run_id != run.id:
                raise _other_run_error(link) if link is not None else pr.ProvisionError(
                    409, "createsite_link_conflict", "동시에 다른 요청이 연결을 만들고 있습니다. 다시 시도하세요.") from None
    if (link.external_ids or {}).get("site_id"):
        return link  # 이미 등록했다 — 다시 부르지 않는다
    # 등록한 값(비밀 없음)을 남긴다 — ③ 에서 host key 지문을 비교하고 화면에 보여 준다
    link.params = {k: v for k, v in payload.items() if k != "hcms_ref"}
    db.flush()
    data, _ = _call(link, "POST", f"{API}/sites", f"{API}/sites", payload, _key(link, "5-site"))
    site_id = data.get("site_id")
    if not isinstance(site_id, str) or not UUID_RE.fullmatch(site_id) or data.get("hcms_ref") not in (None, run.id):
        raise _bad_response(link)
    _set_ids(link, site_id=site_id)
    _bump(link, "site_registered")
    return link


# ── ② SSH 키 발급 + 설치 run ─────────────────────────────────────────────

def issue_key(db: Session, run_id: str, staff_id: int | None) -> ServiceLink:
    require_enabled()
    run = _eligible_run(db, run_id)
    link = _lock_link(db, run, staff_id, create=False)
    ext = None
    if run.target != "internal":
        ext = external_key_server(run)
        if ext is None:
            raise pr.ProvisionError(409, "external_key_unsupported",
                                    "직접 입력한 외부 서버는 키 등록을 지원하지 않습니다(맥미니가 아는 외부 서버 목록에서 고른 사이트만).")
    prun = _sync_key(db, link)
    ids = link.external_ids or {}
    if ids.get("key_installed_at"):
        return link
    site_id = ids["site_id"]
    if not ids.get("public_key_line"):
        path, tmpl = f"{API}/sites/{site_id}/ssh-keypair", f"{API}/sites/{{site_id}}/ssh-keypair"
        data, _ = _call(link, "POST", path, tmpl, {}, _key(link, "6-keypair"))
        line, fp = data.get("public_key_line"), data.get("public_key_fingerprint")
        try:
            computed = check_pubkey_line(line, site_id)
        except ValueError:
            raise _bad_response(link, "pubkey_line_invalid") from None
        if fp != computed:  # createsite 가 준 지문도 같은 공개키에서 나온 OpenSSH 형식이어야 한다
            raise _bad_response(link, "pubkey_line_invalid")
        marker = data.get("marker") if isinstance(data.get("marker"), str) and MARKER_RE.fullmatch(data["marker"]) else None
        _set_ids(link, public_key_line=line, public_key_fingerprint=fp, marker=marker, key_issued_at=_now())
        _bump(link, "key_issued")
        db.flush()  # 설치 run 생성이 실패해도 공개키는 남는다(호출자가 commit)
        ids = link.external_ids or {}
        prun = None  # 새 키 — 앞 설치 run 은 다른 키다
    if prun is not None and prun.status in ACTIVE_STATUSES:
        return link  # 설치 run 이 진행 중 — 그대로 둔다
    # 설치 run 이 없거나, 실패·취소·dry-run·다른 지문으로 끝났다 → 새로 만든다(진행 중인 같은 run 이 있으면 그것을 돌려준다)
    new = pr.create_pubkey_run(db, run, staff_id, ids["public_key_line"], ids["public_key_fingerprint"], ext=ext)
    _set_ids(link, pubkey_run_id=new.id)
    return link


# ── ③ SSH 확인 ──────────────────────────────────────────────────────────

def ssh_test(db: Session, run_id: str, staff_id: int | None) -> ServiceLink:
    require_enabled()
    run = _eligible_run(db, run_id)
    link = _lock_link(db, run, staff_id, create=False)
    _sync_key(db, link)
    ids = link.external_ids or {}
    if not ids.get("key_installed_at"):
        raise pr.ProvisionError(409, "key_required", "먼저 ② SSH 키 발급·설치를 끝내세요(설치 run 완료 후).")
    path, tmpl = f"{API}/sites/{ids['site_id']}/ssh-test", f"{API}/sites/{{site_id}}/ssh-test"
    try:
        data, _ = _call(link, "POST", path, tmpl, {})  # ssh-test 는 멱등키를 받지 않는다(상태를 바꾸지 않음)
    except pr.ProvisionError as e:
        if e.code == "conflict":  # createsite 409 conflict = 키 미등록·지문 없음
            link.last_error = "ssh_key_not_registered"
            raise pr.ProvisionError(409, "ssh_key_not_registered", ERROR_MESSAGES["ssh_key_not_registered"]) from None
        raise
    if data.get("ok") is not True:
        raise _bad_response(link)
    fp = data.get("host_fingerprint")
    fp = fp if isinstance(fp, str) and FINGERPRINT_RE.fullmatch(fp) else None
    _set_ids(link, last_host_fingerprint=fp, ssh_checked_at=_now())
    registered = (link.params or {}).get("host_fingerprint")
    if fp and registered and fp != registered:
        link.last_error = "host_key_mismatch"
        raise pr.ProvisionError(409, "host_key_mismatch", ERROR_MESSAGES["host_key_mismatch"])
    _set_ids(link, ssh_ok_at=_now())
    _bump(link, "ssh_ok")
    return link


# ── ④ usersite 첫 코드 배포 ─────────────────────────────────────────────

def _deploy_path(link: ServiceLink) -> tuple[str, str]:
    return f"{API}/sites/{link.external_ids['site_id']}/code-deploy", f"{API}/sites/{{site_id}}/code-deploy"


def _clean_steps(raw: Any) -> list[dict] | None:
    """createsite 단계 목록에서 index·label·status 만(라벨은 고정 문구라 짧게 자른다)."""
    if not isinstance(raw, list):
        return None
    out = []
    for st in raw[:CODE_DEPLOY_MAX_STEPS]:
        if not isinstance(st, dict) or isinstance(st.get("index"), bool) or not isinstance(st.get("index"), int):
            continue
        label = st.get("label") if isinstance(st.get("label"), str) and not CONTROL_RE.search(st["label"]) else ""
        out.append({"index": st["index"], "label": label[:60],
                    "status": st.get("status") if st.get("status") in CODE_DEPLOY_STEP_STATUSES else "pending"})
    return out


def _apply_deploy(link: ServiceLink, data: dict) -> None:
    """GET code-deploy/{id} 응답을 연결 행에 옮긴다(형식이 틀린 값은 버린다)."""
    status = data.get("status")
    if data.get("deploy_id") != (link.external_ids or {}).get("code_deploy_id") or status not in CODE_DEPLOY_STATUSES:
        raise _bad_response(link)
    sync = data.get("sync") if isinstance(data.get("sync"), dict) else {}
    detail, code, cur = sync.get("detail"), data.get("error_code"), data.get("current_step")
    _set_ids(link, code_deploy_status=status, code_deploy_steps=_clean_steps(data.get("steps")),
             code_deploy_current_step=cur if isinstance(cur, int) and not isinstance(cur, bool) else None,
             code_deploy_error=code if isinstance(code, str) and PUSH_DETAIL_RE.fullmatch(code) else None,
             code_deploy_sync=detail if isinstance(detail, str) and PUSH_DETAIL_RE.fullmatch(detail) else None,
             code_deploy_finished_at=wl._iso_or_none(data.get("finished_at")), code_deploy_checked_at=_now())


def _fetch_deploy(link: ServiceLink) -> None:
    path, tmpl = _deploy_path(link)
    data, _ = _call(link, "GET", f"{path}/{link.external_ids['code_deploy_id']}", tmpl + "/{deploy_id}")
    _apply_deploy(link, data)


def _start_deploy_ids(link: ServiceLink, deploy_id: str, attempt: int) -> None:
    _set_ids(link, code_deploy_id=deploy_id, code_deploy_attempt=attempt, code_deploy_status="queued",
             code_deploy_steps=None, code_deploy_current_step=None, code_deploy_error=None, code_deploy_sync=None,
             code_deploy_started_at=_now(), code_deploy_finished_at=None, code_deploy_checked_at=None)


def code_deploy(db: Session, run_id: str, staff_id: int | None) -> ServiceLink:
    """createsite 에 usersite 코드 배포를 시작한다(sync_after — 끝나면 저장된 트래커 키도 사이트에 반영된다).

    배포는 createsite 안에서 백그라운드로 돈다. 진행 중이면 새로 시작하지 않고 상태만 다시 읽는다.
    다시 시작할 때마다 시도 번호를 올린다(같은 키는 createsite 가 처음 deploy_id 를 재생한다)."""
    require_enabled()
    run = _eligible_run(db, run_id)
    link = _lock_link(db, run, staff_id, create=False)
    if not (link.params or {}).get("code_deploy"):
        raise pr.ProvisionError(409, "code_deploy_disabled", ERROR_MESSAGES["code_deploy_disabled"])
    ids = link.external_ids or {}
    if not ids.get("ssh_ok_at"):
        raise pr.ProvisionError(409, "ssh_required", "먼저 ③ SSH 확인을 하세요(코드 배포는 확인된 키·host key 로 접속합니다).")
    if ids.get("code_deploy_id") and ids.get("code_deploy_status") in CODE_DEPLOY_ACTIVE:
        _fetch_deploy(link)
        if link.external_ids["code_deploy_status"] in CODE_DEPLOY_ACTIVE:
            return link  # 진행 중 — 그대로 둔다
    attempt = int(ids.get("code_deploy_attempt") or 0) + 1
    _set_ids(link, code_deploy_attempt=attempt)  # 응답을 못 받아도 다음 시도는 새 키
    db.flush()
    path, _tmpl = _deploy_path(link)
    try:
        data, _ = _call(link, "POST", path, _tmpl, {"sync_after": True}, _key(link, f"cd-{attempt}"))
    except pr.ProvisionError as e:
        running = (getattr(e, "cs_details", None) or {}).get("deploy_id")
        if e.code == "deploy_running" and isinstance(running, str) and UUID_RE.fullmatch(running):
            # 다른 곳(직원 화면 등)에서 시작한 배포가 돌고 있다 — 그 배포를 따라간다
            link.last_error = None
            _start_deploy_ids(link, running, attempt)
            return link
        raise
    deploy_id = data.get("deploy_id")
    if not isinstance(deploy_id, str) or not UUID_RE.fullmatch(deploy_id):
        raise _bad_response(link)
    _start_deploy_ids(link, deploy_id, attempt)
    return link


def refresh_code_deploy(db: Session, run_id: str) -> str | None:
    """진행 중인 코드 배포 상태를 createsite 에서 다시 읽어 연결 행에 옮긴다(연결 조회 때 부른다 — 호출자가 commit).

    이번에 끝났으면 끝난 상태(succeeded/failed)를 돌려준다(감사용). 실패해도 조회를 막지 않는다(last_error 만 남는다)."""
    if not settings.CREATESITE_PROVISION_ENABLED or not pr.is_uuid(run_id):
        return None
    run = db.get(ProvisionRun, run_id)
    link = get_link(db, run.site) if run is not None else None
    ids = (link.external_ids or {}) if link is not None else {}
    if link is None or link.run_id != run.id or not ids.get("code_deploy_id") \
            or ids.get("code_deploy_status") not in CODE_DEPLOY_ACTIVE:
        return None
    link = get_link(db, run.site, lock=True)
    if link is None or (link.external_ids or {}).get("code_deploy_status") not in CODE_DEPLOY_ACTIVE:
        return None
    try:
        _fetch_deploy(link)
    except pr.ProvisionError:
        return None
    status = link.external_ids["code_deploy_status"]
    return None if status in CODE_DEPLOY_ACTIVE else status


# ── ④ 고객 계정 ─────────────────────────────────────────────────────────

CUSTOMER_ACCOUNTS_OFF_MESSAGE = ("createsite 고객 개인 계정은 발급하지 않습니다 — 한결랩 관리 계정(kks@hankyeul.com)이 "
                                 "사이트를 관리합니다.")


def require_customer_accounts() -> None:
    """고객 개인 계정(④·⑤) — 2026-10-25 사용자 결정으로 기본 꺼짐(CREATESITE_CUSTOMER_ACCOUNTS_ENABLED)."""
    if not settings.CREATESITE_CUSTOMER_ACCOUNTS_ENABLED:
        raise pr.ProvisionError(409, "customer_accounts_disabled", CUSTOMER_ACCOUNTS_OFF_MESSAGE)


def link_customer(db: Session, run_id: str, staff_id: int | None, body: Any) -> ServiceLink:
    require_enabled()
    require_customer_accounts()
    run = _eligible_run(db, run_id)
    req = pr.parse_model(CustomerIn, body)
    link = _lock_link(db, run, staff_id, create=False)
    h = email_hash(req.email)
    if link.invite_email_hash and not hmac.compare_digest(link.invite_email_hash, h):
        # createsite 계정 키(onb-<run>-7-customer)는 run 마다 하나 — 다른 주소를 보내면 422 idempotency_conflict
        raise pr.ProvisionError(409, "customer_email_changed",
                                "처음 입력한 고객 이메일로만 진행할 수 있습니다(주소를 바꾸려면 관리자에게 문의).")
    ids = link.external_ids or {}
    if not ids.get("admin_id"):
        had_hash = bool(link.invite_email_hash)
        # 보내기 전에 주소를 고정한다 — 응답을 못 받아도 createsite 에는 이 주소로 계정이 생겼을 수 있다
        link.invite_email_hash = h
        _set_ids(link, customer_email_masked=mask_email(req.email))
        db.flush()
        ref = customer_ref(req.email)  # 보낼 때만 계산한다(저장·응답 안 함 — 키 없는 해시)
        try:
            data, _ = _call(link, "POST", f"{API}/customers", f"{API}/customers",
                            {"hcms_customer_ref": ref, "email": req.email}, _key(link, "7-customer"))
        except pr.ProvisionError as e:
            if getattr(e, "cs_definitive", False) and not had_hash:
                link.invite_email_hash = None  # 처리되지 않았다(4xx) — 다른 주소로 고쳐 보내도 된다
                _set_ids(link, customer_email_masked=None)
            raise
        admin_id = data.get("admin_id")
        if not isinstance(admin_id, str) or not UUID_RE.fullmatch(admin_id):
            raise _bad_response(link)
        _set_ids(link, admin_id=admin_id, must_set_password=bool(data.get("must_set_password", True)))
        db.flush()  # 소속 연결이 실패해도 계정 id 는 남는다
        ids = link.external_ids or {}
    if not ids.get("member_linked"):
        path, tmpl = f"{API}/sites/{ids['site_id']}/members", f"{API}/sites/{{site_id}}/members"
        _call(link, "POST", path, tmpl, {"admin_id": ids["admin_id"], "role": "owner"}, _key(link, "7-member"))
        _set_ids(link, member_linked=True)
    _bump(link, "customer_linked")
    return link


# ── ⑤ 비밀번호 설정 메일 ────────────────────────────────────────────────

def _setup_url_ok(url: Any) -> bool:
    """메일에 넣어도 되는 링크인가: https, 허용 호스트(CREATESITE_INVITE_HOSTS), 기본 포트, /password-setup, #token=<토큰>."""
    if not isinstance(url, str) or CONTROL_RE.search(url):
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    return (u.scheme == "https" and (u.hostname or "") in settings.createsite_invite_hosts and port in (None, 443)
            and not u.username and not u.password and u.path == "/password-setup" and not u.query
            and u.fragment.startswith("token=") and len(u.fragment) > len("token="))


def send_invite(db: Session, run_id: str, staff_id: int | None, body: Any) -> ServiceLink:
    """비밀번호 설정 링크는 매번 새로 받는다(invite 는 reissue 모드 — 같은 키를 다시 쓰면 409, 그래서 시도 번호를 키에 넣는다)."""
    require_enabled()
    require_customer_accounts()
    run = _eligible_run(db, run_id)
    req = pr.parse_model(InviteIn, body)
    link = _lock_link(db, run, staff_id, create=False)
    ids = link.external_ids or {}
    if not ids.get("admin_id") or not ids.get("member_linked"):
        raise pr.ProvisionError(409, "customer_required", "먼저 ⑤ 고객 계정을 연결하세요.")
    if not link.invite_email_hash or not hmac.compare_digest(link.invite_email_hash, email_hash(req.email)):
        raise pr.ProvisionError(409, "customer_email_changed", "⑤ 에서 연결한 고객 이메일과 다릅니다(같은 주소로 보내세요).")
    path, tmpl = f"{API}/customers/{ids['admin_id']}/invite", f"{API}/customers/{{admin_id}}/invite"

    data: dict | None = None
    for _ in range(MAX_INVITE_TRIES):
        # 번호는 호출 전에 저장한다 — 응답을 못 받아도 다음 시도는 새 키(같은 키 재호출은 409 reissue_required)
        link.reissue_attempt = int(link.reissue_attempt or 0) + 1
        db.flush()
        try:
            data, _ = _call(link, "POST", path, tmpl, {"expires_hours": INVITE_EXPIRES_HOURS},
                            _key(link, f"7-invite-{link.reissue_attempt}"))
        except pr.ProvisionError as e:
            if e.code == "idempotency_reissue_required":
                continue
            raise
        break
    if data is None:
        raise pr.ProvisionError(502, "idempotency_reissue_required", ERROR_MESSAGES["idempotency_reissue_required"])

    if data.get("already_active") is True:
        # 고객이 이미 비밀번호를 정했다 — 메일을 보내지 않는다(createsite 는 setup_url:null)
        data = None
        _set_ids(link, invite_already_active=True, must_set_password=False)
        _bump(link, "invited")
        return link
    setup_url = data.get("setup_url")
    expires_at = wl._iso_or_none(data.get("expires_at"))
    data = None  # 응답 dict 에 남은 링크 참조를 끊는다
    if not setup_url:
        raise _bad_response(link, "invite_url_missing")
    if not _setup_url_ok(setup_url):
        setup_url = None
        raise _bad_response(link)
    try:
        email_service.send_createsite_invite(req.email, run.site, setup_url, wl._expires_label(expires_at))
    except Exception as e:  # noqa: BLE001 — 예외 문구에 주소·링크가 섞일 수 있어 종류만 남긴다
        logger.warning("createsite invite mail failed: %s", type(e).__name__)
        link.last_error = "invite_mail_failed"
        raise pr.ProvisionError(502, "invite_mail_failed", ERROR_MESSAGES["invite_mail_failed"]) from None
    finally:
        setup_url = None
    _set_ids(link, invite_sent_at=_now(), invite_expires_at=expires_at)
    link.last_error = None
    _bump(link, "invited")
    return link


# ── ⑥ 트래커 반영 ───────────────────────────────────────────────────────

def push_tracking(db: Session, run_id: str, staff_id: int | None, body: Any) -> ServiceLink:
    """같은 run 의 WealthReach 연결이 발급한 트래커 공개키(trk_)를 createsite 사이트에 저장하고 (가능하면) 바로 반영한다."""
    require_enabled()
    run = _eligible_run(db, run_id)
    req = pr.parse_model(TrackingIn, body or {})
    link = _lock_link(db, run, staff_id, create=False)
    wr = wl.get_link(db, run.site)
    tracker = ((wr.external_ids or {}).get("public_key") if wr is not None and wr.run_id == run.id else None)
    if not isinstance(tracker, str) or not wl.PUBLIC_KEY_RE.fullmatch(tracker) or len(tracker) > 80:
        raise pr.ProvisionError(409, "tracker_required", "WealthReach 트래커를 먼저 발급하세요(같은 run 의 WealthReach ②).")
    ids = link.external_ids or {}
    h12 = hashlib.sha256(tracker.encode("utf-8")).hexdigest()[:12]
    # 반영 결과(pushed:false 포함)도 200 이라 createsite 가 같은 키를 재생한다 — 다시 누르면 새 번호로 다시 반영
    attempt = int(ids.get("tracking_attempt") or 0) + 1
    _set_ids(link, tracking_attempt=attempt)
    db.flush()
    suffix = f"10-tracking-{h12}" + ("" if attempt == 1 else f"-{attempt}")
    path, tmpl = f"{API}/sites/{ids['site_id']}/tracking", f"{API}/sites/{{site_id}}/tracking"
    data, _ = _call(link, "PUT", path, tmpl, {"wealthreach_tracker_key": tracker, "push": req.push}, _key(link, suffix))
    detail = data.get("push_detail")
    _set_ids(link, tracking_saved=data.get("saved") is True, tracking_pushed=data.get("pushed") is True,
             tracking_push_detail=detail if isinstance(detail, str) and PUSH_DETAIL_RE.fullmatch(detail) else None,
             tracking_key_hash=h12, tracking_at=_now())
    return link


# ── 연결 해제 (hcms 기록만) ─────────────────────────────────────────────

def unlink(db: Session, run_id: str, staff_id: int | None, req: wl.UnlinkIn) -> ServiceLink:
    """이 run 의 활성 createsite 연결을 해제한다(wealthreach_link.unlink 와 같은 모양, JOB-2026-10-26-012).

    createsite 는 부르지 않는다(원격 비활성 API 가 아직 없다 — 설계 D1). 행은 지우지 않고 status='unlinked' 로 남긴다.
    직원용 개별 해제 API·버튼은 아직 없고 사이트 제거 정리(site_remove)가 쓴다 — 비밀번호 확인은 부르는 쪽 몫이다."""
    run = pr.get_run(db, run_id)
    if not req.confirm_site or req.confirm_site != (run.site or "").lower():
        raise pr.ProvisionError(422, "confirm_site_mismatch", "확인용 사이트 이름이 이 run 의 사이트와 다릅니다.")
    link = get_link(db, run.site, lock=True)
    if link is None:
        raise pr.ProvisionError(409, "not_linked", "이 run 에는 해제할 createsite 연결이 없습니다.")
    if link.run_id != run.id:
        raise _other_run_error(link)
    wl.mark_unlinked(link, staff_id, req.reason)
    db.flush()
    return link


# createsite deactivate 응답의 left_for_incident_hub kind(고정 6개) — 이 밖의 값은 저장하지 않는다
LEFT_KINDS = ("authorized_keys_marker", "tmux", "remote_claude_processes", "remote_nginx_systemd_db", "ai_cron",
              "usersite_token_config")


def _left_items(raw: Any) -> list[dict]:
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict) or x.get("kind") not in LEFT_KINDS:
            continue
        item = {"kind": x["kind"]}
        if isinstance(x.get("count"), int) and not isinstance(x.get("count"), bool):
            item["count"] = x["count"]
        if isinstance(x.get("value"), str) and MARKER_RE.fullmatch(x["value"]):
            item["value"] = x["value"]
        out.append(item)
    return out[:len(LEFT_KINDS)]


# 러너 done 이벤트 요청(러너 쪽 제한 20초) 안에서 부르므로 짧게 — deactivate 는 원격 SSH 없이 DB 만 바꾼다
REMOVAL_CLIENT_KW = {"timeout": 8.0, "max_retries": 1}


def deactivate_for_removal(link: ServiceLink, remove_run_id: str, reason: str) -> dict:
    """사이트 제거 정리(site_remove)가 부른다 — createsite 사이트를 비활성(콘텐츠 보관, 설계 D1·추가 요청 F).

    키 onb-<제거 run>-rm-site(같은 제거 run 이면 같은 응답 재생), 본문 hcms_ref = 이 연결을 만든 run id.
    createsite 가 이미 비활성이면 already=true 로 성공한다. 실패는 pr.ProvisionError(_cs_error — 410 site_purged 포함)."""
    site_id = (link.external_ids or {}).get("site_id")
    if not isinstance(site_id, str) or not UUID_RE.fullmatch(site_id):
        raise _bad_response(link, "createsite_state_mismatch")
    data, _ = _call(link, "POST", f"{API}/sites/{site_id}/deactivate", f"{API}/sites/{{site_id}}/deactivate",
                    {"hcms_ref": link.run_id, "reason": reason}, idem=f"onb-{remove_run_id}-rm-site",
                    client_kw=REMOVAL_CLIENT_KW)
    if data.get("status") != "deactivated" or data.get("site_id") != site_id:
        raise _bad_response(link)
    at = data.get("deactivated_at")
    at = at if isinstance(at, str) and len(at) <= 40 else None
    _set_ids(link, deactivated_at=at or _now())
    return {"status": "deactivated", "already": data.get("already") is True, "deactivated_at": at,
            "left_for_incident_hub": _left_items(data.get("left_for_incident_hub"))}


# ── 응답 모양 ───────────────────────────────────────────────────────────

PUBLIC_IDS = ("site_id", "public_key_line", "public_key_fingerprint", "marker", "pubkey_run_id", "key_issued_at",
              "key_installed_at", "ssh_checked_at", "ssh_ok_at", "last_host_fingerprint", "admin_id",
              "customer_email_masked", "member_linked", "must_set_password", "invite_sent_at", "invite_expires_at",
              "invite_already_active", "tracking_saved", "tracking_pushed", "tracking_push_detail", "tracking_at",
              "code_deploy_id", "code_deploy_attempt", "code_deploy_status", "code_deploy_steps",
              "code_deploy_current_step", "code_deploy_error", "code_deploy_sync", "code_deploy_started_at",
              "code_deploy_finished_at", "code_deploy_checked_at")


def effective_status(link: ServiceLink, prun: ProvisionRun | None) -> str:
    """저장된 상태 + 설치 run 결과(조회 때 계산 — 아직 동작으로 옮기지 않았어도 '키 설치됨')."""
    if key_installed(link, prun) and STATUS_RANK.get(link.status, 0) < STATUS_RANK["key_installed"]:
        return "key_installed"
    return link.status


def _pubkey_view(prun: ProvisionRun | None) -> dict | None:
    if prun is None:
        return None
    res = prun.result or {}
    return {"id": prun.id, "status": prun.status, "error_code": prun.error_code,
            "dry_run": bool((prun.params or {}).get("dry_run")),
            "action": res.get("action") if res.get("action") in PUBKEY_ACTIONS else None,
            "updated_at": pr._iso(prun.updated_at)}


def link_view(db: Session, link: ServiceLink | None) -> dict | None:
    if link is None:
        return None
    ids = link.external_ids or {}
    prun = pubkey_run_of(db, link)
    installed = key_installed(link, prun)
    return {
        "status": effective_status(link, prun),
        "run_id": link.run_id,
        "external_ids": {k: ids.get(k) for k in PUBLIC_IDS},
        "params": link.params or {},
        "key_installed": installed,
        "pubkey_run": _pubkey_view(prun),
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
    wr = wl.get_link(db, run.site)
    wr_key = (wr.external_ids or {}).get("public_key") if wr is not None and wr.run_id == run.id else None
    return {
        "enabled": bool(settings.CREATESITE_PROVISION_ENABLED),
        "customer_accounts": bool(settings.CREATESITE_CUSTOMER_ACCOUNTS_ENABLED),  # 꺼짐 = ④·⑤ 숨김(한결랩 관리)
        "run_status": run.status,
        "run_mode": run.mode,
        "target": run.target,
        "dry_run": bool((run.params or {}).get("dry_run")),
        "preflight_only": bool(run.preflight_only),
        "link": link_view(db, link) if own else None,
        # 같은 run 의 WealthReach 트래커가 있는지만(⑥ 버튼 조건) — 키 값은 WealthReach 카드에서 본다
        "wealthreach_tracker": bool(wr_key),
        "other_run": None if link is None or own else {"run_id": link.run_id, "status": link.status},
    }
