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
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import (
    calculate_replenishment,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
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
    return SkuReplenishmentSnapshot(
        snapshot_id="test_case",
        sku_key=sku_key,
        product_name=product_name,
        store_id="store-A",
        warehouse_id="US-FBA-01",
        as_of=as_of,
        sales=SalesSnapshot(sku_key=sku_key, net_sales_30d=net_sales_30d, window_days=30),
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


@pytest.mark.parametrize("case", _load_golden_cases(), ids=lambda c: c["case_name"])
def test_golden_cases_from_fixture(case: dict) -> None:
    """金样数据完全按公式计算，且修改商品名不影响数值结果（禁止硬编码答案）。"""
    snapshot = parse_snapshot_dict(case["snapshot"])
    expected = case["expected"]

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
    """重复货件（同号且内容一致）按货件号去重，仅计入一次并记录排除原因。"""
    s1 = InTransitShipment("F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20))
    s2 = InTransitShipment("F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20))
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
    """晚于目标到仓日的可售货件必须排除并给出中文排除原因。"""
    late = InTransitShipment("F02", "SKU-TEST-01", 40, "confirmed", date(2026, 10, 8))
    snapshot = _make_base_snapshot(shipments=(late,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.target_arrival_date == date(2026, 10, 7)
    assert result.effective_in_transit == 0
    assert result.net_gap == Fraction(250)
    assert result.in_transit_evaluations[0].included is False
    assert "晚于目标到仓日" in result.in_transit_evaluations[0].reason


def test_in_transit_exact_target_arrival_date_included() -> None:
    """预计可售日恰好等于目标到仓日的已确认货件应计入有效在途。"""
    exact = InTransitShipment("F03", "SKU-TEST-01", 30, "confirmed", date(2026, 10, 7))
    snapshot = _make_base_snapshot(shipments=(exact,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.target_arrival_date == date(2026, 10, 7)
    assert result.effective_in_transit == 30
    assert result.net_gap == Fraction(220)
    assert result.in_transit_evaluations[0].included is True
    assert "恰好等于目标到仓日" in result.in_transit_evaluations[0].reason


def test_in_transit_unconfirmed_shipment_excluded() -> None:
    """未确认货件即使预计可售日早于目标到仓日也不计入有效在途。"""
    draft_ship = InTransitShipment("F04", "SKU-TEST-01", 50, "unconfirmed", date(2026, 9, 20))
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
        InTransitShipment("F01", "SKU-TEST-01", 35, "confirmed", date(2026, 9, 20)),
        InTransitShipment("F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 25)),
        InTransitShipment("F01", "SKU-TEST-01", 20, "unconfirmed", date(2026, 9, 20)),
        InTransitShipment("F01", "OTHER-SKU", 20, "confirmed", date(2026, 9, 20)),
    ],
    ids=["diff_qty", "diff_date", "diff_status", "diff_sku"],
)
def test_in_transit_same_id_conflict_stops(conflict_shipment: InTransitShipment) -> None:
    """同号货件关键字段冲突时必须停止并提示待核实、不冒猜。"""
    original = InTransitShipment("F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20))
    snapshot = _make_base_snapshot(shipments=(original, conflict_shipment))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.IN_TRANSIT_CONFLICT
    assert result.stop_message is not None
    assert "待核实" in result.stop_message
    assert "不冒猜" in result.stop_message


def test_missing_available_date_on_confirmed_shipment_stops() -> None:
    """本商品已确认在途货件缺少预计可售日时停止并提示待核实、不冒猜。"""
    no_date = InTransitShipment("F05", "SKU-TEST-01", 20, "confirmed", None)
    snapshot = _make_base_snapshot(shipments=(no_date,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.MISSING_KEY_DATE
    assert result.stop_message is not None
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
    f01 = InTransitShipment("F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20))
    snapshot = _make_base_snapshot(shipments=(f01,), budget_cny=Decimal("4800.00"))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.OK
    assert result.suggested_qty == 240
    assert result.cargo_value_cny == Decimal("4800.00")


def test_budget_exceeded_stops_without_auto_reducing() -> None:
    """预算低于整箱货值（4799 < 4800）时按 FR-020 停止，且不得自动减量。"""
    f01 = InTransitShipment("F01", "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20))
    snapshot = _make_base_snapshot(shipments=(f01,), budget_cny=Decimal("4799.00"))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.BUDGET_CONFLICT
    assert result.suggested_cartons == 20
    assert result.suggested_qty == 240
    assert result.cargo_value_cny == Decimal("4800.00")
    assert result.stop_message is not None
    assert "不自动减量" in result.stop_message


@pytest.mark.parametrize(
    "bad_window_days",
    [15, 30.9, 0, -5, True, "30d"],
    ids=[
        "domain_window_15",
        "domain_window_30.9",
        "domain_window_0",
        "domain_window_neg_-5",
        "domain_window_bool_true",
        "domain_window_text_30d",
    ],
)
def test_domain_direct_non_30_day_window_stops(bad_window_days) -> None:
    """领域层直接接收非 30 天或非法类型窗口时必须受控停止，不输出数量或金额。"""
    base = _make_base_snapshot(net_sales_30d=300, budget_cny=Decimal("20000.00"))
    mutated = replace(
        base,
        sales=SalesSnapshot(
            sku_key=base.sku_key,
            net_sales_30d=300,
            window_days=bad_window_days,
        ),
    )

    result = calculate_replenishment(mutated)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.INVALID_SALES
    assert result.stop_message is not None
    assert "30 天" in result.stop_message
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
        bad_shipment_id, "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20)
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
        bad_shipment_id, "SKU-TEST-01", 20, "confirmed", date(2026, 9, 20)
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
    "bad_available_date",
    ["2026-02-30", "not-a-date", 20260920],
    ids=[
        "domain_bad_date_2026_02_30",
        "domain_bad_date_text",
        "domain_bad_date_int",
    ],
)
def test_domain_direct_invalid_available_date_on_confirmed_shipment_stops(
    bad_available_date,
) -> None:
    """绕过解析层直接传入非法预计可售日时，领域层不得崩溃，按 missing_key_date 停止并提示货件号与待核实。"""
    bad_ship = InTransitShipment(
        "F01", "SKU-TEST-01", 20, "confirmed", bad_available_date
    )
    snapshot = _make_base_snapshot(shipments=(bad_ship,))

    result = calculate_replenishment(snapshot)
    assert result.status == CalculationStatus.STOP
    assert result.stop_reason == StopReason.MISSING_KEY_DATE
    assert result.stop_message is not None
    assert "F01" in result.stop_message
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







