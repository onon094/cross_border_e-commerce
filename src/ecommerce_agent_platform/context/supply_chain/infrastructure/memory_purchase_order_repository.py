"""本地待提交采购单内存幂等仓储实现（03-B）。

说明与限制：
- 仅在同一 Python 进程内的同一仓储实例中生效，不生成正式 ERP PO 号；
- 仅接收 03-A 已校验通过的 PurchaseOrder 对象，保持待提交控制面、强制审批与不可撤销属性；
- 检查与写入在同一 RLock 临界区内原子执行，防止并发重复创建；
- 同幂等键比较 sku_key、supplier_id、qty、Decimal unit_price_cny（以及币种），严禁仅比较总额；
- 不接入控制面、审批执行、ERP、数据库或前端页面。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
)


class PurchaseOrderRegistrationStatus(str, Enum):
    """采购单幂等登记结果状态。"""

    CREATED = "created"
    REUSED = "reused"
    CONFLICT = "idempotency_conflict"


@dataclass(frozen=True)
class PurchaseOrderRegistrationResult:
    """单次采购单幂等登记返回值。"""

    status: PurchaseOrderRegistrationStatus
    purchase_order: PurchaseOrder
    reused: bool
    message: str = ""


def _diff_business_fields(existing: PurchaseOrder, incoming: PurchaseOrder) -> list[str]:
    """逐项比对业务字段，严禁仅以采购总金额判定请求是否等价。"""
    diffs: list[str] = []
    if existing.sku_key != incoming.sku_key:
        diffs.append("sku_key")
    if existing.supplier_id != incoming.supplier_id:
        diffs.append("supplier_id")
    if existing.qty != incoming.qty:
        diffs.append("qty")
    if existing.unit_price_cny != incoming.unit_price_cny:
        diffs.append("unit_price_cny")
    if existing.currency != incoming.currency:
        diffs.append("currency")
    return diffs


class InMemoryPurchaseOrderRepository:
    """基于内存字典与锁的待提交采购单幂等仓储（原子登记，禁止覆盖）。"""

    def __init__(self) -> None:
        self._by_key: dict[str, PurchaseOrder] = {}
        self._lock = threading.RLock()

    def register(self, purchase_order: PurchaseOrder) -> PurchaseOrderRegistrationResult:
        """原子登记采购单：首次保存；同键等价复用；同键异载荷返回 idempotency_conflict。"""
        if not isinstance(purchase_order, PurchaseOrder):
            raise TypeError(
                f"仅接收已校验的 PurchaseOrder 对象，实际为 {type(purchase_order).__name__}"
            )

        key = purchase_order.idempotency_key
        with self._lock:
            existing = self._by_key.get(key)
            if existing is None:
                self._by_key[key] = purchase_order
                return PurchaseOrderRegistrationResult(
                    status=PurchaseOrderRegistrationStatus.CREATED,
                    purchase_order=purchase_order,
                    reused=False,
                    message="首次登记成功（待提交控制面）",
                )

            diff_fields = _diff_business_fields(existing, purchase_order)
            if not diff_fields:
                return PurchaseOrderRegistrationResult(
                    status=PurchaseOrderRegistrationStatus.REUSED,
                    purchase_order=existing,
                    reused=True,
                    message="幂等键与业务字段一致，已复用原采购单",
                )

            return PurchaseOrderRegistrationResult(
                status=PurchaseOrderRegistrationStatus.CONFLICT,
                purchase_order=existing,
                reused=False,
                message=(
                    f"idempotency_conflict：幂等键 {key!r} 已存在采购单，"
                    f"冲突字段：{'、'.join(diff_fields)}，未覆盖原采购单"
                ),
            )

    def get_by_idempotency_key(self, idempotency_key: str) -> PurchaseOrder | None:
        with self._lock:
            return self._by_key.get(idempotency_key)

    def list_all(self) -> list[PurchaseOrder]:
        with self._lock:
            return list(self._by_key.values())

    def count(self) -> int:
        with self._lock:
            return len(self._by_key)
