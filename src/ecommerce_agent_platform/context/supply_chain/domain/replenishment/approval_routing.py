"""FR-023 补货审批路由金额分档（领域层纯规则模块）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》FR-023 与 §9.2.4 风险分级审批规则：
  - 货值 < 10,000 元 → auto（自动执行，无审批链）
  - 10,000 元 ≤ 货值 ≤ 500,000 元 → approval（人工审批：采购经理）
  - 货值 > 500,000 元 → multi_approval（多级审批：采购经理 + 财务 + 负责人）
- 说明：§15.1.2.2 示例中的 4800 → approval 与 §9.2.4 冲突，本模块严格以 §9.2.4 为准；
  本模块仅返回路由标记，不分配具体人员、不发起审批、不授权执行、不接入试算或控制面。
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum

from ecommerce_agent_platform.share.money import to_decimal

AUTO_MAX_EXCLUSIVE_CNY = Decimal("10000")
APPROVAL_MAX_INCLUSIVE_CNY = Decimal("500000")


class ApprovalRoute(str, Enum):
    """审批路由标记枚举（继承 str，与项目既有领域枚举保持一致）。"""

    AUTO = "auto"
    APPROVAL = "approval"
    MULTI_APPROVAL = "multi_approval"


def determine_approval_route(cargo_value_cny: Decimal | int | str | float) -> ApprovalRoute:
    """按 §9.2.4 金额档位为已通过试算且需补货的正人民币货值判定审批路由。

    防御性校验约定：
    - 缺失（None）、布尔值、非有限数（NaN / Infinity）、非法类型/文本或非正金额（≤ 0）
      均抛出 ValueError 明确拒绝，禁止默认返回 auto。
    - 阈值比较使用精确 Decimal 值，不做预先四舍五入。
    """
    if cargo_value_cny is None:
        raise ValueError("货值金额缺失（None），禁止默认自动通过（auto）")

    amount = to_decimal(cargo_value_cny)
    if amount <= Decimal("0"):
        raise ValueError(f"货值金额必须大于 0（当前输入：{cargo_value_cny!r}），禁止默认自动通过（auto）")

    if amount < AUTO_MAX_EXCLUSIVE_CNY:
        return ApprovalRoute.AUTO
    if amount <= APPROVAL_MAX_INCLUSIVE_CNY:
        return ApprovalRoute.APPROVAL
    return ApprovalRoute.MULTI_APPROVAL


def determine_effective_approval_route(
    cargo_value_cny: Decimal | int | str | float,
    *,
    over_budget: bool = False,
) -> ApprovalRoute:
    """结合超预算风险（D-2026-1226-01）判定最终生效审批路由。

    规则：
    - 先调用 determine_approval_route 保持金额档位校验与精度一致；
    - 若 over_budget=True：原 auto 强制升级为 approval；原 approval / multi_approval 绝不降级。
    """
    if type(over_budget) is not bool:
        raise ValueError(f"over_budget 必须为布尔值，实际为 {over_budget!r}")

    base_route = determine_approval_route(cargo_value_cny)
    if over_budget and base_route is ApprovalRoute.AUTO:
        return ApprovalRoute.APPROVAL
    return base_route
