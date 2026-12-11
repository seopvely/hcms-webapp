# backend/app/api/endpoints/managed/site_run_remove.py
"""사이트 제거 (/api/managed/site-runs/{run_id}/remove) — 관리자 + 쓰기 영역 'onboarding'. incident-hub JOB-2026-10-26-012.

- run_id 는 원래 create run. 시작하면 새 remove run 을 만들어 그 id 를 돌려준다(진행·질문·결과는 기존 site-runs 화면·SSE).
- 본인 비밀번호 재확인(step-up) + 사이트 이름 입력 확인 — WealthReach 연결 해제와 같은 정책·같은 오류 코드.
- 실패(비밀번호 틀림·이름 불일치·대상 아님·진행 중 run)도 'site_run.remove.fail' 감사를 남긴다 — detail 에는 오류 코드만.
- 감사 detail 에는 사이트·원래 run·dry_run·사유만(비밀번호 없음). 사유 입력란은 화면에서 비밀값 금지를 안내한다.
"""
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.endpoints.managed.common import require_write, verify_step_up
from app.core.deps import require_staff_admin
from app.db.session import get_db
from app.models.customer import CustomAuthUser
from app.services import provision_runs as pr
from app.services import site_remove
from app.services import staff_auth

router = APIRouter(prefix="/site-runs", tags=["managed-site-runs"], route_class=pr.ProvisionAPIRoute,
                   dependencies=[Depends(require_staff_admin), require_write("onboarding")])


@router.get("/{run_id}/remove")
def remove_status(run_id: str, db: Session = Depends(get_db)):
    return {"ok": True, "data": site_remove.status_view(db, run_id)}


@router.post("/{run_id}/remove")
def start_remove(run_id: str, request: Request, body: dict = Body(...),
                 staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    target = f"provision_run:{run_id}" if pr.is_uuid(run_id) else None
    try:
        req = pr.parse_model(site_remove.RemoveIn, body)
        try:
            verify_step_up(staff, req.password)
        except HTTPException:
            # 이 라우터는 {ok:false, code, message} 봉투로 통일한다
            raise pr.ProvisionError(403, "step_up_failed", "비밀번호가 일치하지 않습니다.") from None
        run = site_remove.start_remove(db, run_id, staff.id, req)
    except pr.ProvisionError as e:
        if target is not None and e.code != "not_found":
            db.rollback()
            staff_auth.audit(db, request, "site_run.remove.fail", user_id=staff.id, target=target,
                             detail=f"code={e.code}"[:1000])
            db.commit()
        raise
    dry_run = bool((run.params or {}).get("dry_run"))
    staff_auth.audit(db, request, "site_run.remove", user_id=staff.id, target=target,
                     detail=f"{run.site} remove_run={run.id} dry_run={dry_run} reason={req.reason}"[:1000])
    db.commit()
    return {"ok": True, "data": {"run_id": run.id, "dry_run": dry_run}}
