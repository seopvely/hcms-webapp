# backend/tests/test_wealthreach_link.py
"""사이트 run → WealthReach 연결 — 호출기 서명·재시도, 직원 API 4단계, invite_url 비노출 (incident-hub JOB-2026-10-24-020).

가짜 WealthReach(http.server, 스레드)가 인계 문서 §0.3·§3 대로 헤더·서명·nonce·Idempotency-Key 를 검사하고
3.2~3.7 의 재생 규칙(같은 키 → 200 created:false, 3.6·3.7 재생은 invite_url:null)을 흉내 낸다.
"""
import hashlib
import hmac
import importlib.util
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
from passlib.hash import django_pbkdf2_sha256
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from app.api.endpoints.managed import site_run_wealthreach
from app.core.config import settings
from app.core.deps import get_current_staff
from app.db.session import get_db
from app.models.provision import ProvisionEvent, ProvisionRun
from app.models.service_link import ServiceLink
from app.models.staff_auth import StaffAuditLog
from app.services import email as email_service
from app.services import wealthreach_client as wc
from app.services import wealthreach_link as wl
from tests.test_provision_runs import asgi_call

KEY_ID = "hcms-v1"
EMAIL = "Owner.Test@Example.co.kr"
EMAIL_NORM = EMAIL.lower()
SITE = "onbtest.hankyeul.com"
PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")
STAFF_PW = "staff-test-pw"  # 테스트 전용 값(실제 비밀번호 아님)
STAFF_PW_HASH = django_pbkdf2_sha256.using(rounds=1000).hash(STAFF_PW)


class FakeWealthreach:
    """요청 기록 + 실패 주입. fail[route] = [(status, commit_first), ...] 앞에서부터 하나씩 쓴다."""

    def __init__(self, secret: bytes):
        self.secret = secret
        self.requests: list[dict] = []
        self.nonces: set[str] = set()
        self.by_key: dict[str, dict] = {}  # Idempotency-Key → 처음 응답 data
        self.fail: dict[str, list[tuple[int, bool]]] = {}
        self.error_code: dict[str, tuple] = {}  # route → 항상 이 오류 (status, code[, details])
        self.tokens: list[str] = []
        self.diag_status = "receiving"
        self.invite_base = "https://wealthreach.hankyeul.com/invite#t="
        self.snippet_extra = ""  # 스니펫 길이 초과 흉내
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # 테스트 출력 조용히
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

    # ── 응답 ──
    @staticmethod
    def _send(h, status, env):
        raw = json.dumps(env).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(raw)))
        h.end_headers()
        h.wfile.write(raw)

    def _err(self, h, status, code, details=None):
        env = {"ok": False, "code": code, "message": "error"}
        if details is not None:
            env["details"] = details
        self._send(h, status, env)

    def route_of(self, path):
        for name, pat in (
            ("company", r"^/api/internal/provision/companies$"),
            ("property", r"^/api/internal/provision/companies/[^/]+/workspaces/[^/]+/properties$"),
            ("installation", r"^/api/internal/provision/companies/[^/]+/workspaces/[^/]+/installations$"),
            ("diagnostics", r"^/api/internal/provision/companies/[^/]+/workspaces/[^/]+/installations/[^/]+/diagnostics$"),
            ("invitation", r"^/api/internal/provision/companies/[^/]+/invitations$"),
            ("reissue", r"^/api/internal/provision/companies/[^/]+/invitations/[^/]+/reissue$"),
        ):
            if re.fullmatch(pat, path):
                return name
        return None

    def handle(self, h, method):
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        path = h.path.split("?", 1)[0]
        headers = {k.lower(): v for k, v in h.headers.items()}
        with self.lock:
            self.requests.append({"method": method, "path": path, "headers": headers, "body": body})
            # §3.1 검사 순서(2 → 4 → 5 → 6 → 7 → 8)
            if any(p in headers for p in PROXY_HEADERS):
                return self._err(h, 403, "provision.ip_not_allowed")
            if headers.get("x-hcms-key-id") != KEY_ID:
                return self._err(h, 401, "provision.unknown_key")
            ts = headers.get("x-hcms-timestamp", "")
            if not ts.isdigit() or abs(int(ts) - time.time()) > 300:
                return self._err(h, 401, "provision.stale_timestamp")
            base = f"{ts}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
            want = hmac.new(self.secret, base, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(want, headers.get("x-hcms-signature", "")):
                return self._err(h, 401, "provision.bad_signature")
            nonce = headers.get("x-hcms-nonce", "")
            if not re.fullmatch(r"[0-9a-f]{32}", nonce) or nonce in self.nonces:
                return self._err(h, 401, "provision.nonce_reused")
            self.nonces.add(nonce)
            idem = headers.get("idempotency-key")
            if method == "POST" and not idem:
                return self._err(h, 400, "idempotency_key_required")
            if method == "GET" and idem:
                return self._err(h, 400, "unexpected_idempotency_key")
            route = self.route_of(path)
            if route is None:
                return self._err(h, 404, "provision.not_found")
            if route in self.error_code:
                return self._err(h, *self.error_code[route])
            plan = self.fail.get(route) or []
            status_fail, commit_first = plan.pop(0) if plan else (None, False)
            if status_fail and not commit_first:
                return self._err(h, status_fail, "internal_error")
            payload = json.loads(body) if body else {}
            status, env = self.serve(route, path, idem, payload)
            if status_fail:  # 처리는 했는데 응답이 깨짐(응답 유실 흉내)
                return self._err(h, status_fail, "internal_error")
            return self._send(h, status, env)

    def _new_url(self):
        tok = pysecrets.token_urlsafe(24)
        self.tokens.append(tok)
        return f"{self.invite_base}{tok}"

    def serve(self, route, path, idem, payload):
        if route == "diagnostics":
            inst = path.split("/")[-2]
            return 200, {"ok": True, "created": False, "data": {
                "installation_id": inst, "status": self.diag_status, "first_seen_at": "2026-10-24T03:10:00Z",
                "last_seen_at": "2026-10-24T03:40:00Z", "last_sdk_version": "1.4.0", "accepted_24h": 132}}
        if idem in self.by_key:  # 재생: 200 created:false, 초대 링크는 다시 주지 않는다
            data = dict(self.by_key[idem])
            if route in ("invitation", "reissue"):
                data.update(invite_url=None, reissue_required=True)
            return 200, {"ok": True, "created": False, "data": data}
        if route == "company":
            data = {"company_id": "c-" + uuid.uuid4().hex[:12], "workspace_id": "w-" + uuid.uuid4().hex[:12],
                    "subscription": {"plan_code": payload["plan"].get("plan_code"), "status": "active",
                                     "trial_ends_at": None}, "terms_pending": True, "source": "hcms"}
        elif route == "property":
            data = {"property_id": "p-" + uuid.uuid4().hex[:12], "name": payload["name"],
                    "domains": [d["domain"] for d in payload["domains"]]}
        elif route == "installation":
            key = "trk_" + uuid.uuid4().hex
            data = {"installation_id": "i-" + uuid.uuid4().hex[:12], "public_key": key, "snippet": {
                "method": "html", "tracker_script_url": "https://wealthreach.hankyeul.com/tracker.min.js",
                "html": f'<script async src="https://wealthreach.hankyeul.com/tracker.min.js" data-key="{key}"></script>' + self.snippet_extra,
                "collect_endpoint": "https://wealthreach.hankyeul.com/api/v1/collect"}}
        elif route == "invitation":
            data = {"invitation_id": "v-" + uuid.uuid4().hex[:12], "expires_at": "2026-10-31T03:00:00Z",
                    "terms_pending": True, "reissue_required": False}
            self.by_key[idem] = dict(data, invite_url=None)
            return 201, {"ok": True, "created": True, "data": dict(data, invite_url=self._new_url())}
        else:  # reissue — 영구 멱등 아님(키별 1시간 재생만)
            data = {"invitation_id": path.split("/")[-2], "expires_at": "2026-10-31T04:00:00Z",
                    "reissue_required": False}
            self.by_key[idem] = dict(data, invite_url=None)
            return 200, {"ok": True, "created": False, "data": dict(data, invite_url=self._new_url())}
        self.by_key[idem] = data
        return 201, {"ok": True, "created": True, "data": data}

    def of(self, route):
        return [r for r in self.requests if self.route_of(r["path"]) == route]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.secret = pysecrets.token_hex(32).encode()
        self.secret_path = os.path.join(self.tmp.name, "wealthreach_provision_secret")
        with open(self.secret_path, "wb") as f:
            f.write(b"  " + self.secret + b"\n")
        os.chmod(self.secret_path, 0o600)
        self.fake = FakeWealthreach(self.secret)

        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        ProvisionRun.metadata.create_all(self.engine, tables=[ProvisionRun.__table__, ProvisionEvent.__table__,
                                                              ServiceLink.__table__, StaffAuditLog.__table__])
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True, password=STAFF_PW_HASH)

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = FastAPI()
        self.app.include_router(site_run_wealthreach.router, prefix="/api/managed")
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff

        self.mails: list[tuple] = []
        self.mail_error: Exception | None = None

        def fake_mail(to_email, company_name, invite_url, expires_label):
            if self.mail_error is not None:
                raise self.mail_error
            self.mails.append((to_email, company_name, invite_url, expires_label))

        self.patches = [
            mock.patch.object(settings, "WEALTHREACH_PROVISION_ENABLED", True),
            mock.patch.object(settings, "WEALTHREACH_PROVISION_URL", self.fake.url),
            mock.patch.object(settings, "WEALTHREACH_PROVISION_SECRET_FILE", self.secret_path),
            mock.patch.object(settings, "WEALTHREACH_PROVISION_KEY_ID", KEY_ID),
            mock.patch.object(settings, "WEALTHREACH_DEFAULT_PLAN_CODE", ""),
            mock.patch.object(settings, "MANAGED_WRITE_AREAS", "onboarding"),
            mock.patch.object(wc, "RETRY_BACKOFF_SECONDS", (0, 0)),
            mock.patch.object(email_service, "send_wealthreach_invite", fake_mail),
        ]
        for p in self.patches:
            p.start()

        # 로그 전부(DEBUG, urllib3 포함) 모아서 비밀 검사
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
    def make_run(self, dry_run=False, status="done", mode="create", tls_www=True, site=SITE, preflight=False):
        rid = str(uuid.uuid4())
        now = datetime.now()
        with self.Session() as db:
            db.add(ProvisionRun(id=rid, mode=mode, target="internal", site=site, status=status,
                                preflight_only=preflight, last_completed_step=9,
                                params={"mode": mode, "site": site, "tls_www": tls_www, "dry_run": dry_run},
                                created_by=7, created_at=now, updated_at=now))
            db.commit()
        return rid

    def call(self, method, run_id, action="", payload=None):
        path = f"/api/managed/site-runs/{run_id}/wealthreach" + (f"/{action}" if action else "")
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers, raw = asgi_call(self.app, method, path, body)
        self.raw_responses.append(raw)
        return status, json.loads(raw) if raw else None

    raw_responses: list

    def company_body(self, **kw):
        d = {"company_name": "온보딩테스트(주)", "company_type": "advertiser", "workspace_name": "onbtest",
             "plan_mode": "contract", "plan_code": "standard"}
        d.update(kw)
        return d

    def link(self):
        with self.Session() as db:
            return db.query(ServiceLink).filter(ServiceLink.site == SITE).first()

    def db_dump(self) -> str:
        with self.Session() as db:
            rows = [{c.name: getattr(r, c.name) for c in r.__table__.columns}
                    for model in (ServiceLink, StaffAuditLog, ProvisionRun) for r in db.query(model).all()]
        return json.dumps(rows, default=str, ensure_ascii=False)

    def assert_no_secret(self, needle: str):
        self.assertNotIn(needle, self.db_dump())
        self.assertNotIn(needle, "\n".join(self.log_lines))
        for raw in self.raw_responses:
            self.assertNotIn(needle.encode(), raw)

    def run_all(self, run_id):
        self.assertEqual(self.call("POST", run_id, "company", self.company_body())[0], 200)
        self.assertEqual(self.call("POST", run_id, "tracker", {})[0], 200)
        status, body = self.call("POST", run_id, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        return body


class SignatureTest(unittest.TestCase):
    def test_fixed_vector(self):
        """secret=b"test-secret", ts=1700000000, POST /api/internal/provision/companies, body={"name":"한결","n":1}."""
        body = wc.body_bytes({"name": "한결", "n": 1})
        self.assertEqual(body, '{"name":"한결","n":1}'.encode("utf-8"))  # 압축 JSON, 한글 그대로(utf-8)
        self.assertEqual(wc.canonical("1700000000", "post", "/api/internal/provision/companies", body),
                         b"1700000000\nPOST\n/api/internal/provision/companies\n"
                         b"6691a4970305fdbadc0967fdda9e5324d90d1ec1a1a88b8238511d71dda8450a")
        self.assertEqual(wc.sign(b"test-secret", "1700000000", "POST", "/api/internal/provision/companies", body),
                         "dd62947a74034f1678e80ea5605b5352579283e09ee7243e03c27fb2419f9963")

    def test_query_not_signed_and_get_empty_body(self):
        a = wc.sign(b"k", "1", "GET", "/api/x/diagnostics?window=7d", b"")
        b = wc.sign(b"k", "1", "GET", "/api/x/diagnostics", b"")
        self.assertEqual(a, b)
        self.assertEqual(wc.canonical("1", "GET", "/p", b"").split(b"\n")[-1],
                         b"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")

    def test_secret_file(self):
        long_key = "a" * 32 + "한"
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "k")
            with self.assertRaises(wc.WealthreachError) as cm:
                wc.read_secret(p)
            self.assertEqual(cm.exception.code, "wealthreach_secret_missing")
            with open(p, "w") as f:
                f.write("\n")
            os.chmod(p, 0o600)
            with self.assertRaises(wc.WealthreachError):
                wc.read_secret(p)
            with open(p, "w") as f:
                f.write(f"  {long_key} \nsecond\n")
            self.assertEqual(wc.read_secret(p), long_key.encode("utf-8"))

            def refused(path):
                with self.assertRaises(wc.WealthreachError) as cm:
                    wc.read_secret(path)
                self.assertEqual(cm.exception.code, "wealthreach_secret_missing")
                self.assertNotIn(long_key, str(cm.exception) + cm.exception.message)
                self.assertNotIn(d, cm.exception.message)  # 경로도 문구에 넣지 않는다
                self.assertIn("WEALTHREACH_PROVISION_SECRET_FILE", cm.exception.message)

            os.chmod(p, 0o644)  # 그룹·기타 읽기 가능 → 거부
            refused(p)
            os.chmod(p, 0o640)
            refused(p)
            os.chmod(p, 0o600)
            with open(p, "w") as f:
                f.write("short-key\n")  # 32바이트 미만
            refused(p)
            refused(d)  # 디렉터리 = 일반 파일 아님


class FlowTest(Base):
    def setUp(self):
        super().setUp()
        self.raw_responses = []

    def test_happy_path(self):
        rid = self.make_run()
        status, body = self.call("GET", rid)
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["enabled"], True)
        self.assertIsNone(body["data"]["link"])

        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual(status, 200, body)
        link = body["data"]
        self.assertEqual(link["status"], "company_created")
        self.assertTrue(link["external_ids"]["company_id"].startswith("c-"))
        req = self.fake.of("company")[0]
        self.assertEqual(req["headers"]["idempotency-key"], f"onb-{rid}-8-company")
        sent = json.loads(req["body"])
        self.assertEqual(sent["onboarding_id"], rid)
        self.assertEqual(sent["plan"], {"mode": "contract", "plan_code": "standard"})
        self.assertEqual(sent["workspace"]["timezone"], "Asia/Seoul")
        self.assertEqual(req["body"], wc.body_bytes(sent))  # 압축 JSON·한글 그대로

        status, body = self.call("POST", rid, "tracker", {})
        self.assertEqual(status, 200, body)
        ids = body["data"]["external_ids"]
        self.assertEqual(body["data"]["status"], "tracker_issued")
        self.assertTrue(ids["public_key"].startswith("trk_"))
        self.assertIn(ids["public_key"], ids["snippet_html"])
        prop = json.loads(self.fake.of("property")[0]["body"])
        self.assertEqual(prop, {"name": SITE, "domains": [{"domain": SITE, "is_primary": True},
                                                          {"domain": "www." + SITE}]})
        inst = self.fake.of("installation")[0]
        self.assertEqual(json.loads(inst["body"]), {"property_id": ids["property_id"], "name": "usersite",
                                                    "install_method": "html"})
        self.assertEqual(inst["headers"]["idempotency-key"], f"onb-{rid}-9-installation")
        self.assertEqual(self.fake.of("property")[0]["headers"]["idempotency-key"], f"onb-{rid}-9-property")

        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], "invited")
        self.assertIsNotNone(body["data"]["invite_sent_at"])
        self.assertEqual(body["data"]["reissue_attempt"], 0)
        inv = self.fake.of("invitation")[0]
        self.assertEqual(inv["headers"]["idempotency-key"], f"onb-{rid}-13-invitation")
        self.assertEqual(json.loads(inv["body"]), {"email": EMAIL_NORM, "role_code": "advertiser_admin",
                                                   "workspace_id": None, "send_email": False})
        self.assertEqual(len(self.mails), 1)
        to, company, url, expires = self.mails[0]
        self.assertEqual(to, EMAIL_NORM)
        self.assertEqual(company, "온보딩테스트(주)")
        self.assertIn(self.fake.tokens[0], url)
        self.assertEqual(expires, "2026-10-31 12:00 (한국 시간)")
        self.assertEqual(self.fake.of("reissue"), [])

        status, body = self.call("POST", rid, "diagnostics", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], "receiving")
        self.assertEqual(body["data"]["last_diagnostics"]["accepted_24h"], 132)
        diag = self.fake.of("diagnostics")[0]
        self.assertEqual(diag["body"], b"")
        self.assertNotIn("idempotency-key", diag["headers"])

        # 모든 요청: 프록시 헤더 없음, nonce 32 hex 서로 다름
        for r in self.fake.requests:
            for p in PROXY_HEADERS:
                self.assertNotIn(p, r["headers"])
            self.assertEqual(r["headers"]["x-hcms-key-id"], KEY_ID)
        self.assertEqual(len({r["headers"]["x-hcms-nonce"] for r in self.fake.requests}), len(self.fake.requests))

        # 감사 로그 4건, 이메일·링크 없음
        with self.Session() as db:
            actions = [a.action for a in db.query(StaffAuditLog).order_by(StaffAuditLog.id)]
        self.assertEqual(actions, ["wealthreach.company", "wealthreach.tracker", "wealthreach.invite",
                                   "wealthreach.diagnostics"])
        link = self.link()
        self.assertEqual(link.invite_email_hash, wl.email_hash(EMAIL_NORM))
        self.assertNotEqual(link.invite_email_hash, hashlib.sha256(EMAIL_NORM.encode()).hexdigest())  # 소금 없는 해시 아님
        logs = "\n".join(self.log_lines)
        self.assertIn("wealthreach POST /api/internal/provision/companies -> 201 ok", logs)  # 수집이 실제로 된다
        self.assertIn("/invitations -> 201 ok", logs)
        for needle in (self.fake.tokens[0], "invite#t=", EMAIL_NORM, EMAIL, self.secret.decode()):
            self.assert_no_secret(needle)

        # 다시 누르면 diagnostics 가 stale 이어도 상태는 receiving 유지
        self.fake.diag_status = "stale"
        status, body = self.call("POST", rid, "diagnostics", {})
        self.assertEqual(body["data"]["status"], "receiving")
        self.assertEqual(body["data"]["last_diagnostics"]["status"], "stale")

        status, body = self.call("GET", rid)
        self.assertEqual(body["data"]["link"]["status"], "receiving")
        self.assertNotIn("invite_url", json.dumps(body))

    def test_company_trial_and_default_plan_and_validation(self):
        rid = self.make_run()
        self.assertEqual(self.call("POST", rid, "company", self.company_body(company_type="x"))[0], 422)
        status, body = self.call("POST", rid, "company", self.company_body(plan_code=""))
        self.assertEqual((status, body["code"]), (422, "invalid"))
        with mock.patch.object(settings, "WEALTHREACH_DEFAULT_PLAN_CODE", "basic"):
            status, body = self.call("POST", rid, "company", self.company_body(plan_code=None))
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(self.fake.of("company")[0]["body"])["plan"], {"mode": "contract", "plan_code": "basic"})
        self.assertEqual(body["data"]["params"]["plan_code"], "basic")
        # 이미 만든 회사 — 다시 눌러도 WealthReach 를 부르지 않는다
        self.assertEqual(self.call("POST", rid, "company", self.company_body())[0], 200)
        self.assertEqual(len(self.fake.of("company")), 1)

        rid2 = self.make_run(site="trial.hankyeul.com", mode="import", tls_www=False)
        status, body = self.call("POST", rid2, "company", self.company_body(plan_mode="trial", company_type="agency"))
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(self.fake.of("company")[1]["body"])["plan"], {"mode": "trial"})
        self.assertIsNone(body["data"]["params"]["plan_code"])
        self.assertEqual(self.call("POST", rid2, "tracker", {})[0], 200)
        self.assertEqual(json.loads(self.fake.of("property")[0]["body"])["domains"],
                         [{"domain": "trial.hankyeul.com", "is_primary": True}])
        self.assertEqual(json.loads(self.fake.of("installation")[0]["body"])["name"], "site")
        self.assertEqual(self.call("POST", rid2, "invite", {"email": "a@b.co"})[0], 200)
        self.assertEqual(json.loads(self.fake.of("invitation")[0]["body"])["role_code"], "agency_admin")

    def test_retry_on_503_reuses_idempotency_key_with_new_nonce(self):
        rid = self.make_run()
        self.fake.fail["company"] = [(503, False), (503, False)]
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual(status, 200, body)
        reqs = self.fake.of("company")
        self.assertEqual(len(reqs), 3)
        self.assertEqual({r["headers"]["idempotency-key"] for r in reqs}, {f"onb-{rid}-8-company"})
        self.assertEqual(len({r["headers"]["x-hcms-nonce"] for r in reqs}), 3)
        self.assertEqual({r["body"] for r in reqs}, {reqs[0]["body"]})

    def test_no_retry_on_4xx_and_unreachable(self):
        rid = self.make_run()
        self.fake.error_code["company"] = (422, "validation_error")
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual((status, body["code"]), (502, "validation_error"))
        self.assertEqual(len(self.fake.of("company")), 1)
        self.assertEqual(self.link().last_error, "validation_error")
        self.assertEqual(self.link().status, "error")

        port = self.fake.server.server_address[1]
        self.fake.close()
        with mock.patch.object(settings, "WEALTHREACH_PROVISION_URL", f"http://127.0.0.1:{port}"):
            status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual((status, body["code"]), (502, "wealthreach_unreachable"))
        self.fake = FakeWealthreach(self.secret)  # tearDown 용

    def test_partial_failure_resume(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.fake.fail["installation"] = [(500, False)] * 3  # 재시도까지 모두 실패
        status, body = self.call("POST", rid, "tracker", {})
        self.assertEqual((status, body["code"]), (502, "internal_error"))
        link = self.link()
        self.assertTrue(link.external_ids.get("property_id"))
        self.assertFalse(link.external_ids.get("installation_id"))
        self.assertEqual(link.status, "company_created")
        self.assertEqual(link.last_error, "internal_error")
        with self.Session() as db:
            self.assertEqual(db.query(StaffAuditLog).filter(StaffAuditLog.action == "wealthreach.tracker.fail").count(), 1)

        status, body = self.call("POST", rid, "tracker", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.fake.of("property")), 1)  # property 는 다시 만들지 않는다
        self.assertEqual(body["data"]["status"], "tracker_issued")
        self.assertIsNone(body["data"]["last_error"])

    def test_lost_response_replay_created_false(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.fake.fail["installation"] = [(502, True)]  # 처리 후 응답 유실 → 재시도는 created:false 재생
        status, body = self.call("POST", rid, "tracker", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.fake.of("installation")), 2)
        ids = body["data"]["external_ids"]
        self.assertTrue(ids["installation_id"].startswith("i-"))
        self.assertTrue(ids["public_key"].startswith("trk_"))

    def test_invite_replay_then_reissue_and_mail_failure(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.call("POST", rid, "tracker", {})
        # 3.6 처리 후 응답 유실 → 재시도 응답은 invite_url:null → 3.7 reissue-1
        self.fake.fail["invitation"] = [(503, True)]
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["reissue_attempt"], 1)
        re1 = self.fake.of("reissue")
        self.assertEqual([r["headers"]["idempotency-key"] for r in re1], [f"onb-{rid}-13-reissue-1"])
        self.assertEqual(re1[0]["body"], b"{}")
        self.assertEqual(len(self.mails), 1)
        self.assertIn(self.fake.tokens[-1], self.mails[0][2])  # 메일 링크 = 재발급 링크
        self.assertNotIn(self.fake.tokens[0], self.mails[0][2])  # 3.6 의 잃어버린 링크는 쓰지 않는다

        # 메일 실패 → 502, 시도 번호는 남는다 → 다음 보내기는 새 키(reissue-3)
        self.mail_error = OSError(f"smtp refused for {EMAIL_NORM}")
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (502, "invite_mail_failed"))
        self.assertEqual(self.link().reissue_attempt, 2)
        self.assertEqual(self.link().last_error, "invite_mail_failed")
        self.mail_error = None
        status, body = self.call("POST", rid, "invite", {"email": EMAIL.upper()})  # 대소문자만 다른 같은 주소
        self.assertEqual(status, 200, body)
        self.assertEqual([r["headers"]["idempotency-key"] for r in self.fake.of("reissue")],
                         [f"onb-{rid}-13-reissue-{n}" for n in (1, 2, 3)])
        self.assertEqual(len(self.mails), 2)
        self.assertEqual(len(self.fake.of("invitation")), 2)  # 3.6 은 첫 시도(+재시도)뿐

        # 같은 키 재생(invite_url:null)이 오면 번호를 올려 다시 받는다
        with self.Session() as db:
            link = db.query(ServiceLink).first()
            link.reissue_attempt = 2  # DB 가 되돌아간 상황: reissue-3 은 이미 쓴 키
            db.commit()
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["reissue_attempt"], 4)

        for tok in self.fake.tokens:
            self.assert_no_secret(tok)
        self.assert_no_secret(EMAIL_NORM)
        self.assertNotIn("smtp refused", "\n".join(self.log_lines))

    def test_invite_email_change_refused(self):
        rid = self.make_run()
        self.run_all(rid)
        status, body = self.call("POST", rid, "invite", {"email": "other@example.com"})
        self.assertEqual((status, body["code"]), (409, "invite_email_changed"))
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.fake.of("reissue"), [])

    def test_invite_errors(self):
        rid = self.make_run()
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[1]["code"], "company_required")
        self.call("POST", rid, "company", self.company_body())
        self.assertEqual(self.call("POST", rid, "invite", {"email": "not-an-email"})[0], 422)
        self.fake.error_code["invitation"] = (409, "provision.company_already_claimed")
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "provision.company_already_claimed"))
        self.assertIn("고객이 이미 가입함", body["message"])
        self.fake.error_code["invitation"] = (409, "invitations.already_pending")
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "invitations.already_pending"))
        # details.invitation_id 가 있어도 처음 보내는 주소면 앞 주소의 초대일 수 있다 — 재발급하지 않는다
        self.fake.error_code["invitation"] = (409, "invitations.already_pending", {"invitation_id": "v-other"})
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "invitations.already_pending"))
        self.assertEqual(self.fake.of("reissue"), [])
        self.fake.error_code["invitation"] = (404, "provision.not_found")
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "wealthreach_state_mismatch"))
        self.assertEqual(self.mails, [])
        # last_error 에는 hcms 코드(원래 provision.not_found 아님)와 한글 문구가 남는다
        link = self.call("GET", rid)[1]["data"]["link"]
        self.assertEqual(link["last_error"], "wealthreach_state_mismatch")
        self.assertTrue(link["last_error_message"])
        # 모두 확정 거부(4xx)였다 — 주소는 고정되지 않는다
        self.assertIsNone(self.link().invite_email_hash)

    def test_disabled(self):
        rid = self.make_run()
        with mock.patch.object(settings, "WEALTHREACH_PROVISION_ENABLED", False):
            for action, payload in (("company", self.company_body()), ("tracker", {}), ("invite", {"email": EMAIL}),
                                    ("diagnostics", {})):
                status, body = self.call("POST", rid, action, payload)
                self.assertEqual((status, body["code"]), (409, "wealthreach_disabled"), action)
            status, body = self.call("GET", rid)
            self.assertEqual(status, 200)
            self.assertEqual(body["data"]["enabled"], False)
        self.assertEqual(self.fake.requests, [])

    def test_dry_run_and_not_done(self):
        dry = self.make_run(dry_run=True)
        status, body = self.call("POST", dry, "company", self.company_body())
        self.assertEqual((status, body["code"]), (409, "dry_run_run"))
        self.assertIsNone(self.link())  # 자리 표시 행을 만들지 않는다
        self.assertTrue(self.call("GET", dry)[1]["data"]["dry_run"])
        running = self.make_run(status="running", site="run.hankyeul.com")
        self.assertEqual(self.call("POST", running, "company", self.company_body())[1]["code"], "run_not_done")
        pre = self.make_run(preflight=True, site="pre.hankyeul.com")
        self.assertEqual(self.call("POST", pre, "company", self.company_body())[1]["code"], "run_not_done")
        self.assertEqual(self.call("POST", str(uuid.uuid4()), "company", self.company_body())[0], 404)
        self.assertEqual(self.call("GET", "not-a-uuid")[0], 404)
        self.assertEqual(self.fake.requests, [])

    def test_secret_missing(self):
        rid = self.make_run()
        os.remove(self.secret_path)
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual((status, body["code"]), (503, "wealthreach_secret_missing"))
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.link().last_error, "wealthreach_secret_missing")
        self.assertEqual(self.call("GET", rid)[0], 200)

    def test_secret_world_readable_refused(self):
        rid = self.make_run()
        os.chmod(self.secret_path, 0o644)
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual((status, body["code"]), (503, "wealthreach_secret_missing"))
        self.assertEqual(self.fake.requests, [])
        self.assert_no_secret(self.secret.decode())
        self.assert_no_secret(self.secret_path)

    def test_wrong_secret_bad_signature(self):
        rid = self.make_run()
        with open(self.secret_path, "w") as f:
            f.write("other-secret-" * 4 + "\n")
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual((status, body["code"]), (502, "provision.bad_signature"))
        self.assertEqual(len(self.fake.of("company")), 1)

    def test_other_run_same_site_refused(self):
        """같은 사이트의 다른 run(재생성·다른 고객)은 앞 run 의 회사·스니펫·초대를 쓰지 못한다."""
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.call("POST", rid, "tracker", {})
        rid2 = self.make_run()
        status, body = self.call("GET", rid2)
        self.assertEqual(status, 200)
        self.assertIsNone(body["data"]["link"])
        self.assertEqual(body["data"]["other_run"], {"run_id": rid, "company_name": "온보딩테스트(주)",
                                                     "status": "tracker_issued"})
        self.assertNotIn("trk_", json.dumps(body))  # 앞 run 의 공개키·스니펫이 보이지 않는다
        n_requests = len(self.fake.requests)
        for action, payload in (("company", self.company_body(company_name="다른고객")), ("tracker", {}),
                                ("invite", {"email": "new@customer.kr"}), ("diagnostics", {})):
            status, body = self.call("POST", rid2, action, payload)
            self.assertEqual((status, body["code"]), (409, "wealthreach_link_other_run"), action)
            self.assertIn(rid, body["message"])
        self.assertEqual(len(self.fake.requests), n_requests)
        self.assertEqual(self.mails, [])
        # dry-run·preflight run 의 조회에도 연결이 보이지 않는다
        dry = self.make_run(dry_run=True)
        self.assertIsNone(self.call("GET", dry)[1]["data"]["link"])
        # 원래 run 은 그대로 된다
        self.assertEqual(self.call("GET", rid)[1]["data"]["link"]["run_id"], rid)
        self.assertIsNone(self.call("GET", rid)[1]["data"]["other_run"])

    def test_invite_url_must_be_https_allowed_host(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        for base in ("http://wealthreach.hankyeul.com/invite#t=", "https://evil.example/invite#t=",
                     "https://wealthreach.hankyeul.com.evil.example/invite#t=",
                     "https://user@wealthreach.hankyeul.com/invite#t=", "https://wealthreach.hankyeul.com:8443/invite#t=",
                     "https://wealthreach.hankyeul.com/other#t=", "https://wealthreach.hankyeul.com/invite?t="):
            self.fake.invite_base = base
            status, body = self.call("POST", rid, "invite", {"email": EMAIL})
            self.assertEqual((status, body["code"]), (502, "wealthreach_bad_response"), base)
            self.assertNotIn(self.fake.tokens[-1], body["message"])
        self.assertEqual(self.mails, [])
        self.assertEqual(self.link().last_error, "wealthreach_bad_response")
        # 설정 호스트면 보낸다(대소문자 무시)
        self.fake.invite_base = "https://WealthReach.Hankyeul.com/invite#t="
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.mails), 1)
        with mock.patch.object(settings, "WEALTHREACH_INVITE_HOSTS", "app.example.kr"):
            self.fake.invite_base = "https://wealthreach.hankyeul.com/invite#t="
            self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[1]["code"], "wealthreach_bad_response")
        for tok in self.fake.tokens:
            self.assert_no_secret(tok)

    def test_reissue_404_means_not_reissuable(self):
        """초대를 고객이 이미 수락한 뒤 '다시 보내기' → 3.7 404 → invite_not_reissuable(다시 불러와도 남는다)."""
        rid = self.make_run()
        self.run_all(rid)
        self.fake.error_code["reissue"] = (404, "provision.not_found")
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "invite_not_reissuable"))
        self.assertIn("이미 수락됐거나 취소됨", body["message"])
        self.assertEqual(len(self.mails), 1)
        # 다른 단계가 성공해도 오류 표시는 남는다
        self.assertEqual(self.call("POST", rid, "diagnostics", {})[0], 200)
        link = self.call("GET", rid)[1]["data"]["link"]
        self.assertEqual(link["last_error"], "invite_not_reissuable")
        self.assertIn("이미 수락됐거나 취소됨", link["last_error_message"])

    def test_company_values_locked_after_uncertain_attempt(self):
        rid = self.make_run()
        # WealthReach 가 회사를 만든 뒤 응답 유실 + 재시도도 모두 5xx → 결과 불확실
        self.fake.fail["company"] = [(503, True), (503, False), (503, False)]
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual(status, 502, body)
        link = self.call("GET", rid)[1]["data"]["link"]
        self.assertTrue(link["params"]["pending_retry"])
        self.assertEqual(link["params"]["company_name"], "온보딩테스트(주)")  # 화면이 이 값으로 채운다
        status, body = self.call("POST", rid, "company", self.company_body(company_type="agency"))
        self.assertEqual((status, body["code"]), (409, "company_params_locked"))
        self.assertEqual(len(self.fake.of("company")), 3)
        # 같은 값이면 다시 보내고 created:false 재생으로 처음 회사를 받는다
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["params"]["company_type"], "advertiser")
        self.assertNotIn("pending_retry", body["data"]["params"])
        first = self.fake.by_key[f"onb-{rid}-8-company"]["company_id"]
        self.assertEqual(body["data"]["external_ids"]["company_id"], first)

    def test_company_values_free_after_definitive_rejection(self):
        rid = self.make_run()
        self.fake.error_code["company"] = (422, "validation_error")
        self.assertEqual(self.call("POST", rid, "company", self.company_body(plan_code="nope"))[0], 502)
        del self.fake.error_code["company"]
        status, body = self.call("POST", rid, "company", self.company_body(plan_code="standard"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["params"]["plan_code"], "standard")

    def test_invite_email_fixed_before_uncertain_3_6(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.fake.fail["invitation"] = [(503, True), (503, False), (503, False)]  # 만들고 나서 계속 5xx
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 502, body)
        self.assertEqual(self.link().invite_email_hash, wl.email_hash(EMAIL_NORM))
        status, body = self.call("POST", rid, "invite", {"email": "other@example.com"})
        self.assertEqual((status, body["code"]), (409, "invite_email_changed"))
        # 같은 주소로 다시 보내면 3.6 재생(invite_url:null) → 3.7 로 새 링크
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["reissue_attempt"], 1)
        self.assertEqual(len(self.mails), 1)

    def test_invite_already_pending_details_id_reissued(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.fake.fail["invitation"] = [(503, True), (503, False), (503, False)]  # 만들고 나서 계속 5xx
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[0], 502)
        # 같은 주소 + 409 details.invitation_id(봉투 규약) → 그 ID 로 3.7 재발급
        self.fake.error_code["invitation"] = (409, "invitations.already_pending", {"invitation_id": "v-pending1"})
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.link().external_ids["invitation_id"], "v-pending1")
        self.assertEqual(len(self.fake.of("reissue")), 1)
        self.assertIn("/invitations/v-pending1/reissue", self.fake.of("reissue")[0]["path"])
        self.assertEqual(len(self.mails), 1)

    def test_error_details_only_allowed_keys(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.fake.fail["invitation"] = [(503, True), (503, False), (503, False)]
        self.call("POST", rid, "invite", {"email": EMAIL})
        # 형식이 틀린 ID(경로 문자)는 받지 않는다
        self.fake.error_code["invitation"] = (409, "invitations.already_pending", {"invitation_id": "../x"})
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "invitations.already_pending"))
        self.assertEqual(self.fake.of("reissue"), [])

    def test_no_retry_on_config_5xx(self):
        rid = self.make_run()
        for code in ("service_unavailable", "provision.disabled"):
            self.fake.requests.clear()
            self.fake.error_code["company"] = (503, code)
            status, body = self.call("POST", rid, "company", self.company_body())
            self.assertEqual((status, body["code"]), (502, code))
            self.assertEqual(len(self.fake.of("company")), 1, code)

    def test_oversize_snippet_rejected_not_truncated(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.fake.snippet_extra = "x" * wl.SNIPPET_MAX
        status, body = self.call("POST", rid, "tracker", {})
        self.assertEqual((status, body["code"]), (502, "wealthreach_bad_response"))
        self.assertFalse(self.link().external_ids.get("installation_id"))


class UnlinkTest(Base):
    """연결 해제 — hcms 기록만 분리(WealthReach 호출 없음), 관리자·step-up·사이트 이름 확인, 해제 뒤 재연결 (JOB-2026-10-24-025)."""

    def setUp(self):
        super().setUp()
        self.raw_responses = []

    def unlink_body(self, **kw):
        d = {"reason": "다른 고객 회사로 잘못 연결", "confirm_site": SITE, "password": STAFF_PW}
        d.update(kw)
        return d

    def rows(self):
        with self.Session() as db:
            return db.query(ServiceLink).filter(ServiceLink.site == SITE).order_by(ServiceLink.id).all()

    def test_unlink_then_status_not_linked_and_audit(self):
        rid = self.make_run()
        self.run_all(rid)
        n_requests = len(self.fake.requests)
        status, body = self.call("POST", rid, "unlink", self.unlink_body())
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.fake.requests), n_requests)  # WealthReach 를 부르지 않는다
        data = body["data"]
        self.assertIsNone(data["link"])
        self.assertIsNone(data["other_run"])
        self.assertEqual(set(data), {"enabled", "run_status", "dry_run", "preflight_only", "link", "other_run",
                                     "relink_company"})
        body = self.company_body()
        self.assertEqual(data["relink_company"], {k: body[k] for k in wl.COMPANY_KEYS})  # 재연결 때 ① 에 채울 값
        self.assertEqual(self.call("GET", rid)[1]["data"], data)  # 응답 = GET 상태 화면
        (row,) = self.rows()  # 지우지 않는다
        self.assertEqual(row.status, "unlinked")
        self.assertIsNone(row.active_site)
        self.assertEqual((row.unlinked_by, row.unlink_reason), (7, "다른 고객 회사로 잘못 연결"))
        self.assertIsNotNone(row.unlinked_at)
        self.assertTrue(row.external_ids["company_id"])  # 받은 id 는 기록으로 남는다
        with self.Session() as db:
            audit = db.query(StaffAuditLog).filter(StaffAuditLog.action == "wealthreach.unlink").one()
        self.assertEqual(audit.target, f"provision_run:{rid}")
        self.assertIn(SITE, audit.detail)
        self.assertIn("reason=다른 고객 회사로 잘못 연결", audit.detail)
        # 비밀번호·초대 링크·이메일은 어디에도 없다
        for needle in (STAFF_PW, self.fake.tokens[0], EMAIL_NORM):
            self.assert_no_secret(needle)
        # 다시 해제하면 연결 없음
        status, body = self.call("POST", rid, "unlink", self.unlink_body())
        self.assertEqual((status, body["code"]), (409, "not_linked"))
        # 다른 단계는 처음부터(① 회사 먼저)
        status, body = self.call("POST", rid, "tracker", {})
        self.assertEqual((status, body["code"]), (409, "company_required"))

    def test_works_when_disabled(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        with mock.patch.object(settings, "WEALTHREACH_PROVISION_ENABLED", False):
            status, body = self.call("POST", rid, "unlink", self.unlink_body())
        self.assertEqual(status, 200, body)
        self.assertFalse(body["data"]["enabled"])
        self.assertIsNone(body["data"]["link"])

    def test_non_admin_403(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        self.app.dependency_overrides[get_current_staff] = lambda: SimpleNamespace(
            id=8, is_superuser=0, previlege="2", is_active=True, password=STAFF_PW_HASH)
        status, _ = self.call("POST", rid, "unlink", self.unlink_body())
        self.assertEqual(status, 403)
        self.assertEqual(self.rows()[0].status, "company_created")

    def test_write_area_off_409(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        with mock.patch.object(settings, "MANAGED_WRITE_AREAS", ""):
            status, _ = self.call("POST", rid, "unlink", self.unlink_body())
        self.assertEqual(status, 409)
        self.assertEqual(self.rows()[0].status, "company_created")

    def test_wrong_password_403(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        status, body = self.call("POST", rid, "unlink", self.unlink_body(password="wrong-pw"))
        self.assertEqual((status, body["code"]), (403, "step_up_failed"))
        self.assertEqual(self.rows()[0].status, "company_created")
        self.assert_no_secret("wrong-pw")

    def test_failed_unlink_is_audited(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        reason = "감사에 남지 않을 사유"
        cases = [(self.unlink_body(password="wrong-pw", reason=reason), "step_up_failed"),
                 (self.unlink_body(confirm_site="other.hankyeul.com", reason=reason), "confirm_site_mismatch"),
                 (self.unlink_body(reason="a"), "invalid")]
        for body, code in cases:
            self.assertEqual(self.call("POST", rid, "unlink", body)[1]["code"], code)
        rid2 = self.make_run()
        self.assertEqual(self.call("POST", rid2, "unlink", self.unlink_body())[1]["code"], "wealthreach_link_other_run")
        self.call("POST", str(uuid.uuid4()), "unlink", self.unlink_body())  # 없는 run 은 남기지 않는다(_act 와 같다)
        with self.Session() as db:
            rows = (db.query(StaffAuditLog).filter(StaffAuditLog.action == "wealthreach.unlink.fail")
                    .order_by(StaffAuditLog.id).all())
        self.assertEqual([(r.target, r.detail) for r in rows],
                         [(f"provision_run:{rid}", "code=step_up_failed"),
                          (f"provision_run:{rid}", "code=confirm_site_mismatch"),
                          (f"provision_run:{rid}", "code=invalid"),
                          (f"provision_run:{rid2}", "code=wealthreach_link_other_run")])
        self.assertEqual(self.rows()[0].status, "company_created")
        self.assert_no_secret("wrong-pw")
        self.assert_no_secret(reason)

    def test_confirm_mismatch_and_reason_422(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        status, body = self.call("POST", rid, "unlink", self.unlink_body(confirm_site="other.hankyeul.com"))
        self.assertEqual((status, body["code"]), (422, "confirm_site_mismatch"))
        status, body = self.call("POST", rid, "unlink", self.unlink_body(confirm_site=""))
        self.assertEqual((status, body["code"]), (422, "confirm_site_mismatch"))
        for reason in ("", "a", " a ", "\n a \n", "x" * 201, "<b>사유</b>"):
            status, body = self.call("POST", rid, "unlink", self.unlink_body(reason=reason))
            self.assertEqual((status, body["code"]), (422, "invalid"), reason)
        status, body = self.call("POST", rid, "unlink", {"confirm_site": SITE, "password": STAFF_PW})
        self.assertEqual((status, body["code"]), (422, "invalid"))  # 사유 필수
        # 대소문자·앞뒤 공백은 같은 사이트로 본다, 사유의 줄바꿈은 한 칸으로
        status, body = self.call("POST", rid, "unlink", self.unlink_body(confirm_site=f"  {SITE.upper()} ",
                                                                         reason="잘못\n  연결"))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.rows()[0].unlink_reason, "잘못 연결")
        self.assertNotIn(STAFF_PW.encode(), b"".join(self.raw_responses))

    def test_other_run_and_unknown(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        rid2 = self.make_run()
        status, body = self.call("POST", rid2, "unlink", self.unlink_body())
        self.assertEqual((status, body["code"]), (409, "wealthreach_link_other_run"))
        self.assertEqual(self.rows()[0].status, "company_created")
        status, body = self.call("POST", str(uuid.uuid4()), "unlink", self.unlink_body())
        self.assertEqual((status, body["code"]), (404, "not_found"))

    def test_relink_same_run_and_other_run(self):
        rid = self.make_run()
        self.run_all(rid)
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[0], 200)  # 다시 보내기 = 13-reissue-1
        first = self.rows()[0]
        self.assertEqual(first.reissue_attempt, 1)
        self.assertEqual(self.call("POST", rid, "unlink", self.unlink_body())[0], 200)
        # 같은 run 으로 다시 연결 — 새 행이 생긴다. 키가 같아 WealthReach 는 앞 회사를 재생한다(문서화된 동작)
        status, body = self.call("POST", rid, "company", self.company_body())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["external_ids"]["company_id"], first.external_ids["company_id"])
        self.assertEqual(self.fake.of("company")[-1]["headers"]["idempotency-key"], f"onb-{rid}-8-company")
        rows = self.rows()
        self.assertEqual([r.status for r in rows], ["unlinked", "company_created"])
        self.assertEqual(rows[1].active_site, SITE)
        # 해제 뒤 초대 이메일 고정·재발급 번호를 이어 쓴다(3.6 재생은 처음 주소의 초대, 13-reissue-1 키 재사용 없음)
        self.call("POST", rid, "tracker", {})
        status, body = self.call("POST", rid, "invite", {"email": "other@customer.kr"})
        self.assertEqual((status, body["code"]), (409, "invite_email_changed"))
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        keys = [r["headers"]["idempotency-key"] for r in self.fake.of("reissue")]
        self.assertEqual(keys, [f"onb-{rid}-13-reissue-1", f"onb-{rid}-13-reissue-2"])
        # 해제 → 다른 run 이 같은 사이트를 새로 연결할 수 있다(새 키 = 새 회사)
        self.assertEqual(self.call("POST", rid, "unlink", self.unlink_body())[0], 200)
        rid2 = self.make_run()
        status, body = self.call("POST", rid2, "company", self.company_body(company_name="새고객"))
        self.assertEqual(status, 200, body)
        self.assertNotEqual(body["data"]["external_ids"]["company_id"], first.external_ids["company_id"])
        self.assertEqual(self.call("GET", rid)[1]["data"]["other_run"]["run_id"], rid2)
        self.assertEqual([r.status for r in self.rows()], ["unlinked", "unlinked", "company_created"])

    def test_relink_same_run_keeps_company_inputs(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body(company_type="agency"))
        first = self.rows()[0]
        self.assertEqual(self.call("POST", rid, "unlink", self.unlink_body())[0], 200)
        old = {k: first.params[k] for k in wl.COMPANY_KEYS}
        self.assertEqual(self.call("GET", rid)[1]["data"]["relink_company"], old)
        n_company = len(self.fake.of("company"))
        # 다른 회사 값 — 같은 키라 WealthReach 는 앞 회사를 재생한다 → 보내지 않고 409
        status, body = self.call("POST", rid, "company", self.company_body(company_name="B회사", company_type="advertiser"))
        self.assertEqual((status, body["code"]), (409, "company_params_locked"))
        self.assertIn("새 run", body["message"])
        self.assertEqual(len(self.fake.of("company")), n_company)
        data = self.call("GET", rid)[1]["data"]
        self.assertIsNone(data["relink_company"])  # 이제 새 행의 params 가 고정 값을 보여 준다
        self.assertEqual({k: data["link"]["params"][k] for k in wl.COMPANY_KEYS}, old)
        self.assertTrue(data["link"]["params"]["pending_retry"])
        # 앞 값 그대로면 재생 — 같은 회사, 기록도 앞 값
        status, body = self.call("POST", rid, "company", self.company_body(company_type="agency"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["external_ids"]["company_id"], first.external_ids["company_id"])
        self.assertEqual(body["data"]["params"], old)

    def test_relink_without_prior_company_is_free(self):
        rid = self.make_run()
        self.fake.error_code["company"] = (422, "validation_error")  # WealthReach 가 처리하지 않음(확정 실패)
        self.call("POST", rid, "company", self.company_body())
        self.fake.error_code.pop("company")
        self.assertEqual(self.call("POST", rid, "unlink", self.unlink_body())[0], 200)
        self.assertIsNone(self.call("GET", rid)[1]["data"]["relink_company"])
        status, body = self.call("POST", rid, "company", self.company_body(company_name="B회사"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["params"]["company_name"], "B회사")

    def test_active_unique_still_enforced(self):
        rid = self.make_run()
        self.call("POST", rid, "company", self.company_body())
        now = datetime.now()
        with self.Session() as db:
            db.add(ServiceLink(service="wealthreach", run_id=rid, site=SITE, status="pending", external_ids={},
                               params={}, created_at=now, updated_at=now))
            with self.assertRaises(Exception):
                db.commit()


class UnlinkModelTest(unittest.TestCase):
    MIG = os.path.join("alembic", "versions", "e2b4d6f8a0c3_service_link_unlink.py")

    @staticmethod
    def read(path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def load(self, path):
        spec = importlib.util.spec_from_file_location("mig_" + os.path.basename(path)[:-3], path)
        mig = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mig)
        return mig

    def test_alembic_single_head(self):
        versions = os.path.join("alembic", "versions")  # 테스트는 backend/ 에서 실행
        revs, parents = set(), set()
        for name in os.listdir(versions):
            if name.endswith(".py"):
                mig = self.load(os.path.join(versions, name))
                revs.add(mig.revision)
                down = mig.down_revision
                parents.update(down if isinstance(down, (tuple, list)) else ([down] if down else []))
        self.assertEqual(revs - parents, {"e2b4d6f8a0c3"})
        mig = self.load(self.MIG)
        self.assertEqual((mig.revision, mig.down_revision), ("e2b4d6f8a0c3", "d1a3c5e7f9b2"))

    def test_model_and_migration_columns_match(self):
        src = self.read(self.MIG)
        added = set(re.findall(r"op\.add_column\('service_link', sa\.Column\('(\w+)'", src))
        self.assertEqual(added, {"unlinked_at", "unlinked_by", "unlink_reason", "active_site"})
        base = self.read(os.path.join("alembic", "versions", "c9e1f3a5b7d2_add_service_link.py"))
        created = set(re.findall(r"sa\.Column\('(\w+)'", base))
        self.assertEqual(created | added, {c.name for c in ServiceLink.__table__.c})
        self.assertEqual(self.load(self.MIG).ACTIVE_SITE_EXPR, ServiceLink.__table__.c.active_site.computed.sqltext.text)
        self.assertIn("'uq_service_link_service_active_site', 'service_link', ['service', 'active_site']", src)
        self.assertIn("op.drop_constraint('uq_service_link_service_site'", src)
        ddl = str(CreateTable(ServiceLink.__table__).compile(dialect=mysql.dialect()))
        self.assertIn("GENERATED ALWAYS AS (CASE WHEN status <> 'unlinked' THEN site ELSE NULL END) STORED", ddl)
        self.assertIn("CONSTRAINT uq_service_link_service_active_site UNIQUE (service, active_site)", ddl)
        self.assertNotIn("uq_service_link_service_site", ddl)
        for col in ServiceLink.__table__.c:
            self.assertIsNone(re.search(r"pass|secret|token|invite_url|pw", col.name), col.name)


class InviteMailTest(unittest.TestCase):
    def test_real_mail_body(self):
        """메일 함수 자체(패치하지 않음) — 같은 이메일 안내·조직 만들기 금지·만료·링크 이스케이프."""
        url = 'https://x.example/invite#t=TOK123&q="'
        with mock.patch.object(email_service, "send_email_sync") as sender, self.assertNoLogs(level=logging.DEBUG):
            email_service.send_wealthreach_invite("a@b.co", "회사<주>", url, "2026-10-31 12:00 (한국 시간)")
        sender.assert_called_once()
        to, subject, html_body = sender.call_args.args
        self.assertEqual(to, ["a@b.co"])
        self.assertIn("WealthReach", subject)
        self.assertNotIn("TOK123", subject)
        self.assertIn('href="https://x.example/invite#t=TOK123&amp;q=&quot;"', html_body)
        self.assertIn("회원가입(조직 만들기)", html_body)
        self.assertIn("2026-10-31 12:00 (한국 시간)", html_body)
        self.assertIn("a@b.co", html_body)
        self.assertIn("회사&lt;주&gt;", html_body)
        self.assertNotIn("/open?to=", html_body)  # 토큰 링크는 /open 중계로 감싸지 않는다


class ClientTest(unittest.TestCase):
    def test_proxy_headers_rejected_by_fake(self):
        """가짜 서버가 프록시 헤더를 실제로 거부하는지(검사 자체의 검증)."""
        secret = b"s3cr3t"
        fake = FakeWealthreach(secret)
        try:
            import requests
            ts = str(int(time.time()))
            path = "/api/internal/provision/companies"
            body = b"{}"
            h = {"X-Hcms-Key-Id": KEY_ID, "X-Hcms-Timestamp": ts, "X-Hcms-Nonce": pysecrets.token_hex(16),
                 "X-Hcms-Signature": wc.sign(secret, ts, "POST", path, body), "Idempotency-Key": "k",
                 "X-Forwarded-For": "192.168.0.21", "Content-Type": "application/json"}
            s = requests.Session()
            s.trust_env = False
            r = s.post(fake.url + path, data=body, headers=h, timeout=5)
            self.assertEqual((r.status_code, r.json()["code"]), (403, "provision.ip_not_allowed"))
        finally:
            fake.close()

    def test_bad_envelope_and_trust_env(self):
        secret_dir = tempfile.TemporaryDirectory()
        p = os.path.join(secret_dir.name, "k")
        with open(p, "w") as f:
            f.write("k" * 40 + "\n")
        os.chmod(p, 0o600)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                raw = b"<html>oops</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""}):
                c = wc.WealthreachClient(base_url=f"http://127.0.0.1:{srv.server_address[1]}", key_id=KEY_ID,
                                         secret_file=p)
                with self.assertRaises(wc.WealthreachError) as cm:
                    c.request("GET", "/api/internal/provision/x")
            self.assertEqual(cm.exception.code, "wealthreach_bad_response")  # 프록시(포트 9)로 가지 않았다
            with self.assertRaises(ValueError):
                c.request("POST", "/api/internal/provision/x", {})
        finally:
            srv.shutdown()
            srv.server_close()
            secret_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
