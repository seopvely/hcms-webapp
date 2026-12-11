"""견적 금액 계산 — 직원·고객 화면 공용."""
from sqlalchemy.orm import Session

from app.models.customer import Estimate
from app.models.estimate_item_free import EstimateItemFree


def amounts(e: Estimate) -> dict:
    """PACMS Estimate.get_* 와 같은 금액 계산(별도 항목 0, 세율 NULL 이면 0)."""
    subtotal = sum(0 if i.is_separate else (i.quantity or 0) * (i.unit_price or 0) for i in e.items)
    discount = 0
    if e.discount_type == "1" and e.discount_rate:
        discount = int(subtotal * (float(e.discount_rate) / 100))
    elif e.discount_type == "2" and e.discount_amount:
        discount = e.discount_amount
    discounted = subtotal - discount
    tax = int(discounted * (float(e.tax_rate) / 100)) if e.tax_rate else 0
    return {"subtotal": subtotal, "discount": discount, "discounted": discounted, "tax": tax, "total": discounted + tax}


def free_item_ids(db: Session, items) -> set[int]:
    """무상 항목 id(hcms estimate_item_free). 무상 항목은 DB 에서 is_separate=1 이라 금액 계산은 별도와 같다."""
    ids = [i.seq for i in items if i.is_separate]
    if not ids:
        return set()
    return {r[0] for r in db.query(EstimateItemFree.item_id).filter(EstimateItemFree.item_id.in_(ids))}


def set_item_free(db: Session, item_id: int, is_free: bool) -> None:
    row = db.get(EstimateItemFree, item_id)
    if is_free and row is None:
        db.add(EstimateItemFree(item_id=item_id))
    elif not is_free and row is not None:
        db.delete(row)
