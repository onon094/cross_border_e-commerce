"""跨境电商 Agent 平台 · Streamlit 统一底座入口（shadcn-admin 风格）。"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import streamlit as st

from ui_components import apply_shadcn_theme, render_html, render_page_header, render_state_card
from views.ads import ADS_STAGES, render_ads
from views.cs import CS_STAGES, render_cs
from views.home import render_home
from views.profit import PROFIT_STAGES, render_profit
from views.research import STAGES, render_research
from views.supply_chain import SUPPLY_STAGES, render_supply_chain

st.set_page_config(
    page_title="跨境电商 Agent 工作台",
    page_icon="◈",
    layout="wide",
    initial_sidebar_state="expanded",
)
apply_shadcn_theme()


def _sync_pending_approvals() -> int:
    sc_cnt = sum(1 for r in st.session_state.get("sc_approvals", []) if r.get("status") == "待审批")
    fin_cnt = sum(1 for r in st.session_state.get("fin_approvals", []) if r.get("status") == "待审批")
    ads_cnt = sum(1 for r in st.session_state.get("ads_approvals", []) if r.get("status") == "待审批")
    cs_cnt = sum(1 for r in st.session_state.get("cs_approvals", []) if r.get("status") == "待审批")
    total = sc_cnt + fin_cnt + ads_cnt + cs_cnt
    st.session_state["pending_approvals"] = total
    return total


def _init_state() -> None:
    st.session_state.setdefault("current_page", "research")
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


def _render_sidebar() -> None:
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
        render_html('<div class="sa-nav-group">核心业务</div>')
        _nav_btn("home", "概览首页")
        _render_research_nav()
        _render_supply_nav()
        _render_profit_nav()
        _render_ads_nav()
        _render_cs_nav()

        render_html('<div class="sa-nav-group">常用工具</div>')
        pend = _sync_pending_approvals()
        _nav_btn("approvals", f"审批中心  ·  {pend}" if pend else "审批中心")
        _nav_btn("imports", "导入表格")

        st.divider()
        st.session_state["data_mode"] = st.selectbox(
            "数据来源",
            ["本地样例（推荐）", "教学 ERP / 在线"],
            index=0 if "样例" in st.session_state["data_mode"] else 1,
        )
        st.session_state["user_role"] = st.selectbox(
            "当前角色（权限体验）",
            ["计划员", "采购员", "财务", "审批主管", "管理员", "查看者"],
            index=0,
        )
        with st.expander("验收与系统工具", expanded=False):
            _nav_btn("walkthrough", "46 项验收清单")
            _nav_btn("audit", "操作审计记录")


def _stub(title: str, desc: str) -> None:
    render_page_header(title, desc, badges=[(st.session_state["data_mode"], "info")])
    render_state_card(
        f"「{title}」模块骨架已就绪",
        "在 views/ 下新增对应页面文件并注册到 app.py 的 routes 字典即可接入，直接复用 ui_components.py 组件库。",
    )


_APPROVER_ROLES = {"财务", "审批主管", "管理员"}


def _review_center_item(state_key: str, order_id: str, new_status: str, reviewer: str) -> None:
    rows: list[dict] = [dict(r) for r in st.session_state.get(state_key, [])]
    changed = False
    for r in rows:
        if r.get("order_id") == order_id and r.get("status") == "待审批":
            r["status"] = new_status
            r["reviewed_by"] = reviewer
            r["reviewed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            changed = True
            break
    if changed:
        st.session_state[state_key] = rows
        _sync_pending_approvals()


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
        c_info, c_ok, c_no = st.columns([3.4, 0.8, 0.8])
        with c_info:
            st.caption(f"待审批：**{oid}** · {title}（提审：{r.get('submitted_by', '—')}）")
        with c_ok:
            if st.button("通过", key=f"hub_ok_{state_key}_{oid}", type="primary", disabled=not can_review, use_container_width=True):
                _review_center_item(state_key, oid, "已通过", role)
                st.rerun()
        with c_no:
            if st.button("驳回", key=f"hub_no_{state_key}_{oid}", type="secondary", disabled=not can_review, use_container_width=True):
                _review_center_item(state_key, oid, "已驳回", role)
                st.rerun()


def _render_approvals_center() -> None:
    pend = _sync_pending_approvals()
    role = st.session_state.get("user_role", "计划员")
    render_page_header(
        "审批中心",
        "当前为本地演示模式，切换左侧角色可验证审批权限校验；来自供应链、利润、广告与客服的审批单会实时同步至此。",
        badges=[(st.session_state["data_mode"], "info"), (f"当前角色：{role}", "neutral"), (f"待审批：{pend}", "warning" if pend else "neutral")],
    )
    sc_approvals: list[dict] = list(st.session_state.get("sc_approvals", []))
    fin_approvals: list[dict] = list(st.session_state.get("fin_approvals", []))
    ads_approvals: list[dict] = list(st.session_state.get("ads_approvals", []))
    cs_approvals: list[dict] = list(st.session_state.get("cs_approvals", []))
    if not sc_approvals and not fin_approvals and not ads_approvals and not cs_approvals:
        render_state_card("暂无新提交的审批单", "前往「供应链与补货」「利润与对账」「广告运营」或「客服与退货」提交审批后，单据会实时出现在这里。")
        return
    if sc_approvals:
        st.markdown("**供应链补货审批单**")
        col_map = {
            "order_id": "审批单号",
            "title": "补货场景",
            "total_qty": "补货数量（件）",
            "budget_cny": "货款预算（CNY）",
            "channel": "头程渠道",
            "eta_date": "预计到仓",
            "risk_count": "风险 SKU 数",
            "submitted_by": "提审角色",
            "submitted_at": "提审时间",
            "status": "状态",
            "reviewed_by": "审核人",
            "reviewed_at": "审核时间",
        }
        st.dataframe(pd.DataFrame(sc_approvals).fillna("待核实").rename(columns=col_map), use_container_width=True, hide_index=True)
        _render_pending_actions("sc_approvals", sc_approvals, role)
    if fin_approvals:
        st.markdown("**财务对账复核单**")
        f_map = {
            "order_id": "复核单号",
            "title": "对账场景",
            "diff_count": "差异笔数",
            "diff_amount": "差异金额",
            "submitted_by": "提审角色",
            "submitted_at": "提审时间",
            "status": "状态",
            "reviewed_by": "审核人",
            "reviewed_at": "审核时间",
        }
        st.dataframe(pd.DataFrame(fin_approvals).fillna("待核实").rename(columns=f_map), use_container_width=True, hide_index=True)
        _render_pending_actions("fin_approvals", fin_approvals, role)
    if ads_approvals:
        st.markdown("**广告调优实验单**")
        a_map = {
            "order_id": "实验单号",
            "title": "诊断批次",
            "exp_count": "实验单数",
            "risk_level": "风险档位",
            "submitted_by": "提审角色",
            "submitted_at": "提审时间",
            "status": "状态",
            "reviewed_by": "审核人",
            "reviewed_at": "审核时间",
        }
        st.dataframe(pd.DataFrame(ads_approvals).fillna("待核实").rename(columns=a_map), use_container_width=True, hide_index=True)
        _render_pending_actions("ads_approvals", ads_approvals, role)
    if cs_approvals:
        st.markdown("**售后补偿审批单**")
        c_map = {
            "order_id": "售后单号",
            "title": "处理场景",
            "action_type": "审批动作",
            "amount": "预估金额",
            "submitted_by": "提审角色",
            "submitted_at": "提审时间",
            "status": "状态",
            "reviewed_by": "审核人",
            "reviewed_at": "审核时间",
        }
        st.dataframe(pd.DataFrame(cs_approvals).fillna("待核实").rename(columns=c_map), use_container_width=True, hide_index=True)
        _render_pending_actions("cs_approvals", cs_approvals, role)


def main() -> None:
    _init_state()
    _render_sidebar()
    routes = {
        "home": render_home,
        "research": render_research,
        "supply_chain": render_supply_chain,
        "supply": render_supply_chain,
        "profit": render_profit,
        "ads": render_ads,
        "cs": render_cs,
        "approvals": _render_approvals_center,
        "imports": lambda: _stub("导入表格", "选择报表类型 → 下载模板 → 上传并核对成功行与错误行。"),
        "walkthrough": lambda: _stub("46 项验收清单", "收敛需求文档 ACC-001 ~ ACC-046，支持一键跳转复现验收。"),
        "audit": lambda: _stub("操作审计记录", "记录策略版本、动作类型、风险档位、审批引用与幂等键。"),
    }
    routes.get(st.session_state["current_page"], render_home)()


if __name__ == "__main__":
    main()
