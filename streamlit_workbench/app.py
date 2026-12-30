"""跨境电商 Agent 平台 · Streamlit 统一底座入口（shadcn-admin 风格）。"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import streamlit as st

from demo_store import render_demo_store
import store_management as mgr
import linked_store as shop
import records_ui as records
from ui_components import apply_shadcn_theme, render_html, render_page_header, render_state_card
from views.ads import ADS_STAGES, render_ads
from views.cs import CS_STAGES, render_cs
from views.home import render_home
from views.profit import PROFIT_STAGES, render_profit
from views.research import STAGES, render_research
from views.supply_chain import SUPPLY_STAGES, render_supply_chain
from views.tools import render_audit, render_imports, render_walkthrough
from workbench_core import (
    APPROVER_ROLES,
    InvalidApprovalTransitionError,
    PermissionDeniedError,
    StaleResearchHandoffError,
    UnauthorizedApprovalActionError,
    ensure_audit_ledger,
    review_workbench_approval,
    sync_pending_approvals,
    validate_handoff_binding,
)

st.set_page_config(
    page_title="跨境电商 Agent 工作台",
    page_icon="◈",
    layout="wide",
    initial_sidebar_state="expanded",
)
apply_shadcn_theme()


def _sync_pending_approvals() -> int:
    return sync_pending_approvals(st.session_state)


def _init_state() -> None:
    st.session_state.setdefault("current_page", "home")
    # 兼容选品页 jump 到 legacy "supply" 的路由键
    if st.session_state.get("current_page") == "supply":
        st.session_state["current_page"] = "supply_chain"
        st.session_state["supply_nav_expanded"] = True
    st.session_state.setdefault("research_nav_expanded", True)
    st.session_state.setdefault("supply_nav_expanded", True)
    st.session_state.setdefault("profit_nav_expanded", True)
    st.session_state.setdefault("ads_nav_expanded", True)
    st.session_state.setdefault("cs_nav_expanded", True)
    st.session_state.setdefault("rs_selected_section", "summary")
    st.session_state.setdefault("sc_selected_section", "summary")
    st.session_state.setdefault("fin_selected_section", "summary")
    st.session_state.setdefault("ads_selected_section", "summary")
    st.session_state.setdefault("cs_selected_section", "summary")
    st.session_state.setdefault("rs_history", [])
    st.session_state.setdefault("sc_approvals", [])
    st.session_state.setdefault("fin_approvals", [])
    st.session_state.setdefault("ads_approvals", [])
    st.session_state.setdefault("cs_approvals", [])
    st.session_state.setdefault("data_mode", "本地样例（推荐）")
    st.session_state.setdefault("user_role", "计划员")
    ensure_audit_ledger(st.session_state)
    _sync_pending_approvals()


def _nav_btn(page_id: str, label: str) -> None:
    active = st.session_state["current_page"] == page_id
    if st.button(label, key=f"nav_{page_id}", type="primary" if active else "secondary", use_container_width=True):
        st.session_state["current_page"] = page_id
        if page_id != "research":
            st.session_state["research_nav_expanded"] = False
        else:
            st.session_state["research_nav_expanded"] = True
        if page_id != "supply_chain":
            st.session_state["supply_nav_expanded"] = False
        else:
            st.session_state["supply_nav_expanded"] = True
        if page_id != "profit":
            st.session_state["profit_nav_expanded"] = False
        else:
            st.session_state["profit_nav_expanded"] = True
        if page_id != "ads":
            st.session_state["ads_nav_expanded"] = False
        else:
            st.session_state["ads_nav_expanded"] = True
        if page_id != "cs":
            st.session_state["cs_nav_expanded"] = False
        else:
            st.session_state["cs_nav_expanded"] = True
        st.rerun()


def _render_cs_nav() -> None:
    on_cs = st.session_state["current_page"] == "cs"
    if not on_cs:
        st.session_state["cs_nav_expanded"] = False
    expanded = bool(on_cs and st.session_state.get("cs_nav_expanded", True))
    nav_label = "▾ 客服与退货" if expanded else "▸ 客服与退货"
    if st.button(nav_label, key="nav_cs", type="primary" if on_cs else "secondary", use_container_width=True):
        if on_cs:
            st.session_state["cs_nav_expanded"] = not expanded
        else:
            st.session_state["current_page"] = "cs"
            st.session_state["cs_nav_expanded"] = True
            st.session_state["research_nav_expanded"] = False
            st.session_state["supply_nav_expanded"] = False
            st.session_state["profit_nav_expanded"] = False
            st.session_state["ads_nav_expanded"] = False
        st.rerun()

    if not expanded:
        return

    sel = st.session_state.get("cs_selected_section", "summary")
    with st.container(key="cs_subnav"):
        if st.button(
            "总览看板",
            key="cs_dir_summary",
            type="primary" if sel == "summary" else "secondary",
            use_container_width=True,
        ):
            st.session_state["cs_selected_section"] = "summary"
            st.rerun()
        for idx, (key, label) in enumerate(CS_STAGES, start=1):
            if st.button(
                f"{idx}. {label}",
                key=f"cs_dir_{key}",
                type="primary" if sel == key else "secondary",
                use_container_width=True,
            ):
                st.session_state["cs_selected_section"] = key
                st.rerun()


def _render_ads_nav() -> None:
    on_ads = st.session_state["current_page"] == "ads"
    if not on_ads:
        st.session_state["ads_nav_expanded"] = False
    expanded = bool(on_ads and st.session_state.get("ads_nav_expanded", True))
    nav_label = "▾ 广告运营" if expanded else "▸ 广告运营"
    if st.button(nav_label, key="nav_ads", type="primary" if on_ads else "secondary", use_container_width=True):
        if on_ads:
            st.session_state["ads_nav_expanded"] = not expanded
        else:
            st.session_state["current_page"] = "ads"
            st.session_state["ads_nav_expanded"] = True
            st.session_state["research_nav_expanded"] = False
            st.session_state["supply_nav_expanded"] = False
            st.session_state["profit_nav_expanded"] = False
            st.session_state["cs_nav_expanded"] = False
        st.rerun()

    if not expanded:
        return

    sel = st.session_state.get("ads_selected_section", "summary")
    with st.container(key="ads_subnav"):
        if st.button(
            "总览看板",
            key="ads_dir_summary",
            type="primary" if sel == "summary" else "secondary",
            use_container_width=True,
        ):
            st.session_state["ads_selected_section"] = "summary"
            st.rerun()
        for idx, (key, label) in enumerate(ADS_STAGES, start=1):
            if st.button(
                f"{idx}. {label}",
                key=f"ads_dir_{key}",
                type="primary" if sel == key else "secondary",
                use_container_width=True,
            ):
                st.session_state["ads_selected_section"] = key
                st.rerun()


def _render_profit_nav() -> None:
    on_profit = st.session_state["current_page"] == "profit"
    if not on_profit:
        st.session_state["profit_nav_expanded"] = False
    expanded = bool(on_profit and st.session_state.get("profit_nav_expanded", True))
    nav_label = "▾ 利润与对账" if expanded else "▸ 利润与对账"
    if st.button(nav_label, key="nav_profit", type="primary" if on_profit else "secondary", use_container_width=True):
        if on_profit:
            st.session_state["profit_nav_expanded"] = not expanded
        else:
            st.session_state["current_page"] = "profit"
            st.session_state["profit_nav_expanded"] = True
            st.session_state["research_nav_expanded"] = False
            st.session_state["supply_nav_expanded"] = False
            st.session_state["ads_nav_expanded"] = False
            st.session_state["cs_nav_expanded"] = False
        st.rerun()

    if not expanded:
        return

    sel = st.session_state.get("fin_selected_section", "summary")
    with st.container(key="profit_subnav"):
        if st.button(
            "总览看板",
            key="fin_dir_summary",
            type="primary" if sel == "summary" else "secondary",
            use_container_width=True,
        ):
            st.session_state["fin_selected_section"] = "summary"
            st.rerun()
        for idx, (key, label) in enumerate(PROFIT_STAGES, start=1):
            if st.button(
                f"{idx}. {label}",
                key=f"fin_dir_{key}",
                type="primary" if sel == key else "secondary",
                use_container_width=True,
            ):
                st.session_state["fin_selected_section"] = key
                st.rerun()


def _render_supply_nav() -> None:
    on_supply = st.session_state["current_page"] == "supply_chain"
    if not on_supply:
        st.session_state["supply_nav_expanded"] = False
    expanded = bool(on_supply and st.session_state.get("supply_nav_expanded", True))
    nav_label = "▾ 供应链与补货" if expanded else "▸ 供应链与补货"
    if st.button(nav_label, key="nav_supply_chain", type="primary" if on_supply else "secondary", use_container_width=True):
        if on_supply:
            st.session_state["supply_nav_expanded"] = not expanded
        else:
            st.session_state["current_page"] = "supply_chain"
            st.session_state["supply_nav_expanded"] = True
            st.session_state["research_nav_expanded"] = False
            st.session_state["profit_nav_expanded"] = False
            st.session_state["ads_nav_expanded"] = False
            st.session_state["cs_nav_expanded"] = False
        st.rerun()

    if not expanded:
        return

    sel = st.session_state.get("sc_selected_section", "summary")
    with st.container(key="supply_subnav"):
        if st.button(
            "总览看板",
            key="sc_dir_summary",
            type="primary" if sel == "summary" else "secondary",
            use_container_width=True,
        ):
            st.session_state["sc_selected_section"] = "summary"
            st.rerun()
        for idx, (key, label) in enumerate(SUPPLY_STAGES, start=1):
            if st.button(
                f"{idx}. {label}",
                key=f"sc_dir_{key}",
                type="primary" if sel == key else "secondary",
                use_container_width=True,
            ):
                st.session_state["sc_selected_section"] = key
                st.rerun()


def _render_research_nav() -> None:
    on_research = st.session_state["current_page"] == "research"
    if not on_research:
        st.session_state["research_nav_expanded"] = False
    expanded = bool(on_research and st.session_state.get("research_nav_expanded", True))
    nav_label = "▾ 选品调研" if expanded else "▸ 选品调研"
    if st.button(nav_label, key="nav_research", type="primary" if on_research else "secondary", use_container_width=True):
        if on_research:
            st.session_state["research_nav_expanded"] = not expanded
        else:
            st.session_state["current_page"] = "research"
            st.session_state["research_nav_expanded"] = True
            st.session_state["supply_nav_expanded"] = False
            st.session_state["profit_nav_expanded"] = False
            st.session_state["ads_nav_expanded"] = False
            st.session_state["cs_nav_expanded"] = False
        st.rerun()

    if not expanded:
        return

    sel = st.session_state.get("rs_selected_section", "summary")
    with st.container(key="research_subnav"):
        if st.button(
            "完整汇总",
            key="dir_summary",
            type="primary" if sel == "summary" else "secondary",
            use_container_width=True,
        ):
            st.session_state["rs_selected_section"] = "summary"
            st.rerun()
        for idx, (key, label) in enumerate(STAGES, start=1):
            if st.button(
                f"{idx}. {label}",
                key=f"dir_{key}",
                type="primary" if sel == key else "secondary",
                use_container_width=True,
            ):
                st.session_state["rs_selected_section"] = key
                st.rerun()

        history: list[dict] = st.session_state.get("rs_history", [])
        if history:
            render_html('<div class="sa-subnav-divider"></div><div class="sa-subnav-head">最近调研</div>')
            with st.container(key="research_hist_group"):
                for hi, h in enumerate(history[:5]):
                    hmode = h.get("mode", "mock")
                    if hmode == "real":
                        tag = "真实"
                    else:
                        tag = "降级" if h["scenario"] == "degraded" else ("下行" if h["scenario"] == "trend_down" else h["mp"])
                    if st.button(f"{h['query']} ({tag})", key=f"rs_hist_{hi}", use_container_width=True):
                        st.session_state["data_mode"] = "教学 ERP / 在线" if hmode == "real" else "本地样例（推荐）"
                        st.session_state["rs_last_mode"] = hmode
                        st.session_state["research_query_input"] = h["query"]
                        st.session_state["rs_mp"] = h["mp"]
                        st.session_state["research_scenario"] = h["scenario"]
                        st.session_state["rs_selected_section"] = "summary"
                        st.session_state["rs_ignore_stop_key"] = None
                        st.session_state["current_page"] = "research"
                        st.session_state["research_nav_expanded"] = True
                        st.rerun()


def _render_sidebar(store_pending, end) -> None:
    with st.sidebar:
        render_html(
            """
            <div class="sa-brand">
              <div class="sa-brand-logo">EC</div>
              <div>
                <div class="sa-brand-title">跨境电商工作台</div>
                <div class="sa-brand-sub">Agent 统一工作台</div>
              </div>
            </div>
            """
        )
        st.caption("数据来源：店铺账本与本地样例均为模拟数据，非真实经营业绩。")
        render_html('<div class="sa-nav-group">核心业务</div>')
        _nav_btn("home", "概览首页")
        _render_research_nav()
        _render_supply_nav()
        _render_profit_nav()
        _render_ads_nav()
        _render_cs_nav()

        render_html('<div class="sa-nav-group">常用工具</div>')
        pend = _sync_pending_approvals() + store_pending
        _nav_btn("approvals", f"审批中心  ·  {pend}" if pend else "审批中心")
        _nav_btn("imports", "导入表格")
        _nav_btn("audit", "操作审计记录")
        render_html('<div class="sa-nav-group">店铺经营</div>')
        st.selectbox("店铺管理", list(mgr.SITES), format_func=mgr.SITES.get,
                     key="simsite", on_change=shop.clear_context)
        st.caption(f"业务日 {end} · 各站独立保存 · USD")
        _nav_btn("demo_store", "商品联查")
        _nav_btn("products", "商品管理")
        _nav_btn("sales", "订单管理")
        _nav_btn("suppliers", "供应商管理")
        _nav_btn("timeline", "经营日期")
        _nav_btn("manage", "备份与恢复")

        st.divider()
        st.session_state["data_mode"] = st.selectbox(
            "分析数据来源",
            ["本地样例（推荐）", "教学 ERP / 在线"],
            index=0 if "样例" in st.session_state["data_mode"] else 1,
        )
        st.session_state["user_role"] = st.selectbox(
            "当前角色",
            list(mgr.ROLES), key="simrole", on_change=shop.clear_context,
        )
        records.fx_select()
        with st.expander("验收与系统工具", expanded=False):
            _nav_btn("walkthrough", "46 项验收清单")



def _stub(title: str, desc: str) -> None:
    render_page_header(title, desc, badges=[(st.session_state["data_mode"], "info")])
    render_state_card(
        f"「{title}」模块骨架已就绪",
        "在 views/ 下新增对应页面文件并注册到 app.py 的 routes 字典即可接入，直接复用 ui_components.py 组件库。",
    )


_APPROVER_ROLES = APPROVER_ROLES
_MODULE_BY_STATE_KEY = {
    "sc_approvals": "supply_chain",
    "fin_approvals": "profit",
    "ads_approvals": "ads",
    "cs_approvals": "cs",
}


def _review_center_item(state_key: str, order_id: str, new_status: str, reviewer: str, reason: str = "") -> None:
    src_mod = _MODULE_BY_STATE_KEY[state_key]
    action = "approve" if new_status == "已通过" else "reject"
    review_workbench_approval(
        st.session_state,
        source_module=src_mod,
        order_id=order_id,
        action=action,
        reviewer_role=reviewer,
        reason=reason,
    )


def _render_order_detail_expander(r: dict) -> None:
    oid = str(r.get("order_id", ""))
    h_ref = r.get("handoff_ref")
    h_ok, h_msg = validate_handoff_binding(st.session_state, h_ref) if h_ref else (True, "无关联选品交接（独立单据）")
    label = f"查看 {oid} 审批依据与完整冻结快照（{r.get('data_source_tag', r.get('data_source', '本地演示样例'))} · {'本地审批' if r.get('is_simulated', True) else '正式'}）"
    if r.get("line_items"):
        label = f"查看 {oid} 审批依据与逐行明细（定金 {r.get('deposit_30_cny', '—')} / 尾款 {r.get('balance_70_cny', '—')}）"
    with st.expander(label, expanded=False):
        c1, c2, c3 = st.columns(3)
        c1.write(f"**数据来源**：{r.get('data_source_tag', r.get('data_source', '本地演示样例'))}")
        c2.write(f"**数据模式**：{r.get('data_mode', '模拟审批（本地会话）')}")
        c3.write(f"**数据有效状态**：{'有效' if h_ok else '已失效'}（{h_msg}）")
        st.write(f"**AI 建议 / 规则建议**：{r.get('advice_summary', '规则建议（未调用模型）')}")
        st.write(f"**计算依据摘要**：{r.get('basis_summary', r.get('evidence_basis', '—'))}")
        if r.get("evidence_refs"):
            st.write("**关联证据**：" + "、".join(str(x) for x in r["evidence_refs"]))
        if r.get("line_items"):
            st.markdown("**采购逐行冻结明细**")
            st.dataframe(pd.DataFrame(r["line_items"]).fillna("待核实"), width="stretch", hide_index=True)
        if r.get("calc_basis"):
            st.markdown("**计算依据明细**")
            st.json(r["calc_basis"])
        if r.get("raw_snapshot"):
            st.markdown("**原始业务数据快照（提交时刻冻结，不可被后续查询覆写）**")
            st.json(r["raw_snapshot"])
        if r.get("review_history"):
            st.markdown("**审批流转历史**")
            st.dataframe(pd.DataFrame(r["review_history"]).fillna("—"), width="stretch", hide_index=True)


def _render_pending_actions(state_key: str, rows: list[dict], role: str) -> None:
    pending = [r for r in rows if r.get("status") == "待审批"]
    if not pending:
        return
    can_review = role in _APPROVER_ROLES
    if not can_review:
        st.caption(f"当前角色「{role}」仅可查看，切换为「财务 / 审批主管 / 管理员」后可执行通过或驳回。")
    for r in pending:
        oid = str(r.get("order_id", ""))
        title = str(r.get("title", ""))
        h_ref = r.get("handoff_ref")
        h_ok, h_msg = validate_handoff_binding(st.session_state, h_ref) if h_ref else (True, "")
        c_info, c_ok, c_no = st.columns([3.4, 0.8, 0.8])
        with c_info:
            src_tag = r.get("data_source_tag") or r.get("data_source") or "本地演示样例"
            act_txt = f" ｜ 动作：{r.get('action_type')}" if r.get("action_type") else ""
            ref_txt = f" ｜ 调研：{r.get('research_ref')}" if r.get("research_ref") else ""
            qv_txt = f" ｜ 报价版本：{r.get('quote_version')}" if r.get("quote_version") else ""
            st.caption(
                f"待审批：**{oid}** · {title}（来源：**{src_tag}** ｜ 本地审批 ｜ 提审：{r.get('submitted_by', '—')} ｜ 风险：{r.get('risk_level', '—')} ｜ 策略：{r.get('policy_version', '—')}{act_txt}{ref_txt}{qv_txt}）"
            )
            if not h_ok:
                st.error(f"交接失效（禁止通过，可驳回）：{h_msg}")
        with c_ok:
            if st.button("通过", key=f"hub_ok_{state_key}_{oid}", type="primary", disabled=(not can_review or not h_ok), width="stretch"):
                try:
                    _review_center_item(state_key, oid, "已通过", role)
                    st.rerun()
                except (UnauthorizedApprovalActionError, PermissionDeniedError, StaleResearchHandoffError, InvalidApprovalTransitionError) as exc:
                    st.error(str(exc))
        with c_no:
            if st.button("驳回", key=f"hub_no_{state_key}_{oid}", type="secondary", disabled=not can_review, width="stretch"):
                try:
                    _review_center_item(state_key, oid, "已驳回", role)
                    st.rerun()
                except (UnauthorizedApprovalActionError, PermissionDeniedError, StaleResearchHandoffError, InvalidApprovalTransitionError) as exc:
                    st.error(str(exc))


def _render_approvals_center(data, pos, pending) -> None:
    pend = _sync_pending_approvals() + len(pending)
    role = st.session_state.get("user_role", "计划员")
    render_page_header(
        "审批中心",
        "店铺采购审批更新当前店铺账本。业务分析草稿只在本次会话内流转，不写入真实 ERP。",
        badges=[
            (st.session_state["data_mode"], "info"),
            (f"当前角色：{role}", "neutral"),
            (f"待审批：{pend}", "warning" if pend else "neutral"),
        ],
    )
    with st.expander(f"店铺采购 · {mgr.SITES[mgr.site()]} · 待审批 {len(pending)}", expanded=bool(pending)):
        shop.approvals(data, pos, pending)
    st.subheader("业务分析草稿")
    sc_approvals: list[dict] = list(st.session_state.get("sc_approvals", []))
    fin_approvals: list[dict] = list(st.session_state.get("fin_approvals", []))
    ads_approvals: list[dict] = list(st.session_state.get("ads_approvals", []))
    cs_approvals: list[dict] = list(st.session_state.get("cs_approvals", []))
    if not sc_approvals and not fin_approvals and not ads_approvals and not cs_approvals:
        render_state_card("本次会话暂无分析草稿", "前往「供应链与补货」「利润与对账」「广告运营」或「客服与退货」提交审批后，单据会实时出现在这里。")
        return
    base_map = {
        "order_id": "审批单号",
        "source_label": "来源模块",
        "data_source_tag": "数据来源",
        "data_mode": "数据模式",
        "target_ref": "关联对象",
        "title": "业务场景",
        "action_type": "申请动作",
        "amount_display": "金额或数量",
        "risk_level": "风险等级",
        "submit_reason": "申请原因",
        "basis_summary": "依据摘要",
        "policy_version": "策略版本",
        "param_version": "参数版本",
        "submitted_at": "申请时间",
        "status": "审批状态",
    }
    sections = [
        ("sc_approvals", "供应链补货审批单", sc_approvals),
        ("fin_approvals", "财务对账复核单", fin_approvals),
        ("ads_approvals", "广告调优实验单", ads_approvals),
        ("cs_approvals", "售后补偿审批单", cs_approvals),
    ]
    for q_key, sec_title, rows in sections:
        if not rows:
            continue
        st.markdown(f"**{sec_title}**")
        df = pd.DataFrame([{lbl: r.get(col, "待核实" if col in {"data_source_tag", "data_mode"} else "—") for col, lbl in base_map.items()} for r in rows]).fillna("待核实")
        st.dataframe(df, width="stretch", hide_index=True)
        _render_pending_actions(q_key, rows, role)
        for r in rows:
            _render_order_detail_expander(r)


def main() -> None:
    state = st.session_state
    if "current_page" not in state:
        view = st.query_params.get("view")
        state["current_page"] = view if view in ("timeline","manage") else "home"
    # Retire the former separate simulation shell, including existing sessions.
    state.pop("linked_mode", None)
    if "store" in st.query_params or "view" in st.query_params:
        for key in ("store","view"):
            if key in st.query_params:
                del st.query_params[key]
    _init_state()
    site = state.get("simsite","US")
    role = state.get("simrole",state.get("user_role","计划员"))
    if "simrole" not in state:
        state["simrole"] = role
    with mgr.profile(site, role):
        end, data = shop.book()
        pos = shop.orders(data)
        pending = [r for r in pos if r[4]=="待审批"]
        _render_sidebar(len(pending), end)
        page = state["current_page"]
        badge = [(f"店铺 · {mgr.SITES[site]}", "info"), (f"业务日 {end}", "neutral")]
        if page in {"products","sales","suppliers"}:
            title, desc = {"products":("商品管理","维护商品售价、采购价和上下架状态。"),
                           "sales":("订单管理","创建订单、确认发货、取消与查询。"),
                           "suppliers":("供应商管理","维护商品对应的供应商和历史报价。")}[page]
            render_page_header(title,desc,badges=badge)
            hints = {"products":"管理员可维护商品。", "sales":"财务可建单、取消，采购员可发货。管理员可执行全部操作。", "suppliers":"采购员或管理员可维护报价。"}
            st.caption(f"当前角色 · {role}　{hints[page]} 可在侧栏下方切换。")
            if "record_notice" in state:
                st.success(state.pop("record_notice"))
            if page=="products":
                records.products(data,end)
            elif page=="sales":
                records.sales(data)
            else:
                records.suppliers(data)
        elif page == "home":
            render_home(len(pending))
            st.divider()
            render_page_header("店铺经营概览", "可从侧栏切换店铺和推进日期。", badges=badge)
            shop.overview(data, pending)
        elif page == "approvals":
            _render_approvals_center(data, pos, pending)
        elif page == "audit":
            render_audit()
            st.subheader(f"店铺操作记录 · {mgr.SITES[site]}")
            shop.audit()
        elif page == "demo_store":
            render_page_header("商品联查", "同一商品的采购、结算、投放与售后记录。", badges=badge)
            render_demo_store(linked=True)
        elif page == "timeline":
            render_page_header("经营日期", "按天更新订单、库存、广告和退货。", badges=badge)
            shop.timeline(end)
        elif page == "manage":
            render_page_header("备份与恢复", "只管理当前店铺的本地数据。", badges=badge)
            shop.management(end)
        else:
            routes = {"research":render_research, "supply_chain":render_supply_chain,
                      "profit":render_profit, "ads":render_ads, "cs":render_cs,
                      "imports":render_imports, "walkthrough":render_walkthrough}
            routes.get(page,render_home)()


if __name__ == "__main__":
    main()
