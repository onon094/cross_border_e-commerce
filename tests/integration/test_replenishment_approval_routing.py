"""02-B｜FR-023 补货试算结果接入审批路由集成测试。

验证范围：
- 白色 M 码（240 件 / 4800.00 元）与红色小码（72 件 / 2808.00 元）→ auto；
- 独立内存构造预算充足场景：整箱后货值 10000.00 → approval，500000.00 → approval，500000.01 → multi_approval；
- 白色预算 4799 → budget_conflict，approval_route is None，不建/不改草稿；
- 销量缺失 → missing_sales，approval_route is None，不建/不改草稿；
- 真实零销量（建议 0 件）→ ok，approval_route is None，不建草稿；
- 重复合法请求 → 路由一致，不重复建草稿；
- 请求编号冲突 → idempotency_conflict，approval_route is None，不覆盖原草稿；
- 正建议量但零货值（unit_cost_cny=0）→ approval_route is None，不调用路由分档报错。
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.service import (
    ReplenishmentSimulationService,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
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


def _create_service() -> tuple[ReplenishmentSimulationService, InMemoryReplenishmentDraftRepository]:
    repo = InMemoryReplenishmentDraftRepository()
    service = ReplenishmentSimulationService(
        draft_repository=repo,
        snapshot_repository=JsonFileReplenishmentSnapshotRepository(),
    )
    return service, repo


def _load_white_dict_copy() -> dict:
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    for item in payload["snapshots"]:
        if item["snapshot_id"] == "white_tshirt_m":
            return copy.deepcopy(item)
    raise AssertionError("未找到 white_tshirt_m 样例")


def _make_memory_snapshot_with_exact_value(
    *,
    unit_cost: Decimal,
    moq: int = 1000,
    carton_qty: int = 1000,
    budget: Decimal = Decimal("1000000.00"),
):
    """基于白色 M 码独立内存副本构造整箱建议量可控且预算充足的测试快照。"""
    base = parse_snapshot_dict(_load_white_dict_copy())
    new_rule = replace(
        base.rule,
        moq=moq,
        carton_qty=carton_qty,
        unit_cost_cny=unit_cost,
        budget_cny=budget,
    )
    return replace(base, snapshot_id=f"mem_route_{unit_cost}", rule=new_rule)


def test_white_and_red_golden_cases_return_auto_route() -> None:
    """白色 M 码（4800 元）与红色小码（2808 元）均返回 auto，草稿各 1 条。"""
    service, repo = _create_service()

    res_white = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="ROUTE-WHITE", snapshot_id="white_tshirt_m")
    )
    assert res_white.calculation.status == CalculationStatus.OK
    assert res_white.calculation.suggested_qty == 240
    assert res_white.calculation.cargo_value_cny == Decimal("4800.00")
    assert res_white.approval_route == "auto"
    assert res_white.draft_created is True

    res_red = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="ROUTE-RED", snapshot_id="red_tshirt_s")
    )
    assert res_red.calculation.status == CalculationStatus.OK
    assert res_red.calculation.suggested_qty == 72
    assert res_red.calculation.cargo_value_cny == Decimal("2808.00")
    assert res_red.approval_route == "auto"
    assert res_red.draft_created is True
    assert repo.count() == 2


@pytest.mark.parametrize(
    ("unit_cost", "expected_cargo", "expected_route"),
    [
        (Decimal("10.00"), Decimal("10000.00"), "approval"),
        (Decimal("500.00"), Decimal("500000.00"), "approval"),
        (Decimal("500.00001"), Decimal("500000.01"), "multi_approval"),
    ],
    ids=["exact_10000_approval", "exact_500000_approval", "over_500000_01_multi_approval"],
)
def test_memory_boundary_cargo_values_route_accurately(
    unit_cost: Decimal,
    expected_cargo: Decimal,
    expected_route: str,
) -> None:
    """整箱后人民币货值 10000 / 500000 / 500000.01 精确按 Decimal 分档并返回对应路由。"""
    service, repo = _create_service()
    snap = _make_memory_snapshot_with_exact_value(unit_cost=unit_cost)

    res = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key=f"ROUTE-BOUND-{expected_route}-{expected_cargo}",
            snapshot=snap,
        )
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.suggested_qty == 1000
    assert res.calculation.cargo_value_cny == expected_cargo
    assert res.approval_route == expected_route
    assert res.draft_created is True
    assert repo.count() == 1


def test_white_budget_4799_stops_with_none_route_and_preserves_draft() -> None:
    """D-2026-1226-01 替代旧停止规则：白色预算 4799 保留数量并生成超预算风险草稿，强制升级至 approval。"""
    service, repo = _create_service()

    seed = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="SEED-OK", snapshot_id="white_tshirt_m")
    )
    assert seed.approval_route == "auto"
    assert repo.count() == 1
    original_draft = repo.list_all()[0]

    over = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="WHITE-OVER-BUDGET",
            snapshot_id="white_tshirt_m",
            budget_cny_override=Decimal("4799.00"),
        )
    )
    assert over.calculation.status == CalculationStatus.OK
    assert over.calculation.stop_reason is None
    assert over.calculation.is_over_budget is True
    assert over.risk_reasons == (StopReason.BUDGET_CONFLICT.value,)
    assert over.over_budget_amount_cny == Decimal("1.00")
    assert over.approval_route == "approval"
    assert over.status_badge_label == "超预算，待审批"
    assert over.draft is not None
    assert over.draft_created is True
    assert over.draft.approval_route == "approval"
    assert over.draft.risk_reasons == (StopReason.BUDGET_CONFLICT.value,)
    assert repo.count() == 2
    assert repo.list_all()[0] == original_draft


def test_missing_sales_stops_with_none_route_and_zero_new_draft() -> None:
    """销量缺失触发 missing_sales 停止，approval_route 为 None，不新建草稿。"""
    service, repo = _create_service()
    raw = _load_white_dict_copy()
    raw["sales"]["net_sales_30d"] = None
    raw["sales"]["listed_on"] = None
    raw["sales"]["daily_sales"] = None
    snap = parse_snapshot_dict(raw)

    res = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="MISSING-SALES-ROUTE", snapshot=snap)
    )
    assert res.calculation.status == CalculationStatus.STOP
    assert res.calculation.stop_reason == StopReason.MISSING_SALES
    assert res.approval_route is None
    assert res.draft is None
    assert res.draft_created is False
    assert repo.count() == 0


def test_zero_replenishment_returns_none_route_and_creates_no_draft() -> None:
    """真实零销量（建议补货 0 件）试算通过，但 approval_route 为 None 且不创建草稿。"""
    service, repo = _create_service()
    raw = _load_white_dict_copy()
    raw["sales"]["net_sales_30d"] = 0
    for row in raw["sales"]["daily_sales"]:
        row["ordered_qty"] = 0
        row["cancelled_qty"] = 0
        row["is_campaign_peak"] = False
        row["is_stockout"] = False
    snap = parse_snapshot_dict(raw)

    res = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="ZERO-SALES-ROUTE", snapshot=snap)
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.suggested_qty == 0
    assert res.calculation.cargo_value_cny == Decimal("0.00")
    assert res.approval_route is None
    assert res.draft is None
    assert res.draft_created is False
    assert repo.count() == 0


def test_positive_qty_with_zero_cargo_value_returns_none_route() -> None:
    """建议量 > 0 但单件成本为 0（货值 0.00）时不得调用分档抛异常，路由保持 None。"""
    service, repo = _create_service()
    snap = _make_memory_snapshot_with_exact_value(
        unit_cost=Decimal("0.00"),
        moq=120,
        carton_qty=12,
    )
    res = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="ZERO-COST-ROUTE", snapshot=snap)
    )
    assert res.calculation.status == CalculationStatus.OK
    assert res.calculation.suggested_qty == 240
    assert res.calculation.cargo_value_cny == Decimal("0.00")
    assert res.approval_route is None
    assert res.draft_created is True
    assert repo.count() == 1


def test_idempotent_replay_keeps_route_consistent_without_duplicate_draft() -> None:
    """重复合法请求幂等命中时，路由保持一致且不重复创建草稿。"""
    service, repo = _create_service()

    first = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REPLAY-ROUTE", snapshot_id="white_tshirt_m")
    )
    second = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="REPLAY-ROUTE", snapshot_id="white_tshirt_m")
    )

    assert first.approval_route == "auto"
    assert second.approval_route == "auto"
    assert first.draft_created is True
    assert second.draft_created is False
    assert second.is_idempotent_replay is True
    assert second.draft == first.draft
    assert repo.count() == 1


def test_idempotency_conflict_returns_none_route_and_preserves_original_draft() -> None:
    """相同请求编号改变参数触发幂等冲突时，approval_route 为 None，原草稿不被覆盖。"""
    service, repo = _create_service()

    first = service.simulate(
        SimulateReplenishmentCommand(idempotency_key="CONFLICT-ROUTE", snapshot_id="white_tshirt_m")
    )
    assert first.approval_route == "auto"
    assert repo.count() == 1
    original_draft = repo.list_all()[0]

    conflict = service.simulate(
        SimulateReplenishmentCommand(
            idempotency_key="CONFLICT-ROUTE",
            snapshot_id="white_tshirt_m",
            safety_days_override=12,
        )
    )
    assert conflict.calculation.status == CalculationStatus.STOP
    assert conflict.calculation.stop_reason == StopReason.IDEMPOTENCY_CONFLICT
    assert conflict.approval_route is None
    assert conflict.draft is None
    assert conflict.draft_created is False
    assert repo.count() == 1
    assert repo.list_all()[0] == original_draft
