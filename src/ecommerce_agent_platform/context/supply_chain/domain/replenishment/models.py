"""单商品补货决策领域模型。

本文件定义补货计算涉及的全部值对象、枚举和实体，保持不可变与纯 Python 实现，
不依赖界面框架、数据库或外部网络接口。
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime as _dt
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from typing import Any, Sequence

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


class DailySalesValidationError(ValueError):
    """每日销量数据校验异常（携带可识别错误码，禁止静默补零、覆盖或猜值）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str = "",
        record_index: int | None = None,
        record_date: str | None = None,
    ) -> None:
        self.code = code
        self.field = field
        self.record_index = record_index
        self.record_date = record_date
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class DailySalesRecord:
    """单店单仓单商品单自然日的原始销量记录（遵循 Alpha Q1）。

    01-R12c-1 仅负责数据承载与类型/完整性校验，不执行清洗、选窗或补货计算接入；
    遵循 D-2026-1225-01：纯整数数字字符串仅在读取层转换，领域层拒收字符串、浮点及布尔值冒充数量。
    """

    date: _dt.date
    ordered_qty: int
    cancelled_qty: int
    is_campaign_peak: bool
    is_stockout: bool

    def __post_init__(self) -> None:
        if not isinstance(self.date, _dt.date) or isinstance(self.date, _dt.datetime):
            raise DailySalesValidationError(
                "invalid_date",
                f"销售日期必须为自然日 date 对象（排除 datetime 及文本，当前为 {self.date!r}）。",
                field="date",
            )
        date_text = self.date.isoformat()
        for field_name, value in (
            ("ordered_qty", self.ordered_qty),
            ("cancelled_qty", self.cancelled_qty),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise DailySalesValidationError(
                    "invalid_quantity",
                    f"{date_text} 的 {field_name} 必须为非负整数（拒绝布尔值、小数、字符串或负数，当前为 {value!r}）。",
                    field=field_name,
                    record_date=date_text,
                )
        if self.cancelled_qty > self.ordered_qty:
            raise DailySalesValidationError(
                "cancelled_exceeds_ordered",
                f"{date_text} 的取消件数（{self.cancelled_qty}）不得大于下单件数（{self.ordered_qty}）。",
                field="cancelled_qty",
                record_date=date_text,
            )
        for field_name, value in (
            ("is_campaign_peak", self.is_campaign_peak),
            ("is_stockout", self.is_stockout),
        ):
            if not isinstance(value, bool):
                raise DailySalesValidationError(
                    "invalid_flag",
                    f"{date_text} 的 {field_name} 必须显式为布尔值（禁止缺省默认 False 或传数字/字符串，当前为 {value!r}）。",
                    field=field_name,
                    record_date=date_text,
                )


def validate_daily_sales_records(records: Sequence[DailySalesRecord]) -> None:
    """校验逐日销量记录集合的元素类型及自然日唯一性（禁止静默去重或覆盖）。"""
    seen_dates: set[_dt.date] = set()
    for idx, record in enumerate(records):
        if not isinstance(record, DailySalesRecord):
            raise DailySalesValidationError(
                "invalid_daily_sales_type",
                f"第 {idx} 条每日销量记录类型非法，期望 DailySalesRecord，实际为 {type(record).__name__}。",
                field="daily_sales",
                record_index=idx,
            )
        if record.date in seen_dates:
            date_text = record.date.isoformat()
            raise DailySalesValidationError(
                "duplicate_date",
                f"第 {idx} 条记录出现重复自然日 {date_text}，禁止静默覆盖或去重，请核实原始数据。",
                field="date",
                record_index=idx,
                record_date=date_text,
            )
        seen_dates.add(record.date)


@dataclass(frozen=True)
class SalesSnapshot:
    """销量快照（保留旧 30 天汇总字段，并独立挂载上市日与逐日销量记录）。

    明确区分：
    - net_sales_30d == 0：真实零销量（可正常参与计算，日均销量为 0）；
    - net_sales_30d is None：销量数据缺失（必须停止计算，禁止按 0 补齐，也不从 daily_sales 反推）；
    - non-integer net_sales_30d：禁止在解析层静默截断，保留原始值交由领域层按非法销量停止；
    - daily_sales is None 表示未提供逐日记录；() 表示显式提供空列表；缺日保留缺口供后续选窗判断。
    """

    sku_key: str
    net_sales_30d: int | float | Decimal | str | None
    window_days: int | float | Decimal | str = 30
    listed_on: _dt.date | None = None
    daily_sales: tuple[DailySalesRecord, ...] | None = None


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
    listed_on: _dt.date | None = None
    sales_window_start_date: _dt.date | None = None
    sales_window_end_date: _dt.date | None = None
    sales_window_days: int | None = None
    sales_valid_days: int | None = None
    sales_valid_net_sales: int | None = None
    sales_excluded_days: int | None = None
    sales_is_new_product_fallback: bool = False
    sales_window_failure_reason: str | None = None
    sales_cleaning_items: tuple[Any, ...] = ()
    sales_window_evaluations: tuple[Any, ...] = ()
    risk_reasons: tuple[str, ...] = ()
    over_budget_amount_cny: Decimal | None = None

    @property
    def is_over_budget(self) -> bool:
        """是否触发超预算风险（D-2026-1226-01：与计算 STOP 分离）。"""
        return StopReason.BUDGET_CONFLICT.value in self.risk_reasons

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
    risk_reasons: tuple[str, ...] = ()
    over_budget_amount_cny: Decimal | None = None
    approval_route: str | None = None

    @property
    def is_over_budget(self) -> bool:
        """草稿是否包含超预算风险标记。"""
        return StopReason.BUDGET_CONFLICT.value in self.risk_reasons
