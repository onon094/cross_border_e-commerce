"""广告运营（广告运营 Agent）—— 纯文字侧栏子菜单 + 6 步全宽工作台。

核心口径与安全红线：
- 严格按「同币种 + 同归因窗口（如 USD / 7d vs USD / 14d）」独立分组计算加权指标，禁止混算均值；
- 本模块仅生成可审批实验单，绝不自动调用任何广告 API 修改线上出价或预算；
- 教学 ERP / 在线模式只读接入 ad-report（22,333 条汇总）与 ad-traffic（按 ≤31 天窗口拉取）；
  缺失的 SP 自动/SB 预算上限、多币种多归因混组演示与真实调价写入如实标注「演示样例」或「待核实」。
"""

from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from agent_ui import render_agent_panel
from adapters.ads_adapter import fetch_erp_ads_snapshot
from ui_components import (
    badge_html,
    render_conclusion_banner,
    render_html,
    render_kpi_grid,
    render_page_header,
    render_section_header,
    render_source_strip,
    render_state_card,
)
from workbench_core import (
    review_workbench_approval,
    submit_workbench_approval,
)

ADS_STAGES: list[tuple[str, str]] = [
    ("groups", "广告分组与加权指标"),
    ("keywords", "搜索词与否词排查"),
    ("campaigns", "活动与投放结构"),
    ("experiments", "实验单建议"),
    ("alerts", "异常预警与止损"),
    ("approvals", "审批与操作记录"),
]
ADS_STAGE_LABEL = {k: v for k, v in ADS_STAGES}

APPROVER_ROLES = {"财务", "审批主管", "管理员"}
SUBMITTER_ROLES = {"计划员", "采购员", "财务", "管理员"}
ERP_SNAP_TTL = 600

SCENARIO_META = {
    "standard": {"title": "标准诊断：SP 主推品", "desc": "常规 USD / 7d 主推品投放诊断。"},
    "mixed_group": {"title": "混组校验：多币种/多归因窗口", "desc": " USD/7d、USD/14d、EUR/7d 共存，严格分拆计算绝不混算。"},
    "stop_loss": {"title": "止损预警：高消耗无转化", "desc": "多条高花费 0 转化词与单日超预算消耗，触发止损实验单。"},
    "missing": {"title": "异常降级：搜索词报告缺失", "desc": "搜索词明细缺失，标「待核实」，不造假否词建议。"},
}


def _fmt(val: object, fallback: str = "待核实") -> str:
    if val is None:
        return fallback
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return fallback
    text = str(val).strip()
    if not text or text.lower() in {"none", "nan"}:
        return fallback
    return text


def _scroll_hint() -> None:
    render_html('<div style="font-size:0.74rem;color:#64748B;margin:0.1rem 0 0.35rem 0;">提示：宽表格支持左右滑动/拖动查看全部列</div>')


def _force_refresh_erp_ads() -> None:
    st.session_state["ads_erp_force_refresh"] = True


def _load_erp_ads_snapshot(date_from: str, date_to: str) -> dict:
    now_ts = time.time()
    cached = st.session_state.get("ads_erp_snapshot")
    force = bool(st.session_state.get("ads_erp_force_refresh", False))
    same_window = cached and cached.get("window") == (date_from, date_to)
    if not force and same_window and now_ts < cached.get("expires_at", 0):
        return cached["data"]
    with st.spinner(f"正在只读同步教学 ERP 广告汇总与流量明细（{date_from} ~ {date_to}）…"):
        snap = fetch_erp_ads_snapshot(date_from=date_from, date_to=date_to, timeout_seconds=12.0)
    st.session_state["ads_erp_snapshot"] = {
        "data": snap,
        "window": (date_from, date_to),
        "expires_at": now_ts + ERP_SNAP_TTL,
    }
    st.session_state["ads_erp_force_refresh"] = False
    return snap


def _build_mock_data(scenario: str) -> dict:
    missing_kw = scenario == "missing"
    if scenario == "mixed_group":
        groups = [
            {"currency": "USD", "window": "7d", "site": "US 美国站", "impressions": 420000, "clicks": 16800, "orders": 740, "spend": 14280.0, "sales": 61200.0},
            {"currency": "USD", "window": "14d", "site": "US 美国站", "impressions": 185000, "clicks": 7950, "orders": 410, "spend": 6840.0, "sales": 33400.0},
            {"currency": "EUR", "window": "7d", "site": "DE 德国站", "impressions": 132000, "clicks": 5280, "orders": 195, "spend": 4120.0, "sales": 15900.0},
        ]
    elif scenario == "stop_loss":
        groups = [
            {"currency": "USD", "window": "7d", "site": "US 美国站", "impressions": 510000, "clicks": 18200, "orders": 420, "spend": 19860.0, "sales": 39400.0},
        ]
    else:
        groups = [
            {"currency": "USD", "window": "7d", "site": "US 美国站", "impressions": 388000, "clicks": 14950, "orders": 685, "spend": 11680.0, "sales": 51400.0},
        ]

    for g in groups:
        g["ctr_pct"] = round(g["clicks"] / g["impressions"] * 100.0, 2) if g["impressions"] else None
        g["cpc"] = round(g["spend"] / g["clicks"], 2) if g["clicks"] else None
        g["acos_pct"] = round(g["spend"] / g["sales"] * 100.0, 2) if g["sales"] else None
        g["roas"] = round(g["sales"] / g["spend"], 2) if g["spend"] else None

    if missing_kw:
        keywords: list[dict] = []
    elif scenario == "stop_loss":
        keywords = [
            {"keyword": "cheap dog bowl plastic", "campaign": "SP-自动-主推饮水机", "match": "AUTO", "currency": "USD", "window": "7d", "clicks": 82, "orders": 0, "spend": 142.60, "sales": 0.0, "acos_pct": None, "tag": "高花费无转化 → 否定精确"},
            {"keyword": "pet toy water spray", "campaign": "SP-手动广泛-泛词", "match": "BROAD", "currency": "USD", "window": "7d", "clicks": 65, "orders": 0, "spend": 118.40, "sales": 0.0, "acos_pct": None, "tag": "高花费无转化 → 否定词组"},
            {"keyword": "outdoor fountain statue", "campaign": "SP-手动广泛-泛词", "match": "BROAD", "currency": "USD", "window": "7d", "clicks": 54, "orders": 0, "spend": 96.20, "sales": 0.0, "acos_pct": None, "tag": "高花费无转化 → 否定精确"},
            {"keyword": "stainless steel cat fountain", "campaign": "SP-手动精准-核心词", "match": "EXACT", "currency": "USD", "window": "7d", "clicks": 190, "orders": 29, "spend": 212.00, "sales": 1043.71, "acos_pct": 20.31, "tag": "高转化低 ACOS → 建议放量"},
            {"keyword": "quiet pump cat bowl", "campaign": "SP-手动精准-长尾词", "match": "EXACT", "currency": "USD", "window": "7d", "clicks": 7, "orders": 0, "spend": 6.80, "sales": 0.0, "acos_pct": None, "tag": "样本不足 (<15 点击) → 待观察"},
        ]
    else:
        keywords = [
            {"keyword": "cat bowl ceramic blue", "campaign": "SP-自动-主推饮水机", "match": "AUTO", "currency": "USD", "window": "7d", "clicks": 38, "orders": 0, "spend": 46.80, "sales": 0.0, "acos_pct": None, "tag": "高花费无转化 → 否定精确"},
            {"keyword": "dog pool outdoor", "campaign": "SP-手动广泛-拓展", "match": "BROAD", "currency": "USD", "window": "7d", "clicks": 26, "orders": 0, "spend": 33.40, "sales": 0.0, "acos_pct": None, "tag": "高花费无转化 → 否定词组"},
            {"keyword": "stainless steel cat water fountain", "campaign": "SP-手动精准-核心词", "match": "EXACT", "currency": "USD", "window": "7d", "clicks": 240, "orders": 38, "spend": 228.00, "sales": 1367.62, "acos_pct": 16.67, "tag": "高转化低 ACOS → 建议放量"},
            {"keyword": "wireless pet water fountain", "campaign": "SP-手动精准-长尾词", "match": "EXACT", "currency": "USD", "window": "7d", "clicks": 115, "orders": 16, "spend": 112.50, "sales": 575.84, "acos_pct": 19.54, "tag": "高转化低 ACOS → 建议放量"},
            {"keyword": "cat fountain filter replacement", "campaign": "SB-品牌推广-耗材", "match": "PHRASE", "currency": "USD", "window": "7d", "clicks": 9, "orders": 1, "spend": 7.90, "sales": 19.99, "acos_pct": 39.52, "tag": "样本不足 (<15 点击) → 待观察"},
        ]

    campaigns = [
        {"type": "SP 自动", "name": "SP-自动-主推饮水机", "budget": 180.0, "daily_spend": 176.4 if scenario != "stop_loss" else 224.0, "acos": 26.8 if scenario != "stop_loss" else 56.2, "currency": "USD"},
        {"type": "SP 手动精准", "name": "SP-手动精准-核心词", "budget": 240.0, "daily_spend": 208.5, "acos": 17.9 if scenario != "stop_loss" else 24.5, "currency": "USD"},
        {"type": "SP 手动广泛", "name": "SP-手动广泛-拓展", "budget": 120.0, "daily_spend": 109.2, "acos": 31.4 if scenario != "stop_loss" else 61.8, "currency": "USD"},
        {"type": "SB", "name": "SB-品牌推广-滤芯复购", "budget": 90.0, "daily_spend": 68.5, "acos": 22.1, "currency": "USD"},
    ]
    for c in campaigns:
        c["util_pct"] = round(c["daily_spend"] / c["budget"] * 100.0, 1)
        c["rating"] = "超预算/预警" if c["util_pct"] > 100 or c["acos"] > 35 else ("优秀" if c["acos"] <= 20 else "可控")

    days = [(date.today() - timedelta(days=29 - i)).isoformat() for i in range(30)]
    base_sp = groups[0]["spend"] / 30.0
    base_sa = groups[0]["sales"] / 30.0
    spend_s = [round(base_sp * (0.88 + (i % 7) * 0.04), 2) for i in range(30)]
    sales_s = [round(base_sa * (0.85 + ((i + 2) % 7) * 0.045), 2) for i in range(30)]
    acos_s = [round(sp / sa * 100.0, 2) if sa > 0 else 0.0 for sp, sa in zip(spend_s, sales_s)]

    exps = []
    if not missing_kw:
        exps = [
            {
                "id": "EXP-AD-01",
                "target": "SP-自动-主推饮水机 / cat bowl ceramic blue" if scenario != "stop_loss" else "SP-自动-主推饮水机 / cheap dog bowl plastic",
                "action": "新增否定精确（Negative Exact）",
                "impact": "预计 7 天节省无效花费 $45–$140，主活动 ACOS 下降 2–6%",
                "risk": "低",
                "rollback": "若相关转化订单下降超过 15% 或出现误伤，立即移除否词",
                "window": "观察 7 天",
            },
            {
                "id": "EXP-AD-02",
                "target": "SP-手动精准-核心词 / stainless steel cat water fountain",
                "action": "单变量提预算 +20%（保持原出价不动）",
                "impact": "预计核心词展示提升约 18%，订单量 +8–12 单/周",
                "risk": "中",
                "rollback": "若连续 3 天 ACOS > 28%，回调至原预算",
                "window": "观察 14 天",
            },
            {
                "id": "EXP-AD-03",
                "target": "SP-手动广泛-拓展",
                "action": "基础竞价下调 15%",
                "impact": "控制 CPC 峰值与泛词无效消耗，预期花费降 12–18%",
                "risk": "中",
                "rollback": "若点击量骤降 > 35% 且 ACOS 无明显改善，恢复原出价",
                "window": "观察 7 天",
            },
        ]

    return {
        "missing_kw": missing_kw,
        "groups": groups,
        "keywords": keywords,
        "campaigns": campaigns,
        "days": days,
        "spend_s": spend_s,
        "sales_s": sales_s,
        "acos_s": acos_s,
        "experiments": exps,
    }


def _find_pending_ads_approval(title: str) -> dict | None:
    return next(
        (r for r in st.session_state.get("ads_approvals", []) if r["status"] == "待审批" and r["title"] == title),
        None,
    )


def _submit_ads_approval(title: str, exp_count: int, risk_level: str, role: str) -> None:
    submit_workbench_approval(
        st.session_state,
        source_module="ads",
        order_prefix="ADS-EXP",
        title=title,
        role=role,
        idempotency_key=f"ads:{title}:{exp_count}:{risk_level}",
        risk_level="high" if risk_level == "高" else ("medium" if risk_level == "中" else "low"),
        amount_display=f"{exp_count} 张实验单",
        extra_fields={
            "action_type": "可审批广告实验单（不自动改投放）",
            "data_source_tag": "教学ERP只读数据" if "教学 ERP" in title else "本地演示样例",
            "data_source": "教学 ERP 只读（模拟审批）" if "教学 ERP" in title else "本地演示样例（模拟审批）",
            "data_mode": "模拟审批（本地会话）",
            "target_ref": title,
            "submit_reason": f"阈值规则命中 {exp_count} 张优化/止损实验单（风险：{risk_level}），待人工审批",
            "basis_summary": f"同币种同归因窗口加权指标；固定阈值规则生成 {exp_count} 张实验单（非模型推理）",
            "evidence_refs": [f"ADS:{title}"],
            "advice_summary": "规则建议（未调用模型）：高花费无转化拟加否词，低 ACOS 赢家词拟小幅提预算。",
            "calc_basis": {"exp_count": exp_count, "risk_level": risk_level, "rule": "花费>=30且0单否词 / 订单>=5且ACOS<=20%放量"},
            "raw_snapshot": {"title": title, "exp_count": exp_count, "risk_level": risk_level},
            "exp_count": exp_count,
            "risk_level": risk_level,
            "evidence_basis": "固定阈值规则生成（非模型推理）",
        },
    )


def _review_ads_approval(order_id: str, new_status: str, reviewer: str) -> None:
    act = "approve" if new_status == "已通过" else "reject"
    review_workbench_approval(
        st.session_state,
        source_module="ads",
        order_id=order_id,
        action=act,
        reviewer_role=reviewer,
    )


def _build_md_report(
    title: str,
    groups: list[dict],
    exps: list[dict],
    is_erp: bool,
    *,
    anomaly_rows: list[dict] | None = None,
    excluded_count: int = 0,
    all_invalid: bool = False,
) -> str:
    anom = list(anomaly_rows or [])
    excl = max(int(excluded_count or 0), len(anom))
    lines = [
        f"# 广告诊断报告：{title}",
        "",
        f"- 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"- 数据模式：{'教学 ERP（只读 ad-report 全周期汇总 / ad-traffic 选定窗口明细严格分离）' if is_erp else '本地演示样例'}",
        f"- 异常隔离（ACC-035）：已隔离 {excl} 条缺失币种或归因窗口的异常记录" + ("（当前窗口全部记录无效，已阻断计算）" if all_invalid else "（均未计入有效指标与实验单）"),
        "- 生成方法：固定阈值规则生成（非模型推理）；绝不自动调用广告 API 修改线上投放。",
        "",
        "## 一、同币种 + 同归因窗口分组加权指标",
        "",
        "| 币种 | 归因窗口 | 曝光 | 点击 | 订单 | 花费 | 广告销售额 | 加权 ACOS | 加权 ROAS |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if groups:
        for g in groups:
            acos_s = f"{g['acos_pct']:.2f}%" if g.get("acos_pct") is not None else "未知"
            roas_s = f"{g['roas']:.2f}" if g.get("roas") is not None else "未知"
            lines.append(
                f"| {g['currency']} | {g['window']} | {g['impressions']:,} | {g['clicks']:,} | {g['orders']:,} | "
                f"{g['spend']:,.2f} | {g['sales']:,.2f} | "
                f"{acos_s} | {roas_s} |"
            )
    else:
        lines.append("| — | — | 0 | 0 | 0 | 0.00 | 0.00 | 未知 | 未知 |")
    if anom:
        lines += [
            "",
            f"## 二、已隔离异常记录（{len(anom)} 条 · 不参与计算与实验）",
            "",
            "| 关键词 | 活动 | 原始币种 | 原始窗口 | 隔离原因 | 处置 |",
            "|---|---|---|---|---|---|",
        ]
        for a in anom:
            lines.append(
                f"| {a.get('keyword', '待核实')} | {a.get('campaign_name', '未知')} | "
                f"{a.get('raw_currency', '缺失')} | {a.get('raw_window', '缺失')} | "
                f"{a.get('anomaly_reason', '缺失必要分组字段')} | {a.get('disposition', '已隔离')} |"
            )
    sec_num = "三" if anom else "二"
    lines += ["", f"## {sec_num}、实验单建议（待人工审批）", ""]
    if exps:
        for e in exps:
            lines.append(f"- **{e['id']}**（{e['risk']}风险 / {e['window']}）：{e['target']} → {e['action']}；预期：{e['impact']}；回滚：{e['rollback']}")
    else:
        lines.append("- 当前无可执行实验单（报告缺失、全部记录被隔离或暂未命中止损阈值）。")
    return "\n".join(lines) + "\n"


def render_ads() -> None:
    st.session_state.setdefault("ads_scenario", "standard")
    st.session_state.setdefault("ads_selected_section", "summary")
    st.session_state.setdefault("ads_approvals", [])
    st.session_state.setdefault("ads_erp_date_from", "2026-09-01")
    st.session_state.setdefault("ads_erp_date_to", "2026-09-30")

    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    is_erp = "教学" in mode or "在线" in mode or "真实" in mode
    role = st.session_state.get("user_role", "计划员")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    render_page_header(
        "广告运营",
        "严格按「同币种 + 同归因窗口」独立分组计算加权指标；本模块仅生成可审批实验单，绝不自动改出价或预算。",
        badges=[("教学 ERP（只读）" if is_erp else "本地样例（推荐）", "success" if is_erp else "info"), (f"当前角色：{role}", "neutral")],
    )
    from linked_store import module_panel
    module_panel("ads")

    erp_snap = None
    if is_erp:
        with st.container(border=True):
            wc1, wc2, wc3 = st.columns([1.4, 1.4, 1.0])
            df_in = wc1.text_input("ad-traffic 起始日期 (YYYY-MM-DD)", key="ads_erp_date_from")
            dt_in = wc2.text_input("ad-traffic 结束日期 (跨度 ≤31 天)", key="ads_erp_date_to")
            wc3.markdown("<div style='height:1.65rem'></div>", unsafe_allow_html=True)
            wc3.button("刷新教学 ERP", on_click=_force_refresh_erp_ads, use_container_width=True, key="ads_erp_refresh")
        erp_snap = _load_erp_ads_snapshot(df_in.strip() or "2026-09-01", dt_in.strip() or "2026-09-30")
        if erp_snap.get("ok"):
            excl_n = int(erp_snap.get("excluded_count") or 0)
            chips = "".join(
                [
                    badge_html("教学 ERP 广告只读已连接", "success"),
                    badge_html(f"汇总 {erp_snap['ad_source_count'] or 0:,} 条", "neutral"),
                    badge_html(f"有效明细 {erp_snap.get('valid_count', erp_snap['traffic_count'])}/{_fmt(erp_snap['traffic_total'])} 条", "neutral"),
                    badge_html(f"隔离异常 {excl_n} 条", "warning" if excl_n > 0 else "success"),
                ]
            )
            render_html(
                f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;padding:0.15rem 0 0.4rem 0;">'
                f'{chips}<span style="font-size:0.75rem;color:#64748B;">窗口 {erp_snap["date_from"]}~{erp_snap["date_to"]} · 同步 {erp_snap["fetched_at"]} · {erp_snap["elapsed_ms"]} ms</span></div>'
            )
            if erp_snap.get("errors"):
                st.warning("部分接口异常：" + "；".join(f"{k}: {v}" for k, v in erp_snap["errors"].items()))
        else:
            render_conclusion_banner("warning", "教学 ERP 读取失败", "回退为本地样例展示", erp_snap.get("error") or "未知错误")
            erp_snap = None

    if erp_snap is not None:
        groups = erp_snap["grouped_metrics"]
        anomaly_rows = list(erp_snap.get("anomaly_rows") or [])
        excl_cnt = int(erp_snap.get("excluded_count") or len(anomaly_rows))
        all_invalid = bool(erp_snap.get("all_invalid"))
        exps = [] if all_invalid else _build_erp_experiments(erp_snap["keyword_rows"])
        title_for_export = f"教学 ERP 广告窗口 {erp_snap['date_from']}~{erp_snap['date_to']}"
        if all_invalid:
            render_conclusion_banner(
                "error",
                "ACC-035 异常阻断",
                f"当前窗口 {excl_cnt} 条记录全部缺失币种或归因窗口，无法计算有效广告指标与实验单",
                "已严格隔离全部异常记录，禁止混算或输出虚假 ACOS / ROAS。",
            )
        elif excl_cnt > 0:
            render_conclusion_banner(
                "warning",
                "ACC-035 异常隔离",
                f"已隔离 {excl_cnt} 条缺失币种或归因窗口的记录（未参与有效分组指标与实验单）",
                "下方仅展示有效分组聚合结果；展开明细表可核查被隔离记录与原因。",
            )
        sel = st.session_state.get("ads_selected_section", "summary")
        if sel == "summary" or sel not in ADS_STAGE_LABEL:
            _render_erp_summary(erp_snap, groups, exps, title_for_export, role, anomaly_rows=anomaly_rows, excluded_count=excl_cnt, all_invalid=all_invalid)
        elif sel == "groups":
            _render_groups(groups, "教学 ERP ad-traffic（精确加权 · 已隔离异常）", erp_snap["fetched_at"], is_erp=True, anomaly_rows=anomaly_rows)
        elif sel == "keywords":
            _render_erp_keywords(erp_snap)
        elif sel == "campaigns":
            _render_erp_campaigns(erp_snap)
        elif sel == "experiments":
            _render_experiments(exps, title_for_export, role, erp_snap["fetched_at"], is_erp=True)
        elif sel == "alerts":
            _render_erp_alerts(erp_snap)
        elif sel == "approvals":
            _render_approvals(title_for_export, exps, role, erp_snap["fetched_at"], is_erp=True, all_invalid=all_invalid)
        if anomaly_rows and sel != "groups":
            with st.expander(f"查看已隔离异常记录（{len(anomaly_rows)} 条 · 未计入指标与实验）", expanded=False):
                _scroll_hint()
                st.dataframe(pd.DataFrame(anomaly_rows), use_container_width=True, hide_index=True)
        render_agent_panel(
            "ads",
            page_context={
                "groups": groups,
                "exps": exps,
                "is_erp": True,
                "excluded_count": excl_cnt,
                "all_invalid": all_invalid,
                "data_source": "教学ERP只读数据",
            },
            examples=[
                "哪些关键词花费很多但没有转化？",
                "当前时间窗口哪些广告浪费最多？",
                "帮我制定一个单变量竞价实验",
            ],
            key_prefix="agent_ui_ads_erp",
        )
        return

    # 本地样例模式：4 个 2×2 快捷场景（无截断）
    with st.container(border=True):
        st.caption("一键体验场景（点击切换常规诊断、多币种混组校验、高消耗止损与报告缺失降级）：")
        preset_keys = ["standard", "mixed_group", "stop_loss", "missing"]
        r1 = st.columns(2)
        r2 = st.columns(2)
        for col, pk in zip(list(r1) + list(r2), preset_keys):
            meta = SCENARIO_META[pk]
            is_act = st.session_state["ads_scenario"] == pk
            if col.button(meta["title"], key=f"ads_pre_{pk}", type="primary" if is_act else "secondary", use_container_width=True):
                st.session_state["ads_scenario"] = pk
                st.rerun()

    scenario = st.session_state["ads_scenario"]
    data = _build_mock_data(scenario)
    title_for_export = SCENARIO_META[scenario]["title"]
    sel = st.session_state.get("ads_selected_section", "summary")

    if sel == "summary" or sel not in ADS_STAGE_LABEL:
        _render_mock_summary(scenario, data, title_for_export, role, now_str)
    elif sel == "groups":
        _render_groups(data["groups"], "演示样例（严格按同币种 + 同归因窗口分组）", now_str, is_erp=False)
    elif sel == "keywords":
        _render_mock_keywords(data, now_str)
    elif sel == "campaigns":
        _render_mock_campaigns(data, now_str)
    elif sel == "experiments":
        _render_experiments(data["experiments"], title_for_export, role, now_str, is_erp=False)
    elif sel == "alerts":
        _render_mock_alerts(scenario, data, now_str)
    elif sel == "approvals":
        _render_approvals(title_for_export, data["experiments"], role, now_str, is_erp=False)

    render_agent_panel(
        "ads",
        page_context={
            "groups": data["groups"],
            "exps": data["experiments"],
            "is_erp": False,
            "data_source": "本地演示样例",
        },
        examples=[
            "哪些关键词花费很多但没有转化？",
            "帮我制定一个单变量竞价实验",
        ],
        key_prefix="agent_ui_ads",
    )


def _build_erp_experiments(kw_rows: list[dict]) -> list[dict]:
    waste = [r for r in kw_rows if r["orders"] == 0 and r["spend"] >= 30]
    waste.sort(key=lambda x: -x["spend"])
    winners = [r for r in kw_rows if r["orders"] >= 5 and r["acos_pct"] is not None and r["acos_pct"] <= 20]
    winners.sort(key=lambda x: -(x["sales"]))
    exps = []
    if waste:
        w = waste[0]
        exps.append(
            {
                "id": "EXP-ERP-01",
                "target": f"{w['campaign_name']} / {w['keyword']}",
                "action": "新增否定精确（Negative Exact）",
                "impact": f"已累计花费 {w['spend']:.2f} {w['currency']} 且 0 转化，建议拦截止损",
                "risk": "低",
                "rollback": "如误伤相关转化词，立即撤销否词",
                "window": f"观察 {w['window']}",
            }
        )
    if winners:
        wn = winners[0]
        exps.append(
            {
                "id": "EXP-ERP-02",
                "target": f"{wn['campaign_name']} / {wn['keyword']}",
                "action": "单变量测试小幅提预算 +15%",
                "impact": f"当前 ACOS {wn['acos_pct']:.2f}%、{wn['orders']} 单，可温和放量",
                "risk": "中",
                "rollback": "若连续 3 天 ACOS > 28%，回调至原预算",
                "window": f"观察 {wn['window']}",
            }
        )
    return exps


def _render_erp_summary(
    snap: dict,
    groups: list[dict],
    exps: list[dict],
    title: str,
    role: str,
    *,
    anomaly_rows: list[dict] | None = None,
    excluded_count: int = 0,
    all_invalid: bool = False,
) -> None:
    render_conclusion_banner(
        "info",
        "分组口径提示 · 教学 ERP（只读）",
        "所有加权指标均按「同币种 + 同归因窗口」独立计算，不混算均值",
        f"当前 ad-traffic 窗口 {snap['date_from']}~{snap['date_to']} 实得 {snap['traffic_count']} 条记录；仅生成可审批实验单，绝不自动调用广告 API 修改线上投放。",
    )
    a_map = {m[0]: m[1] for m in snap.get("ad_metrics", [])}
    pend_exp = sum(1 for r in st.session_state.get("ads_approvals", []) if r.get("status") == "待审批")
    g_sub = (
        f"ad-traffic {snap['date_from']}~{snap['date_to']}：0 组（已隔离 {excluded_count} 条异常，无有效数据）"
        if all_invalid
        else (
            f"ad-traffic {snap['date_from']}~{snap['date_to']}：{len(groups)} 组（与上方全周期不混算）"
            if groups
            else f"ad-traffic {snap['date_from']}~{snap['date_to']}：0 组"
        )
    )
    render_kpi_grid(
        [
            {"label": "广告花费（ad-report 全周期）", "value": _fmt(a_map.get("广告花费")), "sub": "USD 教学汇总（非 9 月窗口花费）"},
            {"label": "广告销售额（ad-report 全周期）", "value": _fmt(a_map.get("广告销售额")), "sub": "USD 归因销售（非 9 月窗口销售）"},
            {"label": "整体 ACOS / ROAS（全周期）", "value": _fmt(a_map.get("整体 ACOS")), "unit": f"ROAS {_fmt(a_map.get('ROAS'))}", "sub": g_sub},
            {"label": "待审批实验单数", "value": f"{pend_exp} 单", "sub": f"规则建议 {len(exps)} 张（非模型推理）"},
        ],
        cols=4,
    )

    if snap.get("daily_rows"):
        with st.container(border=True):
            render_section_header("广告归因销售额走势（教学 ERP ad-report · 最近 30 个有数日）", "注：ad-report 日表仅含归因销售额（USD），未拆分每日花费。")
            rows = list(reversed(snap["daily_rows"][:30]))
            fig = go.Figure(go.Bar(x=[r["period"] for r in rows], y=[r["ad_sales_usd"] or 0 for r in rows], name="归因销售额 (USD)", marker_color="#0F172A"))
            fig.update_layout(height=250, margin=dict(l=8, r=12, t=22, b=8), paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", yaxis_title="USD")
            st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
            render_source_strip("教学 ERP ad-report（只读）", "Medium", snap["fetched_at"])

    _render_bottom_actions(
        title, groups, exps, role, is_erp=True,
        anomaly_rows=anomaly_rows, excluded_count=excluded_count, all_invalid=all_invalid,
    )


def _render_mock_summary(scenario: str, data: dict, title: str, role: str, now_str: str) -> None:
    g0 = data["groups"][0]
    pend_exp = sum(1 for r in st.session_state.get("ads_approvals", []) if r.get("status") == "待审批")
    if scenario == "mixed_group":
        render_conclusion_banner(
            "warning",
            "混组拦截已生效",
            f"检测到 {len(data['groups'])} 个不同「币种 + 归因窗口」分组，已严格分拆展示，禁止混算平均值",
            "下方 KPI 仅展示主组（USD / 7d），请点左侧「1. 广告分组与加权指标」查看 USD/14d 与 EUR/7d 各自独立的加权指标。",
        )
    elif scenario == "missing":
        render_conclusion_banner("error", "异常降级 · 搜索词报告缺失", "未获取到搜索词明细，否词建议与实验单保持为空", "仅保留活动级汇总走势，不编造关键词或浪费金额。")
    elif scenario == "stop_loss":
        render_conclusion_banner("error", "止损预警 · 高消耗无转化", f"主组 ACOS 飙升至 {g0['acos_pct']:.2f}%，检测到多条高花费 0 转化词", "请立即查看「2. 搜索词与否词排查」并提交否词实验单（仅生成待审草稿，不自动改线上投放）。")
    else:
        render_conclusion_banner("info", "分组口径提示", f"当前主组：{g0['currency']} / {g0['window']}（{g0['site']}），加权指标已独立核算", "本模块仅生成可审批实验单，绝不自动调用广告 API 修改出价或预算。")

    render_kpi_grid(
        [
            {"label": f"广告花费（{g0['currency']} / {g0['window']}）", "value": f"{g0['spend']:,.0f}", "unit": g0["currency"], "sub": f"点击 {g0['clicks']:,} 次"},
            {"label": f"广告销售额 ({g0['currency']})", "value": f"{g0['sales']:,.0f}", "unit": g0["currency"], "sub": f"归因订单 {g0['orders']:,} 单"},
            {"label": "加权 ACOS / ROAS", "value": f"{g0['acos_pct']:.2f}%", "unit": f"ROAS {g0['roas']:.2f}", "tone": "error" if g0["acos_pct"] > 35 else ("warning" if g0["acos_pct"] > 25 else "success")},
            {"label": "待审批实验单数", "value": f"{pend_exp} 单", "sub": f"当前建议 {len(data['experiments'])} 张实验单"},
        ],
        cols=4,
    )

    with st.container(border=True):
        render_section_header("近 30 天花费 vs 广告销售额 vs ACOS 走势", f"分组：{g0['currency']} / {g0['window']}（同币种同归因窗口）。")
        fig = go.Figure()
        fig.add_trace(go.Bar(x=data["days"], y=data["sales_s"], name="广告销售额", marker_color="#CBD5E1"))
        fig.add_trace(go.Bar(x=data["days"], y=data["spend_s"], name="广告花费", marker_color="#0F172A"))
        fig.add_trace(go.Scatter(x=data["days"], y=data["acos_s"], name="ACOS (%)", yaxis="y2", mode="lines", line=dict(color="#DC2626", width=2.0)))
        fig.update_layout(
            barmode="group",
            height=265,
            margin=dict(l=8, r=12, t=24, b=8),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            yaxis=dict(title=g0["currency"]),
            yaxis2=dict(title="ACOS (%)", overlaying="y", side="right", showgrid=False),
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        )
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
        render_source_strip("广告诊断测算模型", "Low", now_str)

    _render_bottom_actions(title, data["groups"], data["experiments"], role, is_erp=False)


def _render_bottom_actions(
    title: str,
    groups: list[dict],
    exps: list[dict],
    role: str,
    is_erp: bool,
    *,
    anomaly_rows: list[dict] | None = None,
    excluded_count: int = 0,
    all_invalid: bool = False,
) -> None:
    with st.container(border=True):
        b1, b2 = st.columns(2)
        md = _build_md_report(
            title, groups, exps, is_erp=is_erp,
            anomaly_rows=anomaly_rows, excluded_count=excluded_count, all_invalid=all_invalid,
        )
        b1.download_button("导出广告诊断报告 (.md)", data=md.encode("utf-8"), file_name="ads_diagnosis_report.md", mime="text/markdown", use_container_width=True)
        dup = _find_pending_ads_approval(title)
        can_submit = role in SUBMITTER_ROLES and len(exps) > 0 and dup is None and not all_invalid
        if b2.button("提交实验单至审批中心", key="ads_sum_submit", type="primary", disabled=not can_submit, use_container_width=True):
            high_risk = "高" if any(e["risk"] == "高" for e in exps) else ("中" if any(e["risk"] == "中" for e in exps) else "低")
            _submit_ads_approval(title, len(exps), high_risk, role)
            st.toast("已提交广告实验单至审批中心，左侧徽章已更新！")
            st.rerun()
        if all_invalid:
            st.caption("数据阻断：当前窗口全部记录非法，禁止生成实验单或提交审批。")
        elif dup is not None:
            st.caption(f"防重拦截：当前场景已有待审批实验单（{dup['order_id']}），请先处理后再提交。")
        elif not exps:
            st.caption("当前暂无可提交的实验单。")
        elif role not in SUBMITTER_ROLES:
            st.caption(f"当前角色「{role}」不可提交，请切换为「计划员 / 采购员 / 财务 / 管理员」。")


def _render_groups(
    groups: list[dict],
    source_label: str,
    updated_at: str,
    is_erp: bool,
    *,
    anomaly_rows: list[dict] | None = None,
) -> None:
    with st.container(border=True):
        render_section_header("第 1 步 · 广告分组与加权指标", "严格按「币种 + 归因窗口 + 站点」独立分组；缺失币种或窗口的异常行已隔离，零分母显示「未知」。")
        if not groups:
            render_state_card("暂无有效广告分组数据", "当前日期窗口无同时具备有效币种与归因窗口的记录（全部数据无效时禁止混合计算）。")
        else:
            labels = [f"{g['currency']} / {g['window']}（{g['site']}）" for g in groups]
            picked_lbl = st.selectbox("选择查看单一分组（绝不混算不同组）", ["全部分组并列展示"] + labels, key="ads_grp_filter")
            show = groups if picked_lbl == "全部分组并列展示" else [groups[labels.index(picked_lbl)]]
            rows = [
                {
                    "币种": g["currency"],
                    "归因窗口": g["window"],
                    "站点": g["site"],
                    "曝光": f"{g['impressions']:,}",
                    "点击": f"{g['clicks']:,}",
                    "CTR": f"{g['ctr_pct']:.2f}%" if g["ctr_pct"] is not None else "未知",
                    "CPC": f"{g['cpc']:.2f}" if g["cpc"] is not None else "未知",
                    "花费": f"{g['spend']:,.2f}",
                    "订单": f"{g['orders']:,}",
                    "广告销售额": f"{g['sales']:,.2f}",
                    "加权 ACOS": f"{g['acos_pct']:.2f}%" if g["acos_pct"] is not None else "未知",
                    "加权 ROAS": f"{g['roas']:.2f}" if g["roas"] is not None else "未知",
                }
                for g in show
            ]
            _scroll_hint()
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        if anomaly_rows:
            st.warning(f"已隔离异常记录 {len(anomaly_rows)} 条（缺失 currency 或 attribution_window_days，均未计入上方指标与实验单）。")
            _scroll_hint()
            st.dataframe(pd.DataFrame(anomaly_rows), use_container_width=True, hide_index=True)
        render_source_strip(source_label, "Medium" if is_erp else "Low", updated_at)


def _render_erp_keywords(snap: dict) -> None:
    kws = snap["keyword_rows"]
    with st.container(border=True):
        render_section_header("第 2 步 · 搜索词与否词排查（教学 ERP ad-traffic）", "判断阈值：高花费无转化（花费 ≥30 且订单=0）→ 建议否词；高转化低 ACOS（订单 ≥5 且 ACOS ≤20%）→ 建议放量；点击 <15 → 样本不足待观察。")
        waste = [r for r in kws if r["orders"] == 0 and r["spend"] >= 30]
        winners = [r for r in kws if r["orders"] >= 5 and r["acos_pct"] is not None and r["acos_pct"] <= 20]
        obs = [r for r in kws if r["clicks"] < 15]
        t1, t2, t3 = st.tabs([f"高花费无转化 ({len(waste)})", f"高转化低 ACOS ({len(winners)})", f"样本不足待观察 ({len(obs)})"])
        for tab, subset, tip in ((t1, waste, "建议否定精确/词组"), (t2, winners, "建议提词/温和放量"), (t3, obs, "样本不足暂观察")):
            with tab:
                if not subset:
                    st.caption("该分组暂无命中记录。")
                else:
                    subset_sorted = sorted(subset, key=lambda x: -x["spend"])[:100]
                    rows = [
                        {
                            "关键词": r["keyword"],
                            "活动": r["campaign_name"],
                            "匹配": r["match_type"],
                            "币种/窗口": f"{r['currency']}/{r['window']}",
                            "点击": r["clicks"],
                            "订单": r["orders"],
                            "花费": f"{r['spend']:.2f}",
                            "销售额": f"{r['sales']:.2f}",
                            "ACOS": f"{r['acos_pct']:.2f}%" if r["acos_pct"] is not None else "无转化",
                            "建议": tip,
                        }
                        for r in subset_sorted
                    ]
                    _scroll_hint()
                    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True, height=280)
        render_source_strip("教学 ERP ad-traffic（只读）", "Medium", snap["fetched_at"])


def _render_mock_keywords(data: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 2 步 · 搜索词与否词排查", "判断阈值：花费 ≥30 且 0 订单 → 否词；ACOS ≤20% 且订单 ≥10 → 放量；点击 <15 → 样本不足待观察。")
        if data["missing_kw"]:
            render_state_card("搜索词报告缺失", "当前未获取到搜索词明细，保持为空（不编造否词列表）。")
        else:
            rows = [
                {
                    "关键词": r["keyword"],
                    "所属活动": r["campaign"],
                    "匹配": r["match"],
                    "币种/窗口": f"{r['currency']}/{r['window']}",
                    "点击": r["clicks"],
                    "订单": r["orders"],
                    "花费": f"{r['spend']:.2f}",
                    "销售额": f"{r['sales']:.2f}",
                    "ACOS": f"{r['acos_pct']:.2f}%" if r["acos_pct"] is not None else "无转化",
                    "判断结论": r["tag"],
                }
                for r in data["keywords"]
            ]
            _scroll_hint()
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        render_source_strip("搜索词排查样例", "Low", now_str)


def _render_erp_campaigns(snap: dict) -> None:
    camps = snap["campaign_rows"]
    with st.container(border=True):
        render_section_header("第 3 步 · 活动与投放结构（教学 ERP ad-traffic）", "展示按活动与匹配类型聚合的投放表现；教学 ERP 未返回日预算上限，预算利用率如实标「待核实」。")
        if not camps:
            render_state_card("暂无活动记录", "当前窗口无 ad-traffic 活动明细。")
            return
        rows = [
            {
                "活动名称": c["campaign_name"],
                "匹配类型": c["match_type"],
                "币种/窗口": f"{c['currency']}/{c['window']}",
                "曝光": f"{c['impressions']:,}",
                "点击": f"{c['clicks']:,}",
                "花费": f"{c['spend']:,.2f}",
                "归因销售额": f"{c['sales']:,.2f}",
                "ACOS": f"{c['acos_pct']:.2f}%" if c["acos_pct"] is not None else "待核实",
                "ROAS": f"{c['roas']:.2f}" if c["roas"] is not None else "待核实",
                "预算利用率": "待核实",
                "表现评级": c["rating"],
            }
            for c in camps[:100]
        ]
        _scroll_hint()
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True, height=340)
        render_source_strip("教学 ERP ad-traffic（缺日预算上限字段）", "Medium", snap["fetched_at"])


def _render_mock_campaigns(data: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 3 步 · 活动与投放结构", "按 SP 自动 / SP 手动精准 / SP 手动广泛 / SB 展示预算、日均消耗与预算利用率。")
        rows = [
            {
                "类型": c["type"],
                "活动名称": c["name"],
                "币种": c["currency"],
                "日预算": f"{c['budget']:.2f}",
                "日均消耗": f"{c['daily_spend']:.2f}",
                "预算利用率": f"{c['util_pct']:.1f}%",
                "ACOS": f"{c['acos']:.2f}%",
                "表现评级": c["rating"],
            }
            for c in data["campaigns"]
        ]
        _scroll_hint()
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        render_source_strip("活动结构样例", "Low", now_str)


def _render_experiments(exps: list[dict], title: str, role: str, updated_at: str, is_erp: bool) -> None:
    with st.container(border=True):
        render_section_header("第 4 步 · 实验单建议（只出建议，不自动改线上投放）", "本模块仅生成可审批实验单，不会自动调用广告 API 修改线上出价或预算。")
        if not exps:
            render_state_card("暂无实验单建议", "搜索词报告缺失或当前数据未命中建议阈值。")
        else:
            for e in exps:
                rk_var = "error" if e["risk"] == "高" else ("warning" if e["risk"] == "中" else "success")
                render_html(
                    f"""
                    <div class="sa-sup-card">
                      <div class="sa-sup-top">
                        <div><b>{e["id"]}</b> · {e["target"]} {badge_html(f"{e['risk']}风险", rk_var)} {badge_html(e["window"], "neutral")}</div>
                      </div>
                      <div style="font-size:0.84rem;margin-top:0.45rem;color:#0F172A;"><b>建议动作：</b>{e["action"]}</div>
                      <div class="sa-sup-foot">
                        <span><b>预期影响：</b>{e["impact"]}</span>
                        <span><b>回滚条件：</b>{e["rollback"]}</span>
                      </div>
                    </div>
                    """
                )
        render_source_strip("教学 ERP 规则生成（仅草稿）" if is_erp else "演示实验单规则", "Medium" if is_erp else "Low", updated_at)


def _render_erp_alerts(snap: dict) -> None:
    kws = snap["keyword_rows"]
    waste = [r for r in kws if r["orders"] == 0 and r["spend"] >= 30]
    hi_acos = [r for r in kws if r["acos_pct"] is not None and r["acos_pct"] > 35 and r["spend"] >= 30]
    with st.container(border=True):
        render_section_header("第 5 步 · 异常预警与止损（教学 ERP 扫描）", "基于 ad-traffic 当前窗口明细自动标记高花费 0 转化与 ACOS 超标项。")
        render_conclusion_banner("error", "止损预警", f"发现 {len(waste)} 条高花费无转化关键词（花费 ≥30 且订单=0）", "建议进入「4. 实验单建议」生成否词实验单并经审批后人工执行。")
        render_conclusion_banner("warning", "ACOS 偏高", f"发现 {len(hi_acos)} 条 ACOS > 35% 关键词", "建议核查 CPC、落地页转化率与否词覆盖度。")
        render_source_strip("教学 ERP 异常扫描", "Medium", snap["fetched_at"])


def _render_mock_alerts(scenario: str, data: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 5 步 · 异常预警与止损", "自动识别 ACOS 连续超标、单日烧超预算、CPC 异常飙升与报告缺失降级。")
        if scenario == "missing":
            render_conclusion_banner("warning", "数据缺失降级", "搜索词明细缺失，暂无法执行词级止损扫描", "已安全降级，未伪造异常词。")
        elif scenario == "stop_loss":
            render_conclusion_banner("error", "单日超预算", "SP-自动-主推饮水机 日均消耗 $224 / 预算 $180（124.4%）", "建议立即核查否定词并提交降竞价实验单。")
            render_conclusion_banner("error", "ACOS 连续超标", "主组 ACOS 50.4% > 35% 警戒线", "建议先停掉泛词无转化流量，再评估详情页转化。")
        else:
            render_conclusion_banner("warning", "轻度预警", "SP-手动广泛-拓展 ACOS 31.4% 略高", "建议适度下调广泛匹配出价并补充否定词。")
        render_source_strip("异常预警样例", "Low", now_str)


def _render_approvals(title: str, exps: list[dict], role: str, updated_at: str, is_erp: bool, *, all_invalid: bool = False) -> None:
    with st.container(border=True):
        render_section_header("第 6 步 · 审批与操作记录（角色权限联动）", f"当前角色：{role} ｜ 计划员/采购员/财务/管理员可提交实验单；财务/审批主管/管理员可通过或驳回；查看者仅只读。")
        dup = _find_pending_ads_approval(title)
        can_submit = role in SUBMITTER_ROLES and len(exps) > 0 and dup is None and not all_invalid
        c1, c2 = st.columns([3, 1.4])
        c1.write(f"当前批次：**{title}** ｜ 可审批实验单：**{len(exps)} 张**（仅本地演示队列，不调用线上广告 API）")
        if c2.button("提交实验单至审批中心", key="ads_risk_submit", type="primary", disabled=not can_submit, use_container_width=True):
            high_risk = "高" if any(e["risk"] == "高" for e in exps) else ("中" if any(e["risk"] == "中" for e in exps) else "低")
            _submit_ads_approval(title, len(exps), high_risk, role)
            st.toast("已提交广告实验单至审批中心，左侧徽章已更新！")
            st.rerun()

        if all_invalid:
            st.caption("数据阻断：当前窗口全部记录非法，禁止提交异常数据审批。")
        elif dup is not None:
            st.caption(f"防重拦截：当前批次已有待审批实验单（{dup['order_id']}），请先处理后再提交。")
        elif role == "查看者":
            st.caption("当前角色为「查看者」（只读），已拦截提交与审批按钮。")

        approvals: list[dict] = list(st.session_state.get("ads_approvals", []))
        if not approvals:
            render_state_card("暂无广告实验审批单", "切换为「计划员」后点击「提交实验单至审批中心」，即可体验审批流与侧栏徽章联动。")
        else:
            render_html('<div style="height:0.4rem"></div>')
            for idx, r in enumerate(approvals):
                st_var = "warning" if r["status"] == "待审批" else ("success" if r["status"] == "已通过" else "error")
                render_html(
                    f"""
                    <div class="sa-sup-card">
                      <div class="sa-sup-top">
                        <div><b>{r["order_id"]}</b> · {r["title"]} {badge_html(r["status"], st_var)}</div>
                        <div style="font-size:0.75rem;color:#64748B;">提审：{r["submitted_by"]} · {r["submitted_at"]}</div>
                      </div>
                      <div class="sa-sup-foot">
                        <span>实验单数：<b>{r["exp_count"]} 张</b></span>
                        <span>风险档位：<b>{r["risk_level"]}</b></span>
                        <span>审核人：<b>{r["reviewed_by"]}</b></span>
                      </div>
                    </div>
                    """
                )
                if r["status"] == "待审批":
                    ac1, ac2, _ = st.columns([1, 1, 3])
                    can_rev = role in APPROVER_ROLES
                    if ac1.button("通过", key=f"ads_app_ok_{idx}_{r['order_id']}", type="primary", disabled=not can_rev, use_container_width=True):
                        _review_ads_approval(r["order_id"], "已通过", role)
                        st.rerun()
                    if ac2.button("驳回", key=f"ads_app_rej_{idx}_{r['order_id']}", type="secondary", disabled=not can_rev, use_container_width=True):
                        _review_ads_approval(r["order_id"], "已驳回", role)
                        st.rerun()
                    if not can_rev:
                        st.caption("请将左侧「当前角色」切换为「财务 / 审批主管 / 管理员」以执行通过或驳回。")
        render_source_strip("广告实验审批流（本地 session_state，不修改线上投放）", "Medium" if is_erp else "Low", updated_at)
