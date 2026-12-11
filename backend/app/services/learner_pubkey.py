# backend/app/services/learner_pubkey.py
"""학습 사이트(coding.hankyeul.com) 신청자 계정 SSH 공개키 설치 run (2026-12-09 요청 todevelope.md 요청 A).

학습 사이트가 ed25519 키 쌍을 만들어 **공개키만** 보낸다(개인 키는 hcms·러너로 오지 않는다).
createsite 연결과 관계없이, 완료된 내부 create run 의 사이트 계정에 맥미니 러너 pubkey run 으로 설치한다
(러너·addsite 경로는 createsite 키 설치와 같다: params.public_key_line → pubkey.txt → add.sh install-pubkey).

- 주석(표식)은 `coding-learner-<부모 run 의 user>` 만 받는다. addsite install-pubkey 가 같은 표식 줄을 바꿔 넣으므로
  다시 발급하면 앞 키가 빠진다(replaced). addsite 가 이 표식을 받아야 실제 설치된다(맥미니 쪽 작업).
- idempotency_key 가 같으면 새 run 을 만들지 않고 앞 run 을 돌려준다(상태와 관계없이). 같은 키에 다른 공개키면 409.
- 권한 계정 판단의 기준은 addsite(서버의 그룹·sudoers 를 본다). 여기 이름 목록은 미리 거르는 것뿐이다.
"""
import base64
import hashlib
import re
import uuid
from datetime import datetime
from typing import Any

from pydantic import Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.provision import ACTIVE_STATUSES, ProvisionRun
from app.services import provision_runs as pr

SOURCE = "coding-learner"
COMMENT_PREFIX = "coding-learner-"
PUBKEY_MAX_LEN = 200
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# 앞에 옵션(command=·from= 등)이 오면 첫 낱말이 ssh-ed25519 가 아니라 걸린다
PUBKEY_SHAPE_RE = re.compile(r"^ssh-ed25519 ([A-Za-z0-9+/]{68}) (\S{1,100})$")
PUBKEY_BLOB_PREFIX = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
# addsite account_privileged 와 같은 취지의 이름 목록(실제 판단은 addsite 가 서버에서 그룹·uid 로 한다)
PRIVILEGED_USERS = frozenset({"root", "parallels", "ubuntu", "admin", "administrator", "sudo", "wheel",
                              "postgres", "mysql", "nginx", "hcms", "coding", "hub", "pacms", "serena"})
SCAN_LIMIT = 500


class LearnerPubkeyIn(pr._In):
    pubkey: str = Field(max_length=4096)
    idempotency_key: str = Field(min_length=1, max_length=128)


def fingerprint_of(pubkey: str) -> tuple[str, str]:
    """형식 검사 → (지문 SHA256:<base64>, 주석). 틀리면 422 bad_pubkey."""
    bad = pr.ProvisionError(422, "bad_pubkey",
                            "공개키는 한 줄 'ssh-ed25519 <base64> <주석>' 형식(옵션 없이, 200자 이하)이어야 합니다.")
    if not isinstance(pubkey, str) or len(pubkey) > PUBKEY_MAX_LEN or any(c in pubkey for c in "\r\n\x00"):
        raise bad
    m = PUBKEY_SHAPE_RE.fullmatch(pubkey)
    if m is None:
        raise bad
    try:
        blob = base64.b64decode(m.group(1), validate=True)
    except ValueError:
        raise bad from None
    if len(blob) != 51 or not blob.startswith(PUBKEY_BLOB_PREFIX):
        raise bad
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return fp, m.group(2)


def parent_user(parent: ProvisionRun) -> str | None:
    return (parent.result or {}).get("ssh_username") or (parent.params or {}).get("user")


def _find_by_key(db: Session, parent: ProvisionRun, key: str) -> ProvisionRun | None:
    rows = (db.query(ProvisionRun)
            .filter(ProvisionRun.site == parent.site, ProvisionRun.mode == "pubkey")
            .order_by(ProvisionRun.created_at.desc()).limit(SCAN_LIMIT).all())
    for r in rows:
        p = r.params or {}
        if p.get("parent_run_id") == parent.id and p.get("source") == SOURCE and p.get("idempotency_key") == key:
            return r
    return None


def _check_parent(db: Session, parent: ProvisionRun) -> str:
    if (parent.mode != "create" or parent.target != "internal" or parent.status != "done"
            or parent.preflight_only or (parent.params or {}).get("dry_run")):
        raise pr.ProvisionError(409, "parent_not_ready",
                                "사내(internal) 새로 생성 run 이 실제로(dry-run 아님) 끝난 뒤에만 키를 설치할 수 있습니다.")
    try:
        pr.require_not_removed(db, parent)
    except pr.ProvisionError as e:
        if e.code in ("site_removing", "site_removed"):
            raise pr.ProvisionError(409, "site_removed", "제거됐거나 제거 중인 사이트입니다.") from None
        raise
    user = parent_user(parent)
    if not isinstance(user, str) or not pr.USER_RE.fullmatch(user):
        raise pr.ProvisionError(409, "parent_not_ready", "부모 run 에 사이트 계정이 없습니다.")
    return user


def create_learner_pubkey_run(db: Session, parent_run_id: str, staff_id: int | None, body: Any,
                              now: datetime | None = None) -> tuple[ProvisionRun, bool]:
    """→ (run, 새로 만들었나). 호출자가 commit 한다."""
    pr.require_enabled()
    now = now or datetime.now()
    req = pr.parse_model(LearnerPubkeyIn, body)
    if not IDEMPOTENCY_RE.fullmatch(req.idempotency_key):
        raise pr.ProvisionError(422, "invalid", "idempotency_key 는 영문·숫자·._:- 1~128자입니다.")
    parent = pr.get_run(db, parent_run_id, lock=True)  # 같은 부모 요청끼리 차례로

    prev = _find_by_key(db, parent, req.idempotency_key)
    if prev is not None:
        if (prev.params or {}).get("public_key_line") != req.pubkey:
            raise pr.ProvisionError(409, "idempotency_key_reused", "같은 idempotency_key 로 다른 공개키를 보냈습니다.")
        return prev, False

    user = _check_parent(db, parent)
    fp, comment = fingerprint_of(req.pubkey)
    if comment != COMMENT_PREFIX + user:
        raise pr.ProvisionError(422, "bad_pubkey_comment", f"공개키 주석은 '{COMMENT_PREFIX}{user}' 여야 합니다.")
    if user in PRIVILEGED_USERS:
        raise pr.ProvisionError(409, "account_privileged", "권한 계정에는 키를 설치하지 않습니다.")

    active = (db.query(ProvisionRun)
              .filter(ProvisionRun.site == parent.site, ProvisionRun.status.in_(ACTIVE_STATUSES)).first())
    if active is not None:
        if active.mode == "pubkey" and (active.params or {}).get("parent_run_id") == parent.id:
            raise pr.ProvisionError(409, "pubkey_run_in_progress", "이 사이트에 진행 중인 키 설치 run 이 있습니다.")
        raise pr.ProvisionError(409, "run_active", "이 사이트에 진행 중인 작업이 있습니다.")

    params = {
        "mode": "pubkey", "target": "internal", "site": parent.site, "user": user, "parent_run_id": parent.id,
        "public_key_line": req.pubkey, "public_key_fingerprint": fp,
        "source": SOURCE, "idempotency_key": req.idempotency_key,
        "dry_run": bool(settings.ONBOARDING_DRY_RUN),
    }
    run = ProvisionRun(
        id=str(uuid.uuid4()), onboarding_seq=parent.onboarding_seq, mode="pubkey", target="internal", site=parent.site,
        status="queued", preflight_only=False, last_completed_step=-1, params=params,
        created_by=staff_id, created_at=now, updated_at=now,
    )
    db.add(run)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise pr.ProvisionError(409, "pubkey_run_in_progress", "이 사이트에 진행 중인 작업이 있습니다.") from None
    return run, True
