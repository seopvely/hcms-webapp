"""온보딩 초안 job — 서명된 계약서(4 서명완료(갑)·6 쌍방서명완료)마다 온보딩 초안 1건 + 직원 알림 1건.

  venv/bin/python -m app.jobs.runner run onboarding_draft [--dry-run]

- ONBOARDING_ENABLED 가 꺼져 있으면 아무것도 하지 않는다(ONBOARDING_DRY_RUN 과는 무관).
- onboarding.contract_seq UNIQUE 라 몇 번 돌아도 계약서당 1건 — 이미 있으면 건너뛰고 알림도 다시 보내지 않는다.
- 기능을 켠 날 예전 계약서가 한꺼번에 초안·알림이 되지 않도록 최근 30일(services/onboarding.DRAFT_LOOKBACK) 서명분만 본다.
- 초안은 사이트명이 비어 있다(1단계 todo) — 직원이 /managed/onboarding/{id} 에서 채운다.
"""
from app.core.config import settings
from app.jobs.core import JobContext
from app.services import onboarding as svc


def run_onboarding_draft(ctx: JobContext) -> None:
    if not settings.ONBOARDING_ENABLED:
        ctx.log("ONBOARDING_ENABLED 꺼짐 — 건너뜀")
        return
    created = svc.create_drafts(ctx.db, ctx.now, dry_run=ctx.dry_run, log=ctx.log)
    if not ctx.dry_run:
        ctx.db.commit()
    ctx.log(f"온보딩 초안 {len(created)}건")
