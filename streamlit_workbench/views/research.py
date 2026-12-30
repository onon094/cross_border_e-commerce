"""选品调研 Agent —— 单一利润口径 + FR-003 提前终止 + 十章完整报告（shadcn-admin 风格）。"""

from __future__ import annotations

import re
import time
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from adapters.research_adapter import (
    classify_intent as adapter_classify_intent,
    fetch_1688_suppliers_manual,
    get_backend_env_status,
    load_trends_csv_bytes,
    run_real_research,
)
from agent_runtime import ensure_conversation_ctx, reset_active_product_ctx
from agent_ui import render_agent_panel
from research_scoring import SCORING_RULE_VERSION, compute_auto_five_dim_score
from ui_components import (
    badge_html,
    esc,
    render_conclusion_banner,
    render_evidence_table,
    render_html,
    render_kpi_grid,
    render_page_header,
    render_score_bars,
    render_section_header,
    render_source_strip,
    render_state_card,
)
from workbench_core import (
    market_demo_text,
    DEMO_BASELINE_COST_USD,
    DEMO_PASSING_COST_USD,
    DEMO_SALE_PRICE_USD,
    DEMO_TARGET_MARGIN_PCT,
    FBA_FEES as CORE_FBA_FEES,
    REF_FX_RESEARCH,
    build_quote_version,
    build_research_markdown_report,
    can_handoff_research,
    compute_research_profit,
    derive_trend_timeframe,
    pick_target_category_row,
    register_research_outcome,
    resolve_supplier_moq_pricing,
    sanitize_filename,
    set_research_dirty,
)
from ecommerce_agent_platform.context.product_research.scoring import score_dimensions

MARKETPLACES = {
    "US": "US 美国站",
    "UK": "UK 英国站",
    "DE": "DE 德国站",
    "JP": "JP 日本站",
    "CA": "CA 加拿大站",
}
FBA_FEES = {k: float(v) for k, v in CORE_FBA_FEES.items()}
REF_FX = REF_FX_RESEARCH  # 1 USD = 6.69 CNY（仅选品参考假设汇率，非实时/非结算）
CACHE_TTL_SECONDS = 6 * 3600

STAGES: list[tuple[str, str]] = [
    ("market", "市场概览"),
    ("trend", "趋势分析"),
    ("category", "类目穿透"),
    ("competitor", "竞品分析"),
    ("review", "评论洞察"),
    ("keyword", "关键词研究"),
    ("profit", "利润测算"),
    ("supplier", "货源寻源"),
    ("score", "综合评分"),
]
STAGE_INDEX = {key: idx + 1 for idx, (key, _) in enumerate(STAGES)}
STAGE_LABEL = {key: name for key, name in STAGES}
LABEL_TO_STAGE = {name: key for key, name in STAGES}
CORE_SCORE_DEPS = ["market", "trend", "competitor", "profit", "supplier"]

SCENARIO_DEFAULT_COSTS = {
    "normal": float(DEMO_PASSING_COST_USD),        # 达标完整样例：售价 30 / 成本 7 / 费用 15 / 目标 25% → 26.67%
    "below_target": float(DEMO_BASELINE_COST_USD), # 未达标样例：售价 30 / 成本 8 / 费用 15 / 目标 25% → 23.33%（FR-003 拦截）
    "loss": 20.0,                                   # 亏损样例：售价 30 / 成本 20 / 费用 15 → -16.67%（亏损拦截）
    "trend_down": float(DEMO_PASSING_COST_USD),
    "degraded": float(DEMO_BASELINE_COST_USD),
}


def _classify_intent(text: str, is_real: bool = False, cached_keyword: str | None = None) -> dict:
    if is_real:
        return adapter_classify_intent(text, cached_keyword=cached_keyword)
    t = text.strip()
    if any(k in t for k in ("是什么", "怎么理解", "新手", "解释")) or t.endswith(("?", "？")):
        return {"intent": "qna", "dimension": None, "source": "local_mock"}
    if any(k in t for k in ("利润", "多少钱", "赚多少")) and not any(k in t for k in ("完整", "调研", "报告")):
        return {"intent": "profit", "dimension": "profit", "source": "local_mock"}
    return {"intent": "full", "dimension": None, "source": "local_mock"}


def _extract_search_keyword(raw_text: str) -> str:
    cleaned = re.sub(
        r"^(?:完整调研|只查趋势和竞品|仅查趋势和竞品|只查趋势|仅查趋势|只查竞品|仅查竞品|单独查趋势|单独查竞品)\s*[:：]\s*",
        "",
        (raw_text or "").strip(),
    )
    return cleaned.strip() or (raw_text or "").strip()


def _extract_price_from_query(raw_text: str, default_price: float = 29.99) -> float:
    m = re.search(r"\$\s*(\d+(?:\.\d{1,2})?)", raw_text or "")
    if m:
        try:
            v = float(m.group(1))
            if v > 0:
                return v
        except Exception:
            pass
    return default_price


def _map_dimension_to_keys(dim: str | None) -> list[str]:
    mapping = {
        "trend": ["trend"],
        "competitors": ["competitor"],
        "trend_competitors": ["trend", "competitor"],
        "profit": ["profit"],
    }
    return list(mapping.get(dim or "", []))


def _invalidate_csv_cache_and_handoff(keyword: str, mp: str, reason: str) -> None:
    """清除/失败重传 Google Trends CSV 时，使含 csv: 的旧缓存及匹配旧交接失效。"""
    cache_map: dict = st.session_state.get("rs_cache") or {}
    stale_keys = [k for k in list(cache_map.keys()) if isinstance(k, tuple) and any(str(x).startswith("csv:") for x in k)]
    for k in stale_keys:
        cache_map.pop(k, None)
    st.session_state["rs_cache"] = cache_map
    handoff = st.session_state.get("handoff_research")
    if (
        isinstance(handoff, dict)
        and str(handoff.get("keyword") or "").strip().lower() == str(keyword or "").strip().lower()
        and str(handoff.get("marketplace") or "").strip().upper() == str(mp or "").strip().upper()
    ):
        updated = dict(handoff)
        updated["valid"] = False
        updated["invalid_reason"] = reason
        st.session_state["handoff_research"] = updated


def _sync_research_conv_ctx(
    *,
    keyword: str,
    mp: str,
    mode_tag: str,
    data_source: str,
    payload: dict | None,
) -> None:
    """轻量同步页面上下文：仅在页面本身切换 (模式, 商品, 站点) 时重置会话，绝不覆盖对话内「切换到新商品」状态。"""
    import copy

    ctx = ensure_conversation_ctx(st.session_state, "research")
    p_ver = str((payload or {}).get("param_version") or "")
    new_sync_key = (mode_tag, str(keyword or "").strip().lower(), str(mp or "US").upper())
    prev_sync_key = ctx.get("page_sync_key")

    if prev_sync_key is None or prev_sync_key != new_sync_key:
        if prev_sync_key is not None:
            reset_active_product_ctx(ctx, new_product=keyword, new_mp=mp, new_mode=mode_tag, archive=True)
        else:
            ctx["active_object"] = keyword
            ctx["marketplace"] = mp
            ctx["mode_tag"] = mode_tag
        ctx["page_sync_key"] = new_sync_key
        if payload is not None:
            ctx["page_result"] = copy.deepcopy(payload)
            ctx["current_result"] = copy.deepcopy(payload)
            pr = payload.get("profit_result") or {}
            if pr.get("param_version"):
                ctx["param_version"] = pr["param_version"]
            if pr.get("status") == "ok" and ctx.get("confirmed_scheme") is None:
                from agent_runtime import _make_scheme_record
                base_sc = _make_scheme_record(
                    ctx,
                    status="confirmed",
                    origin="page_original",
                    label=f"{keyword} 页面基线 | ${pr['sale_price']:.2f} | 成本${pr['purchase_cost']:.2f}",
                    product=keyword,
                    marketplace=mp,
                    mode_tag=mode_tag,
                    pr=pr,
                    cost_input=str(st.session_state.get("rs_confirmed_cost_cny") or pr["purchase_cost"]),
                    cost_currency="CNY" if st.session_state.get("rs_confirmed_cost_cny") is not None else "USD",
                    cost_usd_exact=str(st.session_state.get("rs_confirmed_cost") or pr["purchase_cost"]),
                    payload_snapshot=payload,
                    score_result=payload.get("score_result"),
                )
                ctx["confirmed_scheme"] = base_sc
                ctx["schemes"] = [base_sc]
    else:
        # 同一页面商品：仅当用户在页面重新确认参数（param_version 变了且没有未确认试算冲突）时同步
        if (
            ctx.get("active_object")
            and str(ctx["active_object"]).strip().lower() == new_sync_key[1]
            and payload is not None
            and p_ver
            and not isinstance(ctx.get("trial_scheme"), dict)
            and str((ctx.get("confirmed_scheme") or {}).get("param_version") or "") != p_ver
        ):
            ctx["page_result"] = copy.deepcopy(payload)
            ctx["current_result"] = copy.deepcopy(payload)
            ctx["param_version"] = p_ver
            pr = payload.get("profit_result") or {}
            if pr.get("status") == "ok":
                from agent_runtime import _make_scheme_record
                if isinstance(ctx.get("confirmed_scheme"), dict):
                    ctx["confirmed_scheme"]["status"] = "historical"
                base_sc = _make_scheme_record(
                    ctx,
                    status="confirmed",
                    origin="page_confirmed",
                    label=f"{keyword} 页面已确认 | ${pr['sale_price']:.2f} | 成本${pr['purchase_cost']:.2f}",
                    product=keyword,
                    marketplace=mp,
                    mode_tag=mode_tag,
                    pr=pr,
                    cost_input=str(st.session_state.get("rs_confirmed_cost_cny") or pr["purchase_cost"]),
                    cost_currency="CNY" if st.session_state.get("rs_confirmed_cost_cny") is not None else "USD",
                    cost_usd_exact=str(st.session_state.get("rs_confirmed_cost") or pr["purchase_cost"]),
                    payload_snapshot=payload,
                    score_result=payload.get("score_result"),
                )
                ctx["confirmed_scheme"] = base_sc
                ctx["schemes"] = (list(ctx.get("schemes") or []) + [base_sc])[-10:]

    ctx["data_source"] = data_source
    # 仅同步用户显式点击确认过的供应商 dict，绝不自动选择 suppliers[0]
    sel_sup = st.session_state.get("rs_selected_supplier")
    if isinstance(sel_sup, dict):
        ctx["selected_supplier"] = sel_sup
    elif ctx.get("active_object") and str(ctx["active_object"]).strip().lower() == new_sync_key[1]:
        ctx["selected_supplier"] = None


def _fmt_val(value: object, fallback: str = "待核实") -> str:
    if value is None:
        return fallback
    if isinstance(value, float) and pd.isna(value):
        return fallback
    text = str(value).strip()
    if not text or text.lower() in {"none", "nan"}:
        return fallback
    return text


def _calc_profit(
    price: float,
    cost: float,
    tier: str,
    storage: float = 0.50,
    freight: float = 3.50,
    duty: float = 1.00,
    other: float = 0.00,
    target_margin: float = 25.0,
) -> dict:
    """统一委派至 workbench_core.compute_research_profit（底层复用后端 calculate_profit）。"""
    return compute_research_profit(
        sale_price=price,
        purchase_cost=cost,
        tier=tier,
        storage_fee=storage,
        freight_fee=freight,
        duty_fee=duty,
        other_fee=other,
        currency="USD",
        target_margin_pct=target_margin,
    )


def _resolve_dimensions(raw_selected: list[str]) -> tuple[list[str], list[str], bool]:
    if not raw_selected:
        return [k for k, _ in STAGES], [], True
    keys = [LABEL_TO_STAGE[lbl] for lbl in raw_selected if lbl in LABEL_TO_STAGE]
    notes: list[str] = []
    if "review" in keys and "competitor" not in keys:
        keys.append("competitor")
        notes.append("已自动包含「竞品分析」（用于获取 ASIN）")
    if "score" in keys:
        added = [STAGE_LABEL[d] for d in CORE_SCORE_DEPS if d not in keys]
        for d in CORE_SCORE_DEPS:
            if d not in keys:
                keys.append(d)
        if added:
            notes.append(f"综合评分已自动补齐核心维度：{'、'.join(added)}")
    ordered = [k for k, _ in STAGES if k in keys]
    return ordered, notes, False


def _demo_suppliers() -> list[dict]:
    items = [
        {
            "name": "义乌洁宠电器工厂",
            "platform": "1688",
            "tags": ["自有工厂", "支持一件代发"],
            "price_min": Decimal("48.00"),
            "price_max": Decimal("62.00"),
            "price_tiers": [
                {"min_qty": 300, "price": "52.00", "currency": "CNY"},
                {"min_qty": 1000, "price": "48.00", "currency": "CNY"},
            ],
            "currency": "CNY",
            "spec": "2.4L 白色标准款",
            "price_tier": "300–999 台 ¥52 / ≥1000 台 ¥48",
            "moq": 300,
            "unit": "台",
            "shop_score": "4.6 / 5.0",
            "dispatch": "48 小时内",
            "lead_time": "待核实",
            "product_url": "https://detail.1688.com/offer/demo-yw-fountain.html",
            "collected_at": "演示样例（静态）",
        },
        {
            "name": "宁波美艾斯宠物用品有限公司",
            "platform": "1688",
            "tags": ["自有工厂", "深度验厂", "诚信通 12 年"],
            "price_min": Decimal("68.00"),
            "price_max": Decimal("85.00"),
            "price_tiers": [
                {"min_qty": 200, "price": "75.00", "currency": "CNY"},
                {"min_qty": 500, "price": "68.00", "currency": "CNY"},
            ],
            "currency": "CNY",
            "spec": "3.2L 不锈钢款",
            "price_tier": "200–499 个 ¥75 / ≥500 个 ¥68",
            "moq": 200,
            "unit": "个",
            "shop_score": "4.8 / 5.0",
            "dispatch": "72 小时内",
            "lead_time": "待核实",
            "product_url": "https://detail.1688.com/offer/demo-nb-steel.html",
            "collected_at": "演示样例（静态）",
        },
        {
            "name": "东莞静水科技实业",
            "platform": "1688",
            "tags": ["深度验厂", "支持跨境"],
            "price_min": Decimal("82.00"),
            "price_max": Decimal("99.00"),
            "price_tiers": [
                {"min_qty": 100, "price": "90.00", "currency": "CNY"},
                {"min_qty": 300, "price": "82.00", "currency": "CNY"},
            ],
            "currency": "CNY",
            "spec": "2.4L 快拆静音升级款",
            "price_tier": "100–299 台 ¥90 / ≥300 台 ¥82",
            "moq": 100,
            "unit": "台",
            "shop_score": "4.9 / 5.0",
            "dispatch": "72 小时内",
            "lead_time": "待核实",
            "product_url": "https://detail.1688.com/offer/demo-dg-quiet.html",
            "collected_at": "演示样例（静态）",
        },
    ]
    return sorted(
        items,
        key=lambda x: (
            resolve_supplier_moq_pricing(x)["applicable_unit_price"] is None,
            resolve_supplier_moq_pricing(x)["applicable_unit_price"] or Decimal("0"),
        ),
    )


def _build_stage_payload(
    query: str,
    mp: str,
    scenario: str,
    effective_keys: list[str],
    ignore_early_stop: bool,
    target_margin: float,
    *,
    sale_price: float = 30.0,
    purchase_cost: float | None = None,
    tier: str = "大号标准件 (1~3 lb)",
    storage_fee: float = 0.50,
    freight_fee: float = 3.50,
    duty_fee: float = 1.00,
    other_fee: float = 0.00,
) -> dict:
    """生成结构化 9 阶段演示数据，严格执行 FR-003 利润/趋势提前终止规则。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    effective_set = set(effective_keys)
    cost_val = SCENARIO_DEFAULT_COSTS.get(scenario, float(DEMO_PASSING_COST_USD)) if purchase_cost is None else purchase_cost

    profit_res = compute_research_profit(
        sale_price=sale_price,
        purchase_cost=cost_val,
        tier=tier,
        storage_fee=storage_fee,
        freight_fee=freight_fee,
        duty_fee=duty_fee,
        other_fee=other_fee,
        currency="USD",
        target_margin_pct=target_margin,
    )

    statuses: dict[str, str] = {}
    notes: dict[str, str] = {}
    evidence_rows: list[dict[str, str]] = []

    if scenario == "degraded":
        for key, label in STAGES:
            if key not in effective_set:
                statuses[key] = "unselected"
                notes[key] = "未勾选本调研方向；如需查看，请在上方「自定义调研方向」中勾选。"
                evidence_rows.append({"结论模块": label, "来源": "—", "证据": "未选择该调研方向，未执行", "置信度": "Low", "更新时间": now_str})
            elif key == "profit":
                statuses[key] = "done" if profit_res["status"] == "ok" else "warn"
                notes[key] = "本地 FBA 费用计算不依赖外网，仍可交互试算。"
                evidence_rows.append({"结论模块": label, "来源": "本地 calculate_profit", "证据": "；".join(profit_res["summary_lines"][:3]), "置信度": "Medium", "更新时间": now_str})
            elif key == "score":
                statuses[key] = "warn"
                notes[key] = "缺少市场/趋势/竞品/货源真实证据，综合评分已降级为待核实，不强行打分。"
                evidence_rows.append({"结论模块": label, "来源": "评分规则", "证据": "核心输入缺失，拒绝输出确定推荐", "置信度": "Low", "更新时间": now_str})
            else:
                statuses[key] = "warn"
                notes[key] = "外部抓取超时，已返回空结构 / Low 置信度。"
                evidence_rows.append({"结论模块": label, "来源": "外部采集（模拟超时）", "证据": "请求超时，返回空结构，不编造数据", "置信度": "Low", "更新时间": now_str})
        return {
            "query": query,
            "mp": mp,
            "mode": "mock",
            "scenario": scenario,
            "target_margin": target_margin,
            "updated_at": now_str,
            "collected_at": now_str,
            "param_version": profit_res["param_version"],
            "effective_keys": effective_keys,
            "statuses": statuses,
            "notes": notes,
            "evidence_rows": evidence_rows,
            "stopped": False,
            "stop_stage": None,
            "stop_reason": "",
            "ignored_stop": False,
            "degraded": True,
            "market_stats": {"sample_size": None},
            "trend_y": [],
            "trend_direction": None,
            "trend_growth": None,
            "trend_peak": None,
            "competitors": [],
            "review_insights": None,
            "suppliers": [],
            "keywords": {"核心词": [], "长尾词": [], "低竞争词": []},
            "category_rows": [],
            "profit_result": profit_res,
            "score_result": {"status": "pending_verification", "total": None, "grade": "待核实", "recommendation": "待核实", "missing": ["外部数据降级，五维证据不足"]},
            "scores": [],
        }

    competitors = [
        {"排名": 1, "ASIN": "B0DEMO0001", "商品名称": "2.4L 超静音宠物饮水机", "品牌": "DemoPaws", "售价": "$29.99", "评分": "4.5", "评论数": "12,840", "Listing 质量分": 88, "链接": "https://www.amazon.com/dp/B0DEMO0001"},
        {"排名": 2, "ASIN": "B0DEMO0002", "商品名称": "3.2L 不锈钢猫饮水机", "品牌": "SteelPet", "售价": "$35.99", "评分": "4.6", "评论数": "8,230", "Listing 质量分": 91, "链接": "https://www.amazon.com/dp/B0DEMO0002"},
        {"排名": 3, "ASIN": "B0DEMO0003", "商品名称": "无线电池款 4L 饮水机", "品牌": "待核实", "售价": "$49.99", "评分": "待核实", "评论数": "待核实", "Listing 质量分": 64, "链接": "https://www.amazon.com/dp/B0DEMO0003"},
        {"排名": 4, "ASIN": "B0DEMO0004", "商品名称": "基础款自动狗喝水器", "品牌": "DemoPaws", "售价": "$25.99", "评分": "4.3", "评论数": "5,410", "Listing 质量分": 76, "链接": "https://www.amazon.com/dp/B0DEMO0004"},
        {"排名": 5, "ASIN": "B0DEMO0005", "商品名称": "入门款饮水机（含 4 片滤芯）", "品牌": "ValuePet", "售价": "$19.99", "评分": "4.1", "评论数": "3,120", "Listing 质量分": 72, "链接": "https://www.amazon.com/dp/B0DEMO0005"},
    ]

    category_rows = [
        {"层级": "1 级", "节点名称": "Pet Supplies", "节点 ID": "2619533011", "BSR 基准": "—", "规模估计": "全类目（待核实）"},
        {"层级": "2 级", "节点名称": "Cats", "节点 ID": "2975241011", "BSR 基准": "#500–#3,000", "规模估计": "约 18 万件/月（估算）"},
        {"层级": "3 级", "节点名称": "Bowls & Feeders", "节点 ID": "2975259011", "BSR 基准": "#300–#2,200", "规模估计": "约 6.5 万件/月（估算）"},
        {"层级": "4 级（目标）", "节点名称": "Fountains", "节点 ID": "2975263011", "BSR 基准": "#350–#1,800", "规模估计": "约 4.2 万件/月（估算）"},
        {"层级": "4 级（相邻）", "节点名称": "Filter Cartridges", "节点 ID": "2975265011", "BSR 基准": "#200–#1,200", "规模估计": "耗材复购参考"},
    ]

    keywords = {
        "核心词": [
            {"关键词": "pet water fountain", "搜索量参考": "高（约 13.5 万/月 · 估算）", "竞争度": "高", "建议 CPC (USD)": "1.45"},
            {"关键词": "cat water fountain", "搜索量参考": "高（约 11.2 万/月 · 估算）", "竞争度": "高", "建议 CPC (USD)": "1.38"},
            {"关键词": "dog water fountain", "搜索量参考": "中（约 4.8 万/月 · 估算）", "竞争度": "中", "建议 CPC (USD)": "1.12"},
        ],
        "长尾词": [
            {"关键词": "stainless steel cat water fountain", "搜索量参考": "中（约 2.6 万/月 · 估算）", "竞争度": "低", "建议 CPC (USD)": "0.92"},
            {"关键词": "wireless pet water fountain battery", "搜索量参考": "中（约 1.9 万/月 · 估算）", "竞争度": "低", "建议 CPC (USD)": "0.86"},
            {"关键词": "ultra quiet cat fountain pump", "搜索量参考": "低（约 6,400/月 · 估算）", "竞争度": "低", "建议 CPC (USD)": "0.74"},
        ],
        "低竞争词": [
            {"关键词": "stainless steel cordless cat water fountain", "搜索量参考": "低（约 3,200/月 · 估算）", "竞争度": "低", "建议 CPC (USD)": "0.68"},
            {"关键词": "easy clean ceramic pet water fountain", "搜索量参考": "低（约 2,800/月 · 估算）", "竞争度": "低", "建议 CPC (USD)": "0.62"},
            {"关键词": "automatic cat water fountain replacement filters", "搜索量参考": "低（约 4,100/月 · 估算）", "竞争度": "低", "建议 CPC (USD)": "0.59"},
        ],
    }

    review_insights = {
        "sample_note": "演示样本 300 条（B0DEMO0001 / B0DEMO0002 / B0DEMO0004）",
        "pros": "水泵声音小（夜间安静，提及 86 次）、2.4L–3.2L 大容量少加水（提及 64 次）",
        "cons": "滤芯替换装偏贵（51 次）、水泵难拆洗（43 次）、偶发渗漏（22 次）",
        "evidence": "样例评论摘录：「Pump is super quiet at night」/「Hard to clean tiny crevices inside the pump」",
        "actions": "打样要求快拆静音水泵 + 密封圈防漏测试，并在详情页透明标注滤芯套装价格。",
    }

    market_stats = {
        "sample_size": 5,
        "price_min": "19.99",
        "price_max": "49.99",
        "price_median": "29.99",
        "top_brand_share": "50.00%",
        "avg_rating": "4.38",
    }

    is_trend_down = scenario == "trend_down"
    trend_y = (
        [82, 79, 76, 74, 71, 68, 66, 63, 61, 59, 57, 55]
        if is_trend_down
        else [56, 52, 60, 66, 72, 80, 92, 86, 72, 64, 59, 66]
    )
    first_half = sum((Decimal(v) for v in trend_y[:6]), Decimal("0")) / Decimal("6")
    last_half = sum((Decimal(v) for v in trend_y[6:]), Decimal("0")) / Decimal("6")
    half_chg = ((last_half - first_half) / first_half * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    peak_idx = trend_y.index(max(trend_y)) + 1
    trend_dir = "下行" if is_trend_down else "平稳"
    trend_growth = f"{half_chg:+.2f}%（后 6 月均值 vs 前 6 月均值，同比待核实）"
    trend_peak = f"{peak_idx} 月（{'持续下滑' if is_trend_down else '相对热度峰值'}）"

    # ── 按固定 9 步顺序执行并落实 FR-003 提前终止 ──
    stopped = False
    stop_stage: str | None = None
    stop_reason = ""
    suppliers: list[dict] = []
    score_rows: list[dict] = []
    score_result: dict = {
        "status": "pending_verification",
        "total": None,
        "grade": "待核实",
        "recommendation": "待核实",
        "missing": ["未执行评分阶段"],
    }

    for key, label in STAGES:
        if key not in effective_set:
            statuses[key] = "unselected"
            notes[key] = "未勾选本调研方向；如需查看，请在上方「自定义调研方向」中勾选。"
            evidence_rows.append({"结论模块": label, "来源": "—", "证据": "未选择该调研方向", "置信度": "Low", "更新时间": now_str})
            continue

        if stopped:
            statuses[key] = "skip"
            notes[key] = f"前序触发 FR-003 提前终止（{stop_reason}），本步未执行。"
            evidence_rows.append({"结论模块": label, "来源": "流程规则 FR-003", "证据": f"提前终止跳过：{stop_reason}", "置信度": "Low", "更新时间": now_str})
            continue

        if key == "market":
            statuses[key] = "done"
            notes[key] = ""
            evidence_rows.append({"结论模块": label, "来源": "Amazon 搜索页（样例）", "证据": "前 5 款价格带 19.99–49.99 USD，中位价 29.99 USD；1 款缺品牌", "置信度": "Medium", "更新时间": now_str})
        elif key == "trend":
            if is_trend_down and not ignore_early_stop:
                statuses[key] = "stop"
                stopped = True
                stop_stage = "trend"
                stop_reason = f"规则 9.1.1 / FR-003：趋势方向持续下行（{half_chg:+.2f}%）"
                notes[key] = stop_reason
                evidence_rows.append({"结论模块": label, "来源": "Google Trends（样例）", "证据": f"后 6 月均值较前 6 月均值 {half_chg:+.2f}%（触发提前终止）", "置信度": "Medium", "更新时间": now_str})
            else:
                statuses[key] = "warn" if is_trend_down else "done"
                notes[key] = "已人工忽略趋势下行提醒，仅供参考。" if is_trend_down else ""
                evidence_rows.append({"结论模块": label, "来源": "Google Trends（样例）", "证据": trend_growth, "置信度": "Medium", "更新时间": now_str})
        elif key == "category":
            statuses[key] = "warn"
            notes[key] = "BSR 基准与类目月规模为估算值。"
            evidence_rows.append({"结论模块": label, "来源": "类目树映射（样例）", "证据": "Fountains (2975263011)，BSR 基准与规模为估算值", "置信度": "Low", "更新时间": now_str})
        elif key == "competitor":
            statuses[key] = "done"
            notes[key] = ""
            evidence_rows.append({"结论模块": label, "来源": "Amazon 搜索页（样例）", "证据": "Top 5 竞品已对齐，第 3 款缺评分与评论数（已标待核实）", "置信度": "Medium", "更新时间": now_str})
        elif key == "review":
            statuses[key] = "done"
            notes[key] = ""
            evidence_rows.append({"结论模块": label, "来源": "竞品评论样本（样例）", "证据": "好评：静音/大容量；差评：滤芯贵/难拆洗/漏水", "置信度": "High", "更新时间": now_str})
        elif key == "keyword":
            statuses[key] = "warn"
            notes[key] = "竞争度与 CPC 为启发式估算，非广告后台实值。"
            evidence_rows.append({"结论模块": label, "来源": "词根扩展规则（样例）", "证据": "按词长启发式估算竞争度，非广告后台实值", "置信度": "Low", "更新时间": now_str})
        elif key == "profit":
            if profit_res["status"] != "ok":
                statuses[key] = "stop"
                stopped = True
                stop_stage = "profit"
                stop_reason = "；".join(profit_res["missing"])
                notes[key] = stop_reason
                evidence_rows.append({"结论模块": label, "来源": "calculate_profit（参数拦截）", "证据": stop_reason, "置信度": "Low", "更新时间": now_str})
            elif not profit_res["passes_target"]:
                statuses[key] = "stop"
                stopped = True
                stop_stage = "profit"
                if profit_res["target_unreachable"]:
                    stop_reason = f"目标利润率 {target_margin:.0f}% 不可达（最高采购价 {profit_res['max_purchase_price']:.2f} USD）"
                elif profit_res["is_loss"]:
                    stop_reason = f"FR-003 亏损拦截：净利 {profit_res['net']:.2f} USD（{profit_res['margin']:.2f}%）"
                else:
                    stop_reason = f"FR-003 利润拦截：利润率 {profit_res['margin']:.2f}% 低于目标线 {target_margin:.0f}%"
                notes[key] = stop_reason
                evidence_rows.append({"结论模块": label, "来源": "calculate_profit（本地统一引擎）", "证据": "；".join(profit_res["summary_lines"][:4]), "置信度": "Medium", "更新时间": now_str})
            else:
                statuses[key] = "done"
                notes[key] = f"达到目标线 {target_margin:.0f}%（净利 ${profit_res['net']:.2f} / {profit_res['margin']:.2f}%）。"
                evidence_rows.append({"结论模块": label, "来源": "calculate_profit（本地统一引擎）", "证据": "；".join(profit_res["summary_lines"][:4]), "置信度": "Medium", "更新时间": now_str})
        elif key == "supplier":
            suppliers = _demo_suppliers()
            statuses[key] = "warn"
            sup_ev_parts = []
            for _s in suppliers:
                _pr = resolve_supplier_moq_pricing(_s)
                _short = _s["name"].replace("宠物用品有限公司", "").replace("电器工厂", "").replace("科技实业", "")
                if _pr["applicable_unit_price"] is not None and _pr["first_batch_amount"] is not None:
                    sup_ev_parts.append(f"{_short} ¥{_pr['applicable_unit_price']:.0f}×{_pr['qty']}=¥{_pr['first_batch_amount']:,.0f}")
                else:
                    sup_ev_parts.append(f"{_short} 待核实")
            notes[key] = "3 家演示线索按 MOQ 适用单价升序排列；大货总交期待核实，区间最低价不等同成交价。"
            evidence_rows.append({"结论模块": label, "来源": "1688 货源线索（样例）", "证据": f"按 MOQ 阶梯价核算：{'、'.join(sup_ev_parts)}；大货交期待核实", "置信度": "Medium", "更新时间": now_str})
        elif key == "score":
            # 完全复用内部评分规则自动从原始指标算分（无硬编码 80/70/65/72/70）
            auto_sc = compute_auto_five_dim_score(
                market_stats=market_stats,
                trend_y=trend_y,
                trend_direction=trend_dir,
                trend_growth=f"{half_chg:+.2f}%",
                trend_source="Google Trends（样例）",
                trend_timeframe="12 个月（样例）",
                competitors=competitors,
                profit_result=profit_res,
                suppliers=suppliers,
                fx_rate=REF_FX,
                source_tag="本地演示样例",
                collected_at=now_str,
            )
            score_result = auto_sc["score_result"]
            score_rows = auto_sc["scores"]
            statuses[key] = "done" if score_result["status"] == "ok" else "warn"
            notes[key] = auto_sc["notes"]
            ev_txt = (
                f"总分 {score_result['total']}（{score_result['grade']} 级 · {score_result['recommendation']}，规则 {score_result['rule_version']}）"
                if score_result["status"] == "ok"
                else auto_sc["notes"]
            )
            evidence_rows.append({"结论模块": label, "来源": f"五维评分规则（{score_result['rule_version']}，演示样例）", "证据": ev_txt, "置信度": "Medium" if score_result["status"] == "ok" else "Low", "更新时间": now_str})

    return {
        "query": query,
        "mp": mp,
        "mode": "mock",
        "scenario": scenario,
        "target_margin": target_margin,
        "updated_at": now_str,
        "collected_at": now_str,
        "param_version": profit_res["param_version"],
        "effective_keys": effective_keys,
        "statuses": statuses,
        "notes": notes,
        "evidence_rows": evidence_rows,
        "stopped": stopped,
        "stop_stage": stop_stage,
        "stop_reason": stop_reason,
        "ignored_stop": bool(is_trend_down and ignore_early_stop),
        "degraded": False,
        "market_stats": market_stats,
        "trend_y": trend_y,
        "trend_direction": trend_dir,
        "trend_growth": trend_growth,
        "trend_peak": trend_peak,
        "competitors": competitors,
        "review_insights": review_insights,
        "suppliers": suppliers,
        "keywords": keywords,
        "category_rows": category_rows,
        "profit_result": profit_res,
        "score_result": score_result,
        "scores": score_rows,
    }


def _fmt_usd(val: float | Decimal | None) -> str:
    if val is None:
        return "待核实"
    v = float(val)
    return f"-${abs(v):.2f}" if v < 0 else f"${v:.2f}"


def _render_profit_kpi_cards(res: dict, target_margin: float) -> None:
    if res.get("status") != "ok":
        render_conclusion_banner(
            "error",
            "参数拦截",
            "无法完成利润测算",
            "；".join(res.get("missing") or ["请检查售价、采购成本和各项费用"]),
        )
        return
    net_val = res["net"]
    margin_val = res["margin"]
    max_val = res["max_purchase_price"]
    tone = "success" if res["passes_target"] else ("error" if res["is_loss"] else "warning")
    if res["target_unreachable"]:
        max_sub = "目标不可达，禁止交接补货"
    else:
        fx_cny = res["max_purchase_cny"]
        max_sub = f"折合 ¥{fx_cny:.2f}（非结算参考汇率 {REF_FX}）"
    fee_sub = (
        f"佣金 {_fmt_usd(res['referral'])} + FBA {_fmt_usd(res['fba'])} + 其他 {_fmt_usd(res['fees'] - res['referral'] - res['fba'])}"
    )
    render_kpi_grid(
        [
            {"label": "非采购总费用（佣金随售价联动）", "value": _fmt_usd(res["fees"]), "sub": fee_sub},
            {"label": "单件净利润", "value": _fmt_usd(net_val), "sub": f"售价 {_fmt_usd(res['sale_price'])} − 成本 {_fmt_usd(res['purchase_cost'])} − 费用 {_fmt_usd(res['fees'])}", "tone": tone},
            {"label": "净利润率", "value": f"{margin_val:.2f}%", "sub": f"目标线 {target_margin:.0f}%（未舍入判阈值）", "tone": tone},
            {"label": f"最高可接受采购价（{target_margin:.0f}% 线）", "value": _fmt_usd(max_val), "sub": max_sub, "tone": "error" if res["target_unreachable"] else "default"},
        ],
        cols=4,
    )


def _render_profit_calc(
    target_margin: float,
    *,
    confirmed_params: dict,
    key_prefix: str = "calc",
    allow_apply: bool = True,
) -> tuple[dict, bool]:
    """渲染与正式调研共享参数结构的利润计算器。返回 (当前试算结果, 是否与已确认参数不一致)。"""
    tier_keys = list(FBA_FEES.keys())
    def_tier = confirmed_params["tier"] if confirmed_params["tier"] in tier_keys else tier_keys[1]

    k1, k2, k3 = st.columns(3)
    baseline = (confirmed_params["price"], confirmed_params["cost"])
    if st.session_state.get(key_prefix + "_baseline") != baseline:
        st.session_state[key_prefix + "_baseline"] = baseline
        for field in ("price", "cost"):
            st.session_state.pop(f"{key_prefix}_{field}", None)
    price = k1.number_input("售价 (USD)", 0.0, value=float(confirmed_params["price"]), step=0.5, key=f"{key_prefix}_price")
    cost = k2.number_input("采购成本 (USD)", 0.0, value=float(confirmed_params["cost"]), step=0.5, key=f"{key_prefix}_cost")
    tier = k3.selectbox("FBA 尺寸档位", tier_keys, index=tier_keys.index(def_tier), key=f"{key_prefix}_tier")

    with st.expander("展开其他费项（仓储 / 头程 / 关税 / 其他）", expanded=False):
        f1, f2, f3, f4 = st.columns(4)
        storage = f1.number_input("仓储费 (USD)", 0.0, value=float(confirmed_params["storage"]), step=0.1, key=f"{key_prefix}_storage")
        freight = f2.number_input("头程运费 (USD)", 0.0, value=float(confirmed_params["freight"]), step=0.1, key=f"{key_prefix}_freight")
        duty = f3.number_input("关税 (USD)", 0.0, value=float(confirmed_params["duty"]), step=0.1, key=f"{key_prefix}_duty")
        other = f4.number_input("其他费用 (USD)", 0.0, value=float(confirmed_params["other"]), step=0.1, key=f"{key_prefix}_other")

    # Preserve the Decimal quote across float-only widget reruns until edited.
    if cost == float(confirmed_params["cost"]):
        cost = confirmed_params["cost"]
    draft_res = compute_research_profit(
        sale_price=price,
        purchase_cost=cost,
        tier=tier,
        storage_fee=storage,
        freight_fee=freight,
        duty_fee=duty,
        other_fee=other,
        currency="USD",
        target_margin_pct=target_margin,
    )
    is_dirty = allow_apply and (draft_res["param_version"] != confirmed_params.get("param_version"))
    if allow_apply and confirmed_params.get("keyword"):
        set_research_dirty(
            st.session_state,
            str(confirmed_params.get("mode") or "mock"),
            str(confirmed_params.get("keyword") or ""),
            str(confirmed_params.get("mp") or "US"),
            is_dirty,
        )
    if is_dirty:
        st.warning("当前试算参数已修改（草稿态），请点击「确认参数并重新分析」同步更新结论、评分、报告与交接。")
    _render_profit_kpi_cards(draft_res, target_margin)
    if is_dirty and st.button("确认参数并重新分析", key=f"{key_prefix}_apply_btn", type="primary"):
        st.session_state["rs_confirmed_price"] = float(price)
        st.session_state["rs_confirmed_cost"] = cost
        st.session_state.pop("rs_confirmed_cost_cny", None)
        st.session_state["rs_confirmed_tier"] = tier
        st.session_state["rs_confirmed_storage"] = float(storage)
        st.session_state["rs_confirmed_freight"] = float(freight)
        st.session_state["rs_confirmed_duty"] = float(duty)
        st.session_state["rs_confirmed_other"] = float(other)
        st.session_state["rs_ignore_stop_key"] = None
        st.rerun()
    return draft_res, is_dirty


def _build_markdown_report(payload: dict) -> str:
    """保留兼容入口，统一转调 workbench_core 十章完整报告生成器。"""
    baseline = compute_research_profit(
        sale_price=DEMO_SALE_PRICE_USD,
        purchase_cost=DEMO_BASELINE_COST_USD,
        tier="大号标准件 (1~3 lb)",
        storage_fee=Decimal("0.50"),
        freight_fee=Decimal("3.50"),
        duty_fee=Decimal("1.00"),
        other_fee=Decimal("0.00"),
        currency="USD",
        target_margin_pct=DEMO_TARGET_MARGIN_PCT,
    )
    return build_research_markdown_report(
        payload,
        marketplace_label=MARKETPLACES.get(payload.get("mp", "US"), payload.get("mp", "US")),
        baseline_profit=baseline,
    )


def _render_trend_chart(trend_y: list, is_down: bool, x_labels: list[str] | None = None) -> None:
    if not trend_y:
        render_state_card("暂无趋势曲线数据", "当前未获取到有效趋势序列。")
        return
    xs = x_labels if x_labels and len(x_labels) == len(trend_y) else [f"{i}月" for i in range(1, len(trend_y) + 1)]
    color = "#DC2626" if is_down else "#0F172A"
    fill = "rgba(220,38,38,0.08)" if is_down else "rgba(15,23,42,0.05)"
    fig = go.Figure(
        go.Scatter(
            x=xs,
            y=trend_y,
            mode="lines+markers",
            line=dict(color=color, width=2.2),
            fill="tozeroy",
            fillcolor=fill,
        )
    )
    fig.update_layout(
        height=210,
        margin=dict(l=8, r=8, t=12, b=8),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})


def _render_competitor_table(rows: list[dict]) -> None:
    if not rows:
        render_state_card("暂无竞品样本", "当前未获取到有效竞品列表。")
        return
    has_asin = any("ASIN" in r for r in rows)
    has_score = any(r.get("Listing 质量分") is not None for r in rows)
    has_url = any(r.get("链接") for r in rows)
    clean_rows = []
    for r in rows:
        item = {"排名": _fmt_val(r.get("排名"))}
        if has_asin:
            item["ASIN"] = _fmt_val(r.get("ASIN"))
        item["商品名称"] = _fmt_val(r.get("商品名称"))
        item["品牌"] = _fmt_val(r.get("品牌"))
        item["售价"] = _fmt_val(r.get("售价"))
        item["评分"] = _fmt_val(r.get("评分"))
        item["评论数"] = _fmt_val(r.get("评论数"))
        if has_score:
            item["Listing 质量分"] = r.get("Listing 质量分")
        if has_url:
            item["链接"] = r.get("链接")
        clean_rows.append(item)
    col_cfg = {}
    if has_score:
        col_cfg["Listing 质量分"] = st.column_config.ProgressColumn("Listing 质量分", min_value=0, max_value=100, format="%d")
    if has_url:
        col_cfg["链接"] = st.column_config.LinkColumn("链接", display_text="查看商品")
    st.dataframe(
        pd.DataFrame(clean_rows),
        width="stretch",
        hide_index=True,
        column_config=col_cfg or None,
    )


def _render_online_sources(payload: dict) -> None:
    amazon = next((m for m in payload.get("sources_meta", []) if m["source"] == "amazon"), None)
    stats = payload.get("market_stats") or {}
    if amazon and amazon.get("error"):
        st.warning(f"Amazon 美国站未返回商品 · {amazon['error']}。可点击「强制刷新」重新查询。")
    elif amazon:
        count = stats.get("sample_size") or len(payload.get("competitors", []))
        st.caption(f"Amazon 美国站 · {count} 条商品 · {'缓存' if amazon['cached'] else '在线'} · {amazon['collected_at']}")
        median = stats.get("price_median")
        if median and float(median) > 0 and st.button(f"采用 Amazon 样本中位价 ${median} 重新试算", key="rs_amazon_price"):
            st.session_state["rs_confirmed_price"] = float(median)
            st.session_state["rs_ignore_stop_key"] = None
            st.rerun()

    term = payload["sourcing_keyword"]
    history = payload.get("supplier_history")
    if history:
        with st.expander(f"1688 · {term} · {len(history['rows'])} 条历史报价（已过期，仅供参考）", expanded=True):
            st.caption(f"采集时间 {history['at']} · 不参与评分、利润和补货。更新报价需手动查询，消耗 Apify 额度。")
            st.dataframe([{"供应商": s["name"] or "待核实", "起报价（元）": s["price_min"],
                           "起订量": s.get("moq"), "规格": s.get("spec")} for s in history["rows"]],
                         hide_index=True, width="stretch")
    if payload.get("suppliers"):
        st.caption(f"1688 · {term} · {len(payload['suppliers'])} 条有效报价 · {payload.get('supplier_at')}")
    elif payload["statuses"].get("supplier") == "skip":
        st.info("调研提前终止，未执行正式寻源。可调整试算参数，或在自定义方向中单查供应商。")
    elif not history and payload["statuses"].get("supplier") == "warn":
        st.info(f"1688 · {term} · {payload['supplier_msg']} 可在高级参数填写中文寻源词。")

    if (amazon and amazon.get("error")) or (not history and payload["statuses"].get("supplier") == "warn"):
        with st.expander("查看独立演示样例 · 宠物饮水机（不计入当前调研）"):
            st.caption("以下为演示数据，仅展示报价和试算方式。")
            st.dataframe([{"供应商": s["name"], "起报价（元）": s["price_min"],
                           "起订量": s.get("moq")} for s in _demo_suppliers()], hide_index=True)
            st.write("演示售价 $30.00，采购成本 $7.00，其他费用 $15.00，单件净利 $8.00。")


def _render_supplier_cards(
    suppliers: list[dict],
    convert_usd: bool,
    key_prefix: str,
    *,
    profit_res: dict | None = None,
    is_real: bool = False,
    sourcing_kw: str = "",
    supplier_msg: str = "",
    supplier_error_code: str | None = None,
    cache_key: tuple | None = None,
) -> None:
    if profit_res and profit_res.get("status") == "ok":
        max_buy = profit_res["max_purchase_price"]
        max_cny = profit_res["max_purchase_cny"]
        render_html(
            f'<div style="font-size:0.78rem;color:#64748B;margin:0.1rem 0 0.55rem 0;line-height:1.5;">'
            f'口径对照：最高可接受采购价 <b style="color:#0F172A;">{esc(_fmt_usd(max_buy))} USD</b>'
            f'（约 ¥{max_cny:.2f}，非结算参考汇率 {REF_FX}）'
            f' ｜ 当前已确认试算成本 <b style="color:#0F172A;">{esc(_fmt_usd(profit_res["purchase_cost"]))} USD</b>'
            f' ｜ 下方为供应商报价区间（原币，区间最低价 ≠ 已确认成交价）。</div>'
        )

    if not suppliers:
        if is_real:
            msg = supplier_msg or "未在本地缓存中找到有效 1688 货源。"
            if supplier_error_code:
                msg = f"{msg}（状态码：{supplier_error_code}）"
            render_state_card("暂无未过期的 1688 真实缓存", f"{msg} 默认仅读取缓存，不会自动消耗 Apify 额度。")
            if sourcing_kw and st.button(
                f"手动调用 Apify 查询 1688「{sourcing_kw}」（消耗额度）",
                key=f"{key_prefix}_manual_apify",
                type="secondary",
            ):
                with st.spinner(f"正在调用 Apify 1688 查询「{sourcing_kw}」…"):
                    mres = fetch_1688_suppliers_manual(sourcing_kw, max_results=3)
                if cache_key and cache_key in st.session_state.get("rs_cache", {}):
                    entry_p = st.session_state["rs_cache"][cache_key]["payload"]
                    entry_p["supplier_msg"] = mres["message"]
                    entry_p["supplier_error_code"] = mres["error_code"]
                    if mres["suppliers"]:
                        entry_p["supplier_history"] = None
                        entry_p["supplier_at"] = mres["collected_at"]
                        st.session_state["rs_selected_supplier"] = None
                        sorted_sups = sorted(
                            mres["suppliers"],
                            key=lambda x: (
                                resolve_supplier_moq_pricing(x)["applicable_unit_price"] is None,
                                resolve_supplier_moq_pricing(x)["applicable_unit_price"] or Decimal("0"),
                            ),
                        )
                        entry_p["suppliers"] = sorted_sups
                        entry_p["statuses"]["supplier"] = "warn" if any(s.get("missing_fields") for s in sorted_sups) else "done"
                        entry_p["notes"]["supplier"] = f"已手动调用 Apify 获取 {len(sorted_sups)} 家（耗时 {mres['elapsed_ms']} ms）。"
                        for ev in entry_p["evidence_rows"]:
                            if ev.get("结论模块") == "货源寻源":
                                ev["来源"] = "Apify 1688（手动实时查询）"
                                ev["证据"] = f"关键词「{sourcing_kw}」返回 {len(sorted_sups)} 家（未审核线索）"
                                ev["置信度"] = "Medium"
                                ev["更新时间"] = mres["collected_at"] or datetime.now().strftime("%Y-%m-%d %H:%M")
                    else:
                        entry_p["notes"]["supplier"] = f"手动查询未返回商品：{mres['message']}（{mres['error_code']}）"
                st.rerun()
        else:
            render_state_card("暂无 1688 供应商线索", "当前处于提前终止、降级或未执行状态。")
        return

    use_fx = st.toggle("按 6.69 参考汇率换算 USD", value=convert_usd, key=f"{key_prefix}_fx_toggle")
    if use_fx:
        st.caption("参考假设汇率 1 USD = 6.69 CNY（非实时 / 非结算汇率，仅供选品比价）")
    for idx_s, s in enumerate(suppliers):
        tags_html = "".join(badge_html(t, "neutral") for t in s.get("tags", []))
        cur = s.get("currency") if is_real else (s.get("currency") or "CNY")
        cur_conflict = bool(s.get("currency_conflict"))
        pmin = s.get("price_min")
        pmax = s.get("price_max")
        moq = s.get("moq")
        unit = _fmt_val(s.get("unit"), "件")
        if cur_conflict:
            price_label = "币种冲突（待核实）"
        elif pmin is None:
            price_label = "待核实"
        elif not cur:
            price_label = f"{pmin:.2f}" + (f"–{pmax:.2f}" if pmax is not None and pmax != pmin else "") + "（币种待核实）"
        else:
            sym = "¥" if cur == "CNY" else f"{cur} "
            price_label = f"{sym}{pmin:.2f}" + (f"–{sym}{pmax:.2f}" if pmax is not None and pmax != pmin else "")
        moq_label = f"{moq} {unit}" if moq is not None else "待核实"
        total_txt = "待核实"
        unit_moq_txt = "待核实"
        fx_line = ""
        usd_fill = None
        pricing = resolve_supplier_moq_pricing(s)
        app_unit = pricing["applicable_unit_price"]
        batch_amt = pricing["first_batch_amount"]
        p_cur = pricing["currency"] or cur
        if app_unit is not None and p_cur:
            p_sym = "¥" if p_cur == "CNY" else f"{p_cur} "
            unit_moq_txt = f"{p_sym}{app_unit:.2f}"
        if batch_amt is not None and p_cur:
            b_sym = "¥" if p_cur == "CNY" else f"{p_cur} "
            total_txt = f"{b_sym}{batch_amt:,.2f}"
        if not cur_conflict and p_cur == "CNY" and app_unit is not None:
            moq_usd = app_unit / REF_FX
            usd_fill = moq_usd
            if use_fx:
                fx_line = f'<span>MOQ 适用单价折合：<b style="color:#1D4ED8;">${moq_usd:.2f} USD</b>（非结算 6.69）</span>'
        url_line = (
            f'<span><a href="{esc(s["product_url"])}" target="_blank" style="color:#2563EB;text-decoration:none;">查看 1688 原链接 ↗</a></span>'
            if s.get("product_url")
            else ""
        )
        cur_head = f"报价区间 ({esc(cur)})" if cur else "报价区间（币种待核实）"
        render_html(
            f"""
            <div class="sa-sup-card">
              <div class="sa-sup-top">
                <div style="font-size:0.92rem;font-weight:650;min-width:0;">{esc(_fmt_val(s.get("name")))} {badge_html(s["platform"], "info")}</div>
                <div style="display:flex;flex-wrap:wrap;gap:6px;min-width:0;">{tags_html}</div>
              </div>
              <div class="sa-sup-grid">
                <div><div style="color:#64748B;font-size:0.72rem;">{cur_head}</div><b class="tabular-nums">{esc(price_label)}</b></div>
                <div><div style="color:#64748B;font-size:0.72rem;">起订量 (MOQ)</div><b>{esc(moq_label)}</b></div>
                <div><div style="color:#64748B;font-size:0.72rem;">MOQ 适用单价</div><b class="tabular-nums">{esc(unit_moq_txt)}</b></div>
                <div><div style="color:#64748B;font-size:0.72rem;">承诺发货</div><b>{esc(_fmt_val(s.get("dispatch")))}</b></div>
              </div>
              <div class="sa-sup-foot">
                <span>规格：<b>{esc(_fmt_val(s.get("spec"), "标准规格（待核实）"))}</b> ｜ 档位：{esc(_fmt_val(s.get("price_tier"), "阶梯价待核实"))}</span>
                <span>大货总交期：<b style="color:#B45309;">{esc(_fmt_val(s.get("lead_time")))}</b>（≠ 承诺发货）</span>
                <span>首批起订货款（按 MOQ 阶梯价，不含运税）：<b class="tabular-nums">{esc(total_txt)}</b></span>
                {fx_line}
                {url_line}
              </div>
            </div>
            """
        )
        if usd_fill is not None and app_unit is not None:
            if st.button(
                f"选用「{_fmt_val(s.get('name'))}」MOQ 适用价 ¥{app_unit:.2f}（折合 ${usd_fill:.2f}）回填重算",
                key=f"{key_prefix}_pick_{idx_s}",
                type="secondary",
            ):
                st.session_state["rs_confirmed_cost"] = usd_fill
                st.session_state["rs_selected_supplier"] = {
                    "name": s.get("name"),
                    "quote_cny": str(app_unit),
                    "currency": p_cur,
                    "moq": moq,
                    "spec": s.get("spec"),
                    "price_min": str(s["price_min"]) if s.get("price_min") is not None else None,
                    "price_max": str(s["price_max"]) if s.get("price_max") is not None else None,
                    "price_tiers": list(s.get("price_tiers") or []),
                    "quote_is_independent": s.get("quote_is_independent"),
                    "quote_version": build_quote_version(s),
                }
                st.session_state["rs_ignore_stop_key"] = None
                st.rerun()


def _render_category_stage(payload: dict) -> None:
    is_real = payload.get("mode") == "real"
    if is_real:
        cm = payload.get("category_meta") or {}
        crumbs = cm.get("breadcrumb") or []
        if crumbs:
            parts = []
            for i, name in enumerate(crumbs):
                if i > 0:
                    parts.append('<span style="color:#94A3B8;">›</span>')
                parts.append(f"<b>{esc(name)}</b>" if i == len(crumbs) - 1 else f"<span>{esc(name)}</span>")
            render_html(f'<div class="sa-breadcrumb">{"".join(parts)}</div>')
        top_asin = _fmt_val(cm.get("asin"))
        target_row = pick_target_category_row(payload.get("category_rows") or [])
        leaf_node = _fmt_val(target_row.get("节点 ID")) if target_row else "待核实"
        bsr_val = _fmt_val(cm.get("bsr_text"))
        render_kpi_grid(
            [
                {"label": "样本商品实测 BSR", "value": bsr_val, "sub": f"取自 Top 1 商品 {top_asin} · 叶节点 {leaf_node}"},
                {"label": "类目规模估计", "value": "待核实", "sub": "Amazon 公开页面不披露月度类目销量"},
            ],
            cols=2,
        )
        if payload.get("category_rows"):
            st.dataframe(pd.DataFrame(payload["category_rows"]), width="stretch", hide_index=True)
        render_source_strip(f"Amazon 详情页（{top_asin}）", "Medium", payload.get("collected_at") or payload["updated_at"])
        return

    render_html(
        """
        <div class="sa-breadcrumb">
          <span>Pet Supplies</span><span style="color:#94A3B8;">›</span>
          <span>Cats</span><span style="color:#94A3B8;">›</span>
          <span>Bowls &amp; Feeders</span><span style="color:#94A3B8;">›</span>
          <b>Fountains</b>
        </div>
        """
    )
    render_kpi_grid(
        [
            {"label": "BSR 基准线", "value": "#350–#1,800", "sub": "类目节点 2975263011（参考）"},
            {"label": "类目规模估计", "value": "约 4.2 万件/月", "sub": "基于样本外推估算，非平台官宣"},
        ],
        cols=2,
    )
    st.dataframe(pd.DataFrame(payload["category_rows"]), width="stretch", hide_index=True)
    render_source_strip("类目树映射（样例）", "Low", payload.get("collected_at") or payload["updated_at"])


def _render_score_details_table(sr: dict) -> None:
    """渲染五维评分可追溯明细（与下载报告同源，含规则版本与假设声明）。"""
    dim_details = sr.get("dimension_details") or []
    if not dim_details:
        return
    if sr.get("rule_version"):
        st.caption(f"ⓘ 规则版本：`{sr['rule_version']}` ｜ {sr.get('rule_note') or '内部评分规则（非行业公认标准）'}")
    rows = []
    for d in dim_details:
        rows.append({
            "维度": d["dimension"],
            "权重": f"{d['weight']}%",
            "得分": f"{d['score']:.2f}" if d.get("score") is not None else "待核实",
            "加权贡献": f"{d['weighted_contribution']:.2f}" if d.get("weighted_contribution") is not None else "—",
            "置信度": d.get("confidence") or "Low",
            "证据引用": "、".join(d.get("evidence_refs") or []) if d.get("score") is not None else (d.get("missing_reason") or "缺有效证据"),
            "计算过程": "；".join(d.get("steps") or []) or "—",
        })
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


def _trend_timeframe_label(payload: dict) -> str:
    return derive_trend_timeframe(payload)


def _render_keyword_stage(payload: dict) -> None:
    t1, t2, t3 = st.tabs(["核心词", "长尾词", "低竞争词"])
    for tab, name in ((t1, "核心词"), (t2, "长尾词"), (t3, "低竞争词")):
        with tab:
            st.dataframe(pd.DataFrame(payload["keywords"][name]), width="stretch", hide_index=True)
    st.caption("竞争度按词长启发式估算（词长 ≥5 低竞争），非真实广告后台数据。")
    render_source_strip("词根扩展规则（样例）", "Low", payload.get("collected_at") or payload["updated_at"])


def _render_single_stage(
    key: str,
    payload: dict,
    *,
    confirmed_params: dict,
    cache_key: tuple | None = None,
) -> None:
    is_real = payload.get("mode") == "real"
    label = STAGE_LABEL[key]
    idx = STAGE_INDEX[key]
    st_code = payload["statuses"][key]
    ms_note = f"（耗时 {payload['elapsed_ms'][key]} ms）" if is_real and key in payload.get("elapsed_ms", {}) else ""
    pr = payload.get("profit_result") or {}
    with st.container(border=True):
        render_section_header(f"第 {idx} 步 · {label}{ms_note}")
        if st_code in {"unselected", "skip"}:
            render_state_card(
                "未选择该调研方向" if st_code == "unselected" else "本步已跳过（未执行）",
                payload["notes"][key] or "当前未执行该阶段。",
            )
            render_source_strip("流程控制 FR-003", "Low", payload.get("collected_at") or payload["updated_at"])
            return
        if payload["degraded"] and not is_real and key != "profit":
            render_state_card(
                "外部抓取失败，已降级为空结构",
                payload["notes"][key] or "外部数据源超时，暂无可用结果。",
            )
            render_source_strip("外部采集（超时降级）", "Low", payload.get("collected_at") or payload["updated_at"])
            return

        if key == "market":
            ms = payload.get("market_stats") or {}
            if not ms or ms.get("sample_size") is None:
                render_state_card("市场概览降级 / 暂无样本", payload["notes"].get("market") or "未返回有效商品。")
                render_source_strip("Amazon 搜索（真实）" if is_real else "Amazon 搜索页（样例）", "Low", payload.get("collected_at") or payload["updated_at"])
            else:
                pmin, pmax = ms.get("price_min"), ms.get("price_max")
                band = f"{pmin}–{pmax}" if pmin is not None and pmax is not None else "待核实"
                render_kpi_grid(
                    [
                        {"label": "搜索样本量", "value": f"{ms['sample_size']} 款", "sub": "非完整市场容量"},
                        {"label": "价格带 (USD)", "value": band, "sub": f"中位价 {_fmt_val(ms.get('price_median'))}"},
                        {"label": "已知品牌集中度", "value": _fmt_val(ms.get("top_brand_share")), "sub": "按已知品牌样本统计"},
                        {"label": "平均评分", "value": _fmt_val(ms.get("avg_rating")), "sub": "仅按已知评分统计"},
                    ],
                    cols=4,
                )
                if payload["competitors"]:
                    _render_competitor_table(payload["competitors"][:3])
                render_source_strip("Amazon 搜索（真实）" if is_real else "Amazon 搜索页（样例）", "Medium", payload.get("collected_at") or payload["updated_at"])
        elif key == "trend":
            is_down = (payload.get("trend_direction") == "下行") if is_real else (payload["scenario"] == "trend_down")
            if is_real and not payload["trend_y"]:
                render_state_card("趋势分析已降级（Low 置信度）", payload["notes"].get("trend") or "Google Trends 未返回趋势序列。")
                render_source_strip("Google Trends（真实）", "Low", payload.get("collected_at") or payload["updated_at"])
            else:
                if is_down:
                    render_conclusion_banner(
                        "error",
                        "触发规则 9.1.1",
                        f"{payload['query']}（{_trend_timeframe_label(payload)}）热度持续下行",
                        "已检测到下行趋势；默认在第 2 步提前终止并跳过后续调研步骤。",
                        right_note="规则 9.1.1",
                    )
                _render_trend_chart(payload["trend_y"], is_down, payload.get("trend_labels"))
                st.caption("注：指数为相对搜索热度（0–100），不等同真实销量；如缺去年同期则同比待核实。")
                render_source_strip("Google Trends（真实）" if is_real else "Google Trends（样例）", "Medium", payload.get("collected_at") or payload["updated_at"])
        elif key == "category":
            if is_real and not payload.get("category_rows") and not (payload.get("category_meta") or {}).get("ok"):
                render_state_card("类目穿透待核实", payload["notes"].get("category") or "未能从商品详情页提取真实类目树与 BSR。")
                render_source_strip("Amazon 详情页（类目树）", "Low", payload.get("collected_at") or payload["updated_at"])
            else:
                _render_category_stage(payload)
        elif key == "competitor":
            if is_real and not payload["competitors"]:
                render_state_card("竞品分析已降级 / 无样本", payload["notes"].get("competitor") or "Amazon 搜索未返回真实竞品。")
                render_source_strip("Amazon 搜索（真实）", "Low", payload.get("collected_at") or payload["updated_at"])
            else:
                st.caption("按搜索排名展示，不代表真实销量；缺失字段统一显示「待核实」。")
                _render_competitor_table(payload["competitors"])
                render_source_strip("Amazon 搜索（真实）" if is_real else "Amazon 搜索页（样例）", "Medium", payload.get("collected_at") or payload["updated_at"])
        elif key == "review":
            ri = payload.get("review_insights")
            if is_real or not ri:
                render_state_card("评论洞察待核实（真实接口缺项）", payload["notes"].get("review") or "在线搜索不含评论正文，不编造痛点结论。")
                render_source_strip("真实接口缺项", "Low", payload.get("collected_at") or payload["updated_at"])
            else:
                st.success(f"高频好评：{ri['pros']}")
                st.error(f"高频差评（打样重点）：{ri['cons']}")
                st.caption(ri["evidence"])
                st.info(f"产品改进建议：{ri['actions']}")
                render_source_strip("竞品评论样本（样例）", "High", payload.get("collected_at") or payload["updated_at"])
        elif key == "keyword":
            if is_real:
                st.info(payload["notes"].get("keyword") or f"仅记录核心词「{payload['query']}」，搜索量与 CPC 待核实。")
                st.dataframe(pd.DataFrame(payload["keywords"]["核心词"]), width="stretch", hide_index=True)
                render_source_strip("真实接口缺项", "Low", payload.get("collected_at") or payload["updated_at"])
            else:
                _render_keyword_stage(payload)
        elif key == "profit":
            st.caption("直接修改售价、采购成本或尺寸档位可实时试算；修改后点击「确认参数并重新分析」同步更新结论与报告。")
            _render_profit_calc(payload["target_margin"], confirmed_params=confirmed_params, key_prefix="stage_calc")
            render_source_strip("calculate_profit（统一计算引擎）", "Medium", payload.get("collected_at") or payload["updated_at"])
        elif key == "supplier":
            st.caption("按最低报价升序排列；均为未审核线索，区间最低价 ≠ 已确认成交价。")
            _render_supplier_cards(
                payload["suppliers"],
                convert_usd=False,
                key_prefix="stage_sup",
                profit_res=pr,
                is_real=is_real,
                sourcing_kw=payload.get("sourcing_keyword") or payload["query"],
                supplier_msg=payload.get("supplier_msg", ""),
                supplier_error_code=payload.get("supplier_error_code"),
                cache_key=cache_key,
            )
            sup_src = "Apify 1688（真实缓存）" if (is_real and payload["suppliers"]) else ("Apify 1688（仅读缓存）" if is_real else "1688 货源线索（样例）")
            render_source_strip(sup_src, "Medium" if payload["suppliers"] else "Low", payload.get("supplier_at") or payload["updated_at"])
        elif key == "score":
            sr = payload.get("score_result") or {}
            if not payload["scores"]:
                miss_txt = "；".join(sr.get("missing") or []) or payload["notes"].get("score") or "缺少五维完整证据。"
                render_state_card("综合评分待核实（不补零、不重分配权重）", miss_txt)
                _render_score_details_table(sr)
                render_source_strip(f"score_dimensions（{sr.get('rule_version') or '规则'}）", "Low", payload.get("collected_at") or payload["updated_at"])
            else:
                st.caption(f"总分 **{sr.get('total')}** 分 · **{sr.get('grade')} 级** · 推荐动作：**{sr.get('recommendation')}**")
                render_score_bars(payload["scores"])
                _render_score_details_table(sr)
                render_source_strip("五维加权评分模型", "Medium", payload.get("collected_at") or payload["updated_at"])


def _render_report_and_handoff(
    payload: dict,
    *,
    is_real: bool,
    is_dirty: bool,
) -> None:
    pr = payload.get("profit_result") or {}
    p_ver = pr.get("param_version") or payload.get("param_version") or "v0"
    status_tag = "stopped" if payload["stopped"] else ("degraded" if payload["degraded"] else "ok")
    mode_tag = "real" if is_real else "mock"
    file_name = f"research_{sanitize_filename(payload['query'])}_{payload['mp']}_{mode_tag}_{status_tag}_{p_ver}.md"
    md_content = _build_markdown_report(payload)
    dl_label = "下载阶段报告 (.md · 未完成)" if (payload["stopped"] or payload["degraded"]) else "下载完整十章报告 (.md)"

    allow_handoff, handoff_reason = can_handoff_research(payload, is_dirty=is_dirty)

    with st.container(border=True):
        trial_ctx = (ensure_conversation_ctx(st.session_state, "research").get("trial_scheme"))
        if isinstance(trial_ctx, dict) and trial_ctx.get("param_version") != p_ver:
            st.warning(
                f"提示：对话区存在尚未确认的最新试算方案 `{trial_ctx['scheme_id']}`（版本 `{trial_ctx['param_version']}`，"
                f"净利率 {trial_ctx['margin']:.2f}%）。下方按钮当前对应页面已确认版本 `{p_ver}`；如需切换请在对话区点击「确认并应用最新试算方案到页面」。"
            )
        b1, b2 = st.columns(2)
        b1.download_button(
            dl_label,
            data=md_content.encode("utf-8"),
            file_name=file_name,
            mime="text/markdown",
            width="stretch",
            disabled=is_dirty,
        )
        if b2.button(
            "带入已确认上限，前往「供应链与补货」 →",
            type="primary",
            width="stretch",
            disabled=not allow_handoff,
        ):
            top_sup = payload["suppliers"][0] if payload["suppliers"] else None
            sel_sup = st.session_state.get("rs_selected_supplier")
            if sel_sup:
                chosen_sup = sel_sup
            elif top_sup:
                top_pr = resolve_supplier_moq_pricing(top_sup)
                chosen_sup = {
                    "name": top_sup.get("name"),
                    "quote_cny": f"{top_pr['applicable_unit_price']:.2f}" if top_pr["applicable_unit_price"] is not None else None,
                    "currency": top_pr["currency"],
                    "moq": top_sup.get("moq"),
                    "spec": top_sup.get("spec"),
                    "price_min": str(top_sup["price_min"]) if top_sup.get("price_min") is not None else None,
                    "price_max": str(top_sup["price_max"]) if top_sup.get("price_max") is not None else None,
                    "price_tiers": list(top_sup.get("price_tiers") or []),
                    "quote_is_independent": top_sup.get("quote_is_independent"),
                    "quote_version": build_quote_version(top_sup),
                }
            else:
                chosen_sup = None
            reg_entry = register_research_outcome(st.session_state, payload)
            st.session_state["handoff_research"] = {
                "research_id": reg_entry["research_id"],
                "supplier_at": payload.get("supplier_at"),
                "mode": payload.get("mode", "mock"),
                "keyword": payload["query"],
                "marketplace": payload["mp"],
                "ref_price_usd": f"{pr['max_purchase_for_handoff']:.2f}",
                "confirmed_cost_usd": f"{pr['purchase_cost']:.2f}",
                "sale_price_usd": f"{pr['sale_price']:.2f}",
                "fees_usd": f"{pr['fees']:.2f}",
                "net_profit_usd": f"{pr['net']:.2f}",
                "profit_margin_pct": f"{pr['margin']:.2f}",
                "target_margin_pct": f"{pr['target_margin_pct']:.0f}",
                "tier_name": (pr.get("params") or {}).get("tier") or st.session_state.get("rs_confirmed_tier", "大号标准件 (1~3 lb)"),
                "storage_fee": (pr.get("params") or {}).get("storage_fee") or "0.50",
                "freight_fee": (pr.get("params") or {}).get("freight_fee") or "3.50",
                "duty_fee": (pr.get("params") or {}).get("duty_fee") or "1.00",
                "other_fee": (pr.get("params") or {}).get("other_fee") or "0.00",
                "suggested_cost_cny": (
                    chosen_sup["quote_cny"]
                    if chosen_sup and chosen_sup.get("currency") == "CNY" and chosen_sup.get("quote_cny")
                    else None
                ),
                "supplier_name": chosen_sup.get("name") if chosen_sup else None,
                "supplier_spec": chosen_sup.get("spec") if chosen_sup else None,
                "supplier_currency": chosen_sup.get("currency") if chosen_sup else None,
                "price_tiers": list(chosen_sup.get("price_tiers") or []) if chosen_sup else [],
                "price_min": chosen_sup.get("price_min") if chosen_sup else None,
                "price_max": chosen_sup.get("price_max") if chosen_sup else None,
                "quote_is_independent": chosen_sup.get("quote_is_independent") if chosen_sup else None,
                "quote_version": chosen_sup.get("quote_version") if chosen_sup else None,
                "moq": chosen_sup.get("moq") if chosen_sup else None,
                "matched_sku": None,  # 禁止默认落到未确认 SKU，需在补货页人工校验规格并确认
                "binding_mode": "unbound",
                "valid": True,
                "invalid_reason": "",
                "fx_rate": str(REF_FX),
                "fx_note": "非结算参考汇率",
                "param_version": p_ver,
                "updated_at": payload.get("collected_at") or payload["updated_at"],
            }
            st.session_state["current_page"] = "supply_chain"
            st.session_state["supply_nav_expanded"] = True
            st.session_state["research_nav_expanded"] = False
            st.rerun()
        if not allow_handoff:
            st.caption(f"ⓘ 交接已拦截：{handoff_reason}")
        with st.expander("预览十章 Markdown 报告（与下载文件完全一致）", expanded=False):
            st.markdown(md_content)


def _render_summary_view(
    payload: dict,
    *,
    confirmed_params: dict,
    cache_key: tuple | None = None,
    ignore_key_tuple: tuple | None = None,
) -> None:
    is_real = payload.get("mode") == "real"
    pr = payload.get("profit_result") or {}
    ms = payload.get("market_stats") or {}
    sr = payload.get("score_result") or {}
    p_ver = pr.get("param_version") or payload.get("param_version") or "v0"
    collected_at = payload.get("collected_at") or payload["updated_at"]

    if payload["degraded"] and not is_real:
        render_conclusion_banner(
            "error",
            "异常降级 · 部分模块空结果",
            f"「{payload['query']}」外部采集超时，已按安全策略降级展示",
            "外部数据源未响应。你仍可使用下方本地 FBA 利润计算器，或点击「强制刷新」重试。",
            right_note=f"Low 置信度 · 采集 {collected_at}",
        )
        with st.container(border=True):
            render_section_header("可继续使用的本地工具 · FBA 利润计算器", "离线可用，不依赖外部抓取。")
            _, is_dirty = _render_profit_calc(payload["target_margin"], confirmed_params=confirmed_params, key_prefix="deg_calc")
        _render_report_and_handoff(payload, is_real=False, is_dirty=is_dirty)
        render_evidence_table(payload["evidence_rows"])
        return

    if payload["stopped"]:
        stop_stage = payload.get("stop_stage")
        stop_title = f"「{payload['query']}」触发 FR-003 提前终止：{payload.get('stop_reason', '未达阈值')}"
        stop_desc = (
            "系统已跳过后续阶段（不生成推荐采购、不伪造综合评分、禁止交接补货）。"
            "你可调整下方参数后点击「确认参数并重新分析」，或下载未完成的阶段报告。"
        )
        render_conclusion_banner("error", "未完成 · 提前终止", stop_title, stop_desc, right_note=f"参数 {p_ver} · {collected_at}")
        if pr.get("status") == "ok":
            _render_profit_kpi_cards(pr, payload["target_margin"])
        with st.container(border=True):
            render_section_header("调整参数并重新分析", "修改售价、采购成本或尺寸档位后重新执行完整 9 步。")
            _, is_dirty = _render_profit_calc(payload["target_margin"], confirmed_params=confirmed_params, key_prefix="stop_calc")
        if stop_stage == "trend":
            if st.button("仍要忽略趋势提醒，继续查看后续步骤（仅供参考）", type="secondary"):
                st.session_state["rs_ignore_stop_key"] = ignore_key_tuple
                st.rerun()
            if payload["trend_y"]:
                with st.container(border=True):
                    render_section_header("第 2 步 · 趋势下滑曲线")
                    _render_trend_chart(payload["trend_y"], True, payload.get("trend_labels"))
                    render_source_strip("Google Trends（真实）" if is_real else "Google Trends（样例）", "Medium", collected_at)
        _render_report_and_handoff(payload, is_real=is_real, is_dirty=is_dirty)
        render_evidence_table(payload["evidence_rows"])
        return

    # 正常完成 / 在线部分待核实
    pmin, pmax = ms.get("price_min"), ms.get("price_max")
    band = f"{pmin}–{pmax}" if pmin is not None and pmax is not None else "待核实"
    sample_str = f"样本 {ms['sample_size']} 款" if ms.get("sample_size") is not None else "无有效样本"
    tr_dir = payload.get("trend_direction") or "待核实"
    tr_tone = "error" if tr_dir == "下行" else ("success" if tr_dir in {"上升", "平稳"} else "warning")
    net_val, mar_val, max_buy = pr.get("net"), pr.get("margin"), pr.get("max_purchase_price")
    pr_tone = "success" if pr.get("passes_target") else ("error" if pr.get("is_loss") else ("warning" if net_val is not None else "default"))

    if is_real:
        warn_cnt = sum(1 for v in payload["statuses"].values() if v == "warn")
        done_cnt = sum(1 for v in payload["statuses"].values() if v == "done")
        total_ms = sum(payload.get("elapsed_ms", {}).values())
        if payload["degraded"]:
            b_lv, b_tag = "error", f"真实采集 · 外部源降级（完成 {done_cnt} / 待核实 {warn_cnt}）"
            b_title = f"「{payload['query']}」外部采集均未返回有效数据"
        elif warn_cnt > 0:
            b_lv, b_tag = "warning", f"真实采集 · 部分待核实（完成 {done_cnt} / 待核实 {warn_cnt}）"
            b_title = f"「{payload['query']}」（{payload['mp']} 站）已完成只读采集，缺项标注「待核实」"
        else:
            b_lv, b_tag = "success", f"真实采集完成（{done_cnt} 项成功）"
            b_title = f"「{payload['query']}」（{payload['mp']} 站）已完成全部只读步骤"
        b_desc = f"总耗时 {total_ms} ms；1688 默认仅读缓存（不自动扣费）。点击左侧目录可逐项查看详情。"
    else:
        if payload["ignored_stop"]:
            b_lv, b_tag = "warning", f"已忽略下行提醒 · {sr.get('grade', '待核实')} 级（{sr.get('total', '待核实')} 分）"
            b_title = f"{payload['query']}（{payload['mp']} 站）热度下行，人工忽略提醒仅供参考"
        else:
            b_lv = "success" if pr.get("passes_target") else "warning"
            b_tag = f"{sr.get('grade', '待核实')} 级 · {sr.get('total', '待核实')} 分 · {sr.get('recommendation', '待核实')}"
            b_title = f"{payload['query']}（{payload['mp']} 站）达到利润目标线，建议询价打样核实"
        b_desc = "下载报告与补货交接均读取下方同一套已确认测算结果。"

    render_conclusion_banner(b_lv, b_tag, b_title, b_desc, right_note=f"目标 {payload['target_margin']:.0f}% · 参数 {p_ver} · {collected_at}")
    render_kpi_grid(
        [
            {"label": f"市场价格带（{sample_str}）", "value": band, "unit": "USD" if band != "待核实" else "", "sub": f"中位价 {_fmt_val(ms.get('price_median'))}"},
            {"label": "热度趋势（非销量）", "value": tr_dir, "sub": _fmt_val(payload.get("trend_peak"), "相对热度"), "tone": tr_tone},
            {"label": "单件预计净利（已确认）", "value": _fmt_usd(net_val), "unit": f"({mar_val:.2f}%)" if mar_val is not None else "", "sub": f"成本 {_fmt_usd(pr['purchase_cost'])} / 费用 {_fmt_usd(pr['fees'])}" if pr.get("status") == "ok" else "参数不足", "tone": pr_tone},
            {"label": f"最高可接受采购价（{payload['target_margin']:.0f}% 线）", "value": _fmt_usd(max_buy), "unit": "USD" if max_buy is not None else "", "sub": f"非结算参考汇率 {REF_FX} 约 ¥{Decimal(str(max_buy))*REF_FX:.2f}" if max_buy is not None and not pr.get("target_unreachable") else "不可达/待核实"},
        ],
        cols=4,
    )

    with st.container(border=True):
        render_section_header("一、可互动 FBA 利润计算器（单一计算口径）", "售价变化时佣金同步重算；修改后点「确认参数并重新分析」更新结论、报告与交接。")
        _, is_dirty = _render_profit_calc(payload["target_margin"], confirmed_params=confirmed_params, key_prefix="sum_calc")

    lcol, rcol = st.columns(2)
    with lcol, st.container(border=True):
        render_section_header(f"二、需求趋势（{_trend_timeframe_label(payload)}）", "相对搜索热度（0–100，不等同真实销量）。")
        if payload["trend_y"]:
            _render_trend_chart(payload["trend_y"], tr_dir == "下行", payload.get("trend_labels"))
            render_source_strip("Google Trends（真实）" if is_real else "Google Trends（样例）", "Medium", collected_at)
        else:
            render_state_card("趋势序列待核实", payload["notes"].get("trend") or "未获取到趋势数据。")
            render_source_strip("Google Trends（真实）", "Low", collected_at)
    with rcol, st.container(border=True):
        render_section_header("三、评论洞察（打样参考）", "缺正文时保持待核实，绝不编造差评。")
        ri = payload.get("review_insights")
        if ri:
            st.success(f"好评：{ri['pros']}")
            st.error(f"差评：{ri['cons']}")
            render_source_strip("竞品评论样本（样例）", "High", collected_at)
        else:
            render_state_card("评论正文暂不可用", payload["notes"].get("review") or "当前搜索接口不含买家评论正文。")
            render_source_strip("真实接口缺项", "Low", collected_at)

    with st.container(border=True):
        render_section_header("四、竞品对标表", "缺字段统一显示「待核实」，不出现 None / NaN。")
        _render_competitor_table(payload["competitors"][:5 if is_real else 3])
        render_source_strip("Amazon 搜索（真实）" if is_real else "Amazon 搜索页（样例）", "Medium" if payload["competitors"] else "Low", collected_at)

    with st.container(border=True):
        render_section_header("五、1688 供应商寻源（有效报价）", "未审核线索；承诺发货 ≠ 大货总交期。")
        _render_supplier_cards(
            payload["suppliers"],
            convert_usd=False,
            key_prefix="sum_sup",
            profit_res=pr,
            is_real=is_real,
            sourcing_kw=payload.get("sourcing_keyword") or payload["query"],
            supplier_msg=payload.get("supplier_msg", ""),
            supplier_error_code=payload.get("supplier_error_code"),
            cache_key=cache_key,
        )

    with st.container(border=True):
        if payload["scores"]:
            render_section_header(f"六、五维加权综合评分（{sr.get('total')} 分 · {sr.get('grade')} 级 · {sr.get('recommendation', '待核实')}）", "权重：市场需求 30% / 趋势 15% / 竞争 25% / 利润 20% / 供应链 10%（内部评分规则，自动从原始指标计算）。")
            render_score_bars(payload["scores"])
            _render_score_details_table(sr)
        else:
            render_section_header(f"六、五维综合评分（{sr.get('rule_version') or 'score_dimensions'}）", "证据不足时保持待核实，不补零、不重分配权重。")
            render_state_card("综合评分待核实", "；".join(sr.get("missing") or []) or payload["notes"].get("score") or "缺少五维完整真实证据。")
            _render_score_details_table(sr)

    ms_ai = payload.get("model_status") or {}
    if ms_ai.get("model_called") and ms_ai.get("status") == "ok":
        st.caption(f"🤖 AI 解读状态：已调用并通过证据引用校验（引用：{'、'.join(ms_ai.get('evidence_refs') or [])}）。")
    else:
        st.caption("ⓘ AI 分析状态：未调用外部模型（当前结论均由确定性规则与已核实证据生成；配置就绪 ≠ 模型已推理）。")

    _render_report_and_handoff(payload, is_real=is_real, is_dirty=is_dirty)
    render_evidence_table(payload["evidence_rows"])


def _push_history(query: str, mp: str, scenario: str, mode_tag: str = "mock") -> None:
    hist: list[dict] = list(st.session_state.get("rs_history", []))
    entry = {"query": query, "mp": mp, "scenario": scenario, "mode": mode_tag, "ts": datetime.now().strftime("%H:%M")}
    hist = [
        h for h in hist
        if not (h["query"] == query and h["mp"] == mp and h["scenario"] == scenario and h.get("mode", "mock") == mode_tag)
    ]
    hist.insert(0, entry)
    st.session_state["rs_history"] = hist[:5]


def _execute_with_progress(
    query: str,
    mp: str,
    scenario: str,
    effective_keys: list[str],
    ignore_early_stop: bool,
    target_margin: float,
    *,
    is_real: bool = False,
    profit_price: float = 30.0,
    profit_cost: float = 7.0,
    profit_tier: str = "大号标准件 (1~3 lb)",
    storage_fee: float = 0.50,
    freight_fee: float = 3.50,
    duty_fee: float = 1.00,
    other_fee: float = 0.00,
    sourcing_keyword: str = "",
    trends_csv_data: dict | None = None,
) -> dict:
    if is_real:
        prog = st.progress(0, text="正在准备真实只读调研…")
        t0 = time.perf_counter()
        with st.status(f"真实后端正在分析「{query}」（{MARKETPLACES[mp]}）…", expanded=True) as status_box:
            def _cb(done: int, total: int, key: str, msg: str, ms: int) -> None:
                frac = min(1.0, max(0.0, done / max(1, total)))
                prog.progress(frac, text=f"已完成 {done}/{total}：第 {STAGE_INDEX[key]} 步 {STAGE_LABEL[key]}（{ms} ms）")
                st.write(f"• 第 {STAGE_INDEX[key]} 步 · {STAGE_LABEL[key]}（{ms} ms）— {msg}")

            payload = run_real_research(
                query,
                mp,
                effective_keys,
                ignore_early_stop=ignore_early_stop,
                target_margin=target_margin,
                profit_price=profit_price,
                profit_cost=profit_cost,
                profit_tier=profit_tier,
                storage_fee=storage_fee,
                freight_fee=freight_fee,
                duty_fee=duty_fee,
                other_fee=other_fee,
                sourcing_keyword=sourcing_keyword,
                trends_csv_data=trends_csv_data,
                refresh_amazon=bool(st.session_state.get("rs_force_refresh")),
                progress_cb=_cb,
            )
            total_ms = int((time.perf_counter() - t0) * 1000)
            status_box.update(label=f"真实采集完成（耗时 {total_ms} ms，已更新调研结果）", state="complete", expanded=False)
        prog.empty()
        return payload

    return _build_stage_payload(
        query,
        mp,
        scenario,
        effective_keys,
        ignore_early_stop,
        target_margin,
        sale_price=profit_price,
        purchase_cost=profit_cost,
        tier=profit_tier,
        storage_fee=storage_fee,
        freight_fee=freight_fee,
        duty_fee=duty_fee,
        other_fee=other_fee,
    )


def render_research() -> None:
    st.session_state.setdefault("research_query_input", "宠物饮水机")
    st.session_state.setdefault("research_scenario", "normal")
    st.session_state.setdefault("rs_mp", "US")
    st.session_state.setdefault("rs_selected_section", "summary")
    st.session_state.setdefault("rs_cache", {})
    st.session_state.setdefault("rs_history", [])
    st.session_state.setdefault("rs_force_refresh", False)
    st.session_state.setdefault("rs_ignore_stop_key", None)
    st.session_state.setdefault("rs_confirmed_price", float(DEMO_SALE_PRICE_USD))
    st.session_state.setdefault("rs_confirmed_cost", float(DEMO_PASSING_COST_USD))
    st.session_state.setdefault("rs_confirmed_tier", "大号标准件 (1~3 lb)")
    st.session_state.setdefault("rs_confirmed_storage", 0.50)
    st.session_state.setdefault("rs_confirmed_freight", 3.50)
    st.session_state.setdefault("rs_confirmed_duty", 1.00)
    st.session_state.setdefault("rs_confirmed_other", 0.00)
    st.session_state.setdefault("rs_target_margin", float(DEMO_TARGET_MARGIN_PCT))

    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    is_real = "真实" in mode or "在线" in mode
    mode_tag = "real" if is_real else "mock"

    render_page_header(
        "选品调研 Agent",
        "输入关键词后直接查看结论与核心利润指标；展开「体验场景与高级选项」可切换测试样例或自定义调研方向。",
        badges=[(mode, "success" if is_real else "info"), ("页面缓存最长 6 小时", "neutral")],
    )
    from linked_store import module_panel
    module_panel("research")

    if is_real:
        env = get_backend_env_status()
        b_repo = badge_html("原仓库已连接" if env["repo_exists"] else "原仓库缺失", "success" if env["repo_exists"] else "error")
        b_ds = badge_html("DeepSeek 配置就绪（本页未调用模型）" if (env["deepseek_dpapi_exists"] or env["deepseek_key_env"]) else "DeepSeek 未配置（未调用模型）", "info" if (env["deepseek_dpapi_exists"] or env["deepseek_key_env"]) else "warning")
        b_apify = badge_html("Apify DPAPI 已就绪（仅手动触发）" if (env["apify_dpapi_exists"] or env["apify_token_env"]) else "Apify 未配置", "neutral")
        b_cache = badge_html("共享缓存库已连接" if env["online_cache_exists"] else "缓存库待生成", "neutral")
        render_html(f'<div style="display:flex;flex-wrap:wrap;gap:0.4rem;margin:-0.35rem 0 0.5rem 0;">{b_repo}{b_ds}{b_apify}{b_cache}</div>')
        if not env["repo_exists"]:
            render_conclusion_banner("error", "后端路径不可用", "未找到后端源码目录 src/ecommerce_agent_platform", f"检查路径：{env['repo_root']}。")
            return

    prev_mode = st.session_state.get("rs_last_mode")
    if prev_mode != mode_tag:
        # 模式切换严格隔离：清空临时供应商选择、CNY 覆盖与 CSV 导入缓存，避免跨模式串用旧数据
        st.session_state["rs_selected_supplier"] = None
        st.session_state["rs_ignore_stop_key"] = None
        st.session_state["rs_trend_csv_state"] = None
        st.session_state.pop("rs_confirmed_cost_cny", None)
        if mode_tag == "real" and st.session_state["research_query_input"] == "宠物饮水机":
            st.session_state["research_query_input"] = "pet water fountain"
            st.session_state["research_scenario"] = "real"
            st.session_state["rs_selected_section"] = "summary"
        elif mode_tag == "mock" and st.session_state["research_query_input"] == "pet water fountain":
            st.session_state["research_query_input"] = "宠物饮水机"
            st.session_state["research_scenario"] = "normal"
            st.session_state["rs_confirmed_cost"] = float(DEMO_PASSING_COST_USD)
            st.session_state["rs_selected_section"] = "summary"
        st.session_state["rs_last_mode"] = mode_tag

    # ① 紧凑首屏查询区（场景按钮与高级参数默认收起，保证 1280×720 首屏直出结论与核心利润指标）
    with st.container(border=True):
        with st.form("rs_form", border=False):
            c1, c2, c3 = st.columns([3.4, 1.7, 1.3])
            query_in = c1.text_input(
                "关键词",
                value=st.session_state["research_query_input"],
                placeholder="如：宠物饮水机 / 算一下卖 $29.99 的利润 / FBA 是什么",
                label_visibility="collapsed",
            )
            mp_keys = list(MARKETPLACES.keys())
            cur_mp = st.session_state["rs_mp"]
            mp = c2.selectbox(
                "站点",
                mp_keys,
                index=mp_keys.index(cur_mp) if cur_mp in mp_keys else 0,
                format_func=lambda k: MARKETPLACES[k],
                label_visibility="collapsed",
            )
            submitted = c3.form_submit_button("开始分析", type="primary", width="stretch")

        with st.expander("体验场景、自定义方向与高级参数（默认收起）", expanded=False):
            ac1, ac2, ac3, ac4 = st.columns(4)
            target_margin = ac1.number_input("目标利润率 (%)", 1.0, 99.0, value=float(st.session_state["rs_target_margin"]), step=1.0, key="rs_tm_input")
            st.session_state["rs_target_margin"] = float(target_margin)
            sourcing_kw_in = ac2.text_input("1688 中文寻源词（选填）", value="", placeholder="如：宠物饮水机", key="rs_real_sourcing_kw")
            ac3.caption(f"当前确认售价：${st.session_state['rs_confirmed_price']:.2f}")
            ac4.caption(f"当前确认成本：${float(st.session_state['rs_confirmed_cost']):.2f}")

            st.caption("一键体验（切换意图与 FR-003 拦截场景）：")
            if is_real:
                presets = [
                    ("完整调研：pet water fountain", "pet water fountain", "real", float(DEMO_PASSING_COST_USD)),
                    ("单查利润：$29.99", "算一下卖 $29.99 的利润", "real", float(DEMO_PASSING_COST_USD)),
                    ("问答：FBA 是什么", "FBA 是什么？", "real", float(DEMO_PASSING_COST_USD)),
                    ("只查趋势：pet water fountain", "只查趋势：pet water fountain", "real", float(DEMO_PASSING_COST_USD)),
                    ("只查竞品：pet water fountain", "只查竞品：pet water fountain", "real", float(DEMO_PASSING_COST_USD)),
                ]
                p_row1 = st.columns(3)
                p_row2 = st.columns(3)
                pcols = list(p_row1) + list(p_row2[:2])
            else:
                presets = [
                    ("达标样例：成本 $7（9步完成）", "宠物饮水机", "normal", 7.0),
                    ("未达标样例：成本 $8（利润拦截）", "宠物饮水机", "below_target", 8.0),
                    ("亏损样例：成本 $20（亏损拦截）", "宠物饮水机", "loss", 20.0),
                    ("提前终止：趋势下行", "一次性塑料吸管", "trend_down", 7.0),
                    ("异常降级：抓取失败", "无线颈挂风扇", "degraded", 8.0),
                    ("单查利润：$29.99", "算一下卖 $29.99 的利润", "normal", 8.5),
                    ("问答：FBA 是什么", "FBA 是什么？", "normal", 7.0),
                ]
                p_row1 = st.columns(3)
                p_row2 = st.columns(4)
                pcols = list(p_row1) + list(p_row2)
            for col, (btn_label, pq, psc, pcost) in zip(pcols, presets):
                if col.button(btn_label, key=f"rs_pre_{btn_label}", width="stretch"):
                    st.session_state["research_query_input"] = pq
                    st.session_state["research_scenario"] = psc
                    st.session_state["rs_confirmed_price"] = float(DEMO_SALE_PRICE_USD)
                    st.session_state["rs_confirmed_cost"] = float(pcost)
                    st.session_state["rs_target_margin"] = 25.0
                    st.session_state["rs_selected_section"] = "summary"
                    st.session_state["rs_ignore_stop_key"] = None
                    st.session_state["rs_selected_supplier"] = None
                    st.session_state["rs_force_refresh"] = False
                    st.rerun()

            if is_real:
                st.divider()
                st.caption("可选：导入 Google Trends 官方周度 CSV（仅 US · 明确为导入非实时 · 不写缓存 · 热度非销量）")
                up_csv = st.file_uploader("上传 multiTimeline.csv", type=["csv"], key="rs_trends_csv_uploader")
                if up_csv is not None:
                    cur_kw_for_csv = (query_in.strip() or st.session_state["research_query_input"]).strip()
                    csv_res = load_trends_csv_bytes(up_csv.getvalue(), cur_kw_for_csv, marketplace=mp)
                    if csv_res["ok"]:
                        d_csv = csv_res["data"]
                        st.session_state["rs_trend_csv_state"] = {
                            "keyword": cur_kw_for_csv.lower(),
                            "mp": mp.upper(),
                            "filename": up_csv.name,
                            "content_digest": d_csv.get("content_digest") or csv_res.get("content_digest"),
                            "timeframe": d_csv.get("timeframe"),
                            "point_count": d_csv.get("point_count"),
                            "data": d_csv,
                        }
                        st.success(f"CSV 校验通过（{up_csv.name}）：{d_csv['point_count']} 周｜{d_csv['timeframe']}｜摘要 {d_csv.get('content_digest', '—')}｜方向 {d_csv['direction'] or '待核实'}（导入非实时，不代表销量）")
                    else:
                        st.session_state["rs_trend_csv_state"] = None
                        _invalidate_csv_cache_and_handoff(cur_kw_for_csv, mp, f"Google Trends CSV 校验失败（{csv_res['error']}），旧交接已自动失效")
                        st.error(f"CSV 校验失败：{csv_res['error']}")
                else:
                    if st.session_state.get("rs_trend_csv_state") is not None and st.button("清除已导入 CSV", key="rs_clear_csv_btn"):
                        prev_csv = st.session_state.get("rs_trend_csv_state") or {}
                        st.session_state["rs_trend_csv_state"] = None
                        _invalidate_csv_cache_and_handoff(
                            str(prev_csv.get("keyword") or query_in or st.session_state["research_query_input"]),
                            str(prev_csv.get("mp") or mp),
                            "已手动清除 Google Trends CSV，旧基于 CSV 的交接已自动失效",
                        )
                        st.rerun()

            stage_labels = [name for _, name in STAGES]
            if hasattr(st, "pills"):
                raw_dirs = st.pills(
                    "自定义调研方向（可选 · 不选默认执行全部 9 步）",
                    options=stage_labels,
                    selection_mode="multi",
                    key="rs_dir_pills",
                ) or []
            else:
                raw_dirs = st.multiselect(
                    "自定义调研方向（可选 · 不选默认执行全部 9 步）",
                    options=stage_labels,
                    key="rs_dir_pills",
                )
            effective_keys, dep_notes, _is_full = _resolve_dimensions(list(raw_dirs))
            for note in dep_notes:
                st.caption(f"ⓘ {note}")

    if submitted:
        new_q = query_in.strip() or ("pet water fountain" if is_real else "宠物饮水机")
        if new_q != st.session_state["research_query_input"] or mp != st.session_state["rs_mp"]:
            st.session_state["rs_selected_supplier"] = None
            st.session_state.pop("rs_confirmed_cost_cny", None)
            # 商品或站点变更时严格清除不匹配的 CSV 趋势缓存
            st.session_state["rs_trend_csv_state"] = None
        st.session_state["research_query_input"] = new_q
        st.session_state["rs_mp"] = mp
        st.session_state["research_scenario"] = "real" if is_real else st.session_state["research_scenario"]
        if not is_real and st.session_state["research_scenario"] not in SCENARIO_DEFAULT_COSTS:
            st.session_state["research_scenario"] = "normal"
        st.session_state["rs_selected_section"] = "summary"
        st.session_state["rs_ignore_stop_key"] = None

    active_q = st.session_state["research_query_input"]
    active_mp = st.session_state["rs_mp"]
    scenario = "real" if is_real else st.session_state["research_scenario"]
    target_margin = float(st.session_state["rs_target_margin"])
    intent_info = _classify_intent(active_q, is_real=is_real)
    intent = intent_info["intent"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    if is_real and not raw_dirs and intent == "full":
        mapped = _map_dimension_to_keys(intent_info.get("dimension"))
        if mapped:
            effective_keys = mapped
            st.caption(f"ⓘ 已由原仓库意图识别器（{intent_info['source']}）收窄至：{'、'.join(STAGE_LABEL[k] for k in mapped)}")

    search_kw = _extract_search_keyword(active_q) if is_real else active_q

    # 意图分流：单查利润（与正式九步调研分开）
    if intent == "profit":
        q_price = _extract_price_from_query(active_q, default_price=29.99)
        single_params = {
            "price": q_price,
            "cost": 8.50,
            "tier": st.session_state["rs_confirmed_tier"],
            "storage": st.session_state["rs_confirmed_storage"],
            "freight": st.session_state["rs_confirmed_freight"],
            "duty": st.session_state["rs_confirmed_duty"],
            "other": st.session_state["rs_confirmed_other"],
            "param_version": "",
        }
        with st.container(border=True):
            render_html(
                f'{badge_html("已识别意图：单工具利润测算（非九步调研）", "dark")} '
                f'<span style="font-size:0.8rem;color:#64748B;">未触发爬虫或全流程，直接使用统一利润引擎</span>'
            )
            st.markdown("<div style='height:0.5rem'></div>", unsafe_allow_html=True)
            _render_profit_calc(target_margin, confirmed_params=single_params, key_prefix="single_calc", allow_apply=False)
        render_agent_panel(
            "research",
            page_context={"data_source": "真实后端（仅手动触发采集）" if is_real else "本地演示样例"},
            examples=[
                "如果售价29.99美元，采购成本52元人民币，我能赚多少钱？",
                "什么是 FBA？",
                "帮我分析美国亚马逊的宠物饮水机值不值得做",
                "只查美国站 pet water fountain 的搜索趋势",
            ],
            key_prefix="agent_ui_research_profit",
        )
        return

    # 意图分流：通用问答（零采集、零工具调用）
    if intent == "qna":
        with st.container(border=True):
            render_html(
                f'{badge_html("已识别意图：通用选品问答（零工具调用）", "dark")} '
                f'<span style="font-size:0.8rem;color:#64748B;">未触发爬虫或 9 步流程</span>'
            )
            render_html(
                """
                <div style="font-size:0.88rem;line-height:1.7;color:#0F172A;margin-top:0.65rem;">
                  <p style="margin:0 0 0.6rem 0;"><b>FBA（Fulfillment by Amazon）</b>是亚马逊提供的仓储与配送服务：你先将货发至亚马逊海外仓，出单后由平台负责拣货、发货和基础客服。</p>
                  <p style="margin:0 0 0.35rem 0;">新手测算利润时最容易漏掉的 4 项费用：</p>
                  <ol style="margin:0;padding-left:1.3rem;">
                    <li><b>平台佣金</b>（多数类目默认约 15%，最低 $0.30）</li>
                    <li><b>FBA 配送费</b>（按尺寸与重量档位计费）</li>
                    <li><b>月度仓储费与头程运费</b></li>
                    <li><b>退货损耗与广告费</b></li>
                  </ol>
                </div>
                """
            )
            render_source_strip("通用知识回答（零工具调用）", "Medium", now_str)
        render_agent_panel(
            "research",
            page_context={"data_source": "真实后端（仅手动触发采集）" if is_real else "本地演示样例"},
            examples=[
                "帮我分析美国亚马逊的宠物饮水机值不值得做",
                "如果售价29.99美元，采购成本52元人民币，我能赚多少钱？",
                "什么是 FBA？",
                "只查美国站 pet water fountain 的搜索趋势",
            ],
            key_prefix="agent_ui_research_qna",
        )
        return

    # ② 确认参数快照与覆盖全部参数的缓存键（缓存命中绝不刷新原始采集时间）
    conf_p = float(st.session_state["rs_confirmed_price"])
    conf_c = st.session_state["rs_confirmed_cost"]
    conf_t = st.session_state["rs_confirmed_tier"]
    conf_st = float(st.session_state["rs_confirmed_storage"])
    conf_fr = float(st.session_state["rs_confirmed_freight"])
    conf_du = float(st.session_state["rs_confirmed_duty"])
    conf_ot = float(st.session_state["rs_confirmed_other"])

    preview_profit = compute_research_profit(
        sale_price=conf_p,
        purchase_cost=conf_c,
        tier=conf_t,
        storage_fee=conf_st,
        freight_fee=conf_fr,
        duty_fee=conf_du,
        other_fee=conf_ot,
        currency="USD",
        target_margin_pct=target_margin,
    )
    confirmed_params = {
        "price": conf_p,
        "cost": conf_c,
        "tier": conf_t,
        "storage": conf_st,
        "freight": conf_fr,
        "duty": conf_du,
        "other": conf_ot,
        "param_version": preview_profit["param_version"],
        "mode": mode_tag,
        "keyword": search_kw,
        "mp": active_mp,
    }

    ignore_key_tuple = (mode_tag, search_kw, active_mp, scenario, preview_profit["param_version"])
    ignore_stop = st.session_state.get("rs_ignore_stop_key") == ignore_key_tuple

    csv_state = st.session_state.get("rs_trend_csv_state")
    active_csv_data = None
    csv_tag = "no_csv"
    if (
        is_real
        and isinstance(csv_state, dict)
        and csv_state.get("keyword") == search_kw.strip().lower()
        and csv_state.get("mp") == active_mp.upper()
    ):
        active_csv_data = csv_state.get("data")
        csv_digest = csv_state.get("content_digest") or (active_csv_data or {}).get("content_digest") or "no_digest"
        csv_tf = csv_state.get("timeframe") or (active_csv_data or {}).get("timeframe") or "no_tf"
        csv_tag = f"csv:{csv_digest}:{csv_tf}:{(active_csv_data or {}).get('point_count')}"

    cache_key = (
        mode_tag,
        search_kw,
        active_mp,
        scenario,
        tuple(effective_keys),
        ignore_stop,
        preview_profit["param_version"],
        sourcing_kw_in.strip(),
        csv_tag,
        SCORING_RULE_VERSION,
    )
    cache_map: dict = st.session_state["rs_cache"]
    force_refresh = bool(st.session_state.get("rs_force_refresh", False))
    now_ts = time.time()
    cached_entry = None if force_refresh else cache_map.get(cache_key)
    cache_hit = False

    if is_real and cached_entry:
        prior = cached_entry["payload"]
        if "supplier_history" not in prior:
            cached_entry = None
        elif prior.get("suppliers"):
            try:
                collected = datetime.fromisoformat(prior["supplier_at"]).timestamp()
            except (ValueError, TypeError, KeyError):
                collected = 0
            if now_ts >= collected + 3600:
                cached_entry = None
                st.session_state["rs_selected_supplier"] = None

    if cached_entry and now_ts < cached_entry["expires_at"]:
        payload = cached_entry["payload"]
        expires_str = datetime.fromtimestamp(cached_entry["expires_at"]).strftime("%Y-%m-%d %H:%M")
        cache_hit = True
        register_research_outcome(st.session_state, payload)
    else:
        payload = _execute_with_progress(
            search_kw,
            active_mp,
            scenario,
            effective_keys,
            ignore_stop,
            target_margin,
            is_real=is_real,
            profit_price=conf_p,
            profit_cost=conf_c,
            profit_tier=conf_t,
            storage_fee=conf_st,
            freight_fee=conf_fr,
            duty_fee=conf_du,
            other_fee=conf_ot,
            sourcing_keyword=sourcing_kw_in.strip(),
            trends_csv_data=active_csv_data,
        )
        ttl = 3600 if is_real else CACHE_TTL_SECONDS
        if is_real and (any(s.get("error") for s in payload.get("sources_meta", []))
                        or payload.get("supplier_history")):
            ttl = 300
        expires_ts = now_ts + ttl
        cache_map[cache_key] = {"payload": payload, "expires_at": expires_ts}
        expires_str = datetime.fromtimestamp(expires_ts).strftime("%Y-%m-%d %H:%M")
        st.session_state["rs_force_refresh"] = False
        register_research_outcome(st.session_state, payload)
        prev_hist = list(st.session_state.get("rs_history", []))
        _push_history(active_q, active_mp, scenario, mode_tag=mode_tag)
        if prev_hist != st.session_state.get("rs_history", []):
            st.rerun()

    # 紧凑状态条（数据模式 / 缓存命中 / 原始采集时间 / 强制刷新）
    c_info, c_btn = st.columns([4.5, 1])
    with c_info:
        tag_cache = badge_html("命中缓存", "success") if cache_hit else badge_html("已更新", "neutral")
        render_html(
            f'<div style="display:flex;align-items:center;flex-wrap:wrap;gap:0.45rem;padding:0.05rem 0 0.35rem 0;">'
            f'{tag_cache}'
            f'<span style="font-size:0.75rem;color:#64748B;">关键词 <b>{esc(search_kw)}</b> · 原始采集 {esc(payload.get("collected_at") or payload["updated_at"])} · 缓存至 {esc(expires_str)}</span></div>'
        )
    if c_btn.button("强制刷新", key="rs_force_btn", width="stretch"):
        st.session_state["rs_force_refresh"] = True
        st.session_state["wb_model_cache"] = {}
        st.rerun()

    if is_real:
        valid_versions = {build_quote_version(s) for s in payload["suppliers"]}
        if (st.session_state.get("rs_selected_supplier") or {}).get("quote_version") not in valid_versions:
            st.session_state["rs_selected_supplier"] = None
        _render_online_sources(payload)
    else:
        st.caption("当前使用本地样例。获取 Amazon 美国站和 1688 数据，请在侧栏「分析数据来源」选择「教学 ERP / 在线」。")

    ds_for_agent = "Google Trends CSV 导入（非实时）" if active_csv_data else ("真实后端" if is_real else "本地演示样例")
    _sync_research_conv_ctx(keyword=search_kw, mp=active_mp, mode_tag=mode_tag, data_source=ds_for_agent, payload=payload)

    sel = st.session_state["rs_selected_section"]
    if sel == "summary" or sel not in STAGE_LABEL:
        _render_summary_view(payload, confirmed_params=confirmed_params, cache_key=cache_key, ignore_key_tuple=ignore_key_tuple)
    else:
        _render_single_stage(sel, payload, confirmed_params=confirmed_params, cache_key=cache_key)
        if sel == "market":
            demo = market_demo_text(payload)
            if demo:
                with st.container(border=True):
                    st.markdown(demo)
                    st.download_button("下载市场概览样例", demo.encode("utf-8-sig"),
                                       file_name="模拟市场概览.md", mime="text/markdown",
                                       key="market_demo_download")


    render_agent_panel(
        "research",
        page_context={
            "payload": payload,
            "trends_csv_data": active_csv_data,
            "data_source": ds_for_agent,
            "mode_tag": mode_tag,
        },
        examples=[
            "它的利润是多少？",
            "采购成本改成52元人民币",
            "这个商品最大的风险是什么？",
            "帮我生成最终报告",
            "怎么采购？",
            "和刚才的方案比较一下",
        ],
        key_prefix="agent_ui_research",
    )
