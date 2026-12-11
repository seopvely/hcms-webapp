"""견적 항목 무상 표시 (HCMS 소유 테이블).

estimate_item 은 Django(pacms) 소유라 컬럼을 못 늘려서, 무상 항목은 estimate_item.is_separate=1(합계 제외)로 두고
여기에 item_id 를 남겨 화면·PDF 에서 '별도' 대신 '무상'(단가 표시)으로 보여 준다. cms 화면에서는 '별도'로 보인다.
estimate_item 에 FK 를 걸지 않는다(cms 의 항목 삭제가 RESTRICT 로 막히지 않게) — 삭제 시 hcms 가 같이 지운다.
"""
from datetime import datetime

from sqlalchemy import Column, DateTime, Integer

from app.db.session import Base


class EstimateItemFree(Base):
    __tablename__ = "estimate_item_free"

    item_id = Column(Integer, primary_key=True, autoincrement=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
