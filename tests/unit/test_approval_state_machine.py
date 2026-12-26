"""03-D｜FR-032 审批状态机单元测试（依据需求书 §8.2.14、§9.2.5）。"""

from __future__ import annotations

import pytest

from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
    InvalidApprovalTransitionError,
    UnauthorizedApprovalActionError,
    transition_approval_state,
)

# 5 种状态 × 4 种操作 = 20 种完整组合（当涉及 approve/reject 时传入 authorized=True）
_ALL_20_TRANSITIONS: list[tuple[ApprovalState, ApprovalAction, ApprovalState | None]] = [
    # DRAFT
    (ApprovalState.DRAFT, ApprovalAction.SUBMIT, ApprovalState.PENDING),
    (ApprovalState.DRAFT, ApprovalAction.APPROVE, None),
    (ApprovalState.DRAFT, ApprovalAction.REJECT, ApprovalState.REJECTED),
    (ApprovalState.DRAFT, ApprovalAction.EXECUTE, None),
    # PENDING
    (ApprovalState.PENDING, ApprovalAction.SUBMIT, None),
    (ApprovalState.PENDING, ApprovalAction.APPROVE, ApprovalState.APPROVED),
    (ApprovalState.PENDING, ApprovalAction.REJECT, ApprovalState.REJECTED),
    (ApprovalState.PENDING, ApprovalAction.EXECUTE, None),
    # APPROVED
    (ApprovalState.APPROVED, ApprovalAction.SUBMIT, None),
    (ApprovalState.APPROVED, ApprovalAction.APPROVE, None),
    (ApprovalState.APPROVED, ApprovalAction.REJECT, ApprovalState.REJECTED),
    (ApprovalState.APPROVED, ApprovalAction.EXECUTE, ApprovalState.EXECUTED),
    # REJECTED（终态）
    (ApprovalState.REJECTED, ApprovalAction.SUBMIT, None),
    (ApprovalState.REJECTED, ApprovalAction.APPROVE, None),
    (ApprovalState.REJECTED, ApprovalAction.REJECT, None),
    (ApprovalState.REJECTED, ApprovalAction.EXECUTE, None),
    # EXECUTED（终态）
    (ApprovalState.EXECUTED, ApprovalAction.SUBMIT, None),
    (ApprovalState.EXECUTED, ApprovalAction.APPROVE, None),
    (ApprovalState.EXECUTED, ApprovalAction.REJECT, None),
    (ApprovalState.EXECUTED, ApprovalAction.EXECUTE, None),
]


def test_enums_define_exact_five_states_and_four_actions() -> None:
    """确认仅定义五种审批状态和四种审批操作。"""
    assert [s.value for s in ApprovalState] == ["DRAFT", "PENDING", "APPROVED", "REJECTED", "EXECUTED"]
    assert [a.value for a in ApprovalAction] == ["submit", "approve", "reject", "execute"]


@pytest.mark.parametrize(("current_state", "action", "expected"), _ALL_20_TRANSITIONS)
def test_all_20_state_action_combinations(
    current_state: ApprovalState,
    action: ApprovalAction,
    expected: ApprovalState | None,
) -> None:
    """完整覆盖 5 种状态 × 4 种操作共 20 种组合。"""
    auth = True if action in (ApprovalAction.APPROVE, ApprovalAction.REJECT) else None

    if expected is not None:
        result = transition_approval_state(current_state, action, authorized=auth)
        assert result is expected
    else:
        held_state = current_state
        with pytest.raises(InvalidApprovalTransitionError):
            transition_approval_state(held_state, action, authorized=auth)
        assert held_state is current_state


def test_full_happy_path_draft_to_executed() -> None:
    """完整正常审批流程：DRAFT → PENDING → APPROVED → EXECUTED。"""
    state = ApprovalState.DRAFT
    state = transition_approval_state(state, ApprovalAction.SUBMIT)
    assert state is ApprovalState.PENDING
    state = transition_approval_state(state, ApprovalAction.APPROVE, authorized=True)
    assert state is ApprovalState.APPROVED
    state = transition_approval_state(state, ApprovalAction.EXECUTE)
    assert state is ApprovalState.EXECUTED


@pytest.mark.parametrize("stage", [ApprovalState.DRAFT, ApprovalState.PENDING, ApprovalState.APPROVED])
def test_reject_allowed_from_all_pre_execution_states(stage: ApprovalState) -> None:
    """执行前的三个状态（DRAFT / PENDING / APPROVED）均允许授权驳回至 REJECTED。"""
    assert transition_approval_state(stage, ApprovalAction.REJECT, authorized=True) is ApprovalState.REJECTED


@pytest.mark.parametrize("unapproved", [ApprovalState.DRAFT, ApprovalState.PENDING, ApprovalState.REJECTED])
def test_execute_without_approval_raises_and_keeps_state(unapproved: ApprovalState) -> None:
    """未批准直接执行必须抛出异常，且原状态保持不变。"""
    state = unapproved
    with pytest.raises(InvalidApprovalTransitionError):
        transition_approval_state(state, ApprovalAction.EXECUTE)
    assert state is unapproved


def test_repeat_approve_and_repeat_execute_are_rejected() -> None:
    """禁止重复批准与重复执行。"""
    with pytest.raises(InvalidApprovalTransitionError, match="重复批准"):
        transition_approval_state(ApprovalState.APPROVED, ApprovalAction.APPROVE, authorized=True)
    with pytest.raises(InvalidApprovalTransitionError, match="终态"):
        transition_approval_state(ApprovalState.EXECUTED, ApprovalAction.EXECUTE)


@pytest.mark.parametrize(
    ("current_state", "action"),
    [
        (ApprovalState.PENDING, ApprovalAction.APPROVE),
        (ApprovalState.DRAFT, ApprovalAction.REJECT),
        (ApprovalState.PENDING, ApprovalAction.REJECT),
        (ApprovalState.APPROVED, ApprovalAction.REJECT),
    ],
)
@pytest.mark.parametrize("bad_auth", [False, None, "yes", 1, 0])
def test_approve_and_reject_require_explicit_true_authorization(
    current_state: ApprovalState,
    action: ApprovalAction,
    bad_auth: object,
) -> None:
    """批准及驳回在未授权、缺失授权或非布尔授权时必须拒绝并保持原状态。"""
    held = current_state
    with pytest.raises(UnauthorizedApprovalActionError):
        transition_approval_state(held, action, authorized=bad_auth)  # type: ignore[arg-type]
    assert held is current_state


@pytest.mark.parametrize("bad_state", ["DRAFT", "UNKNOWN", None, 123])
def test_unknown_state_rejected(bad_state: object) -> None:
    """未知或非枚举类型状态必须报错。"""
    with pytest.raises(InvalidApprovalTransitionError, match="未知"):
        transition_approval_state(bad_state, ApprovalAction.SUBMIT)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_action", ["submit", "force_execute", ApprovalState.EXECUTED, None, 123])
def test_unknown_action_rejected(bad_action: object) -> None:
    """未知操作或试图传入目标状态代替操作必须报错。"""
    with pytest.raises(InvalidApprovalTransitionError, match="未知"):
        transition_approval_state(ApprovalState.DRAFT, bad_action)  # type: ignore[arg-type]


def test_caller_cannot_specify_target_state_directly() -> None:
    """禁止调用方绕过流转规则直接传递目标状态参数。"""
    with pytest.raises(TypeError):
        transition_approval_state(  # type: ignore[call-arg]
            ApprovalState.DRAFT,
            ApprovalAction.SUBMIT,
            target_state=ApprovalState.EXECUTED,
        )
