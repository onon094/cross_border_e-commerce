"""SC-01 回归测试：防止旧采购草稿跨商品、停算或改预算后被误提交，并校验服务层草稿绑定。"""

from __future__ import annotations

from decimal import Decimal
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
from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    create_purchase_order,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_draft_repository import (
    InMemoryReplenishmentDraftRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_purchase_order_repository import (
    InMemoryPurchaseOrderRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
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
from ecommerce_agent_platform.control_plane.infrastructure.memory_audit_ledger import (
    InMemoryAuditLedger,
)
from ecommerce_agent_platform.infrastructure.erp.mock_writer import (
    MockErpPurchaseOrderWriter,
)
from ecommerce_agent_platform.infrastructure.erp.validator import (
    MockErpPurchaseValidator,
)

APP_PATH = str(Path(__file__).resolve().parents[2] / "streamlit_app.py")


def _build_workflow() -> tuple[
    SupplyChainMvpWorkflowService,
    JsonMockSupplierRepository,
    InMemoryApprovalIntakeService,
    InMemoryAuditLedger,
]:
    snap_repo = JsonFileReplenishmentSnapshotRepository()
    draft_repo = InMemoryReplenishmentDraftRepository()
    repl_svc = ReplenishmentSimulationService(
        draft_repository=draft_repo, snapshot_repository=snap_repo
    )
    sup_repo = JsonMockSupplierRepository()
    po_repo = InMemoryPurchaseOrderRepository()
    cp = InMemoryApprovalIntakeService()
    erp_writer = MockErpPurchaseOrderWriter(
        MockErpPurchaseValidator(sup_repo.erp_supplier_master_ids())
    )
    ledger = InMemoryAuditLedger()
    wf = SupplyChainMvpWorkflowService(
        replenishment_service=repl_svc,
        po_repository=po_repo,
        control_plane=cp,
        erp_writer=erp_writer,
        audit_ledger=ledger,
    )
    return wf, sup_repo, cp, ledger


def _prepare_white_draft(at: AppTest) -> None:
    """默认白色 M 试算并选 SUP-STD-01 生成 REQ-0001 草稿（不提交）。"""
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    radio = at.radio(key="sc_supplier_radio_store-A_T恤_白_M")
    std_opt = next(o for o in radio.options if o.startswith("SUP-STD-01"))
    radio.set_value(std_opt).run()
    at.button(key="sc_build_po_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_current_po"] is not None
    assert at.session_state["sc_current_po"].idempotency_key == "REQ-0001"
    assert at.session_state["sc_current_po"].sku_key == "store-A_T恤_白_M"


@pytest.mark.parametrize("change", ["red", "missing", "budget"])
def test_sc01_ui_blocks_stale_draft_submit_after_switch_stop_or_budget_change(
    change: str,
) -> None:
    """SC-01 三种复现场景：切红色、切缺销量、改预算 4799 后旧草稿失效且禁止误提交。"""
    at = AppTest.from_file(APP_PATH, default_timeout=30).run()
    _prepare_white_draft(at)

    if change == "red":
        at.button(key="sc_product_btn_red").click().run()
    elif change == "missing":
        at.button(key="sc_scenario_btn_missing_sales").click().run()
    elif change == "budget":
        at.number_input(key="sc_budget_cny").set_value(4799.0).run()

    # 变更后尚未重新试算，提交按钮必须立即禁用且活动草稿已清空。
    assert at.session_state["sc_current_po"] is None
    assert at.button(key="sc_submit_approval_btn").disabled is True

    # 重新执行试算后（REQ-0002），仍不得提交旧的 REQ-0001 白色草稿。
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    new_res = at.session_state["sc_last_result"]
    assert new_res.idempotency_key == "REQ-0002"
    if change == "missing":
        assert new_res.calculation.status is CalculationStatus.STOP
    assert at.session_state["sc_current_po"] is None
    assert at.button(key="sc_submit_approval_btn").disabled is True

    # 控制面不得产生任何审批单，审计账本也不得出现 po_submitted。
    assert at.session_state["sc_current_approval_id"] is None
    assert at.session_state["sc_control_plane"].approval_record_count() == 0
    assert not any(
        e.action_type == "po_submitted"
        for e in at.session_state["sc_audit_ledger"].list_all()
    )

    # 原草稿必须仍保存在历史草稿字典中，未丢失。
    saved = at.session_state["sc_po_drafts_by_key"]
    assert "REQ-0001" in saved
    assert saved["REQ-0001"]["purchase_order"].sku_key == "store-A_T恤_白_M"
    assert saved["REQ-0001"]["budget_cny"] == Decimal("10000.00")


def test_sc01_ui_explicit_restore_submits_under_original_request_and_budget() -> None:
    """SC-01 恢复路径：切换后仍可显式按原请求 REQ-0001 恢复草稿，且送审/审计完全一致。"""
    at = AppTest.from_file(APP_PATH, default_timeout=30).run()
    _prepare_white_draft(at)

    at.button(key="sc_product_btn_red").click().run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert at.session_state["sc_current_po"] is None

    # 显式选择并恢复原请求 REQ-0001
    restore_radio = at.radio(key="sc_restore_draft_radio")
    restore_radio.set_value("REQ-0001").run()
    at.button(key="sc_restore_po_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_current_po"].idempotency_key == "REQ-0001"
    assert at.session_state["sc_current_po_budget"] == Decimal("10000.00")
    assert at.session_state["sc_last_result"].idempotency_key == "REQ-0001"
    assert at.button(key="sc_submit_approval_btn").disabled is False

    at.button(key="sc_submit_approval_btn").click().run()
    assert not at.exception
    apr_id = at.session_state["sc_current_approval_id"]
    rec = at.session_state["sc_control_plane"].get_approval_record(apr_id)
    assert rec is not None
    assert rec.idempotency_key == "REQ-0001"
    assert rec.purchase_order.sku_key == "store-A_T恤_白_M"
    assert rec.purchase_order.qty == 240
    assert rec.budget_cny == Decimal("10000.00")

    submitted_entries = [
        e
        for e in at.session_state["sc_audit_ledger"].list_all()
        if e.action_type == "po_submitted"
    ]
    assert len(submitted_entries) == 1
    assert submitted_entries[0].run_id == "REQ-0001"
    assert submitted_entries[0].idempotency_key == "REQ-0001"
    assert submitted_entries[0].budget_cny == "10000.00"


def test_sc01_service_rejects_mismatched_budget_run_id_sku_supplier_qty_and_preserves_replay() -> None:
    """SC-01 服务层：submit_purchase_order 强制校验与原草稿完全一致，合法重放仍可用。"""
    wf, sup_repo, cp, ledger = _build_workflow()
    sim = wf.run_replenishment(
        "T",
        SimulateReplenishmentCommand(
            idempotency_key="T",
            snapshot_id="white_tshirt_m",
            budget_cny_override=Decimal("4799.00"),
        ),
    )
    sup = next(s for s in sup_repo.list_by_sku("store-A_T恤_白_M") if s.supplier_id == "SUP-STD-01")
    draft_res = wf.build_purchase_order_draft("T", sim, sup)
    assert draft_res.status == "ok" and draft_res.purchase_order is not None
    po = draft_res.purchase_order

    # 1. 预算错配（probe.py 复现场景：草稿 4799，提交传 4800）
    bad_budget = wf.submit_purchase_order("T", po, budget_cny=Decimal("4800.00"))
    assert bad_budget.status == "stop"
    assert bad_budget.intake_status is PolicyIntakeStatus.CONFLICT
    assert bad_budget.approval_id is None
    assert cp.approval_record_count() == 0

    # 2. run_id 错配（防止账本把 REQ-0001 的单记到 REQ-0002）
    bad_run = wf.submit_purchase_order("REQ-OTHER", po, budget_cny=Decimal("4799.00"))
    assert bad_run.status == "stop"
    assert bad_run.approval_id is None
    assert cp.approval_record_count() == 0

    # 3. 篡改 SKU / 供应商 / 数量 / 单价
    for mutated in [
        create_purchase_order("TEE-RD-S", po.supplier_id, po.qty, po.unit_price_cny, po.idempotency_key),
        create_purchase_order(po.sku_key, "SUP-FAST-02", po.qty, po.unit_price_cny, po.idempotency_key),
        create_purchase_order(po.sku_key, po.supplier_id, po.qty + 12, po.unit_price_cny, po.idempotency_key),
        create_purchase_order(po.sku_key, po.supplier_id, po.qty, Decimal("21.00"), po.idempotency_key),
    ]:
        res = wf.submit_purchase_order("T", mutated, budget_cny=Decimal("4799.00"))
        assert res.status == "stop"
        assert res.approval_id is None
        assert cp.approval_record_count() == 0

    # 拒绝错配的审计全部归属原 run_id="T"
    mismatch_entries = [e for e in ledger.list_all() if e.action_type == "po_submit_context_mismatch"]
    assert len(mismatch_entries) == 6
    assert all(e.run_id == "T" and e.budget_cny == "4799.00" for e in mismatch_entries)

    # 4. 合法原参数提交与重放均正常
    ok_sub = wf.submit_purchase_order("T", po, budget_cny=Decimal("4799.00"))
    assert ok_sub.status == "ok" and ok_sub.approval_id == "SIM-APR-0001"
    assert ok_sub.record_state is ApprovalState.PENDING
    assert ok_sub.reused is False

    wf.decide_approval_step("T", ok_sub.approval_id, ApprovalAction.REJECT, actor_role="purchase_manager", authorized=True)
    replay = wf.submit_purchase_order("T", po, budget_cny=Decimal("4799.00"))
    assert replay.status == "ok" and replay.reused is True
    assert replay.record_state is ApprovalState.REJECTED
    assert replay.intake_status is PolicyIntakeStatus.REJECTED

    # 5. 提交后禁止再用同一幂等键覆写绑定草稿
    sup_fast = next(s for s in sup_repo.list_by_sku("store-A_T恤_白_M") if s.supplier_id == "SUP-FAST-02")
    rebuild = wf.build_purchase_order_draft("T", sim, sup_fast)
    assert rebuild.status == "stop"
