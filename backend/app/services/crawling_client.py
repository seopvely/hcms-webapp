# backend/app/services/crawling_client.py
"""TI(crawling.hankyeul.com) 내부 프로비저닝 API 호출기 (incident-hub JOB-2026-10-25-009, 계약 = TI todevelope.md §0-3·§6).

서명·헤더·재시도·키 파일 검사·봉투 해석은 WealthReach 호출기(wealthreach_client)와 같은 규약이라 그대로 물려 쓴다.
다른 점만 여기서 정한다:
- 주소·키 id·키 파일 = CRAWLING_PROVISION_* 설정(web2 8175 직결 — TI 는 원본 peer 192.168.0.21 만 받는다)
- 오류 코드 접두사 = crawling_ (crawling_unreachable, crawling_bad_response, crawling_secret_missing ...)
- 다시 보내도 같은 5xx: 503 provision_not_configured(TI 키 파일 없음 — 3번 붙지 않는다)
- TI 오류 코드(§6-2)는 그대로 code 로 두고, 그 밖의 코드는 crawling_error 로 묶는다(상대가 만든 임의 문자열을 화면·감사에 넣지 않게).
  kind 로 묶음을 구분한다(auth = 인증·출발지, request = 입력·멱등, conflict = 업무 거부, not_found, config, transport)
- 경로에 넣는 tenant_id·user_id 는 보내기 전에 ^[A-Za-z0-9_-]{1,64}$ 로 검사한다(계약 예시 TNT-0002/USR-0007 보다 넓게 —
  형식이 바뀌어도 받되 '/'·'..'·% 인코딩은 넣지 않는다). 틀리면 보내지 않고 crawling_invalid_id
- 응답의 password_setup_url(토큰 평문)은 이 모듈이 만지지 않는다 — 호출자(crawling_link)가 지역 변수로만 다룬다
"""
import re
from typing import Any

from app.core.config import settings
from app.services.wealthreach_client import WealthreachClient, WealthreachError

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
API = "/api/internal/provision"
ROLES = ("tenant_admin", "tenant_viewer")  # staff 는 TI 가 거부한다(400 invalid_request) — 보내지도 않는다

# TI §6-2 오류 코드 → 묶음
TI_CODES = {
    "ip_not_allowed": "auth",
    "missing_auth": "auth",
    "stale_timestamp": "auth",
    "bad_signature": "auth",
    "replayed_nonce": "auth",
    "idempotency_mismatch": "request",
    "invalid_request": "request",
    "not_found": "not_found",
    "email_in_other_tenant": "conflict",
    "already_activated": "conflict",
    "tenant_inactive": "conflict",
    "provision_not_configured": "config",
}
# hcms 쪽에서 붙이는 코드(요청을 못 보냈거나 응답을 못 믿음)
LOCAL_CODES = {
    "crawling_unreachable": "transport",
    "crawling_bad_response": "transport",
    "crawling_error": "transport",
    "crawling_secret_missing": "config",
    "crawling_invalid_id": "request",
}


class CrawlingError(WealthreachError):
    """TI 호출 실패. code = TI §6-2 코드 또는 crawling_* (그 밖의 상대 코드는 crawling_error). http_status 0 = 응답을 못 받음."""

    @property
    def kind(self) -> str:
        return TI_CODES.get(self.code) or LOCAL_CODES.get(self.code) or "transport"


def check_id(v: Any) -> str:
    """경로에 넣을 id 검사. 틀리면 요청을 보내지 않는다(값은 문구에 넣지 않는다)."""
    if not isinstance(v, str) or not ID_RE.fullmatch(v):
        raise CrawlingError("crawling_invalid_id", 0, "TI 식별자 형식이 올바르지 않습니다.")
    return v


class CrawlingClient(WealthreachClient):
    SERVICE = "crawling"
    LABEL = "TI"
    SECRET_SETTING = "CRAWLING_PROVISION_SECRET_FILE"
    NO_RETRY = frozenset({"provision_not_configured"})

    def __init__(self, base_url: str | None = None, key_id: str | None = None, secret_file: str | None = None,
                 **kw: Any):
        # 설정값은 호출 때마다 읽는다(테스트에서 settings 를 바꿔 끼운다). 시간 제한은 계약대로 10초(기본값)
        super().__init__(
            base_url=base_url if base_url is not None else settings.CRAWLING_PROVISION_URL,
            key_id=key_id if key_id is not None else settings.CRAWLING_PROVISION_KEY_ID,
            secret_file=secret_file if secret_file is not None else settings.CRAWLING_PROVISION_SECRET_FILE,
            **kw,
        )

    def request(self, method: str, path: str, payload: Any | None = None, idempotency_key: str | None = None,
                template: str | None = None, allow_no_key: bool = False) -> tuple[dict, bool]:
        try:
            return super().request(method, path, payload, idempotency_key=idempotency_key, template=template,
                                   allow_no_key=allow_no_key)
        except CrawlingError:
            raise
        except WealthreachError as e:
            code = e.code if (e.code in TI_CODES or e.code in LOCAL_CODES) else "crawling_error"
            raise CrawlingError(code, e.http_status, e.message) from None

    # ── 엔드포인트 4개(§6-3) ──

    def create_tenant(self, name: str, external_ref: str, idempotency_key: str) -> tuple[dict, bool]:
        """POST /tenants — external_ref 기준 멱등(같은 값이면 앞 테넌트를 created:false 로)."""
        return self.request("POST", f"{API}/tenants", {"name": name, "external_ref": external_ref},
                            idempotency_key=idempotency_key, template=f"{API}/tenants")

    def create_user(self, tenant_id: str, email: str, display_name: str, role: str,
                    idempotency_key: str) -> tuple[dict, bool]:
        """POST /tenants/{tenant_id}/users — 응답 password_setup_url 은 호출자가 버린다(저장 금지, 메일은 reinvite 링크로)."""
        if role not in ROLES:
            raise ValueError("role")
        tid = check_id(tenant_id)
        return self.request("POST", f"{API}/tenants/{tid}/users",
                            {"email": email, "display_name": display_name, "role": role},
                            idempotency_key=idempotency_key, template=f"{API}/tenants/{{tenant_id}}/users")

    def reinvite(self, tenant_id: str, user_id: str, idempotency_key: str) -> tuple[dict, bool]:
        """POST /tenants/{tenant_id}/users/{user_id}/reinvite (본문 {}) — 새 링크. 같은 키 재전송은 재생(링크 null)."""
        tid, uid = check_id(tenant_id), check_id(user_id)
        return self.request("POST", f"{API}/tenants/{tid}/users/{uid}/reinvite", {},
                            idempotency_key=idempotency_key,
                            template=f"{API}/tenants/{{tenant_id}}/users/{{user_id}}/reinvite")

    def get_tenant(self, tenant_id: str) -> tuple[dict, bool]:
        """GET /tenants/{tenant_id} — 테넌트·사용자 상태(토큰·링크 없음). 멱등키 없음, 서명·nonce 는 같다."""
        tid = check_id(tenant_id)
        return self.request("GET", f"{API}/tenants/{tid}", template=f"{API}/tenants/{{tenant_id}}")


def get_client() -> CrawlingClient:
    """테스트에서 바꿔 끼운다."""
    return CrawlingClient()
