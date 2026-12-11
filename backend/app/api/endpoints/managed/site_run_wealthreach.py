# backend/app/api/endpoints/managed/site_run_wealthreach.py
"""사이트 run 의 WealthReach 연결 (/api/managed/site-runs/{run_id}/wealthreach) — 관리자 + 쓰기 영역 'onboarding'.

incident-hub JOB-2026-10-24-020. 계약 = /opt/incident-hub/docs/handoff/onboarding-wealthreach.md §3.
- 동작이 실패해도(WealthReach 오류·메일 실패) 그때까지 받은 id·시도 번호·오류 코드는 commit 한다 — 다음 시도가 이어서 한다.
- 감사 로그 detail 에는 사이트·단계·결과 코드·시도 번호만 남긴다(이메일·초대 링크·스니펫 없음).
- 연결 해제(JOB-2026-10-24-025): 관리자(require_staff_admin) + 쓰기 영역 + 본인 비밀번호 재확인(step-up, 계약 삭제와 같은 정책)
  + 사이트 이름 입력 확인. WealthReach 는 부르지 않으므로 연동이 꺼져 있어도 된다. 응답은 GET 과 같은 상태 화면.
"""
from typing import Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.endpoints.managed.common import require_write, verify_step_up
from app.core.deps import require_staff_admin
from app.db.session import get_db
from app.models.customer import CustomAuthUser
from app.models.service_link import ServiceLink
from app.services import provision_runs as pr
from app.services import staff_auth
from app.services import wealthreach_link as wl

router = APIRouter(prefix="/site-runs", tags=["managed-site-runs"], route_class=pr.ProvisionAPIRoute,
                   dependencies=[Depends(require_staff_admin), require_write("onboarding")])


def _act(request: Request, db: Session, staff: CustomAuthUser, run_id: str, action: str,
         fn: Callable[[], ServiceLink], detail: Callable[[ServiceLink], str] | None = None) -> dict:
    target = f"provision_run:{run_id}" if pr.is_uuid(run_id) else None
    try:
        link = fn()
    except pr.ProvisionError as e:
        if target is not None and e.code != "not_found":
            link = wl.get_link(db, db.query(pr.ProvisionRun.site).filter(pr.ProvisionRun.id == run_id).scalar() or "")
            # 다른 run 의 연결이면 그 시도 번호는 이 run 것이 아니다 — 남기지 않는다
            own = link is not None and link.run_id == run_id
            extra = f" attempt={link.reissue_attempt}" if own and action == "wealthreach.invite" else ""
            staff_auth.audit(db, request, action + ".fail", user_id=staff.id, target=target,
                             detail=f"code={e.code}{extra}"[:1000])
        db.commit()  # 받은 id·시도 번호·last_error 를 남긴다
        raise
    staff_auth.audit(db, request, action, user_id=staff.id, target=target,
                     detail=(f"{link.site} status={link.status}" + (f" {detail(link)}" if detail else ""))[:1000])
    db.commit()
    return {"ok": True, "data": wl.link_view(link)}


@router.get("/{run_id}/wealthreach")
def wealthreach_status(run_id: str, db: Session = Depends(get_db)):
    return {"ok": True, "data": wl.status_view(db, run_id)}


@router.post("/{run_id}/wealthreach/company")
def wealthreach_company(run_id: str, request: Request, body: dict = Body(...),
                        staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "wealthreach.company",
                lambda: wl.create_company(db, run_id, staff.id, body),
                lambda link: f"type={(link.params or {}).get('company_type')} plan={(link.params or {}).get('plan_mode')}")


@router.post("/{run_id}/wealthreach/tracker")
def wealthreach_tracker(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                        db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "wealthreach.tracker", lambda: wl.issue_tracker(db, run_id, staff.id))


@router.post("/{run_id}/wealthreach/invite")
def wealthreach_invite(run_id: str, request: Request, body: dict = Body(...),
                       staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "wealthreach.invite",
                lambda: wl.send_invite(db, run_id, staff.id, body),
                lambda link: f"attempt={link.reissue_attempt}")


@router.post("/{run_id}/wealthreach/diagnostics")
def wealthreach_diagnostics(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                            db: Session = Depends(get_db)):
    return _act(request, db, staff, run_id, "wealthreach.diagnostics",
                lambda: wl.check_diagnostics(db, run_id, staff.id),
                lambda link: f"diag={(link.last_diagnostics or {}).get('status')}")


@router.post("/{run_id}/wealthreach/unlink")
def wealthreach_unlink(run_id: str, request: Request, body: dict = Body(...),
                       staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    """hcms 의 연결 기록만 분리한다(WealthReach 쪽 회사·트래커·초대는 지우지 않는다).

    실패(비밀번호 틀림·사이트 이름 불일치·연결 없음·다른 run)도 _act 처럼 'wealthreach.unlink.fail' 감사를 남긴다
    — detail 에는 오류 코드만(비밀번호·사유 원문 없음)."""
    target = f"provision_run:{run_id}" if pr.is_uuid(run_id) else None
    try:
        req = pr.parse_model(wl.UnlinkIn, body)
        try:
            verify_step_up(staff, req.password)
        except HTTPException:
            # 이 라우터는 {ok:false, code, message} 봉투로 통일한다
            raise pr.ProvisionError(403, "step_up_failed", "비밀번호가 일치하지 않습니다.") from None
        link = wl.unlink(db, run_id, staff.id, req)
    except pr.ProvisionError as e:
        if target is not None and e.code != "not_found":
            staff_auth.audit(db, request, "wealthreach.unlink.fail", user_id=staff.id, target=target,
                             detail=f"code={e.code}"[:1000])
            db.commit()
        raise
    staff_auth.audit(db, request, "wealthreach.unlink", user_id=staff.id, target=f"provision_run:{run_id}",
                     detail=f"{link.site} reason={req.reason}"[:1000])
    db.commit()
    return {"ok": True, "data": wl.status_view(db, run_id)}
