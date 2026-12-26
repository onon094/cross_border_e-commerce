"""FR-027 采购订单领域模型与创建校验（仅构造本地待提交对象）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》§8.2.9：
  - 采购订单为不可撤销动作（reversibility=False）；
  - 采购订单必然走人工审批（写操作更严，禁止因金额较低自动放行）；
- 工程约定：
  - 仅构造本地待提交控制面（pending_control_plane）对象，approval_id 固定为空（None）；
  - 使用 Decimal 精确计算采购总金额，保留原始幂等键；
  - 调用方不得覆盖强制审批、不可撤销、初始状态或空审批引用；
  - 本阶段枚举仅提供 pending_control_plane，禁止生成已审批或已下单状态；
  - 不修改 FR-023 试算审批路由，不接入幂等仓储、控制面、审批执行、ERP、数据库或页面。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from ecommerce_agent_platform.share.money import CURRENCY_CNY, to_decimal


class PurchaseOrderStatus(str, Enum):
    """采购订单初始状态枚举（03-A 阶段仅允许待提交控制面）。"""

    PENDING_CONTROL_PLANE = "pending_control_plane"


def _validate_non_blank_str(field_name: str, value: object) -> str:
    """校验标识字段为非空白字符串，并原样返回（不去除首尾字符）。"""
    if value is None:
        raise ValueError(f"字段 {field_name} 缺失（为 None）")
    if type(value) is not str:
        raise ValueError(f"字段 {field_name} 必须为字符串，实际为 {value!r}")
    if not value.strip():
        raise ValueError(f"字段 {field_name} 不能为空白")
    return value


def _validate_positive_int_qty(qty: object) -> int:
    """校验采购数量为严格正整数（排除布尔值、浮点、Decimal 与字符串）。"""
    if type(qty) is not int:
        raise ValueError(f"字段 qty 必须为正整数，实际为 {qty!r}")
    if qty <= 0:
        raise ValueError(f"字段 qty 必须大于 0，实际为 {qty}")
    return qty


def _parse_positive_unit_price(raw_price: object) -> Decimal:
    """校验人民币单价为有限正数 Decimal。"""
    if raw_price is None:
        raise ValueError("字段 unit_price_cny 缺失（为 None）")
    if isinstance(raw_price, str) and not raw_price.strip():
        raise ValueError("字段 unit_price_cny 缺失（为空白）")

    try:
        price = to_decimal(raw_price)  # type: ignore[arg-type]
    except ValueError as exc:
        raise ValueError(f"字段 unit_price_cny 非法或非有限: {raw_price!r}") from exc

    if price <= Decimal("0"):
        raise ValueError(f"字段 unit_price_cny 必须大于 0，实际为 {price}")
    return price


@dataclass(frozen=True)
class PurchaseOrder:
    """采购订单本地待提交领域对象（不可变且内置安全不变量校验）。"""

    sku_key: str
    supplier_id: str
    qty: int
    unit_price_cny: Decimal
    total_amount_cny: Decimal
    idempotency_key: str
    currency: str = CURRENCY_CNY
    status: PurchaseOrderStatus = PurchaseOrderStatus.PENDING_CONTROL_PLANE
    approval_id: None = None
    reversibility: bool = False
    approval_required: bool = True

    def __post_init__(self) -> None:
        # 绕过工厂直接实例化时，同样强制守住标识、数量、单价、总额及安全底线。
        _validate_non_blank_str("sku_key", self.sku_key)
        _validate_non_blank_str("supplier_id", self.supplier_id)
        _validate_non_blank_str("idempotency_key", self.idempotency_key)
        _validate_positive_int_qty(self.qty)

        if (
            type(self.unit_price_cny) is not Decimal
            or not self.unit_price_cny.is_finite()
            or self.unit_price_cny <= Decimal("0")
        ):
            raise ValueError(f"字段 unit_price_cny 必须为有限正数 Decimal，实际为 {self.unit_price_cny!r}")

        expected_total = Decimal(self.qty) * self.unit_price_cny
        if (
            type(self.total_amount_cny) is not Decimal
            or not self.total_amount_cny.is_finite()
            or self.total_amount_cny != expected_total
        ):
            raise ValueError(
                f"字段 total_amount_cny 必须精确等于 qty * unit_price_cny ({expected_total})，"
                f"实际为 {self.total_amount_cny!r}"
            )

        if self.currency != CURRENCY_CNY:
            raise ValueError(f"字段 currency 仅支持 {CURRENCY_CNY}，实际为 {self.currency!r}")

        if self.status is not PurchaseOrderStatus.PENDING_CONTROL_PLANE:
            raise ValueError(
                f"字段 status 在 03-A 阶段仅允许 {PurchaseOrderStatus.PENDING_CONTROL_PLANE.value}，"
                f"实际为 {self.status!r}"
            )

        if self.approval_id is not None:
            raise ValueError(f"字段 approval_id 初始必须为空（None），实际为 {self.approval_id!r}")

        if type(self.reversibility) is not bool or self.reversibility is not False:
            raise ValueError(f"字段 reversibility 强制为 False，禁止覆盖（实际为 {self.reversibility!r}）")

        if type(self.approval_required) is not bool or self.approval_required is not True:
            raise ValueError(
                f"字段 approval_required 强制为 True，禁止覆盖（实际为 {self.approval_required!r}）"
            )


def create_purchase_order(
    sku_key: str,
    supplier_id: str,
    qty: int,
    unit_price_cny: Decimal | int | str | float,
    idempotency_key: str,
) -> PurchaseOrder:
    """校验输入并构造待提交控制面的本地采购订单（强制审批、不可撤销、无覆盖参数）。"""
    valid_sku = _validate_non_blank_str("sku_key", sku_key)
    valid_supplier = _validate_non_blank_str("supplier_id", supplier_id)
    valid_key = _validate_non_blank_str("idempotency_key", idempotency_key)
    valid_qty = _validate_positive_int_qty(qty)
    valid_price = _parse_positive_unit_price(unit_price_cny)
    total_amount_cny = Decimal(valid_qty) * valid_price

    return PurchaseOrder(
        sku_key=valid_sku,
        supplier_id=valid_supplier,
        qty=valid_qty,
        unit_price_cny=valid_price,
        total_amount_cny=total_amount_cny,
        idempotency_key=valid_key,
        currency=CURRENCY_CNY,
        status=PurchaseOrderStatus.PENDING_CONTROL_PLANE,
        approval_id=None,
        reversibility=False,
        approval_required=True,
    )
