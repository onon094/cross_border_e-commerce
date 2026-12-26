"""模拟控制面审批受理入口（03-C｜FR-027）。

职责与限制：
- 仅在同一 Python 进程内的同一控制面实例中原子受理待提交采购单；
- 所有金额采购单均强制进入 pending_approval，严禁调用 FR-023 自动放行；
- 受理成功后生成唯一模拟审批引用（SIM-APR-xxxx），不生成正式 ERP PO 号；
- 返回独立回执，绝不修改原始 PurchaseOrder 对象；
- 按原始幂等键比对业务字段，等价复用同一审批引用，异载荷返回 idempotency_conflict 且不覆盖；
- 不实现审批通过、拒绝、正式执行、数据库或外部 ERP 集成。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
    InvalidApprovalTransitionError,
    transition_approval_state,
)


class ApprovalRecordNotFoundError(LookupError):
    """按审批编号查询或决策时未找到记录。"""


class ControlPlaneIntakeStatus(str, Enum):
    """模拟控制面受理结果状态（03-C 阶段仅允许待审批受理或幂等冲突）。"""

    PENDING_APPROVAL = "pending_approval"
    CONFLICT = "idempotency_conflict"


@dataclass(frozen=True)
class ControlPlaneIntakeReceipt:
    """模拟控制面受理独立回执（不改变原始采购单对象）。"""

    status: ControlPlaneIntakeStatus
    purchase_order: PurchaseOrder
    approval_id: str | None
    reused: bool
    message: str = ""


@dataclass(frozen=True)
class ApprovalRecord:
    """模拟控制面待审批记录（03-E：仅创建与查询，不含后续流转执行）。"""

    approval_id: str
    idempotency_key: str
    purchase_order: PurchaseOrder
    state: ApprovalState


def _diff_business_fields(existing: PurchaseOrder, incoming: PurchaseOrder) -> list[str]:
    """逐项比对采购单业务字段，严禁仅比较总金额。"""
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


class InMemoryApprovalIntakeService:
    """内存模拟控制面受理服务（内部加锁保证同键原子受理）。"""

    def __init__(self) -> None:
        self._by_key: dict[str, ControlPlaneIntakeReceipt] = {}
        self._records_by_approval_id: dict[str, ApprovalRecord] = {}
        self._sequence: int = 0
        self._lock = threading.RLock()

    def submit_purchase_order(self, purchase_order: PurchaseOrder) -> ControlPlaneIntakeReceipt:
        """原子受理采购单：强制经由 03-D 状态机进入 PENDING 并同步登记待审批记录与回执。"""
        if not isinstance(purchase_order, PurchaseOrder):
            raise TypeError(
                f"仅接收已校验的 PurchaseOrder 对象，实际为 {type(purchase_order).__name__}"
            )

        key = purchase_order.idempotency_key
        with self._lock:
            existing = self._by_key.get(key)
            if existing is None:
                # 先经由 03-D 状态机完成 DRAFT -> PENDING；失败时不推进序号且不写入任何记录。
                initial_state = transition_approval_state(
                    ApprovalState.DRAFT, ApprovalAction.SUBMIT
                )
                next_sequence = self._sequence + 1
                approval_id = f"SIM-APR-{next_sequence:04d}"
                record = ApprovalRecord(
                    approval_id=approval_id,
                    idempotency_key=key,
                    purchase_order=purchase_order,
                    state=initial_state,
                )
                receipt = ControlPlaneIntakeReceipt(
                    status=ControlPlaneIntakeStatus.PENDING_APPROVAL,
                    purchase_order=purchase_order,
                    approval_id=approval_id,
                    reused=False,
                    message="模拟控制面已受理，采购单进入 pending_approval 待审批状态",
                )
                self._sequence = next_sequence
                self._by_key[key] = receipt
                self._records_by_approval_id[approval_id] = record
                return receipt

            diff_fields = _diff_business_fields(existing.purchase_order, purchase_order)
            if not diff_fields:
                return ControlPlaneIntakeReceipt(
                    status=ControlPlaneIntakeStatus.PENDING_APPROVAL,
                    purchase_order=existing.purchase_order,
                    approval_id=existing.approval_id,
                    reused=True,
                    message="幂等键与业务字段一致，已复用原模拟审批引用",
                )

            return ControlPlaneIntakeReceipt(
                status=ControlPlaneIntakeStatus.CONFLICT,
                purchase_order=existing.purchase_order,
                approval_id=None,
                reused=False,
                message=(
                    f"idempotency_conflict：幂等键 {key!r} 已存在审批受理记录，"
                    f"冲突字段：{'、'.join(diff_fields)}，未覆盖或新增审批记录"
                ),
            )

    def get_by_idempotency_key(self, idempotency_key: str) -> ControlPlaneIntakeReceipt | None:
        with self._lock:
            return self._by_key.get(idempotency_key)

    def get_approval_record(self, approval_id: str) -> ApprovalRecord | None:
        """按审批引用查询内存审批记录；未知引用返回 None。"""
        with self._lock:
            return self._records_by_approval_id.get(approval_id)

    def approval_record_count(self) -> int:
        with self._lock:
            return len(self._records_by_approval_id)

    def decide_approval(
        self,
        approval_id: str,
        action: ApprovalAction,
        *,
        authorized: bool | None = None,
    ) -> ApprovalRecord:
        """对 PENDING 审批记录执行首次批准或驳回（03-F，同一锁内原子校验、迁移与更新）。"""
        if not isinstance(action, ApprovalAction) or action not in (
            ApprovalAction.APPROVE,
            ApprovalAction.REJECT,
        ):
            raise InvalidApprovalTransitionError(
                f"首次审批决定仅允许操作 approve 或 reject，实际为 {action!r}"
            )

        with self._lock:
            record = (
                self._records_by_approval_id.get(approval_id)
                if type(approval_id) is str
                else None
            )
            if record is None:
                raise ApprovalRecordNotFoundError(
                    f"未知的审批编号：{approval_id!r}，未创建新记录或修改数据"
                )
            if record.state is not ApprovalState.PENDING:
                raise InvalidApprovalTransitionError(
                    f"审批记录 {approval_id} 当前状态为 {record.state.value}，"
                    "首次审批决定仅接受 PENDING 状态，禁止重复决定或撤回"
                )

            # 复用 03-D 状态机校验授权并计算目标状态，禁止直接赋值目标状态。
            next_state = transition_approval_state(
                record.state, action, authorized=authorized
            )
            updated = ApprovalRecord(
                approval_id=record.approval_id,
                idempotency_key=record.idempotency_key,
                purchase_order=record.purchase_order,
                state=next_state,
            )
            self._records_by_approval_id[approval_id] = updated
            return updated

    def list_all(self) -> list[ControlPlaneIntakeReceipt]:
        with self._lock:
            return list(self._by_key.values())

    def count(self) -> int:
        with self._lock:
            return len(self._by_key)
