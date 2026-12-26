"""03-C｜FR-027 采购订单提交模拟控制面集成测试。"""

from __future__ import annotations

import threading
from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.application.procurement_execution.service import (
    ProcurementSubmissionService,
    PurchaseOrderSubmissionResult,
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
    ControlPlaneIntakeReceipt,
    ControlPlaneIntakeStatus,
    InMemoryApprovalIntakeService,
)


def _po(
    *,
    sku_key: str = "store-A_T恤_白_M",
    supplier_id: str = "SUP-WHITE",
    qty: int = 240,
    unit_price_cny: Decimal | str = Decimal("20"),
    idempotency_key: str = "PO-SUBMIT-001",
) -> PurchaseOrder:
    return create_purchase_order(
        sku_key=sku_key,
        supplier_id=supplier_id,
        qty=qty,
        unit_price_cny=unit_price_cny,
        idempotency_key=idempotency_key,
    )


def _build_service():
    po_repo = InMemoryPurchaseOrderRepository()
    intake = InMemoryApprovalIntakeService()
    return ProcurementSubmissionService(po_repository=po_repo, control_plane=intake), po_repo, intake


def test_4800_and_over_500k_both_enter_pending_approval_and_keep_original_po_intact() -> None:
    """4800 元及超过 50 万元采购单均强制进入 pending_approval，且原待提交对象保持不变。"""
    service, po_repo, intake = _build_service()

    po_4800 = _po(qty=240, unit_price_cny=Decimal("20"), idempotency_key="PO-4800")
    po_big = _po(
        sku_key="SKU-BIG",
        supplier_id="SUP-BIG",
        qty=1000,
        unit_price_cny=Decimal("500.01"),
        idempotency_key="PO-OVER-500K",
    )

    r1 = service.submit(po_4800)
    r2 = service.submit(po_big)

    assert r1.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r1.status.value == "pending_approval"
    assert r1.approval_id is not None and r1.approval_id.strip() != ""
    assert r1.purchase_order is po_4800
    assert r1.registration_reused is False
    assert r1.intake_reused is False

    assert r2.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r2.approval_id is not None and r2.approval_id.strip() != ""
    assert r2.approval_id != r1.approval_id
    assert r2.purchase_order is po_big

    # 原始待提交对象严格保持不变（未变成 pending_approval，也未写入审批引用或撤销标记）
    for orig in (po_4800, po_big):
        assert orig.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
        assert orig.approval_id is None
        assert orig.reversibility is False
        assert orig.approval_required is True

    assert po_repo.count() == 2
    assert intake.count() == 2


def test_repeat_submission_reuses_same_approval_id() -> None:
    """相同幂等键及等价内容（如 20 与 20.00）重复提交复用同一审批引用。"""
    service, po_repo, intake = _build_service()
    first_po = _po(unit_price_cny=Decimal("20"), idempotency_key="PO-REPEAT")
    second_po = _po(unit_price_cny=Decimal("20.00"), idempotency_key="PO-REPEAT")

    r1 = service.submit(first_po)
    r2 = service.submit(second_po)

    assert r1.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r2.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r2.approval_id == r1.approval_id
    assert r2.registration_reused is True
    assert r2.intake_reused is True
    assert r2.purchase_order is first_po
    assert po_repo.count() == 1
    assert intake.count() == 1


def test_same_key_different_content_conflicts_without_overwriting_or_adding_approval() -> None:
    """同键不同内容立即停止，禁止覆盖原单或新增审批记录。"""
    service, po_repo, intake = _build_service()
    original = _po(qty=240, unit_price_cny=Decimal("20"), idempotency_key="PO-CONFLICT")
    changed = _po(qty=120, unit_price_cny=Decimal("40"), idempotency_key="PO-CONFLICT")

    r1 = service.submit(original)
    r2 = service.submit(changed)

    assert r1.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r2.status is PurchaseOrderSubmissionStatus.CONFLICT
    assert r2.status.value == "idempotency_conflict"
    assert r2.approval_id is None
    assert r2.purchase_order is original
    assert po_repo.count() == 1
    assert intake.count() == 1
    assert intake.get_by_idempotency_key("PO-CONFLICT").approval_id == r1.approval_id  # type: ignore[union-attr]


def test_different_idempotency_keys_are_accepted_independently() -> None:
    """不同幂等键（含原始首尾空格差异）独立受理并分配不同审批引用。"""
    service, po_repo, intake = _build_service()
    r1 = service.submit(_po(idempotency_key="PO-A"))
    r2 = service.submit(_po(idempotency_key="PO-B"))
    r3 = service.submit(_po(idempotency_key=" PO-A "))

    assert len({r1.approval_id, r2.approval_id, r3.approval_id}) == 3
    assert all(r.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL for r in (r1, r2, r3))
    assert po_repo.count() == 3
    assert intake.count() == 3


def test_direct_control_plane_conflict_and_status_enum_scope() -> None:
    """直接调用控制面受理同样防冲突且仅包含受理状态，不暴露已审批/已下单/已拒绝。"""
    intake = InMemoryApprovalIntakeService()
    po1 = _po(qty=240, unit_price_cny=Decimal("20"), idempotency_key="CP-DIRECT")
    po2 = _po(qty=252, unit_price_cny=Decimal("20"), idempotency_key="CP-DIRECT")

    c1 = intake.submit_purchase_order(po1)
    c2 = intake.submit_purchase_order(po2)

    assert c1.status is ControlPlaneIntakeStatus.PENDING_APPROVAL
    assert c1.approval_id is not None
    assert c2.status is ControlPlaneIntakeStatus.CONFLICT
    assert c2.approval_id is None
    assert c2.purchase_order is po1
    assert intake.count() == 1
    assert [m.value for m in ControlPlaneIntakeStatus] == ["pending_approval", "idempotency_conflict"]


def test_concurrent_same_key_same_payload_creates_single_approval_id() -> None:
    """多线程并发提交同键同内容，仅产生一个采购单和一个审批引用。"""
    service, po_repo, intake = _build_service()
    n = 16
    barrier = threading.Barrier(n)
    results: list[PurchaseOrderSubmissionResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _worker() -> None:
        po = _po(idempotency_key="PO-CONC-SAME")
        try:
            barrier.wait()
            res = service.submit(po)
            with lock:
                results.append(res)
        except BaseException as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(results) == n
    assert all(r.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL for r in results)
    approval_ids = {r.approval_id for r in results}
    assert len(approval_ids) == 1
    assert sum(1 for r in results if not r.intake_reused) == 1
    assert sum(1 for r in results if r.intake_reused) == n - 1
    assert po_repo.count() == 1
    assert intake.count() == 1


def test_concurrent_same_key_different_payloads_accepts_only_one_winner() -> None:
    """多线程并发提交同键不同载荷，仅一个进入待审批，其余冲突且未进入控制面。"""
    service, po_repo, intake = _build_service()
    n = 16
    barrier = threading.Barrier(n)
    results: list[PurchaseOrderSubmissionResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        po = _po(qty=100 + idx * 10, idempotency_key="PO-CONC-DIFF")
        try:
            barrier.wait()
            res = service.submit(po)
            with lock:
                results.append(res)
        except BaseException as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    accepted = [r for r in results if r.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL]
    conflicts = [r for r in results if r.status is PurchaseOrderSubmissionStatus.CONFLICT]
    assert len(accepted) == 1
    assert len(conflicts) == n - 1
    assert po_repo.count() == 1
    assert intake.count() == 1
    assert all(c.approval_id is None for c in conflicts)


def test_first_intake_failure_does_not_fake_success_and_retry_recovers() -> None:
    """模拟本地登记成功但控制面首次受理失败：不得伪造成功，原键重试可恢复且不重复建单。"""

    class _FlakyControlPlane:
        def __init__(self, real: InMemoryApprovalIntakeService) -> None:
            self._real = real
            self.calls = 0

        def submit_purchase_order(self, purchase_order: PurchaseOrder) -> ControlPlaneIntakeReceipt:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("模拟控制面暂不可用")
            return self._real.submit_purchase_order(purchase_order)

    po_repo = InMemoryPurchaseOrderRepository()
    real_intake = InMemoryApprovalIntakeService()
    flaky = _FlakyControlPlane(real_intake)
    service = ProcurementSubmissionService(po_repository=po_repo, control_plane=flaky)

    po = _po(idempotency_key="PO-RETRY-001")

    r_fail = service.submit(po)
    assert r_fail.status is PurchaseOrderSubmissionStatus.SUBMISSION_FAILED
    assert r_fail.approval_id is None
    assert r_fail.registration_reused is False
    assert r_fail.intake_reused is False
    assert "模拟控制面暂不可用" in r_fail.message
    assert po_repo.count() == 1
    assert real_intake.count() == 0
    assert po.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
    assert po.approval_id is None

    # 原键重试恢复
    r_retry = service.submit(po)
    assert r_retry.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r_retry.approval_id is not None and r_retry.approval_id.strip() != ""
    assert r_retry.registration_reused is True
    assert r_retry.intake_reused is False
    assert po_repo.count() == 1
    assert real_intake.count() == 1

    # 第三次重复提交复用原审批引用
    r_third = service.submit(po)
    assert r_third.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert r_third.approval_id == r_retry.approval_id
    assert r_third.registration_reused is True
    assert r_third.intake_reused is True
    assert real_intake.count() == 1


def test_control_plane_never_calls_fr023_auto_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """确认采购单受理路径不会调用 FR-023 试算自动放行路由。"""
    import ecommerce_agent_platform.context.supply_chain.domain.replenishment.approval_routing as routing_mod

    def _forbid(_value: object) -> object:
        raise AssertionError("采购单提交控制面禁止调用 FR-023 determine_approval_route")

    monkeypatch.setattr(routing_mod, "determine_approval_route", _forbid)

    service, _, _ = _build_service()
    res = service.submit(_po(qty=1, unit_price_cny=Decimal("1"), idempotency_key="PO-TINY-1"))
    assert res.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
    assert res.approval_id is not None


def test_lost_reply_after_intake_does_not_claim_no_approval_id_and_concurrent_retries_reuse() -> None:
    """03-C-R1：模拟控制面实际受理成功后抛出 TimeoutError，不得误报未生成审批引用，且 32 并发重试复用原引用。"""
    from concurrent.futures import ThreadPoolExecutor

    class _LostReplyControlPlane(InMemoryApprovalIntakeService):
        def submit_purchase_order(self, purchase_order: PurchaseOrder) -> ControlPlaneIntakeReceipt:
            receipt = super().submit_purchase_order(purchase_order)
            if not receipt.reused:
                raise TimeoutError("lost reply")
            return receipt

    po_repo = InMemoryPurchaseOrderRepository()
    intake = _LostReplyControlPlane()
    service = ProcurementSubmissionService(po_repository=po_repo, control_plane=intake)
    po = _po(idempotency_key="PO-LOST-REPLY-001")

    first = service.submit(po)
    actual_receipt = intake.get_by_idempotency_key("PO-LOST-REPLY-001")
    assert actual_receipt is not None and actual_receipt.approval_id is not None

    assert first.status is PurchaseOrderSubmissionStatus.SUBMISSION_FAILED
    assert first.approval_id is None
    assert "未生成审批引用" not in first.message
    assert "已受理成功" not in first.message
    assert "本地采购单已登记，控制面受理结果暂未确认，请使用原幂等键重试" in first.message
    assert po_repo.count() == 1
    assert intake.count() == 1

    worker_count = 32
    gate = threading.Barrier(worker_count, timeout=10)

    def _retry(_idx: int) -> PurchaseOrderSubmissionResult:
        gate.wait()
        return service.submit(po)

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        retries = list(pool.map(_retry, range(worker_count)))

    assert len(retries) == worker_count
    assert all(
        r.status is PurchaseOrderSubmissionStatus.PENDING_APPROVAL
        and r.approval_id == actual_receipt.approval_id
        and r.registration_reused is True
        and r.intake_reused is True
        for r in retries
    )
    assert po_repo.count() == 1
    assert intake.count() == 1

