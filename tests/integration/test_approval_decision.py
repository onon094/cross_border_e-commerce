"""03-F｜FR-032 待审批记录的首次批准与驳回集成测试。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

import ecommerce_agent_platform.control_plane.application.approval_intake as intake_mod
from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrderStatus,
    create_purchase_order,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (
    ApprovalRecordNotFoundError,
    InMemoryApprovalIntakeService,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
    InvalidApprovalTransitionError,
    UnauthorizedApprovalActionError,
)


def _submit_one(intake: InMemoryApprovalIntakeService, key: str = "PO-F-001"):
    po = create_purchase_order("store-A_T恤_白_M", "SUP-WHITE", 240, Decimal("20"), key)
    receipt = intake.submit_purchase_order(po)
    assert receipt.approval_id is not None
    return po, receipt, receipt.approval_id


def test_approve_pending_record_via_state_machine_and_preserve_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正常批准：经 03-D 状态机迁移至 APPROVED，保留原引用/键/采购单/历史回执。"""
    intake = InMemoryApprovalIntakeService()
    po, orig_receipt, approval_id = _submit_one(intake, key="  PO-F-APP  ")
    assert intake.get_approval_record(approval_id).state is ApprovalState.PENDING  # type: ignore[union-attr]

    calls: list[tuple[ApprovalState, ApprovalAction, bool | None]] = []
    real_fn = intake_mod.transition_approval_state

    def _spy(state: ApprovalState, action: ApprovalAction, *, authorized: bool | None = None) -> ApprovalState:
        calls.append((state, action, authorized))
        return real_fn(state, action, authorized=authorized)

    monkeypatch.setattr(intake_mod, "transition_approval_state", _spy)

    updated = intake.decide_approval(approval_id, ApprovalAction.APPROVE, authorized=True)

    assert calls == [(ApprovalState.PENDING, ApprovalAction.APPROVE, True)]
    assert updated.approval_id == approval_id
    assert updated.idempotency_key == "  PO-F-APP  "
    assert updated.purchase_order is po
    assert updated.state is ApprovalState.APPROVED
    assert intake.get_approval_record(approval_id) is updated
    assert intake.get_by_idempotency_key("  PO-F-APP  ") is orig_receipt
    assert po.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
    assert po.approval_id is None


def test_reject_pending_record_moves_to_rejected() -> None:
    """正常驳回：PENDING 记录授权驳回后变为 REJECTED，查询返回最新状态。"""
    intake = InMemoryApprovalIntakeService()
    po, orig_receipt, approval_id = _submit_one(intake, key="PO-F-REJ")

    updated = intake.decide_approval(approval_id, ApprovalAction.REJECT, authorized=True)

    assert updated.state is ApprovalState.REJECTED
    assert updated.purchase_order is po
    assert updated.idempotency_key == "PO-F-REJ"
    assert intake.get_approval_record(approval_id) is updated
    assert intake.get_by_idempotency_key("PO-F-REJ") is orig_receipt


@pytest.mark.parametrize("action", [ApprovalAction.APPROVE, ApprovalAction.REJECT])
@pytest.mark.parametrize("bad_auth", [False, None, "yes", 1, 0])
def test_unauthorized_or_missing_auth_keeps_pending_unchanged(
    action: ApprovalAction,
    bad_auth: object,
) -> None:
    """越权、缺失授权或非布尔授权均拒绝，原记录保持 PENDING 不变。"""
    intake = InMemoryApprovalIntakeService()
    _, _, approval_id = _submit_one(intake, key="PO-F-AUTH")
    before = intake.get_approval_record(approval_id)

    with pytest.raises(UnauthorizedApprovalActionError):
        intake.decide_approval(approval_id, action, authorized=bad_auth)  # type: ignore[arg-type]

    assert intake.get_approval_record(approval_id) is before
    assert intake.get_approval_record(approval_id).state is ApprovalState.PENDING  # type: ignore[union-attr]


def test_unknown_approval_id_raises_and_creates_no_record() -> None:
    """未知审批编号必须明确拒绝，且不得创建任何新记录。"""
    intake = InMemoryApprovalIntakeService()
    _submit_one(intake, key="PO-F-KNOWN")

    with pytest.raises(ApprovalRecordNotFoundError):
        intake.decide_approval("SIM-APR-9999", ApprovalAction.APPROVE, authorized=True)

    assert intake.count() == 1
    assert intake.approval_record_count() == 1
    assert intake.get_approval_record("SIM-APR-9999") is None


@pytest.mark.parametrize("bad_action", [ApprovalAction.SUBMIT, ApprovalAction.EXECUTE, "approve", None])
def test_illegal_actions_are_rejected_without_mutation(bad_action: object) -> None:
    """首次审批决定仅允许 APPROVE / REJECT，非法动作拒绝且不改记录。"""
    intake = InMemoryApprovalIntakeService()
    _, _, approval_id = _submit_one(intake, key="PO-F-BAD-ACT")
    before = intake.get_approval_record(approval_id)

    with pytest.raises(InvalidApprovalTransitionError):
        intake.decide_approval(approval_id, bad_action, authorized=True)  # type: ignore[arg-type]

    assert intake.get_approval_record(approval_id) is before


def test_repeat_or_opposite_decisions_and_post_approval_withdraw_are_rejected() -> None:
    """重复批准、重复驳回、批准后撤回（驳回）、驳回后再批准均必须拒绝且不覆盖首次决定。"""
    intake = InMemoryApprovalIntakeService()
    _, _, approved_id = _submit_one(intake, key="PO-F-DUP-A")
    _, _, rejected_id = _submit_one(intake, key="PO-F-DUP-R")

    approved_rec = intake.decide_approval(approved_id, ApprovalAction.APPROVE, authorized=True)
    with pytest.raises(InvalidApprovalTransitionError):
        intake.decide_approval(approved_id, ApprovalAction.APPROVE, authorized=True)
    with pytest.raises(InvalidApprovalTransitionError):
        intake.decide_approval(approved_id, ApprovalAction.REJECT, authorized=True)
    assert intake.get_approval_record(approved_id) is approved_rec
    assert intake.get_approval_record(approved_id).state is ApprovalState.APPROVED  # type: ignore[union-attr]

    rejected_rec = intake.decide_approval(rejected_id, ApprovalAction.REJECT, authorized=True)
    with pytest.raises(InvalidApprovalTransitionError):
        intake.decide_approval(rejected_id, ApprovalAction.REJECT, authorized=True)
    with pytest.raises(InvalidApprovalTransitionError):
        intake.decide_approval(rejected_id, ApprovalAction.APPROVE, authorized=True)
    assert intake.get_approval_record(rejected_id) is rejected_rec
    assert intake.get_approval_record(rejected_id).state is ApprovalState.REJECTED  # type: ignore[union-attr]


def test_concurrent_approve_and_reject_allows_exactly_one_winner() -> None:
    """同一审批引用 32 线程并发批准与驳回（各半），仅一次成功，禁止覆盖首次决定。"""
    intake = InMemoryApprovalIntakeService()
    _, _, approval_id = _submit_one(intake, key="PO-F-CONC")
    n = 32
    gate = threading.Barrier(n, timeout=10)

    def _work(idx: int) -> tuple[bool, ApprovalState | str]:
        action = ApprovalAction.APPROVE if idx % 2 == 0 else ApprovalAction.REJECT
        gate.wait()
        try:
            rec = intake.decide_approval(approval_id, action, authorized=True)
            return True, rec.state
        except InvalidApprovalTransitionError as exc:
            return False, str(exc)

    with ThreadPoolExecutor(max_workers=n) as pool:
        outcomes = list(pool.map(_work, range(n)))

    winners = [o for o in outcomes if o[0]]
    rejected = [o for o in outcomes if not o[0]]

    assert len(winners) == 1
    assert len(rejected) == n - 1
    final_rec = intake.get_approval_record(approval_id)
    assert final_rec is not None
    assert final_rec.state is winners[0][1]
    assert final_rec.state in (ApprovalState.APPROVED, ApprovalState.REJECTED)


def test_resubmitting_same_idempotency_key_does_not_reset_decision_state() -> None:
    """原幂等键重新提交采购单不得重置已批准或已驳回状态。"""
    intake = InMemoryApprovalIntakeService()
    po_a, orig_receipt_a, id_a = _submit_one(intake, key="PO-F-KEEP-A")
    po_r, _, id_r = _submit_one(intake, key="PO-F-KEEP-R")

    intake.decide_approval(id_a, ApprovalAction.APPROVE, authorized=True)
    intake.decide_approval(id_r, ApprovalAction.REJECT, authorized=True)

    rep_a = intake.submit_purchase_order(po_a)
    rep_r = intake.submit_purchase_order(po_r)

    assert rep_a.reused is True and rep_a.approval_id == id_a
    assert rep_r.reused is True and rep_r.approval_id == id_r
    assert intake.get_approval_record(id_a).state is ApprovalState.APPROVED  # type: ignore[union-attr]
    assert intake.get_approval_record(id_r).state is ApprovalState.REJECTED  # type: ignore[union-attr]
    assert intake.get_by_idempotency_key("PO-F-KEEP-A") is orig_receipt_a


def test_different_approval_records_are_isolated() -> None:
    """不同审批记录之间互不影响：批准 A、驳回 B、保持 C 为 PENDING。"""
    intake = InMemoryApprovalIntakeService()
    _, _, id_a = _submit_one(intake, key="PO-F-ISO-A")
    _, _, id_b = _submit_one(intake, key="PO-F-ISO-B")
    _, _, id_c = _submit_one(intake, key="PO-F-ISO-C")

    intake.decide_approval(id_a, ApprovalAction.APPROVE, authorized=True)
    intake.decide_approval(id_b, ApprovalAction.REJECT, authorized=True)

    assert intake.get_approval_record(id_a).state is ApprovalState.APPROVED  # type: ignore[union-attr]
    assert intake.get_approval_record(id_b).state is ApprovalState.REJECTED  # type: ignore[union-attr]
    assert intake.get_approval_record(id_c).state is ApprovalState.PENDING  # type: ignore[union-attr]
