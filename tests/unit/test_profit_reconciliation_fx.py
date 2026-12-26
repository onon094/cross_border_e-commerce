"""汇率换算与阻断单元测试。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.fx import (
    classroom_cny_to_usd,
    convert_amount,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import FxQuote, ResultStatus


def _quote(**overrides) -> FxQuote:
    payload = dict(
        record_id="FX-1",
        order_id="ORD-CNY-COST",
        from_currency="CNY",
        to_currency="USD",
        fx_rate=Decimal("7"),
        fx_direction="1 USD = rate CNY",
        fx_source="classroom_fixed_history",
        fx_date=date(2026, 12, 6),
        source="test",
        is_mock=True,
    )
    payload.update(overrides)
    return FxQuote(**payload)


def test_classroom_cny_to_usd() -> None:
    assert classroom_cny_to_usd(Decimal("1400"), Decimal("7")) == Decimal("200")


def test_convert_cny_cost_with_complete_quote() -> None:
    result = convert_amount(
        Decimal("1400"),
        "CNY",
        "USD",
        _quote(),
        source="test",
        is_mock=True,
    )
    assert result.status == ResultStatus.OK
    assert result.converted_amount == Decimal("200")
    assert result.fx_source == "classroom_fixed_history"


def test_missing_fx_source_stops_and_keeps_original() -> None:
    result = convert_amount(
        Decimal("1400"),
        "CNY",
        "USD",
        _quote(fx_source=None),
        source="test",
        is_mock=True,
    )
    assert result.status == ResultStatus.STOP
    assert result.converted_amount is None
    assert result.original_amount == Decimal("1400")
    assert result.reason_code == "missing_fx_source"


def test_non_positive_rate_stops() -> None:
    result = convert_amount(
        Decimal("1400"),
        "CNY",
        "USD",
        _quote(fx_rate=Decimal("0")),
        source="test",
        is_mock=True,
    )
    assert result.status == ResultStatus.STOP
    assert result.reason_code == "invalid_fx_rate"
