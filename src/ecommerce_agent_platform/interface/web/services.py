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
import secrets
import sys
import threading
import time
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

from .supply_course import PolicyReplay, arrival, golden_cases  # noqa: E402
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
_ONLINE_RESULTS: dict[str, tuple[float, str | None, dict[str, Any]]] = {}
_ONLINE_RESULT_TTL_S = 1800.0
_MAX_ONLINE_RESULTS = 200
_RESEARCH_LOCK = threading.Lock()


def _clean_session_id(raw: Any) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    return val or None


def _prune_online_results_locked(now_ts: float) -> None:
    expired = [rid for rid, (exp, _sid, _payload) in _ONLINE_RESULTS.items() if exp <= now_ts]
    for rid in expired:
        _ONLINE_RESULTS.pop(rid, None)
    while len(_ONLINE_RESULTS) >= _MAX_ONLINE_RESULTS:
        oldest = min(_ONLINE_RESULTS.items(), key=lambda item: item[1][0])[0]
        _ONLINE_RESULTS.pop(oldest, None)


def _store_online_result(payload: dict[str, Any], session_id: str | None) -> str:
    now_ts = time.monotonic()
    result_id = secrets.token_urlsafe(24)
    snapshot = copy.deepcopy(payload)
    with _RESEARCH_LOCK:
        _prune_online_results_locked(now_ts)
        _ONLINE_RESULTS[result_id] = (now_ts + _ONLINE_RESULT_TTL_S, session_id, snapshot)
    return result_id


def _get_online_result(result_id: str | None, session_id: str | None) -> dict[str, Any]:
    rid = (result_id or "").strip()
    if not rid:
        raise ApiError("导出在线选品报告必须提供查询对应的 result_id，禁止读取全局最新结果或重新采集", status=400, code="missing_result_id")
    now_ts = time.monotonic()
    with _RESEARCH_LOCK:
        entry = _ONLINE_RESULTS.get(rid)
        if entry is None:
            raise ApiError("未找到对应的在线选品结果（可能已过期或编号无效），已拒绝导出且未重新采集", status=404, code="online_result_not_found")
        exp, owner_sid, snapshot = entry
        if exp <= now_ts:
            _ONLINE_RESULTS.pop(rid, None)
            raise ApiError("该在线选品结果已过期，请重新发起查询后再导出", status=404, code="online_result_expired")
        if owner_sid != session_id:
            raise ApiError("该在线选品结果不属于当前会话，已拒绝导出", status=404, code="online_result_not_found")
        return copy.deepcopy(snapshot)


def _render_online_markdown(online: dict[str, Any], result_id: str) -> str:
    meta = online.get("meta") if isinstance(online.get("meta"), dict) else {}
    data = online.get("data") if isinstance(online.get("data"), dict) else {}
    sources = data.get("sources") if isinstance(data.get("sources"), list) else []
    steps = data.get("steps") if isinstance(data.get("steps"), list) else []
    candidates = data.get("candidates") if isinstance(data.get("candidates"), list) else []
    trend = data.get("trend") if isinstance(data.get("trend"), dict) else {}
    details_by_asin = data.get("details_by_asin") if isinstance(data.get("details_by_asin"), dict) else {}
    analysis_history = data.get("analysis_history") if isinstance(data.get("analysis_history"), list) else []
    proxy = meta.get("proxy") if isinstance(meta.get("proxy"), dict) else None
    warnings_raw = list(meta.get("warnings") or []) + list(data.get("missing") or [])
    warnings: list[str] = []
    for item in warnings_raw:
        text = str(item).strip()
        if text and text not in warnings:
            warnings.append(text)
    keyword = data.get("keyword") or online.get("keyword") or ""
    marketplace = data.get("marketplace") or ""
    recommendation = data.get("recommendation") or online.get("recommendation") or "待核实"
    lines = [
        f"# 在线选品报告：{keyword}" + (f"（{marketplace} 站）" if marketplace else ""),
        "",
        f"- 查询结果 ID：`{result_id}`",
        f"- 关键词：{keyword}",
        f"- 站点：{marketplace or '待核实'}",
        ("- 数据模式：Amazon 查询与 Google Trends CSV 导入（非实时）"
         if trend.get("source") == "google_trends_csv" else "- 数据模式：online（在线采集，绝不自动切换模拟）"),
        f"- 总体标注：{data.get('overall_label') or '待核实'}",
        f"- 整体状态：{online.get('status') or 'error'}",
        f"- 完整度：{meta.get('completeness') or 'missing'}",
        f"- 含模拟数据：{bool(data.get('contains_simulated'))}",
        f"- 来源标识：{meta.get('source') or 'online:amazon+google_trends'}",
        f"- 报告更新时间：{meta.get('updated_at') or '待核实'}",
        f"- 是否命中缓存：{bool(meta.get('cache_hit'))}",
    ]
    if proxy:
        lines.append(
            f"- 代理配置：模式={proxy.get('selected_mode')}；生效来源={proxy.get('effective_source')}；"
            f"生效地址={proxy.get('effective_proxy') or '无'}；冲突={bool(proxy.get('conflict_detected'))}"
        )
    lines += [
        "",
        "## 各数据源状态与原采集时间",
        "",
    ]
    if sources:
        for src in sources:
            if not isinstance(src, dict):
                continue
            src_mode = src.get("mode") or "unknown"
            mode_label = src_mode if (not src.get("cached") or src_mode == "缓存") else f"{src_mode}（缓存）"
            detail_parts = [
                f"状态={src.get('status') or 'unknown'}",
                f"模式={mode_label}",
                f"原采集时间={src.get('collected_at') or '待核实'}",
            ]
            if src.get("http_status") is not None:
                detail_parts.append(f"HTTP={src.get('http_status')}")
            if src.get("error_code"):
                detail_parts.append(f"错误码={src.get('error_code')}")
            if src.get("retry_after_seconds") is not None:
                detail_parts.append(f"Retry-After={src.get('retry_after_seconds')}s")
            if src.get("dependency_missing"):
                detail_parts.append(f"缺依赖={src.get('dependency_missing')}")
            if src.get("failure_reason"):
                detail_parts.append(f"原因={src.get('failure_reason')}")
            lines.append(f"- {src.get('source') or 'unknown'}：" + "；".join(detail_parts))
    else:
        lines.append("- 无数据源状态记录")
    if trend.get("data"):
        lines += [
            "",
            "## Google Trends 摘要（相对热度指数，非销量）",
            "",
            f"- 地区：{trend.get('geo_label') or '待核实'}；时间范围：{trend.get('timeframe') or '待核实'}；点数：{trend.get('point_count') or len(trend.get('data') or [])}；方向：{trend.get('direction') or '待核实'}",
        ]
    if steps:
        lines += ["", "## 九步调研摘要", ""]
        for step in steps:
            if not isinstance(step, dict):
                continue
            lines.append(f"- 第 {step.get('index')} 步 {step.get('name')}（{step.get('status')}）：{step.get('summary')}")
    lines += ["", "## 真实竞品候选（仅展示实际返回，销量无证据为 null）", ""]
    if candidates:
        for item in candidates[:10]:
            if not isinstance(item, dict):
                continue
            price_txt = f"{item.get('price')} {item.get('currency') or ''}".strip() if item.get("price") is not None else "待核实"
            lines.append(
                f"- 排名 {item.get('rank') or '—'} | {item.get('asin') or '待核实'} | {item.get('title') or '待核实'} | "
                f"价格 {price_txt} | 评分 {item.get('rating') if item.get('rating') is not None else '待核实'} | "
                f"评论数 {item.get('review_count') if item.get('review_count') is not None else '待核实'} | "
                f"原采集时间 {item.get('collected_at') or '待核实'}"
            )
    else:
        lines.append("- 无真实候选")
    if details_by_asin:
        lines += ["", "## 已采集商品详情（单 ASIN 按需只读）", ""]
        for asin, det in details_by_asin.items():
            if not isinstance(det, dict):
                continue
            if det.get("status") == "ok":
                rev = det.get("review_summary") if isinstance(det.get("review_summary"), dict) else {}
                p_txt = f"{det.get('price')} {det.get('currency')}" if det.get("price") and det.get("currency") else "待核实"
                lines.append(
                    f"- ASIN {asin}（模式={det.get('mode')}，原采集时间={det.get('collected_at')}）：品牌={det.get('brand') or '待核实'}；"
                    f"价格={p_txt}；评分={det.get('rating') or '待核实'}；评论数={det.get('review_count') if det.get('review_count') is not None else '待核实'}；"
                    f"公开评论样本={rev.get('review_sample_count') or 0} 条"
                )
            else:
                lines.append(f"- ASIN {asin}：详情获取失败（{det.get('error_code')}，原采集时间={det.get('collected_at')}）：{det.get('failure_reason')}")
    if analysis_history:
        lines += ["", "## 本会话分析与追问记录", ""]
        for entry in analysis_history:
            if not isinstance(entry, dict):
                continue
            role_label = (
                "提问" if entry.get("role") == "user"
                else (
                    "分析（已调用模型·已通过证据校验）"
                    if entry.get("model_called") and entry.get("answer_verified") is not False
                    else (
                        "事实总结（已调用模型·原答案未通过证据校验已丢弃）"
                        if entry.get("model_called")
                        else "分析（未调用模型·仅事实）"
                    )
                )
            )
            lines.append(f"- **{role_label}**：{entry.get('content')}")
    lines += ["", "## 缺项与警告", ""]
    if warnings:
        lines.extend(f"- {w}" for w in warnings)
    else:
        lines.append("- 无")
    lines += [
        "",
        f"## 结论：{recommendation}",
        "",
        "说明：仅基于本次查询绑定的真实结果导出；失败源不填模拟数据，缺失字段不补零。",
    ]
    return "\n".join(lines) + "\n"


def _research_mode(body: dict[str, Any]) -> str:
    raw = body.get("mode")
    if raw in (None, ""):
        raw = body.get("data_mode")
    if raw in (None, ""):
        return "mock"
    mode = str(raw).strip().lower()
    if mode not in {"erp", "online", "import", "mock"}:
        raise ApiError("mode 只能是 erp / online / import / mock")
    return mode


def product_research(body: dict[str, Any]) -> dict[str, Any]:
    mode = _research_mode(body)
    dimension = str(body.get("dimension") or "all").strip().lower()
    if dimension not in ("all", "trend", "competitors", "market", "trend_competitors"):
        raise ApiError("dimension 只能是 all / trend / competitors / market / trend_competitors")
    if mode == "online":
        from .research_online import handle_online_research

        raw_keyword = body.get("keyword")
        if raw_keyword is None or not str(raw_keyword).strip():
            raise ApiError("在线选品必须输入非空关键词（不允许空值或纯空格），未代填演示词", status=400, code="missing_keyword")
        session_id = _clean_session_id(body.get("session_id"))
        online_body = {
            "keyword": str(raw_keyword).strip(),
            "marketplace": body.get("marketplace") or "US",
            "mode": "online",
            "dimension": dimension,
        }
        for key in ("sale_price", "target_profit", "fees_total", "actual_quote", "dimension_scores", "sourcing_keyword", "sourcing_max_results"):
            if key in body and body.get(key) not in (None, ""):
                online_body[key] = body.get(key)
        if "trends_csv" in body:
            text = body["trends_csv"]
            if (dimension != "all" or online_body["marketplace"] != "US"
                    or not isinstance(text, str) or not text.strip()
                    or len(text.encode("utf-8")) > 256 * 1024):
                raise ApiError("请选择美国站完整调研，并上传不超过 256 KiB 的趋势 CSV")
            from ecommerce_agent_platform.context.product_research.trends_csv import summarize_csv_text
            try:
                summary = summarize_csv_text(text, online_body["keyword"])
            except ValueError:
                raise ApiError("趋势 CSV 与当前关键词不匹配或数据无效，请重新导入") from None

            class ImportedTrend:
                last_collected_at = summary["collected_at"]

                def fetch(self, keyword, marketplace, timeframe):
                    return summary

            result = handle_online_research(online_body, trends_provider=ImportedTrend())
            result["meta"]["source"] = "online:amazon+import:google_trends_csv"
        else:
            result = handle_online_research(online_body)
        data = result.get("data") if isinstance(result.get("data"), dict) else None
        payload = dict(result)
        payload["is_mock"] = False
        payload["keyword"] = (data.get("keyword") if data else None) or str(raw_keyword).strip()
        payload["recommendation"] = data.get("recommendation") if data else None
        payload["contains_simulated"] = bool(data.get("contains_simulated")) if data else False
        if data is not None:
            result_id = _store_online_result(payload, session_id)
            payload["result_id"] = result_id
            payload["export_url"] = f"/api/product-research/export-markdown?dataset=online&result_id={result_id}"
        else:
            payload["result_id"] = None
            payload["export_url"] = None
        return payload
    if mode in {"erp", "import"}:
        labels = {"erp": "教学 ERP", "import": "报表导入"}
        return {
            "status": "error",
            "data": None,
            "is_mock": False,
            "reason_code": "mode_not_applicable",
            "message": f"选品调研不使用{labels[mode]}。请选择在线采集，或由用户主动选择模拟模式。",
            "meta": {
                "mode": mode,
                "source": f"{mode}:product_research",
                "updated_at": None,
                "completeness": "missing",
                "is_mock": False,
                "missing_fields": [],
            },
        }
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
        dimension=dimension,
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
    payload["meta"] = {
        "mode": "mock",
        "source": "mock:product_research_demo",
        "updated_at": payload.get("as_of") or None,
        "completeness": "complete" if payload.get("is_mock") else "partial",
        "is_mock": True,
        "missing_fields": list(payload.get("missing_all") or []),
    }
    payload["status"] = payload.get("status") or "ok"
    if dataset == "missing":
        payload["dataset_note"] = (
            "选品模块没有独立的缺数夹具：缺数异常阻断集按五维证据不齐调用 run_research（dimension_scores=None），"
            "综合评分由后端返回 null / pending_verification，不硬打分。"
        )
    return payload


def product_research_markdown(
    dataset: str,
    *,
    result_id: str | None = None,
    session_id: str | None = None,
) -> str:
    if dataset == "online":
        online = _get_online_result(result_id, _clean_session_id(session_id))
        return _render_online_markdown(online, str(result_id).strip())
    with _RESEARCH_LOCK:
        result = _LAST_RESEARCH.get(dataset)
    if result is None:
        product_research({"dataset": dataset})
        with _RESEARCH_LOCK:
            result = _LAST_RESEARCH[dataset]
    return export_markdown(result)


def product_research_proxy_status() -> dict[str, Any]:
    from ecommerce_agent_platform.context.product_research.online_controls import diagnose_proxy_config
    return {"status": "ok", "proxy": diagnose_proxy_config()}


def product_research_detail(
    body: dict[str, Any],
    *,
    session_id: str | None = None,
    detail_fetcher=None,
) -> dict[str, Any]:
    from ecommerce_agent_platform.context.product_research.online_controls import get_default_cache
    from ecommerce_agent_platform.context.product_research.product_detail import (
        AmazonDetailFetcher,
        validate_asin,
    )

    rid = str(body.get("result_id") or "").strip()
    sid = _clean_session_id(session_id if session_id is not None else body.get("session_id"))
    snapshot = _get_online_result(rid, sid)
    valid_asin = validate_asin(body.get("asin"))
    if not valid_asin:
        raise ApiError("ASIN 格式无效（须为 10 位大写字母或数字），拒绝请求任意地址", status=400, code="invalid_asin")
    data = snapshot.get("data") if isinstance(snapshot.get("data"), dict) else {}
    allowed_asins = {
        str(item.get("asin") or "").strip().upper()
        for item in (data.get("candidates") or [])
        if isinstance(item, dict) and item.get("asin")
    }
    if valid_asin not in allowed_asins:
        raise ApiError(f"ASIN {valid_asin} 不在本次查询候选中，拒绝抓取非候选商品", status=400, code="asin_not_in_candidates")
    marketplace = str(data.get("marketplace") or "US").upper()
    fetcher = detail_fetcher or AmazonDetailFetcher(cache=get_default_cache())
    detail = fetcher.fetch_detail(valid_asin, marketplace=marketplace)
    with _RESEARCH_LOCK:
        entry = _ONLINE_RESULTS.get(rid)
        if entry is not None and entry[1] == sid:
            stored_data = entry[2].setdefault("data", {})
            if isinstance(stored_data, dict):
                stored_data.setdefault("details_by_asin", {})[valid_asin] = copy.deepcopy(detail)
    return {
        "status": detail.get("status") or "error",
        "result_id": rid,
        "asin": valid_asin,
        "detail": detail,
        "search_preserved": True,
    }


def product_research_analyze(
    body: dict[str, Any],
    *,
    session_id: str | None = None,
    llm_client=None,
) -> dict[str, Any]:
    from ecommerce_agent_platform.context.product_research.evidence_analysis import (
        analyze_online_research,
    )

    rid = str(body.get("result_id") or "").strip()
    sid = _clean_session_id(session_id if session_id is not None else body.get("session_id"))
    snapshot = _get_online_result(rid, sid)
    data = snapshot.get("data") if isinstance(snapshot.get("data"), dict) else {}
    history = list(data.get("analysis_history") or [])
    question = str(body.get("question") or "").strip()
    result = analyze_online_research(snapshot, question, history, client=llm_client)
    if result.get("status") in {"ok", "facts_only", "evidence_unverified"}:
        q_text = result.get("question") or question
        new_turns = [
            {"role": "user", "content": q_text, "updated_at": result.get("updated_at")},
            {
                "role": "assistant",
                "content": result.get("answer") or "",
                "model_called": bool(result.get("model_called")),
                "answer_verified": bool(result.get("answer_verified")),
                "status": result.get("status"),
                "updated_at": result.get("updated_at"),
            },
        ]
        with _RESEARCH_LOCK:
            entry = _ONLINE_RESULTS.get(rid)
            if entry is not None and entry[1] == sid:
                stored_data = entry[2].setdefault("data", {})
                if isinstance(stored_data, dict):
                    hist = list(stored_data.get("analysis_history") or [])
                    hist.extend(new_turns)
                    stored_data["analysis_history"] = hist[-12:]
                    history = list(stored_data["analysis_history"])
    result["result_id"] = rid
    result["history"] = history
    return result


# ---------------------------------------------------------------- 供应链
class SupplyChainRuntime:
    """单例工作流：保留内存草稿、审批单、模拟 ERP 与审计。"""

    def __init__(self, *, ledger_factory=InMemoryAuditLedger) -> None:
        self.ledger_factory = ledger_factory
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        snap_repo = JsonFileReplenishmentSnapshotRepository()
        self.snapshot_repo = snap_repo
        self.draft_repo = InMemoryReplenishmentDraftRepository()
        repl = ReplenishmentSimulationService(draft_repository=self.draft_repo, snapshot_repository=snap_repo)
        self.supplier_repo = JsonMockSupplierRepository()
        self.ledger = self.ledger_factory()
        self.workflow = SupplyChainMvpWorkflowService(
            replenishment_service=repl,
            po_repository=InMemoryPurchaseOrderRepository(),
            control_plane=InMemoryApprovalIntakeService(),
            erp_writer=MockErpPurchaseOrderWriter(
                MockErpPurchaseValidator(self.supplier_repo.erp_supplier_master_ids())
            ),
            audit_ledger=self.ledger,
        )
        self.policy_replay = PolicyReplay(self.ledger)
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
        mode = str(body.get("mode") or body.get("data_mode") or "mock").strip().lower()
        if mode not in {"erp", "online", "import", "mock"}:
            raise ApiError("mode 只能是 erp / online / import / mock")
        if mode != "mock":
            return self._replenishment_external(body, mode)
        dataset = body.get("dataset") or "normal"
        sku = body.get("sku") or "white"
        if dataset not in ("normal", "missing"):
            raise ApiError("dataset 只能是 normal 或 missing")
        budget = _decimal(body.get("budget_cny"), "预算上限")
        with self.lock:
            snap = self._snapshot(sku, dataset)
            return self.simulate_snapshot(snap, dataset, sku, budget)

    def simulate_snapshot(self, snap, dataset, sku, budget):
        with self.lock:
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
            "mode": "mock",
            "meta": {
                "mode": "mock",
                "source": "mock:demo_replenishment_snapshots",
                "updated_at": to_jsonable(snap.as_of),
                "completeness": "complete" if status == "ok" else "partial",
                "is_mock": True,
                "missing_fields": [],
            },
        }

    def _replenishment_external(self, body: dict[str, Any], mode: str) -> dict[str, Any]:
        """非 mock 模式：只读外部数据，失败即停，禁止生成模拟草稿。"""
        from datetime import date, timedelta

        from ecommerce_agent_platform.interface.web.adapters.gateway import get_gateway
        from ecommerce_agent_platform.interface.web.bootstrap import current_data_service

        sku = str(body.get("sku") or "")
        sku_key = str(body.get("sku_key") or "").strip()
        store_id = str(body.get("store_id") or "").strip()
        warehouse_id = str(body.get("warehouse_id") or "").strip()
        source = f"{mode}:supply_chain"
        base = {
            "status": "error",
            "is_mock": False,
            "mode": mode,
            "sku": sku or None,
            "sku_key": sku_key or None,
            "draft": None,
            "orders": [],
            "recommendations_blocked": True,
            "meta": {
                "mode": mode,
                "source": source,
                "updated_at": None,
                "completeness": "missing",
                "is_mock": False,
                "missing_fields": [],
                "erp_label": "教学 ERP" if mode == "erp" else None,
            },
        }
        from ecommerce_agent_platform.context.agent_orchestrator.anonymization import (
            contains_redaction_placeholder,
        )
        if mode == "online":
            base["reason_code"] = "online_not_applicable"
            base["message"] = "供应链补货不使用在线采集。请选择教学 ERP、导入报表，或由用户主动选择模拟模式。"
            return base
        if mode == "import":
            if any(contains_redaction_placeholder(v) for v in (sku_key, store_id, warehouse_id)):
                base["reason_code"] = "sku_identifier_corrupted"
                base["message"] = "商品编号或店仓编号在脱敏或传递中被改写/遮蔽，已停止查询，不会误报数据集为空。"
                return base
            missing = [name for name, value in (("sku_key", sku_key), ("store_id", store_id), ("warehouse_id", warehouse_id)) if not value]
            if missing:
                base["reason_code"] = "missing_required_fields"
                base["message"] = "导入补货需要 sku_key、store_id、warehouse_id，信息不足时不猜测，也不改用模拟快照。"
                base["meta"]["missing_fields"] = missing
                return base
            blocked = self._combination_allowed(mode, store_id, warehouse_id, sku_key)
            if blocked is not None:
                base.update(blocked)
                return base
            inventory = get_gateway().read(
                "inventory",
                {"sku_key": sku_key, "store_id": store_id, "warehouse_id": warehouse_id, "limit": 50, "offset": 0},
                "import",
            )
            if inventory.get("status") == "error" or not inventory.get("data"):
                base["reason_code"] = inventory.get("reason_code") or "import_data_missing"
                base["message"] = inventory.get("message") or "导入模式下没有可用库存，已停止补货建议，未改用模拟数据。"
                base["meta"] = inventory.get("meta") or base["meta"]
                return base
            base["status"] = "pending_verification"
            base["reason_code"] = "import_replenishment_incomplete"
            base["message"] = "已读取导入库存，但补货仍缺销量、在途或报价等字段，待核实，未生成模拟草稿。"
            base["meta"] = inventory.get("meta") or base["meta"]
            base["data"] = inventory.get("data")
            return base

        service = current_data_service()
        if service is None:
            from ecommerce_agent_platform.interface.web.adapters.registry import get_data_service
            service = get_data_service()
        if service is None or getattr(service, "_erp_client", None) is None:
            # 允许测试注入的 FakeDataService：只要提供 read 即可继续
            if service is None or not hasattr(service, "read"):
                base["reason_code"] = "erp_client_unconfigured"
                base["message"] = "教学 ERP 客户端未配置。当前 ERP 不可用，已停止补货建议，未生成模拟草稿。"
                return base
            probe = service.read("inventory", {"sku_key": sku_key or "probe", "limit": 1, "offset": 0}, "erp")
            if isinstance(probe, dict) and probe.get("reason_code") in {"erp_client_missing", "erp_client_unconfigured"}:
                base["reason_code"] = "erp_client_unconfigured"
                base["message"] = probe.get("message") or "教学 ERP 客户端未配置。已停止补货建议，未生成模拟草稿。"
                return base
            if isinstance(probe, dict) and probe.get("status") == "error" and not probe.get("data"):
                code = probe.get("reason_code")
                base["reason_code"] = "erp_client_unconfigured" if code == "erp_client_missing" else (code or "erp_read_failed")
                base["message"] = probe.get("message") or "教学 ERP 读取失败，已停止补货建议，未改用模拟数据。"
                base["meta"] = probe.get("meta") or base["meta"]
                detail_code = probe.get("error_detail_code") or (base["meta"] or {}).get("error_detail_code")
                if detail_code:
                    base["error_detail_code"] = detail_code
                return base

        if any(contains_redaction_placeholder(v) for v in (sku_key, store_id, warehouse_id)):
            base["reason_code"] = "sku_identifier_corrupted"
            base["message"] = "商品编号或店仓编号在脱敏或传递中被改写/遮蔽，已停止查询，不会误报数据集为空。"
            return base
        missing = [name for name, value in (("sku_key", sku_key), ("store_id", store_id), ("warehouse_id", warehouse_id)) if not value]
        if missing:
            base["reason_code"] = "missing_required_fields"
            base["message"] = "ERP 补货需要 sku_key、store_id、warehouse_id，信息不足时不猜测，也不改用模拟快照。"
            base["meta"]["missing_fields"] = missing
            return base
        blocked = self._combination_allowed("erp", store_id, warehouse_id, sku_key)
        if blocked is not None:
            base.update(blocked)
            return base

        as_of_raw = str(body.get("as_of") or date.today().isoformat())
        try:
            as_of = date.fromisoformat(as_of_raw[:10])
        except ValueError:
            base["reason_code"] = "invalid_as_of"
            base["message"] = "as_of 必须是 YYYY-MM-DD。"
            return base
        end_date = str(body.get("end_date") or as_of.isoformat())
        start_date = str(body.get("start_date") or (as_of - timedelta(days=29)).isoformat())
        budget = body.get("budget_cny")
        if budget in (None, ""):
            base["reason_code"] = "missing_budget"
            base["message"] = "ERP 补货需要用户明确提供预算 budget_cny，不使用演示默认预算。"
            base["meta"]["missing_fields"] = ["budget_cny"]
            base["parameter_sources"] = {"budget_cny": "missing", "safety_days": "missing"}
            return base
        safety_days = body.get("safety_days")
        safety_source = "user_input"
        if safety_days in (None, ""):
            product_env = service.read("products", {"sku_key": sku_key, "limit": 5, "offset": 0}, "erp")
            product_rows = product_env.get("data") if isinstance(product_env, dict) else []
            product_row = next((row for row in product_rows or [] if isinstance(row, dict) and str(row.get("sku_key") or row.get("sku") or "") == sku_key), None)
            if isinstance(product_row, dict) and product_row.get("safety_days") not in (None, ""):
                safety_days = product_row.get("safety_days")
                safety_source = "erp:products.safety_days"
            else:
                base["reason_code"] = "missing_safety_days"
                base["message"] = "安全天数缺失：教学 ERP 商品未提供 safety_days，且用户未填写，不使用演示默认 7 天。"
                base["meta"]["missing_fields"] = ["safety_days"]
                base["parameter_sources"] = {"budget_cny": "user_input", "safety_days": "missing"}
                base["sku_key"] = sku_key
                base["store_id"] = store_id
                base["warehouse_id"] = warehouse_id
                return base
        if isinstance(safety_days, bool) or isinstance(safety_days, float):
            base["reason_code"] = "invalid_safety_days"
            base["message"] = "safety_days 必须是整数。"
            return base
        try:
            safety_days_int = int(safety_days)
        except (TypeError, ValueError):
            base["reason_code"] = "invalid_safety_days"
            base["message"] = "safety_days 必须是整数。"
            return base
        from ecommerce_agent_platform.infrastructure.erp.replenishment_bridge import (
            run_single_sku_replenishment_from_data_service,
        )
        try:
            result = run_single_sku_replenishment_from_data_service(
                service,
                sku_key=sku_key,
                store_id=store_id,
                warehouse_id=warehouse_id,
                as_of=as_of,
                start_date=start_date,
                end_date=end_date,
                safety_days=safety_days_int,
                budget_cny=str(budget),
                mode="erp",
                use_cache=True,
            )
        except Exception as exc:
            base["reason_code"] = "erp_read_failed"
            base["message"] = f"教学 ERP 补货读取失败：{type(exc).__name__}。未改用模拟数据。"
            base["sku_key"] = sku_key
            base["store_id"] = store_id
            base["warehouse_id"] = warehouse_id
            base["parameter_sources"] = {
                "budget_cny": "user_input",
                "safety_days": safety_source,
                "sku_key": "user_selected",
                "store_id": "user_selected",
                "warehouse_id": "user_selected",
            }
            return base
        payload = to_jsonable(result)
        payload["is_mock"] = False
        payload["mode"] = "erp"
        payload["draft"] = None
        payload["recommendations_blocked"] = payload.get("status") in {"error", "stop", "pending_verification"}
        payload["sku_key"] = sku_key
        payload["store_id"] = store_id
        payload["warehouse_id"] = warehouse_id
        payload["parameter_sources"] = {
            "budget_cny": "user_input",
            "safety_days": safety_source,
            "sku_key": "user_selected",
            "store_id": "user_selected",
            "warehouse_id": "user_selected",
        }
        payload["meta"] = {
            "mode": "erp",
            "source": "erp:replenishment_bridge",
            "updated_at": payload.get("as_of"),
            "completeness": "complete" if payload.get("status") == "ok" else "partial",
            "is_mock": False,
            "missing_fields": list(payload.get("missing_fields") or []),
            "erp_label": "教学 ERP",
        }
        detail_code = payload.get("error_detail_code")
        if detail_code:
            payload["meta"]["error_detail_code"] = detail_code
        if payload.get("reason_code") == "erp_client_missing":
            payload["reason_code"] = "erp_client_unconfigured"
        return payload

    def catalog(self, params: dict[str, Any]) -> dict[str, Any]:
        """按模式返回可选店铺/仓库/SKU。mock 才使用演示预设。"""
        mode = str(params.get("mode") or params.get("data_mode") or "mock").strip().lower()
        if mode not in {"erp", "online", "import", "mock"}:
            raise ApiError("mode 只能是 erp / online / import / mock")
        if mode == "mock":
            rows = [
                {"store_id": "store-A", "warehouse_id": "US-FBA-01", "sku_key": item["sku_key"], "sku": key}
                for key, item in SKU_CHOICES.items()
            ]
            return {
                "status": "ok",
                "mode": mode,
                "is_mock": True,
                "stores": ["store-A"],
                "warehouses": ["US-FBA-01"],
                "skus": rows,
                "meta": {"mode": "mock", "source": "mock:demo_sku_presets", "is_mock": True, "completeness": "complete", "updated_at": None, "missing_fields": []},
            }
        if mode == "online":
            return {
                "status": "error",
                "mode": mode,
                "is_mock": False,
                "stores": [],
                "warehouses": [],
                "skus": [],
                "reason_code": "online_not_applicable",
                "message": "供应链目录不使用在线采集。",
                "meta": {"mode": "online", "source": "online:supply_chain", "is_mock": False, "completeness": "missing", "updated_at": None, "missing_fields": []},
            }
        from ecommerce_agent_platform.interface.web.adapters.gateway import get_gateway
        inv_filters: dict[str, Any] = {"limit": 100, "offset": 0}
        store_f = str(params.get("store_id") or "").strip()
        wh_f = str(params.get("warehouse_id") or "").strip()
        if store_f:
            inv_filters["store_id"] = store_f
        if wh_f:
            inv_filters["warehouse_id"] = wh_f
        inventory = get_gateway().read("inventory", inv_filters, mode)
        if inventory.get("status") == "error":
            err_meta = inventory.get("meta") or {"mode": mode, "is_mock": False, "completeness": "missing", "missing_fields": [], "source": f"{mode}:inventory", "updated_at": None}
            err_payload: dict[str, Any] = {
                "status": "error",
                "mode": mode,
                "is_mock": False,
                "stores": [],
                "warehouses": [],
                "skus": [],
                "reason_code": inventory.get("reason_code") or "catalog_unavailable",
                "message": inventory.get("message") or "无法读取有效库存目录，请先接入数据或改选其他模式。",
                "meta": err_meta,
            }
            detail_code = inventory.get("error_detail_code") or err_meta.get("error_detail_code")
            if detail_code:
                err_payload["error_detail_code"] = detail_code
            return err_payload
        completeness = str((inventory.get("meta") or {}).get("completeness") or "missing")
        if completeness != "complete":
            inv_meta = dict(inventory.get("meta") or {"mode": mode, "is_mock": False, "completeness": completeness, "missing_fields": [], "source": f"{mode}:inventory", "updated_at": None})
            returned_count = inv_meta.get("returned_count")
            if returned_count is None:
                returned_count = len(inventory.get("data") or [])
            total_count = inv_meta.get("total")
            pages_fetched = inv_meta.get("pages_fetched")
            if total_count is not None and pages_fetched is not None:
                range_desc = f"已读取 {returned_count}/{total_count} 条（共 {pages_fetched} 页，分页未读完）"
            elif total_count is not None:
                range_desc = f"已读取 {returned_count}/{total_count} 条（分页未读完）"
            else:
                range_desc = f"已读取 {returned_count} 条（总数未知，分页未读完）"
            observed_stores: list[str] = []
            observed_warehouses: list[str] = []
            for row in list(inventory.get("data") or []):
                if not isinstance(row, dict):
                    continue
                s_name = str(row.get("store_name") or row.get("store_id") or "").strip()
                w_name = str(row.get("warehouse_name") or row.get("warehouse_id") or row.get("wid") or "").strip()
                if s_name and s_name not in {"0", "None"} and s_name not in observed_stores:
                    observed_stores.append(s_name)
                if w_name and w_name not in observed_warehouses:
                    observed_warehouses.append(w_name)
            return {
                "status": "error",
                "mode": mode,
                "is_mock": False,
                "stores": [],
                "warehouses": [],
                "skus": [],
                "observed_stores": observed_stores[:20],
                "observed_warehouses": observed_warehouses[:20],
                "catalog_empty": False,
                "max_pages_cap": 10,
                "fetched_range": {
                    "returned_count": returned_count,
                    "total": total_count,
                    "pages_fetched": pages_fetched,
                    "complete": False,
                },
                "reason_code": "catalog_incomplete",
                "message": f"库存目录分页未读完：{range_desc}，并非没有商品。不能把已读范围当作完整可选目录，已停止补货建议；请限定店铺/仓库或指定具体 SKU 后重试。",
                "meta": inv_meta,
            }
        rows = []
        pending_match_rows = []
        stores: list[str] = []
        warehouses: list[str] = []
        for row in list(inventory.get("data") or []):
            if not isinstance(row, dict):
                continue
            store_id = str(row.get("store_id") or "").strip()
            warehouse_id = str(row.get("warehouse_id") or row.get("wid") or row.get("warehouse_name") or "").strip()
            sku_key = str(row.get("sku_key") or row.get("sku") or "").strip()
            if row.get("store_match_status") == "pending_store_match" or not store_id:
                if warehouse_id and sku_key:
                    pending_match_rows.append({
                        "warehouse_id": warehouse_id,
                        "sku_key": sku_key,
                        "batch_no": row.get("batch_no"),
                        "quantity": row.get("quantity"),
                        "available": row.get("available"),
                        "store_match_status": "pending_store_match",
                    })
                continue
            if not (store_id and warehouse_id and sku_key):
                continue
            if store_id not in stores:
                stores.append(store_id)
            if warehouse_id not in warehouses:
                warehouses.append(warehouse_id)
            item = {"store_id": store_id, "warehouse_id": warehouse_id, "sku_key": sku_key}
            store_name_val = str(row.get("store_name") or "").strip()
            wh_name_val = str(row.get("warehouse_name") or "").strip()
            if store_name_val:
                item["store_name"] = store_name_val
            if wh_name_val:
                item["warehouse_name"] = wh_name_val
            if item not in rows:
                rows.append(item)
        raw_inv_rows = [row for row in list(inventory.get("data") or []) if isinstance(row, dict)]
        zero_available_skus: list[str] = []
        unique_skus: list[str] = []
        zero_available_rows = 0
        for row in raw_inv_rows:
            sku_v = str(row.get("sku_key") or row.get("sku") or "").strip()
            if sku_v and sku_v not in unique_skus:
                unique_skus.append(sku_v)
            avail_v = row.get("available")
            if isinstance(avail_v, (int, float)) and not isinstance(avail_v, bool) and avail_v <= 0:
                zero_available_rows += 1
                if sku_v and sku_v not in zero_available_skus:
                    zero_available_skus.append(sku_v)
        stock_summary = {
            "total_rows": len(raw_inv_rows),
            "matched_rows": sum(
                1 for r in raw_inv_rows
                if r.get("store_match_status") != "pending_store_match" and str(r.get("store_id") or "").strip()
            ),
            "pending_store_match_rows": len(pending_match_rows),
            "unique_sku_count": len(unique_skus),
            "zero_available_rows": zero_available_rows,
            "zero_available_skus": zero_available_skus[:10],
        }
        if not rows:
            return {
                "status": "pending_verification" if pending_match_rows else "error",
                "mode": mode,
                "is_mock": False,
                "stores": stores,
                "warehouses": warehouses,
                "skus": [],
                "pending_match_rows": pending_match_rows,
                "stock_summary": stock_summary,
                "reason_code": "pending_store_match" if pending_match_rows else "catalog_empty",
                "message": (
                    "已读取到库存记录，但 store_id 为 0/空且店名为空，均待匹配店铺后才能补货试算。"
                    if pending_match_rows
                    else "当前模式没有可选的店铺、仓库或 SKU。请先导入或接入有效数据，系统不会改用演示 SKU。"
                ),
                "meta": inventory.get("meta") or {"mode": mode, "is_mock": False, "completeness": "missing", "missing_fields": ["sku_key"], "source": f"{mode}:inventory", "updated_at": None},
            }
        return {
            "status": "ok",
            "mode": mode,
            "is_mock": False,
            "stores": stores,
            "warehouses": warehouses,
            "skus": rows,
            "pending_match_rows": pending_match_rows,
            "stock_summary": stock_summary,
            "meta": inventory.get("meta"),
        }

    def inventory_preview(self, params: dict[str, Any]) -> dict[str, Any]:
        """按店铺、仓库、SKU 读取标准化库存事实（支持新鲜度与手动刷新，不回退 mock）。"""
        mode = str(params.get("mode") or params.get("data_mode") or "erp").strip().lower()
        if mode == "mock":
            snap = self._snapshot(str(params.get("sku") or "white"), str(params.get("dataset") or "normal"))
            inv = snap.inventory
            return {
                "status": "ok",
                "mode": "mock",
                "is_mock": True,
                "items": [{
                    "store_id": snap.store_id,
                    "warehouse_id": snap.warehouse_id,
                    "sku_key": snap.sku_key,
                    "quantity": inv.on_hand_available + inv.fba_available + (inv.reserved or 0),
                    "available": inv.on_hand_available + inv.fba_available,
                    "reserved": inv.reserved,
                    "store_match_status": "matched",
                }],
                "meta": {"mode": "mock", "source": "mock:demo_replenishment_snapshots", "is_mock": True, "completeness": "complete", "updated_at": to_jsonable(snap.as_of), "missing_fields": []},
            }
        from ecommerce_agent_platform.context.agent_orchestrator.anonymization import (
            contains_redaction_placeholder,
        )
        from ecommerce_agent_platform.interface.web.adapters.gateway import get_gateway
        if mode == "erp":
            from ecommerce_agent_platform.interface.web.bootstrap import current_data_service
            from ecommerce_agent_platform.interface.web.adapters.registry import get_data_service
            erp_svc = current_data_service() or get_data_service()
            if erp_svc is None:
                return {
                    "status": "error",
                    "mode": "erp",
                    "is_mock": False,
                    "items": [],
                    "reason_code": "erp_client_unconfigured",
                    "message": "教学 ERP 客户端未配置（不会改用报表导入或模拟数据）。",
                    "meta": {"mode": "erp", "source": "erp:inventory", "updated_at": None, "completeness": "missing", "is_mock": False, "missing_fields": []},
                }
            if getattr(erp_svc, "_erp_client", None) is None and not getattr(erp_svc, "_adapters", None):
                probe = erp_svc.read("inventory", {"limit": 1, "offset": 0}, "erp")
                if isinstance(probe, dict) and probe.get("status") == "error":
                    return probe
        for field_name in ("store_id", "warehouse_id", "sku_key"):
            raw_val = params.get(field_name)
            if raw_val not in (None, "") and contains_redaction_placeholder(str(raw_val)):
                return {
                    "status": "error",
                    "mode": mode,
                    "is_mock": False,
                    "items": [],
                    "reason_code": "sku_identifier_corrupted",
                    "message": "商品编号或店仓编号在脱敏或传递中被改写/遮蔽，已停止查询，不会用损坏编号查询或误报数据集为空。",
                    "meta": {
                        "mode": mode,
                        "source": f"{mode}:inventory",
                        "updated_at": None,
                        "completeness": "missing",
                        "is_mock": False,
                        "missing_fields": [field_name],
                    },
                }
        flt: dict[str, Any] = {"limit": int(params.get("limit") or 100), "offset": int(params.get("offset") or 0)}
        for k in ("store_id", "warehouse_id", "sku_key", "force_refresh"):
            if params.get(k) not in (None, ""):
                flt[k] = params[k]
        env = get_gateway().read("inventory", flt, mode)
        if env.get("status") == "error":
            return env
        items = list(env.get("data") or [])
        meta = dict(env.get("meta") or {})
        if not items and env.get("reason_code") == "import_no_match":
            sku_q = str(params.get("sku_key") or "").strip()
            if sku_q:
                by_sku = get_gateway().read("inventory", {"sku_key": sku_q, "limit": 5, "offset": 0}, mode)
                if by_sku.get("data"):
                    return {
                        "status": "error",
                        "mode": mode,
                        "is_mock": False,
                        "items": [],
                        "reason_code": "invalid_combination",
                        "message": f"SKU {sku_q} 已存在导入库存中，但与指定店铺/仓库组合不符，未返回其他店仓数据。",
                        "meta": meta,
                    }
            return {
                "status": "error",
                "mode": mode,
                "is_mock": False,
                "items": [],
                "reason_code": "filter_no_match",
                "message": env.get("message") or "已导入库存数据，但当前筛选条件未匹配到记录（数据集非空）。",
                "meta": meta,
            }
        if not items:
            return {
                "status": env.get("status"),
                "mode": mode,
                "is_mock": False,
                "items": [],
                "meta": meta,
                "reason_code": env.get("reason_code"),
                "message": env.get("message"),
            }
        completeness = str(meta.get("completeness") or "")
        return {
            "status": "ok" if completeness == "complete" else "pending_verification",
            "mode": mode,
            "is_mock": False,
            "items": items,
            "replenishment_ready": False,
            "replenishment_note": "已查得库存总量与可用量；缺销量、在途或报价仅阻止补货建议，不影响当前库存查询。",
            "meta": meta,
            "reason_code": env.get("reason_code"),
            "message": env.get("message"),
        }

    def replenishment_candidates(self, params: dict[str, Any]) -> dict[str, Any]:
        """自然语言入口：有明确 SKU 时直查单品库存不扫目录；无 SKU 时列出已读范围与待补充参数，绝不猜值。"""
        mode = str(params.get("mode") or params.get("data_mode") or "erp").strip().lower()
        store_f = str(params.get("store_id") or "").strip()
        wh_f = str(params.get("warehouse_id") or "").strip()
        sku_f = str(params.get("sku_key") or "").strip()
        if sku_f and mode in {"erp", "import"}:
            return self.inventory_preview({
                "mode": mode,
                "store_id": store_f or None,
                "warehouse_id": wh_f or None,
                "sku_key": sku_f,
            })
        cat_params: dict[str, Any] = {"mode": mode}
        if store_f:
            cat_params["store_id"] = store_f
        if wh_f:
            cat_params["warehouse_id"] = wh_f
        cat = self.catalog(cat_params)
        if cat.get("status") == "error":
            if cat.get("reason_code") == "catalog_incomplete":
                out = dict(cat)
                out.setdefault("candidates", [])
                out.setdefault("catalog_empty", False)
                out["next_step"] = "分页未读完，不能推断全局补货结论。请直接指定具体 SKU 查询库存，或缩小 store_id/warehouse_id 范围后核验。"
                return out
            return cat
        skus = [
            row for row in (cat.get("skus") or [])
            if (not store_f or row.get("store_id") == store_f or row.get("store_name") == store_f)
            and (not wh_f or row.get("warehouse_id") == wh_f or row.get("warehouse_name") == wh_f)
            and (not sku_f or row.get("sku_key") == sku_f)
        ]
        pending_rows = [
            row for row in (cat.get("pending_match_rows") or [])
            if (not wh_f or row.get("warehouse_id") == wh_f)
            and (not sku_f or row.get("sku_key") == sku_f)
        ]
        out_candidates: dict[str, Any] = {
            "status": "pending_verification",
            "mode": mode,
            "is_mock": mode == "mock",
            "stores": cat.get("stores") or [],
            "warehouses": cat.get("warehouses") or [],
            "candidates": skus[:50],
            "pending_match_rows": pending_rows[:20],
            "missing_fields": ["safety_days", "budget_cny", "sales_orders", "shipments", "supplier_quotes"],
            "next_step": "请先限定 store_id、warehouse_id 与单 SKU（并提供 budget_cny / safety_days），再按需读取销量、在途与报价执行补货计算。",
            "meta": cat.get("meta"),
            "message": f"已读取 {len(skus)} 条可选店仓 SKU 组合（另有 {len(pending_rows)} 条待匹配店铺记录）。需指定店仓与预算后按单 SKU 核算补货。",
        }
        if isinstance(cat.get("stock_summary"), dict):
            out_candidates["stock_summary"] = cat["stock_summary"]
        return out_candidates

    def _combination_allowed(self, mode: str, store_id: str, warehouse_id: str, sku_key: str) -> dict[str, Any] | None:
        from ecommerce_agent_platform.interface.web.adapters.gateway import get_gateway

        scoped = get_gateway().read(
            "inventory",
            {"sku_key": sku_key, "store_id": store_id, "warehouse_id": warehouse_id, "limit": 100, "offset": 0},
            mode,
        )
        if scoped.get("status") == "error":
            if scoped.get("reason_code") in {"import_no_match", "filter_no_match"}:
                return {
                    "status": "error",
                    "mode": mode,
                    "is_mock": False,
                    "draft": None,
                    "recommendations_blocked": True,
                    "reason_code": "invalid_combination",
                    "message": "店铺、仓库与 SKU 组合不在当前库存记录中，已停止补货建议。",
                    "sku_key": sku_key,
                    "store_id": store_id,
                    "warehouse_id": warehouse_id,
                    "meta": scoped.get("meta") or {"mode": mode, "is_mock": False, "completeness": "missing", "missing_fields": [], "source": f"{mode}:inventory", "updated_at": None},
                }
            return {
                "status": "error",
                "mode": mode,
                "is_mock": False,
                "draft": None,
                "recommendations_blocked": True,
                "reason_code": scoped.get("reason_code") or "catalog_unavailable",
                "message": scoped.get("message") or "无法读取目标 SKU 库存记录，已停止补货建议。",
                "sku_key": sku_key,
                "store_id": store_id,
                "warehouse_id": warehouse_id,
                "meta": scoped.get("meta") or {"mode": mode, "is_mock": False, "completeness": "missing", "missing_fields": [], "source": f"{mode}:inventory", "updated_at": None},
                **({"error_detail_code": scoped["error_detail_code"]} if scoped.get("error_detail_code") else {}),
            }

        rows = [row for row in (scoped.get("data") or []) if isinstance(row, dict)]
        allowed = any(
            str(row.get("store_id") or "").strip() == store_id
            and str(row.get("warehouse_id") or row.get("wid") or row.get("warehouse_name") or "").strip() == warehouse_id
            and str(row.get("sku_key") or row.get("sku") or "").strip() == sku_key
            and row.get("store_match_status") != "pending_store_match"
            for row in rows
        )
        if allowed:
            return None

        meta = dict(scoped.get("meta") or {"mode": mode, "is_mock": False, "completeness": "missing", "missing_fields": [], "source": f"{mode}:inventory", "updated_at": None})
        completeness = str(meta.get("completeness") or "missing")
        if completeness != "complete":
            returned_count = meta.get("returned_count")
            if returned_count is None:
                returned_count = len(rows)
            total_count = meta.get("total")
            pages_fetched = meta.get("pages_fetched")
            range_desc = (
                f"已读取 {returned_count}/{total_count} 条（共 {pages_fetched} 页，分页未读完）"
                if (total_count is not None and pages_fetched is not None)
                else (f"已读取 {returned_count}/{total_count} 条（分页未读完）" if total_count is not None else f"已读取 {returned_count} 条（分页未读完）")
            )
            return {
                "status": "error",
                "mode": mode,
                "is_mock": False,
                "draft": None,
                "recommendations_blocked": True,
                "catalog_empty": False,
                "fetched_range": {
                    "returned_count": returned_count,
                    "total": total_count,
                    "pages_fetched": pages_fetched,
                    "complete": False,
                },
                "reason_code": "catalog_incomplete",
                "message": f"目标 SKU 库存分页未读完：{range_desc}，并非没有商品，已停止补货建议。",
                "sku_key": sku_key,
                "store_id": store_id,
                "warehouse_id": warehouse_id,
                "meta": meta,
            }
        return {
            "status": "error",
            "mode": mode,
            "is_mock": False,
            "draft": None,
            "recommendations_blocked": True,
            "reason_code": "invalid_combination",
            "message": "店铺、仓库与 SKU 组合不在当前完整目录中，已停止补货建议。",
            "sku_key": sku_key,
            "store_id": store_id,
            "warehouse_id": warehouse_id,
            "meta": meta,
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
                        "lead_days": entry.lead_time_days,
                        "arrival": None,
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
                authorized=authorized is True,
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
                if order["arrival"] is None and res.erp_receipt.po_id and order["lead_days"] is not None:
                    order["arrival"] = arrival(order["erp_receipt"], order["lead_days"])
            return {
                "status": res.status,
                "message": res.message,
                "erp_receipt": to_jsonable(res.erp_receipt),
                "order": self._order_view(order) if order else None,
                "audit": [to_jsonable(a) for a in self.workflow.get_audit_trail(run_id)],
            }

    def course(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("mode") != "mock":
            raise ApiError("课程工具仅支持模拟模式")
        if action == "cases":
            return golden_cases(SupplyChainRuntime())
        with self.lock:
            if type(body.get("generation")) is not int or body["generation"] != self.generation:
                raise ApiError("演示状态已重置，请刷新后重试", 409)
            try:
                if action == "policy":
                    return self.policy_replay.run(body)
                if action != "arrival":
                    raise ApiError("未知课程操作")
                order = next((o for o in self.orders if o["approval_id"] == body.get("approval_id")
                              and o["run_id"] == body.get("run_id")), None)
                if not order or not order["arrival"] or self._order_view(order)["state"] != "EXECUTED":
                    raise ApiError("当前批次没有已执行的模拟采购单", 409)
                receipt = order["erp_receipt"]
                if receipt["po_id"] != body.get("po_id"):
                    raise ApiError("模拟回执与当前单据不一致", 409)
                day = str(body.get("observed_on", ""))
                if len(day) != 10:
                    raise ApiError("请输入有效观察日")
                updated = arrival(receipt, order["lead_days"], day)
                previous = order["arrival"]
                if updated["observed_on"] < previous["observed_on"]:
                    raise ApiError("不能倒退已记录的模拟观察日")
                if updated != previous:
                    self.ledger.append(
                        run_id=order["run_id"], actor_role="planner", action_type="mock_arrival",
                        object_ref=receipt["po_id"], approval_id=order["approval_id"], po_id=receipt["po_id"],
                        before_state=previous["status"], after_state=updated["status"], result="ok",
                        reason=f"模拟观察日 {day}，预计到货 {updated['eta']}，未写入库存",
                    )
                    order["arrival"] = updated
                return dict(updated)
            except ValueError as exc:
                raise ApiError(str(exc)) from exc

    def state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "generation": self.generation,
                "policy_replay": self.policy_replay.view(),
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
    mode = str(params.get("mode") or params.get("data_mode") or "mock").strip().lower()
    if mode not in ("", "mock"):
        raise ApiError("非模拟模式的利润导出须与当前数据模式一致；当前仅模拟模式提供 CSV 导出，ERP/导入失败时不会导出模拟差额。")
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
