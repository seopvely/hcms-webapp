from pathlib import Path

from pydantic_settings import BaseSettings

# cron·alembic 등 cwd 가 달라도 backend/.env 를 읽도록 절대경로로 고정
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    # 비밀값은 기본값 없이 .env 에서만 읽는다(없으면 기동 실패)
    DATABASE_URL: str
    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    FRONTEND_URL: str = "https://hcms.hankyeul.com"
    HOST: str = "0.0.0.0"
    PORT: int = 9011
    DEBUG: bool = False
    FIREBASE_CREDENTIALS_PATH: str = ""
    WEBHOOK_API_KEY: str = ""
    # /api/push/send 내부 호출 키(웹훅 키와 분리 — 비우면 비활성)
    PUSH_API_KEY: str = ""
    PACMS_API_BASE_URL: str = "https://cms.hankyeul.com"
    PACMS_ESTIMATE_WEBHOOK_API_KEY: str = ""
    # 메일 링크 base URL — 하드코딩 금지. 고객용은 hcms, 직원용은 /managed 컷오버 때 hcms 로 바꾼다
    PUBLIC_BASE_URL: str = "https://hcms.hankyeul.com"
    STAFF_BASE_URL: str = "https://cms.hankyeul.com"
    # 직원 세션(httpOnly 쿠키). 개발 환경(http)에서만 STAFF_COOKIE_SECURE=False
    STAFF_SESSION_HOURS: int = 24
    STAFF_PENDING_MINUTES: int = 10
    STAFF_COOKIE_SECURE: bool = True
    # 대리 로그인(직원 → 고객 화면) 토큰 유효 시간
    IMPERSONATION_MINUTES: int = 30
    # SSO 발급 (cms 와 같은 형식). 키 파일은 cms(/home/pacms/.*_sso_secret)와 같은 값을 hcms 가 읽을 수 있게 복사해 둔다
    CREATESITE_SSO_SECRET_FILE: str = "/home/hcms/.secrets/createsite_sso_secret"
    CREATESITE_SSO_CALLBACK_URL: str = "https://createsite.hankyeul.com/sso/callback"
    WEALTHREACH_SSO_SECRET_FILE: str = "/home/hcms/.secrets/wealthreach_sso_secret"
    WEALTHREACH_SSO_CALLBACK_URL: str = "https://wealthreach.hankyeul.com/sso/callback"
    # searching.hankyeul.com(영업 리드 수집) — 전용 키. kks@ 만·2단계 인증 필수(수신측에서도 검사). incident-hub JOB-2026-10-12-007
    SEARCHING_SSO_SECRET_FILE: str = "/home/hcms/.secrets/searching_sso_secret"
    SEARCHING_SSO_CALLBACK_URL: str = "https://searching.hankyeul.com/sso/callback"
    # crawling.hankyeul.com(시장정보 수집 콘솔) — 전용 키, 2단계 인증 필수, 수신측은 같은 이메일의 콘솔 계정만. incident-hub JOB-2026-10-22-054
    CRAWLING_SSO_SECRET_FILE: str = "/home/hcms/.secrets/crawling_sso_secret"
    CRAWLING_SSO_CALLBACK_URL: str = "https://crawling.hankyeul.com/sso/callback"
    SSO_TICKET_TTL: int = 120
    # HCMS 데스크탑 앱(macOS) 설치 파일·자동 업데이트 파일 폴더 — /desktop/download 페이지와 /api/public/desktop/files/<이름> 이 여기서 읽는다
    DESKTOP_RELEASE_DIR: str = "/home/hcms/desktop-releases"
    # 계약서 을(한결랩) 정보 — cms EstimateContract 모델 기본값과 같은 값(설정값으로 이동)
    CONTRACT_PARTY_B_NAME: str = "한결랩"
    CONTRACT_PARTY_B_CEO: str = "김경섭"
    CONTRACT_PARTY_B_BUSINESS_NUMBER: str = "328-79-00578"
    CONTRACT_PARTY_B_ADDRESS: str = "경기도 고양시 일산서구 고양대로 666 101-603"
    CONTRACT_PARTY_B_EMAIL: str = "kks@hankyeul.com"
    # /managed 쓰기 허용 영역(쉼표 구분: maintenance,points,inquiries,tasks,...).
    # 이관 절차상 cms 쪽 같은 기능의 쓰기를 막는 시점에 켠다. 비어 있으면 해당 화면은 읽기 전용.
    MANAGED_WRITE_AREAS: str = ""
    # 스케줄러: 켤 job 이름(쉼표). 비어 있으면 아무것도 돌지 않는다 — cms cron 줄을 끄는 날 같이 켠다(SPEC 11 §5).
    ENABLED_JOBS: str = ""
    # 맥미니 iMessage 전달기가 outbox 를 읽을 때 쓰는 서버간 키(없으면 /api/internal 은 503)
    INTERNAL_API_KEY: str = ""
    # 납부내역 → 매출 세금계산서 동기화 기준일(cms SYNC_START_DATE)
    TAX_SYNC_START_DATE: str = "2026-07-01"
    # 유지보수 프로젝트 정기 충전: 이 날짜 이전 회차는 따라잡기 대상에서 뺀다(과거 회차 일괄 충전 방지)
    POINT_CHARGE_CATCHUP_FROM: str = ""
    # 홈페이지가 읽는 GET /api/reference-sites/ 의 X-API-Key(cms 키와 다른 새 키 — 비우면 503)
    REFERENCE_SITE_API_KEY: str = ""
    # 미팅 장소검색(카카오 지역검색). 비우면 주소 직접 입력
    KAKAO_REST_API_KEY: str = ""
    # 견적·계약 AI 초안 — 서버 hcms 계정의 claude CLI(claude.ai 구독 로그인)로 실행. 끄려면 AI_ENABLED=false
    AI_ENABLED: bool = True
    AI_CLI_BIN: str = "/home/hcms/.local/bin/claude"
    # 고객 온보딩 사이트 생성(맥미니 러너가 add.sh 하위 명령 실행). incident-hub JOB-2026-10-24-014, 설계서 §7
    # 꺼져 있으면 직원 생성 API 409(code=disabled), 러너 API 503
    ONBOARDING_ENABLED: bool = False
    # 새 run 의 params.dry_run 으로 복사된다(러너가 모든 하위 명령에 --dry-run)
    ONBOARDING_DRY_RUN: bool = True
    # 러너 HMAC 키 파일(한 줄). 값은 .env 에 두지 않고 경로만 둔다
    ONBOARDING_RUNNER_KEY_FILE: str = ""
    # 러너 RSA 공개키(PEM) — 직원이 입력한 비밀번호를 받자마자 이 키로 암호화한다
    ONBOARDING_RUNNER_PUBKEY_FILE: str = ""
    # 러너 출발지(맥미니). X-Real-IP 는 TRUSTED_PROXIES(web1)에서 온 요청일 때만 믿는다
    ONBOARDING_RUNNER_ALLOWED_IPS: str = "192.168.0.9"
    # 운영 경로는 web1 → cms(192.168.0.21) uvicorn 직결(incident-hub inventory 기준 — 배포 전 web1 vhost 가
    # X-Real-IP $remote_addr 로 덮어쓰는지, uvicorn --proxy-headers 가 없는지 확인)이라 web1 만.
    # 127.0.0.1 을 넣으면 cms 의 다른 로컬 프로세스가 X-Real-IP 를 꾸며 출발지 검사를 지나간다
    ONBOARDING_TRUSTED_PROXIES: str = "192.168.0.11"
    # WealthReach 고객 개통(회사·트래커·초대·수신 확인). incident-hub JOB-2026-10-24-020,
    # 계약 = /opt/incident-hub/docs/handoff/onboarding-wealthreach.md §0.3·§3.
    # 꺼져 있으면 직원 동작 API 409(code=wealthreach_disabled), 상태 조회는 그대로 된다
    WEALTHREACH_PROVISION_ENABLED: bool = False
    # web2 uvicorn 직결(프록시 없음 — X-Forwarded-For 등을 붙이면 wealthreach 가 403 으로 거부한다)
    WEALTHREACH_PROVISION_URL: str = "http://192.168.0.12:8190"
    # HMAC 키 파일(한 줄). 호출할 때마다 읽고 값은 로그에 남기지 않는다. .env 에는 경로만 둔다
    WEALTHREACH_PROVISION_SECRET_FILE: str = "/home/hcms/.secrets/wealthreach_provision_secret"
    WEALTHREACH_PROVISION_KEY_ID: str = "hcms-v1"
    # 요금제 '계약'인데 직원이 plan code 를 비우면 쓰는 값(비어 있으면 입력 필수)
    WEALTHREACH_DEFAULT_PLAN_CODE: str = ""
    # 초대 메일에 넣어도 되는 invite_url 호스트(쉼표 구분, https 만). 그 밖이면 메일을 보내지 않고 502
    WEALTHREACH_INVITE_HOSTS: str = "wealthreach.hankyeul.com"
    # createsite 고객 사이트 등록(사이트·SSH 키·고객 계정·초대·트래커 반영). incident-hub JOB-2026-10-24-031.
    # 꺼져 있으면 직원 동작 API 409(code=createsite_disabled), 상태 조회는 그대로 된다. 온보딩 5·6·7단계는 예전처럼 표시
    CREATESITE_PROVISION_ENABLED: bool = False
    # web2 createsite uvicorn 8165 직결(프록시 없음 — X-Forwarded-For·X-Forwarded-Host 가 있으면 createsite 가 403)
    CREATESITE_PROVISION_URL: str = "http://192.168.0.12:8165"
    CREATESITE_PROVISION_KEY_ID: str = "createsite-v1"
    # HMAC 키 파일(한 줄, 0600). 호출할 때마다 읽고 값은 로그에 남기지 않는다. .env 에는 경로만 둔다
    CREATESITE_PROVISION_SECRET_FILE: str = "/home/hcms/.secrets/createsite_provision_secret"
    # 내부(web2) 사이트 host key — createsite 사이트 등록 때 고정 지문으로 보낸다(web2 /etc/ssh 와 keyscan 일치 확인)
    CREATESITE_INTERNAL_HOST_FINGERPRINT: str = "SHA256:B7MT5qEdBBJ7S+/PO1psXmSh4aPVEnHgw4S/48w1h+E"
    CREATESITE_INTERNAL_HOST_KEY_TYPE: str = "ssh-ed25519"
    # 비밀번호 설정 메일에 넣어도 되는 setup_url 호스트(쉼표 구분, https 만). 그 밖이면 메일을 보내지 않고 502
    CREATESITE_INVITE_HOSTS: str = "createsite.hankyeul.com"
    # 고객 개인 createsite 계정 발급(④ 고객 계정·⑤ 비밀번호 설정 메일). 2026-10-25 사용자 결정(JOB-2026-10-25-003):
    # 발급하지 않고 한결랩 관리 계정(kks@hankyeul.com, createsite super — 모든 사이트가 보인다)이 관리한다 → 기본 꺼짐
    CREATESITE_CUSTOMER_ACCOUNTS_ENABLED: bool = False
    # TI(crawling.hankyeul.com) 고객사(테넌트)·사용자 개통 + 비밀번호 설정 메일. incident-hub JOB-2026-10-25-009,
    # 계약 = TI todevelope.md §0-3·§6(T4). 꺼져 있으면 직원 동작 API 409(code=crawling_disabled), 온보딩 11단계는 준비 중
    CRAWLING_PROVISION_ENABLED: bool = False
    # web2 crawling 백엔드 uvicorn 8175 직결(프록시 없음 — TI 는 원본 peer 가 192.168.0.21 일 때만 받는다)
    CRAWLING_PROVISION_URL: str = "http://192.168.0.12:8175"
    CRAWLING_PROVISION_KEY_ID: str = "crawling-1"
    # HMAC 키 파일(hex 64자 한 줄, 0600 — 앞뒤 공백은 떼고 읽는다). SSO 키(CRAWLING_SSO_SECRET_FILE)와 다른 파일. .env 에는 경로만
    CRAWLING_PROVISION_SECRET_FILE: str = "/home/hcms/.secrets/crawling_provision_secret"
    # 비밀번호 설정 메일에 넣어도 되는 password_setup_url 호스트(쉼표 구분, https 만). 그 밖이면 메일을 보내지 않고 502
    CRAWLING_INVITE_HOSTS: str = "crawling.hankyeul.com"
    # 온보딩 13단계 통합 안내 메일(hcms 고객 포털·WealthReach·TI 를 메일 1통으로). incident-hub JOB-2026-10-26-003.
    # 꺼져 있으면 미리보기·발송 API 409, 화면은 버튼 비활성("준비 중"). 서비스별 개별 발송은 그대로 된다
    ONBOARDING_WELCOME_MAIL_ENABLED: bool = False
    # 사이트 제거(mode=remove run — 맥미니 러너가 addsite remove-* 하위 명령 실행). incident-hub JOB-2026-10-26-012,
    # 설계 = docs/superpowers/specs/2026-10-26-hcms-site-removal.md. 꺼져 있으면 시작 API 409(code=site_remove_disabled),
    # 화면은 [사이트 제거] 버튼 비활성("준비 중"). ONBOARDING_DRY_RUN 이 켜져 있으면 실제 제거도 확인(dry-run)으로만 돈다
    SITE_REMOVE_ENABLED: bool = False
    # 통합 메일에서 이미 가입·설정한 고객에게 보여 줄 로그인 주소(링크 대신)
    WEALTHREACH_LOGIN_URL: str = "https://wealthreach.hankyeul.com/login"
    CRAWLING_LOGIN_URL: str = "https://crawling.hankyeul.com/login"

    @property
    def managed_write_areas(self) -> set[str]:
        return {a.strip() for a in self.MANAGED_WRITE_AREAS.split(",") if a.strip()}

    @property
    def enabled_jobs(self) -> set[str]:
        return {a.strip() for a in self.ENABLED_JOBS.split(",") if a.strip()}

    @property
    def onboarding_allowed_ips(self) -> set[str]:
        return {a.strip() for a in self.ONBOARDING_RUNNER_ALLOWED_IPS.split(",") if a.strip()}

    @property
    def onboarding_trusted_proxies(self) -> set[str]:
        return {a.strip() for a in self.ONBOARDING_TRUSTED_PROXIES.split(",") if a.strip()}

    @property
    def wealthreach_invite_hosts(self) -> set[str]:
        return {a.strip().lower() for a in self.WEALTHREACH_INVITE_HOSTS.split(",") if a.strip()}

    @property
    def createsite_invite_hosts(self) -> set[str]:
        return {a.strip().lower() for a in self.CREATESITE_INVITE_HOSTS.split(",") if a.strip()}

    @property
    def crawling_invite_hosts(self) -> set[str]:
        return {a.strip().lower() for a in self.CRAWLING_INVITE_HOSTS.split(",") if a.strip()}

    @property
    def cors_origins(self) -> list[str]:
        origins = [self.FRONTEND_URL, "capacitor://localhost", "http://localhost", "https://hcms.hankyeul.com"]
        return origins

    @property
    def staff_origins(self) -> set[str]:
        """직원 쿠키 세션의 Origin 허용 — 웹 도메인만(localhost 제외). 앱도 이 도메인을 웹뷰로 열어 같은 Origin 이다."""
        origins = {"https://hcms.hankyeul.com"}
        if self.FRONTEND_URL.startswith("https://"):
            origins.add(self.FRONTEND_URL)
        return origins

    class Config:
        env_file = ENV_FILE


settings = Settings()
