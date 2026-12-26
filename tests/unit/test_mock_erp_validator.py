"""03-G｜FR-028 模拟 ERP 采购订单权威校验单元测试（仅只读校验，不写入不生单号）。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.compliance_filter import (
    SupplierCandidate,
    filter_compliant_suppliers,
)
from ecommerce_agent_platform.infrastructure.erp.validator import (
    ErpPurchaseValidationResult,
    ErpValidationStatus,
    MockErpPurchaseValidator,
)


def test_valid_supplier_and_positive_int_qty_passes_without_po_number() -> None:
    """合法供应商精确匹配且数量为严格正整数时通过，且不生成 PO 号或 confirmed 状态。"""
    source_master = ["SUP-WHITE", "SUP-RED"]
    validator = MockErpPurchaseValidator(source_master)
    # 修改外部主数据集合不影响已注入的只读快照
    source_master.clear()

    res = validator.validate("SUP-WHITE", 240)

    assert isinstance(res, ErpPurchaseValidationResult)
    assert res.valid is True
    assert res.status is ErpValidationStatus.VALID
    assert res.status.value == "valid"
    assert res.supplier_id == "SUP-WHITE"
    assert res.qty == 240
    assert not hasattr(res, "po_id")
    assert not hasattr(res, "po_number")
    assert "未写入" in res.reason and "未生成 PO 号" in res.reason
    assert validator.supplier_ids == frozenset({"SUP-WHITE", "SUP-RED"})


@pytest.mark.parametrize(
    "unknown_supplier",
    ["SUP-UNKNOWN", "sup-white", " SUP-WHITE", "SUP-WHITE "],
)
def test_unregistered_or_non_exact_supplier_id_is_rejected(unknown_supplier: str) -> None:
    """ERP 主数据不存在或大小写/空格不精确匹配的供应商必须拒绝。"""
    validator = MockErpPurchaseValidator(["SUP-WHITE"])

    res = validator.validate(unknown_supplier, 100)

    assert res.valid is False
    assert res.status is ErpValidationStatus.REJECTED
    assert "不在 ERP 主数据中" in res.reason


@pytest.mark.parametrize("bad_supplier", [None, "", "   ", "\t\n", 123, True])
def test_missing_blank_or_non_string_supplier_id_is_rejected(bad_supplier: object) -> None:
    """供应商标识缺失、空白或非字符串时拒绝。"""
    validator = MockErpPurchaseValidator(["SUP-WHITE"])

    res = validator.validate(bad_supplier, 100)

    assert res.valid is False
    assert res.status is ErpValidationStatus.REJECTED
    assert "supplier_id" in res.reason


def test_empty_erp_supplier_master_rejects_all() -> None:
    """ERP 供应商主数据为空时拒绝所有供应商并说明原因。"""
    validator = MockErpPurchaseValidator([])

    res = validator.validate("SUP-WHITE", 240)

    assert res.valid is False
    assert res.status is ErpValidationStatus.REJECTED
    assert "主数据为空" in res.reason


@pytest.mark.parametrize(
    "bad_qty",
    [0, -1, -240, True, False, 1.5, 10.0, Decimal("10"), Decimal("10.5"), "10", "abc", None],
)
def test_invalid_qty_is_rejected(bad_qty: object) -> None:
    """数量为 0、负数、布尔、小数、Decimal、字符串或空值时均拒绝。"""
    validator = MockErpPurchaseValidator(["SUP-WHITE"])

    res = validator.validate("SUP-WHITE", bad_qty)

    assert res.valid is False
    assert res.status is ErpValidationStatus.REJECTED
    assert "qty" in res.reason


def test_locally_compliant_supplier_unregistered_in_erp_is_rejected() -> None:
    """通过 FR-024 本地合规过滤但未在 ERP 主数据登记的供应商仍必须拒绝。"""
    compliant = filter_compliant_suppliers(
        [SupplierCandidate(supplier_id="SUP-LOCAL-OK", compliance="ok")]
    )
    assert [c.supplier_id for c in compliant] == ["SUP-LOCAL-OK"]

    validator = MockErpPurchaseValidator(["SUP-ERP-REGISTERED"])
    res = validator.validate(compliant[0].supplier_id, 240)

    assert res.valid is False
    assert res.status is ErpValidationStatus.REJECTED
    assert "SUP-LOCAL-OK" in res.reason
    assert "不在 ERP 主数据中" in res.reason


def test_validation_is_read_only_and_repeatable() -> None:
    """多次校验不修改主数据集合，不产生采购订单或写入副作用。"""
    validator = MockErpPurchaseValidator(["SUP-A", "SUP-B"])
    before = validator.supplier_ids

    r1 = validator.validate("SUP-A", 10)
    r2 = validator.validate("SUP-MISSING", 10)
    r3 = validator.validate("SUP-A", 0)
    r4 = validator.validate("SUP-A", 10)

    assert r1 == r4
    assert r1.valid is True
    assert r2.valid is False
    assert r3.valid is False
    assert validator.supplier_ids == before
    assert [s.value for s in ErpValidationStatus] == ["valid", "rejected"]
