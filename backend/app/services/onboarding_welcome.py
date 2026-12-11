# backend/app/services/onboarding_welcome.py
"""온보딩 13단계 — 통합 안내 메일 (incident-hub JOB-2026-10-26-003).

hcms 고객 포털·WealthReach·TI 의 링크(또는 로그인 주소)를 메일 1통으로 보낸다. createsite 는 고객 계정을 주지 않으므로
넣지 않는다(2026-10-25 결정: kks@ 관리 계정). 수신자 = 온보딩 업체의 담당자(Manager) 중 이메일이 있는 사람.
- 미리보기(preview): 외부 호출·발급 없음. 고른 수신자 기준으로 서비스별 예정(link 새 링크 / login 로그인 주소만 /
  excluded 제외+사유)을 돌려준다. 직원은 서비스를 뺄 수 있고, 발송(send)은 서버에서 다시 판정한다(화면 값을 믿지 않는다).
- 발송 순서(중요): WealthReach 3.7 재발급과 TI reinvite 는 둘 다 이전 링크를 즉시 무효화한다(인계 문서 §3.7) — 한 서비스를
  재발급한 뒤 다른 서비스가 실패해 메일을 못 보내면 고객이 가진 링크만 죽는다. 그래서 바뀌지 않는 확인을 먼저 한다:
    ① 입력·수신자·해시 판정, 연결 행 잠금, TI GET /tenants/{id}(상태 조회 — 설정 여부로 링크/로그인 주소 결정, 실패하면 중단)
    ② hcms 고객 초대 토큰(로컬). 토큰만 먼저 만들고 DB 기록(customer_invite.issue)은 메일이 나간 뒤에 한다
       — 메일이 실패하면 기록하지 않아 이전 초대가 그대로 살아 있다(이전 토큰 무효화도 issue 안의 기존 동작 그대로)
    ③ WealthReach 초대(3.6 첫 초대 또는 3.7 재발급) — invite_not_reissuable(3.7 404)·company_already_claimed 만 로그인
       주소로 바꾸고 계속, 그 밖은 중단
    ④ TI reinvite — already_activated 만 로그인 주소로 바꾸고 계속, 그 밖은 중단
    ⑤ 메일 1통(동기). 실패하면 중단
  중단하면 메일 0통·13단계 그대로이고, 어느 단계에서 왜 멈췄는지 + 이미 재발급돼 죽은 이전 링크를 한국어로 알린다.
  연결 행 상태(재발급 시도 번호·고정한 이메일 해시·last_error)는 실패해도 commit 한다(개별 발송 라우터와 같은 규칙 —
  같은 Idempotency-Key 를 다시 쓰지 않게). 그래서 hcms 토큰은 ② 에서 DB 에 넣지 않는다.
- 링크(토큰)는 메일 본문에만 — DB·로그·응답·예외 메시지·감사 로그에 넣지 않는다. 함수 안 지역 변수로만 쓰고 바로 버린다.
  각 연결 행에는 기존처럼 invite_sent_at·invite_expires_at 만 남긴다(메일이 나간 뒤에만).
- 성공하면 13단계를 done 으로 남긴다(onboarding.mark_step, note = WELCOME_NOTE_PREFIX + 서비스·가린 수신 주소).
  이미 done 이어도 다시 보낼 수 있다(기록 갱신 — 모든 링크를 새로 발급).
"""
import hmac
import logging
from datetime import datetime
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import Field, field_validator

from app.core.config import settings
from app.models.company import Company
from app.models.manager import Manager
from app.models.onboarding import Onboarding
from app.models.provision import ProvisionRun
from app.models.service_link import ServiceLink
from app.services import crawling_link as tl
from app.services import customer_invite
from app.services import email as email_service
from app.services import onboarding as svc
from app.services import provision_runs as pr
from app.services import wealthreach_link as wl

logger = logging.getLogger(__name__)

SERVICES = ("hcms", "wealthreach", "crawling")  # 메일에 넣는 순서
SERVICE_LABELS = {"hcms": "한결랩 고객 포털(HCMS)", "wealthreach": "WealthReach", "crawling": "TI(시장정보 수집 콘솔)"}
SERVICE_DESCS = {
    "hcms": "유지보수 요청·문의·계약서·청구 내역을 확인하는 한결랩 고객 화면입니다.",
    "wealthreach": "사이트 방문·광고 성과를 보는 마케팅 분석 서비스입니다.",
    "crawling": "시장·경쟁사 정보를 모아 보는 콘솔입니다(crawling.hankyeul.com).",
}
BUTTON_TEXT = {"hcms": "비밀번호 설정하기", "wealthreach": "초대 수락하기", "crawling": "비밀번호 설정하기"}
LINK_LABELS = {"hcms": "새 설정 링크(72시간)", "wealthreach": "새 초대 링크", "crawling": "새 비밀번호 설정 링크"}
LOGIN_LABEL = "로그인 주소만"
# 발급 중에 '이미 수락/설정됨'이 드러난 것 — 그 서비스만 로그인 주소로 바꾸고 계속한다
WR_LOGIN_CODES = frozenset({"invite_not_reissuable", "provision.company_already_claimed"})
WR_CLAIMED = "provision.company_already_claimed"  # 고객이 이미 가입함 — 이 주소로 가입했는지는 모른다
WR_CLAIMED_REASON = "고객이 이미 가입함 — 이 주소의 계정이 있는지는 모름(메일에 '없으면 고객 관리자에게 초대 요청'으로 안내)"
WR_CLAIMED_NOTE = ("이미 WealthReach 에 가입된 회사입니다. 계정이 있으면 로그인하시고, "
                   "계정이 없으면 회사의 WealthReach 관리자에게 초대를 요청하세요.")
STAGE_LABELS = {"wr_check": "WealthReach 연결 확인", "ti_check": "TI 상태 확인", "wealthreach": "WealthReach 초대 링크 발급", "crawling": "TI 비밀번호 설정 링크 발급",
                "mail": "안내 메일 발송"}


class WelcomeError(Exception):
    """발송 중단. 라우터가 감사 로그(.fail)를 남기고 연결 행 상태를 commit 한 뒤 HTTP 오류로 바꾼다.
    message 는 직원 화면용 한국어 — 링크·이메일 원문을 넣지 않는다(상대 서비스 문구도 쓰지 않는다)."""

    def __init__(self, status: int, code: str, stage: str, message: str):
        super().__init__(code)
        self.status, self.code, self.stage, self.message = status, code, stage, message


class SendIn(svc._In):
    manager_seq: int = Field(ge=1)
    services: list[Literal["hcms", "wealthreach", "crawling"]] = Field(min_length=1, max_length=len(SERVICES))

    @field_validator("services")
    @classmethod
    def check_unique(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("서비스가 중복됐습니다.")
        return v


def require_enabled() -> None:
    svc.require_enabled()
    if not settings.ONBOARDING_WELCOME_MAIL_ENABLED:
        raise HTTPException(status_code=409, detail="통합 안내 메일은 준비 중입니다(서버 설정 ONBOARDING_WELCOME_MAIL_ENABLED 꺼짐).")


# ── 판정(외부 호출 없음) ────────────────────────────────────────────────

def _norm_email(v: str | None) -> str | None:
    """InviteIn 과 같은 정규화(앞뒤 공백 제거·소문자). 형식이 맞지 않으면 None."""
    v = (v or "").strip().lower() if isinstance(v, str) else ""
    return v if len(v) <= 254 and wl.EMAIL_RE.fullmatch(v) else None


def _same_hash(stored: str | None, h: str) -> bool:
    return bool(stored) and hmac.compare_digest(stored, h)


def _plan(key: str, mode: str, reason: str | None = None) -> dict:
    label = {"link": LINK_LABELS[key], "login": LOGIN_LABEL}.get(mode, "제외")
    return {"key": key, "label": SERVICE_LABELS[key], "mode": mode, "mode_label": label, "reason": reason}


def _own(link: ServiceLink | None, run: ProvisionRun | None) -> ServiceLink | None:
    """같은 사이트를 다른 run 이 연결했으면 이 온보딩 것이 아니다(_Ctx 와 같은 규칙)."""
    return link if link is not None and run is not None and link.run_id == run.id else None


def _run_of(db, ob: Onboarding) -> ProvisionRun | None:
    return db.query(ProvisionRun).filter(ProvisionRun.id == ob.provision_run_id).first() if ob.provision_run_id else None


def _hcms_plan(m: Manager, email: str | None) -> dict:
    if email is None:
        return _plan("hcms", "excluded", "담당자 이메일 형식이 올바르지 않음")
    if m.login_permit_tf == "2":
        return _plan("hcms", "excluded", "로그인 차단된 계정(업체 화면에서 허용 후 보내세요)")
    # 비밀번호가 없으면 초대를 아직 수락하지 않은 것 — 새 설정 링크(이전 미사용 초대는 issue 가 무효화)
    return _plan("hcms", "login" if m.password else "link")


def _wr_plan(link: ServiceLink | None, run: ProvisionRun | None, email: str | None) -> dict:
    if not settings.WEALTHREACH_PROVISION_ENABLED:
        return _plan("wealthreach", "excluded", "연동 꺼짐")
    if run is None:
        return _plan("wealthreach", "excluded", "사이트 run 연결 전")
    if link is None or not (link.external_ids or {}).get("company_id"):
        return _plan("wealthreach", "excluded", "WealthReach 회사 만들기 전(사이트 run 화면 ①)")
    if email is None:
        return _plan("wealthreach", "excluded", "담당자 이메일 형식이 올바르지 않음")
    if link.invite_email_hash and not _same_hash(link.invite_email_hash, wl.email_hash(email)):
        # 3.6 키는 run 마다 하나라 다른 주소로는 수락할 수 없는 초대가 된다(send_invite 의 invite_email_changed)
        return _plan("wealthreach", "excluded", "처음 초대한 주소와 다름")
    if link.last_error == WR_CLAIMED:
        return _plan("wealthreach", "login", WR_CLAIMED_REASON)
    if link.last_error in WR_LOGIN_CODES:
        return _plan("wealthreach", "login")  # 이미 수락됨(3.7 404)
    return _plan("wealthreach", "link")  # 해시 없음 = 아직 초대 전(3.6 첫 초대), 같음 = 3.7 재발급


def _ti_login(link: ServiceLink) -> bool:
    ids = link.external_ids or {}
    return ids.get("must_set_password") is False or bool(ids.get("invite_already_active"))


def _ti_plan(link: ServiceLink | None, run: ProvisionRun | None, email: str | None) -> dict:
    if not settings.CRAWLING_PROVISION_ENABLED:
        return _plan("crawling", "excluded", "연동 꺼짐")
    if run is None:
        return _plan("crawling", "excluded", "사이트 run 연결 전")
    ids = (link.external_ids or {}) if link is not None else {}
    if not (ids.get("tenant_id") and ids.get("user_id")):
        return _plan("crawling", "excluded", "TI 고객사·사용자 연결 전(사이트 run 화면 ①)")
    if email is None:
        return _plan("crawling", "excluded", "담당자 이메일 형식이 올바르지 않음")
    if not _same_hash(link.invite_email_hash, tl.email_hash(email)):
        return _plan("crawling", "excluded", "TI 에 연결한 주소와 다름")
    return _plan("crawling", "login" if _ti_login(link) else "link")


def _plans(db, ob: Onboarding, run: ProvisionRun | None, m: Manager) -> list[dict]:
    email = _norm_email(m.email)
    wr = _own(wl.get_link(db, run.site), run) if run is not None else None
    ti = _own(tl.get_link(db, run.site), run) if run is not None else None
    return [_hcms_plan(m, email), _wr_plan(wr, run, email), _ti_plan(ti, run, email)]


def _managers(db, ob: Onboarding) -> list[Manager]:
    return (db.query(Manager).filter(Manager.company_id == ob.company_id, Manager.email.isnot(None), Manager.email != "")
            .order_by(Manager.seq).all())


def site_url(ob: Onboarding) -> str | None:
    return f"https://{ob.site_name}" if ob.site_name else None


def _last_sent(db, ob: Onboarding) -> dict | None:
    row = (db.query(svc.OnboardingStep).filter(svc.OnboardingStep.onboarding_id == ob.id,
                                               svc.OnboardingStep.step_no == svc.WELCOME_STEP_NO).first())
    if row is None or row.status != "done" or not (row.note or "").startswith(svc.WELCOME_NOTE_PREFIX):
        return None
    return {"note": row.note, "done_at": pr._iso(row.done_at)}


def preview(db, onboarding_id: int, manager_seq: int | None) -> dict:
    """수신자 후보와 고른 수신자 기준 서비스별 예정. 외부 서비스를 부르지 않고 아무것도 발급하지 않는다."""
    require_enabled()
    ob = svc.get(db, onboarding_id)
    managers = _managers(db, ob)
    recipients = [{"manager_seq": m.seq, "name": m.name, "login_id": m.login_id, "email": m.email,
                   "email_ok": _norm_email(m.email) is not None, "has_password": bool(m.password)} for m in managers]
    chosen = None
    if manager_seq is not None:
        chosen = next((m for m in managers if m.seq == manager_seq), None)
        if chosen is None:
            raise HTTPException(status_code=404, detail="이 업체의 담당자(이메일 있음)가 아닙니다.")
    elif managers:
        chosen = next((m for m in managers if _norm_email(m.email)), managers[0])
    run = _run_of(db, ob)
    return {
        "enabled": True,
        "site_url": site_url(ob),
        "cancelled": ob.status == "cancelled",
        "recipients": recipients,
        "manager_seq": chosen.seq if chosen is not None else None,
        "services": _plans(db, ob, run, chosen) if chosen is not None else [],
        "last_sent": _last_sent(db, ob),
    }


# ── 발송 ────────────────────────────────────────────────────────────────

def _stop(stage: str, status: int, code: str, why: str, dead: list[str], maybe: list[str] | None = None) -> WelcomeError:
    """중단 문구: 어느 단계에서 왜 멈췄는지 + 이미 무효가 된 이전 링크(있으면) + 다시 보내면 새로 발급."""
    msg = f"{STAGE_LABELS[stage]}에서 멈췄습니다 — {why} 안내 메일은 보내지 않았습니다."
    if dead:
        msg += f" 이전에 보낸 {'·'.join(dead)} 링크는 더 이상 쓸 수 없으니 다시 보내 주세요."
    if maybe:
        msg += f" {'·'.join(maybe)} 의 이전 링크도 무효가 됐을 수 있습니다."
    msg += " 다시 누르면 모든 링크를 새로 발급합니다."
    return WelcomeError(status, code, stage, msg)


def _after_issue_error(e: pr.ProvisionError, prefix: str, had: bool, label: str,
                       dead: list[str]) -> tuple[list[str], list[str] | None]:
    """발급 함수 실패 뒤 (죽은 링크, 죽었을 수 있는 링크). 이전 링크가 없었으면(had=False) 둘 다 덧붙이지 않는다.
    - {prefix}_reissued: 재발급은 성공했고 응답(링크 없음·형식 거부)만 잘못됨 → 이전 링크는 확실히 죽었다
    - {prefix}_definitive: 상대가 처리하지 않았거나 부르기 전에 멈춤 → 이전 링크는 살아 있다
    - 그 밖(5xx·연결 실패 등): 불확실 → '무효가 됐을 수 있음'"""
    if had and getattr(e, f"{prefix}_reissued", False):
        return dead + [label], None
    if had and not getattr(e, f"{prefix}_definitive", False):
        return dead, [label]
    return dead, None


def _had_link(link: ServiceLink) -> bool:
    """고객이 이전에 받은(또는 받았을 수 있는) 링크가 있나 — 재발급하면 그 링크가 죽는다."""
    ids = link.external_ids or {}
    return bool(ids.get("invite_sent_at") or ids.get("invitation_id"))


def send(db, onboarding_id: int, body: Any, staff_id: int | None, now: datetime | None = None) -> tuple[Onboarding, dict]:
    """통합 안내 메일 1통. 돌려주는 두 번째 값은 감사 로그·응답용 요약(가린 주소·서비스별 결과 — 링크 없음)."""
    require_enabled()
    now = now or datetime.now()
    req = svc.parse(SendIn, body)
    # ① 바뀌지 않는 확인 ─────────────────────────────────────────────
    ob = svc.get(db, onboarding_id, lock=True)  # 온보딩 → WealthReach 행 → TI 행 순서로 잠근다(개별 라우터는 한 행씩)
    svc._require_open(ob)
    if not ob.site_name:
        raise HTTPException(status_code=409, detail="사이트명을 먼저 입력하세요(메일 첫머리에 사이트 주소가 들어갑니다).")
    m = db.query(Manager).filter(Manager.seq == req.manager_seq, Manager.company_id == ob.company_id).first()
    if m is None:
        raise HTTPException(status_code=404, detail="이 업체의 담당자가 아닙니다.")
    email = _norm_email(m.email)
    if email is None:
        raise HTTPException(status_code=422, detail="담당자 이메일이 없거나 형식이 올바르지 않습니다(업체 화면에서 고치세요).")
    run = _run_of(db, ob)
    plans = {p["key"]: p for p in _plans(db, ob, run, m)}
    for key in req.services:
        if plans[key]["mode"] == "excluded":
            raise HTTPException(status_code=409, detail=f"{SERVICE_LABELS[key]} 은(는) 보낼 수 없습니다({plans[key]['reason']}).")
    chosen = [k for k in SERVICES if k in req.services]
    mode = {k: plans[k]["mode"] for k in chosen}

    wr_link = ti_link = None
    wr_claimed = False  # 고객이 이미 가입한 회사 — '이 이메일로 로그인' 대신 관리자에게 초대 요청 안내
    if "wealthreach" in chosen:
        # 판정에 쓴 행을 잠가서 다시 가져온다(다른 run 의 연결이면 409) — 아직 WealthReach 를 부르지 않는다
        try:
            wl.require_enabled()
            wr_link = wl._lock_link(db, wl._eligible_run(db, run.id), staff_id, create=False)
        except pr.ProvisionError as e:
            raise _stop("wr_check", e.status, e.code, e.message, []) from None
        wr_claimed = wr_link.last_error == WR_CLAIMED
    if "crawling" in chosen:
        # TI GET /tenants/{id} — 상태만 읽는다(TI 쪽 변경 없음). 설정 여부가 바뀌었으면 링크/로그인 주소를 다시 정한다
        try:
            tl.require_enabled()
            ti_link = tl.refresh_status(db, run.id, staff_id)
        except pr.ProvisionError as e:
            raise _stop("ti_check", e.status, e.code, e.message, []) from None
        if (ti_link.last_diagnostics or {}).get("user_found") is False:
            raise _stop("ti_check", 409, "crawling_state_mismatch", "TI 에 이 사용자가 없습니다(관리자 확인 필요).", [])
        mode["crawling"] = "login" if _ti_login(ti_link) else "link"

    hcms_token = hcms_url = wr_url = ti_url = None
    wr_exp = ti_exp = None
    dead: list[str] = []  # 재발급해 이전 링크가 죽은 서비스
    try:
        # ② hcms 고객 초대 — 토큰만 만든다(DB 기록은 메일이 나간 뒤)
        if mode.get("hcms") == "link":
            hcms_token = customer_invite.new_token()
            hcms_url = f"{settings.PUBLIC_BASE_URL}/invite#token={hcms_token}"
        # ③ WealthReach(3.6 첫 초대 또는 3.7 재발급)
        if mode.get("wealthreach") == "link":
            had = _had_link(wr_link)
            try:
                wr_url, wr_exp = wl.issue_invite_url(db, wr_link, email)
            except pr.ProvisionError as e:
                if e.code not in WR_LOGIN_CODES:
                    raise _stop("wealthreach", e.status, e.code, e.message,
                                *_after_issue_error(e, "wr", had, "WealthReach", dead)) from None
                mode["wealthreach"] = "login"  # 이미 수락됨·가입함 — 로그인 주소로 바꿔 계속
                wr_claimed = e.code == WR_CLAIMED
            else:
                if had:
                    dead.append("WealthReach")
        # ④ TI reinvite
        if mode.get("crawling") == "link":
            had = bool((ti_link.external_ids or {}).get("invite_sent_at"))
            try:
                ti_url, ti_exp = tl.issue_setup_url(db, ti_link, email)
            except pr.ProvisionError as e:
                raise _stop("crawling", e.status, e.code, e.message, *_after_issue_error(e, "ti", had, "TI", dead)) from None
            if ti_url is None:
                mode["crawling"] = "login"  # already_activated — 고객이 이미 비밀번호를 설정함
            elif had:
                dead.append("TI")
        # ⑤ 메일 1통
        sections = []
        for key in chosen:
            sec = {"name": SERVICE_LABELS[key], "desc": SERVICE_DESCS[key], "button_text": BUTTON_TEXT[key]}
            if key == "hcms":
                if hcms_url:
                    sec.update(url=hcms_url, expires="72시간(1회용)", note=f"아이디: {m.login_id or '-'}")
                else:
                    sec.update(login_url=f"{settings.PUBLIC_BASE_URL}/login", note=f"아이디: {m.login_id or '-'}")
            elif key == "wealthreach":
                if wr_url:
                    sec.update(url=wr_url, expires=wl._expires_label(wr_exp))
                else:
                    sec.update(login_url=settings.WEALTHREACH_LOGIN_URL,
                               note=WR_CLAIMED_NOTE if wr_claimed else f"이 이메일({email})로 로그인하세요.")
            else:
                if ti_url:
                    sec.update(url=ti_url, expires=wl._expires_label(ti_exp))
                else:
                    sec.update(login_url=settings.CRAWLING_LOGIN_URL, note=f"이 이메일({email})로 로그인하세요.")
            sections.append(sec)
        company = db.get(Company, ob.company_id)
        try:
            email_service.send_onboarding_welcome(email, m.name, company.name if company is not None else "",
                                                  site_url(ob), sections)
        except Exception as e:  # noqa: BLE001 — 예외 문구에 주소·링크가 섞일 수 있어 종류만 남긴다
            logger.warning("onboarding welcome mail failed: %s", type(e).__name__)
            for link, u in ((wr_link, wr_url), (ti_link, ti_url)):
                if u:
                    link.last_error = "invite_mail_failed"  # 개별 발송과 같은 표시(다시 보내면 새 링크)
            raise _stop("mail", 502, "invite_mail_failed", "메일 서버에 보내지 못했습니다.", dead) from None
        finally:
            sections = None
    except BaseException:
        hcms_token = None  # 중단 — 토큰은 DB 에 들어가지 않았다(이전 초대가 그대로 살아 있다)
        raise
    finally:
        hcms_url = wr_url = ti_url = None  # 링크 참조를 끊는다(메일 함수에만 넘겼다)

    # 메일이 나간 뒤에만 기록한다 ─────────────────────────────────────
    if hcms_token:
        customer_invite.issue(db, m.seq, staff_id, token=hcms_token)
        hcms_token = None
    if mode.get("wealthreach") == "link":
        wl.mark_invite_sent(wr_link, wr_exp)
    if mode.get("crawling") == "link":
        tl.mark_invite_sent(ti_link, ti_exp)
    masked = tl.mask_email(email)
    parts = [f"{SERVICE_LABELS[k]}({'링크' if mode[k] == 'link' else '로그인 주소'})" for k in chosen]
    note = f"{svc.WELCOME_NOTE_PREFIX} — {', '.join(parts)} / 수신 {masked}"
    ob = svc.mark_step(db, ob.id, svc.WELCOME_STEP_NO, "done", {"note": note[:svc.NOTE_MAX]}, staff_id, now)
    return ob, {"to": masked, "services": [{"key": k, "mode": mode[k]} for k in chosen]}
