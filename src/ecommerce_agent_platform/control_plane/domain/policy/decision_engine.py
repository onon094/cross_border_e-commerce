"""FR-030 风险分级与 FR-031 策略判定引擎（控制面自治矩阵）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》§8.2.12、§8.2.13、§9.2.4、§9.2.6；
- D-2026-1226-01 超预算强制升级审批：
  - 超预算时风险等级至少为 MEDIUM（小额 <1 万元也不得为 LOW / auto）；
  - 原 HIGH（>50 万元）不得降级，必须维持 multi_approval；
- 安全底线：
  - 付款（payment）始终 deny；
  - 只读（read_only）始终 auto；
  - 多级审批角色链固定顺序：purchase_manager → finance → director。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from ecommerce_agent_platform.share.money import to_decimal

POLICY_VERSION = "sc-policy-v1.0"

LOW_MAX_EXCLUSIVE_CNY = Decimal("10000")
MEDIUM_MAX_INCLUSIVE_CNY = Decimal("500000")

SINGLE_APPROVAL_ROLES: tuple[str, ...] = ("purchase_manager",)
MULTI_APPROVAL_ROLES: tuple[str, ...] = ("purchase_manager", "finance", "director")

ROLE_LABELS_ZH: dict[str, str] = {
    "planner": "计划员（模拟）",
    "purchase_manager": "采购经理",
    "finance": "财务",
    "director": "负责人",
    "system_policy": "控制面策略引擎",
    "mock_erp": "模拟 ERP",
}


class RiskLevel(str, Enum):
    """风险等级（FR-030）。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ActionType(str, Enum):
    """控制面受控动作类型。"""

    READ_ONLY = "read_only"
    PURCHASE_ORDER = "purchase_order"
    PAYMENT = "payment"


class AutonomyMode(str, Enum):
    """自治档位（§9.2.6）。"""

    ASSIST = "assist"
    SEMI_AUTO = "semi_auto"
    AUTO = "auto"


class PolicyDecisionKind(str, Enum):
    """策略判定结论（FR-031）。"""

    AUTO = "auto"
    APPROVAL = "approval"
    MULTI_APPROVAL = "multi_approval"
    DENY = "deny"


@dataclass(frozen=True)
class ActionIntent:
    """提交给控制面策略判定点的动作意图。"""

    action_type: ActionType
    amount_cny: Decimal | int | str | None
    idempotency_key: str
    reversibility: bool
    over_budget: bool = False
    object_ref: str = ""


@dataclass(frozen=True)
class PolicyDecision:
    """控制面策略判定输出。"""

    decision: PolicyDecisionKind
    risk_level: RiskLevel
    required_roles: tuple[str, ...]
    policy_version: str
    reason: str


def assess_risk_level(
    amount_cny: Decimal | int | str | None,
    *,
    action_type: ActionType,
    over_budget: bool = False,
) -> RiskLevel:
    """按 FR-030 与 §9.2.4 评估动作风险等级（精确 Decimal 比较，不提前舍入）。"""
    if not isinstance(action_type, ActionType):
        raise ValueError(f"未知的动作类型：{action_type!r}")
    if type(over_budget) is not bool:
        raise ValueError(f"over_budget 必须为布尔值，实际为 {over_budget!r}")

    if action_type is ActionType.READ_ONLY:
        return RiskLevel.LOW
    if action_type is ActionType.PAYMENT:
        return RiskLevel.HIGH

    if amount_cny is None:
        raise ValueError("采购动作金额缺失（None），禁止默认按 LOW 放行")
    amount = to_decimal(amount_cny)
    if amount <= Decimal("0"):
        raise ValueError(f"采购动作金额必须大于 0（当前输入：{amount_cny!r}），禁止默认按 LOW 放行")

    return purchase_risk(amount, LOW_MAX_EXCLUSIVE_CNY, MEDIUM_MAX_INCLUSIVE_CNY, over_budget=over_budget)


def purchase_risk(amount: Decimal, low: Decimal, high: Decimal, *, over_budget: bool) -> RiskLevel:
    """Shared threshold boundaries for policy replay and the default purchase policy."""
    if not (amount > 0 and 0 < low < high):
        raise ValueError("金额和审批起点必须为正，两个阈值必须递增")
    if amount > high:
        return RiskLevel.HIGH
    if amount >= low:
        return RiskLevel.MEDIUM
    # D-2026-1226-01：小额超预算强制至少按 MEDIUM 处理，杜绝低风险自动放行。
    if over_budget:
        return RiskLevel.MEDIUM
    return RiskLevel.LOW


def evaluate_policy(
    intent: ActionIntent,
    *,
    autonomy_mode: AutonomyMode = AutonomyMode.SEMI_AUTO,
) -> PolicyDecision:
    """按 §9.2.6 自治矩阵与安全底线执行确定性策略判定。"""
    if not isinstance(intent, ActionIntent):
        raise TypeError(f"intent 必须为 ActionIntent，实际为 {type(intent).__name__}")
    if not isinstance(autonomy_mode, AutonomyMode):
        raise ValueError(f"未知的自治档位：{autonomy_mode!r}")

    if intent.action_type is ActionType.PAYMENT:
        return PolicyDecision(
            decision=PolicyDecisionKind.DENY,
            risk_level=RiskLevel.HIGH,
            required_roles=(),
            policy_version=POLICY_VERSION,
            reason="安全底线：付款动作始终 deny，禁止自动或模拟发起真实付款。",
        )

    if intent.action_type is ActionType.READ_ONLY:
        return PolicyDecision(
            decision=PolicyDecisionKind.AUTO,
            risk_level=RiskLevel.LOW,
            required_roles=(),
            policy_version=POLICY_VERSION,
            reason="只读查询动作始终 auto，不触发写操作审批。",
        )

    risk_level = assess_risk_level(
        intent.amount_cny,
        action_type=intent.action_type,
        over_budget=intent.over_budget,
    )
    over_budget_note = "（含超预算风险 budget_conflict，强制至少人工审批）" if intent.over_budget else ""

    if autonomy_mode is AutonomyMode.ASSIST:
        return PolicyDecision(
            decision=PolicyDecisionKind.DENY,
            risk_level=risk_level,
            required_roles=(),
            policy_version=POLICY_VERSION,
            reason=f"自治档位为辅助（只读），写操作采购单（风险 {risk_level.value}）判定 deny。",
        )

    if risk_level is RiskLevel.HIGH:
        return PolicyDecision(
            decision=PolicyDecisionKind.MULTI_APPROVAL,
            risk_level=risk_level,
            required_roles=MULTI_APPROVAL_ROLES,
            policy_version=POLICY_VERSION,
            reason=f"高风险采购单（> 500,000 元），强制多级审批：采购经理 → 财务 → 负责人{over_budget_note}。",
        )

    if risk_level is RiskLevel.MEDIUM:
        return PolicyDecision(
            decision=PolicyDecisionKind.APPROVAL,
            risk_level=risk_level,
            required_roles=SINGLE_APPROVAL_ROLES,
            policy_version=POLICY_VERSION,
            reason=f"中风险采购单，需人工审批：采购经理{over_budget_note}。",
        )

    # risk_level == LOW（金额 < 10,000 元且未超预算）
    if autonomy_mode is AutonomyMode.AUTO:
        return PolicyDecision(
            decision=PolicyDecisionKind.AUTO,
            risk_level=risk_level,
            required_roles=(),
            policy_version=POLICY_VERSION,
            reason="自治档位为 auto 且低风险未超预算，策略允许自动执行（仍受采购单本地留痕约束）。",
        )

    return PolicyDecision(
        decision=PolicyDecisionKind.APPROVAL,
        risk_level=risk_level,
        required_roles=SINGLE_APPROVAL_ROLES,
        policy_version=POLICY_VERSION,
        reason="半自动档位下低风险采购写操作仍需采购经理审批。",
    )
