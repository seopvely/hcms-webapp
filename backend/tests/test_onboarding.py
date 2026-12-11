# backend/tests/test_onboarding.py
"""고객 온보딩 체크리스트 — 생성·검증, 단계 계산(내부/외부), manual 처리, run 연결, 꺼짐 409, 초안 job (JOB-2026-10-24-022)."""
import importlib.util
import json
import os
import re
import unittest
import uuid
from urllib.parse import quote
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from app.api.endpoints.managed import onboarding as onboarding_api
from app.api.endpoints.managed import site_runs
from app.core.config import settings
from app.core.deps import get_current_staff
from app.db.session import get_db
from app.jobs import onboarding_draft
from app.jobs import runner
from app.jobs.core import JobContext
from app.models.company import Company
from app.models.customer import CustomAuthUser, Estimate, EstimateContract
from app.models.manager import Manager
from app.models.onboarding import Onboarding, OnboardingStep
from app.models.provision import ProvisionEvent, ProvisionNonce, ProvisionRun
from app.models.service_link import ServiceLink
from app.models.staff_auth import StaffAuditLog
from app.services import onboarding as svc
from tests.test_provision_runs import asgi_call

SITE = "onb-shop.hankyeul.com"
TABLES = [Company.__table__, Manager.__table__, CustomAuthUser.__table__, Estimate.__table__, EstimateContract.__table__,
          Onboarding.__table__, OnboardingStep.__table__, ProvisionRun.__table__, ProvisionEvent.__table__,
          ProvisionNonce.__table__, ServiceLink.__table__, StaffAuditLog.__table__]


class Base(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Onboarding.metadata.create_all(self.engine, tables=TABLES)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True)
        with self.Session() as db:
            db.add(CustomAuthUser(id=7, username="staff7", name="김직원", password="!", is_superuser=1, is_active=True))
            db.add(Company(seq=1, name="테스트상사", ceo_email="ceo@example.com"))
            db.add(Company(seq=2, name="다른회사", ceo_email="ceo2@example.com"))
            db.commit()

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = FastAPI()
        self.app.include_router(onboarding_api.router, prefix="/api/managed")
        self.app.include_router(site_runs.router, prefix="/api/managed")
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff
        self.patches = [
            mock.patch.object(settings, "ONBOARDING_ENABLED", True),
            mock.patch.object(settings, "ONBOARDING_DRY_RUN", True),
            mock.patch.object(settings, "MANAGED_WRITE_AREAS", "onboarding"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.engine.dispose()

    # ── 도우미 ──
    def call(self, method, path, payload=None, base="/api/managed/onboarding"):
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers, raw = asgi_call(self.app, method, base + path, body)
        return status, (json.loads(raw) if raw else None)

    def body(self, **kw):
        d = {"company_id": 1, "site_name": SITE, "hosting": "I", "db_type": "postgresql", "memo": "첫 고객"}
        d.update(kw)
        return d

    def create(self, **kw):
        status, data = self.call("POST", "", self.body(**kw))
        self.assertEqual(status, 200, data)
        return data

    def step(self, detail, no):
        return next(s for s in detail["steps"] if s["no"] == no)

    def add_run(self, site=SITE, status="queued", preflight=False, target="internal", **kw):
        now = datetime.now()
        run = ProvisionRun(id=str(uuid.uuid4()), mode="create", target=target, site=site, status=status,
                           preflight_only=preflight, last_completed_step=-1,
                           params=kw.pop("params", {"db_type": "postgresql", "dry_run": False}),
                           created_at=kw.pop("created_at", now), updated_at=now, **kw)
        with self.Session() as db:
            db.add(run)
            db.commit()
            return run.id

    def set_run(self, run_id, **values):
        with self.Session() as db:
            row = db.get(ProvisionRun, run_id)
            for k, v in values.items():
                setattr(row, k, v)
            db.commit()

    def detail(self, ob_id):
        status, data = self.call("GET", f"/{ob_id}")
        self.assertEqual(status, 200, data)
        return data


class CreateTest(Base):
    def test_create_detail_and_audit(self):
        d = self.create(hosting="E", ext_db={"host": "db.example.com", "port": 5432, "name": "shop", "user": "shop",
                                             "password": "Leak-Me-Not-1"})
        for key in ("id", "company_id", "company_name", "contract_seq", "site_name", "hosting", "db_type", "status",
                    "progress", "created_at", "updated_at", "memo", "ext_db", "provision_run_id", "steps"):
            self.assertIn(key, d)
        self.assertEqual((d["company_name"], d["status"], d["memo"]), ("테스트상사", "in_progress", "첫 고객"))
        self.assertEqual(d["ext_db"], {"host": "db.example.com", "port": 5432, "name": "shop", "user": "shop"})
        self.assertEqual([s["no"] for s in d["steps"]], list(range(1, 15)))
        with self.Session() as db:
            self.assertNotIn("Leak-Me-Not-1", json.dumps(db.get(Onboarding, d["id"]).ext_db))
            log = db.query(StaffAuditLog).one()
            self.assertEqual((log.action, log.target, log.user_id), ("onboarding.create", f"onboarding:{d['id']}", 7))
            self.assertNotIn("Leak-Me-Not-1", log.detail)

    def test_validation(self):
        cases = [
            (self.body(site_name="Not A Domain"), 422),
            (self.body(site_name="x.y"), 422),
            (self.body(hosting="X"), 422),
            (self.body(db_type="oracle"), 422),
            (self.body(ext_db={"host": "db.example.com", "port": 5432, "name": "shop", "user": "shop"}), 422),  # 내부 + ext_db
            (self.body(hosting="E", db_type="none", ext_db={"host": "db.example.com", "port": 5432, "name": "s", "user": "s"}), 422),
            (self.body(hosting="E", ext_db={"host": "bad host;", "port": 5432, "name": "s", "user": "s"}), 422),
            (self.body(company_id=999), 404),
            (self.body(contract_seq=55), 404),
        ]
        for payload, expected in cases:
            status, data = self.call("POST", "", payload)
            self.assertEqual(status, expected, (payload, data))
            self.assertIsInstance(data["detail"], str)  # 입력값을 되돌려 주지 않는 한국어 메시지
        # company_id 없음
        payload = self.body()
        payload.pop("company_id")
        self.assertEqual(self.call("POST", "", payload)[0], 422)

    def test_site_and_contract_unique(self):
        with self.Session() as db:
            db.add(EstimateContract(seq=10, company_id=1, status="4"))
            db.add(EstimateContract(seq=11, company_id=2, status="4"))
            db.commit()
        first = self.create(contract_seq=10)
        self.assertEqual(self.call("POST", "", self.body())[0], 409)  # 같은 사이트
        self.assertEqual(self.call("POST", "", self.body(site_name="other.hankyeul.com", contract_seq=10))[0], 409)
        self.assertEqual(self.call("POST", "", self.body(site_name="other.hankyeul.com", contract_seq=11))[0], 422)  # 업체 다름
        # 취소하면 같은 사이트로 다시 만들 수 있다
        self.assertEqual(self.call("POST", f"/{first['id']}/cancel", {"reason": "중복"})[1]["status"], "cancelled")
        self.create()

    def test_patch(self):
        d = self.create(hosting="E", ext_db={"host": "10.0.0.5", "port": 3306, "name": "shop", "user": "shop"})
        status, d2 = self.call("PATCH", f"/{d['id']}", {"memo": "메모 수정", "company_id": 2})
        self.assertEqual(status, 200, d2)
        self.assertEqual((d2["memo"], d2["company_id"]), ("메모 수정", 1))  # company_id 는 바꾸지 않는다
        status, d3 = self.call("PATCH", f"/{d['id']}", {"hosting": "I"})
        self.assertEqual((status, d3["hosting"], d3["ext_db"]), (200, "I", None))  # 내부로 바꾸면 외부 DB 정보 삭제
        self.assertEqual(self.call("PATCH", f"/{d['id']}", {"site_name": None})[0], 422)
        self.assertEqual(self.call("PATCH", f"/{d['id']}", {"site_name": "bad_site"})[0], 422)
        self.create(site_name="taken.hankyeul.com")
        self.assertEqual(self.call("PATCH", f"/{d['id']}", {"site_name": "taken.hankyeul.com"})[0], 409)
        self.assertEqual(self.call("PATCH", "/999", {"memo": "x"})[0], 404)

    def test_list(self):
        a = self.create()
        self.create(site_name="second.hankyeul.com", company_id=2)
        status, data = self.call("GET", "")
        self.assertEqual((status, data["total"]), (200, 2))
        item = data["items"][0]
        self.assertEqual(set(item), {"id", "company_id", "company_name", "contract_seq", "site_name", "hosting", "db_type",
                                     "status", "progress", "created_at", "updated_at"})
        self.assertEqual(self.call("GET", "?q=" + quote("다른회사"))[1]["total"], 1)
        self.assertEqual(self.call("GET", "?q=onb-shop")[1]["items"][0]["id"], a["id"])
        self.call("POST", f"/{a['id']}/cancel")
        self.assertEqual(self.call("GET", "?status=cancelled")[1]["total"], 1)
        self.assertEqual(self.call("GET", "?status=in_progress")[1]["total"], 1)
        self.assertEqual(self.call("GET", "?status=bogus")[0], 422)
        page = self.call("GET", "?page=2&size=1")[1]
        self.assertEqual((page["total"], len(page["items"])), (2, 1))


class StepTest(Base):
    def test_internal_steps(self):
        d = self.create()
        self.assertEqual(self.step(d, 1)["status"], "done")
        self.assertEqual(self.step(d, 2)["status"], "todo")
        self.assertEqual(self.step(d, 3)["status"], "not_applicable")
        self.assertEqual(self.step(d, 4)["status"], "todo")
        self.assertEqual([self.step(d, n)["status"] for n in (7, 11)], ["pending", "pending"])
        self.assertEqual(d["progress"], {"done": 1, "total": 11})  # 14 - 준비 중 2 - 해당 없음 1
        with self.Session() as db:
            db.add(Manager(company_id=1, name="고객 담당"))
            db.commit()
        d = self.detail(d["id"])
        self.assertEqual(self.step(d, 2)["status"], "done")
        self.assertEqual(self.step(d, 2)["link"], {"type": "company", "id": 1})

    def test_external_conn_test_and_run_mapping(self):
        d = self.create(hosting="E")
        self.assertEqual(self.step(d, 3)["status"], "todo")
        pre = self.add_run(status="running", preflight=True, target="external")
        self.assertEqual(self.step(self.detail(d["id"]), 3)["status"], "in_progress")
        self.set_run(pre, status="error", error_code="ssh_auth")
        s3 = self.step(self.detail(d["id"]), 3)
        self.assertEqual((s3["status"], s3["hint"]), ("error", "오류: ssh_auth"))
        # 끝났어도 호스트 지문이 없거나 24시간이 지났으면 본 실행을 만들 수 없으므로 todo
        self.set_run(pre, status="done")
        s3 = self.step(self.detail(d["id"]), 3)
        self.assertEqual((s3["status"], "지문" in s3["hint"]), ("todo", True))
        self.set_run(pre, result={"host_fingerprint": "SHA256:x"}, updated_at=datetime.now() - timedelta(hours=25))
        s3 = self.step(self.detail(d["id"]), 3)
        self.assertEqual((s3["status"], "만료" in s3["hint"]), ("todo", True))
        self.set_run(pre, updated_at=datetime.now())
        self.assertEqual(self.step(self.detail(d["id"]), 3)["status"], "done")
        # 본 실행 연결 — 상태 매핑
        run_id = self.add_run(status="queued", target="external",
                              params={"db_type": "postgresql", "dry_run": False, "host_fingerprint": "SHA256:x"})
        status, d = self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})
        self.assertEqual(status, 200, d)
        self.assertEqual(d["provision_run_id"], run_id)
        self.assertEqual(self.step(d, 3)["status"], "done")
        for run_status, expected in [("queued", "todo"), ("running", "in_progress"), ("waiting", "waiting"),
                                     ("answered", "in_progress"), ("error", "error"), ("done", "done")]:
            self.set_run(run_id, status=run_status)
            s4 = self.step(self.detail(d["id"]), 4)
            self.assertEqual(s4["status"], expected, run_status)
            self.assertEqual(s4["link"], {"type": "site_run", "id": run_id})
        with self.Session() as db:
            self.assertEqual(db.get(ProvisionRun, run_id).onboarding_seq, d["id"])

    def test_wealthreach_steps_and_overall_done(self):
        d = self.create()
        run_id = self.add_run(status="done")
        self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})
        d = self.detail(d["id"])
        self.assertEqual([self.step(d, n)["status"] for n in (8, 9, 14)], ["todo", "todo", "todo"])
        now = datetime.now()
        with self.Session() as db:
            db.add(ServiceLink(service="wealthreach", run_id=run_id, site=SITE, status="company_created",
                               external_ids={"company_id": "c1"}, params={"company_name": "테스트상사"},
                               created_at=now, updated_at=now))
            db.add(Manager(company_id=1, name="고객 담당"))
            db.commit()
        d = self.detail(d["id"])
        self.assertEqual([self.step(d, n)["status"] for n in (8, 9, 14)], ["done", "todo", "todo"])
        with self.Session() as db:
            link = db.query(ServiceLink).one()
            link.status = "invited"
            link.external_ids = {"company_id": "c1", "installation_id": "i1", "invite_sent_at": "2026-10-24T10:00:00",
                                 "invite_expires_at": "2026-10-31T10:00:00"}
            link.last_diagnostics = {"status": "never_received"}
            db.commit()
        d = self.detail(d["id"])
        self.assertEqual([self.step(d, n)["status"] for n in (8, 9, 14)], ["done", "done", "waiting"])
        self.assertIn("초대 발송됨", self.step(d, 13)["hint"])
        self.assertEqual(self.step(d, 13)["status"], "todo")  # 안내 메일은 직원이 확인 후 처리
        with self.Session() as db:
            link = db.query(ServiceLink).one()
            link.status, link.last_diagnostics = "receiving", {"status": "receiving"}
            db.commit()
        d = self.detail(d["id"])
        self.assertEqual(self.step(d, 14)["status"], "done")
        self.assertEqual(d["status"], "in_progress")
        for no in (5, 6, 10, 12):
            self.assertEqual(self.call("POST", f"/{d['id']}/steps/{no}/done", {"note": "처리"})[0], 200)
        status, d = self.call("POST", f"/{d['id']}/steps/13/skip", {})
        self.assertEqual((status, d["status"], d["progress"]), (200, "done", {"done": 11, "total": 11}))
        status, d = self.call("POST", f"/{d['id']}/steps/13/reopen")
        self.assertEqual((d["status"], d["progress"]["done"]), ("in_progress", 10))

    def test_other_run_link_is_not_ours(self):
        d = self.create()
        run_id = self.add_run(status="done")
        self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})
        now = datetime.now()
        with self.Session() as db:
            db.add(ServiceLink(service="wealthreach", run_id=str(uuid.uuid4()), site=SITE, status="tracker_issued",
                               external_ids={"company_id": "c9"}, params={}, created_at=now, updated_at=now))
            db.commit()
        self.assertEqual(self.step(self.detail(d["id"]), 8)["status"], "error")

    def test_unlinked_link_reverts_wealthreach_steps(self):
        """연결 해제(status='unlinked')된 행은 단계 8/9/14 에서 빠진다 — todo 로 돌아가고 다른 run 판정도 풀린다 (JOB-2026-10-24-025)."""
        d = self.create()
        run_id = self.add_run(status="done")
        self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})
        now = datetime.now()
        with self.Session() as db:
            db.add(ServiceLink(service="wealthreach", run_id=run_id, site=SITE, status="receiving",
                               external_ids={"company_id": "c1", "installation_id": "i1"},
                               params={"company_name": "테스트상사"}, last_diagnostics={"status": "receiving"},
                               created_at=now, updated_at=now))
            db.commit()
        self.assertEqual([self.step(self.detail(d["id"]), n)["status"] for n in (8, 9, 14)], ["done", "done", "done"])
        with self.Session() as db:
            link = db.query(ServiceLink).one()
            link.status, link.unlinked_at, link.unlinked_by, link.unlink_reason = "unlinked", now, 7, "잘못 연결"
            db.commit()
        self.assertEqual([self.step(self.detail(d["id"]), n)["status"] for n in (8, 9, 14)], ["todo", "todo", "todo"])
        # 다른 run 이 만든 연결도 해제되면 이 온보딩의 오류(other_link)가 풀린다
        with self.Session() as db:
            db.add(ServiceLink(service="wealthreach", run_id=str(uuid.uuid4()), site=SITE, status="tracker_issued",
                               external_ids={"company_id": "c9"}, params={}, created_at=now, updated_at=now))
            db.commit()
        self.assertEqual(self.step(self.detail(d["id"]), 8)["status"], "error")
        with self.Session() as db:
            other = db.query(ServiceLink).filter(ServiceLink.status == "tracker_issued").one()
            other.status = "unlinked"
            db.commit()
        self.assertEqual(self.step(self.detail(d["id"]), 8)["status"], "todo")


class ManualStepTest(Base):
    def test_done_skip_reopen(self):
        d = self.create()
        status, d = self.call("POST", f"/{d['id']}/steps/5/done", {"note": "createsite 에 등록"})
        self.assertEqual(status, 200, d)
        s5 = self.step(d, 5)
        self.assertEqual((s5["status"], s5["note"], s5["done_by_name"]), ("done", "createsite 에 등록", "김직원"))
        self.assertIsNotNone(s5["done_at"])
        status, d = self.call("POST", f"/{d['id']}/steps/5/skip")
        self.assertEqual((status, self.step(d, 5)["status"], self.step(d, 5)["note"]), (200, "skipped", None))
        status, d = self.call("POST", f"/{d['id']}/steps/5/reopen")
        self.assertEqual((status, self.step(d, 5)["status"]), (200, "todo"))
        self.assertEqual(self.call("POST", f"/{d['id']}/steps/5/reopen")[0], 409)  # 처리한 적 없음
        with self.Session() as db:
            self.assertEqual(db.query(OnboardingStep).count(), 0)
            actions = [a for (a,) in db.query(StaffAuditLog.action).order_by(StaffAuditLog.id)]
        self.assertEqual(actions, ["onboarding.create", "onboarding.step_done", "onboarding.step_skip", "onboarding.step_reopen"])

    def test_auto_and_pending_steps_409(self):
        d = self.create()
        for no in (1, 2, 3, 4, 8, 9, 14, 7, 11):
            for action in ("done", "skip", "reopen"):
                status, data = self.call("POST", f"/{d['id']}/steps/{no}/{action}", {} if action != "reopen" else None)
                self.assertEqual(status, 409, (no, action, data))
        self.assertEqual(self.call("POST", f"/{d['id']}/steps/99/done", {})[0], 404)
        self.assertEqual(self.call("POST", f"/{d['id']}/steps/5/done", {"note": "x" * 501})[0], 422)

    def test_cancelled_is_read_only(self):
        d = self.create()
        self.assertEqual(self.call("POST", f"/{d['id']}/cancel", {"reason": "고객 취소"})[0], 200)
        for method, path, payload in [("POST", "/steps/5/done", {}), ("PATCH", "", {"memo": "x"}), ("POST", "/cancel", {}),
                                      ("POST", "/link-site-run", {"run_id": str(uuid.uuid4())})]:
            self.assertEqual(self.call(method, f"/{d['id']}{path}", payload)[0], 409, path)
        d = self.detail(d["id"])
        self.assertEqual((d["status"], d["cancel_reason"]), ("cancelled", "고객 취소"))


class LinkRunTest(Base):
    def test_link_rules(self):
        a = self.create()
        b = self.create(site_name="b-shop.hankyeul.com")
        run_id = self.add_run()
        self.assertEqual(self.call("POST", f"/{a['id']}/link-site-run", {"run_id": run_id})[0], 200)
        status, data = self.call("POST", f"/{b['id']}/link-site-run", {"run_id": run_id})
        self.assertEqual(status, 409, data)  # 다른 온보딩에 연결된 run
        self.assertEqual(self.call("POST", f"/{b['id']}/link-site-run", {"run_id": str(uuid.uuid4())})[0], 404)
        self.assertEqual(self.call("POST", f"/{b['id']}/link-site-run", {"run_id": "not-a-uuid"})[0], 404)
        self.assertEqual(self.call("POST", f"/{b['id']}/link-site-run", {})[0], 422)
        pre = self.add_run(site="b-shop.hankyeul.com", preflight=True, status="done", target="external")
        self.assertEqual(self.call("POST", f"/{b['id']}/link-site-run", {"run_id": pre})[0], 422)  # 접속 테스트 run
        other_site = self.add_run(site="zzz.hankyeul.com")
        self.assertEqual(self.call("POST", f"/{b['id']}/link-site-run", {"run_id": other_site})[0], 422)  # 사이트 다름
        # 새 run 으로 바꿔 연결하면 예전 run 의 onboarding_seq 는 비운다
        self.set_run(run_id, status="cancelled")
        new_run = self.add_run()
        status, data = self.call("POST", f"/{a['id']}/link-site-run", {"run_id": new_run})
        self.assertEqual((status, data["provision_run_id"]), (200, new_run))
        with self.Session() as db:
            self.assertIsNone(db.get(ProvisionRun, run_id).onboarding_seq)
            self.assertEqual(db.get(ProvisionRun, new_run).onboarding_seq, a["id"])

    def test_draft_without_site_takes_run_site(self):
        with self.Session() as db:
            db.add(Onboarding(id=50, company_id=1, status="draft", created_at=datetime.now(), updated_at=datetime.now()))
            db.commit()
        d = self.detail(50)
        self.assertEqual((d["status"], self.step(d, 1)["status"]), ("draft", "todo"))
        run_id = self.add_run(site="draft-site.hankyeul.com", target="external")
        status, d = self.call("POST", "/50/link-site-run", {"run_id": run_id})
        self.assertEqual(status, 200, d)
        self.assertEqual((d["site_name"], d["hosting"], d["db_type"], d["status"]),
                         ("draft-site.hankyeul.com", "E", "postgresql", "in_progress"))

    def test_site_run_create_with_onboarding_id(self):
        d = self.create()
        run_body = {"mode": "create", "target": "internal", "site": SITE, "user": "onbshop", "db_type": "postgresql",
                    "dns_mode": "skip", "onboarding_id": d["id"]}
        status, data = self.call("POST", "", run_body, base="/api/managed/site-runs")
        self.assertEqual(status, 200, data)
        run_id = data["data"]["run_id"]
        d = self.detail(d["id"])
        self.assertEqual((d["provision_run_id"], self.step(d, 4)["status"]), (run_id, "todo"))
        with self.Session() as db:
            self.assertEqual(db.get(ProvisionRun, run_id).onboarding_seq, d["id"])
            self.assertIn(f"onboarding={d['id']}", db.query(StaffAuditLog.detail).filter(
                StaffAuditLog.action == "site_run.create").scalar())
        # 이미 연결됨(실제로 끝난 run) → 409, run 도 남지 않는다
        self.set_run(run_id, status="done", params={"db_type": "postgresql", "dry_run": False})
        status, data = self.call("POST", "", run_body, base="/api/managed/site-runs")
        self.assertEqual((status, data["code"]), (409, "onboarding_linked"))
        # 취소된 run 은 새 run 으로 바꿔 연결한다
        self.set_run(run_id, status="cancelled")
        status, data = self.call("POST", "", run_body, base="/api/managed/site-runs")
        self.assertEqual(status, 200, data)
        replaced = data["data"]["run_id"]
        self.assertEqual(self.detail(d["id"])["provision_run_id"], replaced)
        with self.Session() as db:
            self.assertIsNone(db.get(ProvisionRun, run_id).onboarding_seq)
        self.set_run(replaced, status="done", params={"db_type": "postgresql", "dry_run": False})
        # 없는 온보딩·사이트 다름·취소된 온보딩
        status, data = self.call("POST", "", dict(run_body, onboarding_id=999), base="/api/managed/site-runs")
        self.assertEqual((status, data["code"]), (404, "onboarding_not_found"))
        other = self.create(site_name="other.hankyeul.com")
        status, data = self.call("POST", "", dict(run_body, onboarding_id=other["id"]), base="/api/managed/site-runs")
        self.assertEqual(status, 422)
        self.call("POST", f"/{other['id']}/cancel")
        status, data = self.call("POST", "", dict(run_body, site="other.hankyeul.com", onboarding_id=other["id"]),
                                 base="/api/managed/site-runs")
        self.assertEqual((status, data["code"]), (409, "onboarding_cancelled"))
        with self.Session() as db:
            self.assertEqual(db.query(ProvisionRun).count(), 2)
        # onboarding_id 없이 만들면 예전과 같다
        status, data = self.call("POST", "", dict(run_body, site="plain.hankyeul.com", onboarding_id=None),
                                 base="/api/managed/site-runs")
        self.assertEqual(status, 200, data)


    def test_cancel_releases_run_for_new_onboarding(self):
        a = self.create()
        run_id = self.add_run(status="done")
        self.assertEqual(self.call("POST", f"/{a['id']}/link-site-run", {"run_id": run_id})[0], 200)
        status, a = self.call("POST", f"/{a['id']}/cancel", {"reason": "업체 잘못 선택"})
        self.assertEqual((status, a["status"], a["provision_run_id"]), (200, "cancelled", None))
        b = self.create(company_id=2)
        status, b = self.call("POST", f"/{b['id']}/link-site-run", {"run_id": run_id})
        self.assertEqual((status, b["provision_run_id"]), (200, run_id), b)
        with self.Session() as db:
            self.assertEqual(db.get(ProvisionRun, run_id).onboarding_seq, b["id"])

    def test_hosting_must_match_run_target(self):
        ext = self.create(hosting="E")
        internal_run = self.add_run(target="internal", status="done")
        status, data = self.call("POST", f"/{ext['id']}/link-site-run", {"run_id": internal_run})
        self.assertEqual(status, 422, data)
        self.assertIn("호스팅", data["detail"])
        # site-runs 생성 경로(본 실행·접속 테스트 모두)도 같은 규칙
        self.set_run(internal_run, status="cancelled")
        run_body = {"mode": "create", "target": "internal", "site": SITE, "user": "onbshop", "db_type": "postgresql",
                    "dns_mode": "skip", "onboarding_id": ext["id"]}
        status, data = self.call("POST", "", run_body, base="/api/managed/site-runs")
        self.assertEqual((status, data["code"]), (422, "invalid"))
        # 연결된 run 과 다른 호스팅으로 PATCH 도 거부
        i = self.create(site_name="i-shop.hankyeul.com")
        run_i = self.add_run(site="i-shop.hankyeul.com", target="internal", status="done")
        self.assertEqual(self.call("POST", f"/{i['id']}/link-site-run", {"run_id": run_i})[0], 200)
        self.assertEqual(self.call("PATCH", f"/{i['id']}", {"hosting": "E"})[0], 422)

    def test_dry_run_done_is_not_finished(self):
        d = self.create()
        run_id = self.add_run(status="done", params={"db_type": "postgresql", "dry_run": True})
        self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})
        with self.Session() as db:
            db.add(Manager(company_id=1, name="고객 담당"))
            db.commit()
        d = self.detail(d["id"])
        s4 = self.step(d, 4)
        self.assertEqual((s4["status"], "dry-run" in s4["hint"]), ("todo", True))
        self.assertNotEqual(d["status"], "done")
        # dry-run 으로 끝난 run 은 site-runs 생성으로 바꿔 연결할 수 있다
        run_body = {"mode": "create", "target": "internal", "site": SITE, "user": "onbshop", "db_type": "postgresql",
                    "dns_mode": "skip", "onboarding_id": d["id"]}
        status, data = self.call("POST", "", run_body, base="/api/managed/site-runs")
        self.assertEqual(status, 200, data)
        self.assertEqual(self.detail(d["id"])["provision_run_id"], data["data"]["run_id"])


class CreatesiteStepTest(Base):
    """createsite 연동(JOB-2026-10-24-031) — 켜지면 5·6·7 은 연결 표식으로 계산하는 auto, 10 은 pushed 면 자동 완료."""

    def cs_link(self, run_id, status="pending", last_error=None, **ids):
        now = datetime.now()
        with self.Session() as db:
            row = db.query(ServiceLink).filter(ServiceLink.service == "createsite").first()
            if row is None:
                row = ServiceLink(service="createsite", run_id=run_id, site=SITE, params={}, reissue_attempt=0,
                                  created_at=now, updated_at=now)
                db.add(row)
            row.status, row.last_error = status, last_error
            row.external_ids = dict(row.external_ids or {}, **ids)
            db.commit()

    def setup_run(self):
        d = self.create()
        run_id = self.add_run(status="done")
        self.assertEqual(self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})[0], 200)
        return d, run_id

    def test_disabled_keeps_old_kinds(self):
        d, run_id = self.setup_run()
        self.cs_link(run_id, site_id=str(uuid.uuid4()), ssh_ok_at="2026-10-24T10:00:00", tracking_pushed=True)
        d = self.detail(d["id"])
        self.assertEqual([(self.step(d, n)["kind"], self.step(d, n)["status"]) for n in (5, 6, 7)],
                         [("manual", "todo"), ("manual", "todo"), ("pending", "pending")])
        # 10단계는 기능과 관계없이 createsite 가 반영했으면 완료로 보인다(직원이 처리하면 그 기록이 우선)
        s10 = self.step(d, 10)
        self.assertEqual((s10["kind"], s10["status"]), ("auto", "done"))

    def test_customer_accounts_off_step7(self):
        # 2026-10-25 결정: 고객 개인 계정 미발급 — 7단계는 사이트 등록(5단계)이 끝나면 한결랩 관리로 완료
        d, run_id = self.setup_run()
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True), \
                mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", False):
            self.assertEqual(self.step(self.detail(d["id"]), 7)["status"], "todo")
            self.cs_link(run_id, status="site_registered", site_id=str(uuid.uuid4()))
            s7 = self.step(self.detail(d["id"]), 7)
            self.assertEqual((s7["kind"], s7["status"]), ("auto", "done"))
            self.assertIn("kks@hankyeul.com", s7["hint"])

    def test_enabled_auto_steps(self):
        d, run_id = self.setup_run()
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True), \
                mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", True):
            d = self.detail(d["id"])
            self.assertEqual([(self.step(d, n)["kind"], self.step(d, n)["status"]) for n in (5, 6, 7)],
                             [("auto", "todo"), ("auto", "todo"), ("auto", "todo")])
            self.assertEqual(d["progress"]["total"], 12)  # 14 - 해당 없음 1(3단계) - 준비 중 1(11단계)
            # API 등록 전에는 직접 완료도 받는다(manual_ok) — createsite 에 손으로 만든 사이트는 API 로 다시 못 만든다
            self.assertEqual([self.step(d, n).get("manual_ok") for n in (5, 6, 7)], [True, True, True])
            self.assertEqual(self.call("POST", f"/{d['id']}/steps/5/done", {})[0], 200)
            self.assertEqual(self.call("POST", f"/{d['id']}/steps/5/reopen")[0], 200)
            self.assertEqual(self.call("POST", f"/{d['id']}/steps/5/reopen")[0], 409)  # 기록 없음
            self.cs_link(run_id, status="error", last_error="conflict")
            self.assertEqual(self.step(self.detail(d["id"]), 5)["status"], "error")
            self.cs_link(run_id, status="site_registered", site_id=str(uuid.uuid4()))
            d = self.detail(d["id"])
            self.assertEqual([self.step(d, n)["status"] for n in (5, 6, 7)], ["done", "todo", "todo"])
            # API 로 등록한 뒤에는 연결 상태로만 본다
            self.assertEqual([self.step(d, n).get("manual_ok") for n in (5, 6, 7)], [None, None, None])
            for no in (5, 6, 7):
                self.assertEqual(self.call("POST", f"/{d['id']}/steps/{no}/done", {})[0], 409)
            # 설치 run 진행 중 → 6 진행 중(링크는 설치 run)
            pk = self.add_run(status="running", params={"mode": "pubkey", "dry_run": False})
            self.set_run(pk, mode="pubkey")
            self.cs_link(run_id, status="key_issued", pubkey_run_id=pk, public_key_fingerprint="SHA256:" + "A" * 43)
            s6 = self.step(self.detail(d["id"]), 6)
            self.assertEqual((s6["status"], s6["link"]), ("in_progress", {"type": "site_run", "id": pk}))
            # 고객 계정은 ③ 없이도 할 수 있지만 6 은 ssh_ok_at 이 있어야 완료
            self.set_run(pk, status="error", error_code="bad_params")
            self.cs_link(run_id, status="customer_linked", admin_id=str(uuid.uuid4()), member_linked=True)
            d = self.detail(d["id"])
            self.assertEqual([self.step(d, n)["status"] for n in (5, 6, 7)], ["done", "error", "in_progress"])
            self.cs_link(run_id, status="invited", ssh_ok_at="2026-10-24T10:00:00", invite_sent_at="2026-10-24T10:05:00")
            d = self.detail(d["id"])
            self.assertEqual([self.step(d, n)["status"] for n in (5, 6, 7)], ["done", "done", "done"])
            self.assertEqual(self.step(d, 10)["status"], "todo")
            self.cs_link(run_id, status="invited", tracking_pushed=True)
            s10 = self.step(self.detail(d["id"]), 10)
            self.assertEqual((s10["status"], s10["hint"]), ("done", "createsite 가 추적 스크립트를 자동 반영했습니다."))
            # 다른 run 이 만든 createsite 연결이면 이 온보딩 것이 아니다
            with self.Session() as db:
                db.query(ServiceLink).filter(ServiceLink.service == "createsite").update({ServiceLink.run_id: str(uuid.uuid4())})
                db.commit()
            d = self.detail(d["id"])
            self.assertEqual([self.step(d, n)["status"] for n in (5, 6, 7)], ["error", "error", "error"])
            self.assertEqual(self.step(d, 10)["status"], "todo")

    def test_external_ssh_step_pending(self):
        d = self.create(hosting="E")
        run_id = self.add_run(status="done", target="external")
        self.assertEqual(self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})[0], 200)
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True), \
                mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", True):
            # 외부 사이트 등록은 host key 형식이 run 결과에 없어 아직 안 된다 — 5·6·7 모두 준비 중(세지 않음)
            d0 = self.detail(d["id"])
            self.assertEqual([(self.step(d0, n)["kind"], self.step(d0, n)["status"]) for n in (5, 6, 7)],
                             [("auto", "pending")] * 3)
            self.cs_link(run_id, status="error", last_error="host_key_type_unknown")
            self.assertEqual([self.step(self.detail(d["id"]), n)["status"] for n in (5, 6, 7)], ["pending"] * 3)
            self.cs_link(run_id, status="site_registered", last_error=None, site_id=str(uuid.uuid4()))
            d1 = self.detail(d["id"])
        s6 = self.step(d1, 6)
        # 외부 키 등록은 아직 없다 — 준비 중(진행률에서 빠져 온보딩이 끝날 수 있다)
        self.assertEqual((s6["kind"], s6["status"]), ("auto", "pending"))
        self.assertEqual([self.step(d1, n)["status"] for n in (5, 7)], ["done", "todo"])  # 등록됐으면 그대로 계산

    def test_external_with_host_key_type_can_register(self):
        # 러너가 run 결과에 host key 형식을 남기면(JOB-2026-11-05-022) 5·7 은 내부와 같이 계산, 6 은 계속 준비 중
        d = self.create(hosting="E")
        run_id = self.add_run(status="done", target="external", result={"host_key_type": "ssh-ed25519"})
        self.assertEqual(self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})[0], 200)
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True):
            d0 = self.detail(d["id"])
            self.assertEqual([self.step(d0, n)["status"] for n in (5, 6, 7)], ["todo", "pending", "todo"])
            self.cs_link(run_id, status="error", last_error="ssh_failed")
            self.assertEqual(self.step(self.detail(d["id"]), 5)["status"], "error")
            self.cs_link(run_id, status="site_registered", last_error=None, site_id=str(uuid.uuid4()))
            d1 = self.detail(d["id"])
        self.assertEqual([self.step(d1, n)["status"] for n in (5, 6, 7)], ["done", "pending", "done"])

    def test_external_known_server_ssh_step_computed(self):
        # 알려진 외부 서버(alias)면 6단계(SSH 키 설치)도 내부처럼 계산(JOB-2026-11-05-023)
        d = self.create(hosting="E")
        run_id = self.add_run(status="done", target="external", result={"host_key_type": "ssh-ed25519"},
                              params={"db_type": "postgresql", "dry_run": False, "host_fingerprint": "SHA256:" + "Z" * 43,
                                      "ext": {"alias": "dc", "ip": "211.233.206.72", "port": 22, "user": "root"}})
        self.assertEqual(self.call("POST", f"/{d['id']}/link-site-run", {"run_id": run_id})[0], 200)
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True):
            self.assertEqual(self.step(self.detail(d["id"]), 6)["status"], "todo")
            self.cs_link(run_id, status="site_registered", last_error=None, site_id=str(uuid.uuid4()))
            self.assertEqual(self.step(self.detail(d["id"]), 6)["status"], "todo")
            self.cs_link(run_id, status="ssh_ok", ssh_ok_at="2026-11-05T19:00:00")
            self.assertEqual(self.step(self.detail(d["id"]), 6)["status"], "done")

    def test_manual_rows_before_enabling_are_kept(self):
        # 연동을 켜기 전에 직원이 5·6 을 직접 완료했다 → 켠 뒤에도 완료로 남고 되돌릴 수 있다
        d, run_id = self.setup_run()
        for no in (5, 6):
            self.assertEqual(self.call("POST", f"/{d['id']}/steps/{no}/done", {"note": "createsite 에 직접 등록"})[0], 200)
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True), \
                mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", True):
            d1 = self.detail(d["id"])
            self.assertEqual([(self.step(d1, n)["kind"], self.step(d1, n)["status"]) for n in (5, 6)],
                             [("manual", "done"), ("manual", "done")])
            self.assertEqual(self.step(d1, 5)["note"], "createsite 에 직접 등록")
            self.assertIsNotNone(self.step(d1, 5)["done_at"])
            # API 로 등록된 뒤에도 직원 기록이 우선(되돌리면 연결 상태 계산으로 돌아간다)
            self.cs_link(run_id, status="site_registered", site_id=str(uuid.uuid4()))
            self.assertEqual(self.step(self.detail(d["id"]), 6)["status"], "done")
            status, d2 = self.call("POST", f"/{d['id']}/steps/6/reopen")
            self.assertEqual(status, 200, d2)
            s6 = self.step(self.detail(d["id"]), 6)
            self.assertEqual((s6["kind"], s6["status"]), ("auto", "todo"))
            self.assertEqual(self.call("POST", f"/{d['id']}/steps/6/done", {})[0], 409)  # 등록 뒤엔 직접 완료 안 됨

    def test_ssh_check_error_after_key_installed(self):
        # ③ 실패(host key 불일치 등)는 키 설치 뒤에만 생긴다 — '키 설치됨' 안내로 가려지면 안 된다
        d, run_id = self.setup_run()
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True), \
                mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", True):
            self.cs_link(run_id, status="key_installed", last_error="host_key_mismatch", site_id=str(uuid.uuid4()),
                         key_installed_at="2026-10-24T10:00:00", ssh_checked_at="2026-10-24T10:01:00")
            s6 = self.step(self.detail(d["id"]), 6)
            self.assertEqual((s6["status"], s6["hint"]), ("error", "host_key_mismatch"))
            self.cs_link(run_id, status="key_installed", last_error=None)
            s6 = self.step(self.detail(d["id"]), 6)
            self.assertEqual((s6["status"], s6["hint"]), ("in_progress", "키 설치됨 — run 화면에서 SSH 확인을 누르세요."))

    def test_dry_run_pubkey_hint(self):
        # ONBOARDING_DRY_RUN 이 켜져 있으면 설치 run 도 dry-run — 왜 ③ 이 안 열리는지 안내한다
        d, run_id = self.setup_run()
        pk = self.add_run(status="done", params={"mode": "pubkey", "dry_run": True})
        self.set_run(pk, mode="pubkey", result={"action": "added", "dry_run": True})
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True), \
                mock.patch.object(settings, "CREATESITE_CUSTOMER_ACCOUNTS_ENABLED", True):
            self.cs_link(run_id, status="key_issued", site_id=str(uuid.uuid4()), pubkey_run_id=pk,
                         public_key_fingerprint="SHA256:" + "A" * 43)
            s6 = self.step(self.detail(d["id"]), 6)
        self.assertEqual(s6["status"], "todo")
        self.assertIn("ONBOARDING_DRY_RUN", s6["hint"])

    def test_pubkey_run_not_linkable(self):
        d = self.create()
        pk = self.add_run(status="done")
        self.set_run(pk, mode="pubkey")
        status, data = self.call("POST", f"/{d['id']}/link-site-run", {"run_id": pk})
        self.assertEqual(status, 422, data)


class DisabledTest(Base):
    def test_writes_409_when_disabled_reads_ok(self):
        d = self.create()
        with mock.patch.object(settings, "ONBOARDING_ENABLED", False):
            for method, path, payload in [("POST", "", self.body(site_name="new.hankyeul.com")),
                                          ("PATCH", f"/{d['id']}", {"memo": "x"}),
                                          ("POST", f"/{d['id']}/steps/5/done", {}),
                                          ("POST", f"/{d['id']}/steps/5/reopen", None),
                                          ("POST", f"/{d['id']}/link-site-run", {"run_id": str(uuid.uuid4())}),
                                          ("POST", f"/{d['id']}/cancel", {})]:
                status, data = self.call(method, path, payload)
                self.assertEqual(status, 409, path)
                self.assertIn("disabled", data["detail"])
            self.assertEqual(self.call("GET", "")[0], 200)
            self.assertEqual(self.call("GET", f"/{d['id']}")[0], 200)

    def test_write_area_and_admin_required(self):
        d = self.create()
        with mock.patch.object(settings, "MANAGED_WRITE_AREAS", ""):
            self.assertEqual(self.call("POST", f"/{d['id']}/steps/5/done", {})[0], 409)
            self.assertEqual(self.call("GET", f"/{d['id']}")[0], 200)  # 조회는 쓰기 영역과 무관
        self.staff = SimpleNamespace(id=8, is_superuser=0, previlege="2", is_active=True)
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff
        self.assertEqual(self.call("GET", "")[0], 403)


class DraftJobTest(Base):
    def setUp(self):
        super().setUp()
        now = datetime.now()
        with self.Session() as db:
            db.add(Estimate(seq=3, company_id=2))
            db.add_all([
                EstimateContract(seq=1, company_id=1, status="4", contract_title="쇼핑몰 구축", customer_signed_at=now),
                EstimateContract(seq=2, company_id=None, estimate_id=3, status="6", manager_signed_at=now),  # 견적 업체
                EstimateContract(seq=3, company_id=1, status="3", updated_at=now),  # 발송 — 대상 아님
                EstimateContract(seq=4, company_id=1, status="4", customer_signed_at=now - timedelta(days=60)),  # 오래됨
                EstimateContract(seq=5, company_id=None, status="4", customer_signed_at=now),  # 업체 없음
            ])
            db.commit()

    def run_job(self, dry_run=False):
        with self.Session() as db:
            ctx = JobContext(db=db, now=datetime.now(), dry_run=dry_run)
            onboarding_draft.run_onboarding_draft(ctx)
            db.commit()
            return ctx

    def test_idempotent_single_notify(self):
        self.assertIn("onboarding_draft", runner.JOBS)
        # notification_event·desktop_notification 은 BigInteger id 라 sqlite 에서 자동 번호가 안 붙는다 — 호출만 확인한다
        with mock.patch.object(svc.notify, "emit") as emit:
            self.run_job()
            self.run_job()
        self.assertEqual(emit.call_count, 2)  # 두 번 돌아도 초안당 1번
        with self.Session() as db:
            rows = db.query(Onboarding).order_by(Onboarding.contract_seq).all()
            self.assertEqual([(r.contract_seq, r.company_id, r.status, r.site_name) for r in rows],
                             [(1, 1, "draft", None), (2, 2, "draft", None)])
        calls = sorted((c.args[1], c.kwargs["ref_table"], c.kwargs["ref_id"]) for c in emit.call_args_list)
        self.assertEqual(calls, sorted(("onboarding.draft", "onboarding", r.id) for r in rows))
        self.assertIn("쇼핑몰 구축", emit.call_args_list[0].args[2])
        self.assertEqual(svc.notify.inbox.STAFF_EVENT_TITLES["onboarding.draft"], "온보딩 초안")
        self.assertEqual(svc.notify._REF_ROUTES["onboarding"].format(rows[0].id), f"/managed/onboarding/{rows[0].id}")
        d = self.detail(rows[0].id)
        self.assertEqual((d["status"], self.step(d, 1)["status"], d["contract_seq"]), ("draft", "todo", 1))
        self.assertEqual(self.step(d, 1)["link"], {"type": "contract", "id": 1})
        # 직원이 사이트 정보를 채우면 진행 중
        status, d = self.call("PATCH", f"/{rows[0].id}", {"site_name": SITE, "hosting": "I", "db_type": "none"})
        self.assertEqual((status, d["status"], self.step(d, 1)["status"]), (200, "in_progress", "done"))

    def test_contract_link_cannot_be_detached(self):
        with mock.patch.object(svc.notify, "emit") as emit:
            self.run_job()
            with self.Session() as db:
                ob_id = db.query(Onboarding.id).filter(Onboarding.contract_seq == 1).scalar()
            self.assertEqual(self.call("PATCH", f"/{ob_id}", {"contract_seq": None})[0], 409)
            with self.Session() as db:
                db.add(EstimateContract(seq=9, company_id=1, status="4", customer_signed_at=datetime.now()))
                db.commit()
            self.assertEqual(self.call("PATCH", f"/{ob_id}", {"contract_seq": 9})[0], 409)
            self.assertEqual(self.call("PATCH", f"/{ob_id}", {"contract_seq": 1, "memo": "같은 값"})[0], 200)
            self.run_job()
        self.assertEqual(emit.call_count, 3)  # 계약 1·2 + 새 계약 9 — 계약 1 은 다시 만들지 않는다
        # 비어 있던 계약서는 나중에 붙일 수 있다
        d = self.create(site_name="late.hankyeul.com")
        with self.Session() as db:
            db.add(EstimateContract(seq=12, company_id=1, status="3"))
            db.commit()
        status, d = self.call("PATCH", f"/{d['id']}", {"contract_seq": 12})
        self.assertEqual((status, d["contract_seq"]), (200, 12))

    def test_existing_manual_onboarding_counts(self):
        self.create(contract_seq=1)
        with mock.patch.object(svc.notify, "emit") as emit:
            self.run_job()
        self.assertEqual(emit.call_count, 1)  # 계약 2 만

    def test_disabled_and_dry_run(self):
        with mock.patch.object(settings, "ONBOARDING_ENABLED", False):
            self.assertIn("꺼짐", self.run_job().lines[0])
        ctx = self.run_job(dry_run=True)
        self.assertTrue(any("(dry-run)" in line for line in ctx.lines))
        with self.Session() as db:
            self.assertEqual(db.query(Onboarding).count(), 0)


class ModelTest(unittest.TestCase):
    def test_no_secret_columns(self):
        for table in (Onboarding.__table__, OnboardingStep.__table__):
            for col in table.c:
                self.assertIsNone(re.search(r"pass|secret|token|invite_url|pw", col.name), col.name)

    def test_ddl_and_unique(self):
        ddl = str(CreateTable(Onboarding.__table__).compile(dialect=mysql.dialect()))
        for name in ("uq_onboarding_contract_seq", "uq_onboarding_provision_run_id", "uq_onboarding_active_site"):
            self.assertIn(name, ddl)
        ddl = str(CreateTable(OnboardingStep.__table__).compile(dialect=mysql.dialect()))
        self.assertIn("CONSTRAINT uq_onboarding_step_no UNIQUE (onboarding_id, step_no)", ddl)

    def test_owned_tables_and_migration(self):
        src = open("alembic/env.py", encoding="utf-8").read()  # 테스트는 backend/ 에서 실행
        for t in ("onboarding", "onboarding_step"):
            self.assertIn(f'"{t}"', src)
        path = os.path.join("alembic", "versions", "d1a3c5e7f9b2_add_onboarding.py")
        spec = importlib.util.spec_from_file_location("mig_onboarding", path)
        mig = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mig)
        self.assertEqual((mig.revision, mig.down_revision), ("d1a3c5e7f9b2", "c9e1f3a5b7d2"))
        # 다른 revision 이 같은 부모를 두지 않는다(head 갈라짐 방지)
        for name in os.listdir(os.path.join("alembic", "versions")):
            if name.endswith(".py") and name != os.path.basename(path):
                text_ = open(os.path.join("alembic", "versions", name), encoding="utf-8").read()
                self.assertNotIn("down_revision: Union[str, Sequence[str], None] = 'c9e1f3a5b7d2'", text_, name)
        # 마이그레이션 컬럼 = 모델 컬럼
        for table in ("onboarding", "onboarding_step"):
            model_cols = {c.name for c in Onboarding.metadata.tables[table].c}
            block = open(path, encoding="utf-8").read().split(f"'{table}',", 1)[1].split("op.create", 1)[0]
            self.assertEqual(set(re.findall(r"sa\.Column\('(\w+)'", block)), model_cols, table)

    def test_metadata_create_all(self):
        engine = create_engine("sqlite://")
        Onboarding.metadata.create_all(engine, tables=[Onboarding.__table__, OnboardingStep.__table__])
        engine.dispose()
