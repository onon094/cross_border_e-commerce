"""03-E｜模拟控制面受理与 03-D 审批状态机接入集成测试。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

import ecommerce_agent_platform.control_plane.application.approval_intake as intake_mod
from ecommerce_agent_platform.context.supply_chain.application.procurement_execution.service import (
    ProcurementSubmissionService,
    PurchaseOrderSubmissionStatus,
)
from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
    PurchaseOrderStatus,
    create_purchase_order,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_purchase_order_repository import (
    InMemoryPurchaseOrderRepository,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (
    ApprovalRecord,
    ControlPlaneIntakeReceipt,
    ControlPlaneIntakeStatus,
    InMemoryApprovalIntakeService,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
    InvalidApprovalTransitionError,
)


def _po(
    *,
    sku_key: str = "store-A_T恤_白_M",
    supplier_id: str = "SUP-WHITE",
    qty: int = 240,
    unit_price_cny: Decimal = Decimal("20"),
    idempotency_key: str = "PO-E-001",
) -> PurchaseOrder:
    return create_purchase_order(
        sku_key=sku_key,
        supplier_id=supplier_id,
        qty=qty,
        unit_price_cny=unit_price_cny,
        idempotency_key=idempotency_key,
    )


def test_first_submit_uses_state_machine_and_creates_queryable_pending_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次受理必须复用 03-D 状态机（DRAFT + submit -> PENDING），创建可查询记录且原 PO 不变。"""
    calls: list[tuple[ApprovalState, ApprovalAction]] = []
    real_transition = intake_mod.transition_approval_state

    def _spy(current_state: ApprovalState, action: ApprovalAction, *, authorized: bool | None = None) -> ApprovalState:
        calls.append((current_state, action))
        return real_transition(current_state, action, authorized=authorized)

    monkeypatch.setattr(intake_mod, "transition_approval_state", _spy)

    po_repo = InMemoryPurchaseOrderRepository()
    intake = InMemoryApprovalIntakeService()
    service = ProcurementSubmissionService(po_repo, intake)
    po = _po(idempotency_key="  PO-E-RAW-KEY  ")

    res = service.submit(po)

    assert calls == [(ApprovalState.DRAFT, ApprovalAction.SUBMIT)]
    assert res.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert res.approval_id is not None

    record = intake.get_approval_record(res.approval_id)
    assert isinstance(record, ApprovalRecord)
    assert record.approval_id == res.approval_id
    assert record.idempotency_key == "  PO-E-RAW-KEY  "
    assert record.purchase_order is po
    assert record.state is ApprovalState.PENDING
    assert intake.count() == 1
    assert intake.approval_record_count() == 1

    # 原始采购单严格保持待提交控制面且审批引用为空
    assert po.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
    assert po.approval_id is None
    assert po.reversibility is False
    assert po.approval_required is True


def test_repeat_submit_reuses_same_record_without_retriggering_state_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复提交复用原审批引用及原审批记录对象，不再重新调用状态机初始化。"""
    calls: list[tuple[ApprovalState, ApprovalAction]] = []
    real_transition = intake_mod.transition_approval_state

    def _spy(current_state: ApprovalState, action: ApprovalAction, *, authorized: bool | None = None) -> ApprovalState:
        calls.append((current_state, action))
        return real_transition(current_state, action, authorized=authorized)

    monkeypatch.setattr(intake_mod, "transition_approval_state", _spy)

    intake = InMemoryApprovalIntakeService()
    po1 = _po(unit_price_cny=Decimal("20"), idempotency_key="PO-E-REP")
    po2 = _po(unit_price_cny=Decimal("20.00"), idempotency_key="PO-E-REP")

    r1 = intake.submit_purchase_order(po1)
    rec1 = intake.get_approval_record(r1.approval_id)  # type: ignore[arg-type]
    r2 = intake.submit_purchase_order(po2)
    rec2 = intake.get_approval_record(r2.approval_id)  # type: ignore[arg-type]

    assert calls == [(ApprovalState.DRAFT, ApprovalAction.SUBMIT)]
    assert r2.reused is True
    assert r2.approval_id == r1.approval_id
    assert rec2 is rec1
    assert intake.count() == 1
    assert intake.approval_record_count() == 1


def test_different_keys_create_independent_records_mapping_one_to_one() -> None:
    """不同幂等键各自创建独立 PENDING 记录，每个成功受理引用恰好对应一条记录。"""
    intake = InMemoryApprovalIntakeService()
    r1 = intake.submit_purchase_order(_po(idempotency_key="PO-E-K1"))
    r2 = intake.submit_purchase_order(_po(idempotency_key="PO-E-K2"))
    r3 = intake.submit_purchase_order(_po(idempotency_key=" PO-E-K1 "))

    ids = [r1.approval_id, r2.approval_id, r3.approval_id]
    assert len(set(ids)) == 3
    assert intake.count() == 3
    assert intake.approval_record_count() == 3
    for r, key in zip((r1, r2, r3), ("PO-E-K1", "PO-E-K2", " PO-E-K1 ")):
        rec = intake.get_approval_record(r.approval_id)  # type: ignore[arg-type]
        assert rec is not None
        assert rec.idempotency_key == key
        assert rec.state is ApprovalState.PENDING


def test_concurrent_submit_creates_exactly_one_approval_record() -> None:
    """32 线程并发同键同内容提交，仅创建一条待审批记录与一条受理回执。"""
    po_repo = InMemoryPurchaseOrderRepository()
    intake = InMemoryApprovalIntakeService()
    service = ProcurementSubmissionService(po_repo, intake)
    n = 32
    gate = threading.Barrier(n, timeout=10)

    def _work(_idx: int):
        po = _po(idempotency_key="PO-E-CONC")
        gate.wait()
        return service.submit(po)

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(_work, range(n)))

    assert all(r.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL for r in results)
    ids = {r.approval_id for r in results}
    assert len(ids) == 1
    approval_id = next(iter(ids))
    assert approval_id is not None
    assert po_repo.count() == 1
    assert intake.count() == 1
    assert intake.approval_record_count() == 1
    assert intake.get_approval_record(approval_id).state is ApprovalState.PENDING  # type: ignore[union-attr]


def test_conflict_does_not_add_or_overwrite_approval_record() -> None:
    """同键不同内容冲突不得新增或覆盖原审批记录。"""
    intake = InMemoryApprovalIntakeService()
    po1 = _po(qty=240, unit_price_cny=Decimal("20"), idempotency_key="PO-E-CONF")
    po2 = _po(qty=120, unit_price_cny=Decimal("40"), idempotency_key="PO-E-CONF")

    r1 = intake.submit_purchase_order(po1)
    rec_before = intake.get_approval_record(r1.approval_id)  # type: ignore[arg-type]
    r2 = intake.submit_purchase_order(po2)
    rec_after = intake.get_approval_record(r1.approval_id)  # type: ignore[arg-type]

    assert r2.status is ControlPlaneIntakeStatus.CONFLICT
    assert r2.approval_id is None
    assert rec_after is rec_before
    assert rec_after.purchase_order is po1  # type: ignore[union-attr]
    assert intake.count() == 1
    assert intake.approval_record_count() == 1


def test_state_transition_failure_leaves_no_partial_record_and_retry_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态迁移失败不得留下半条回执或记录；恢复后原键重试可成功创建唯一 PENDING 记录。"""
    real_transition = intake_mod.transition_approval_state
    state = {"fail_once": True}

    def _flaky_transition(
        current_state: ApprovalState,
        action: ApprovalAction,
        *,
        authorized: bool | None = None,
    ) -> ApprovalState:
        if state["fail_once"]:
            state["fail_once"] = False
            raise InvalidApprovalTransitionError("模拟状态迁移异常")
        return real_transition(current_state, action, authorized=authorized)

    monkeypatch.setattr(intake_mod, "transition_approval_state", _flaky_transition)

    po_repo = InMemoryPurchaseOrderRepository()
    intake = InMemoryApprovalIntakeService()
    service = ProcurementSubmissionService(po_repo, intake)
    po = _po(idempotency_key="PO-E-TRANS-FAIL")

    r_fail = service.submit(po)
    assert r_fail.status is PurchaseOrderSubmissionStatus.SUBMISSION_FAILED
    assert r_fail.approval_id is None
    assert po_repo.count() == 1
    assert intake.count() == 0
    assert intake.approval_record_count() == 0

    r_retry = service.submit(po)
    assert r_retry.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r_retry.approval_id is not None
    assert r_retry.registration_reused is True
    assert r_retry.intake_reused is False
    assert intake.count() == 1
    assert intake.approval_record_count() == 1
    rec = intake.get_approval_record(r_retry.approval_id)
    assert rec is not None and rec.state is ApprovalState.PENDING
    assert rec.idempotency_key == "PO-E-TRANS-FAIL"


def test_lost_reply_retry_does_not_duplicate_approval_record() -> None:
    """受理并创建记录成功后回执丢失，原键重试复用已有记录，不重复创建。"""

    class _LostReplyIntake(InMemoryApprovalIntakeService):
        def submit_purchase_order(self, purchase_order: PurchaseOrder) -> ControlPlaneIntakeReceipt:
            receipt = super().submit_purchase_order(purchase_order)
            if not receipt.reused:
                raise TimeoutError("lost reply")
            return receipt

    po_repo = InMemoryPurchaseOrderRepository()
    intake = _LostReplyIntake()
    service = ProcurementSubmissionService(po_repo, intake)
    po = _po(idempotency_key="PO-E-LOST")

    r_first = service.submit(po)
    assert r_first.status is PurchaseOrderSubmissionStatus.SUBMISSION_FAILED
    assert r_first.approval_id is None
    assert intake.count() == 1
    assert intake.approval_record_count() == 1

    r_retry = service.submit(po)
    assert r_retry.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r_retry.intake_reused is True
    assert r_retry.approval_id is not None
    assert intake.count() == 1
    assert intake.approval_record_count() == 1
    rec = intake.get_approval_record(r_retry.approval_id)
    assert rec is not None and rec.state is ApprovalState.PENDING


def test_unknown_approval_id_returns_none() -> None:
    """查询不存在的审批引用必须返回 None。"""
    intake = InMemoryApprovalIntakeService()
    intake.submit_purchase_order(_po(idempotency_key="PO-E-KNOWN"))

    assert intake.get_approval_record("SIM-APR-9999") is None
    assert intake.get_approval_record("") is None
