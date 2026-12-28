"""三期在线选品处理函数（Muse 线，feat/online-product-research）。

SWE 集成说明（公共文件由 SWE 统一维护，本模块不改 server.py/services.py）：
- 建议新增路由：POST /api/product-research/online
  请求体 JSON：{"keyword": "pet water fountain", "marketplace": "US",
    "mode": "online",                       // online / mock，用户主动选择
    "sale_price": "30.00", "target_profit": "6.00", "fees_total": "15.00",
    "actual_quote": "8.00",                 // 金额均为十进制字符串，可缺省
    "dimension_scores": {"市场需求": "80", "趋势": "70", "竞争": "65",
                         "利润": "75", "供应链": "70"}}   // 可缺省
  除 keyword 外均可选；缺失不填演示默认值，利润/评分标待核实。
  路由处理直接调用 handle_online_research(body) 并以 JSON 返回其结果。
- services.py 现有选品调用写死 online=False（约第 173 行）：请改为把前端
  mode 开关透传到本函数（mode="online" 走真实采集，mode="mock" 为用户主动
  选择的离线模拟），不要在服务层写死模式，也不要失败自动切 mock。
- 前端开关：数据模式单选「在线采集 / 模拟演示（用户主动）」，默认在线；
  在线失败时展示 meta.warnings 的失败原因并提示可手动切换模拟，
  禁止前端静默改用模拟结果冒充在线结果。
- 返回统一契约：{"status": ok/pending_verification/stop/error,
  "data": {...} | None,
  "meta": {"mode": "online"/"mock", "source": str, "updated_at": ISO8601,
           "completeness": complete/partial/missing, "warnings": [str]}}。
  在线采集失败：status=error、不填模拟数据、data.recommendation=待核实，
  不继续给出经营建议。Amazon 在线本轮仅支持 US 站，其他站点 status=stop
  明确提示不支持。密钥不经本模块，采集不使用代理凭据。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from ecommerce_agent_platform.context.product_research import (
    Money, ResearchInput, run_research,
)
from ecommerce_agent_platform.context.product_research.models import now_iso
from ecommerce_agent_platform.context.product_research.money import format_percent
from ecommerce_agent_platform.context.product_research.online_controls import (
    diagnose_proxy_config,
)
from ecommerce_agent_platform.context.product_research.pipeline import VALID_DIMENSIONS
from ecommerce_agent_platform.context.product_research.providers import (
    online_marketplace_supported,
)

_ONLINE_MISSING_WARNINGS = [
    "评论正文数据缺失（在线搜索结果不含评论正文），好评原因/差评痛点待核实，不编造",
    "1688/Alibaba 供应商数据缺失，供应商报价/MOQ/交期待核实，不使用演示供应商",
]


def _envelope(status: str, data, mode: str, source: str,
              completeness: str, warnings: list,
              *, cache_hit: bool = False, partial_success: bool = False) -> dict:
    meta = {
        "mode": mode,
        "source": source,
        "updated_at": now_iso(),
        "completeness": completeness,
        "warnings": list(warnings),
    }
    if mode == "online":
        meta["cache_hit"] = bool(cache_hit)
        meta["partial_success"] = bool(partial_success)
        meta["proxy"] = diagnose_proxy_config()
    return {
        "status": status,
        "data": data,
        "meta": meta,
    }


def _parse_money(value, label: str, warnings: list) -> Money | None:
    """十进制字符串/int → Money(USD)；缺失→None；非法/float→None+警告（不按 0）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool) or isinstance(value, float):
        warnings.append(f"{label}须为十进制字符串（禁用 float），收到 {type(value).__name__}，按缺失待核实，不按 0 计算")
        return None
    try:
        return Money.from_string(str(value).strip(), "USD")
    except Exception:
        warnings.append(f"{label}金额格式无效：{value!r}，按缺失待核实，不按 0 计算")
        return None


def _parse_scores(value, warnings: list) -> dict | None:
    if not isinstance(value, dict) or not value:
        return None
    out = {}
    for k, v in value.items():
        if isinstance(v, bool) or isinstance(v, float):
            warnings.append(f"评分[{k}]须为十进制字符串（禁用 float），按缺失待核实")
            return None
        try:
            out[str(k)] = Decimal(str(v).strip())
        except (InvalidOperation, ValueError):
            warnings.append(f"评分[{k}]格式无效：{v!r}，按缺失待核实")
            return None
    return out


def _lookup_cached_1688_suppliers(sourcing_keyword: str, *, sourcing_client=None, max_results: int = 10):
    """仅读取已有 1688 真实缓存，绝不自动发起付费 Apify 采集。"""
    if not sourcing_keyword:
        return None
    try:
        if sourcing_client is None:
            from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import Apify1688Client
            sourcing_client = Apify1688Client()
        return sourcing_client.search_items(sourcing_keyword, max_results=max_results, cache_only=True)
    except Exception:
        return None


def handle_online_research(payload: dict | None, amazon_crawler=None,
                           trends_provider=None, sourcing_client=None) -> dict:
    """在线选品入口（mode 缺省 online；payload.mode="mock" 为用户主动模拟）。"""
    payload = payload or {}
    mode = str(payload.get("mode") or "online").strip().lower()
    if mode not in ("online", "mock"):
        return _envelope("error", None, mode, "product_research",
                         "missing", [f"mode 须为 online/mock，收到 {mode!r}"])
    dimension = str(payload.get("dimension") or "all").strip().lower()
    if dimension not in VALID_DIMENSIONS:
        return _envelope("error", None, mode, "product_research",
                         "missing", [f"dimension 须为 {'/'.join(VALID_DIMENSIONS)}，收到 {dimension!r}"])
    keyword = str(payload.get("keyword") or "").strip()
    if not keyword:
        return _envelope("error", None, mode, "product_research", "missing",
                         ["keyword 缺失：在线选品必须显式提供关键词，不默认演示词 pet water fountain"])
    marketplace = str(payload.get("marketplace") or "US").strip().upper()
    if mode == "online" and not online_marketplace_supported(marketplace):
        return _envelope(
            "stop", None, mode, "online:amazon+google_trends", "missing",
            [f"Amazon 在线采集本轮仅支持美国站（US）演示，站点「{marketplace}」不支持，"
             "未按 USD 解析其他站点价格；请切换 US 站在线，或由用户主动选择模拟模式"])

    warnings: list[str] = []
    sale = _parse_money(payload.get("sale_price"), "售价", warnings)
    target = _parse_money(payload.get("target_profit"), "目标利润", warnings)
    fees_total = _parse_money(payload.get("fees_total"), "非采购费用合计", warnings)
    quote = _parse_money(payload.get("actual_quote"), "实际报价", warnings)
    scores = _parse_scores(payload.get("dimension_scores"), warnings)

    inp = ResearchInput(
        keyword=keyword, marketplace=marketplace, currency="USD", mode=mode,
        dimension=dimension,
        sale_price=sale, target_profit=target,
        # 恒传费用（含 None）：缺失/非法由 profit 阻断待核实，绝不按 0 兜底
        fees={"其他费用": fees_total},
        actual_quote=quote, dimension_scores=scores,
    )
    # 仅在 online 完整流程下尝试读取已有 1688 真实缓存（绝不自动发起付费采集、绝不填入模拟供应商）
    sourcing_keyword = str(payload.get("sourcing_keyword") or "").strip() or keyword
    sourcing_res = None
    real_suppliers: list[dict] = []
    if mode == "online" and dimension == "all":
        sourcing_res = _lookup_cached_1688_suppliers(
            sourcing_keyword,
            sourcing_client=sourcing_client,
            max_results=int(payload.get("sourcing_max_results") or 10),
        )
        if sourcing_res is not None and getattr(sourcing_res, "items", None):
            real_suppliers = list(sourcing_res.items)

    # 在线不加载演示 extras；若有真实 1688 缓存则显式标 simulated=False；模拟由 pipeline 按演示样例匹配决定
    if mode == "online":
        online_extras = {"simulated": False, "suppliers": real_suppliers} if real_suppliers else {}
    else:
        online_extras = None
    result = run_research(inp, amazon_crawler=amazon_crawler,
                          trends_provider=trends_provider,
                          extras=online_extras)

    source_failures = [s.failure_reason for s in result.statuses
                       if s.status == "error" and s.failure_reason]
    warnings.extend(source_failures)

    sup_price_currency = None
    if real_suppliers:
        sup_curs: set[str] = set()
        sup_cur_bad = False
        for s in real_suppliers:
            sc = str(s.get("currency") or "").strip().upper()
            if sc:
                sup_curs.add(sc)
            else:
                sup_cur_bad = True
            if bool(s.get("currency_conflict")):
                sup_cur_bad = True
            for tr in (s.get("price_tiers") or []):
                if isinstance(tr, dict):
                    tc = str(tr.get("currency") or "").strip().upper()
                    if tc:
                        sup_curs.add(tc)
        if not sup_cur_bad and len(sup_curs) == 1:
            sup_price_currency = next(iter(sup_curs))

    if mode == "online" and dimension == "all":
        if real_suppliers:
            warnings.append("评论正文数据缺失（在线搜索结果不含评论正文），好评原因/差评痛点待核实，不编造")
            if sup_price_currency:
                warnings.append(f"1688 货源为未审核真实缓存线索（报价 {sup_price_currency} / 售价 USD 分列未自动换汇）；承诺发货时间≠采购总交期")
            else:
                warnings.append("1688 货源为未审核真实缓存线索（报价币种待核实：缺失或冲突，不默认 CNY 且不落入 USD 利润）；承诺发货时间≠采购总交期")
        else:
            warnings.extend(_ONLINE_MISSING_WARNINGS)
    warnings.extend(result.missing_all)

    step8 = next((s for s in result.steps if s.index == 8), None)
    supplier_leads = None
    if mode == "online" and dimension == "all":
        supplier_leads = {
            "source": "apify_1688" if real_suppliers else None,
            "sourcing_keyword": sourcing_keyword,
            "status": step8.status if step8 else "pending_verification",
            "cached": bool(getattr(sourcing_res, "cached", False)) if real_suppliers else False,
            "collected_at": getattr(sourcing_res, "collected_at", None) if real_suppliers else None,
            "error_code": getattr(sourcing_res, "error_code", None) if sourcing_res is not None else "cache_miss",
            "message": getattr(sourcing_res, "message", "暂无 1688 真实缓存，未自动发起付费采集。") if sourcing_res is not None else "暂无 1688 真实缓存，未自动发起付费采集。",
            "items": real_suppliers,
            "capital_note": (step8.details or {}).get("capital_note") if step8 else None,
            "missing_fields": list(step8.missing) if step8 else ["1688货源缓存缺失，未自动发起付费采集"],
            "price_currency": sup_price_currency,
            "sale_currency": "USD",
            "is_mock": False,
        }

    profit, score = result.profit, result.score
    data = {
        "keyword": result.keyword,
        "marketplace": result.marketplace,
        "dimension": result.dimension,
        "executed_steps": list(result.executed_steps),
        "overall_label": result.overall_label,
        "contains_simulated": result.contains_simulated,
        "sources": [{"source": s.source, "mode": s.mode, "status": s.status,
                     "collected_at": s.collected_at,
                     "failure_reason": s.failure_reason,
                     "simulated": s.simulated,
                     "error_code": s.error_code,
                     "http_status": s.http_status,
                     "retry_after_seconds": s.retry_after_seconds,
                     "cached": bool(s.cached),
                     "elapsed_ms": s.elapsed_ms,
                     "dependency_missing": s.dependency_missing} for s in result.statuses],
        "candidates": [c.to_dict() for c in result.candidates],
        "trend": result.trend.to_dict(),
        "steps": [{"index": s.index, "name": s.name, "status": s.status,
                   "summary": s.summary, "details": s.details, "missing": list(s.missing)}
                  for s in result.steps],
        "supplier_leads": supplier_leads,
        "profit": {
            "status": profit.status,
            "max_purchase_price": profit.max_purchase_price.display()
            if profit.max_purchase_price else None,
            "net_profit": profit.net_profit.display() if profit.net_profit else None,
            "profit_margin": format_percent(profit.profit_margin)
            if profit.profit_margin is not None else None,
            "missing": list(profit.missing),
        },
        "score": {
            "status": score.status,
            "total": str(score.total) if score.total is not None else None,
            "grade": score.grade,
        },
        "recommendation": result.recommendation,
        "missing": list(result.missing_all),
    }

    source = ("online:amazon+google_trends" if mode == "online" and dimension in ("all", "trend_competitors")
              else (f"online:{result.statuses[0].source}" if mode == "online" and result.statuses
                    else "mock:product_research_demo"))
    cache_hit = any(s.cached for s in result.statuses)
    ok_sources = [s for s in result.statuses if s.status == "ok"]
    if mode == "online" and source_failures:
        # 在线失败：报错、不填模拟、不给经营建议；单源失败保留另一源真实数据
        completeness = ("missing" if len(source_failures) == len(result.statuses) else "partial")
        return _envelope(
            "error", data, mode, source, completeness, warnings,
            cache_hit=cache_hit, partial_success=bool(ok_sources),
        )
    if mode == "mock" and not result.contains_simulated:
        return _envelope("pending_verification", data, mode, source,
                         "missing", warnings)
    if dimension != "all":
        all_ok = (
            bool(ok_sources)
            and len(ok_sources) == len(result.statuses)
            and bool(result.steps)
            and all(st.status == "ok" for st in result.steps)
        )
        return _envelope("ok" if all_ok else "pending_verification", data, mode, source,
                         "complete" if all_ok else "partial", warnings, cache_hit=cache_hit)
    if profit.status != "ok" or score.status != "ok" \
            or result.recommendation == "待核实":
        return _envelope("pending_verification", data, mode, source,
                         "partial", warnings, cache_hit=cache_hit)
    completeness = "partial" if warnings else "complete"
    return _envelope("ok", data, mode, source, completeness, warnings, cache_hit=cache_hit)


# 语义别名：SWE 路由也可按模式分发到同一处理函数
handle_product_research = handle_online_research
