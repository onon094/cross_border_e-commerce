"""控制面策略判定、多级审批、操作审计账本及模拟 ERP 写入单元测试（FR-028/030/031/032/033）。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    create_purchase_order,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.approval_routing import (
    ApprovalRoute,
    determine_effective_approval_route,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (
    InMemoryApprovalIntakeService,
    PolicyIntakeStatus,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
    InvalidApprovalTransitionError,
    UnauthorizedApprovalActionError,
)
from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import (
    MULTI_APPROVAL_ROLES,
    POLICY_VERSION,
    SINGLE_APPROVAL_ROLES,
    ActionIntent,
    ActionType,
    AutonomyMode,
    PolicyDecisionKind,
    RiskLevel,
    assess_risk_level,
    evaluate_policy,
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


@pytest.mark.parametrize(
    ("amount", "over_budget", "expected_risk"),
    [
        ("2808.00", False, RiskLevel.LOW),
        ("4800.00", False, RiskLevel.LOW),
        ("4800.00", True, RiskLevel.MEDIUM),  # D-2026-1226-01：小额超预算升级
        ("9999.99", False, RiskLevel.LOW),
        ("10000.00", False, RiskLevel.MEDIUM),
        ("500000.00", False, RiskLevel.MEDIUM),
        ("500000.01", False, RiskLevel.HIGH),
        ("600000.00", True, RiskLevel.HIGH),  # 高风险不降级
    ],
)
def test_assess_risk_level_brackets_and_over_budget(
    amount: str, over_budget: bool, expected_risk: RiskLevel
) -> None:
    assert (
        assess_risk_level(
            Decimal(amount),
            action_type=ActionType.PURCHASE_ORDER,
            over_budget=over_budget,
        )
        is expected_risk
    )


def test_determine_effective_approval_route_rules() -> None:
    assert determine_effective_approval_route("4800.00", over_budget=False) is ApprovalRoute.AUTO
    assert determine_effective_approval_route("4800.00", over_budget=True) is ApprovalRoute.APPROVAL
    assert determine_effective_approval_route("10000.00", over_budget=True) is ApprovalRoute.APPROVAL
    assert (
        determine_effective_approval_route("600000.00", over_budget=True)
        is ApprovalRoute.MULTI_APPROVAL
    )
    with pytest.raises(ValueError):
        determine_effective_approval_route("4800.00", over_budget="yes")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("mode", "amount", "over_budget", "expected_decision", "expected_roles"),
    [
        (AutonomyMode.ASSIST, "4800.00", False, PolicyDecisionKind.DENY, ()),
        (AutonomyMode.ASSIST, "50000.00", False, PolicyDecisionKind.DENY, ()),
        (AutonomyMode.ASSIST, "600000.00", False, PolicyDecisionKind.DENY, ()),
        (AutonomyMode.SEMI_AUTO, "4800.00", False, PolicyDecisionKind.APPROVAL, SINGLE_APPROVAL_ROLES),
        (AutonomyMode.SEMI_AUTO, "50000.00", False, PolicyDecisionKind.APPROVAL, SINGLE_APPROVAL_ROLES),
        (AutonomyMode.SEMI_AUTO, "600000.00", False, PolicyDecisionKind.MULTI_APPROVAL, MULTI_APPROVAL_ROLES),
        (AutonomyMode.AUTO, "4800.00", False, PolicyDecisionKind.AUTO, ()),
        # 小额超预算即使在 AUTO 档位也不得自动放行
        (AutonomyMode.AUTO, "4800.00", True, PolicyDecisionKind.APPROVAL, SINGLE_APPROVAL_ROLES),
        (AutonomyMode.AUTO, "50000.00", False, PolicyDecisionKind.APPROVAL, SINGLE_APPROVAL_ROLES),
        (AutonomyMode.AUTO, "600000.00", True, PolicyDecisionKind.MULTI_APPROVAL, MULTI_APPROVAL_ROLES),
    ],
)
def test_autonomy_matrix_policy_decisions(
    mode: AutonomyMode,
    amount: str,
    over_budget: bool,
    expected_decision: PolicyDecisionKind,
    expected_roles: tuple[str, ...],
) -> None:
    intent = ActionIntent(
        action_type=ActionType.PURCHASE_ORDER,
        amount_cny=Decimal(amount),
        idempotency_key="KEY-MAT",
        reversibility=False,
        over_budget=over_budget,
    )
    decision = evaluate_policy(intent, autonomy_mode=mode)
    assert decision.decision is expected_decision
    assert decision.required_roles == expected_roles
    assert decision.policy_version == POLICY_VERSION


@pytest.mark.parametrize("mode", [AutonomyMode.ASSIST, AutonomyMode.SEMI_AUTO, AutonomyMode.AUTO])
def test_payment_always_denied_and_read_only_always_auto(mode: AutonomyMode) -> None:
    pay = evaluate_policy(
        ActionIntent(
            action_type=ActionType.PAYMENT,
            amount_cny=Decimal("1.00"),
            idempotency_key="PAY-1",
            reversibility=False,
        ),
        autonomy_mode=mode,
    )
    assert pay.decision is PolicyDecisionKind.DENY
    assert pay.risk_level is RiskLevel.HIGH

    ro = evaluate_policy(
        ActionIntent(
            action_type=ActionType.READ_ONLY,
            amount_cny=None,
            idempotency_key="RO-1",
            reversibility=True,
        ),
        autonomy_mode=mode,
    )
    assert ro.decision is PolicyDecisionKind.AUTO
    assert ro.risk_level is RiskLevel.LOW


def test_audit_ledger_append_only_and_immutable_snapshots() -> None:
    ledger = InMemoryAuditLedger()
    e1 = ledger.append(
        run_id="RUN-1",
        actor_role="planner",
        action_type="replenishment_simulated",
        object_ref="SKU-1",
        result="ok",
        reason="建议 240 件",
        budget_cny="4799.00",
        cargo_value_cny="4800.00",
    )
    e2 = ledger.append(
        run_id="RUN-2",
        actor_role="system_policy",
        action_type="payment_denied",
        object_ref="SKU-1",
        result="stop",
        reason="付款禁止",
    )
    assert e1.entry_id == "AUD-0001"
    assert e2.entry_id == "AUD-0002"
    assert e1.is_mock is True
    assert "+" in e1.occurred_at or e1.occurred_at.endswith("Z")
    assert ledger.list_by_run_id("RUN-1") == (e1,)
    assert ledger.list_run_ids() == ("RUN-1", "RUN-2")
    assert ledger.count() == 2

    with pytest.raises(ValueError):
        ledger.append(
            run_id="RUN-1",
            actor_role="planner",
            action_type="bad",
            object_ref="x",
            result="unknown_status",
            reason="invalid",
        )


def test_mock_erp_writer_idempotency_conflict_and_master_validation() -> None:
    validator = MockErpPurchaseValidator(["SUP-OK"])
    writer = MockErpPurchaseOrderWriter(validator)

    po_ok = create_purchase_order("SKU-1", "SUP-OK", 240, Decimal("20.00"), "ERP-KEY-1")
    r1 = writer.write_purchase_order(po_ok, approval_id="SIM-APR-0001")
    assert r1.status is MockErpWriteStatus.CONFIRMED
    assert r1.po_id == "SIM-PO-0001"
    assert r1.reused is False
    assert r1.is_mock is True

    # 同键重复写入复用同一 PO
    r2 = writer.write_purchase_order(po_ok, approval_id="SIM-APR-0001")
    assert r2.status is MockErpWriteStatus.CONFIRMED
    assert r2.po_id == "SIM-PO-0001"
    assert r2.reused is True
    assert writer.count() == 1

    # 同键异数量拒绝覆盖
    po_diff = create_purchase_order("SKU-1", "SUP-OK", 250, Decimal("20.00"), "ERP-KEY-1")
    r_conflict = writer.write_purchase_order(po_diff, approval_id="SIM-APR-0001")
    assert r_conflict.status is MockErpWriteStatus.REJECTED
    assert r_conflict.po_id is None
    assert "idempotency_conflict" in r_conflict.message
    assert writer.count() == 1

    # ERP 未建档供应商拒绝
    po_unreg = create_purchase_order("SKU-1", "SUP-NOERP", 240, Decimal("20.00"), "ERP-KEY-2")
    r_unreg = writer.write_purchase_order(po_unreg, approval_id="SIM-APR-0002")
    assert r_unreg.status is MockErpWriteStatus.REJECTED
    assert r_unreg.po_id is None
    assert writer.count() == 1


def test_mock_erp_writer_concurrent_writes_generate_single_po() -> None:
    writer = MockErpPurchaseOrderWriter(MockErpPurchaseValidator(["SUP-OK"]))
    po = create_purchase_order("SKU-1", "SUP-OK", 240, Decimal("20.00"), "ERP-CONC")
    barrier = threading.Barrier(16)

    def _run(_: int):
        barrier.wait()
        return writer.write_purchase_order(po, approval_id="SIM-APR-0001")

    with ThreadPoolExecutor(max_workers=16) as pool:
        receipts = list(pool.map(_run, range(16)))

    assert all(r.status is MockErpWriteStatus.CONFIRMED and r.po_id == "SIM-PO-0001" for r in receipts)
    assert sum(1 for r in receipts if not r.reused) == 1
    assert sum(1 for r in receipts if r.reused) == 15
    assert writer.count() == 1


def test_multilevel_approval_sequence_no_skip_and_terminal_replay() -> None:
    intake = InMemoryApprovalIntakeService()
    po = create_purchase_order("SKU-BIG", "SUP-OK", 30000, Decimal("20.00"), "PO-MULTI-1")
    receipt = intake.submit_purchase_order_with_policy(
        po,
        required_roles=MULTI_APPROVAL_ROLES,
        risk_level="high",
        route="multi_approval",
        over_budget=True,
        budget_cny=Decimal("500000.00"),
    )
    assert receipt.approval_id is not None
    apr_id = receipt.approval_id

    # 跳级直接由 director 审批必须拦截
    with pytest.raises(UnauthorizedApprovalActionError):
        intake.advance_approval(apr_id, ApprovalAction.APPROVE, actor_role="director", authorized=True)

    # 第一级批准后仍为 PENDING，不可执行
    r1 = intake.advance_approval(
        apr_id, ApprovalAction.APPROVE, actor_role="purchase_manager", authorized=True
    )
    assert r1.state is ApprovalState.PENDING
    assert r1.next_required_role == "finance"
    with pytest.raises(InvalidApprovalTransitionError):
        intake.mark_executed(apr_id, po_id="SIM-PO-0001")

    # 第二级批准后仍为 PENDING
    r2 = intake.advance_approval(apr_id, ApprovalAction.APPROVE, actor_role="finance", authorized=True)
    assert r2.state is ApprovalState.PENDING
    assert r2.next_required_role == "director"

    # 第三级批准完成 → APPROVED → EXECUTED
    r3 = intake.advance_approval(apr_id, ApprovalAction.APPROVE, actor_role="director", authorized=True)
    assert r3.state is ApprovalState.APPROVED
    r4 = intake.mark_executed(apr_id, po_id="SIM-PO-0001")
    assert r4.state is ApprovalState.EXECUTED
    assert r4.executed_po_id == "SIM-PO-0001"

    # 重放必须返回真实状态 EXECUTED，且改变预算报冲突
    replay = intake.submit_purchase_order_with_policy(
        po,
        required_roles=MULTI_APPROVAL_ROLES,
        risk_level="high",
        route="multi_approval",
        over_budget=True,
        budget_cny=Decimal("500000.00"),
    )
    assert replay.reused is True
    assert replay.status is PolicyIntakeStatus.EXECUTED
    assert replay.record_state is ApprovalState.EXECUTED

    conflict = intake.submit_purchase_order_with_policy(
        po,
        required_roles=MULTI_APPROVAL_ROLES,
        risk_level="high",
        route="multi_approval",
        over_budget=True,
        budget_cny=Decimal("600000.00"),
    )
    assert conflict.status is PolicyIntakeStatus.CONFLICT
