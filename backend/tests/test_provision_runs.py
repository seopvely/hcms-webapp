# backend/tests/test_provision_runs.py
"""고객 사이트 생성 run — 직원 API·러너 API·암호화·SSE (incident-hub JOB-2026-10-24-014).

httpx 가 없는 환경이라 TestClient 대신 작은 ASGI 호출기를 쓴다. DB 는 메모리 sqlite(StaticPool).
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets as pysecrets
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.endpoints import internal_provision
from app.api.endpoints.managed import site_runs
from app.core.config import settings
from app.core.deps import get_current_staff
from app.db.session import get_db
from app.models.provision import ProvisionEvent, ProvisionNonce, ProvisionRun
from app.models.staff_auth import StaffAuditLog
from app.services import provision_crypto
from app.services import provision_runs as pr

MAC_MINI = ("192.168.0.9", 50000)
WEB1 = ("192.168.0.11", 50000)
LOGIN_PW = "Sup3r-Secret-LoginPW!x"
SUDO_PW = "Sudo-Very-Secret-7788"
DB_PW = "DbPass-Hidden-4242"


def asgi_call(app, method, path, body=b"", headers=None, client=MAC_MINI):
    """ASGI 앱 1회 호출 → (status, headers dict, body bytes)."""
    if "?" in path:
        path, query = path.split("?", 1)
    else:
        query = ""
    hdrs = {"host": "testserver", **(headers or {})}
    if body:
        hdrs.setdefault("content-type", "application/json")
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs.items()], "client": client,
        "server": ("testserver", 80),
    }
    sent = {"status": None, "headers": {}, "body": b""}

    async def run():
        pending = [{"type": "http.request", "body": body, "more_body": False}]
        never = asyncio.Event()

        async def receive():
            if pending:
                return pending.pop(0)
            await never.wait()

        async def send(msg):
            if msg["type"] == "http.response.start":
                sent["status"] = msg["status"]
                sent["headers"] = {k.decode().lower(): v.decode() for k, v in msg.get("headers", [])}
            elif msg["type"] == "http.response.body":
                sent["body"] += msg.get("body", b"")

        await app(scope, receive, send)

    asyncio.run(run())
    return sent["status"], sent["headers"], sent["body"]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.pub_path = os.path.join(cls.tmp.name, "runner.pub")
        with open(cls.pub_path, "wb") as f:
            f.write(cls.private_key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        cls.hmac_key = pysecrets.token_hex(32).encode()
        cls.key_path = os.path.join(cls.tmp.name, "hmac.txt")
        with open(cls.key_path, "wb") as f:
            f.write(cls.hmac_key + b"\n")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        tables = [ProvisionRun.__table__, ProvisionEvent.__table__, ProvisionNonce.__table__, StaffAuditLog.__table__]
        ProvisionRun.metadata.create_all(self.engine, tables=tables)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True)

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = FastAPI()
        self.app.include_router(internal_provision.router, prefix="/api")
        self.app.include_router(site_runs.router, prefix="/api/managed")
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff

        self.patches = [
            mock.patch.object(settings, "ONBOARDING_ENABLED", True),
            mock.patch.object(settings, "ONBOARDING_DRY_RUN", True),
            mock.patch.object(settings, "MANAGED_WRITE_AREAS", "onboarding"),
            mock.patch.object(settings, "ONBOARDING_RUNNER_KEY_FILE", self.key_path),
            mock.patch.object(settings, "ONBOARDING_RUNNER_PUBKEY_FILE", self.pub_path),
            mock.patch.object(settings, "ONBOARDING_RUNNER_ALLOWED_IPS", "192.168.0.9"),
            mock.patch.object(settings, "ONBOARDING_TRUSTED_PROXIES", "192.168.0.11,127.0.0.1"),
            mock.patch.object(settings, "INTERNAL_API_KEY", "internal-key-for-test"),
            mock.patch.object(site_runs, "stream_session_factory", self.Session),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.engine.dispose()

    # ── 호출 도우미 ──
    def staff_call(self, method, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers, raw = asgi_call(self.app, method, "/api/managed/site-runs" + path, body)
        return status, (json.loads(raw) if raw and headers.get("content-type", "").startswith("application/json") else raw)

    def signed_headers(self, method, path, body=b"", key=None, ts=None, nonce=None):
        ts = str(int(time.time()) if ts is None else ts)
        nonce = nonce or pysecrets.token_hex(16)
        base = f"{ts}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
        sig = hmac.new(key or self.hmac_key, base, hashlib.sha256).hexdigest()
        return {"X-Hcms-Key-Id": "runner-v1", "X-Hcms-Timestamp": ts, "X-Hcms-Nonce": nonce, "X-Hcms-Signature": sig}

    def runner_call(self, method, path, payload=None, client=MAC_MINI, extra_headers=None, **sign_kw):
        full = "/api/internal/provision-runs" + path
        body = json.dumps(payload).encode() if payload is not None else b""
        headers = self.signed_headers(method, full, body, **sign_kw)
        headers.update(extra_headers or {})
        status, h, raw = asgi_call(self.app, method, full, body, headers, client=client)
        return status, (json.loads(raw) if raw else None)

    def event(self, run_id, seq, type_, step=0, payload=None):
        return self.runner_call("POST", f"/{run_id}/events", {"seq": seq, "type": type_, "step": step, "payload": payload or {}})

    def internal_body(self, **kw):
        d = {"mode": "create", "target": "internal", "site": "test-onb.hankyeul.com", "user": "testonb",
             "db_type": "postgresql", "dns_mode": "skip", "tls_www": False}
        d.update(kw)
        return d

    def external_body(self, **kw):
        d = self.internal_body(target="external", ext={"ip": "203.0.113.10", "port": 22, "user": "ubuntu"},
                               ext_db={"host": "127.0.0.1", "port": 5432, "name": "shopdb", "user": "shop"},
                               secrets={"ext_login_pass": LOGIN_PW, "ext_sudo_pass": SUDO_PW, "ext_db_pass": DB_PW})
        d.update(kw)
        return d

    def create_internal(self, **kw):
        status, body = self.staff_call("POST", "", self.internal_body(**kw))
        self.assertEqual(status, 200, body)
        return body["data"]["run_id"]

    def run_row(self, run_id):
        with self.Session() as db:
            return db.get(ProvisionRun, run_id)

    def decrypt(self, blob):
        env = json.loads(base64.b64decode(blob))
        self.assertEqual(env["v"], 1)
        key = self.private_key.decrypt(base64.b64decode(env["k"]), padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        return json.loads(AESGCM(key).decrypt(base64.b64decode(env["n"]), base64.b64decode(env["c"]), None))

    def pass_preflight(self, body, extra=None):
        status, resp = self.staff_call("POST", "/preflight", body)
        self.assertEqual(status, 200, resp)
        pre_id = resp["data"]["run_id"]
        status, nxt = self.runner_call("GET", "/next")
        self.assertEqual(nxt["data"]["run"]["id"], pre_id)
        self.assertTrue(nxt["data"]["run"]["preflight_only"])
        result = {"host_fingerprint": "SHA256:abcDEF123", **(extra or {})}
        self.assertEqual(self.event(pre_id, 1, "done", 0, {"result": result})[0], 200)
        return pre_id


class RunnerAuthTest(Base):
    def test_hmac_ok_empty_queue_204(self):
        status, body = self.runner_call("GET", "/next")
        self.assertEqual(status, 204)

    def test_wrong_key_401(self):
        status, body = self.runner_call("GET", "/next", key=b"x" * 64)
        self.assertEqual((status, body["code"]), (401, "unauthorized"))

    def test_internal_api_key_alone_401(self):
        status, h, raw = asgi_call(self.app, "GET", "/api/internal/provision-runs/next",
                                   headers={"X-Internal-Key": "internal-key-for-test"})
        self.assertEqual(status, 401)
        self.assertFalse(json.loads(raw)["ok"])

    def test_timestamp_skew_401(self):
        status, body = self.runner_call("GET", "/next", ts=int(time.time()) - 600)
        self.assertEqual(status, 401)
        status, body = self.runner_call("GET", "/next", ts=int(time.time()) + 600)
        self.assertEqual(status, 401)

    def test_nonce_reuse_409(self):
        nonce = pysecrets.token_hex(16)
        self.assertEqual(self.runner_call("GET", "/next", nonce=nonce)[0], 204)
        status, body = self.runner_call("GET", "/next", nonce=nonce)
        self.assertEqual((status, body["code"]), (409, "nonce_reused"))

    def test_old_nonce_purged(self):
        with self.Session() as db:
            db.add(ProvisionNonce(key_id="runner-v1", nonce="a" * 32, created_at=datetime.now() - timedelta(minutes=11)))
            db.commit()
        self.runner_call("GET", "/next")
        with self.Session() as db:
            self.assertIsNone(db.get(ProvisionNonce, ("runner-v1", "a" * 32)))

    def test_disallowed_ip_403(self):
        status, body = self.runner_call("GET", "/next", client=("192.168.0.50", 1))
        self.assertEqual((status, body["code"]), (403, "forbidden_source"))

    def test_x_real_ip_trusted_only_from_proxy(self):
        ok = self.runner_call("GET", "/next", client=WEB1, extra_headers={"X-Real-IP": "192.168.0.9"})
        self.assertEqual(ok[0], 204)
        spoof = self.runner_call("GET", "/next", client=("192.168.0.50", 1), extra_headers={"X-Real-IP": "192.168.0.9"})
        self.assertEqual(spoof[0], 403)
        outside = self.runner_call("GET", "/next", client=WEB1, extra_headers={"X-Real-IP": "198.51.100.4"})
        self.assertEqual(outside[0], 403)

    def test_signature_covers_body_and_query(self):
        run_id = self.create_internal()
        full = f"/api/internal/provision-runs/{run_id}/events"
        body = json.dumps({"seq": 1, "type": "step_start", "step": 0, "payload": {}}).encode()
        headers = self.signed_headers("POST", full, body)
        tampered = body.replace(b'"step": 0', b'"step": 1')
        status, _, _ = asgi_call(self.app, "POST", full, tampered, headers)
        self.assertEqual(status, 401)
        headers = self.signed_headers("GET", "/api/internal/provision-runs/next")
        status, _, _ = asgi_call(self.app, "GET", "/api/internal/provision-runs/next?x=1", b"", headers)
        self.assertEqual(status, 401)

    def test_disabled(self):
        with mock.patch.object(settings, "ONBOARDING_ENABLED", False):
            status, body = self.runner_call("GET", "/next")
            self.assertEqual((status, body["code"]), (503, "disabled"))
            status, body = self.staff_call("POST", "", self.internal_body())
            self.assertEqual((status, body["code"]), (409, "disabled"))
            status, body = self.staff_call("POST", "/preflight", self.external_body())
            self.assertEqual((status, body["code"]), (409, "disabled"))

    def test_missing_key_file_503(self):
        with mock.patch.object(settings, "ONBOARDING_RUNNER_KEY_FILE", os.path.join(self.tmp.name, "nope")):
            status, body = self.runner_call("GET", "/next")
            self.assertEqual((status, body["code"]), (503, "key_unavailable"))

    def test_unknown_run_404(self):
        status, body = self.runner_call("GET", "/00000000-0000-4000-8000-000000000000/answer")
        self.assertEqual(status, 404)
        status, body = self.runner_call("GET", "/not-a-uuid/answer")
        self.assertEqual(status, 404)


class RunnerFlowTest(Base):
    def test_next_picks_queued_then_marks_running(self):
        first = self.create_internal(site="a-one.hankyeul.com")
        second = self.create_internal(site="b-two.hankyeul.com")
        status, body = self.runner_call("GET", "/next")
        self.assertEqual(status, 200)
        run = body["data"]["run"]
        self.assertEqual((run["id"], run["status"], run["last_completed_step"]), (first, "running", -1))
        self.assertTrue(run["params"]["dry_run"])
        self.assertIsNone(body["data"]["secret_blob"])
        self.assertIsNotNone(self.run_row(first).claimed_at)
        self.assertEqual(self.runner_call("GET", "/next")[1]["data"]["run"]["id"], second)
        self.assertEqual(self.runner_call("GET", "/next")[0], 204)

    def test_stale_running_repicked_after_30_min(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        self.assertEqual(self.runner_call("GET", "/next")[0], 204)
        with self.Session() as db:
            db.get(ProvisionRun, run_id).claimed_at = datetime.now() - timedelta(minutes=31)
            db.commit()
        status, body = self.runner_call("GET", "/next")
        self.assertEqual((status, body["data"]["run"]["id"]), (200, run_id))

    def test_event_refreshes_claimed_at(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        with self.Session() as db:
            db.get(ProvisionRun, run_id).claimed_at = datetime.now() - timedelta(minutes=29)
            db.commit()
        self.event(run_id, 1, "step_start", 3)
        self.assertGreater(self.run_row(run_id).claimed_at, datetime.now() - timedelta(minutes=1))

    def test_events_idempotent_and_step_progress(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        self.assertEqual(self.event(run_id, 1, "step_start", 0)[0], 200)
        self.assertEqual(self.event(run_id, 2, "step_end", 0, {"ok": True})[0], 200)
        self.assertEqual(self.event(run_id, 2, "step_end", 5, {"ok": True})[0], 200)  # 같은 seq → 무시
        self.assertEqual(self.event(run_id, 3, "step_end", 1, {"ok": False})[0], 200)
        self.assertEqual(self.event(run_id, 4, "output", 1, {"tail": "x" * 5000 + "END"})[0], 200)
        row = self.run_row(run_id)
        self.assertEqual(row.last_completed_step, 0)
        self.assertEqual(len(row.pending_output), 4000)
        self.assertTrue(row.pending_output.endswith("END"))
        with self.Session() as db:
            self.assertEqual(db.query(ProvisionEvent).filter(ProvisionEvent.run_id == run_id).count(), 4)

    def test_event_validation(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        self.assertEqual(self.event(run_id, 1, "bogus", 0)[0], 422)
        self.assertEqual(self.event(run_id, 1, "input_required", 0, {"question": "q", "options": [], "answer_rule": None})[0], 422)
        self.assertEqual(self.event(run_id, 1, "input_required", 0, {"question": "q", "options": ["a"], "answer_rule": "regex"})[0], 422)
        self.assertEqual(self.event(run_id, 1, "output", 0, {"blob": ["y" * 3000] * 10})[0], 413)

    def test_input_required_continue_answer(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        # 기다리는 상태가 아니면 409
        status, body = self.staff_call("POST", f"/{run_id}/continue", {"answer": "8101"})
        self.assertEqual((status, body["code"]), (409, "not_waiting"))
        q = {"question": "포트를 고르세요", "options": ["8101", "8102"], "answer_rule": "port", "answer_flag": "--port"}
        self.assertEqual(self.event(run_id, 1, "input_required", 1, q)[0], 200)
        row = self.run_row(run_id)
        self.assertEqual((row.status, row.pending_step, row.pending_answer_rule), ("waiting", 1, "port"))
        status, body = self.staff_call("GET", f"/{run_id}")
        self.assertEqual(body["data"]["pending_options"], ["8101", "8102"])
        for bad in ["7999", "10001", "81o1", "8101; ls", "8101\n"]:
            status, body = self.staff_call("POST", f"/{run_id}/continue", {"answer": bad})
            self.assertEqual((status, body["code"]), (422, "answer_invalid"), bad)
        status, body = self.staff_call("POST", f"/{run_id}/continue", {"answer": "9050"})  # 규칙 통과
        self.assertEqual(status, 200)
        self.assertEqual(self.runner_call("GET", f"/{run_id}/answer")[1]["data"], {"answer": "9050"})
        status, body = self.runner_call("GET", "/next")
        self.assertEqual((body["data"]["run"]["status"], body["data"]["run"]["pending_answer"]), ("running", "9050"))

    def test_answer_clears_question_card(self):
        """답변을 받으면 질문·보기·규칙은 지운다(질문 카드가 남지 않게). 러너가 쓰는 pending_step·pending_answer 는 남긴다."""
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        q = {"question": "포트를 고르세요", "options": ["8101", "8102"], "answer_rule": "port", "answer_flag": "--port"}
        self.assertEqual(self.event(run_id, 1, "input_required", 2, q)[0], 200)
        self.assertEqual(self.staff_call("POST", f"/{run_id}/continue", {"answer": "8102"})[0], 200)
        status, body = self.staff_call("GET", f"/{run_id}")
        d = body["data"]
        self.assertEqual(d["status"], "answered")
        self.assertIsNone(d["pending_question"])
        self.assertEqual(d["pending_options"], [])
        self.assertIsNone(d["pending_answer_rule"])
        self.assertEqual((d["pending_step"], d["pending_answer"]), (2, "8102"))
        status, body = self.runner_call("GET", "/next")
        self.assertEqual((body["data"]["run"]["pending_step"], body["data"]["run"]["pending_answer"]), (2, "8102"))
        self.assertEqual(self.runner_call("GET", f"/{run_id}/answer")[1]["data"], {"answer": "8102"})
        # 다음 step_start 에도 질문은 다시 살아나지 않는다
        self.assertEqual(self.event(run_id, 2, "step_start", 2)[0], 200)
        row = self.run_row(run_id)
        self.assertIsNone(row.pending_question)
        self.assertEqual((row.status, row.pending_answer), ("running", "8102"))

    def test_continue_option_without_rule(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        q = {"question": "DB 를 덮어쓸까요?", "options": ["yes", "no"], "answer_rule": None, "answer_flag": "--overwrite"}
        self.event(run_id, 1, "input_required", 3, q)
        self.assertEqual(self.staff_call("POST", f"/{run_id}/continue", {"answer": "maybe"})[0], 422)
        self.assertEqual(self.staff_call("POST", f"/{run_id}/continue", {"answer": "no"})[0], 200)
        self.assertEqual(self.run_row(run_id).status, "answered")
        self.assertEqual(self.staff_call("POST", f"/{run_id}/continue", {"answer": "no"})[0], 409)

    def test_answer_rules(self):
        cases = {"user": ("abc123", "Abc"), "site": ("new.example.com", "bad_site"), "domain_label": ("my-app", "my.app"),
                 "port": ("8000", "80")}
        for rule, (good, bad) in cases.items():
            run = ProvisionRun(pending_options=[], pending_answer_rule=rule)
            self.assertEqual(pr.validate_answer(run, good), good)
            with self.assertRaises(pr.ProvisionError):
                pr.validate_answer(run, bad)

    def test_answer_timeout(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        self.event(run_id, 1, "input_required", 1, {"question": "q", "options": ["a"], "answer_rule": None})
        with self.Session() as db:
            db.get(ProvisionRun, run_id).updated_at = datetime.now() - timedelta(hours=25)
            db.commit()
        self.runner_call("GET", "/next")
        row = self.run_row(run_id)
        self.assertEqual((row.status, row.error_code), ("error", "answer_timeout"))

    def test_done_and_error(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        self.event(run_id, 1, "done", 9, {"result": {"frontend_port": 8101, "backend_port": 8102}})
        row = self.run_row(run_id)
        self.assertEqual((row.status, row.result["backend_port"]), ("done", 8102))
        status, body = self.event(run_id, 2, "output", 9, {"tail": "late"})
        self.assertEqual((status, body["code"]), (409, "already_finished"))
        self.assertEqual(self.event(run_id, 1, "done", 9, {"result": {}})[0], 200)  # 재전송은 무시
        other = self.create_internal(site="err.hankyeul.com")
        self.runner_call("GET", "/next")
        self.event(other, 1, "error", 3, {"code": "step_timeout", "message": "600s"})
        self.assertEqual(self.run_row(other).error_code, "step_timeout")
        # error 가 된 run 에 늦게 온 이벤트는 상태를 바꾸지 못한다(좀비 러너)
        status, body = self.event(other, 2, "done", 3, {"result": {}})
        self.assertEqual((status, body["code"]), (409, "not_running"))
        self.assertEqual(self.run_row(other).status, "error")
        third = self.create_internal(site="err3.hankyeul.com")
        self.runner_call("GET", "/next")
        self.event(third, 1, "error", 3, {"code": "Bad Code!", "message": ""})
        self.assertEqual(self.run_row(third).error_code, "runner_error")

    def test_events_only_for_running(self):
        run_id = self.create_internal()
        # queued(러너가 아직 안 가져감) → 409 not_running
        status, body = self.event(run_id, 1, "step_start", 0)
        self.assertEqual((status, body["code"]), (409, "not_running"))
        self.runner_call("GET", "/next")
        self.event(run_id, 1, "input_required", 1, {"question": "q", "options": ["a"], "answer_rule": None})
        status, body = self.event(run_id, 2, "step_end", 1, {"ok": True})  # waiting 에 늦은 이벤트
        self.assertEqual((status, body["code"]), (409, "not_running"))
        self.assertEqual(self.run_row(run_id).last_completed_step, -1)

    def test_runner_question_payloads_accepted(self):
        """러너가 실제로 보내는 질문 payload(answer_flag "" · "--fport/--bport")."""
        payloads = [
            {"question": "배정 포트 확인: frontend 9081, backend 9082 (web2)", "options": ["confirm", "abort"],
             "answer_rule": None, "answer_flag": ""},
            {"question": "포트 한도 초과", "options": ["abort"], "answer_rule": "port", "answer_flag": "--fport/--bport"},
            {"question": "필수 도구 없음", "options": ["install_and_retry", "abort"], "answer_rule": None, "answer_flag": ""},
            {"question": "계정 있음", "options": ["use", "abort"], "answer_rule": "user", "answer_flag": "--on-exists"},
            {"question": "flag 없음", "options": ["retry", "abort"], "answer_rule": None},
        ]
        for i, q in enumerate(payloads):
            run_id = self.create_internal(site=f"q{i}.hankyeul.com")
            self.runner_call("GET", "/next")
            status, body = self.event(run_id, 1, "input_required", 1, q)
            self.assertEqual(status, 200, (q, body))
            self.assertEqual(self.run_row(run_id).status, "waiting")
            self.staff_call("POST", f"/{run_id}/cancel")
        run_id = self.create_internal(site="qbad.hankyeul.com")
        self.runner_call("GET", "/next")
        for flag in ["--x;id", "-x", "--A", "--fport/bport", 5]:
            status, body = self.event(run_id, 1, "input_required", 1,
                                      {"question": "q", "options": ["a"], "answer_rule": None, "answer_flag": flag})
            self.assertEqual(status, 422, flag)

    def test_runner_status_endpoint(self):
        run_id = self.create_internal()
        status, body = self.runner_call("GET", f"/{run_id}")
        self.assertEqual((status, body["data"]["status"]), (200, "queued"))
        self.assertNotIn("params", body["data"])
        self.assertNotIn("secret_blob", body["data"])
        self.staff_call("POST", f"/{run_id}/cancel")
        self.assertEqual(self.runner_call("GET", f"/{run_id}")[1]["data"]["status"], "cancelled")
        self.assertEqual(self.runner_call("GET", "/00000000-0000-4000-8000-000000000000")[0], 404)

    def test_cancel(self):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        status, body = self.staff_call("POST", f"/{run_id}/cancel")
        self.assertEqual(status, 200)
        status, body = self.event(run_id, 1, "step_start", 0)
        self.assertEqual((status, body["code"]), (409, "cancelled"))
        status, body = self.staff_call("POST", f"/{run_id}/cancel")
        self.assertEqual((status, body["code"]), (409, "already_finished"))
        self.assertEqual(self.runner_call("GET", "/next")[0], 204)
        # 취소 뒤에는 같은 사이트로 새 run 을 만들 수 있다
        self.create_internal()


class StaffApiTest(Base):
    def test_run_active_409(self):
        self.create_internal()
        status, body = self.staff_call("POST", "", self.internal_body(user="another"))
        self.assertEqual((status, body["code"]), (409, "run_active"))

    def test_run_active_db_unique(self):
        """앱 검사를 건너뛰어도 생성 컬럼 UNIQUE 가 막는다."""
        from sqlalchemy.exc import IntegrityError
        now = datetime.now()
        with self.Session() as db:
            for i in range(2):
                db.add(ProvisionRun(id=f"00000000-0000-4000-8000-00000000000{i}", mode="create", target="internal",
                                    site="dup.hankyeul.com", status="done" if i == 0 else "queued", params={},
                                    created_at=now, updated_at=now))
            db.commit()
            db.add(ProvisionRun(id="00000000-0000-4000-8000-000000000009", mode="create", target="internal",
                                site="dup.hankyeul.com", status="waiting", params={}, created_at=now, updated_at=now))
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_preflight_required_for_external_and_fingerprint_copied(self):
        status, body = self.staff_call("POST", "", self.external_body())
        self.assertEqual((status, body["code"]), (409, "preflight_required"))
        self.pass_preflight(self.external_body())
        # 다른 서버(IP)로 바꾸면 다시 접속 테스트 필요
        other = self.external_body(ext={"ip": "203.0.113.11", "port": 22, "user": "ubuntu"})
        self.assertEqual(self.staff_call("POST", "", other)[1]["code"], "preflight_required")
        status, body = self.staff_call("POST", "", self.external_body())
        self.assertEqual(status, 200, body)
        row = self.run_row(body["data"]["run_id"])
        self.assertEqual(row.params["host_fingerprint"], "SHA256:abcDEF123")
        self.assertEqual(row.params["ext"], {"ip": "203.0.113.10", "port": 22, "user": "ubuntu"})
        self.assertNotIn("host_key_type", row.params)

    def test_preflight_host_key_type_copied(self):
        # createsite 외부 등록에 필요한 키 종류(JOB-2026-11-05-022)
        self.pass_preflight(self.external_body(), {"host_key_type": "ssh-ed25519"})
        status, body = self.staff_call("POST", "", self.external_body())
        self.assertEqual(status, 200, body)
        self.assertEqual(self.run_row(body["data"]["run_id"]).params["host_key_type"], "ssh-ed25519")

    def test_preflight_older_than_24h_not_accepted(self):
        pre_id = self.pass_preflight(self.external_body())
        with self.Session() as db:
            db.get(ProvisionRun, pre_id).updated_at = datetime.now() - timedelta(hours=25)
            db.commit()
        self.assertEqual(self.staff_call("POST", "", self.external_body())[1]["code"], "preflight_required")

    def test_import_requires_preflight(self):
        body = self.internal_body(mode="import", source={"alias_or_ext": "web2", "path": "/home/oldsite/app"})
        self.assertEqual(self.staff_call("POST", "", body)[1]["code"], "preflight_required")
        self.pass_preflight(body)
        self.assertEqual(self.staff_call("POST", "", body)[0], 200)

    def test_import_source_forms_accepted(self):
        for src in ({"alias_or_ext": "ext:203.0.113.20:2222:ec2-user", "path": "/var/www/app"},
                    {"alias_or_ext": "web2", "path": "/home/oldsite"},
                    {"alias_or_ext": "web2", "path": "/home/old_site/app.v2"}):
            body = self.internal_body(mode="import", source=src)
            status, resp = self.staff_call("POST", "/preflight", body)
            self.assertEqual(status, 200, (src, resp))
            self.staff_call("POST", f"/{resp['data']['run_id']}/cancel")

    def test_sub_dns_matching_site_ok(self):
        self.create_internal(dns_mode="sub", dns_domain="hankyeul.com", dns_label="test-onb")

    def test_preflight_only_for_external_or_import(self):
        status, body = self.staff_call("POST", "/preflight", self.internal_body())
        self.assertEqual((status, body["code"]), (422, "invalid"))

    def test_invalid_input_422(self):
        bad = [
            {"site": "Bad_Site.com"}, {"site": "a.com; rm -rf /"}, {"site": "x.hankyeul.com\n"}, {"site": "nodot"},
            {"user": "1abc"}, {"user": "ab"}, {"user": "abc$(id)"}, {"mode": "delete"}, {"db_type": "sqlite"},
            {"target": "external"},  # ext 없음
            {"target": "external", "ext": {"ip": "999.1.1.1", "port": 22, "user": "root"}},
            {"target": "external", "ext": {"ip": "203.0.113.1", "port": 70000, "user": "root"}},
            {"target": "external", "ext": {"ip": "203.0.113.1", "port": 22, "user": "root;id"}},
            {"mode": "import", "source": {"alias_or_ext": "web2", "path": "/home/../etc"}},
            {"mode": "import", "source": {"alias_or_ext": "web2", "path": "relative/path"}},
            {"dns_mode": "sub", "dns_domain": "hankyeul.com"},  # 라벨 없음
            {"dns_mode": "sub", "dns_domain": "hankyeul.com", "dns_label": "a.b"},
            {"secrets": {"ext_login_pass": "x"}},  # 내부 대상에 외부 비밀번호
            # 서브도메인 라벨.도메인 ≠ 사이트명(러너·addsite 가 거부) · 라벨 앞뒤 '-'
            {"dns_mode": "sub", "dns_domain": "hankyeul.com", "dns_label": "other"},
            {"site": "-x.hankyeul.com", "dns_mode": "sub", "dns_domain": "hankyeul.com", "dns_label": "-x"},
            # 외부 + DB 인데 ext_db 없음
            {"target": "external", "ext": {"ip": "203.0.113.1", "port": 22, "user": "root"}},
            # source: 허용 목록 밖 사내 서버 · /home 밖 경로 · ext 형식 오류
            {"mode": "import", "source": {"alias_or_ext": "web1", "path": "/home/old/app"}},
            {"mode": "import", "source": {"alias_or_ext": "sm", "path": "/home/old/app"}},
            {"mode": "import", "source": {"alias_or_ext": "web2", "path": "/root"}},
            {"mode": "import", "source": {"alias_or_ext": "web2", "path": "/etc/letsencrypt"}},
            {"mode": "import", "source": {"alias_or_ext": "web2", "path": "/home"}},
            {"mode": "import", "source": {"alias_or_ext": "1.2.3.4:22:root", "path": "/srv/app"}},
            {"mode": "import", "source": {"alias_or_ext": "ext:1.2.3.4:22", "path": "/srv/app"}},
            {"mode": "import", "source": {"alias_or_ext": "ext:999.2.3.4:22:root", "path": "/srv/app"}},
            {"mode": "import", "source": {"alias_or_ext": "ext:1.2.3.4:0:root", "path": "/srv/app"}},
            {"mode": "import", "source": {"alias_or_ext": "ext:1.2.3.4:022:root", "path": "/srv/app"}},
            {"mode": "import", "source": {"alias_or_ext": "ext:1.2.3.4:22:root;id", "path": "/srv/app"}},
        ]
        for kw in bad:
            status, body = self.staff_call("POST", "", self.internal_body(**kw))
            self.assertEqual(status, 422, kw)
            self.assertEqual(body["code"], "invalid", kw)
        self.assertEqual(self.staff_call("POST", "", ["not", "object"])[0], 422)
        with self.Session() as db:
            self.assertEqual(db.query(ProvisionRun).count(), 0)

    def test_validation_error_does_not_echo_secrets(self):
        body = self.external_body(site="BAD SITE")
        body["secrets"]["ext_login_pass"] = LOGIN_PW
        status, raw = self.staff_call("POST", "", body)
        self.assertEqual(status, 422)
        self.assertNotIn(LOGIN_PW, json.dumps(raw))
        body = self.external_body()
        body["secrets"]["ext_sudo_pass"] = SUDO_PW + "\n" + "EXTRA"
        status, raw = self.staff_call("POST", "", body)
        self.assertEqual(status, 422)
        self.assertNotIn(SUDO_PW, json.dumps(raw))
        del body["site"]  # 필수값 누락 — pydantic 은 이때 본문 전체를 input 으로 넣는다
        status, raw = self.staff_call("POST", "", body)
        self.assertEqual(status, 422)
        self.assertNotIn(SUDO_PW, json.dumps(raw))

    def test_admin_and_write_area_required(self):
        self.staff = SimpleNamespace(id=8, is_superuser=0, previlege="3", is_active=True)
        self.assertEqual(self.staff_call("GET", "")[0], 403)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True)
        with mock.patch.object(settings, "MANAGED_WRITE_AREAS", "tasks"):
            self.assertEqual(self.staff_call("POST", "", self.internal_body())[0], 409)

    def test_list_and_detail(self):
        run_id = self.create_internal()
        status, body = self.staff_call("GET", "")
        self.assertEqual(body["data"][0]["id"], run_id)
        self.assertTrue(body["data"][0]["dry_run"])
        status, body = self.staff_call("GET", f"/{run_id}")
        labels = [s["label"] for s in body["data"]["steps"]]
        self.assertEqual(labels[0], "사전 점검")
        self.assertEqual(len(labels), 10)
        self.assertNotIn("secret_blob", body["data"])
        self.assertEqual(self.staff_call("GET", "/not-a-uuid")[0], 404)
        self.assertEqual(self.staff_call("GET", "/00000000-0000-4000-8000-000000000000")[0], 404)

    def test_dry_run_copied_from_settings(self):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False):
            run_id = self.create_internal(dry_run=True)  # 요청의 dry_run 은 무시
        self.assertFalse(self.run_row(run_id).params["dry_run"])

    def test_resume_rules(self):
        run_id = self.create_internal()
        status, body = self.staff_call("POST", f"/{run_id}/resume", {"from": "failed"})
        self.assertEqual((status, body["code"]), (409, "not_resumable"))
        self.runner_call("GET", "/next")
        self.event(run_id, 1, "step_end", 0, {"ok": True})
        self.event(run_id, 2, "step_end", 1, {"ok": True})
        self.event(run_id, 3, "error", 2, {"code": "subcommand_failed", "message": "x"})
        self.assertEqual(self.staff_call("POST", f"/{run_id}/resume", {"from": "sideways"})[0], 422)
        self.assertEqual(self.staff_call("POST", f"/{run_id}/resume", {"from": "failed"})[0], 200)
        row = self.run_row(run_id)
        self.assertEqual((row.status, row.last_completed_step, row.error_code), ("queued", 1, None))
        self.runner_call("GET", "/next")
        self.event(run_id, 4, "error", 2, {"code": "subcommand_failed"})
        self.assertEqual(self.staff_call("POST", f"/{run_id}/resume", {"from": "start"})[0], 200)
        self.assertEqual(self.run_row(run_id).last_completed_step, -1)

    def test_resume_external_secrets_expired(self):
        self.pass_preflight(self.external_body())
        status, body = self.staff_call("POST", "", self.external_body())
        run_id = body["data"]["run_id"]
        status, nxt = self.runner_call("GET", "/next")
        self.assertIsNotNone(nxt["data"]["secret_blob"])
        self.assertEqual(self.runner_call("POST", f"/{run_id}/secret-consumed", {})[0], 200)
        self.assertIsNone(self.run_row(run_id).secret_blob)
        self.event(run_id, 1, "error", 3, {"code": "subcommand_failed"})
        status, body = self.staff_call("POST", f"/{run_id}/resume", {"from": "failed"})
        self.assertEqual((status, body["code"]), (409, "secrets_expired"))
        status, body = self.staff_call("POST", f"/{run_id}/resume",
                                       {"from": "failed", "secrets": {"ext_login_pass": LOGIN_PW}})
        self.assertEqual(status, 200, body)
        row = self.run_row(run_id)
        self.assertEqual(row.status, "queued")
        self.assertEqual(self.decrypt(row.secret_blob), {"APP_LOGIN_PASS": LOGIN_PW})

    def test_queued_secrets_expire(self):
        self.pass_preflight(self.external_body())
        run_id = self.staff_call("POST", "", self.external_body())[1]["data"]["run_id"]
        with self.Session() as db:
            db.get(ProvisionRun, run_id).secrets_expires_at = datetime.now() - timedelta(minutes=1)
            db.commit()
        self.assertEqual(self.runner_call("GET", "/next")[0], 204)
        row = self.run_row(run_id)
        self.assertEqual((row.status, row.error_code, row.secret_blob), ("error", "secrets_expired", None))


class KnownServersTest(Base):
    """맥미니가 아는 외부 서버(JOB-2026-11-05-009)."""

    def known_body(self, alias="dc", **kw):
        k = pr.KNOWN_EXT_SERVERS[alias]
        d = self.external_body(ext={"alias": alias, "ip": k["ip"], "port": k["port"], "user": k["user"]},
                               secrets={"ext_db_pass": DB_PW})
        d.update(kw)
        return d

    def test_list_has_no_secrets(self):
        status, body = self.staff_call("GET", "/known-servers")
        self.assertEqual(status, 200, body)
        self.assertEqual([x["alias"] for x in body["data"]], ["mt", "dc", "hk_n_mail"])
        self.assertNotIn("password", json.dumps(body))
        self.assertNotIn("~/p/", json.dumps(body))

    def test_known_run_keeps_alias_and_no_login_secret(self):
        self.pass_preflight(self.known_body())
        status, body = self.staff_call("POST", "", self.known_body())
        self.assertEqual(status, 200, body)
        row = self.run_row(body["data"]["run_id"])
        self.assertEqual(row.params["ext"]["alias"], "dc")
        self.assertEqual(row.params["secret_keys"], ["EXT_DB_PASS"])
        self.assertEqual(self.decrypt(row.secret_blob), {"EXT_DB_PASS": DB_PW})

    def test_known_without_any_secret(self):
        body = self.known_body(alias="hk_n_mail", db_type="none", ext_db=None, secrets=None)
        status, resp = self.staff_call("POST", "/preflight", body)
        self.assertEqual(status, 200, resp)
        self.assertIsNone(self.run_row(resp["data"]["run_id"]).secret_blob)

    def test_login_secret_rejected_for_known(self):
        body = self.known_body(secrets={"ext_login_pass": LOGIN_PW, "ext_db_pass": DB_PW})
        status, resp = self.staff_call("POST", "/preflight", body)
        self.assertEqual((status, resp["code"]), (422, "invalid"))
        self.assertNotIn(LOGIN_PW, json.dumps(resp))

    def test_alias_ip_mismatch_or_unknown_rejected(self):
        for ext in ({"alias": "dc", "ip": "203.0.113.10", "port": 22, "user": "root"},
                    {"alias": "nope", "ip": "211.233.206.72", "port": 22, "user": "root"}):
            status, resp = self.staff_call("POST", "/preflight", self.known_body(ext=ext))
            self.assertEqual(status, 422, (ext, resp))

    def test_split_import_rejected(self):
        body = self.known_body(mode="import", source={"alias_or_ext": "web2", "path": "/home/oldsite/app"},
                               db_type="none", ext_db=None, secrets=None)
        status, resp = self.staff_call("POST", "/preflight", body)
        self.assertEqual((status, resp["code"]), (422, "invalid"))

    def test_known_db_selected(self):
        db = {"alias": "dc_db", "host": "10.0.1.7", "port": 5432, "name": "shopdb", "user": "shop"}
        self.pass_preflight(self.known_body(ext_db=db))
        status, body = self.staff_call("POST", "", self.known_body(ext_db=db))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.run_row(body["data"]["run_id"]).params["ext_db"]["alias"], "dc_db")
        status, body = self.staff_call("GET", "/known-servers")
        dbs = {x["alias"]: [d["alias"] for d in x["dbs"]] for x in body["data"]}
        self.assertEqual(dbs, {"mt": ["mt_db"], "dc": ["dc_db"], "hk_n_mail": []})

    def test_known_db_mismatch_rejected(self):
        for db, extra in (({"alias": "mt_db", "host": "pg-49hv9h.vpc-cdb-kr.ntruss.com", "port": 5432, "name": "a", "user": "b"}, {}),
                          ({"alias": "dc_db", "host": "10.0.1.9", "port": 5432, "name": "a", "user": "b"}, {}),
                          ({"alias": "dc_db", "host": "10.0.1.7", "port": 5432, "name": "a", "user": "b"}, {"db_type": "mysql"})):
            status, resp = self.staff_call("POST", "/preflight", self.known_body(ext_db=db, **extra))
            self.assertEqual((status, resp.get("code")), (422, "invalid"), db)
        manual = self.external_body(ext_db={"alias": "dc_db", "host": "10.0.1.7", "port": 5432, "name": "a", "user": "b"})
        self.assertEqual(self.staff_call("POST", "/preflight", manual)[0], 422)

    def test_manual_ext_unchanged(self):
        self.pass_preflight(self.external_body())
        status, body = self.staff_call("POST", "", self.external_body())
        self.assertEqual(self.run_row(body["data"]["run_id"]).params["ext"],
                         {"ip": "203.0.113.10", "port": 22, "user": "ubuntu"})


class SecretsTest(Base):
    def test_blob_decryptable_and_plaintext_nowhere(self):
        self.pass_preflight(self.external_body())
        status, created = self.staff_call("POST", "", self.external_body())
        run_id = created["data"]["run_id"]
        row = self.run_row(run_id)
        self.assertEqual(self.decrypt(row.secret_blob),
                         {"APP_LOGIN_PASS": LOGIN_PW, "APP_SUDO_PASS": SUDO_PW, "EXT_DB_PASS": DB_PW})
        self.assertAlmostEqual((row.secrets_expires_at - datetime.now()).total_seconds(), 7200, delta=60)
        self.assertEqual(row.params["secret_keys"], ["APP_LOGIN_PASS", "APP_SUDO_PASS", "EXT_DB_PASS"])

        responses = [json.dumps(created)]
        responses.append(json.dumps(self.staff_call("GET", "")[1]))
        responses.append(json.dumps(self.staff_call("GET", f"/{run_id}")[1]))
        nxt = self.runner_call("GET", "/next")[1]
        responses.append(json.dumps(nxt))
        self.event(run_id, 1, "output", 0, {"tail": "*** masked ***"})
        responses.append(json.dumps(self.staff_call("GET", f"/{run_id}")[1]))

        dump = []
        with self.engine.connect() as conn:
            for table in inspect(self.engine).get_table_names():
                dump += [repr(tuple(r)) for r in conn.execute(text(f"SELECT * FROM {table}"))]
        haystack = "\n".join(responses + dump)
        for pw in (LOGIN_PW, SUDO_PW, DB_PW):
            self.assertNotIn(pw, haystack)
        with self.Session() as db:
            audits = db.query(StaffAuditLog).all()
            self.assertEqual({a.action for a in audits}, {"site_run.preflight", "site_run.create"})
            self.assertTrue(all(a.user_id == 7 for a in audits))

    def test_secret_consumed_nulls_blob(self):
        self.pass_preflight(self.external_body())
        run_id = self.staff_call("POST", "", self.external_body())[1]["data"]["run_id"]
        self.assertIsNotNone(self.run_row(run_id).secret_blob)
        self.assertEqual(self.runner_call("POST", f"/{run_id}/secret-consumed", {}), (200, {"ok": True}))
        self.assertIsNone(self.run_row(run_id).secret_blob)

    def test_missing_pubkey_503(self):
        self.pass_preflight(self.external_body())
        with mock.patch.object(settings, "ONBOARDING_RUNNER_PUBKEY_FILE", ""):
            status, body = self.staff_call("POST", "", self.external_body())
        self.assertEqual((status, body["code"]), (503, "pubkey_unavailable"))
        self.assertNotIn(LOGIN_PW, json.dumps(body))

    def test_map_secrets(self):
        self.assertEqual(provision_crypto.map_secrets({"src_db_pass": "a", "ext_login_pass": "", "bogus": "x"}),
                         {"SRC_DB_PASS": "a"})


class StreamTest(Base):
    def _seed(self, status="running", n=3):
        run_id = self.create_internal()
        self.runner_call("GET", "/next")
        for i in range(1, n + 1):
            self.event(run_id, i, "step_end", i - 1, {"ok": True})
        if status != "running":
            with self.Session() as db:
                db.get(ProvisionRun, run_id).status = status
                db.commit()
        return run_id

    def collect(self, gen, max_items=50):
        async def go():
            out = []
            async for chunk in gen:
                out.append(chunk)
                if len(out) >= max_items:
                    break
            return out
        return asyncio.run(go())

    def test_replay_from_last_event_id_then_close(self):
        run_id = self._seed(status="done")
        chunks = self.collect(pr.event_stream(run_id, 1, self.Session, poll_s=0.01, keepalive_s=60))
        self.assertTrue(chunks[0].startswith("id: 2\nevent: step_end\n"))
        self.assertIn('"step":1', chunks[0])
        self.assertTrue(chunks[1].startswith("id: 3\n"))
        self.assertTrue(chunks[-1].startswith("event: end\n"))
        self.assertEqual(len(chunks), 3)

    def test_polls_new_rows_and_keepalive(self):
        run_id = self._seed(n=1)

        async def go():
            out = []
            gen = pr.event_stream(run_id, 1, self.Session, poll_s=0.01, keepalive_s=0.02)
            async for chunk in gen:
                out.append(chunk)
                if chunk.startswith(": keepalive") and not any(c.startswith("id: 2") for c in out):
                    await asyncio.to_thread(self.event, run_id, 2, "done", 9, {"result": {}})
                if chunk.startswith("event: end"):
                    break
            return out

        chunks = asyncio.run(asyncio.wait_for(go(), 5))
        self.assertTrue(any(c.startswith(": keepalive") for c in chunks))
        self.assertTrue(any(c.startswith("id: 2\nevent: done") for c in chunks))
        self.assertEqual(json.loads(chunks[-1].split("data: ", 1)[1]), {"status": "done"})

    def test_stream_endpoint_headers(self):
        run_id = self._seed(status="cancelled")
        status, headers, raw = asgi_call(self.app, "GET", f"/api/managed/site-runs/{run_id}/stream",
                                         headers={"Last-Event-ID": "2"})
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(headers["cache-control"], "no-cache")
        self.assertEqual(headers["x-accel-buffering"], "no")
        text_ = raw.decode()
        self.assertNotIn("id: 2\n", text_)
        self.assertIn("id: 3\n", text_)
        self.assertIn('event: end\ndata: {"status":"cancelled"}', text_)
        status, headers, raw = asgi_call(self.app, "GET", f"/api/managed/site-runs/{run_id}/stream?last_event_id=0")
        self.assertIn("id: 1\n", raw.decode())


if __name__ == "__main__":
    unittest.main()
