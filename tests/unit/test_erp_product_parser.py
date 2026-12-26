"""03-H-R3｜ERP 商品接口数据解析与字段映射离线单元测试（虚构数据，零联网）。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from ecommerce_agent_platform.infrastructure.erp.product_parser import (
    ErpProductAmbiguousError,
    ErpProductNotFoundError,
    ErpProductResponseError,
    ParsedErpProduct,
    parse_erp_product,
)


def _valid_item(sku: str = "DEMO-SKU-001", **overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "sku": sku,
        "procurement_lead_days": 20,
        "moq": 120,
        "default_carton_qty": 24,
        "cost": 39.5,
        "official_attributes": {"currency": "CNY"},
    }
    item.update(overrides)
    return item


def test_exact_unique_match_maps_all_four_fields_with_decimal_cost_and_cny() -> None:
    """精确唯一命中（即使不是第一条）：正确映射四个字段、Decimal 成本及显式 CNY 币种。"""
    payload = {
        "items": [
            _valid_item("DEMO-SKU-OTHER", cost=99),
            _valid_item("DEMO-SKU-001", cost="20.05"),
        ],
        "total": 2,
    }

    parsed = parse_erp_product(payload, "DEMO-SKU-001")

    assert isinstance(parsed, ParsedErpProduct)
    assert parsed.sku == "DEMO-SKU-001"
    assert parsed.lead_time_days == 20
    assert parsed.moq == 120
    assert parsed.carton == 24
    assert parsed.unit_cost == Decimal("20.05")
    assert parsed.currency == "CNY"
    assert parsed.currency_status == "verified_cny"
    assert parsed.field_issues == ()
    assert parsed.ready_for_replenishment is True


def test_fuzzy_case_or_whitespace_match_is_rejected_not_first_item() -> None:
    """仅模糊/大小写/带空格匹配时禁止取第一条，必须报未命中。"""
    payload = {
        "items": [
            _valid_item("DEMO-SKU-001-PLUS"),
            _valid_item("demo-sku-001"),
            _valid_item(" DEMO-SKU-001"),
            _valid_item("DEMO-SKU-001 "),
        ],
        "total": 4,
    }

    with pytest.raises(ErpProductNotFoundError, match="DEMO-SKU-001"):
        parse_erp_product(payload, "DEMO-SKU-001")


def test_zero_match_raises_not_found() -> None:
    """空 items 或无匹配 SKU 时报未命中。"""
    with pytest.raises(ErpProductNotFoundError):
        parse_erp_product({"items": [], "total": 0}, "DEMO-SKU-001")


def test_duplicate_exact_match_raises_ambiguous_error() -> None:
    """同一响应中存在多条精确匹配 SKU 时拒绝任意选取第一条。"""
    payload = {
        "items": [
            _valid_item("DEMO-SKU-001", cost=20),
            _valid_item("DEMO-SKU-001", cost=25),
        ],
        "total": 2,
    }

    with pytest.raises(ErpProductAmbiguousError, match="2 条"):
        parse_erp_product(payload, "DEMO-SKU-001")


def test_missing_null_and_invalid_field_types_listed_without_defaults() -> None:
    """缺失、null、布尔、小数、字符串、非正数均逐项列出，禁止补默认值。"""
    payload = {
        "items": [
            {
                "sku": "DEMO-BAD",
                # procurement_lead_days 缺失
                "moq": None,
                "default_carton_qty": 24.5,
                "cost": True,
                "official_attributes": {"currency": "CNY"},
            }
        ]
    }

    parsed = parse_erp_product(payload, "DEMO-BAD")

    assert parsed.lead_time_days is None
    assert parsed.moq is None
    assert parsed.carton is None
    assert parsed.unit_cost is None
    assert parsed.ready_for_replenishment is False
    joined = " | ".join(parsed.field_issues)
    assert "procurement_lead_days" in joined
    assert "moq" in joined
    assert "default_carton_qty" in joined
    assert "cost" in joined


@pytest.mark.parametrize(
    ("bad_field", "bad_val"),
    [
        ("procurement_lead_days", 0),
        ("procurement_lead_days", -5),
        ("procurement_lead_days", True),
        ("procurement_lead_days", "20"),
        ("moq", 0),
        ("moq", False),
        ("moq", 12.0),
        ("default_carton_qty", 0),
        ("default_carton_qty", -12),
        ("default_carton_qty", "24"),
        ("cost", 0),
        ("cost", -1),
        ("cost", "NaN"),
        ("cost", "Infinity"),
        ("cost", ""),
        ("cost", "abc"),
    ],
)
def test_individual_invalid_field_values_are_flagged_not_defaulted(
    bad_field: str, bad_val: object
) -> None:
    """单项非法值必须标记对应字段异常且不落默认值。"""
    payload = {"items": [_valid_item("DEMO-SKU-001", **{bad_field: bad_val})]}

    parsed = parse_erp_product(payload, "DEMO-SKU-001")

    assert parsed.ready_for_replenishment is False
    assert any(bad_field in issue for issue in parsed.field_issues)


def test_unknown_missing_non_cny_and_conflicting_currency_handling() -> None:
    """币种缺失/空白标待核实，USD 标非 CNY 且不换汇，双处冲突标待核实。"""
    # 缺失币种（无 top-level currency 也无 official_attributes.currency）
    p_missing = parse_erp_product(
        {"items": [{k: v for k, v in _valid_item().items() if k != "official_attributes"}]},
        "DEMO-SKU-001",
    )
    assert p_missing.unit_cost == Decimal("39.5")
    assert p_missing.currency is None
    assert p_missing.currency_status == "pending_verification"
    assert p_missing.ready_for_replenishment is False
    assert any("待核实" in issue for issue in p_missing.field_issues)

    # 非人民币（不做汇率转换，保持原 Decimal 成本）
    p_usd = parse_erp_product(
        {"items": [_valid_item(official_attributes={"currency": "USD"})]},
        "DEMO-SKU-001",
    )
    assert p_usd.unit_cost == Decimal("39.5")
    assert p_usd.currency == "USD"
    assert p_usd.currency_status == "non_cny"
    assert p_usd.ready_for_replenishment is False

    # 顶层与 official_attributes 币种冲突
    p_conflict = parse_erp_product(
        {"items": [_valid_item(currency="CNY", official_attributes={"currency": "USD"})]},
        "DEMO-SKU-001",
    )
    assert p_conflict.currency is None
    assert p_conflict.currency_status == "pending_verification"
    assert p_conflict.ready_for_replenishment is False
    assert any("不一致" in issue for issue in p_conflict.field_issues)


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        "not-a-dict",
        {},
        {"items": None},
        {"items": "not-a-list"},
        {"items": ["not-a-dict"]},
    ],
)
def test_malformed_response_payload_raises_response_error(bad_payload: object) -> None:
    """异常响应结构必须抛出 ErpProductResponseError。"""
    with pytest.raises(ErpProductResponseError):
        parse_erp_product(bad_payload, "DEMO-SKU-001")


@pytest.mark.parametrize("bad_sku", ["", "   ", None, 123, True])
def test_invalid_target_sku_raises_response_error(bad_sku: object) -> None:
    """非法目标 SKU 必须拒绝。"""
    with pytest.raises(ErpProductResponseError):
        parse_erp_product({"items": [_valid_item()]}, bad_sku)  # type: ignore[arg-type]
