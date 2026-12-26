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
from decimal import Decimal
from enum import Enum

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
    InvalidApprovalTransitionError,
    UnauthorizedApprovalActionError,
    transition_approval_state,
)
from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import (
    POLICY_VERSION,
)


class ApprovalRecordNotFoundError(LookupError):
    """按审批编号查询或决策时未找到记录。"""


class ControlPlaneIntakeStatus(str, Enum):
    """模拟控制面受理结果状态（03-C 阶段仅允许待审批受理或幂等冲突）。"""

    PENDING_APPROVAL = "pending_approval"
    CONFLICT = "idempotency_conflict"


class PolicyIntakeStatus(str, Enum):
    """策略受理与重放结果状态（MVP 阶段重放如实返回当前真实审批状态）。"""

    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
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
class PolicyIntakeReceipt:
    """支持策略元数据与真实状态重放的模拟控制面受理回执。"""

    status: PolicyIntakeStatus
    purchase_order: PurchaseOrder
    approval_id: str | None
    reused: bool
    message: str = ""
    record_state: ApprovalState | None = None


@dataclass(frozen=True)
class ApprovalRecord:
    """模拟控制面审批记录（向后兼容 03-E/F，并支持多级审批链与执行状态追踪）。"""

    approval_id: str
    idempotency_key: str
    purchase_order: PurchaseOrder
    state: ApprovalState
    required_roles: tuple[str, ...] = ("purchase_manager",)
    approved_roles: tuple[str, ...] = ()
    rejected_by_role: str | None = None
    policy_version: str = POLICY_VERSION
    risk_level: str = "low"
    route: str = "approval"
    executed_po_id: str | None = None
    over_budget: bool = False
    budget_cny: Decimal | None = None
    reason_note: str = ""

    @property
    def next_required_role(self) -> str | None:
        """返回下一待审批角色；非 PENDING 或已完成全部层级时返回 None。"""
        if self.state is not ApprovalState.PENDING:
            return None
        if len(self.approved_roles) >= len(self.required_roles):
            return None
        return self.required_roles[len(self.approved_roles)]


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

    def _map_state_to_policy_intake_status(self, state: ApprovalState) -> PolicyIntakeStatus:
        if state is ApprovalState.APPROVED:
            return PolicyIntakeStatus.APPROVED
        if state is ApprovalState.REJECTED:
            return PolicyIntakeStatus.REJECTED
        if state is ApprovalState.EXECUTED:
            return PolicyIntakeStatus.EXECUTED
        return PolicyIntakeStatus.PENDING_APPROVAL

    def submit_purchase_order_with_policy(
        self,
        purchase_order: PurchaseOrder,
        *,
        required_roles: tuple[str, ...] = ("purchase_manager",),
        risk_level: str = "low",
        route: str = "approval",
        over_budget: bool = False,
        budget_cny: Decimal | None = None,
        policy_version: str = POLICY_VERSION,
        reason_note: str = "",
    ) -> PolicyIntakeReceipt:
        """支持策略元数据、预算幂等比对及真实状态重放的模拟控制面受理入口。

        重放规则（Alpha Q5 / B-25 / B-26）：
        - 同幂等键且业务字段（含 budget_cny）一致时，返回原审批编号与**当前最新真实状态**；
        - 已驳回（REJECTED）绝不重置为 PENDING_APPROVAL，也绝不创建新审批单。
        """
        if not isinstance(purchase_order, PurchaseOrder):
            raise TypeError(
                f"仅接收已校验的 PurchaseOrder 对象，实际为 {type(purchase_order).__name__}"
            )
        if not required_roles or any(type(r) is not str or not r.strip() for r in required_roles):
            raise ValueError("required_roles 必须为非空角色名元组")

        key = purchase_order.idempotency_key
        with self._lock:
            existing = self._by_key.get(key)
            if existing is None:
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
                    required_roles=tuple(required_roles),
                    policy_version=policy_version,
                    risk_level=risk_level,
                    route=route,
                    over_budget=bool(over_budget),
                    budget_cny=budget_cny,
                    reason_note=reason_note,
                )
                legacy_receipt = ControlPlaneIntakeReceipt(
                    status=ControlPlaneIntakeStatus.PENDING_APPROVAL,
                    purchase_order=purchase_order,
                    approval_id=approval_id,
                    reused=False,
                    message="模拟控制面已受理，采购单进入 PENDING 待审批状态",
                )
                self._sequence = next_sequence
                self._by_key[key] = legacy_receipt
                self._records_by_approval_id[approval_id] = record
                return PolicyIntakeReceipt(
                    status=PolicyIntakeStatus.PENDING_APPROVAL,
                    purchase_order=purchase_order,
                    approval_id=approval_id,
                    reused=False,
                    message="模拟控制面已受理，采购单进入 PENDING 待审批状态",
                    record_state=initial_state,
                )

            diff_fields = _diff_business_fields(existing.purchase_order, purchase_order)
            current_record = (
                self._records_by_approval_id.get(existing.approval_id)
                if existing.approval_id is not None
                else None
            )
            if (
                current_record is not None
                and current_record.budget_cny is not None
                and budget_cny is not None
                and current_record.budget_cny != budget_cny
            ):
                diff_fields.append("budget_cny")

            if diff_fields:
                return PolicyIntakeReceipt(
                    status=PolicyIntakeStatus.CONFLICT,
                    purchase_order=existing.purchase_order,
                    approval_id=None,
                    reused=False,
                    message=(
                        f"idempotency_conflict：幂等键 {key!r} 已存在审批记录，"
                        f"冲突字段：{'、'.join(diff_fields)}，未覆盖或新增审批记录"
                    ),
                    record_state=current_record.state if current_record is not None else None,
                )

            actual_state = (
                current_record.state if current_record is not None else ApprovalState.PENDING
            )
            return PolicyIntakeReceipt(
                status=self._map_state_to_policy_intake_status(actual_state),
                purchase_order=existing.purchase_order,
                approval_id=existing.approval_id,
                reused=True,
                message=f"幂等键命中：已复用原审批引用 {existing.approval_id}，当前真实状态为 {actual_state.value}",
                record_state=actual_state,
            )

    def advance_approval(
        self,
        approval_id: str,
        action: ApprovalAction,
        *,
        actor_role: str,
        authorized: bool | None = None,
        note: str = "",
    ) -> ApprovalRecord:
        """按严格角色顺序推进单级或多级审批（禁止跳级、终态禁止再流转）。"""
        if not isinstance(action, ApprovalAction) or action not in (
            ApprovalAction.APPROVE,
            ApprovalAction.REJECT,
        ):
            raise InvalidApprovalTransitionError(
                f"审批推进仅允许 approve 或 reject，实际为 {action!r}"
            )
        if type(actor_role) is not str or not actor_role.strip():
            raise UnauthorizedApprovalActionError("审批角色 actor_role 缺失或为空，已拒绝")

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
                    "仅 PENDING 状态允许继续审批或驳回，禁止重开或覆盖终态"
                )

            expected_role = record.next_required_role
            if expected_role is None or actor_role != expected_role:
                raise UnauthorizedApprovalActionError(
                    f"越权或跳级审批：当前应由角色 {expected_role!r} 操作，实际为 {actor_role!r}"
                )

            if action is ApprovalAction.REJECT:
                next_state = transition_approval_state(
                    record.state, ApprovalAction.REJECT, authorized=authorized
                )
                updated = ApprovalRecord(
                    approval_id=record.approval_id,
                    idempotency_key=record.idempotency_key,
                    purchase_order=record.purchase_order,
                    state=next_state,
                    required_roles=record.required_roles,
                    approved_roles=record.approved_roles,
                    rejected_by_role=actor_role,
                    policy_version=record.policy_version,
                    risk_level=record.risk_level,
                    route=record.route,
                    executed_po_id=record.executed_po_id,
                    over_budget=record.over_budget,
                    budget_cny=record.budget_cny,
                    reason_note=note or record.reason_note,
                )
                self._records_by_approval_id[approval_id] = updated
                return updated

            # APPROVE：校验授权（单级或末级经状态机迁往 APPROVED；中间层级保持 PENDING）
            if authorized is None or type(authorized) is not bool or authorized is False:
                transition_approval_state(
                    record.state, ApprovalAction.APPROVE, authorized=authorized
                )

            new_approved_roles = record.approved_roles + (actor_role,)
            if len(new_approved_roles) == len(record.required_roles):
                next_state = transition_approval_state(
                    record.state, ApprovalAction.APPROVE, authorized=True
                )
            else:
                next_state = ApprovalState.PENDING

            updated = ApprovalRecord(
                approval_id=record.approval_id,
                idempotency_key=record.idempotency_key,
                purchase_order=record.purchase_order,
                state=next_state,
                required_roles=record.required_roles,
                approved_roles=new_approved_roles,
                rejected_by_role=None,
                policy_version=record.policy_version,
                risk_level=record.risk_level,
                route=record.route,
                executed_po_id=record.executed_po_id,
                over_budget=record.over_budget,
                budget_cny=record.budget_cny,
                reason_note=note or record.reason_note,
            )
            self._records_by_approval_id[approval_id] = updated
            return updated

    def mark_executed(self, approval_id: str, *, po_id: str) -> ApprovalRecord:
        """经 03-D 状态机将已全额批准的审批单推进至终态 EXECUTED 并绑定模拟 PO 号。"""
        if type(po_id) is not str or not po_id.strip():
            raise ValueError("执行落账必须提供有效模拟 PO 号")
        with self._lock:
            record = (
                self._records_by_approval_id.get(approval_id)
                if type(approval_id) is str
                else None
            )
            if record is None:
                raise ApprovalRecordNotFoundError(
                    f"未知的审批编号：{approval_id!r}，无法标记执行"
                )
            next_state = transition_approval_state(record.state, ApprovalAction.EXECUTE)
            updated = ApprovalRecord(
                approval_id=record.approval_id,
                idempotency_key=record.idempotency_key,
                purchase_order=record.purchase_order,
                state=next_state,
                required_roles=record.required_roles,
                approved_roles=record.approved_roles,
                rejected_by_role=record.rejected_by_role,
                policy_version=record.policy_version,
                risk_level=record.risk_level,
                route=record.route,
                executed_po_id=po_id,
                over_budget=record.over_budget,
                budget_cny=record.budget_cny,
                reason_note=record.reason_note,
            )
            self._records_by_approval_id[approval_id] = updated
            return updated

    def list_all(self) -> list[ControlPlaneIntakeReceipt]:
        with self._lock:
            return list(self._by_key.values())

    def count(self) -> int:
        with self._lock:
            return len(self._by_key)
