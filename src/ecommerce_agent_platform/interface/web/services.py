"""进程内业务适配层：只调用 context/ 下既有服务，不修改任何后端代码。

- 选品调研：product_research.run_research / export_markdown
- 供应链与补货：单例 SupplyChainMvpWorkflowService（内存草稿、审批、模拟 ERP、审计）
- 利润与对账：ProfitReconciliationService.analyze
"""
from __future__ import annotations

import copy
import csv
import io
import os
import sys
import threading
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent


def _locate_repo_root() -> Path:
    """找到包含 src/ecommerce_agent_platform 与 config/ 的仓库根目录。

    优先级：环境变量 ECOM_REPO_ROOT → 从本文件向上查找（合入仓库后 interface/web 即在仓库内）
    → 演示目录旁的只读副本 ../source-readonly/repo。
    """
    env = os.environ.get("ECOM_REPO_ROOT")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env).expanduser().resolve())
    for parent in [HERE, *HERE.parents]:
        candidates.append(parent)
    candidates.append(HERE.parents[1] / "source-readonly" / "repo")
    candidates.append(HERE.parents[2] / "source-readonly" / "repo")
    for cand in candidates:
        if (cand / "src" / "ecommerce_agent_platform" / "context").is_dir() and (cand / "config").is_dir():
            return cand
    raise RuntimeError("未找到仓库根目录（需包含 src/ecommerce_agent_platform 与 config/），可设置 ECOM_REPO_ROOT")


REPO_ROOT = _locate_repo_root()
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ecommerce_agent_platform.context.product_research import (  # noqa: E402
    ResearchInput,
    export_markdown,
    run_research,
)
from ecommerce_agent_platform.context.product_research.money import Money  # noqa: E402
from ecommerce_agent_platform.context.profit_reconciliation.application.service import (  # noqa: E402
    DashboardQuery,
    ProfitReconciliationService,
)
from ecommerce_agent_platform.context.supply_chain.application.mvp_workflow.service import (  # noqa: E402
    SupplyChainMvpWorkflowService,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (  # noqa: E402
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.service import (  # noqa: E402
    ReplenishmentSimulationService,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_draft_repository import (  # noqa: E402
    InMemoryReplenishmentDraftRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_purchase_order_repository import (  # noqa: E402
    InMemoryPurchaseOrderRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (  # noqa: E402
    JsonFileReplenishmentSnapshotRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_supplier_repository import (  # noqa: E402
    JsonMockSupplierRepository,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (  # noqa: E402
    InMemoryApprovalIntakeService,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import ApprovalAction  # noqa: E402
from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import ROLE_LABELS_ZH  # noqa: E402
from ecommerce_agent_platform.control_plane.infrastructure.memory_audit_ledger import (  # noqa: E402
    InMemoryAuditLedger,
)
from ecommerce_agent_platform.infrastructure.erp.mock_writer import MockErpPurchaseOrderWriter  # noqa: E402
from ecommerce_agent_platform.infrastructure.erp.validator import MockErpPurchaseValidator  # noqa: E402

from .serialize import to_jsonable  # noqa: E402

DEFAULT_DIMS = {"市场需求": "80", "趋势": "70", "竞争": "65", "利润": "75", "供应链": "70"}
SKU_CHOICES = {
    "white": {"snapshot_id": "white_tshirt_m", "sku_key": "store-A_T恤_白_M"},
    "red": {"snapshot_id": "red_tshirt_s", "sku_key": "TEE-RD-S"},
}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "bad_request") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _money(text: Any, currency: str, label: str) -> Money | None:
    if text is None:
        return None
    s = str(text).strip().replace(",", "")
    if s == "":
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ApiError(f"{label} 金额格式无效（须十进制字符串，如 30.00）：{text!r}")
    if not d.is_finite():
        raise ApiError(f"{label} 金额格式无效：{text!r}")
    return Money(amount=d, currency=currency)


def _decimal(text: Any, label: str) -> Decimal | None:
    if text is None:
        return None
    s = str(text).strip().replace(",", "")
    if s == "":
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ApiError(f"{label} 格式无效（须十进制字符串）：{text!r}")
    if not d.is_finite() or d < 0:
        raise ApiError(f"{label} 须为非负十进制数：{text!r}")
    return d


def _money_amount(m: Any) -> str | None:
    if m is None:
        return None
    return format(m.amount, "f")


# ---------------------------------------------------------------- 选品调研
_LAST_RESEARCH: dict[str, Any] = {}
_RESEARCH_LOCK = threading.Lock()


def product_research(body: dict[str, Any]) -> dict[str, Any]:
    dataset = body.get("dataset") or "normal"
    if dataset not in ("normal", "missing"):
        raise ApiError("dataset 只能是 normal 或 missing")
    currency = "USD"
    sale = _money(body.get("sale_price", "30.00"), currency, "售价")
    target = _money(body.get("target_profit", "6.00"), currency, "目标利润")
    fees_total = _money(body.get("fees_total", "15.00"), currency, "非采购费用合计")
    quote = _money(body.get("actual_quote", "8.00"), currency, "实际报价")
    evidence_ok = dataset == "normal" and bool(body.get("evidence_complete", True))
    dims = None
    if evidence_ok:
        raw = body.get("dimension_scores") or DEFAULT_DIMS
        dims = {}
        for k in DEFAULT_DIMS:
            v = raw.get(k)
            if v is None or str(v).strip() == "":
                dims = None
                break
            dims[k] = Decimal(str(v))
    marketplace = str(body.get("marketplace") or "US").upper()
    keyword = str(body.get("keyword") or "pet water fountain").strip() or "pet water fountain"
    inp = ResearchInput(
        keyword=keyword,
        marketplace=marketplace,
        currency=currency,
        online=False,
        sale_price=sale,
        target_profit=target,
        # PR-01：恒传费用（含 None 缺失/非法），由后端阻断待核实，绝不按 0 兜底
        fees={"非采购费用合计": fees_total},
        actual_quote=quote,
        dimension_scores=dims,
    )
    try:
        result = run_research(inp)
    except ValueError as exc:
        raise ApiError(f"选品调研输入无效：{exc}")
    with _RESEARCH_LOCK:
        _LAST_RESEARCH[dataset] = result
    p = result.profit
    margin_pct = None
    if p is not None and p.profit_margin is not None:
        margin_pct = format((p.profit_margin * Decimal(100)).quantize(Decimal("0.01")), "f")
    payload = to_jsonable(result)
    payload["profit_view"] = {
        "status": p.status if p else None,
        "currency": p.currency if p else None,
        "sale_price": _money_amount(p.sale_price) if p else None,
        "target_profit": _money_amount(p.target_profit) if p else None,
        "fees_total": _money_amount(p.fees_total) if p else None,
        "max_purchase_price": _money_amount(p.max_purchase_price) if p else None,
        "actual_quote": _money_amount(p.actual_quote) if p else None,
        "net_profit": _money_amount(p.net_profit) if p else None,
        "profit_margin": format(p.profit_margin, "f") if p and p.profit_margin is not None else None,
        "profit_margin_pct": margin_pct,
        "missing": list(p.missing) if p else [],
        "warnings": list(p.warnings) if p else [],
    }
    cands = []
    for c in result.candidates:
        cands.append({
            "asin": c.asin,
            "title": c.title,
            "brand": c.brand,
            "price": _money_amount(c.price),
            "currency": c.price.currency if c.price else None,
            "rating": str(c.rating) if c.rating is not None else None,
            "review_count": c.review_count,
            "rank": c.rank,
            "url": c.url,
            "collected_at": c.collected_at,
            "store_id": c.store_id,
            "sku_key": c.sku_key,
            "selling_points": list(c.selling_points or []),
            "sales_volume": None,
        })
    payload["candidates_view"] = cands
    payload["trend_view"] = {
        "points": [{"date": pt.date, "value": pt.value} for pt in result.trend.points],
        "direction": result.trend.direction,
        "growth_rate": format(result.trend.growth_rate, "f") if result.trend.growth_rate is not None else None,
        "yoy_growth": format(result.trend.yoy_growth, "f") if result.trend.yoy_growth is not None else None,
        "peak_months": to_jsonable(result.trend.peak_months),
        "evidence": result.trend.evidence,
        "seasonality_evidence": result.trend.seasonality_evidence,
        "yoy_evidence": result.trend.yoy_evidence,
    }
    step8 = next((s for s in result.steps if s.index == 8), None)
    payload["supplier_leads"] = to_jsonable(step8.details) if step8 else None
    payload["dataset"] = dataset
    payload["is_mock"] = bool(result.contains_simulated)
    payload["input"] = {
        "sale_price": _money_amount(sale),
        "target_profit": _money_amount(target),
        "fees_total": _money_amount(fees_total),
        "actual_quote": _money_amount(quote),
        "evidence_complete": evidence_ok,
    }
    payload["engine"] = "ecommerce_agent_platform.context.product_research.run_research"
    if dataset == "missing":
        payload["dataset_note"] = (
            "选品模块没有独立的缺数夹具：缺数异常阻断集按五维证据不齐调用 run_research（dimension_scores=None），"
            "综合评分由后端返回 null / pending_verification，不硬打分。"
        )
    return payload


def product_research_markdown(dataset: str) -> str:
    with _RESEARCH_LOCK:
        result = _LAST_RESEARCH.get(dataset)
    if result is None:
        product_research({"dataset": dataset})
        with _RESEARCH_LOCK:
            result = _LAST_RESEARCH[dataset]
    return export_markdown(result)


# ---------------------------------------------------------------- 供应链
class SupplyChainRuntime:
    """单例工作流：保留内存草稿、审批单、模拟 ERP 与审计。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        snap_repo = JsonFileReplenishmentSnapshotRepository()
        self.snapshot_repo = snap_repo
        self.draft_repo = InMemoryReplenishmentDraftRepository()
        repl = ReplenishmentSimulationService(draft_repository=self.draft_repo, snapshot_repository=snap_repo)
        self.supplier_repo = JsonMockSupplierRepository()
        self.workflow = SupplyChainMvpWorkflowService(
            replenishment_service=repl,
            po_repository=InMemoryPurchaseOrderRepository(),
            control_plane=InMemoryApprovalIntakeService(),
            erp_writer=MockErpPurchaseOrderWriter(
                MockErpPurchaseValidator(self.supplier_repo.erp_supplier_master_ids())
            ),
            audit_ledger=InMemoryAuditLedger(),
        )
        self.seq = 0
        self.runs: dict[str, dict[str, Any]] = {}
        self.orders: list[dict[str, Any]] = []
        self.generation = getattr(self, "generation", 0) + 1

    def _next_run(self) -> str:
        self.seq += 1
        return f"REQ-{self.seq:04d}"

    def _snapshot(self, sku: str, dataset: str):
        if sku not in SKU_CHOICES:
            raise ApiError("sku 只能是 white 或 red")
        base = self.snapshot_repo.get_by_id(SKU_CHOICES[sku]["snapshot_id"])
        if dataset == "missing" and sku == "white":
            # 与 Streamlit 页面「近 30 天销量缺失」演示预设同一构造：清空逐日销量与上市日，不改磁盘文件。
            return replace(
                copy.deepcopy(base),
                snapshot_id="white_tshirt_m_demo_missing_sales",
                product_name="白色 M 码 T 恤【演示：近30天销量缺失】",
                sales=replace(copy.deepcopy(base.sales), net_sales_30d=None, listed_on=None, daily_sales=None),
            )
        return base

    def replenishment(self, body: dict[str, Any]) -> dict[str, Any]:
        dataset = body.get("dataset") or "normal"
        sku = body.get("sku") or "white"
        if dataset not in ("normal", "missing"):
            raise ApiError("dataset 只能是 normal 或 missing")
        budget = _decimal(body.get("budget_cny"), "预算上限")
        with self.lock:
            snap = self._snapshot(sku, dataset)
            run_id = self._next_run()
            cmd = SimulateReplenishmentCommand(
                idempotency_key=run_id,
                snapshot=snap,
                budget_cny_override=budget,
            )
            result = self.workflow.run_replenishment(run_id, cmd)
            self.runs[run_id] = {"result": result, "sku": sku, "dataset": dataset, "sku_key": snap.sku_key}
            suppliers = self.workflow.evaluate_suppliers(run_id, snap.sku_key, self.supplier_repo.list_by_sku(snap.sku_key))
            return self._repl_payload(run_id, result, snap, suppliers, dataset, sku)

    def _repl_payload(self, run_id, result, snap, suppliers, dataset, sku) -> dict[str, Any]:
        calc = result.calculation
        calc_json = to_jsonable(calc)
        # 去掉冗长逐日清洗明细，保留窗口评估摘要
        windows = []
        for w in calc.sales_window_evaluations or ():
            wj = to_jsonable(w)
            cleaning = wj.get("cleaning_result") or {}
            windows.append({
                "window_days": wj.get("window_days"),
                "start_date": wj.get("start_date"),
                "end_date": wj.get("end_date"),
                "qualified": wj.get("qualified"),
                "rejection_reason": wj.get("rejection_reason"),
                "reason_text": wj.get("reason_text"),
                "valid_net_sales": cleaning.get("valid_net_sales", cleaning.get("included_net_sales")) if isinstance(cleaning, dict) else None,
                "daily_avg": None,
            })
        calc_json.pop("sales_cleaning_items", None)
        calc_json.pop("sales_window_evaluations", None)
        status = calc.status.value if hasattr(calc.status, "value") else str(calc.status)
        ranked = {r.supplier_id: r for r in suppliers.ranked_scores}
        rejected = {item.supplier_id: reason for item, reason in suppliers.rejected_candidates}
        sup_rows = []
        for s in suppliers.all_candidates:
            r = ranked.get(s.supplier_id)
            sup_rows.append({
                "supplier_id": s.supplier_id,
                "supplier_name": s.supplier_name,
                "price": format(s.price, "f"),
                "currency": s.currency,
                "lead_time_days": s.lead_time_days,
                "moq": s.moq,
                "compliance": s.compliance,
                "compliant": s.compliance == "ok",
                "quality_note": s.quality_note or None,
                "in_erp_master": s.in_erp_master,
                "is_mock": s.is_mock,
                "total_score": format(r.total_score, "f") if r else None,
                "price_score": format(r.price_score, "f") if r else None,
                "lead_time_score": format(r.lead_time_score, "f") if r else None,
                "quality_score": format(r.quality_score, "f") if r else None,
                "moq_score": format(r.moq_score, "f") if r else None,
                "rejected_reason": rejected.get(s.supplier_id),
                "recommended": suppliers.recommendation.recommended_supplier_id == s.supplier_id,
            })
        inv = snap.inventory
        return {
            "run_id": run_id,
            "dataset": dataset,
            "sku": sku,
            "status": status,
            "is_mock": True,
            "snapshot": {
                "snapshot_id": snap.snapshot_id,
                "sku_key": snap.sku_key,
                "product_name": snap.product_name,
                "store_id": snap.store_id,
                "warehouse_id": snap.warehouse_id,
                "as_of": to_jsonable(snap.as_of),
                "inventory": to_jsonable(inv),
                "rule": to_jsonable(snap.rule),
                "in_transit_shipments": to_jsonable(snap.in_transit_shipments),
            },
            "calculation": calc_json,
            "is_over_budget": bool(calc.is_over_budget),
            "over_budget_amount_cny": to_jsonable(calc.over_budget_amount_cny if calc.is_over_budget else None),
            "approval_route": to_jsonable(result.approval_route),
            "status_badge_label": result.status_badge_label,
            "risk_reasons": list(result.risk_reasons or ()),
            "draft": to_jsonable(result.draft),
            "simulation_notice": result.simulation_notice,
            "windows": windows,
            "suppliers": sup_rows,
            "recommendation": to_jsonable(suppliers.recommendation),
            "audit": [to_jsonable(a) for a in self.workflow.get_audit_trail(run_id)],
            "engine": "SupplyChainMvpWorkflowService.run_replenishment / evaluate_suppliers",
        }

    def suppliers(self, sku_key: str) -> dict[str, Any]:
        with self.lock:
            run_id = "SUPPLIER-PREVIEW"
            summary = self.workflow.evaluate_suppliers(run_id, sku_key, self.supplier_repo.list_by_sku(sku_key))
            return to_jsonable(summary)

    def _order_view(self, order: dict[str, Any]) -> dict[str, Any]:
        rec = None
        if order.get("approval_id"):
            rec = self.workflow._control_plane.get_approval_record(order["approval_id"])
        view = dict(order)
        if rec is not None:
            view["approval"] = to_jsonable(rec)
            view["approval"]["next_required_role"] = rec.next_required_role
            view["approval"]["next_required_role_label"] = ROLE_LABELS_ZH.get(rec.next_required_role) if rec.next_required_role else None
            view["state"] = rec.state.value
        return view

    def build_and_submit(self, body: dict[str, Any]) -> dict[str, Any]:
        run_id = body.get("run_id")
        supplier_id = body.get("supplier_id")
        with self.lock:
            run = self.runs.get(run_id)
            if run is None:
                raise ApiError("run_id 不存在或演示状态已重置，请先重新试算", 404, "run_not_found")
            entry = None
            if supplier_id:
                entry = next((s for s in self.supplier_repo.list_by_sku(run["sku_key"]) if s.supplier_id == supplier_id), None)
                if entry is None:
                    raise ApiError(f"供应商 {supplier_id} 不在该 SKU 的候选目录中")
            built = self.workflow.build_purchase_order_draft(run_id, run["result"], entry)
            out: dict[str, Any] = {"run_id": run_id, "build": to_jsonable(built), "submit": None, "order": None}
            if built.status != "ok" or built.purchase_order is None:
                out["audit"] = [to_jsonable(a) for a in self.workflow.get_audit_trail(run_id)]
                out["status"] = built.status
                out["message"] = built.message
                return out
            submitted = self.workflow.submit_purchase_order(run_id, built.purchase_order, budget_cny=built.budget_cny)
            out["submit"] = to_jsonable(submitted)
            out["status"] = submitted.status
            out["message"] = submitted.message
            if submitted.approval_id:
                existing = next((o for o in self.orders if o["approval_id"] == submitted.approval_id), None)
                if existing is None:
                    order = {
                        "approval_id": submitted.approval_id,
                        "run_id": run_id,
                        "sku_key": built.purchase_order.sku_key,
                        "supplier_id": built.purchase_order.supplier_id,
                        "supplier_name": entry.supplier_name if entry else None,
                        "qty": built.purchase_order.qty,
                        "unit_price_cny": format(built.purchase_order.unit_price_cny, "f"),
                        "total_amount_cny": format(built.purchase_order.total_amount_cny, "f"),
                        "currency": "CNY",
                        "budget_cny": format(built.budget_cny, "f") if built.budget_cny is not None else None,
                        "over_budget": built.over_budget,
                        "over_budget_amount_cny": format(built.over_budget_amount_cny, "f") if built.over_budget else None,
                        "route": submitted.approval_record.route if submitted.approval_record else None,
                        "policy_reason": submitted.policy_decision.reason if submitted.policy_decision else None,
                        "dataset": run["dataset"],
                        "erp_receipt": None,
                        "is_mock": True,
                    }
                    self.orders.append(order)
                else:
                    order = existing
                out["order"] = self._order_view(order)
            out["audit"] = [to_jsonable(a) for a in self.workflow.get_audit_trail(run_id)]
            return out

    def decide(self, body: dict[str, Any]) -> dict[str, Any]:
        approval_id = body.get("approval_id")
        action = body.get("action")
        if action not in ("approve", "reject"):
            raise ApiError("action 只能是 approve 或 reject")
        with self.lock:
            order = next((o for o in self.orders if o["approval_id"] == approval_id), None)
            if order is None:
                raise ApiError(f"审批单 {approval_id} 不存在", 404, "approval_not_found")
            rec = self.workflow._control_plane.get_approval_record(approval_id)
            actor = body.get("actor_role") or (rec.next_required_role if rec is not None else None) or "purchase_manager"
            authorized = body.get("authorized", True)
            res = self.workflow.decide_approval_step(
                order["run_id"], approval_id,
                ApprovalAction.APPROVE if action == "approve" else ApprovalAction.REJECT,
                actor_role=str(actor),
                authorized=None if authorized is None else bool(authorized),
                note=str(body.get("note") or ""),
            )
            return {
                "status": res.status,
                "message": res.message,
                "actor_role": actor,
                "order": self._order_view(order),
                "audit": [to_jsonable(a) for a in self.workflow.get_audit_trail(order["run_id"])],
            }

    def execute_erp(self, body: dict[str, Any]) -> dict[str, Any]:
        approval_id = body.get("approval_id")
        with self.lock:
            order = next((o for o in self.orders if o["approval_id"] == approval_id), None)
            run_id = order["run_id"] if order else str(body.get("run_id") or "REQ-UNKNOWN")
            res = self.workflow.execute_mock_erp(run_id, str(approval_id))
            if order is not None and res.erp_receipt is not None:
                order["erp_receipt"] = to_jsonable(res.erp_receipt)
            return {
                "status": res.status,
                "message": res.message,
                "erp_receipt": to_jsonable(res.erp_receipt),
                "order": self._order_view(order) if order else None,
                "audit": [to_jsonable(a) for a in self.workflow.get_audit_trail(run_id)],
            }

    def state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "generation": self.generation,
                "orders": [self._order_view(o) for o in self.orders],
                "run_ids": list(self.workflow.list_run_ids()),
                "audit": [to_jsonable(a) for a in self.workflow.get_all_audit_entries()],
                "role_labels": dict(ROLE_LABELS_ZH),
                "is_mock": True,
            }

    def audit(self, run_id: str | None) -> dict[str, Any]:
        with self.lock:
            entries = self.workflow.get_audit_trail(run_id) if run_id else self.workflow.get_all_audit_entries()
            return {"run_id": run_id, "entries": [to_jsonable(a) for a in entries], "is_mock": True}


SUPPLY = SupplyChainRuntime()


# ---------------------------------------------------------------- 利润与对账
PROFIT = ProfitReconciliationService()


def _pct(rate: Any) -> str | None:
    if rate is None:
        return None
    return format((Decimal(rate) * Decimal(100)).quantize(Decimal("0.01")), "f")


def profit_query(params: dict[str, str]) -> DashboardQuery:
    dataset = params.get("dataset") or "normal"
    currency = (params.get("currency") or "USD").upper()
    if dataset not in ("normal", "missing"):
        raise ApiError("dataset 只能是 normal 或 missing")
    if currency not in ("USD", "CNY"):
        raise ApiError("currency 只能是 USD 或 CNY")
    sku = params.get("sku_key") or None
    store = params.get("store_id") or None
    if store in ("全部店铺", "all"):
        store = None
    return DashboardQuery(
        dataset_id=dataset,
        currency=currency,
        sku_key=sku,
        store_id=store,
        restore_missing=str(params.get("restore_missing", "")).lower() in ("1", "true"),
    )


def profit_reconciliation(params: dict[str, str]) -> dict[str, Any]:
    mode = str(params.get("mode") or params.get("data_mode") or "mock").strip().lower()
    if mode not in ("", "mock"):
        from .module_data import profit_from_mode
        return profit_from_mode(params, _profit_reconciliation_mock)
    return _profit_reconciliation_mock(params)


def _profit_reconciliation_mock(params: dict[str, str]) -> dict[str, Any]:
    q = profit_query(params)
    try:
        result = PROFIT.analyze(q)
    except Exception as exc:  # 数据集不存在等
        raise ApiError(f"利润与对账计算失败：{exc}")
    d = to_jsonable(result)
    d["status"] = result.status.value
    d["bridge"]["status"] = result.bridge.status.value
    d["bridge"]["contribution_rate_pct"] = _pct(result.bridge.contribution_rate)
    for row in d["sku_rows"]:
        row["contribution_rate_pct"] = _pct(row.get("contribution_rate"))
    for s in d["sensitivity"]:
        s["resulting_rate_pct"] = _pct(s.get("resulting_rate"))
    d["period_label"] = f"{result.period.start.isoformat()} ~ {result.period.end.isoformat()}"
    d["as_of"] = result.as_of.isoformat()
    d["engine"] = "ProfitReconciliationService.analyze"
    d["meta"] = {
        "mode": "mock",
        "source": d.get("source") or "mock:profit_reconciliation",
        "updated_at": d.get("as_of"),
        "completeness": "complete" if d.get("status") == "ok" else "partial",
        "is_mock": True,
        "missing_fields": [],
    }
    d["data_mode"] = "mock"
    return d


def profit_csv(params: dict[str, str]) -> bytes:
    """与 Streamlit 页面 _csv_bytes 相同的列与缺失留空规则（缺失不写 0）。"""
    q = profit_query(params)
    result = PROFIT.analyze(q)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["订单号", "原记录ID", "交易类型", "预期金额", "实际金额", "差额", "币种", "结算周期",
                     "费率版本", "证据来源", "识别状态", "待核实原因", "下一步建议", "source", "is_mock"])
    for item in result.diffs:
        record_ids = ",".join(item.expected_record_ids + item.actual_record_ids)
        writer.writerow([
            item.order_id or "",
            record_ids,
            item.transaction_type or "",
            "" if item.expected_amount is None else f"{item.expected_amount:.2f}",
            "" if item.actual_amount is None else f"{item.actual_amount:.2f}",
            "" if item.difference is None else f"{item.difference:.2f}",
            item.currency or "",
            item.settlement_period or "",
            item.fee_rate_version or "",
            item.evidence_source,
            item.match_status.value if hasattr(item.match_status, "value") else item.match_status,
            item.pending_reason,
            item.next_action,
            item.source,
            str(item.is_mock).lower(),
        ])
    return buffer.getvalue().encode("utf-8-sig")
