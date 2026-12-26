"""RMA与退货率确定性计算；缺失分母保持未知，计算不提前舍入。"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable

from ecommerce_agent_platform.context.customer_service.domain.models import (
    FulfillmentEvent,
    Period,
    RmaEvent,
    RmaMetrics,
    SegmentMetric,
)


def _count(value: int | None, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} 必须是整数或 None")
    if value < 0:
        raise ValueError(f"{field} 不能为负数")
    return value


def calculate_return_rate(returned_units: int | None, fulfilled_units: int | None) -> Decimal | None:
    """返回 0..1 比率；分母缺失或为零时未知。"""
    returned = _count(returned_units, "returned_units")
    fulfilled = _count(fulfilled_units, "fulfilled_units")
    if returned is None or fulfilled is None or fulfilled == 0:
        return None
    return Decimal(returned) / Decimal(fulfilled)


def format_rate_percent(rate: Decimal | None) -> str:
    if rate is None:
        return "未知"
    if not isinstance(rate, Decimal):
        raise TypeError("rate 必须是 Decimal 或 None")
    return f"{(rate * Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}%"


def format_amount(amount: Decimal) -> str:
    if not isinstance(amount, Decimal):
        raise TypeError("amount 必须是 Decimal")
    return f"{amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def calculate_rma_metrics(
    *,
    store_id: str,
    sku_key: str,
    period: Period,
    fulfillments: Iterable[FulfillmentEvent],
    rma_events: Iterable[RmaEvent],
    low_sample_threshold: int = 10,
) -> RmaMetrics:
    if not isinstance(store_id, str) or not isinstance(sku_key, str):
        raise TypeError("store_id 与 sku_key 必须为字符串")
    if isinstance(low_sample_threshold, bool) or not isinstance(low_sample_threshold, int) or low_sample_threshold < 1:
        raise ValueError("低样本阈值必须为正整数")
    fulfillment_rows = [row for row in fulfillments if row.store_id == store_id and row.sku_key == sku_key and period.contains(row.fulfilled_date)]
    return_rows = [row for row in rma_events if row.store_id == store_id and row.sku_key == sku_key and period.contains(row.event_date)]
    reasons: list[str] = []

    if not fulfillment_rows or any(row.fulfilled_units is None for row in fulfillment_rows):
        fulfilled: int | None = None
        reasons.append("fulfilled_units_missing_or_incomplete")
    else:
        fulfilled = sum(_count(row.fulfilled_units, "fulfilled_units") or 0 for row in fulfillment_rows)
        if fulfilled == 0:
            reasons.append("fulfilled_units_zero")

    if not return_rows or any(row.returned_units is None for row in return_rows):
        returned: int | None = None
        reasons.append("returned_units_missing_or_incomplete")
    else:
        returned = sum(_count(row.returned_units, "returned_units") or 0 for row in return_rows)

    if not return_rows or any(row.application_units is None for row in return_rows):
        applications: int | None = None
        reasons.append("return_applications_missing_or_incomplete")
    else:
        applications = sum(_count(row.application_units, "application_units") or 0 for row in return_rows)

    if not return_rows or any(row.sellable_restocked_units is None for row in return_rows):
        restocked: int | None = None
        reasons.append("sellable_restocked_units_missing_or_incomplete")
    else:
        restocked = sum(_count(row.sellable_restocked_units, "sellable_restocked_units") or 0 for row in return_rows)

    refund_totals: dict[str, Decimal] = defaultdict(Decimal)
    for row in return_rows:
        if row.refunded_amount is not None:
            if not isinstance(row.refunded_amount, Decimal):
                raise TypeError("退款金额在计算边界必须已经是 Decimal")
            if row.currency is None:
                raise ValueError("退款金额缺少币种")
            refund_totals[row.currency] += row.refunded_amount
    if return_rows and any(row.returned_units not in (None, 0) and row.refunded_amount is None for row in return_rows):
        reasons.append("refunded_amount_incomplete")

    rate = calculate_return_rate(returned, fulfilled)
    low_sample = fulfilled is not None and fulfilled < low_sample_threshold
    if low_sample and fulfilled > 0:
        reasons.append("low_sample_warning_no_quality_defect_inference")
    if rate is None and fulfilled == 0:
        reasons.append("return_rate_unknown_zero_denominator")
    return RmaMetrics(
        store_id=store_id,
        sku_key=sku_key,
        period=period,
        application_units=applications,
        returned_units=returned,
        refunded_amount_by_currency=dict(refund_totals),
        sellable_restocked_units=restocked,
        fulfilled_units=fulfilled,
        return_rate=rate,
        low_sample=low_sample,
        low_sample_threshold=low_sample_threshold,
        missing_reasons=tuple(dict.fromkeys(reasons)),
        source="offline_anonymized_demo",
        is_mock=True,
    )


def segment_return_events(
    *,
    store_id: str,
    sku_key: str,
    period: Period,
    fulfillments: Iterable[FulfillmentEvent],
    rma_events: Iterable[RmaEvent],
) -> tuple[SegmentMetric, ...]:
    """按款式/尺码/批次切分；不根据小样本直接下质量结论。"""
    groups: dict[tuple[str | None, str | None, str | None], dict[str, object]] = {}
    for row in rma_events:
        if row.store_id != store_id or row.sku_key != sku_key or not period.contains(row.event_date):
            continue
        key = (row.product_style, row.size, row.batch_id)
        item = groups.setdefault(key, {"returned": 0, "return_missing": False, "reasons": defaultdict(int)})
        if row.returned_units is None:
            item["return_missing"] = True
        else:
            item["returned"] = int(item["returned"]) + row.returned_units
        if row.reason_code and row.returned_units:
            reasons = item["reasons"]
            assert isinstance(reasons, defaultdict)
            reasons[row.reason_code] += row.returned_units
    for row in fulfillments:
        if row.store_id != store_id or row.sku_key != sku_key or not period.contains(row.fulfilled_date):
            continue
        key = (row.product_style, row.size, row.batch_id)
        item = groups.setdefault(key, {"returned": 0, "return_missing": False, "reasons": defaultdict(int)})
        if row.fulfilled_units is None:
            item["fulfilled_missing"] = True
        else:
            item["fulfilled"] = int(item.get("fulfilled", 0)) + row.fulfilled_units
    result: list[SegmentMetric] = []
    for key, item in sorted(groups.items(), key=lambda entry: tuple(value or "" for value in entry[0])):
        returned = None if item.get("return_missing") else int(item.get("returned", 0))
        fulfilled = None if item.get("fulfilled_missing") or "fulfilled" not in item else int(item["fulfilled"])
        reasons = item["reasons"]
        assert isinstance(reasons, defaultdict)
        result.append(SegmentMetric(key[0], key[1], key[2], returned, fulfilled, calculate_return_rate(returned, fulfilled), dict(reasons)))
    return tuple(result)
