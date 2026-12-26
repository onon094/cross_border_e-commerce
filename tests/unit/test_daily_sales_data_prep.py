"""01-R12c-1 每日销量数据准备单元测试。

覆盖范围（本轮仅验证数据模型、模拟样例、读取转换、完整性校验与旧汇总兼容，不涉及清洗/选窗/计算接入）：
1. 真实演示快照（白色 M 码、红色小码）截至各自 as_of 的连续 30 天逐日销量及模拟 listed_on；
2. 独立构造的 90 天三段（3/6/12，共 630 件）、活动峰值、部分取消、全部取消、缺货、真实零销、5 天新品与缺日样例；
3. D-2026-1225-01：纯整数数字字符串仅在读取层转换为 int，领域模型直接构造拒收字符串/布尔/小数/负数/越界取消；
4. 缺失、非法、重复日期、布尔冒充数量、非布尔标记、非法 listed_on 及容器类型异常的可识别校验；
5. 旧汇总（net_sales_30d）与逐日数据完全分离、互不反推，且兼容无 daily_sales 的历史金样。
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import (
    calculate_replenishment,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    DailySalesRecord,
    DailySalesValidationError,
    StopReason,
    validate_daily_sales_records,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
    default_demo_snapshot_path,
    parse_snapshot_dict,
)

GOLDEN_CASES_PATH = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "supply_chain"
    / "golden_cases"
    / "replenishment_golden_cases.json"
)


def _load_white_raw_copy() -> dict[str, Any]:
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    for item in payload["snapshots"]:
        if item["snapshot_id"] == "white_tshirt_m":
            return copy.deepcopy(item)
    raise AssertionError("未找到 white_tshirt_m 演示快照")


def _build_daily_rows(
    end_date: date,
    daily_ordered: list[int],
    *,
    cancelled: int = 0,
    is_campaign_peak: bool = False,
    is_stockout: bool = False,
) -> list[dict[str, Any]]:
    start = end_date - timedelta(days=len(daily_ordered) - 1)
    return [
        {
            "date": (start + timedelta(days=idx)).isoformat(),
            "ordered_qty": qty,
            "cancelled_qty": cancelled,
            "is_campaign_peak": is_campaign_peak,
            "is_stockout": is_stockout,
        }
        for idx, qty in enumerate(daily_ordered)
    ]


def test_demo_white_and_red_snapshots_have_explicit_30d_daily_sales() -> None:
    """白、红演示快照须显式具备截至各自 as_of 的连续 30 天记录（每日 10 / 4 件），并保留旧汇总。"""
    repo = JsonFileReplenishmentSnapshotRepository()

    white = repo.get_by_id("white_tshirt_m")
    assert white.as_of == date(2026, 9, 16)
    assert white.sales.net_sales_30d == 300
    assert white.sales.window_days == 30
    assert white.sales.listed_on == date(2026, 8, 18)
    assert white.sales.daily_sales is not None
    assert len(white.sales.daily_sales) == 30
    expected_white_dates = [date(2026, 8, 18) + timedelta(days=i) for i in range(30)]
    assert [r.date for r in white.sales.daily_sales] == expected_white_dates
    assert all(
        r.ordered_qty == 10
        and r.cancelled_qty == 0
        and r.is_campaign_peak is False
        and r.is_stockout is False
        for r in white.sales.daily_sales
    )

    red = repo.get_by_id("red_tshirt_s")
    assert red.as_of == date(2026, 3, 31)
    assert red.sales.net_sales_30d == 120
    assert red.sales.window_days == 30
    assert red.sales.listed_on == date(2026, 3, 2)
    assert red.sales.daily_sales is not None
    assert len(red.sales.daily_sales) == 30
    expected_red_dates = [date(2026, 3, 2) + timedelta(days=i) for i in range(30)]
    assert [r.date for r in red.sales.daily_sales] == expected_red_dates
    assert all(
        r.ordered_qty == 4
        and r.cancelled_qty == 0
        and r.is_campaign_peak is False
        and r.is_stockout is False
        for r in red.sales.daily_sales
    )


def test_constructed_90d_three_segment_fixture_parses_cleanly() -> None:
    """独立构造 90 天三段各 30 天（日销依次 3/6/12，共 630 件），核对连续性及分段总额。"""
    raw = _load_white_raw_copy()
    as_of = date(2026, 9, 16)
    listed_on = as_of - timedelta(days=89)  # 2026-06-19
    series = [3] * 30 + [6] * 30 + [12] * 30
    raw["sales"] = {
        "net_sales_30d": None,
        "window_days": 30,
        "listed_on": listed_on.isoformat(),
        "daily_sales": _build_daily_rows(as_of, series),
    }

    snap = parse_snapshot_dict(raw)
    assert snap.sales.listed_on == listed_on
    assert snap.sales.daily_sales is not None
    assert len(snap.sales.daily_sales) == 90
    assert snap.sales.daily_sales[0].date == date(2026, 6, 19)
    assert snap.sales.daily_sales[-1].date == as_of
    assert sum(r.ordered_qty for r in snap.sales.daily_sales[:30]) == 90
    assert sum(r.ordered_qty for r in snap.sales.daily_sales[30:60]) == 180
    assert sum(r.ordered_qty for r in snap.sales.daily_sales[60:90]) == 360
    assert sum(r.ordered_qty for r in snap.sales.daily_sales) == 630
    # 旧汇总与逐日分离，绝不反推补齐
    assert snap.sales.net_sales_30d is None


def test_constructed_special_days_new_product_and_gap_preserved() -> None:
    """构造活动、部分取消、全取消、缺货、真实零销、5 天新品与缺日样例，缺日不得补零。"""
    raw = _load_white_raw_copy()
    raw["sales"] = {
        "net_sales_30d": 300,
        "window_days": 30,
        "listed_on": "2026-09-12",
        "daily_sales": [
            # 活动峰值日
            {
                "date": "2026-09-12",
                "ordered_qty": 50,
                "cancelled_qty": 0,
                "is_campaign_peak": True,
                "is_stockout": False,
            },
            # 部分取消日
            {
                "date": "2026-09-13",
                "ordered_qty": 10,
                "cancelled_qty": 2,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            # 全部取消日
            {
                "date": "2026-09-14",
                "ordered_qty": 5,
                "cancelled_qty": 5,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            # 缺货零销日
            {
                "date": "2026-09-15",
                "ordered_qty": 0,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": True,
            },
            # 真实零销正常日
            {
                "date": "2026-09-16",
                "ordered_qty": 0,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
        ],
    }
    snap = parse_snapshot_dict(raw)
    assert snap.sales.listed_on == date(2026, 9, 12)
    assert snap.sales.daily_sales is not None
    assert len(snap.sales.daily_sales) == 5
    assert snap.sales.daily_sales[0].is_campaign_peak is True
    assert (snap.sales.daily_sales[1].ordered_qty, snap.sales.daily_sales[1].cancelled_qty) == (10, 2)
    assert (snap.sales.daily_sales[2].ordered_qty, snap.sales.daily_sales[2].cancelled_qty) == (5, 5)
    assert snap.sales.daily_sales[3].is_stockout is True
    assert snap.sales.daily_sales[4].ordered_qty == 0 and snap.sales.daily_sales[4].is_stockout is False

    # 5 天新品样例（每天 2 件）
    new_prod = _load_white_raw_copy()
    new_prod["sales"] = {
        "net_sales_30d": 10,
        "window_days": 30,
        "listed_on": "2026-09-12",
        "daily_sales": _build_daily_rows(date(2026, 9, 16), [2, 2, 2, 2, 2]),
    }
    new_snap = parse_snapshot_dict(new_prod)
    assert new_snap.sales.daily_sales is not None
    assert len(new_snap.sales.daily_sales) == 5
    assert sum(r.ordered_qty for r in new_snap.sales.daily_sales) == 10

    # 缺少中间自然日（2026-09-14）：必须保留缺口，禁止自动补零
    gap_raw = _load_white_raw_copy()
    gap_raw["sales"] = {
        "net_sales_30d": 300,
        "window_days": 30,
        "listed_on": "2026-09-12",
        "daily_sales": [r for r in raw["sales"]["daily_sales"] if r["date"] != "2026-09-14"],
    }
    gap_snap = parse_snapshot_dict(gap_raw)
    assert gap_snap.sales.daily_sales is not None
    assert len(gap_snap.sales.daily_sales) == 4
    assert date(2026, 9, 14) not in [r.date for r in gap_snap.sales.daily_sales]


def test_numeric_string_converted_only_in_reader_and_rejected_in_domain_model() -> None:
    """遵循 D-2026-1225-01：纯整数字符串仅读取层转换，领域模型直接传入字符串必须报错。"""
    raw = _load_white_raw_copy()
    raw["sales"]["daily_sales"] = [
        {
            "date": "2026-09-16",
            "ordered_qty": "10",
            "cancelled_qty": "2",
            "is_campaign_peak": False,
            "is_stockout": False,
        }
    ]
    snap = parse_snapshot_dict(raw)
    assert snap.sales.daily_sales is not None
    rec = snap.sales.daily_sales[0]
    assert type(rec.ordered_qty) is int and rec.ordered_qty == 10
    assert type(rec.cancelled_qty) is int and rec.cancelled_qty == 2

    with pytest.raises(DailySalesValidationError) as exc_info:
        DailySalesRecord(
            date=date(2026, 9, 16),
            ordered_qty="10",  # type: ignore[arg-type]
            cancelled_qty=0,
            is_campaign_peak=False,
            is_stockout=False,
        )
    assert exc_info.value.code == "invalid_quantity"


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        (
            {
                "date": "2026-09-16",
                "ordered_qty": 10,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            "invalid_date",
        ),
        (
            {
                "date": datetime(2026, 9, 16, 12, 0),
                "ordered_qty": 10,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            "invalid_date",
        ),
        (
            {
                "date": date(2026, 9, 16),
                "ordered_qty": True,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            "invalid_quantity",
        ),
        (
            {
                "date": date(2026, 9, 16),
                "ordered_qty": 10.5,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            "invalid_quantity",
        ),
        (
            {
                "date": date(2026, 9, 16),
                "ordered_qty": -1,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            "invalid_quantity",
        ),
        (
            {
                "date": date(2026, 9, 16),
                "ordered_qty": 3,
                "cancelled_qty": 4,
                "is_campaign_peak": False,
                "is_stockout": False,
            },
            "cancelled_exceeds_ordered",
        ),
        (
            {
                "date": date(2026, 9, 16),
                "ordered_qty": 10,
                "cancelled_qty": 0,
                "is_campaign_peak": 0,
                "is_stockout": False,
            },
            "invalid_flag",
        ),
        (
            {
                "date": date(2026, 9, 16),
                "ordered_qty": 10,
                "cancelled_qty": 0,
                "is_campaign_peak": False,
                "is_stockout": "false",
            },
            "invalid_flag",
        ),
    ],
)
def test_domain_daily_sales_record_rejects_invalid_values(
    kwargs: dict[str, Any], expected_code: str
) -> None:
    """绕过读取层直接构造 DailySalesRecord 时，非法日期、数量、取消越界及非布尔标记均须报出可识别错误码。"""
    with pytest.raises(DailySalesValidationError) as exc_info:
        DailySalesRecord(**kwargs)
    assert exc_info.value.code == expected_code


def test_validate_daily_sales_records_rejects_duplicate_date() -> None:
    r1 = DailySalesRecord(date(2026, 9, 16), 10, 0, False, False)
    r2 = DailySalesRecord(date(2026, 9, 16), 10, 0, False, False)
    with pytest.raises(DailySalesValidationError) as exc_info:
        validate_daily_sales_records((r1, r2))
    assert exc_info.value.code == "duplicate_date"


@pytest.mark.parametrize(
    ("mutator", "expected_code"),
    [
        (lambda r: r["sales"].update({"listed_on": "2026-02-30"}), "invalid_listed_on"),
        (lambda r: r["sales"].update({"listed_on": ""}), "invalid_listed_on"),
        (lambda r: r["sales"].update({"listed_on": 20260818}), "invalid_listed_on"),
        (lambda r: r["sales"].update({"daily_sales": {"bad": 1}}), "invalid_daily_sales_type"),
        (lambda r: r["sales"].update({"daily_sales": ["not-a-dict"]}), "invalid_daily_sales_type"),
        (lambda r: r["sales"]["daily_sales"][0].pop("date"), "missing_field"),
        (lambda r: r["sales"]["daily_sales"][0].update({"date": "2026-02-30"}), "invalid_date"),
        (lambda r: r["sales"]["daily_sales"][0].update({"date": "2026/09/16"}), "invalid_date"),
        (lambda r: r["sales"]["daily_sales"][0].pop("ordered_qty"), "missing_field"),
        (lambda r: r["sales"]["daily_sales"][0].update({"ordered_qty": True}), "invalid_quantity"),
        (lambda r: r["sales"]["daily_sales"][0].update({"ordered_qty": "10.5"}), "invalid_quantity"),
        (lambda r: r["sales"]["daily_sales"][0].update({"ordered_qty": -1}), "invalid_quantity"),
        (lambda r: r["sales"]["daily_sales"][0].update({"cancelled_qty": 11}), "cancelled_exceeds_ordered"),
        (lambda r: r["sales"]["daily_sales"][0].pop("is_campaign_peak"), "missing_field"),
        (lambda r: r["sales"]["daily_sales"][0].update({"is_campaign_peak": None}), "missing_field"),
        (lambda r: r["sales"]["daily_sales"][0].update({"is_stockout": 0}), "invalid_flag"),
        (lambda r: r["sales"]["daily_sales"][0].update({"is_stockout": "false"}), "invalid_flag"),
        (
            lambda r: r["sales"]["daily_sales"].append(
                copy.deepcopy(r["sales"]["daily_sales"][0])
            ),
            "duplicate_date",
        ),
    ],
)
def test_reader_rejects_invalid_daily_sales_payloads_with_identifiable_code(
    mutator, expected_code: str
) -> None:
    """读取层遇到缺失、非法、重复日期、布尔冒充数量、非布尔标记或越界取消时不得静默补零或覆盖。"""
    raw = _load_white_raw_copy()
    raw["sales"]["daily_sales"] = [
        {
            "date": "2026-09-16",
            "ordered_qty": 10,
            "cancelled_qty": 0,
            "is_campaign_peak": False,
            "is_stockout": False,
        }
    ]
    mutator(raw)

    with pytest.raises(DailySalesValidationError) as exc_info:
        parse_snapshot_dict(raw)
    assert exc_info.value.code == expected_code


def test_legacy_golden_cases_without_daily_sales_and_missing_sales_semantics_preserved() -> None:
    """兼容无 listed_on/daily_sales 的历史金样读取；01-R12c-4 起计算不再回退旧汇总，有逐日时不受缺失旧汇总阻断。"""
    cases = json.loads(GOLDEN_CASES_PATH.read_text(encoding="utf-8"))["cases"]
    for case in cases:
        snap = parse_snapshot_dict(case["snapshot"])
        assert snap.sales.listed_on is None
        assert snap.sales.daily_sales is None
        res = calculate_replenishment(snap)
        assert res.status == CalculationStatus.STOP
        assert res.stop_reason == StopReason.MISSING_SALES

    # 显式传入空列表与省略（None）可区分
    empty_raw = _load_white_raw_copy()
    empty_raw["sales"]["daily_sales"] = []
    empty_snap = parse_snapshot_dict(empty_raw)
    assert empty_snap.sales.daily_sales == ()

    # 逐日数据齐全但 net_sales_30d 缺失 -> 读取层仍不反推，计算层按逐日数据正常算出 240 件
    missing_summary_raw = _load_white_raw_copy()
    missing_summary_raw["sales"]["net_sales_30d"] = None
    missing_summary_raw["sales"]["daily_sales"] = _build_daily_rows(date(2026, 9, 16), [10] * 30)
    missing_snap = parse_snapshot_dict(missing_summary_raw)
    assert missing_snap.sales.net_sales_30d is None
    assert missing_snap.sales.daily_sales is not None and len(missing_snap.sales.daily_sales) == 30
    calc_res = calculate_replenishment(missing_snap)
    assert calc_res.status == CalculationStatus.OK
    assert calc_res.suggested_qty == 240

    # sales 块完全省略
    no_sales_raw = _load_white_raw_copy()
    no_sales_raw.pop("sales")
    no_sales_snap = parse_snapshot_dict(no_sales_raw)
    assert no_sales_snap.sales.net_sales_30d is None
    assert no_sales_snap.sales.listed_on is None
    assert no_sales_snap.sales.daily_sales is None
