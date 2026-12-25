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
        page_title="跨境电商 AI Agent 平台｜供应链补货决策",
        page_icon="📦",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
    inject_enterprise_styles()

    st.markdown(
        """
        <div class="enterprise-header">
            <h1>跨境电商 AI Agent 平台 · 供应链计划工作台</h1>
            <p>任务 01｜单店单仓单商品补货确定性试算（仅本地模拟演示，未连接 ERP / 数据库 / 大模型）</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    (tab_replenishment,) = st.tabs(["Tab 1｜补货决策"])
    with tab_replenishment:
        render_replenishment_tab()
