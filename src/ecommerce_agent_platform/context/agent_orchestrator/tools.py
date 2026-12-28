"""Strict, side-effect-limited dispatch to the five existing business modules."""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from ecommerce_agent_platform.context.agent_orchestrator.anonymization import (
    SkuAliasSession,
    anonymize_text,
    contains_redaction_placeholder,
)
from ecommerce_agent_platform.context.customer_service.application.service import CustomerService
from ecommerce_agent_platform.context.customer_service.domain.models import Period
from ecommerce_agent_platform.context.product_research.pipeline import ResearchInput, run_research
from ecommerce_agent_platform.context.profit_reconciliation.application.service import (
    DashboardQuery,
    ProfitReconciliationService,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import calculate_replenishment
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
)
from ecommerce_agent_platform.context.advertising_operations.decisions import (
    diagnose_advertising,
    propose_change,
)
from ecommerce_agent_platform.context.agent_orchestrator.contracts import json_safe


@dataclass(frozen=True)
class ToolOutcome:
    status: str
    result: Any
    sources: tuple[dict[str, Any], ...]
    approval_status: str = "not_requested"


class ToolCallValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "agent_supply_chain",
            "description": "列出本地补货快照或计算补货建议；只读现有快照，不生成订单、不提交采购、不执行 ERP 或付款。",
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": ["list_snapshots", "replenishment_preview", "list_replenishment_candidates", "inventory_preview"]},
                    "snapshot_id": {"type": "string"},
                    "sku_key": {"type": "string"},
                    "store_id": {"type": "string"},
                    "warehouse_id": {"type": "string"},
                    "budget_cny": {"type": "string"},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agent_product_research",
            "description": "运行指定关键词的离线选品分析。只在用户已显式选择模拟数据时调用；不联网、不下单，供应商仅为线索。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string"},
                    "marketplace": {"type": "string"},
                    "as_of": {"type": "string", "description": "ISO 日期 YYYY-MM-DD"},
                    "dimension": {
                        "type": "string",
                        "enum": ["all", "trend", "competitors", "market", "trend_competitors"],
                        "description": "查询维度：trend 仅查搜索趋势，competitors 仅查竞品，market 仅查市场概览，trend_competitors 仅查趋势和竞品（步骤2、4），all 完整九步",
                    },
                },
                "required": ["keyword"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agent_profit_reconciliation",
            "description": "读取本地利润/对账数据集并进行确定性分析；不执行退款、财务修正或资金操作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dataset_id": {"type": "string", "enum": ["normal", "missing"]},
                    "store_id": {"type": "string"},
                    "sku_key": {"type": "string"},
                    "order_id": {"type": "string"},
                    "currency": {"type": "string", "enum": ["USD", "CNY"]},
                    "window": {"type": "string", "description": "近期天数窗口，如 7 / 14 / 30"},
                    "view": {"type": "string", "enum": ["overview", "detail"]},
                    "period_start": {"type": "string", "description": "ISO 日期 YYYY-MM-DD"},
                    "period_end": {"type": "string", "description": "ISO 日期 YYYY-MM-DD"},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agent_advertising_operations",
            "description": "可诊断用户输入或本地演示记录，也可生成广告变更提案；绝不改动广告账户或投放。",
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": ["diagnose", "propose_change"]},
                    "records": {"type": "array", "items": {"type": "object"}},
                    "store_id": {"type": "string"},
                    "sku_key": {"type": "string"},
                    "currency": {"type": "string", "enum": ["USD", "CNY"]},
                    "window": {"type": "string"},
                    "period_start": {"type": "string", "description": "ISO 日期 YYYY-MM-DD"},
                    "period_end": {"type": "string", "description": "ISO 日期 YYYY-MM-DD"},
                    "change_type": {"type": "string", "enum": ["bid", "budget", "negative_keyword"]},
                    "target_id": {"type": "string"},
                    "proposed_value": {},
                    "rationale": {"type": "string"},
                    "owner": {"type": "string"},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agent_customer_service",
            "description": "列出演示工单、分析客服工单并生成脱敏回复草稿，或计算退货指标；不发送消息、不退款。",
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": ["list_tickets", "analyze_ticket", "return_metrics"]},
                    "ticket_id": {"type": "string"},
                    "store_id": {"type": "string"},
                    "sku_key": {"type": "string"},
                    "period_start": {"type": "string", "description": "ISO 日期 YYYY-MM-DD"},
                    "period_end": {"type": "string", "description": "ISO 日期 YYYY-MM-DD"},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
        },
    },
)

_TOOL_BY_NAME = {item["function"]["name"]: item for item in _TOOLS}


def tool_definitions(mode: str | None = None, *, external_modes: bool = False) -> list[dict[str, Any]]:
    """Return fresh provider-schema copies for the five fixed allowlisted tools, tailored to mode."""
    defs = json.loads(json.dumps(_TOOLS))
    for item in defs:
        fn = item.get("function") or {}
        if fn.get("name") != "agent_product_research":
            continue
        if mode == "online" and external_modes:
            fn["description"] = (
                "在线调研指定关键词的 Amazon 搜索结果（US 站）及 Google Trends 相对热度。"
                "当前为已授权的 online 模式，无需 simulation_selected，可直接调用。"
                "若用户明确只查单一维度（如只查搜索趋势、不做竞品和利润分析），必须传入 dimension=\"trend\"；"
                "若只查竞品传 dimension=\"competitors\"；仅查市场概览传 dimension=\"market\"；"
                "若明确只查搜索趋势和竞品（不做利润分析）传 dimension=\"trend_competitors\"；完整调研传 dimension=\"all\"。"
                "若部分数据源受限（如趋势 HTTP 429），会保留已采集的 Amazon 商品、价格、来源与采集时间，"
                "并明确标注趋势缺失、不做综合推荐；绝不要建议改用模拟数据代替真实数据。"
                "仅只读查询不下单，不推断销量、不编造利润。"
            )
        elif mode == "mock":
            fn["description"] = (
                "运行指定关键词的离线模拟选品分析。当前为用户主动选择的模拟模式，"
                "支持 dimension=trend/competitors/market/trend_competitors 限定维度查询或 all 完整九步；"
                "结果必须标明为模拟数据；不联网、不下单，供应商仅为线索。"
            )
        elif mode in {"erp", "import"}:
            fn["description"] = (
                "选品调研在教学 ERP / 报表导入模式下未接入在线采集或离线演示，不要自动调用或改用模拟数据。"
            )
        elif external_modes:
            fn["description"] = (
                "运行指定关键词的选品分析。在 mode=online 下可执行在线采集，或在用户显式选择模拟数据时执行离线分析；"
                "不下单，供应商仅为线索。"
            )
    if mode in {"erp", "import"} and external_modes:
        mode_label = "教学 ERP" if mode == "erp" else "报表导入"
        for other in defs:
            ofn = other.get("function") or {}
            if ofn.get("name") == "agent_supply_chain":
                ofn["description"] = (
                    f"查询{mode_label}只读供应链数据。"
                    "已有明确 sku_key 时必须直接调用 inventory_preview（不得先调用 list_replenishment_candidates 扫描目录）；"
                    "仅在未给出具体 SKU 且询问哪些商品需要补货时才调用 list_replenishment_candidates；"
                    "店仓与预算齐全时可用 replenishment_preview 核验单 SKU 补货计算依据。"
                    "无需 simulation_selected；若 SKU 显示为 SKU_REF_001 等临时标识请原样传入 sku_key。"
                    "查得库存时须保留零值（0）并展示总量、可用量、预留量、数据更新时间与来源，店铺缺失须明确提示，缺销量仅阻止补货建议；"
                    "分页不完整时须如实报告已读取范围，不得推断全局结论；"
                    "须区分 import_empty / filter_no_match / sku_identifier_corrupted / invalid_combination；"
                    "绝不回退其他模式或模拟、不生成订单、不提交审批。"
                )
            elif ofn.get("name") == "agent_profit_reconciliation":
                ofn["description"] = (
                    f"读取{mode_label}销售报表、广告报表、汇率及（按订单/SKU 且 <=31 天日期明细核验时）财务明细；"
                    "问近期整体销售/利润或对比利润与广告费时，不编造店铺或日期，默认按近 7 天聚合报表查询并显式返回起止日；"
                    "仅单问广告费用时不要调用本工具；缺成本、结算明细或广告分摊依据时不得宣称已对账或编造净利润，失败不回退模拟。"
                )
            elif ofn.get("name") == "agent_advertising_operations":
                ofn["description"] = (
                    f"读取{mode_label}广告流量与汇总报表（ad_report_summary），按起止日期（date_from/date_to，未指定时默认近 7 天）和可选店铺过滤；"
                    "单问广告费用时仅调用本工具，不要额外调用 agent_profit_reconciliation；"
                    "窗口为空不代表花费为 0，也不得用历史全量汇总替代期间结果；不改广告账户或投放，失败不回退模拟。"
                )
            elif ofn.get("name") == "agent_customer_service":
                ofn["description"] = (
                    f"读取{mode_label}脱敏订单、退货及物流状态字段；无客户消息接口时绝不虚构消息，不退款、不发消息。"
                )
    return defs


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _redact_value(value: Any, *, sku_alias_session: SkuAliasSession | None = None) -> Any:
    if isinstance(value, str):
        return anonymize_text(value, sku_alias_session=sku_alias_session)
    if isinstance(value, list):
        return [_redact_value(item, sku_alias_session=sku_alias_session) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_value(item, sku_alias_session=sku_alias_session) for key, item in value.items()}
    return value


def parse_and_validate_arguments(
    tool_name: str,
    raw_arguments: Any,
    *,
    sku_alias_session: SkuAliasSession | None = None,
) -> dict[str, Any]:
    if tool_name not in _TOOL_BY_NAME:
        raise ToolCallValidationError("illegal_tool_call", "工具不在 allowlist 中")
    if isinstance(raw_arguments, str):
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError:
            raise ToolCallValidationError("invalid_tool_arguments", "工具参数不是有效 JSON") from None
    else:
        arguments = raw_arguments
    if not isinstance(arguments, dict):
        raise ToolCallValidationError("invalid_tool_arguments", "工具参数必须是 JSON 对象")
    spec = _TOOL_BY_NAME[tool_name]["function"]["parameters"]
    allowed = set(spec["properties"])
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise ToolCallValidationError("invalid_tool_arguments", f"包含未允许参数：{', '.join(unknown)}")
    missing = [name for name in spec.get("required", []) if name not in arguments]
    if missing:
        raise ToolCallValidationError("missing_required_fields", "缺少必填参数")
    for name, value in arguments.items():
        expected = spec["properties"].get(name, {}).get("type")
        if expected == "string" and not isinstance(value, str):
            raise ToolCallValidationError("invalid_tool_arguments", f"{name} 必须是字符串")
        if expected == "array" and (not isinstance(value, list) or any(not isinstance(item, dict) for item in value)):
            raise ToolCallValidationError("invalid_tool_arguments", f"{name} 必须是对象数组")
        enum = spec["properties"].get(name, {}).get("enum")
        if enum is not None and value not in enum:
            raise ToolCallValidationError("invalid_tool_arguments", f"{name} 不是允许值")
    return _redact_value(arguments, sku_alias_session=sku_alias_session)


def required_fields(tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, ...]:
    operation = arguments.get("operation")
    required: tuple[str, ...] = ()
    if tool_name == "agent_supply_chain" and operation == "replenishment_preview":
        if not arguments.get("snapshot_id") and not arguments.get("sku_key"):
            required = ("snapshot_id",)
    elif tool_name == "agent_product_research":
        required = ("keyword",)
    elif tool_name == "agent_advertising_operations" and operation == "propose_change":
        required = ("change_type", "target_id", "proposed_value", "rationale")
    elif tool_name == "agent_customer_service":
        if operation == "analyze_ticket":
            required = ("ticket_id",)
        elif operation == "return_metrics":
            required = ("store_id", "sku_key", "period_start", "period_end")
    return tuple(
        field for field in required
        if field not in arguments
        or arguments[field] in (None, "")
        or (isinstance(arguments[field], str) and not arguments[field].strip())
    )


def needs_simulation_selection(tool_name: str, arguments: Mapping[str, Any], mode: str = "mock") -> bool:
    """Only a user-provided ad proposal is runnable without local demo data."""
    if mode in {"erp", "online", "import"}:
        return False
    return not (
        tool_name == "agent_advertising_operations"
        and arguments.get("operation") == "propose_change"
    )


def _root() -> Path:
    return Path(__file__).resolve().parents[4]


def _read_advertising_demo() -> dict[str, Any]:
    path = _root() / "config" / "agent_chat" / "advertising_demo.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_date(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是 YYYY-MM-DD 日期")
    return date.fromisoformat(value)


class AgentToolDispatcher:
    """Invoke only the five existing modules, under an explicit simulation gate."""

    def __init__(self) -> None:
        self._online_session_results: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._online_session_latest: dict[str, tuple[str, str, str, str]] = {}
        self._online_session_stored_at: dict[
            tuple[str, str, str, str], tuple[float, dict[str, float]]
        ] = {}

    @staticmethod
    def _read_source_cache_rows(
        cache: Any,
        marketplace: str,
        norm_kw: str,
        ok_sources: list[str],
    ) -> dict[str, list[tuple[float, float]]]:
        """只读读取底层 SQLite 缓存条目 (stored_at, ttl_seconds)，不改动命中/未命中计数。"""
        out: dict[str, list[tuple[float, float]]] = {}
        if cache is None or not ok_sources or not cache.db_path.is_file():
            return out
        conn = sqlite3.connect(str(cache.db_path), timeout=5.0)
        try:
            for src in ok_sources:
                rows = conn.execute(
                    """
                    SELECT stored_at, ttl_seconds
                    FROM online_research_cache
                    WHERE source = ? AND marketplace = ? AND keyword_norm = ?
                    """,
                    (src, marketplace, norm_kw),
                ).fetchall()
                if rows:
                    out[src] = [(float(r[0]), float(r[1])) for r in rows]
        finally:
            conn.close()
        return out

    @staticmethod
    def _online_payload_has_usable_data(payload: Any) -> bool:
        """纯失败/stop 结果禁止作为会话缓存复用；保留全部成功或部分成功（如 Amazon ok + 趋势 429）。"""
        if not isinstance(payload, dict):
            return False
        data = payload.get("data")
        if not isinstance(data, dict):
            return False
        status = payload.get("status")
        if status in {"ok", "pending_verification"}:
            sources = [item for item in (data.get("sources") or []) if isinstance(item, dict)]
            return not sources or any(item.get("status") == "ok" for item in sources)
        sources = [item for item in (data.get("sources") or []) if isinstance(item, dict)]
        has_ok_amazon = (
            any(item.get("source") == "amazon" and item.get("status") == "ok" for item in sources)
            and bool(data.get("candidates"))
        )
        has_ok_trend = (
            str(data.get("dimension") or "all").lower() == "trend"
            and any(item.get("source") == "google_trends" and item.get("status") == "ok" for item in sources)
        )
        return has_ok_amazon or has_ok_trend

    def _record_online_session_result(
        self,
        conversation_scope: str,
        session_key: tuple[str, str, str, str],
        payload: dict[str, Any],
    ) -> None:
        from ecommerce_agent_platform.context.product_research.online_controls import (
            DEFAULT_CACHE_TTLS,
            get_default_cache,
        )

        cache = get_default_cache()
        now = float(cache._wall_clock()) if cache is not None else time.time()
        _scope, marketplace, norm_kw, _dimension = session_key
        sources = [
            str(item.get("source") or "").strip().lower()
            for item in ((payload.get("data") or {}).get("sources") or [])
            if isinstance(item, dict) and item.get("status") == "ok" and item.get("source")
        ]
        expiries: list[float] = []
        recorded_versions: dict[str, float] = {}
        if cache is None:
            expires_at = now
        elif sources:
            try:
                src_rows = self._read_source_cache_rows(cache, marketplace, norm_kw, sources)
            except Exception:
                src_rows = {}
            for src in sources:
                rows = src_rows.get(src)
                if rows:
                    row_stored_at, row_ttl = max(rows, key=lambda r: r[0])
                    expiries.append(row_stored_at + row_ttl)
                    recorded_versions[src] = row_stored_at
                else:
                    ttl = float(cache._ttls.get(src, DEFAULT_CACHE_TTLS.get(src, 0)))
                    expiries.append(now + ttl)
            expires_at = min(expiries)
        else:
            expires_at = now + float(min(DEFAULT_CACHE_TTLS.values()))
        self._online_session_results[session_key] = json.loads(json.dumps(payload))
        self._online_session_stored_at[session_key] = (expires_at, recorded_versions)
        self._online_session_latest[conversation_scope] = session_key

    def _drop_online_session_entry(
        self,
        conversation_scope: str | None,
        session_key: tuple[str, str, str, str],
    ) -> None:
        self._online_session_results.pop(session_key, None)
        self._online_session_stored_at.pop(session_key, None)
        if conversation_scope and self._online_session_latest.get(conversation_scope) == session_key:
            self._online_session_latest.pop(conversation_scope, None)

    def _is_online_session_entry_fresh(
        self,
        session_key: tuple[str, str, str, str],
        payload: dict[str, Any],
    ) -> bool:
        """检查会话缓存是否继承原始数据源采集有效期且底层缓存未被更新。"""
        if not self._online_payload_has_usable_data(payload):
            return False
        from ecommerce_agent_platform.context.product_research.online_controls import get_default_cache

        cache = get_default_cache()
        meta = self._online_session_stored_at.get(session_key)
        if cache is None:
            return meta is None
        now = float(cache._wall_clock())
        recorded_versions: dict[str, float] = {}
        if meta is not None:
            expires_at, recorded_versions = meta
            if now > expires_at:
                return False
        _scope, marketplace, norm_kw, _dimension = session_key
        ok_sources = [
            str(item.get("source") or "").strip().lower()
            for item in ((payload.get("data") or {}).get("sources") or [])
            if isinstance(item, dict) and item.get("status") == "ok" and item.get("source")
        ]
        if ok_sources and cache.db_path.is_file():
            try:
                src_rows = self._read_source_cache_rows(cache, marketplace, norm_kw, ok_sources)
            except Exception:
                return False
            for src in ok_sources:
                rows = src_rows.get(src)
                if not rows:
                    continue
                if all(now > r[0] + r[1] for r in rows):
                    return False
                if src in recorded_versions and max(r[0] for r in rows) != recorded_versions[src]:
                    return False
        return True

    def latest_online_research(self, conversation_scope: str | None) -> dict[str, Any] | None:
        if not conversation_scope:
            return None
        key = self._online_session_latest.get(conversation_scope)
        if key is None or key not in self._online_session_results:
            return None
        payload = self._online_session_results[key]
        if not self._is_online_session_entry_fresh(key, payload):
            self._drop_online_session_entry(conversation_scope, key)
            return None
        return json.loads(json.dumps(payload))

    def record_online_research_analysis(
        self,
        conversation_scope: str | None,
        question: str,
        answer: str,
        *,
        status: str,
        model_called: bool,
        answer_verified: bool,
        updated_at: str,
    ) -> None:
        if not conversation_scope:
            return
        key = self._online_session_latest.get(conversation_scope)
        if key is None or key not in self._online_session_results:
            return
        payload = self._online_session_results[key]
        data = payload.setdefault("data", {})
        if not isinstance(data, dict):
            return
        hist = list(data.get("analysis_history") or [])
        hist.extend([
            {"role": "user", "content": question, "updated_at": updated_at},
            {
                "role": "assistant",
                "content": answer,
                "model_called": bool(model_called),
                "answer_verified": bool(answer_verified),
                "status": status,
                "updated_at": updated_at,
            },
        ])
        data["analysis_history"] = hist[-12:]

    def dispatch(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        simulation_selected: bool,
        mode: str = "mock",
        conversation_scope: str | None = None,
    ) -> ToolOutcome:
        if tool_name not in _TOOL_BY_NAME:
            raise ToolCallValidationError("illegal_tool_call", "工具不在 allowlist 中")
        resolved_mode = mode if mode in {"erp", "online", "import", "mock"} else "mock"
        if needs_simulation_selection(tool_name, arguments, mode=resolved_mode) and not simulation_selected:
            raise ToolCallValidationError(
                "simulation_required",
                "该模块只提供本地演示数据；请先由用户显式选择模拟数据",
            )
        if resolved_mode != "mock":
            return self._dispatch_external(tool_name, arguments, resolved_mode, conversation_scope=conversation_scope)
        handler = {
            "agent_supply_chain": self._supply_chain,
            "agent_product_research": self._product_research,
            "agent_profit_reconciliation": self._profit_reconciliation,
            "agent_advertising_operations": self._advertising_operations,
            "agent_customer_service": self._customer_service,
        }[tool_name]
        return handler(arguments)

    def _dispatch_external(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        mode: str,
        *,
        conversation_scope: str | None = None,
    ) -> ToolOutcome:
        """按用户选择的外部模式调用已接入服务；失败明确报错，绝不回退模拟。"""
        if tool_name == "agent_advertising_operations" and arguments.get("operation") == "propose_change":
            return self._advertising_operations(arguments)
        if tool_name == "agent_product_research":
            return self._product_research_external(arguments, mode, conversation_scope=conversation_scope)
        if tool_name == "agent_supply_chain":
            return self._supply_chain_external(arguments, mode)
        if tool_name == "agent_profit_reconciliation":
            return self._profit_external(arguments, mode)
        if tool_name == "agent_advertising_operations":
            return self._advertising_external(arguments, mode)
        if tool_name == "agent_customer_service":
            return self._customer_external(arguments, mode)
        raise ToolCallValidationError("illegal_tool_call", "工具不在 allowlist 中")

    @staticmethod
    def _error_outcome(message: str, *, mode: str, source: str, reason_code: str) -> ToolOutcome:
        return ToolOutcome(
            "error",
            {
                "status": "error",
                "message": message,
                "reason_code": reason_code,
                "is_mock": False,
                "mode": mode,
            },
            ({"label": source, "source": source, "is_mock": False, "mode": mode},),
            "not_requested",
        )

    def _product_research_external(
        self,
        arguments: Mapping[str, Any],
        mode: str,
        *,
        conversation_scope: str | None = None,
    ) -> ToolOutcome:
        if mode != "online":
            return self._error_outcome(
                "选品调研仅支持在线采集或用户主动选择的模拟模式，未改用模拟数据。",
                mode=mode,
                source=f"{mode}:product_research",
                reason_code="mode_not_applicable",
            )
        keyword = str(arguments.get("keyword") or "").strip()
        if not keyword:
            return self._error_outcome(
                "在线选品必须提供非空关键词，未代填演示词。",
                mode=mode,
                source="online:amazon+google_trends",
                reason_code="missing_keyword",
            )
        marketplace = str(arguments.get("marketplace") or "US").strip().upper()
        dimension = str(arguments.get("dimension") or "all").strip().lower()
        if dimension not in {"all", "trend", "competitors", "market", "trend_competitors"}:
            return self._error_outcome(
                f"dimension 仅允许 all/trend/competitors/market/trend_competitors，收到 {dimension!r}",
                mode=mode,
                source="online:product_research",
                reason_code="invalid_dimension",
            )
        norm_kw = " ".join(keyword.lower().split())
        session_key = (conversation_scope, marketplace, norm_kw, dimension) if conversation_scope else None
        reused = False
        cached_payload = self._online_session_results.get(session_key) if session_key is not None else None
        if session_key is not None and cached_payload is not None and self._is_online_session_entry_fresh(session_key, cached_payload):
            payload = json.loads(json.dumps(cached_payload))
            reused = True
            self._online_session_latest[conversation_scope] = session_key
        else:
            if session_key is not None and cached_payload is not None:
                self._drop_online_session_entry(conversation_scope, session_key)
            from ecommerce_agent_platform.interface.web.research_online import handle_online_research

            payload = handle_online_research({
                "keyword": keyword,
                "marketplace": marketplace,
                "mode": "online",
                "dimension": dimension,
            })
            if session_key is not None and self._online_payload_has_usable_data(payload):
                self._record_online_session_result(conversation_scope, session_key, payload)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if isinstance(payload.get("meta"), dict):
            payload["meta"]["reused_session_result"] = reused
        sources_raw = [item for item in (data.get("sources") or []) if isinstance(item, dict)]
        sources = []
        for item in sources_raw:
            src_mode = item.get("mode")
            sources.append({
                "label": item.get("source") or "online",
                "source": item.get("source"),
                "is_mock": False,
                "mode": "online",
                "source_mode": src_mode,
                "status": item.get("status"),
                "error_code": item.get("error_code"),
                "http_status": item.get("http_status"),
                "retry_after_seconds": item.get("retry_after_seconds"),
                "cached": bool(item.get("cached")) or src_mode == "缓存",
                "dependency_missing": item.get("dependency_missing"),
                "updated_at": item.get("collected_at"),
                "reused_session_result": reused,
            })
        if not sources:
            sources = [{"label": (payload.get("meta") or {}).get("source") or "online:amazon+google_trends", "is_mock": False, "mode": "online", "reused_session_result": reused}]
        has_ok_amazon = (
            any(item.get("source") == "amazon" and item.get("status") == "ok" for item in sources_raw)
            and bool(data.get("candidates"))
        )
        has_ok_trend = (
            dimension == "trend"
            and any(item.get("source") == "google_trends" and item.get("status") == "ok" for item in sources_raw)
        )
        if payload.get("status") in {"ok", "pending_verification"} or has_ok_trend:
            status = "success" if payload.get("status") == "ok" else "pending_verification"
        elif has_ok_amazon:
            # Amazon 实时/缓存成功而趋势等源受限时，保留商品卡、采集时间与来源，不做综合推荐
            data["recommendation"] = "待核实"
            status = "pending_verification"
        else:
            status = "error"
        return ToolOutcome(status, json_safe(payload), tuple(sources), "not_requested")

    def _supply_chain_external(self, arguments: Mapping[str, Any], mode: str) -> ToolOutcome:
        from ecommerce_agent_platform.infrastructure.database.sqlite_store import sanitize_records_for_storage
        from ecommerce_agent_platform.interface.web.services import SUPPLY

        op = str(arguments.get("operation") or "replenishment_preview")
        raw_sku = str(arguments.get("sku_key") or "").strip()
        if op == "list_replenishment_candidates" and raw_sku:
            # 明确给出 SKU 时直走 inventory_preview，严禁先扫全量库存目录
            result = SUPPLY.inventory_preview({
                "mode": mode,
                "store_id": arguments.get("store_id"),
                "warehouse_id": arguments.get("warehouse_id"),
                "sku_key": raw_sku,
            })
        elif op in {"list_replenishment_candidates", "list_snapshots"}:
            # 外部模式偶发将无 SKU 清单请求路由到 list_snapshots 时，统一走店仓受控候选查询，绝不回退模拟快照
            result = SUPPLY.replenishment_candidates({
                "mode": mode,
                "store_id": arguments.get("store_id"),
                "warehouse_id": arguments.get("warehouse_id"),
                "sku_key": arguments.get("sku_key"),
            })
        elif op == "inventory_preview":
            result = SUPPLY.inventory_preview({
                "mode": mode,
                "store_id": arguments.get("store_id"),
                "warehouse_id": arguments.get("warehouse_id"),
                "sku_key": arguments.get("sku_key"),
            })
        else:
            body = {
                "mode": mode,
                "sku_key": arguments.get("sku_key") or arguments.get("snapshot_id"),
                "store_id": arguments.get("store_id"),
                "warehouse_id": arguments.get("warehouse_id"),
                "budget_cny": arguments.get("budget_cny"),
            }
            result = SUPPLY.replenishment(body)
        result = sanitize_records_for_storage(result)
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        source = meta.get("source") or f"{mode}:supply_chain"
        raw_status = result.get("status")
        status = "success" if raw_status == "ok" else ("pending_verification" if raw_status == "pending_verification" else "error")
        return ToolOutcome(
            status,
            json_safe(result),
            ({
                "label": source,
                "source": source,
                "is_mock": False,
                "mode": mode,
                "status": raw_status,
                "updated_at": meta.get("updated_at"),
                "from_cache": bool(meta.get("from_cache")),
                "freshness": meta.get("freshness"),
                "completeness": meta.get("completeness"),
            },),
            "not_requested",
        )

    def _profit_external(self, arguments: Mapping[str, Any], mode: str) -> ToolOutcome:
        from ecommerce_agent_platform.infrastructure.database.sqlite_store import sanitize_records_for_storage
        from ecommerce_agent_platform.interface.web.module_data import profit_from_mode

        has_detail_selector = bool(arguments.get("order_id") or arguments.get("sku_key"))
        requested_view = str(arguments.get("view") or "").strip().lower()
        params: dict[str, Any] = {
            "mode": mode,
            "currency": arguments.get("currency") or "USD",
            "store_id": arguments.get("store_id") or "",
            "sku_key": arguments.get("sku_key") or "",
            "order_id": arguments.get("order_id") or "",
            "start_date": arguments.get("period_start") or "",
            "end_date": arguments.get("period_end") or "",
        }
        if mode == "erp" and requested_view != "detail" and not has_detail_selector:
            params["view"] = "overview"
            if not params["start_date"] and not params["end_date"]:
                params["window"] = str(arguments.get("window") or "7")
        elif arguments.get("window"):
            params["window"] = str(arguments["window"])
        result = sanitize_records_for_storage(
            profit_from_mode(params, lambda _params: {"status": "error", "message": "利润模块拒绝回退模拟"})
        )
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        source = meta.get("source") or f"{mode}:profit"
        raw_status = result.get("status")
        status = "success" if raw_status == "ok" else ("pending_verification" if raw_status == "pending_verification" else "error")
        return ToolOutcome(
            status,
            json_safe(result),
            ({"label": source, "source": source, "is_mock": False, "mode": mode, "freshness": meta.get("freshness"), "updated_at": meta.get("updated_at")},),
            "not_requested",
        )

    def _advertising_external(self, arguments: Mapping[str, Any], mode: str) -> ToolOutcome:
        from ecommerce_agent_platform.infrastructure.database.sqlite_store import sanitize_records_for_storage
        from ecommerce_agent_platform.interface.web.module_data import advertising_operations

        ad_params: dict[str, Any] = {
            "mode": mode,
            "currency": arguments.get("currency") or "USD",
            "window": arguments.get("window") or "7",
        }
        if arguments.get("store_id"):
            ad_params["store_id"] = arguments["store_id"]
        if arguments.get("sku_key"):
            ad_params["sku_key"] = arguments["sku_key"]
        if arguments.get("period_start"):
            ad_params["start_date"] = arguments["period_start"]
        if arguments.get("period_end"):
            ad_params["end_date"] = arguments["period_end"]
        result = sanitize_records_for_storage(advertising_operations(ad_params))
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        source = meta.get("source") or f"{mode}:advertising"
        raw_status = result.get("status")
        status = "success" if raw_status == "ok" else ("pending_verification" if raw_status == "pending_verification" else "error")
        return ToolOutcome(
            status,
            json_safe(result),
            ({"label": source, "source": source, "is_mock": bool(result.get("is_mock")), "mode": mode, "freshness": meta.get("freshness"), "updated_at": meta.get("updated_at")},),
            "not_requested",
        )

    def _customer_external(self, arguments: Mapping[str, Any], mode: str) -> ToolOutcome:
        from ecommerce_agent_platform.infrastructure.database.sqlite_store import sanitize_records_for_storage
        from ecommerce_agent_platform.interface.web.module_data import customer_service_workbench

        params = {
            "mode": mode,
            "store_id": arguments.get("store_id") or "",
            "sku_key": arguments.get("sku_key") or "",
            "start_date": arguments.get("period_start") or "",
            "end_date": arguments.get("period_end") or "",
        }
        result = sanitize_records_for_storage(customer_service_workbench(params))
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        source = meta.get("source") or f"{mode}:customer_service"
        raw_status = result.get("status")
        status = "success" if raw_status == "ok" else ("pending_verification" if raw_status == "pending_verification" else "error")
        return ToolOutcome(
            status,
            json_safe(result),
            ({"label": source, "source": source, "is_mock": bool(result.get("is_mock")), "mode": mode, "freshness": meta.get("freshness"), "updated_at": meta.get("updated_at")},),
            "not_requested",
        )

    @staticmethod
    def _supply_chain(arguments: Mapping[str, Any]) -> ToolOutcome:
        from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import calculate_replenishment
        from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import JsonFileReplenishmentSnapshotRepository

        repo = JsonFileReplenishmentSnapshotRepository()
        operation = arguments.get("operation")
        if operation == "list_snapshots":
            snapshots = repo.list_snapshots()
            rows = [
                {
                    "snapshot_id": str(getattr(item, "snapshot_id", getattr(item, "sku_key", ""))),
                    "sku_key": str(getattr(item, "sku_key", "")),
                }
                for item in snapshots
            ]
            return ToolOutcome(
                "success",
                {"snapshots": rows, "note": "本地模拟快照；只读列出"},
                ({"label": "config/demo_replenishment_snapshots.json", "is_mock": True},),
            )
        raw_snapshot_id = arguments.get("snapshot_id")
        if isinstance(raw_snapshot_id, str) and raw_snapshot_id.strip():
            snapshot_id = raw_snapshot_id.strip()
            try:
                snapshot = repo.get_by_id(snapshot_id)
            except KeyError:
                raise ToolCallValidationError(
                    "invalid_tool_arguments",
                    f"未找到编号为 {snapshot_id!r} 的本地快照，请先列出快照并核实 snapshot_id",
                ) from None
        else:
            sku_key = str(arguments.get("sku_key") or "").strip()
            if not sku_key:
                raise ToolCallValidationError(
                    "missing_required_fields",
                    "缺少 snapshot_id 或 sku_key，无法定位本地补货快照",
                )
            store_filter = str(arguments.get("store_id") or "").strip()
            warehouse_filter = str(arguments.get("warehouse_id") or "").strip()
            matches = [
                item
                for item in repo.list_snapshots()
                if item.sku_key == sku_key
                and (not store_filter or item.store_id == store_filter)
                and (not warehouse_filter or item.warehouse_id == warehouse_filter)
            ]
            if len(matches) == 0:
                raise ToolCallValidationError(
                    "invalid_tool_arguments",
                    f"未找到精确匹配 SKU {sku_key!r} 的本地快照，请先列出快照并确认 snapshot_id",
                )
            if len(matches) > 1:
                raise ToolCallValidationError(
                    "invalid_tool_arguments",
                    f"SKU {sku_key!r} 匹配到多条本地快照，请补充 store_id / warehouse_id 或指定 snapshot_id",
                )
            snapshot = matches[0]
            snapshot_id = snapshot.snapshot_id

        # 无论按 snapshot_id 还是按 sku_key 定位，都逐项校验所有显式传入的范围字段，防止串商品返回
        scope_conflicts: list[str] = []
        for field_name, actual_value in (
            ("sku_key", snapshot.sku_key),
            ("store_id", snapshot.store_id),
            ("warehouse_id", snapshot.warehouse_id),
        ):
            if field_name in arguments and arguments[field_name] is not None:
                expected_value = str(arguments[field_name]).strip()
                if expected_value != actual_value:
                    scope_conflicts.append(
                        f"{field_name}(请求={expected_value!r} vs 快照={actual_value!r})"
                    )
        if scope_conflicts:
            raise ToolCallValidationError(
                "invalid_tool_arguments",
                f"快照 {snapshot_id} 与指定商品范围冲突（{'；'.join(scope_conflicts)}），"
                "请核实后重试，已停止计算且未返回其他商品结果",
            )
        calculation = calculate_replenishment(snapshot)
        return ToolOutcome(
            "success",
            {
                "snapshot_id": snapshot_id,
                "calculation": json_safe(calculation),
                "note": "确定性补货建议；本次未创建采购单或草稿、未提交审批、未下单",
            },
            ({"label": "config/demo_replenishment_snapshots.json", "is_mock": True},),
        )

    @staticmethod
    def _product_research(arguments: Mapping[str, Any]) -> ToolOutcome:
        keyword = arguments["keyword"].strip()
        if not keyword:
            raise ValueError("keyword 不能为空")
        as_of = arguments.get("as_of") or date.today().isoformat()
        dimension = str(arguments.get("dimension") or "all").strip().lower()
        result = run_research(
            ResearchInput(
                keyword=keyword,
                marketplace=arguments.get("marketplace", "US").upper(),
                as_of=as_of,
                online=False,
                dimension=dimension,
            )
        )
        statuses = getattr(result, "statuses", [])
        sources = []
        for status in statuses:
            label = getattr(status, "source", None) or getattr(status, "name", None) or "offline research"
            sources.append({"label": str(label), "is_mock": bool(getattr(status, "is_mock", result.contains_simulated))})
        if not sources:
            sources = [{"label": "product_research offline pipeline", "is_mock": bool(result.contains_simulated)}]
        return ToolOutcome(
            "success",
            json_safe(result),
            tuple(sources),
            "not_requested",
        )

    @staticmethod
    def _profit_reconciliation(arguments: Mapping[str, Any]) -> ToolOutcome:
        dataset_id = arguments.get("dataset_id", "normal")
        query_values: dict[str, Any] = {
            "dataset_id": dataset_id,
            "store_id": arguments.get("store_id"),
            "sku_key": arguments.get("sku_key"),
            "currency": arguments.get("currency", "USD"),
            "restore_missing": False,
        }
        if arguments.get("period_start"):
            query_values["period_start"] = _parse_date(arguments["period_start"], "period_start")
        if arguments.get("period_end"):
            query_values["period_end"] = _parse_date(arguments["period_end"], "period_end")
        query = DashboardQuery(**query_values)
        result = ProfitReconciliationService().analyze(query)
        source_label = str(getattr(result, "source", f"profit_reconciliation:{dataset_id}"))
        return ToolOutcome(
            "success",
            json_safe(result),
            ({"label": source_label, "is_mock": bool(getattr(result, "is_mock", True))},),
            "not_requested",
        )

    @staticmethod
    def _advertising_operations(arguments: Mapping[str, Any]) -> ToolOutcome:
        operation = arguments["operation"]
        if operation == "propose_change":
            proposal = propose_change(
                change_type=arguments["change_type"],
                target_id=arguments["target_id"],
                proposed_value=arguments["proposed_value"],
                rationale=arguments["rationale"],
                owner=arguments.get("owner", "advertising_owner"),
                authorized=False,
            )
            return ToolOutcome(
                "suggestion_only",
                json_safe(proposal),
                ({"label": "advertising_operations.propose_change", "is_mock": False},),
                "not_submitted",
            )
        if "records" in arguments:
            records = arguments["records"]
            source = "user_provided_records"
            is_mock = False
        else:
            demo = _read_advertising_demo()
            records = demo["records"]
            source = demo["source"]
            is_mock = True
        normalized = []
        for raw in records:
            row = dict(raw)
            for field in ("spend", "attributed_sales", "acos"):
                if isinstance(row.get(field), str):
                    row[field] = Decimal(row[field])
            normalized.append(row)
        result = diagnose_advertising(normalized, source=source, is_mock=is_mock)
        return ToolOutcome(
            "success",
            json_safe(result),
            ({"label": source, "is_mock": is_mock},),
            "not_requested",
        )

    @staticmethod
    def _customer_service(arguments: Mapping[str, Any]) -> ToolOutcome:
        service = CustomerService()
        operation = arguments["operation"]
        if operation == "list_tickets":
            return ToolOutcome(
                "success",
                {"ticket_ids": list(service.ticket_ids()), "note": "脱敏离线演示工单"},
                ({"label": service.bundle.source, "is_mock": service.bundle.is_mock},),
                "not_requested",
            )
        if operation == "analyze_ticket":
            analysis = service.analyze_ticket(arguments["ticket_id"])
            audit = getattr(analysis, "audit_record", {}) or {}
            approval = str(audit.get("native_approval_status", "not_requested"))
            return ToolOutcome(
                "success",
                json_safe(analysis),
                ({"label": service.bundle.source, "is_mock": service.bundle.is_mock},),
                approval,
            )
        period = Period(
            _parse_date(arguments["period_start"], "period_start"),
            _parse_date(arguments["period_end"], "period_end"),
        )
        metrics = service.metrics(
            store_id=arguments["store_id"],
            sku_key=arguments["sku_key"],
            period=period,
        )
        segments = service.segments(
            store_id=arguments["store_id"],
            sku_key=arguments["sku_key"],
            period=period,
        )
        return ToolOutcome(
            "success",
            {"metrics": json_safe(metrics), "segments": json_safe(segments)},
            ({"label": service.bundle.source, "is_mock": service.bundle.is_mock},),
            "not_requested",
        )
