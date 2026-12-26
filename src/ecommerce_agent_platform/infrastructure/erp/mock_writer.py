"""FR-028 模拟 ERP 采购订单写入器（复用 03-G 权威校验 + PO 幂等）。

安全边界：
- 仅写内存字典，绝不发送网络请求、不写真实 ERP、不产生真实采购或付款；
- 每次写入前必须先调用 MockErpPurchaseValidator 执行供应商主数据与采购数量校验；
- 同一幂等键且业务字段一致时返回同一模拟 PO 号（reused=True）；
- 同一幂等键但业务字段不一致时返回 rejected（idempotency_conflict），禁止覆盖原 PO 回执；
- 所有回执显式标注 is_mock=True。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
)
from ecommerce_agent_platform.infrastructure.erp.validator import (
    MockErpPurchaseValidator,
)


class MockErpWriteStatus(str, Enum):
    """模拟 ERP 写入结果状态（与 SRS FR-028 一致：confirmed / rejected）。"""

    CONFIRMED = "confirmed"
    REJECTED = "rejected"


@dataclass(frozen=True)
class MockErpPoReceipt:
    """模拟 ERP 采购订单回执。"""

    status: MockErpWriteStatus
    po_id: str | None
    idempotency_key: str
    sku_key: str
    supplier_id: str
    qty: int
    unit_price_cny: Decimal
    total_amount_cny: Decimal
    currency: str
    approval_id: str
    reused: bool
    message: str
    occurred_at: str
    is_mock: bool = True


def _diff_po_receipt(existing: MockErpPoReceipt, po: PurchaseOrder, approval_id: str) -> list[str]:
    diffs: list[str] = []
    if existing.sku_key != po.sku_key:
        diffs.append("sku_key")
    if existing.supplier_id != po.supplier_id:
        diffs.append("supplier_id")
    if existing.qty != po.qty:
        diffs.append("qty")
    if existing.unit_price_cny != po.unit_price_cny:
        diffs.append("unit_price_cny")
    if existing.currency != po.currency:
        diffs.append("currency")
    if existing.approval_id != approval_id:
        diffs.append("approval_id")
    return diffs


class MockErpPurchaseOrderWriter:
    """基于内存与锁的模拟 ERP 采购订单写入与幂等回执器。"""

    def __init__(self, validator: MockErpPurchaseValidator) -> None:
        if not isinstance(validator, MockErpPurchaseValidator):
            raise TypeError("validator 必须为 MockErpPurchaseValidator 实例")
        self._validator = validator
        self._by_key: dict[str, MockErpPoReceipt] = {}
        self._sequence: int = 0
        self._lock = threading.RLock()

    def write_purchase_order(
        self,
        purchase_order: PurchaseOrder,
        *,
        approval_id: str,
        idempotency_key: str | None = None,
    ) -> MockErpPoReceipt:
        """执行权威校验并按幂等键原子生成/复用模拟 PO 号。"""
        if not isinstance(purchase_order, PurchaseOrder):
            raise TypeError("purchase_order 必须为 PurchaseOrder 实例")
        if type(approval_id) is not str or not approval_id.strip():
            raise ValueError("写入模拟 ERP 必须提供有效审批引用 approval_id")

        effective_key = (
            idempotency_key if idempotency_key is not None else purchase_order.idempotency_key
        )
        if type(effective_key) is not str or not effective_key.strip():
            raise ValueError("写入模拟 ERP 必须提供非空幂等键")

        validation = self._validator.validate(purchase_order.supplier_id, purchase_order.qty)
        now_iso = datetime.now(timezone.utc).isoformat()
        if not validation.valid:
            return MockErpPoReceipt(
                status=MockErpWriteStatus.REJECTED,
                po_id=None,
                idempotency_key=effective_key,
                sku_key=purchase_order.sku_key,
                supplier_id=purchase_order.supplier_id,
                qty=purchase_order.qty,
                unit_price_cny=purchase_order.unit_price_cny,
                total_amount_cny=purchase_order.total_amount_cny,
                currency=purchase_order.currency,
                approval_id=approval_id,
                reused=False,
                message=f"模拟 ERP 权威校验拒绝：{validation.reason}",
                occurred_at=now_iso,
                is_mock=True,
            )

        with self._lock:
            existing = self._by_key.get(effective_key)
            if existing is not None:
                diffs = _diff_po_receipt(existing, purchase_order, approval_id)
                if not diffs:
                    return MockErpPoReceipt(
                        status=existing.status,
                        po_id=existing.po_id,
                        idempotency_key=existing.idempotency_key,
                        sku_key=existing.sku_key,
                        supplier_id=existing.supplier_id,
                        qty=existing.qty,
                        unit_price_cny=existing.unit_price_cny,
                        total_amount_cny=existing.total_amount_cny,
                        currency=existing.currency,
                        approval_id=existing.approval_id,
                        reused=True,
                        message=f"PO 幂等命中：已复用模拟采购单号 {existing.po_id}（未重复写入）",
                        occurred_at=existing.occurred_at,
                        is_mock=True,
                    )
                return MockErpPoReceipt(
                    status=MockErpWriteStatus.REJECTED,
                    po_id=None,
                    idempotency_key=effective_key,
                    sku_key=purchase_order.sku_key,
                    supplier_id=purchase_order.supplier_id,
                    qty=purchase_order.qty,
                    unit_price_cny=purchase_order.unit_price_cny,
                    total_amount_cny=purchase_order.total_amount_cny,
                    currency=purchase_order.currency,
                    approval_id=approval_id,
                    reused=False,
                    message=(
                        f"idempotency_conflict：幂等键 {effective_key!r} 已存在模拟 PO {existing.po_id}，"
                        f"冲突字段：{'、'.join(diffs)}，禁止覆盖或重复建单"
                    ),
                    occurred_at=now_iso,
                    is_mock=True,
                )

            self._sequence += 1
            po_id = f"SIM-PO-{self._sequence:04d}"
            receipt = MockErpPoReceipt(
                status=MockErpWriteStatus.CONFIRMED,
                po_id=po_id,
                idempotency_key=effective_key,
                sku_key=purchase_order.sku_key,
                supplier_id=purchase_order.supplier_id,
                qty=purchase_order.qty,
                unit_price_cny=purchase_order.unit_price_cny,
                total_amount_cny=purchase_order.total_amount_cny,
                currency=purchase_order.currency,
                approval_id=approval_id,
                reused=False,
                message=f"模拟 ERP 写入成功，生成模拟采购单号 {po_id}（模拟，未真实下单）",
                occurred_at=now_iso,
                is_mock=True,
            )
            self._by_key[effective_key] = receipt
            return receipt

    def get_by_idempotency_key(self, idempotency_key: str) -> MockErpPoReceipt | None:
        with self._lock:
            return self._by_key.get(idempotency_key)

    def list_all(self) -> tuple[MockErpPoReceipt, ...]:
        with self._lock:
            return tuple(self._by_key.values())

    def count(self) -> int:
        with self._lock:
            return len(self._by_key)
