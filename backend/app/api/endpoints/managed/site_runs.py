# backend/app/api/endpoints/managed/site_runs.py
"""고객 사이트 생성 run (/api/managed/site-runs) — 관리자 + 쓰기 영역 'onboarding'. 설계서 §7-5-1.

onboarding 테이블이 아직 없어 /onboarding/{seq} 대신 run 단위 경로를 쓴다(onboarding_seq 는 선택 값).
요청 본문의 secrets 는 받자마자 러너 공개키로 암호화한다 — 응답·감사 로그·이벤트에 넣지 않는다.
감사 로그 detail 에는 사이트명·필드 이름·검증된 답변 값만 남긴다.
"""
from fastapi import APIRouter, Body, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.api.endpoints.managed.common import require_write
from app.core.deps import require_staff_admin
from app.db.session import SessionLocal, get_db
from app.models.customer import CustomAuthUser
from app.models.provision import ProvisionRun
from app.services import learner_pubkey
from app.services import onboarding as onboarding_svc
from app.services import provision_runs as pr
from app.services import site_remove
from app.services import staff_auth

router = APIRouter(prefix="/site-runs", tags=["managed-site-runs"], route_class=pr.ProvisionAPIRoute,
                   dependencies=[Depends(require_staff_admin), require_write("onboarding")])

# SSE 는 요청 세션을 오래 붙잡지 않도록 조회마다 새 세션을 연다(테스트에서 바꿔 끼운다)
stream_session_factory = SessionLocal
STREAM_POLL_SECONDS = 1.0
STREAM_KEEPALIVE_SECONDS = 15.0


def _audit(db: Session, request: Request, staff: CustomAuthUser, action: str, run: ProvisionRun, detail: str | None = None):
    staff_auth.audit(db, request, action, user_id=staff.id, target=f"provision_run:{run.id}",
                     detail=(detail or run.site)[:1000])


def _create(request: Request, body, staff: CustomAuthUser, db: Session, preflight: bool):
    run = pr.create_run(db, staff.id, body, preflight_only=preflight)
    onboarding_id = body.get("onboarding_id") if isinstance(body, dict) else None
    if onboarding_id is not None:
        # 본 실행만 온보딩에 연결한다(접속 테스트는 onboarding_seq 만 남겨 3단계 계산에 쓴다). 거부되면 run 도 commit 하지 않는다
        onboarding_svc.link_from_site_run(db, run.onboarding_seq, run, attach=not preflight)
    fields = sorted(k for k in (run.params or {}) if k != "secret_keys")
    detail = f"{run.site} mode={run.mode} target={run.target} fields={','.join(fields)}"
    if run.onboarding_seq:
        detail += f" onboarding={run.onboarding_seq}"
    if (run.params or {}).get("secret_keys"):
        detail += " secrets=" + ",".join(run.params["secret_keys"])  # 키 이름만(값 없음)
    _audit(db, request, staff, "site_run.preflight" if preflight else "site_run.create", run, detail)
    db.commit()
    return {"ok": True, "data": {"run_id": run.id}}


@router.get("")
def list_runs(site: str | None = Query(None, max_length=253), db: Session = Depends(get_db)):
    pr.expire_stale(db)
    db.commit()
    q = db.query(ProvisionRun)
    # 사이트 필터 — 사이트 이름 일부(대소문자 무시). 필터를 걸면 그 사이트의 최근 50건을 본다
    if site and site.strip():
        esc = site.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        q = q.filter(ProvisionRun.site.ilike(f"%{esc}%", escape="\\"))
    rows = q.order_by(ProvisionRun.created_at.desc(), ProvisionRun.id).limit(50).all()
    # 실제로 제거된 create run 은 '제거됨' 표시(JOB-2026-10-26-012) — 원래 run 의 result·params 는 고치지 않는다
    removed = site_remove.removed_parent_ids(db, [r.id for r in rows if r.mode == "create"])
    return {"ok": True, "data": [dict(pr.run_summary(r), removed_by_run_id=removed.get(r.id)) for r in rows]}


@router.post("")
def create_run(request: Request, body: dict = Body(...), staff: CustomAuthUser = Depends(require_staff_admin),
               db: Session = Depends(get_db)):
    return _create(request, body, staff, db, preflight=False)


@router.post("/preflight")
def create_preflight(request: Request, body: dict = Body(...), staff: CustomAuthUser = Depends(require_staff_admin),
                     db: Session = Depends(get_db)):
    return _create(request, body, staff, db, preflight=True)


@router.get("/known-servers")
def known_servers():
    """맥미니가 아는 외부 서버 목록(JOB-2026-11-05-009). '/{run_id}' 보다 먼저 둔다."""
    return {"ok": True, "data": pr.known_ext_servers()}


@router.get("/{run_id}")
def run_detail(run_id: str, db: Session = Depends(get_db)):
    run = pr.get_run(db, run_id)
    return {"ok": True, "data": pr.run_detail(db, run)}


@router.post("/{run_id}/continue")
def continue_run(run_id: str, request: Request, body: dict = Body(...),
                 staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    run = pr.continue_run(db, run_id, body)
    _audit(db, request, staff, "site_run.answer", run, f"{run.site} step={run.pending_step} answer={run.pending_answer}")
    db.commit()
    return {"ok": True}


@router.post("/{run_id}/resume")
def resume_run(run_id: str, request: Request, body: dict = Body(default_factory=dict),
               staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    from_ = body.get("from") if isinstance(body, dict) else None
    cur = pr.get_run(db, run_id)
    if cur.mode == "remove" and cur.status == "error":
        site_remove.check_resume(db, cur)  # 플래그·삭제 재확인·원래 run 제거 가능 여부(JOB-2026-10-26-012)
    run = pr.resume_run(db, run_id, body)
    _audit(db, request, staff, "site_run.resume", run,
           f"{run.site} from={from_} secrets_reentered={'secrets' in body and bool(body.get('secrets'))}")
    db.commit()
    return {"ok": True}


@router.post("/{run_id}/cancel")
def cancel_run(run_id: str, request: Request, staff: CustomAuthUser = Depends(require_staff_admin),
               db: Session = Depends(get_db)):
    run = pr.cancel_run(db, run_id)
    _audit(db, request, staff, "site_run.cancel", run)
    db.commit()
    return {"ok": True}


@router.post("/{run_id}/pubkey")
def learner_pubkey_run(run_id: str, request: Request, body: dict = Body(...),
                       staff: CustomAuthUser = Depends(require_staff_admin), db: Session = Depends(get_db)):
    """학습 사이트 신청자 계정 SSH 공개키 설치 run(services/learner_pubkey). 새로 만들면 201, 같은 idempotency_key 면 200."""
    run, created = learner_pubkey.create_learner_pubkey_run(db, run_id, staff.id, body)
    if created:
        p = run.params or {}
        _audit(db, request, staff, "site_run.learner_pubkey", run,
               f"{run.site} parent={run_id} user={p.get('user')} fp={p.get('public_key_fingerprint')} "
               f"key={p.get('idempotency_key')}")
    db.commit()
    return JSONResponse({"ok": True, "data": {"run_id": run.id, "status": run.status, "created": created}},
                        status_code=201 if created else 200)


@router.get("/{run_id}/stream")
def stream(run_id: str, last_event_id_q: str | None = Query(None, alias="last_event_id"),
           last_event_id_h: str | None = Header(None, alias="Last-Event-ID"), db: Session = Depends(get_db)):
    """SSE. 직원 인증은 세션 쿠키라 브라우저 EventSource(withCredentials)로 그대로 연결된다."""
    run = pr.get_run(db, run_id)
    raw = last_event_id_h or last_event_id_q or ""
    last_seq = int(raw) if raw.strip().lstrip("-").isdigit() else -1
    gen = pr.event_stream(run.id, last_seq, stream_session_factory,
                          poll_s=STREAM_POLL_SECONDS, keepalive_s=STREAM_KEEPALIVE_SECONDS)
    db.close()  # 스트림 동안 요청 세션을 쥐고 있지 않는다
    return StreamingResponse(gen, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
