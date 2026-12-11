# backend/tests/test_createsite_link.py
"""사이트 run → createsite 등록 — 직원 API 6단계, SSH 키 설치 run, setup_url 비노출 (incident-hub JOB-2026-10-24-031).

가짜 createsite(http.server, 스레드)가 createsite_spec §0 대로 헤더·서명·nonce·Idempotency-Key 를 검사하고
멱등 모드(required = 같은 키+같은 본문 재생·다른 본문 422, ignored = 키 없음, reissue = 같은 키 재호출 409)를 흉내 낸다.
"""
import base64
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

from app.api.endpoints.managed import site_run_createsite, site_run_wealthreach
from app.core.config import settings
from app.core.deps import get_current_staff
from app.db.session import get_db
from app.models.provision import ProvisionEvent, ProvisionRun
from app.models.service_link import ServiceLink
from app.models.staff_auth import StaffAuditLog
from app.services import createsite_link as cl
from app.services import email as email_service
from app.services import provision_runs as pr
from app.services import wealthreach_client as wc
from tests.test_provision_runs import asgi_call

KEY_ID = "createsite-v1"
EMAIL = "Owner.Test@Example.co.kr"
EMAIL_NORM = EMAIL.lower()
SITE = "test-onb4.hankyeul.com"
WEB2_FP = "SHA256:B7MT5qEdBBJ7S+/PO1psXmSh4aPVEnHgw4S/48w1h+E"
EXT_FP = "SHA256:" + "A" * 43
PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "forwarded", "x-real-ip")
NONCE_RE = re.compile(r"^[A-Za-z0-9._~-]{8,128}$")
IDEM_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# 엔드포인트별 멱등 모드(createsite internal_provision.py 와 같음)
MODES = {"sites": "required", "keypair": "required", "ssh-test": "ignored", "customers": "required",
         "members": "required", "invite": "reissue", "tracking": "required", "code-deploy": "required",
         "code-deploy-get": "ignored"}
RESULT = {"site": SITE, "user": "testonb4", "ssh_username": "testonb4", "ssh_deploy_path": "/home/testonb4",
          "server_ip": "192.168.0.12", "db_engine": "postgresql", "frontend_port": 9302, "backend_port": 9303}


def make_pubkey(site_id: str) -> tuple[str, str]:
    """createsite 와 같은 모양의 ed25519 공개키 한 줄과 OpenSSH 지문(테스트용 무작위 키)."""
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + os.urandom(32)
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} templatesite-deploy-{site_id}", fp


class FakeCreatesite:
    """요청 기록 + 실패 주입. fail[route] = [(status, commit_first), ...] 앞에서부터 하나씩 쓴다."""

    def __init__(self, secret: bytes):
        self.secret = secret
        self.requests: list[dict] = []
        self.nonces: set[str] = set()
        self.idem: dict[str, tuple[str, int, dict]] = {}  # 키 → (본문 sha256, 상태, 봉투) — 2xx 만
        self.fail: dict[str, list[tuple[int, bool]]] = {}
        self.error_code: dict[str, tuple[int, str]] = {}
        self.sites: dict[str, dict] = {}  # site_id → 값
        self.keys: dict[str, tuple[str, str]] = {}  # site_id → (공개키 줄, 지문)
        self.installed: set[str] = set()  # 테스트가 '설치됨'으로 표시한 site_id
        self.admins: dict[str, dict] = {}  # admin_id → {ref, email, must_set_password}
        self.members: set[tuple[str, str]] = set()
        self.tokens: list[str] = []
        self.host_fp = WEB2_FP
        self.bad_line = False
        self.setup_base = "https://createsite.hankyeul.com/password-setup#token="
        self.violations: list[str] = []
        self.deploys: dict[str, dict] = {}  # deploy_id → {site, status, ...} — 테스트가 status 를 바꾼다
        self.running_elsewhere: str | None = None  # 값이 있으면 POST code-deploy 가 409 deploy_running(그 id, "" = null)
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.handle(self, "GET")

            def do_POST(self):
                fake.handle(self, "POST")

            def do_PUT(self):
                fake.handle(self, "PUT")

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
            ("sites", "POST", r"^/api/internal/provision/sites$"),
            ("keypair", "POST", r"^/api/internal/provision/sites/[^/]+/ssh-keypair$"),
            ("ssh-test", "POST", r"^/api/internal/provision/sites/[^/]+/ssh-test$"),
            ("members", "POST", r"^/api/internal/provision/sites/[^/]+/members$"),
            ("tracking", "PUT", r"^/api/internal/provision/sites/[^/]+/tracking$"),
            ("code-deploy", "POST", r"^/api/internal/provision/sites/[^/]+/code-deploy$"),
            ("code-deploy-get", "GET", r"^/api/internal/provision/sites/[^/]+/code-deploy/[^/]+$"),
            ("customers", "POST", r"^/api/internal/provision/customers$"),
            ("invite", "POST", r"^/api/internal/provision/customers/[^/]+/invite$"),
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
            # hcms_provision.handle 검사 순서: 프록시 헤더 → 시각 → 서명 → nonce → 멱등키
            if any(p in headers for p in PROXY_HEADERS):
                return self._err(h, 403, "ip_not_allowed")
            if headers.get("x-hcms-key-id") != KEY_ID:
                return self._err(h, 401, "bad_signature")
            ts = headers.get("x-hcms-timestamp", "")
            if not ts.isdigit() or abs(int(ts) - time.time()) > 300:
                return self._err(h, 401, "stale_timestamp")
            base = f"{ts}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
            want = hmac.new(self.secret, base, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(want, headers.get("x-hcms-signature", "")):
                return self._err(h, 401, "bad_signature")
            nonce = headers.get("x-hcms-nonce", "")
            if not NONCE_RE.fullmatch(nonce):
                return self._err(h, 400, "validation_error")
            if nonce in self.nonces:
                return self._err(h, 409, "nonce_replay")
            self.nonces.add(nonce)
            route = self.route_of(method, path)
            if route is None:
                return self._err(h, 404, "not_found")
            mode = MODES[route]
            idem = headers.get("idempotency-key")
            body_hash = hashlib.sha256(body).hexdigest()
            if mode == "ignored":
                if idem is not None:
                    self.violations.append(f"{route}: Idempotency-Key 를 보냄")
            else:
                if not idem or not IDEM_RE.fullmatch(idem):
                    return self._err(h, 400, "validation_error")
                if idem in self.idem:
                    prev_hash, prev_status, prev_env = self.idem[idem]
                    if prev_hash != body_hash:
                        return self._err(h, 422, "idempotency_conflict")
                    if mode == "reissue":
                        return self._err(h, 409, "idempotency_reissue_required")
                    return self._send(h, prev_status, prev_env)
            if route in self.error_code:
                return self._err(h, *self.error_code[route])
            plan = self.fail.get(route) or []
            status_fail, commit_first = plan.pop(0) if plan else (None, False)
            if status_fail and not commit_first:
                return self._err(h, status_fail, "internal_error")
            payload = json.loads(body) if body else {}
            status, env = self.serve(route, path, payload)
            if env.get("ok") and mode != "ignored":
                cached = env if mode != "reissue" else {"ok": True, "data": {"reissue_marker": True}, "created": True}
                self.idem[idem] = (body_hash, status, cached)
            if status_fail:  # 처리는 했는데 응답이 깨짐(응답 유실 흉내)
                return self._err(h, status_fail, "internal_error")
            return self._send(h, status, env)

    def serve(self, route, path, p):
        seg = path.split("/")
        if route == "sites":
            for sid, s in self.sites.items():
                if s["hcms_ref"] == p["hcms_ref"]:
                    if s != p:
                        return 409, {"ok": False, "code": "conflict", "message": "x"}
                    return 200, {"ok": True, "created": False, "data": {"site_id": sid, "hcms_ref": s["hcms_ref"]}}
                if s["domain"] == p["domain"]:
                    return 409, {"ok": False, "code": "conflict", "message": "x"}
            sid = str(uuid.uuid4())
            self.sites[sid] = dict(p)
            return 201, {"ok": True, "created": True, "data": {"site_id": sid, "hcms_ref": p["hcms_ref"],
                                                                "sync_enabled": p["code_deploy"],
                                                                "code_deploy_enabled": p["code_deploy"]}}
        sid = seg[5] if len(seg) > 5 else None
        if route in ("keypair", "ssh-test", "members", "tracking", "code-deploy", "code-deploy-get") \
                and sid not in self.sites:
            return 404, {"ok": False, "code": "not_found", "message": "x"}
        if route == "keypair":
            line, fp = make_pubkey(sid)
            if self.bad_line:
                line = line.replace("templatesite-deploy-", "other-")
            self.keys[sid] = (line, fp)
            return 200, {"ok": True, "created": True, "data": {"public_key_line": line, "public_key_fingerprint": fp,
                                                                "marker": f"templatesite-deploy-{sid}"}}
        if route == "ssh-test":
            if sid not in self.installed:
                return 409, {"ok": False, "code": "conflict", "message": "x"}
            return 200, {"ok": True, "created": False,
                         "data": {"ok": True, "detail": "키 인증 성공", "host_fingerprint": self.host_fp}}
        if route == "customers":
            for aid, a in self.admins.items():
                if a["ref"] == p["hcms_customer_ref"]:
                    if a["email"] != p["email"]:
                        return 409, {"ok": False, "code": "conflict", "message": "x"}
                    return 200, {"ok": True, "created": False, "data": {
                        "admin_id": aid, "role": "customer", "must_set_password": a["must_set_password"]}}
            aid = str(uuid.uuid4())
            self.admins[aid] = {"ref": p["hcms_customer_ref"], "email": p["email"], "must_set_password": True}
            return 201, {"ok": True, "created": True,
                         "data": {"admin_id": aid, "role": "customer", "must_set_password": True}}
        if route == "members":
            created = (sid, p["admin_id"]) not in self.members
            self.members.add((sid, p["admin_id"]))
            return (201 if created else 200), {"ok": True, "created": created,
                                               "data": {"site_id": sid, "admin_id": p["admin_id"], "role": "owner"}}
        if route == "invite":
            aid = seg[5]
            a = self.admins.get(aid)
            if a is None:
                return 404, {"ok": False, "code": "not_found", "message": "x"}
            if not a["must_set_password"]:
                return 200, {"ok": True, "created": False,
                             "data": {"setup_url": None, "expires_at": None, "already_active": True}}
            tok = pysecrets.token_urlsafe(32)
            self.tokens.append(tok)
            return 200, {"ok": True, "created": True, "data": {
                "setup_url": self.setup_base + tok, "expires_at": "2026-10-27T23:00:00+09:00", "already_active": False}}
        if route == "code-deploy":
            if not self.sites[sid]["code_deploy"]:
                return 409, {"ok": False, "code": "code_deploy_disabled", "message": "x"}
            if self.running_elsewhere is not None:
                return 409, {"ok": False, "code": "deploy_running", "message": "x",
                             "details": {"deploy_id": self.running_elsewhere or None}}
            did = str(uuid.uuid4())
            self.deploys[did] = {"site": sid, "status": "queued", "sync_after": p["sync_after"]}
            return 202, {"ok": True, "created": True, "data": {"deploy_id": did, "status": "queued"}}
        if route == "code-deploy-get":
            d = self.deploys.get(seg[7])
            if d is None or d["site"] != sid:
                return 404, {"ok": False, "code": "not_found", "message": "x"}
            done = d["status"] in ("succeeded", "failed")
            return 200, {"ok": True, "created": False, "data": {
                "deploy_id": seg[7], "status": d["status"], "current_step": None if done else 3,
                "steps": [{"index": 0, "label": "프론트엔드 로컬 빌드", "status": "ok"},
                          {"index": 8, "label": "DB 마이그레이션 (alembic upgrade head)",
                           "status": "failed" if d["status"] == "failed" else "ok" if done else "pending"}],
                "started_at": "2026-10-28T02:39:00", "finished_at": "2026-10-28T02:40:36" if done else None,
                "error_code": "migrate_failed" if d["status"] == "failed" else None,
                "sync": {"done": d["status"] == "succeeded", "detail": "HTTP 200" if d["status"] == "succeeded" else None}}}
        # tracking
        site = self.sites[sid]
        site["tracker"] = p["wealthreach_tracker_key"]
        pushed = bool(p["push"]) and site["code_deploy"]
        detail = None if not p["push"] else ("HTTP 200" if pushed else "manual_install_required")
        return 200, {"ok": True, "created": False, "data": {"saved": True, "pushed": pushed, "push_detail": detail}}

    def of(self, route):
        return [r for r in self.requests if self.route_of(r["method"], r["path"]) == route]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.secret = pysecrets.token_hex(32).encode()
        self.secret_path = os.path.join(self.tmp.name, "createsite_provision_secret")
        with open(self.secret_path, "wb") as f:
            f.write(self.secret + b"\n")
        os.chmod(self.secret_path, 0o600)
        self.fake = FakeCreatesite(self.secret)

        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        ProvisionRun.metadata.create_all(self.engine, tables=[ProvisionRun.__table__, ProvisionEvent.__table__,
                                                              ServiceLink.__table__, StaffAuditLog.__table__])
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True)

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = FastAPI()
        self.app.include_router(site_run_createsite.router, prefix="/api/managed")
        self.app.include_router(site_run_wealthreach.router, prefix="/api/managed")
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff

        self.mails: list[tuple] = []
        self.mail_error: Exception | None = None

        def fake_mail(to_email, site_name, setup_url, expires_label):
            if self.mail_error is not None:
                raise self.mail_error
            self.mails.append((to_email, site_name, setup_url, expires_label))

        self.patches = [
            mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True),
            mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", True),  # ④·⑤ 흐름 검증용
            mock.patch.object(settings, "CREATESITE_PROVISION_URL", self.fake.url),
            mock.patch.object(settings, "CREATESITE_PROVISION_SECRET_FILE", self.secret_path),
            mock.patch.object(settings, "CREATESITE_PROVISION_KEY_ID", KEY_ID),
            mock.patch.object(settings, "ONBOARDING_ENABLED", True),
            mock.patch.object(settings, "ONBOARDING_DRY_RUN", False),
            mock.patch.object(settings, "MANAGED_WRITE_AREAS", "onboarding"),
            mock.patch.object(wc, "RETRY_BACKOFF_SECONDS", (0, 0)),
            mock.patch.object(email_service, "send_createsite_invite", fake_mail),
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
    def make_run(self, dry_run=False, status="done", mode="create", target="internal", site=SITE, preflight=False,
                 result=None, params=None):
        rid = str(uuid.uuid4())
        now = datetime.now()
        p = {"mode": mode, "target": target, "site": site, "user": "testonb4", "db_type": "postgresql",
             "dry_run": dry_run}
        p.update(params or {})
        with self.Session() as db:
            db.add(ProvisionRun(id=rid, mode=mode, target=target, site=site, status=status, preflight_only=preflight,
                                last_completed_step=9, params=p, result=dict(RESULT) if result is None else result,
                                onboarding_seq=3, created_by=7, created_at=now, updated_at=now))
            db.commit()
        return rid

    def call(self, method, run_id, action="", payload=None):
        path = f"/api/managed/site-runs/{run_id}/createsite" + (f"/{action}" if action else "")
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers, raw = asgi_call(self.app, method, path, body)
        self.raw_responses.append(raw)
        return status, json.loads(raw) if raw else None

    def link(self):
        with self.Session() as db:
            return db.query(ServiceLink).filter(ServiceLink.service == "createsite", ServiceLink.site == SITE).first()

    def pubkey_runs(self):
        with self.Session() as db:
            return db.query(ProvisionRun).filter(ProvisionRun.mode == "pubkey").order_by(ProvisionRun.created_at).all()

    def finish_pubkey(self, action="added", fp=None, dry_run=None):
        """러너 흉내: claim → step_start/step_end → done(§1 result 형식). 공개키 지문은 run params 의 값."""
        with self.Session() as db:
            run = pr.claim_next(db)
            self.assertIsNotNone(run)
            self.assertEqual(run.mode, "pubkey")
            p = run.params
            for seq, ev in enumerate([{"type": "step_start", "step": 0, "payload": {}},
                                      {"type": "step_end", "step": 0, "payload": {"ok": True}},
                                      {"type": "done", "step": 0, "payload": {"result": {
                                          "provision_run_id": run.id, "site": p["site"], "mode": "pubkey",
                                          "target": "internal", "user": p["user"], "parent_run_id": p["parent_run_id"],
                                          "action": action, "public_key_fingerprint": fp or p["public_key_fingerprint"],
                                          "dry_run": p["dry_run"] if dry_run is None else dry_run}}}], start=1):
                self.assertTrue(pr.apply_event(db, run.id, dict(ev, seq=seq)))
            db.commit()
            return run.id

    def add_wr_tracker(self, run_id, key="trk_" + "a1b2c3d4" * 4):
        now = datetime.now()
        with self.Session() as db:
            db.add(ServiceLink(service="wealthreach", run_id=run_id, site=SITE, status="tracker_issued",
                               external_ids={"public_key": key}, params={}, reissue_attempt=0, created_at=now,
                               updated_at=now))
            db.commit()
        return key

    def db_dump(self) -> str:
        with self.Session() as db:
            rows = [{c.name: getattr(r, c.name) for c in r.__table__.columns}
                    for model in (ServiceLink, StaffAuditLog, ProvisionRun, ProvisionEvent) for r in db.query(model).all()]
        return json.dumps(rows, default=str, ensure_ascii=False)

    def assert_no_secret(self, needle: str):
        self.assertNotIn(needle, self.db_dump())
        self.assertNotIn(needle, "\n".join(self.log_lines))
        for raw in self.raw_responses:
            self.assertNotIn(needle.encode(), raw)

    def through_ssh(self, rid):
        """① → ② → 설치 run 완료 → ③."""
        self.assertEqual(self.call("POST", rid, "register")[0], 200)
        self.assertEqual(self.call("POST", rid, "key")[0], 200)
        self.fake.installed.update(self.fake.sites)
        self.finish_pubkey()
        status, body = self.call("POST", rid, "ssh-test")
        self.assertEqual(status, 200, body)
        return body


class PubkeyLineTest(unittest.TestCase):
    def test_check_pubkey_line(self):
        sid = str(uuid.uuid4())
        line, fp = make_pubkey(sid)
        self.assertEqual(len(line.split(" ")[1]), 68)  # ed25519 공개키 base64 = 68자(채움 없음)
        self.assertEqual(cl.check_pubkey_line(line, sid), fp)
        bad = [
            line.replace(sid, str(uuid.uuid4())),  # 다른 사이트 uuid
            line.replace("ssh-ed25519 ", "ssh-rsa "),
            line + "\n",
            line.replace(" templatesite-deploy-", "  templatesite-deploy-"),
            line[:-1],
            line.split(" ")[0] + " " + line.split(" ")[1][:-2] + "== templatesite-deploy-" + sid,
            "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x21" + os.urandom(32))
            .decode()[:68] + " templatesite-deploy-" + sid,
            None, 123,
        ]
        for b in bad:
            with self.assertRaises(ValueError, msg=repr(b)):
                cl.check_pubkey_line(b, sid)

    def test_customer_ref_and_mask(self):
        ref = cl.customer_ref(EMAIL_NORM)
        self.assertRegex(ref, r"^hcms-email-[0-9a-f]{24}$")
        self.assertEqual(ref, cl.customer_ref(EMAIL_NORM))
        self.assertEqual(cl.mask_email(EMAIL_NORM), "o***@example.co.kr")

    def test_pubkey_step_label(self):
        run = ProvisionRun(id=str(uuid.uuid4()), mode="pubkey", target="internal", site=SITE, preflight_only=False)
        self.assertEqual(pr.step_labels(run), [{"step": 0, "label": "SSH 키 설치"}])


class FlowTest(Base):
    def test_happy_path(self):
        rid = self.make_run()
        status, body = self.call("GET", rid)
        self.assertEqual(status, 200)
        self.assertEqual((body["data"]["enabled"], body["data"]["link"], body["data"]["wealthreach_tracker"]),
                         (True, None, False))

        # ① 사이트 등록
        status, body = self.call("POST", rid, "register")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], "site_registered")
        site_id = body["data"]["external_ids"]["site_id"]
        req = self.fake.of("sites")[0]
        self.assertEqual(req["headers"]["idempotency-key"], f"onb-{rid}-5-site")
        self.assertEqual(json.loads(req["body"]), {
            "hcms_ref": rid, "name": SITE, "domain": SITE, "server_ip": "192.168.0.12", "server_port": 9303,
            "frontend_port": 9302, "ssh_username": "testonb4", "ssh_port": 22, "ssh_deploy_path": "/home/testonb4",
            "db_type": "postgresql", "host_fingerprint": WEB2_FP, "host_key_type": "ssh-ed25519", "code_deploy": True})
        self.assertEqual(req["body"], wc.body_bytes(json.loads(req["body"])))
        # 다시 눌러도 createsite 를 다시 부르지 않는다
        self.assertEqual(self.call("POST", rid, "register")[0], 200)
        self.assertEqual(len(self.fake.of("sites")), 1)

        # ② 키 발급 → 설치 run(queued)
        status, body = self.call("POST", rid, "key")
        self.assertEqual(status, 200, body)
        data = body["data"]
        self.assertEqual(data["status"], "key_issued")
        self.assertFalse(data["key_installed"])
        line, fp = self.fake.keys[site_id]
        self.assertEqual((data["external_ids"]["public_key_line"], data["external_ids"]["public_key_fingerprint"]),
                         (line, fp))
        self.assertEqual(self.fake.of("keypair")[0]["headers"]["idempotency-key"], f"onb-{rid}-6-keypair")
        runs = self.pubkey_runs()
        self.assertEqual(len(runs), 1)
        k = runs[0]
        self.assertEqual((k.mode, k.target, k.site, k.status, k.preflight_only, k.onboarding_seq),
                         ("pubkey", "internal", SITE, "queued", False, 3))
        self.assertEqual(k.params, {"mode": "pubkey", "target": "internal", "site": SITE, "user": "testonb4",
                                    "parent_run_id": rid, "public_key_line": line, "public_key_fingerprint": fp,
                                    "dry_run": False})
        self.assertEqual(data["pubkey_run"]["id"], k.id)
        self.assertEqual(data["pubkey_run"]["status"], "queued")
        # 진행 중이면 다시 눌러도 같은 run
        status, body = self.call("POST", rid, "key")
        self.assertEqual((status, body["data"]["pubkey_run"]["id"]), (200, k.id))
        self.assertEqual(len(self.pubkey_runs()), 1)
        self.assertEqual(len(self.fake.of("keypair")), 1)
        # 러너 next 가 보는 params 그대로(runner_view)
        self.assertEqual(pr.runner_view(k)["run"]["params"]["public_key_line"], line)

        # ③ 설치 전 SSH 확인은 거부
        status, body = self.call("POST", rid, "ssh-test")
        self.assertEqual((status, body["code"]), (409, "key_required"))
        self.assertEqual(self.fake.of("ssh-test"), [])

        # 러너가 설치를 끝냄 → 조회에서 key_installed
        self.fake.installed.add(site_id)
        self.finish_pubkey(action="added")
        status, body = self.call("GET", rid)
        self.assertEqual(body["data"]["link"]["status"], "key_installed")
        self.assertTrue(body["data"]["link"]["key_installed"])
        self.assertEqual(body["data"]["link"]["pubkey_run"]["action"], "added")

        status, body = self.call("POST", rid, "ssh-test")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], "ssh_ok")
        self.assertEqual(body["data"]["external_ids"]["last_host_fingerprint"], WEB2_FP)
        st = self.fake.of("ssh-test")[0]
        self.assertNotIn("idempotency-key", st["headers"])
        self.assertEqual(st["body"], b"{}")

        # ④ 고객 계정
        status, body = self.call("POST", rid, "customer", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        ids = body["data"]["external_ids"]
        self.assertEqual(body["data"]["status"], "customer_linked")
        self.assertEqual(ids["customer_email_masked"], "o***@example.co.kr")
        self.assertTrue(ids["member_linked"])
        creq = self.fake.of("customers")[0]
        self.assertEqual(creq["headers"]["idempotency-key"], f"onb-{rid}-7-customer")
        self.assertEqual(json.loads(creq["body"]), {"hcms_customer_ref": cl.customer_ref(EMAIL_NORM), "email": EMAIL_NORM})
        mreq = self.fake.of("members")[0]
        self.assertEqual(mreq["headers"]["idempotency-key"], f"onb-{rid}-7-member")
        self.assertEqual(json.loads(mreq["body"]), {"admin_id": ids["admin_id"], "role": "owner"})

        # ⑤ 비밀번호 설정 메일
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], "invited")
        self.assertEqual(body["data"]["reissue_attempt"], 1)
        self.assertEqual(self.fake.of("invite")[0]["headers"]["idempotency-key"], f"onb-{rid}-7-invite-1")
        self.assertEqual(json.loads(self.fake.of("invite")[0]["body"]), {"expires_hours": 72})
        self.assertEqual(len(self.mails), 1)
        to, site_name, url, label = self.mails[0]
        self.assertEqual((to, site_name, label), (EMAIL_NORM, SITE, "2026-10-27 23:00 (한국 시간)"))
        self.assertIn(self.fake.tokens[0], url)
        self.assertIsNotNone(body["data"]["external_ids"]["invite_sent_at"])

        # ⑥ 트래커 반영 — 같은 run 의 WealthReach 트래커 키
        tracker = self.add_wr_tracker(rid)
        self.assertTrue(self.call("GET", rid)[1]["data"]["wealthreach_tracker"])
        status, body = self.call("POST", rid, "tracking", {"push": True})
        self.assertEqual(status, 200, body)
        ids = body["data"]["external_ids"]
        self.assertEqual((ids["tracking_saved"], ids["tracking_pushed"], ids["tracking_push_detail"]),
                         (True, True, "HTTP 200"))
        treq = self.fake.of("tracking")[0]
        self.assertEqual(treq["method"], "PUT")
        h12 = hashlib.sha256(tracker.encode()).hexdigest()[:12]
        self.assertEqual(treq["headers"]["idempotency-key"], f"onb-{rid}-10-tracking-{h12}")
        self.assertEqual(json.loads(treq["body"]), {"wealthreach_tracker_key": tracker, "push": True})

        for r in self.fake.requests:
            for p in PROXY_HEADERS:
                self.assertNotIn(p, r["headers"])
            self.assertEqual(r["headers"]["x-hcms-key-id"], KEY_ID)
        self.assertEqual(len(self.fake.nonces), len(self.fake.requests))
        self.assertEqual(self.fake.violations, [])

        with self.Session() as db:
            actions = [a.action for a in db.query(StaffAuditLog).order_by(StaffAuditLog.id)]
        self.assertEqual(actions, ["createsite.register", "createsite.register", "createsite.key", "createsite.key",
                                   "createsite.ssh_test.fail", "createsite.ssh_test", "createsite.customer",
                                   "createsite.invite", "createsite.tracking"])
        link = self.link()
        self.assertEqual(link.invite_email_hash, cl.email_hash(EMAIL_NORM))
        logs = "\n".join(self.log_lines)
        self.assertIn("createsite POST /api/internal/provision/sites -> 201 ok", logs)  # 수집이 실제로 된다
        # hcms_customer_ref 는 키 없는 해시(추측한 주소로 맞춰 볼 수 있다)라 createsite 요청 본문에만 있고 DB·응답에는 없다
        for needle in (self.fake.tokens[0], "password-setup", "#token=", EMAIL_NORM, EMAIL, self.secret.decode(),
                       cl.customer_ref(EMAIL_NORM)):
            self.assert_no_secret(needle)

    def test_customer_accounts_off_by_default(self):
        # 2026-10-25 결정: 고객 개인 계정은 발급하지 않는다 — createsite 를 부르지 않고 409
        rid = self.make_run()
        with mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", False):
            self.assertEqual(self.call("POST", rid, "register", {})[0], 200)
            for action in ("customer", "invite"):
                status, body = self.call("POST", rid, action, {"email": EMAIL})
                self.assertEqual((status, body["code"]), (409, "customer_accounts_disabled"), action)
            self.assertEqual(self.fake.of("customers"), [])
            self.assertEqual(self.fake.of("invite"), [])
            self.assertIs(self.call("GET", rid)[1]["data"]["customer_accounts"], False)

    def test_disabled_and_ineligible_runs(self):
        rid = self.make_run()
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", False):
            for action, payload in (("register", None), ("key", None), ("ssh-test", None),
                                    ("customer", {"email": EMAIL}), ("invite", {"email": EMAIL}), ("tracking", {})):
                status, body = self.call("POST", rid, action, payload if payload is not None else {})
                self.assertEqual((status, body["code"]), (409, "createsite_disabled"), action)
            status, body = self.call("GET", rid)
            self.assertEqual((status, body["data"]["enabled"]), (200, False))
        dry = self.make_run(dry_run=True, site="dry.hankyeul.com")
        self.assertEqual(self.call("POST", dry, "register")[1]["code"], "dry_run_run")
        running = self.make_run(status="running", site="running.hankyeul.com")
        self.assertEqual(self.call("POST", running, "register")[1]["code"], "run_not_done")
        pre = self.make_run(preflight=True, site="pre.hankyeul.com", target="external")
        self.assertEqual(self.call("POST", pre, "register")[1]["code"], "run_not_done")
        pk = self.make_run(mode="pubkey", site="pk.hankyeul.com")
        status, body = self.call("POST", pk, "register")
        self.assertEqual((status, body["code"]), (409, "run_not_site"))
        # WealthReach 도 pubkey run 은 대상이 아니다
        with mock.patch.object(settings, "WEALTHREACH_PROVISION_ENABLED", True):
            status, raw_h, raw = asgi_call(self.app, "POST", f"/api/managed/site-runs/{pk}/wealthreach/tracker", b"{}")
        self.assertEqual((status, json.loads(raw)["code"]), (409, "run_not_site"))
        self.assertEqual(self.call("GET", "not-a-uuid")[0], 404)
        self.assertEqual(self.fake.requests, [])

    def test_register_result_checks(self):
        r = dict(RESULT, db_engine="none")
        rid = self.make_run(result=r)
        self.assertEqual(self.call("POST", rid, "register")[1]["code"], "db_none")
        for bad in ({"backend_port": 9302}, {"ssh_deploy_path": "/srv/x"}, {"server_ip": "10.0.0.5"},
                    {"frontend_port": "9302"}, {"ssh_username": "Bad"}):
            rid = self.make_run(result=dict(RESULT, **bad), site=f"b{uuid.uuid4().hex[:6]}.hankyeul.com")
            status, body = self.call("POST", rid, "register")
            self.assertEqual((status, body["code"]), (409, "run_result_invalid"), bad)
        self.assertEqual(self.fake.requests, [])
        # import run = code_deploy false, mariadb → mysql
        rid = self.make_run(mode="import", result=dict(RESULT, db_engine="MariaDB"), site="imp.hankyeul.com")
        self.assertEqual(self.call("POST", rid, "register")[0], 200)
        sent = json.loads(self.fake.of("sites")[0]["body"])
        self.assertEqual((sent["code_deploy"], sent["db_type"]), (False, "mysql"))
        # Vite 스택(JOB-2026-12-08-009): 등록은 되고 코드 배포만 끈다. 기본 스택 create run 은 그대로 true
        for stack in ("vite-axum", "vite-spring", "vite-fastapi", "vite-gin"):
            rid = self.make_run(params={"stack": stack}, site=f"{stack}.hankyeul.com")
            self.assertEqual(self.call("POST", rid, "register")[0], 200, stack)
            self.assertIs(json.loads(self.fake.of("sites")[-1]["body"])["code_deploy"], False, stack)
        rid = self.make_run(site="plain.hankyeul.com")
        self.assertEqual(self.call("POST", rid, "register")[0], 200)
        self.assertIs(json.loads(self.fake.of("sites")[-1]["body"])["code_deploy"], True)

    def test_external_site(self):
        ext = {"ip": "203.0.113.10", "port": 2222, "user": "ubuntu"}
        res = dict(RESULT, server_ip="203.0.113.10")
        rid = self.make_run(target="external", result=res, params={"host_fingerprint": EXT_FP, "ext": ext})
        status, body = self.call("POST", rid, "register")
        self.assertEqual((status, body["code"]), (409, "host_key_type_unknown"))
        self.assertIn("host key 형식 미확인", body["message"])
        rid = self.make_run(target="external", result=dict(res, host_key_type="ssh-ed25519"),
                            params={"host_fingerprint": EXT_FP, "ext": ext}, site="ext2.hankyeul.com")
        status, body = self.call("POST", rid, "register")
        self.assertEqual(status, 200, body)
        sent = json.loads(self.fake.of("sites")[0]["body"])
        self.assertEqual((sent["host_fingerprint"], sent["ssh_port"], sent["server_ip"]), (EXT_FP, 2222, "203.0.113.10"))
        status, body = self.call("POST", rid, "key")
        self.assertEqual((status, body["code"]), (409, "external_key_unsupported"))
        self.assertIn("직접 입력한 외부 서버는 키 등록을 지원하지 않습니다", body["message"])
        self.assertEqual(self.fake.of("keypair"), [])
        self.assertEqual(self.pubkey_runs(), [])

    def test_external_known_server_key_run(self):
        # 맥미니가 아는 외부 서버(alias)면 키 발급 + 외부 설치 run(JOB-2026-11-05-023)
        ext = {"alias": "dc", "ip": "211.233.206.72", "port": 22, "user": "root"}
        res = dict(RESULT, server_ip="211.233.206.72", host_key_type="ssh-ed25519")
        rid = self.make_run(target="external", result=res, params={"host_fingerprint": EXT_FP, "ext": ext},
                            site="mkt.hanosai.com")
        self.assertEqual(self.call("POST", rid, "register")[0], 200)
        status, body = self.call("POST", rid, "key")
        self.assertEqual(status, 200, body)
        runs = self.pubkey_runs()
        self.assertEqual(len(runs), 1)
        k = runs[0]
        self.assertEqual((k.mode, k.target, k.site, k.status), ("pubkey", "external", "mkt.hanosai.com", "queued"))
        self.assertEqual(k.params["ext"], ext)
        self.assertEqual(k.params["host_fingerprint"], EXT_FP)
        self.assertEqual(k.params["target"], "external")
        self.assertEqual(pr.runner_view(k)["run"]["params"]["ext"], ext)
        # 알 수 없는 alias(표에 없음)·지문 없는 run 은 거부
        for i, p in enumerate(({"host_fingerprint": EXT_FP, "ext": dict(ext, alias="zz")}, {"ext": ext})):
            rid2 = self.make_run(target="external", result=res, params=p, site=f"mk{i}.hanosai.com")
            from app.services import createsite_link as cl
            with self.Session() as db:
                self.assertIsNone(cl.external_key_server(db.get(ProvisionRun, rid2)))

    def test_bad_pubkey_line_not_stored(self):
        rid = self.make_run()
        self.call("POST", rid, "register")
        self.fake.bad_line = True
        status, body = self.call("POST", rid, "key")
        self.assertEqual((status, body["code"]), (502, "pubkey_line_invalid"))
        self.assertEqual(self.pubkey_runs(), [])
        ids = self.link().external_ids
        self.assertIsNone(ids.get("public_key_line"))
        self.assertEqual(self.link().last_error, "pubkey_line_invalid")

    def test_conflict_other_ref_and_other_run(self):
        # createsite 에 같은 도메인을 다른 hcms_ref 가 이미 등록함
        self.fake.sites[str(uuid.uuid4())] = {"hcms_ref": "other-ref", "domain": SITE}
        rid = self.make_run()
        status, body = self.call("POST", rid, "register")
        self.assertEqual((status, body["code"]), (409, "conflict"))
        self.assertEqual(self.link().last_error, "conflict")
        self.assertEqual(self.link().status, "error")
        with self.Session() as db:
            fail = db.query(StaffAuditLog).filter(StaffAuditLog.action == "createsite.register.fail").one()
            self.assertEqual(fail.detail, "code=conflict")
        # 같은 사이트의 다른 run 은 이 연결을 쓰지 못한다
        self.fake.sites.clear()
        self.assertEqual(self.call("POST", rid, "register")[0], 200)
        other = self.make_run(status="done")
        with self.Session() as db:
            db.get(ProvisionRun, other).created_at = datetime.now()
            db.commit()
        status, body = self.call("POST", other, "register")
        self.assertEqual((status, body["code"]), (409, "createsite_link_other_run"))
        view = self.call("GET", other)[1]["data"]
        self.assertIsNone(view["link"])
        self.assertEqual(view["other_run"]["run_id"], rid)

    def test_retry_after_lost_response_replays(self):
        rid = self.make_run()
        self.fake.fail["sites"] = [(500, True)]  # 처리했는데 응답이 깨짐 → 같은 키로 다시 → 재생
        status, body = self.call("POST", rid, "register")
        self.assertEqual(status, 200, body)
        keys = [r["headers"]["idempotency-key"] for r in self.fake.of("sites")]
        self.assertEqual(keys, [f"onb-{rid}-5-site"] * 2)
        self.assertEqual(len(self.fake.sites), 1)
        self.fake.error_code["keypair"] = (503, "disabled")  # 다시 보내도 같은 5xx — 한 번만
        status, body = self.call("POST", rid, "key")
        self.assertEqual((status, body["code"]), (502, "disabled"))
        self.assertEqual(len(self.fake.of("keypair")), 1)

    def test_pubkey_run_states(self):
        rid = self.make_run()
        self.call("POST", rid, "register")
        self.call("POST", rid, "key")
        first = self.pubkey_runs()[0].id
        # 실패한 설치 run → 다시 누르면 새 run(같은 공개키, keypair 는 다시 부르지 않음)
        with self.Session() as db:
            db.get(ProvisionRun, first).status = "error"
            db.commit()
        status, body = self.call("POST", rid, "key")
        self.assertEqual(status, 200, body)
        runs = self.pubkey_runs()
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1].params["public_key_line"], runs[0].params["public_key_line"])
        self.assertEqual(len(self.fake.of("keypair")), 1)
        # dry-run 으로 끝난 설치는 '설치됨'이 아니다
        self.finish_pubkey(dry_run=True)
        self.assertFalse(self.call("GET", rid)[1]["data"]["link"]["key_installed"])
        # 다른 지문 결과도 아니다
        self.call("POST", rid, "key")
        self.finish_pubkey(fp="SHA256:" + "B" * 43)
        self.assertFalse(self.call("GET", rid)[1]["data"]["link"]["key_installed"])
        # 진행 중인 다른(재생성) run 이 있으면 설치 run 을 만들지 않는다
        blocker = str(uuid.uuid4())
        with self.Session() as db:
            now = datetime.now()
            db.add(ProvisionRun(id=blocker, mode="create", target="internal", site=SITE, status="queued",
                                preflight_only=False, last_completed_step=-1, params={}, created_at=now, updated_at=now))
            db.commit()
        status, body = self.call("POST", rid, "key")
        self.assertEqual((status, body["code"]), (409, "run_active"))
        self.assertEqual(len(self.pubkey_runs()), 3)
        # 사이트 생성 기능이 꺼져 있으면 설치 run 을 만들 수 없다(공개키는 남는다)
        with self.Session() as db:
            db.query(ProvisionRun).filter(ProvisionRun.id == blocker).delete()
            db.commit()
        with mock.patch.object(settings, "ONBOARDING_ENABLED", False):
            status, body = self.call("POST", rid, "key")
        self.assertEqual((status, body["code"]), (409, "disabled"))
        self.assertTrue(self.link().external_ids.get("public_key_line"))

    def test_ssh_test_errors(self):
        rid = self.make_run()
        self.call("POST", rid, "register")
        self.call("POST", rid, "key")
        self.finish_pubkey()
        # createsite 에는 아직 키가 없음(409 conflict)
        status, body = self.call("POST", rid, "ssh-test")
        self.assertEqual((status, body["code"]), (409, "ssh_key_not_registered"))
        self.fake.installed.update(self.fake.sites)
        self.fake.host_fp = "SHA256:" + "C" * 43
        status, body = self.call("POST", rid, "ssh-test")
        self.assertEqual((status, body["code"]), (409, "host_key_mismatch"))
        link = self.link()
        self.assertEqual((link.last_error, link.external_ids.get("ssh_ok_at")), ("host_key_mismatch", None))
        self.fake.host_fp = WEB2_FP
        self.fake.error_code["ssh-test"] = (502, "ssh_failed")
        status, body = self.call("POST", rid, "ssh-test")
        self.assertEqual((status, body["code"]), (502, "ssh_failed"))
        self.assertEqual(len(self.fake.of("ssh-test")), 3)  # ssh_failed 는 다시 보내지 않는다(앞 2번 + 이번 1번)
        del self.fake.error_code["ssh-test"]
        self.assertEqual(self.call("POST", rid, "ssh-test")[0], 200)

    def test_customer_email_rules(self):
        rid = self.make_run()
        self.through_ssh(rid)
        self.fake.error_code["customers"] = (409, "email_in_use_by_staff")
        status, body = self.call("POST", rid, "customer", {"email": "staff@hankyeul.com"})
        self.assertEqual((status, body["code"]), (409, "email_in_use_by_staff"))
        self.assertIsNone(self.link().invite_email_hash)  # 처리되지 않았다(4xx) — 다른 주소로 고쳐 보내도 된다
        del self.fake.error_code["customers"]
        self.fake.fail["customers"] = [(500, False), (500, False), (500, False)]  # 결과 불확실 → 주소 고정
        status, body = self.call("POST", rid, "customer", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (502, "internal_error"))
        status, body = self.call("POST", rid, "customer", {"email": "other@example.com"})
        self.assertEqual((status, body["code"]), (409, "customer_email_changed"))
        self.assertEqual(self.call("POST", rid, "customer", {"email": "bad"})[0], 422)
        self.fake.fail["members"] = [(500, False)] * 3  # 계정은 됐는데 소속 실패 → 다음엔 소속만
        status, body = self.call("POST", rid, "customer", {"email": EMAIL})
        self.assertEqual(status, 502)
        self.assertTrue(self.link().external_ids.get("admin_id"))
        n_customers = len(self.fake.of("customers"))
        self.assertEqual(self.call("POST", rid, "customer", {"email": EMAIL})[0], 200)
        self.assertEqual(len(self.fake.of("customers")), n_customers)
        self.assertEqual(len(self.fake.admins), 1)
        # ⑤ 는 ④ 와 같은 주소만
        status, body = self.call("POST", rid, "invite", {"email": "other@example.com"})
        self.assertEqual((status, body["code"]), (409, "customer_email_changed"))
        self.assertEqual(self.fake.of("invite"), [])

    def test_invite_reissue_and_url_checks(self):
        rid = self.make_run()
        self.through_ssh(rid)
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (409, "customer_required"))
        self.call("POST", rid, "customer", {"email": EMAIL})
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[0], 200)
        self.assertEqual(self.call("POST", rid, "invite", {"email": EMAIL})[0], 200)  # 다시 보내기 = 새 키
        keys = [r["headers"]["idempotency-key"] for r in self.fake.of("invite")]
        self.assertEqual(keys, [f"onb-{rid}-7-invite-1", f"onb-{rid}-7-invite-2"])
        # 시도 번호가 되돌아가 같은 키를 쓰면(reissue 409) 번호를 올려 다시 보낸다
        with self.Session() as db:
            row = db.query(ServiceLink).filter(ServiceLink.service == "createsite").one()
            row.reissue_attempt = 1
            db.commit()
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["reissue_attempt"], 3)
        self.assertEqual([r["headers"]["idempotency-key"] for r in self.fake.of("invite")][2:],
                         [f"onb-{rid}-7-invite-2", f"onb-{rid}-7-invite-3"])
        self.assertEqual(len(self.mails), 3)
        # 허용 호스트가 아닌 링크는 메일로 보내지 않는다
        for base in ("http://createsite.hankyeul.com/password-setup#token=", "https://evil.example.com/password-setup#token=",
                     "https://createsite.hankyeul.com/login#token=", "https://createsite.hankyeul.com:8443/password-setup#token="):
            self.fake.setup_base = base
            status, body = self.call("POST", rid, "invite", {"email": EMAIL})
            self.assertEqual((status, body["code"]), (502, "createsite_bad_response"), base)
        self.assertEqual(len(self.mails), 3)
        # 메일 실패 → 다음에 새 링크
        self.fake.setup_base = "https://createsite.hankyeul.com/password-setup#token="
        self.mail_error = RuntimeError(f"smtp refused {EMAIL_NORM}")
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual((status, body["code"]), (502, "invite_mail_failed"))
        with self.Session() as db:
            fail = db.query(StaffAuditLog).filter(StaffAuditLog.action == "createsite.invite.fail") \
                .order_by(StaffAuditLog.id.desc()).first()
            self.assertEqual(fail.detail, "code=invite_mail_failed attempt=8")
        for tok in self.fake.tokens:
            self.assert_no_secret(tok)
        self.assert_no_secret(EMAIL_NORM)
        # 고객이 이미 비밀번호를 정했으면 메일 없이 끝
        self.mail_error = None
        for a in self.fake.admins.values():
            a["must_set_password"] = False
        n = len(self.mails)
        status, body = self.call("POST", rid, "invite", {"email": EMAIL})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["data"]["external_ids"]["invite_already_active"])
        self.assertEqual(len(self.mails), n)

    def test_tracking(self):
        rid = self.make_run()
        self.call("POST", rid, "register")
        status, body = self.call("POST", rid, "tracking", {})
        self.assertEqual((status, body["code"]), (409, "tracker_required"))
        self.assertIn("WealthReach 트래커를 먼저 발급하세요", body["message"])
        # 다른 run 의 WealthReach 트래커는 쓰지 않는다
        self.add_wr_tracker(str(uuid.uuid4()))
        self.assertEqual(self.call("POST", rid, "tracking", {})[1]["code"], "tracker_required")
        with self.Session() as db:
            db.query(ServiceLink).filter(ServiceLink.service == "wealthreach").delete()
            db.commit()
        tracker = self.add_wr_tracker(rid)
        self.assertEqual(self.call("POST", rid, "tracking", {})[0], 200)
        self.assertEqual(self.call("POST", rid, "tracking", {"push": True})[0], 200)  # 다시 반영 = 새 키
        h12 = hashlib.sha256(tracker.encode()).hexdigest()[:12]
        self.assertEqual([r["headers"]["idempotency-key"] for r in self.fake.of("tracking")],
                         [f"onb-{rid}-10-tracking-{h12}", f"onb-{rid}-10-tracking-{h12}-2"])
        self.assertTrue(self.link().external_ids["tracking_pushed"])
        self.assertEqual(self.fake.violations, [])

    def test_code_deploy(self):
        rid = self.make_run()
        self.call("POST", rid, "register")
        status, body = self.call("POST", rid, "code-deploy")
        self.assertEqual((status, body["code"]), (409, "ssh_required"))  # ③ SSH 확인 전
        self.assertEqual(self.fake.of("code-deploy"), [])
        self.call("POST", rid, "key")
        self.fake.installed.update(self.fake.sites)
        self.finish_pubkey()
        self.call("POST", rid, "ssh-test")

        status, body = self.call("POST", rid, "code-deploy")
        self.assertEqual(status, 200, body)
        ids = body["data"]["external_ids"]
        did = ids["code_deploy_id"]
        self.assertEqual((ids["code_deploy_status"], ids["code_deploy_attempt"]), ("queued", 1))
        req = self.fake.of("code-deploy")[0]
        self.assertEqual((req["headers"]["idempotency-key"], json.loads(req["body"])),
                         (f"onb-{rid}-cd-1", {"sync_after": True}))
        # 진행 중에 다시 눌러도 새로 시작하지 않는다(상태만 읽는다)
        self.fake.deploys[did]["status"] = "running"
        self.assertEqual(self.call("POST", rid, "code-deploy")[0], 200)
        self.assertEqual(len(self.fake.of("code-deploy")), 1)
        ids = self.link().external_ids
        self.assertEqual((ids["code_deploy_status"], ids["code_deploy_current_step"]), ("running", 3))

        # 조회가 상태를 다시 읽고, 끝난 순간 한 번만 감사 로그를 남긴다
        self.fake.deploys[did]["status"] = "succeeded"
        status, body = self.call("GET", rid)
        cd = body["data"]["link"]["external_ids"]
        self.assertEqual((cd["code_deploy_status"], cd["code_deploy_sync"], cd["code_deploy_current_step"]),
                         ("succeeded", "HTTP 200", None))
        self.assertEqual([s["status"] for s in cd["code_deploy_steps"]], ["ok", "ok"])
        gets = len(self.fake.of("code-deploy-get"))
        self.call("GET", rid)
        self.assertEqual(len(self.fake.of("code-deploy-get")), gets)  # 끝난 배포는 다시 부르지 않는다
        with self.Session() as db:
            actions = [a.action for a in db.query(StaffAuditLog).order_by(StaffAuditLog.id)]
        self.assertEqual(actions.count("createsite.code_deploy.finish"), 1)

        # 다시 배포 = 새 키, 실패 코드는 고정 코드만 남는다
        status, body = self.call("POST", rid, "code-deploy")
        did2 = body["data"]["external_ids"]["code_deploy_id"]
        self.assertNotEqual(did2, did)
        self.assertEqual(self.fake.of("code-deploy")[-1]["headers"]["idempotency-key"], f"onb-{rid}-cd-2")
        self.fake.deploys[did2]["status"] = "failed"
        cd = self.call("GET", rid)[1]["data"]["link"]["external_ids"]
        self.assertEqual((cd["code_deploy_status"], cd["code_deploy_error"], cd["code_deploy_sync"]),
                         ("failed", "migrate_failed", None))
        self.assertEqual(self.fake.violations, [])

    def test_code_deploy_running_elsewhere(self):
        rid = self.make_run()
        self.through_ssh(rid)
        other = str(uuid.uuid4())
        self.fake.deploys[other] = {"site": next(iter(self.fake.sites)), "status": "running"}
        self.fake.running_elsewhere = other  # 직원 화면에서 시작한 배포 — 그 배포를 따라간다
        status, body = self.call("POST", rid, "code-deploy")
        ids = body["data"]["external_ids"]
        self.assertEqual((status, ids["code_deploy_id"], ids["code_deploy_status"]), (200, other, "queued"))
        self.assertEqual(self.call("GET", rid)[1]["data"]["link"]["external_ids"]["code_deploy_status"], "running")
        # 잠금만 잡혀 있고 id 가 없으면(트래커 반영 중) 거부
        self.fake.deploys[other]["status"] = "succeeded"
        self.call("GET", rid)
        self.fake.running_elsewhere = ""
        status, body = self.call("POST", rid, "code-deploy")
        self.assertEqual((status, body["code"]), (409, "deploy_running"))

    def test_import_code_deploy_disabled(self):
        rid = self.make_run(mode="import")
        self.through_ssh(rid)
        status, body = self.call("POST", rid, "code-deploy")
        self.assertEqual((status, body["code"]), (409, "code_deploy_disabled"))
        self.assertEqual(self.fake.of("code-deploy"), [])

    def test_import_tracking_manual(self):
        rid = self.make_run(mode="import")
        self.call("POST", rid, "register")
        self.add_wr_tracker(rid)
        status, body = self.call("POST", rid, "tracking", {})
        ids = body["data"]["external_ids"]
        self.assertEqual((status, ids["tracking_saved"], ids["tracking_pushed"], ids["tracking_push_detail"]),
                         (200, True, False, "manual_install_required"))

    def test_secret_file_errors(self):
        rid = self.make_run()
        os.chmod(self.secret_path, 0o644)
        status, body = self.call("POST", rid, "register")
        self.assertEqual((status, body["code"]), (503, "createsite_secret_missing"))
        self.assertEqual(self.fake.requests, [])
        with self.assertRaises(wc.WealthreachError) as cm:
            wc.read_secret(self.secret_path, "CREATESITE_PROVISION_SECRET_FILE", "createsite")
        self.assertIn("CREATESITE_PROVISION_SECRET_FILE", cm.exception.message)
        self.assertNotIn(self.tmp.name, cm.exception.message)
        os.chmod(self.secret_path, 0o600)
        with mock.patch.object(settings, "CREATESITE_PROVISION_URL", "http://127.0.0.1:9"):
            status, body = self.call("POST", rid, "register")
        self.assertEqual((status, body["code"]), (502, "createsite_unreachable"))


if __name__ == "__main__":
    unittest.main()
