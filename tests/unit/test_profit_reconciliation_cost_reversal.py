"""退款成本回转单元测试。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.cost_reversal import (
    evaluate_cost_reversal,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    OrderLine,
    RefundDisposition,
    RefundRecord,
    ResultStatus,
)


def _order() -> OrderLine:
    return OrderLine(
        record_id="OL-0001",
        order_id="ORD-CLASSROOM",
        store_id="store-A",
        sku_key="store-A_T恤_白_M",
        warehouse_id="US-FBA-01",
        business_date=date(2026, 12, 3),
        occurred_at=datetime(2026, 12, 3, 10, 15, tzinfo=timezone.utc),
        currency="USD",
        qty=10,
        list_amount=Decimal("1000"),
        discount_amount=Decimal("50"),
        collected_amount=Decimal("950"),
        cogs_amount=Decimal("200"),
        cogs_currency="USD",
        platform_fee=Decimal("120"),
        fulfillment_fee=Decimal("80"),
        ad_fee=Decimal("150"),
        fee_rate_version="US-FEE-2026Q4",
        list_amount_minor=100000,
        discount_amount_minor=5000,
        collected_amount_minor=95000,
        cogs_amount_minor=20000,
        source="test",
        is_mock=True,
    )


def _refund(disposition: RefundDisposition, inspection: str | None, inventory: str | None) -> RefundRecord:
    return RefundRecord(
        record_id="RF-X",
        order_id="ORD-CLASSROOM",
        store_id="store-A",
        sku_key="store-A_T恤_白_M",
        warehouse_id="US-FBA-01",
        business_date=date(2026, 12, 10),
        occurred_at=datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc),
        currency="USD",
        refund_amount=Decimal("100"),
        refund_amount_minor=10000,
        qty=1,
        disposition=disposition,
        inspection_evidence=inspection,
        inventory_disposition_evidence=inventory,
        source="test",
        is_mock=True,
    )


def test_refund_only_does_not_reverse_cogs() -> None:
    result = evaluate_cost_reversal(_refund(RefundDisposition.REFUND_ONLY, None, None), _order())
    assert result.reversed_cogs == Decimal("0")
    assert result.reason_code == "refund_only_no_reversal"


def test_restockable_without_evidence_pending() -> None:
    result = evaluate_cost_reversal(_refund(RefundDisposition.RESTOCKABLE, None, None), _order())
    assert result.status == ResultStatus.PENDING_VERIFICATION
    assert result.reversed_cogs is None


def test_restockable_with_evidence_reverses() -> None:
    result = evaluate_cost_reversal(
        _refund(RefundDisposition.RESTOCKABLE, "INSP-1", "BIN-1"),
        _order(),
    )
    assert result.status == ResultStatus.OK
    assert result.reversed_cogs == Decimal("200")
