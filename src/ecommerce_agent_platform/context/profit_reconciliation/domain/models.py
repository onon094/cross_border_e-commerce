"""利润与对账领域模型。标识为字符串，金额为 Decimal，缺失保持 None。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any


class ResultStatus(str, Enum):
    OK = "ok"
    PENDING_VERIFICATION = "pending_verification"
    STOP = "stop"
    ERROR = "error"


class RefundDisposition(str, Enum):
    RESTOCKABLE = "restockable"
    DEFECTIVE = "defective"
    REFUND_ONLY = "refund_only"
    UNKNOWN = "unknown"


class MatchStatus(str, Enum):
    MATCHED = "金额一致"
    AMOUNT_DIFF = "金额差异"
    ORDER_MISSING = "订单侧缺失"
    PLATFORM_MISSING = "平台侧缺失"
    DUPLICATE = "重复记录"
    PENDING = "待核实"


DISPOSITION_LABELS = {
    RefundDisposition.RESTOCKABLE: "退回可售",
    RefundDisposition.DEFECTIVE: "残次品",
    RefundDisposition.REFUND_ONLY: "仅退款不退货",
    RefundDisposition.UNKNOWN: "处置未知",
}


@dataclass(frozen=True)
class MissingItem:
    field_name: str
    reason_code: str
    message: str
    record_id: str | None = None
    order_id: str | None = None


@dataclass(frozen=True)
class TraceMeta:
    source: str
    is_mock: bool
    as_of: str | None = None
    formula_version: str = "profit-bridge-v1"


@dataclass(frozen=True)
class OrderLine:
    record_id: str
    order_id: str
    store_id: str
    sku_key: str
    warehouse_id: str
    business_date: date
    occurred_at: datetime
    currency: str
    qty: int
    list_amount: Decimal | None
    discount_amount: Decimal | None
    collected_amount: Decimal | None
    cogs_amount: Decimal | None
    cogs_currency: str | None
    platform_fee: Decimal | None
    fulfillment_fee: Decimal | None
    ad_fee: Decimal | None
    fee_rate_version: str | None
    list_amount_minor: int | None
    discount_amount_minor: int | None
    collected_amount_minor: int | None
    cogs_amount_minor: int | None
    source: str
    is_mock: bool
    po_id: str | None = None


@dataclass(frozen=True)
class RefundRecord:
    record_id: str
    order_id: str
    store_id: str
    sku_key: str
    warehouse_id: str
    business_date: date
    occurred_at: datetime
    currency: str
    refund_amount: Decimal | None
    refund_amount_minor: int | None
    qty: int
    disposition: RefundDisposition
    inspection_evidence: str | None
    inventory_disposition_evidence: str | None
    source: str
    is_mock: bool


@dataclass(frozen=True)
class FxQuote:
    record_id: str
    order_id: str | None
    from_currency: str | None
    to_currency: str | None
    fx_rate: Decimal | None
    fx_direction: str | None
    fx_source: str | None
    fx_date: date | None
    source: str
    is_mock: bool


@dataclass(frozen=True)
class SettlementRecord:
    record_id: str
    order_id: str | None
    store_id: str
    sku_key: str | None
    transaction_type: str | None
    currency: str | None
    settlement_period: str | None
    amount: Decimal | None
    amount_minor: int | None
    fee_rate_version: str | None
    business_date: date | None
    occurred_at: datetime | None
    source: str
    is_mock: bool
    side: str  # expected | actual


@dataclass(frozen=True)
class Period:
    start: date
    end: date

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.end

    def label(self) -> str:
        return f"{self.start.isoformat()}~{self.end.isoformat()}"


@dataclass(frozen=True)
class ProfitBridgeResult:
    status: ResultStatus
    currency: str | None
    list_sales: Decimal | None
    discount: Decimal | None
    refund: Decimal | None
    collected: Decimal | None
    net_receipts: Decimal | None
    net_sales: Decimal | None
    cogs: Decimal | None
    platform_fee: Decimal | None
    fulfillment_fee: Decimal | None
    ad_fee: Decimal | None
    contribution_profit: Decimal | None
    contribution_rate: Decimal | None
    order_amount: Decimal | None
    settlement_amount: Decimal | None
    missing_items: tuple[MissingItem, ...] = ()
    notes: tuple[str, ...] = ()
    source: str = ""
    is_mock: bool = True
    formula_version: str = "profit-bridge-v1"
    sku_key: str | None = None
    store_id: str | None = None


@dataclass(frozen=True)
class SkuProfitRow:
    sku_key: str
    store_id: str
    currency: str | None
    net_sales: Decimal | None
    contribution_profit: Decimal | None
    contribution_rate: Decimal | None
    status: ResultStatus
    missing_items: tuple[MissingItem, ...] = ()
    source: str = ""
    is_mock: bool = True


@dataclass(frozen=True)
class CostReversalResult:
    status: ResultStatus
    refund_record_id: str
    order_id: str
    sku_key: str
    disposition: RefundDisposition
    reversed_cogs: Decimal | None
    reason_code: str
    message: str
    source: str
    is_mock: bool


@dataclass(frozen=True)
class FxConversionResult:
    status: ResultStatus
    original_amount: Decimal | None
    original_currency: str | None
    converted_amount: Decimal | None
    target_currency: str | None
    fx_rate: Decimal | None
    fx_direction: str | None
    fx_source: str | None
    fx_date: date | None
    reason_code: str | None
    message: str
    source: str
    is_mock: bool


@dataclass(frozen=True)
class ReconciliationDiff:
    diff_id: str
    store_id: str
    order_id: str | None
    expected_record_ids: tuple[str, ...]
    actual_record_ids: tuple[str, ...]
    transaction_type: str | None
    currency: str | None
    settlement_period: str | None
    expected_amount: Decimal | None
    actual_amount: Decimal | None
    difference: Decimal | None
    fee_rate_version: str | None
    match_status: MatchStatus
    status: ResultStatus
    reason_code: str
    pending_reason: str
    next_action: str
    evidence_source: str
    actionability: int
    source: str
    is_mock: bool
    sku_key: str | None = None


@dataclass(frozen=True)
class SensitivityCase:
    factor: str
    factor_label: str
    delta: Decimal
    base_profit: Decimal | None
    resulting_profit: Decimal | None
    resulting_rate: Decimal | None
    responsible_action: str
    advice: str
    status: ResultStatus
    source: str
    is_mock: bool


@dataclass(frozen=True)
class DeductionScopeRow:
    metric_name: str
    discount: str
    refund: str
    cogs: str
    platform_fee: str
    fulfillment_fee: str
    ad_fee: str
    settlement: str
    note: str


@dataclass
class DatasetBundle:
    dataset_id: str
    is_mock: bool
    source: str
    as_of: date
    default_period: Period
    orders: list[OrderLine] = field(default_factory=list)
    refunds: list[RefundRecord] = field(default_factory=list)
    fx_quotes: list[FxQuote] = field(default_factory=list)
    expected_settlements: list[SettlementRecord] = field(default_factory=list)
    actual_settlements: list[SettlementRecord] = field(default_factory=list)
    restore_patch: dict[str, Any] = field(default_factory=dict)
