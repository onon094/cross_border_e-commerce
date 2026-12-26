"""03-B｜采购订单内存幂等与并发防重复创建单元测试。"""

from __future__ import annotations

import threading
from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrderStatus,
    create_purchase_order,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_purchase_order_repository import (
    InMemoryPurchaseOrderRepository,
    PurchaseOrderRegistrationResult,
    PurchaseOrderRegistrationStatus,
)


def _white_po(
    *,
    sku_key: str = "store-A_T恤_白_M",
    supplier_id: str = "SUP-WHITE",
    qty: int = 240,
    unit_price_cny: Decimal | str = Decimal("20"),
    idempotency_key: str = "PO-KEY-001",
):
    return create_purchase_order(
        sku_key=sku_key,
        supplier_id=supplier_id,
        qty=qty,
        unit_price_cny=unit_price_cny,
        idempotency_key=idempotency_key,
    )


def test_first_create_saves_pending_approval_irreversible_po() -> None:
    """首次提交幂等键成功保存，并保持待提交控制面与强制审批属性。"""
    repo = InMemoryPurchaseOrderRepository()
    po = _white_po()

    res = repo.register(po)

    assert isinstance(res, PurchaseOrderRegistrationResult)
    assert res.status is PurchaseOrderRegistrationStatus.CREATED
    assert res.reused is False
    assert res.purchase_order is po
    assert res.purchase_order.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
    assert res.purchase_order.approval_required is True
    assert res.purchase_order.reversibility is False
    assert res.purchase_order.approval_id is None
    assert repo.count() == 1
    assert repo.get_by_idempotency_key("PO-KEY-001") is po


def test_same_request_repeat_reuses_original_and_keeps_single_record() -> None:
    """相同请求重复提交返回原采购单并标记复用，仓储仍仅一条记录。"""
    repo = InMemoryPurchaseOrderRepository()
    first = _white_po()
    second = _white_po()

    r1 = repo.register(first)
    r2 = repo.register(second)

    assert r1.status is PurchaseOrderRegistrationStatus.CREATED
    assert r1.reused is False
    assert r2.status is PurchaseOrderRegistrationStatus.REUSED
    assert r2.reused is True
    assert r2.purchase_order is first
    assert repo.count() == 1


def test_equivalent_decimal_unit_price_20_and_20_00_are_reused() -> None:
    """单价 20 与 20.00 视为相同金额，重复提交复用原采购单。"""
    repo = InMemoryPurchaseOrderRepository()
    first = _white_po(unit_price_cny=Decimal("20"))
    second = _white_po(unit_price_cny=Decimal("20.00"))

    repo.register(first)
    r2 = repo.register(second)

    assert r2.status is PurchaseOrderRegistrationStatus.REUSED
    assert r2.reused is True
    assert r2.purchase_order is first
    assert repo.count() == 1


@pytest.mark.parametrize(
    ("diff_field", "overrides"),
    [
        ("sku_key", {"sku_key": "TEE-RD-S"}),
        ("supplier_id", {"supplier_id": "SUP-OTHER"}),
        ("qty", {"qty": 252}),
        ("unit_price_cny", {"unit_price_cny": Decimal("21")}),
    ],
)
def test_same_key_with_any_different_field_conflicts_without_overwriting(
    diff_field: str, overrides: dict[str, object]
) -> None:
    """同键分别修改 SKU、供应商、数量、单价均返回 idempotency_conflict 且不覆盖原单。"""
    repo = InMemoryPurchaseOrderRepository()
    original = _white_po()
    repo.register(original)

    changed = _white_po(**overrides)  # type: ignore[arg-type]
    res = repo.register(changed)

    assert res.status is PurchaseOrderRegistrationStatus.CONFLICT
    assert res.status.value == "idempotency_conflict"
    assert res.reused is False
    assert res.purchase_order is original
    assert diff_field in res.message
    assert repo.count() == 1
    assert repo.get_by_idempotency_key("PO-KEY-001") is original
    assert original.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
    assert original.approval_required is True
    assert original.reversibility is False


def test_same_total_amount_with_different_qty_and_price_still_conflicts() -> None:
    """数量与单价不同但总金额相同（240×20=4800 vs 120×40=4800）仍必须冲突。"""
    repo = InMemoryPurchaseOrderRepository()
    original = _white_po(qty=240, unit_price_cny=Decimal("20"))
    same_total_diff_terms = _white_po(qty=120, unit_price_cny=Decimal("40"))

    assert original.total_amount_cny == same_total_diff_terms.total_amount_cny == Decimal("4800")

    repo.register(original)
    res = repo.register(same_total_diff_terms)

    assert res.status is PurchaseOrderRegistrationStatus.CONFLICT
    assert res.status.value == "idempotency_conflict"
    assert res.reused is False
    assert res.purchase_order is original
    assert repo.count() == 1
    assert repo.get_by_idempotency_key("PO-KEY-001") == original


def test_different_idempotency_keys_are_stored_independently() -> None:
    """不同幂等键（含首尾空格差异）独立保存互不影响。"""
    repo = InMemoryPurchaseOrderRepository()
    po1 = _white_po(idempotency_key="PO-KEY-A")
    po2 = _white_po(idempotency_key="PO-KEY-B")
    po3 = _white_po(idempotency_key=" PO-KEY-A ")

    r1 = repo.register(po1)
    r2 = repo.register(po2)
    r3 = repo.register(po3)

    assert r1.status is PurchaseOrderRegistrationStatus.CREATED
    assert r2.status is PurchaseOrderRegistrationStatus.CREATED
    assert r3.status is PurchaseOrderRegistrationStatus.CREATED
    assert repo.count() == 3
    assert len(repo.list_all()) == 3


def test_rejects_non_purchase_order_input() -> None:
    """仅接受 03-A 已校验通过的 PurchaseOrder 对象。"""
    repo = InMemoryPurchaseOrderRepository()
    with pytest.raises(TypeError, match="PurchaseOrder"):
        repo.register({"sku_key": "X"})  # type: ignore[arg-type]


def test_concurrent_same_key_same_payload_creates_exactly_once() -> None:
    """多线程并发提交相同请求：仅创建 1 次，其余全部复用同一原单，无异常。"""
    repo = InMemoryPurchaseOrderRepository()
    worker_count = 8
    barrier = threading.Barrier(worker_count)
    results: list[PurchaseOrderRegistrationResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _worker() -> None:
        po = _white_po(idempotency_key="PO-CONCURRENT-SAME")
        try:
            barrier.wait()
            res = repo.register(po)
            with lock:
                results.append(res)
        except BaseException as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(worker_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(results) == worker_count
    created = [r for r in results if r.status is PurchaseOrderRegistrationStatus.CREATED]
    reused = [r for r in results if r.status is PurchaseOrderRegistrationStatus.REUSED]
    conflicts = [r for r in results if r.status is PurchaseOrderRegistrationStatus.CONFLICT]

    assert len(created) == 1
    assert len(reused) == worker_count - 1
    assert len(conflicts) == 0
    assert repo.count() == 1
    stored = repo.get_by_idempotency_key("PO-CONCURRENT-SAME")
    assert stored is created[0].purchase_order
    assert all(r.purchase_order is stored for r in results)


def test_concurrent_same_key_different_payloads_allows_only_one_winner() -> None:
    """多线程并发提交同键不同载荷：仅 1 份生效，其余全部 conflict，原单不被覆盖。"""
    repo = InMemoryPurchaseOrderRepository()
    worker_count = 8
    barrier = threading.Barrier(worker_count)
    results: list[PurchaseOrderRegistrationResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        po = _white_po(
            qty=100 + idx * 10,
            unit_price_cny=Decimal("20"),
            idempotency_key="PO-CONCURRENT-DIFF",
        )
        try:
            barrier.wait()
            res = repo.register(po)
            with lock:
                results.append(res)
        except BaseException as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(worker_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(results) == worker_count
    created = [r for r in results if r.status is PurchaseOrderRegistrationStatus.CREATED]
    reused = [r for r in results if r.status is PurchaseOrderRegistrationStatus.REUSED]
    conflicts = [r for r in results if r.status is PurchaseOrderRegistrationStatus.CONFLICT]

    assert len(created) == 1
    assert len(reused) == 0
    assert len(conflicts) == worker_count - 1
    assert repo.count() == 1
    winner = created[0].purchase_order
    assert repo.get_by_idempotency_key("PO-CONCURRENT-DIFF") is winner
    assert all(r.purchase_order is winner for r in conflicts)
    assert winner.status is PurchaseOrderStatus.PENDING_CONTROL_PLANE
    assert winner.approval_required is True
    assert winner.reversibility is False
