"""单商品补货决策领域模型。

本文件定义补货计算涉及的全部值对象、枚举和实体，保持不可变与纯 Python 实现，
不依赖界面框架、数据库或外部网络接口。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from typing import Any

from ecommerce_agent_platform.share.money import CURRENCY_CNY


class CalculationStatus(str, Enum):
    """补货计算最终状态。"""

    OK = "ok"
    STOP = "stop"


class StopReason(str, Enum):
    """触发停止条件的具体原因编码（遵循需求书 FR-020 与任务 01 规则）。"""

    MISSING_SALES = "missing_sales"
    INVALID_SALES = "invalid_sales"
    NEGATIVE_INVENTORY = "negative_inventory"
    INVALID_INVENTORY = "invalid_inventory"
    INVALID_CARTON = "invalid_carton"
    INVALID_RULE_PARAMETER = "invalid_rule_parameter"
    MISSING_KEY_DATE = "missing_key_date"
    IN_TRANSIT_CONFLICT = "in_transit_conflict"
    INVALID_IN_TRANSIT = "invalid_in_transit"
    BUDGET_CONFLICT = "budget_conflict"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"


STOP_REASON_LABELS: dict[StopReason, str] = {
    StopReason.MISSING_SALES: "销量数据缺失",
    StopReason.INVALID_SALES: "销量数据非法",
    StopReason.NEGATIVE_INVENTORY: "库存数量为负",
    StopReason.INVALID_INVENTORY: "可售库存数据非法",
    StopReason.INVALID_CARTON: "箱规非正数",
    StopReason.INVALID_RULE_PARAMETER: "补货规则参数非法",
    StopReason.MISSING_KEY_DATE: "缺少关键日期（待核实）",
    StopReason.IN_TRANSIT_CONFLICT: "同号在途货件数据冲突（待核实）",
    StopReason.INVALID_IN_TRANSIT: "在途货件数据非法",
    StopReason.BUDGET_CONFLICT: "整箱后货值超出预算",
    StopReason.IDEMPOTENCY_CONFLICT: "同一请求标识内容冲突",
}


def format_exact_quantity(value: Fraction | None) -> str:
    """将精确分数形式的件数/日销量格式化为中文可读数值。

    若为整数直接显示整数；若为有限小数显示精确小数；若为无限循环小数保留 4 位近似值并附原始分数，
    确保中间计算过程透明且可复算。
    """
    if value is None:
        return "—"
    if value.denominator == 1:
        return str(value.numerator)

    # 判断分母是否仅含质因子 2 和 5（有限小数）
    denom = value.denominator
    while denom % 2 == 0:
        denom //= 2
    while denom % 5 == 0:
        denom //= 5
    if denom == 1:
        decimal_val = Decimal(value.numerator) / Decimal(value.denominator)
        text = format(decimal_val.normalize(), "f")
        return text

    approx = Decimal(value.numerator) / Decimal(value.denominator)
    return f"{approx:.4f}（精确分数 {value.numerator}/{value.denominator}）"


@dataclass(frozen=True)
class SalesSnapshot:
    """近 30 天销量快照。

    明确区分：
    - net_sales_30d == 0：真实零销量（可正常参与计算，日均销量为 0）；
    - net_sales_30d is None：销量数据缺失（必须停止计算，禁止按 0 补齐）；
    - 非整件值（如小数/浮点）：禁止在解析层静默截断，保留原始值交由领域层按非法销量停止。
    """

    sku_key: str
    net_sales_30d: int | float | Decimal | str | None
    window_days: int | float | Decimal | str = 30


@dataclass(frozen=True)
class InventorySnapshot:
    """单店单仓单商品的库存快照。

    口径说明：
    - 净缺口计算仅扣减本地可售（on_hand_available）与亚马逊仓可售（fba_available）；
    - 预留（reserved）与不可用（unavailable）仅作为库存事实参照，不重复扣减。
    """

    sku_key: str
    store_id: str
    warehouse_id: str
    on_hand_available: int | float | Decimal | str | None
    fba_available: int | float | Decimal | str | None
    reserved: int | None = None
    unavailable: int | None = None


@dataclass(frozen=True)
class InTransitShipment:
    """在途货件记录（遵循 D-2026-1226-03：预计到达日与预计可售日独立保存，不互相兜底）。

    estimated_arrival_date 置尾并默认 None，以保持既有位置参数不发生错位；
    补货抵扣判断仅使用 estimated_arrival_date <= 目标到仓日，available_date 仅作展示提示。
    """

    shipment_id: str | bool | dict[str, Any] | list[Any] | None
    sku_key: str
    quantity: int
    status: str
    available_date: date | str | int | bool | dict[str, Any] | list[Any] | None
    store_id: str | None = None
    warehouse_id: str | None = None
    note: str = ""
    estimated_arrival_date: date | str | int | bool | dict[str, Any] | list[Any] | None = None


@dataclass(frozen=True)
class InTransitEvaluationItem:
    """单条在途货件的判定明细，用于向用户解释是否计入及排除原因（独立保留双日期）。"""

    shipment_id: str
    sku_key: str
    quantity: int
    status: str
    available_date: date | str | int | bool | dict[str, Any] | list[Any] | None
    included: bool
    effective_quantity: int
    reason: str
    estimated_arrival_date: date | str | int | bool | dict[str, Any] | list[Any] | None = None


@dataclass(frozen=True)
class ReplenishmentRule:
    """补货规则与成本预算参数。"""

    lead_time_days: int
    safety_days: int
    moq: int
    carton_qty: int | float | Decimal | str | None
    unit_cost_cny: Decimal
    budget_cny: Decimal
    currency: str | int | bool | dict[str, Any] | list[Any] | None = CURRENCY_CNY


@dataclass(frozen=True)
class SkuReplenishmentSnapshot:
    """单店、单仓、单商品、单观察日的完整输入数据快照。"""

    snapshot_id: str
    sku_key: str
    product_name: str
    store_id: str
    warehouse_id: str
    as_of: date | None
    sales: SalesSnapshot
    inventory: InventorySnapshot
    in_transit_shipments: tuple[InTransitShipment, ...]
    rule: ReplenishmentRule
    description: str = ""


@dataclass(frozen=True)
class ReplenishmentCalculation:
    """补货试算领域输出结果（包含中间指标、在途明细、货值与中文可读依据）。"""

    sku_key: str
    product_name: str
    store_id: str
    warehouse_id: str
    as_of: date | None
    status: CalculationStatus
    stop_reason: StopReason | None
    stop_message: str | None
    target_arrival_date: date | None
    net_sales_30d: int | float | Decimal | str | None
    window_days: int | float | Decimal | str
    lead_time_days: int
    safety_days: int
    daily_avg_sales: Fraction | None
    target_inventory: Fraction | None
    on_hand_available: int | float | Decimal | str | None
    fba_available: int | float | Decimal | str | None
    reserved: int | None
    unavailable: int | None
    effective_in_transit: int | None
    in_transit_evaluations: tuple[InTransitEvaluationItem, ...]
    net_gap: Fraction | None
    moq: int
    carton_qty: int | float | Decimal | str | None
    suggested_cartons: int | None
    suggested_qty: int | None
    unit_cost_cny: Decimal
    budget_cny: Decimal
    cargo_value_cny: Decimal | None
    currency: str | int | bool | dict[str, Any] | list[Any] | None = CURRENCY_CNY
    calculation_steps: tuple[str, ...] = ()

    @property
    def daily_avg_sales_display(self) -> str:
        """日均销量中文可读文本。"""
        return format_exact_quantity(self.daily_avg_sales)

    @property
    def target_inventory_display(self) -> str:
        """目标库存中文可读文本。"""
        return format_exact_quantity(self.target_inventory)

    @property
    def net_gap_display(self) -> str:
        """净缺口中文可读文本。"""
        return format_exact_quantity(self.net_gap)

    @property
    def stop_reason_label(self) -> str | None:
        """停止原因的中文标签。"""
        if self.stop_reason is None:
            return None
        return STOP_REASON_LABELS[self.stop_reason]


@dataclass(frozen=True)
class ReplenishmentDraft:
    """模拟补货草稿（仅保存在当前会话内存中，绝不代表已下单或写入 ERP）。"""

    draft_id: str
    idempotency_key: str
    sku_key: str
    product_name: str
    store_id: str
    warehouse_id: str
    as_of: date
    target_arrival_date: date
    lead_time_days: int
    safety_days: int
    budget_cny: Decimal
    suggested_cartons: int
    suggested_qty: int
    cargo_value_cny: Decimal
    currency: str
    created_at: datetime
    is_simulated: bool = True
    notice: str = "模拟试算，未下单（仅内存保存，未写入 ERP 或数据库）"
