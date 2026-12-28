"""选品调研 Agent —— 页内二级目录 + 完整 9 步可交互演示页（shadcn-admin 风格）。"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from adapters.research_adapter import (
    calc_profit_real,
    classify_intent as adapter_classify_intent,
    fetch_1688_suppliers_manual,
    get_backend_env_status,
    run_real_research,
)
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

MARKETPLACES = {
    "US": "US 美国站",
    "UK": "UK 英国站",
    "DE": "DE 德国站",
    "JP": "JP 日本站",
    "CA": "CA 加拿大站",
}
FBA_FEES = {
    "小号标准件 (≤1 lb)": 3.40,
    "大号标准件 (1~3 lb)": 5.50,
    "大件超尺寸 (>3 lb)": 9.60,
}
REF_FX = Decimal("6.69")  # 1 USD = 6.69 CNY（参考假设汇率，非实时/非结算）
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

STATUS_ICON = {
    "done": "✓",
    "warn": "!",
    "stop": "■",
    "skip": "–",
    "unselected": "–",
}


def _classify_intent(text: str, is_real: bool = False, cached_keyword: str | None = None) -> dict:
    if is_real:
        return adapter_classify_intent(text, cached_keyword=cached_keyword)
    t = text.strip()
    if any(k in t for k in ("是什么", "怎么理解", "新手", "解释")) or t.endswith("?") or t.endswith("？"):
        return {"intent": "qna", "dimension": None, "source": "local_mock"}
    if any(k in t for k in ("利润", "多少钱", "赚多少")) and not any(k in t for k in ("完整", "调研", "报告")):
        return {"intent": "profit", "dimension": "profit", "source": "local_mock"}
    return {"intent": "full", "dimension": None, "source": "local_mock"}


def _extract_search_keyword(raw_text: str) -> str:
    """剥离「只查趋势：」等指令前缀，避免污染真实爬虫关键词。"""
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


def _fmt_val(value: object, fallback: str = "待核实") -> str:
    """将 None / NaN / 空串统一转为中文提示，避免前端出现 None 或 NaN。"""
    if value is None:
        return fallback
    if isinstance(value, float) and pd.isna(value):
        return fallback
    text = str(value).strip()
    if not text or text.lower() in {"none", "nan"}:
        return fallback
    return text


def _calc_profit(price: float, cost: float, tier: str, storage: float, freight: float, duty: float) -> dict[str, float]:
    referral = round(max(0.30, price * 0.15), 2) if price > 0 else 0.0
    fba = FBA_FEES[tier]
    total_fees = round(referral + fba + storage + freight + duty, 2)
    net = round(price - cost - total_fees, 2)
    margin = round(net / price * 100.0, 2) if price > 0 else 0.0
    return {"referral": referral, "fba": fba, "fees": total_fees, "net": net, "margin": margin}


def _resolve_dimensions(raw_selected: list[str]) -> tuple[list[str], list[str], bool]:
    """根据用户勾选的调研方向补齐前置依赖。

    返回：(有效步骤键列表, 提示消息列表, 是否为全路径模式)
    """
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


def _build_stage_payload(
    query: str,
    mp: str,
    scenario: str,
    effective_keys: list[str],
    ignore_early_stop: bool,
    target_margin: float,
) -> dict:
    """生成结构化 9 阶段演示数据（便于后续无缝对接真实采集与 ERP 接口）。"""
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M")
    effective_set = set(effective_keys)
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
                statuses[key] = "done"
                notes[key] = "本地 FBA 费用计算不依赖外网，仍可交互试算。"
                evidence_rows.append({"结论模块": label, "来源": "本地 FBA 表", "证据": "外部采集失败不影响本地佣金/FBA 测算", "置信度": "Medium", "更新时间": now_str})
            elif key == "score":
                statuses[key] = "warn"
                notes[key] = "缺少市场/趋势/竞品/货源真实证据，综合评分已降级为待核实，不强行打分。"
                evidence_rows.append({"结论模块": label, "来源": "评分规则", "证据": "核心输入缺失，拒绝输出确定推荐", "置信度": "Low", "更新时间": now_str})
            else:
                statuses[key] = "warn"
                notes[key] = "外部抓取超时，已返回空结构 / Low 置信度（未填入模拟数据冒充真实结果）。"
                evidence_rows.append({"结论模块": label, "来源": "外部采集（模拟超时）", "证据": "请求超时，返回空结构，不编造数据", "置信度": "Low", "更新时间": now_str})
        return {
            "query": query,
            "mp": mp,
            "scenario": scenario,
            "target_margin": target_margin,
            "updated_at": now_str,
            "effective_keys": effective_keys,
            "statuses": statuses,
            "notes": notes,
            "evidence_rows": evidence_rows,
            "stopped": False,
            "ignored_stop": False,
            "degraded": True,
            "trend_y": [],
            "competitors": [],
            "suppliers": [],
            "keywords": {"核心词": [], "长尾词": [], "低竞争词": []},
            "category_rows": [],
            "scores": [],
        }

    stopped_at_trend = scenario == "trend_down" and not ignore_early_stop
    trend_y = (
        [82, 79, 76, 74, 71, 68, 66, 63, 61, 59, 57, 55]
        if scenario == "trend_down"
        else [56, 52, 60, 66, 72, 80, 92, 86, 72, 64, 59, 66]
    )

    competitors = [
        {"排名": 1, "商品名称": "2.4L 超静音宠物饮水机", "品牌": "DemoPaws", "售价": "$29.99", "评分": "4.5", "评论数": "12,840", "Listing 质量分": 88},
        {"排名": 2, "商品名称": "3.2L 不锈钢猫饮水机", "品牌": "SteelPet", "售价": "$35.99", "评分": "4.6", "评论数": "8,230", "Listing 质量分": 91},
        {"排名": 3, "商品名称": "无线电池款 4L 饮水机", "品牌": "待核实", "售价": "$49.99", "评分": "待核实", "评论数": "待核实", "Listing 质量分": 64},
        {"排名": 4, "商品名称": "基础款自动狗喝水器", "品牌": "DemoPaws", "售价": "$25.99", "评分": "4.3", "评论数": "5,410", "Listing 质量分": 76},
        {"排名": 5, "商品名称": "入门款饮水机（含 4 片滤芯）", "品牌": "ValuePet", "售价": "$19.99", "评分": "4.1", "评论数": "3,120", "Listing 质量分": 72},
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
            {"关键词": "pet water fountain", "搜索量参考": "高（约 13.5 万/月）", "竞争度": "高", "建议 CPC (USD)": "1.45"},
            {"关键词": "cat water fountain", "搜索量参考": "高（约 11.2 万/月）", "竞争度": "高", "建议 CPC (USD)": "1.38"},
            {"关键词": "dog water fountain", "搜索量参考": "中（约 4.8 万/月）", "竞争度": "中", "建议 CPC (USD)": "1.12"},
        ],
        "长尾词": [
            {"关键词": "stainless steel cat water fountain", "搜索量参考": "中（约 2.6 万/月）", "竞争度": "低", "建议 CPC (USD)": "0.92"},
            {"关键词": "wireless pet water fountain battery", "搜索量参考": "中（约 1.9 万/月）", "竞争度": "低", "建议 CPC (USD)": "0.86"},
            {"关键词": "ultra quiet cat fountain pump", "搜索量参考": "低（约 6,400/月）", "竞争度": "低", "建议 CPC (USD)": "0.74"},
        ],
        "低竞争词": [
            {"关键词": "stainless steel cordless cat water fountain", "搜索量参考": "低（约 3,200/月）", "竞争度": "低", "建议 CPC (USD)": "0.68"},
            {"关键词": "easy clean ceramic pet water fountain", "搜索量参考": "低（约 2,800/月）", "竞争度": "低", "建议 CPC (USD)": "0.62"},
            {"关键词": "automatic cat water fountain replacement filters", "搜索量参考": "低（约 4,100/月）", "竞争度": "低", "建议 CPC (USD)": "0.59"},
        ],
    }

    # 按最低价格升序排列
    suppliers = sorted(
        [
            {
                "name": "义乌洁宠电器工厂",
                "platform": "1688",
                "tags": ["自有工厂", "支持一件代发"],
                "price_min": Decimal("68.00"),
                "price_max": Decimal("85.00"),
                "moq": 300,
                "unit": "台",
                "shop_score": "4.6 / 5.0",
                "dispatch": "48 小时内",
                "lead_time": "待核实",
            },
            {
                "name": "宁波美艾斯宠物用品有限公司",
                "platform": "1688",
                "tags": ["自有工厂", "深度验厂", "诚信通 12 年"],
                "price_min": Decimal("99.00"),
                "price_max": Decimal("120.00"),
                "moq": 200,
                "unit": "个",
                "shop_score": "4.8 / 5.0",
                "dispatch": "72 小时内",
                "lead_time": "待核实",
            },
            {
                "name": "东莞静水科技实业",
                "platform": "1688",
                "tags": ["深度验厂", "支持跨境"],
                "price_min": Decimal("112.00"),
                "price_max": Decimal("135.00"),
                "moq": 100,
                "unit": "台",
                "shop_score": "4.9 / 5.0",
                "dispatch": "72 小时内",
                "lead_time": "待核实",
            },
        ],
        key=lambda x: x["price_min"],
    )

    scores = [
        {"label": "市场需求", "weight": "30%", "score": 80},
        {"label": "热度趋势", "weight": "15%", "score": 32 if scenario == "trend_down" else 70},
        {"label": "竞争格局", "weight": "25%", "score": 65},
        {"label": "盈利空间", "weight": "20%", "score": 75},
        {"label": "供应链", "weight": "10%", "score": 70},
    ]

    default_status = {
        "market": "done",
        "trend": "stop" if scenario == "trend_down" else "done",
        "category": "warn",
        "competitor": "done",
        "review": "done",
        "keyword": "warn",
        "profit": "warn",
        "supplier": "warn",
        "score": "warn" if scenario == "trend_down" else "done",
    }
    stage_evidence = {
        "market": ("Amazon 搜索页（样例）", "前 5 款价格带 19.99–49.99 USD，中位价 29.99 USD；1 款缺品牌", "Medium"),
        "trend": ("Google Trends（样例）", "下行 -21.4%（触发规则 9.1.1）" if scenario == "trend_down" else "平稳（+3.23%），峰值 7 月，缺去年同比", "Medium"),
        "category": ("类目树映射（样例）", "Fountains (2975263011)，BSR 基准与规模为估算值", "Low"),
        "competitor": ("Amazon 搜索页（样例）", "Top 5 竞品已对齐，第 3 款缺评分与评论数（已标待核实）", "Medium"),
        "review": ("竞品评论样本（样例）", "高频好评：静音/大容量；高频差评：滤芯贵/难拆洗/漏水", "High"),
        "keyword": ("词根扩展规则（样例）", "按词长启发式估算竞争度（≥5 词标低竞争），非广告后台实值", "Low"),
        "profit": ("本地 FBA 费用表", f"售价 30 − 费用 15 − 成本 8 = 净利 $7.00（23.33%），略低于目标 {target_margin:.0f}%", "Medium"),
        "supplier": ("1688 货源线索（样例）", "3 家升序排列，最低 ¥68/MOQ 300；大货采购总交期待核实", "Medium"),
        "score": ("五维加权评分模型", "权重 30/15/25/20/10，总分 72.75（B 级 · 谨慎推进）", "Medium"),
    }

    for idx, (key, label) in enumerate(STAGES, start=1):
        if key not in effective_set:
            statuses[key] = "unselected"
            notes[key] = "未勾选本调研方向；如需查看，请在上方「自定义调研方向」中勾选。"
            evidence_rows.append({"结论模块": label, "来源": "—", "证据": "未选择该调研方向", "置信度": "Low", "更新时间": now_str})
        elif stopped_at_trend and idx >= 3:
            statuses[key] = "skip"
            notes[key] = "第 2 步趋势下行触发规则 9.1.1 提前终止，本步未执行。"
            evidence_rows.append({"结论模块": label, "来源": "流程规则 9.1.1", "证据": "因趋势下行提前终止而跳过", "置信度": "Low", "更新时间": now_str})
        else:
            statuses[key] = default_status[key]
            notes[key] = ""
            src, ev, conf = stage_evidence[key]
            evidence_rows.append({"结论模块": label, "来源": src, "证据": ev, "置信度": conf, "更新时间": now_str})

    return {
        "query": query,
        "mp": mp,
        "scenario": scenario,
        "target_margin": target_margin,
        "updated_at": now_str,
        "effective_keys": effective_keys,
        "statuses": statuses,
        "notes": notes,
        "evidence_rows": evidence_rows,
        "stopped": stopped_at_trend,
        "ignored_stop": bool(scenario == "trend_down" and ignore_early_stop),
        "degraded": False,
        "trend_y": trend_y,
        "competitors": competitors,
        "suppliers": suppliers,
        "keywords": keywords,
        "category_rows": category_rows,
        "scores": scores,
    }


def _render_profit_calc(
    target_margin: float,
    default_price: float = 30.0,
    default_cost: float = 8.0,
    key_prefix: str = "calc",
    *,
    default_tier: str = "大号标准件 (1~3 lb)",
    use_real_calc: bool = False,
) -> dict:
    tier_keys = list(FBA_FEES.keys())
    tier_idx = tier_keys.index(default_tier) if default_tier in tier_keys else 1
    k1, k2, k3 = st.columns(3)
    price = k1.number_input("售价 (USD)", 0.0, value=float(default_price), step=0.5, key=f"{key_prefix}_price")
    cost = k2.number_input("采购成本 (USD)", 0.0, value=float(default_cost), step=0.5, key=f"{key_prefix}_cost")
    tier = k3.selectbox("FBA 尺寸档位", tier_keys, index=tier_idx, key=f"{key_prefix}_tier")
    if use_real_calc:
        res = calc_profit_real(price, cost, tier, 0.50, 3.50, 1.00, target_margin=target_margin)
        net_val = res["net"]
        margin_val = res["margin"]
        max_cost_target = res["max_purchase_price"]
    else:
        res = _calc_profit(price, cost, tier, 0.50, 3.50, 1.00)
        net_val = res["net"]
        margin_val = res["margin"]
        max_cost_target = round(max(0.0, price * (1 - target_margin / 100.0) - res["fees"]), 2)
    passed = margin_val is not None and margin_val >= target_margin
    tone = "success" if passed else ("warning" if (margin_val is not None and margin_val > 0) else "error")
    net_str = f"${net_val:.2f}" if net_val is not None else "待核实"
    margin_str = f"{margin_val:.2f}%" if margin_val is not None else "待核实"
    max_str = f"${max_cost_target:.2f}" if max_cost_target is not None else "待核实"
    max_sub = (
        f"折合 ¥{max_cost_target * float(REF_FX):.2f}（按 {REF_FX}）"
        if max_cost_target is not None
        else "参数不足，无法反推"
    )
    render_kpi_grid(
        [
            {"label": "总费用（含佣金 15%）", "value": f"${res['fees']:.2f}", "sub": f"佣金 ${res['referral']:.2f} + FBA ${res['fba']:.2f}"},
            {"label": "单件净利润", "value": net_str, "sub": f"售价 ${price:.2f} − 成本 ${cost:.2f} − 费用 ${res['fees']:.2f}", "tone": tone},
            {"label": "净利润率", "value": margin_str, "sub": f"目标线 {target_margin:.0f}%", "tone": tone},
            {"label": f"过 {target_margin:.0f}% 线最高采购价", "value": max_str, "sub": max_sub},
        ],
        cols=4,
    )
    return res


def _build_markdown_report(payload: dict) -> str:
    is_real = payload.get("mode") == "real"
    scenario_txt = (
        "真实后端（在线采集）"
        if is_real
        else ("趋势下行提前终止" if payload["stopped"] else ("异常降级" if payload["degraded"] else "正常调研（演示样例）"))
    )
    lines = [
        f"# 选品调研报告：{payload['query']}（{MARKETPLACES[payload['mp']]}）",
        "",
        f"- 生成时间：{payload['updated_at']}",
        f"- 目标利润线：{payload['target_margin']:.0f}%",
        f"- 数据模式：{scenario_txt}",
        "",
        "## 一、利润测算明细（基准假设）",
    ]
    pr = payload.get("profit_real") if is_real else None
    if pr:
        for ln in pr.get("summary_lines", []):
            lines.append(f"- {ln}")
    elif is_real:
        lines.append("- 未执行利润测算或参数不足，待核实。")
    else:
        lines += [
            "- 售价：30.00 USD",
            "- 采购成本：8.00 USD",
            "- 平台佣金（15%）：4.50 USD",
            "- FBA 配送费（大号标准件）：5.50 USD",
            "- 仓储 + 头程 + 关税假设：0.50 + 3.50 + 1.00 = 5.00 USD",
            "- 总费用：15.00 USD",
            "- 单件净利润：7.00 USD（利润率 23.33%）",
        ]
    lines += [
        "",
        "## 二、九阶段证据表",
        "",
        "| 结论模块 | 来源 | 证据 | 置信度 | 更新时间 |",
        "|---|---|---|---|---|",
    ]
    for r in payload["evidence_rows"]:
        lines.append(f"| {r['结论模块']} | {r['来源']} | {r['证据']} | {r['置信度']} | {r['更新时间']} |")
    lines += [
        "",
        "## 三、1688 货源线索（按起订价升序）",
        "",
    ]
    if payload["suppliers"]:
        for s in payload["suppliers"]:
            cur = _fmt_val(s.get("currency"), "待核实" if is_real else "CNY")
            pmin = s.get("price_min")
            pmax = s.get("price_max")
            moq = s.get("moq")
            if pmin is None:
                p_txt = "价格待核实"
                total_txt = "待核实"
            else:
                p_txt = f"{pmin:.2f}–{pmax:.2f} {cur}" if pmax is not None and pmax != pmin else f"{pmin:.2f} {cur}"
                if moq is not None and cur == "CNY" and not s.get("currency_conflict"):
                    total_cny = (pmin * Decimal(moq)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    total_txt = f"{total_cny:.2f} CNY"
                else:
                    total_txt = "待核实"
            lines.append(
                f"- {_fmt_val(s.get('name'))}（{s['platform']}）：{p_txt}，"
                f"MOQ {_fmt_val(moq)} {_fmt_val(s.get('unit'), '件')}，承诺发货 {_fmt_val(s.get('dispatch'))}，"
                f"大货总交期 {_fmt_val(s.get('lead_time'))}，首批起订货款（不含运税）{total_txt}"
            )
    else:
        lines.append("- 暂无货源数据（未执行、缓存未命中或降级为空结构）。")
    return "\n".join(lines) + "\n"


def _render_trend_chart(trend_y: list, is_down: bool, x_labels: list[str] | None = None) -> None:
    if not trend_y:
        render_state_card("暂无趋势曲线数据", "当前未获取到有效趋势序列，未填入模拟曲线。")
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
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})


def _render_competitor_table(rows: list[dict]) -> None:
    if not rows:
        render_state_card("暂无竞品样本", "当前未获取到有效竞品列表，未填入模拟商品。")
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
        use_container_width=True,
        hide_index=True,
        column_config=col_cfg or None,
    )


def _render_supplier_cards(
    suppliers: list[dict],
    convert_usd: bool,
    key_prefix: str,
    *,
    is_real: bool = False,
    sourcing_kw: str = "",
    supplier_msg: str = "",
    supplier_error_code: str | None = None,
    cache_key: tuple | None = None,
) -> None:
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
                        sorted_sups = sorted(
                            mres["suppliers"],
                            key=lambda x: (x["price_min"] is None, x["price_min"] or Decimal("0")),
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
            render_state_card("暂无 1688 供应商线索", "当前处于异常降级或未执行状态，未填入模拟供应商。")
        return
    use_fx = st.toggle("按 6.69 参考汇率换算 USD", value=convert_usd, key=f"{key_prefix}_fx_toggle")
    if use_fx:
        st.caption("参考假设汇率 1 USD = 6.69 CNY（非实时 / 非结算汇率，仅供选品比价）")
    for s in suppliers:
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
        fx_line = ""
        if not cur_conflict and cur == "CNY" and pmin is not None:
            if moq is not None:
                total_cny = (pmin * Decimal(moq)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                total_txt = f"¥{total_cny:,.2f}"
            if use_fx:
                low_usd = (pmin / REF_FX).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if pmax is not None and pmax != pmin:
                    high_usd = (pmax / REF_FX).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    fx_val = f"${low_usd:.2f}–${high_usd:.2f} USD"
                else:
                    fx_val = f"${low_usd:.2f} USD"
                fx_line = f'<span>折合单件成本：<b style="color:#1D4ED8;">{fx_val}</b>（参考汇率 6.69）</span>'
        url_line = (
            f'<span><a href="{esc(s["product_url"])}" target="_blank" style="color:#2563EB;text-decoration:none;">查看 1688 原链接 ↗</a></span>'
            if s.get("product_url")
            else ""
        )
        cur_head = f"价格区间 ({esc(cur)})" if cur else "价格区间（币种待核实）"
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
                <div><div style="color:#64748B;font-size:0.72rem;">店铺评分</div><b>{esc(_fmt_val(s.get("shop_score")))}</b></div>
                <div><div style="color:#64748B;font-size:0.72rem;">承诺发货</div><b>{esc(_fmt_val(s.get("dispatch")))}</b></div>
              </div>
              <div class="sa-sup-foot">
                <span>大货采购总交期：<b style="color:#B45309;">{esc(_fmt_val(s.get("lead_time")))}</b>（不可用承诺发货替代）</span>
                <span>首批起订货款（仅货款，不含运税）：<b class="tabular-nums">{esc(total_txt)}</b></span>
                {fx_line}
                {url_line}
              </div>
            </div>
            """
        )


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
        leaf_node = _fmt_val(payload["category_rows"][-1].get("节点 ID")) if payload.get("category_rows") else "待核实"
        bsr_val = _fmt_val(cm.get("bsr_text"))
        render_kpi_grid(
            [
                {"label": "样本商品实测 BSR", "value": bsr_val, "sub": f"取自 Top 1 商品 {top_asin} · 叶节点 {leaf_node}"},
                {"label": "类目规模估计", "value": "待核实", "sub": "Amazon 公开页面不披露月度类目销量"},
            ],
            cols=2,
        )
        if payload.get("category_rows"):
            st.dataframe(pd.DataFrame(payload["category_rows"]), use_container_width=True, hide_index=True)
        render_source_strip(f"Amazon 详情页（{top_asin}）", "Medium", payload["updated_at"])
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
            {"label": "BSR 基准线", "value": "#350–#1,800", "sub": "类目节点 2975263011（演示参考）"},
            {"label": "类目规模估计", "value": "约 4.2 万件/月", "sub": "基于样本外推估算，非平台官宣"},
        ],
        cols=2,
    )
    st.dataframe(pd.DataFrame(payload["category_rows"]), use_container_width=True, hide_index=True)
    render_source_strip("类目树映射（样例）", "Low", payload["updated_at"])


def _render_keyword_stage(payload: dict) -> None:
    t1, t2, t3 = st.tabs(["核心词", "长尾词", "低竞争词"])
    for tab, name in ((t1, "核心词"), (t2, "长尾词"), (t3, "低竞争词")):
        with tab:
            st.dataframe(pd.DataFrame(payload["keywords"][name]), use_container_width=True, hide_index=True)
    st.caption("竞争度按词长启发式估算（词长 ≥5 低竞争），非真实广告后台数据。")
    render_source_strip("词根扩展规则（样例）", "Low", payload["updated_at"])


def _render_single_stage(
    key: str,
    payload: dict,
    *,
    profit_defaults: tuple[float, float, str] = (30.0, 8.0, "大号标准件 (1~3 lb)"),
    cache_key: tuple | None = None,
) -> None:
    is_real = payload.get("mode") == "real"
    label = STAGE_LABEL[key]
    idx = STAGE_INDEX[key]
    st_code = payload["statuses"][key]
    ms_note = f"（耗时 {payload['elapsed_ms'][key]} ms）" if is_real and key in payload.get("elapsed_ms", {}) else ""
    with st.container(border=True):
        render_section_header(f"第 {idx} 步 · {label}{ms_note}")
        if st_code in {"unselected", "skip"}:
            render_state_card(
                "未选择该调研方向" if st_code == "unselected" else "本步已跳过（未执行）",
                payload["notes"][key] or "当前未执行该阶段。",
            )
            render_source_strip("流程控制", "Low", payload["updated_at"])
            return
        if payload["degraded"] and not is_real and key != "profit":
            render_state_card(
                "外部抓取失败，已降级为空结构",
                payload["notes"][key] or "外部数据源超时，未填入模拟数据冒充真实结果。",
            )
            render_source_strip("外部采集（超时降级）", "Low", payload["updated_at"])
            return

        if key == "market":
            if is_real:
                ms = payload.get("market_stats") or {}
                if not ms or ms.get("sample_size") is None:
                    render_state_card("市场概览降级 / 暂无真实样本", payload["notes"].get("market") or "Amazon 搜索未返回有效商品。")
                    render_source_strip("Amazon 搜索（真实）", "Low", payload["updated_at"])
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
                    elif payload["notes"].get("market"):
                        st.caption(payload["notes"]["market"])
                    render_source_strip("Amazon 搜索（真实）", "Medium", payload["updated_at"])
            else:
                render_kpi_grid(
                    [
                        {"label": "搜索样本量", "value": "5 款", "sub": "非完整市场容量"},
                        {"label": "价格带 (USD)", "value": "19.99–49.99", "sub": "中位价 29.99 USD"},
                        {"label": "已知品牌集中度", "value": "50.00%", "sub": "1 款品牌待核实"},
                        {"label": "平均评分", "value": "4.38", "sub": "仅按已知样本统计"},
                    ],
                    cols=4,
                )
                _render_competitor_table(payload["competitors"][:3])
                render_source_strip("Amazon 搜索页（样例）", "Medium", payload["updated_at"])
        elif key == "trend":
            is_down = (payload.get("trend_direction") == "下行") if is_real else (payload["scenario"] == "trend_down")
            if is_real and not payload["trend_y"]:
                render_state_card("趋势分析已降级（Low 置信度）", payload["notes"].get("trend") or "Google Trends 未返回趋势序列。")
                render_source_strip("Google Trends（真实）", "Low", payload["updated_at"])
            else:
                if is_down:
                    render_conclusion_banner(
                        "error",
                        "触发规则 9.1.1",
                        f"{payload['query']} 近 12 个月热度持续下行" + ("" if is_real else "（-21.4%）"),
                        "已检测到下行趋势；默认在第 2 步提前终止并跳过后续调研步骤。",
                        right_note="规则 9.1.1",
                    )
                _render_trend_chart(payload["trend_y"], is_down, payload.get("trend_labels"))
                st.caption("注：指数为相对搜索热度（0–100），不等同真实销量；如缺去年同期则同比待核实。")
                render_source_strip("Google Trends（真实）" if is_real else "Google Trends（样例）", "Medium", payload["updated_at"])
        elif key == "category":
            if is_real and not payload.get("category_rows") and not (payload.get("category_meta") or {}).get("ok"):
                render_state_card("类目穿透待核实", payload["notes"].get("category") or "当前未能从商品详情页提取真实类目树与 BSR。")
                render_source_strip("Amazon 详情页（类目树）", "Low", payload["updated_at"])
            else:
                _render_category_stage(payload)
        elif key == "competitor":
            if is_real and not payload["competitors"]:
                render_state_card("竞品分析已降级 / 无样本", payload["notes"].get("competitor") or "Amazon 搜索未返回真实竞品。")
                render_source_strip("Amazon 搜索（真实）", "Low", payload["updated_at"])
            else:
                st.caption("按搜索排名展示，不代表真实销量；缺失字段统一显示「待核实」。")
                _render_competitor_table(payload["competitors"])
                render_source_strip("Amazon 搜索（真实）" if is_real else "Amazon 搜索页（样例）", "Medium", payload["updated_at"])
        elif key == "review":
            if is_real:
                render_state_card("评论洞察待核实（真实接口缺项）", payload["notes"].get("review") or "在线搜索不含评论正文，不编造痛点结论。")
                render_source_strip("真实接口缺项", "Low", payload["updated_at"])
            else:
                st.success("高频好评：水泵声音小（夜间安静）、2.4L–3.2L 大容量少加水")
                st.error("高频差评（打样重点）：滤芯替换装偏贵、水泵难拆洗、偶发渗漏")
                st.info("产品改进建议：优先索取可快拆静音水泵样品，并在详情页透明标注滤芯替换价。")
                render_source_strip("竞品评论样本（样例）", "High", payload["updated_at"])
        elif key == "keyword":
            if is_real:
                st.info(payload["notes"].get("keyword") or f"仅记录核心词「{payload['query']}」，搜索量与 CPC 待核实。")
                st.dataframe(pd.DataFrame(payload["keywords"]["核心词"]), use_container_width=True, hide_index=True)
                render_source_strip("真实接口缺项", "Low", payload["updated_at"])
            else:
                _render_keyword_stage(payload)
        elif key == "profit":
            st.caption("直接修改售价、采购成本或尺寸档位实时重算" + ("（调用原仓库 calculate_profit）。" if is_real else "。"))
            _render_profit_calc(
                payload["target_margin"],
                default_price=profit_defaults[0],
                default_cost=profit_defaults[1],
                default_tier=profit_defaults[2],
                key_prefix="stage_calc",
                use_real_calc=is_real,
            )
            render_source_strip("原仓库 calculate_profit（可调假设）" if is_real else "本地 FBA 费用表", "Medium", payload["updated_at"])
        elif key == "supplier":
            st.caption("按最低采购价升序排列；均为未审核线索，不可直接转为采购单。")
            _render_supplier_cards(
                payload["suppliers"],
                convert_usd=False,
                key_prefix="stage_sup",
                is_real=is_real,
                sourcing_kw=payload.get("sourcing_keyword") or payload["query"],
                supplier_msg=payload.get("supplier_msg", ""),
                supplier_error_code=payload.get("supplier_error_code"),
                cache_key=cache_key,
            )
            sup_src = "Apify 1688（真实缓存）" if (is_real and payload["suppliers"]) else ("Apify 1688（仅读缓存）" if is_real else "1688 货源线索（样例）")
            render_source_strip(sup_src, "Medium" if payload["suppliers"] else "Low", payload["updated_at"])
        elif key == "score":
            if is_real and not payload["scores"]:
                sr = payload.get("score_result") or {}
                miss_txt = "；".join(sr.get("missing") or []) or payload["notes"].get("score") or "缺少五维完整真实证据。"
                render_state_card("综合评分待核实（不强行打分）", miss_txt)
                render_source_strip("原仓库 score_dimensions", "Low", payload["updated_at"])
            else:
                render_score_bars(payload["scores"])
                render_source_strip("五维加权评分模型", "Medium", payload["updated_at"])


def _render_summary_view(
    payload: dict,
    *,
    profit_defaults: tuple[float, float, str] = (30.0, 8.0, "大号标准件 (1~3 lb)"),
    cache_key: tuple | None = None,
    ignore_key_tuple: tuple | None = None,
) -> None:
    is_real = payload.get("mode") == "real"
    if payload["degraded"] and not is_real:
        render_conclusion_banner(
            "error",
            "异常降级 · 部分模块空结果",
            f"「{payload['query']}」外部采集超时，已按安全策略降级展示",
            "外部数据源未响应时不会填入模拟数据冒充真实结果。你仍可使用下方本地 FBA 利润计算器，或稍后点击「强制刷新」重试。",
            right_note="Low 置信度",
        )
        with st.container(border=True):
            render_section_header("可继续使用的本地工具 · FBA 利润计算器", "离线可用，不依赖外部抓取。")
            _render_profit_calc(payload["target_margin"], default_price=30.0, default_cost=8.0, key_prefix="deg_calc")
        render_evidence_table(payload["evidence_rows"])
        return

    if payload["stopped"]:
        stop_title = (
            f"「{payload['query']}」触发提前终止：{payload.get('stop_reason', '未达阈值')}"
            if is_real
            else f"{payload['query']} 搜索热度持续下行（-21.4%），建议放弃或换品"
        )
        stop_desc = (
            "依据规则 9.1.1 或目标利润率下限，系统已自动跳过后续调研步骤；如需继续查看已采集数据或计算器，可点击下方按钮。"
            if is_real
            else "依据规则 9.1.1：趋势方向为 down 时，系统在第 2 步提前终止并跳过后续调研步骤，节省调研时间。"
        )
        render_conclusion_banner("error", "触发规则提前终止", stop_title, stop_desc, right_note="规则 9.1.1")
        if st.button("仍要忽略提醒，继续查看后续步骤", type="secondary"):
            st.session_state["rs_ignore_stop_key"] = ignore_key_tuple or (payload["query"], payload["mp"], payload["scenario"])
            st.rerun()
        if payload["trend_y"]:
            with st.container(border=True):
                render_section_header("第 2 步 · 趋势下滑曲线")
                _render_trend_chart(payload["trend_y"], True, payload.get("trend_labels"))
                render_source_strip("Google Trends（真实）" if is_real else "Google Trends（样例）", "Medium", payload["updated_at"])
        render_evidence_table(payload["evidence_rows"])
        return

    if is_real:
        ms = payload.get("market_stats") or {}
        pr = payload.get("profit_real") or {}
        warn_cnt = sum(1 for v in payload["statuses"].values() if v == "warn")
        done_cnt = sum(1 for v in payload["statuses"].values() if v == "done")
        total_ms = sum(payload.get("elapsed_ms", {}).values())
        if payload["degraded"]:
            b_lv, b_tag = "error", f"真实采集 · 外部源降级（完成 {done_cnt} / 待核实 {warn_cnt}）"
            b_title = f"「{payload['query']}」外部采集均未返回有效数据，未填入模拟结果"
        elif warn_cnt > 0:
            b_lv, b_tag = "warning", f"真实采集 · 部分待核实（完成 {done_cnt} / 待核实 {warn_cnt}）"
            b_title = f"「{payload['query']}」（{payload['mp']} 站）已完成只读采集，缺项已如实标注「待核实」"
        else:
            b_lv, b_tag = "success", f"真实采集完成（{done_cnt} 项成功）"
            b_title = f"「{payload['query']}」（{payload['mp']} 站）已完成全部只读步骤"
        render_conclusion_banner(
            b_lv,
            b_tag,
            b_title,
            f"总耗时 {total_ms} ms；1688 默认仅读取未过期缓存（未自动消耗 Apify 额度）。点击左侧目录可逐项查看每步状态与失败原因。",
            right_note=f"目标利润线 {payload['target_margin']:.0f}%",
        )
        pmin, pmax = ms.get("price_min"), ms.get("price_max")
        band = f"{pmin}–{pmax}" if pmin is not None and pmax is not None else "待核实"
        sample_str = f"样本 {ms['sample_size']} 款" if ms.get("sample_size") is not None else "无有效样本"
        tr_dir = payload.get("trend_direction")
        tr_val = tr_dir if tr_dir else "待核实"
        tr_tone = "error" if tr_dir == "下行" else ("success" if tr_dir in {"上升", "平稳"} else "warning")
        net_val = pr.get("net")
        mar_val = pr.get("margin")
        max_buy = pr.get("max_purchase_price")
        pr_tone = "success" if (mar_val is not None and mar_val >= payload["target_margin"]) else ("warning" if net_val is not None else "default")
        render_kpi_grid(
            [
                {"label": f"市场价格带（{sample_str}）", "value": band, "unit": "USD" if band != "待核实" else "", "sub": f"中位价 {_fmt_val(ms.get('price_median'))}"},
                {"label": "热度趋势（非销量）", "value": tr_val, "sub": _fmt_val(payload.get("trend_growth"), "Google Trends"), "tone": tr_tone},
                {"label": "单件预计净利（假设）", "value": f"${net_val:.2f}" if net_val is not None else "待核实", "unit": f"({mar_val:.2f}%)" if mar_val is not None else "", "sub": f"目标线 {payload['target_margin']:.0f}%", "tone": pr_tone},
                {"label": "最高可接受采购价", "value": f"${max_buy:.2f}" if max_buy is not None else "待核实", "unit": "USD" if max_buy is not None else "", "sub": "基于 calculate_profit 精确反推"},
            ],
            cols=4,
        )
        lcol, rcol = st.columns(2)
        with lcol, st.container(border=True):
            render_section_header("一、需求趋势（Google Trends 真实接口）", "相对搜索热度（0–100，不等同真实销量）。")
            if payload["trend_y"]:
                _render_trend_chart(payload["trend_y"], tr_dir == "下行", payload.get("trend_labels"))
                render_source_strip("Google Trends（真实）", "Medium", payload["updated_at"])
            else:
                render_state_card("趋势序列待核实", payload["notes"].get("trend") or "未获取到 Google Trends 数据。")
                render_source_strip("Google Trends（真实）", "Low", payload["updated_at"])
        with rcol, st.container(border=True):
            render_section_header("二、评论洞察（真实缺项说明）", "不编造买家好评/差评。")
            render_state_card("评论正文暂不可用", payload["notes"].get("review") or "当前搜索接口不含买家评论正文，痛点待人工核实。")
            render_source_strip("真实接口缺项", "Low", payload["updated_at"])

        with st.container(border=True):
            render_section_header("三、竞品对标表（Amazon 真实搜索）", "缺字段统一显示「待核实」，不出现 None / NaN。")
            _render_competitor_table(payload["competitors"][:5])
            render_source_strip("Amazon 搜索（真实）", "Medium" if payload["competitors"] else "Low", payload["updated_at"])

        with st.container(border=True):
            render_section_header("四、可互动 FBA 利润计算器（原仓库 calculate_profit）", "直接修改售价、采购成本或尺寸档位实时重算。")
            _render_profit_calc(
                payload["target_margin"],
                default_price=profit_defaults[0],
                default_cost=profit_defaults[1],
                default_tier=profit_defaults[2],
                key_prefix="sum_calc",
                use_real_calc=True,
            )

        with st.container(border=True):
            render_section_header("五、1688 供应商寻源（默认仅读未过期缓存）", "如需实时查询 Apify，请手动点击卡片内按钮。")
            _render_supplier_cards(
                payload["suppliers"],
                convert_usd=False,
                key_prefix="sum_sup",
                is_real=True,
                sourcing_kw=payload.get("sourcing_keyword") or payload["query"],
                supplier_msg=payload.get("supplier_msg", ""),
                supplier_error_code=payload.get("supplier_error_code"),
                cache_key=cache_key,
            )

        with st.container(border=True):
            render_section_header("六、五维综合评分（原仓库 score_dimensions）", "证据不足时保持待核实，不强行补零打分。")
            sr = payload.get("score_result") or {}
            render_state_card("综合评分待核实", "；".join(sr.get("missing") or []) or payload["notes"].get("score") or "缺少五维完整真实证据。")
    else:
        total_score = "67.05" if payload["ignored_stop"] else "72.75"
        grade_txt = f"C 级 · {total_score} 分 · 已忽略下行提醒" if payload["ignored_stop"] else f"B 级 · {total_score} 分 · 建议谨慎推进"
        banner_title = (
            f"{payload['query']}（{payload['mp']} 站）热度持续下行，即使忽略提醒仍不建议贸然投入"
            if payload["ignored_stop"]
            else f"{payload['query']}（{payload['mp']} 站）有需求基础，但利润贴线、建议先打样压低报价"
        )
        render_conclusion_banner(
            "warning",
            grade_txt,
            banner_title,
            "所有数值均为演示样例，最终选品需由人工拍板；点击左侧目录可单独深看任一阶段，或直接下载完整 Markdown 报告。",
            right_note=f"目标利润线 {payload['target_margin']:.0f}%",
        )
        render_kpi_grid(
            [
                {"label": "市场价格带（样本 5 款）", "value": "19.99–49.99", "unit": "USD", "sub": "中位价 29.99 USD"},
                {"label": "热度趋势（非销量）", "value": "下行 -21.4%" if payload["ignored_stop"] else "平稳", "sub": "峰值 7 月 · 同比缺证", "tone": "error" if payload["ignored_stop"] else "success"},
                {"label": "单件预计净利", "value": "$7.00", "unit": "(23.33%)", "sub": f"略低于 {payload['target_margin']:.0f}% 目标线", "tone": "warning"},
                {"label": "最高可接受采购价", "value": "$9.00", "unit": "USD", "sub": "售价 30 − 费用 15 − 目标 6"},
            ],
            cols=4,
        )

        lcol, rcol = st.columns(2)
        with lcol, st.container(border=True):
            render_section_header("一、需求趋势与旺季（近 12 个月）", "相对搜索热度（0–100，不等同真实销量）。")
            _render_trend_chart(payload["trend_y"], payload["ignored_stop"])
            render_source_strip("Google Trends（样例）", "Medium", payload["updated_at"])
        with rcol, st.container(border=True):
            render_section_header("二、买家夸什么 / 骂什么（打样参考）", "用于指导工厂打样与 Listing 差异化。")
            st.success("好评：水泵声音小（夜间安静）、2.4L–3.2L 大容量少加水")
            st.error("差评：滤芯替换装偏贵、水泵难拆洗、偶发渗漏")
            render_source_strip("竞品评论样本（样例）", "High", payload["updated_at"])

        with st.container(border=True):
            render_section_header("三、竞品对标表", "缺字段统一显示「待核实」，不出现 None / NaN。")
            _render_competitor_table(payload["competitors"][:3])
            render_source_strip("Amazon 搜索页（样例）", "Medium", payload["updated_at"])

        with st.container(border=True):
            render_section_header("四、可互动 FBA 利润计算器", "直接修改售价、采购成本或尺寸档位实时重算。")
            _render_profit_calc(payload["target_margin"], default_price=30.0, default_cost=8.0, key_prefix="sum_calc")

        with st.container(border=True):
            render_section_header("五、1688 供应商寻源（按最低价升序）", "未审核线索；承诺发货 ≠ 大货采购总交期。")
            _render_supplier_cards(payload["suppliers"], convert_usd=False, key_prefix="sum_sup")

        with st.container(border=True):
            render_section_header(f"六、五维加权综合评分（{total_score} 分）", "权重：市场需求 30% / 趋势 15% / 竞争 25% / 利润 20% / 供应链 10%。")
            render_score_bars(payload["scores"])

    # 底部双出口
    with st.container(border=True):
        b1, b2 = st.columns(2)
        md_content = _build_markdown_report(payload)
        b1.download_button(
            "下载完整报告 (.md)",
            data=md_content.encode("utf-8"),
            file_name=f"research_report_{payload['mp']}_{'real' if is_real else 'mock'}.md",
            mime="text/markdown",
            use_container_width=True,
        )
        if b2.button("带入参考价，前往「供应链与补货」 →", type="primary", use_container_width=True):
            top_sup = payload["suppliers"][0] if payload["suppliers"] else None
            pr_max = (payload.get("profit_real") or {}).get("max_purchase_price") if is_real else 9.00
            st.session_state["handoff_research"] = {
                "keyword": payload["query"],
                "marketplace": payload["mp"],
                "ref_price_usd": f"{pr_max:.2f}" if pr_max is not None else None,
                "suggested_cost_cny": (
                    f"{top_sup['price_min']:.2f}"
                    if top_sup and top_sup.get("price_min") is not None and (not is_real or top_sup.get("currency") == "CNY")
                    else None
                ),
                "moq": top_sup.get("moq") if top_sup else None,
                "fx_rate": str(REF_FX),
                "updated_at": payload["updated_at"],
            }
            st.session_state["current_page"] = "supply"
            st.rerun()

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
    profit_cost: float = 8.0,
    profit_tier: str = "大号标准件 (1~3 lb)",
    sourcing_keyword: str = "",
) -> dict:
    prog = st.progress(0, text="正在准备调研流程…")
    if is_real:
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
                sourcing_keyword=sourcing_keyword,
                progress_cb=_cb,
            )
            total_ms = int((time.perf_counter() - t0) * 1000)
            st.write(f"总耗时：{total_ms} ms")
            status_box.update(label=f"真实采集完成（耗时 {total_ms} ms，已写入 6 小时缓存）", state="complete", expanded=False)
        prog.empty()
        return payload

    with st.status(f"正在分析「{query}」（{MARKETPLACES[mp]}）…", expanded=True) as status_box:
        total = max(1, len(effective_keys))
        for i, key in enumerate(effective_keys, start=1):
            label = STAGE_LABEL[key]
            prog.progress(i / total, text=f"执行第 {STAGE_INDEX[key]} 步：{label}…")
            if scenario == "degraded" and key != "profit":
                st.write(f"! 第 {STAGE_INDEX[key]} 步 · {label}：外部超时，已降级为空结构")
            elif scenario == "trend_down" and not ignore_early_stop and key == "trend":
                st.write(f"■ 第 2 步 · 趋势分析：下行 -21.4%，触发规则 9.1.1 提前终止")
                time.sleep(0.05)
                break
            else:
                st.write(f"✓ 第 {STAGE_INDEX[key]} 步 · {label}")
            time.sleep(0.03)
        status_box.update(label="分析完成（已写入本地 6 小时缓存）", state="complete", expanded=False)
    prog.empty()
    return _build_stage_payload(query, mp, scenario, effective_keys, ignore_early_stop, target_margin)


def render_research() -> None:
    st.session_state.setdefault("research_query_input", "宠物饮水机")
    st.session_state.setdefault("research_scenario", "normal")
    st.session_state.setdefault("rs_mp", "US")
    st.session_state.setdefault("rs_selected_section", "summary")
    st.session_state.setdefault("rs_cache", {})
    st.session_state.setdefault("rs_history", [])
    st.session_state.setdefault("rs_force_refresh", False)
    st.session_state.setdefault("rs_ignore_stop_key", None)

    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    is_real = "真实" in mode or "在线" in mode
    mode_tag = "real" if is_real else "mock"

    render_page_header(
        "选品调研 Agent",
        "输入品类或问题后，先看 3 秒结论卡，再用左侧边栏「选品调研」子菜单逐项查看 9 个阶段的完整数据与证据。",
        badges=[(mode, "success" if is_real else "info"), ("缓存 TTL 6 小时", "neutral")],
    )

    if is_real:
        env = get_backend_env_status()
        b_repo = badge_html("原仓库已连接" if env["repo_exists"] else "原仓库缺失", "success" if env["repo_exists"] else "error")
        b_ds = badge_html("DeepSeek DPAPI 已就绪" if (env["deepseek_dpapi_exists"] or env["deepseek_key_env"]) else "DeepSeek 未配置", "info" if (env["deepseek_dpapi_exists"] or env["deepseek_key_env"]) else "warning")
        b_apify = badge_html("Apify DPAPI 已就绪（仅手动触发）" if (env["apify_dpapi_exists"] or env["apify_token_env"]) else "Apify 未配置", "neutral")
        b_cache = badge_html("共享缓存库已连接" if env["online_cache_exists"] else "缓存库待生成", "neutral")
        render_html(f'<div style="display:flex;flex-wrap:wrap;gap:0.4rem;margin:-0.35rem 0 0.65rem 0;">{b_repo}{b_ds}{b_apify}{b_cache}</div>')
        if not env["repo_exists"]:
            render_conclusion_banner(
                "error",
                "后端路径不可用",
                "未找到后端源码目录 src/ecommerce_agent_platform",
                f"检查路径：{env['repo_root']}。请确认目录存在或切换回「本地样例（推荐）」。",
            )
            return

    # 当切换数据模式且仍是另一模式的默认词时，顺滑切换默认值
    prev_mode = st.session_state.get("rs_last_mode")
    if prev_mode != mode_tag:
        if mode_tag == "real" and st.session_state["research_query_input"] == "宠物饮水机":
            st.session_state["research_query_input"] = "pet water fountain"
            st.session_state["research_scenario"] = "real"
            st.session_state["rs_selected_section"] = "summary"
            st.session_state["rs_ignore_stop_key"] = None
        elif mode_tag == "mock" and st.session_state["research_query_input"] == "pet water fountain":
            st.session_state["research_query_input"] = "宠物饮水机"
            st.session_state["research_scenario"] = "normal"
            st.session_state["rs_selected_section"] = "summary"
            st.session_state["rs_ignore_stop_key"] = None
        st.session_state["rs_last_mode"] = mode_tag

    # ① 输入区 + 5 个快捷体验 + 可选调研方向
    with st.container(border=True):
        with st.form("rs_form", border=False):
            c1, c2, c3 = st.columns([3.4, 1.7, 1.3])
            query_in = c1.text_input(
                "关键词",
                value=st.session_state["research_query_input"],
                placeholder="如：pet water fountain / 算一下卖 $29.99 的利润 / FBA 是什么" if is_real else "如：宠物饮水机 / 算一下卖 $29.99 的利润 / FBA 是什么",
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
            submitted = c3.form_submit_button("开始分析", type="primary", use_container_width=True)
            with st.expander("高级参数（默认收起）", expanded=False):
                target_margin = st.number_input("目标利润率 (%)", 1.0, 80.0, 25.0, 1.0)
                if is_real:
                    ac1, ac2, ac3, ac4 = st.columns([1.6, 1, 1, 1.4])
                    sourcing_kw_in = ac1.text_input("1688 中文寻源词（选填）", value="", placeholder="如：宠物饮水机", key="rs_real_sourcing_kw")
                    profit_price_in = ac2.number_input("基准售价 (USD)", 0.0, value=30.0, step=0.5, key="rs_real_profit_price")
                    profit_cost_in = ac3.number_input("基准采购成本 (USD)", 0.0, value=8.0, step=0.5, key="rs_real_profit_cost")
                    profit_tier_in = ac4.selectbox("FBA 尺寸档位", list(FBA_FEES.keys()), index=1, key="rs_real_profit_tier")
                else:
                    sourcing_kw_in, profit_price_in, profit_cost_in, profit_tier_in = "", 30.0, 8.0, "大号标准件 (1~3 lb)"

        st.caption("一键体验（切换不同意图与场景）：")
        if is_real:
            presets = [
                ("完整调研：pet water fountain", "pet water fountain", "real"),
                ("单查利润：$29.99", "算一下卖 $29.99 的利润", "real"),
                ("问答：FBA 是什么", "FBA 是什么？", "real"),
                ("只查趋势：pet water fountain", "只查趋势：pet water fountain", "real"),
                ("只查竞品：pet water fountain", "只查竞品：pet water fountain", "real"),
            ]
        else:
            presets = [
                ("完整调研：宠物饮水机", "宠物饮水机", "normal"),
                ("单查利润：$29.99", "算一下卖 $29.99 的利润", "normal"),
                ("问答：FBA 是什么", "FBA 是什么？", "normal"),
                ("提前终止：趋势下行", "一次性塑料吸管", "trend_down"),
                ("异常降级：抓取失败", "无线颈挂风扇", "degraded"),
            ]
        p_row1 = st.columns(3)
        p_row2 = st.columns(3)
        pcols = list(p_row1) + list(p_row2[:2])
        for col, (btn_label, pq, psc) in zip(pcols, presets):
            if col.button(btn_label, use_container_width=True):
                st.session_state["research_query_input"] = pq
                st.session_state["research_scenario"] = psc
                st.session_state["rs_selected_section"] = "summary"
                st.session_state["rs_ignore_stop_key"] = None
                st.session_state["rs_force_refresh"] = False
                st.rerun()

        st.markdown("<div style='height:0.25rem'></div>", unsafe_allow_html=True)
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
        st.session_state["research_query_input"] = query_in.strip() or ("pet water fountain" if is_real else "宠物饮水机")
        st.session_state["rs_mp"] = mp
        st.session_state["research_scenario"] = "real" if is_real else "normal"
        st.session_state["rs_selected_section"] = "summary"
        st.session_state["rs_ignore_stop_key"] = None

    active_q = st.session_state["research_query_input"]
    active_mp = st.session_state["rs_mp"]
    scenario = "real" if is_real else st.session_state["research_scenario"]
    intent_info = _classify_intent(active_q, is_real=is_real)
    intent = intent_info["intent"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    # 真实模式下，如果用户未手选 pills 且意图识别为单/双维度，自动收窄步骤
    if is_real and not raw_dirs and intent == "full":
        mapped = _map_dimension_to_keys(intent_info.get("dimension"))
        if mapped:
            effective_keys = mapped
            st.caption(f"ⓘ 已由原仓库意图识别器（{intent_info['source']}）收窄至：{'、'.join(STAGE_LABEL[k] for k in mapped)}")

    search_kw = _extract_search_keyword(active_q) if is_real else active_q

    # 意图分流：单查利润
    if intent == "profit":
        q_price = _extract_price_from_query(active_q, default_price=29.99)
        with st.container(border=True):
            render_html(
                f'{badge_html("已识别意图：单工具利润测算", "dark")} '
                f'<span style="font-size:0.8rem;color:#64748B;">未跑 9 步全流程，直接打开计算器'
                + (f'（{esc(intent_info["source"])}）' if is_real else '')
                + '</span>'
            )
            st.markdown("<div style='height:0.5rem'></div>", unsafe_allow_html=True)
            _render_profit_calc(
                target_margin,
                default_price=q_price,
                default_cost=8.50,
                default_tier=profit_tier_in,
                key_prefix="single_calc",
                use_real_calc=is_real,
            )
        return

    # 意图分流：通用问答（使用 HTML <b> 防止中文括号旁 ** 星号泄漏）
    if intent == "qna":
        with st.container(border=True):
            render_html(
                f'{badge_html("已识别意图：通用选品问答", "dark")} '
                f'<span style="font-size:0.8rem;color:#64748B;">未触发爬虫或 9 步流程'
                + (f'（{esc(intent_info["source"])}）' if is_real else '')
                + '</span>'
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
            render_source_strip("通用知识回答（零工具调用）" if is_real else "通用知识回答（演示）", "Medium", now_str)
        return

    # ② 6 小时 TTL 内存缓存判定（mode 严格隔离，mock/real 永不串缓存）
    ignore_key_tuple = (mode_tag, search_kw, active_mp, scenario)
    ignore_stop = st.session_state.get("rs_ignore_stop_key") == ignore_key_tuple
    if is_real:
        cache_key = (
            mode_tag,
            search_kw,
            active_mp,
            tuple(effective_keys),
            ignore_stop,
            round(float(target_margin), 2),
            sourcing_kw_in.strip(),
            round(float(profit_price_in), 2),
            round(float(profit_cost_in), 2),
            profit_tier_in,
        )
    else:
        cache_key = (mode_tag, active_q, active_mp, scenario, tuple(effective_keys), ignore_stop, round(float(target_margin), 2))
    cache_map: dict = st.session_state["rs_cache"]
    force_refresh = bool(st.session_state.get("rs_force_refresh", False))
    now_ts = time.time()
    cached_entry = None if force_refresh else cache_map.get(cache_key)
    cache_hit = False

    if cached_entry and now_ts < cached_entry["expires_at"]:
        payload = cached_entry["payload"]
        expires_str = datetime.fromtimestamp(cached_entry["expires_at"]).strftime("%Y-%m-%d %H:%M")
        cache_hit = True
    else:
        payload = _execute_with_progress(
            search_kw,
            active_mp,
            scenario,
            effective_keys,
            ignore_stop,
            target_margin,
            is_real=is_real,
            profit_price=float(profit_price_in),
            profit_cost=float(profit_cost_in),
            profit_tier=profit_tier_in,
            sourcing_keyword=sourcing_kw_in.strip(),
        )
        expires_ts = now_ts + CACHE_TTL_SECONDS
        cache_map[cache_key] = {"payload": payload, "expires_at": expires_ts}
        expires_str = datetime.fromtimestamp(expires_ts).strftime("%Y-%m-%d %H:%M")
        st.session_state["rs_force_refresh"] = False
        prev_hist = list(st.session_state.get("rs_history", []))
        _push_history(active_q, active_mp, scenario, mode_tag=mode_tag)
        if prev_hist != st.session_state.get("rs_history", []):
            st.rerun()

    # 缓存状态条
    if cache_hit:
        c_info, c_btn = st.columns([4.2, 1])
        with c_info:
            render_html(
                f'<div style="display:flex;align-items:center;flex-wrap:wrap;gap:0.5rem;padding:0.2rem 0 0.45rem 0;">'
                f'{badge_html("命中缓存", "success")}'
                f'<span style="font-size:0.78rem;color:#64748B;">关键词 <b>{esc(search_kw)}</b> · 过期时间 {esc(expires_str)}</span></div>'
            )
        if c_btn.button("强制刷新", key="rs_force_btn", use_container_width=True):
            st.session_state["rs_force_refresh"] = True
            st.rerun()
    else:
        st.caption(f"本次已执行并写入 6 小时缓存（预计过期：{expires_str}）")

    # ③ 主内容区占满 100% 全宽（调研目录与最近调研已迁入左侧全局边栏）
    sel = st.session_state["rs_selected_section"]
    p_defaults = (float(profit_price_in), float(profit_cost_in), profit_tier_in)
    if sel == "summary" or sel not in STAGE_LABEL:
        _render_summary_view(payload, profit_defaults=p_defaults, cache_key=cache_key, ignore_key_tuple=ignore_key_tuple)
    else:
        _render_single_stage(sel, payload, profit_defaults=p_defaults, cache_key=cache_key)
