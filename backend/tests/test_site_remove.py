# backend/tests/test_site_remove.py
"""사이트 제거 run — 시작 API 검사·params 출처·충돌, 러너 next, 완료 뒤 hcms 기록 정리, 비밀값 비노출 (JOB-2026-10-26-012)."""
import json
import logging
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.endpoints import internal_provision
from app.api.endpoints.managed import site_run_remove, site_runs
from app.core.config import settings
from app.core.deps import get_current_staff
from app.db.session import get_db
from app.models.customer import Domain
from app.models.onboarding import Onboarding, OnboardingStep
from app.models.provision import ProvisionEvent, ProvisionNonce, ProvisionRun
from app.models.service_link import ServiceLink
from app.models.staff_auth import StaffAuditLog
from app.services import createsite_link as cl
from app.services import onboarding as onboarding_svc
from app.services import provision_runs as pr
from app.services import site_remove
from app.services.createsite_client import CreatesiteError
from tests.test_provision_runs import Base as ProvisionBase
from tests.test_provision_runs import asgi_call
from tests.test_wealthreach_link import STAFF_PW, STAFF_PW_HASH

SITE = "test-onb.hankyeul.com"
SITE4 = "test-onb4.hankyeul.com"  # 접두어가 겹치는 다른 사이트 — 영향 없어야 한다
REMOVE_LABELS = ["사전 점검", "nginx", "인증서", "DNS", "서비스·권한", "방화벽", "DB", "계정", "정리"]
MANUAL_LEFT = ["createsite 사이트", "WealthReach 회사·트래커", "TI 고객사", "hcms 도메인 상태·Hub 비활성"]


class Base(ProvisionBase):
    def setUp(self):
        super().setUp()
        self.engine.dispose()
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        tables = [ProvisionRun.__table__, ProvisionEvent.__table__, ProvisionNonce.__table__, StaffAuditLog.__table__,
                  ServiceLink.__table__, Onboarding.__table__, OnboardingStep.__table__, Domain.__table__]
        ProvisionRun.metadata.create_all(self.engine, tables=tables)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.staff = SimpleNamespace(id=7, is_superuser=1, previlege="1", is_active=True, password=STAFF_PW_HASH)

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = FastAPI()
        self.app.include_router(internal_provision.router, prefix="/api")
        self.app.include_router(site_runs.router, prefix="/api/managed")
        self.app.include_router(site_run_remove.router, prefix="/api/managed")
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff
        self.more = [mock.patch.object(settings, "SITE_REMOVE_ENABLED", True),
                     mock.patch.object(site_runs, "stream_session_factory", self.Session)]
        for p in self.more:
            p.start()
        self.raw: list[bytes] = []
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
        for p in reversed(self.more):
            p.stop()
        super().tearDown()

    # ── 도우미 ──
    def make_run(self, site=SITE, mode="create", target="internal", status="done", dry_run=False, preflight=False,
                 onboarding_seq=None, user="testonb", db_type="postgresql"):
        rid = str(uuid.uuid4())
        now = datetime.now()
        with self.Session() as db:
            db.add(ProvisionRun(
                id=rid, mode=mode, target=target, site=site, status=status, preflight_only=preflight,
                last_completed_step=9, onboarding_seq=onboarding_seq,
                params={"mode": mode, "target": target, "site": site, "user": user, "db_type": db_type,
                        "dns_mode": "skip", "tls_www": False, "dry_run": dry_run},
                result={"ssh_username": user, "user": user, "db_engine": db_type, "dry_run": dry_run} if status == "done" else None,
                created_by=7, created_at=now, updated_at=now))
            db.commit()
        return rid

    def body(self, **kw):
        d = {"reason": "시험 사이트 정리", "confirm_site": SITE, "password": STAFF_PW}
        d.update(kw)
        return d

    def remove(self, run_id, payload):
        raw_body = json.dumps(payload).encode()
        status, headers, raw = asgi_call(self.app, "POST", f"/api/managed/site-runs/{run_id}/remove", raw_body)
        self.raw.append(raw)
        return status, (json.loads(raw) if raw else None)

    def remove_status(self, run_id):
        status, headers, raw = asgi_call(self.app, "GET", f"/api/managed/site-runs/{run_id}/remove")
        self.raw.append(raw)
        return status, json.loads(raw)

    def start(self, run_id, **kw):
        status, body = self.remove(run_id, self.body(**kw))
        self.assertEqual(status, 200, body)
        return body["data"]["run_id"]

    def runner_finish(self, run_id, result):
        status, nxt = self.runner_call("GET", "/next")
        self.assertEqual(status, 200, nxt)
        self.assertEqual(nxt["data"]["run"]["id"], run_id)
        self.assertEqual(self.event(run_id, 0, "step_start", 0)[0], 200)
        self.assertEqual(self.event(run_id, 1, "step_end", 0, {"ok": True})[0], 200)
        status, body = self.event(run_id, 2, "done", 8, {"result": result})
        self.assertEqual(status, 200, body)

    def runner_result(self, run_id, from_run_id, dry_run):
        return {"provision_run_id": run_id, "site": SITE, "mode": "remove", "target": "internal", "user": "testonb",
                "from_run_id": from_run_id,
                "removed": {"nginx": [] if dry_run else [f"web1:/etc/nginx/sites-available/{SITE}.conf"], "tls": [],
                            "dns": [], "units": [], "sudoers": [], "ufw": [], "db": [], "role": [], "users": []},
                "backup_dirs": [] if dry_run else ["/var/backups/incident-hub/JOB-2026-10-26-099/"],
                "dry_run": dry_run, "manual_left": list(MANUAL_LEFT), "site_sync": "not_run" if dry_run else "ok"}

    def seed_hcms(self, create_id):
        """service_link 3종 + 온보딩 + 도메인(정확 일치·접두 겹침·다른 회사·만료)."""
        now = datetime.now()
        with self.Session() as db:
            db.add(Onboarding(id=11, company_id=1, site_name=SITE, hosting="I", db_type="postgresql",
                              provision_run_id=create_id, status="in_progress", created_at=now, updated_at=now))
            db.add(Onboarding(id=12, company_id=1, site_name=SITE4, hosting="I", db_type="none",
                              status="in_progress", created_at=now, updated_at=now))
            for svc in ("wealthreach", "crawling", "createsite"):
                db.add(ServiceLink(service=svc, run_id=create_id, site=SITE, status="invited", external_ids={}, params={},
                                   created_at=now, updated_at=now))
                db.add(ServiceLink(service=svc, run_id=str(uuid.uuid4()), site=SITE4, status="invited", external_ids={},
                                   params={}, created_at=now, updated_at=now))
            db.add(Domain(seq=1, company_id=1, domain_url=f"https://{SITE}/", domain_status="A"))           # 레거시 칸·정확
            db.add(Domain(seq=2, company_id=1, domain_urls=json.dumps([SITE.upper(), "other.com"]), domain_status="A"))
            db.add(Domain(seq=3, company_id=1, domain_url=SITE4, domain_status="A"))                       # 접두 겹침
            db.add(Domain(seq=4, company_id=2, domain_url=SITE, domain_status="A"))                        # 다른 회사
            db.add(Domain(seq=5, company_id=1, domain_url=f"www.{SITE}", domain_status="A"))               # 다른 이름
            db.add(Domain(seq=6, company_id=1, domain_url=SITE, domain_status="E"))                        # 만료는 그대로
            db.commit()
        with self.Session() as db:
            db.query(ProvisionRun).filter(ProvisionRun.id == create_id).update({ProvisionRun.onboarding_seq: 11})
            db.commit()

    def audit_rows(self, prefix="site_run.remove"):
        with self.Session() as db:
            return [(a.action, a.target, a.detail) for a in
                    db.query(StaffAuditLog).filter(StaffAuditLog.action.like(prefix + "%")).order_by(StaffAuditLog.id).all()]


class StartTests(Base):
    def test_step_labels_match_runner(self):
        self.assertEqual(pr.STEP_LABELS["remove"], REMOVE_LABELS)
        self.assertNotIn("remove", pr.SITE_MODES)

    def test_flag_off_409(self):
        rid = self.make_run()
        with mock.patch.object(settings, "SITE_REMOVE_ENABLED", False):
            status, body = self.remove(rid, self.body())
            self.assertEqual((status, body["code"]), (409, "site_remove_disabled"))
            st, view = self.remove_status(rid)
            self.assertFalse(view["data"]["enabled"])
        with self.Session() as db:
            self.assertEqual(db.query(ProvisionRun).count(), 1)

    def test_non_admin_and_write_area(self):
        rid = self.make_run()
        self.app.dependency_overrides[get_current_staff] = lambda: SimpleNamespace(
            id=8, is_superuser=0, previlege="2", is_active=True, password=STAFF_PW_HASH)
        self.assertEqual(self.remove(rid, self.body())[0], 403)
        self.app.dependency_overrides[get_current_staff] = lambda: self.staff
        with mock.patch.object(settings, "MANAGED_WRITE_AREAS", ""):
            self.assertEqual(self.remove(rid, self.body())[0], 409)
        with self.Session() as db:
            self.assertEqual(db.query(ProvisionRun).count(), 1)

    def test_password_and_confirm_site(self):
        rid = self.make_run()
        status, body = self.remove(rid, self.body(password="wrong-pw"))
        self.assertEqual((status, body["code"]), (403, "step_up_failed"))
        status, body = self.remove(rid, self.body(confirm_site=SITE4))
        self.assertEqual((status, body["code"]), (422, "confirm_site_mismatch"))
        status, body = self.remove(rid, self.body(confirm_site=""))
        self.assertEqual((status, body["code"]), (422, "confirm_site_mismatch"))
        status, body = self.remove(rid, self.body(reason="a"))
        self.assertEqual((status, body["code"]), (422, "invalid"))
        status, body = self.remove(rid, {"confirm_site": SITE, "password": STAFF_PW})
        self.assertEqual((status, body["code"]), (422, "invalid"))
        with self.Session() as db:
            self.assertEqual(db.query(ProvisionRun).count(), 1)
        self.assertEqual([d for _, _, d in self.audit_rows("site_run.remove.fail")],
                         ["code=step_up_failed", "code=confirm_site_mismatch", "code=confirm_site_mismatch",
                          "code=invalid", "code=invalid"])
        # 대소문자·앞뒤 공백은 같은 이름으로 본다(WealthReach 해제와 같다)
        self.assertEqual(self.remove(rid, self.body(confirm_site=f"  {SITE.upper()} "))[0], 200)

    def test_rejects_non_create_or_unfinished(self):
        cases = [
            (dict(mode="import"), "remove_not_create"),
            (dict(mode="pubkey"), "remove_not_create"),
            (dict(preflight=True), "remove_not_create"),
            (dict(target="external"), "remove_external"),
            (dict(status="error"), "remove_not_done"),
            (dict(status="running"), "remove_not_done"),
            (dict(dry_run=True), "remove_dry_run_parent"),
        ]
        for kw, code in cases:
            with self.subTest(kw=kw):
                site = f"case{len(kw)}{code.replace('_', '')}.hankyeul.com"[:60]
                rid = self.make_run(site=site, **kw)
                status, body = self.remove(rid, self.body(confirm_site=site))
                self.assertEqual((status, body["code"]), (409, code), body)
                self.assertTrue(body["message"])
        rmid = self.start(self.make_run())
        status, body = self.remove(rmid, self.body())  # remove run 에서 다시 제거 시작은 안 된다
        self.assertEqual((status, body["code"]), (409, "remove_not_create"))
        status, body = self.remove(str(uuid.uuid4()), self.body())
        self.assertEqual((status, body["code"]), (404, "not_found"))

    def test_params_only_from_original_run(self):
        rid = self.make_run(user="testonb", db_type="postgresql")
        with self.Session() as db:  # result 의 ssh_username 이 params.user 보다 우선
            db.query(ProvisionRun).filter(ProvisionRun.id == rid).update(
                {ProvisionRun.result: {"ssh_username": "realuser", "db_engine": "postgresql"}})
            db.commit()
        rmid = self.start(rid, site="evil.hankyeul.com", user="root", from_run_id=str(uuid.uuid4()),
                          db_type="mysql", target="external", mode="create", params={"user": "x"})
        run = self.run_row(rmid)
        self.assertEqual((run.mode, run.target, run.site, run.status), ("remove", "internal", SITE, "queued"))
        self.assertEqual(run.params, {"mode": "remove", "target": "internal", "site": SITE, "user": "realuser",
                                      "from_run_id": rid, "db_type": "postgresql", "dry_run": True})
        self.assertEqual(run.created_by, 7)
        self.assertIsNone(run.secret_blob)
        status, detail = self.staff_call("GET", f"/{rmid}")
        self.assertEqual([s["label"] for s in detail["data"]["steps"]], REMOVE_LABELS)

    def test_dry_run_default_and_forced(self):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False):
            rid = self.make_run()
            rmid = self.start(rid)  # 기본은 확인만
            self.assertTrue(self.run_row(rmid).params["dry_run"])
            self.staff_call("POST", f"/{rmid}/cancel")
            rmid = self.start(rid, dry_run=False)
            self.assertFalse(self.run_row(rmid).params["dry_run"])
            self.staff_call("POST", f"/{rmid}/cancel")
        # 전역 dry-run 이 켜져 있으면 실제 제거를 요청해도 확인으로만 돈다
        rmid = self.start(rid, dry_run=False)
        self.assertTrue(self.run_row(rmid).params["dry_run"])
        rows = self.audit_rows("site_run.remove")
        self.assertIn(f"{SITE} remove_run={rmid} dry_run=True reason=시험 사이트 정리", [d for _, _, d in rows])

    def test_active_run_conflict(self):
        rid = self.make_run()
        self.make_run(status="queued", mode="create")  # 같은 사이트 재생성 진행 중
        status, body = self.remove(rid, self.body())
        self.assertEqual((status, body["code"]), (409, "run_active"))

    def test_second_remove_while_active_conflicts(self):
        rid = self.make_run()
        self.start(rid)
        status, body = self.remove(rid, self.body())
        self.assertEqual((status, body["code"]), (409, "run_active"))
        # 진행 중인 제거가 있으면 같은 사이트 새 생성도 막힌다
        status, body = self.staff_call("POST", "", self.internal_body(site=SITE))
        self.assertEqual((status, body["code"]), (409, "run_active"))

    def test_create_api_rejects_mode_remove(self):
        status, body = self.staff_call("POST", "", self.internal_body(mode="remove"))
        self.assertEqual((status, body["code"]), (422, "invalid"))

    def test_runner_next_gets_remove_run(self):
        rid = self.make_run()
        rmid = self.start(rid)
        status, nxt = self.runner_call("GET", "/next")
        self.assertEqual(status, 200)
        r = nxt["data"]["run"]
        self.assertEqual((r["id"], r["mode"], r["target"], r["site"], r["preflight_only"]),
                         (rmid, "remove", "internal", SITE, False))
        self.assertEqual(r["params"]["from_run_id"], rid)
        self.assertIsNone(nxt["data"]["secret_blob"])
        # 삭제 확인 질문(delete/abort) → 답변
        status, _ = self.event(rmid, 0, "input_required", 1, {"question": f"삭제 확인: {SITE} nginx conf",
                                                               "options": ["delete", "abort"], "answer_flag": "--confirm"})
        self.assertEqual(status, 200)
        self.assertEqual(self.staff_call("POST", f"/{rmid}/continue", {"answer": "deleted"})[0], 422)
        self.assertEqual(self.staff_call("POST", f"/{rmid}/continue", {"answer": "delete"})[0], 200)
        self.assertEqual(self.run_row(rmid).pending_answer, "delete")


class CleanupTests(Base):
    def link_rows(self, site):
        with self.Session() as db:
            return {r.service: (r.status, r.unlink_reason, r.unlinked_by) for r in
                    db.query(ServiceLink).filter(ServiceLink.site == site).all()}

    def domain_status(self):
        with self.Session() as db:
            return {d.seq: d.domain_status for d in db.query(Domain).all()}

    def test_dry_run_done_changes_nothing(self):
        rid = self.make_run()
        self.seed_hcms(rid)
        rmid = self.start(rid)
        self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=True))
        run = self.run_row(rmid)
        self.assertEqual(run.status, "done")
        self.assertEqual(set(v[0] for v in self.link_rows(SITE).values()), {"invited"})
        with self.Session() as db:
            self.assertEqual(db.get(Onboarding, 11).status, "in_progress")
        self.assertEqual(self.domain_status(), {1: "A", 2: "A", 3: "A", 4: "A", 5: "A", 6: "E"})
        cleanup = run.result["hcms_cleanup"]
        self.assertTrue(cleanup["dry_run"])
        self.assertEqual([x["service"] for x in cleanup["would"]["service_links"]], ["WealthReach", "TI", "createsite"])
        self.assertEqual(cleanup["would"]["onboarding_id"], 11)
        self.assertEqual([d["seq"] for d in cleanup["would"]["domains"]], [1, 2])
        self.assertEqual(run.result["manual_left"], MANUAL_LEFT)
        self.assertEqual(self.audit_rows("site_run.remove.cleanup"), [])
        st, view = self.remove_status(rid)
        self.assertEqual((view["data"]["checked_run_id"], view["data"]["removed_run_id"], view["data"]["eligible"]),
                         (rmid, None, True))

    def test_real_done_cleans_records(self):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False):
            rid = self.make_run()
            self.seed_hcms(rid)
            rmid = self.start(rid, dry_run=False)
            self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=False))
        run = self.run_row(rmid)
        self.assertEqual(run.status, "done")
        self.assertEqual(self.link_rows(SITE), {s: ("unlinked", "사이트 제거", 7) for s in ("wealthreach", "crawling", "createsite")})
        self.assertEqual(set(v[0] for v in self.link_rows(SITE4).values()), {"invited"})  # 접두 겹침 영향 없음
        with self.Session() as db:
            ob = db.get(Onboarding, 11)
            self.assertEqual((ob.status, ob.cancel_reason), ("cancelled", "사이트 제거"))
            self.assertEqual(db.get(Onboarding, 12).status, "in_progress")
        self.assertEqual(self.domain_status(), {1: "I", 2: "I", 3: "A", 4: "A", 5: "A", 6: "E"})
        cleanup = run.result["hcms_cleanup"]
        self.assertEqual((cleanup["dry_run"], cleanup["onboarding_cancelled"], cleanup["domains_inactivated"], cleanup["errors"]),
                         (False, 11, [1, 2], []))
        self.assertEqual([x["service"] for x in cleanup["service_links"]], ["WealthReach", "TI", "createsite"])
        self.assertEqual(run.result["manual_left"], MANUAL_LEFT + [site_remove.HUB_MANUAL])
        self.assertEqual(run.result["backup_dirs"], ["/var/backups/incident-hub/JOB-2026-10-26-099/"])
        # 원래 create run 은 그대로(덮어쓰지 않음), 화면·목록은 '제거됨'
        self.assertNotIn("removed", self.run_row(rid).result)
        st, view = self.remove_status(rid)
        self.assertEqual((view["data"]["removed_run_id"], view["data"]["eligible"], view["data"]["reason_code"]),
                         (rmid, False, "already_removed"))
        st, lst = self.staff_call("GET", "")
        self.assertEqual({r["id"]: r["removed_by_run_id"] for r in lst["data"]}[rid], rmid)
        status, body = self.remove(rid, self.body())
        self.assertEqual((status, body["code"]), (409, "already_removed"))
        self.assertEqual(len(self.audit_rows("site_run.remove.cleanup")), 1)

    def test_no_onboarding_skips_domains(self):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False):
            rid = self.make_run()
            with self.Session() as db:
                db.add(Domain(seq=1, company_id=1, domain_url=SITE, domain_status="A"))
                db.commit()
            rmid = self.start(rid, dry_run=False)
            self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=False))
        run = self.run_row(rmid)
        self.assertEqual(run.result["hcms_cleanup"]["service_links"], [])  # 연결 행이 없으면 건너뜀
        self.assertIsNone(run.result["hcms_cleanup"]["onboarding_cancelled"])
        self.assertEqual(self.domain_status(), {1: "A"})
        self.assertTrue(run.result["hcms_cleanup"]["notes"])

    def test_cleanup_failure_keeps_done(self):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False):
            rid = self.make_run()
            self.seed_hcms(rid)
            rmid = self.start(rid, dry_run=False)
            with mock.patch.object(onboarding_svc, "cancel", side_effect=RuntimeError("boom-detail")):
                self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=False))
        run = self.run_row(rmid)
        self.assertEqual(run.status, "done")
        cleanup = run.result["hcms_cleanup"]
        self.assertEqual(len(cleanup["errors"]), 1)
        self.assertIn("온보딩", cleanup["errors"][0])
        self.assertNotIn("boom-detail", json.dumps(run.result, ensure_ascii=False))
        self.assertEqual(set(v[0] for v in self.link_rows(SITE).values()), {"unlinked"})  # 다른 묶음은 진행
        self.assertEqual(self.domain_status()[1], "I")
        with self.Session() as db:
            self.assertEqual(db.get(Onboarding, 11).status, "in_progress")

    def test_whole_cleanup_crash_keeps_done(self):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False):
            rid = self.make_run()
            rmid = self.start(rid, dry_run=False)
            with mock.patch.object(site_remove, "after_remove_done", side_effect=RuntimeError("x")):
                self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=False))
        run = self.run_row(rmid)
        self.assertEqual(run.status, "done")
        self.assertTrue(run.result["hcms_cleanup"]["errors"])
        self.assertEqual(run.result["backup_dirs"], ["/var/backups/incident-hub/JOB-2026-10-26-099/"])

    # ── createsite 원격 비활성(추가 요청 F, JOB-2026-10-28-014) ──
    CS_SITE_ID = "94eed351-7e2b-4b4a-b1f8-642157fe8e87"

    def set_cs_site(self, create_id):
        with self.Session() as db:
            link = db.query(ServiceLink).filter(ServiceLink.service == "createsite", ServiceLink.site == SITE).one()
            link.external_ids = {"site_id": self.CS_SITE_ID}
            db.commit()

    def cs_client(self, data=None, error=None):
        calls = []

        class Fake:
            def request(self, method, path, payload=None, idempotency_key=None, template=None, allow_no_key=False):
                calls.append({"method": method, "path": path, "payload": payload, "key": idempotency_key,
                              "template": template})
                if error is not None:
                    raise error
                return data, False

        return Fake(), calls

    def cs_ok(self, already=False):
        return {"site_id": self.CS_SITE_ID, "hcms_ref": "x", "status": "deactivated", "already": already,
                "deactivated_at": "2026-10-28T09:32:11+09:00", "members_removed": 0, "purged": None,
                "left_for_incident_hub": [{"kind": "authorized_keys_marker", "value": f"templatesite-deploy-{self.CS_SITE_ID}"},
                                          {"kind": "tmux", "count": 0}, {"kind": "evil", "value": "x"},
                                          {"kind": "ai_cron", "value": "rm -rf /"}]}

    def finish_real(self, client, enabled=True):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False), \
                mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", enabled), \
                mock.patch.object(cl, "get_client", return_value=client):
            rid = self.make_run()
            self.seed_hcms(rid)
            self.set_cs_site(rid)
            rmid = self.start(rid, dry_run=False)
            self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=False))
        return rid, rmid, self.run_row(rmid)

    def test_createsite_deactivated_on_real_remove(self):
        client, calls = self.cs_client(self.cs_ok())
        rid, rmid, run = self.finish_real(client)
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual((c["method"], c["path"], c["key"]),
                         ("POST", f"/api/internal/provision/sites/{self.CS_SITE_ID}/deactivate", f"onb-{rmid}-rm-site"))
        self.assertEqual(c["payload"], {"hcms_ref": rid, "reason": "사이트 제거"})
        self.assertEqual(c["template"], "/api/internal/provision/sites/{site_id}/deactivate")
        cs = run.result["hcms_cleanup"]["createsite"]
        self.assertEqual((cs["status"], cs["already"]), ("deactivated", False))
        self.assertEqual([x["kind"] for x in cs["left_for_incident_hub"]], ["authorized_keys_marker", "tmux", "ai_cron"])
        self.assertNotIn("value", cs["left_for_incident_hub"][2])  # 형식에 안 맞는 값은 버린다
        self.assertEqual(run.result["hcms_cleanup"]["errors"], [])
        self.assertNotIn("createsite 사이트", run.result["manual_left"])
        self.assertEqual(self.link_rows(SITE)["createsite"][0], "unlinked")
        with self.Session() as db:
            link = db.query(ServiceLink).filter(ServiceLink.service == "createsite", ServiceLink.site == SITE).one()
            self.assertEqual(link.external_ids["deactivated_at"], "2026-10-28T09:32:11+09:00")
            self.assertIsNone(link.last_error)
        self.assertIn("createsite=deactivated", self.audit_rows("site_run.remove.cleanup")[0][2])

    def test_createsite_failure_keeps_manual_and_unlinks(self):
        client, calls = self.cs_client(error=CreatesiteError("createsite_unreachable", 0))
        rid, rmid, run = self.finish_real(client)
        self.assertEqual(run.status, "done")
        cleanup = run.result["hcms_cleanup"]
        self.assertEqual(cleanup["createsite"], {"status": "error", "code": "createsite_unreachable", "retryable": True})
        self.assertIn(f"onb-{rmid}-rm-site", cleanup["errors"][0])
        self.assertEqual(len(cleanup["errors"]), 1)
        self.assertIn("createsite", cleanup["errors"][0])
        self.assertIn("createsite 사이트", run.result["manual_left"])
        self.assertEqual(set(v[0] for v in self.link_rows(SITE).values()), {"unlinked"})  # 다른 정리는 진행
        self.assertEqual(self.domain_status()[1], "I")

    def test_createsite_not_found_is_error(self):
        client, _ = self.cs_client(error=CreatesiteError("not_found", 404))
        rid, rmid, run = self.finish_real(client)
        self.assertEqual(run.result["hcms_cleanup"]["createsite"],
                         {"status": "error", "code": "createsite_state_mismatch", "retryable": False})
        self.assertIn("createsite 사이트", run.result["manual_left"])

    def test_createsite_already_purged_counts_as_done(self):
        client, _ = self.cs_client(error=CreatesiteError("site_purged", 410))
        rid, rmid, run = self.finish_real(client)
        cleanup = run.result["hcms_cleanup"]
        self.assertEqual((cleanup["createsite"]["status"], cleanup["errors"]), ("purged", []))
        self.assertNotIn("createsite 사이트", run.result["manual_left"])

    def test_createsite_bad_response_is_error(self):
        client, _ = self.cs_client({"site_id": "other", "status": "deactivated"})
        rid, rmid, run = self.finish_real(client)
        self.assertEqual(run.result["hcms_cleanup"]["createsite"]["code"], "createsite_bad_response")
        self.assertIn("createsite 사이트", run.result["manual_left"])

    def test_createsite_short_client_and_lock_timeout_retryable(self):
        client, calls = self.cs_client(error=CreatesiteError("conflict", 409))
        with mock.patch.object(cl, "get_client", return_value=client) as gc:
            with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False), \
                    mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True):
                rid = self.make_run()
                self.seed_hcms(rid)
                self.set_cs_site(rid)
                rmid = self.start(rid, dry_run=False)
                self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=False))
        self.assertEqual(gc.call_args.kwargs, cl.REMOVAL_CLIENT_KW)
        cs = self.run_row(rmid).result["hcms_cleanup"]["createsite"]
        self.assertEqual((cs["code"], cs["retryable"]), ("conflict", True))

    def test_createsite_db_error_isolated(self):
        client, calls = self.cs_client(self.cs_ok())
        with mock.patch.object(cl, "get_link", side_effect=RuntimeError("db-detail")):
            rid, rmid, run = self.finish_real(client)
        cleanup = run.result["hcms_cleanup"]
        self.assertEqual(cleanup["createsite"]["status"], "error")
        self.assertEqual(calls, [])
        self.assertEqual(self.domain_status()[1], "I")  # 다른 정리는 진행
        self.assertNotIn("db-detail", json.dumps(run.result, ensure_ascii=False))

    def test_createsite_disabled_not_called(self):
        client, calls = self.cs_client(self.cs_ok())
        rid, rmid, run = self.finish_real(client, enabled=False)
        self.assertEqual(calls, [])
        self.assertEqual(run.result["hcms_cleanup"]["createsite"], {"status": "skip_disabled"})
        self.assertIn("createsite 사이트", run.result["manual_left"])
        self.assertEqual(self.link_rows(SITE)["createsite"][0], "unlinked")

    def test_dry_run_plan_shows_createsite_action(self):
        client, calls = self.cs_client(self.cs_ok())
        with mock.patch.object(settings, "CREATESITE_PROVISION_ENABLED", True), \
                mock.patch.object(cl, "get_client", return_value=client):
            rid = self.make_run()
            self.seed_hcms(rid)
            self.set_cs_site(rid)
            rmid = self.start(rid)
            self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=True))
        self.assertEqual(calls, [])
        self.assertEqual(self.run_row(rmid).result["hcms_cleanup"]["would"]["createsite"], "deactivate")

    def test_secrets_not_exposed(self):
        with mock.patch.object(settings, "ONBOARDING_DRY_RUN", False):
            rid = self.make_run()
            self.seed_hcms(rid)
            self.remove(rid, self.body(password="wrong-" + STAFF_PW))
            rmid = self.start(rid, dry_run=False)
            self.runner_finish(rmid, self.runner_result(rmid, rid, dry_run=False))
            self.remove_status(rid)
            for path in (f"/{rmid}", f"/{rid}", ""):
                self.raw.append(json.dumps(self.staff_call("GET", path)[1], ensure_ascii=False).encode())
        with self.Session() as db:
            audits = [f"{a.action} {a.target} {a.detail}" for a in db.query(StaffAuditLog).all()]
            stored = json.dumps([r.params for r in db.query(ProvisionRun).all()]
                                + [r.result for r in db.query(ProvisionRun).all()], ensure_ascii=False)
        self.assertTrue(audits)
        hay = b"\n".join(self.raw).decode() + "\n".join(audits) + "\n".join(self.log_lines) + stored
        self.assertNotIn(STAFF_PW, hay)
        self.assertNotIn("password", stored)
        self.assertNotIn(self.hmac_key.decode(), hay)



class GuardTests(Base):
    """리뷰 반영 — 실패한 remove run 재개 관문, 제거된(제거 중) 사이트 run 의 연동·온보딩 연결 거부."""

    def make_remove(self, parent_id, status="error", dry_run=False, site=SITE):
        rid = str(uuid.uuid4())
        now = datetime.now()
        with self.Session() as db:
            db.add(ProvisionRun(
                id=rid, mode="remove", target="internal", site=site, status=status, preflight_only=False,
                last_completed_step=5 if status == "error" else 8, error_code="step_failed" if status == "error" else None,
                params={"mode": "remove", "target": "internal", "site": site, "user": "testonb",
                        "from_run_id": parent_id, "db_type": "postgresql", "dry_run": dry_run},
                created_by=7, created_at=now, updated_at=now))
            db.commit()
        return rid

    def resume(self, run_id, from_="failed"):
        return self.staff_call("POST", f"/{run_id}/resume", {"from": from_})

    def test_resume_remove_flag_off_409(self):
        rid = self.make_run()
        rmid = self.make_remove(rid, dry_run=True)
        with mock.patch.object(settings, "SITE_REMOVE_ENABLED", False):
            status, body = self.resume(rmid)
        self.assertEqual((status, body["code"]), (409, "site_remove_disabled"))
        self.assertEqual(self.run_row(rmid).status, "error")
        # 켜져 있고 원래 run 이 제거 가능하면 확인(dry-run) run 은 재개된다
        self.assertEqual(self.resume(rmid)[0], 200)
        self.assertEqual(self.run_row(rmid).status, "queued")

    def test_resume_real_remove_blocked(self):
        rid = self.make_run()
        rmid = self.make_remove(rid, dry_run=False)
        for from_ in ("failed", "start"):
            status, body = self.resume(rmid, from_)
            self.assertEqual((status, body["code"]), (409, "remove_resume_blocked"))
        self.assertEqual(self.run_row(rmid).status, "error")
        self.assertEqual(self.audit_rows("site_run.resume"), [])
        # 새 제거 run 은 시작할 수 있다(새 run 이라 러너가 삭제 확인을 다시 묻는다)
        self.assertNotEqual(self.start(rid), rmid)

    def test_resume_dry_run_after_parent_removed(self):
        rid = self.make_run()
        rmid = self.make_remove(rid, dry_run=True)
        self.make_remove(rid, status="done", dry_run=False)  # 다른 run 이 이미 실제로 제거
        status, body = self.resume(rmid, "start")
        self.assertEqual((status, body["code"]), (409, "already_removed"))
        self.assertEqual(self.run_row(rmid).status, "error")

    def test_resume_other_modes_unchanged(self):
        rid = self.make_run(status="error")
        with mock.patch.object(settings, "SITE_REMOVE_ENABLED", False):
            self.assertEqual(self.resume(rid)[0], 200)

    def _links_rejected(self, rid, code):
        from fastapi import HTTPException

        from app.services import crawling_link as tl
        from app.services import createsite_link as cl
        from app.services import wealthreach_link as wl
        flags = [mock.patch.object(settings, k, True) for k in
                 ("WEALTHREACH_PROVISION_ENABLED", "CREATESITE_PROVISION_ENABLED", "CRAWLING_PROVISION_ENABLED",
                  "ONBOARDING_ENABLED")]
        for p in flags:
            p.start()
        try:
            with self.Session() as db:
                db.add(Onboarding(id=21, company_id=1, site_name=SITE, hosting="I", db_type="postgresql",
                                  status="in_progress", created_at=datetime.now(), updated_at=datetime.now()))
                db.commit()
            calls = [
                lambda db: wl.create_company(db, rid, 7, {"company_name": "시험", "admin_email": "a@example.com"}),
                lambda db: wl.issue_tracker(db, rid, 7),
                lambda db: cl.register_site(db, rid, 7),
                lambda db: cl.issue_key(db, rid, 7),  # pubkey run(지워진 계정에 키 설치)
                lambda db: tl.connect(db, rid, 7, {"email": "a@example.com"}),
            ]
            for fn in calls:
                with self.Session() as db:
                    with self.assertRaises(pr.ProvisionError) as cm:
                        fn(db)
                    self.assertEqual((cm.exception.status, cm.exception.code), (409, code))
            with self.Session() as db:
                with self.assertRaises(HTTPException) as cm:
                    onboarding_svc.link_run(db, 21, {"run_id": rid})
                self.assertEqual(cm.exception.status_code, 409)
                db.rollback()
        finally:
            for p in reversed(flags):
                p.stop()
        with self.Session() as db:
            self.assertEqual(db.query(ServiceLink).count(), 0)
            self.assertEqual(db.query(ProvisionRun).filter(ProvisionRun.mode == "pubkey").count(), 0)
            self.assertIsNone(db.get(Onboarding, 21).provision_run_id)

    def test_links_rejected_on_removed_run(self):
        rid = self.make_run()
        self.make_remove(rid, status="done", dry_run=False)
        self._links_rejected(rid, "site_removed")

    def test_links_rejected_while_remove_active(self):
        rid = self.make_run()
        self.make_remove(rid, status="running", dry_run=True)
        self._links_rejected(rid, "site_removing")

    def test_dry_run_removed_or_recreated_not_blocked(self):
        from app.services import wealthreach_link as wl
        rid = self.make_run()
        self.make_remove(rid, status="done", dry_run=True)  # 확인만 — 제거 아님
        with self.Session() as db:
            self.assertEqual(wl._eligible_run(db, rid).id, rid)
        # 실제 제거 뒤 같은 사이트를 새 create run 으로 다시 만들었으면 새 run 은 연결할 수 있다
        self.make_remove(rid, status="done", dry_run=False)
        new_rid = self.make_run()
        with self.Session() as db:
            self.assertEqual(wl._eligible_run(db, new_rid).id, new_rid)
            with self.assertRaises(pr.ProvisionError):
                wl._eligible_run(db, rid)
