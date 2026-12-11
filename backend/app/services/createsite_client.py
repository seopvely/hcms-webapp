# backend/app/services/createsite_client.py
"""createsite 내부 프로비저닝 API 호출기 (incident-hub JOB-2026-10-24-031, 설계서 createsite_spec §0·§2.1).

서명·헤더·재시도·키 파일 검사·봉투 해석은 WealthReach 호출기(wealthreach_client)와 같은 규약이라 그대로 물려 쓴다.
다른 점만 여기서 정한다:
- 주소·키 id·키 파일 = CREATESITE_PROVISION_* 설정(web2 8165 직결 — X-Forwarded-For/Host 가 붙으면 createsite 가 403)
- 오류 코드 접두사 = createsite_ (createsite_unreachable, createsite_bad_response, createsite_secret_missing ...)
- 다시 보내도 같은 5xx: 503 disabled(내부 API 꺼짐·멱등 MAC 키 없음), 502 ssh_failed(SSH 접속 실패 — 3번 붙지 않는다)
- ssh-test·tracking 은 서버가 SSH·배포를 하므로 시간 제한을 WealthReach(10초)보다 길게 둔다
"""
from app.core.config import settings
from app.services.wealthreach_client import WealthreachClient, WealthreachError

CreatesiteError = WealthreachError  # 같은 예외(code·http_status·details) — 이름만 읽기 쉽게

TIMEOUT_SECONDS = 60


class CreatesiteClient(WealthreachClient):
    SERVICE = "createsite"
    LABEL = "createsite"
    SECRET_SETTING = "CREATESITE_PROVISION_SECRET_FILE"
    NO_RETRY = frozenset({"disabled", "ssh_failed"})

    def __init__(self, base_url: str | None = None, key_id: str | None = None, secret_file: str | None = None,
                 timeout: float = TIMEOUT_SECONDS, max_retries: int | None = None):
        # 설정값은 호출 때마다 읽는다(테스트에서 settings 를 바꿔 끼운다)
        kw = {} if max_retries is None else {"max_retries": max_retries}
        super().__init__(
            base_url=base_url if base_url is not None else settings.CREATESITE_PROVISION_URL,
            key_id=key_id if key_id is not None else settings.CREATESITE_PROVISION_KEY_ID,
            secret_file=secret_file if secret_file is not None else settings.CREATESITE_PROVISION_SECRET_FILE,
            timeout=timeout, **kw,
        )


def get_client() -> CreatesiteClient:
    """테스트에서 바꿔 끼운다."""
    return CreatesiteClient()
