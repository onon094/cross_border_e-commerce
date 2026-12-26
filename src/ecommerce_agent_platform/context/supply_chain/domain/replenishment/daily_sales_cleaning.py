"""每日销量清洗纯函数领域模块（01-R12c-2，实施 Alpha Q2）。

职责边界：
- 仅基于输入的 DailySalesRecord 序列执行确定性逐日清洗与明细输出；
- 复用 models.py 的 DailySalesRecord 与 validate_daily_sales_records，不改写原始记录；
- 不转换数字字符串（遵循 D-2026-1225-01），不推断活动日，不补缺失自然日；
- 不执行窗口选择、日均除法舍入或补货计算接入。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import datetime as _dt
from enum import Enum

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    DailySalesRecord,
    DailySalesValidationError,
    validate_daily_sales_records,
)


class DailySalesCleaningStatus(str, Enum):
    """每日销量清洗结果状态（严格区分未提供、空集合、全部剔除与有有效日）。"""

    MISSING = "missing"
    EMPTY = "empty"
    NO_VALID_DAYS = "no_valid_days"
    OK = "ok"


class DailySalesExclusionReason(str, Enum):
    """单自然日被剔除的原因编码（多项重叠时全部保留，整天只扣一次）。"""

    CAMPAIGN_PEAK = "campaign_peak"
    FULL_CANCELLATION = "full_cancellation"
    STOCKOUT_ZERO_SALES = "stockout_zero_sales"


EXCLUSION_REASON_LABELS: dict[DailySalesExclusionReason, str] = {
    DailySalesExclusionReason.CAMPAIGN_PEAK: "活动峰值日",
    DailySalesExclusionReason.FULL_CANCELLATION: "全部取消",
    DailySalesExclusionReason.STOCKOUT_ZERO_SALES: "缺货零销量",
}


@dataclass(frozen=True)
class CleanedDailySalesItem:
    """单个实际记录日的清洗明细（不可变）。"""

    date: _dt.date
    ordered_qty: int
    cancelled_qty: int
    net_qty: int
    is_valid: bool
    included_net_qty: int
    exclusion_reasons: tuple[DailySalesExclusionReason, ...]
    reason_text: str


@dataclass(frozen=True)
class DailySalesCleaningResult:
    """每日销量清洗汇总与逐日明细结果（按自然日升序排列，与输入顺序无关）。"""

    status: DailySalesCleaningStatus
    items: tuple[CleanedDailySalesItem, ...]
    raw_record_count: int
    raw_ordered_total: int
    raw_cancelled_total: int
    raw_net_total: int
    valid_net_sales: int
    valid_days: int
    excluded_days: int


def clean_daily_sales(
    records: Sequence[DailySalesRecord] | None,
) -> DailySalesCleaningResult:
    """按 Alpha Q2 规则清洗每日销量记录。

    规则：
    1. records is None → 返回 status=MISSING（未提供逐日数据）；
    2. records 为空序列 → 返回 status=EMPTY（显式空集合）；
    3. 拒收 str/bytes/dict 等非记录序列，复用 validate_daily_sales_records 校验类型与自然日唯一性；
    4. 按自然日升序计算（不改写输入容器，结果与输入顺序无关）：
       - 活动峰值日（is_campaign_peak=True）剔除整天；
       - 下单大于 0 且全部取消（ordered_qty > 0 and cancelled_qty == ordered_qty）剔除整天；
       - 缺货且净销量为零（is_stockout=True and net_qty == 0）剔除整天；
       - 缺货但仍有正净销量、部分取消、正常零销量均保留净销量与 1 个有效日；
       - 多条排除条件同时命中时记录全部原因，但整天仅扣 1 次；
    5. 缺日不填充；若全部记录均被剔除返回 status=NO_VALID_DAYS（valid_days=0，不做除法）。
    """
    if records is None:
        return DailySalesCleaningResult(
            status=DailySalesCleaningStatus.MISSING,
            items=(),
            raw_record_count=0,
            raw_ordered_total=0,
            raw_cancelled_total=0,
            raw_net_total=0,
            valid_net_sales=0,
            valid_days=0,
            excluded_days=0,
        )

    if isinstance(records, (str, bytes, bytearray)) or not isinstance(records, Sequence):
        raise DailySalesValidationError(
            "invalid_daily_sales_type",
            f"records 必须为 DailySalesRecord 序列或 None，实际为 {type(records).__name__}。",
            field="daily_sales",
        )

    record_tuple = tuple(records)
    if not record_tuple:
        return DailySalesCleaningResult(
            status=DailySalesCleaningStatus.EMPTY,
            items=(),
            raw_record_count=0,
            raw_ordered_total=0,
            raw_cancelled_total=0,
            raw_net_total=0,
            valid_net_sales=0,
            valid_days=0,
            excluded_days=0,
        )

    validate_daily_sales_records(record_tuple)
    ordered_records = sorted(record_tuple, key=lambda item: item.date)

    cleaned_items: list[CleanedDailySalesItem] = []
    raw_ordered_total = 0
    raw_cancelled_total = 0
    raw_net_total = 0
    valid_net_sales = 0
    valid_days = 0
    excluded_days = 0

    for rec in ordered_records:
        net_qty = rec.ordered_qty - rec.cancelled_qty
        raw_ordered_total += rec.ordered_qty
        raw_cancelled_total += rec.cancelled_qty
        raw_net_total += net_qty

        reasons: list[DailySalesExclusionReason] = []
        if rec.is_campaign_peak:
            reasons.append(DailySalesExclusionReason.CAMPAIGN_PEAK)
        if rec.ordered_qty > 0 and rec.cancelled_qty == rec.ordered_qty:
            reasons.append(DailySalesExclusionReason.FULL_CANCELLATION)
        if rec.is_stockout and net_qty == 0:
            reasons.append(DailySalesExclusionReason.STOCKOUT_ZERO_SALES)

        if reasons:
            excluded_days += 1
            labels = "、".join(EXCLUSION_REASON_LABELS[r] for r in reasons)
            reason_text = f"已剔除（{labels}），整天仅扣减 1 天，计入 0 件。"
            cleaned_items.append(
                CleanedDailySalesItem(
                    date=rec.date,
                    ordered_qty=rec.ordered_qty,
                    cancelled_qty=rec.cancelled_qty,
                    net_qty=net_qty,
                    is_valid=False,
                    included_net_qty=0,
                    exclusion_reasons=tuple(reasons),
                    reason_text=reason_text,
                )
            )
        else:
            valid_days += 1
            valid_net_sales += net_qty
            if rec.cancelled_qty > 0:
                reason_text = f"有效计入（部分取消后净销 {net_qty} 件），计入 1 天。"
            elif rec.is_stockout and net_qty > 0:
                reason_text = f"有效计入（缺货但存在正净销量 {net_qty} 件），计入 1 天。"
            elif net_qty == 0:
                reason_text = "有效计入（正常在售零销量），计入 0 件、1 天。"
            else:
                reason_text = f"有效计入（正常在售净销 {net_qty} 件），计入 1 天。"
            cleaned_items.append(
                CleanedDailySalesItem(
                    date=rec.date,
                    ordered_qty=rec.ordered_qty,
                    cancelled_qty=rec.cancelled_qty,
                    net_qty=net_qty,
                    is_valid=True,
                    included_net_qty=net_qty,
                    exclusion_reasons=(),
                    reason_text=reason_text,
                )
            )

    status = (
        DailySalesCleaningStatus.OK
        if valid_days > 0
        else DailySalesCleaningStatus.NO_VALID_DAYS
    )
    return DailySalesCleaningResult(
        status=status,
        items=tuple(cleaned_items),
        raw_record_count=len(ordered_records),
        raw_ordered_total=raw_ordered_total,
        raw_cancelled_total=raw_cancelled_total,
        raw_net_total=raw_net_total,
        valid_net_sales=valid_net_sales,
        valid_days=valid_days,
        excluded_days=excluded_days,
    )
