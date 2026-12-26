"""供应链 MVP 端到端编排服务（全本地模拟、零真实写入、全链路追加式审计）。

串联既有且经独立验收的组件：
- ReplenishmentSimulationService（补货自然窗口计算、超预算风险、草稿幂等）
- filter_compliant_suppliers / score_and_rank_suppliers / recommend_supplier（FR-024~026）
- create_purchase_order（FR-027，强制审批、不可撤销）
- InMemoryPurchaseOrderRepository（03-B，原子幂等登记）
- evaluate_policy / assess_risk_level（FR-030~031，自治矩阵与安全底线）
- InMemoryApprovalIntakeService（03-C~F，多级审批链与真实状态重放）
- MockErpPurchaseValidator / MockErpPurchaseOrderWriter（FR-028，权威校验与 PO 幂等）
- InMemoryAuditLedger（FR-033，按 run_id 追加式留痕）
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import threading
from typing import Any

from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    ReplenishmentSimulationResult,
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.service import (
    ReplenishmentSimulationService,
)
from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    PurchaseOrder,
    create_purchase_order,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.compliance_filter import (
    filter_compliant_suppliers,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.recommendation import (
    SupplierRecommendation,
    recommend_supplier,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.scoring import (
    SupplierScoreResult,
    score_and_rank_suppliers,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_purchase_order_repository import (
    InMemoryPurchaseOrderRepository,
    PurchaseOrderRegistrationStatus,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_supplier_repository import (
    SupplierCatalogEntry,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (
    ApprovalRecord,
    ApprovalRecordNotFoundError,
    InMemoryApprovalIntakeService,
    PolicyIntakeReceipt,
    PolicyIntakeStatus,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    ApprovalState,
    ApprovalStateMachineError,
)
from ecommerce_agent_platform.control_plane.domain.audit.ledger import AuditEntry
from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import (
    POLICY_VERSION,
    ActionIntent,
    ActionType,
    AutonomyMode,
    PolicyDecision,
    PolicyDecisionKind,
    evaluate_policy,
)
from ecommerce_agent_platform.control_plane.infrastructure.memory_audit_ledger import (
    InMemoryAuditLedger,
)
from ecommerce_agent_platform.infrastructure.erp.mock_writer import (
    MockErpPoReceipt,
    MockErpPurchaseOrderWriter,
    MockErpWriteStatus,
)
from ecommerce_agent_platform.share.money import format_cny, to_decimal


def _dec_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return f"{value:.2f}"


@dataclass(frozen=True)
class SupplierEvaluationSummary:
    """单次供应商合规筛选、加权评分与推荐理由汇总结果。"""

    sku_key: str
    all_candidates: tuple[SupplierCatalogEntry, ...]
    compliant_candidates: tuple[SupplierCatalogEntry, ...]
    rejected_candidates: tuple[tuple[SupplierCatalogEntry, str], ...]
    ranked_scores: tuple[SupplierScoreResult, ...]
    recommendation: SupplierRecommendation


@dataclass(frozen=True)
class PurchaseDraftBuildResult:
    """从补货试算与选定供应商生成待提交采购单草稿的结果。"""

    status: str  # ok / stop / pending_verification
    message: str
    purchase_order: PurchaseOrder | None = None
    policy_decision: PolicyDecision | None = None
    budget_cny: Decimal | None = None
    over_budget: bool = False
    over_budget_amount_cny: Decimal = Decimal("0.00")


@dataclass(frozen=True)
class WorkflowSubmitResult:
    """采购单提交/重放模拟控制面回执。"""

    status: str  # ok / stop / pending_verification / error
    intake_status: PolicyIntakeStatus | None
    approval_id: str | None
    record_state: ApprovalState | None
    reused: bool
    message: str
    policy_decision: PolicyDecision | None = None
    approval_record: ApprovalRecord | None = None


@dataclass(frozen=True)
class WorkflowApprovalResult:
    """单步批准/驳回执行结果。"""

    status: str  # ok / stop / error
    message: str
    approval_record: ApprovalRecord | None = None


@dataclass(frozen=True)
class WorkflowErpExecutionResult:
    """模拟 ERP 写入执行结果。"""

    status: str  # ok / stop / error
    message: str
    erp_receipt: MockErpPoReceipt | None = None
    approval_record: ApprovalRecord | None = None


@dataclass(frozen=True)
class _PurchaseOrderDraftBinding:
    """草稿权威绑定快照：防止提交阶段错配 run_id、SKU、供应商、数量、单价或预算。"""

    run_id: str
    idempotency_key: str
    sku_key: str
    supplier_id: str
    qty: int
    unit_price_cny: Decimal
    total_amount_cny: Decimal
    budget_cny: Decimal
    over_budget: bool


class SupplyChainMvpWorkflowService:
    """供应链 Agent MVP 完整端到端模拟编排服务。"""

    def __init__(
        self,
        *,
        replenishment_service: ReplenishmentSimulationService,
        po_repository: InMemoryPurchaseOrderRepository,
        control_plane: InMemoryApprovalIntakeService,
        erp_writer: MockErpPurchaseOrderWriter,
        audit_ledger: InMemoryAuditLedger,
    ) -> None:
        self._replenishment_service = replenishment_service
        self._po_repository = po_repository
        self._control_plane = control_plane
        self._erp_writer = erp_writer
        self._audit_ledger = audit_ledger
        self._draft_bindings: dict[str, _PurchaseOrderDraftBinding] = {}
        self._binding_lock = threading.RLock()

    def run_replenishment(
        self,
        run_id: str,
        command: SimulateReplenishmentCommand,
    ) -> ReplenishmentSimulationResult:
        """执行补货试算并写入审计账本。"""
        result = self._replenishment_service.simulate(command)
        calc = result.calculation
        if calc.status == CalculationStatus.STOP:
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="planner",
                action_type="replenishment_stopped",
                object_ref=calc.sku_key,
                idempotency_key=result.idempotency_key,
                result="stop",
                before_state="draft",
                after_state="stop",
                budget_cny=_dec_str(calc.budget_cny),
                cargo_value_cny=_dec_str(calc.cargo_value_cny),
                reason=f"{calc.stop_reason.value if calc.stop_reason else 'stop'}：{calc.stop_message or ''}",
            )
            return result

        risk_level = (
            "high"
            if result.approval_route and result.approval_route.value == "multi_approval"
            else ("medium" if calc.is_over_budget or (result.approval_route and result.approval_route.value == "approval") else "low")
        )
        over_note = (
            f"；超预算，待审批（超支 {format_cny(calc.over_budget_amount_cny)}，budget_conflict）"
            if calc.is_over_budget and calc.over_budget_amount_cny is not None
            else ""
        )
        replay_note = "；命中幂等复用原草稿" if result.is_idempotent_replay else ""
        draft_ref = result.draft.draft_id if result.draft is not None else calc.sku_key
        self._audit_ledger.append(
            run_id=run_id,
            actor_role="planner",
            action_type="replenishment_simulated",
            object_ref=draft_ref,
            idempotency_key=result.idempotency_key,
            risk_level=risk_level,
            result="ok",
            before_state="init",
            after_state="draft_pending_submit" if result.draft is not None else "no_draft_zero_qty",
            budget_cny=_dec_str(calc.budget_cny),
            cargo_value_cny=_dec_str(calc.cargo_value_cny),
            reason=(
                f"建议补货 {calc.suggested_qty} 件（{calc.suggested_cartons} 箱），"
                f"路由 {result.approval_route.value if result.approval_route else 'none'}"
                f"{over_note}{replay_note}"
            ),
        )
        return result

    def _evaluate_suppliers_preview(
        self,
        sku_key: str,
        candidates: Sequence[SupplierCatalogEntry],
    ) -> SupplierEvaluationSummary:
        """纯计算版供应商合规筛选、加权评分与推荐理由（不写入审计账本，供试算前预览）。"""
        all_tuple = tuple(candidates)
        compliant_list = filter_compliant_suppliers(all_tuple)
        compliant_ids = {item.supplier_id for item in compliant_list}
        rejected = tuple(
            (item, f"compliance={item.compliance!r}（仅允许精确值 'ok'）")
            for item in all_tuple
            if item.supplier_id not in compliant_ids
        )
        ranked = tuple(score_and_rank_suppliers(all_tuple))
        recommendation = recommend_supplier(ranked)
        return SupplierEvaluationSummary(
            sku_key=sku_key,
            all_candidates=all_tuple,
            compliant_candidates=tuple(compliant_list),
            rejected_candidates=rejected,
            ranked_scores=ranked,
            recommendation=recommendation,
        )

    def evaluate_suppliers(
        self,
        run_id: str,
        sku_key: str,
        candidates: Sequence[SupplierCatalogEntry],
    ) -> SupplierEvaluationSummary:
        """复用 FR-024/025/026 执行合规过滤、加权评分与推荐理由生成，并留痕。"""
        summary = self._evaluate_suppliers_preview(sku_key, candidates)
        self._audit_ledger.append(
            run_id=run_id,
            actor_role="planner",
            action_type="suppliers_evaluated",
            object_ref=sku_key,
            result="ok" if summary.ranked_scores else "pending_verification",
            before_state="candidates",
            after_state="ranked" if summary.ranked_scores else "no_compliant_supplier",
            reason=(
                f"候选 {len(summary.all_candidates)} 家，合规 {len(summary.compliant_candidates)} 家，"
                f"剔除 {len(summary.rejected_candidates)} 家；"
                f"推荐 {summary.recommendation.recommended_supplier_id or '无'}"
            ),
        )
        return summary

    def build_purchase_order_draft(
        self,
        run_id: str,
        simulation_result: ReplenishmentSimulationResult,
        supplier_entry: SupplierCatalogEntry | None,
        *,
        idempotency_key: str | None = None,
        autonomy_mode: AutonomyMode = AutonomyMode.SEMI_AUTO,
    ) -> PurchaseDraftBuildResult:
        """衔接补货试算结果与选定供应商，构造强制审批、不可撤销的本地采购单草稿。"""
        calc = simulation_result.calculation
        if calc.status != CalculationStatus.OK:
            msg = "补货试算处于停止状态，禁止生成采购单草稿。"
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="planner",
                action_type="po_draft_blocked",
                object_ref=calc.sku_key,
                idempotency_key=idempotency_key or simulation_result.idempotency_key,
                result="stop",
                before_state="stop",
                after_state="stop",
                budget_cny=_dec_str(calc.budget_cny),
                reason=msg,
            )
            return PurchaseDraftBuildResult(status="stop", message=msg, budget_cny=calc.budget_cny)

        if calc.suggested_qty is None or calc.suggested_qty <= 0:
            msg = "建议补货量为 0 件，无需生成采购单草稿。"
            return PurchaseDraftBuildResult(status="stop", message=msg, budget_cny=calc.budget_cny)

        if supplier_entry is None:
            msg = "尚未选择供应商，请先从合规候选中明确选择供应商后再生成采购草稿（禁止虚构供应商）。"
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="planner",
                action_type="po_draft_blocked",
                object_ref=calc.sku_key,
                idempotency_key=idempotency_key or simulation_result.idempotency_key,
                result="pending_verification",
                before_state="draft_pending_supplier",
                after_state="draft_pending_supplier",
                budget_cny=_dec_str(calc.budget_cny),
                cargo_value_cny=_dec_str(calc.cargo_value_cny),
                reason=msg,
            )
            return PurchaseDraftBuildResult(
                status="pending_verification",
                message=msg,
                budget_cny=calc.budget_cny,
            )

        if supplier_entry.compliance != "ok":
            msg = (
                f"供应商 {supplier_entry.supplier_id} 合规状态为 {supplier_entry.compliance!r}，"
                "未通过 FR-024 合规硬过滤，禁止生成采购单草稿。"
            )
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="system_policy",
                action_type="po_draft_blocked",
                object_ref=supplier_entry.supplier_id,
                idempotency_key=idempotency_key or simulation_result.idempotency_key,
                result="stop",
                before_state="draft_pending_supplier",
                after_state="blocked",
                budget_cny=_dec_str(calc.budget_cny),
                reason=msg,
            )
            return PurchaseDraftBuildResult(status="stop", message=msg, budget_cny=calc.budget_cny)

        po_key = idempotency_key or simulation_result.idempotency_key
        po = create_purchase_order(
            sku_key=calc.sku_key,
            supplier_id=supplier_entry.supplier_id,
            qty=calc.suggested_qty,
            unit_price_cny=supplier_entry.price,
            idempotency_key=po_key,
        )
        over_budget = po.total_amount_cny > calc.budget_cny
        over_amount = po.total_amount_cny - calc.budget_cny if over_budget else Decimal("0.00")

        # 已登记或已送审的同幂等键禁止重新绑定为不同载荷或预算（SC-01）。
        with self._binding_lock:
            existing_binding = self._draft_bindings.get(po_key)
            already_submitted = (
                self._control_plane.get_by_idempotency_key(po_key) is not None
                or self._po_repository.get_by_idempotency_key(po_key) is not None
            )
            if already_submitted and existing_binding is not None:
                rebuild_diffs: list[str] = []
                if existing_binding.sku_key != po.sku_key:
                    rebuild_diffs.append("sku_key")
                if existing_binding.supplier_id != po.supplier_id:
                    rebuild_diffs.append("supplier_id")
                if existing_binding.qty != po.qty:
                    rebuild_diffs.append("qty")
                if existing_binding.unit_price_cny != po.unit_price_cny:
                    rebuild_diffs.append("unit_price_cny")
                if existing_binding.budget_cny != calc.budget_cny:
                    rebuild_diffs.append("budget_cny")
                if rebuild_diffs:
                    msg = (
                        f"幂等键 {po_key!r} 已登记或提交审批，禁止覆写为不同草稿"
                        f"（冲突字段：{'、'.join(rebuild_diffs)}）。"
                    )
                    self._audit_ledger.append(
                        run_id=existing_binding.run_id,
                        actor_role="system_policy",
                        action_type="po_draft_blocked",
                        object_ref=po.sku_key,
                        idempotency_key=po_key,
                        result="stop",
                        before_state="submitted",
                        after_state="blocked",
                        budget_cny=_dec_str(existing_binding.budget_cny),
                        cargo_value_cny=_dec_str(po.total_amount_cny),
                        reason=msg,
                    )
                    return PurchaseDraftBuildResult(
                        status="stop",
                        message=msg,
                        budget_cny=existing_binding.budget_cny,
                    )
            self._draft_bindings[po_key] = _PurchaseOrderDraftBinding(
                run_id=run_id,
                idempotency_key=po_key,
                sku_key=po.sku_key,
                supplier_id=po.supplier_id,
                qty=po.qty,
                unit_price_cny=po.unit_price_cny,
                total_amount_cny=po.total_amount_cny,
                budget_cny=calc.budget_cny,
                over_budget=over_budget,
            )

        decision = evaluate_policy(
            ActionIntent(
                action_type=ActionType.PURCHASE_ORDER,
                amount_cny=po.total_amount_cny,
                idempotency_key=po.idempotency_key,
                reversibility=po.reversibility,
                over_budget=over_budget,
                object_ref=po.sku_key,
            ),
            autonomy_mode=autonomy_mode,
        )

        self._audit_ledger.append(
            run_id=run_id,
            actor_role="planner",
            action_type="po_draft_created",
            object_ref=f"{po.sku_key}:{po.supplier_id}",
            idempotency_key=po.idempotency_key,
            risk_level=decision.risk_level.value,
            policy_version=decision.policy_version,
            result="ok",
            before_state="draft_pending_supplier",
            after_state=po.status.value,
            budget_cny=_dec_str(calc.budget_cny),
            cargo_value_cny=_dec_str(po.total_amount_cny),
            reason=(
                f"已生成待提交采购单（{po.qty} 件 × {format_cny(po.unit_price_cny)} = {format_cny(po.total_amount_cny)}），"
                f"策略 {decision.decision.value}"
                + (f"，超支 {format_cny(over_amount)}" if over_budget else "")
            ),
        )
        return PurchaseDraftBuildResult(
            status="ok",
            message=(
                f"已生成待提交采购草稿（模拟，未下单）：{po.supplier_id}，"
                f"{po.qty} 件，总额 {format_cny(po.total_amount_cny)}，策略判定 {decision.decision.value}。"
            ),
            purchase_order=po,
            policy_decision=decision,
            budget_cny=calc.budget_cny,
            over_budget=over_budget,
            over_budget_amount_cny=over_amount,
        )

    def submit_purchase_order(
        self,
        run_id: str,
        purchase_order: PurchaseOrder | None,
        *,
        budget_cny: Decimal,
        autonomy_mode: AutonomyMode = AutonomyMode.SEMI_AUTO,
    ) -> WorkflowSubmitResult:
        """用户明确提交模拟采购单至控制面（支持幂等重放真实状态与预算变更冲突拦截）。"""
        if purchase_order is None:
            msg = "请先选择合规供应商并生成采购单草稿，再点击提交模拟审批。"
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="planner",
                action_type="po_submit_blocked",
                object_ref="missing_po",
                result="pending_verification",
                before_state="draft",
                after_state="draft",
                budget_cny=_dec_str(budget_cny),
                reason=msg,
            )
            return WorkflowSubmitResult(
                status="pending_verification",
                intake_status=None,
                approval_id=None,
                record_state=None,
                reused=False,
                message=msg,
            )

        submitted_budget = to_decimal(budget_cny)

        # SC-01 服务层强校验：提交的 run_id / SKU / 供应商 / 数量 / 单价 / 总额 / 预算必须与原草稿完全一致。
        with self._binding_lock:
            binding = self._draft_bindings.get(purchase_order.idempotency_key)
        mismatch_fields: list[str] = []
        audit_run_id = run_id
        audit_budget = submitted_budget
        audit_cargo = purchase_order.total_amount_cny
        if binding is not None:
            audit_run_id = binding.run_id
            audit_budget = binding.budget_cny
            audit_cargo = binding.total_amount_cny
            if run_id != binding.run_id:
                mismatch_fields.append(f"run_id({run_id!r}!={binding.run_id!r})")
            if purchase_order.sku_key != binding.sku_key:
                mismatch_fields.append("sku_key")
            if purchase_order.supplier_id != binding.supplier_id:
                mismatch_fields.append("supplier_id")
            if purchase_order.qty != binding.qty:
                mismatch_fields.append("qty")
            if purchase_order.unit_price_cny != binding.unit_price_cny:
                mismatch_fields.append("unit_price_cny")
            if purchase_order.total_amount_cny != binding.total_amount_cny:
                mismatch_fields.append("total_amount_cny")
            if submitted_budget != binding.budget_cny:
                mismatch_fields.append(
                    f"budget_cny({format_cny(submitted_budget)}!={format_cny(binding.budget_cny)})"
                )
        else:
            repl_draft = next(
                (
                    d
                    for d in self._replenishment_service.list_drafts()
                    if d.idempotency_key == purchase_order.idempotency_key
                ),
                None,
            )
            if repl_draft is not None:
                audit_budget = repl_draft.budget_cny
                if purchase_order.sku_key != repl_draft.sku_key:
                    mismatch_fields.append("sku_key")
                if purchase_order.qty != repl_draft.suggested_qty:
                    mismatch_fields.append("qty")
                if submitted_budget != repl_draft.budget_cny:
                    mismatch_fields.append(
                        f"budget_cny({format_cny(submitted_budget)}!={format_cny(repl_draft.budget_cny)})"
                    )

        if mismatch_fields:
            msg = (
                f"草稿绑定校验失败（SC-01），禁止错配提交：幂等键 {purchase_order.idempotency_key!r} "
                f"不一致字段：{'、'.join(mismatch_fields)}；未新建或覆盖审批单，原草稿保留。"
            )
            self._audit_ledger.append(
                run_id=audit_run_id,
                actor_role="system_policy",
                action_type="po_submit_context_mismatch",
                object_ref=purchase_order.sku_key,
                idempotency_key=purchase_order.idempotency_key,
                result="stop",
                before_state="pending_control_plane",
                after_state="rejected_mismatch",
                budget_cny=_dec_str(audit_budget),
                cargo_value_cny=_dec_str(audit_cargo),
                reason=msg,
            )
            return WorkflowSubmitResult(
                status="stop",
                intake_status=PolicyIntakeStatus.CONFLICT,
                approval_id=None,
                record_state=None,
                reused=False,
                message=msg,
            )

        over_budget = purchase_order.total_amount_cny > submitted_budget
        decision = evaluate_policy(
            ActionIntent(
                action_type=ActionType.PURCHASE_ORDER,
                amount_cny=purchase_order.total_amount_cny,
                idempotency_key=purchase_order.idempotency_key,
                reversibility=purchase_order.reversibility,
                over_budget=over_budget,
                object_ref=purchase_order.sku_key,
            ),
            autonomy_mode=autonomy_mode,
        )

        if decision.decision is PolicyDecisionKind.DENY:
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="system_policy",
                action_type="po_submit_denied",
                object_ref=purchase_order.sku_key,
                idempotency_key=purchase_order.idempotency_key,
                risk_level=decision.risk_level.value,
                policy_version=decision.policy_version,
                result="stop",
                before_state="pending_control_plane",
                after_state="denied",
                budget_cny=_dec_str(budget_cny),
                cargo_value_cny=_dec_str(purchase_order.total_amount_cny),
                reason=decision.reason,
            )
            return WorkflowSubmitResult(
                status="stop",
                intake_status=None,
                approval_id=None,
                record_state=None,
                reused=False,
                message=decision.reason,
                policy_decision=decision,
            )

        # 原子登记本地采购单（先拦载荷冲突，避免脏数据进入控制面）
        reg = self._po_repository.register(purchase_order)
        if reg.status is PurchaseOrderRegistrationStatus.CONFLICT:
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="system_policy",
                action_type="po_idempotency_conflict",
                object_ref=purchase_order.sku_key,
                idempotency_key=purchase_order.idempotency_key,
                risk_level=decision.risk_level.value,
                policy_version=decision.policy_version,
                result="stop",
                before_state="pending_control_plane",
                after_state="idempotency_conflict",
                budget_cny=_dec_str(budget_cny),
                cargo_value_cny=_dec_str(purchase_order.total_amount_cny),
                reason=reg.message,
            )
            return WorkflowSubmitResult(
                status="stop",
                intake_status=PolicyIntakeStatus.CONFLICT,
                approval_id=None,
                record_state=None,
                reused=False,
                message=reg.message,
                policy_decision=decision,
            )

        # AUTO 档位且低风险未超预算也仍登记审批单（03-A 强制留痕），但角色链仍保留可审计记录。
        required_roles = (
            decision.required_roles if decision.required_roles else ("purchase_manager",)
        )
        route_label = decision.decision.value

        intake: PolicyIntakeReceipt = self._control_plane.submit_purchase_order_with_policy(
            reg.purchase_order,
            required_roles=required_roles,
            risk_level=decision.risk_level.value,
            route=route_label,
            over_budget=over_budget,
            budget_cny=budget_cny,
            policy_version=decision.policy_version,
            reason_note="超预算，待审批" if over_budget else "",
        )
        if intake.status is PolicyIntakeStatus.CONFLICT:
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="system_policy",
                action_type="po_idempotency_conflict",
                object_ref=purchase_order.sku_key,
                idempotency_key=purchase_order.idempotency_key,
                risk_level=decision.risk_level.value,
                policy_version=decision.policy_version,
                result="stop",
                before_state="pending_control_plane",
                after_state="idempotency_conflict",
                budget_cny=_dec_str(budget_cny),
                cargo_value_cny=_dec_str(purchase_order.total_amount_cny),
                reason=intake.message,
            )
            return WorkflowSubmitResult(
                status="stop",
                intake_status=intake.status,
                approval_id=None,
                record_state=intake.record_state,
                reused=False,
                message=intake.message,
                policy_decision=decision,
            )

        record = (
            self._control_plane.get_approval_record(intake.approval_id)
            if intake.approval_id is not None
            else None
        )
        actual_state = record.state if record is not None else intake.record_state
        action_name = "approval_replayed" if intake.reused else "po_submitted"
        self._audit_ledger.append(
            run_id=run_id,
            actor_role="planner",
            action_type=action_name,
            object_ref=purchase_order.sku_key,
            idempotency_key=purchase_order.idempotency_key,
            risk_level=decision.risk_level.value,
            policy_version=decision.policy_version,
            result="ok",
            before_state=(actual_state.value if intake.reused and actual_state else "pending_control_plane"),
            after_state=actual_state.value if actual_state else "PENDING",
            budget_cny=_dec_str(budget_cny),
            cargo_value_cny=_dec_str(purchase_order.total_amount_cny),
            approval_id=intake.approval_id,
            po_id=record.executed_po_id if record is not None else None,
            reason=intake.message,
        )
        return WorkflowSubmitResult(
            status="ok",
            intake_status=intake.status,
            approval_id=intake.approval_id,
            record_state=actual_state,
            reused=intake.reused,
            message=intake.message,
            policy_decision=decision,
            approval_record=record,
        )

    def decide_approval_step(
        self,
        run_id: str,
        approval_id: str,
        action: ApprovalAction,
        *,
        actor_role: str,
        authorized: bool | None = True,
        note: str = "",
    ) -> WorkflowApprovalResult:
        """执行单步批准或驳回（严格顺序与授权校验），并追加审计账本。"""
        before = self._control_plane.get_approval_record(approval_id)
        before_state = before.state.value if before is not None else "MISSING"
        po = before.purchase_order if before is not None else None

        try:
            updated = self._control_plane.advance_approval(
                approval_id,
                action,
                actor_role=actor_role,
                authorized=authorized,
                note=note,
            )
        except (ApprovalRecordNotFoundError, ApprovalStateMachineError) as exc:
            self._audit_ledger.append(
                run_id=run_id,
                actor_role=actor_role or "unknown",
                action_type="approval_action_rejected",
                object_ref=approval_id,
                idempotency_key=before.idempotency_key if before is not None else None,
                risk_level=before.risk_level if before is not None else None,
                policy_version=before.policy_version if before is not None else POLICY_VERSION,
                result="stop",
                before_state=before_state,
                after_state=before_state,
                budget_cny=_dec_str(before.budget_cny) if before is not None else None,
                cargo_value_cny=_dec_str(po.total_amount_cny) if po is not None else None,
                approval_id=approval_id,
                reason=str(exc),
            )
            return WorkflowApprovalResult(
                status="stop",
                message=str(exc),
                approval_record=before,
            )

        action_name = "approval_approved" if action is ApprovalAction.APPROVE else "approval_rejected"
        next_hint = (
            f"；下一待审角色：{updated.next_required_role}"
            if updated.next_required_role is not None
            else (
                "；全部审批链已完成，可执模拟 ERP 采购"
                if updated.state is ApprovalState.APPROVED
                else "；已驳回，终态禁止重开或执行"
            )
        )
        msg = f"角色 {actor_role} 已执行 {action.value}：{before_state} → {updated.state.value}{next_hint}"
        self._audit_ledger.append(
            run_id=run_id,
            actor_role=actor_role,
            action_type=action_name,
            object_ref=updated.purchase_order.sku_key,
            idempotency_key=updated.idempotency_key,
            risk_level=updated.risk_level,
            policy_version=updated.policy_version,
            result="ok",
            before_state=before_state,
            after_state=updated.state.value,
            budget_cny=_dec_str(updated.budget_cny),
            cargo_value_cny=_dec_str(updated.purchase_order.total_amount_cny),
            approval_id=updated.approval_id,
            reason=f"{msg}{f'（备注：{note}）' if note else ''}",
        )
        return WorkflowApprovalResult(
            status="ok",
            message=msg,
            approval_record=updated,
        )

    def execute_mock_erp(
        self,
        run_id: str,
        approval_id: str,
        *,
        autonomy_mode: AutonomyMode = AutonomyMode.SEMI_AUTO,
    ) -> WorkflowErpExecutionResult:
        """仅当策略允许且审批链全部 APPROVED（或 EXECUTED 幂等重放）时写入模拟 ERP。"""
        record = self._control_plane.get_approval_record(approval_id)
        if record is None:
            msg = f"未找到审批记录 {approval_id!r}，禁止执行模拟 ERP 写入。"
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="mock_erp",
                action_type="erp_write_rejected",
                object_ref=approval_id,
                result="stop",
                before_state="MISSING",
                after_state="MISSING",
                approval_id=approval_id,
                reason=msg,
            )
            return WorkflowErpExecutionResult(status="stop", message=msg)

        po = record.purchase_order
        decision = evaluate_policy(
            ActionIntent(
                action_type=ActionType.PURCHASE_ORDER,
                amount_cny=po.total_amount_cny,
                idempotency_key=po.idempotency_key,
                reversibility=po.reversibility,
                over_budget=record.over_budget,
                object_ref=po.sku_key,
            ),
            autonomy_mode=autonomy_mode,
        )
        if decision.decision is PolicyDecisionKind.DENY:
            msg = f"策略拦截拒绝写入模拟 ERP：{decision.reason}"
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="system_policy",
                action_type="erp_write_rejected",
                object_ref=po.sku_key,
                idempotency_key=po.idempotency_key,
                risk_level=decision.risk_level.value,
                policy_version=decision.policy_version,
                result="stop",
                before_state=record.state.value,
                after_state=record.state.value,
                budget_cny=_dec_str(record.budget_cny),
                cargo_value_cny=_dec_str(po.total_amount_cny),
                approval_id=approval_id,
                reason=msg,
            )
            return WorkflowErpExecutionResult(status="stop", message=msg, approval_record=record)

        if record.state is ApprovalState.REJECTED:
            msg = "审批单已驳回（REJECTED 终态），严禁执行采购或写入模拟 ERP。"
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="mock_erp",
                action_type="erp_write_rejected",
                object_ref=po.sku_key,
                idempotency_key=po.idempotency_key,
                risk_level=record.risk_level,
                policy_version=record.policy_version,
                result="stop",
                before_state=record.state.value,
                after_state=record.state.value,
                budget_cny=_dec_str(record.budget_cny),
                cargo_value_cny=_dec_str(po.total_amount_cny),
                approval_id=approval_id,
                reason=msg,
            )
            return WorkflowErpExecutionResult(status="stop", message=msg, approval_record=record)

        if record.state not in (ApprovalState.APPROVED, ApprovalState.EXECUTED):
            msg = (
                f"审批未全部完成（当前状态 {record.state.value}，"
                f"待审角色：{record.next_required_role or '未知'}），严禁提前写入模拟 ERP。"
            )
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="mock_erp",
                action_type="erp_write_rejected",
                object_ref=po.sku_key,
                idempotency_key=po.idempotency_key,
                risk_level=record.risk_level,
                policy_version=record.policy_version,
                result="stop",
                before_state=record.state.value,
                after_state=record.state.value,
                budget_cny=_dec_str(record.budget_cny),
                cargo_value_cny=_dec_str(po.total_amount_cny),
                approval_id=approval_id,
                reason=msg,
            )
            return WorkflowErpExecutionResult(status="stop", message=msg, approval_record=record)

        # 调用模拟 ERP 写入器（含 03-G 供应商主数据/数量权威校验 + 同键 PO 幂等）
        receipt = self._erp_writer.write_purchase_order(po, approval_id=approval_id)
        if receipt.status is MockErpWriteStatus.REJECTED:
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="mock_erp",
                action_type="erp_write_rejected",
                object_ref=po.sku_key,
                idempotency_key=po.idempotency_key,
                risk_level=record.risk_level,
                policy_version=record.policy_version,
                result="stop",
                before_state=record.state.value,
                after_state=record.state.value,
                budget_cny=_dec_str(record.budget_cny),
                cargo_value_cny=_dec_str(po.total_amount_cny),
                approval_id=approval_id,
                reason=receipt.message,
            )
            return WorkflowErpExecutionResult(
                status="stop",
                message=receipt.message,
                erp_receipt=receipt,
                approval_record=record,
            )

        assert receipt.po_id is not None
        if record.state is ApprovalState.EXECUTED or receipt.reused:
            self._audit_ledger.append(
                run_id=run_id,
                actor_role="mock_erp",
                action_type="erp_write_replayed",
                object_ref=po.sku_key,
                idempotency_key=po.idempotency_key,
                risk_level=record.risk_level,
                policy_version=record.policy_version,
                result="ok",
                before_state=record.state.value,
                after_state=record.state.value,
                budget_cny=_dec_str(record.budget_cny),
                cargo_value_cny=_dec_str(po.total_amount_cny),
                approval_id=approval_id,
                po_id=receipt.po_id,
                reason=receipt.message,
            )
            return WorkflowErpExecutionResult(
                status="ok",
                message=receipt.message,
                erp_receipt=receipt,
                approval_record=record,
            )

        executed_record = self._control_plane.mark_executed(approval_id, po_id=receipt.po_id)
        self._audit_ledger.append(
            run_id=run_id,
            actor_role="mock_erp",
            action_type="erp_write_confirmed",
            object_ref=po.sku_key,
            idempotency_key=po.idempotency_key,
            risk_level=executed_record.risk_level,
            policy_version=executed_record.policy_version,
            result="ok",
            before_state=record.state.value,
            after_state=executed_record.state.value,
            budget_cny=_dec_str(executed_record.budget_cny),
            cargo_value_cny=_dec_str(po.total_amount_cny),
            approval_id=approval_id,
            po_id=receipt.po_id,
            reason=receipt.message,
        )
        return WorkflowErpExecutionResult(
            status="ok",
            message=receipt.message,
            erp_receipt=receipt,
            approval_record=executed_record,
        )

    def attempt_payment(
        self,
        run_id: str,
        *,
        amount_cny: Decimal | str,
        object_ref: str,
        idempotency_key: str,
    ) -> PolicyDecision:
        """安全底线验证：付款动作始终 deny 并写入审计账本。"""
        amount = to_decimal(amount_cny)
        decision = evaluate_policy(
            ActionIntent(
                action_type=ActionType.PAYMENT,
                amount_cny=amount,
                idempotency_key=idempotency_key,
                reversibility=False,
                object_ref=object_ref,
            )
        )
        self._audit_ledger.append(
            run_id=run_id,
            actor_role="system_policy",
            action_type="payment_denied",
            object_ref=object_ref,
            idempotency_key=idempotency_key,
            risk_level=decision.risk_level.value,
            policy_version=decision.policy_version,
            result="stop",
            before_state="requested",
            after_state="denied",
            cargo_value_cny=_dec_str(amount),
            reason=decision.reason,
        )
        return decision

    def get_audit_trail(self, run_id: str) -> tuple[AuditEntry, ...]:
        return self._audit_ledger.list_by_run_id(run_id)

    def list_run_ids(self) -> tuple[str, ...]:
        return self._audit_ledger.list_run_ids()

    def get_all_audit_entries(self) -> tuple[AuditEntry, ...]:
        return self._audit_ledger.list_all()
