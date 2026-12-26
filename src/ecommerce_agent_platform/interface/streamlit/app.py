"""跨境电商 AI Agent 平台 Streamlit 主界面壳层。

架构约定（任务 01）：
- 工程根目录 streamlit_app.py 为薄入口，仅调用本模块的 run_app()；
- 首轮仅呈现 Tab 1（补货决策），不创建多余空白标签页；
- 后续模块按任务逐步追加为六个标签页，内部 pages/ 仅作视图模块目录。
"""

from __future__ import annotations

import streamlit as st

from ecommerce_agent_platform.interface.streamlit.components.metric_cards import (
    inject_enterprise_styles,
)
from ecommerce_agent_platform.interface.streamlit.pages.replenishment_tab import (
    render_replenishment_tab,
)


def run_app() -> None:
    """配置并运行 Streamlit 企业后台应用。"""
    st.set_page_config(
        page_title="供应链计划｜补货试算工作台",
        page_icon="📦",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
    inject_enterprise_styles()

    st.markdown(
        """
        <nav class="wb-topbar" aria-label="主导航">
            <div class="wb-topbar-left">
                <div class="wb-brand">
                    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                        <rect x="2" y="13" width="4.5" height="9" rx="1.5" fill="#2dd4bf"></rect>
                        <rect x="9.5" y="7" width="4.5" height="15" rx="1.5" fill="#10b981"></rect>
                        <rect x="17" y="2" width="4.5" height="20" rx="1.5" fill="#34d399"></rect>
                    </svg>
                    <span>供应链计划</span>
                </div>
                <span class="wb-nav-active">补货试算</span>
            </div>
            <div class="wb-topbar-right">本地模拟 / 未下单</div>
        </nav>
        """,
        unsafe_allow_html=True,
    )

    render_replenishment_tab()
