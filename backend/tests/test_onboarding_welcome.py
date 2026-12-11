# backend/tests/test_onboarding_welcome.py
"""온보딩 13단계 통합 안내 메일 — 미리보기 판정, 발급 순서·중단 규칙, 링크 비노출, 개별 발송 회귀 (JOB-2026-10-26-003).

가짜 WealthReach·TI 는 기존 테스트의 http.server 가짜(FakeWealthreach·FakeTI)를 그대로 쓴다(클래스만 가져온다 —
그 모듈의 TestCase 를 가져오면 discover 가 여기서 또 돌린다). 메일은 send_onboarding_welcome 을 바꿔 끼워 받는다.
링크 토큰: WealthReach 는 fake.tokens, TI 는 'FAKE-TI-TOKEN-<uuid>', hcms 는 받은 메일 링크의 #token= 뒤 — 모두 명백한 가짜 값.
"""
import json
import logging
import os
import secrets as pysecrets
import tempfile
import unittest
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.endpoints.managed import onboarding as onboarding_api
from app.core.config import settings
from app.core.deps import get_current_staff
from app.db.session import get_db
from app.models.company import Company
from app.models.customer import CustomAuthUser, Estimate, EstimateContract
from app.models.customer_invite import CustomerInvite
from app.models.manager import Manager
from app.models.onboarding import Onboarding, OnboardingStep
from app.models.provision import ProvisionEvent, ProvisionRun
from app.models.service_link import ServiceLink
from app.models.staff_auth import StaffAuditLog
from app.services import crawling_link as tl
from app.services import customer_invite
from app.services import email as email_service
from app.services import onboarding_welcome as welcome
from app.services import wealthreach_client as wc
from app.services import wealthreach_link as wl
from tests.test_crawling_link import FakeTI
from tests.test_crawling_link import KEY_ID as TI_KEY_ID
from tests.test_provision_runs import asgi_call
from tests.test_wealthreach_link import KEY_ID as WR_KEY_ID
from tests.test_wealthreach_link import FakeWealthreach

SITE = "welcome-onb.hankyeul.com"
COMPANY = "통합메일테스트(주)"
EMAIL = "Ceo.Welcome@Example.co.kr"
EMAIL_NORM = EMAIL.lower()
OTHER_EMAIL = "staff2@example.co.kr"
TABLES = [Company.__table__, Manager.__table__, CustomAuthUser.__table__, Estimate.__table__, EstimateContract.__table__,
          Onboarding.__table__, OnboardingStep.__table__, ProvisionRun.__table__, ProvisionEvent.__table__,
          ServiceLink.__table__, StaffAuditLog.__table__, CustomerInvite.__table__]
ALL = ["hcms", "wealthreach", "crawling"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wr_secret = pysecrets.token_hex(32).encode()
        self.ti_secret = pysecrets.token_hex(32).encode()
        wr_path, ti_path = (os.path.join(self.tmp.name, n) for n in ("wr_secret", "ti_secret"))
        for path, sec in ((wr_path, self.wr_secret), (ti_path, self.ti_secret)):
            with open(path, "wb") as f:
                f.write(sec + b"\n")
            os.chmod(path, 0o600)
        self.wr = FakeWealthreach(self.wr_secret)
        self.ti = FakeTI(self.ti_secret)

        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Onboarding.metadata.create_all(self.engine, tables=TABLES)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True)
        self.rid = str(uuid.uuid4())
        now = datetime.now()
        with self.Session() as db:
            db.add(CustomAuthUser(id=7, username="staff7", name="김직원", password="!", is_superuser=1, is_active=True))
            db.add(Company(seq=1, name=COMPANY, ceo_email="ceo@example.com"))
            db.add(Company(seq=2, name="다른회사", ceo_email="ceo2@example.com"))
            db.add(Manager(seq=11, company_id=1, login_id="welcomeceo", name="홍대표", email=EMAIL, password=None,
                           login_permit_tf="1"))
            db.add(Manager(seq=12, company_id=1, login_id="welcome2", name="김담당", email=OTHER_EMAIL,
                           password="pbkdf2_sha256$fake$not-a-real-hash", login_permit_tf="1"))
            db.add(Manager(seq=13, company_id=2, login_id="othercorp", name="남의회사", email="x@other.co.kr"))
            db.add(Onboarding(id=5, company_id=1, site_name=SITE, hosting="I", db_type="postgresql",
                              provision_run_id=self.rid, status="in_progress", created_at=now, updated_at=now))
            db.add(ProvisionRun(id=self.rid, mode="create", target="internal", site=SITE, status="done",
                                preflight_only=False, last_completed_step=9,
                                params={"site": SITE, "dry_run": False, "tls_www": False}, result={},
                                onboarding_seq=5, created_by=7, created_at=now, updated_at=now))
            db.commit()

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = FastAPI()
        self.app.include_router(onboarding_api.router, prefix="/api/managed")
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff

        self.mails: list[tuple] = []
        self.single_mails: list[tuple] = []
        self.mail_error: Exception | None = None

        def fake_welcome(to_email, customer_name, company_name, site_url, sections):
            if self.mail_error is not None:
                raise self.mail_error
            self.mails.append((to_email, customer_name, company_name, site_url, [dict(s) for s in sections]))

        def fake_single(kind):
            def f(to_email, company_name, url, expires_label):
                self.single_mails.append((kind, to_email, url))
            return f

        self.patches = [
            mock.patch.object(settings, "ONBOARDING_ENABLED", True),
            mock.patch.object(settings, "ONBOARDING_WELCOME_MAIL_ENABLED", True),
            mock.patch.object(settings, "MANAGED_WRITE_AREAS", "onboarding"),
            mock.patch.object(settings, "WEALTHREACH_PROVISION_ENABLED", True),
            mock.patch.object(settings, "WEALTHREACH_PROVISION_URL", self.wr.url),
            mock.patch.object(settings, "WEALTHREACH_PROVISION_SECRET_FILE", wr_path),
            mock.patch.object(settings, "WEALTHREACH_PROVISION_KEY_ID", WR_KEY_ID),
            mock.patch.object(settings, "CRAWLING_PROVISION_ENABLED", True),
            mock.patch.object(settings, "CRAWLING_PROVISION_URL", self.ti.url),
            mock.patch.object(settings, "CRAWLING_PROVISION_SECRET_FILE", ti_path),
            mock.patch.object(settings, "CRAWLING_PROVISION_KEY_ID", TI_KEY_ID),
            mock.patch.object(wc, "RETRY_BACKOFF_SECONDS", (0, 0)),
            mock.patch.object(email_service, "send_onboarding_welcome", fake_welcome),
            mock.patch.object(email_service, "send_wealthreach_invite", fake_single("wr")),
            mock.patch.object(email_service, "send_ti_invite", fake_single("ti")),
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
        self.wr.close()
        self.ti.close()
        self.engine.dispose()
        self.tmp.cleanup()

    # ── 도우미 ──
    def call(self, method, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers, raw = asgi_call(self.app, method, "/api/managed/onboarding/5" + path, body)
        self.raw_responses.append(raw)
        return status, (json.loads(raw) if raw else None)

    def preview(self, manager_seq=None):
        status, data = self.call("GET", "/welcome" + (f"?manager_seq={manager_seq}" if manager_seq else ""))
        self.assertEqual(status, 200, data)
        return {s["key"]: s for s in data["services"]}, data

    def send(self, services=None, manager_seq=11):
        return self.call("POST", "/welcome", {"manager_seq": manager_seq, "services": ALL if services is None else services})

    def connect_wr(self):
        with self.Session() as db:
            wl.create_company(db, self.rid, 7, {"company_name": COMPANY, "company_type": "advertiser",
                                                "workspace_name": "welcome", "plan_mode": "trial"})
            db.commit()

    def invite_wr(self, email=EMAIL):
        """개별 발송으로 WealthReach 첫 초대(3.6) — 고객이 이전 링크를 가진 상태."""
        with self.Session() as db:
            wl.send_invite(db, self.rid, 7, {"email": email})
            db.commit()

    def connect_ti(self, email=EMAIL):
        with self.Session() as db:
            tl.connect(db, self.rid, 7, {"email": email, "display_name": "홍대표"})
            db.commit()

    def setup_all(self):
        self.connect_wr()
        self.invite_wr()
        self.connect_ti()
        with self.Session() as db:
            tl.send_invite(db, self.rid, 7, {"email": EMAIL})  # TI 개별 발송도 한 번(이전 링크 있음)
            db.commit()
        self.single_mails.clear()

    def link(self, service):
        with self.Session() as db:
            return db.query(ServiceLink).filter(ServiceLink.service == service, ServiceLink.site == SITE).first()

    def step13(self):
        with self.Session() as db:
            return db.query(OnboardingStep).filter(OnboardingStep.onboarding_id == 5, OnboardingStep.step_no == 13).first()

    def invites(self):
        with self.Session() as db:
            return db.query(CustomerInvite).order_by(CustomerInvite.id).all()

    def audits(self):
        with self.Session() as db:
            return [(a.action, a.detail) for a in db.query(StaffAuditLog).order_by(StaffAuditLog.id)]

    def db_dump(self) -> str:
        with self.Session() as db:
            rows = [{c.name: getattr(r, c.name) for c in r.__table__.columns}
                    for model in (ServiceLink, StaffAuditLog, ProvisionRun, Onboarding, OnboardingStep, CustomerInvite,
                                  Manager)
                    for r in db.query(model).all()]
        return json.dumps(rows, default=str, ensure_ascii=False)

    def assert_no_secret(self, needle: str):
        self.assertTrue(needle)
        self.assertNotIn(needle, self.db_dump())
        self.assertNotIn(needle, "\n".join(self.log_lines))
        for raw in self.raw_responses:
            self.assertNotIn(needle.encode(), raw)

    def record_hcms_tokens(self) -> list[str]:
        """customer_invite.new_token 을 감싸 이번 발송에서 만든 hcms 토큰을 모은다(메일 함수가 실패해도 잡힌다)."""
        made: list[str] = []
        real = customer_invite.new_token

        def wrapped():
            t = real()
            made.append(t)
            return t
        p = mock.patch.object(customer_invite, "new_token", wrapped)
        p.start()
        self.addCleanup(p.stop)
        return made

    def assert_hcms_token_unused(self, made: list[str]):
        self.assertEqual(len(made), 1)
        self.assert_no_secret(made[0])
        with self.Session() as db:
            self.assertIsNone(customer_invite.find_valid(db, made[0]))

    def tokens_in_mail(self, mail) -> list[str]:
        out = []
        for s in mail[4]:
            url = s.get("url")
            if url:
                out.append(url.split("#", 1)[1].split("=", 1)[1])
        return out


class PreviewTest(Base):
    def test_before_links_and_flags(self):
        plans, data = self.preview()
        self.assertEqual(data["site_url"], f"https://{SITE}")
        self.assertEqual(data["manager_seq"], 11)
        self.assertEqual([r["manager_seq"] for r in data["recipients"]], [11, 12])  # 다른 업체 담당자는 없다
        self.assertEqual(plans["hcms"]["mode"], "link")
        self.assertEqual(plans["hcms"]["mode_label"], "새 설정 링크(72시간)")
        self.assertEqual((plans["wealthreach"]["mode"], plans["crawling"]["mode"]), ("excluded", "excluded"))
        self.assertIn("회사 만들기 전", plans["wealthreach"]["reason"])
        self.assertIn("연결 전", plans["crawling"]["reason"])
        self.assertNotIn("createsite", json.dumps(data))
        # 비밀번호가 있는 담당자 → 로그인 주소만
        plans, _ = self.preview(12)
        self.assertEqual((plans["hcms"]["mode"], plans["hcms"]["mode_label"]), ("login", "로그인 주소만"))
        # 연동 꺼짐
        with mock.patch.object(settings, "WEALTHREACH_PROVISION_ENABLED", False), \
                mock.patch.object(settings, "CRAWLING_PROVISION_ENABLED", False):
            plans, _ = self.preview()
        self.assertEqual((plans["wealthreach"]["reason"], plans["crawling"]["reason"]), ("연동 꺼짐", "연동 꺼짐"))
        # 다른 업체 담당자는 고를 수 없다
        self.assertEqual(self.call("GET", "/welcome?manager_seq=13")[0], 404)

    def test_service_branches(self):
        self.connect_wr()
        self.connect_ti()
        before = (len(self.wr.requests), len(self.ti.requests))
        plans, _ = self.preview()
        # 초대 전 WealthReach = 3.6 첫 초대로 새 링크, TI 해시 일치 + 비밀번호 미설정 = 새 설정 링크
        self.assertEqual((plans["wealthreach"]["mode"], plans["wealthreach"]["mode_label"]), ("link", "새 초대 링크"))
        self.assertEqual((plans["crawling"]["mode"], plans["crawling"]["mode_label"]), ("link", "새 비밀번호 설정 링크"))
        # 다른 주소: WealthReach 는 아직 해시가 없어 첫 초대 가능, TI 는 연결한 주소와 달라 제외
        plans, _ = self.preview(12)
        self.assertEqual(plans["wealthreach"]["mode"], "link")
        self.assertEqual((plans["crawling"]["mode"], plans["crawling"]["reason"]), ("excluded", "TI 에 연결한 주소와 다름"))
        self.invite_wr()
        plans, _ = self.preview(12)
        self.assertEqual((plans["wealthreach"]["mode"], plans["wealthreach"]["reason"]), ("excluded", "처음 초대한 주소와 다름"))
        plans, _ = self.preview(11)
        self.assertEqual(plans["wealthreach"]["mode"], "link")  # 해시 일치 = 3.7 재발급
        # 이미 수락(3.7 404 기록) → 로그인 주소만 / TI 비밀번호 설정함 → 로그인 주소만
        with self.Session() as db:
            row = db.query(ServiceLink).filter(ServiceLink.service == "wealthreach").one()
            row.last_error = "invite_not_reissuable"
            ti = db.query(ServiceLink).filter(ServiceLink.service == "crawling").one()
            ti.external_ids = dict(ti.external_ids, must_set_password=False)
            db.commit()
        plans, _ = self.preview()
        self.assertEqual((plans["wealthreach"]["mode"], plans["crawling"]["mode"]), ("login", "login"))
        # 미리보기는 외부 서비스를 부르지 않는다
        self.assertEqual((len(self.wr.requests), len(self.ti.requests)), (before[0] + 1, before[1]))  # +1 = invite_wr
        self.assertEqual(self.invites(), [])

    def test_disabled_409_and_detail_flag(self):
        with mock.patch.object(settings, "ONBOARDING_WELCOME_MAIL_ENABLED", False):
            status, data = self.call("GET", "/welcome")
            self.assertEqual(status, 409)
            self.assertIn("준비 중", data["detail"])
            self.assertEqual(self.send()[0], 409)
            status, d = self.call("GET", "")
            self.assertEqual((status, d["welcome_mail_enabled"]), (200, False))
        self.assertEqual(self.mails, [])
        self.assertIsNone(self.step13())
        self.assertTrue(self.call("GET", "")[1]["welcome_mail_enabled"])

    def test_write_area_required(self):
        with mock.patch.object(settings, "MANAGED_WRITE_AREAS", ""):
            self.assertEqual(self.call("GET", "/welcome")[0], 409)
            self.assertEqual(self.send(["hcms"])[0], 409)
        self.staff = SimpleNamespace(id=8, is_superuser=0, previlege="2", is_active=True)
        self.assertEqual(self.send(["hcms"])[0], 403)
        self.assertEqual(self.mails, [])


class SendTest(Base):
    def test_happy_path_each_link_once(self):
        self.setup_all()
        with self.Session() as db:
            customer_invite.issue(db, 11, 7)  # 예전 개별 초대(살아 있음)
            db.commit()
        wr_reissue, ti_reinvite, ti_get = len(self.wr.of("reissue")), len(self.ti.of("reinvite")), len(self.ti.of("tenant"))
        wr_attempt = self.link("wealthreach").reissue_attempt
        status, data = self.send()
        self.assertEqual(status, 200, data)
        # WealthReach 3.7 1회, TI GET 1회 → reinvite 1회, 메일 1통
        self.assertEqual(len(self.wr.of("reissue")), wr_reissue + 1)
        self.assertEqual(len(self.wr.of("invitation")), 1)  # 3.6 은 개별 발송 때 한 번뿐
        self.assertEqual(len(self.ti.of("tenant")), ti_get + 1)
        self.assertEqual(len(self.ti.of("reinvite")), ti_reinvite + 1)
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.single_mails, [])
        to, name, company, site_url, sections = self.mails[0]
        self.assertEqual((to, name, company, site_url), (EMAIL_NORM, "홍대표", COMPANY, f"https://{SITE}"))
        self.assertEqual([s["name"] for s in sections], [welcome.SERVICE_LABELS[k] for k in ALL])
        self.assertTrue(all(s.get("url") for s in sections))
        self.assertTrue(sections[0]["url"].startswith(f"{settings.PUBLIC_BASE_URL}/invite#token="))
        self.assertIn(self.wr.tokens[-1], sections[1]["url"])
        self.assertIn(self.ti.tokens[-1], sections[2]["url"])
        # hcms 초대: 메일이 나간 뒤 1건 기록, 예전 초대는 무효(issue 기존 동작)
        rows = self.invites()
        self.assertEqual(len(rows), 2)
        self.assertIsNotNone(rows[0].used_at)
        self.assertIsNone(rows[1].used_at)
        hcms_token = self.tokens_in_mail(self.mails[0])[0]
        self.assertIsNotNone(customer_invite.find_valid(self.Session(), hcms_token))
        # 연결 행: 보낸 시각만 갱신, 재발급 번호 +1
        self.assertEqual(self.link("wealthreach").reissue_attempt, wr_attempt + 1)
        self.assertIsNotNone(self.link("wealthreach").external_ids["invite_sent_at"])
        self.assertIsNone(self.link("crawling").last_error)
        # 13단계 done + 감사 로그 + hint
        row = self.step13()
        self.assertEqual(row.status, "done")
        self.assertTrue(row.note.startswith("통합 안내 메일 발송"))
        self.assertIn("c***@example.co.kr", row.note)
        step = next(s for s in data["steps"] if s["no"] == 13)
        self.assertEqual(step["status"], "done")
        self.assertTrue(step["hint"].startswith("통합 안내 메일 보냄"))
        self.assertNotIn("확인 후 완료 처리", step["hint"])  # 개별 발송 안내는 통합 발송 기록이 대신한다
        self.assertEqual(data["welcome_result"]["services"],
                         [{"key": k, "mode": "link"} for k in ALL])
        action, detail = self.audits()[-1]
        self.assertEqual(action, "onboarding.welcome")
        self.assertIn("services=hcms:link,wealthreach:link,crawling:link", detail)
        # 링크 토큰은 메일에만 — DB·로그·응답·감사 로그 어디에도 없다
        for needle in [hcms_token, *self.wr.tokens, *self.ti.tokens, EMAIL_NORM, "#token=", "invite#t="]:
            self.assert_no_secret(needle)

    def test_resend_reissues_everything(self):
        self.setup_all()
        self.assertEqual(self.send()[0], 200)
        first_row = self.step13()
        self.assertEqual(self.send()[0], 200)
        self.assertEqual(len(self.mails), 2)
        self.assertNotEqual(self.tokens_in_mail(self.mails[0]), self.tokens_in_mail(self.mails[1]))
        rows = self.invites()
        self.assertEqual([r.used_at is None for r in rows], [False, True])  # 앞 메일의 hcms 링크는 무효
        self.assertEqual(self.step13().id, first_row.id)  # 같은 행을 갱신
        self.assertEqual([a for a, _ in self.audits()].count("onboarding.welcome"), 2)

    def test_hcms_only_and_selected_subset(self):
        self.setup_all()
        status, data = self.send(["hcms", "crawling"])
        self.assertEqual(status, 200, data)
        self.assertEqual([s["name"] for s in self.mails[0][4]], [welcome.SERVICE_LABELS["hcms"], welcome.SERVICE_LABELS["crawling"]])
        self.assertEqual(len(self.wr.of("reissue")), 0)  # 뺀 서비스는 재발급하지 않는다(이전 링크 유지)

    def test_already_set_switches_to_login(self):
        self.setup_all()
        uid = self.link("crawling").external_ids["user_id"]
        self.ti.users[uid]["must_set_password"] = False  # GET 에서 드러남
        self.wr.error_code["reissue"] = (404, "provision.not_found")  # 3.7 404 = 이미 수락
        with self.Session() as db:  # 비밀번호가 있는 담당자 = hcms 로그인 주소
            db.get(Manager, 11).password = "pbkdf2_sha256$fake$not-a-real-hash"
            db.commit()
        reinvites = len(self.ti.of("reinvite"))
        status, data = self.send()
        self.assertEqual(status, 200, data)
        self.assertEqual(len(self.ti.of("reinvite")), reinvites)  # 설정됨이면 reinvite 하지 않는다
        sections = self.mails[0][4]
        self.assertEqual([s.get("url") for s in sections], [None, None, None])
        self.assertEqual([s["login_url"] for s in sections],
                         [f"{settings.PUBLIC_BASE_URL}/login", settings.WEALTHREACH_LOGIN_URL, settings.CRAWLING_LOGIN_URL])
        self.assertEqual(data["welcome_result"]["services"], [{"key": k, "mode": "login"} for k in ALL])
        self.assertEqual(self.invites(), [])
        self.assertEqual(self.link("wealthreach").last_error, "invite_not_reissuable")
        self.assertIn("로그인 주소", self.step13().note)

    def test_ti_already_activated_during_reinvite(self):
        self.setup_all()
        self.ti.error_code["reinvite"] = (409, "already_activated")
        status, data = self.send()
        self.assertEqual(status, 200, data)
        sections = self.mails[0][4]
        self.assertTrue(sections[1].get("url"))  # WealthReach 는 새 링크
        self.assertEqual(sections[2]["login_url"], settings.CRAWLING_LOGIN_URL)
        self.assertTrue(self.link("crawling").external_ids["invite_already_active"])

    def test_ti_check_failure_stops_before_any_reissue(self):
        self.setup_all()
        self.ti.error_code["tenant"] = (401, "bad_signature")
        before = (len(self.wr.of("reissue")), len(self.wr.of("invitation")))
        status, data = self.send()
        self.assertEqual(status, 409, data)
        self.assertEqual(data["detail"]["code"], "bad_signature")
        self.assertIn("TI 상태 확인에서 멈췄습니다", data["detail"]["message"])
        self.assertNotIn("더 이상 쓸 수 없으니", data["detail"]["message"])
        self.assertEqual((len(self.wr.of("reissue")), len(self.wr.of("invitation"))), before)
        self.assertEqual((self.mails, self.invites(), self.step13()), ([], [], None))
        self.assertEqual(self.audits()[-1][0], "onboarding.welcome.fail")

    def test_ti_failure_after_wr_reissue_no_mail(self):
        self.setup_all()
        attempt = self.link("wealthreach").reissue_attempt
        self.ti.error_code["reinvite"] = (404, "not_found")
        with self.Session() as db:
            customer_invite.issue(db, 11, 7)
            db.commit()
        made = self.record_hcms_tokens()
        status, data = self.send()
        self.assertEqual(status, 409, data)
        msg = data["detail"]["message"]
        self.assertIn("TI 비밀번호 설정 링크 발급에서 멈췄습니다", msg)
        self.assertIn("이전에 보낸 WealthReach 링크는 더 이상 쓸 수 없으니 다시 보내 주세요", msg)
        self.assertIn("다시 누르면 모든 링크를 새로 발급합니다", msg)
        self.assertEqual(self.mails, [])
        self.assertIsNone(self.step13())
        # 재발급 시도 번호는 commit 됐다(같은 Idempotency-Key 를 다시 쓰지 않게), hcms 예전 초대는 그대로 살아 있다
        self.assertEqual(self.link("wealthreach").reissue_attempt, attempt + 1)
        self.assertEqual([r.used_at for r in self.invites()], [None])
        action, detail = self.audits()[-1]
        self.assertEqual(action, "onboarding.welcome.fail")
        self.assertIn("stage=crawling", detail)
        for needle in self.wr.tokens + self.ti.tokens:
            self.assert_no_secret(needle)
        self.assert_hcms_token_unused(made)
        # 다시 누르면 전부 새로 발급
        del self.ti.error_code["reinvite"]
        self.assertEqual(self.send()[0], 200)
        self.assertEqual(len(self.mails), 1)

    def test_wr_failure_stops_before_ti(self):
        self.setup_all()
        self.wr.error_code["reissue"] = (401, "provision.bad_signature")
        reinvites = len(self.ti.of("reinvite"))
        status, data = self.send()
        self.assertEqual(status, 502, data)
        self.assertIn("WealthReach 초대 링크 발급에서 멈췄습니다", data["detail"]["message"])
        # 401 은 확실한 거부(WealthReach 가 처리 안 함) — 이전 링크는 살아 있다
        self.assertNotIn("무효가 됐을 수 있습니다", data["detail"]["message"])
        self.assertEqual(len(self.ti.of("reinvite")), reinvites)
        self.assertEqual((self.mails, self.invites(), self.step13()), ([], [], None))
        # 5xx(결과 불확실) — 3.7 이 처리됐을 수 있어 이전 링크가 죽었을 수 있다고 알린다
        self.wr.error_code["reissue"] = (500, "internal_error")
        status, data = self.send()
        self.assertEqual(status, 502, data)
        self.assertIn("WealthReach 의 이전 링크도 무효가 됐을 수 있습니다", data["detail"]["message"])
        self.assertEqual(self.mails, [])

    def test_mail_failure(self):
        self.setup_all()
        with self.Session() as db:
            customer_invite.issue(db, 11, 7)
            db.commit()
        self.mail_error = OSError(f"smtp down {EMAIL_NORM}")
        made = self.record_hcms_tokens()
        with self.assertLogs("app.services.onboarding_welcome", level="WARNING") as cm:
            status, data = self.send()
        self.assertEqual(status, 502, data)
        self.assertEqual(cm.output, ["WARNING:app.services.onboarding_welcome:onboarding welcome mail failed: OSError"])
        msg = data["detail"]["message"]
        self.assertIn("안내 메일 발송에서 멈췄습니다", msg)
        self.assertIn("이전에 보낸 WealthReach·TI 링크는 더 이상 쓸 수 없으니", msg)
        self.assertEqual([r.used_at for r in self.invites()], [None])  # 토큰 기록 안 함 → 예전 초대 그대로
        self.assertIsNone(self.step13())
        self.assertEqual((self.link("wealthreach").last_error, self.link("crawling").last_error),
                         ("invite_mail_failed", "invite_mail_failed"))
        for needle in self.wr.tokens + self.ti.tokens + [EMAIL_NORM]:
            self.assert_no_secret(needle)
        self.assert_hcms_token_unused(made)

    def test_precheck_failure_keeps_old_link(self):
        """WealthReach 를 부르기 전에 멈춘 실패 — 이전 링크는 살아 있다('무효가 됐을 수 있음' 없음)."""
        self.setup_all()
        with self.Session() as db:
            link = db.query(ServiceLink).filter(ServiceLink.service == "wealthreach").first()
            link.params = {k: v for k, v in (link.params or {}).items() if k != "company_type"}
            db.commit()
        before = len(self.wr.of("reissue"))
        status, data = self.send()
        self.assertEqual(status, 409, data)
        msg = data["detail"]["message"]
        self.assertEqual(data["detail"]["code"], "company_required")
        self.assertNotIn("무효가 됐을 수 있습니다", msg)
        self.assertNotIn("더 이상 쓸 수 없으니", msg)
        self.assertEqual(len(self.wr.of("reissue")), before)
        self.assertEqual(self.mails, [])
        # TI 의 부르기 전 확인 실패도 같은 표시
        with self.Session() as db:
            ti = db.query(ServiceLink).filter(ServiceLink.service == "crawling").first()
            with self.assertRaises(Exception) as cm:
                tl.issue_setup_url(db, ti, OTHER_EMAIL)
            self.assertEqual(cm.exception.code, "user_email_changed")
            self.assertTrue(cm.exception.ti_definitive)
            db.rollback()

    def test_bad_response_after_reissue_reports_dead(self):
        """재발급은 성공했고 응답(링크 형식)만 거부 — 이전 링크는 확실히 죽었다고 알린다."""
        self.setup_all()
        self.wr.invite_base = "http://wealthreach.hankyeul.com/invite#t="
        status, data = self.send()
        self.assertEqual(status, 502, data)
        msg = data["detail"]["message"]
        self.assertEqual(data["detail"]["code"], "wealthreach_bad_response")
        self.assertIn("이전에 보낸 WealthReach 링크는 더 이상 쓸 수 없으니", msg)
        self.assertNotIn("무효가 됐을 수 있습니다", msg)
        self.assertEqual(self.mails, [])
        # TI 형식 거부(WealthReach 는 정상 재발급) — 둘 다 죽었다
        self.wr.invite_base = "https://wealthreach.hankyeul.com/invite#t="
        self.ti.setup_base = "http://crawling.hankyeul.com/password-setup#token="
        status, data = self.send()
        self.assertEqual(status, 502, data)
        msg = data["detail"]["message"]
        self.assertEqual(data["detail"]["code"], "invite_url_rejected")
        self.assertIn("이전에 보낸 WealthReach·TI 링크는 더 이상 쓸 수 없으니", msg)
        self.assertNotIn("무효가 됐을 수 있습니다", msg)
        self.assertEqual(self.mails, [])
        for needle in self.wr.tokens + self.ti.tokens:
            self.assert_no_secret(needle)

    def test_company_already_claimed_does_not_say_login_with_this_email(self):
        """고객이 이미 가입한 회사 — 이 주소로 가입했는지 모르므로 '이 이메일로 로그인' 대신 관리자에게 초대 요청."""
        self.connect_wr()
        self.connect_ti()
        self.wr.error_code["invitation"] = (409, "provision.company_already_claimed")
        status, data = self.send(["hcms", "wealthreach"])
        self.assertEqual(status, 200, data)
        sec = self.mails[0][4][1]
        self.assertEqual(sec["login_url"], settings.WEALTHREACH_LOGIN_URL)
        self.assertEqual(sec["note"], welcome.WR_CLAIMED_NOTE)
        self.assertNotIn(EMAIL_NORM, sec["note"])
        self.assertEqual(data["welcome_result"]["services"][1], {"key": "wealthreach", "mode": "login"})
        # 다음 미리보기·발송도 같은 안내(기록된 표시로 판정)
        svcs, _ = self.preview()
        self.assertEqual(svcs["wealthreach"]["mode"], "login")
        self.assertIn("고객이 이미 가입함", svcs["wealthreach"]["reason"])
        del self.wr.error_code["invitation"]
        status, data = self.send(["wealthreach"])
        self.assertEqual(status, 200, data)
        self.assertEqual(self.mails[1][4][0]["note"], welcome.WR_CLAIMED_NOTE)

    def test_input_rules(self):
        self.setup_all()
        self.assertEqual(self.send([])[0], 422)
        self.assertEqual(self.send(["createsite"])[0], 422)
        self.assertEqual(self.send(["hcms", "hcms"])[0], 422)
        self.assertEqual(self.send(["hcms"], manager_seq=13)[0], 404)  # 다른 업체 담당자
        # 해시가 다른 수신자: WealthReach·TI 는 제외 — 보내려 하면 409, hcms 만은 된다
        status, data = self.send(["wealthreach"], manager_seq=12)
        self.assertEqual(status, 409)
        self.assertIn("처음 초대한 주소와 다름", data["detail"])
        self.assertEqual(self.send(["crawling"], manager_seq=12)[0], 409)
        self.assertEqual(self.mails, [])
        status, data = self.send(["hcms"], manager_seq=12)
        self.assertEqual(status, 200, data)
        self.assertEqual(self.mails[0][0], OTHER_EMAIL)
        # 취소된 온보딩
        with self.Session() as db:
            db.get(Onboarding, 5).status = "cancelled"
            db.commit()
        self.assertEqual(self.send(["hcms"])[0], 409)

    def test_individual_sends_unchanged(self):
        """추출한 발급 함수 + 기존 메일 — 개별 발송은 예전과 같다(3.6 → 3.7, reinvite, already_activated)."""
        self.connect_wr()
        self.invite_wr()
        self.invite_wr()
        self.connect_ti()
        with self.Session() as db:
            tl.send_invite(db, self.rid, 7, {"email": EMAIL})
            db.commit()
        self.assertEqual([m[0] for m in self.single_mails], ["wr", "wr", "ti"])
        self.assertEqual((len(self.wr.of("invitation")), len(self.wr.of("reissue"))), (1, 1))
        self.assertIn(self.wr.tokens[-1], self.single_mails[1][2])
        self.assertIn(self.ti.tokens[-1], self.single_mails[2][2])
        self.ti.error_code["reinvite"] = (409, "already_activated")
        with self.Session() as db:
            link = tl.send_invite(db, self.rid, 7, {"email": EMAIL})
            self.assertTrue(link.external_ids["invite_already_active"])
            db.commit()
        self.assertEqual(len(self.single_mails), 3)
        self.assertEqual(self.mails, [])


class MailBodyTest(unittest.TestCase):
    def test_real_mail_body(self):
        """메일 함수 자체(SMTP 만 바꿈) — 사이트 주소, 서비스별 버튼·로그인 주소, 이스케이프, 비밀번호 없음."""
        url = 'https://x.example/invite#token=TOK-WELCOME-1&q="'
        sections = [
            {"name": "한결랩 고객 포털(HCMS)", "desc": "설명<b>", "url": url, "button_text": "비밀번호 설정하기",
             "expires": "72시간(1회용)", "note": "아이디: ceo"},
            {"name": "TI", "desc": "콘솔", "login_url": "https://crawling.hankyeul.com/", "note": "이 이메일로 로그인"},
        ]
        with mock.patch.object(email_service, "send_email_sync") as sender, self.assertNoLogs(level=logging.DEBUG):
            email_service.send_onboarding_welcome("a@b.co", "홍<대표>", "회사<주>", "https://shop.example.com", sections)
        sender.assert_called_once()
        to, subject, body = sender.call_args.args
        self.assertEqual(to, ["a@b.co"])
        self.assertNotIn("TOK-WELCOME-1", subject)
        self.assertIn('href="https://x.example/invite#token=TOK-WELCOME-1&amp;q=&quot;"', body)
        self.assertIn("https://shop.example.com", body)
        self.assertIn("홍&lt;대표&gt;", body)
        self.assertIn("회사&lt;주&gt;", body)
        self.assertIn("설명&lt;b&gt;", body)
        self.assertIn("로그인 주소:", body)
        self.assertIn("72시간(1회용)", body)
        self.assertIn("아이디: ceo", body)
        self.assertNotIn("/open?to=", body)
        self.assertNotIn("비밀번호:", body)
        self.assertIn("본 메일은 HCMS 고객관리시스템에서 자동 발송되었습니다.", body)  # _build_html 과 같은 틀
