# backend/app/services/provision_runs.py
"""고객 사이트 생성 run 상태 기계 (설계서 2026-10-24-hcms-onboarding-design §7, 공통 규약 JOB-2026-10-24-014).

상태: queued → running → (waiting → answered → running)* → done | error | cancelled
- 직원 API(managed/site_runs.py)는 run 생성·답변·재개·취소만 한다.
- 러너 API(internal_provision.py)는 next 로 run 을 가져가고 events 로 진행을 알린다.
- 입력값은 정규식을 통과한 값만 params 에 넣는다(claude 프롬프트에 들어가므로). 비밀값은 params 에 넣지 않는다.
- 오류는 ProvisionError → {ok:false, code, message}. 메시지에 입력값(특히 비밀값)을 넣지 않는다.
"""
import asyncio
import ipaddress
import json
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Callable, Literal

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.models.provision import ACTIVE_STATUSES, ProvisionEvent, ProvisionRun
from app.services import provision_crypto

# ── 상수 ────────────────────────────────────────────────────────────────

STEP_LABELS = {
    "create": ["사전 점검", "포트 배정", "계정", "DB", "앱 골격", "방화벽", "nginx", "DNS", "인증서", "결과"],
    "import": ["사전 점검", "source 분석", "포트 배정", "계정", "DB 이전", "파일 이전", "환경 재구성", "서비스",
               "방화벽·nginx", "도메인 전환", "마무리"],
    # createsite 내부 사이트 배포 키 설치(JOB-2026-10-24-031) — hcms 가 만드는 후속 run, 단계 1개(러너 steps.LABELS 와 같음)
    "pubkey": ["SSH 키 설치"],
    # 사이트 제거(JOB-2026-10-26-012) — 완료된 create run 에서 직원이 시작하는 run(services/site_remove), 러너 steps.LABELS 와 같음
    "remove": ["사전 점검", "nginx", "인증서", "DNS", "서비스·권한", "방화벽", "DB", "계정", "정리"],
}
# 사이트를 만드는 run(직원이 만든다). pubkey·remove 는 완료된 사이트 run 뒤에 만드는 후속 작업이라
# 사이트 준비 단계·WealthReach/createsite 연결·접속 테스트 재사용 판정에 넣지 않는다
SITE_MODES = ("create", "import")
# 새로 생성할 때의 앱 스택(JOB-2026-12-07-016). 맥미니 러너 steps.STACKS · addsite stacks.STACKS 와 같은 목록.
# 기본값은 params 에 넣지 않는다(예전 run·접속 테스트와 같은 모양).
DEFAULT_STACK = "next-fastapi"
RUST_STACK = "vite-axum"
JAVA_STACK = "vite-spring"  # Java(Spring Boot) + Vite (JOB-2026-12-08-003)
PY_STACK = "vite-fastapi"  # Python(FastAPI) + Vite (JOB-2026-12-08-004)
GO_STACK = "vite-gin"  # Go(Gin) + Vite (JOB-2026-12-08-004)


def run_stack(run: "ProvisionRun | None") -> str:
    return ((run.params or {}) if run is not None else {}).get("stack") or DEFAULT_STACK
TERMINAL_STATUSES = ("done", "error", "cancelled")
EVENT_TYPES = ("step_start", "step_end", "output", "input_required", "done", "error")

STALE_RUNNING = timedelta(minutes=30)  # running 인데 이만큼 소식이 없으면 다시 가져갈 수 있다
ANSWER_TIMEOUT = timedelta(hours=24)
SECRETS_TTL = timedelta(hours=2)
PREFLIGHT_VALID = timedelta(hours=24)

OUTPUT_TAIL = 4000
PAYLOAD_STR_MAX = 4000
PAYLOAD_MAX_BYTES = 16 * 1024
SECRET_MAX_LEN = 512

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SITE_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
USER_RE = re.compile(r"^[a-z][a-z0-9]{2,30}$")
# 외부 서버 로그인 계정(root·ubuntu·ec2-user 등) — 사이트 계정 규칙보다 넓지만 셸 특수문자는 없다
LOGIN_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
SOURCE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,200}$")
# 사내 source 는 사이트 계정 홈 아래만(web1·post 의 /root·/etc 등을 sudo 로 읽어 가지 못하게)
INTERNAL_SOURCE_PATH_RE = re.compile(r"^/home/[a-z][a-z0-9_-]{0,31}(/[A-Za-z0-9._-]+)*$")
# source 로 쓸 수 있는 사내 서버 — addsite migrate._source_server → common.internal_server 중 앱 서버(web2)만
SOURCE_ALIASES = frozenset({"web2"})
DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9-]{1,63}$")  # 답변 규칙(domain_label)용
# DNS 라벨(params.dns_label) — addsite _label·러너 LABEL_RE 와 같음(앞뒤 '-' 불가)
DNS_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
PORT_RE = re.compile(r"^[0-9]{4,5}$")
HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
# 러너가 보내는 답 인자: ""(같은 명령 재실행·포트 확인), "--on-exists", "--confirm", "--fport/--bport"
ANSWER_FLAG_RE = re.compile(r"^(--[a-z0-9][a-z0-9-]{0,40}(/--[a-z0-9][a-z0-9-]{0,40})?)?$")


def _ok_port_rule(value: str) -> bool:
    # 수동 포트는 frontend 값 — 러너가 backend = +1 로 쓰므로 9999 까지
    return bool(PORT_RE.fullmatch(value)) and 8000 <= int(value) <= 9999


# 자유입력 답변 규칙(설계서 §7-5-2). 규칙 없는 질문은 보기 중에서만 고른다.
ANSWER_RULES: dict[str, Callable[[str], bool]] = {
    "user": lambda v: bool(USER_RE.fullmatch(v)),
    "port": _ok_port_rule,
    "site": lambda v: bool(SITE_RE.fullmatch(v)),
    "domain_label": lambda v: bool(DOMAIN_LABEL_RE.fullmatch(v)),
}


class ProvisionError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


def error_body(code: str, message: str) -> dict:
    return {"ok": False, "code": code, "message": message}


def _validation_message(e: ValidationError | RequestValidationError) -> str:
    """입력값 없이 위치와 사유만(비밀값이 응답에 섞이지 않게)."""
    parts = []
    for err in e.errors()[:5]:
        loc = ".".join(str(x) for x in err.get("loc", ()) if x != "body")
        parts.append(f"{loc}: {err.get('msg', '')}" if loc else str(err.get("msg", "")))
    return "; ".join(parts) or "입력 형식이 올바르지 않습니다."


class ProvisionAPIRoute(APIRoute):
    """이 라우터들의 오류를 {ok:false, code, message} 로 돌려준다.

    FastAPI 기본 422 는 받은 값(input)을 그대로 응답에 넣어 비밀번호가 되돌아갈 수 있으므로 여기서 가린다.
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except ProvisionError as e:
                return JSONResponse(error_body(e.code, e.message), status_code=e.status)
            except RequestValidationError as e:
                return JSONResponse(error_body("invalid", _validation_message(e)), status_code=422)

        return handler


def is_uuid(value: str) -> bool:
    return bool(UUID_RE.fullmatch(value or ""))


# ── 직원 요청 검증 ──────────────────────────────────────────────────────

def _check(regex: re.Pattern, value: str, what: str) -> str:
    if not isinstance(value, str) or not regex.fullmatch(value):
        raise ValueError(f"{what} 형식이 올바르지 않습니다.")
    return value


def _check_ipv4(value: str) -> str:
    try:
        ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, ValueError):
        raise ValueError("IPv4 주소 형식이 올바르지 않습니다.") from None
    return value


def _check_host(value: str) -> str:
    if HOSTNAME_RE.fullmatch(value or ""):
        return value
    return _check_ipv4(value)


class _In(BaseModel):
    model_config = ConfigDict(extra="ignore")


# 맥미니가 아는 외부 서버(JOB-2026-11-05-009). 화면 목록·형식 검사용 사본이다 — 기준은 맥미니 러너
# scripts/onboarding-runner/known_servers.json 이고, 러너가 IP·계정을 다시 대조하고 비밀번호도 맥미니 파일에서 읽는다.
# ip/port/user = 앱(계정·서비스) 서버. split = nginx·인증서·DNS A 는 web, 앱은 사설 IP 로 프록시.
KNOWN_EXT_SERVERS: dict[str, dict] = {
    "mt": {"label": "mt (mt_n1 → mt_n2)", "kind": "split", "ip": "101.79.25.116", "port": 22, "user": "root",
           "app_name": "mt_n2", "app_private_ip": "192.168.0.7", "web_name": "mt_n1", "web_ip": "49.50.137.233",
           "dbs": [{"alias": "mt_db", "label": "mt_db (Naver CDB PostgreSQL)", "engine": "postgresql",
                    "host": "pg-49hv9h.vpc-cdb-kr.ntruss.com", "port": 5432}]},
    "dc": {"label": "dc (dc_n1 → dc_n2)", "kind": "split", "ip": "211.233.206.72", "port": 22, "user": "root",
           "app_name": "dc_n2", "app_private_ip": "10.0.1.8", "web_name": "dc_n1", "web_ip": "211.233.197.150",
           "dbs": [{"alias": "dc_db", "label": "dc_db (Naver CDB PostgreSQL 10.0.1.7)", "engine": "postgresql",
                    "host": "10.0.1.7", "port": 5432}]},
    "hk_n_mail": {"label": "hk_n_mail (단일 서버)", "kind": "single", "ip": "211.233.201.207", "port": 22,
                  "user": "root", "app_name": "hk_n_mail", "dbs": []},
}
# dbs = 그 앱 서버에서 쓰는 DB 서버(inventory databases, JOB-2026-11-05-014). host 는 앱 서버에서 보는 주소(사설).
# Naver CDB 는 DB·계정을 콘솔에서 만든다(관리자 계정에 CREATEDB·CREATEROLE 없음) → 화면은 고르고 이름·계정·비밀번호만 입력


def known_ext_servers() -> list[dict]:
    """화면 목록(비밀번호·파일 경로 없음)."""
    return [{"alias": a, **v} for a, v in KNOWN_EXT_SERVERS.items()]


class ExtIn(_In):
    ip: str
    port: int = Field(ge=1, le=65535)
    user: str
    alias: str | None = None      # 맥미니가 아는 서버(KNOWN_EXT_SERVERS). 있으면 로그인 비밀번호를 받지 않는다

    @model_validator(mode="after")
    def check_alias(self):
        if self.alias is None:
            return self
        known = KNOWN_EXT_SERVERS.get(self.alias)
        if known is None:
            raise ValueError("알 수 없는 외부 서버입니다.")
        if (self.ip, self.port, self.user) != (known["ip"], known["port"], known["user"]):
            raise ValueError("외부 서버 목록의 IP·포트·계정과 다릅니다.")
        return self

    @field_validator("ip")
    @classmethod
    def check_ip(cls, v: str) -> str:
        return _check_ipv4(v)

    @field_validator("user")
    @classmethod
    def check_user(cls, v: str) -> str:
        return _check(LOGIN_USER_RE, v, "접속 계정")


class DbConnIn(_In):
    host: str
    port: int = Field(ge=1, le=65535)
    name: str
    user: str

    @field_validator("host")
    @classmethod
    def check_host(cls, v: str) -> str:
        return _check_host(v)

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _check(DB_NAME_RE, v, "DB 이름")

    @field_validator("user")
    @classmethod
    def check_user(cls, v: str) -> str:
        return _check(DB_NAME_RE, v, "DB 계정")


class ExtDbIn(DbConnIn):
    """사이트 준비 ext_db 전용(onboarding 은 DbConnIn 그대로). alias = 외부 DB 목록에서 고른 경우, 검사는 _cross_check"""
    alias: str | None = None


class SourceDbIn(DbConnIn):
    type: Literal["postgresql", "mysql"]


class SourceIn(_In):
    alias_or_ext: str
    path: str
    db: SourceDbIn | None = None

    @field_validator("alias_or_ext")
    @classmethod
    def check_alias(cls, v: str) -> str:
        # 사내 별칭(SOURCE_ALIASES) 또는 ext:<IPv4>:<port>:<로그인 계정> (addsite --source 형식)
        if not isinstance(v, str):
            raise ValueError("source 서버 형식이 올바르지 않습니다.")
        if v.startswith("ext:"):
            parts = v.split(":")
            if len(parts) != 4 or not parts[2].isdigit() or not 1 <= int(parts[2]) <= 65535:
                raise ValueError("source 서버는 ext:<IP>:<포트>:<계정> 형식입니다.")
            if str(ipaddress.IPv4Address(_check_ipv4(parts[1]))) != parts[1] or str(int(parts[2])) != parts[2]:
                raise ValueError("source 서버는 ext:<IP>:<포트>:<계정> 형식입니다.")
            _check(LOGIN_USER_RE, parts[3], "source 접속 계정")
            return v
        if v not in SOURCE_ALIASES:
            raise ValueError("source 사내 서버는 " + ", ".join(sorted(SOURCE_ALIASES)) + " 만 쓸 수 있습니다.")
        return v

    @field_validator("path")
    @classmethod
    def check_path(cls, v: str) -> str:
        _check(SOURCE_PATH_RE, v, "source 경로")
        if ".." in v.split("/"):
            raise ValueError("source 경로에 '..' 를 쓸 수 없습니다.")
        return v

    @model_validator(mode="after")
    def check_internal_home(self):
        # 사내 서버에서는 /home/<계정> 아래만 가져온다(외부 source 는 고객 서버라 /var/www 등도 허용)
        if not self.alias_or_ext.startswith("ext:") and not INTERNAL_SOURCE_PATH_RE.fullmatch(self.path):
            raise ValueError("사내 서버 source 경로는 /home/<계정> 아래여야 합니다.")
        return self


class SecretsIn(_In):
    ext_login_pass: str | None = Field(None, max_length=SECRET_MAX_LEN)
    ext_sudo_pass: str | None = Field(None, max_length=SECRET_MAX_LEN)
    ext_db_pass: str | None = Field(None, max_length=SECRET_MAX_LEN)
    src_login_pass: str | None = Field(None, max_length=SECRET_MAX_LEN)
    src_sudo_pass: str | None = Field(None, max_length=SECRET_MAX_LEN)
    src_db_pass: str | None = Field(None, max_length=SECRET_MAX_LEN)

    @field_validator("*")
    @classmethod
    def check_no_control(cls, v: str | None) -> str | None:
        # 비밀 파일은 KEY=VALUE 줄 형식 — 줄바꿈·NUL 이 들어가면 다른 키를 덮어쓸 수 있다
        if v is not None and any(ch in v for ch in "\r\n\x00"):
            raise ValueError("줄바꿈 문자는 쓸 수 없습니다.")
        return v

    def provided(self) -> dict[str, str]:
        return {k: v for k, v in self.model_dump().items() if v}


class RunIn(_In):
    mode: Literal["create", "import"]
    target: Literal["internal", "external"]
    site: str
    user: str
    db_type: Literal["postgresql", "mysql", "none"]
    stack: Literal["next-fastapi", "vite-axum", "vite-spring", "vite-fastapi", "vite-gin"] = "next-fastapi"
    dns_mode: Literal["new", "sub", "skip"]
    dns_domain: str | None = None
    dns_label: str | None = None
    tls_www: bool = False
    ext: ExtIn | None = None
    ext_db: ExtDbIn | None = None
    source: SourceIn | None = None
    secrets: SecretsIn | None = None
    onboarding_seq: int | None = Field(None, ge=1)
    onboarding_id: int | None = Field(None, ge=1)  # 주면 생성 직후 그 온보딩에 연결(site_runs._create) — 없으면 예전과 같다

    @field_validator("site")
    @classmethod
    def check_site(cls, v: str) -> str:
        return _check(SITE_RE, v, "사이트명")

    @field_validator("user")
    @classmethod
    def check_user(cls, v: str) -> str:
        return _check(USER_RE, v, "계정명")

    @field_validator("dns_domain")
    @classmethod
    def check_dns_domain(cls, v: str | None) -> str | None:
        return None if v is None else _check(SITE_RE, v, "DNS 도메인")

    @field_validator("dns_label")
    @classmethod
    def check_dns_label(cls, v: str | None) -> str | None:
        return None if v is None else _check(DNS_LABEL_RE, v, "DNS 라벨")


class ResumeIn(_In):
    from_: Literal["failed", "start"] = Field(alias="from")
    secrets: SecretsIn | None = None


class ContinueIn(_In):
    answer: str = Field(min_length=1, max_length=255)


def parse_model(model: type[BaseModel], body: Any):
    if not isinstance(body, dict):
        raise ProvisionError(422, "invalid", "JSON 객체가 필요합니다.")
    try:
        return model.model_validate(body)
    except ValidationError as e:
        raise ProvisionError(422, "invalid", _validation_message(e)) from None


def _cross_check(req: RunIn) -> None:
    def bad(msg: str):
        raise ProvisionError(422, "invalid", msg)

    if req.target == "external" and req.ext is None:
        bad("외부 서버는 ext(IP·포트·계정)가 필요합니다.")
    if req.target == "internal" and (req.ext is not None or req.ext_db is not None):
        bad("내부 서버에는 ext·ext_db 를 쓰지 않습니다.")
    if req.mode == "import" and req.source is None:
        bad("가져오기는 source 정보가 필요합니다.")
    if req.mode == "create" and req.source is not None:
        bad("새로 생성에는 source 를 쓰지 않습니다.")
    if req.mode != "create" and req.stack != DEFAULT_STACK:
        bad("개발 스택은 새로 생성에서만 고릅니다.")
    if req.dns_mode == "sub" and not (req.dns_domain and req.dns_label):
        bad("서브도메인 방식은 dns_domain 과 dns_label 이 필요합니다.")
    if req.dns_label and req.dns_domain and f"{req.dns_label}.{req.dns_domain}" != req.site:
        bad("dns_label.dns_domain 이 사이트명과 같아야 합니다(러너·addsite 가 같은 규칙으로 거부).")
    if req.target == "external" and req.mode == "create" and req.db_type != "none" and req.ext_db is None:
        bad("외부 서버에 DB 를 쓰려면 ext_db(접속 정보)가 필요합니다.")
    alias = req.ext.alias if req.ext is not None else None
    db_alias = req.ext_db.alias if req.ext_db is not None else None
    if db_alias:
        dbs = {d["alias"]: d for d in (KNOWN_EXT_SERVERS[alias]["dbs"] if alias else [])}
        known_db = dbs.get(db_alias)
        if known_db is None:
            bad("고른 외부 서버에서 쓸 수 없는 DB 서버입니다.")
        if (req.ext_db.host, req.ext_db.port) != (known_db["host"], known_db["port"]) or req.db_type != known_db["engine"]:
            bad("DB 서버 목록의 host·port·엔진과 다릅니다.")
    if alias and KNOWN_EXT_SERVERS[alias]["kind"] == "split" and req.mode != "create":
        bad("웹·앱 분리 서버는 새로 생성만 할 수 있습니다.")
    if req.secrets is not None:
        given = req.secrets.provided()
        if alias and any(k in given for k in ("ext_login_pass", "ext_sudo_pass")):
            bad("목록에서 고른 서버는 로그인 비밀번호를 받지 않습니다(맥미니가 읽습니다).")
        if req.target != "external" and any(k.startswith("ext_") for k in given):
            bad("외부 서버 비밀번호는 외부 대상에서만 받습니다.")
        if req.mode != "import" and any(k.startswith("src_") for k in given):
            bad("source 비밀번호는 가져오기에서만 받습니다.")


def _conn_key(params: dict) -> tuple:
    """접속 테스트와 본 실행이 같은 대상인지 비교하는 값."""
    src = params.get("source") or {}
    # 스택마다 사전 점검 도구가 달라 다른 스택의 접속 테스트로는 시작하지 못하게 한다
    return (params.get("mode"), params.get("target"), json.dumps(params.get("ext"), sort_keys=True),
            src.get("alias_or_ext"), src.get("path"), params.get("stack") or DEFAULT_STACK)


def build_params(req: RunIn) -> dict:
    p: dict[str, Any] = {
        "mode": req.mode, "target": req.target, "site": req.site, "user": req.user,
        "db_type": req.db_type, "dns_mode": req.dns_mode, "tls_www": bool(req.tls_www),
        "dry_run": bool(settings.ONBOARDING_DRY_RUN),
    }
    if req.stack != DEFAULT_STACK:
        p["stack"] = req.stack
    if req.dns_domain:
        p["dns_domain"] = req.dns_domain
    if req.dns_label:
        p["dns_label"] = req.dns_label
    if req.ext is not None:
        p["ext"] = req.ext.model_dump(exclude_none=True)     # 직접 입력은 alias 키 없음(기존 접속 테스트와 같은 값)
    if req.ext_db is not None:
        p["ext_db"] = req.ext_db.model_dump(exclude_none=True)
    if req.source is not None:
        p["source"] = req.source.model_dump(exclude_none=True)
    # 어떤 비밀 키가 들어왔는지만(값 없음) — 재개 때 다시 받아야 하는지 판단에 쓴다
    if req.secrets is not None:
        p["secret_keys"] = sorted(provision_crypto.map_secrets(req.secrets.provided()))
    return p


def needs_secrets(run: ProvisionRun) -> bool:
    """외부 대상·가져오기 중 생성 때 비밀번호를 받은 run 만 재개 때 다시 받는다."""
    params = run.params or {}
    return (run.target == "external" or run.mode == "import") and bool(params.get("secret_keys"))


def _encrypt(secrets: SecretsIn | None, now: datetime) -> tuple[str | None, datetime | None]:
    if secrets is None:
        return None, None
    mapped = provision_crypto.map_secrets(secrets.provided())
    if not mapped:
        return None, None
    try:
        blob = provision_crypto.encrypt_secrets(mapped, settings.ONBOARDING_RUNNER_PUBKEY_FILE)
    except provision_crypto.PubkeyUnavailable:
        raise ProvisionError(503, "pubkey_unavailable", "러너 공개키가 설정되지 않아 비밀번호를 받을 수 없습니다.") from None
    return blob, now + SECRETS_TTL


def require_enabled() -> None:
    if not settings.ONBOARDING_ENABLED:
        raise ProvisionError(409, "disabled", "사이트 생성 기능이 꺼져 있습니다(ONBOARDING_ENABLED).")


def _active_conflict(db: Session, site: str, exclude_id: str | None = None) -> bool:
    """친절한 409 를 위한 사전 확인. 실제 보장은 active_site UNIQUE 인덱스(IntegrityError).

    FOR UPDATE 를 쓰지 않는다 — 빈 결과에 걸리는 InnoDB gap lock 으로 다른 사이트 생성끼리 교착될 수 있다.
    """
    q = db.query(ProvisionRun.id).filter(ProvisionRun.site == site, ProvisionRun.status.in_(ACTIVE_STATUSES))
    if exclude_id:
        q = q.filter(ProvisionRun.id != exclude_id)
    return q.first() is not None


def is_real_remove_done(r: ProvisionRun) -> bool:
    """실제로(dry-run 아님) 끝난 사이트 제거 run(JOB-2026-10-26-012)."""
    return r.mode == "remove" and r.status == "done" and not (r.params or {}).get("dry_run")


def require_not_removed(db: Session, run: ProvisionRun) -> None:
    """연동 연결·온보딩 연결 전 확인 — 이 사이트 run 을 실제로 제거했거나, 이 사이트의 제거 run 이 진행 중이면 409.

    화면에서만 막으면 직접 API 호출로 지워진 사이트에 새 연결(원격 생성 호출·키 설치 run)이 생긴다.
    같은 사이트를 새 create run 으로 다시 만들었으면 그 run 은 제거 대상(from_run_id)이 아니라 막지 않는다."""
    rows = (db.query(ProvisionRun)
            .filter(ProvisionRun.site == run.site, ProvisionRun.mode == "remove")
            .order_by(ProvisionRun.created_at.desc()).limit(50).all())
    if any(r.status in ACTIVE_STATUSES for r in rows):
        raise ProvisionError(409, "site_removing", "이 사이트의 제거 작업이 진행 중이라 연결할 수 없습니다.")
    if any(is_real_remove_done(r) and (r.params or {}).get("from_run_id") == run.id for r in rows):
        raise ProvisionError(409, "site_removed", "제거된 사이트라 연결할 수 없습니다.")


def _find_preflight(db: Session, params: dict, now: datetime) -> ProvisionRun | None:
    rows = (db.query(ProvisionRun)
            .filter(ProvisionRun.site == params["site"], ProvisionRun.preflight_only.is_(True),
                    ProvisionRun.mode.in_(SITE_MODES),
                    ProvisionRun.status == "done", ProvisionRun.updated_at >= now - PREFLIGHT_VALID)
            .order_by(ProvisionRun.updated_at.desc()).limit(20).all())
    key = _conn_key(params)
    for r in rows:
        if _conn_key(r.params or {}) == key:
            return r
    return None


def create_run(db: Session, staff_id: int | None, body: Any, preflight_only: bool,
               now: datetime | None = None) -> ProvisionRun:
    require_enabled()
    now = now or datetime.now()
    req = parse_model(RunIn, body)
    _cross_check(req)
    if req.onboarding_id is not None:
        if req.onboarding_seq is not None and req.onboarding_seq != req.onboarding_id:
            raise ProvisionError(422, "invalid", "onboarding_id 와 onboarding_seq 가 다릅니다.")
        req.onboarding_seq = req.onboarding_id
    if preflight_only and not (req.target == "external" or req.mode == "import"):
        raise ProvisionError(422, "invalid", "접속 테스트는 외부 대상이거나 가져오기일 때만 합니다.")
    params = build_params(req)

    if not preflight_only and (req.target == "external" or req.mode == "import"):
        pre = _find_preflight(db, params, now)
        fp = ((pre.result or {}).get("host_fingerprint") if pre else None)
        if pre is None or (req.target == "external" and not (isinstance(fp, str) and fp)):
            raise ProvisionError(409, "preflight_required", "24시간 안에 통과한 접속 테스트가 없습니다. [접속 테스트]를 먼저 실행하세요.")
        if isinstance(fp, str) and fp:
            params["host_fingerprint"] = fp[:255]
            # createsite 외부 등록에 필요한 키 종류(JOB-2026-11-05-022). 본 실행 결과에도 러너가 넣지만 접속 테스트 값도 남긴다
            kt = (pre.result or {}).get("host_key_type")
            if isinstance(kt, str) and re.fullmatch(r"[a-z0-9-]{3,40}", kt):
                params["host_key_type"] = kt

    if _active_conflict(db, req.site):
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.")
    blob, expires = _encrypt(req.secrets, now)
    run = ProvisionRun(
        id=str(uuid.uuid4()), onboarding_seq=req.onboarding_seq, mode=req.mode, target=req.target, site=req.site,
        status="queued", preflight_only=preflight_only, last_completed_step=-1, params=params,
        secret_blob=blob, secrets_expires_at=expires, created_by=staff_id, created_at=now, updated_at=now,
    )
    db.add(run)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.") from None
    return run


def create_pubkey_run(db: Session, parent: ProvisionRun, staff_id: int | None, public_key_line: str,
                      public_key_fingerprint: str, now: datetime | None = None, ext: dict | None = None) -> ProvisionRun:
    """createsite 내부 사이트 배포 공개키 설치 run(설계서 createsite_spec §1). 검사는 호출자(createsite_link)가 끝냈다.

    부모 run 은 done 이라 active_site UNIQUE 와 겹치지 않는다. 같은 사이트에 진행 중인 pubkey run 이 있으면 새로 만들지 않고
    그 run 을 돌려준다. 진행 중인 다른 run(재생성 등)이 있으면 409 run_active."""
    require_enabled()
    now = now or datetime.now()
    active = (db.query(ProvisionRun)
              .filter(ProvisionRun.site == parent.site, ProvisionRun.status.in_(ACTIVE_STATUSES)).first())
    if active is not None:
        ap = active.params or {}
        # 같은 키(지문)일 때만 — 학습 사이트 신청자 키 run(learner_pubkey)을 createsite 키 run 으로 받아들이지 않게
        if (active.mode == "pubkey" and ap.get("parent_run_id") == parent.id
                and ap.get("public_key_fingerprint") == public_key_fingerprint):
            return active
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.")
    user = (parent.result or {}).get("ssh_username") or (parent.params or {}).get("user")
    target = "external" if ext is not None else "internal"
    params = {
        "mode": "pubkey", "target": target, "site": parent.site, "user": user, "parent_run_id": parent.id,
        "public_key_line": public_key_line, "public_key_fingerprint": public_key_fingerprint,
        "dry_run": bool(settings.ONBOARDING_DRY_RUN),
    }
    if ext is not None:
        # 외부(JOB-2026-11-05-023): 알려진 서버만(호출자 createsite_link.external_key_server). 러너가 설치 전에 이 지문으로 다시 확인
        params["ext"] = dict(ext)
        params["host_fingerprint"] = (parent.params or {})["host_fingerprint"]
    run = ProvisionRun(
        id=str(uuid.uuid4()), onboarding_seq=parent.onboarding_seq, mode="pubkey", target=target, site=parent.site,
        status="queued", preflight_only=False, last_completed_step=-1, params=params,
        created_by=staff_id, created_at=now, updated_at=now,
    )
    sp = db.begin_nested()  # 경합으로 실패해도 호출자가 이미 저장한 연결 기록(공개키 등)은 남긴다
    db.add(run)
    try:
        db.flush()
        sp.commit()
    except IntegrityError:
        sp.rollback()
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.") from None
    return run


def create_remove_run(db: Session, parent: ProvisionRun, staff_id: int | None, params: dict,
                      now: datetime | None = None) -> ProvisionRun:
    """사이트 제거 run(JOB-2026-10-26-012). 검사·params 조립은 호출자(services/site_remove)가 끝냈다.

    부모 create run 은 done 이라 active_site UNIQUE 와 겹치지 않는다. 같은 사이트에 진행 중인 run 이 있으면 409 run_active."""
    require_enabled()
    now = now or datetime.now()
    if _active_conflict(db, parent.site):
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.")
    run = ProvisionRun(
        id=str(uuid.uuid4()), onboarding_seq=parent.onboarding_seq, mode="remove", target="internal", site=parent.site,
        status="queued", preflight_only=False, last_completed_step=-1, params=params,
        created_by=staff_id, created_at=now, updated_at=now,
    )
    db.add(run)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.") from None
    return run


# ── 직원 동작 ───────────────────────────────────────────────────────────

def get_run(db: Session, run_id: str, lock: bool = False) -> ProvisionRun:
    if not is_uuid(run_id):
        raise ProvisionError(404, "not_found", "작업을 찾을 수 없습니다.")
    q = db.query(ProvisionRun).filter(ProvisionRun.id == run_id)
    if lock:
        q = q.with_for_update()
    run = q.first()
    if run is None:
        raise ProvisionError(404, "not_found", "작업을 찾을 수 없습니다.")
    return run


def _clear_question(run: ProvisionRun) -> None:
    """질문 카드(질문·보기·답변 규칙)만 지운다. pending_step·pending_answer 는 러너가 next·answer 로 읽어 가므로 남긴다."""
    run.pending_question = None
    run.pending_options = None
    run.pending_answer_rule = None


def _clear_pending(run: ProvisionRun) -> None:
    run.pending_step = None
    _clear_question(run)
    run.pending_answer = None


def validate_answer(run: ProvisionRun, answer: str) -> str:
    options = run.pending_options or []
    if answer in options:
        return answer
    check = ANSWER_RULES.get(run.pending_answer_rule or "")
    if check is not None and check(answer):
        return answer
    raise ProvisionError(422, "answer_invalid", "보기 중에서 고르거나 허용된 형식으로 입력하세요.")


def continue_run(db: Session, run_id: str, body: Any, now: datetime | None = None) -> ProvisionRun:
    req = parse_model(ContinueIn, body)
    run = get_run(db, run_id, lock=True)
    if run.status != "waiting":
        raise ProvisionError(409, "not_waiting", "답변을 기다리는 상태가 아닙니다.")
    run.pending_answer = validate_answer(run, req.answer)
    _clear_question(run)  # 답을 받았으면 질문 카드는 내린다(남아 있으면 run 이 계속 도는 동안 화면에 그대로 보였다)
    run.status = "answered"
    run.updated_at = now or datetime.now()
    return run


def resume_run(db: Session, run_id: str, body: Any, now: datetime | None = None) -> ProvisionRun:
    require_enabled()
    now = now or datetime.now()
    req = parse_model(ResumeIn, body or {})
    run = get_run(db, run_id, lock=True)
    if run.status != "error":
        raise ProvisionError(409, "not_resumable", "실패한 작업만 재개할 수 있습니다.")
    if req.secrets is not None:
        given = req.secrets.provided()
        if run.target != "external" and any(k.startswith("ext_") for k in given):
            raise ProvisionError(422, "invalid", "외부 서버 비밀번호는 외부 대상에서만 받습니다.")
        if run.mode != "import" and any(k.startswith("src_") for k in given):
            raise ProvisionError(422, "invalid", "source 비밀번호는 가져오기에서만 받습니다.")
    blob, expires = _encrypt(req.secrets, now)
    if blob is None and needs_secrets(run) and not run.secret_blob:
        raise ProvisionError(409, "secrets_expired", "비밀번호를 다시 입력해야 합니다.")
    if _active_conflict(db, run.site, exclude_id=run.id):
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.")
    if blob is not None:
        run.secret_blob, run.secrets_expires_at = blob, expires
        params = dict(run.params or {})
        params["secret_keys"] = sorted(provision_crypto.map_secrets(req.secrets.provided()))
        run.params = params
    if req.from_ == "start":
        run.last_completed_step = -1
    run.status = "queued"
    run.error_code = None
    run.claimed_at = None
    _clear_pending(run)
    run.updated_at = now
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.") from None
    return run


def cancel_run(db: Session, run_id: str, now: datetime | None = None) -> ProvisionRun:
    run = get_run(db, run_id, lock=True)
    if run.status in ("done", "cancelled"):
        raise ProvisionError(409, "already_finished", "이미 끝난 작업입니다.")
    run.status = "cancelled"
    run.secret_blob = None
    run.secrets_expires_at = None
    _clear_pending(run)
    run.updated_at = now or datetime.now()
    return run


def expire_stale(db: Session, now: datetime | None = None) -> None:
    """답변 24시간 초과 → error(answer_timeout). 2시간 지난 암호문은 지운다(러너가 아직 못 가져간 queued 는 error)."""
    now = now or datetime.now()
    for run in (db.query(ProvisionRun)
                .filter(ProvisionRun.status == "waiting", ProvisionRun.updated_at < now - ANSWER_TIMEOUT).all()):
        run.status, run.error_code, run.updated_at = "error", "answer_timeout", now
    for run in (db.query(ProvisionRun)
                .filter(ProvisionRun.secret_blob.isnot(None), ProvisionRun.secrets_expires_at < now).all()):
        run.secret_blob = None
        if run.status == "queued":
            run.status, run.error_code = "error", "secrets_expired"
        run.updated_at = now
    db.flush()


# ── 러너 동작 ───────────────────────────────────────────────────────────

def claim_next(db: Session, now: datetime | None = None) -> ProvisionRun | None:
    """가장 오래된 queued/answered(또는 30분 넘게 소식 없는 running) run 1건을 running 으로 바꿔 가져간다.

    SELECT 후 조건부 UPDATE(compare-and-swap) — 동시에 두 러너가 같은 run 을 가져가지 못한다.
    """
    now = now or datetime.now()
    stale_before = now - STALE_RUNNING
    claimable = or_(
        ProvisionRun.status.in_(("queued", "answered")),
        (ProvisionRun.status == "running") & (or_(ProvisionRun.claimed_at.is_(None), ProvisionRun.claimed_at < stale_before)),
    )
    candidates = db.query(ProvisionRun.id).filter(claimable).order_by(ProvisionRun.created_at, ProvisionRun.id).limit(5).all()
    for (run_id,) in candidates:
        n = (db.query(ProvisionRun).filter(ProvisionRun.id == run_id, claimable)
             .update({ProvisionRun.status: "running", ProvisionRun.claimed_at: now, ProvisionRun.updated_at: now},
                     synchronize_session=False))
        if n == 1:
            db.commit()
            return db.get(ProvisionRun, run_id, populate_existing=True)
    db.commit()
    return None


def runner_view(run: ProvisionRun) -> dict:
    return {
        "run": {
            "id": run.id, "mode": run.mode, "target": run.target, "site": run.site, "status": run.status,
            "last_completed_step": run.last_completed_step, "preflight_only": bool(run.preflight_only),
            "params": run.params or {}, "pending_step": run.pending_step, "pending_answer": run.pending_answer,
        },
        "secret_blob": run.secret_blob,
    }


def _clip(value: Any, key: str | None = None, depth: int = 0) -> Any:
    """payload 안의 문자열을 자른다. 출력 꼬리(tail)는 뒤쪽을 남긴다."""
    if depth > 6:
        return None
    if isinstance(value, str):
        if len(value) <= PAYLOAD_STR_MAX:
            return value
        return value[-PAYLOAD_STR_MAX:] if key == "tail" else value[:PAYLOAD_STR_MAX]
    if isinstance(value, dict):
        return {str(k)[:64]: _clip(v, str(k), depth + 1) for k, v in list(value.items())[:100]}
    if isinstance(value, list):
        return [_clip(v, key, depth + 1) for v in value[:100]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:PAYLOAD_STR_MAX]


class EventIn(_In):
    seq: int = Field(ge=0, le=2_000_000_000)
    type: Literal["step_start", "step_end", "output", "input_required", "done", "error"]
    step: int = Field(ge=-1, le=100)
    payload: dict = Field(default_factory=dict)


def _input_required_fields(payload: dict) -> tuple[str, list[str], str | None]:
    question = payload.get("question")
    options = payload.get("options") or []
    rule = payload.get("answer_rule")
    flag = payload.get("answer_flag")
    if not isinstance(question, str) or not question.strip():
        raise ProvisionError(422, "invalid", "input_required 에 question 이 필요합니다.")
    if (not isinstance(options, list) or len(options) > 20
            or any(not isinstance(o, str) or not o or len(o) > 255 for o in options)):
        raise ProvisionError(422, "invalid", "options 는 255자 이하 문자열 20개까지입니다.")
    if rule is not None and rule not in ANSWER_RULES:
        raise ProvisionError(422, "invalid", "알 수 없는 answer_rule 입니다.")
    if not options and rule is None:
        raise ProvisionError(422, "invalid", "보기나 answer_rule 중 하나는 있어야 합니다.")
    if flag not in (None, "") and not (isinstance(flag, str) and ANSWER_FLAG_RE.fullmatch(flag)):
        raise ProvisionError(422, "invalid", "answer_flag 형식이 올바르지 않습니다.")
    return question[:2000], options, rule


def apply_event(db: Session, run_id: str, body: Any, now: datetime | None = None) -> bool:
    """러너 이벤트 1건 반영. 같은 seq 가 이미 있으면 아무것도 하지 않고 False."""
    now = now or datetime.now()
    ev = parse_model(EventIn, body)
    payload = _clip(ev.payload)
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > PAYLOAD_MAX_BYTES:
        raise ProvisionError(413, "payload_too_large", "payload 는 16KB 까지입니다.")
    run = get_run(db, run_id, lock=True)
    if db.query(ProvisionEvent.id).filter(ProvisionEvent.run_id == run.id, ProvisionEvent.seq == ev.seq).first():
        return False
    if run.status == "cancelled":
        raise ProvisionError(409, "cancelled", "취소된 작업입니다. 러너는 멈춰야 합니다.")
    if run.status == "done":
        raise ProvisionError(409, "already_finished", "이미 끝난 작업입니다.")
    if run.status != "running":
        # error·queued(직원이 재개)·waiting 인 run 에 늦게 온(좀비) 러너 이벤트가 상태를 덮지 못하게
        raise ProvisionError(409, "not_running", "러너가 가져간(running) 작업이 아닙니다. 러너는 멈춰야 합니다.")

    if ev.type == "step_start":
        _clear_question(run)  # 답변 뒤 다음 단계가 시작됐다 — 남은 질문이 있으면 내린다
    elif ev.type == "step_end":
        if payload.get("ok") is True:
            run.last_completed_step = max(run.last_completed_step, ev.step)
    elif ev.type == "output":
        tail = payload.get("tail")
        if isinstance(tail, str):
            run.pending_output = tail[-OUTPUT_TAIL:]
    elif ev.type == "input_required":
        question, options, rule = _input_required_fields(payload)
        run.status = "waiting"
        run.pending_step = ev.step
        run.pending_question = question
        run.pending_options = options
        run.pending_answer_rule = rule
        run.pending_answer = None
    elif ev.type == "done":
        result = payload.get("result")
        run.status = "done"
        run.result = result if isinstance(result, dict) else {}
        run.secret_blob = None
        run.secrets_expires_at = None
        _clear_pending(run)
    elif ev.type == "error":
        code = payload.get("code")
        run.status = "error"
        run.error_code = code if isinstance(code, str) and ERROR_CODE_RE.fullmatch(code) else "runner_error"
        run.secret_blob = None
        run.secrets_expires_at = None
    if run.status == "running":
        run.claimed_at = now  # 소식이 오는 동안은 stale 로 보지 않는다
    run.updated_at = now
    db.add(ProvisionEvent(run_id=run.id, seq=ev.seq, type=ev.type, step=ev.step, payload=payload, created_at=now))
    try:
        db.flush()
    except IntegrityError:  # 같은 seq 가 동시에 들어옴
        db.rollback()
        return False
    return True


def consume_secret(db: Session, run_id: str, now: datetime | None = None) -> None:
    run = get_run(db, run_id, lock=True)
    run.secret_blob = None
    run.updated_at = now or datetime.now()


# ── 응답 모양 ───────────────────────────────────────────────────────────

def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def step_labels(run: ProvisionRun) -> list[dict]:
    labels = STEP_LABELS.get(run.mode, [])
    if run.preflight_only:
        labels = labels[:1]
    return [{"step": i, "label": label} for i, label in enumerate(labels)]


def run_summary(run: ProvisionRun) -> dict:
    return {
        "id": run.id, "site": run.site, "mode": run.mode, "target": run.target, "status": run.status,
        "preflight_only": bool(run.preflight_only), "last_completed_step": run.last_completed_step,
        "dry_run": bool((run.params or {}).get("dry_run")), "onboarding_seq": run.onboarding_seq,
        "error_code": run.error_code, "created_at": _iso(run.created_at), "updated_at": _iso(run.updated_at),
    }


def event_dict(e: ProvisionEvent) -> dict:
    return {"seq": e.seq, "type": e.type, "step": e.step, "payload": e.payload or {}, "created_at": _iso(e.created_at)}


def run_detail(db: Session, run: ProvisionRun) -> dict:
    events = (db.query(ProvisionEvent).filter(ProvisionEvent.run_id == run.id)
              .order_by(ProvisionEvent.seq.desc()).limit(200).all())
    return {
        **run_summary(run),
        "params": run.params or {},
        "steps": step_labels(run),
        "pending_step": run.pending_step,
        "pending_question": run.pending_question,
        "pending_options": run.pending_options or [],
        "pending_answer_rule": run.pending_answer_rule,
        "pending_answer": run.pending_answer,
        "pending_output": run.pending_output,
        "result": run.result,
        "has_secrets": bool(run.secret_blob),
        "secrets_expires_at": _iso(run.secrets_expires_at),
        "needs_secrets_on_resume": needs_secrets(run) and not run.secret_blob,
        "created_by": run.created_by,
        "claimed_at": _iso(run.claimed_at),
        "events": [event_dict(e) for e in reversed(events)],
    }


# ── SSE ────────────────────────────────────────────────────────────────

def _sse(seq: int | None, event: str, data: dict) -> str:
    head = f"id: {seq}\n" if seq is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _fetch_after(session_factory, run_id: str, last_seq: int, limit: int = 200):
    db = session_factory()
    try:
        rows = (db.query(ProvisionEvent).filter(ProvisionEvent.run_id == run_id, ProvisionEvent.seq > last_seq)
                .order_by(ProvisionEvent.seq).limit(limit).all())
        out = [(r.seq, r.type, r.step, r.payload or {}) for r in rows]
        status = db.query(ProvisionRun.status).filter(ProvisionRun.id == run_id).scalar()
        return out, status
    finally:
        db.close()


async def event_stream(run_id: str, last_seq: int, session_factory, poll_s: float = 1.0,
                       keepalive_s: float = 15.0, limit: int = 200) -> AsyncIterator[str]:
    """seq > last_seq 인 이벤트를 재생한 뒤 1초마다 새 행을 본다. run 이 끝났고 더 읽을 행이 없으면 end 를 보내고 닫는다.

    요청 세션을 몇 분씩 붙잡지 않도록 조회마다 세션을 새로 연다(동기 DB 호출은 스레드풀에서).
    """
    last_sent = time.monotonic()
    while True:
        rows, status = await run_in_threadpool(_fetch_after, session_factory, run_id, last_seq, limit)
        if status is None:
            return
        for seq, typ, step, payload in rows:
            data = dict(payload)
            data["step"] = step
            yield _sse(seq, typ, data)
            last_seq = seq
            last_sent = time.monotonic()
        if len(rows) >= limit:
            continue
        if status in TERMINAL_STATUSES:
            yield _sse(None, "end", {"status": status})
            return
        if time.monotonic() - last_sent >= keepalive_s:
            yield ": keepalive\n\n"
            last_sent = time.monotonic()
        await asyncio.sleep(poll_s)
