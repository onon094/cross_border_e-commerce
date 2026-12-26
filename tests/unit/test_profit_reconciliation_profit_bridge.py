"""利润桥与多 SKU 合计单元测试。"""

from __future__ import annotations

from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.application.service import (
    classroom_two_sku_rows,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import ResultStatus
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import format_rate_percent
from ecommerce_agent_platform.context.profit_reconciliation.domain.profit_bridge import (
    aggregate_sku_profits,
    classroom_sample_bridge,
    compute_profit_bridge,
)


def test_sample_1_classroom_profit_bridge() -> None:
    result = classroom_sample_bridge()
    assert result.net_sales == Decimal("850")
    assert result.contribution_profit == Decimal("300")
    assert format_rate_percent(result.contribution_rate) == "35.29%"
    assert result.order_amount == Decimal("1000")
    assert result.net_receipts == Decimal("850")
    assert result.status == ResultStatus.OK


def test_sample_2_multi_sku_rate_not_average() -> None:
    aggregated = aggregate_sku_profits(classroom_two_sku_rows())
    assert aggregated.contribution_profit == Decimal("910")
    assert aggregated.net_sales == Decimal("1100")
    assert format_rate_percent(aggregated.contribution_rate) == "82.73%"
    average = (Decimal("0.10") + Decimal("0.90")) / Decimal("2")
    assert aggregated.contribution_rate != average


def test_missing_cogs_stops_without_zero_fill() -> None:
    result = compute_profit_bridge(
        list_sales=Decimal("1000"),
        discount=Decimal("50"),
        refund=Decimal("100"),
        cogs=None,
        platform_fee=Decimal("120"),
        fulfillment_fee=Decimal("80"),
        ad_fee=Decimal("150"),
        currency="USD",
    )
    assert result.status == ResultStatus.STOP
    assert result.contribution_profit is None
    assert result.contribution_rate is None
    assert result.cogs is None
    assert any(item.reason_code == "missing_cogs" for item in result.missing_items)
    assert result.net_sales == Decimal("850")


def test_non_positive_net_sales_rate_pending() -> None:
    result = compute_profit_bridge(
        list_sales=Decimal("100"),
        discount=Decimal("0"),
        refund=Decimal("100"),
        cogs=Decimal("10"),
        platform_fee=Decimal("1"),
        fulfillment_fee=Decimal("1"),
        ad_fee=Decimal("1"),
        currency="USD",
    )
    assert result.net_sales == Decimal("0")
    assert result.contribution_rate is None
    assert result.status == ResultStatus.PENDING_VERIFICATION
