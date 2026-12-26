"""跨境电商 AI Agent 平台 Streamlit 主界面壳层。

架构约定：
- 工程根目录 streamlit_app.py 为薄入口，仅调用本模块的 run_app()；
- 统一导航接入五页：选品调研、供应链与模拟采购、利润与对账、广告运营、智能客服；
- 默认仍打开供应链页，保持既有公共入口与零 selectbox 页面断言；
- 每次仅渲染当前页，避免多页同时挂载导致控件冲突；
- 内部 pages/ 仅作视图模块目录，不创建根 pages/。
"""

from __future__ import annotations

import streamlit as st

from ecommerce_agent_platform.interface.streamlit.components.metric_cards import (
    inject_enterprise_styles,
)
from ecommerce_agent_platform.interface.streamlit.pages.advertising_operations_tab import (
    render as render_advertising_operations_tab,
)
from ecommerce_agent_platform.interface.streamlit.pages.customer_service_tab import (
    render as render_customer_service_tab,
)
from ecommerce_agent_platform.interface.streamlit.pages.product_research_tab import (
    render as render_product_research_tab,
)
from ecommerce_agent_platform.interface.streamlit.pages.profit_reconciliation_tab import (
    render as render_profit_reconciliation_tab,
)
from ecommerce_agent_platform.interface.streamlit.pages.replenishment_tab import (
    render_replenishment_tab,
)

NAV_PRODUCT_RESEARCH = "选品调研"
NAV_SUPPLY_CHAIN = "供应链与模拟采购"
NAV_PROFIT = "利润与对账"
NAV_ADVERTISING = "广告运营"
NAV_CUSTOMER_SERVICE = "智能客服"
NAV_OPTIONS = (
    NAV_PRODUCT_RESEARCH,
    NAV_SUPPLY_CHAIN,
    NAV_PROFIT,
    NAV_ADVERTISING,
    NAV_CUSTOMER_SERVICE,
)
NAV_SESSION_KEY = "mvp_nav_page"
DEFAULT_NAV_PAGE = NAV_SUPPLY_CHAIN


def run_app() -> None:
    """配置并运行 Streamlit 企业后台应用。"""
    st.set_page_config(
        page_title="跨境电商 Agent 平台｜周二联演",
        page_icon="📦",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    inject_enterprise_styles()

    if NAV_SESSION_KEY not in st.session_state:
        st.session_state[NAV_SESSION_KEY] = DEFAULT_NAV_PAGE

    current_page = st.session_state[NAV_SESSION_KEY]
    st.markdown(
        f"""
        <nav class="wb-topbar" aria-label="主导航">
            <div class="wb-topbar-left">
                <div class="wb-brand">
                    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                        <rect x="2" y="13" width="4.5" height="9" rx="1.5" fill="#2dd4bf"></rect>
                        <rect x="9.5" y="7" width="4.5" height="15" rx="1.5" fill="#10b981"></rect>
                        <rect x="17" y="2" width="4.5" height="20" rx="1.5" fill="#34d399"></rect>
                    </svg>
                    <span>跨境电商 Agent 平台</span>
                </div>
                <span class="wb-nav-active">{current_page}</span>
            </div>
            <div class="wb-topbar-right">本地模拟 / 未下单</div>
        </nav>
        """,
        unsafe_allow_html=True,
    )

    selected = st.radio(
        "周二演示导航",
        options=list(NAV_OPTIONS),
        horizontal=True,
        key=NAV_SESSION_KEY,
        label_visibility="collapsed",
    )

    if selected == NAV_PRODUCT_RESEARCH:
        render_product_research_tab()
    elif selected == NAV_PROFIT:
        render_profit_reconciliation_tab()
    elif selected == NAV_ADVERTISING:
        render_advertising_operations_tab()
    elif selected == NAV_CUSTOMER_SERVICE:
        render_customer_service_tab()
    else:
        render_replenishment_tab()
