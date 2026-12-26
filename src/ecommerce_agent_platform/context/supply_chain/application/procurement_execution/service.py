"""采购订单登记与模拟控制面提交编排服务（03-C｜FR-027）。

流程：
1. 复用 03-B 内存采购单仓储原子登记；若发生 idempotency_conflict，立即停止，不调用控制面；
2. 使用权威登记后的采购单提交至模拟控制面受理入口，获得独立回执；
3. 若控制面受理异常，绝不伪造成功或审批引用，保留本地已登记记录，允许使用原幂等键重试恢复；
4. 原始 PurchaseOrder 对象全程保持 pending_control_plane、approval_id=None 不变。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_purchase_order_repository import (
    InMemoryPurchaseOrderRepository,
    PurchaseOrderRegistrationStatus,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (
    ControlPlaneIntakeReceipt,
    ControlPlaneIntakeStatus,
)


class ApprovalIntakePort(Protocol):
    """控制面受理端口协议（便于测试注入临时故障替身）。"""

    def submit_purchase_order(self, purchase_order: PurchaseOrder) -> ControlPlaneIntakeReceipt:
        ...


class PurchaseOrderSubmissionStatus(str, Enum):
    """采购单提交编排最终结果状态。"""

    PENDING_APPROVAL = "pending_approval"
    CONFLICT = "idempotency_conflict"
    SUBMISSION_FAILED = "submission_failed"


@dataclass(frozen=True)
class PurchaseOrderSubmissionResult:
    """采购单登记与控制面提交编排回执。"""

    status: PurchaseOrderSubmissionStatus
    purchase_order: PurchaseOrder
    approval_id: str | None
    registration_reused: bool
    intake_reused: bool
    message: str = ""


class ProcurementSubmissionService:
    """编排 03-B 内存仓储登记与模拟控制面审批受理。"""

    def __init__(
        self,
        po_repository: InMemoryPurchaseOrderRepository,
        control_plane: ApprovalIntakePort,
    ) -> None:
        self._po_repository = po_repository
        self._control_plane = control_plane

    def submit(self, purchase_order: PurchaseOrder) -> PurchaseOrderSubmissionResult:
        """执行本地登记并提交模拟控制面；冲突即停，受理失败显式返回且支持原键重试。"""
        reg = self._po_repository.register(purchase_order)
        if reg.status is PurchaseOrderRegistrationStatus.CONFLICT:
            return PurchaseOrderSubmissionResult(
                status=PurchaseOrderSubmissionStatus.CONFLICT,
                purchase_order=reg.purchase_order,
                approval_id=None,
                registration_reused=False,
                intake_reused=False,
                message=reg.message,
            )

        try:
            intake = self._control_plane.submit_purchase_order(reg.purchase_order)
        except Exception as exc:
            # 登记成功不等于控制面已受理；显式返回失败，允许调用方用原键重试恢复。
            return PurchaseOrderSubmissionResult(
                status=PurchaseOrderSubmissionStatus.SUBMISSION_FAILED,
                purchase_order=reg.purchase_order,
                approval_id=None,
                registration_reused=reg.reused,
                intake_reused=False,
                message=(
                    "本地采购单已登记，控制面受理结果暂未确认，请使用原幂等键重试"
                    f"（异常：{exc}）"
                ),
            )

        if intake.status is ControlPlaneIntakeStatus.CONFLICT:
            return PurchaseOrderSubmissionResult(
                status=PurchaseOrderSubmissionStatus.CONFLICT,
                purchase_order=intake.purchase_order,
                approval_id=None,
                registration_reused=reg.reused,
                intake_reused=False,
                message=intake.message,
            )

        if not intake.approval_id:
            return PurchaseOrderSubmissionResult(
                status=PurchaseOrderSubmissionStatus.SUBMISSION_FAILED,
                purchase_order=reg.purchase_order,
                approval_id=None,
                registration_reused=reg.reused,
                intake_reused=False,
                message="模拟控制面未返回有效审批引用，已按受理失败处理",
            )

        return PurchaseOrderSubmissionResult(
            status=PurchaseOrderSubmissionStatus.PENDING_APPROVAL,
            purchase_order=reg.purchase_order,
            approval_id=intake.approval_id,
            registration_reused=reg.reused,
            intake_reused=intake.reused,
            message=intake.message,
        )
