"""01-R12c-3 最长合格自然销量窗口纯函数单元测试（Alpha Q3）。

覆盖范围：
1. B-10：90 天三段各 30 天（3/6/12，630 件）-> 90 天日均 7；缺最早一天回退 60 天（540/60=9）；
2. 30 / 14 / 7 天边界、最近 7 天缺日、范围外记录不得填补缺口、未来记录干扰、跨月闰日（2024-02-29）；
3. 90 天仅 1 个有效日（无覆盖率门槛）、正常零销量、B-22（300/27 精确分数）、B-23（新品 5 天日均 2）、B-24（全缺货停止无除零）；
4. 缺日 vs 清洗剔除区分、缺上市日/观察日/上市晚于观察日/无数据、重复日期拒绝、乱序结果一致、输入不变；
5. 白色、红色演示快照日均精确等于 10 件与 4 件。
"""

from __future__ import annotations

import copy
from datetime import date, timedelta
from fractions import Fraction

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    DailySalesRecord,
    DailySalesValidationError,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.sales_window_selection import (
    CandidateWindowRejectionReason,
    SalesWindowFailureReason,
    SalesWindowSelectionStatus,
    select_longest_sales_window,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
)


def _series(
    end_date: date,
    qtys: list[int],
    *,
    is_campaign_peak: bool = False,
    is_stockout: bool = False,
) -> list[DailySalesRecord]:
    start = end_date - timedelta(days=len(qtys) - 1)
    return [
        DailySalesRecord(
            start + timedelta(days=i),
            q,
            0,
            is_campaign_peak,
            is_stockout,
        )
        for i, q in enumerate(qtys)
    ]


def test_b10_90d_and_missing_earliest_day_falls_back_to_60d() -> None:
    """B-10：90 天三段 3/6/12 共 630 件日均 7；缺最早一天淘汰 90 天回退 60 天（540/60=9）。"""
    as_of = date(2026, 9, 16)
    listed_on = as_of - timedelta(days=89)  # 2026-06-19
    records = _series(as_of, [3] * 30 + [6] * 30 + [12] * 30)
    snapshot_before = copy.deepcopy(records)

    res_90 = select_longest_sales_window(records, as_of=as_of, listed_on=listed_on)
    assert records == snapshot_before
    assert res_90.status == SalesWindowSelectionStatus.OK
    assert res_90.selected_window_days == 90
    assert res_90.start_date == date(2026, 6, 19)
    assert res_90.end_date == as_of
    assert res_90.valid_days == 90
    assert res_90.valid_net_sales == 630
    assert res_90.daily_avg_sales == Fraction(7, 1)
    assert res_90.is_new_product_fallback is False

    # 乱序输入结果必须完全一致
    res_rev = select_longest_sales_window(list(reversed(records)), as_of=as_of, listed_on=listed_on)
    assert res_rev == res_90

    # 缺少最早一天（2026-06-19）：90 天因缺日淘汰，回退 60 天日均 9 件
    res_60 = select_longest_sales_window(records[1:], as_of=as_of, listed_on=listed_on)
    assert res_60.status == SalesWindowSelectionStatus.OK
    assert res_60.selected_window_days == 60
    assert res_60.valid_days == 60
    assert res_60.valid_net_sales == 540
    assert res_60.daily_avg_sales == Fraction(9, 1)
    ev_90 = res_60.candidate_evaluations[0]
    assert ev_90.window_days == 90
    assert ev_90.qualified is False
    assert ev_90.rejection_reason == CandidateWindowRejectionReason.MISSING_DATES
    assert ev_90.missing_dates == (date(2026, 6, 19),)


@pytest.mark.parametrize("window_days", [30, 14, 7])
def test_standard_window_boundaries_30_14_7(window_days: int) -> None:
    """30 / 14 / 7 天标准边界：长窗口因上市时间不足淘汰，精准选中对应窗口。"""
    as_of = date(2026, 9, 16)
    listed_on = as_of - timedelta(days=window_days - 1)
    records = _series(as_of, [5] * window_days)

    res = select_longest_sales_window(records, as_of=as_of, listed_on=listed_on)
    assert res.status == SalesWindowSelectionStatus.OK
    assert res.selected_window_days == window_days
    assert res.valid_days == window_days
    assert res.daily_avg_sales == Fraction(5, 1)
    assert res.is_new_product_fallback is False
    for ev in res.candidate_evaluations[:-1]:
        assert ev.rejection_reason == CandidateWindowRejectionReason.INSUFFICIENT_LISTING_AGE


def test_missing_day_in_last_7_days_and_out_of_range_records_cannot_fill_gap() -> None:
    """最近 7 天缺日时不得用范围外旧记录补缺，亦不受未来记录（> as_of）干扰。"""
    as_of = date(2026, 9, 16)
    listed_on = as_of - timedelta(days=100)
    records = _series(as_of, [10] * 101)
    # 删除最近 7 天内的 2026-09-14，再加入一条未来高销量记录
    records = [r for r in records if r.date != date(2026, 9, 14)]
    records.append(DailySalesRecord(as_of + timedelta(days=1), 999, 0, False, False))

    res = select_longest_sales_window(records, as_of=as_of, listed_on=listed_on)
    assert res.status == SalesWindowSelectionStatus.STOP
    assert res.failure_reason == SalesWindowFailureReason.NO_COMPLETE_WINDOW
    assert res.daily_avg_sales is None
    assert [ev.window_days for ev in res.candidate_evaluations] == [90, 60, 30, 14, 7]
    assert all(
        ev.rejection_reason == CandidateWindowRejectionReason.MISSING_DATES
        and date(2026, 9, 14) in ev.missing_dates
        for ev in res.candidate_evaluations
    )

    # 完整 7 天窗口叠加未来高销量记录：未来记录不得计入
    full_7 = _series(as_of, [4] * 7)
    full_7.append(DailySalesRecord(as_of + timedelta(days=1), 999, 0, False, False))
    ok_res = select_longest_sales_window(full_7, as_of=as_of, listed_on=as_of - timedelta(days=6))
    assert ok_res.status == SalesWindowSelectionStatus.OK
    assert ok_res.selected_window_days == 7
    assert ok_res.valid_net_sales == 28
    assert ok_res.daily_avg_sales == Fraction(4, 1)


def test_cross_month_leap_day_2024_02_29_checked_strictly() -> None:
    """跨月闰年：as_of=2024-03-07 时缺 2024-02-29 会淘汰 14 天并回退 7 天（3/1..3/7）；as_of=2024-03-05 缺闰日则 14/7 均淘汰停止。"""
    as_of = date(2024, 3, 7)
    listed_on = date(2024, 2, 20)
    full_14 = _series(as_of, [6] * 14)  # 2024-02-23 .. 2024-03-07，含 2024-02-29
    assert date(2024, 2, 29) in [r.date for r in full_14]

    res_full = select_longest_sales_window(full_14, as_of=as_of, listed_on=listed_on)
    assert res_full.status == SalesWindowSelectionStatus.OK
    assert res_full.selected_window_days == 14
    assert res_full.daily_avg_sales == Fraction(6, 1)

    no_leap = [r for r in full_14 if r.date != date(2024, 2, 29)]
    res_fb = select_longest_sales_window(no_leap, as_of=as_of, listed_on=listed_on)
    assert res_fb.status == SalesWindowSelectionStatus.OK
    assert res_fb.selected_window_days == 7
    assert res_fb.start_date == date(2024, 3, 1)
    ev_14 = next(e for e in res_fb.candidate_evaluations if e.window_days == 14)
    assert ev_14.rejection_reason == CandidateWindowRejectionReason.MISSING_DATES
    assert ev_14.missing_dates == (date(2024, 2, 29),)

    # as_of=2024-03-05 时 7 天窗口（2024-02-28..2024-03-05）包含闰日，缺闰日须受控停止
    as_of_mar5 = date(2024, 3, 5)
    no_leap_mar5 = [r for r in _series(as_of_mar5, [6] * 14) if r.date != date(2024, 2, 29)]
    res_stop = select_longest_sales_window(no_leap_mar5, as_of=as_of_mar5, listed_on=listed_on)
    assert res_stop.status == SalesWindowSelectionStatus.STOP
    assert res_stop.failure_reason == SalesWindowFailureReason.NO_COMPLETE_WINDOW


def test_90d_only_one_valid_day_still_qualified_and_distinct_from_missing_dates() -> None:
    """90 天中 89 天缺货剔除、仅余 1 个有效日时仍选 90 天（无覆盖率门槛），且不视为缺日。"""
    as_of = date(2026, 9, 16)
    listed_on = as_of - timedelta(days=89)
    records = _series(as_of, [0] * 90, is_stockout=True)
    records[45] = DailySalesRecord(records[45].date, 10, 0, False, False)

    res = select_longest_sales_window(records, as_of=as_of, listed_on=listed_on)
    assert res.status == SalesWindowSelectionStatus.OK
    assert res.selected_window_days == 90
    assert res.valid_days == 1
    assert res.valid_net_sales == 10
    assert res.daily_avg_sales == Fraction(10, 1)
    assert res.cleaning_result is not None
    assert res.cleaning_result.excluded_days == 89
    assert res.candidate_evaluations[0].missing_dates == ()


def test_b22_b23_b24_and_normal_zero_sales() -> None:
    """B-22（300/27 精确分数）、B-23（5 天新品日均 2）、B-24（全缺货停止无除零）与正常零销量。"""
    as_of = date(2026, 9, 16)

    # B-22
    start_30 = as_of - timedelta(days=29)
    b22 = [
        DailySalesRecord(
            start_30 + timedelta(days=i),
            50 if i < 3 else (11 if i < 27 else 12),
            0,
            i < 3,
            False,
        )
        for i in range(30)
    ]
    res_b22 = select_longest_sales_window(b22, as_of=as_of, listed_on=start_30)
    assert res_b22.status == SalesWindowSelectionStatus.OK
    assert res_b22.selected_window_days == 30
    assert res_b22.valid_days == 27
    assert res_b22.valid_net_sales == 300
    assert res_b22.daily_avg_sales == Fraction(300, 27)
    assert res_b22.cleaning_result is not None and res_b22.cleaning_result.excluded_days == 3

    # B-23：5 天新品
    listed_5 = as_of - timedelta(days=4)
    b23 = _series(as_of, [2] * 5)
    res_b23 = select_longest_sales_window(b23, as_of=as_of, listed_on=listed_5)
    assert res_b23.status == SalesWindowSelectionStatus.OK
    assert res_b23.is_new_product_fallback is True
    assert res_b23.selected_window_days == 5
    assert res_b23.valid_days == 5
    assert res_b23.valid_net_sales == 10
    assert res_b23.daily_avg_sales == Fraction(2, 1)

    # B-24：全缺货
    b24 = _series(as_of, [0] * 30, is_stockout=True)
    res_b24 = select_longest_sales_window(b24, as_of=as_of, listed_on=start_30)
    assert res_b24.status == SalesWindowSelectionStatus.STOP
    assert res_b24.failure_reason == SalesWindowFailureReason.NO_VALID_SALES_DAYS
    assert res_b24.daily_avg_sales is None
    assert all(
        ev.rejection_reason == CandidateWindowRejectionReason.NO_VALID_DAYS_AFTER_CLEANING
        and ev.missing_dates == ()
        for ev in res_b24.candidate_evaluations
        if ev.window_days <= 30
    )

    # 正常零销量（30 天）
    zero_30 = _series(as_of, [0] * 30)
    res_zero = select_longest_sales_window(zero_30, as_of=as_of, listed_on=start_30)
    assert res_zero.status == SalesWindowSelectionStatus.OK
    assert res_zero.selected_window_days == 30
    assert res_zero.valid_days == 30
    assert res_zero.valid_net_sales == 0
    assert res_zero.daily_avg_sales == Fraction(0, 1)


def test_invalid_dates_missing_data_and_duplicate_records() -> None:
    """缺上市日、缺/非法观察日、上市晚于观察日、空/未提供数据均返回可辨认失败；重复日抛异常。"""
    as_of = date(2026, 9, 16)
    listed = as_of - timedelta(days=6)
    seven = _series(as_of, [3] * 7)

    assert (
        select_longest_sales_window(seven, as_of=None, listed_on=listed).failure_reason
        == SalesWindowFailureReason.MISSING_AS_OF
    )
    assert (
        select_longest_sales_window(seven, as_of=as_of, listed_on=None).failure_reason
        == SalesWindowFailureReason.MISSING_LISTED_ON
    )
    assert (
        select_longest_sales_window(seven, as_of=as_of, listed_on=as_of + timedelta(days=1)).failure_reason
        == SalesWindowFailureReason.LISTED_AFTER_AS_OF
    )
    assert (
        select_longest_sales_window(None, as_of=as_of, listed_on=listed).failure_reason
        == SalesWindowFailureReason.MISSING_SALES_DATA
    )
    assert (
        select_longest_sales_window([], as_of=as_of, listed_on=listed).failure_reason
        == SalesWindowFailureReason.MISSING_SALES_DATA
    )

    with pytest.raises(DailySalesValidationError) as exc_info:
        select_longest_sales_window(seven + [seven[0]], as_of=as_of, listed_on=listed)
    assert exc_info.value.code == "duplicate_date"


def test_demo_white_and_red_snapshots_daily_average_10_and_4() -> None:
    """核对 01-R12c-1 白、红演示快照：30 天日均分别精确为 10 件与 4 件。"""
    repo = JsonFileReplenishmentSnapshotRepository()
    white = repo.get_by_id("white_tshirt_m")
    red = repo.get_by_id("red_tshirt_s")

    w_res = select_longest_sales_window(
        white.sales.daily_sales, as_of=white.as_of, listed_on=white.sales.listed_on
    )
    assert w_res.status == SalesWindowSelectionStatus.OK
    assert w_res.selected_window_days == 30
    assert w_res.valid_days == 30
    assert w_res.valid_net_sales == 300
    assert w_res.daily_avg_sales == Fraction(10, 1)

    r_res = select_longest_sales_window(
        red.sales.daily_sales, as_of=red.as_of, listed_on=red.sales.listed_on
    )
    assert r_res.status == SalesWindowSelectionStatus.OK
    assert r_res.selected_window_days == 30
    assert r_res.valid_days == 30
    assert r_res.valid_net_sales == 120
    assert r_res.daily_avg_sales == Fraction(4, 1)
