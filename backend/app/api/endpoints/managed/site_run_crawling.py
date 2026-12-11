# backend/app/api/endpoints/managed/site_run_crawling.py
"""사이트 run 의 TI(crawling) 고객사 연결 (/api/managed/site-runs/{run_id}/crawling) — 관리자 + 쓰기 영역 'onboarding'.

incident-hub JOB-2026-10-25-009(계약 = TI todevelope.md §6). WealthReach·createsite 연결 라우터와 같은 형식:
- 동작이 실패해도(TI 오류·메일 실패) 그때까지 받은 id·시도 번호·오류 코드는 commit 한다 — 다음 시도가 이어서 한다.
- 감사 로그 detail 에는 사이트·상태·결과 코드·시도 번호만 남긴다(이메일·이름·비밀번호 설정 링크 없음).
"""
from typing import Callable

from fastapi import APIRouter, Body, Depends, Request
from sqlalchemy.orm import Session

from app.api.endpoints.managed.common import require_write
from app.core.deps import require_staff_admin
from app.db.session import get_db
from app.models.customer import CustomAuthUser
from app.models.service_link import ServiceLink
from app.services import crawling_link as tl
from app.services import provision_runs as pr
from app.services import staff_auth

router = APIRouter(prefix="/site-runs", tags=["managed-site-runs"], route_class=pr.ProvisionAPIRoute,
                   dependencies=[Depends(require_staff_admin), require_write("onboarding")])


def _act(request: Request, db: Session, staff: CustomAuthUser, run_id: str, action: str,
         fn: Callable[[], ServiceLink], detail: Callable[[ServiceLink], str] | None = None) -> dict:
    target = f"provision_run:{run_id}" if pr.is_uuid(run_id) else None
    try:
        link = fn()
    except pr.ProvisionError as e:
        if target is not None and e.code != "not_found":
            link = tl.get_link(db, db.query(pr.ProvisionRun.site).filter(pr.ProvisionRun.id == run_id).scalar() or "")
            # 다른 run 의 연결이면 그 시도 번호는 이 run 것이 아니다 — 남기지 않는다
            own = link is not None and link.run_id == run_id
            extra = f" attempt={link.reissue_attempt}" if own and action == "crawling.invite" else ""
            staff_auth.audit(db, request, action + ".fail", user_id=staff.id, target=target,
                             detail=f"code={e.code}{extra}"[:1000])
        db.commit()  # 받은 id·시도 번호·last_error 를 남긴다
        raise
    staff_auth.audit(db, request, action, user_id=staff.id, target=target,
                     detail=(f"{link.site} status={link.status}" + (f" {detail(link)}" if detail else ""))[:1000])
    db.commit()
    return {"ok": True, "data": tl.link_view(link)}


@router.get("/{run_id}/crawling")
def crawling_status(run_id: str, db: Session = Depends(get_db)):
    return {"ok": True, "data": tl.status_view(db, run_id)}


@router.post("/{run_id}/crawling/connect")
def crawling_connect(run_id: str, request: Request, body: dict = Body(...),
                     staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "crawling.connect", lambda: tl.connect(db, run_id, staff.id, body),
                lambda link: "tenant={} user={}".format((link.external_ids or {}).get("tenant_id"),
                                                        (link.external_ids or {}).get("user_id")))


@router.post("/{run_id}/crawling/refresh")
def crawling_refresh(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                     db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "crawling.refresh", lambda: tl.refresh_status(db, run_id, staff.id),
                lambda link: f"must_set_password={(link.last_diagnostics or {}).get('must_set_password')}")


@router.post("/{run_id}/crawling/invite")
def crawling_invite(run_id: str, request: Request, body: dict = Body(...),
                    staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "crawling.invite", lambda: tl.send_invite(db, run_id, staff.id, body),
                lambda link: f"attempt={link.reissue_attempt}"
                             + (" already_activated" if (link.external_ids or {}).get("invite_already_active") else ""))
