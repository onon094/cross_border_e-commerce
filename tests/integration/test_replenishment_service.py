"""补货试算应用服务集成测试（覆盖金样流程、草稿管理、幂等查重与会话隔离）。"""

from __future__ import annotations

import copy
import json
import threading
from dataclasses import replace
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.service import (
    ReplenishmentSimulationService,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    InTransitShipment,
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

GOLDEN_CASES_PATH = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "supply_chain"
    / "golden_cases"
    / "replenishment_golden_cases.json"
)


def _create_service() -> ReplenishmentSimulationService:
    return ReplenishmentSimulationService(
        draft_repository=InMemoryReplenishmentDraftRepository(),
        snapshot_repository=JsonFileReplenishmentSnapshotRepository(),
    )


def test_golden_cases_end_to_end_via_service() -> None:
    """验证两组验收样例通过应用服务试算的完整结果与草稿数量。"""
    cases = json.loads(GOLDEN_CASES_PATH.read_text(encoding="utf-8"))["cases"]
    service = _create_service()

    for idx, case in enumerate(cases, start=1):
        snapshot_id = case["snapshot"]["snapshot_id"]
        expected = case["expected"]

        res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=f"golden-{idx}",
                snapshot_id=snapshot_id,
            )
        )
        assert res.calculation.status == CalculationStatus(expected["status"])
        assert res.calculation.suggested_cartons == expected["suggested_cartons"]
        assert res.calculation.suggested_qty == expected["suggested_qty"]
        assert res.calculation.cargo_value_cny == Decimal(expected["cargo_value_cny"])
        assert res.draft_created is expected["draft_created"]
        assert res.is_idempotent_replay is False
        assert res.draft is not None
        assert res.draft_count == idx


def test_idempotent_same_request_returns_same_draft() -> None:
    """相同请求标识原样重试，必须直接返回同一草稿，不重复创建。"""
    service = _create_service()

    first = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-WHITE-01",
            snapshot_id="white_tshirt_m",
        )
    )
    second = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-WHITE-01",
            snapshot_id="white_tshirt_m",
        )
    )

    assert first.draft_created is True
    assert first.draft is not None
    assert second.draft_created is False
    assert second.is_idempotent_replay is True
    assert second.draft is not None
    assert second.draft.draft_id == first.draft.draft_id
    assert second.draft.created_at == first.draft.created_at
    assert second.draft_count == 1
    assert service.draft_count() == 1


def test_idempotency_conflict_when_quantity_changes_stops_without_overwriting() -> None:
    """同一请求标识改变参数导致数量变化时，按 FR-020/FR-022 停止，且原草稿不被改写。"""
    service = _create_service()

    first = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-CONFLICT-01",
            snapshot_id="white_tshirt_m",
            lead_time_days_override=21,
        )
    )
    assert first.draft is not None
    assert first.draft.suggested_qty == 240
    assert service.draft_count() == 1

    # 同一请求标识，但改安全天数（7 -> 12）使建议补货量从 240 变为 288
    conflict = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-CONFLICT-01",
            snapshot_id="white_tshirt_m",
            safety_days_override=12,
        )
    )
    assert conflict.calculation.status == CalculationStatus.STOP
    assert conflict.calculation.stop_reason == StopReason.IDEMPOTENCY_CONFLICT
    assert conflict.draft is None
    assert conflict.draft_created is False
    assert conflict.draft_count == 1
    assert service.draft_count() == 1

    # 核对原草稿完好无损
    saved = service.list_drafts()[0]
    assert saved.draft_id == first.draft.draft_id
    assert saved.suggested_qty == 240


def test_idempotency_conflict_when_changed_to_zero_qty_also_stops() -> None:
    """已有正数量草稿的请求标识若被改写为 0 缺口请求，同样判定为同标识冲突。"""
    service = _create_service()
    base = service.get_snapshot("white_tshirt_m")

    first = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-ZERO-CONFLICT", snapshot=base)
    )
    assert first.draft_created is True
    assert service.draft_count() == 1

    sufficient_snapshot = replace(
        base,
        inventory=replace(base.inventory, on_hand_available=500),
    )
    second = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-ZERO-CONFLICT",
            snapshot=sufficient_snapshot,
        )
    )
    assert second.calculation.status == CalculationStatus.STOP
    assert second.calculation.stop_reason == StopReason.IDEMPOTENCY_CONFLICT
    assert service.draft_count() == 1


def test_white_case_budget_4800_passes_then_4799_stops_without_adding_draft() -> None:
    """白色样例预算 4800 通过生成 1 条草稿；改为 4799 后必须停止且不新增草稿。"""
    service = _create_service()

    ok_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-BUDGET-4800",
            snapshot_id="white_tshirt_m",
            budget_cny_override=Decimal("4800"),
        )
    )
    assert ok_res.calculation.status == CalculationStatus.OK
    assert ok_res.draft_created is True
    assert service.draft_count() == 1

    stop_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-BUDGET-4799",
            snapshot_id="white_tshirt_m",
            budget_cny_override=Decimal("4799"),
        )
    )
    assert stop_res.calculation.status == CalculationStatus.STOP
    assert stop_res.calculation.stop_reason == StopReason.BUDGET_CONFLICT
    assert stop_res.draft is None
    assert stop_res.draft_created is False
    assert stop_res.draft_count == 1
    assert service.draft_count() == 1


@pytest.mark.parametrize(
    ("mutator", "expected_reason"),
    [
        (lambda s: replace(s, sales=replace(s.sales, net_sales_30d=None)), StopReason.MISSING_SALES),
        (
            lambda s: replace(s, inventory=replace(s.inventory, on_hand_available=-1)),
            StopReason.NEGATIVE_INVENTORY,
        ),
        (lambda s: replace(s, rule=replace(s.rule, carton_qty=0)), StopReason.INVALID_CARTON),
        (
            lambda s: replace(s, rule=replace(s.rule, budget_cny=Decimal("4799"))),
            StopReason.BUDGET_CONFLICT,
        ),
        (
            lambda s: replace(
                s,
                in_transit_shipments=(
                    InTransitShipment(
                        "F01",
                        s.sku_key,
                        20,
                        "confirmed",
                        date(2026, 9, 20),
                        s.store_id,
                        s.warehouse_id,
                        estimated_arrival_date=date(2026, 9, 20),
                    ),
                    InTransitShipment(
                        "F01",
                        s.sku_key,
                        30,
                        "confirmed",
                        date(2026, 9, 20),
                        s.store_id,
                        s.warehouse_id,
                        estimated_arrival_date=date(2026, 9, 20),
                    ),
                ),
            ),
            StopReason.IN_TRANSIT_CONFLICT,
        ),
        (
            lambda s: replace(
                s,
                in_transit_shipments=(
                    InTransitShipment(
                        "F01",
                        s.sku_key,
                        20,
                        "confirmed",
                        date(2026, 9, 20),
                        s.store_id,
                        s.warehouse_id,
                        estimated_arrival_date=None,
                    ),
                ),
            ),
            StopReason.MISSING_KEY_DATE,
        ),
    ],
    ids=[
        "missing_sales",
        "negative_inventory",
        "zero_carton",
        "over_budget",
        "shipment_conflict",
        "missing_shipment_date",
    ],
)
def test_all_stop_conditions_create_zero_drafts(mutator, expected_reason: StopReason) -> None:
    """所有停止条件下必须断言停止原因且草稿数量为 0。"""
    service = _create_service()
    base = service.get_snapshot("white_tshirt_m")
    mutated = mutator(base)

    res = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-STOP-CHECK", snapshot=mutated)
    )
    assert res.calculation.status == CalculationStatus.STOP
    assert res.calculation.stop_reason == expected_reason
    assert res.draft is None
    assert res.draft_created is False
    assert res.draft_count == 0
    assert service.draft_count() == 0


def test_zero_sales_and_sufficient_stock_create_no_draft() -> None:
    """零销量与库存充足均属于计算正常但缺口为 0，必须不建草稿。"""
    service = _create_service()
    base = service.get_snapshot("white_tshirt_m")

    zero_sales_snap = replace(base, sales=replace(base.sales, net_sales_30d=0))
    res_zero = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-ZERO-SALES", snapshot=zero_sales_snap)
    )
    assert res_zero.calculation.status == CalculationStatus.OK
    assert res_zero.calculation.suggested_qty == 0
    assert res_zero.draft is None
    assert res_zero.draft_created is False
    assert service.draft_count() == 0

    sufficient_snap = replace(base, inventory=replace(base.inventory, on_hand_available=300))
    res_suff = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-SUFFICIENT", snapshot=sufficient_snap)
    )
    assert res_suff.calculation.status == CalculationStatus.OK
    assert res_suff.calculation.suggested_qty == 0
    assert res_suff.draft is None
    assert res_suff.draft_created is False
    assert service.draft_count() == 0


def test_session_repositories_are_isolated() -> None:
    """不同会话对应独立的内存草稿仓储实例，草稿与幂等键互不干扰。"""
    session_a = _create_service()
    session_b = _create_service()

    res_a = session_a.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-0001", snapshot_id="white_tshirt_m")
    )
    assert res_a.draft_created is True
    assert session_a.draft_count() == 1
    assert session_b.draft_count() == 0

    # 会话 B 使用相同请求标识试算不同商品不会与会话 A 冲突
    res_b = session_b.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-0001", snapshot_id="red_tshirt_s")
    )
    assert res_b.calculation.status == CalculationStatus.OK
    assert res_b.draft_created is True
    assert session_b.draft_count() == 1
    assert session_a.list_drafts()[0].sku_key == "store-A_T恤_白_M"
    assert session_b.list_drafts()[0].sku_key == "TEE-RD-S"


def _load_white_snapshot_json_copy() -> dict:
    """读取白色 M 码 T 恤原始演示快照的内存深拷贝，避免修改磁盘原文件。"""
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    for item in payload["snapshots"]:
        if item["snapshot_id"] == "white_tshirt_m":
            return copy.deepcopy(item)
    raise AssertionError("未在演示快照文件中找到 white_tshirt_m 样例")


def _mutate_missing_sales_block(raw: dict) -> None:
    raw.pop("sales", None)


def _mutate_null_sales_block(raw: dict) -> None:
    raw["sales"] = None


def _mutate_missing_net_sales_field(raw: dict) -> None:
    raw["sales"].pop("net_sales_30d", None)


def _mutate_null_net_sales_field(raw: dict) -> None:
    raw["sales"]["net_sales_30d"] = None


@pytest.mark.parametrize(
    "mutator",
    [
        _mutate_missing_sales_block,
        _mutate_null_sales_block,
        _mutate_missing_net_sales_field,
        _mutate_null_net_sales_field,
    ],
    ids=[
        "missing_sales_block",
        "null_sales_block",
        "missing_net_sales_field",
        "null_net_sales_field",
    ],
)
def test_missing_sales_from_json_snapshot_stops_and_preserves_existing_draft(mutator) -> None:
    """从 JSON 解析到应用服务：各类销量缺失均正常停止（missing_sales），且不新增或覆盖既有草稿。"""
    raw = _load_white_snapshot_json_copy()
    mutator(raw)

    # 1) 空草稿仓储：应正常停止且草稿数保持为 0
    empty_service = _create_service()
    parsed_snapshot = parse_snapshot_dict(raw)
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-MISSING-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.MISSING_SALES
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：无论是新请求标识还是复用已有请求标识，均不得新增或覆盖原草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-MISSING-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.MISSING_SALES
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        current_draft = service.list_drafts()[0]
        assert current_draft == original_draft


def test_zero_sales_from_json_snapshot_returns_zero_without_creating_draft() -> None:
    """从 JSON 解析到应用服务：真实零销量（0）正常通过并返回建议补货 0 件，不创建草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["sales"]["net_sales_30d"] = 0

    service = _create_service()
    parsed_snapshot = parse_snapshot_dict(raw)
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-ZERO-FROM-JSON",
            snapshot=parsed_snapshot,
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.stop_reason is None
    assert res.calculation.daily_avg_sales == Fraction(0)
    assert res.calculation.target_inventory == Fraction(0)
    assert res.calculation.net_gap == Fraction(0)
    assert res.calculation.suggested_cartons == 0
    assert res.calculation.suggested_qty == 0
    assert res.calculation.cargo_value_cny == Decimal("0.00")
    assert res.draft is None
    assert res.draft_created is False
    assert res.draft_count == 0
    assert service.draft_count() == 0


@pytest.mark.parametrize(
    "non_integer_sales",
    [-0.5, 300.9],
    ids=["negative_decimal_-0.5", "positive_decimal_300.9"],
)
def test_non_integer_sales_from_json_snapshot_stops_without_truncation(
    non_integer_sales: float,
) -> None:
    """从 JSON 解析到应用服务：非整数净销量禁止截断、四舍五入或补零，必须按非法销量停止且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["sales"]["net_sales_30d"] = non_integer_sales

    parsed_snapshot = parse_snapshot_dict(raw)

    # 1) 空草稿仓储：必须停止（invalid_sales），无采购建议，不创建草稿
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-DECIMAL-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_SALES
    assert empty_res.calculation.stop_message is not None
    assert "整件" in empty_res.calculation.stop_message
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新请求标识与复用旧标识均不得新增或改写原草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-DECIMAL-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_SALES
        assert stop_res.calculation.stop_message is not None
        assert "整件" in stop_res.calculation.stop_message
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft



@pytest.mark.parametrize(
    "bad_window_days",
    [15, 30.9, 0, -7, True, False, "abc", ""],
    ids=[
        "window_15",
        "window_30.9",
        "window_0",
        "window_negative_-7",
        "window_bool_true",
        "window_bool_false",
        "window_invalid_text_abc",
        "window_empty_text",
    ],
)
def test_invalid_sales_window_from_json_snapshot_stops_and_preserves_draft(
    bad_window_days,
) -> None:
    """从 JSON 解析到应用服务：非 30 天及非法销量窗口必须受控停止，不输出数量/金额，不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["sales"]["net_sales_30d"] = 300
    raw["sales"]["window_days"] = bad_window_days
    raw["rule"]["budget_cny"] = "20000.00"

    parsed_snapshot = parse_snapshot_dict(raw)

    # 1) 空草稿仓储：受控停止，提示要求 30 天，无数量和金额，草稿数为 0
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-BAD-WINDOW-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_SALES
    assert empty_res.calculation.stop_message is not None
    assert "30 天" in empty_res.calculation.stop_message
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新请求标识与复用旧标识均不得新增或改写原草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-BAD-WINDOW-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_SALES
        assert stop_res.calculation.stop_message is not None
        assert "30 天" in stop_res.calculation.stop_message
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft



def test_omitted_sales_window_defaults_to_30_and_missing_sales_keeps_missing_reason() -> None:
    """缺省窗口沿用 30 天演示默认值；销量缺失即使附带非 30 天窗口仍按 missing_sales 停止。"""
    # 1) 缺省 window_days：沿用默认 30 天，白色样例结果仍为 240 件 / 4800 元
    raw_default = _load_white_snapshot_json_copy()
    raw_default["sales"].pop("window_days", None)
    service = _create_service()
    res_default = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-DEFAULT-WINDOW",
            snapshot=parse_snapshot_dict(raw_default),
        )
    )
    assert res_default.calculation.status == CalculationStatus.OK
    assert res_default.calculation.window_days == 30
    assert res_default.calculation.suggested_qty == 240
    assert res_default.calculation.cargo_value_cny == Decimal("4800.00")
    assert res_default.draft_created is True
    assert service.draft_count() == 1

    # 2) 销量缺失（net_sales_30d=None）且显式传 15 天窗口：仍优先按 missing_sales 停止，不新增草稿
    raw_missing = _load_white_snapshot_json_copy()
    raw_missing["sales"]["net_sales_30d"] = None
    raw_missing["sales"]["window_days"] = 15
    res_missing = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-MISSING-WITH-15",
            snapshot=parse_snapshot_dict(raw_missing),
        )
    )
    assert res_missing.calculation.status == CalculationStatus.STOP
    assert res_missing.calculation.stop_reason == StopReason.MISSING_SALES
    assert res_missing.draft is None
    assert service.draft_count() == 1


@pytest.mark.parametrize(
    "field_name",
    ["on_hand_available", "fba_available"],
    ids=["on_hand_-0.5", "fba_-0.5"],
)
def test_available_inventory_negative_decimal_stops_as_negative_inventory(
    field_name: str,
) -> None:
    """从 JSON 解析到应用服务：可售库存输入 -0.5 禁止截断为 0，必须按 negative_inventory 停止且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["inventory"][field_name] = -0.5

    parsed_snapshot = parse_snapshot_dict(raw)
    assert getattr(parsed_snapshot.inventory, field_name) == -0.5

    # 1) 空草稿仓储：按 negative_inventory 停止，无采购建议，不建草稿
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-NEG-DEC-INV-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.NEGATIVE_INVENTORY
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新键和同键均不得新增或修改既有草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-NEG-DEC-INV-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.NEGATIVE_INVENTORY
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft



@pytest.mark.parametrize(
    "field_name",
    ["on_hand_available", "fba_available"],
    ids=["on_hand_12.9", "fba_12.9"],
)
def test_available_inventory_positive_decimal_stops_and_requires_integer(
    field_name: str,
) -> None:
    """从 JSON 解析到应用服务：可售库存输入 12.9 禁止截断为 12，必须提示整件并受控停止且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["inventory"][field_name] = 12.9

    parsed_snapshot = parse_snapshot_dict(raw)
    assert getattr(parsed_snapshot.inventory, field_name) == 12.9

    # 1) 空草稿仓储：受控停止，提示必须为整件，无采购建议，不建草稿
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-POS-DEC-INV-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason is not None
    assert empty_res.calculation.stop_reason.value == "invalid_inventory"
    assert empty_res.calculation.stop_message is not None
    assert "整件" in empty_res.calculation.stop_message
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新键和同键均不得新增或修改既有草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-POS-DEC-INV-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason is not None
        assert stop_res.calculation.stop_reason.value == "invalid_inventory"
        assert stop_res.calculation.stop_message is not None
        assert "整件" in stop_res.calculation.stop_message
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft



def test_zero_available_inventory_from_json_keeps_normal_calculation() -> None:
    """可售库存均为 0 时属于正常零库存，保持原有计算逻辑。"""
    raw = _load_white_snapshot_json_copy()
    raw["inventory"]["on_hand_available"] = 0
    raw["inventory"]["fba_available"] = 0

    service = _create_service()
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-ZERO-INV",
            snapshot=parse_snapshot_dict(raw),
        )
    )
    # 目标 280 - 本地 0 - FBA 0 - 有效在途 20 = 净缺口 260 -> ceil(260/12)=22 箱 = 264 件 -> 5280 元
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.net_gap == Fraction(260)
    assert res.calculation.suggested_cartons == 22
    assert res.calculation.suggested_qty == 264
    assert res.calculation.cargo_value_cny == Decimal("5280.00")
    assert res.draft_created is True
    assert service.draft_count() == 1


@pytest.mark.parametrize(
    "bad_carton_qty",
    [12.9, 0.5, 0, -12, -0.5, True, False, "abc", "", None],
    ids=[
        "carton_12.9",
        "carton_0.5",
        "carton_0",
        "carton_neg_-12",
        "carton_neg_-0.5",
        "carton_bool_true",
        "carton_bool_false",
        "carton_text_abc",
        "carton_empty_text",
        "carton_null",
    ],
)
def test_invalid_carton_qty_from_json_snapshot_stops_and_preserves_draft(
    bad_carton_qty,
) -> None:
    """从 JSON 解析到应用服务：非正整数箱规禁止截断/补值/抛未处理异常，必须按 invalid_carton 停止且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["rule"]["carton_qty"] = bad_carton_qty

    parsed_snapshot = parse_snapshot_dict(raw)
    assert parsed_snapshot.rule.carton_qty == bad_carton_qty

    # 1) 空草稿仓储：受控停止（invalid_carton），无建议箱数/件数/货值，草稿数为 0
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-BAD-CARTON-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_CARTON
    assert empty_res.calculation.stop_message is not None
    assert "正整数" in empty_res.calculation.stop_message
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新键与复用旧键均不得新增或改写原草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-BAD-CARTON-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_CARTON
        assert stop_res.calculation.stop_message is not None
        assert "正整数" in stop_res.calculation.stop_message
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft


def _mutate_missing_shipment_id(raw: dict) -> None:
    raw["in_transit_shipments"][0].pop("shipment_id", None)


def _mutate_null_shipment_id(raw: dict) -> None:
    raw["in_transit_shipments"][0]["shipment_id"] = None


def _mutate_empty_shipment_id(raw: dict) -> None:
    raw["in_transit_shipments"][0]["shipment_id"] = ""


def _mutate_whitespace_shipment_id(raw: dict) -> None:
    raw["in_transit_shipments"][0]["shipment_id"] = "   "


@pytest.mark.parametrize(
    "mutator",
    [
        _mutate_missing_shipment_id,
        _mutate_null_shipment_id,
        _mutate_empty_shipment_id,
        _mutate_whitespace_shipment_id,
    ],
    ids=[
        "missing_shipment_id_field",
        "null_shipment_id",
        "empty_shipment_id",
        "whitespace_shipment_id",
    ],
)
def test_missing_or_blank_shipment_id_from_json_stops_and_preserves_draft(
    mutator,
) -> None:
    """从 JSON 解析到应用服务：首笔在途缺货件号/为 null/空串/纯空格必须按 invalid_in_transit 停止且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    mutator(raw)

    parsed_snapshot = parse_snapshot_dict(raw)
    assert parsed_snapshot.in_transit_shipments[0].shipment_id != "None"

    # 1) 空草稿仓储：无抵扣结果、无采购建议、不建草稿
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-MISSING-SHIPID-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert empty_res.calculation.stop_message is not None
    assert "缺少货件号" in empty_res.calculation.stop_message
    assert "待核实" in empty_res.calculation.stop_message
    assert empty_res.calculation.effective_in_transit is None
    assert empty_res.calculation.net_gap is None
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新请求标识与复用旧标识均不得新增或改写原草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-MISSING-SHIPID-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
        assert stop_res.calculation.stop_message is not None
        assert "缺少货件号" in stop_res.calculation.stop_message
        assert "待核实" in stop_res.calculation.stop_message
        assert stop_res.calculation.effective_in_transit is None
        assert stop_res.calculation.net_gap is None
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft


def test_normal_and_duplicate_f01_shipment_from_json_still_deducts_20() -> None:
    """正常 F01 及重复 F01 货件去重后仍只抵扣 20 件，白色样例保持 240 件 / 4800 元。"""
    raw = _load_white_snapshot_json_copy()
    raw["in_transit_shipments"].append(copy.deepcopy(raw["in_transit_shipments"][0]))

    service = _create_service()
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-DUP-F01",
            snapshot=parse_snapshot_dict(raw),
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.effective_in_transit == 20
    assert res.calculation.net_gap == Fraction(230)
    assert res.calculation.suggested_cartons == 20
    assert res.calculation.suggested_qty == 240
    assert res.calculation.cargo_value_cny == Decimal("4800.00")
    assert res.draft_created is True
    assert service.draft_count() == 1


@pytest.mark.parametrize(
    "bad_shipment_id",
    [True, False, {}, {"id": "F01"}, [], ["F01"]],
    ids=[
        "ship_id_bool_true",
        "ship_id_bool_false",
        "ship_id_empty_dict",
        "ship_id_non_empty_dict",
        "ship_id_empty_list",
        "ship_id_non_empty_list",
    ],
)
def test_illegal_shipment_id_types_from_json_stop_and_preserve_draft(
    bad_shipment_id,
) -> None:
    """从 JSON 解析到应用服务：布尔值/对象/数组货件号禁止强转字符串，必须按 invalid_in_transit 停止且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["in_transit_shipments"][0]["shipment_id"] = copy.deepcopy(bad_shipment_id)

    parsed_snapshot = parse_snapshot_dict(raw)
    parsed_id = parsed_snapshot.in_transit_shipments[0].shipment_id
    assert type(parsed_id) is type(bad_shipment_id)
    assert parsed_id == bad_shipment_id

    # 1) 空草稿仓储：无抵扣结果、无采购建议、不建草稿
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-BAD-SHIPTYPE-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert empty_res.calculation.stop_message is not None
    assert "编号类型非法" in empty_res.calculation.stop_message
    assert "待核实" in empty_res.calculation.stop_message
    assert empty_res.calculation.effective_in_transit is None
    assert empty_res.calculation.net_gap is None
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新请求标识与复用旧标识均不得新增或改写原草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-BAD-SHIPTYPE-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
        assert stop_res.calculation.stop_message is not None
        assert "编号类型非法" in stop_res.calculation.stop_message
        assert "待核实" in stop_res.calculation.stop_message
        assert stop_res.calculation.effective_in_transit is None
        assert stop_res.calculation.net_gap is None
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft


@pytest.mark.parametrize(
    "bad_estimated_arrival_date",
    ["omit", None, "", "2026-02-30", "not-a-date", "2026/09/20", 20260920, True],
    ids=[
        "omitted_eta",
        "null_eta",
        "empty_eta",
        "nonexistent_date_2026_02_30",
        "non_date_text",
        "slash_date_format",
        "integer_date",
        "bool_date",
    ],
)
def test_invalid_in_transit_estimated_arrival_date_from_json_stops_and_preserves_draft(
    bad_estimated_arrival_date,
) -> None:
    """从 JSON 解析到应用服务：已确认货件 F01 预计到达日缺失/非法时不得回退到可售日、不崩溃、不跳过，受控停止且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    if bad_estimated_arrival_date == "omit":
        raw["in_transit_shipments"][0].pop("estimated_arrival_date", None)
        expected_parsed = None
    elif bad_estimated_arrival_date in (None, ""):
        raw["in_transit_shipments"][0]["estimated_arrival_date"] = bad_estimated_arrival_date
        expected_parsed = None
    else:
        raw["in_transit_shipments"][0]["estimated_arrival_date"] = bad_estimated_arrival_date
        expected_parsed = bad_estimated_arrival_date
    raw["in_transit_shipments"][0]["available_date"] = "2026-09-20"

    parsed_snapshot = parse_snapshot_dict(raw)
    assert parsed_snapshot.in_transit_shipments[0].estimated_arrival_date == expected_parsed
    assert parsed_snapshot.in_transit_shipments[0].available_date == date(2026, 9, 20)

    # 1) 空草稿仓储：沿用缺日期停止机制（missing_key_date），提示货件号、预计到达日及待核实，无抵扣与采购建议，不建草稿
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-BAD-DATE-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.MISSING_KEY_DATE
    assert empty_res.calculation.stop_message is not None
    assert "F01" in empty_res.calculation.stop_message
    assert "预计到达日" in empty_res.calculation.stop_message
    assert "待核实" in empty_res.calculation.stop_message
    assert empty_res.calculation.effective_in_transit is None
    assert empty_res.calculation.net_gap is None
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新键和复用旧键均不得新增或改写既有草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-BAD-DATE-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.MISSING_KEY_DATE
        assert stop_res.calculation.stop_message is not None
        assert "F01" in stop_res.calculation.stop_message
        assert "预计到达日" in stop_res.calculation.stop_message
        assert "待核实" in stop_res.calculation.stop_message
        assert stop_res.calculation.effective_in_transit is None
        assert stop_res.calculation.net_gap is None
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft


def test_in_transit_target_date_boundary_from_json_exact_day_included_next_day_excluded() -> None:
    """从 JSON 解析到应用服务：按预计到达日判定边界（当天计入 20，晚一天排除 0），与预计可售日隔离。"""
    # 1) 预计到达日为目标到仓日当天（可售日晚一天）：F01 计入 20 件 -> 缺口 230 -> 20 箱 240 件 / 4800 元
    raw_exact = _load_white_snapshot_json_copy()
    raw_exact["in_transit_shipments"][0]["estimated_arrival_date"] = "2026-10-07"
    raw_exact["in_transit_shipments"][0]["available_date"] = "2026-10-08"
    svc_exact = _create_service()
    res_exact = svc_exact.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXACT-TARGET-DAY",
            snapshot=parse_snapshot_dict(raw_exact),
        )
    )
    assert res_exact.calculation.status == CalculationStatus.OK
    assert res_exact.calculation.target_arrival_date == date(2026, 10, 7)
    assert res_exact.calculation.effective_in_transit == 20
    assert res_exact.calculation.net_gap == Fraction(230)
    assert res_exact.calculation.suggested_cartons == 20
    assert res_exact.calculation.suggested_qty == 240
    assert res_exact.calculation.cargo_value_cny == Decimal("4800.00")

    # 2) 预计到达日晚于目标到仓日一天（可售日更早）：F01 排除（有效在途 0）-> 缺口 250 -> 21 箱 252 件 / 5040 元
    raw_late = _load_white_snapshot_json_copy()
    raw_late["in_transit_shipments"][0]["estimated_arrival_date"] = "2026-10-08"
    raw_late["in_transit_shipments"][0]["available_date"] = "2026-09-20"
    svc_late = _create_service()
    res_late = svc_late.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-LATE-ONE-DAY",
            snapshot=parse_snapshot_dict(raw_late),
        )
    )
    assert res_late.calculation.status == CalculationStatus.OK
    assert res_late.calculation.target_arrival_date == date(2026, 10, 7)
    assert res_late.calculation.effective_in_transit == 0
    assert res_late.calculation.net_gap == Fraction(250)
    assert res_late.calculation.suggested_cartons == 21
    assert res_late.calculation.suggested_qty == 252
    assert res_late.calculation.cargo_value_cny == Decimal("5040.00")


@pytest.mark.parametrize(
    "bad_currency",
    ["USD", "", "   ", None, False, 123],
    ids=[
        "currency_usd",
        "currency_empty_str",
        "currency_spaces",
        "currency_null",
        "currency_bool_false",
        "currency_int_123",
    ],
)
def test_non_cny_or_blank_or_null_currency_from_json_stops_and_preserves_draft(
    bad_currency,
) -> None:
    """从 JSON 解析到应用服务：明确指定非 CNY、空白、null 或非法币种必须受控停止，提示仅支持人民币且不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    raw["rule"]["currency"] = bad_currency

    parsed_snapshot = parse_snapshot_dict(raw)
    assert type(parsed_snapshot.rule.currency) is type(bad_currency)
    assert parsed_snapshot.rule.currency == bad_currency

    # 1) 空草稿仓储：必须停止，提示仅支持人民币，无建议件数和人民币货值，不建草稿
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-BAD-CCY-EMPTY",
            snapshot=parsed_snapshot,
        )
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_RULE_PARAMETER
    assert empty_res.calculation.stop_message is not None
    assert "仅支持人民币" in empty_res.calculation.stop_message
    assert empty_res.calculation.suggested_cartons is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_res.draft_count == 0
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新键和复用旧键均不得新增或覆盖既有草稿
    service = _create_service()
    existing_res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-EXISTING-WHITE",
            snapshot_id="white_tshirt_m",
        )
    )
    assert existing_res.draft is not None
    original_draft = existing_res.draft
    assert service.draft_count() == 1

    for req_key in ("REQ-BAD-CCY-NEW", "REQ-EXISTING-WHITE"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(
                idempotency_key=req_key,
                snapshot=parsed_snapshot,
            )
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_RULE_PARAMETER
        assert stop_res.calculation.stop_message is not None
        assert "仅支持人民币" in stop_res.calculation.stop_message
        assert stop_res.calculation.suggested_cartons is None
        assert stop_res.calculation.suggested_qty is None
        assert stop_res.calculation.cargo_value_cny is None
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert stop_res.draft_count == 1
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft


def test_omitted_currency_from_json_keeps_default_cny_rule() -> None:
    """rule.currency 字段完全省略时保留默认 CNY 规则，白色样例仍正常输出 240 件 / 4800 元。"""
    raw = _load_white_snapshot_json_copy()
    raw["rule"].pop("currency", None)

    parsed_snapshot = parse_snapshot_dict(raw)
    assert parsed_snapshot.rule.currency == "CNY"

    service = _create_service()
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-DEFAULT-CNY",
            snapshot=parsed_snapshot,
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.currency == "CNY"
    assert res.calculation.suggested_cartons == 20
    assert res.calculation.suggested_qty == 240
    assert res.calculation.cargo_value_cny == Decimal("4800.00")
    assert res.draft_created is True
    assert service.draft_count() == 1


class _BarrierDraftRepository(InMemoryReplenishmentDraftRepository):
    """测试专用并发仓储：在首次查重返回空之后通过同步屏障放行双线程同时进入保存流程。"""

    def __init__(self, barrier: threading.Barrier) -> None:
        super().__init__()
        self._barrier = barrier

    def get_by_idempotency_key(self, idempotency_key: str):
        found = super().get_by_idempotency_key(idempotency_key)
        if found is None:
            self._barrier.wait(timeout=5.0)
        return found


class _StrictProtocolBarrierWrapper:
    """仅暴露 5 个端口协议方法的包装仓储，并在查询幂等键后无条件等待一次屏障。"""

    def __init__(
        self,
        inner: InMemoryReplenishmentDraftRepository,
        barrier: threading.Barrier,
    ) -> None:
        self._inner = inner
        self._barrier = barrier

    def get_by_idempotency_key(self, idempotency_key: str):
        found = self._inner.get_by_idempotency_key(idempotency_key)
        self._barrier.wait(timeout=5.0)
        return found

    def save(self, draft) -> None:
        self._inner.save(draft)

    def list_all(self):
        return self._inner.list_all()

    def count(self) -> int:
        return self._inner.count()

    def next_draft_id(self) -> str:
        return self._inner.next_draft_id()


def _run_two_threads(fn_a, fn_b) -> tuple[list, list[BaseException]]:
    """并行执行两个目标函数并收集返回值与未处理异常。"""
    results: list = []
    errors: list[BaseException] = []
    collect_lock = threading.Lock()

    def _runner(fn) -> None:
        try:
            res = fn()
            with collect_lock:
                results.append(res)
        except BaseException as exc:  # noqa: BLE001
            with collect_lock:
                errors.append(exc)

    t1 = threading.Thread(target=_runner, args=(fn_a,))
    t2 = threading.Thread(target=_runner, args=(fn_b,))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive(), "并发测试线程未在超时时间内结束（疑似死锁）"
    return results, errors


def test_r11_concurrent_same_idempotency_key_same_params_reuses_single_draft() -> None:
    """01-R11：双线程共享同一草稿仓储与同一幂等键（同参数白色金样）同时进入保存，仅生成 1 条草稿且无未处理异常。"""
    barrier = threading.Barrier(2)
    shared_repo = _BarrierDraftRepository(barrier)
    snapshot_repo = JsonFileReplenishmentSnapshotRepository()

    # 故意使用两个共享同一仓储的应用服务实例，验证同步不依赖单一 service 实例
    service_a = ReplenishmentSimulationService(
        draft_repository=shared_repo,
        snapshot_repository=snapshot_repo,
    )
    service_b = ReplenishmentSimulationService(
        draft_repository=shared_repo,
        snapshot_repository=snapshot_repo,
    )
    cmd = SimulateReplenishmentCommand(
        idempotency_key="REQ-R11-CONC-SAME",
        snapshot_id="white_tshirt_m",
    )

    results, errors = _run_two_threads(
        lambda: service_a.simulate(cmd),
        lambda: service_b.simulate(cmd),
    )

    assert errors == [], f"并发同参数试算出现未处理异常：{errors!r}"
    assert len(results) == 2
    assert shared_repo.count() == 1

    created_results = [r for r in results if r.draft_created]
    replayed_results = [r for r in results if r.is_idempotent_replay]
    assert len(created_results) == 1
    assert len(replayed_results) == 1
    assert created_results[0].is_idempotent_replay is False
    assert replayed_results[0].draft_created is False

    saved_draft = shared_repo.list_all()[0]
    for r in results:
        assert r.calculation.status == CalculationStatus.OK
        assert r.calculation.suggested_qty == 240
        assert r.calculation.cargo_value_cny == Decimal("4800.00")
        assert r.draft == saved_draft
        assert r.draft_count == 1


def test_r11_concurrent_same_idempotency_key_different_params_returns_conflict_without_overwriting() -> None:
    """01-R11：双线程使用同一幂等键但参数不同同时进入保存，仅 1 条落库、另 1 线程受控返回 idempotency_conflict 且不覆盖原草稿。"""
    barrier = threading.Barrier(2)
    shared_repo = _BarrierDraftRepository(barrier)
    service = ReplenishmentSimulationService(
        draft_repository=shared_repo,
        snapshot_repository=JsonFileReplenishmentSnapshotRepository(),
    )

    # 线程 A：白色默认参数（240 件 / 4800.00 元）；线程 B：安全天数 12 天（288 件 / 5760.00 元）
    cmd_default = SimulateReplenishmentCommand(
        idempotency_key="REQ-R11-CONC-DIFF",
        snapshot_id="white_tshirt_m",
    )
    cmd_modified = SimulateReplenishmentCommand(
        idempotency_key="REQ-R11-CONC-DIFF",
        snapshot_id="white_tshirt_m",
        safety_days_override=12,
    )

    results, errors = _run_two_threads(
        lambda: service.simulate(cmd_default),
        lambda: service.simulate(cmd_modified),
    )

    assert errors == [], f"并发不同参数试算出现未处理异常：{errors!r}"
    assert len(results) == 2
    assert shared_repo.count() == 1

    winners = [r for r in results if r.calculation.status == CalculationStatus.OK]
    losers = [r for r in results if r.calculation.status == CalculationStatus.STOP]
    assert len(winners) == 1
    assert len(losers) == 1

    winner = winners[0]
    loser = losers[0]
    saved_draft = shared_repo.list_all()[0]

    assert winner.draft_created is True
    assert winner.is_idempotent_replay is False
    assert winner.draft == saved_draft
    assert saved_draft.idempotency_key == "REQ-R11-CONC-DIFF"
    assert (saved_draft.suggested_qty, saved_draft.cargo_value_cny) in {
        (240, Decimal("4800.00")),
        (288, Decimal("5760.00")),
    }

    assert loser.calculation.stop_reason == StopReason.IDEMPOTENCY_CONFLICT
    assert loser.draft is None
    assert loser.draft_created is False
    assert loser.is_idempotent_replay is False
    assert loser.existing_conflict_draft == saved_draft
    assert loser.draft_count == 1
    assert shared_repo.list_all()[0] == saved_draft


def test_r11_concurrent_same_key_protocol_wrapper_and_white_golden_intact() -> None:
    """01-R11：严格 5 方法协议包装仓储 + 查询后无条件屏障下并发同键不死锁、不抛异常，且白色金样保持 240 件 / 4800.00 元。"""
    inner_repo = InMemoryReplenishmentDraftRepository()
    barrier = threading.Barrier(2)
    wrapped_repo = _StrictProtocolBarrierWrapper(inner_repo, barrier)
    snapshot_repo = JsonFileReplenishmentSnapshotRepository()
    service = ReplenishmentSimulationService(
        draft_repository=wrapped_repo,
        snapshot_repository=snapshot_repo,
    )
    cmd = SimulateReplenishmentCommand(
        idempotency_key="REQ-R11-WRAPPER-SAME",
        snapshot_id="white_tshirt_m",
    )

    results, errors = _run_two_threads(
        lambda: service.simulate(cmd),
        lambda: service.simulate(cmd),
    )

    assert errors == [], f"协议包装仓储并发试算出现未处理异常：{errors!r}"
    assert len(results) == 2
    assert inner_repo.count() == 1
    assert sum(1 for r in results if r.draft_created) == 1
    assert sum(1 for r in results if r.is_idempotent_replay) == 1
    saved_first = inner_repo.list_all()[0]
    assert saved_first.suggested_qty == 240
    assert saved_first.cargo_value_cny == Decimal("4800.00")
    assert all(r.draft == saved_first for r in results)

    # 后续常规单线程白色金样试算（新幂等键）不受影响且原草稿不被改写
    seq_service = ReplenishmentSimulationService(
        draft_repository=inner_repo,
        snapshot_repository=snapshot_repo,
    )
    next_res = seq_service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-R11-WHITE-AFTER",
            snapshot_id="white_tshirt_m",
        )
    )
    assert next_res.calculation.status == CalculationStatus.OK
    assert next_res.calculation.suggested_qty == 240
    assert next_res.calculation.cargo_value_cny == Decimal("4800.00")
    assert next_res.draft_created is True
    assert inner_repo.count() == 2
    assert inner_repo.get_by_idempotency_key("REQ-R11-WRAPPER-SAME") == saved_first


@pytest.mark.parametrize("scope_field", ["store_id", "warehouse_id"])
@pytest.mark.parametrize(
    "bad_mode",
    ["omit", "null", "empty", "spaces"],
)
def test_r12a_missing_or_blank_shipment_scope_from_json_stops_and_preserves_draft(
    scope_field: str, bad_mode: str
) -> None:
    """01-R12a（B-21/Q4）：当前商品在途货件缺店或仓（省略/null/空串/纯空格）受控停止，不猜填、不建/不改草稿。"""
    raw = _load_white_snapshot_json_copy()
    if bad_mode == "omit":
        raw["in_transit_shipments"][0].pop(scope_field, None)
    elif bad_mode == "null":
        raw["in_transit_shipments"][0][scope_field] = None
    elif bad_mode == "empty":
        raw["in_transit_shipments"][0][scope_field] = ""
    else:
        raw["in_transit_shipments"][0][scope_field] = "   "

    parsed = parse_snapshot_dict(raw)
    assert getattr(parsed.in_transit_shipments[0], scope_field) == raw[
        "in_transit_shipments"
    ][0].get(scope_field)
    assert getattr(parsed.in_transit_shipments[0], scope_field) != getattr(parsed, scope_field)

    # 1) 空草稿仓储：停止 invalid_in_transit，无数量/金额，草稿数为 0
    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-R12A-EMPTY", snapshot=parsed)
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert empty_res.calculation.stop_message is not None
    assert "待核实" in empty_res.calculation.stop_message
    assert empty_res.calculation.effective_in_transit is None
    assert empty_res.calculation.suggested_qty is None
    assert empty_res.calculation.cargo_value_cny is None
    assert empty_res.draft is None
    assert empty_res.draft_created is False
    assert empty_service.draft_count() == 0

    # 2) 已存在草稿：新键与同键均不得新增或覆盖原草稿
    service = _create_service()
    first = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-R12A-EXIST", snapshot_id="white_tshirt_m")
    )
    assert first.draft is not None
    original_draft = first.draft
    for req_key in ("REQ-R12A-NEW", "REQ-R12A-EXIST"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(idempotency_key=req_key, snapshot=parsed)
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
        assert stop_res.draft is None
        assert stop_res.draft_created is False
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft


def test_r12a_cross_scope_mixed_sku_and_note_diff_via_service() -> None:
    """01-R12a（B-03/B-04/B-21）：经 JSON 解析与应用服务，跨 SKU/店/仓同号及仅备注差异均按白色 20 件 / 240 件 / 4800 元通过。"""
    raw = _load_white_snapshot_json_copy()
    f01 = raw["in_transit_shipments"][0]
    raw["in_transit_shipments"].extend(
        [
            {**copy.deepcopy(f01), "sku_key": "TEE-RD-S", "quantity": 99, "note": "其他商品"},
            {**copy.deepcopy(f01), "store_id": "STORE-B", "quantity": 77, "note": "其他店铺"},
            {**copy.deepcopy(f01), "warehouse_id": "WH-B", "quantity": 66, "note": "其他仓库"},
            {**copy.deepcopy(f01), "note": "sync-note-diff"},
        ]
    )
    service = _create_service()
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-R12A-OK",
            snapshot=parse_snapshot_dict(raw),
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.effective_in_transit == 20
    assert res.calculation.net_gap == Fraction(230)
    assert res.calculation.suggested_cartons == 20
    assert res.calculation.suggested_qty == 240
    assert res.calculation.cargo_value_cny == Decimal("4800.00")
    assert len(res.calculation.in_transit_evaluations) == 6
    assert sum(1 for item in res.calculation.in_transit_evaluations if item.included) == 1
    assert res.draft_created is True
    assert service.draft_count() == 1


@pytest.mark.parametrize("scope_field", ["sku_key", "store_id", "warehouse_id"])
@pytest.mark.parametrize("bad_shipment_id", [None, "  ", False], ids=["none", "spaces", "bool_false"])
def test_r12a1_service_excludes_out_of_scope_invalid_id_and_preserves_current_draft(
    scope_field: str, bad_shipment_id
) -> None:
    """01-R12a-1：经 JSON 解析与应用服务，非当前范围非法编号不阻断白色试算（20/230/240/4800）。"""
    raw = _load_white_snapshot_json_copy()
    f01 = raw["in_transit_shipments"][0]
    bad_other = {**copy.deepcopy(f01), scope_field: "OTHER", "shipment_id": bad_shipment_id}
    raw["in_transit_shipments"] = [bad_other, *raw["in_transit_shipments"]]

    service = _create_service()
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-R12A1-OTHER-BAD",
            snapshot=parse_snapshot_dict(raw),
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.effective_in_transit == 20
    assert res.calculation.net_gap == Fraction(230)
    assert res.calculation.suggested_cartons == 20
    assert res.calculation.suggested_qty == 240
    assert res.calculation.cargo_value_cny == Decimal("4800.00")
    assert len(res.calculation.in_transit_evaluations) == 3
    assert res.calculation.in_transit_evaluations[0].included is False
    assert res.calculation.in_transit_evaluations[0].effective_quantity == 0
    assert res.draft_created is True
    assert service.draft_count() == 1


@pytest.mark.parametrize("bad_shipment_id", [None, "  ", False], ids=["none", "spaces", "bool_false"])
def test_r12a1_service_current_scope_invalid_id_stops_without_modifying_draft(
    bad_shipment_id,
) -> None:
    """01-R12a-1：当前范围非法编号经应用服务仍停止 invalid_in_transit，空草稿不建、已有草稿不改不覆盖。"""
    raw = _load_white_snapshot_json_copy()
    f01 = raw["in_transit_shipments"][0]
    raw["in_transit_shipments"] = [
        {**copy.deepcopy(f01), "shipment_id": bad_shipment_id},
        *raw["in_transit_shipments"],
    ]
    parsed = parse_snapshot_dict(raw)

    empty_service = _create_service()
    empty_res = empty_service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-R12A1-CURR-EMPTY", snapshot=parsed)
    )
    assert empty_res.calculation.status == CalculationStatus.STOP
    assert empty_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
    assert empty_res.draft is None
    assert empty_service.draft_count() == 0

    service = _create_service()
    existing = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-R12A1-EXIST", snapshot_id="white_tshirt_m")
    )
    assert existing.draft is not None
    original_draft = existing.draft
    for key in ("REQ-R12A1-NEW", "REQ-R12A1-EXIST"):
        stop_res = service.simulate(
            SimulateReplenishmentCommand(idempotency_key=key, snapshot=parsed)
        )
        assert stop_res.calculation.status == CalculationStatus.STOP
        assert stop_res.calculation.stop_reason == StopReason.INVALID_IN_TRANSIT
        assert stop_res.draft is None
        assert service.draft_count() == 1
        assert service.list_drafts()[0] == original_draft


@pytest.mark.parametrize(
    "bad_available_date",
    ["omit", None, "", "2026-02-30", "bad"],
    ids=["av_omit", "av_null", "av_empty", "av_2026_02_30", "av_bad"],
)
def test_r12b_missing_or_invalid_available_date_from_json_hints_without_stopping(
    bad_available_date,
) -> None:
    """01-R12b（Q4）：JSON 注入缺失或非法可售日（到达日有效）仅提示不停止，仍按预计到达日抵扣 20 件。"""
    raw = _load_white_snapshot_json_copy()
    raw["in_transit_shipments"][0]["estimated_arrival_date"] = "2026-09-20"
    if bad_available_date == "omit":
        raw["in_transit_shipments"][0].pop("available_date", None)
    else:
        raw["in_transit_shipments"][0]["available_date"] = bad_available_date

    service = _create_service()
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-R12B-AV-HINT",
            snapshot=parse_snapshot_dict(raw),
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.effective_in_transit == 20
    assert res.calculation.suggested_qty == 240
    assert res.calculation.cargo_value_cny == Decimal("4800.00")
    assert "提示：预计可售日" in res.calculation.in_transit_evaluations[0].reason
    assert "待核实" in res.calculation.in_transit_evaluations[0].reason
    assert res.draft_created is True
    assert service.draft_count() == 1


@pytest.mark.parametrize("swap_order", [False, True], ids=["early_first", "late_first"])
def test_r12b_same_tuple_eta_conflict_both_orders_preserves_draft(swap_order: bool) -> None:
    """01-R12b：同四元组预计到达日冲突（正反顺序）仍停止 in_transit_conflict 且不改已有草稿。"""
    raw = _load_white_snapshot_json_copy()
    f01_a = {
        **copy.deepcopy(raw["in_transit_shipments"][0]),
        "estimated_arrival_date": "2026-09-20",
        "available_date": "2026-09-20",
    }
    f01_b = {
        **copy.deepcopy(f01_a),
        "estimated_arrival_date": "2026-09-25",
    }
    raw["in_transit_shipments"] = [f01_b, f01_a] if swap_order else [f01_a, f01_b]
    parsed = parse_snapshot_dict(raw)

    service = _create_service()
    existing = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-R12B-EXIST", snapshot_id="white_tshirt_m")
    )
    assert existing.draft is not None
    original = existing.draft
    stop_res = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REQ-R12B-CONFLICT", snapshot=parsed)
    )
    assert stop_res.calculation.status == CalculationStatus.STOP
    assert stop_res.calculation.stop_reason == StopReason.IN_TRANSIT_CONFLICT
    assert stop_res.calculation.stop_message is not None
    assert "预计到达日" in stop_res.calculation.stop_message
    assert "待核实" in stop_res.calculation.stop_message
    assert service.draft_count() == 1
    assert service.list_drafts()[0] == original


@pytest.mark.parametrize("bad_av", [None, "", "2026-02-30"], ids=["null", "empty", "invalid_date"])
@pytest.mark.parametrize("bad_first", [False, True], ids=["valid_first", "bad_first"])
def test_r12b1_service_duplicate_sync_abnormal_available_date_counts_20_and_hints(
    bad_av, bad_first: bool
) -> None:
    """01-R12b-1：经 JSON 解析与应用服务，重复同步异常可售日（正反顺序）只计 20、240 件 / 4800 元并保留异常提示。"""
    raw = _load_white_snapshot_json_copy()
    x = copy.deepcopy(raw["in_transit_shipments"][0])
    y = {**copy.deepcopy(x), "available_date": bad_av}
    raw["in_transit_shipments"] = [y, x] if bad_first else [x, y]

    service = _create_service()
    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="REQ-R12B1-DUP",
            snapshot=parse_snapshot_dict(raw),
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.effective_in_transit == 20
    assert res.calculation.net_gap == Fraction(230)
    assert res.calculation.suggested_qty == 240
    assert res.calculation.cargo_value_cny == Decimal("4800.00")
    assert any("提示：预计可售日" in item.reason for item in res.calculation.in_transit_evaluations)
    assert res.draft_created is True
    assert service.draft_count() == 1









