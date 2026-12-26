"""补货领域计算内核单元测试（无需启动页面）。

覆盖范围：
- 两组外部金样验收用例（白色 M 码 T 恤、红色小码 T 恤）；
- 在途判定：重复货件、晚到、刚好目标日可售、未确认、非本商品、同号冲突、缺日期；
- 停止条件与边界：缺销量、零销量、负库存、零/负箱规、库存充足、正缺口低于 MOQ、
  中间不提前取整、预算等于货值、超预算不自动减量、金额定点数精度。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import (
    calculate_replenishment,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    DailySalesRecord,
    InTransitShipment,
    InventorySnapshot,
    ReplenishmentRule,
    SalesSnapshot,
    SkuReplenishmentSnapshot,
    StopReason,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    parse_snapshot_dict,
)

GOLDEN_CASES_PATH = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "supply_chain"
    / "golden_cases"
    / "replenishment_golden_cases.json"
)


def _load_golden_cases() -> list[dict]:
    payload = json.loads(GOLDEN_CASES_PATH.read_text(encoding="utf-8"))
    return payload["cases"]


def _distribute_daily_sales(
    end_date: date,
    total_qty: int,
    days: int = 30,
) -> tuple[date, tuple[DailySalesRecord, ...]]:
    """测试夹具专用：构造总和精确等于 total_qty 的连续自然日销量序列（不代表生产代码反推）。"""
    start_date = end_date - timedelta(days=days - 1)
    base, rem = divmod(total_qty, days)
    records = tuple(
        DailySalesRecord(
            date=start_date + timedelta(days=i),
            ordered_qty=base + (1 if i < rem else 0),
            cancelled_qty=0,
            is_campaign_peak=False,
            is_stockout=False,
        )
        for i in range(days)
    )
    return start_date, records


def _make_base_snapshot(
    *,
    sku_key: str = "SKU-TEST-01",
    product_name: str = "测试商品",
    as_of: date | None = date(2026, 9, 16),
    net_sales_30d: int | None = 300,
    on_hand_available: int = 20,
    fba_available: int = 10,
    reserved: int | None = 0,
    unavailable: int | None = 0,
    shipments: tuple[InTransitShipment, ...] = (),
    lead_time_days: int = 21,
    safety_days: int = 7,
    moq: int = 120,
    carton_qty: int = 12,
    unit_cost_cny: Decimal = Decimal("20.00"),
    budget_cny: Decimal = Decimal("10000.00"),
) -> SkuReplenishmentSnapshot:
    if net_sales_30d is None:
        listed_on = None
        daily_sales = None
    elif as_of is not None:
        listed_on, daily_sales = _distribute_daily_sales(as_of, net_sales_30d, 30)
    else:
        listed_on, daily_sales = _distribute_daily_sales(date(2026, 9, 16), net_sales_30d, 30)
    return SkuReplenishmentSnapshot(
        snapshot_id="test_case",
        sku_key=sku_key,
        product_name=product_name,
        store_id="store-A",
        warehouse_id="US-FBA-01",
        as_of=as_of,
        sales=SalesSnapshot(
            sku_key=sku_key,
            net_sales_30d=net_sales_30d,
            window_days=30,
            listed_on=listed_on,
            daily_sales=daily_sales,
        ),
        inventory=InventorySnapshot(
            sku_key=sku_key,
            store_id="store-A",
            warehouse_id="US-FBA-01",
            on_hand_available=on_hand_available,
            fba_available=fba_available,
            reserved=reserved,
            unavailable=unavailable,
        ),
        in_transit_shipments=shipments,
        rule=ReplenishmentRule(
            lead_time_days=lead_time_days,
            safety_days=safety_days,
            moq=moq,
            carton_qty=carton_qty,
            unit_cost_cny=unit_cost_cny,
            budget_cny=budget_cny,
        ),
    )


_EXPLICIT_GOLDEN_DAILY_SALES: dict[str, tuple[date, int]] = {
    "white_tshirt_m_golden": (date(2026, 9, 16), 10),
    "red_tshirt_s_golden": (date(2026, 3, 31), 4),
}


@pytest.mark.parametrize("case", _load_golden_cases(), ids=lambda c: c["case_name"])
def test_golden_cases_from_fixture(case: dict) -> None:
    """历史金样保持原文件不变：无逐日数据时停止 missing_sales；显式提供独立模拟 30 天逐日数据后按公式精确复算预期。"""
    legacy_snapshot = parse_snapshot_dict(case["snapshot"])
    expected = case["expected"]

    # 历史金样不含逐日数据 -> 01-R12c-4 起禁止从旧汇总反推兜底
    legacy_res = calculate_replenishment(legacy_snapshot)
    assert legacy_res.status == CalculationStatus.STOP
    assert legacy_res.stop_reason == StopReason.MISSING_SALES

    end_date, daily_qty = _EXPLICIT_GOLDEN_DAILY_SALES[case["case_name"]]
    listed_on = end_date - timedelta(days=29)
    daily_records = tuple(
        DailySalesRecord(listed_on + timedelta(days=i), daily_qty, 0, False, False)
        for i in range(30)
    )
    snapshot = replace(
        legacy_snapshot,
        sales=replace(legacy_snapshot.sales, listed_on=listed_on, daily_sales=daily_records),
    )

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus(expected["status"])
    assert result.stop_reason is None
    assert result.daily_avg_sales == Fraction(expected["daily_avg_sales"])
    assert result.target_arrival_date == date.fromisoformat(expected["target_arrival_date"])
    assert result.target_inventory == Fraction(expected["target_inventory"])
    assert result.effective_in_transit == expected["effective_in_transit"]
    assert result.net_gap == Fraction(expected["net_gap"])
    assert result.suggested_cartons == expected["suggested_cartons"]
    assert result.suggested_qty == expected["suggested_qty"]
    assert result.cargo_value_cny == Decimal(expected["cargo_value_cny"])
    assert result.currency == "CNY"
    assert len(result.calculation_steps) >= 6

    # 将商品名与快照 ID 改名后重算，结果必须完全一致
    renamed = replace(snapshot, snapshot_id="renamed_x", product_name="任意改名商品")
    renamed_result = calculate_replenishment(renamed)
    assert renamed_result.suggested_qty == result.suggested_qty
    assert renamed_result.cargo_value_cny == result.cargo_value_cny


def test_in_transit_duplicate_shipment_deduplicated() -> None:
    """重复货件（同四元组且业务内容一致）去重，仅计入一次并记录排除原因。"""
    s1 = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    s2 = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    snapshot = _make_base_snapshot(shipments=(s1, s2))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.effective_in_transit == 20
    assert result.net_gap == Fraction(230)
    assert len(result.in_transit_evaluations) == 2
    assert result.in_transit_evaluations[0].included is True
    assert result.in_transit_evaluations[1].included is False
    assert "去重" in result.in_transit_evaluations[1].reason


def test_in_transit_late_shipment_excluded() -> None:
    """晚于目标到仓日的预计到达货件必须排除并给出中文排除原因。"""
    late = InTransitShipment(
        "F02",
        "SKU-TEST-01",
        40,
        "confirmed",
        date(2026, 10, 8),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 10, 8),
    )
    snapshot = _make_base_snapshot(shipments=(late,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.target_arrival_date == date(2026, 10, 7)
    assert result.effective_in_transit == 0
    assert result.net_gap == Fraction(250)
    assert result.in_transit_evaluations[0].included is False
    assert "晚于目标到仓日" in result.in_transit_evaluations[0].reason


def test_in_transit_exact_target_arrival_date_included() -> None:
    """预计到达日恰好等于目标到仓日的已确认货件应计入有效在途。"""
    exact = InTransitShipment(
        "F03",
        "SKU-TEST-01",
        30,
        "confirmed",
        date(2026, 10, 7),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 10, 7),
    )
    snapshot = _make_base_snapshot(shipments=(exact,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.target_arrival_date == date(2026, 10, 7)
    assert result.effective_in_transit == 30
    assert result.net_gap == Fraction(220)
    assert result.in_transit_evaluations[0].included is True
    assert "恰好等于目标到仓日" in result.in_transit_evaluations[0].reason


def test_in_transit_unconfirmed_shipment_excluded() -> None:
    """未确认货件即使预计到达日早于目标到仓日也不计入有效在途。"""
    draft_ship = InTransitShipment(
        "F04",
        "SKU-TEST-01",
        50,
        "unconfirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    snapshot = _make_base_snapshot(shipments=(draft_ship,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.effective_in_transit == 0
    assert result.in_transit_evaluations[0].included is False
    assert "未确认" in result.in_transit_evaluations[0].reason


def test_in_transit_other_sku_excluded() -> None:
    """非本商品货件不计入有效在途。"""
    other = InTransitShipment("F99", "OTHER-SKU", 100, "confirmed", date(2026, 9, 20))
    snapshot = _make_base_snapshot(shipments=(other,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.effective_in_transit == 0
    assert result.in_transit_evaluations[0].included is False
    assert "非本商品" in result.in_transit_evaluations[0].reason


@pytest.mark.parametrize(
    "conflict_shipment",
    [
        InTransitShipment(
            "F01",
            "SKU-TEST-01",
            35,
            "confirmed",
            date(2026, 9, 20),
            "store-A",
            "US-FBA-01",
            estimated_arrival_date=date(2026, 9, 20),
        ),
        InTransitShipment(
            "F01",
            "SKU-TEST-01",
            20,
            "confirmed",
            date(2026, 9, 20),
            "store-A",
            "US-FBA-01",
            estimated_arrival_date=date(2026, 9, 25),
        ),
        InTransitShipment(
            "F01",
            "SKU-TEST-01",
            20,
            "confirmed",
            date(2026, 9, 25),
            "store-A",
            "US-FBA-01",
            estimated_arrival_date=date(2026, 9, 20),
        ),
        InTransitShipment(
            "F01",
            "SKU-TEST-01",
            20,
            "unconfirmed",
            date(2026, 9, 20),
            "store-A",
            "US-FBA-01",
            estimated_arrival_date=date(2026, 9, 20),
        ),
    ],
    ids=["diff_qty", "diff_arrival_date", "diff_available_date", "diff_status"],
)
def test_in_transit_same_id_conflict_stops(conflict_shipment: InTransitShipment) -> None:
    """同一四元组（店铺、仓库、货件号、SKU）内数量/预计到达日/预计可售日/状态冲突时必须停止并提示待核实、不冒猜。"""
    original = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    snapshot = _make_base_snapshot(shipments=(original, conflict_shipment))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.IN_TRANSIT_CONFLICT
    assert result.stop_message is not None
    assert "待核实" in result.stop_message
    assert "不冒猜" in result.stop_message


def test_missing_estimated_arrival_date_on_confirmed_shipment_stops() -> None:
    """本商品已确认在途货件缺少预计到达日时停止并提示待核实、不冒猜（即使预计可售日存在）。"""
    no_eta = InTransitShipment(
        "F05",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=None,
    )
    snapshot = _make_base_snapshot(shipments=(no_eta,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.MISSING_KEY_DATE
    assert result.stop_message is not None
    assert "预计到达日" in result.stop_message
    assert "待核实" in result.stop_message
    assert "不冒猜" in result.stop_message


def test_missing_as_of_date_stops() -> None:
    """缺少关键观察日时停止并提示待核实。"""
    snapshot = _make_base_snapshot(as_of=None)

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.MISSING_KEY_DATE
    assert result.stop_message is not None
    assert "观察日" in result.stop_message


def test_missing_sales_stops() -> None:
    """销量缺失（None）必须按 FR-020 停止，不得按 0 补齐。"""
    snapshot = _make_base_snapshot(net_sales_30d=None)

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.MISSING_SALES
    assert result.suggested_qty is None


def test_zero_sales_distinct_from_missing_returns_zero_ok() -> None:
    """零销量（0）属于有效销量，应正常返回 0 补货量且不触发停止条件。"""
    snapshot = _make_base_snapshot(net_sales_30d=0, on_hand_available=0, fba_available=0)

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.stop_reason is None
    assert result.daily_avg_sales == Fraction(0)
    assert result.target_inventory == Fraction(0)
    assert result.net_gap == Fraction(0)
    assert result.suggested_cartons == 0
    assert result.suggested_qty == 0
    assert result.cargo_value_cny == Decimal("0.00")


@pytest.mark.parametrize(
    ("on_hand", "fba", "reserved", "unavailable"),
    [
        (-1, 10, 0, 0),
        (20, -5, 0, 0),
        (20, 10, -2, 0),
        (20, 10, 0, -3),
    ],
    ids=["neg_on_hand", "neg_fba", "neg_reserved", "neg_unavailable"],
)
def test_negative_inventory_stops(
    on_hand: int, fba: int, reserved: int, unavailable: int
) -> None:
    """任意库存项为负数时按 FR-020 停止。"""
    snapshot = _make_base_snapshot(
        on_hand_available=on_hand,
        fba_available=fba,
        reserved=reserved,
        unavailable=unavailable,
    )

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.NEGATIVE_INVENTORY


@pytest.mark.parametrize("bad_carton", [0, -12], ids=["zero_carton", "negative_carton"])
def test_non_positive_carton_stops(bad_carton: int) -> None:
    """箱规为 0 或负数时按 FR-020 停止。"""
    snapshot = _make_base_snapshot(carton_qty=bad_carton)

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_CARTON


def test_sufficient_inventory_returns_zero_without_triggering_moq() -> None:
    """库存充足（净缺口为 0）时返回 0，不能因为 MOQ 强行建议补货。"""
    snapshot = _make_base_snapshot(
        net_sales_30d=300,
        lead_time_days=21,
        safety_days=7,
        on_hand_available=200,
        fba_available=80,
        moq=120,
        carton_qty=12,
    )

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.target_inventory == Fraction(280)
    assert result.net_gap == Fraction(0)
    assert result.suggested_cartons == 0
    assert result.suggested_qty == 0
    assert result.cargo_value_cny == Decimal("0.00")


def test_positive_gap_below_moq_uses_moq_then_rounds_up_to_carton() -> None:
    """正缺口低于最低起订量时，先取 MOQ 再按箱规向上取整。"""
    # target = 10 * 28 = 280; on_hand + fba = 270 -> net_gap = 10 < moq(125)
    # ceil(125 / 12) = 11 箱 = 132 件
    snapshot = _make_base_snapshot(
        net_sales_30d=300,
        on_hand_available=200,
        fba_available=70,
        moq=125,
        carton_qty=12,
        unit_cost_cny=Decimal("20.00"),
    )

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.net_gap == Fraction(10)
    assert result.suggested_cartons == 11
    assert result.suggested_qty == 132
    assert result.cargo_value_cny == Decimal("2640.00")


def test_no_premature_intermediate_rounding() -> None:
    """中间日均销量、目标库存与净缺口不得提前取整，避免精度偏差。"""
    # 200 / 30 = 20/3（无限循环小数），乘以 30 天必须精确等于 200，不产生误补货
    exact_zero_gap = _make_base_snapshot(
        net_sales_30d=200,
        lead_time_days=20,
        safety_days=10,
        on_hand_available=200,
        fba_available=0,
        moq=12,
        carton_qty=12,
    )
    res_zero = calculate_replenishment(exact_zero_gap)
    assert res_zero.status == CalculationStatus.OK
    assert res_zero.daily_avg_sales == Fraction(20, 3)
    assert res_zero.target_inventory == Fraction(200)
    assert res_zero.net_gap == Fraction(0)
    assert res_zero.suggested_qty == 0

    # 100 / 30 * 10 = 100/3 = 33.333...，现存 21 -> 净缺口 37/3 = 12.333...
    # 若错误提前向下取整为 12，则 ceil(12/12)=1 箱；精确计算必须为 ceil((37/3)/12) = 2 箱（24 件）
    fractional_gap = _make_base_snapshot(
        net_sales_30d=100,
        lead_time_days=6,
        safety_days=4,
        on_hand_available=21,
        fba_available=0,
        moq=0,
        carton_qty=12,
        unit_cost_cny=Decimal("10.00"),
    )
    res_frac = calculate_replenishment(fractional_gap)
    assert res_frac.status == CalculationStatus.OK
    assert res_frac.net_gap == Fraction(37, 3)
    assert res_frac.suggested_cartons == 2
    assert res_frac.suggested_qty == 24
    assert res_frac.cargo_value_cny == Decimal("240.00")


def test_budget_equal_to_cargo_value_passes() -> None:
    """预算刚好等于整箱货值（4800 == 4800）时应正常通过。"""
    f01 = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    snapshot = _make_base_snapshot(shipments=(f01,), budget_cny=Decimal("4800.00"))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.suggested_qty == 240
    assert result.cargo_value_cny == Decimal("4800.00")


def test_budget_exceeded_stops_without_auto_reducing() -> None:
    """D-2026-1226-01 替代旧停止规则：预算低于货值（4799 < 4800）保留建议量、标超预算风险且不自动减量。"""
    f01 = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    snapshot = _make_base_snapshot(shipments=(f01,), budget_cny=Decimal("4799.00"))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.stop_reason is None
    assert result.risk_reasons == (StopReason.BUDGET_CONFLICT.value,)
    assert result.is_over_budget is True
    assert result.over_budget_amount_cny == Decimal("1.00")
    assert result.suggested_cartons == 20
    assert result.suggested_qty == 240
    assert result.cargo_value_cny == Decimal("4800.00")
    assert any("不自动减量" in s and "budget_conflict" in s for s in result.calculation_steps)


@pytest.mark.parametrize(
    "legacy_window_days",
    [15, 30.9, 0, -5, True, "30d"],
    ids=[
        "legacy_window_15",
        "legacy_window_30.9",
        "legacy_window_0",
        "legacy_window_neg_-5",
        "legacy_window_bool_true",
        "legacy_window_text_30d",
    ],
)
def test_r12c4_legacy_window_days_no_longer_blocks_valid_daily_sales(
    legacy_window_days,
) -> None:
    """01-R12c-4（D-2026-1226-02）：旧汇总字段 sales.window_days 不再作为固定 30 天拦截依据；逐日记录合法即按自然窗口计算。"""
    base = _make_base_snapshot(net_sales_30d=300, budget_cny=Decimal("20000.00"))
    mutated = replace(
        base,
        sales=replace(base.sales, window_days=legacy_window_days),
    )

    result = calculate_replenishment(mutated)
    assert result.status == CalculationStatus.OK
    assert result.sales_window_days == 30
    assert result.daily_avg_sales == Fraction(10, 1)


def test_r12c4_domain_direct_missing_or_invalid_daily_sales_stops() -> None:
    """01-R12c-4：直接传入空/非法逐日数据、缺上市日或上市晚于观察日均受控停止，不输出数量与金额。"""
    base = _make_base_snapshot(net_sales_30d=300, budget_cny=Decimal("20000.00"))
    assert base.as_of is not None

    for bad_sales, expected_stop in (
        (replace(base.sales, daily_sales=None), StopReason.MISSING_SALES),
        (replace(base.sales, daily_sales=()), StopReason.MISSING_SALES),
        (replace(base.sales, daily_sales="bad"), StopReason.INVALID_SALES),  # type: ignore[arg-type]
        (replace(base.sales, listed_on=None), StopReason.MISSING_KEY_DATE),
        (replace(base.sales, listed_on=base.as_of + timedelta(days=1)), StopReason.INVALID_SALES),
        (
            replace(base.sales, daily_sales=(base.sales.daily_sales[0], base.sales.daily_sales[0])),  # type: ignore[index]
            StopReason.INVALID_SALES,
        ),
    ):
        result = calculate_replenishment(replace(base, sales=bad_sales))
        assert result.status == CalculationStatus.STOP
        assert result.stop_reason == expected_stop
        assert result.suggested_cartons is None
        assert result.suggested_qty is None
        assert result.cargo_value_cny is None


@pytest.mark.parametrize(
    ("on_hand", "fba"),
    [(-0.5, 10), (20, -0.5)],
    ids=["domain_on_hand_-0.5", "domain_fba_-0.5"],
)
def test_domain_direct_negative_decimal_available_inventory_stops(
    on_hand, fba
) -> None:
    """绕过解析层直接传入负小数可售库存（-0.5）时，领域层必须按 negative_inventory 停止。"""
    snapshot = _make_base_snapshot(on_hand_available=on_hand, fba_available=fba)

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.NEGATIVE_INVENTORY
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


@pytest.mark.parametrize(
    ("on_hand", "fba"),
    [(12.9, 10), (20, 12.9)],
    ids=["domain_on_hand_12.9", "domain_fba_12.9"],
)
def test_domain_direct_positive_decimal_available_inventory_stops(
    on_hand, fba
) -> None:
    """绕过解析层直接传入正小数可售库存（12.9）时，领域层必须提示整件并受控停止。"""
    snapshot = _make_base_snapshot(on_hand_available=on_hand, fba_available=fba)

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason is not None
    assert result.stop_reason.value == "invalid_inventory"
    assert result.stop_message is not None
    assert "整件" in result.stop_message
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


@pytest.mark.parametrize(
    "bad_carton_qty",
    [12.9, 0.5, 0, -12, True, False, "12.9", "abc", None],
    ids=[
        "domain_carton_12.9",
        "domain_carton_0.5",
        "domain_carton_0",
        "domain_carton_neg_-12",
        "domain_carton_bool_true",
        "domain_carton_bool_false",
        "domain_carton_str_12.9",
        "domain_carton_str_abc",
        "domain_carton_none",
    ],
)
def test_domain_direct_invalid_carton_qty_stops(bad_carton_qty) -> None:
    """绕过解析层直接传入非正整数箱规时，领域层必须按 invalid_carton 受控停止且不输出建议量与货值。"""
    snapshot = _make_base_snapshot(carton_qty=bad_carton_qty)

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_CARTON
    assert result.stop_message is not None
    assert "正整数" in result.stop_message
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


@pytest.mark.parametrize(
    "bad_shipment_id",
    [None, "", "   "],
    ids=["domain_ship_id_none", "domain_ship_id_empty", "domain_ship_id_spaces"],
)
def test_domain_direct_missing_or_blank_shipment_id_stops(bad_shipment_id) -> None:
    """绕过解析层直接向领域层传入 None/空串/纯空格货件号不得报错，必须按 invalid_in_transit 停止。"""
    bad_ship = InTransitShipment(
        bad_shipment_id, "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20), "store-A", "US-FBA-01"
    )
    snapshot = _make_base_snapshot(shipments=(bad_ship,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert result.stop_message is not None
    assert "缺少货件号" in result.stop_message
    assert "待核实" in result.stop_message
    assert result.effective_in_transit is None
    assert result.net_gap is None
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


@pytest.mark.parametrize(
    "bad_shipment_id",
    [True, False, {}, {"id": "F01"}, [], ["F01"]],
    ids=[
        "domain_ship_id_bool_true",
        "domain_ship_id_bool_false",
        "domain_ship_id_empty_dict",
        "domain_ship_id_non_empty_dict",
        "domain_ship_id_empty_list",
        "domain_ship_id_non_empty_list",
    ],
)
def test_domain_direct_illegal_shipment_id_types_stop(bad_shipment_id) -> None:
    """绕过解析层直接向领域层传入布尔值/对象/数组货件号，必须按 invalid_in_transit 停止并提示编号类型非法。"""
    bad_ship = InTransitShipment(
        bad_shipment_id, "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20), "store-A", "US-FBA-01"
    )
    snapshot = _make_base_snapshot(shipments=(bad_ship,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert result.stop_message is not None
    assert "编号类型非法" in result.stop_message
    assert "待核实" in result.stop_message
    assert result.effective_in_transit is None
    assert result.net_gap is None
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


@pytest.mark.parametrize(
    "bad_estimated_arrival_date",
    ["2026-02-30", "not-a-date", 20260920],
    ids=[
        "domain_bad_eta_2026_02_30",
        "domain_bad_eta_text",
        "domain_bad_eta_int",
    ],
)
def test_domain_direct_invalid_estimated_arrival_date_on_confirmed_shipment_stops(
    bad_estimated_arrival_date,
) -> None:
    """绕过解析层直接传入非法预计到达日时，领域层不得崩溃，按 missing_key_date 停止并提示货件号、预计到达日与待核实。"""
    bad_ship = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=bad_estimated_arrival_date,
    )
    snapshot = _make_base_snapshot(shipments=(bad_ship,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.MISSING_KEY_DATE
    assert result.stop_message is not None
    assert "F01" in result.stop_message
    assert "预计到达日" in result.stop_message
    assert "待核实" in result.stop_message
    assert result.effective_in_transit is None
    assert result.net_gap is None
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


@pytest.mark.parametrize(
    "bad_currency",
    ["USD", "", "   ", None, False],
    ids=[
        "domain_ccy_usd",
        "domain_ccy_empty",
        "domain_ccy_spaces",
        "domain_ccy_none",
        "domain_ccy_bool_false",
    ],
)
def test_domain_direct_invalid_currency_stops(bad_currency) -> None:
    """绕过解析层直接向领域层传入非 CNY/空白/None 币种，必须受控停止并提示仅支持人民币。"""
    base = _make_base_snapshot()
    mutated = replace(base, rule=replace(base.rule, currency=bad_currency))

    result = calculate_replenishment(mutated)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_RULE_PARAMETER
    assert result.stop_message is not None
    assert "仅支持人民币" in result.stop_message
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None
    assert result.currency == bad_currency


@pytest.mark.parametrize("scope_field", ["sku_key", "store_id", "warehouse_id"])
@pytest.mark.parametrize(
    "order_mode",
    ["other_first", "other_last", "reverse_scope", "excluded_internal_conflict"],
)
def test_r12a_cross_scope_same_shipment_id_isolated_both_orders(
    scope_field: str, order_mode: str
) -> None:
    """01-R12a（B-03/B-21）：同货件号跨 SKU/店铺/仓库互不冲突，双向顺序一致，且被排除范围内的冲突不阻断当前范围。"""
    base = _make_base_snapshot()
    current = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    other = replace(current, **{scope_field: "OTHER"}, quantity=7)

    if order_mode == "other_first":
        rows = (other, current)
        expected_qty = 20
        target_snap = base
    elif order_mode == "other_last":
        rows = (current, other)
        expected_qty = 20
        target_snap = base
    elif order_mode == "reverse_scope":
        rows = (current, other)
        expected_qty = 7
        target_snap = replace(base, **{scope_field: "OTHER"})
    else:
        rows = (other, replace(other, quantity=6), current)
        expected_qty = 20
        target_snap = base

    result = calculate_replenishment(replace(target_snap, in_transit_shipments=rows))
    assert result.status == CalculationStatus.OK
    assert result.stop_reason is None
    assert result.effective_in_transit == expected_qty
    assert len(result.in_transit_evaluations) == len(rows)
    assert sum(1 for item in result.in_transit_evaluations if item.included) == 1
    assert all(
        "非本商品" in item.reason or "非当前店铺" in item.reason or "非当前仓库" in item.reason
        for item in result.in_transit_evaluations
        if not item.included
    )


def test_r12a_other_sku_without_scope_excluded_before_scope_validation() -> None:
    """01-R12a（Q4）：明确非当前 SKU 的货件即便缺店仓也先排除，不阻断当前商品计算。"""
    current = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    other_no_scope = replace(current, sku_key="OTHER-SKU", store_id=None, warehouse_id=None)
    result = calculate_replenishment(_make_base_snapshot(shipments=(other_no_scope, current)))

    assert result.status == CalculationStatus.OK
    assert result.effective_in_transit == 20
    assert len(result.in_transit_evaluations) == 2
    assert result.in_transit_evaluations[0].included is False
    assert "非本商品" in result.in_transit_evaluations[0].reason
    assert result.in_transit_evaluations[1].included is True


@pytest.mark.parametrize("scope_field", ["store_id", "warehouse_id"])
@pytest.mark.parametrize("bad_value", [None, "", "   "], ids=["none", "empty", "spaces"])
def test_r12a_current_sku_missing_or_blank_store_or_warehouse_stops(
    scope_field: str, bad_value: str | None
) -> None:
    """01-R12a（B-21/Q4）：当前商品货件缺店或仓（含 null、空串、纯空格）受控停止，不猜填默认值。"""
    bad_ship = replace(
        InTransitShipment(
            "F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20), "store-A", "US-FBA-01"
        ),
        **{scope_field: bad_value},
    )
    result = calculate_replenishment(_make_base_snapshot(shipments=(bad_ship,)))

    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert result.stop_message is not None
    assert "待核实" in result.stop_message
    assert "不冒猜" in result.stop_message
    assert result.effective_in_transit is None
    assert result.net_gap is None
    assert result.suggested_cartons is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


def test_r12a_same_four_tuple_duplicate_ignores_note_and_normalizes_whitespace_and_status() -> None:
    """01-R12a（B-04）：同四元组仅备注差异、货件号/店仓首尾空格或状态大小写不同时去重仅计一次。"""
    first = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        note="init",
        estimated_arrival_date=date(2026, 9, 20),
    )
    dup = InTransitShipment(
        " F01 ",
        "SKU-TEST-01",
        20,
        " CONFIRMED ",
        date(2026, 9, 20),
        " store-A ",
        " US-FBA-01 ",
        note="sync",
        estimated_arrival_date=date(2026, 9, 20),
    )
    result = calculate_replenishment(_make_base_snapshot(shipments=(first, dup)))

    assert result.status == CalculationStatus.OK
    assert result.effective_in_transit == 20
    assert result.net_gap == Fraction(230)
    assert len(result.in_transit_evaluations) == 2
    assert result.in_transit_evaluations[0].included is True
    assert result.in_transit_evaluations[1].included is False
    assert "去重" in result.in_transit_evaluations[1].reason


def test_r12a_white_and_red_same_shipment_id_each_counts_own_only() -> None:
    """01-R12a（B-03）：同一店仓下白红两商品共用 F01，各自仅计入本商品数量且互不冲突。"""
    shared_white = InTransitShipment(
        "F01",
        "SKU-WHITE",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    shared_red = InTransitShipment(
        "F01",
        "SKU-RED",
        7,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    white_res = calculate_replenishment(
        _make_base_snapshot(sku_key="SKU-WHITE", shipments=(shared_white, shared_red))
    )
    red_res = calculate_replenishment(
        _make_base_snapshot(sku_key="SKU-RED", shipments=(shared_white, shared_red))
    )
    assert white_res.status == CalculationStatus.OK
    assert white_res.effective_in_transit == 20
    assert red_res.status == CalculationStatus.OK
    assert red_res.effective_in_transit == 7


@pytest.mark.parametrize("scope_field", ["sku_key", "store_id", "warehouse_id"])
@pytest.mark.parametrize(
    "bad_shipment_id",
    [None, "  ", False, {}, []],
    ids=["none", "spaces", "bool_false", "dict", "list"],
)
@pytest.mark.parametrize("other_first", [True, False], ids=["other_first", "other_last"])
def test_r12a1_out_of_scope_invalid_shipment_id_excluded_without_stopping(
    scope_field: str, bad_shipment_id, other_first: bool
) -> None:
    """01-R12a-1：非当前 SKU/店/仓货件即使编号缺失/空白/非法类型，也须先排除且不干扰当前范围，异常编号安全展示。"""
    current = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    other_bad = replace(current, shipment_id=bad_shipment_id, **{scope_field: "OTHER"})
    rows = (other_bad, current) if other_first else (current, other_bad)

    result = calculate_replenishment(_make_base_snapshot(shipments=rows))
    assert result.status == CalculationStatus.OK
    assert result.stop_reason is None
    assert result.effective_in_transit == 20
    assert len(result.in_transit_evaluations) == 2

    excluded_idx = 0 if other_first else 1
    excluded = result.in_transit_evaluations[excluded_idx]
    assert excluded.included is False
    assert excluded.effective_quantity == 0
    assert (
        "非本商品" in excluded.reason
        or "非当前店铺" in excluded.reason
        or "非当前仓库" in excluded.reason
    )
    assert isinstance(excluded.shipment_id, str) and excluded.shipment_id != ""
    assert excluded.shipment_id not in ("False", "None", "{}", "[]")
    if bad_shipment_id in (None, "  "):
        assert "缺失" in excluded.shipment_id or "空白" in excluded.shipment_id
    else:
        assert "非法" in excluded.shipment_id


@pytest.mark.parametrize(
    "bad_shipment_id",
    [None, "  ", False],
    ids=["none", "spaces", "bool_false"],
)
@pytest.mark.parametrize("bad_first", [True, False], ids=["bad_first", "bad_last"])
def test_r12a1_current_scope_invalid_shipment_id_still_stops(
    bad_shipment_id, bad_first: bool
) -> None:
    """01-R12a-1：当前范围内的缺失/空白/布尔货件号在过滤后仍必须受控停止 invalid_in_transit。"""
    current = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    bad_current = replace(current, shipment_id=bad_shipment_id)
    rows = (bad_current, current) if bad_first else (current, bad_current)

    result = calculate_replenishment(_make_base_snapshot(shipments=rows))
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert result.stop_message is not None
    assert "待核实" in result.stop_message
    assert result.effective_in_transit is None
    assert result.suggested_qty is None
    assert result.cargo_value_cny is None


def test_r12a1_current_sku_missing_scope_with_abnormal_id_stops_safely() -> None:
    """01-R12a-1：当前 SKU 同时缺店仓和异常编号时安全停止且展示字符串不崩溃。"""
    bad = InTransitShipment("F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20))
    bad = replace(bad, shipment_id=False, store_id=None, warehouse_id="US-FBA-01")

    result = calculate_replenishment(_make_base_snapshot(shipments=(bad,)))
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert len(result.in_transit_evaluations) == 1
    assert isinstance(result.in_transit_evaluations[0].shipment_id, str)
    assert "非法" in result.in_transit_evaluations[0].shipment_id


@pytest.mark.parametrize(
    ("eta", "available", "expected_in_transit"),
    [
        (date(2026, 10, 7), date(2026, 10, 8), 20),
        (date(2026, 10, 8), date(2026, 9, 20), 0),
        (date(2026, 9, 20), date(2026, 10, 8), 20),
        (date(2026, 9, 20), date(2026, 9, 20), 20),
    ],
    ids=["b07_eta_eq_av_late", "b08_eta_late_av_early", "b20_eta_early_av_late", "same_dual_dates"],
)
def test_r12b_dual_date_comparison_uses_estimated_arrival_date_only(
    eta: date, available: date, expected_in_transit: int
) -> None:
    """01-R12b（B-07/08/20 及反向）：抵扣判断仅使用预计到达日 <= 目标到仓日，与预计可售日完全隔离。"""
    ship = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        available,
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=eta,
    )
    result = calculate_replenishment(_make_base_snapshot(shipments=(ship,)))
    assert result.status == CalculationStatus.OK
    assert result.target_arrival_date == date(2026, 10, 7)
    assert result.effective_in_transit == expected_in_transit
    item = result.in_transit_evaluations[0]
    assert item.estimated_arrival_date == eta
    assert item.available_date == available
    assert "预计到达日" in item.reason
    if expected_in_transit == 0:
        assert item.included is False
        assert "晚于目标到仓日" in item.reason
    else:
        assert item.included is True


@pytest.mark.parametrize(
    "bad_available_date",
    [None, "", "2026-02-30", "bad", 20260920],
    ids=["av_none", "av_empty", "av_2026_02_30", "av_bad_text", "av_int"],
)
def test_r12b_missing_or_invalid_available_date_only_hints_without_stopping(
    bad_available_date,
) -> None:
    """01-R12b（Q4）：预计到达日合法时，预计可售日缺失或非法仅作提示，不得停止或改变抵扣结果。"""
    ship = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        bad_available_date,
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    result = calculate_replenishment(_make_base_snapshot(shipments=(ship,)))
    assert result.status == CalculationStatus.OK
    assert result.stop_reason is None
    assert result.effective_in_transit == 20
    item = result.in_transit_evaluations[0]
    assert item.included is True
    assert item.estimated_arrival_date == date(2026, 9, 20)
    assert item.available_date == bad_available_date
    assert "提示：预计可售日" in item.reason
    assert "待核实" in item.reason


def test_r12b_unconfirmed_and_out_of_scope_with_missing_eta_excluded_without_stopping() -> None:
    """01-R12b：未确认及范围外货件即使缺少/非法预计到达日也不抵扣、不停止。"""
    unconfirmed = InTransitShipment(
        "F04",
        "SKU-TEST-01",
        30,
        "unconfirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=None,
    )
    other_sku = InTransitShipment(
        "F05",
        "OTHER",
        10,
        "confirmed",
        None,
        estimated_arrival_date="2026-02-30",
    )
    current = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 10, 8),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    result = calculate_replenishment(
        _make_base_snapshot(shipments=(unconfirmed, other_sku, current))
    )
    assert result.status == CalculationStatus.OK
    assert result.effective_in_transit == 20
    assert len(result.in_transit_evaluations) == 3
    assert result.in_transit_evaluations[0].included is False
    assert result.in_transit_evaluations[1].included is False
    assert result.in_transit_evaluations[2].included is True


@pytest.mark.parametrize("bad_av", [None, "", "2026-02-30"], ids=["null", "empty", "invalid_date"])
@pytest.mark.parametrize("bad_first", [False, True], ids=["valid_first", "bad_first"])
def test_r12b1_duplicate_with_missing_or_invalid_available_date_hints_without_conflict(
    bad_av, bad_first: bool
) -> None:
    """01-R12b-1：同四元组数量/状态/到达日一致时，重复同步中可售日缺失或非法仅提示不冲突、不重复抵扣、不回填到达日。"""
    valid_row = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    bad_row = replace(valid_row, available_date=bad_av)
    rows = (bad_row, valid_row) if bad_first else (valid_row, bad_row)

    result = calculate_replenishment(_make_base_snapshot(shipments=rows))
    assert result.status == CalculationStatus.OK
    assert result.stop_reason is None
    assert result.effective_in_transit == 20
    assert result.net_gap == Fraction(230)
    assert len(result.in_transit_evaluations) == 2
    assert sum(1 for item in result.in_transit_evaluations if item.included) == 1
    bad_eval = result.in_transit_evaluations[0 if bad_first else 1]
    assert bad_eval.available_date == bad_av
    assert "提示：预计可售日" in bad_eval.reason
    assert "待核实" in bad_eval.reason


@pytest.mark.parametrize("bad_av", [None, "2026-02-30"], ids=["null", "invalid_date"])
@pytest.mark.parametrize(
    "perm",
    [
        (0, 1, 2),
        (0, 2, 1),
        (1, 0, 2),
        (1, 2, 0),
        (2, 0, 1),
        (2, 1, 0),
    ],
    ids=["v1_bad_v2", "v1_v2_bad", "bad_v1_v2", "bad_v2_v1", "v2_v1_bad", "v2_bad_v1"],
)
def test_r12b1_three_records_abnormal_available_date_does_not_mask_valid_conflict(
    bad_av, perm: tuple[int, int, int]
) -> None:
    """01-R12b-1：三条记录中异常可售日无论位于开头、中间还是结尾，都不得掩盖两个有效不同可售日的冲突。"""
    base = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    items = (
        base,
        replace(base, available_date=bad_av),
        replace(base, available_date=date(2026, 9, 25)),
    )
    rows = tuple(items[i] for i in perm)

    result = calculate_replenishment(_make_base_snapshot(shipments=rows))
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.IN_TRANSIT_CONFLICT
    assert result.stop_message is not None
    assert "预计可售日" in result.stop_message
    assert "待核实" in result.stop_message


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity": 35},
        {"status": "unconfirmed"},
        {"estimated_arrival_date": date(2026, 9, 25)},
    ],
    ids=["diff_qty", "diff_status", "diff_eta"],
)
def test_r12b1_duplicate_abnormal_av_still_catches_core_field_conflicts(
    overrides: dict,
) -> None:
    """01-R12b-1：即使可售日异常，数量、状态或预计到达日不同仍必须触发 in_transit_conflict。"""
    valid_row = InTransitShipment(
        "F01",
        "SKU-TEST-01",
        20,
        "confirmed",
        date(2026, 9, 20),
        "store-A",
        "US-FBA-01",
        estimated_arrival_date=date(2026, 9, 20),
    )
    conflict_row = replace(valid_row, available_date="2026-02-30", **overrides)

    result = calculate_replenishment(_make_base_snapshot(shipments=(valid_row, conflict_row)))
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.IN_TRANSIT_CONFLICT
    assert result.stop_message is not None
    assert "待核实" in result.stop_message







