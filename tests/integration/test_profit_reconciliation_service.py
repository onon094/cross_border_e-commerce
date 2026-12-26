"""利润对账应用服务集成测试：正常/缺数数据集、补齐恢复与标识保留。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.application.service import (
    DashboardQuery,
    ProfitReconciliationService,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import MatchStatus, ResultStatus
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import format_rate_percent
from ecommerce_agent_platform.context.profit_reconciliation.infrastructure.fixture_loader import (
    load_dataset,
)


def test_normal_dataset_preserves_ids_and_multiline_order() -> None:
    bundle = load_dataset("normal")
    order_ids = [line.order_id for line in bundle.orders]
    assert "000123" in order_ids
    multi = [line for line in bundle.orders if line.order_id == "000123"]
    assert len(multi) == 2
    assert {line.record_id for line in multi} == {"0001", "0002"}
    classroom = next(line for line in bundle.orders if line.record_id == "OL-0001")
    assert classroom.sku_key == "store-A_T恤_白_M"
    assert classroom.warehouse_id == "US-FBA-01"
    assert classroom.store_id == "store-A"
    assert classroom.list_amount_minor == 100000


def test_classroom_sku_dashboard_matches_sample_1() -> None:
    service = ProfitReconciliationService()
    result = service.analyze(
        DashboardQuery(
            dataset_id="normal",
            store_id="store-A",
            sku_key="store-A_T恤_白_M",
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 15),
            currency="USD",
        )
    )
    assert result.bridge.net_sales == Decimal("850")
    assert result.bridge.contribution_profit == Decimal("300")
    assert format_rate_percent(result.bridge.contribution_rate) == "35.29%"
    profits = {item.factor: item.resulting_profit for item in result.sensitivity}
    assert profits["refund"] == Decimal("250")
    assert profits["ad_fee"] == Decimal("250")
    assert profits["cogs"] == Decimal("250")


def test_normal_reconciliation_covers_required_statuses() -> None:
    service = ProfitReconciliationService()
    result = service.analyze(DashboardQuery(dataset_id="normal", store_id="store-A", currency="USD"))
    statuses = {item.match_status for item in result.diffs}
    assert MatchStatus.PENDING in statuses or MatchStatus.AMOUNT_DIFF in statuses
    assert MatchStatus.ORDER_MISSING in statuses
    assert MatchStatus.PLATFORM_MISSING in statuses
    assert MatchStatus.DUPLICATE in statuses
    fee = next(item for item in result.diffs if item.order_id == "ORD-FEE-DIFF")
    assert fee.difference == Decimal("-3.00")
    assert fee.reason_code == "missing_fee_rate_version"
    split = next(item for item in result.diffs if item.order_id == "ORD-SPLIT")
    assert split.match_status == MatchStatus.MATCHED
    assert split.actual_amount == Decimal("200.00")


def test_sample_5_missing_cogs_and_fx_then_restore() -> None:
    service = ProfitReconciliationService()
    blocked = service.analyze(
        DashboardQuery(
            dataset_id="missing",
            store_id="store-A",
            currency="USD",
            restore_missing=False,
        )
    )
    assert blocked.bridge.status == ResultStatus.STOP
    assert blocked.bridge.contribution_profit is None
    assert blocked.visible_order_lines
    assert any(row["cogs_currency"] == "CNY" for row in blocked.original_currency_rows)
    assert any(item.reason_code in {"missing_cogs", "missing_fx_source"} for item in blocked.missing_items)

    restored = service.analyze(
        DashboardQuery(
            dataset_id="missing",
            store_id="store-A",
            currency="USD",
            restore_missing=True,
        )
    )
    assert restored.bridge.status != ResultStatus.STOP
    assert restored.bridge.contribution_profit is not None
    cny = next(item for item in restored.fx_results if item.original_currency == "CNY")
    assert cny.converted_amount == Decimal("200")
