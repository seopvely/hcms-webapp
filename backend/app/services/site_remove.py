# backend/app/services/site_remove.py
"""사이트 제거 run (incident-hub JOB-2026-10-26-012, 설계 docs/superpowers/specs/2026-10-26-hcms-site-removal.md §1·§2).

흐름: 완료된 create run 화면 [사이트 제거] → 시작 API(관리자 + 쓰기 영역 + 본인 비밀번호 + 사이트 이름 재입력)
  → mode='remove' run(queued) → 맥미니 러너가 addsite remove-* 하위 명령 실행(첫 파괴 단계 전에 delete/abort 질문)
  → done 이벤트 → (dry-run 이 아니면) hcms 기록 정리(after_remove_done).
- 1차 범위(D4): 러너로 만든 내부(web2) 사이트만 — 원래 run 이 mode=create·target=internal·done·dry-run 아님이어야 한다.
  지울 대상은 러너/addsite 가 from_run_id 의 생성 기록(~/script/state/created/<run>.json)에서만 정한다.
- params 는 원래 run 의 params/result 에서만 만든다(직원 입력 없음 — body 의 site·user 등은 버린다). 비밀값 없음.
- dry_run 기본 true(확인만). ONBOARDING_DRY_RUN 이 켜져 있으면 직원이 끄더라도 확인으로만 돈다.
- 같은 create run 을 이미 실제로 제거했으면(remove run done·dry-run 아님) 다시 시작하지 않는다(409 already_removed).
- createsite 는 원격 비활성(createsite 추가 요청 F, JOB-2026-10-28-014): 연결에 site_id 가 있고 CREATESITE_PROVISION_ENABLED 면
  연결 해제 전에 POST …/sites/{id}/deactivate 를 한 번 부른다(콘텐츠는 createsite 가 보관 — D1, purge 는 부르지 않는다).
  성공(이미 비활성·이미 영구 삭제 포함)이면 manual_left 에서 'createsite 사이트' 를 뺀다. 실패해도 연결은 unlinked 로 두고
  errors·manual_left 에 남긴다. 원격 호출은 savepoint 로 되돌릴 수 없으므로 savepoint 밖에서 부른다.
- 기록 정리(행 삭제 없음): service_link 3종 unlinked(WealthReach·TI 는 원격 호출 없음 — D1), 활성 온보딩 cancelled, 고객 회사 도메인 중
  URL 이 사이트명과 정확히 같은 행만 domain_status 'A' → 'I'(Hub domain_sync 가 'A' 만 되살린다).
  정리가 실패해도 run 은 done 그대로다 — 실패 내용은 run.result.hcms_cleanup.errors 에 한국어로 남긴다.
- 비밀번호는 검증에만 쓰고 저장·감사·로그·응답·예외 메시지에 넣지 않는다.
"""
import json
import logging
from datetime import datetime
from typing import Any

from pydantic import Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.customer import Domain
from app.models.onboarding import Onboarding
from app.models.provision import ACTIVE_STATUSES, ProvisionRun
from app.models.service_link import UNLINKED, ServiceLink
from app.services import crawling_link as tl
from app.services import createsite_link as cl
from app.services import onboarding as onboarding_svc
from app.services import provision_runs as pr
from app.services import staff_auth
from app.services import wealthreach_link as wl

logger = logging.getLogger(__name__)

REMOVE_REASON = "사이트 제거"
# 해제 순서(설계 §2-3): WealthReach → TI → createsite
LINK_SERVICES = ((wl.SERVICE, "WealthReach"), (tl.SERVICE, "TI"), (cl.SERVICE, "createsite"))
DOMAIN_INACTIVE = "I"  # managed/domains.STATUS — A 활성 / I 비활성 / E 만료
HUB_MANUAL = "Hub 사이트 현황 비활성(is_active=0)은 수동"
CREATESITE_MANUAL = "createsite 사이트"  # 러너 REMOVE_MANUAL_LEFT 의 문구 — 원격 비활성이 끝나면 뺀다


class RemoveIn(wl.UnlinkIn):
    """reason·confirm_site·password 는 WealthReach 연결 해제와 같은 검사·같은 오류 문구. 그 밖의 키(site·user 등)는 버린다."""
    dry_run: bool = Field(True)


def require_enabled() -> None:
    if not settings.SITE_REMOVE_ENABLED:
        raise pr.ProvisionError(409, "site_remove_disabled", "사이트 제거 기능 준비 중입니다(SITE_REMOVE_ENABLED).")


def _is_real_done(r: ProvisionRun) -> bool:
    return pr.is_real_remove_done(r)


def remove_runs_of(db: Session, parent: ProvisionRun) -> list[ProvisionRun]:
    """이 create run 을 대상으로 만든 remove run(최근 것부터). from_run_id 는 JSON 안이라 Python 에서 거른다."""
    rows = (db.query(ProvisionRun)
            .filter(ProvisionRun.site == parent.site, ProvisionRun.mode == "remove")
            .order_by(ProvisionRun.created_at.desc(), ProvisionRun.id).limit(50).all())
    return [r for r in rows if (r.params or {}).get("from_run_id") == parent.id]


def removed_run(db: Session, parent: ProvisionRun) -> ProvisionRun | None:
    """실제로 끝난(dry-run 아님) 제거 run — 있으면 이 사이트는 '제거됨'."""
    return next((r for r in remove_runs_of(db, parent) if _is_real_done(r)), None)


def removed_parent_ids(db: Session, run_ids: list[str]) -> dict[str, str]:
    """목록 화면용 — create run id → 그 사이트를 실제로 제거한 remove run id."""
    if not run_ids:
        return {}
    wanted = set(run_ids)
    out: dict[str, str] = {}
    for r in (db.query(ProvisionRun).filter(ProvisionRun.mode == "remove", ProvisionRun.status == "done")
              .order_by(ProvisionRun.created_at.desc()).limit(500).all()):
        src = (r.params or {}).get("from_run_id")
        if _is_real_done(r) and src in wanted and src not in out:
            out[src] = r.id
    return out


def ineligible_reason(db: Session, parent: ProvisionRun) -> tuple[str, str] | None:
    """제거를 시작할 수 없는 사유(code, 한국어). 시작할 수 있으면 None."""
    params = parent.params or {}
    if parent.mode != "create":
        return "remove_not_create", "새로 생성(create) run 에서만 제거할 수 있습니다(가져오기·SSH 키 설치·제거 run 은 1차 범위 밖)."
    if parent.preflight_only:
        return "remove_not_create", "접속 테스트 run 은 제거 대상이 아닙니다."
    if parent.target != "internal":
        return "remove_external", "외부 서버 사이트는 1차 범위 밖입니다(hcms·연동 기록만 직접 정리하세요)."
    if parent.status != "done":
        return "remove_not_done", "생성이 끝난(done) run 에서만 제거할 수 있습니다."
    if params.get("dry_run"):
        return "remove_dry_run_parent", "dry-run 으로 끝난 생성 run 이라 서버에 만든 것이 없습니다."
    if removed_run(db, parent) is not None:
        return "already_removed", "이미 제거된 사이트입니다."
    return None


def check_resume(db: Session, run: ProvisionRun) -> None:
    """실패한 remove run 재개(POST /site-runs/{id}/resume) 전 검사 — 시작 API 와 같은 관문을 다시 건다.

    - 기능 플래그(SITE_REMOVE_ENABLED)가 꺼져 있으면 409.
    - 실제(dry-run 아님) 제거 run 은 재개하지 않는다: 러너가 error run 의 상태 파일(최대 48시간)에 삭제 확인
      (remove_confirmed)을 들고 있어, 재개하면 '처음부터'여도 delete/abort 질문 없이 --confirm delete 로 다시 지운다.
      러너는 고치지 않으므로 새 제거 run 을 시작하게 한다(새 run 은 상태 파일이 없어 확인 질문을 다시 받는다).
    - 확인(dry-run) run 은 원래 run 이 아직 제거 가능할 때만(이미 제거됨·원래 run 이 바뀜 등이면 409)."""
    require_enabled()
    if not (run.params or {}).get("dry_run"):
        raise pr.ProvisionError(409, "remove_resume_blocked",
                                "실제 제거 작업은 재개하지 않습니다 — 원래 생성 작업 화면에서 [사이트 제거]를 새로 시작하세요"
                                "(삭제 확인을 다시 받습니다).")
    src = (run.params or {}).get("from_run_id")
    parent = db.get(ProvisionRun, src) if isinstance(src, str) and pr.is_uuid(src) else None
    if parent is None:
        raise pr.ProvisionError(409, "remove_not_create", "원래 생성 run 을 찾을 수 없어 재개할 수 없습니다.")
    bad = ineligible_reason(db, parent)
    if bad is not None:
        raise pr.ProvisionError(409, *bad)


def build_params(parent: ProvisionRun, dry_run: bool) -> dict:
    """러너 steps._validate_remove_params 계약(site·user·from_run_id·db_type·target·dry_run). 원래 run 값만 쓴다."""
    p, res = parent.params or {}, parent.result or {}
    user = res.get("ssh_username") or res.get("user") or p.get("user")
    if not isinstance(user, str) or not pr.USER_RE.fullmatch(user):
        raise pr.ProvisionError(409, "remove_params_invalid", "원래 run 의 계정 정보가 올바르지 않아 제거할 수 없습니다.")
    db_type = p.get("db_type") or res.get("db_engine")
    if db_type not in ("postgresql", "mysql", "none"):
        raise pr.ProvisionError(409, "remove_params_invalid", "원래 run 의 DB 종류를 알 수 없어 제거할 수 없습니다.")
    return {"mode": "remove", "target": "internal", "site": parent.site, "user": user, "from_run_id": parent.id,
            "db_type": db_type, "dry_run": bool(dry_run)}


def start_remove(db: Session, run_id: str, staff_id: int | None, req: RemoveIn,
                 now: datetime | None = None) -> ProvisionRun:
    """원래 create run(run_id) 의 사이트를 지우는 remove run 을 만든다. 비밀번호 확인은 호출자(엔드포인트)가 먼저 했다."""
    require_enabled()
    parent = pr.get_run(db, run_id)
    if not req.confirm_site or req.confirm_site != (parent.site or "").lower():
        raise pr.ProvisionError(422, "confirm_site_mismatch", "확인용 사이트 이름이 이 run 의 사이트와 다릅니다.")
    bad = ineligible_reason(db, parent)
    if bad is not None:
        raise pr.ProvisionError(409, *bad)
    dry_run = bool(req.dry_run) or bool(settings.ONBOARDING_DRY_RUN)
    return pr.create_remove_run(db, parent, staff_id, build_params(parent, dry_run), now=now)


def status_view(db: Session, run_id: str) -> dict:
    """create run 화면의 [사이트 제거] 상태. remove run 이면 그 원래 run 기준으로 본다."""
    run = pr.get_run(db, run_id)
    parent = run
    if run.mode == "remove":
        src = (run.params or {}).get("from_run_id")
        parent = db.get(ProvisionRun, src) if isinstance(src, str) and pr.is_uuid(src) else None
    runs = remove_runs_of(db, parent) if parent is not None else []
    bad = ineligible_reason(db, parent) if parent is not None else ("not_found", "원래 run 을 찾을 수 없습니다.")
    done = next((r for r in runs if _is_real_done(r)), None)
    checked = next((r for r in runs if r.status == "done" and (r.params or {}).get("dry_run")), None)
    active = next((r for r in runs if r.status in ACTIVE_STATUSES), None)
    return {
        "enabled": bool(settings.SITE_REMOVE_ENABLED),
        "forced_dry_run": bool(settings.ONBOARDING_DRY_RUN),
        "from_run_id": parent.id if parent is not None else None,
        "eligible": bad is None,
        "reason_code": bad[0] if bad else None,
        "reason": bad[1] if bad else None,
        "removed_run_id": done.id if done else None,
        "removed_at": pr._iso(done.updated_at) if done else None,
        "checked_run_id": checked.id if checked else None,
        "active_run_id": active.id if active else None,
        "runs": [pr.run_summary(r) for r in runs[:10]],
    }


# ── 완료 뒤 hcms 기록 정리 ───────────────────────────────────────────────

def _norm_url(v: Any) -> str:
    """정확 비교용 — 앞뒤 공백·대소문자·http(s):// ·끝 '/' 만 무시한다(www. 등 다른 차이는 다른 이름)."""
    s = str(v or "").strip().lower()
    for prefix in ("https://", "http://"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    return s.rstrip("/")


def _domain_urls(d: Domain) -> set[str]:
    urls = [d.domain_url, d.domain_url_second, d.domain_url_third, d.domain_url_fourth, d.domain_url_fifth]
    if d.domain_urls:
        try:
            parsed = json.loads(d.domain_urls)
            if isinstance(parsed, list):
                urls.extend(parsed)
        except ValueError:
            pass
    return {_norm_url(u) for u in urls if u and u != "None"}


def _site_onboarding(db: Session, site: str, from_run: ProvisionRun | None) -> Onboarding | None:
    """사이트의 온보딩 — 활성 행 우선, 없으면 원래 run 에 연결됐던 행, 그다음 같은 사이트의 최근 행(회사 판정용)."""
    ob = (db.query(Onboarding).filter(Onboarding.site_name == site, Onboarding.status != "cancelled")
          .order_by(Onboarding.id.desc()).first())
    if ob is None and from_run is not None and from_run.onboarding_seq:
        ob = db.get(Onboarding, from_run.onboarding_seq)
    if ob is None:
        ob = db.query(Onboarding).filter(Onboarding.site_name == site).order_by(Onboarding.id.desc()).first()
    return ob


def _active_links(db: Session, site: str) -> list[ServiceLink]:
    order = {svc: i for i, (svc, _) in enumerate(LINK_SERVICES)}
    rows = (db.query(ServiceLink)
            .filter(ServiceLink.site == site, ServiceLink.service.in_(list(order)), ServiceLink.status != UNLINKED)
            .all())
    return sorted(rows, key=lambda r: (order.get(r.service, 99), r.id))


def _matching_domains(db: Session, company_id: int | None, site: str) -> list[Domain]:
    if not company_id:
        return []
    target = _norm_url(site)
    return [d for d in db.query(Domain).filter(Domain.company_id == company_id).order_by(Domain.seq).all()
            if target in _domain_urls(d)]


def plan(db: Session, run: ProvisionRun) -> dict:
    """정리 대상(읽기만) — dry-run 결과 화면에 '실제로 지우면 hcms 에서 바뀔 것'으로 보여 준다."""
    site = run.site
    src = (run.params or {}).get("from_run_id")
    from_run = db.get(ProvisionRun, src) if isinstance(src, str) and pr.is_uuid(src) else None
    ob = _site_onboarding(db, site, from_run)
    label = dict(LINK_SERVICES)
    return {
        "service_links": [{"service": label.get(l.service, l.service), "status": l.status} for l in _active_links(db, site)],
        "createsite": _createsite_action(cl.get_link(db, site)),
        "onboarding_id": ob.id if ob is not None and ob.status != "cancelled" else None,
        "domains": [{"seq": d.seq, "status": d.domain_status} for d in
                    _matching_domains(db, ob.company_id if ob is not None else None, site)
                    if d.domain_status in (None, "", "A")],
    }


def _createsite_action(link: ServiceLink | None) -> str | None:
    """'deactivate'(실제 제거면 부른다) | 'skip_disabled' | 'skip_no_site'(① 등록 전) | None(연결 없음)."""
    if link is None:
        return None
    if not (link.external_ids or {}).get("site_id"):
        return "skip_no_site"
    return "deactivate" if settings.CREATESITE_PROVISION_ENABLED else "skip_disabled"


def _createsite_deactivate(db: Session, run: ProvisionRun, errors: list[str]) -> dict | None:
    """연결 해제 전에 createsite 사이트 비활성(savepoint 밖, 한 번). 실패는 errors 에 한국어로(예외 원문은 넣지 않는다).

    러너의 done 이벤트 요청 안에서 돌므로 짧게 부른다(cl.deactivate_for_removal 의 제한 시간·재시도 1회). 실패해도 연결은
    unlinked 로 가고 'createsite 사이트' 가 manual_left 에 남는다 — 다시 부를 때는 같은 키(onb-<제거 run>-rm-site)를 쓴다."""
    try:
        link = cl.get_link(db, run.site)
        action = _createsite_action(link)
        if action != "deactivate":
            return {"status": action} if action else None
        out = cl.deactivate_for_removal(link, run.id, REMOVE_REASON)
        db.flush()
        return out
    except pr.ProvisionError as e:
        if e.code == "site_purged":
            return {"status": "purged", "already": True}
        retry = not getattr(e, "cs_definitive", True)
        if e.code in ("conflict", "deploy_running"):  # 사이트 행 잠금 초과·배포 중 — 잠시 뒤 다시 부르면 된다
            retry = True
        errors.append(f"createsite 사이트 비활성에 실패했습니다({e.code}) — "
                      + (f"잠시 뒤 같은 키(onb-{run.id}-rm-site)로 다시 부르거나 createsite 에서 직접 비활성하세요."
                         if retry else "createsite 에서 직접 확인하세요."))
        return {"status": "error", "code": e.code, "retryable": retry}
    except Exception as e:  # noqa: BLE001 — 정리 실패가 run 완료를 되돌리면 안 된다
        logger.warning("site_remove createsite deactivate failed (%s)", type(e).__name__)
        errors.append("createsite 사이트 비활성에 실패했습니다 — createsite 에서 직접 확인하세요.")
        return {"status": "error", "code": "internal", "retryable": False}


def _step(db: Session, errors: list[str], what: str, fn) -> Any:
    """정리 한 묶음을 savepoint 안에서. 실패하면 그 묶음만 되돌리고 한국어 사유를 남긴다(예외 원문은 넣지 않는다)."""
    sp = db.begin_nested()
    try:
        out = fn()
        db.flush()
        sp.commit()
        return out
    except Exception as e:  # noqa: BLE001 — 정리 실패가 run 완료를 되돌리면 안 된다
        sp.rollback()
        logger.warning("site_remove cleanup failed: %s (%s)", what, type(e).__name__)
        errors.append(f"{what} 정리에 실패했습니다 — 직접 확인하세요.")
        return None


def after_remove_done(db: Session, run: ProvisionRun, now: datetime | None = None) -> dict:
    """remove run 이 done 이 된 뒤 hcms 기록 정리. 호출자(러너 events 엔드포인트)는 done 을 먼저 commit 했다.

    dry-run 이면 아무것도 바꾸지 않고 정리 예정 목록만 result.hcms_cleanup 에 넣는다. 결과는 새 dict 로 바꿔 넣는다
    (JSON 컬럼을 제자리에서 고치면 저장되지 않는다)."""
    now = now or datetime.now()
    params = run.params or {}
    result = dict(run.result or {})
    if run.mode != "remove" or run.status != "done":
        return result
    if params.get("dry_run"):
        try:
            preview = plan(db, run)
        except Exception as e:  # noqa: BLE001
            logger.warning("site_remove preview failed (%s)", type(e).__name__)
            preview = None
        result["hcms_cleanup"] = {"dry_run": True, "would": preview,
                                  "note": "확인(dry-run)이라 hcms 기록은 바꾸지 않았습니다."}
        run.result = result
        db.flush()
        return result

    site, staff_id = run.site, run.created_by
    errors: list[str] = []
    src = params.get("from_run_id")
    from_run = db.get(ProvisionRun, src) if isinstance(src, str) and pr.is_uuid(src) else None
    ob = _site_onboarding(db, site, from_run)
    company_id = ob.company_id if ob is not None else None
    label = dict(LINK_SERVICES)

    def links():
        done = []
        for link in _active_links(db, site):
            wl.mark_unlinked(link, staff_id, REMOVE_REASON, now)
            done.append({"service": label.get(link.service, link.service), "run_id": link.run_id})
        return done

    def onboarding():
        if ob is None or ob.status == "cancelled":
            return None
        onboarding_svc.cancel(db, ob.id, {"reason": REMOVE_REASON}, now=now)
        return ob.id

    def domains():
        changed = []
        for d in _matching_domains(db, company_id, site):
            if d.domain_status in (None, "", "A"):
                d.domain_status, d.updated_at = DOMAIN_INACTIVE, now
                changed.append(d.seq)
        return changed

    createsite = _createsite_deactivate(db, run, errors)
    unlinked = _step(db, errors, "연동 연결(WealthReach·TI·createsite)", links)
    cancelled = _step(db, errors, "온보딩 취소", onboarding)
    changed = _step(db, errors, "도메인 상태", domains)

    cleanup = {
        "dry_run": False,
        "service_links": unlinked or [],
        "onboarding_cancelled": cancelled,
        "domains_inactivated": changed or [],
        "createsite": createsite,
        "errors": errors,
    }
    if company_id is None:
        cleanup["notes"] = ["이 사이트의 온보딩(고객 회사)이 없어 도메인 상태는 바꾸지 않았습니다 — 도메인 화면에서 직접 확인하세요."]
    manual = [m for m in (result.get("manual_left") or []) if isinstance(m, str)]
    if (createsite or {}).get("status") in ("deactivated", "purged"):
        manual = [m for m in manual if m != CREATESITE_MANUAL]
    if HUB_MANUAL not in manual:
        manual.append(HUB_MANUAL)
    result["manual_left"] = manual
    result["hcms_cleanup"] = cleanup
    run.result = result
    staff_auth.audit(db, None, "site_run.remove.cleanup", user_id=staff_id, target=f"provision_run:{run.id}",
                     detail=(f"{site} links={','.join(x['service'] for x in cleanup['service_links']) or '-'}"
                             f" createsite={(createsite or {}).get('status') or '-'}"
                             f" onboarding={cancelled or '-'} domains={','.join(map(str, changed or [])) or '-'}"
                             f" errors={len(errors)}")[:1000])
    db.flush()
    return result
