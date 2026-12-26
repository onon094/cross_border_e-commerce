"""PF-01～PF-04 业务缺陷回归测试。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from itertools import permutations

from ecommerce_agent_platform.context.profit_reconciliation.application.service import (
    DashboardQuery,
    ProfitReconciliationService,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    DatasetBundle,
    MatchStatus,
    OrderLine,
    Period,
    RefundDisposition,
    RefundRecord,
    ResultStatus,
    SettlementRecord,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.reconciliation import (
    reconcile_settlements,
)
from ecommerce_agent_platform.context.profit_reconciliation.infrastructure.fixture_loader import (
    load_dataset,
)
from ecommerce_agent_platform.interface.streamlit.pages.profit_reconciliation_tab import (
    _csv_bytes,
)


def _dt() -> datetime:
    return datetime(2026, 12, 3, 10, 15, tzinfo=timezone.utc)


def _line(
    record_id: str,
    *,
    order_id: str,
    sku_key: str,
    list_amount: str,
    discount: str,
    collected: str,
    cogs: str,
    platform_fee: str,
    fulfillment_fee: str,
    ad_fee: str,
) -> OrderLine:
    return OrderLine(
        record_id=record_id,
        order_id=order_id,
        store_id="store-A",
        sku_key=sku_key,
        warehouse_id="US-FBA-01",
        business_date=date(2026, 12, 3),
        occurred_at=_dt(),
        currency="USD",
        qty=1,
        list_amount=Decimal(list_amount),
        discount_amount=Decimal(discount),
        collected_amount=Decimal(collected),
        cogs_amount=Decimal(cogs),
        cogs_currency="USD",
        platform_fee=Decimal(platform_fee),
        fulfillment_fee=Decimal(fulfillment_fee),
        ad_fee=Decimal(ad_fee),
        fee_rate_version="US-FEE-2026Q4",
        list_amount_minor=None,
        discount_amount_minor=None,
        collected_amount_minor=None,
        cogs_amount_minor=None,
        source="pf_test",
        is_mock=True,
    )


def _refund(record_id: str, order_id: str, sku_key: str, amount: str) -> RefundRecord:
    return RefundRecord(
        record_id=record_id,
        order_id=order_id,
        store_id="store-A",
        sku_key=sku_key,
        warehouse_id="US-FBA-01",
        business_date=date(2026, 12, 10),
        occurred_at=datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc),
        currency="USD",
        refund_amount=Decimal(amount),
        refund_amount_minor=None,
        qty=1,
        disposition=RefundDisposition.REFUND_ONLY,
        inspection_evidence=None,
        inventory_disposition_evidence=None,
        source="pf_test",
        is_mock=True,
    )


def _settlement(
    record_id: str,
    *,
    side: str,
    order_id: str | None,
    amount: str | None,
    sku_key: str | None,
    txn: str = "sale",
    fee_rate_version: str | None = "US-FEE-2026Q4",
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
        source="pf_test",
        is_mock=True,
        side=side,
    )


def _bundle(
    *,
    orders: list[OrderLine],
    refunds: list[RefundRecord] | None = None,
    expected: list[SettlementRecord] | None = None,
    actual: list[SettlementRecord] | None = None,
) -> DatasetBundle:
    return DatasetBundle(
        dataset_id="pf",
        is_mock=True,
        source="pf_test",
        as_of=date(2026, 12, 15),
        default_period=Period(start=date(2026, 12, 1), end=date(2026, 12, 15)),
        orders=orders,
        refunds=refunds or [],
        fx_quotes=[],
        expected_settlements=expected or [],
        actual_settlements=actual or [],
    )


def test_pf01_same_order_same_sku_refund_deducted_once() -> None:
    sku = "store-A_T恤_白_M"
    bundle = _bundle(
        orders=[
            _line(
                "OL-A",
                order_id="ORD-MULTI",
                sku_key=sku,
                list_amount="1000.00",
                discount="50.00",
                collected="950.00",
                cogs="200.00",
                platform_fee="120.00",
                fulfillment_fee="80.00",
                ad_fee="150.00",
            ),
            _line(
                "OL-B",
                order_id="ORD-MULTI",
                sku_key=sku,
                list_amount="1000.00",
                discount="50.00",
                collected="950.00",
                cogs="200.00",
                platform_fee="120.00",
                fulfillment_fee="80.00",
                ad_fee="150.00",
            ),
        ],
        refunds=[_refund("RF-ONCE", "ORD-MULTI", sku, "100.00")],
        actual=[
            _settlement("ACT-MULTI", side="actual", order_id="ORD-MULTI", amount="1800.00", sku_key=sku)
        ],
        expected=[
            _settlement("EXP-MULTI", side="expected", order_id="ORD-MULTI", amount="1800.00", sku_key=sku)
        ],
    )
    result = ProfitReconciliationService().analyze_bundle(
        bundle,
        DashboardQuery(dataset_id="pf", store_id="store-A", sku_key=sku, currency="USD"),
    )
    assert result.bridge.refund == Decimal("100.00")
    assert result.bridge.net_sales == Decimal("1800.00")
    assert result.bridge.contribution_profit == Decimal("700.00")
    sku_row = next(item for item in result.sku_rows if item.sku_key == sku)
    assert sku_row.net_sales == Decimal("1800.00")
    assert sku_row.contribution_profit == Decimal("700.00")
    assert len(result.visible_refunds) == 1
    assert result.visible_refunds[0].record_id == "RF-ONCE"
    assert result.visible_refunds[0].refund_amount == Decimal("100.00")


def test_pf02_unattributed_settlement_not_mixed_into_sku() -> None:
    sku = "store-A_T恤_白_M"
    base = load_dataset("normal")
    extra = _settlement(
        "ACT-UNATTR",
        side="actual",
        order_id="ORD-UNATTR",
        amount="987.00",
        sku_key=None,
    )
    bundle = DatasetBundle(
        dataset_id=base.dataset_id,
        is_mock=base.is_mock,
        source=base.source,
        as_of=base.as_of,
        default_period=base.default_period,
        orders=base.orders,
        refunds=base.refunds,
        fx_quotes=base.fx_quotes,
        expected_settlements=base.expected_settlements,
        actual_settlements=list(base.actual_settlements) + [extra],
    )
    service = ProfitReconciliationService()
    sku_result = service.analyze_bundle(
        bundle,
        DashboardQuery(dataset_id="normal", store_id="store-A", sku_key=sku, currency="USD"),
    )
    assert sku_result.bridge.settlement_amount == Decimal("950.00")
    assert any(item.record_id == "ACT-UNATTR" for item in sku_result.unattributed_settlements)
    assert all(item.sku_key != sku for item in sku_result.unattributed_settlements)

    store_result = service.analyze_bundle(
        bundle,
        DashboardQuery(dataset_id="normal", store_id="store-A", currency="USD"),
    )
    assert any(item.record_id == "ACT-UNATTR" for item in store_result.unattributed_settlements)
    attributed_sku_keys = {
        item.sku_key for item in store_result.diffs if item.sku_key not in (None, "")
    }
    assert sku in attributed_sku_keys
    unattr_diffs = [item for item in store_result.diffs if item.order_id == "ORD-UNATTR"]
    assert unattr_diffs
    assert all(item.sku_key is None for item in unattr_diffs)


def test_pf03_missing_settlement_is_none_not_zero() -> None:
    service = ProfitReconciliationService()
    result = service.analyze(
        DashboardQuery(
            dataset_id="normal",
            store_id="store-A",
            sku_key="SKU-CNY-DEMO",
            currency="USD",
        )
    )
    assert result.bridge.settlement_amount is None
    assert result.bridge.settlement_amount != Decimal("0")
    assert any(item.reason_code == "missing_settlement" for item in result.missing_items)

    empty_bundle = _bundle(
        orders=[
            _line(
                "OL-Z",
                order_id="ORD-Z",
                sku_key="SKU-Z",
                list_amount="10.00",
                discount="0.00",
                collected="10.00",
                cogs="1.00",
                platform_fee="1.00",
                fulfillment_fee="1.00",
                ad_fee="1.00",
            )
        ]
    )
    empty = service.analyze_bundle(
        empty_bundle,
        DashboardQuery(dataset_id="pf", store_id="store-A", currency="USD"),
    )
    assert empty.bridge.settlement_amount is None
    csv_text = _csv_bytes(
        [
            reconcile_settlements(
                [_settlement("EXP-MISS", side="expected", order_id="ORD-Z", amount="10.00", sku_key="SKU-Z")],
                [],
            )[0]
        ]
    ).decode("utf-8-sig")
    assert "缺失 / 待核实" in csv_text
    assert ",0.00," not in csv_text.splitlines()[1]


def _conflict_records() -> tuple[list[SettlementRecord], list[SettlementRecord]]:
    expected = [
        _settlement("EXP-OK", side="expected", order_id="ORD-OK", amount="100.00", sku_key="SKU-A-DEMO")
    ]
    actual = [
        _settlement("ACT-OK", side="actual", order_id="ORD-OK", amount="100.00", sku_key="SKU-A-DEMO"),
        _settlement("ACT-CONFLICT", side="actual", order_id="ORD-OK", amount="100.00", sku_key="SKU-A-DEMO"),
        _settlement("ACT-CONFLICT", side="actual", order_id="ORD-OK", amount="13.00", sku_key="SKU-A-DEMO"),
    ]
    return expected, actual


def _diff_signature(diffs) -> tuple:
    return tuple(
        (
            item.diff_id,
            item.reason_code,
            item.status.value,
            None if item.difference is None else str(item.difference),
            None if item.actual_amount is None else str(item.actual_amount),
            item.pending_reason,
        )
        for item in diffs
    )


def test_pf04_identical_duplicate_is_order_independent() -> None:
    expected = [
        _settlement("EXP-1", side="expected", order_id="ORD-1", amount="50.00", sku_key="SKU-A-DEMO")
    ]
    actual = [
        _settlement("ACT-1", side="actual", order_id="ORD-1", amount="50.00", sku_key="SKU-A-DEMO"),
        _settlement("ACT-1", side="actual", order_id="ORD-1", amount="50.00", sku_key="SKU-A-DEMO"),
    ]
    signatures = {
        _diff_signature(reconcile_settlements(expected, list(order)))
        for order in permutations(actual)
    }
    assert len(signatures) == 1
    diffs = reconcile_settlements(expected, actual)
    matched = next(item for item in diffs if item.order_id == "ORD-1" and item.match_status == MatchStatus.MATCHED)
    assert matched.difference == Decimal("0.00")
    assert any(item.reason_code == "duplicate_record_id" for item in diffs)


def test_pf04_conflicting_duplicate_blocks_and_is_order_independent() -> None:
    expected, actual = _conflict_records()
    signatures = set()
    totals = set()
    for order in permutations(actual):
        diffs = reconcile_settlements(expected, list(order))
        signatures.add(_diff_signature(diffs))
        conflict = next(item for item in diffs if item.reason_code == "duplicate_record_id_conflict")
        assert conflict.status == ResultStatus.STOP
        assert "100.00" in conflict.pending_reason
        assert "13.00" in conflict.pending_reason
        totals.add(tuple(sorted(item.reason_code for item in diffs)))
    assert len(signatures) == 1
    assert len(totals) == 1

    reversed_diffs = reconcile_settlements(expected, list(reversed(actual)))
    forward_diffs = reconcile_settlements(expected, actual)
    assert _diff_signature(forward_diffs) == _diff_signature(reversed_diffs)
    # 冲突记录不得按先到先得把差额算成 0 或 -87。
    assert all(item.difference != Decimal("-87") for item in forward_diffs)
    assert all(
        item.difference != Decimal("0") or item.reason_code != "duplicate_record_id_conflict"
        for item in forward_diffs
    )
