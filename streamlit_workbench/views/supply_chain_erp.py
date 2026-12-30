"""供应链与补货 — 教学 ERP（只读）视图（商品、缺货筛选、分仓明细与生效报价对比）。

严格口径：
- 全程 100% 只读，不向教学 ERP 写入采购单或发起审批；
- 统一口径为「教学 ERP（只读）/ 教学数据」，严禁把教学数据冒充真实线上经营数据；
- 已停用 / 已过期 / 未生效报价严禁参与最低价标注、单价柱状图与采购草稿试算；
- 报价记录条数与涉及供应商家数严格分开显示；
- 缺字段统一显示「待核实」，绝不把「无库存记录」混同于「可用量 = 0」。
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from adapters.supply_adapter import (
    fetch_erp_supply_snapshot,
    get_erp_env_status,
    recompute_stock_statuses,
)
from agent_ui import render_agent_panel
from ui_components import (
    badge_html,
    esc,
    render_conclusion_banner,
    render_html,
    render_kpi_grid,
    render_page_header,
    render_section_header,
    render_source_strip,
    render_state_card,
)

SNAP_TTL_SECONDS = 600  # 10 分钟内存缓存
REF_CHANNELS = {
    "ocean_std": ("海运普船", "28–35 天", 32, 11.50),
    "ocean_fast": ("海运快船（美森）", "14–18 天", 16, 21.00),
    "air": ("空派", "6–9 天", 8, 48.00),
}
_DEMO_SKU_TOKENS = ("DEMO", "TEST", "UAT", "YFD8", "演示", "测试", "隔离", "教学")


def _fmt(val: object, fallback: str = "待核实") -> str:
    if val is None:
        return fallback
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return fallback
    text = str(val).strip()
    if not text or text.lower() in {"none", "nan"}:
        return fallback
    return text


def _is_demo_sku(p: dict) -> bool:
    blob = f"{p.get('sku') or ''} {p.get('name') or ''}".upper()
    return any(tok in blob for tok in _DEMO_SKU_TOKENS)


def _scroll_hint() -> None:
    render_html('<div style="font-size:0.74rem;color:#64748B;margin:0.1rem 0 0.35rem 0;">提示：宽表格支持左右滑动/拖动查看全部列</div>')


def _go_section(section_key: str, sku: str | None = None, quote_scope: str | None = None) -> None:
    if sku:
        st.session_state["sc_selected_erp_sku"] = sku
    if quote_scope:
        st.session_state["sc_erp_sup_scope"] = quote_scope
    st.session_state["sc_selected_section"] = section_key


def _force_refresh_erp() -> None:
    st.session_state["sc_erp_force_refresh"] = True


def _load_snapshot(low_threshold: int) -> dict:
    now_ts = time.time()
    cached = st.session_state.get("sc_erp_snapshot")
    if cached and not cached["data"].get("ok") and cached["expires_at"] > now_ts + 30:
        cached = None  # Discard failures stored under the old ten-minute policy.
    force = bool(st.session_state.get("sc_erp_force_refresh", False))
    if not force and cached and now_ts < cached.get("expires_at", 0):
        snap = cached["data"]
        # 兼容旧缓存结构缺 effective_quote_count 字段时自动重拉
        if snap.get("products") and "effective_quote_count" not in snap["products"][0]:
            force = True
    if force or not cached or now_ts >= cached.get("expires_at", 0):
        with st.spinner("正在只读同步教学 ERP 商品、库存、供应商与报价…"):
            snap = fetch_erp_supply_snapshot(timeout_seconds=12.0, low_stock_threshold=low_threshold)
        failed = bool(snap.get("errors") or not snap.get("ok"))
        expiry = time.time() + (30 if failed else SNAP_TTL_SECONDS)
        st.session_state["sc_erp_snapshot"] = {"data": snap, "expires_at": expiry}
        st.session_state["sc_erp_force_refresh"] = False
    return snap


def _to_product_table_rows(items: list[dict]) -> list[dict]:
    out = []
    for p in items:
        wh_txt = "、".join(p["warehouses"][:2]) + (f" 等{len(p['warehouses'])}仓" if len(p["warehouses"]) > 2 else "") if p["warehouses"] else "待核实"
        st_txt = "、".join(p["stores"][:2]) + (f" 等{len(p['stores'])}店" if len(p["stores"]) > 2 else "") if p["stores"] else "待核实"
        q_price = f"{p['lowest_quote_price']:.2f}" if p["lowest_quote_price"] is not None else "无生效报价"
        out.append(
            {
                "SKU": p["sku"],
                "商品名称": _fmt(p["name"]),
                "类目": _fmt(p["category"]),
                "品牌": _fmt(p["brand"]),
                "库存状态": p["stock_status"],
                "库存总量": _fmt(p["total_qty"]),
                "可用量": _fmt(p["available_qty"]),
                "预留量": _fmt(p["reserved_qty"]),
                "仓库": wh_txt,
                "店铺": st_txt,
                "生效/历史报价": f"{p.get('effective_quote_count', 0)} / {p['quote_count']} 条",
                "涉及供应商": f"{p.get('quote_supplier_count', 0)} 家",
                "最低生效价": q_price,
                "币种": _fmt(p["lowest_quote_currency"]) if p["lowest_quote_price"] is not None else "—",
                "交期(天)": _fmt(p["lowest_quote_lead_days"] if p["lowest_quote_lead_days"] is not None else p["procurement_lead_days"]),
                "主供应商": _fmt(p["lowest_quote_supplier"] or p["supplier_name"]),
            }
        )
    return out


def _sku_label(p: dict) -> str:
    return (
        f"{p['sku']} · {_fmt(p['name'])}"
        f"（{p['stock_status']} · 生效 {p.get('effective_quote_count', 0)}/{p['quote_count']} 条 · {p.get('quote_supplier_count', 0)} 家供应商）"
    )


def _pick_default_sku(products: list[dict]) -> str | None:
    """优先选择非 DEMO/TEST 类的缺货教学商品，避免默认落在演示服装或测试占位 SKU 上。"""
    non_demo_oos = [p for p in products if p["stock_status"] == "缺货" and not _is_demo_sku(p)]
    if non_demo_oos:
        return non_demo_oos[0]["sku"]
    any_oos = [p for p in products if p["stock_status"] == "缺货"]
    if any_oos:
        return any_oos[0]["sku"]
    non_demo_eff = [p for p in products if p.get("effective_quote_count", 0) >= 1 and not _is_demo_sku(p)]
    if non_demo_eff:
        return non_demo_eff[0]["sku"]
    return products[0]["sku"] if products else None


def render_supply_chain_erp() -> None:
    st.session_state.setdefault("sc_selected_section", "summary")
    st.session_state.setdefault("sc_erp_low_threshold", 50)
    st.session_state.setdefault("sc_selected_erp_sku", None)
    st.session_state.setdefault("sc_real_manual_daily", 0.0)
    st.session_state.setdefault("sc_real_safety_days", 10)
    st.session_state.setdefault("sc_real_ship_days", 16)
    st.session_state.setdefault("sc_approvals", [])

    role = st.session_state.get("user_role", "计划员")
    env = get_erp_env_status()

    render_page_header(
        "供应链与补货",
        "教学 ERP（只读）接入：支持缺货/低库存/无报价风险扫描、分仓明细与生效报价对比（教学数据，仅作演示，不写入 ERP）。",
        badges=[("教学 ERP（只读）", "success"), ("教学数据 · 非线上实盘", "warning"), (f"当前角色：{role}", "neutral")],
    )

    from ui_components import render_online_handoff
    render_online_handoff()

    if not env["repo_exists"] or not env["profile_loaded"] or not env["enabled"]:
        render_conclusion_banner(
            "error",
            "教学 ERP 配置不可用",
            "未检测到已启用的教学 ERP 加密配置",
            env.get("error") or "请确认 %LOCALAPPDATA%\\ecommerce_agent_platform\\erp_credentials.dpapi 存在且已启用，或切回「本地样例（推荐）」。",
        )
        return

    low_th = int(st.session_state.get("sc_erp_low_threshold", 50))
    snap = _load_snapshot(low_th)
    if not snap.get("ok"):
        detail = snap.get("error") or "未知错误"
        if "ErpReadOnlyNetworkError" in detail:
            st.warning("暂时连不上教学 ERP。请检查网络和本机代理，恢复后点击下方按钮重新同步。")
            with st.expander("查看各接口报错"):
                st.text(detail)
        else:
            render_conclusion_banner("error", "教学 ERP 读取失败", "未能从教学 ERP 拉取商品或库存数据", detail)
        st.button("重试同步 ERP", on_click=_force_refresh_erp, type="primary")
        return

    meta = snap.get("meta", {})
    p_m = meta.get("products", {})
    i_m = meta.get("inventory", {})
    s_m = meta.get("suppliers", {})
    q_m = meta.get("supplier_quotes", {})
    all_quotes = [q for qs in snap["quotes_by_sku"].values() for q in qs]
    eff_total = sum(1 for q in all_quotes if q.get("is_effective"))
    bar_l, bar_r = st.columns([4.4, 1.1])
    with bar_l:
        badges_html = "".join(
            [
                badge_html("教学 ERP 已连接", "success"),
                badge_html(f"商品 {p_m.get('count', 0)}/{_fmt(p_m.get('total'))}", "neutral"),
                badge_html(f"库存 {i_m.get('count', 0)}/{_fmt(i_m.get('total'))}", "neutral"),
                badge_html(f"供应商 {s_m.get('count', 0)}/{_fmt(s_m.get('total'))}", "neutral"),
                badge_html(f"报价生效 {eff_total} / 共 {q_m.get('count', 0)} 条", "neutral"),
            ]
        )
        render_html(
            f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;padding:0.15rem 0 0.4rem 0;">'
            f'{badges_html}<span style="font-size:0.75rem;color:#64748B;">同步时间 {esc(snap["fetched_at"])} · 耗时 {snap["elapsed_ms"]} ms</span></div>'
        )
    bar_r.button("刷新教学 ERP", on_click=_force_refresh_erp, use_container_width=True, key="sc_erp_refresh")

    if snap.get("errors"):
        st.warning("部分接口读取异常（其余数据正常展示）：" + "；".join(f"{k}: {v}" for k, v in snap["errors"].items()))

    products = recompute_stock_statuses(snap["products"], low_th)
    sku_map = {p["sku"]: p for p in products}
    if not st.session_state.get("sc_selected_erp_sku") or st.session_state["sc_selected_erp_sku"] not in sku_map:
        st.session_state["sc_selected_erp_sku"] = _pick_default_sku(products)

    sel = st.session_state.get("sc_selected_section", "summary")
    if sel == "summary":
        _render_erp_overview(snap, products, sku_map)
    elif sel == "forecast":
        _render_erp_forecast(snap, products, sku_map)
    elif sel == "safety":
        _render_erp_safety(snap, products, sku_map)
    elif sel == "plan":
        _render_erp_plan(snap, products, low_th)
    elif sel == "logistics":
        _render_erp_logistics(snap)
    elif sel == "po":
        _render_erp_supplier_compare(snap, products, sku_map)
    elif sel == "risk":
        _render_erp_risk(snap, products, role)
    else:
        _render_erp_overview(snap, products, sku_map)

    render_agent_panel(
        "supply_chain",
        page_context={
            "erp_snap": snap,
            "is_erp": True,
            "data_source": "教学ERP只读数据",
        },
        examples=[
            "哪些SKU存在断货风险？",
            "教学 ERP 当前有哪些缺货 SKU？",
        ],
        key_prefix="agent_ui_sc_erp",
    )


def _render_erp_overview(snap: dict, products: list[dict], sku_map: dict[str, dict]) -> None:
    oos_cnt = sum(1 for p in products if p["stock_status"] == "缺货")
    low_cnt = sum(1 for p in products if p["stock_status"] == "低库存")
    no_inv_cnt = sum(1 for p in products if p["stock_status"] == "无库存记录")
    eff_sku_cnt = sum(1 for p in products if p.get("effective_quote_count", 0) >= 1)
    eff_multi_sup = sum(1 for p in products if p.get("effective_supplier_count", 0) >= 2)
    hist_multi_cnt = sum(1 for p in products if p["quote_count"] >= 2)
    low_th = int(st.session_state.get("sc_erp_low_threshold", 50))

    render_conclusion_banner(
        "info",
        "教学 ERP 只读说明",
        "当前仅接入商品、库存、供应商与报价只读数据，尚未形成补货决策闭环",
        "销量/订单、排产、头程运费与 ERP 写入未接入；历史已停用/已过期报价已自动拦截，不参与最低价与采购草稿。",
    )

    render_kpi_grid(
        [
            {"label": "教学 ERP 商品总数", "value": f"{len(products)}", "unit": "款", "sub": f"含 {len(snap['categories'])} 个类目"},
            {"label": "缺货 SKU（可用=0）", "value": f"{oos_cnt}", "unit": "款", "sub": "有库存记录且可用量为 0", "tone": "error" if oos_cnt else "success"},
            {"label": f"低库存 SKU（1–{low_th}）", "value": f"{low_cnt}", "unit": "款", "sub": f"另：无库存记录 {no_inv_cnt} 款（待核实）", "tone": "warning" if low_cnt else "default"},
            {"label": "含生效报价 SKU", "value": f"{eff_sku_cnt}", "unit": "款", "sub": f"生效多商比价 {eff_multi_sup} 款 · 历史≥2条记录 {hist_multi_cnt} 款"},
        ],
        cols=4,
    )

    with st.container(border=True):
        render_section_header("商品与缺货筛选清单（教学数据）", "默认展示「缺货与低库存」；失效报价（已停用/已过期）不计入「最低生效价」。")
        fc1, fc2, fc3, fc4 = st.columns([1.4, 1.3, 1.5, 0.9])
        status_filter = fc1.selectbox(
            "库存状态筛选",
            ["缺货与低库存", "仅缺货（可用=0）", "仅低库存", "无库存记录（待核实）", "含生效报价 SKU", "全部商品"],
            index=0,
            key="sc_erp_status_filter",
        )
        cat_filter = fc2.selectbox("商品类目", ["全部类目"] + snap["categories"], index=0, key="sc_erp_cat_filter")
        kw = fc3.text_input("搜索 SKU / 商品名 / 品牌 / 供应商", value="", placeholder="如：YF-SO / 夹克 / Sony", key="sc_erp_kw")
        fc4.number_input("低库存阈值", min_value=1, max_value=1000, step=10, key="sc_erp_low_threshold")

        filtered = products
        if status_filter == "缺货与低库存":
            filtered = [p for p in filtered if p["stock_status"] in {"缺货", "低库存"}]
        elif status_filter == "仅缺货（可用=0）":
            filtered = [p for p in filtered if p["stock_status"] == "缺货"]
        elif status_filter == "仅低库存":
            filtered = [p for p in filtered if p["stock_status"] == "低库存"]
        elif status_filter == "无库存记录（待核实）":
            filtered = [p for p in filtered if p["stock_status"] == "无库存记录"]
        elif status_filter == "含生效报价 SKU":
            filtered = [p for p in filtered if p.get("effective_quote_count", 0) >= 1]

        if cat_filter != "全部类目":
            filtered = [p for p in filtered if p["category"] == cat_filter]
        if kw.strip():
            needle = kw.strip().lower()
            filtered = [
                p for p in filtered
                if needle in p["sku"].lower()
                or needle in (p["name"] or "").lower()
                or needle in (p["brand"] or "").lower()
                or needle in (p["supplier_name"] or "").lower()
                or needle in (p["lowest_quote_supplier"] or "").lower()
            ]

        rank_order = {"缺货": 0, "低库存": 1, "无库存记录": 2, "有货": 3}
        filtered = sorted(
            filtered,
            key=lambda p: (
                rank_order.get(p["stock_status"], 9),
                1 if _is_demo_sku(p) else 0,
                p["available_qty"] if p["available_qty"] is not None else 999999,
                -p.get("effective_quote_count", 0),
            ),
        )
        st.caption(f"当前筛选命中 **{len(filtered)}** 款商品（缺字段显示「待核实」，无库存记录未计为 0）。")
        if filtered:
            _scroll_hint()
            st.dataframe(pd.DataFrame(_to_product_table_rows(filtered)), use_container_width=True, hide_index=True, height=340)
        else:
            render_state_card("当前筛选无匹配商品", "请放宽库存状态、类目或搜索关键词。")

    with st.container(border=True):
        render_section_header("选中商品 · 分仓/分店库存与选商入口", "按原始仓库与店铺分别列出，不静默混并跨仓/跨店库存。")
        pick_options = [p["sku"] for p in (filtered if filtered else products)]
        cur_sku = st.session_state.get("sc_selected_erp_sku")
        if cur_sku not in pick_options and pick_options:
            cur_sku = pick_options[0]
        picked = st.selectbox(
            "选择要查看详情或去选商比价的商品 SKU",
            pick_options,
            index=pick_options.index(cur_sku) if cur_sku in pick_options else 0,
            format_func=lambda s: _sku_label(sku_map[s]),
            key="sc_erp_overview_pick",
        )
        p_info = sku_map[picked]
        st.session_state["sc_selected_erp_sku"] = picked

        eff_price_txt = (
            f"{p_info['lowest_quote_price']:.2f} {_fmt(p_info['lowest_quote_currency'], '')}".strip()
            if p_info["lowest_quote_price"] is not None
            else "暂无可用报价"
        )
        render_kpi_grid(
            [
                {"label": "库存状态", "value": p_info["stock_status"], "tone": "error" if p_info["stock_status"] == "缺货" else ("warning" if p_info["stock_status"] in {"低库存", "无库存记录"} else "success")},
                {"label": "可用量 / 总量", "value": f"{_fmt(p_info['available_qty'])} / {_fmt(p_info['total_qty'])}", "sub": f"预留量 {_fmt(p_info['reserved_qty'])}"},
                {"label": "生效 / 历史报价", "value": f"{p_info.get('effective_quote_count', 0)} / {p_info['quote_count']} 条", "sub": f"涉及 {p_info.get('quote_supplier_count', 0)} 家供应商"},
                {"label": "最低生效报价", "value": eff_price_txt, "sub": "仅计生效中报价（停用/过期已拦截）"},
            ],
            cols=4,
        )
        inv_rows = snap["inv_by_sku"].get(picked, [])
        if inv_rows:
            _scroll_hint()
            tbl = [
                {
                    "仓库": _fmt(r["warehouse_name"]),
                    "店铺": _fmt(r["store_name"]),
                    "批次号": _fmt(r["batch_no"]),
                    "总量": _fmt(r["quantity"]),
                    "可用量": _fmt(r["available"]),
                    "预留量": _fmt(r["reserved"]),
                    "更新时间": _fmt(r["updated_at"])[:19],
                }
                for r in inv_rows
            ]
            st.dataframe(pd.DataFrame(tbl), use_container_width=True, hide_index=True)
        else:
            render_state_card("该 SKU 暂无库存记录", "教学 ERP 的 inventory 接口未返回该 SKU 记录，保持「待核实」（不视作库存为 0）。")

        b1, b2 = st.columns(2)
        target_scope = (
            "有生效报价 SKU"
            if p_info.get("effective_quote_count", 0) >= 1
            else ("历史多条记录 SKU（含失效）" if p_info["quote_count"] >= 2 else "全部商品")
        )
        b1.button(
            f"查看 {picked} 报价（生效 {p_info.get('effective_quote_count', 0)}/{p_info['quote_count']} 条） →",
            type="primary",
            on_click=_go_section,
            args=("po", picked, target_scope),
            use_container_width=True,
        )
        b2.button(
            f"用 {picked} 测算安全库存与补货 →",
            type="secondary",
            on_click=_go_section,
            args=("safety", picked),
            use_container_width=True,
        )
    render_source_strip("教学 ERP 只读接口（products / inventory / suppliers / supplier-quotes）", "Medium", snap["fetched_at"])


def _pick_sku_widget(products: list[dict], sku_map: dict[str, dict], key_suffix: str) -> dict:
    opts = [p["sku"] for p in products]
    cur = st.session_state.get("sc_selected_erp_sku")
    idx = opts.index(cur) if cur in opts else 0
    picked = st.selectbox(
        "当前分析商品 SKU",
        opts,
        index=idx,
        format_func=lambda s: _sku_label(sku_map[s]),
        key=f"sc_erp_pick_{key_suffix}",
    )
    st.session_state["sc_selected_erp_sku"] = picked
    return sku_map[picked]


def _render_erp_forecast(snap: dict, products: list[dict], sku_map: dict[str, dict]) -> None:
    with st.container(border=True):
        render_section_header("第 1 步 · 需求与销量预测（教学 ERP 缺项说明）", "不编造未核实的日均销量；如需试算第 2 步补货，可在此录入人工假设值。")
        p = _pick_sku_widget(products, sku_map, "forecast")
        render_conclusion_banner(
            "warning",
            "销量接口未闭合",
            f"教学 ERP 暂缺 {p['sku']} 的完整日均销量、缺货标记与活动标记",
            "联调中 sales-orders 接口存在部分 503 且缺上市日期/缺货标记，广告与订单接口尚未接入本页。系统不造假销量；可填「人工假设日均销量」用于第 2 步试算。",
        )
        c1, c2 = st.columns(2)
        c1.number_input("人工假设日均销量（件/天，0 表示暂不假设）", min_value=0.0, max_value=10000.0, step=1.0, key="sc_real_manual_daily")
        c2.metric("教学 ERP 当前可用量", _fmt(p["available_qty"]))
        render_source_strip("教学 ERP（sales-orders 暂未接入完整日事实）", "Low", snap["fetched_at"])


def _render_erp_safety(snap: dict, products: list[dict], sku_map: dict[str, dict]) -> None:
    with st.container(border=True):
        render_section_header("第 2 步 · 安全库存与补货点（教学 ERP 库存 + 人工假设）", "库存与交期/MOQ 取自教学 ERP（仅计生效报价交期）；日均销量缺口由人工显式输入。")
        p = _pick_sku_widget(products, sku_map, "safety")
        eff_lead = p["lowest_quote_lead_days"] if p["lowest_quote_lead_days"] is not None else p["procurement_lead_days"]
        c1, c2, c3, c4 = st.columns(4)
        daily = float(c1.number_input("人工假设日均销量（件/天）", min_value=0.0, max_value=10000.0, step=1.0, key="sc_real_manual_daily"))
        lead_in = int(c2.number_input("生产交期（天，默认取教学 ERP）", min_value=1, max_value=120, value=int(eff_lead) if eff_lead else 15, step=1, key=f"sc_erp_lead_{p['sku']}"))
        ship_days = int(c3.number_input("头程时效（天，参考模板）", min_value=1, max_value=90, step=1, key="sc_real_ship_days"))
        safety_days = int(c4.number_input("安全缓冲天数", min_value=1, max_value=60, step=1, key="sc_real_safety_days"))

        if daily <= 0 or p["available_qty"] is None:
            render_state_card(
                "补货试算待核实",
                "需要「人工假设日均销量 > 0」且该 SKU 存在教学 ERP 库存记录（当前可用量："
                + _fmt(p["available_qty"])
                + "）。",
            )
        else:
            ss = int(math.ceil(daily * safety_days))
            rop = int(math.ceil(daily * (lead_in + ship_days) + ss))
            raw_need = max(0, int(math.ceil(daily * (lead_in + ship_days + 30) + ss - p["available_qty"])))
            moq = p["moq"] or 1
            sug_qty = 0 if raw_need == 0 else max(int(moq), raw_need)
            dos = round(p["available_qty"] / daily, 1)
            render_kpi_grid(
                [
                    {"label": "当前可售天数（按假设）", "value": f"{dos:.1f} 天", "tone": "error" if dos < lead_in + ship_days else "success"},
                    {"label": "安全库存 (Safety Stock)", "value": f"{ss:,} 件", "sub": f"向上取整({daily} × {safety_days})"},
                    {"label": "补货点 (ROP)", "value": f"{rop:,} 件", "sub": f"向上取整({daily} × ({lead_in}+{ship_days}) + {ss})"},
                    {"label": "建议补货量（含 MOQ）", "value": f"{sug_qty:,} 件", "sub": f"覆盖 30 天 + 交期头程 + 安全库存；MOQ={_fmt(p['moq'])}"},
                ],
                cols=4,
            )
        st.caption(f"ⓘ 教学字段核对：商品默认交期 = {_fmt(p['procurement_lead_days'])} 天，生效最低报价交期 = {_fmt(p['lowest_quote_lead_days'])} 天，商品 MOQ = {_fmt(p['moq'])}。")
        render_source_strip("教学 ERP 库存 + 人工假设日均销量", "Medium" if daily > 0 and p["available_qty"] is not None else "Low", snap["fetched_at"])


def _render_erp_plan(snap: dict, products: list[dict], low_th: int) -> None:
    oos = [p for p in products if p["stock_status"] == "缺货"]
    low = [p for p in products if p["stock_status"] == "低库存"]
    no_inv = [p for p in products if p["stock_status"] == "无库存记录"]

    with st.container(border=True):
        render_section_header("第 3 步 · 补货计划与排产（教学 ERP 库存分层）", f"低库存阈值：{low_th} 件。注：排产产能与销量预测尚未接入，以下按库存状态分层展示。")
        st.markdown(f"**紧急：缺货商品（可用量 = 0，共 {len(oos)} 款）**")
        if oos:
            _scroll_hint()
            st.dataframe(pd.DataFrame(_to_product_table_rows(oos)), use_container_width=True, hide_index=True, height=260)
        else:
            st.caption("当前无可用量为 0 的缺货商品。")

        render_html('<div style="height:0.5rem"></div>')
        st.markdown(f"**预警：低库存商品（1–{low_th} 件，共 {len(low)} 款）**")
        if low:
            _scroll_hint()
            st.dataframe(pd.DataFrame(_to_product_table_rows(low)), use_container_width=True, hide_index=True, height=260)
        else:
            st.caption("当前无低库存商品。")

        render_html('<div style="height:0.5rem"></div>')
        with st.expander(f"无库存记录商品（共 {len(no_inv)} 款，保持「待核实」，不计为 0）", expanded=False):
            if no_inv:
                _scroll_hint()
                st.dataframe(pd.DataFrame(_to_product_table_rows(no_inv)), use_container_width=True, hide_index=True, height=260)
        render_source_strip("教学 ERP inventory / products 聚合", "Medium", snap["fetched_at"])


def _render_erp_logistics(snap: dict) -> None:
    with st.container(border=True):
        render_section_header("第 4 步 · 头程物流与时效（参考运费模板）", "教学 ERP 未接入合同运费单价、体积重、关税/清关与 ETA；以下仅为本地参考模板估算。")
        wt = st.number_input("本批预计总重 (kg，手工输入)", min_value=1.0, max_value=100000.0, value=200.0, step=10.0, key="sc_erp_wt")
        cols = st.columns(3)
        for col, (_k, (name, rng, days, rate)) in zip(cols, REF_CHANNELS.items()):
            with col:
                render_html(
                    f"""
                    <div class="sa-sup-card" style="background:#FFFFFF;">
                      <b style="font-size:0.95rem;">{esc(name)}</b>
                      <div style="font-size:0.82rem;line-height:1.8;margin-top:0.45rem;">
                        <div>时效参考：<b>{esc(rng)}</b>（测算 {days} 天）</div>
                        <div>单价参考：<b>¥{rate:.2f} / kg</b></div>
                        <div>预计运费：<b>¥{wt * rate:,.2f}</b></div>
                      </div>
                    </div>
                    """
                )
        render_source_strip("本地参考运费模板（不含关税/清关/FBA 入库费）", "Low", snap["fetched_at"])


def _render_erp_supplier_compare(snap: dict, products: list[dict], sku_map: dict[str, dict]) -> None:
    with st.container(border=True):
        render_section_header(
            "第 5 步 · 采购单与供应商对比（教学 ERP 报价）",
            "仅「生效中」报价参与最低价、单价柱状图与本地采购草稿；已停用/已过期报价自动拦截隔离。",
        )
        st.session_state.setdefault("sc_erp_sup_scope", "有生效报价 SKU")
        mode_pick = st.radio(
            "SKU 筛选范围",
            ["缺货/低库存 SKU", "有生效报价 SKU", "生效多商可比价（≥2 家）", "历史多条记录 SKU（含失效）", "全部商品"],
            horizontal=True,
            key="sc_erp_sup_scope",
        )
        if mode_pick == "缺货/低库存 SKU":
            pool = [p for p in products if p["stock_status"] in {"缺货", "低库存"}]
        elif mode_pick == "有生效报价 SKU":
            pool = [p for p in products if p.get("effective_quote_count", 0) >= 1]
        elif mode_pick == "生效多商可比价（≥2 家）":
            pool = [p for p in products if p.get("effective_supplier_count", 0) >= 2]
        elif mode_pick == "历史多条记录 SKU（含失效）":
            pool = [p for p in products if p["quote_count"] >= 2]
        else:
            pool = list(products)

        if not pool:
            render_state_card("当前筛选范围无商品", "请切换其他筛选范围（如「有生效报价 SKU」）。")
            return

        pool.sort(
            key=lambda x: (
                -x.get("effective_supplier_count", 0),
                -x.get("effective_quote_count", 0),
                1 if _is_demo_sku(x) else 0,
                0 if x["stock_status"] == "缺货" else (1 if x["stock_status"] == "低库存" else 2),
                -x["quote_count"],
            )
        )
        opts = [p["sku"] for p in pool]
        cur = st.session_state.get("sc_selected_erp_sku")
        idx = opts.index(cur) if cur in opts else 0
        picked_sku = st.selectbox("选择商品 SKU", opts, index=idx, format_func=lambda s: _sku_label(sku_map[s]), key="sc_erp_sup_sku")
        st.session_state["sc_selected_erp_sku"] = picked_sku
        p = sku_map[picked_sku]

        all_qs = snap["quotes_by_sku"].get(picked_sku, [])
        eff_qs = [q for q in all_qs if q.get("is_effective")]
        invalid_qs = [q for q in all_qs if not q.get("is_effective")]
        sup_all_cnt = len({q["supplier_name"] for q in all_qs if q["supplier_name"]})
        sup_eff_cnt = len({q["supplier_name"] for q in eff_qs if q["supplier_name"]})

        eff_currencies = sorted({q["currency"] for q in eff_qs if q["currency"] and q["unit_price"] is not None})
        min_eff_price = min((q["unit_price"] for q in eff_qs if q["unit_price"] is not None), default=None) if len(eff_currencies) == 1 else None
        low_eff_q = next((q for q in eff_qs if min_eff_price is not None and q["unit_price"] == min_eff_price), None)
        min_eff_lead = min((q["lead_days"] for q in eff_qs if q["lead_days"] is not None), default=None)

        lowest_kpi = (
            f"{min_eff_price:.2f} {eff_currencies[0]}"
            if min_eff_price is not None
            else ("混币种待核实" if len(eff_currencies) > 1 else "暂无可用报价")
        )
        lowest_sub = (
            f"该最低报价 MOQ {_fmt(low_eff_q['moq'])} · 交期 {_fmt(low_eff_q['lead_days'])} 天"
            if low_eff_q is not None
            else f"商品默认 MOQ {_fmt(p['moq'])} · 交期 {_fmt(p['procurement_lead_days'])} 天"
        )
        render_kpi_grid(
            [
                {"label": "商品库存状态", "value": p["stock_status"], "sub": f"可用 {_fmt(p['available_qty'])} / 总量 {_fmt(p['total_qty'])}", "tone": "error" if p["stock_status"] == "缺货" else ("warning" if p["stock_status"] == "低库存" else "success")},
                {"label": "生效 / 历史报价记录", "value": f"{len(eff_qs)} / {len(all_qs)} 条", "sub": f"失效 {len(invalid_qs)} 条已拦截", "tone": "error" if not eff_qs else "success"},
                {"label": "涉及供应商数", "value": f"{sup_eff_cnt} 家生效", "sub": f"历史共涉及 {sup_all_cnt} 家"},
                {"label": "最低生效单价", "value": lowest_kpi, "sub": lowest_sub},
            ],
            cols=4,
        )

        if not all_qs:
            render_state_card("暂无报价记录", "该 SKU 在教学 ERP 中无任何供应商报价记录。可切换为「有生效报价 SKU」查看示例（如 Sony-WH-1000 有 3 条生效报价 / 3 家供应商）。")
            return

        if len(eff_currencies) > 1:
            st.warning(f"注意：生效报价含多种币种（{' / '.join(eff_currencies)}），不可直接混比大小，请核对汇率后再选。")

        if eff_qs:
            st.markdown(f"**生效报价（共 {len(eff_qs)} 条 · {sup_eff_cnt} 家供应商，可参与最低价对比与草稿）**")
            eff_rows = []
            for q in eff_qs:
                tags = []
                if min_eff_price is not None and q["unit_price"] == min_eff_price:
                    tags.append("最低价")
                if min_eff_lead is not None and q["lead_days"] == min_eff_lead:
                    tags.append("最快交期")
                if q["supplier_level"] == "A":
                    tags.append("A级")
                eff_rows.append(
                    {
                        "有效性": q["validity_label"],
                        "对比标签": " / ".join(tags) if tags else "—",
                        "供应商编码": _fmt(q["supplier_code"]),
                        "供应商名称": _fmt(q["supplier_name"]),
                        "等级": _fmt(q["supplier_level"]),
                        "报价单号": _fmt(q["quote_no"]),
                        "单价": f"{q['unit_price']:.2f}" if q["unit_price"] is not None else "待核实",
                        "币种": _fmt(q["currency"]),
                        "MOQ": _fmt(q["moq"]),
                        "起订金额": f"{q['minimum_amount']:.2f}" if q["minimum_amount"] is not None else "待核实",
                        "交期(天)": _fmt(q["lead_days"]),
                        "有效期": f"{_fmt(q['valid_from'])} ~ {_fmt(q['valid_to'])}",
                    }
                )
            _scroll_hint()
            st.dataframe(pd.DataFrame(eff_rows), use_container_width=True, hide_index=True)

            # 仅对生效且同币种报价绘图
            chart_qs = [q for q in eff_qs if q["unit_price"] is not None and q["supplier_name"]]
            if len(eff_currencies) == 1 and len(chart_qs) >= 2:
                cur_code = eff_currencies[0]
                labels = [f"{q['supplier_name']} ({_fmt(q['quote_no'], '')})".strip() for q in chart_qs]
                vals = [q["unit_price"] for q in chart_qs]
                colors = ["#15803D" if v == min_eff_price else "#0F172A" for v in vals]
                fig = go.Figure(go.Bar(x=labels, y=vals, marker_color=colors, text=[f"{v:.2f}" for v in vals], textposition="outside"))
                fig.update_layout(
                    height=260,
                    margin=dict(l=8, r=8, t=28, b=8),
                    paper_bgcolor="rgba(0,0,0,0)",
                    plot_bgcolor="rgba(0,0,0,0)",
                    yaxis_title=f"单价 ({cur_code})",
                    title=dict(text=f"同币种（{cur_code}）生效报价单价对比", font=dict(size=13)),
                )
                st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})

            st.markdown("---")
            st.markdown("**本地采购单草稿试算（仅选「生效中」报价 · 不写入教学 ERP）**")
            q_labels = [
                f"{_fmt(q['supplier_name'])} | {_fmt(q['quote_no'])} | {q['unit_price']:.2f} {_fmt(q['currency'], '')} | MOQ {_fmt(q['moq'])} | 交期 {_fmt(q['lead_days'])}天"
                for q in eff_qs
            ]
            q_idx = st.selectbox("选择拟定生效报价", list(range(len(eff_qs))), format_func=lambda i: q_labels[i], key=f"sc_erp_pick_q_{picked_sku}")
            sel_q = eff_qs[q_idx]
            default_qty = int(sel_q["moq"]) if sel_q["moq"] and sel_q["moq"] > 0 else 100
            qty = int(st.number_input("拟采购数量（件）", min_value=1, max_value=100000, value=default_qty, step=10, key=f"sc_erp_po_qty_{picked_sku}_{q_idx}"))
            if sel_q["moq"] and qty < int(sel_q["moq"]):
                st.warning(f"拟采购数量 {qty} 小于该报价 MOQ（{sel_q['moq']}），实际下单可能被拒或触发小单加价。")
            sub = (Decimal(str(sel_q["unit_price"])) * Decimal(qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            dep = (sub * Decimal("0.30")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            bal = sub - dep
            cur_txt = _fmt(sel_q["currency"], "币种待核实")
            render_kpi_grid(
                [
                    {"label": f"货款小计（{cur_txt}）", "value": f"{sub:,.2f}", "sub": f"{qty} × {sel_q['unit_price']:.2f}（不含税运）"},
                    {"label": "30% 定金参考", "value": f"{dep:,.2f}", "tone": "warning"},
                    {"label": "70% 尾款参考", "value": f"{bal:,.2f}"},
                    {"label": "参考交期", "value": f"{_fmt(sel_q['lead_days'])} 天" if sel_q["lead_days"] is not None else "待核实", "sub": "含税/运费口径/付款条件待核实"},
                ],
                cols=4,
            )
        else:
            render_conclusion_banner(
                "error",
                "已拦截 · 暂无可用报价",
                f"{picked_sku} 暂无生效报价，禁止标注最低价与生成采购草稿",
                f"当前 {len(all_qs)} 条历史记录已全部停用或过期（涉及 {sup_all_cnt} 家供应商）。请先联系供应商重报价，或切换为「有生效报价 SKU」查看生效比价（如 Sony-WH-1000）。",
            )

        if invalid_qs:
            with st.expander(f"查看已拦截的失效历史报价（{len(invalid_qs)} 条 · 不参与最低价与草稿）", expanded=False):
                inv_rows = [
                    {
                        "失效原因": q["validity_label"],
                        "供应商编码": _fmt(q["supplier_code"]),
                        "供应商名称": _fmt(q["supplier_name"]),
                        "等级": _fmt(q["supplier_level"]),
                        "报价单号": _fmt(q["quote_no"]),
                        "原单价": f"{q['unit_price']:.2f}" if q["unit_price"] is not None else "待核实",
                        "币种": _fmt(q["currency"]),
                        "MOQ": _fmt(q["moq"]),
                        "交期(天)": _fmt(q["lead_days"]),
                        "原有效期": f"{_fmt(q['valid_from'])} ~ {_fmt(q['valid_to'])}",
                        "原状态": _fmt(q["status"]),
                    }
                    for q in invalid_qs
                ]
                _scroll_hint()
                st.dataframe(pd.DataFrame(inv_rows), use_container_width=True, hide_index=True)

        st.caption("数据缺口说明：教学 ERP 报价暂缺商品链接、阶梯价、含税/运费口径与付款条件。")
        render_source_strip("教学 ERP supplier-quotes / suppliers（已脱敏，已过滤失效报价）", "Medium" if eff_qs else "Low", snap["fetched_at"])


def _render_erp_risk(snap: dict, products: list[dict], role: str) -> None:
    oos = sum(1 for p in products if p["stock_status"] == "缺货")
    low = sum(1 for p in products if p["stock_status"] == "低库存")
    no_inv = sum(1 for p in products if p["stock_status"] == "无库存记录")
    no_eff_quote = sum(1 for p in products if p["stock_status"] in {"缺货", "低库存"} and p.get("effective_quote_count", 0) == 0)
    all_qs = [q for qs in snap["quotes_by_sku"].values() for q in qs]
    expired_dis = sum(1 for q in all_qs if not q.get("is_effective"))
    with st.container(border=True):
        render_section_header("第 6 步 · 风险预警与审批（教学 ERP 汇总）", "以下仅作教学风险扫描；审批写入与 ERP 下单尚未接入。")
        render_conclusion_banner("error", "高风险", f"教学 ERP 缺货 {oos} 款（可用=0）", "建议先进入「5. 采购单与供应商」核对生效报价与交期。")
        render_conclusion_banner("warning", "预警", f"低库存 {low} 款 · 无库存记录 {no_inv} 款", "无库存记录不等同于 0 库存，需核查仓库归属与同步范围。")
        render_conclusion_banner("warning", "报价风险", f"缺货/低库存中 {no_eff_quote} 款无生效报价（全库已拦截 {expired_dis} 条失效报价）", "停用/过期报价已拦截，不会参与最低价与采购草稿。")
        st.caption(f"当前体验角色：{role}（本页全程只读，不向教学 ERP 发起审批或写入采购单）。")
        render_source_strip("教学 ERP 只读风险扫描", "Medium", snap["fetched_at"])
