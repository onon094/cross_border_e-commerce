"""FR-032 审批状态机（控制面领域层纯规则）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》§8.2.14、§9.2.5：
  - 五种审批状态：DRAFT / PENDING / APPROVED / REJECTED / EXECUTED；
  - 四种操作：submit / approve / reject / execute；
  - 合法主流程：DRAFT → PENDING → APPROVED → EXECUTED；
  - 执行前三个状态（DRAFT / PENDING / APPROVED）均允许驳回至 REJECTED；
  - REJECTED 与 EXECUTED 为终态，禁止继续流转；
  - 未批准即执行、重复批准、重复执行、越权或缺失授权均抛明确异常；
- 工程约定：
  - 批准及驳回必须传入外部布尔授权判定 `authorized=True`，缺失或未授权一律拒绝；
  - 禁止调用方绕过规则直接指定目标状态；
  - 纯函数实现，失败抛异常且原状态保持不变；
  - EXECUTED 仅表示状态迁移结果，不执行真实采购或写 ERP，不接入受理服务。
"""

from __future__ import annotations

from enum import Enum


class ApprovalState(str, Enum):
    """五种审批状态（与需求书 §8.2.14 / §9.2.5 一致）。"""

    DRAFT = "DRAFT"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXECUTED = "EXECUTED"


class ApprovalAction(str, Enum):
    """四种审批操作。"""

    SUBMIT = "submit"
    APPROVE = "approve"
    REJECT = "reject"
    EXECUTE = "execute"


class ApprovalStateMachineError(ValueError):
    """审批状态机异常基类。"""


class InvalidApprovalTransitionError(ApprovalStateMachineError):
    """非法状态迁移、终态流转、未批准执行或未知状态/操作异常。"""


class UnauthorizedApprovalActionError(ApprovalStateMachineError):
    """批准或驳回操作缺少授权或未获授权异常。"""


_TERMINAL_STATES = frozenset({ApprovalState.REJECTED, ApprovalState.EXECUTED})
_AUTH_REQUIRED_ACTIONS = frozenset({ApprovalAction.APPROVE, ApprovalAction.REJECT})

_ALLOWED_TRANSITIONS: dict[tuple[ApprovalState, ApprovalAction], ApprovalState] = {
    (ApprovalState.DRAFT, ApprovalAction.SUBMIT): ApprovalState.PENDING,
    (ApprovalState.DRAFT, ApprovalAction.REJECT): ApprovalState.REJECTED,
    (ApprovalState.PENDING, ApprovalAction.APPROVE): ApprovalState.APPROVED,
    (ApprovalState.PENDING, ApprovalAction.REJECT): ApprovalState.REJECTED,
    (ApprovalState.APPROVED, ApprovalAction.REJECT): ApprovalState.REJECTED,
    (ApprovalState.APPROVED, ApprovalAction.EXECUTE): ApprovalState.EXECUTED,
}


def transition_approval_state(
    current_state: ApprovalState,
    action: ApprovalAction,
    *,
    authorized: bool | None = None,
) -> ApprovalState:
    """校验合法性与授权后返回下一审批状态（纯函数，失败抛异常不改变原状态）。"""
    if not isinstance(current_state, ApprovalState):
        raise InvalidApprovalTransitionError(f"未知的审批状态：{current_state!r}")
    if not isinstance(action, ApprovalAction):
        raise InvalidApprovalTransitionError(f"未知的审批操作：{action!r}")

    next_state = _ALLOWED_TRANSITIONS.get((current_state, action))
    if next_state is None:
        if current_state in _TERMINAL_STATES:
            raise InvalidApprovalTransitionError(
                f"终态 {current_state.value} 禁止执行操作 {action.value}，禁止继续流转"
            )
        if action is ApprovalAction.EXECUTE:
            raise InvalidApprovalTransitionError(
                f"未批准禁止执行：当前状态 {current_state.value} 不允许执行操作 {action.value}"
            )
        if current_state is ApprovalState.APPROVED and action is ApprovalAction.APPROVE:
            raise InvalidApprovalTransitionError(
                f"禁止重复批准：当前状态已为 {current_state.value}"
            )
        raise InvalidApprovalTransitionError(
            f"非法状态迁移：当前状态 {current_state.value} 不允许执行操作 {action.value}"
        )

    if action in _AUTH_REQUIRED_ACTIONS:
        if authorized is None:
            raise UnauthorizedApprovalActionError(
                f"操作 {action.value} 缺少外部授权判定（authorized=None），已拒绝"
            )
        if type(authorized) is not bool:
            raise UnauthorizedApprovalActionError(
                f"操作 {action.value} 授权判定必须为布尔值，实际为 {authorized!r}，已拒绝"
            )
        if authorized is False:
            raise UnauthorizedApprovalActionError(
                f"越权操作：未获授权，禁止在状态 {current_state.value} 执行 {action.value}"
            )

    return next_state
