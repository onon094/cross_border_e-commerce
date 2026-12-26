"""补货试算应用服务（组织取数、领域计算与幂等草稿管理）。

职责边界：
- 负责加载快照、合并界面参数覆写、调用领域层确定性计算内核；
- 负责依据 FR-020 / FR-022 执行基于请求标识（幂等键）的内存草稿查重与冲突拦截；
- 不包含任何具体计算公式（公式全部在 domain 层），不依赖 Streamlit 等界面框架。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    ReplenishmentSimulationResult,
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.approval_routing import (
    ApprovalRoute,
    determine_effective_approval_route,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import (
    calculate_replenishment,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    ReplenishmentCalculation,
    ReplenishmentDraft,
    SkuReplenishmentSnapshot,
    StopReason,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.ports import (
    ReplenishmentDraftRepository,
    ReplenishmentSnapshotRepository,
)
from ecommerce_agent_platform.share.money import format_cny, to_decimal


class ReplenishmentSimulationService:
    """单商品补货试算应用服务。"""

    def __init__(
        self,
        draft_repository: ReplenishmentDraftRepository,
        snapshot_repository: ReplenishmentSnapshotRepository | None = None,
    ) -> None:
        self._draft_repository = draft_repository
        self._snapshot_repository = snapshot_repository

    def list_snapshots(self) -> list[SkuReplenishmentSnapshot]:
        """列出可供试算的数据快照。"""
        if self._snapshot_repository is None:
            return []
        return self._snapshot_repository.list_snapshots()

    def get_snapshot(self, snapshot_id: str) -> SkuReplenishmentSnapshot:
        """按标识读取单个数据快照。"""
        if self._snapshot_repository is None:
            raise ValueError("未配置数据快照仓储，无法按 snapshot_id 读取快照")
        return self._snapshot_repository.get_by_id(snapshot_id)

    def list_drafts(self) -> list[ReplenishmentDraft]:
        """列出当前会话/进程内的模拟草稿。"""
        return self._draft_repository.list_all()

    def draft_count(self) -> int:
        """返回当前模拟草稿数量。"""
        return self._draft_repository.count()

    def simulate(self, command: SimulateReplenishmentCommand) -> ReplenishmentSimulationResult:
        """执行一次单商品补货模拟试算。

        幂等与草稿规则：
        1. 计算阶段触发任何停止条件 → 直接返回停止结果，不新建也不改写草稿；
        2. 同一幂等键已存在草稿：
           - 若商品、观察日、建议补货量、货值一致 → 视为原样重试，返回同一草稿，草稿数不变；
           - 若建议补货量（含减为 0）、商品、观察日或货值不一致 → 按 FR-020/FR-022 拦截停止
             （idempotency_conflict），不改写原草稿，不新建草稿；
        3. 新幂等键且净缺口为 0（建议量为 0） → 返回计算通过，不建草稿；
        4. 新幂等键且建议量 > 0 → 保存一条模拟草稿到内存仓储并返回。
        """
        idempotency_key = command.idempotency_key.strip()
        if not idempotency_key:
            raise ValueError("请求标识（idempotency_key）不能为空")

        snapshot = self._resolve_snapshot(command)
        effective_snapshot = self._apply_overrides(snapshot, command)

        # 调用领域层纯计算内核
        calculation = calculate_replenishment(effective_snapshot)

        # 停止条件命中：严格不新建、不改写任何草稿
        if calculation.status == CalculationStatus.STOP:
            return ReplenishmentSimulationResult(
                idempotency_key=idempotency_key,
                calculation=calculation,
                draft=None,
                draft_created=False,
                is_idempotent_replay=False,
                draft_count=self._draft_repository.count(),
            )

        assert calculation.suggested_qty is not None
        assert calculation.suggested_cartons is not None
        assert calculation.cargo_value_cny is not None
        assert calculation.as_of is not None
        assert calculation.target_arrival_date is not None

        # 幂等查重（FR-022）：先检查是否已有同请求标识的草稿
        existing_draft = self._draft_repository.get_by_idempotency_key(idempotency_key)
        if existing_draft is not None:
            return self._resolve_existing_draft(
                idempotency_key=idempotency_key,
                calculation=calculation,
                existing_draft=existing_draft,
            )

        # 净缺口为 0（建议补货量为 0）：不创建草稿
        if calculation.suggested_qty == 0:
            return ReplenishmentSimulationResult(
                idempotency_key=idempotency_key,
                calculation=calculation,
                draft=None,
                draft_created=False,
                is_idempotent_replay=False,
                draft_count=self._draft_repository.count(),
            )

        # 计算生效审批路由（D-2026-1226-01：超预算至少 approval，原 multi_approval 不降级）
        approval_route = self._compute_approval_route(calculation)
        status_badge_label = "超预算，待审批" if calculation.is_over_budget else None

        # 保存新模拟草稿（仅存于当前进程/会话内存；超预算草稿为待提交风险草稿，不自动发起审批）
        new_draft = ReplenishmentDraft(
            draft_id=self._draft_repository.next_draft_id(),
            idempotency_key=idempotency_key,
            sku_key=calculation.sku_key,
            product_name=calculation.product_name,
            store_id=calculation.store_id,
            warehouse_id=calculation.warehouse_id,
            as_of=calculation.as_of,
            target_arrival_date=calculation.target_arrival_date,
            lead_time_days=calculation.lead_time_days,
            safety_days=calculation.safety_days,
            budget_cny=calculation.budget_cny,
            suggested_cartons=calculation.suggested_cartons,
            suggested_qty=calculation.suggested_qty,
            cargo_value_cny=calculation.cargo_value_cny,
            currency=calculation.currency,
            created_at=datetime.now(timezone.utc),
            risk_reasons=calculation.risk_reasons,
            over_budget_amount_cny=calculation.over_budget_amount_cny,
            approval_route=approval_route.value if approval_route is not None else None,
        )
        try:
            self._draft_repository.save(new_draft)
        except ValueError as exc:
            # 并发写入同一幂等键时，另一线程可能已在查重之后抢先落库；
            # 优先读取异常附带的既有草稿（避免额外回查触发同步屏障），再按原幂等规则复用或拦截冲突。
            raced_existing = getattr(exc, "existing_draft", None)
            if not isinstance(raced_existing, ReplenishmentDraft):
                raced_existing = self._draft_repository.get_by_idempotency_key(idempotency_key)
            if raced_existing is not None:
                return self._resolve_existing_draft(
                    idempotency_key=idempotency_key,
                    calculation=calculation,
                    existing_draft=raced_existing,
                )
            raise

        created_steps = calculation.calculation_steps + (
            f"9. 模拟草稿已保存（编号 {new_draft.draft_id}，请求标识 {idempotency_key}"
            f"{'，风险：budget_conflict，待选定供应商后明确送审' if calculation.is_over_budget else ''}）；"
            "注意：仅保存在当前会话内存用于模拟查重，未下单，未写入外部系统。",
        )
        final_calc = replace(calculation, calculation_steps=created_steps)
        return ReplenishmentSimulationResult(
            idempotency_key=idempotency_key,
            calculation=final_calc,
            draft=new_draft,
            draft_created=True,
            is_idempotent_replay=False,
            draft_count=self._draft_repository.count(),
            approval_route=approval_route,
            risk_reasons=final_calc.risk_reasons,
            over_budget_amount_cny=final_calc.over_budget_amount_cny,
            status_badge_label=status_badge_label,
        )

    def _compute_approval_route(
        self,
        calculation: ReplenishmentCalculation,
    ) -> ApprovalRoute | None:
        """仅在试算成功、建议数量 > 0 且整箱后人民币货值 > 0 时调用审批路由函数（含超预算升级）。"""
        if (
            calculation.status != CalculationStatus.OK
            or calculation.suggested_qty is None
            or calculation.suggested_qty <= 0
            or calculation.cargo_value_cny is None
            or calculation.cargo_value_cny <= Decimal("0")
        ):
            return None
        return determine_effective_approval_route(
            calculation.cargo_value_cny,
            over_budget=calculation.is_over_budget,
        )

    def _resolve_existing_draft(
        self,
        *,
        idempotency_key: str,
        calculation: ReplenishmentCalculation,
        existing_draft: ReplenishmentDraft,
    ) -> ReplenishmentSimulationResult:
        """按 FR-020 / FR-022 / Alpha Q5 校验既有同幂等键草稿：含预算在内的字段一致才复用。"""
        is_same_result = (
            existing_draft.sku_key == calculation.sku_key
            and existing_draft.as_of == calculation.as_of
            and existing_draft.target_arrival_date == calculation.target_arrival_date
            and existing_draft.suggested_qty == calculation.suggested_qty
            and existing_draft.cargo_value_cny == calculation.cargo_value_cny
            and existing_draft.budget_cny == calculation.budget_cny
        )
        if is_same_result:
            replay_steps = calculation.calculation_steps + (
                f"9. 幂等校验命中：请求标识「{idempotency_key}」已存在一致的模拟草稿 "
                f"（{existing_draft.draft_id}），直接复用原草稿，未重复创建。",
            )
            replayed_calc = replace(calculation, calculation_steps=replay_steps)
            return ReplenishmentSimulationResult(
                idempotency_key=idempotency_key,
                calculation=replayed_calc,
                draft=existing_draft,
                draft_created=False,
                is_idempotent_replay=True,
                draft_count=self._draft_repository.count(),
                approval_route=self._compute_approval_route(replayed_calc),
                risk_reasons=replayed_calc.risk_reasons,
                over_budget_amount_cny=replayed_calc.over_budget_amount_cny,
                status_badge_label="超预算，待审批" if replayed_calc.is_over_budget else None,
            )

        # 同请求标识但商品/数量/货值/预算冲突：拦截停止且保留原草稿
        conflict_msg = (
            f"请求标识「{idempotency_key}」已关联模拟草稿 {existing_draft.draft_id}"
            f"（商品 {existing_draft.sku_key}，建议量 {existing_draft.suggested_qty} 件，"
            f"货值 {format_cny(existing_draft.cargo_value_cny)}，预算 {format_cny(existing_draft.budget_cny)}），"
            f"与本次试算结果（商品 {calculation.sku_key}，建议量 {calculation.suggested_qty} 件，"
            f"货值 {format_cny(calculation.cargo_value_cny)}，预算 {format_cny(calculation.budget_cny)}）冲突；"
            "按 FR-020 / FR-022 / Alpha Q5 停止试算，原草稿保持不变，未新建草稿。"
        )
        conflict_steps = calculation.calculation_steps + (f"9. 【幂等冲突拦截】{conflict_msg}",)
        stopped_calc = replace(
            calculation,
            status=CalculationStatus.STOP,
            stop_reason=StopReason.IDEMPOTENCY_CONFLICT,
            stop_message=conflict_msg,
            calculation_steps=conflict_steps,
        )
        return ReplenishmentSimulationResult(
            idempotency_key=idempotency_key,
            calculation=stopped_calc,
            draft=None,
            draft_created=False,
            is_idempotent_replay=False,
            draft_count=self._draft_repository.count(),
            existing_conflict_draft=existing_draft,
        )

    def _resolve_snapshot(self, command: SimulateReplenishmentCommand) -> SkuReplenishmentSnapshot:
        if command.snapshot is not None:
            return command.snapshot
        if command.snapshot_id is not None:
            return self.get_snapshot(command.snapshot_id)
        raise ValueError("必须提供 snapshot 或 snapshot_id")

    def _apply_overrides(
        self,
        snapshot: SkuReplenishmentSnapshot,
        command: SimulateReplenishmentCommand,
    ) -> SkuReplenishmentSnapshot:
        rule = snapshot.rule
        new_lead_time = (
            command.lead_time_days_override
            if command.lead_time_days_override is not None
            else rule.lead_time_days
        )
        new_safety_days = (
            command.safety_days_override
            if command.safety_days_override is not None
            else rule.safety_days
        )
        new_budget = (
            to_decimal(command.budget_cny_override)
            if command.budget_cny_override is not None
            else rule.budget_cny
        )
        updated_rule = replace(
            rule,
            lead_time_days=new_lead_time,
            safety_days=new_safety_days,
            budget_cny=new_budget,
        )
        return replace(snapshot, rule=updated_rule)
