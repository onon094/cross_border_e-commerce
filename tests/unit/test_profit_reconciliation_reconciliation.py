"""平台结算对账单测试：差额、缺费率、缺失、分笔与重复。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    MatchStatus,
    ResultStatus,
    SettlementRecord,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.reconciliation import (
    reconcile_settlements,
    seller_difference,
)


def _record(
    record_id: str,
    *,
    side: str,
    order_id: str | None,
    amount: str | None,
    txn: str = "platform_fee",
    fee_rate_version: str | None = None,
    sku_key: str = "SKU-B-DEMO",
) -> SettlementRecord:
    return SettlementRecord(
        record_id=record_id,
        order_id=order_id,
        store_id="store-A",
        sku_key=sku_key,
        transaction_type=txn,
        currency="USD",
        settlement_period="2026-12-01~2026-12-15",
        amount=None if amount is None else Decimal(amount),
        amount_minor=None,
        fee_rate_version=fee_rate_version,
        business_date=date(2026, 12, 7),
        occurred_at=datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc),
        source="test",
        is_mock=True,
        side=side,
    )


def test_sample_3_fee_diff_missing_rate_version() -> None:
    diffs = reconcile_settlements(
        [_record("EXP-FEE-DIFF", side="expected", order_id="ORD-FEE-DIFF", amount="-12.00")],
        [_record("ACT-FEE-DIFF", side="actual", order_id="ORD-FEE-DIFF", amount="-15.00")],
    )
    assert len(diffs) == 1
    item = diffs[0]
    assert item.difference == Decimal("-3.00")
    assert seller_difference(Decimal("-15.00"), Decimal("-12.00")) == Decimal("-3.00")
    assert item.status == ResultStatus.PENDING_VERIFICATION
    assert item.reason_code == "missing_fee_rate_version"
    assert "不能认定平台多收费" in item.pending_reason
    assert item.order_id == "ORD-FEE-DIFF"
    assert item.expected_record_ids == ("EXP-FEE-DIFF",)
    assert item.actual_record_ids == ("ACT-FEE-DIFF",)


def test_order_missing_platform_missing_split_and_duplicate() -> None:
    expected = [
        _record("EXP-SPLIT", side="expected", order_id="ORD-SPLIT", amount="200.00", txn="sale", fee_rate_version="US-FEE-2026Q4"),
        _record("EXP-PLAT-MISS", side="expected", order_id="ORD-PLAT-MISS", amount="60.00", txn="sale", fee_rate_version="US-FEE-2026Q4"),
    ]
    actual = [
        _record("ACT-SPLIT-1", side="actual", order_id="ORD-SPLIT", amount="80.00", txn="sale", fee_rate_version="US-FEE-2026Q4"),
        _record("ACT-SPLIT-2", side="actual", order_id="ORD-SPLIT", amount="120.00", txn="sale", fee_rate_version="US-FEE-2026Q4"),
        _record("ACT-ORDER-MISS", side="actual", order_id="ORD-ORDER-MISS", amount="33.00", txn="sale", fee_rate_version="US-FEE-2026Q4"),
        _record("ACT-DUP-01", side="actual", order_id="ORD-SKUB", amount="1000.00", txn="sale", fee_rate_version="US-FEE-2026Q4"),
        _record("ACT-DUP-01", side="actual", order_id="ORD-SKUB", amount="1000.00", txn="sale", fee_rate_version="US-FEE-2026Q4"),
    ]
    diffs = reconcile_settlements(expected, actual)
    statuses = {item.match_status for item in diffs}
    assert MatchStatus.MATCHED in statuses
    assert MatchStatus.PLATFORM_MISSING in statuses
    assert MatchStatus.ORDER_MISSING in statuses
    assert MatchStatus.DUPLICATE in statuses
    split = next(item for item in diffs if item.order_id == "ORD-SPLIT")
    assert split.actual_amount == Decimal("200.00")
    assert split.difference == Decimal("0.00")
    assert split.actual_record_ids == ("ACT-SPLIT-1", "ACT-SPLIT-2")
