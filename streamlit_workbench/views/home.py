"""概览首页：问题导向入口。"""

from __future__ import annotations

import streamlit as st

from ui_components import render_html, render_page_header

MODULES = [
    {
        "page": "research",
        "title": "选品调研",
        "q": "这个品值不值得卖？",
        "desc": "自动识别意图，一屏查看 9 步调研状态、类目树与 BSR、利润试算及 1688 货源缓存。",
        "cta": "进入选品调研 →",
        "status": "已接入",
    },
    {
        "page": "supply_chain",
        "title": "供应链与补货",
        "q": "补多少货、找谁买、批完怎么到货？",
        "desc": "比较供应商报价、核对库存，提交采购申请并跟踪到货。",
        "cta": "进入供应链与补货 →",
        "status": "已接入",
    },
    {
        "page": "profit",
        "title": "利润与对账",
        "q": "到底赚了没，哪笔款对不上？",
        "desc": "登记销售，核对结算、成本和汇率，查看利润变化。",
        "cta": "进入利润与对账 →",
        "status": "已接入",
    },
    {
        "page": "ads",
        "title": "广告运营",
        "q": "钱花哪了，要不要调预算？",
        "desc": "查看广告支出和归因销售额，比较预算调整前后的表现。",
        "cta": "进入广告运营 →",
        "status": "已接入",
    },
    {
        "page": "cs",
        "title": "客服与退货",
        "q": "买家消息怎么回才不踩雷？",
        "desc": "处理退货、跟进工单，查询知识库并生成回复草稿。",
        "cta": "进入客服与退货 →",
        "status": "知识库已接",
    },
    {
        "page": "approvals",
        "title": "审批中心",
        "q": "哪些单子需要人工拍板？",
        "desc": "汇总供应链补货、财务复核、广告实验与售后补偿审批单，支持按角色通过或驳回。",
        "cta": "进入审批中心 →",
        "status": "待审批 0",
    },
]

_NAV_FLAG_BY_PAGE = {
    "research": "research_nav_expanded",
    "supply_chain": "supply_nav_expanded",
    "profit": "profit_nav_expanded",
    "ads": "ads_nav_expanded",
    "cs": "cs_nav_expanded",
}


def render_home(store_pending=0) -> None:
    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    render_page_header(
        "今天想解决什么问题？",
        "输入问题或选择下方模块开始分析。店铺操作仅保存在本机，不会执行付款或线上调价。",
        badges=[(mode, "info" if "样例" in mode else "success"), (f"当前角色：{st.session_state.get('user_role', '计划员')}", "neutral")],
    )
    with st.container(border=True):
        c1, c2 = st.columns([4, 1])
        q = c1.text_input("快速开始", placeholder="输入品类或问题，如：宠物饮水机 / 算一下卖 $29.99 的利润", label_visibility="collapsed")
        if c2.button("开始分析 →", type="primary", use_container_width=True):
            if q.strip():
                st.session_state["research_query_input"] = q.strip()
            st.session_state["current_page"] = "research"
            st.rerun()

    for start in (0, 3):
        cols = st.columns(3)
        for col, item in zip(cols, MODULES[start : start + 3]):
            badge_txt = f"待审批 {int(st.session_state.get('pending_approvals', 0))+store_pending}" if item["page"] == "approvals" else item["status"]
            with col, st.container(border=True):
                render_html(
                    f"""
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;">
                      <span style="font-size:0.96rem;font-weight:650;color:#0F172A;">{item['title']}</span>
                      <span class="sa-badge" style="font-size:0.68rem;">{badge_txt}</span>
                    </div>
                    <div style="font-size:0.83rem;font-weight:600;color:#334155;margin-top:0.5rem;">{item['q']}</div>
                    <div style="font-size:0.76rem;color:#64748B;line-height:1.5;margin-top:0.25rem;min-height:2.9rem;">{item['desc']}</div>
                    """
                )
                if st.button(item["cta"], key=f"home_go_{item['page']}", use_container_width=True, type="primary" if item["page"] == "research" else "secondary"):
                    st.session_state["current_page"] = item["page"]
                    for pg, flag in _NAV_FLAG_BY_PAGE.items():
                        st.session_state[flag] = pg == item["page"]
                    st.rerun()
