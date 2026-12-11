# backend/app/api/endpoints/internal_provision.py
"""맥미니 온보딩 러너용 내부 API (/api/internal/provision-runs) — 설계서 §7-5-3.

INTERNAL_API_KEY(X-Internal-Key)로는 들어올 수 없다(f2b 수집기·hcms-alarm 과 같은 키라서). 전용 HMAC 키로 서명한다.
  X-Hcms-Key-Id: runner-v1
  X-Hcms-Timestamp: unix 초(±300초)
  X-Hcms-Nonce: 소문자 hex 32자(10분 안 재사용 409)
  X-Hcms-Signature: hex HMAC-SHA256(key, f"{ts}\\n{METHOD}\\n{path?query}\\n{sha256_hex(body)}")
출발지: web1(TRUSTED_PROXIES)에서 온 요청만 X-Real-IP 를 믿고, 그 IP 가 ALLOWED_IPS(맥미니)인지 본다.
"""
import hashlib
import hmac
import logging
import os
import re
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import get_db
from app.models.provision import ProvisionNonce, ProvisionRun
from app.services import provision_runs as pr
from app.services import site_remove
from app.services.provision_runs import ProvisionError

logger = logging.getLogger(__name__)

KEY_ID = "runner-v1"
CLOCK_SKEW = 300
NONCE_TTL = timedelta(minutes=10)
MAX_BODY = 64 * 1024
NONCE_RE = re.compile(r"[0-9a-f]{32}")
SIG_RE = re.compile(r"[0-9a-f]{64}")

_key_cache: dict[str, tuple[float, bytes]] = {}


def _runner_key() -> bytes:
    """키 파일을 요청 때 읽는다(mtime 이 같으면 캐시). 값은 어디에도 남기지 않는다."""
    path = settings.ONBOARDING_RUNNER_KEY_FILE
    try:
        mtime = os.stat(path).st_mtime if path else None
        if mtime is None:
            raise OSError
        cached = _key_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        with open(path, "rb") as f:
            key = f.read().strip()
    except OSError:
        raise ProvisionError(503, "key_unavailable", "러너 키가 설정되지 않았습니다.") from None
    if len(key) < 32:
        raise ProvisionError(503, "key_unavailable", "러너 키가 설정되지 않았습니다.")
    _key_cache[path] = (mtime, key)
    return key


def effective_ip(request: Request) -> str | None:
    """web1 을 거친 요청만 X-Real-IP 를 믿는다(staff_auth.client_ip 는 헤더를 무조건 믿어서 쓰지 않는다)."""
    peer = request.client.host if request.client else None
    if peer and peer in settings.onboarding_trusted_proxies:
        real = (request.headers.get("x-real-ip") or "").strip()
        return real or peer
    return peer


def signature_base(ts: str, method: str, path_with_query: str, body: bytes) -> bytes:
    return f"{ts}\n{method.upper()}\n{path_with_query}\n{hashlib.sha256(body).hexdigest()}".encode()


async def runner_auth(request: Request, db: Session = Depends(get_db)) -> None:
    if not settings.ONBOARDING_ENABLED:
        raise ProvisionError(503, "disabled", "사이트 생성 기능이 꺼져 있습니다.")
    if effective_ip(request) not in settings.onboarding_allowed_ips:
        raise ProvisionError(403, "forbidden_source", "허용되지 않은 출발지입니다.")

    h = request.headers
    key_id, ts, nonce, sig = (h.get("x-hcms-key-id"), h.get("x-hcms-timestamp"),
                              h.get("x-hcms-nonce"), h.get("x-hcms-signature"))
    if key_id != KEY_ID or not ts or not nonce or not sig:
        raise ProvisionError(401, "unauthorized", "서명 헤더가 없거나 올바르지 않습니다.")
    if not ts.isdigit() or abs(time.time() - int(ts)) > CLOCK_SKEW:
        raise ProvisionError(401, "unauthorized", "요청 시각이 허용 범위를 벗어났습니다.")
    if not NONCE_RE.fullmatch(nonce) or not SIG_RE.fullmatch(sig):
        raise ProvisionError(401, "unauthorized", "서명 헤더 형식이 올바르지 않습니다.")

    body = await request.body()
    if len(body) > MAX_BODY:
        raise ProvisionError(413, "payload_too_large", "요청 본문이 너무 큽니다.")
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    expected = hmac.new(_runner_key(), signature_base(ts, request.method, path, body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise ProvisionError(401, "unauthorized", "서명이 올바르지 않습니다.")

    # 서명이 맞은 요청만 nonce 를 기록한다. 핸들러가 실패해도 재사용은 막히도록 바로 커밋
    now = datetime.now()
    db.query(ProvisionNonce).filter(ProvisionNonce.created_at < now - NONCE_TTL).delete(synchronize_session=False)
    db.add(ProvisionNonce(key_id=KEY_ID, nonce=nonce, created_at=now))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ProvisionError(409, "nonce_reused", "이미 사용한 nonce 입니다.") from None


router = APIRouter(prefix="/internal/provision-runs", tags=["internal"], route_class=pr.ProvisionAPIRoute,
                   dependencies=[Depends(runner_auth)])


@router.get("/next")
def next_run(db: Session = Depends(get_db)):
    pr.expire_stale(db)
    db.commit()
    run = pr.claim_next(db)
    if run is None:
        return Response(status_code=204)
    return {"ok": True, "data": pr.runner_view(run)}


@router.get("/{run_id}")
def run_status(run_id: str, db: Session = Depends(get_db)):
    """러너 정리용 상태 조회(대기·실패 중 취소된 run 의 비밀 파일·포트 예약을 러너가 치우도록). 상태만 돌려준다."""
    pr.expire_stale(db)
    db.commit()
    run = pr.get_run(db, run_id)
    return {"ok": True, "data": {"id": run.id, "status": run.status, "error_code": run.error_code,
                                 "updated_at": pr._iso(run.updated_at)}}


@router.post("/{run_id}/events")
def post_event(run_id: str, body: dict = Body(...), db: Session = Depends(get_db)):
    applied = pr.apply_event(db, run_id, body)
    db.commit()
    if applied and body.get("type") == "done":
        _after_done(db, run_id)
    return {"ok": True}


def _after_done(db: Session, run_id: str) -> None:
    """사이트 제거 run 이 끝나면 hcms 기록 정리(JOB-2026-10-26-012). done 은 위에서 이미 commit 했다 —
    정리가 실패해도 run 은 done 그대로이고 러너에는 ok 를 준다(실패 내용은 run.result.hcms_cleanup.errors)."""
    run = db.get(ProvisionRun, run_id, populate_existing=True)
    if run is None or run.mode != "remove" or run.status != "done":
        return
    try:
        site_remove.after_remove_done(db, run)
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.warning("site_remove after_done failed run=%s (%s)", run_id, type(e).__name__)
        try:
            run = db.get(ProvisionRun, run_id, populate_existing=True)
            result = dict(run.result or {})
            result["hcms_cleanup"] = {"dry_run": bool((run.params or {}).get("dry_run")),
                                      "errors": ["hcms 기록 정리 중 오류가 났습니다 — 연동·온보딩·도메인을 직접 확인하세요."]}
            run.result = result
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()


@router.get("/{run_id}/answer")
def get_answer(run_id: str, db: Session = Depends(get_db)):
    run = pr.get_run(db, run_id)
    return {"ok": True, "data": {"answer": run.pending_answer} if run.pending_answer is not None else None}


@router.post("/{run_id}/secret-consumed")
def secret_consumed(run_id: str, db: Session = Depends(get_db)):
    pr.consume_secret(db, run_id)
    db.commit()
    return {"ok": True}
