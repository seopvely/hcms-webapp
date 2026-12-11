# backend/tests/test_crawling_link.py
"""사이트 run → TI(crawling) 고객사·사용자 개통 — 호출기 서명·재시도·오류 봉투, 직원 API, 링크 비노출 (incident-hub JOB-2026-10-25-009).

가짜 TI(http.server, 스레드)가 todevelope.md §0-3·§6-2·§6-3 대로 헤더 5개·Key-Id·시각·서명·nonce·Idempotency-Key 를 검사하고
external_ref 멱등(같은 값이면 created:false), 같은 테넌트 같은 이메일 재생, 같은 키 재전송 = 첫 응답 재생(링크 null)을 흉내 낸다.
비밀번호 설정 링크 토큰은 'FAKE-TI-TOKEN-<uuid>' 라 DB·로그·응답에 섞였는지 문자열로 찾을 수 있다(명백한 가짜 값).
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets as pysecrets
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.endpoints.managed import site_run_crawling
from app.core.config import settings
from app.core.deps import get_current_staff
from app.db.session import get_db
from app.models.company import Company
from app.models.customer import CustomAuthUser, Estimate, EstimateContract
from app.models.manager import Manager
from app.models.onboarding import Onboarding, OnboardingStep
from app.models.provision import ProvisionEvent, ProvisionRun
from app.models.service_link import ServiceLink
from app.models.staff_auth import StaffAuditLog
from app.services import crawling_client as cc
from app.services import crawling_link as tl
from app.services import email as email_service
from app.services import onboarding as ob_svc
from app.services import wealthreach_client as wc
from tests.test_provision_runs import asgi_call

KEY_ID = "crawling-1"
EMAIL = "Ceo.Test@Example.co.kr"
EMAIL_NORM = EMAIL.lower()
NAME = "홍길동"
SITE = "ti-onb.hankyeul.com"
COMPANY = "온보딩테스트(주)"
TOKEN_PREFIX = "FAKE-TI-TOKEN-"
PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "forwarded", "x-real-ip")
SIGN_HEADERS = ("x-hcms-key-id", "x-hcms-timestamp", "x-hcms-nonce", "x-hcms-signature")
TABLES = [Company.__table__, Manager.__table__, CustomAuthUser.__table__, Estimate.__table__, EstimateContract.__table__,
          Onboarding.__table__, OnboardingStep.__table__, ProvisionRun.__table__, ProvisionEvent.__table__,
          ServiceLink.__table__, StaffAuditLog.__table__]


class FakeTI:
    """요청 기록 + 실패 주입. fail[route] = [(status, commit_first), ...] 앞에서부터 하나씩 쓴다.
    commit_first = "down" 이면 처리한 뒤 그 경로를 down[route] = status 로 막는다(재시도도 전부 실패 — 결과 불확실)."""

    def __init__(self, secret: bytes):
        self.secret = secret
        self.requests: list[dict] = []
        self.nonces: set[str] = set()
        self.idem: dict[str, tuple[str, int, dict]] = {}  # 키 → (본문 sha256, 상태, 링크를 뺀 봉투)
        self.fail: dict[str, list[tuple[int, bool]]] = {}
        self.error_code: dict[str, tuple[int, str]] = {}
        self.raw_error: dict[str, tuple[int, bytes]] = {}
        self.down: dict[str, int] = {}
        self.tenants: dict[str, dict] = {}  # tenant_id → {name, external_ref, is_active}
        self.users: dict[str, dict] = {}  # user_id → {tenant_id, email, ...}
        self.tokens: list[str] = []
        self.setup_base = "https://crawling.hankyeul.com/password-setup#token="
        self.store_failures = False  # True = 실패 응답도 멱등 기록에 남기는 TI(계약이 막지 않는 동작)
        self.reinvite_user_id: str | None = None  # reinvite 응답 user_id 를 바꿔 끼운다(TI 버그 흉내)
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.handle(self, "GET")

            def do_POST(self):
                fake.handle(self, "POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def _send(h, status, env):
        raw = json.dumps(env).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(raw)))
        h.end_headers()
        h.wfile.write(raw)

    def _err(self, h, status, code):
        self._send(h, status, {"ok": False, "code": code, "message": "error"})

    @staticmethod
    def route_of(method, path):
        for name, m, pat in (
            ("tenants", "POST", r"^/api/internal/provision/tenants$"),
            ("tenant", "GET", r"^/api/internal/provision/tenants/[A-Za-z0-9_-]+$"),
            ("users", "POST", r"^/api/internal/provision/tenants/[A-Za-z0-9_-]+/users$"),
            ("reinvite", "POST", r"^/api/internal/provision/tenants/[A-Za-z0-9_-]+/users/[A-Za-z0-9_-]+/reinvite$"),
        ):
            if method == m and re.fullmatch(pat, path):
                return name
        return None

    def handle(self, h, method):
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        path = h.path.split("?", 1)[0]
        headers = {k.lower(): v for k, v in h.headers.items()}
        with self.lock:
            self.requests.append({"method": method, "path": path, "headers": headers, "body": body})
            # §6-1 검사 순서: (IP) → 헤더·Key-Id → 시각 → 서명 → nonce → 멱등키
            if any(p in headers for p in PROXY_HEADERS):
                return self._err(h, 403, "ip_not_allowed")
            if any(not headers.get(k) for k in SIGN_HEADERS) or headers["x-hcms-key-id"] != KEY_ID:
                return self._err(h, 401, "missing_auth")
            ts = headers["x-hcms-timestamp"]
            if not ts.isdigit() or abs(int(ts) - time.time()) > 300:
                return self._err(h, 401, "stale_timestamp")
            base = f"{ts}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
            want = hmac.new(self.secret, base, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(want, headers["x-hcms-signature"]):
                return self._err(h, 401, "bad_signature")
            nonce = headers["x-hcms-nonce"]
            if nonce in self.nonces:
                return self._err(h, 401, "replayed_nonce")
            self.nonces.add(nonce)
            route = self.route_of(method, path)
            if route is None:
                return self._err(h, 404, "not_found")
            if route in self.down:
                return self._err(h, self.down[route], "internal_error")
            idem = headers.get("idempotency-key")
            body_hash = hashlib.sha256(body).hexdigest()
            if method != "GET":
                if not idem:
                    return self._err(h, 401, "missing_auth")
                if idem in self.idem:
                    prev_hash, prev_status, prev_env = self.idem[idem]
                    if prev_hash != body_hash:
                        return self._err(h, 422, "idempotency_mismatch")
                    return self._send(h, prev_status, prev_env)  # 재생: created:false, 링크 null(실패면 같은 실패)
            if route in self.raw_error:
                status, raw = self.raw_error[route]
                h.send_response(status)
                h.send_header("Content-Length", str(len(raw)))
                h.end_headers()
                h.wfile.write(raw)
                return
            if route in self.error_code:
                status, code = self.error_code[route]
                if self.store_failures and method != "GET":
                    self.idem[idem] = (body_hash, status, {"ok": False, "code": code, "message": "error"})
                return self._err(h, status, code)
            plan = self.fail.get(route) or []
            status_fail, commit_first = plan.pop(0) if plan else (None, False)
            if status_fail and not commit_first:
                return self._err(h, status_fail, "internal_error")
            payload = json.loads(body) if body else {}
            status, env = self.serve(route, path, payload)
            if env.get("ok") and method != "GET":
                data = dict(env["data"])
                if "password_setup_url" in data:
                    data["password_setup_url"] = None  # §6-5: 재생 응답에는 링크가 없다
                self.idem[idem] = (body_hash, status, {"ok": True, "created": False, "data": data})
            elif self.store_failures and method != "GET":
                self.idem[idem] = (body_hash, status, env)
            if status_fail:  # 처리는 했는데 응답이 깨짐(응답 유실 흉내)
                if commit_first == "down":
                    self.down[route] = status_fail
                return self._err(h, status_fail, "internal_error")
            return self._send(h, status, env)

    def _new_token(self):
        tok = TOKEN_PREFIX + str(uuid.uuid4())
        self.tokens.append(tok)
        return tok

    def serve(self, route, path, p):
        seg = path.split("/")
        if route == "tenants":
            if not isinstance(p.get("name"), str) or not isinstance(p.get("external_ref"), str):
                return 400, {"ok": False, "code": "invalid_request", "message": "x"}
            for tid, t in self.tenants.items():
                if t["external_ref"] == p["external_ref"]:
                    return 200, {"ok": True, "created": False, "data": dict(t, tenant_id=tid)}
            tid = f"TNT-{len(self.tenants) + 2:04d}"
            self.tenants[tid] = {"name": p["name"], "external_ref": p["external_ref"], "is_active": True}
            return 201, {"ok": True, "created": True, "data": dict(self.tenants[tid], tenant_id=tid)}
        tid = seg[5]
        t = self.tenants.get(tid)
        if t is None:
            return 404, {"ok": False, "code": "not_found", "message": "x"}
        if route == "tenant":
            users = [{"user_id": uid, "email": u["email"], "role": u["role"], "is_active": True,
                      "must_set_password": u["must_set_password"], "last_login_at": u["last_login_at"]}
                     for uid, u in self.users.items() if u["tenant_id"] == tid]
            return 200, {"ok": True, "created": False, "data": dict(t, tenant_id=tid, users=users)}
        if route == "users":
            if p.get("role") not in ("tenant_admin", "tenant_viewer"):
                return 400, {"ok": False, "code": "invalid_request", "message": "x"}
            email = p["email"].lower()
            for uid, u in self.users.items():
                if u["email"] == email:
                    if u["tenant_id"] != tid:
                        return 409, {"ok": False, "code": "email_in_other_tenant", "message": "x"}
                    return 200, {"ok": True, "created": False, "data": {
                        "user_id": uid, "email": email, "role": u["role"], "must_set_password": u["must_set_password"],
                        "password_setup_url": None, "expires_at": None}}
            if not t["is_active"]:
                return 409, {"ok": False, "code": "tenant_inactive", "message": "x"}
            uid = f"USR-{len(self.users) + 7:04d}"
            self.users[uid] = {"tenant_id": tid, "email": email, "role": p["role"], "display_name": p["display_name"],
                               "must_set_password": True, "last_login_at": None}
            return 201, {"ok": True, "created": True, "data": {
                "user_id": uid, "email": email, "role": p["role"], "must_set_password": True,
                "password_setup_url": self.setup_base + self._new_token(), "expires_at": "2026-10-27T10:00:00+09:00"}}
        # reinvite
        uid = seg[7]
        u = self.users.get(uid)
        if u is None or u["tenant_id"] != tid:
            return 404, {"ok": False, "code": "not_found", "message": "x"}
        if not u["must_set_password"]:
            return 409, {"ok": False, "code": "already_activated", "message": "x"}
        return 200, {"ok": True, "created": False, "data": {
            "user_id": self.reinvite_user_id or uid, "password_setup_url": self.setup_base + self._new_token(),
            "expires_at": "2026-10-28T10:00:00+09:00"}}

    def of(self, route):
        return [r for r in self.requests if self.route_of(r["method"], r["path"]) == route]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.secret = pysecrets.token_hex(32).encode()  # 계약: hex 64자 + 개행
        self.secret_path = os.path.join(self.tmp.name, "crawling_provision_secret")
        with open(self.secret_path, "wb") as f:
            f.write(self.secret + b"\n")
        os.chmod(self.secret_path, 0o600)
        self.fake = FakeTI(self.secret)

        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Onboarding.metadata.create_all(self.engine, tables=TABLES)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True)
        now = datetime.now()
        with self.Session() as db:
            db.add(Company(seq=123, name=COMPANY, ceo_email="ceo@example.com"))
            db.add(Company(seq=124, name="다른회사", ceo_email="ceo2@example.com"))
            db.add(Onboarding(id=3, company_id=123, site_name=SITE, hosting="I", db_type="postgresql",
                              status="in_progress", created_at=now, updated_at=now))
            db.commit()

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = FastAPI()
        self.app.include_router(site_run_crawling.router, prefix="/api/managed")
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff

        self.mails: list[tuple] = []
        self.mail_error: Exception | None = None

        def fake_mail(to_email, company_name, setup_url, expires_label):
            if self.mail_error is not None:
                raise self.mail_error
            self.mails.append((to_email, company_name, setup_url, expires_label))

        self.patches = [
            mock.patch.object(settings, "CRAWLING_PROVISION_ENABLED", True),
            mock.patch.object(settings, "CRAWLING_PROVISION_URL", self.fake.url),
            mock.patch.object(settings, "CRAWLING_PROVISION_SECRET_FILE", self.secret_path),
            mock.patch.object(settings, "CRAWLING_PROVISION_KEY_ID", KEY_ID),
            mock.patch.object(settings, "ONBOARDING_ENABLED", True),
            mock.patch.object(settings, "MANAGED_WRITE_AREAS", "onboarding"),
            mock.patch.object(wc, "RETRY_BACKOFF_SECONDS", (0, 0)),
            mock.patch.object(email_service, "send_ti_invite", fake_mail),
        ]
        for p in self.patches:
            p.start()

        self.log_lines: list[str] = []
        test = self

        class Collect(logging.Handler):
            def emit(self, record):
                test.log_lines.append(self.format(record))

        self.log_handler = Collect(level=logging.DEBUG)
        root = logging.getLogger()
        self.old_level = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(self.log_handler)
        self.raw_responses: list[bytes] = []

    def tearDown(self):
        root = logging.getLogger()
        root.removeHandler(self.log_handler)
        root.setLevel(self.old_level)
        for p in reversed(self.patches):
            p.stop()
        self.fake.close()
        self.engine.dispose()
        self.tmp.cleanup()

    # ── 도우미 ──
    def make_run(self, site=SITE, onboarding_seq=3, dry_run=False, status="done"):
        rid = str(uuid.uuid4())
        now = datetime.now()
        with self.Session() as db:
            db.add(ProvisionRun(id=rid, mode="create", target="internal", site=site, status=status, preflight_only=False,
                                last_completed_step=9, params={"site": site, "dry_run": dry_run}, result={},
                                onboarding_seq=onboarding_seq, created_by=7, created_at=now, updated_at=now))
            db.commit()
        return rid

    def call(self, method, run_id, action="", payload=None):
        path = f"/api/managed/site-runs/{run_id}/crawling" + (f"/{action}" if action else "")
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers, raw = asgi_call(self.app, method, path, body)
        self.raw_responses.append(raw)
        return status, json.loads(raw) if raw else None

    def connect(self, rid, email=EMAIL, name=NAME):
        return self.call("POST", rid, "connect", {"email": email, "display_name": name})

    def link(self, site=SITE):
        with self.Session() as db:
            return db.query(ServiceLink).filter(ServiceLink.service == "crawling", ServiceLink.site == site).first()

    def db_dump(self) -> str:
        with self.Session() as db:
            rows = [{c.name: getattr(r, c.name) for c in r.__table__.columns}
                    for model in (ServiceLink, StaffAuditLog, ProvisionRun, Onboarding) for r in db.query(model).all()]
        return json.dumps(rows, default=str, ensure_ascii=False)

    def assert_no_secret(self, needle: str):
        self.assertNotIn(needle, self.db_dump())
        self.assertNotIn(needle, "\n".join(self.log_lines))
        for raw in self.raw_responses:
            self.assertNotIn(needle.encode(), raw)


class ClientTest(Base):
    def client(self, **kw):
        return cc.CrawlingClient(**kw)

    def test_signature_headers(self):
        data, created = self.client().create_tenant(COMPANY, "hcms-company-123", "onb-x-11-tenant")
        self.assertEqual((data["tenant_id"], created), ("TNT-0002", True))
        req = self.fake.requests[0]
        h = req["headers"]
        self.assertEqual(h["x-hcms-key-id"], KEY_ID)
        self.assertRegex(h["x-hcms-timestamp"], r"^\d{10}$")
        self.assertRegex(h["x-hcms-nonce"], r"^[0-9a-f]{32}$")
        self.assertRegex(h["x-hcms-signature"], r"^[0-9a-f]{64}$")
        self.assertEqual(h["idempotency-key"], "onb-x-11-tenant")
        self.assertEqual(h["content-type"], "application/json")
        base = (f"{h['x-hcms-timestamp']}\nPOST\n/api/internal/provision/tenants\n"
                f"{hashlib.sha256(req['body']).hexdigest()}").encode()
        self.assertEqual(h["x-hcms-signature"], hmac.new(self.secret, base, hashlib.sha256).hexdigest())
        self.assertFalse(any(p in h for p in PROXY_HEADERS))
        # GET: 빈 본문 sha256, 멱등키 없음
        self.client().get_tenant("TNT-0002")
        g = self.fake.requests[1]
        self.assertNotIn("idempotency-key", g["headers"])
        self.assertEqual(g["body"], b"")
        gb = f"{g['headers']['x-hcms-timestamp']}\nGET\n/api/internal/provision/tenants/TNT-0002\n{hashlib.sha256(b'').hexdigest()}"
        self.assertEqual(g["headers"]["x-hcms-signature"], hmac.new(self.secret, gb.encode(), hashlib.sha256).hexdigest())
        # 키 파일 값·서명이 로그에 없다
        self.assertNotIn(self.secret.decode(), "\n".join(self.log_lines))
        self.assertNotIn(h["x-hcms-signature"], "\n".join(self.log_lines))

    def test_retry_same_key_new_nonce(self):
        self.fake.fail["tenants"] = [(500, False), (502, False)]
        data, _ = self.client().create_tenant(COMPANY, "hcms-company-123", "onb-x-11-tenant")
        self.assertEqual(data["tenant_id"], "TNT-0002")
        reqs = self.fake.of("tenants")
        self.assertEqual(len(reqs), 3)
        self.assertEqual({r["headers"]["idempotency-key"] for r in reqs}, {"onb-x-11-tenant"})
        self.assertEqual(len({r["headers"]["x-hcms-nonce"] for r in reqs}), 3)
        self.assertEqual(len({r["body"] for r in reqs}), 1)

    def test_retry_after_commit_replays_without_link(self):
        """첫 응답이 유실(처리는 됨)되면 재시도는 같은 키 → 재생(created:false, 링크 null)."""
        tid, _ = self.client().create_tenant(COMPANY, "hcms-company-123", "k-t")
        self.fake.fail["users"] = [(500, True)]
        data, created = self.client().create_user(tid["tenant_id"], EMAIL_NORM, NAME, "tenant_admin", "k-u")
        self.assertEqual((created, data["password_setup_url"], data["user_id"]), (False, None, "USR-0007"))

    def test_not_configured_is_not_retried(self):
        self.fake.error_code["tenants"] = (503, "provision_not_configured")
        with self.assertRaises(cc.CrawlingError) as cm:
            self.client().create_tenant(COMPANY, "hcms-company-123", "k")
        self.assertEqual((cm.exception.code, cm.exception.http_status, cm.exception.kind),
                         ("provision_not_configured", 503, "config"))
        self.assertEqual(len(self.fake.of("tenants")), 1)

    def test_error_envelope_parsing(self):
        cases = [
            ((409, "email_in_other_tenant"), "email_in_other_tenant", "conflict"),
            ((422, "idempotency_mismatch"), "idempotency_mismatch", "request"),
            ((401, "bad_signature"), "bad_signature", "auth"),
            ((409, "some_new_code"), "crawling_error", "transport"),  # 모르는 코드는 묶는다
            ((400, "../../etc"), "crawling_error", "transport"),  # 형식 밖 코드
        ]
        for (status, code), want, kind in cases:
            self.fake.error_code["tenants"] = (status, code)
            with self.assertRaises(cc.CrawlingError, msg=code) as cm:
                self.client().create_tenant(COMPANY, "hcms-company-123", f"k-{code}")
            self.assertEqual((cm.exception.code, cm.exception.http_status, cm.exception.kind), (want, status, kind))
            self.assertNotIn("error", str(cm.exception).replace("crawling_error", ""))  # 상대 message 를 싣지 않는다
        del self.fake.error_code["tenants"]
        self.fake.raw_error["tenants"] = (502, b"<html>bad gateway</html>")
        with self.assertRaises(cc.CrawlingError) as cm:
            self.client().create_tenant(COMPANY, "hcms-company-123", "k-raw")
        self.assertEqual(cm.exception.code, "crawling_unreachable")
        self.assertEqual(len(self.fake.of("tenants")), len(cases) + 3)  # 봉투 없는 5xx 는 2번 더 보낸다
        self.fake.raw_error["tenants"] = (200, b'{"ok": true, "data": "x"}')
        with self.assertRaises(cc.CrawlingError) as cm:
            self.client().create_tenant(COMPANY, "hcms-company-123", "k-bad")
        self.assertEqual(cm.exception.code, "crawling_bad_response")

    def test_path_ids_checked_before_sending(self):
        for bad in ("../x", "TNT/1", "TNT%2F1", "", "a" * 65, None, 5):
            with self.assertRaises(cc.CrawlingError, msg=repr(bad)) as cm:
                self.client().get_tenant(bad)
            self.assertEqual(cm.exception.code, "crawling_invalid_id")
            with self.assertRaises(cc.CrawlingError):
                self.client().reinvite("TNT-0002", bad, "k")
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(cc.check_id("tenant_ABC-9"), "tenant_ABC-9")  # 계약 예시보다 넓게 받는다
        with self.assertRaises(ValueError):
            self.client().create_user("TNT-0002", EMAIL_NORM, NAME, "staff", "k")

    def test_secret_missing(self):
        with self.assertRaises(cc.CrawlingError) as cm:
            self.client(secret_file=os.path.join(self.tmp.name, "nope")).get_tenant("TNT-0002")
        self.assertEqual(cm.exception.code, "crawling_secret_missing")
        self.assertNotIn(self.tmp.name, cm.exception.message)
        self.assertEqual(self.fake.requests, [])


class FlowTest(Base):
    def test_happy_path(self):
        rid = self.make_run()
        status, body = self.call("GET", rid)
        self.assertEqual(status, 200)
        d = body["data"]
        self.assertEqual((d["enabled"], d["link"], d["company_error"]), (True, None, None))
        self.assertEqual(d["company"], {"company_id": 123, "company_name": COMPANY, "external_ref": "hcms-company-123"})

        # ① 연결: 테넌트 → 사용자
        status, body = self.connect(rid)
        self.assertEqual(status, 200, body)
        data = body["data"]
        self.assertEqual(data["status"], "user_linked")
        self.assertEqual((data["external_ids"]["tenant_id"], data["external_ids"]["user_id"]), ("TNT-0002", "USR-0007"))
        self.assertEqual(data["external_ids"]["user_email_masked"], "c***@example.co.kr")
        self.assertEqual(data["params"], {"company_id": 123, "company_name": COMPANY,
                                          "external_ref": "hcms-company-123", "display_name": NAME})
        t = self.fake.of("tenants")[0]
        self.assertEqual(t["headers"]["idempotency-key"], f"onb-{rid}-11-tenant")
        self.assertEqual(json.loads(t["body"]), {"name": COMPANY, "external_ref": "hcms-company-123"})
        u = self.fake.of("users")[0]
        self.assertEqual(u["path"], "/api/internal/provision/tenants/TNT-0002/users")
        self.assertEqual(u["headers"]["idempotency-key"], f"onb-{rid}-11-user")
        self.assertEqual(json.loads(u["body"]), {"email": EMAIL_NORM, "display_name": NAME, "role": "tenant_admin"})
        # 첫 응답의 링크는 버린다 — DB·로그·응답 어디에도 없다
        self.assertEqual(len(self.fake.tokens), 1)
        self.assert_no_secret(self.fake.tokens[0])
        self.assert_no_secret(TOKEN_PREFIX)
        self.assertNotIn(EMAIL_NORM, self.db_dump())  # 이메일 원문도 저장하지 않는다
        self.assertEqual(self.mails, [])
        # 다시 눌러도 TI 를 다시 부르지 않는다
        self.assertEqual(self.connect(rid)[0], 200)
        self.assertEqual((len(self.fake.of("tenants")), len(self.fake.of("users"))), (1, 1))

        # ② 상태 확인 — 이 연결의 사용자 한 명만
        self.fake.users["USR-0099"] = {"tenant_id": "TNT-0002", "email": "other@example.com", "role": "tenant_viewer",
                                       "must_set_password": False, "last_login_at": "2026-10-24T09:00:00+09:00"}
        status, body = self.call("POST", rid, "refresh")
        self.assertEqual(status, 200, body)
        diag = body["data"]["last_diagnostics"]
        self.assertEqual((diag["user_found"], diag["must_set_password"], diag["last_login_at"], diag["users_count"]),
                         (True, True, None, 2))
        self.assertNotIn("other@example.com", self.db_dump())
        self.assertNotIn(b"other@example.com", self.raw_responses[-1])

        # ③ 메일 — reinvite 링크만 메일로, 키는 매번 다르다
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], "invited")
        self.assertEqual(len(self.mails), 1)
        to, company, url, label = self.mails[0]
        self.assertEqual((to, company), (EMAIL_NORM, COMPANY))
        self.assertEqual(url, self.fake.setup_base + self.fake.tokens[1])
        self.assertIn("한국 시간", label)
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.mails), 2)
        keys = [r["headers"]["idempotency-key"] for r in self.fake.of("reinvite")]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])
        for k in keys:
            self.assertRegex(k, rf"^onb-{rid}-13-reinvite-[0-9a-f]{{10}}$")
            self.assertEqual(len(k), 63)  # TI 키 칸(64자) 안 — 시도 번호가 늘어도 길이가 같다
        self.assertEqual([r["body"] for r in self.fake.of("reinvite")], [b"{}", b"{}"])
        for tok in self.fake.tokens:
            self.assert_no_secret(tok)
        self.assert_no_secret(TOKEN_PREFIX)
        with self.Session() as db:
            actions = [a for (a,) in db.query(StaffAuditLog.action).order_by(StaffAuditLog.id)]
        self.assertEqual(actions, ["crawling.connect", "crawling.connect", "crawling.refresh", "crawling.invite",
                                   "crawling.invite"])

    def test_reinvite_replay_gets_new_key(self):
        """reinvite 첫 응답이 유실되면 재시도(같은 키)는 링크 null 재생 → 새 키로 다시 받는다."""
        rid = self.make_run()
        self.assertEqual(self.connect(rid)[0], 200)
        self.fake.fail["reinvite"] = [(500, True)]
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        reqs = self.fake.of("reinvite")
        self.assertEqual(len(reqs), 3)  # 키1(유실) → 키1 재전송(재생, 링크 null) → 키2
        self.assertEqual(reqs[0]["headers"]["idempotency-key"], reqs[1]["headers"]["idempotency-key"])
        self.assertNotEqual(reqs[1]["headers"]["idempotency-key"], reqs[2]["headers"]["idempotency-key"])
        self.assertEqual(self.mails[0][2], self.fake.setup_base + self.fake.tokens[-1])
        self.assertEqual(self.link().reissue_attempt, 2)

    def test_reinvite_key_length_fixed(self):
        rid = self.make_run()
        self.assertEqual(self.connect(rid)[0], 200)
        with self.Session() as db:
            link = db.query(ServiceLink).filter(ServiceLink.service == "crawling").first()
            for n in (0, 9, 99, 999, 123456):
                link.reissue_attempt = n
                self.assertEqual(len(tl._reinvite_key(link)), 63)
            link.params = dict(link.params, user_key_gen=99999)
            self.assertLessEqual(len(tl._user_key(link)), 64)

    def test_reinvite_other_user_id_rejected(self):
        """TI 가 다른 사용자의 링크를 주면 이 연결의 이메일로 보내지 않는다."""
        rid = self.make_run()
        self.assertEqual(self.connect(rid)[0], 200)
        self.fake.reinvite_user_id = "USR-9999"
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (502, "crawling_bad_response"))
        self.assertEqual(self.mails, [])
        for tok in self.fake.tokens:
            self.assert_no_secret(tok)

    def test_refresh_restores_must_set_password(self):
        """TI 관리자가 비밀번호를 초기화하면(must_set_password 가 다시 true) 메일을 다시 보낼 수 있다."""
        rid = self.make_run()
        self.assertEqual(self.connect(rid)[0], 200)
        self.fake.users["USR-0007"]["must_set_password"] = False
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[0], 200)
        self.assertTrue(self.link().external_ids["invite_already_active"])
        self.fake.users["USR-0007"]["must_set_password"] = True
        status, body = self.call("POST", rid, "refresh")
        self.assertEqual(status, 200, body)
        ids = body["data"]["external_ids"]
        self.assertEqual((ids["must_set_password"], ids["invite_already_active"]), (True, None))
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.mails), 1)

    def test_existing_viewer_role_accepted(self):
        """같은 테넌트에 이미 tenant_viewer 로 있던 이메일 — 막지 않고 실제 role 을 저장한다(화면 경고)."""
        rid = self.make_run()
        self.fake.tenants["TNT-0002"] = {"name": COMPANY, "external_ref": "hcms-company-123", "is_active": True}
        self.fake.users["USR-0050"] = {"tenant_id": "TNT-0002", "email": EMAIL_NORM, "role": "tenant_viewer",
                                       "must_set_password": True, "last_login_at": None}
        status, body = self.connect(rid)
        self.assertEqual(status, 200, body)
        ids = body["data"]["external_ids"]
        self.assertEqual((ids["user_id"], ids["role"], ids["user_created"]), ("USR-0050", "tenant_viewer", False))

    def test_already_activated(self):
        rid = self.make_run()
        self.assertEqual(self.connect(rid)[0], 200)
        self.fake.users["USR-0007"]["must_set_password"] = False
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        ids = body["data"]["external_ids"]
        self.assertEqual((ids["invite_already_active"], ids["must_set_password"], ids["invite_sent_at"]),
                         (True, False, None))
        self.assertIsNone(body["data"]["last_error"])
        self.assertEqual(self.mails, [])
        with self.Session() as db:
            log = db.query(StaffAuditLog).order_by(StaffAuditLog.id.desc()).first()
        self.assertEqual(log.action, "crawling.invite")
        self.assertIn("already_activated", log.detail)

    def test_disabled(self):
        rid = self.make_run()
        with mock.patch.object(settings, "CRAWLING_PROVISION_ENABLED", False):
            status, body = self.call("GET", rid)
            self.assertEqual((status, body["data"]["enabled"]), (200, False))
            for action, payload in (("connect", {"email": EMAIL, "display_name": NAME}), ("refresh", None),
                                    ("invite", {"email": EMAIL})):
                status, body = self.call("POST", rid, action, payload if payload is not None else {})
                self.assertEqual((status, body["code"]), (409, "crawling_disabled"), action)
                self.assertIn("TI 연동 준비 중", body["message"])
        self.assertEqual(self.fake.requests, [])
        self.assertIsNone(self.link())

    def test_needs_onboarding_company(self):
        rid = self.make_run(onboarding_seq=None)
        status, body = self.call("GET", rid)
        self.assertEqual((body["data"]["company"], body["data"]["company_error"]), (None, "onboarding_required"))
        status, body = self.connect(rid)
        self.assertEqual((status, body["code"]), (409, "onboarding_required"))
        self.assertEqual(self.fake.requests, [])
        self.assertIsNone(self.link())

    def test_same_company_second_site_same_tenant(self):
        rid1 = self.make_run()
        self.assertEqual(self.connect(rid1)[0], 200)
        site2 = "ti-onb2.hankyeul.com"
        now = datetime.now()
        with self.Session() as db:
            db.add(Onboarding(id=4, company_id=123, site_name=site2, hosting="I", db_type="postgresql",
                              status="in_progress", created_at=now, updated_at=now))
            db.commit()
        rid2 = self.make_run(site=site2, onboarding_seq=4)
        status, body = self.connect(rid2, email="second@example.com")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["external_ids"]["tenant_id"], "TNT-0002")  # external_ref 멱등
        self.assertEqual(len(self.fake.tenants), 1)
        keys = [r["headers"]["idempotency-key"] for r in self.fake.of("tenants")]
        self.assertEqual(keys, [f"onb-{rid1}-11-tenant", f"onb-{rid2}-11-tenant"])

    def test_user_uncertain_locks_then_replay_completes(self):
        rid = self.make_run()
        self.fake.fail["users"] = [(500, "down")]  # 처리됐는데 재시도까지 응답 3번 다 실패
        status, body = self.connect(rid)
        self.assertEqual((status, body["code"]), (502, "crawling_error"))  # 봉투 5xx 의 TI 밖 코드는 묶는다
        self.assertEqual(len(self.fake.of("users")), 3)
        self.fake.down.clear()
        link = self.link()
        self.assertEqual((link.external_ids["tenant_id"], link.external_ids.get("user_id")), ("TNT-0002", None))
        self.assertIsNotNone(link.invite_email_hash)
        # 다른 주소·이름은 받지 않는다(같은 키+다른 본문 = 422)
        for email, name in (("x@example.com", NAME), (EMAIL, "다른이름")):
            status, body = self.connect(rid, email=email, name=name)
            self.assertEqual((status, body["code"]), (409, "user_params_locked"))
        # 같은 값이면 TI 가 재생 → 사용자 id 받음(첫 응답 링크는 원래 버린다)
        status, body = self.connect(rid)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["external_ids"]["user_id"], "USR-0007")
        self.assertEqual(body["data"]["external_ids"]["user_created"], False)
        for tok in self.fake.tokens:
            self.assert_no_secret(tok)

    def test_definitive_error_releases_email(self):
        rid = self.make_run()
        self.fake.error_code["users"] = (409, "email_in_other_tenant")
        status, body = self.connect(rid)
        self.assertEqual((status, body["code"]), (409, "email_in_other_tenant"))
        link = self.link()
        self.assertIsNone(link.invite_email_hash)
        self.assertNotIn("display_name", link.params)
        self.assertEqual(link.last_error, "email_in_other_tenant")
        del self.fake.error_code["users"]
        status, body = self.connect(rid, email="other@example.com")
        self.assertEqual(status, 200, body)
        self.assertIsNone(body["data"]["last_error"])
        keys = [r["headers"]["idempotency-key"] for r in self.fake.of("users")]
        self.assertEqual(keys, [f"onb-{rid}-11-user", f"onb-{rid}-11-user-1"])  # 값을 풀면 세대가 오른다

    def test_definitive_error_with_failure_storing_ti(self):
        """TI 가 실패 응답도 멱등 기록에 남겨도 고친 이메일은 새 키로 가서 막히지 않는다(같은 키면 422)."""
        rid = self.make_run()
        self.fake.store_failures = True
        self.fake.error_code["users"] = (409, "email_in_other_tenant")
        self.assertEqual(self.connect(rid)[1]["code"], "email_in_other_tenant")
        del self.fake.error_code["users"]
        # 같은 키로 다른 본문이면 이 TI 는 422 를 준다 — hcms 는 새 키를 써야 한다
        status, body = self.connect(rid, email="second@example.com")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["external_ids"]["user_id"], "USR-0007")
        keys = [r["headers"]["idempotency-key"] for r in self.fake.of("users")]
        self.assertEqual(keys, [f"onb-{rid}-11-user", f"onb-{rid}-11-user-1"])

    def test_definitive_after_uncertain_releases(self):
        """앞 시도가 불확실(고정)해도 같은 키·같은 본문에 확실한 거부가 오면 풀어 준다."""
        rid = self.make_run()
        self.fake.fail["users"] = [(500, False), (500, False), (500, False)]  # 처리 안 됨, 응답만 5xx
        self.assertEqual(self.connect(rid)[0], 502)
        self.assertIsNotNone(self.link().invite_email_hash)
        self.fake.error_code["users"] = (409, "email_in_other_tenant")
        self.assertEqual(self.connect(rid)[1]["code"], "email_in_other_tenant")
        self.assertIsNone(self.link().invite_email_hash)
        del self.fake.error_code["users"]
        status, body = self.connect(rid, email="third@example.com")
        self.assertEqual(status, 200, body)

    def test_unknown_4xx_keeps_lock(self):
        """계약 밖 4xx(crawling_error)·idempotency_mismatch 는 불확실 — 값을 풀지 않는다."""
        rid = self.make_run()
        for code in ("processing_in_progress", "idempotency_mismatch"):
            self.fake.error_code["users"] = (409 if code != "idempotency_mismatch" else 422, code)
            self.connect(rid)
            self.assertIsNotNone(self.link().invite_email_hash, code)
            status, body = self.connect(rid, email="x@example.com")
            self.assertEqual((status, body["code"]), (409, "user_params_locked"), code)

    def test_invite_checks(self):
        rid = self.make_run()
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "tenant_required"))
        self.assertEqual(self.connect(rid)[0], 200)
        status, body = self.call("POST", rid, "invite", {"email": "x@example.com"})
        self.assertEqual((status, body["code"]), (409, "user_email_changed"))
        # 허용 밖 링크는 메일에 넣지 않는다
        for base in ("http://crawling.hankyeul.com/password-setup#token=", "https://evil.example/password-setup#token=",
                     "https://crawling.hankyeul.com/password-setup?next=/x&token=",
                     "https://crawling.hankyeul.com/password-setup?a=1#token=",
                     "https://crawling.hankyeul.com/other#token=",
                     "https://crawling.hankyeul.com:8443/password-setup#token="):
            self.fake.setup_base = base
            status, body = self.call("POST", rid, "invite", {"email": EMAIL})
            self.assertEqual((status, body["code"]), (502, "invite_url_rejected"), base)
            self.assertIn("폐기", body["message"])
        self.assertEqual(self.mails, [])
        # Q13 ②·③(쿼리) 형식도 받는다 — Q13 미결정
        self.fake.setup_base = "https://crawling.hankyeul.com/password-setup?token="
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[0], 200)
        self.assertEqual(len(self.mails), 1)
        self.mails.clear()
        # 메일 실패 — 예외 문구(링크 포함)를 남기지 않는다
        self.fake.setup_base = "https://crawling.hankyeul.com/password-setup#token="
        self.mail_error = RuntimeError("smtp rejected " + TOKEN_PREFIX + "leak")
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (502, "invite_mail_failed"))
        self.assertEqual(self.link().last_error, "invite_mail_failed")
        for tok in self.fake.tokens:
            self.assert_no_secret(tok)
        self.assert_no_secret(TOKEN_PREFIX)

    def test_state_mismatch_and_other_run(self):
        rid = self.make_run()
        self.assertEqual(self.connect(rid)[0], 200)
        self.fake.users.clear()
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "crawling_state_mismatch"))
        rid2 = self.make_run()
        status, body = self.connect(rid2)
        self.assertEqual((status, body["code"]), (409, "crawling_link_other_run"))
        status, body = self.call("GET", rid2)
        self.assertEqual((body["data"]["link"], body["data"]["other_run"]["run_id"]), (None, rid))

    def test_run_rules_and_permissions(self):
        rid = self.make_run(dry_run=True)
        self.assertEqual(self.connect(rid)[1]["code"], "dry_run_run")
        rid = self.make_run(site="other.hankyeul.com", status="running")
        self.assertEqual(self.connect(rid)[1]["code"], "run_not_done")
        rid = self.make_run(site="third.hankyeul.com")
        with mock.patch.object(settings, "MANAGED_WRITE_AREAS", ""):
            self.assertEqual(self.connect(rid)[0], 409)
        self.staff = SimpleNamespace(id=8, is_superuser=0, previlege="2", is_active=True)
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff
        self.assertEqual(self.connect(rid)[0], 403)
        self.assertEqual(self.call("GET", rid)[0], 403)
        self.assertEqual(self.fake.requests, [])

    def test_input_validation(self):
        rid = self.make_run()
        for payload in ({"email": "bad", "display_name": NAME}, {"email": EMAIL, "display_name": ""},
                        {"email": EMAIL, "display_name": "<script>"}, {"email": EMAIL}):
            status, body = self.call("POST", rid, "connect", payload)
            self.assertEqual((status, body["code"]), (422, "invalid"), payload)
        self.assertEqual(self.fake.requests, [])


class OnboardingStepTest(Base):
    """온보딩 11단계(ti_tenant)·13단계 hint."""

    def steps(self, run_id=None):
        with self.Session() as db:
            ob = db.get(Onboarding, 3)
            if run_id is not None:
                ob.provision_run_id = run_id
                db.commit()
            return {s["no"]: s for s in ob_svc.steps(db, db.get(Onboarding, 3))}

    def test_step11(self):
        rid = self.make_run()
        with mock.patch.object(settings, "CRAWLING_PROVISION_ENABLED", False):
            s = self.steps(rid)
            self.assertEqual((s[11]["kind"], s[11]["status"]), ("pending", "pending"))
            self.assertIn("TI 연동 준비 중", s[11]["hint"])
            self.assertNotIn("TI", s[13]["hint"])
        s = self.steps(rid)
        self.assertEqual((s[11]["kind"], s[11]["status"]), ("auto", "todo"))
        self.assertIn("TI 연결 전", s[13]["hint"])
        self.fake.fail["users"] = [(409, False)]  # 사용자 단계 실패 — 테넌트만 연결
        self.fake.error_code["users"] = (409, "tenant_inactive")
        self.connect(rid)
        s = self.steps()
        self.assertEqual((s[11]["status"], s[11]["hint"]), ("error", "tenant_inactive"))
        del self.fake.error_code["users"]
        self.fake.fail.clear()
        self.assertEqual(self.connect(rid)[0], 200)
        s = self.steps()
        self.assertEqual((s[11]["status"], s[11]["hint"], s[11]["link"]), ("done", COMPANY, {"type": "site_run", "id": rid}))
        self.assertIn("사이트 run 화면에서", s[13]["hint"])
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[0], 200)
        s = self.steps()
        self.assertIn("TI 비밀번호 설정 메일 발송됨", s[13]["hint"])
        self.assertEqual(s[13]["status"], "todo")  # 안내 메일 단계는 직원이 확인 후 처리
        self.fake.users["USR-0007"]["must_set_password"] = False  # 고객이 링크로 비밀번호 설정
        self.assertEqual(self.call("POST", rid, "refresh")[0], 200)
        s = self.steps()
        self.assertIn("TI 비밀번호 설정 완료", s[13]["hint"])
        self.assertNotIn("메일 발송됨", s[13]["hint"])

    def test_step11_in_progress_and_other_run(self):
        rid = self.make_run()
        now = datetime.now()
        with self.Session() as db:
            db.add(ServiceLink(service="crawling", run_id=rid, site=SITE, status="tenant_linked",
                               external_ids={"tenant_id": "TNT-0002"}, params={}, reissue_attempt=0,
                               created_at=now, updated_at=now))
            db.commit()
        self.assertEqual(self.steps(rid)[11]["status"], "in_progress")
        other = self.make_run(status="error")
        self.assertEqual(self.steps(other)[11]["status"], "error")


if __name__ == "__main__":
    unittest.main()
