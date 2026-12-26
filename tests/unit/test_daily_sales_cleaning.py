"""01-R12c-2 每日销量清洗纯函数单元测试（Alpha Q2）。

覆盖范围：
1. B-11 七日混合样例（部分取消、全取消、活动、缺货零销、正常零销、缺货有销量、三重重叠）及顺序反转；
2. B-22 活动样例（3 个活动日各 50、24 天各 11、3 天各 12 -> 原始 450 件、有效 300 件、27 天）；
3. 全缺货 / 全部剔除（NO_VALID_DAYS）、空集合（EMPTY）、未提供（MISSING）、正常零销量（OK）四态严格区分；
4. 缺日不填充、重复日期拒绝、非法容器拒绝、原始输入不被改写、不转换数字字符串；
5. 与 01-R12c-1 演示快照（白 30 天 300 件、红 30 天 120 件）读取结果只读对接验证。
"""

from __future__ import annotations

import copy
from datetime import date, timedelta

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.daily_sales_cleaning import (
    DailySalesCleaningStatus,
    DailySalesExclusionReason,
    clean_daily_sales,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    DailySalesRecord,
    DailySalesValidationError,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
)


def _make_b11_records() -> list[DailySalesRecord]:
    return [
        # 1) 部分取消 10 减 2 -> 计 8 件、1 天
        DailySalesRecord(date(2026, 9, 10), 10, 2, False, False),
        # 2) 全取消 4 减 4 -> 剔除整天
        DailySalesRecord(date(2026, 9, 11), 4, 4, False, False),
        # 3) 活动峰值 50 -> 剔除整天
        DailySalesRecord(date(2026, 9, 12), 50, 0, True, False),
        # 4) 缺货零销 -> 剔除整天
        DailySalesRecord(date(2026, 9, 13), 0, 0, False, True),
        # 5) 正常零销 -> 保留 0 件、1 天
        DailySalesRecord(date(2026, 9, 14), 0, 0, False, False),
        # 6) 缺货但有正净销量 3 -> 保留 3 件、1 天
        DailySalesRecord(date(2026, 9, 15), 3, 0, False, True),
        # 7) 活动且缺货且全取消 5 减 5 -> 三原因重叠，仅剔除 1 天
        DailySalesRecord(date(2026, 9, 16), 5, 5, True, True),
    ]


def test_b11_mixed_cleaning_and_reverse_order_invariant() -> None:
    """B-11：应计 11 件、3 天、剔除 4 天；三重重叠只扣 1 天且保留全部原因；顺序反转结果完全一致且不改原始输入。"""
    forward = _make_b11_records()
    snapshot_before = copy.deepcopy(forward)
    reversed_input = list(reversed(forward))

    res_fwd = clean_daily_sales(forward)
    res_rev = clean_daily_sales(reversed_input)

    assert forward == snapshot_before
    assert res_fwd == res_rev
    assert res_fwd.status == DailySalesCleaningStatus.OK
    assert res_fwd.raw_record_count == 7
    assert res_fwd.raw_ordered_total == 72
    assert res_fwd.raw_cancelled_total == 11
    assert res_fwd.raw_net_total == 61
    assert res_fwd.valid_net_sales == 11
    assert res_fwd.valid_days == 3
    assert res_fwd.excluded_days == 4
    assert len(res_fwd.items) == 7

    by_date = {item.date: item for item in res_fwd.items}
    assert by_date[date(2026, 9, 10)].is_valid is True
    assert by_date[date(2026, 9, 10)].included_net_qty == 8
    assert by_date[date(2026, 9, 10)].exclusion_reasons == ()

    assert by_date[date(2026, 9, 11)].is_valid is False
    assert by_date[date(2026, 9, 11)].included_net_qty == 0
    assert by_date[date(2026, 9, 11)].exclusion_reasons == (
        DailySalesExclusionReason.FULL_CANCELLATION,
    )

    assert by_date[date(2026, 9, 12)].is_valid is False
    assert by_date[date(2026, 9, 12)].exclusion_reasons == (
        DailySalesExclusionReason.CAMPAIGN_PEAK,
    )

    assert by_date[date(2026, 9, 13)].is_valid is False
    assert by_date[date(2026, 9, 13)].exclusion_reasons == (
        DailySalesExclusionReason.STOCKOUT_ZERO_SALES,
    )

    assert by_date[date(2026, 9, 14)].is_valid is True
    assert by_date[date(2026, 9, 14)].included_net_qty == 0

    assert by_date[date(2026, 9, 15)].is_valid is True
    assert by_date[date(2026, 9, 15)].included_net_qty == 3

    overlap = by_date[date(2026, 9, 16)]
    assert overlap.is_valid is False
    assert overlap.included_net_qty == 0
    assert set(overlap.exclusion_reasons) == {
        DailySalesExclusionReason.CAMPAIGN_PEAK,
        DailySalesExclusionReason.FULL_CANCELLATION,
        DailySalesExclusionReason.STOCKOUT_ZERO_SALES,
    }


def test_b22_campaign_peak_cleaning_300_over_27_days() -> None:
    """B-22：3 个活动日各 50、24 天各 11、3 天各 12 -> 原始 450 件、清洗后 300 件与 27 个有效日（不做除法舍入）。"""
    start = date(2026, 8, 18)
    records: list[DailySalesRecord] = []
    for i in range(30):
        day = start + timedelta(days=i)
        if i < 3:
            records.append(DailySalesRecord(day, 50, 0, True, False))
        elif i < 27:
            records.append(DailySalesRecord(day, 11, 0, False, False))
        else:
            records.append(DailySalesRecord(day, 12, 0, False, False))

    res = clean_daily_sales(records)
    assert res.status == DailySalesCleaningStatus.OK
    assert res.raw_record_count == 30
    assert res.raw_net_total == 450
    assert res.valid_net_sales == 300
    assert res.valid_days == 27
    assert res.excluded_days == 3


def test_distinguishes_missing_empty_all_excluded_and_normal_zero() -> None:
    """严格区分未提供、空集合、全部剔除（全缺货）与正常零销量四种状态，无除零异常。"""
    missing = clean_daily_sales(None)
    assert missing.status == DailySalesCleaningStatus.MISSING
    assert missing.raw_record_count == 0
    assert missing.valid_days == 0
    assert missing.valid_net_sales == 0

    empty = clean_daily_sales([])
    assert empty.status == DailySalesCleaningStatus.EMPTY
    assert empty.raw_record_count == 0
    assert empty.valid_days == 0
    assert empty.valid_net_sales == 0

    all_stockout = clean_daily_sales(
        [
            DailySalesRecord(date(2026, 9, 15), 0, 0, False, True),
            DailySalesRecord(date(2026, 9, 16), 0, 0, False, True),
        ]
    )
    assert all_stockout.status == DailySalesCleaningStatus.NO_VALID_DAYS
    assert all_stockout.raw_record_count == 2
    assert all_stockout.valid_days == 0
    assert all_stockout.excluded_days == 2
    assert all_stockout.valid_net_sales == 0

    normal_zero = clean_daily_sales(
        [DailySalesRecord(date(2026, 9, 16), 0, 0, False, False)]
    )
    assert normal_zero.status == DailySalesCleaningStatus.OK
    assert normal_zero.valid_days == 1
    assert normal_zero.excluded_days == 0
    assert normal_zero.valid_net_sales == 0


def test_missing_calendar_day_not_filled_and_duplicate_or_invalid_inputs_rejected() -> None:
    """缺日不得补零，重复日期与非法容器/非 DailySalesRecord 必须抛出 DailySalesValidationError。"""
    gapped = clean_daily_sales(
        [
            DailySalesRecord(date(2026, 9, 14), 5, 0, False, False),
            DailySalesRecord(date(2026, 9, 16), 7, 0, False, False),
        ]
    )
    assert gapped.raw_record_count == 2
    assert gapped.valid_days == 2
    assert gapped.valid_net_sales == 12
    assert date(2026, 9, 15) not in [item.date for item in gapped.items]

    with pytest.raises(DailySalesValidationError) as dup_exc:
        clean_daily_sales(
            [
                DailySalesRecord(date(2026, 9, 16), 10, 0, False, False),
                DailySalesRecord(date(2026, 9, 16), 10, 0, False, False),
            ]
        )
    assert dup_exc.value.code == "duplicate_date"

    with pytest.raises(DailySalesValidationError) as type_exc:
        clean_daily_sales("not-a-sequence")  # type: ignore[arg-type]
    assert type_exc.value.code == "invalid_daily_sales_type"

    with pytest.raises(DailySalesValidationError) as elem_exc:
        clean_daily_sales(
            [
                {
                    "date": "2026-09-16",
                    "ordered_qty": "10",
                    "cancelled_qty": "0",
                    "is_campaign_peak": False,
                    "is_stockout": False,
                }
            ]  # type: ignore[list-item]
        )
    assert elem_exc.value.code == "invalid_daily_sales_type"


def test_campaign_plus_stockout_with_positive_net_records_only_campaign_reason() -> None:
    """活动日叠加缺货标记但净销量大于 0 时，缺货零销条件不命中，仅记录活动峰值原因并剔除 1 天。"""
    res = clean_daily_sales([DailySalesRecord(date(2026, 9, 16), 10, 0, True, True)])
    assert res.status == DailySalesCleaningStatus.NO_VALID_DAYS
    assert res.excluded_days == 1
    assert res.items[0].exclusion_reasons == (DailySalesExclusionReason.CAMPAIGN_PEAK,)


def test_demo_white_and_red_30d_daily_sales_clean_intact() -> None:
    """复用 01-R12c-1 演示快照的 30 天逐日销量：白色 300/30，红色 120/30，且不修改原快照。"""
    repo = JsonFileReplenishmentSnapshotRepository()
    white = repo.get_by_id("white_tshirt_m")
    red = repo.get_by_id("red_tshirt_s")

    w_res = clean_daily_sales(white.sales.daily_sales)
    assert w_res.status == DailySalesCleaningStatus.OK
    assert (w_res.valid_net_sales, w_res.valid_days, w_res.excluded_days) == (300, 30, 0)

    r_res = clean_daily_sales(red.sales.daily_sales)
    assert r_res.status == DailySalesCleaningStatus.OK
    assert (r_res.valid_net_sales, r_res.valid_days, r_res.excluded_days) == (120, 30, 0)
