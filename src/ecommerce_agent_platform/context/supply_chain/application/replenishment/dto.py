"""补货试算应用层命令与结果 DTO。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.approval_routing import (
    ApprovalRoute,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    ReplenishmentCalculation,
    ReplenishmentDraft,
    SkuReplenishmentSnapshot,
)


@dataclass(frozen=True)
class SimulateReplenishmentCommand:
    """单商品补货试算命令。

    支持两种输入来源：
    1. 通过 snapshot_id 从快照仓储读取（页面演示常用）；
    2. 直接传入完整 snapshot 对象（单元/集成测试常用）。
    """

    idempotency_key: str
    snapshot_id: str | None = None
    snapshot: SkuReplenishmentSnapshot | None = None
    lead_time_days_override: int | None = None
    safety_days_override: int | None = None
    budget_cny_override: Decimal | None = None


@dataclass(frozen=True)
class ReplenishmentSimulationResult:
    """补货试算应用层返回结果。"""

    idempotency_key: str
    calculation: ReplenishmentCalculation
    draft: ReplenishmentDraft | None
    draft_created: bool
    is_idempotent_replay: bool
    draft_count: int
    existing_conflict_draft: ReplenishmentDraft | None = None
    approval_route: ApprovalRoute | None = None
    simulation_notice: str = "模拟试算，未下单（本轮仅本地试算，草稿仅存当前进程/会话内存，禁止对外写入）"
    risk_reasons: tuple[str, ...] = ()
    over_budget_amount_cny: Decimal | None = None
    status_badge_label: str | None = None
