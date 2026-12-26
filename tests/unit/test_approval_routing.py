"""FR-023 补货审批路由金额分档单元测试（依据需求书 §9.2.4）。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.approval_routing import (
    determine_approval_route,
)


@pytest.mark.parametrize(
    ("amount", "expected_route"),
    [
        (Decimal("2808"), "auto"),
        (Decimal("4800"), "auto"),
        (Decimal("9999.99"), "auto"),
        (Decimal("9999.999"), "auto"),
        (Decimal("0.01"), "auto"),
        (Decimal("10000"), "approval"),
        (Decimal("10000.00"), "approval"),
        (Decimal("10000.01"), "approval"),
        (Decimal("499999.99"), "approval"),
        (Decimal("500000"), "approval"),
        (Decimal("500000.00"), "approval"),
        (Decimal("500000.01"), "multi_approval"),
        (Decimal("500000.001"), "multi_approval"),
    ],
)
def test_determine_approval_route_boundaries(
    amount: Decimal,
    expected_route: str,
) -> None:
    """精确验证 §9.2.4 全部金额分档与边界值（<10000 / [10000,500000] / >500000）。"""
    result = determine_approval_route(amount)
    assert isinstance(result, str)
    assert result == expected_route


@pytest.mark.parametrize(
    "invalid_amount",
    [
        None,
        Decimal("0"),
        Decimal("0.00"),
        Decimal("-0.00"),
        Decimal("-0.01"),
        Decimal("-4800"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        True,
        False,
        "",
        "   ",
        "abc",
        "NaN",
        "Infinity",
        float("nan"),
        float("inf"),
        float("-inf"),
        {},
        [],
        0,
        -100,
    ],
    ids=[
        "none",
        "decimal_zero",
        "decimal_zero_cents",
        "decimal_neg_zero",
        "decimal_neg_cent",
        "decimal_neg_4800",
        "decimal_nan",
        "decimal_snan",
        "decimal_inf",
        "decimal_neg_inf",
        "bool_true",
        "bool_false",
        "empty_str",
        "blank_str",
        "text_abc",
        "str_nan",
        "str_inf",
        "float_nan",
        "float_inf",
        "float_neg_inf",
        "dict",
        "list",
        "int_zero",
        "int_neg_100",
    ],
)
def test_determine_approval_route_rejects_invalid_amounts(invalid_amount) -> None:
    """缺失、非有限、非正、布尔值或非法类型金额必须明确拒绝，不得默认返回 auto。"""
    with pytest.raises(ValueError):
        determine_approval_route(invalid_amount)


def test_determine_approval_route_accepts_exact_non_decimal_numeric_representations() -> None:
    """经由公共 to_decimal() 安全转换时，合法正整数/字符串仍按精确阈值分档。"""
    assert determine_approval_route(2808) == "auto"
    assert determine_approval_route("4800.00") == "auto"
    assert determine_approval_route("10000") == "approval"
    assert determine_approval_route("500000.01") == "multi_approval"
