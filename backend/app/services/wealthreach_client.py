# backend/app/services/wealthreach_client.py
"""WealthReach 내부 프로비저닝 API 호출기 (incident-hub JOB-2026-10-24-020).

계약: /opt/incident-hub/docs/handoff/onboarding-wealthreach.md §0.3·§3.1
- 서명 = hex(HMAC-SHA256(secret, ts + "\\n" + METHOD + "\\n" + path + "\\n" + hex(sha256(body)))), path 는 쿼리를 뺀 URL 경로
- 헤더: X-Hcms-Key-Id, X-Hcms-Timestamp(유닉스 초), X-Hcms-Nonce(32 hex), Idempotency-Key(쓰기만), X-Hcms-Signature
- 프록시를 거치지 않는다: X-Forwarded-For·Forwarded·X-Real-IP 를 보내지 않고 환경변수 프록시도 쓰지 않는다(trust_env=False)
- 연결 오류·5xx 만 최대 2번 다시 보낸다 — 같은 Idempotency-Key, 새 nonce·시각·서명.
  봉투가 있는 5xx 중 다시 보내도 같은 결과인 코드(provision.disabled, service_unavailable)는 바로 돌려준다.
  읽기 시간 초과 뒤 재시도가 409 idempotency_request_in_progress 면 WealthReach 가 아직 처리 중이라는 뜻 → 직원이 나중에 다시 누른다
- 키 파일은 일반 파일 + 권한 0600(그룹·기타 권한 없음) + 이 프로세스 소유 + 32바이트 이상이어야 한다(§0.3)
- 본문·키·응답 본문은 로그에 남기지 않는다(메서드·경로 틀·상태·코드만)
- createsite 내부 API(JOB-2026-10-24-031)도 같은 서명·봉투 규약이라 이 클래스를 물려 쓴다(createsite_client.py).
  서비스 이름(SERVICE)이 오류 코드 접두사·로그 이름이 되고(createsite_unreachable 등), 기본값은 예전 그대로 wealthreach
"""
import hashlib
import hmac
import json
import logging
import re
import os
import secrets
import stat
import time
from typing import Any
from urllib.parse import urlsplit

import requests

from app.core.config import settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10
MAX_RETRIES = 2
RETRY_BACKOFF_SECONDS = (0.5, 1.5)  # 테스트에서 0 으로 바꾼다
CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
NO_RETRY_CODES = frozenset({"provision.disabled", "service_unavailable"})  # 설정 문제 — 다시 보내도 같다
MIN_SECRET_BYTES = 32
ERROR_DETAIL_KEYS = ("invitation_id", "deploy_id")  # 오류 봉투 details 에서 받는 키(409 invitations.already_pending·createsite deploy_running)


class WealthreachError(Exception):
    """code = wealthreach 쪽 오류 코드 또는 hcms 쪽 코드(wealthreach_*). http_status 0 = 응답을 못 받음."""

    def __init__(self, code: str, http_status: int = 0, message: str = "WealthReach 호출에 실패했습니다.",
                 details: dict | None = None):
        super().__init__(code)
        self.code, self.http_status, self.message = code, http_status, message
        self.details = details or {}  # 오류 봉투 details 중 ERROR_DETAIL_KEYS 만(ID 문자열)

    def __str__(self) -> str:  # 메시지에 본문·URL 을 넣지 않는다
        return f"{self.code} (http {self.http_status})"


def body_bytes(payload: Any | None) -> bytes:
    """보내는 본문 그대로(서명도 이 바이트로). GET 은 b""."""
    if payload is None:
        return b""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def canonical(ts: str, method: str, path: str, body: bytes) -> bytes:
    path = urlsplit(path).path or "/"  # 쿼리·조각은 서명에 넣지 않는다
    return f"{ts}\n{method.upper()}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode("utf-8")


def sign(secret: bytes, ts: str, method: str, path: str, body: bytes) -> str:
    return hmac.new(secret, canonical(ts, method, path, body), hashlib.sha256).hexdigest()


def _secret_error(why: str, setting: str = "WEALTHREACH_PROVISION_SECRET_FILE",
                  service: str = "wealthreach") -> WealthreachError:
    # 문구에는 설정 이름만 — 경로·값은 넣지 않는다
    return WealthreachError(f"{service}_secret_missing", 0, f"{setting} {why}")


def read_secret(path: str | None = None, setting: str = "WEALTHREACH_PROVISION_SECRET_FILE",
                service: str = "wealthreach") -> bytes:
    """키 파일 첫 줄(앞뒤 공백 제거)의 utf-8 바이트. 없음·빈 값·권한 문제는 모두 <service>_secret_missing.

    path 를 비우면 WealthReach 설정값. setting·service 는 오류 문구·코드에만 쓴다(createsite 는 자기 값을 넘긴다)."""
    path = path if path is not None else settings.WEALTHREACH_PROVISION_SECRET_FILE

    def err(why: str) -> WealthreachError:
        return _secret_error(why, setting, service)

    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())  # 연 파일 자체를 본다(경로 검사 뒤 바꿔치기 방지)
            if not stat.S_ISREG(st.st_mode):
                raise err("가 일반 파일이 아닙니다.")
            if st.st_mode & 0o077:
                raise err("권한이 0600 이 아닙니다(그룹·기타 읽기 금지).")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise err("소유자가 이 프로세스 계정이 아닙니다.")
            line = f.readline(4096)
    except OSError:
        raise err("를 읽을 수 없습니다.") from None
    try:
        key = line.decode("utf-8").strip().encode("utf-8")
    except UnicodeDecodeError:
        key = b""
    if not key:
        raise err("가 비어 있습니다.")
    if len(key) < MIN_SECRET_BYTES:
        raise err(f"키가 너무 짧습니다({MIN_SECRET_BYTES}바이트 이상).")
    return key


class WealthreachClient:
    # 물려 쓰는 서비스가 바꾸는 값(오류 코드 접두사·로그 이름, 화면 문구, 키 파일 설정 이름, 다시 보내지 않는 5xx 코드)
    SERVICE = "wealthreach"
    LABEL = "WealthReach"
    SECRET_SETTING = "WEALTHREACH_PROVISION_SECRET_FILE"
    NO_RETRY = NO_RETRY_CODES

    def __init__(self, base_url: str | None = None, key_id: str | None = None, secret_file: str | None = None,
                 timeout: float = TIMEOUT_SECONDS, max_retries: int = MAX_RETRIES):
        self.base_url = (base_url if base_url is not None else settings.WEALTHREACH_PROVISION_URL).rstrip("/")
        self.key_id = key_id if key_id is not None else settings.WEALTHREACH_PROVISION_KEY_ID
        self.secret_file = secret_file
        self.timeout = timeout
        self.max_retries = max_retries

    def _headers(self, secret: bytes, method: str, path: str, body: bytes, idempotency_key: str | None) -> dict:
        ts = str(int(time.time()))
        h = {
            "Accept": "application/json",
            "X-Hcms-Key-Id": self.key_id,
            "X-Hcms-Timestamp": ts,
            "X-Hcms-Nonce": secrets.token_hex(16),
            "X-Hcms-Signature": sign(secret, ts, method, path, body),
        }
        if body:
            h["Content-Type"] = "application/json"
        if idempotency_key:
            h["Idempotency-Key"] = idempotency_key
        return h

    def request(self, method: str, path: str, payload: Any | None = None, idempotency_key: str | None = None,
                template: str | None = None, allow_no_key: bool = False) -> tuple[dict, bool]:
        """(data, created) 를 돌려준다. 실패는 WealthreachError.

        path 는 '/api/internal/provision/...'(쿼리 없음). template 은 로그용 경로 틀(id 를 뺀 것).
        allow_no_key = 키 없이 보내는 쓰기(createsite ssh-test 처럼 상대가 멱등키를 받지 않는 호출)만 True.
        """
        method = method.upper()
        template = template or path
        if method != "GET" and not idempotency_key and not allow_no_key:
            raise ValueError("쓰기 요청에는 Idempotency-Key 가 필요합니다.")
        svc, label = self.SERVICE, self.LABEL
        secret = read_secret(self.secret_file, self.SECRET_SETTING, svc)  # 호출 때마다 읽는다(키 교체 즉시 반영)
        url = self.base_url + path
        sign_path = urlsplit(url).path  # base URL 에 경로 접두어가 있어도 실제 요청 경로로 서명
        body = body_bytes(payload) if method != "GET" else b""

        session = requests.Session()
        session.trust_env = False  # HTTP(S)_PROXY·netrc 를 쓰지 않는다(직결)
        try:
            for attempt in range(self.max_retries + 1):
                if attempt:
                    time.sleep(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)])
                headers = self._headers(secret, method, sign_path, body, idempotency_key)
                try:
                    resp = session.request(method, url, data=body or None, headers=headers,
                                           timeout=self.timeout, allow_redirects=False)
                except (requests.ConnectionError, requests.Timeout) as e:
                    logger.warning("%s %s %s -> 연결 실패(%s) 시도 %d", svc, method, template,
                                   type(e).__name__, attempt + 1)
                    if attempt < self.max_retries:
                        continue
                    raise WealthreachError(f"{svc}_unreachable", 0, f"{label} 에 연결할 수 없습니다.") from None
                except requests.RequestException as e:
                    logger.warning("%s %s %s -> 요청 오류(%s)", svc, method, template, type(e).__name__)
                    raise WealthreachError(f"{svc}_unreachable", 0, f"{label} 요청을 보내지 못했습니다.") from None

                data, created, code = self._parse(resp, svc)
                logger.info("%s %s %s -> %d %s", svc, method, template, resp.status_code, code or "ok")
                if resp.status_code >= 500 and attempt < self.max_retries and code not in self.NO_RETRY:
                    continue
                if code is not None or not (200 <= resp.status_code < 300):
                    if resp.status_code >= 500 and code in (None, f"{svc}_bad_response"):
                        code = f"{svc}_unreachable"  # 봉투 없는 5xx = 앱 앞단(uvicorn 등) 장애
                    raise WealthreachError(code or f"{svc}_bad_response", resp.status_code,
                                           f"{label} 가 오류를 돌려줬습니다.", details=data if code else None)
                return data, created
        finally:
            session.close()
        raise WealthreachError(f"{svc}_unreachable", 0, f"{label} 에 연결할 수 없습니다.")  # pragma: no cover

    @staticmethod
    def _parse(resp: requests.Response, svc: str = "wealthreach") -> tuple[dict, bool, str | None]:
        """봉투 {ok,data,created} / {ok:false,code,message}. 형식이 틀리면 code=<svc>_bad_response."""
        try:
            env = resp.json()
        except ValueError:
            return {}, False, f"{svc}_bad_response"
        if not isinstance(env, dict) or not isinstance(env.get("ok"), bool):
            return {}, False, f"{svc}_bad_response"
        if not env["ok"]:
            code = env.get("code")
            raw = env.get("details") if isinstance(env.get("details"), dict) else {}
            details = {k: raw[k] for k in ERROR_DETAIL_KEYS if isinstance(raw.get(k), str) and CODE_RE.fullmatch(raw[k])}
            return details, False, code if isinstance(code, str) and CODE_RE.fullmatch(code) else f"{svc}_error"
        data = env.get("data")
        if not isinstance(data, dict):
            return {}, False, f"{svc}_bad_response"
        return data, bool(env.get("created")), None
