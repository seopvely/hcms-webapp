"""고객 계정 초대 — 평문 비밀번호 메일 대신 1회용 링크로 고객이 비밀번호를 직접 설정한다(SPEC D6·D7)."""
import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models.customer_invite import CustomerInvite

INVITE_TTL = timedelta(hours=72)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    """DB 에 넣기 전에 토큰만 먼저 만든다(통합 안내 메일 — 메일이 나간 뒤에 issue(token=...) 로 기록)."""
    return secrets.token_urlsafe(32)


def issue(db: Session, manager_seq: int, staff_id: int | None, token: str | None = None) -> str:
    """새 초대 토큰을 발급하고 같은 계정의 이전 미사용 초대는 무효화한다.

    token 을 주면 그 값(new_token() 으로 만든 것)을 기록한다 — 온보딩 통합 안내 메일은 메일을 보낸 뒤에 부른다
    (메일이 실패하면 이 함수를 부르지 않아 이전 초대가 그대로 살아 있다). 주지 않으면 예전처럼 새로 만든다."""
    now = datetime.now()
    db.query(CustomerInvite).filter(CustomerInvite.manager_seq == manager_seq, CustomerInvite.used_at.is_(None)).update(
        {CustomerInvite.used_at: now}, synchronize_session=False)
    token = token or new_token()
    db.add(CustomerInvite(token_hash=_hash(token), manager_seq=manager_seq, created_by=staff_id,
                          created_at=now, expires_at=now + INVITE_TTL))
    return token


def find_valid(db: Session, token: str | None, lock: bool = False) -> CustomerInvite | None:
    if not token:
        return None
    query = db.query(CustomerInvite).filter(CustomerInvite.token_hash == _hash(token))
    if lock:
        query = query.with_for_update()
    row = query.first()
    if row is None or row.used_at is not None or row.expires_at <= datetime.now():
        return None
    return row
