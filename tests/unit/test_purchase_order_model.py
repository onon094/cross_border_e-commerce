"""03-A｜FR-027 采购订单领域模型与创建校验单元测试（依据需求书 §8.2.9）。"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
    PurchaseOrderStatus,
    create_purchase_order,
)


@pytest.mark.parametrize(
    ("sku_key", "supplier_id", "qty", "unit_price", "idempotency_key", "expected_total"),
    [
        ("store-A_T恤_白_M", "SUP-WHITE", 240, Decimal("20"), "PO-REQ-WHITE-001", Decimal("4800")),
        ("TEE-RD-S", "SUP-RED", 72, Decimal("39"), "PO-REQ-RED-001", Decimal("2808")),
        ("SKU-10K", "SUP-10K", 1000, Decimal("10"), "PO-REQ-10K", Decimal("10000")),
        ("SKU-OVER-500K", "SUP-BIG", 1000, Decimal("500.01"), "PO-REQ-500K-PLUS", Decimal("500010.00")),
    ],
)
def test_all_purchase_orders_require_approval_and_are_irreversible_pending_control_plane(
    sku_key: str,
    supplier_id: str,
    qty: int,
    unit_price: Decimal,
    idempotency_key: str,
    expected_total: Decimal,
) -> None:
    """无论金额低于 1 万、等于 1 万或超过 50 万，均必须审批、不可撤销、待提交控制面且审批引用为空。"""
    po = create_purchase_order(
        sku_key=sku_key,
        supplier_id=supplier_id,
        qty=qty,
        unit_price_cny=unit_price,
        idempotency_key=idempotency_key,
    )

    assert po.sku_key == sku_key
    assert po.supplier_id == supplier_id
    assert po.qty == qty
    assert po.unit_price_cny == unit_price
    assert po.total_amount_cny == expected_total
    assert po.currency == "CNY"
    assert po.idempotency_key == idempotency_key
    assert po.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
    assert po.status.value == "pending_control_plane"
    assert po.approval_id is None
    assert po.reversibility is False
    assert po.approval_required is True


def test_preserves_exact_original_idempotency_key_and_decimal_precision() -> None:
    """保留原始幂等键；小数金额精确计算（无浮点误差、不提前舍入）。"""
    raw_key = "  PO-RAW-KEY-001  "
    po = create_purchase_order(
        sku_key="SKU-DEC",
        supplier_id="SUP-DEC",
        qty=3,
        unit_price_cny=Decimal("0.1"),
        idempotency_key=raw_key,
    )
    assert po.idempotency_key == raw_key
    assert po.total_amount_cny == Decimal("0.3")

    po_frac = create_purchase_order(
        sku_key="SKU-FRAC",
        supplier_id="SUP-FRAC",
        qty=3,
        unit_price_cny="19.995",
        idempotency_key="PO-FRAC-001",
    )
    assert po_frac.unit_price_cny == Decimal("19.995")
    assert po_frac.total_amount_cny == Decimal("59.985")


def test_caller_cannot_override_mandatory_approval_irreversibility_or_status() -> None:
    """工厂不接受覆盖参数；直接构造或篡改对象也无法跳过强制审批、不可撤销或生成已审批/已下单状态。"""
    with pytest.raises(TypeError):
        create_purchase_order(  # type: ignore[call-arg]
            sku_key="SKU-1",
            supplier_id="SUP-1",
            qty=10,
            unit_price_cny=Decimal("10"),
            idempotency_key="K-1",
            approval_required=False,
        )

    with pytest.raises(TypeError):
        create_purchase_order(  # type: ignore[call-arg]
            sku_key="SKU-1",
            supplier_id="SUP-1",
            qty=10,
            unit_price_cny=Decimal("10"),
            idempotency_key="K-1",
            reversibility=True,
        )

    with pytest.raises(TypeError):
        create_purchase_order(  # type: ignore[call-arg]
            sku_key="SKU-1",
            supplier_id="SUP-1",
            qty=10,
            unit_price_cny=Decimal("10"),
            idempotency_key="K-1",
            status="approved",
        )

    with pytest.raises(ValueError, match="reversibility"):
        PurchaseOrder(
            sku_key="SKU-1",
            supplier_id="SUP-1",
            qty=10,
            unit_price_cny=Decimal("10"),
            total_amount_cny=Decimal("100"),
            idempotency_key="K-1",
            reversibility=True,
        )

    with pytest.raises(ValueError, match="approval_required"):
        PurchaseOrder(
            sku_key="SKU-1",
            supplier_id="SUP-1",
            qty=10,
            unit_price_cny=Decimal("10"),
            total_amount_cny=Decimal("100"),
            idempotency_key="K-1",
            approval_required=False,
        )

    for forbidden_status in ("approved", "ordered", "confirmed", "pending_approval"):
        with pytest.raises(ValueError, match="status"):
            PurchaseOrder(
                sku_key="SKU-1",
                supplier_id="SUP-1",
                qty=10,
                unit_price_cny=Decimal("10"),
                total_amount_cny=Decimal("100"),
                idempotency_key="K-1",
                status=forbidden_status,  # type: ignore[arg-type]
            )

    with pytest.raises(ValueError, match="approval_id"):
        PurchaseOrder(
            sku_key="SKU-1",
            supplier_id="SUP-1",
            qty=10,
            unit_price_cny=Decimal("10"),
            total_amount_cny=Decimal("100"),
            idempotency_key="K-1",
            approval_id="APR-001",  # type: ignore[arg-type]
        )

    po = create_purchase_order("SKU-1", "SUP-1", 10, Decimal("10"), "K-IMMUTABLE")
    with pytest.raises(FrozenInstanceError):
        po.approval_required = False  # type: ignore[misc]


def test_direct_construction_rejects_mismatched_total_amount() -> None:
    """绕过工厂直接构造 PurchaseOrder 时，篡改总金额必须报错。"""
    with pytest.raises(ValueError, match="total_amount_cny"):
        PurchaseOrder(
            sku_key="SKU-1",
            supplier_id="SUP-1",
            qty=10,
            unit_price_cny=Decimal("20"),
            total_amount_cny=Decimal("199"),
            idempotency_key="K-BAD-TOTAL",
        )


def test_status_enum_exposes_only_pending_control_plane() -> None:
    """本阶段枚举仅包含 pending_control_plane，禁止预置已审批或已下单状态。"""
    assert [member.value for member in PurchaseOrderStatus] == ["pending_control_plane"]


@pytest.mark.parametrize("field_name", ["sku_key", "supplier_id", "idempotency_key"])
@pytest.mark.parametrize("bad_value", [None, "", "   ", "\t\n", 123, True])
def test_rejects_missing_blank_or_non_string_identifiers(field_name: str, bad_value: object) -> None:
    """拒绝缺失、空白或非字符串的 SKU、供应商标识和幂等键。"""
    kwargs: dict[str, object] = {
        "sku_key": "SKU-OK",
        "supplier_id": "SUP-OK",
        "qty": 10,
        "unit_price_cny": Decimal("20"),
        "idempotency_key": "PO-KEY-OK",
    }
    kwargs[field_name] = bad_value

    with pytest.raises(ValueError, match=field_name):
        create_purchase_order(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_qty", [0, -1, -240, 1.5, Decimal("10.0"), Decimal("10.5"), "10", True, False, None])
def test_rejects_non_positive_non_integer_and_bool_qty(bad_qty: object) -> None:
    """拒绝非正数、小数、字符串、布尔及空值数量。"""
    with pytest.raises(ValueError, match="qty"):
        create_purchase_order(
            sku_key="SKU-OK",
            supplier_id="SUP-OK",
            qty=bad_qty,  # type: ignore[arg-type]
            unit_price_cny=Decimal("20"),
            idempotency_key="PO-KEY-OK",
        )


@pytest.mark.parametrize(
    "bad_price",
    [None, 0, Decimal("0.00"), Decimal("-1"), Decimal("-0.01"), Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), float("nan"), float("inf"), True, False, "", "   ", "abc"],
)
def test_rejects_missing_non_finite_non_positive_and_invalid_unit_price(bad_price: object) -> None:
    """拒绝缺失、非有限、非正数、布尔及非法单价。"""
    with pytest.raises(ValueError, match="unit_price_cny"):
        create_purchase_order(
            sku_key="SKU-OK",
            supplier_id="SUP-OK",
            qty=10,
            unit_price_cny=bad_price,  # type: ignore[arg-type]
            idempotency_key="PO-KEY-OK",
        )
