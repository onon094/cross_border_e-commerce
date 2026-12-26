"""01-R12c-4 补货试算接入自然销量窗口集成与边界测试（B-01/02/10/11/12/16/22/23/24）。"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.service import (
    ReplenishmentSimulationService,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import (
    calculate_replenishment,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    DailySalesRecord,
    DailySalesValidationError,
    SalesSnapshot,
    StopReason,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_draft_repository import (
    InMemoryReplenishmentDraftRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
    default_demo_snapshot_path,
    parse_snapshot_dict,
)

APP_PATH = str(Path(__file__).resolve().parents[2] / "streamlit_app.py")


def _load_raw_copy(snapshot_id: str) -> dict:
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    for item in payload["snapshots"]:
        if item["snapshot_id"] == snapshot_id:
            return copy.deepcopy(item)
    raise AssertionError(f"未找到样例 {snapshot_id}")


def _make_service() -> ReplenishmentSimulationService:
    return ReplenishmentSimulationService(
        draft_repository=InMemoryReplenishmentDraftRepository(),
        snapshot_repository=JsonFileReplenishmentSnapshotRepository(),
    )


def _daily_dicts(
    end_date: date,
    qtys: list[int],
    *,
    cancelled: int = 0,
    is_campaign_peak: bool = False,
    is_stockout: bool = False,
) -> list[dict]:
    start = end_date - timedelta(days=len(qtys) - 1)
    return [
        {
            "date": (start + timedelta(days=i)).isoformat(),
            "ordered_qty": q,
            "cancelled_qty": cancelled,
            "is_campaign_peak": is_campaign_peak,
            "is_stockout": is_stockout,
        }
        for i, q in enumerate(qtys)
    ]


def test_b01_b02_white_and_red_use_natural_window_and_keep_golden_numbers() -> None:
    """B-01/B-02：白、红样例经自然窗口计算保持日均 10/4、缺口 230/51、240/72 件、4800/2808 元。"""
    service = _make_service()
    w = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="R12C4-W", snapshot_id="white_tshirt_m")
    ).calculation
    assert w.status == CalculationStatus.OK
    assert w.sales_window_days == 30
    assert w.sales_valid_days == 30
    assert w.sales_valid_net_sales == 300
    assert w.sales_window_start_date == date(2026, 8, 18)
    assert w.sales_window_end_date == date(2026, 9, 16)
    assert w.sales_excluded_days == 0
    assert w.daily_avg_sales == Fraction(10, 1)
    assert w.net_gap == Fraction(230)
    assert w.suggested_qty == 240
    assert w.cargo_value_cny == Decimal("4800.00")

    r = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="R12C4-R", snapshot_id="red_tshirt_s")
    ).calculation
    assert r.status == CalculationStatus.OK
    assert r.sales_window_days == 30
    assert r.sales_valid_days == 30
    assert r.sales_valid_net_sales == 120
    assert r.sales_window_start_date == date(2026, 3, 2)
    assert r.sales_window_end_date == date(2026, 3, 31)
    assert r.daily_avg_sales == Fraction(4, 1)
    assert r.net_gap == Fraction(51)
    assert r.suggested_qty == 72
    assert r.cargo_value_cny == Decimal("2808.00")


def test_contradictory_old_summary_and_window_cannot_override_daily_sales() -> None:
    """故意矛盾的旧汇总（net_sales_30d=99999 / None）与 window_days=15 / 30.9 不得覆盖或阻断逐日结果。"""
    raw = _load_raw_copy("white_tshirt_m")
    raw["sales"]["net_sales_30d"] = 99999
    raw["sales"]["window_days"] = 15
    res = calculate_replenishment(parse_snapshot_dict(raw))
    assert res.status == CalculationStatus.OK
    assert res.daily_avg_sales == Fraction(10, 1)
    assert res.suggested_qty == 240
    assert res.cargo_value_cny == Decimal("4800.00")

    raw_none = _load_raw_copy("white_tshirt_m")
    raw_none["sales"]["net_sales_30d"] = None
    raw_none["sales"]["window_days"] = 30.9
    res_none = calculate_replenishment(parse_snapshot_dict(raw_none))
    assert res_none.status == CalculationStatus.OK
    assert res_none.daily_avg_sales == Fraction(10, 1)
    assert res_none.suggested_qty == 240


def test_b10_90d_and_fallback_60d_via_replenishment_service() -> None:
    """B-10：90 天三段 3/6/12 日均 7；缺首日回退 60 天日均 9 并保留淘汰原因。"""
    as_of = date(2026, 9, 16)
    listed = as_of - timedelta(days=89)
    raw = _load_raw_copy("white_tshirt_m")
    raw["sales"] = {
        "net_sales_30d": 999,
        "window_days": 30,
        "listed_on": listed.isoformat(),
        "daily_sales": _daily_dicts(as_of, [3] * 30 + [6] * 30 + [12] * 30),
    }
    res_90 = calculate_replenishment(parse_snapshot_dict(raw))
    assert res_90.status == CalculationStatus.OK
    assert res_90.sales_window_days == 90
    assert res_90.sales_valid_days == 90
    assert res_90.sales_valid_net_sales == 630
    assert res_90.daily_avg_sales == Fraction(7, 1)
    # 目标 7*28=196, 供给 20+10+20=50 -> 缺口 146 -> ceil(146/12)=13 箱 = 156 件 -> 3120 元
    assert res_90.target_inventory == Fraction(196)
    assert res_90.net_gap == Fraction(146)
    assert res_90.suggested_qty == 156
    assert res_90.cargo_value_cny == Decimal("3120.00")

    raw_60 = copy.deepcopy(raw)
    raw_60["sales"]["daily_sales"] = raw_60["sales"]["daily_sales"][1:]
    res_60 = calculate_replenishment(parse_snapshot_dict(raw_60))
    assert res_60.status == CalculationStatus.OK
    assert res_60.sales_window_days == 60
    assert res_60.sales_valid_net_sales == 540
    assert res_60.daily_avg_sales == Fraction(9, 1)
    assert res_60.target_inventory == Fraction(252)
    assert res_60.net_gap == Fraction(202)
    assert res_60.suggested_qty == 204
    assert any(ev.window_days == 90 and not ev.qualified for ev in res_60.sales_window_evaluations)


def test_b11_b12_b16_b22_b23_b24_end_to_end() -> None:
    """覆盖 B-11（11/3）、B-12（缺数据停止）、B-16（字符串读取层转换 vs 领域拒收）、B-22（300/27）、B-23（5 天新品）、B-24（全缺货）。"""
    as_of = date(2026, 9, 16)
    # B-11：7 日混合（11 件、3 有效天、4 剔除天）
    raw_11 = _load_raw_copy("white_tshirt_m")
    raw_11["sales"] = {
        "listed_on": "2026-09-10",
        "daily_sales": [
            {"date": "2026-09-10", "ordered_qty": 10, "cancelled_qty": 2, "is_campaign_peak": False, "is_stockout": False},
            {"date": "2026-09-11", "ordered_qty": 4, "cancelled_qty": 4, "is_campaign_peak": False, "is_stockout": False},
            {"date": "2026-09-12", "ordered_qty": 50, "cancelled_qty": 0, "is_campaign_peak": True, "is_stockout": False},
            {"date": "2026-09-13", "ordered_qty": 0, "cancelled_qty": 0, "is_campaign_peak": False, "is_stockout": True},
            {"date": "2026-09-14", "ordered_qty": 0, "cancelled_qty": 0, "is_campaign_peak": False, "is_stockout": False},
            {"date": "2026-09-15", "ordered_qty": 3, "cancelled_qty": 0, "is_campaign_peak": False, "is_stockout": True},
            {"date": "2026-09-16", "ordered_qty": 5, "cancelled_qty": 5, "is_campaign_peak": True, "is_stockout": True},
        ],
    }
    res_11 = calculate_replenishment(parse_snapshot_dict(raw_11))
    assert res_11.status == CalculationStatus.OK
    assert res_11.sales_window_days == 7
    assert res_11.sales_valid_days == 3
    assert res_11.sales_valid_net_sales == 11
    assert res_11.sales_excluded_days == 4
    assert res_11.daily_avg_sales == Fraction(11, 3)

    # B-12：无逐日数据（即使旧汇总有 300）必须停止 missing_sales
    raw_12 = _load_raw_copy("white_tshirt_m")
    raw_12["sales"]["daily_sales"] = None
    res_12 = calculate_replenishment(parse_snapshot_dict(raw_12))
    assert res_12.status == CalculationStatus.STOP
    assert res_12.stop_reason == StopReason.MISSING_SALES
    assert res_12.suggested_qty is None

    # B-16：读取层允许纯整数字符串 "10"，领域层拒收字符串
    raw_16 = _load_raw_copy("white_tshirt_m")
    for row in raw_16["sales"]["daily_sales"]:
        row["ordered_qty"] = "10"
        row["cancelled_qty"] = "0"
    res_16 = calculate_replenishment(parse_snapshot_dict(raw_16))
    assert res_16.status == CalculationStatus.OK
    assert res_16.suggested_qty == 240
    with pytest.raises(DailySalesValidationError):
        DailySalesRecord(as_of, "10", 0, False, False)  # type: ignore[arg-type]

    # B-22：30 天剔除 3 天活动 -> 300 / 27 = 100/9
    raw_22 = _load_raw_copy("white_tshirt_m")
    start_30 = as_of - timedelta(days=29)
    raw_22["sales"] = {
        "listed_on": start_30.isoformat(),
        "daily_sales": [
            {
                "date": (start_30 + timedelta(days=i)).isoformat(),
                "ordered_qty": 50 if i < 3 else (11 if i < 27 else 12),
                "cancelled_qty": 0,
                "is_campaign_peak": i < 3,
                "is_stockout": False,
            }
            for i in range(30)
        ],
    }
    res_22 = calculate_replenishment(parse_snapshot_dict(raw_22))
    assert res_22.status == CalculationStatus.OK
    assert res_22.sales_valid_net_sales == 300
    assert res_22.sales_valid_days == 27
    assert res_22.sales_excluded_days == 3
    assert res_22.daily_avg_sales == Fraction(300, 27)

    # B-23：5 天新品每天 2 件（兜底不停止）
    raw_23 = _load_raw_copy("white_tshirt_m")
    raw_23["sales"] = {
        "listed_on": (as_of - timedelta(days=4)).isoformat(),
        "daily_sales": _daily_dicts(as_of, [2] * 5),
    }
    res_23 = calculate_replenishment(parse_snapshot_dict(raw_23))
    assert res_23.status == CalculationStatus.OK
    assert res_23.sales_is_new_product_fallback is True
    assert res_23.sales_window_days == 5
    assert res_23.daily_avg_sales == Fraction(2, 1)

    # B-24：全缺货无有效销售天数 -> 受控停止 missing_sales，不除零、不建草稿
    raw_24 = _load_raw_copy("white_tshirt_m")
    raw_24["sales"] = {
        "listed_on": start_30.isoformat(),
        "daily_sales": _daily_dicts(as_of, [0] * 30, is_stockout=True),
    }
    svc = _make_service()
    res_24 = svc.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="R12C4-B24",
            snapshot=parse_snapshot_dict(raw_24),
        )
    )
    assert res_24.calculation.status == CalculationStatus.STOP
    assert res_24.calculation.stop_reason == StopReason.MISSING_SALES
    assert res_24.calculation.sales_window_failure_reason == "no_valid_sales_days"
    assert res_24.draft is None
    assert svc.draft_count() == 0


def test_premature_rounding_changes_carton_count_counterexample() -> None:
    """反例：301/27 = 11.148148...；精确 Fraction 得 24 箱（288 件），若提前两位小数舍入为 11.15 则错成 25 箱（300 件）。"""
    as_of = date(2026, 9, 16)
    start_30 = as_of - timedelta(days=29)
    raw = _load_raw_copy("white_tshirt_m")
    # 3 天活动日 + 27 天有效日合计 301 件（26 天×11 + 1 天×15 = 301）
    raw["sales"] = {
        "listed_on": start_30.isoformat(),
        "daily_sales": [
            {
                "date": (start_30 + timedelta(days=i)).isoformat(),
                "ordered_qty": 50 if i < 3 else (15 if i == 29 else 11),
                "cancelled_qty": 0,
                "is_campaign_peak": i < 3,
                "is_stockout": False,
            }
            for i in range(30)
        ],
    }
    # 覆盖天数 = 20 + 7 = 27；可售 = 13 + 0 = 13；无在途；MOQ=0；箱规=12
    raw["in_transit_shipments"] = []
    raw["inventory"]["on_hand_available"] = 13
    raw["inventory"]["fba_available"] = 0
    raw["rule"]["lead_time_days"] = 20
    raw["rule"]["safety_days"] = 7
    raw["rule"]["moq"] = 0
    raw["rule"]["carton_qty"] = 12
    raw["rule"]["budget_cny"] = "20000.00"

    res = calculate_replenishment(parse_snapshot_dict(raw))
    assert res.status == CalculationStatus.OK
    assert res.daily_avg_sales == Fraction(301, 27)
    assert res.target_inventory == Fraction(301, 1)
    assert res.net_gap == Fraction(288, 1)
    assert res.suggested_cartons == 24
    assert res.suggested_qty == 288

    # 对照错误做法：提前四舍五入至 2 位小数 11.15
    rounded_avg = round(301 / 27, 2)
    assert rounded_avg == 11.15
    wrong_cartons = math.ceil((rounded_avg * 27 - 13) / 12)
    assert wrong_cartons == 25
    assert wrong_cartons != res.suggested_cartons


def test_app_displays_natural_window_cleaning_and_fallback_details() -> None:
    """AppTest 验证页面展示实际窗口起止日、自然/有效天数、净销、日均及回退/剔除原因。"""

    class _MemRepo:
        def __init__(self, snaps):
            self._m = {s.snapshot_id: s for s in snaps}

        def list_snapshots(self):
            return list(self._m.values())

        def get_by_id(self, sid):
            return self._m[sid]

    as_of = date(2026, 9, 16)
    listed = as_of - timedelta(days=89)
    raw_60 = _load_raw_copy("white_tshirt_m")
    raw_60["sales"] = {
        "listed_on": listed.isoformat(),
        "daily_sales": _daily_dicts(as_of, [3] * 30 + [6] * 30 + [12] * 30)[1:],
    }
    snap_60 = parse_snapshot_dict(raw_60)

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _MemRepo([snap_60])
    at.run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    full_text = "\n".join(str(e.value) for e in list(at.markdown) + list(at.caption) + list(at.info))
    assert "2026-07-19" in full_text
    assert "2026-09-16" in full_text
    assert "60 天" in full_text
    assert "540 件" in full_text
    assert "9 件/天" in full_text
    assert "missing_dates" in full_text or "缺少 1 个自然日" in full_text
    assert at.session_state["sc_last_result"].calculation.suggested_qty == 204
