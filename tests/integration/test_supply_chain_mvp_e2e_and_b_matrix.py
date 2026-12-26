"""供应链 Agent MVP 端到端闭环与 B-01～B-26 集中验收测试（纯离线模拟）。"""

from __future__ import annotations

import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from ecommerce_agent_platform.context.supply_chain.application.mvp_workflow.service import (
    SupplyChainMvpWorkflowService,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.service import (
    ReplenishmentSimulationService,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.approval_routing import (
    ApprovalRoute,
)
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
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_draft_repository import (
    InMemoryReplenishmentDraftRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_purchase_order_repository import (
    InMemoryPurchaseOrderRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
    default_demo_snapshot_path,
    parse_snapshot_dict,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_supplier_repository import (
    JsonMockSupplierRepository,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (
    InMemoryApprovalIntakeService,
    PolicyIntakeStatus,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
)
from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import (
    AutonomyMode,
    PolicyDecisionKind,
)
from ecommerce_agent_platform.control_plane.infrastructure.memory_audit_ledger import (
    InMemoryAuditLedger,
)
from ecommerce_agent_platform.infrastructure.erp.mock_writer import (
    MockErpPurchaseOrderWriter,
    MockErpWriteStatus,
)
from ecommerce_agent_platform.infrastructure.erp.validator import (
    MockErpPurchaseValidator,
)

APP_PATH = str(Path(__file__).resolve().parents[2] / "streamlit_app.py")


def _build_workflow() -> tuple[SupplyChainMvpWorkflowService, JsonMockSupplierRepository, InMemoryReplenishmentDraftRepository]:
    snap_repo = JsonFileReplenishmentSnapshotRepository()
    draft_repo = InMemoryReplenishmentDraftRepository()
    repl_svc = ReplenishmentSimulationService(draft_repository=draft_repo, snapshot_repository=snap_repo)
    sup_repo = JsonMockSupplierRepository()
    po_repo = InMemoryPurchaseOrderRepository()
    cp = InMemoryApprovalIntakeService()
    erp_writer = MockErpPurchaseOrderWriter(MockErpPurchaseValidator(sup_repo.erp_supplier_master_ids()))
    ledger = InMemoryAuditLedger()
    wf = SupplyChainMvpWorkflowService(
        replenishment_service=repl_svc,
        po_repository=po_repo,
        control_plane=cp,
        erp_writer=erp_writer,
        audit_ledger=ledger,
    )
    return wf, sup_repo, draft_repo


def _daily_series(
    end_date: date,
    count: int,
    qty_fn,
    *,
    cancelled_fn=None,
    peak_set: set[date] | None = None,
    stockout_set: set[date] | None = None,
) -> tuple[DailySalesRecord, ...]:
    start = end_date - timedelta(days=count - 1)
    rows: list[DailySalesRecord] = []
    for i in range(count):
        d = start + timedelta(days=i)
        rows.append(
            DailySalesRecord(
                date=d,
                ordered_qty=qty_fn(i, d),
                cancelled_qty=cancelled_fn(i, d) if cancelled_fn else 0,
                is_campaign_peak=bool(peak_set and d in peak_set),
                is_stockout=bool(stockout_set and d in stockout_set),
            )
        )
    return tuple(rows)


def _make_custom_snapshot(
    *,
    sku_key: str = "SKU-B",
    store_id: str = "store-A",
    warehouse_id: str = "US-FBA-01",
    as_of: date = date(2026, 9, 16),
    listed_on: date | None = date(2026, 1, 1),
    daily_sales: tuple[DailySalesRecord, ...] | None = None,
    on_hand: int = 20,
    fba: int = 10,
    shipments: tuple[InTransitShipment, ...] = (),
    lead_time_days: int = 21,
    safety_days: int = 7,
    moq: int = 120,
    carton_qty: int = 12,
    unit_cost: str = "20.00",
    budget: str = "10000.00",
) -> SkuReplenishmentSnapshot:
    if daily_sales is None:
        daily_sales = _daily_series(as_of, 30, lambda i, d: 10)
    return SkuReplenishmentSnapshot(
        snapshot_id="custom_b",
        sku_key=sku_key,
        product_name="测试商品",
        store_id=store_id,
        warehouse_id=warehouse_id,
        as_of=as_of,
        sales=SalesSnapshot(sku_key=sku_key, net_sales_30d=300, window_days=30, listed_on=listed_on, daily_sales=daily_sales),
        inventory=InventorySnapshot(sku_key=sku_key, store_id=store_id, warehouse_id=warehouse_id, on_hand_available=on_hand, fba_available=fba),
        in_transit_shipments=shipments,
        rule=ReplenishmentRule(
            lead_time_days=lead_time_days,
            safety_days=safety_days,
            moq=moq,
            carton_qty=carton_qty,
            unit_cost_cny=Decimal(unit_cost),
            budget_cny=Decimal(budget),
        ),
    )


def _load_white_dict() -> dict:
    return copy.deepcopy(json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))["snapshots"][0])


def test_b01_b02_golden_cases() -> None:
    wf, _, _ = _build_workflow()
    r_white = wf.run_replenishment("B01", SimulateReplenishmentCommand(idempotency_key="B01", snapshot_id="white_tshirt_m"))
    cw = r_white.calculation
    assert cw.status is CalculationStatus.OK and cw.effective_in_transit == 20 and cw.net_gap == 230
    assert cw.suggested_cartons == 20 and cw.suggested_qty == 240 and cw.cargo_value_cny == Decimal("4800.00")

    r_red = wf.run_replenishment("B02", SimulateReplenishmentCommand(idempotency_key="B02", snapshot_id="red_tshirt_s"))
    cr = r_red.calculation
    assert cr.status is CalculationStatus.OK and cr.net_gap == 51 and cr.suggested_cartons == 3
    assert cr.suggested_qty == 72 and cr.cargo_value_cny == Decimal("2808.00")


def test_b03_b04_b05_b06_b21_in_transit_four_tuple_isolation() -> None:
    # B-03 & B-06：同货件号不同商品各自计入本商品，不冲突
    f_w = InTransitShipment("F01", "SKU-B", 20, "confirmed", date(2026, 9, 20), "store-A", "US-FBA-01", estimated_arrival_date=date(2026, 9, 20))
    f_r = InTransitShipment("F01", "TEE-RD-S", 20, "confirmed", date(2026, 9, 20), "store-A", "US-FBA-01", estimated_arrival_date=date(2026, 9, 20))
    res_b03 = calculate_replenishment(_make_custom_snapshot(shipments=(f_w, f_r)))
    assert res_b03.status is CalculationStatus.OK and res_b03.effective_in_transit == 20

    # B-04：完全重复只计一次
    res_b04 = calculate_replenishment(_make_custom_snapshot(shipments=(f_w, f_w)))
    assert res_b04.status is CalculationStatus.OK and res_b04.effective_in_transit == 20

    # B-05：同组合键数量不同 -> in_transit_conflict 停止
    f_w_diff = replace(f_w, quantity=30)
    res_b05 = calculate_replenishment(_make_custom_snapshot(shipments=(f_w, f_w_diff)))
    assert res_b05.status is CalculationStatus.STOP and res_b05.stop_reason is StopReason.IN_TRANSIT_CONFLICT

    # B-21：跨店跨仓不冲突；缺 store_id/warehouse_id 受控停止
    f_other_store = replace(f_w, store_id="store-B", quantity=99)
    f_other_wh = replace(f_w, warehouse_id="EU-FBA-01", quantity=88)
    res_b21_ok = calculate_replenishment(_make_custom_snapshot(shipments=(f_w, f_other_store, f_other_wh)))
    assert res_b21_ok.status is CalculationStatus.OK and res_b21_ok.effective_in_transit == 20

    f_missing_store = replace(f_w, store_id=None)
    res_b21_stop = calculate_replenishment(_make_custom_snapshot(shipments=(f_missing_store,)))
    assert res_b21_stop.status is CalculationStatus.STOP and res_b21_stop.stop_reason is StopReason.INVALID_IN_TRANSIT


def test_b07_b08_b09_b20_dual_dates() -> None:
    target = date(2026, 10, 7)  # 2026-09-16 + 21
    # B-07：到达日 == 目标日 -> 计入
    s_eq = InTransitShipment("F01", "SKU-B", 20, "confirmed", target, "store-A", "US-FBA-01", estimated_arrival_date=target)
    assert calculate_replenishment(_make_custom_snapshot(shipments=(s_eq,))).effective_in_transit == 20
    # B-08：到达日晚 1 天 -> 排除
    s_late = replace(s_eq, estimated_arrival_date=target + timedelta(days=1))
    assert calculate_replenishment(_make_custom_snapshot(shipments=(s_late,))).effective_in_transit == 0
    # B-09：到达日缺失或非法 -> 受控停止
    s_none = replace(s_eq, estimated_arrival_date=None)
    s_bad = replace(s_eq, estimated_arrival_date="2026-02-30")
    assert calculate_replenishment(_make_custom_snapshot(shipments=(s_none,))).status is CalculationStatus.STOP
    assert calculate_replenishment(_make_custom_snapshot(shipments=(s_bad,))).status is CalculationStatus.STOP
    # B-20：到达日早于目标日，可售日晚于目标日 -> 仍按到达日计入
    s_div = InTransitShipment("F01", "SKU-B", 20, "confirmed", target + timedelta(days=10), "store-A", "US-FBA-01", estimated_arrival_date=target - timedelta(days=5))
    r_div = calculate_replenishment(_make_custom_snapshot(shipments=(s_div,)))
    assert r_div.status is CalculationStatus.OK and r_div.effective_in_transit == 20


def test_b10_b11_b12_b16_b22_b23_b24_natural_sales_windows() -> None:
    as_of = date(2026, 9, 16)
    # B-10：90 天完整序列（前 30 天 3、中 30 天 6、近 30 天 12）→ 选 90 天日均 7
    rows_90 = _daily_series(as_of, 90, lambda i, d: 3 if i < 30 else (6 if i < 60 else 12))
    r10 = calculate_replenishment(_make_custom_snapshot(daily_sales=rows_90, listed_on=date(2026, 1, 1)))
    assert r10.sales_window_days == 90 and r10.daily_avg_sales == Fraction(7, 1)

    # B-11：混合取消/活动/缺货（保留部分取消净销与有效日）
    rows_b11 = (
        DailySalesRecord(date=date(2026, 9, 10), ordered_qty=10, cancelled_qty=2, is_campaign_peak=False, is_stockout=False),
        DailySalesRecord(date=date(2026, 9, 11), ordered_qty=5, cancelled_qty=5, is_campaign_peak=False, is_stockout=False),
        DailySalesRecord(date=date(2026, 9, 12), ordered_qty=50, cancelled_qty=0, is_campaign_peak=True, is_stockout=False),
        DailySalesRecord(date=date(2026, 9, 13), ordered_qty=0, cancelled_qty=0, is_campaign_peak=False, is_stockout=True),
        DailySalesRecord(date=date(2026, 9, 14), ordered_qty=0, cancelled_qty=0, is_campaign_peak=False, is_stockout=False),
        DailySalesRecord(date=date(2026, 9, 15), ordered_qty=3, cancelled_qty=0, is_campaign_peak=False, is_stockout=False),
        DailySalesRecord(date=date(2026, 9, 16), ordered_qty=0, cancelled_qty=0, is_campaign_peak=True, is_stockout=True),
    )
    r11 = calculate_replenishment(_make_custom_snapshot(daily_sales=rows_b11, listed_on=date(2026, 1, 1)))
    assert r11.sales_valid_net_sales == 11 and r11.sales_valid_days == 3 and r11.daily_avg_sales == Fraction(11, 3)

    # B-12：销量缺失 -> missing_sales
    r12 = calculate_replenishment(_make_custom_snapshot(daily_sales=None, listed_on=None).model_copy() if False else replace(_make_custom_snapshot(), sales=SalesSnapshot("SKU-B", None, 30, None, None)))
    assert r12.status is CalculationStatus.STOP and r12.stop_reason is StopReason.MISSING_SALES

    # B-16：字符串数字在读取层转整数后正常计算；直接传领域层报错
    raw = _load_white_dict()
    raw["sales"]["daily_sales"][0]["ordered_qty"] = "10"
    parsed_snap = parse_snapshot_dict(raw)
    assert calculate_replenishment(parsed_snap).suggested_qty == 240
    with pytest.raises(ValueError):
        DailySalesRecord(date=date(2026, 9, 16), ordered_qty="10", cancelled_qty=0, is_campaign_peak=False, is_stockout=False)  # type: ignore[arg-type]

    # B-22：30 天含 3 天活动日（净销 300 / 27）
    peaks = {as_of - timedelta(days=i) for i in range(3)}
    rows_22 = _daily_series(
        as_of,
        30,
        lambda i, d: 50 if d in peaks else (12 if i < 3 else 11),
        peak_set=peaks,
    )
    r22 = calculate_replenishment(_make_custom_snapshot(daily_sales=rows_22, listed_on=date(2026, 1, 1)))
    assert r22.sales_valid_net_sales == 300 and r22.sales_valid_days == 27 and r22.daily_avg_sales == Fraction(300, 27)

    # B-23：新品不足 7 天（5 天每天 2 件）兜底
    rows_5 = _daily_series(as_of, 5, lambda i, d: 2)
    r23 = calculate_replenishment(_make_custom_snapshot(daily_sales=rows_5, listed_on=as_of - timedelta(days=4)))
    assert r23.status is CalculationStatus.OK and r23.sales_is_new_product_fallback is True and r23.daily_avg_sales == Fraction(2, 1)

    # B-24：全缺货无有效销售天数 -> 受控停止，不除零
    all_out = {as_of - timedelta(days=i) for i in range(7)}
    rows_24 = _daily_series(as_of, 7, lambda i, d: 0, stockout_set=all_out)
    r24 = calculate_replenishment(_make_custom_snapshot(daily_sales=rows_24, listed_on=as_of - timedelta(days=6)))
    assert r24.status is CalculationStatus.STOP and r24.stop_reason is StopReason.MISSING_SALES


def test_b13_b14_b15_b17_b18_b19_budget_escalation_and_idempotency() -> None:
    wf, _, draft_repo = _build_workflow()

    # B-13 & B-17：白色预算 4799（货值 4800）→ 不减量、超支 1 元、强制 approval、建风险草稿
    r13 = wf.run_replenishment(
        "RUN-4799",
        SimulateReplenishmentCommand(idempotency_key="REQ-4799", snapshot_id="white_tshirt_m", budget_cny_override=Decimal("4799.00")),
    )
    assert r13.calculation.status is CalculationStatus.OK
    assert r13.calculation.suggested_qty == 240
    assert r13.calculation.cargo_value_cny == Decimal("4800.00")
    assert r13.over_budget_amount_cny == Decimal("1.00")
    assert r13.risk_reasons == ("budget_conflict",)
    assert r13.approval_route is ApprovalRoute.APPROVAL
    assert r13.status_badge_label == "超预算，待审批"
    assert r13.draft_created is True

    # 双向预算变更同键冲突（4799 -> 4800）
    r_bidir_1 = wf.run_replenishment(
        "RUN-4799",
        SimulateReplenishmentCommand(idempotency_key="REQ-4799", snapshot_id="white_tshirt_m", budget_cny_override=Decimal("4800.00")),
    )
    assert r_bidir_1.calculation.status is CalculationStatus.STOP
    assert r_bidir_1.calculation.stop_reason is StopReason.IDEMPOTENCY_CONFLICT

    # B-14：新请求预算 4800 → 正常 auto
    r14 = wf.run_replenishment(
        "RUN-4800",
        SimulateReplenishmentCommand(idempotency_key="REQ-4800", snapshot_id="white_tshirt_m", budget_cny_override=Decimal("4800.00")),
    )
    assert r14.calculation.status is CalculationStatus.OK
    assert r14.calculation.is_over_budget is False
    assert r14.approval_route is ApprovalRoute.AUTO

    # 双向预算变更同键冲突（4800 -> 4799）
    r_bidir_2 = wf.run_replenishment(
        "RUN-4800",
        SimulateReplenishmentCommand(idempotency_key="REQ-4800", snapshot_id="white_tshirt_m", budget_cny_override=Decimal("4799.00")),
    )
    assert r_bidir_2.calculation.status is CalculationStatus.STOP
    assert r_bidir_2.calculation.stop_reason is StopReason.IDEMPOTENCY_CONFLICT

    # B-15：同键改数量 → idempotency_conflict
    r15 = wf.run_replenishment(
        "RUN-4800",
        SimulateReplenishmentCommand(idempotency_key="REQ-4800", snapshot_id="white_tshirt_m", lead_time_days_override=25, budget_cny_override=Decimal("4800.00")),
    )
    assert r15.calculation.status is CalculationStatus.STOP
    assert r15.calculation.stop_reason is StopReason.IDEMPOTENCY_CONFLICT
    assert draft_repo.count() == 2

    # B-18：60 万对 50 万 → multi_approval 不降级
    big_snap = _make_custom_snapshot(on_hand=0, fba=0, moq=30000, carton_qty=100, unit_cost="20.00", budget="500000.00")
    r18 = wf.run_replenishment("RUN-BIG", SimulateReplenishmentCommand(idempotency_key="REQ-BIG", snapshot=big_snap))
    assert r18.calculation.cargo_value_cny == Decimal("600000.00")
    assert r18.over_budget_amount_cny == Decimal("100000.00")
    assert r18.approval_route is ApprovalRoute.MULTI_APPROVAL

    # B-19：负库存与超预算同时出现 → 硬停止优先，不建草稿
    neg_snap = _make_custom_snapshot(on_hand=-5, budget="1.00")
    before_count = draft_repo.count()
    r19 = wf.run_replenishment("RUN-NEG", SimulateReplenishmentCommand(idempotency_key="REQ-NEG", snapshot=neg_snap))
    assert r19.calculation.status is CalculationStatus.STOP
    assert r19.calculation.stop_reason is StopReason.NEGATIVE_INVENTORY
    assert r19.approval_route is None
    assert draft_repo.count() == before_count


def test_b25_b26_and_full_end_to_end_workflow_with_audit_and_erp_master() -> None:
    wf, sup_repo, _ = _build_workflow()
    suppliers = sup_repo.list_by_sku("store-A_T恤_白_M")
    sup_map = {s.supplier_id: s for s in suppliers}

    # --- 场景 1：超预算 4799 -> 缺供应商拦 -> 合规选商 -> 并发提交仅1审批 -> 批准 -> 执行ERP -> 重放复用同PO ---
    r_sim = wf.run_replenishment(
        "E2E-OK",
        SimulateReplenishmentCommand(idempotency_key="E2E-OK", snapshot_id="white_tshirt_m", budget_cny_override=Decimal("4799.00")),
    )
    eval_sum = wf.evaluate_suppliers("E2E-OK", "store-A_T恤_白_M", suppliers)
    assert "SUP-BAD-04" in [s.supplier_id for s, _ in eval_sum.rejected_candidates]

    missing_sup = wf.build_purchase_order_draft("E2E-OK", r_sim, None)
    assert missing_sup.status == "pending_verification"

    blocked_sup = wf.build_purchase_order_draft("E2E-OK", r_sim, sup_map["SUP-BAD-04"])
    assert blocked_sup.status == "stop"

    po_res = wf.build_purchase_order_draft("E2E-OK", r_sim, sup_map["SUP-STD-01"])
    assert po_res.status == "ok" and po_res.purchase_order is not None
    assert po_res.over_budget is True and po_res.over_budget_amount_cny == Decimal("1.00")

    # B-25：并发提交同一超预算 PO → 只建 1 份审批
    barrier = threading.Barrier(8)

    def _submit(_: int):
        barrier.wait()
        return wf.submit_purchase_order("E2E-OK", po_res.purchase_order, budget_cny=Decimal("4799.00"))

    with ThreadPoolExecutor(max_workers=8) as pool:
        sub_results = list(pool.map(_submit, range(8)))
    apr_ids = {s.approval_id for s in sub_results}
    assert len(apr_ids) == 1
    apr_id = next(iter(apr_ids))
    assert apr_id is not None
    assert sum(1 for s in sub_results if not s.reused) == 1

    # 未批准禁止执行
    pre_erp = wf.execute_mock_erp("E2E-OK", apr_id)
    assert pre_erp.status == "stop"

    # 批准 -> 执行模拟 ERP -> 重复执行复用同一 SIM-PO-0001
    appr = wf.decide_approval_step("E2E-OK", apr_id, ApprovalAction.APPROVE, actor_role="purchase_manager", authorized=True)
    assert appr.status == "ok" and appr.approval_record is not None and appr.approval_record.state is ApprovalState.APPROVED

    erp1 = wf.execute_mock_erp("E2E-OK", apr_id)
    assert erp1.status == "ok" and erp1.erp_receipt is not None and erp1.erp_receipt.po_id == "SIM-PO-0001" and not erp1.erp_receipt.reused

    erp2 = wf.execute_mock_erp("E2E-OK", apr_id)
    assert erp2.status == "ok" and erp2.erp_receipt is not None and erp2.erp_receipt.po_id == "SIM-PO-0001" and erp2.erp_receipt.reused

    trail_ok = wf.get_audit_trail("E2E-OK")
    actions = [e.action_type for e in trail_ok]
    assert "replenishment_simulated" in actions
    assert "po_draft_created" in actions
    assert "po_submitted" in actions
    assert "approval_approved" in actions
    assert "erp_write_confirmed" in actions
    assert "erp_write_replayed" in actions
    assert all(e.is_mock for e in trail_ok)

    # --- 场景 2（B-26）：驳回后重放显示真实状态 REJECTED，且禁止执行采购 ---
    r_rej = wf.run_replenishment(
        "E2E-REJ",
        SimulateReplenishmentCommand(idempotency_key="E2E-REJ", snapshot_id="white_tshirt_m", budget_cny_override=Decimal("4799.00")),
    )
    po_rej = wf.build_purchase_order_draft("E2E-REJ", r_rej, sup_map["SUP-STD-01"]).purchase_order
    sub_rej = wf.submit_purchase_order("E2E-REJ", po_rej, budget_cny=Decimal("4799.00"))
    assert sub_rej.approval_id is not None
    dec_rej = wf.decide_approval_step("E2E-REJ", sub_rej.approval_id, ApprovalAction.REJECT, actor_role="purchase_manager", authorized=True)
    assert dec_rej.status == "ok" and dec_rej.approval_record is not None and dec_rej.approval_record.state is ApprovalState.REJECTED

    replay_rej = wf.submit_purchase_order("E2E-REJ", po_rej, budget_cny=Decimal("4799.00"))
    assert replay_rej.reused is True
    assert replay_rej.intake_status is PolicyIntakeStatus.REJECTED
    assert replay_rej.record_state is ApprovalState.REJECTED

    erp_rej = wf.execute_mock_erp("E2E-REJ", sub_rej.approval_id)
    assert erp_rej.status == "stop"

    # --- 场景 3：合规但 ERP 未建档供应商被权威校验拦截 ---
    r_noerp = wf.run_replenishment(
        "E2E-NOERP",
        SimulateReplenishmentCommand(idempotency_key="E2E-NOERP", snapshot_id="white_tshirt_m", budget_cny_override=Decimal("10000.00")),
    )
    po_noerp = wf.build_purchase_order_draft("E2E-NOERP", r_noerp, sup_map["SUP-NOERP-05"]).purchase_order
    sub_noerp = wf.submit_purchase_order("E2E-NOERP", po_noerp, budget_cny=Decimal("10000.00"))
    assert sub_noerp.approval_id is not None
    wf.decide_approval_step("E2E-NOERP", sub_noerp.approval_id, ApprovalAction.APPROVE, actor_role="purchase_manager", authorized=True)
    erp_noerp = wf.execute_mock_erp("E2E-NOERP", sub_noerp.approval_id)
    assert erp_noerp.status == "stop" and erp_noerp.erp_receipt is not None and erp_noerp.erp_receipt.status is MockErpWriteStatus.REJECTED

    # --- 场景 4：付款始终 deny ---
    pay_dec = wf.attempt_payment("E2E-OK", amount_cny="4800.00", object_ref="store-A_T恤_白_M", idempotency_key="PAY-E2E")
    assert pay_dec.decision is PolicyDecisionKind.DENY


def test_streamlit_mvp_end_to_end_demo_flow_and_audit_persistence() -> None:
    """用无头 AppTest 完整跑通周二现场验收脚本。"""
    at = AppTest.from_file(APP_PATH, default_timeout=20).run()
    assert not at.exception
    assert len(at.selectbox) == 0

    # 1. 白色 M，预算 4799 -> 超预算，待审批（超支 1 元，240 件，4800 元）
    at.number_input(key="sc_budget_cny").set_value(4799.0).run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    warn_text = "\n".join(str(w.value) for w in at.warning)
    assert "超预算，待审批" in warn_text and "超支 1.00 元" in warn_text

    # 2. 未选供应商 -> 提示补齐，不虚构供应商
    at.button(key="sc_build_po_btn").click().run()
    assert not at.exception
    assert any("尚未选择供应商" in str(w.value) for w in at.warning)
    assert at.session_state["sc_current_po"] is None

    # 3. 选 SUP-STD-01 -> 生成采购草稿 -> 提交模拟审批 -> 越权跳级拦截 -> 批准 -> 执行模拟 ERP -> 重复执行复用
    radio = at.radio(key="sc_supplier_radio_store-A_T恤_白_M")
    std_opt = next(o for o in radio.options if o.startswith("SUP-STD-01"))
    radio.set_value(std_opt).run()
    at.button(key="sc_build_po_btn").click().run()
    assert at.session_state["sc_current_po"] is not None

    at.button(key="sc_submit_approval_btn").click().run()
    apr_id = at.session_state["sc_current_approval_id"]
    assert apr_id == "SIM-APR-0001"

    at.button(key="sc_skip_approve_btn").click().run()
    assert any("越权跳级" in str(e.value) for e in at.error)

    at.button(key="sc_approve_step_btn").click().run()
    at.button(key="sc_execute_erp_btn").click().run()
    receipt1 = at.session_state["sc_last_erp_receipt"]
    assert receipt1 is not None and receipt1.po_id == "SIM-PO-0001" and receipt1.reused is False

    at.button(key="sc_execute_erp_btn").click().run()
    receipt2 = at.session_state["sc_last_erp_receipt"]
    assert receipt2 is not None and receipt2.po_id == "SIM-PO-0001" and receipt2.reused is True

    # 4. 演示付款始终 deny
    at.button(key="sc_attempt_payment_btn").click().run()
    assert any("deny" in str(e.value) for e in at.error)

    # 5. 会话重跑不丢审计账本，且记录涵盖试算到 PO 回执
    at.run()
    ledger = at.session_state["sc_audit_ledger"]
    actions = [e.action_type for e in ledger.list_all()]
    assert "replenishment_simulated" in actions
    assert "po_draft_created" in actions
    assert "po_submitted" in actions
    assert "approval_action_rejected" in actions
    assert "approval_approved" in actions
    assert "erp_write_confirmed" in actions
    assert "erp_write_replayed" in actions
    assert "payment_denied" in actions

    # 6. 切换红色 T 恤 & 缺销量场景验证不破坏原账本且不新增脏草稿
    draft_count_before = at.session_state["sc_draft_repo"].count()
    at.button(key="sc_product_btn_red").click().run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert at.session_state["sc_last_result"].calculation.suggested_qty == 72
    assert at.session_state["sc_last_result"].calculation.cargo_value_cny == Decimal("2808.00")
    assert at.session_state["sc_draft_repo"].count() == draft_count_before + 1

    at.button(key="sc_product_btn_white").click().run()
    at.button(key="sc_scenario_btn_missing_sales").click().run()
    draft_count_mid = at.session_state["sc_draft_repo"].count()
    at.button(key="sc_run_simulation_btn").click().run()
    assert at.session_state["sc_last_result"].calculation.stop_reason is StopReason.MISSING_SALES
    assert at.session_state["sc_draft_repo"].count() == draft_count_mid
