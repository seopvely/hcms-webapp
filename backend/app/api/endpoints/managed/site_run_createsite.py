# backend/app/api/endpoints/managed/site_run_createsite.py
"""사이트 run 의 createsite 등록 (/api/managed/site-runs/{run_id}/createsite) — 관리자 + 쓰기 영역 'onboarding'.

incident-hub JOB-2026-10-24-031(설계서 createsite_spec §2.3). WealthReach 연결 라우터(site_run_wealthreach)와 같은 형식:
- 동작이 실패해도(createsite 오류·메일 실패) 그때까지 받은 id·시도 번호·오류 코드는 commit 한다 — 다음 시도가 이어서 한다.
- 감사 로그 detail 에는 사이트·상태·결과 코드·시도 번호만 남긴다(이메일·비밀번호 설정 링크 없음).
"""
from typing import Callable

from fastapi import APIRouter, Body, Depends, Request
from sqlalchemy.orm import Session

from app.api.endpoints.managed.common import require_write
from app.core.deps import require_staff_admin
from app.db.session import get_db
from app.models.customer import CustomAuthUser
from app.models.service_link import ServiceLink
from app.services import createsite_link as cl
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
            link = cl.get_link(db, db.query(pr.ProvisionRun.site).filter(pr.ProvisionRun.id == run_id).scalar() or "")
            # 다른 run 의 연결이면 그 시도 번호는 이 run 것이 아니다 — 남기지 않는다
            own = link is not None and link.run_id == run_id
            extra = f" attempt={link.reissue_attempt}" if own and action == "createsite.invite" else ""
            staff_auth.audit(db, request, action + ".fail", user_id=staff.id, target=target,
                             detail=f"code={e.code}{extra}"[:1000])
        db.commit()  # 받은 id·시도 번호·last_error 를 남긴다
        raise
    staff_auth.audit(db, request, action, user_id=staff.id, target=target,
                     detail=(f"{link.site} status={link.status}" + (f" {detail(link)}" if detail else ""))[:1000])
    db.commit()
    return {"ok": True, "data": cl.link_view(db, link)}


@router.get("/{run_id}/createsite")
def createsite_status(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                      db: Session = Depends(get_db)):
    # ④ 코드 배포가 진행 중이면 createsite 에서 상태를 다시 읽어 남긴다(화면이 5초마다 조회) — 끝난 순간만 감사 로그
    finished = cl.refresh_code_deploy(db, run_id)
    if finished is not None:
        ids = (cl.get_link(db, db.get(pr.ProvisionRun, run_id).site).external_ids or {})
        staff_auth.audit(db, request, "createsite.code_deploy.finish", user_id=staff.id, target=f"provision_run:{run_id}",
                         detail=f"status={finished} attempt={ids.get('code_deploy_attempt')} "
                                f"error={ids.get('code_deploy_error')} sync={ids.get('code_deploy_sync')}"[:1000])
    db.commit()
    return {"ok": True, "data": cl.status_view(db, run_id)}


@router.post("/{run_id}/createsite/register")
def createsite_register(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                        db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "createsite.register", lambda: cl.register_site(db, run_id, staff.id),
                lambda link: f"code_deploy={(link.params or {}).get('code_deploy')}")


@router.post("/{run_id}/createsite/key")
def createsite_key(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                   db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "createsite.key", lambda: cl.issue_key(db, run_id, staff.id),
                lambda link: f"pubkey_run={(link.external_ids or {}).get('pubkey_run_id')}")


@router.post("/{run_id}/createsite/ssh-test")
def createsite_ssh_test(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                        db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "createsite.ssh_test", lambda: cl.ssh_test(db, run_id, staff.id))


@router.post("/{run_id}/createsite/code-deploy")
def createsite_code_deploy(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                           db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "createsite.code_deploy", lambda: cl.code_deploy(db, run_id, staff.id),
                lambda link: "attempt={} deploy={}".format((link.external_ids or {}).get("code_deploy_attempt"),
                                                           (link.external_ids or {}).get("code_deploy_id")))


@router.post("/{run_id}/createsite/customer")
def createsite_customer(run_id: str, request: Request, body: dict = Body(...),
                        staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "createsite.customer",
                lambda: cl.link_customer(db, run_id, staff.id, body))


@router.post("/{run_id}/createsite/invite")
def createsite_invite(run_id: str, request: Request, body: dict = Body(...),
                      staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "createsite.invite", lambda: cl.send_invite(db, run_id, staff.id, body),
                lambda link: f"attempt={link.reissue_attempt}"
                             + (" already_active" if (link.external_ids or {}).get("invite_already_active") else ""))


@router.post("/{run_id}/createsite/tracking")
def createsite_tracking(run_id: str, request: Request, body: dict = Body(default_factory=dict),
                        staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "createsite.tracking",
                lambda: cl.push_tracking(db, run_id, staff.id, body),
                lambda link: "pushed={} detail={}".format((link.external_ids or {}).get("tracking_pushed"),
                                                          (link.external_ids or {}).get("tracking_push_detail")))
