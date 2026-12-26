"""利润对账金额精度单元测试。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.profit_reconciliation.domain.money import (
    MoneyError,
    decimal_to_minor,
    exchange_amount,
    format_amount,
    format_rate_percent,
    minor_to_decimal,
    parse_optional_amount,
    preserve_id,
    to_decimal,
)


def test_reject_float_amount() -> None:
    with pytest.raises(MoneyError, match="float"):
        to_decimal(20.00)


def test_exchange_string_and_minor_units() -> None:
    amount = to_decimal("20.00")
    assert amount == Decimal("20.00")
    assert minor_to_decimal(2000) == Decimal("20.00")
    assert decimal_to_minor(amount) == 2000
    assert exchange_amount(amount) == "20.00"
    assert parse_optional_amount(None) is None
    assert format_amount(None) == "待核实"


def test_display_rounding_half_up() -> None:
    assert format_amount(Decimal("1.225")) == "1.23"
    assert format_rate_percent(Decimal("300") / Decimal("850")) == "35.29%"
    assert format_rate_percent(Decimal("910") / Decimal("1100")) == "82.73%"


def test_preserve_leading_zeros_and_case() -> None:
    assert preserve_id("000123", "order_id") == "000123"
    assert preserve_id("store-A", "store_id") == "store-A"
    assert preserve_id("store-A_T恤_白_M", "sku_key") == "store-A_T恤_白_M"
