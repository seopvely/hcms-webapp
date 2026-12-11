"""고객 온보딩 체크리스트 (/api/managed/onboarding) — 관리자 + 쓰기 영역 'onboarding'. incident-hub JOB-2026-10-24-022.

조회는 관리자면 되고, 쓰기는 WRITE('onboarding') + ONBOARDING_ENABLED(꺼져 있으면 409).
auto 단계는 계약·담당자·사이트 run·WealthReach 연결에서 읽을 때마다 계산한다(services/onboarding).
감사 로그 detail 에는 사이트명·단계 번호·바뀐 필드 이름만 남긴다(메모·외부 DB 접속 정보 값은 넣지 않는다).
13단계 통합 안내 메일(JOB-2026-10-26-003): GET/POST /{id}/welcome — 쓰기 권한 + ONBOARDING_WELCOME_MAIL_ENABLED.
발송이 중간에 멈춰도 연결 행 상태(재발급 시도 번호·오류 코드)는 commit 한다(site_run_crawling 과 같은 규칙). 감사 로그에는
서비스별 결과·가린 주소·중단 단계·코드만 남긴다(링크 없음).
"""
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.api.endpoints.managed.common import page_response, require_write
from app.core.deps import require_staff_admin
from app.db.session import get_db
from app.models.customer import CustomAuthUser
from app.models.onboarding import Onboarding
from app.services import onboarding as svc
from app.services import onboarding_welcome as welcome
from app.services import staff_auth

router = APIRouter(prefix="/onboarding", tags=["managed-onboarding"], dependencies=[Depends(require_staff_admin)])
WRITE = require_write("onboarding")


def _audit(db: Session, request: Request, staff: CustomAuthUser, action: str, ob: Onboarding, detail: str = ""):
    staff_auth.audit(db, request, action, user_id=staff.id, target=f"onboarding:{ob.id}",
                     detail=(f"{ob.site_name or '-'} {detail}".strip())[:1000])


def _done(db: Session, request: Request, staff: CustomAuthUser, action: str, ob: Onboarding, detail: str = "") -> dict:
    _audit(db, request, staff, action, ob, detail)
    db.commit()
    db.refresh(ob)
    return svc.detail(db, ob)


@router.get("")
def list_onboarding(status: str | None = Query(None, pattern="^(draft|in_progress|done|cancelled)$"),
                    q: str | None = Query(None, max_length=100), page: int = Query(1, ge=1),
                    size: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)):
    items, total = svc.list_view(db, status, q, page, size)
    return page_response(items, total, page, size)


@router.post("", dependencies=[WRITE])
def create_onboarding(request: Request, body: dict = Body(...), staff: CustomAuthUser = Depends(require_staff_admin),
                      db: Session = Depends(get_db)):
    ob = svc.create(db, staff.id, body)
    return _done(db, request, staff, "onboarding.create", ob,
                 f"company={ob.company_id} contract={ob.contract_seq} hosting={ob.hosting} db={ob.db_type}")


@router.get("/{onboarding_id}")
def onboarding_detail(onboarding_id: int, db: Session = Depends(get_db)):
    return svc.detail(db, svc.get(db, onboarding_id))


@router.patch("/{onboarding_id}", dependencies=[WRITE])
def update_onboarding(onboarding_id: int, request: Request, body: dict = Body(...),
                      staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    ob, changed = svc.update(db, onboarding_id, body)
    return _done(db, request, staff, "onboarding.update", ob, "fields=" + ",".join(changed))


@router.post("/{onboarding_id}/steps/{no}/done", dependencies=[WRITE])
def step_done(onboarding_id: int, no: int, request: Request, body: dict = Body(default_factory=dict),
              staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    ob = svc.mark_step(db, onboarding_id, no, "done", body, staff.id)
    return _done(db, request, staff, "onboarding.step_done", ob, f"step={no}")


@router.post("/{onboarding_id}/steps/{no}/skip", dependencies=[WRITE])
def step_skip(onboarding_id: int, no: int, request: Request, body: dict = Body(default_factory=dict),
              staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    ob = svc.mark_step(db, onboarding_id, no, "skipped", body, staff.id)
    return _done(db, request, staff, "onboarding.step_skip", ob, f"step={no}")


@router.post("/{onboarding_id}/steps/{no}/reopen", dependencies=[WRITE])
def step_reopen(onboarding_id: int, no: int, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
                db: Session = Depends(get_db)):
    ob = svc.reopen_step(db, onboarding_id, no)
    return _done(db, request, staff, "onboarding.step_reopen", ob, f"step={no}")


@router.post("/{onboarding_id}/link-site-run", dependencies=[WRITE])
def link_site_run(onboarding_id: int, request: Request, body: dict = Body(...),
                  staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    ob = svc.link_run(db, onboarding_id, body)
    return _done(db, request, staff, "onboarding.link_site_run", ob, f"run={ob.provision_run_id}")


@router.post("/{onboarding_id}/cancel", dependencies=[WRITE])
def cancel_onboarding(onboarding_id: int, request: Request, body: dict = Body(default_factory=dict),
                      staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    ob = svc.cancel(db, onboarding_id, body)
    return _done(db, request, staff, "onboarding.cancel", ob)


@router.get("/{onboarding_id}/welcome", dependencies=[WRITE])
def welcome_preview(onboarding_id: int, manager_seq: int | None = Query(None, ge=1), db: Session = Depends(get_db)):
    """통합 안내 메일 미리보기 — 외부 호출·발급 없음."""
    return welcome.preview(db, onboarding_id, manager_seq)


@router.post("/{onboarding_id}/welcome", dependencies=[WRITE])
def welcome_send(onboarding_id: int, request: Request, body: dict = Body(...),
                 staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    try:
        ob, result = welcome.send(db, onboarding_id, body, staff.id)
    except welcome.WelcomeError as e:
        ob = db.get(Onboarding, onboarding_id)
        if ob is not None:
            _audit(db, request, staff, "onboarding.welcome.fail", ob, f"stage={e.stage} code={e.code}")
        db.commit()  # 받은 id·재발급 시도 번호·last_error 를 남긴다(hcms 초대 토큰은 아직 DB 에 없다)
        raise HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message}) from None
    services = ",".join(f"{x['key']}:{x['mode']}" for x in result["services"])
    out = _done(db, request, staff, "onboarding.welcome", ob, f"services={services} to={result['to']}")
    return {**out, "welcome_result": result}
