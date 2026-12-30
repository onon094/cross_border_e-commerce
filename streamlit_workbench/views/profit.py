"""利润与对账（财务利润与对账 Agent）—— 纯文字侧栏子菜单 + 6 步全宽工作台。

数据口径说明：
- 本地样例模式：内置 4 套完整可交互月度对账与差异演示场景；
- 教学 ERP / 在线模式：只读接入教学 ERP 的 sales-report / ad-report / exchange-rates /
  accounts-payable / commercial-invoices（销售客户姓名已脱敏）；缺失的平台结算单、
  FBA 配送仓储费、头程实付与 SKU 级净利等字段如实标「演示样例」或「待核实」。
"""

from __future__ import annotations

import math
import time
from datetime import datetime

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from agent_ui import render_agent_panel
from adapters.finance_adapter import fetch_erp_finance_snapshot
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

PROFIT_STAGES: list[tuple[str, str]] = [
    ("revenue", "营收与回款概览"),
    ("costs", "成本与费用拆解"),
    ("sku_margin", "SKU 毛利排行"),
    ("recon", "平台账单对账"),
    ("diff", "异常差异与排查"),
    ("report", "财务报表与审批"),
]
PROFIT_STAGE_LABEL = {k: v for k, v in PROFIT_STAGES}

APPROVER_ROLES = {"财务", "审批主管", "管理员"}
SUBMITTER_ROLES = {"计划员", "采购员", "财务", "管理员"}
ERP_SNAP_TTL = 600

SCENARIO_META = {
    "standard": {
        "title": "标准对账：月度结算",
        "desc": "常规月度结算节奏，存在 2 笔小额常规差异待复核。",
        "default_refund": 4.5,
        "default_ad_pct": 14.0,
        "default_fx": 7.12,
    },
    "big_diff": {
        "title": "异常场景：存在大额差异",
        "desc": "平台结算与 ERP 内部应收出现大额 FBA 多扣、退款未同步与重复扣费。",
        "default_refund": 6.8,
        "default_ad_pct": 15.0,
        "default_fx": 7.12,
    },
    "high_ad": {
        "title": "亏损预警：高广告费 SKU",
        "desc": "主力品 ACOS 飙升至 28%，触发多个贴线/亏损 SKU 预警。",
        "default_refund": 5.5,
        "default_ad_pct": 28.0,
        "default_fx": 7.12,
    },
    "missing": {
        "title": "异常降级：账单缺失",
        "desc": "平台结算账单未上传/接口缺回款字段，标「待核实」，不造假差异。",
        "default_refund": 4.5,
        "default_ad_pct": 14.0,
        "default_fx": 7.12,
    },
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


def _force_refresh_erp_fin() -> None:
    st.session_state["fin_erp_force_refresh"] = True


def _load_erp_fin_snapshot() -> dict:
    now_ts = time.time()
    cached = st.session_state.get("fin_erp_snapshot")
    force = bool(st.session_state.get("fin_erp_force_refresh", False))
    if not force and cached and now_ts < cached.get("expires_at", 0):
        return cached["data"]
    with st.spinner("正在只读同步教学 ERP 财务汇总、广告汇总、汇率、应付账款与发票…"):
        snap = fetch_erp_finance_snapshot(timeout_seconds=12.0)
    st.session_state["fin_erp_snapshot"] = {"data": snap, "expires_at": now_ts + ERP_SNAP_TTL}
    st.session_state["fin_erp_force_refresh"] = False
    return snap


def _build_mock_model(scenario: str, refund_pct: float, ad_pct: float, fx_rate: float) -> dict:
    """构建结构一致的月度利润与对账演示样例（精确计算，缺账单场景保持 None）。"""
    missing_bill = scenario == "missing"
    base_sales = 128500.00
    reserve_usd = 8400.00 if not missing_bill else None
    refund_usd = round(base_sales * refund_pct / 100.0, 2)
    referral_usd = round(base_sales * 0.15, 2)
    fba_usd = 21800.00
    storage_usd = 2950.00
    freight_usd = 11400.00
    cogs_cny = 238000.00
    cogs_usd = round(cogs_cny / fx_rate, 2)
    ad_usd = round(base_sales * ad_pct / 100.0, 2)
    total_cost_usd = round(cogs_usd + freight_usd + referral_usd + fba_usd + storage_usd + ad_usd + refund_usd, 2)
    net_profit_usd = round(base_sales - total_cost_usd, 2)
    net_margin = round(net_profit_usd / base_sales * 100.0, 2)
    net_payout_usd = None if missing_bill else round(base_sales - refund_usd - referral_usd - fba_usd - storage_usd - ad_usd - reserve_usd, 2)

    months = ["7月", "8月", "9月", "10月", "11月", "12月"]
    rev_series = [94200, 102800, 108400, 116500, 121900, base_sales]
    cost_series = [round(r * (total_cost_usd / base_sales) * (0.98 + i * 0.004), 2) for i, r in enumerate(rev_series)]
    prof_series = [round(r - c, 2) for r, c in zip(rev_series, cost_series)]

    period_rows = [
        {"周期": "2026-10", "站点": "US 美国站", "销售额(USD)": 41200.0, "退款额(USD)": round(41200.0 * refund_pct / 100.0, 2), "平台预留金(USD)": None if missing_bill else 2700.0},
        {"周期": "2026-11", "站点": "US 美国站", "销售额(USD)": 43800.0, "退款额(USD)": round(43800.0 * refund_pct / 100.0, 2), "平台预留金(USD)": None if missing_bill else 2850.0},
        {"周期": "2026-12", "站点": "US 美国站", "销售额(USD)": 43500.0, "退款额(USD)": round(43500.0 * refund_pct / 100.0, 2), "平台预留金(USD)": None if missing_bill else 2850.0},
    ]
    for pr in period_rows:
        if pr["平台预留金(USD)"] is None:
            pr["净回款(USD)"] = None
        else:
            pr["净回款(USD)"] = round(pr["销售额(USD)"] - pr["退款额(USD)"] - pr["销售额(USD)"] * (0.15 + ad_pct / 100.0) - pr["销售额(USD)"] * 0.19 - pr["平台预留金(USD)"], 2)

    sku_raw = [
        ("PF-24L-WHT", "2.4L 静音宠物饮水机（白）", 1680, 29.99, 68.0, 5.5, 2.2),
        ("PF-32L-SS", "3.2L 不锈钢饮水机", 920, 35.99, 99.0, 6.2, 2.8),
        ("PF-FLT-08", "专用活性炭滤芯（8片装）", 2150, 14.99, 12.5, 3.8, 0.7),
        ("PF-PMP-01", "备用静音水泵", 430, 16.99, 16.0, 4.1, 0.9),
    ]
    sku_rows = []
    for sku, name, qty, unit_p, cny_cost, fba_u, frt_u in sku_raw:
        rev = round(qty * unit_p, 2)
        ad_u = unit_p * ad_pct / 100.0
        ref_u = unit_p * 0.15
        refnd_u = unit_p * refund_pct / 100.0
        unit_tot = (cny_cost / fx_rate) + fba_u + frt_u + ref_u + ad_u + refnd_u + 0.65
        tot_cost = round(unit_tot * qty, 2)
        unit_net = round(unit_p - unit_tot, 2)
        m_pct = round(unit_net / unit_p * 100.0, 2)
        flag = "亏损" if unit_net < 0 else ("贴线 (<15%)" if m_pct < 15 else ("偏低 (<25%)" if m_pct < 25 else "健康"))
        sku_rows.append(
            {
                "SKU": sku,
                "商品名称": name,
                "销量": qty,
                "销售额(USD)": rev,
                "总成本(USD)": tot_cost,
                "单件净利(USD)": unit_net,
                "净利率": m_pct,
                "毛利预警": flag,
            }
        )
    sku_rows.sort(key=lambda x: x["净利率"])

    if missing_bill:
        recon_rows: list[dict] = []
        diff_rows: list[dict] = []
    elif scenario == "big_diff":
        recon_rows = [
            {"结算批次": "SET-202612-A", "订单/单据数": 1420, "平台结算单(USD)": 41850.00, "ERP 应收(USD)": 43200.00, "差异(USD)": -1350.00, "状态": "大额差异"},
            {"结算批次": "SET-202612-B", "订单/单据数": 1280, "平台结算单(USD)": 39420.00, "ERP 应收(USD)": 39420.00, "差异(USD)": 0.00, "状态": "已匹配"},
            {"结算批次": "SET-202612-C", "订单/单据数": 1150, "平台结算单(USD)": 35210.00, "ERP 应收(USD)": 36890.00, "差异(USD)": -1680.00, "状态": "大额差异"},
            {"结算批次": "SET-202612-D", "订单/单据数": 980, "平台结算单(USD)": 10680.00, "ERP 应收(USD)": 11260.00, "差异(USD)": -580.00, "状态": "待核对"},
        ]
        diff_rows = [
            {"类型": "退款未同步", "关联单号": "SET-202612-A", "金额(USD)": -1350.00, "严重度": "高", "处理建议": "核对 Amazon 退货报表与 ERP sales-returns 状态，补记退款冲销。"},
            {"类型": "FBA 运费多扣", "关联单号": "SET-202612-C", "金额(USD)": -1120.00, "严重度": "高", "处理建议": "复测重泡尺寸档位，在后台发起 FBA 费用重测申诉 (Case)。"},
            {"类型": "重复扣费", "关联单号": "SET-202612-C", "金额(USD)": -560.00, "严重度": "高", "处理建议": "按 Transaction ID 去重校验广告扣款/仓储费账单并申请退回。"},
            {"类型": "汇损偏差", "关联单号": "SET-202612-D", "金额(USD)": -580.00, "严重度": "中", "处理建议": "对比实际结算牌价与预算汇率（当前参考 7.12），计入汇兑损益科目。"},
        ]
    else:
        recon_rows = [
            {"结算批次": "SET-202612-A", "订单/单据数": 1420, "平台结算单(USD)": 42980.00, "ERP 应收(USD)": 43200.00, "差异(USD)": -220.00, "状态": "待核对"},
            {"结算批次": "SET-202612-B", "订单/单据数": 1280, "平台结算单(USD)": 39420.00, "ERP 应收(USD)": 39420.00, "差异(USD)": 0.00, "状态": "已匹配"},
            {"结算批次": "SET-202612-C", "订单/单据数": 1150, "平台结算单(USD)": 36890.00, "ERP 应收(USD)": 36890.00, "差异(USD)": 0.00, "状态": "已匹配"},
            {"结算批次": "SET-202612-D", "订单/单据数": 980, "平台结算单(USD)": 11145.00, "ERP 应收(USD)": 11260.00, "差异(USD)": -115.00, "状态": "待核对"},
        ]
        diff_rows = [
            {"类型": "退款未同步", "关联单号": "SET-202612-A", "金额(USD)": -220.00, "严重度": "中", "处理建议": "等待次日结算增量同步，如超过 48h 仍不一致则手工核销。"},
            {"类型": "汇损偏差", "关联单号": "SET-202612-D", "金额(USD)": -115.00, "严重度": "低", "处理建议": "实际结汇与预算汇率存在小幅滑点，计入财务费用—汇兑损益。"},
        ]

    matched_cnt = sum(1 for r in recon_rows if r["状态"] == "已匹配")
    pending_cnt = sum(1 for r in recon_rows if r["状态"] != "已匹配")
    diff_total = round(sum(r["差异(USD)"] for r in recon_rows), 2) if recon_rows else None

    return {
        "missing_bill": missing_bill,
        "sales_usd": base_sales,
        "refund_usd": refund_usd,
        "reserve_usd": reserve_usd,
        "net_payout_usd": net_payout_usd,
        "referral_usd": referral_usd,
        "fba_usd": fba_usd,
        "storage_usd": storage_usd,
        "freight_usd": freight_usd,
        "cogs_cny": cogs_cny,
        "cogs_usd": cogs_usd,
        "ad_usd": ad_usd,
        "total_cost_usd": total_cost_usd,
        "net_profit_usd": net_profit_usd,
        "net_margin": net_margin,
        "months": months,
        "rev_series": rev_series,
        "cost_series": cost_series,
        "prof_series": prof_series,
        "period_rows": period_rows,
        "sku_rows": sku_rows,
        "recon_rows": recon_rows,
        "diff_rows": diff_rows,
        "matched_cnt": matched_cnt,
        "pending_cnt": pending_cnt,
        "diff_total": diff_total,
    }


def _find_pending_fin_approval(title: str) -> dict | None:
    return next(
        (r for r in st.session_state.get("fin_approvals", []) if r["status"] == "待审批" and r["title"] == title),
        None,
    )


def _submit_fin_approval(title: str, diff_cnt: int, diff_total: float | None, role: str) -> None:
    diff_str = f"${diff_total:,.2f}" if diff_total is not None else "待核实"
    submit_workbench_approval(
        st.session_state,
        source_module="profit",
        order_prefix="FIN-REV",
        title=title,
        role=role,
        idempotency_key=f"fin:{title}:{diff_cnt}:{diff_str}",
        risk_level="high" if (diff_total is not None and abs(diff_total) >= 1000) else "medium",
        amount_display=diff_str,
        extra_fields={
            "action_type": "异常差异复核（模拟财务审批）",
            "data_source_tag": "混合数据" if ("教学" in str(st.session_state.get("data_mode", "")) or "在线" in str(st.session_state.get("data_mode", ""))) else "本地演示样例",
            "data_source": "本地演示样例（月度回款/差异为演示测算，非教学 ERP 真实账单）",
            "data_mode": "模拟审批（本地会话）",
            "target_ref": f"差异 {diff_cnt} 笔",
            "submit_reason": f"发现 {diff_cnt} 笔待核对账单差异，合计 {diff_str}，申请人工复核",
            "basis_summary": f"月度对账演示测算：待核对 {diff_cnt} 笔 / 差异 {diff_str}（无真实结算账单）",
            "evidence_refs": [f"FIN_DEMO:{title}"],
            "advice_summary": "规则建议（未调用模型）：核查平台结算单与 ERP 差异明细后再做账务处理。",
            "calc_basis": {"diff_count": diff_cnt, "diff_amount": diff_str, "note": "演示测算，非真实结算单"},
            "raw_snapshot": {"title": title, "diff_count": diff_cnt, "diff_amount": diff_str, "data_mode": st.session_state.get("data_mode")},
            "diff_count": diff_cnt,
            "diff_amount": diff_str,
        },
    )


def _review_fin_approval(order_id: str, new_status: str, reviewer: str) -> None:
    act = "approve" if new_status == "已通过" else "reject"
    review_workbench_approval(
        st.session_state,
        source_module="profit",
        order_id=order_id,
        action=act,
        reviewer_role=reviewer,
    )


def _build_four_scope_rows(period_label: str = "演示周期 / 课堂金样") -> list[dict]:
    """ACC-027 / FR-042 统一四类财务口径与扣费范围对照表（页面、导出报告与 Agent 回答同源）。"""
    return [
        {
            "口径": "订单额",
            "业务含义": "标价下单总额（未扣折扣/退款/费用）",
            "计算公式": "Σ(商品标价 × 下单数量)",
            "数据来源": "订单明细（演示样例 / ERP sales-report 原始额）",
            "统计期间": period_label,
            "退款": "未扣",
            "平台佣金": "未扣",
            "FBA配送费": "未扣",
            "广告费": "未扣",
            "采购成本": "未扣",
            "物流成本": "未扣",
            "预留金": "未扣",
            "缺失字段及限制": "不可直接作为现金回款或利润使用",
        },
        {
            "口径": "净实收",
            "业务含义": "扣除折扣与已发生退款后的净销售收入",
            "计算公式": "订单额 − 折扣 − 退款（退款仅扣一次）",
            "数据来源": "订单与退款记录（演示样例 / 课堂金样）",
            "统计期间": period_label,
            "退款": "已扣",
            "平台佣金": "未扣",
            "FBA配送费": "未扣",
            "广告费": "未扣",
            "采购成本": "未扣",
            "物流成本": "未扣",
            "预留金": "未扣",
            "缺失字段及限制": "未扣平台费/履约费/采购成本；退款缺明细时标「待核实」",
        },
        {
            "口径": "贡献利润",
            "业务含义": "净销售扣除直接成本与平台/履约/广告费后的经营贡献",
            "计算公式": "净销售 − 商品采购成本 − 平台佣金 − FBA/履约费 − 广告费",
            "数据来源": "profit_reconciliation.profit_bridge（Decimal 定点数）",
            "统计期间": period_label,
            "退款": "已扣",
            "平台佣金": "已扣",
            "FBA配送费": "已扣",
            "广告费": "已扣",
            "采购成本": "已扣",
            "物流成本": "未知（视是否单列头程，不按 0）",
            "预留金": "未扣",
            "缺失字段及限制": "缺采购成本或汇率来源即停止，严禁按 0 计算完整利润",
        },
        {
            "口径": "平台结算金额",
            "业务含义": "平台结算账单实际打款/净回款金额（与经营利润独立核算）",
            "计算公式": "结算期销售收款 − 退款 − 佣金 − FBA/仓储 − 广告扣款 − 预留金",
            "数据来源": "平台结算账单（教学 ERP 暂缺结算明细接口）",
            "统计期间": period_label,
            "退款": "已扣",
            "平台佣金": "已扣",
            "FBA配送费": "已扣",
            "广告费": "已扣（账单扣款口径）",
            "采购成本": "未扣",
            "物流成本": "未扣",
            "预留金": "已扣",
            "缺失字段及限制": "缺少结算明细时保持「待核实」，禁止虚构实际结算金额",
        },
    ]


def _compute_classroom_goldens() -> dict:
    """复用原后端领域函数复算 ACC-028（850 / 300 / 35.29%）与 ACC-030（82.73%）。"""
    from ecommerce_agent_platform.context.profit_reconciliation.application.service import (
        classroom_two_sku_rows,
    )
    from ecommerce_agent_platform.context.profit_reconciliation.domain.money import (
        format_amount,
        format_rate_percent,
    )
    from ecommerce_agent_platform.context.profit_reconciliation.domain.profit_bridge import (
        aggregate_sku_profits,
        classroom_sample_bridge,
    )

    single = classroom_sample_bridge()
    multi = aggregate_sku_profits(classroom_two_sku_rows())
    return {
        "order_amount": format_amount(single.order_amount),
        "discount": format_amount(single.discount),
        "refund": format_amount(single.refund),
        "net_sales": format_amount(single.net_sales),
        "contribution_profit": format_amount(single.contribution_profit),
        "contribution_rate": format_rate_percent(single.contribution_rate),
        "multi_net_sales": format_amount(multi.net_sales),
        "multi_profit": format_amount(multi.contribution_profit),
        "multi_rate": format_rate_percent(multi.contribution_rate),
    }


def _render_four_scope_section(now_str: str) -> None:
    g = _compute_classroom_goldens()
    scope_rows = _build_four_scope_rows()
    with st.container(border=True):
        render_section_header(
            "财务口径与扣费范围对照表（FR-042 · 四类口径）",
            "任何涉及「利润」的汇总必须附本对照表；未知项严禁按 0 处理，缺结算明细严禁虚构实际结算金额，缺采购成本严禁按 0 计算完整利润。",
        )
        _scroll_hint()
        st.dataframe(pd.DataFrame(scope_rows), use_container_width=True, hide_index=True)
        render_kpi_grid(
            [
                {"label": "课堂金样净销售 (ACC-028)", "value": g["net_sales"], "sub": f"订单额 {g['order_amount']} − 折扣 {g['discount']} − 退款 {g['refund']}"},
                {"label": "课堂贡献利润", "value": g["contribution_profit"], "sub": "已扣采购成本/平台费/履约费/广告费"},
                {"label": "课堂贡献利润率", "value": g["contribution_rate"], "sub": "Decimal 定点数精确核算", "tone": "success"},
                {"label": "多 SKU 合计贡献率 (ACC-030)", "value": g["multi_rate"], "sub": f"先合计再相除（{g['multi_profit']} / {g['multi_net_sales']}），非行均值 50%", "tone": "info"},
            ],
            cols=4,
        )
        render_source_strip("profit_reconciliation.domain.profit_bridge（课堂金样 · 非真实结算）", "High", now_str)


def _build_md_report(scenario: str, model: dict, refund_pct: float, ad_pct: float, fx_rate: float, erp_snap: dict | None) -> str:
    payout_md = "待核实（账单缺失）" if model["net_payout_usd"] is None else f"${model['net_payout_usd']:,.2f}"
    diff_md = "待核实" if model["diff_total"] is None else f"${model['diff_total']:,.2f}"
    lines = [
        f"# 利润与对账报告：{SCENARIO_META[scenario]['title']}",
        "",
        f"- 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"- 参数假设：退款率 {refund_pct:.1f}% ｜ 广告占比 {ad_pct:.1f}% ｜ 参考汇率 1 USD = {fx_rate:.2f} CNY",
        f"- 数据口径：{'教学 ERP（只读汇总，分币种）与本地演示样例严格分区展示，禁止混加' if erp_snap else '仅本地演示样例（未连接教学 ERP）'}",
        "",
    ]
    if erp_snap and erp_snap.get("ok"):
        lines += [
            "## 一、教学 ERP（只读汇总 · 分币种，非演示）",
            f"- 销售订单数：{erp_snap.get('sales_source_count', '待核实')}｜汇率：{erp_snap.get('fx_rate') or '待核实'}（生效 {erp_snap.get('fx_date') or '待核实'}）",
        ]
        for m in erp_snap.get("sales_metrics") or []:
            lines.append(f"- 销售汇总 · {m[0]}：{m[1]}（{m[2] if len(m) > 2 else '—'}）")
        for m in erp_snap.get("ad_metrics") or []:
            lines.append(f"- 广告全周期汇总 · {m[0]}：{m[1]}（{m[2] if len(m) > 2 else '—'}）")
        lines.append("")
    lines += [
        "## 二、月度损益与对账测算（本地演示样例，USD，非 ERP 真实结算）",
        f"- 总销售额（演示）：${model['sales_usd']:,.2f}",
        f"- 综合净回款（演示）：{payout_md}",
        f"- 总成本与费用（演示）：${model['total_cost_usd']:,.2f}",
        f"- 估算净利润（演示）：${model['net_profit_usd']:,.2f}（净利率 {model['net_margin']:.2f}%）",
        f"- 对账差异（演示）：{model['pending_cnt']} 笔待核对（差异合计 {diff_md}）",
        "",
        "## 三、异常差异清单（本地演示样例）",
        "",
        "| 类型 | 关联单号 | 金额(USD) | 严重度 | 处理建议 |",
        "|---|---|---:|---|---|",
    ]
    if model["diff_rows"]:
        for d in model["diff_rows"]:
            lines.append(f"| {d['类型']} | {d['关联单号']} | {d['金额(USD)']:,.2f} | {d['严重度']} | {d['处理建议']} |")
    else:
        lines.append("| — | — | 待核实 | — | 账单缺失或暂无差异 |")
    g = _compute_classroom_goldens()
    lines += [
        "",
        "## 四、财务口径与扣费范围对照表（FR-042）",
        "",
        "| 口径 | 业务含义 | 计算公式 | 退款 | 平台佣金 | FBA配送费 | 广告费 | 采购成本 | 物流成本 | 预留金 | 缺失字段及限制 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for sr in _build_four_scope_rows():
        lines.append(
            f"| {sr['口径']} | {sr['业务含义']} | {sr['计算公式']} | {sr['退款']} | {sr['平台佣金']} | {sr['FBA配送费']} | {sr['广告费']} | {sr['采购成本']} | {sr['物流成本']} | {sr['预留金']} | {sr['缺失字段及限制']} |"
        )
    lines += [
        "",
        f"- 课堂金样核验（ACC-028）：订单额 {g['order_amount']} − {g['discount']} − {g['refund']} = 净销售 {g['net_sales']}，贡献利润 {g['contribution_profit']}，贡献利润率 {g['contribution_rate']}。",
        f"- 多 SKU 合计核验（ACC-030）：合计净销售 {g['multi_net_sales']}，贡献利润 {g['multi_profit']}，合计贡献率 {g['multi_rate']}（先合计再相除，非行均值 50%）。",
        "",
        "> 说明：演示测算部分绝不代表教学 ERP 或真实店铺结算数据；全程只读，不修改 ERP 账务或发起真实核销。",
    ]
    return "\n".join(lines) + "\n"


def render_profit() -> None:
    st.session_state.setdefault("fin_scenario", "standard")
    st.session_state.setdefault("fin_selected_section", "summary")
    st.session_state.setdefault("fin_refund_pct", 4.5)
    st.session_state.setdefault("fin_ad_pct", 14.0)
    st.session_state.setdefault("fin_fx_rate", 7.12)
    st.session_state.setdefault("fin_approvals", [])

    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    is_erp = "教学" in mode or "在线" in mode or "真实" in mode
    role = st.session_state.get("user_role", "计划员")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    render_page_header(
        "利润与对账",
        "围绕「营收回款 → 成本费用拆解 → SKU 毛利 → 平台对账 → 异常排查 → 财务复核审批」形成财务闭环。",
        badges=[("教学 ERP（只读）+ 演示补齐" if is_erp else "本地样例（推荐）", "success" if is_erp else "info"), (f"当前角色：{role}", "neutral")],
    )
    from linked_store import module_panel
    module_panel("profit")

    erp_snap = None
    if is_erp:
        from ui_components import render_online_handoff
        render_online_handoff()
        erp_snap = _load_erp_fin_snapshot()
        if erp_snap.get("ok"):
            bl, br = st.columns([4.4, 1.1])
            with bl:
                chips = "".join(
                    [
                        badge_html("教学 ERP 只读汇总已连接", "success"),
                        badge_html(f"销售订单 {erp_snap['sales_source_count']:,} 笔" if erp_snap.get("sales_source_count") else "销售汇总已接", "neutral"),
                        badge_html(f"广告汇总 {erp_snap['ad_source_count'] or 0} 条", "neutral"),
                        badge_html(f"汇率 {erp_snap['fx_rate']:.2f}" if erp_snap.get("fx_rate") else "汇率待核实", "neutral"),
                        badge_html(f"应付 {_fmt(erp_snap.get('ap_total'))} 条 / 发票 {_fmt(erp_snap.get('inv_total'))} 张", "neutral"),
                    ]
                )
                render_html(
                    f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;padding:0.15rem 0 0.4rem 0;">'
                    f'{chips}<span style="font-size:0.75rem;color:#64748B;">同步时间 {erp_snap["fetched_at"]} · 耗时 {erp_snap["elapsed_ms"]} ms</span></div>'
                )
            br.button("刷新教学 ERP", on_click=_force_refresh_erp_fin, use_container_width=True, key="fin_erp_refresh")
            if erp_snap.get("errors"):
                st.warning("部分接口异常（其余正常）：" + "；".join(f"{k}: {v}" for k, v in erp_snap["errors"].items()))
        else:
            render_conclusion_banner("warning", "教学 ERP 读取失败", "回退为本地样例展示", erp_snap.get("error") or "未知错误")
            erp_snap = None

    # 快捷体验按钮（2×2 两行排布，防截断）+ 交互参数
    with st.container(border=True):
        st.caption("一键体验场景（点击切换月度对账、大额差异、高广告亏损与账单缺失）：")
        preset_keys = ["standard", "big_diff", "high_ad", "missing"]
        r1 = st.columns(2)
        r2 = st.columns(2)
        for col, pk in zip(list(r1) + list(r2), preset_keys):
            meta = SCENARIO_META[pk]
            is_act = st.session_state["fin_scenario"] == pk
            if col.button(meta["title"], key=f"fin_pre_{pk}", type="primary" if is_act else "secondary", use_container_width=True):
                st.session_state["fin_scenario"] = pk
                st.session_state["fin_refund_pct"] = meta["default_refund"]
                st.session_state["fin_ad_pct"] = meta["default_ad_pct"]
                st.session_state["fin_fx_rate"] = meta["default_fx"]
                st.rerun()

        render_html('<div style="height:0.35rem"></div>')
        pc1, pc2, pc3 = st.columns(3)
        refund_pct = float(pc1.slider("退款率 (%)", 0.0, 20.0, step=0.5, key="fin_refund_pct"))
        ad_pct = float(pc2.slider("广告占比 (%)", 0.0, 40.0, step=1.0, key="fin_ad_pct"))
        fx_rate = float(pc3.number_input("参考汇率 (1 USD → CNY)", min_value=5.0, max_value=10.0, step=0.05, key="fin_fx_rate"))

    scenario = st.session_state["fin_scenario"]
    model = _build_mock_model(scenario, refund_pct, ad_pct, fx_rate)
    sel = st.session_state.get("fin_selected_section", "summary")

    if sel == "summary" or sel not in PROFIT_STAGE_LABEL:
        _render_summary(scenario, model, refund_pct, ad_pct, fx_rate, erp_snap, role, now_str)
    elif sel == "revenue":
        _render_revenue(model, fx_rate, erp_snap, now_str)
    elif sel == "costs":
        _render_costs(model, refund_pct, ad_pct, fx_rate, erp_snap, now_str)
    elif sel == "sku_margin":
        _render_sku_margin(model, now_str)
    elif sel == "recon":
        _render_recon(model, erp_snap, now_str)
    elif sel == "diff":
        _render_diff(model, now_str)
    elif sel == "report":
        _render_report_and_approval(scenario, model, refund_pct, ad_pct, fx_rate, erp_snap, role, now_str)

    _render_fx_guard_sandbox()

    render_agent_panel(
        "profit",
        page_context={
            "model": model,
            "erp_snap": erp_snap,
            "ad_pct": ad_pct,
            "data_source": "混合数据" if erp_snap else "本地演示样例",
        },
        examples=[
            "这个月到底赚了多少钱？",
            "哪些SKU净利率低于15%？",
            "如果广告费下降10%，净利润变成多少？",
            "是不是广告费太高了？",
        ],
        key_prefix="agent_ui_profit",
    )


def _render_summary(
    scenario: str,
    model: dict,
    refund_pct: float,
    ad_pct: float,
    fx_rate: float,
    erp_snap: dict | None,
    role: str,
    now_str: str,
) -> None:
    if erp_snap:
        s_map = {m[0]: m[1] for m in erp_snap.get("sales_metrics", [])}
        a_map = {m[0]: m[1] for m in erp_snap.get("ad_metrics", [])}
        render_conclusion_banner(
            "info",
            "教学 ERP 只读汇总（分币种，不混加）",
            f"销售净额：{_fmt(s_map.get('净销售额'))} ｜ 广告花费：{_fmt(a_map.get('广告花费'))}（ACOS {_fmt(a_map.get('整体 ACOS'))}）",
            f"以上来自教学 ERP 汇总接口（共 {erp_snap.get('sales_source_count', 0):,} 笔订单，汇率 {erp_snap.get('fx_rate') or '待核实'} @ {_fmt(erp_snap.get('fx_date'))}）。以下月度回款、FBA 费用拆解与对账差异因 ERP 无对应接口，以「演示样例」承接。",
        )

    if model["missing_bill"]:
        lv, btag = "error", "异常降级 · 账单缺失"
        btitle = "平台结算账单缺失，暂停输出净回款与差异总额"
        bdesc = "遵循防编造规则：缺失结算单时，回款与差异笔数均标注「待核实」，不填入 0 冒充已平账。"
    elif scenario == "big_diff":
        lv, btag = "error", f"差异预警 · {model['pending_cnt']} 笔待核对"
        btitle = f"本期发现大额对账差异 ${model['diff_total']:,.2f}，请优先排查退款与 FBA 运费"
        bdesc = "点击左侧「5. 异常差异与排查」查看原因归类，或在「6. 财务报表与审批」提交异常复核。"
    elif model["net_margin"] < 15.0:
        lv, btag = "warning", f"盈利预警 · 净利率 {model['net_margin']:.2f}%"
        btitle = f"受广告占比 {ad_pct:.1f}% 或退款率 {refund_pct:.1f}% 影响，净利率已低于 15% 安全线"
        bdesc = "建议前往「3. SKU 毛利排行」定位亏损/贴线商品并优化投放。"
    else:
        lv, btag = "success", f"演示测算 · 净利率 {model['net_margin']:.2f}%"
        btitle = f"月度利润与对账总体可控（已匹配 {model['matched_cnt']} 批 · 待核对 {model['pending_cnt']} 批）"
        bdesc = f"当前为演示样例（汇率假设 1 USD = {fx_rate:.2f} CNY）；微调上方滑块可实时重算。"

    render_conclusion_banner(lv, btag, btitle, bdesc, right_note="测算口径")

    payout_txt = f"${model['net_payout_usd']:,.0f}" if model["net_payout_usd"] is not None else "待核实"
    diff_txt = f"{model['pending_cnt']} 笔" if not model["missing_bill"] else "待核实"
    diff_sub = f"差异合计 ${model['diff_total']:,.0f}" if model["diff_total"] is not None else "账单缺失未计算"
    render_kpi_grid(
        [
            {"label": "总销售额", "value": f"${model['sales_usd']:,.0f}", "unit": "USD", "sub": f"退款率 {refund_pct:.1f}%"},
            {"label": "综合净回款", "value": payout_txt, "unit": "USD" if payout_txt != "待核实" else "", "sub": "扣除佣金/FBA/广告/退款/预留金"},
            {"label": "估算净利润 / 净利率", "value": f"${model['net_profit_usd']:,.0f}", "unit": f"({model['net_margin']:.2f}%)", "sub": f"参考汇率 {fx_rate:.2f}", "tone": "error" if model["net_profit_usd"] < 0 else ("warning" if model["net_margin"] < 15 else "success")},
            {"label": "对账差异笔数", "value": diff_txt, "sub": diff_sub, "tone": "error" if scenario == "big_diff" else ("warning" if model["pending_cnt"] > 0 or model["missing_bill"] else "success")},
        ],
        cols=4,
    )

    with st.container(border=True):
        render_section_header("营收 vs 费用 vs 净利润趋势（近 6 个月）", "单位：USD；随上方退款率、广告占比、汇率实时联动。")
        fig = go.Figure()
        fig.add_trace(go.Bar(x=model["months"], y=model["rev_series"], name="总销售额", marker_color="#CBD5E1"))
        fig.add_trace(go.Bar(x=model["months"], y=model["cost_series"], name="总成本与费用", marker_color="#64748B"))
        fig.add_trace(go.Scatter(x=model["months"], y=model["prof_series"], name="估算净利润", mode="lines+markers", line=dict(color="#0F172A", width=2.4)))
        fig.update_layout(
            barmode="group",
            height=265,
            margin=dict(l=8, r=12, t=24, b=8),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
            yaxis_title="USD",
        )
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
        render_source_strip("月度损益测算模型", "Low", now_str)

    _render_four_scope_section(now_str)

    with st.container(border=True):
        b1, b2 = st.columns(2)
        md = _build_md_report(scenario, model, refund_pct, ad_pct, fx_rate, erp_snap)
        b1.download_button(
            "导出对账报告 (.md)",
            data=md.encode("utf-8"),
            file_name=f"finance_recon_{scenario}.md",
            mime="text/markdown",
            use_container_width=True,
        )
        dup = _find_pending_fin_approval(SCENARIO_META[scenario]["title"])
        can_submit = role in SUBMITTER_ROLES and not model["missing_bill"] and dup is None
        if b2.button("提交异常复核至审批中心", key="fin_sum_submit", type="primary", disabled=not can_submit, use_container_width=True):
            _submit_fin_approval(SCENARIO_META[scenario]["title"], model["pending_cnt"], model["diff_total"], role)
            st.toast("已提交财务异常复核单，左侧「审批中心」徽章已更新！")
            st.rerun()
        if dup is not None:
            st.caption(f"防重拦截：当前场景已有待审批复核单（{dup['order_id']}），请先处理后再提交。")
        elif model["missing_bill"]:
            st.caption("账单缺失，暂不可提交异常复核单。")
        elif role not in SUBMITTER_ROLES:
            st.caption(f"当前角色「{role}」不可提交，请切换为「计划员 / 采购员 / 财务 / 管理员」。")


def _render_revenue(model: dict, fx_rate: float, erp_snap: dict | None, now_str: str) -> None:
    if erp_snap and erp_snap.get("sales_metrics"):
        with st.container(border=True):
            render_section_header("教学 ERP（只读）· 销售汇总（分币种）", f"来源：/api/v1/sales-report ｜ 汇率：{erp_snap.get('fx_rate') or '待核实'}（生效 {_fmt(erp_snap.get('fx_date'))}，{_fmt(erp_snap.get('fx_reason'))}）")
            m_df = pd.DataFrame(erp_snap["sales_metrics"], columns=["指标", "数值", "口径说明"])
            st.dataframe(m_df, use_container_width=True, hide_index=True)
            if erp_snap.get("sales_rows"):
                st.caption(f"以下展示最近 30 条日期/币种汇总（全量共 {len(erp_snap['sales_rows'])} 条）：")
                _scroll_hint()
                rows_disp = [
                    {
                        "期间": r["period"],
                        "币种": r["currency"],
                        "订单数": r["orders"],
                        "净销售额": f"{r['net_sales']:,.2f}" if r["net_sales"] is not None else "待核实",
                        "店铺": _fmt(r["stores"]),
                    }
                    for r in erp_snap["sales_rows"][:30]
                ]
                st.dataframe(pd.DataFrame(rows_disp), use_container_width=True, hide_index=True, height=260)
            render_source_strip("教学 ERP sales-report / exchange-rates", "Medium", erp_snap["fetched_at"])

    with st.container(border=True):
        render_section_header("第 1 步 · 营收与回款概览", f"汇率假设：1 USD = {fx_rate:.2f} CNY（非实时结算牌价）；账单缺失时预留金与净回款标「待核实」。")
        rows = []
        for r in model["period_rows"]:
            rows.append(
                {
                    "周期": r["周期"],
                    "站点": r["站点"],
                    "销售额(USD)": f"{r['销售额(USD)']:,.2f}",
                    "退款额(USD)": f"{r['退款额(USD)']:,.2f}",
                    "平台预留金(USD)": f"{r['平台预留金(USD)']:,.2f}" if r["平台预留金(USD)"] is not None else "待核实",
                    "净回款(USD)": f"{r['净回款(USD)']:,.2f}" if r["净回款(USD)"] is not None else "待核实",
                    "折合净回款(CNY)": f"¥{r['净回款(USD)'] * fx_rate:,.2f}" if r["净回款(USD)"] is not None else "待核实",
                }
            )
        _scroll_hint()
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        render_source_strip("月度回款样例（平台结算未接入）", "Low", now_str)

    _render_four_scope_section(now_str)


def _render_costs(model: dict, refund_pct: float, ad_pct: float, fx_rate: float, erp_snap: dict | None, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 2 步 · 成本与费用拆解（实时联动）", f"当前参数：退款率 {refund_pct:.1f}% · 广告占比 {ad_pct:.1f}% · 汇率 {fx_rate:.2f}（在顶部滑块调整）。")
        items = [
            ("采购成本 (COGS)", model["cogs_usd"], f"¥{model['cogs_cny']:,.0f} ÷ {fx_rate:.2f}"),
            ("头程运费", model["freight_usd"], "演示估算"),
            ("平台佣金 (15%)", model["referral_usd"], "按销售额 15%"),
            ("FBA 配送费", model["fba_usd"], "演示估算"),
            ("月度仓储费", model["storage_usd"], "演示估算"),
            (f"广告费 ({ad_pct:.1f}%)", model["ad_usd"], "随滑块重算"),
            (f"退款损失 ({refund_pct:.1f}%)", model["refund_usd"], "随滑块重算"),
        ]
        render_kpi_grid(
            [
                {"label": "总销售额", "value": f"${model['sales_usd']:,.0f}", "unit": "USD"},
                {"label": "成本费用合计", "value": f"${model['total_cost_usd']:,.0f}", "unit": "USD"},
                {"label": "估算净利润", "value": f"${model['net_profit_usd']:,.0f}", "unit": "USD", "tone": "error" if model["net_profit_usd"] < 0 else "success"},
                {"label": "估算净利率", "value": f"{model['net_margin']:.2f}%", "tone": "error" if model["net_margin"] < 0 else ("warning" if model["net_margin"] < 15 else "success")},
            ],
            cols=4,
        )
        fig = go.Figure(
            go.Bar(
                x=[x[0] for x in items],
                y=[x[1] for x in items],
                text=[f"${x[1]:,.0f}" for x in items],
                textposition="outside",
                marker_color="#0F172A",
            )
        )
        fig.update_layout(
            height=265,
            margin=dict(l=8, r=12, t=24, b=8),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            yaxis_title="USD",
        )
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})

        tbl = [{"费用项": k, "金额(USD)": f"${v:,.2f}", "占销售额比": f"{v / model['sales_usd'] * 100:.2f}%", "口径说明": note} for k, v, note in items]
        st.dataframe(pd.DataFrame(tbl), use_container_width=True, hide_index=True)
        if erp_snap and erp_snap.get("ad_metrics"):
            a_map = {m[0]: m[1] for m in erp_snap["ad_metrics"]}
            st.caption(f"ⓘ 参考教学 ERP ad-report 全周期汇总：广告花费 {_fmt(a_map.get('广告花费'))}、整体 ACOS {_fmt(a_map.get('整体 ACOS'))}、ROAS {_fmt(a_map.get('ROAS'))}。")
        render_source_strip("成本费用测算模型（FBA/仓储/头程实付未接入 ERP）", "Low", now_str)


def _render_sku_margin(model: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 3 步 · SKU 毛利排行", "按净利率升序排列，亏损（<0%）或贴线（<15%）SKU 排在最前便于优先排查。")
        target_line = st.number_input("目标净利率警戒线 (%)", 5.0, 50.0, 25.0, 1.0, key="fin_margin_line")
        rows = []
        low_cnt = 0
        loss_cnt = 0
        for r in model["sku_rows"]:
            m = r["净利率"]
            if m < 0:
                flag = "亏损"
                loss_cnt += 1
            elif m < 15:
                flag = "严重贴线 (<15%)"
                low_cnt += 1
            elif m < target_line:
                flag = f"低于目标 (<{target_line:.0f}%)"
                low_cnt += 1
            else:
                flag = "健康"
            rows.append(
                {
                    "SKU": r["SKU"],
                    "商品名称": r["商品名称"],
                    "销量": f"{r['销量']:,}",
                    "销售额(USD)": f"{r['销售额(USD)']:,.2f}",
                    "总成本(USD)": f"{r['总成本(USD)']:,.2f}",
                    "单件净利(USD)": f"{r['单件净利(USD)']:.2f}",
                    "净利率": f"{m:.2f}%",
                    "毛利预警": flag,
                }
            )
        if loss_cnt > 0:
            render_conclusion_banner("error", "亏损预警", f"发现 {loss_cnt} 个亏损 SKU、{low_cnt} 个贴线/低于目标 SKU", "建议优先复核广告 ACOS、采购成本与退货损耗。")
        elif low_cnt > 0:
            render_conclusion_banner("warning", "贴线提示", f"有 {low_cnt} 个 SKU 低于 {target_line:.0f}% 目标净利率", "可尝试优化投放或压低采购报价。")
        _scroll_hint()
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        render_source_strip("SKU 毛利测算样例（教学 ERP 暂无 SKU 级净利接口）", "Low", now_str)


def _render_recon(model: dict, erp_snap: dict | None, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 4 步 · 平台账单对账", "对比「平台结算单金额」vs「ERP / 内部应收金额」。教学 ERP 暂无 Amazon 结算账单与全量 AR 接口。")
        if model["missing_bill"]:
            render_state_card("账单缺失，无法执行对账", "未收到平台结算单，已匹配笔数、待核对笔数与差异总额均保持「待核实」，不填入 0 冒充平账。")
        else:
            render_kpi_grid(
                [
                    {"label": "已匹配批次", "value": f"{model['matched_cnt']} 批", "tone": "success"},
                    {"label": "待核对批次", "value": f"{model['pending_cnt']} 批", "tone": "warning" if model["pending_cnt"] > 0 else "success"},
                    {"label": "差异总额 (USD)", "value": f"${model['diff_total']:,.2f}", "tone": "error" if abs(model["diff_total"]) >= 1000 else "warning"},
                    {"label": "总核对批次", "value": f"{len(model['recon_rows'])} 批"},
                ],
                cols=4,
            )
            _scroll_hint()
            st.dataframe(pd.DataFrame(model["recon_rows"]), use_container_width=True, hide_index=True)
        render_source_strip("平台结算对账样例", "Low", now_str)

    if erp_snap and (erp_snap.get("ap_rows") or erp_snap.get("inv_rows")):
        with st.container(border=True):
            render_section_header("教学 ERP（只读）· 应付账款与商业发票样本", f"应付账款共 {_fmt(erp_snap.get('ap_total'))} 条（展示前 {len(erp_snap['ap_rows'])} 条）；商业发票共 {_fmt(erp_snap.get('inv_total'))} 张（展示前 {len(erp_snap['inv_rows'])} 张，销售客户姓名已脱敏）。")
            t1, t2 = st.tabs(["应付账款 (accounts-payable)", "商业发票 (commercial-invoices)"])
            with t1:
                if erp_snap["ap_rows"]:
                    ap_disp = [
                        {
                            "采购单号": _fmt(r["order_sn"]),
                            "供应商": _fmt(r["counterparty"]),
                            "币种": _fmt(r["currency"]),
                            "下单金额": f"{r['ordered_amount']:,.2f}" if r["ordered_amount"] is not None else "待核实",
                            "应付金额": f"{r['due_amount']:,.2f}" if r["due_amount"] is not None else "待核实",
                            "已付": f"{r['recorded_paid']:,.2f}" if r["recorded_paid"] is not None else "待核实",
                            "未付余额": f"{r['balance']:,.2f}" if r["balance"] is not None else "待核实",
                            "凭证状态": _fmt(r["evidence_status"]),
                        }
                        for r in erp_snap["ap_rows"]
                    ]
                    _scroll_hint()
                    st.dataframe(pd.DataFrame(ap_disp), use_container_width=True, hide_index=True, height=280)
            with t2:
                if erp_snap["inv_rows"]:
                    inv_disp = [
                        {
                            "发票号": _fmt(r["invoice_no"]),
                            "方向": _fmt(r["direction"]),
                            "来源单号": _fmt(r["source_order_no"]),
                            "交易方": _fmt(r["counterparty"]),
                            "币种": _fmt(r["currency"]),
                            "开票日": _fmt(r["issue_date"]),
                            "金额": f"{r['amount']:,.2f}" if r["amount"] is not None else "待核实",
                            "状态": _fmt(r["status"]),
                        }
                        for r in erp_snap["inv_rows"]
                    ]
                    _scroll_hint()
                    st.dataframe(pd.DataFrame(inv_disp), use_container_width=True, hide_index=True, height=280)
            render_source_strip("教学 ERP accounts-payable / commercial-invoices（只读，已脱敏）", "Medium", erp_snap["fetched_at"])


def _render_diff(model: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 5 步 · 异常差异与排查", "自动归类退款未同步、FBA 运费多扣、汇损偏差与重复扣费，并给出排查建议。")
        if model["missing_bill"]:
            render_state_card("账单缺失，暂无可归类差异", "待上传平台结算账单后重新执行差异归类。")
        elif not model["diff_rows"]:
            render_state_card("本期无异常差异", "所有结算批次均已匹配。")
        else:
            for d in model["diff_rows"]:
                lv = "error" if d["严重度"] == "高" else ("warning" if d["严重度"] == "中" else "info")
                render_conclusion_banner(
                    lv,
                    f"{d['类型']} · {d['严重度']}优先级",
                    f"{d['关联单号']} 差异 ${d['金额(USD)']:,.2f}",
                    d["处理建议"],
                )
        render_source_strip("差异归类样例", "Low", now_str)


def _render_report_and_approval(
    scenario: str,
    model: dict,
    refund_pct: float,
    ad_pct: float,
    fx_rate: float,
    erp_snap: dict | None,
    role: str,
    now_str: str,
) -> None:
    with st.container(border=True):
        render_section_header("第 6 步 · 财务报表与审批（角色权限联动）", f"当前角色：{role} ｜ 计划员/采购员/财务/管理员可提交复核单；财务/审批主管/管理员可通过或驳回；查看者仅只读。")
        dup = _find_pending_fin_approval(SCENARIO_META[scenario]["title"])
        can_submit = role in SUBMITTER_ROLES and not model["missing_bill"] and dup is None
        c1, c2, c3 = st.columns([2.6, 1.3, 1.3])
        pend_txt = "待核实" if model["missing_bill"] else f"{model['pending_cnt']} 笔"
        c1.write(f"当前场景：**{SCENARIO_META[scenario]['title']}** ｜ 待核对：**{pend_txt}**")
        md = _build_md_report(scenario, model, refund_pct, ad_pct, fx_rate, erp_snap)
        c2.download_button("导出报告 (.md)", data=md.encode("utf-8"), file_name=f"finance_report_{scenario}.md", mime="text/markdown", use_container_width=True)
        if c3.button("提交异常复核审批", key="fin_risk_submit", type="primary", disabled=not can_submit, use_container_width=True):
            _submit_fin_approval(SCENARIO_META[scenario]["title"], model["pending_cnt"], model["diff_total"], role)
            st.toast("已提交财务异常复核审批，左侧「审批中心」徽章已更新！")
            st.rerun()

        if dup is not None:
            st.caption(f"防重拦截：当前场景已有待审批复核单（{dup['order_id']}），请先处理后再提交。")
        elif role == "查看者":
            st.caption("当前角色为「查看者」（只读），已拦截提交与审批操作。")

        approvals: list[dict] = list(st.session_state.get("fin_approvals", []))
        if not approvals:
            render_state_card("暂无财务复核审批单", "切换为「计划员 / 财务」并点击「提交异常复核审批」，即可在本地演示审核流与侧栏徽章联动（不写入教学 ERP）。")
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
                        <span>差异笔数：<b>{r["diff_count"]} 笔</b></span>
                        <span>差异金额：<b>{r["diff_amount"]}</b></span>
                        <span>审核人：<b>{r["reviewed_by"]}</b></span>
                      </div>
                    </div>
                    """
                )
                if r["status"] == "待审批":
                    ac1, ac2, _ = st.columns([1, 1, 3])
                    can_rev = role in APPROVER_ROLES
                    if ac1.button("通过", key=f"fin_app_ok_{idx}_{r['order_id']}", type="primary", disabled=not can_rev, use_container_width=True):
                        _review_fin_approval(r["order_id"], "已通过", role)
                        st.rerun()
                    if ac2.button("驳回", key=f"fin_app_rej_{idx}_{r['order_id']}", type="secondary", disabled=not can_rev, use_container_width=True):
                        _review_fin_approval(r["order_id"], "已驳回", role)
                        st.rerun()
                    if not can_rev:
                        st.caption("请将左侧「当前角色」切换为「财务 / 审批主管 / 管理员」以执行通过或驳回。")
        render_source_strip("财务审批流程（本地 session_state，不写入教学 ERP）", "Medium", now_str)


def _render_fx_guard_sandbox() -> None:
    """ACC-029 / ACC-040：调用真实 domain.fx.convert_amount 核验缺来源/缺日期/缺汇率即停及 1400÷7=200。"""
    from datetime import date
    from decimal import Decimal
    from ecommerce_agent_platform.context.profit_reconciliation.domain.fx import convert_amount
    from ecommerce_agent_platform.context.profit_reconciliation.domain.models import FxQuote

    with st.expander("汇率来源与缺失阻断校验（ACC-029 / ACC-040 · 独立校验）", expanded=False):
        st.caption("直接调用 `profit_reconciliation.domain.fx.convert_amount`；缺来源/日期/汇率立即停止，绝不使用今天汇率或默认按 `1`。")
        c1, c2, c3 = st.columns(3)
        use_src = c1.checkbox("提供 fx_source", value=True, key="fin_fx_chk_src")
        use_dt = c2.checkbox("提供 fx_date", value=True, key="fin_fx_chk_dt")
        use_rate = c3.checkbox("提供 fx_rate (7.0)", value=True, key="fin_fx_chk_rate")

        def _eval(src_val: str | None, dt_val: date | None, rate_val: Decimal | None) -> dict:
            q = FxQuote(
                record_id="FX-SAMPLE-1", order_id=None, from_currency="USD", to_currency="CNY",
                fx_rate=rate_val, fx_direction="1 USD = rate CNY",
                fx_source=src_val, fx_date=dt_val, source="classroom_fx", is_mock=True,
            )
            r = convert_amount(Decimal("1400"), "CNY", "USD", q, source="classroom_fx", is_mock=True)
            return {
                "状态": r.status.value,
                "原币": "1400 CNY",
                "折算结果": f"{r.converted_amount:.2f} USD" if r.converted_amount is not None else "已停止（未按 1 折算）",
                "原因码": r.reason_code or "ok",
                "说明": r.message,
            }

        cur_res = _eval(
            "ECB_CLASSROOM" if use_src else None,
            date(2026, 12, 1) if use_dt else None,
            Decimal("7") if use_rate else None,
        )
        rows = [
            {"场景": "当前勾选项实时复算", **cur_res},
            {"场景": "金样：缺 fx_source", **_eval(None, date(2026, 12, 1), Decimal("7"))},
            {"场景": "金样：缺 fx_date", **_eval("ECB_CLASSROOM", None, Decimal("7"))},
            {"场景": "金样：缺 fx_rate", **_eval("ECB_CLASSROOM", date(2026, 12, 1), None)},
            {"场景": "金样：完整恢复（1400÷7=200）", **_eval("ECB_CLASSROOM", date(2026, 12, 1), Decimal("7"))},
        ]
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
