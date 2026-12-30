"""shadcn-admin (Stripe / Linear 风格) Streamlit 统一 UI 组件库。

特点：
1. Slate / Zinc 中性极简色板，主按钮深炭黑 (#0F172A)，语义色仅用于小面积徽章与结论提示。
2. 统一白底圆角卡片、浅灰画布、等宽数字 (tabular-nums) 与浅灰 Placeholder。
3. 所有动态文本在拼入 HTML 前均经过 html.escape() 转义，避免标签破坏。
4. 通过 render_html() 去除行首缩进，防止 Markdown 将多行 HTML 误解析为代码块。
"""

from __future__ import annotations

import html
from typing import Iterable, Mapping, Sequence

import pandas as pd
import streamlit as st

TOKENS = {
    "bg": "#F8FAFC",
    "card": "#FFFFFF",
    "sidebar": "#FFFFFF",
    "border": "#E2E8F0",
    "border_strong": "#CBD5E1",
    "text": "#0F172A",
    "text_muted": "#64748B",
    "placeholder": "#94A3B8",
    "primary": "#0F172A",
    "primary_hover": "#1E293B",
    "subtle": "#F1F5F9",
    "accent": "#2563EB",
    "success_fg": "#15803D",
    "success_bg": "#F0FDF4",
    "success_bd": "#BBF7D0",
    "warn_fg": "#B45309",
    "warn_bg": "#FFFBEB",
    "warn_bd": "#FDE68A",
    "err_fg": "#B91C1C",
    "err_bg": "#FEF2F2",
    "err_bd": "#FECACA",
    "info_fg": "#1D4ED8",
    "info_bg": "#EFF6FF",
    "info_bd": "#BFDBFE",
}


def esc(value: object) -> str:
    """转义 HTML 特殊字符。"""
    return html.escape("" if value is None else str(value), quote=True)


def render_html(markup: str) -> None:
    """去除行首缩进后渲染 HTML，防止 Markdown 误解析为代码块。"""
    cleaned = "\n".join(line.lstrip() for line in markup.splitlines() if line.strip())
    st.markdown(cleaned, unsafe_allow_html=True)


def apply_shadcn_theme() -> None:
    """注入全局 shadcn-admin 风格 CSS（在 app.py 入口调用一次即可）。"""
    t = TOKENS
    css = f"""
    <style>
      html, body, [class*="css"], .stApp {{
        font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI",
                     "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
        color: {t["text"]};
      }}
      .stApp {{ background-color: {t["bg"]}; }}
      header[data-testid="stHeader"] {{ background: transparent; height: 2.6rem; }}
      .block-container,
      [data-testid="stMainBlockContainer"] {{
        width: 100% !important;
        max-width: 1240px !important;
        box-sizing: border-box !important;
        min-width: 0 !important;
        padding: 2.2rem 1.5rem 5.5rem 1.5rem;
      }}
      #MainMenu, footer {{ visibility: hidden; }}
      h1, h2, h3 {{ letter-spacing: -0.02em; color: {t["text"]}; }}
      .tabular-nums {{ font-variant-numeric: tabular-nums; }}

      /* 左侧边栏 */
      section[data-testid="stSidebar"] {{
        background-color: {t["sidebar"]};
        border-right: 1px solid {t["border"]};
      }}
      section[data-testid="stSidebar"][aria-expanded="true"] {{
        min-width: 232px !important;
        max-width: 256px !important;
      }}
      section[data-testid="stSidebar"] > div:first-child {{
        padding: 1rem 0.75rem;
      }}
      .sa-brand {{
        display: flex; align-items: center; gap: 0.65rem;
        padding: 0.25rem 0.35rem 0.75rem 0.35rem;
        border-bottom: 1px solid {t["border"]};
        margin-bottom: 0.55rem;
        min-width: 0;
      }}
      .sa-brand-logo {{
        width: 32px; height: 32px; border-radius: 8px;
        background: {t["primary"]}; color: #FFFFFF;
        display: inline-flex; align-items: center; justify-content: center;
        font-weight: 700; font-size: 0.85rem; flex-shrink: 0;
      }}
      .sa-brand-title {{
        font-size: 0.9rem; font-weight: 650; line-height: 1.25;
        white-space: nowrap;
      }}
      .sa-brand-sub {{
        font-size: 0.72rem; color: {t["text_muted"]};
        white-space: nowrap;
      }}
      .sa-nav-group {{
        font-size: 0.7rem; font-weight: 600; color: {t["text_muted"]};
        letter-spacing: 0.04em; padding: 0.65rem 0.45rem 0.25rem 0.45rem;
      }}
      section[data-testid="stSidebar"] .stButton > button {{
        display: flex !important;
        align-items: center !important;
        width: 100%; justify-content: flex-start !important; text-align: left !important;
        border-radius: 8px; padding: 0.44rem 0.7rem; font-size: 0.84rem;
        min-height: 2.12rem; margin: 0 !important; box-shadow: none !important;
      }}
      section[data-testid="stSidebar"] .stButton > button[kind="secondary"] {{
        background: transparent; color: #334155; border: 1px solid transparent;
      }}
      section[data-testid="stSidebar"] .stButton > button[kind="secondary"]:hover {{
        background: {t["subtle"]}; color: {t["text"]};
      }}
      section[data-testid="stSidebar"] .stButton > button[kind="primary"] {{
        background: {t["subtle"]}; color: {t["text"]}; font-weight: 600;
        border: 1px solid {t["border"]};
      }}
      section[data-testid="stSidebar"] .stButton > button > div,
      section[data-testid="stSidebar"] .stButton > button [data-testid="stMarkdownContainer"],
      section[data-testid="stSidebar"] .stButton > button p {{
        text-align: left !important;
        justify-content: flex-start !important;
        width: 100%;
        font-size: 0.84rem;
        margin: 0 !important;
      }}
      /* 左侧「选品调研 / 供应链与补货 / 利润与对账 / 广告运营 / 客服与退货」可折叠二级子菜单：缩进 + 左侧细竖线 + 纯文字紧凑排版 */
      section[data-testid="stSidebar"] .st-key-research_subnav,
      section[data-testid="stSidebar"] .st-key-supply_subnav,
      section[data-testid="stSidebar"] .st-key-profit_subnav,
      section[data-testid="stSidebar"] .st-key-ads_subnav,
      section[data-testid="stSidebar"] .st-key-cs_subnav {{
        width: auto !important;
        margin: 0.2rem 0 0.4rem 0.55rem !important;
        padding-left: 0.85rem !important;
        border-left: 1.5px solid {t["border_strong"]} !important;
        gap: 0.22rem !important;
        box-sizing: border-box !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_subnav > div,
      section[data-testid="stSidebar"] .st-key-supply_subnav > div,
      section[data-testid="stSidebar"] .st-key-profit_subnav > div,
      section[data-testid="stSidebar"] .st-key-ads_subnav > div,
      section[data-testid="stSidebar"] .st-key-cs_subnav > div {{
        gap: 0.22rem !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_subnav .stButton > button,
      section[data-testid="stSidebar"] .st-key-supply_subnav .stButton > button,
      section[data-testid="stSidebar"] .st-key-profit_subnav .stButton > button,
      section[data-testid="stSidebar"] .st-key-ads_subnav .stButton > button,
      section[data-testid="stSidebar"] .st-key-cs_subnav .stButton > button {{
        display: flex !important;
        min-height: 1.78rem !important;
        padding: 0.26rem 0.55rem !important;
        border-radius: 6px !important;
        margin: 0 !important;
        justify-content: flex-start !important;
        align-items: center !important;
        text-align: left !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_subnav .stButton > button > div,
      section[data-testid="stSidebar"] .st-key-research_subnav .stButton > button [data-testid="stMarkdownContainer"],
      section[data-testid="stSidebar"] .st-key-research_subnav .stButton > button p,
      section[data-testid="stSidebar"] .st-key-supply_subnav .stButton > button > div,
      section[data-testid="stSidebar"] .st-key-supply_subnav .stButton > button [data-testid="stMarkdownContainer"],
      section[data-testid="stSidebar"] .st-key-supply_subnav .stButton > button p,
      section[data-testid="stSidebar"] .st-key-profit_subnav .stButton > button > div,
      section[data-testid="stSidebar"] .st-key-profit_subnav .stButton > button [data-testid="stMarkdownContainer"],
      section[data-testid="stSidebar"] .st-key-profit_subnav .stButton > button p,
      section[data-testid="stSidebar"] .st-key-ads_subnav .stButton > button > div,
      section[data-testid="stSidebar"] .st-key-ads_subnav .stButton > button [data-testid="stMarkdownContainer"],
      section[data-testid="stSidebar"] .st-key-ads_subnav .stButton > button p,
      section[data-testid="stSidebar"] .st-key-cs_subnav .stButton > button > div,
      section[data-testid="stSidebar"] .st-key-cs_subnav .stButton > button [data-testid="stMarkdownContainer"],
      section[data-testid="stSidebar"] .st-key-cs_subnav .stButton > button p {{
        width: 100% !important;
        font-size: 0.78rem !important;
        line-height: 1.3 !important;
        text-align: left !important;
        justify-content: flex-start !important;
        white-space: nowrap !important;
        overflow: hidden !important;
        text-overflow: ellipsis !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_subnav .stButton > button[kind="secondary"],
      section[data-testid="stSidebar"] .st-key-supply_subnav .stButton > button[kind="secondary"],
      section[data-testid="stSidebar"] .st-key-profit_subnav .stButton > button[kind="secondary"],
      section[data-testid="stSidebar"] .st-key-ads_subnav .stButton > button[kind="secondary"],
      section[data-testid="stSidebar"] .st-key-cs_subnav .stButton > button[kind="secondary"] {{
        color: {t["text_muted"]} !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_subnav .stButton > button[kind="secondary"]:hover,
      section[data-testid="stSidebar"] .st-key-supply_subnav .stButton > button[kind="secondary"]:hover,
      section[data-testid="stSidebar"] .st-key-profit_subnav .stButton > button[kind="secondary"]:hover,
      section[data-testid="stSidebar"] .st-key-ads_subnav .stButton > button[kind="secondary"]:hover,
      section[data-testid="stSidebar"] .st-key-cs_subnav .stButton > button[kind="secondary"]:hover {{
        color: {t["text"]} !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_subnav .stButton > button[kind="primary"],
      section[data-testid="stSidebar"] .st-key-supply_subnav .stButton > button[kind="primary"],
      section[data-testid="stSidebar"] .st-key-profit_subnav .stButton > button[kind="primary"],
      section[data-testid="stSidebar"] .st-key-ads_subnav .stButton > button[kind="primary"],
      section[data-testid="stSidebar"] .st-key-cs_subnav .stButton > button[kind="primary"] {{
        background: {t["subtle"]} !important;
        color: {t["text"]} !important;
        font-weight: 600 !important;
        border: 1px solid {t["border"]} !important;
      }}
      .sa-subnav-divider {{
        display: block !important;
        border-top: 1px solid {t["border"]};
        margin: 10px 0 2px 0 !important;
      }}
      .sa-subnav-head {{
        display: block !important;
        font-size: 0.7rem;
        font-weight: 600;
        color: {t["text_muted"]};
        letter-spacing: 0.03em;
        margin: 12px 0 10px 0 !important;
        padding: 0 0.35rem 4px 0.35rem !important;
        line-height: 1.45 !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_hist_group {{
        gap: 6px !important;
        margin-top: 8px !important;
      }}
      section[data-testid="stSidebar"] .st-key-research_hist_group .stButton > button {{
        margin: 2px 0 !important;
        min-height: 1.85rem !important;
        padding: 0.28rem 0.55rem !important;
      }}

      /* 卡片容器与溢出保护（保留纵向滚动，仅对表格/图表开放横向滚动） */
      div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"],
      div[data-testid="stHorizontalBlock"] > div[data-testid="column"] {{
        min-width: 0 !important;
        box-sizing: border-box !important;
      }}
      div[data-testid="stVerticalBlockBorderWrapper"] {{
        background: {t["card"]};
        border: 1px solid {t["border"]} !important;
        border-radius: 12px !important;
        box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
        width: 100% !important;
        max-width: 100% !important;
        box-sizing: border-box !important;
        min-width: 0 !important;
        overflow: visible !important;
      }}
      div[data-testid="stDataFrame"],
      div[data-testid="stPlotlyChart"] {{
        min-width: 0 !important;
        max-width: 100% !important;
        overflow: visible !important;
      }}
      div[data-testid="stExpander"] {{
        background: {t["card"]};
        border: 1px solid {t["border"]};
        border-radius: 10px;
        min-width: 0 !important;
      }}
      /* 页内调研目录按钮紧凑左对齐 */
      .sa-dir-head {{
        font-size: 0.78rem; font-weight: 650; color: {t["text_muted"]};
        letter-spacing: 0.02em; margin-bottom: 0.35rem;
      }}
      .sa-dir-divider {{
        border-top: 1px solid {t["border"]};
        margin: 0.65rem 0 0.45rem 0;
      }}
      .sa-sup-card {{
        border: 1px solid {t["border"]};
        border-radius: 10px;
        padding: 0.85rem 1rem;
        background: #F8FAFC;
        margin-bottom: 0.65rem;
        width: 100%;
        max-width: 100%;
        box-sizing: border-box;
        min-width: 0;
      }}
      .sa-sup-top {{
        display: flex; flex-wrap: wrap; justify-content: space-between;
        align-items: center; gap: 6px;
        width: 100%; box-sizing: border-box; min-width: 0;
      }}
      .sa-sup-grid {{
        display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
        gap: 0.55rem 0.75rem; margin-top: 0.6rem; font-size: 0.8rem;
        width: 100%; box-sizing: border-box; min-width: 0;
      }}
      .sa-sup-foot {{
        margin-top: 0.55rem; padding-top: 0.5rem;
        border-top: 1px dashed {t["border"]};
        font-size: 0.77rem; color: #334155;
        display: flex; flex-wrap: wrap; gap: 0.4rem 1.2rem;
        width: 100%; box-sizing: border-box; min-width: 0;
      }}
      .sa-breadcrumb {{
        display: inline-flex; flex-wrap: wrap; align-items: center; gap: 0.35rem;
        background: {t["subtle"]}; border: 1px solid {t["border"]};
        border-radius: 8px; padding: 0.4rem 0.75rem;
        font-size: 0.82rem; font-weight: 500; color: {t["text"]};
        margin-bottom: 0.65rem;
      }}

      /* 主工作区按钮（兼容 Streamlit 新旧选择器） */
      section.main .stButton > button,
      [data-testid="stMain"] .stButton > button,
      section.main .stDownloadButton > button,
      [data-testid="stMain"] .stDownloadButton > button,
      section.main .stFormSubmitButton > button,
      [data-testid="stMain"] .stFormSubmitButton > button {{
        border-radius: 8px; font-size: 0.83rem; font-weight: 500;
        min-height: 2.25rem; height: auto;
        padding-left: 0.65rem; padding-right: 0.65rem;
        white-space: normal;
      }}
      section.main .stButton > button p,
      [data-testid="stMain"] .stButton > button p {{
        white-space: normal;
        overflow: visible;
        text-overflow: clip;
        line-height: 1.3;
      }}
      section.main .stButton > button[kind="primary"],
      [data-testid="stMain"] .stButton > button[kind="primary"],
      section.main .stFormSubmitButton > button[kind="primary"],
      [data-testid="stMain"] .stFormSubmitButton > button[kind="primary"] {{
        background: {t["primary"]}; color: #FFFFFF; border: 1px solid {t["primary"]};
      }}
      section.main .stButton > button[kind="primary"]:hover,
      [data-testid="stMain"] .stButton > button[kind="primary"]:hover,
      section.main .stFormSubmitButton > button[kind="primary"]:hover,
      [data-testid="stMain"] .stFormSubmitButton > button[kind="primary"]:hover {{
        background: {t["primary_hover"]}; border-color: {t["primary_hover"]};
      }}
      section.main .stButton > button[kind="secondary"],
      [data-testid="stMain"] .stButton > button[kind="secondary"],
      section.main .stDownloadButton > button,
      [data-testid="stMain"] .stDownloadButton > button {{
        background: #FFFFFF; color: {t["text"]}; border: 1px solid {t["border"]};
      }}
      section.main .stButton > button[kind="secondary"]:hover,
      [data-testid="stMain"] .stButton > button[kind="secondary"]:hover,
      section.main .stDownloadButton > button:hover,
      [data-testid="stMain"] .stDownloadButton > button:hover {{
        background: {t["subtle"]}; border-color: {t["border_strong"]};
      }}
      section.main button:disabled,
      [data-testid="stMain"] button:disabled {{
        opacity: 0.45 !important; cursor: not-allowed !important;
      }}

      /* 输入框与浅灰 Placeholder */
      input::placeholder, textarea::placeholder {{
        color: {t["placeholder"]} !important;
        font-weight: 400 !important;
        opacity: 1 !important;
      }}

      /* 自定义组件样式 */
      .sa-page-head {{
        display: flex; flex-wrap: wrap; align-items: flex-start;
        justify-content: space-between; gap: 0.75rem; margin-bottom: 0.85rem;
      }}
      .sa-page-title {{
        font-size: 1.45rem; font-weight: 700; margin: 0; letter-spacing: -0.025em;
      }}
      .sa-page-sub {{ font-size: 0.84rem; color: {t["text_muted"]}; margin-top: 0.25rem; }}
      .sa-badges {{ display: flex; flex-wrap: wrap; gap: 0.4rem; align-items: center; }}
      .sa-badge {{
        display: inline-flex; align-items: center; padding: 0.16rem 0.55rem;
        border-radius: 9999px; font-size: 0.72rem; font-weight: 600;
        border: 1px solid {t["border"]}; background: {t["subtle"]}; color: #334155;
        white-space: nowrap;
      }}
      .sa-badge-dark {{ background: {t["primary"]}; color: #FFFFFF; border-color: {t["primary"]}; }}
      .sa-badge-success {{ background: {t["success_bg"]}; color: {t["success_fg"]}; border-color: {t["success_bd"]}; }}
      .sa-badge-warning {{ background: {t["warn_bg"]}; color: {t["warn_fg"]}; border-color: {t["warn_bd"]}; }}
      .sa-badge-error {{ background: {t["err_bg"]}; color: {t["err_fg"]}; border-color: {t["err_bd"]}; }}
      .sa-badge-info {{ background: {t["info_bg"]}; color: {t["info_fg"]}; border-color: {t["info_bd"]}; }}

      .sa-banner {{
        border-radius: 12px; padding: 1rem 1.15rem; border: 1px solid {t["border"]};
        border-left-width: 4px; background: {t["card"]}; margin-bottom: 0.75rem;
      }}
      .sa-banner-success {{ background: {t["success_bg"]}; border-color: {t["success_bd"]}; border-left-color: #16A34A; }}
      .sa-banner-warning {{ background: {t["warn_bg"]}; border-color: {t["warn_bd"]}; border-left-color: #D97706; }}
      .sa-banner-error   {{ background: {t["err_bg"]}; border-color: {t["err_bd"]}; border-left-color: #DC2626; }}
      .sa-banner-info    {{ background: {t["info_bg"]}; border-color: {t["info_bd"]}; border-left-color: #2563EB; }}
      .sa-banner-title {{ font-size: 1.05rem; font-weight: 700; margin-top: 0.35rem; }}
      .sa-banner-desc {{ font-size: 0.84rem; color: #334155; margin-top: 0.3rem; line-height: 1.55; }}

      .sa-kpi-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
        gap: 0.75rem;
        margin-bottom: 0.75rem;
        width: 100%;
        max-width: 100%;
        box-sizing: border-box;
        min-width: 0;
      }}
      .sa-kpi-grid.sa-kpi-cols-2 {{
        grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      }}
      .sa-kpi-card {{
        background: {t["card"]}; border: 1px solid {t["border"]};
        border-radius: 10px; padding: 0.85rem 0.95rem;
        width: 100%; box-sizing: border-box;
        min-width: 0; overflow-wrap: anywhere;
      }}
      .sa-kpi-label {{ font-size: 0.74rem; color: {t["text_muted"]}; font-weight: 500; }}
      .sa-kpi-val {{ font-size: 1.28rem; font-weight: 700; margin-top: 0.25rem; font-variant-numeric: tabular-nums; }}
      .sa-kpi-unit {{ font-size: 0.76rem; color: {t["text_muted"]}; margin-left: 0.2rem; }}
      .sa-kpi-sub {{ font-size: 0.72rem; color: {t["text_muted"]}; margin-top: 0.2rem; }}

      .sa-steps-wrap {{ display: grid; gap: 0.4rem; }}
      .sa-step {{
        border-radius: 8px; padding: 0.45rem 0.35rem; text-align: center;
        border: 1px solid {t["border"]}; background: #FFFFFF; font-size: 0.73rem;
      }}
      .sa-step-done {{ background: {t["success_bg"]}; border-color: {t["success_bd"]}; color: {t["success_fg"]}; font-weight: 600; }}
      .sa-step-warn {{ background: {t["warn_bg"]}; border-color: {t["warn_bd"]}; color: {t["warn_fg"]}; font-weight: 600; }}
      .sa-step-stop {{ background: {t["err_bg"]}; border-color: #FCA5A5; color: {t["err_fg"]}; font-weight: 700; }}
      .sa-step-active {{ background: {t["primary"]}; border-color: {t["primary"]}; color: #FFFFFF; font-weight: 600; }}
      .sa-step-skip {{ background: {t["subtle"]}; color: {t["text_muted"]}; }}

      .sa-score-row {{
        display: grid; grid-template-columns: minmax(110px, 145px) minmax(60px, 1fr) 42px;
        align-items: center; gap: 0.65rem; margin-bottom: 0.55rem; font-size: 0.8rem;
        min-width: 0;
      }}
      .sa-score-track {{ height: 8px; border-radius: 9999px; background: {t["subtle"]}; overflow: hidden; }}
      .sa-score-fill {{ height: 100%; border-radius: 9999px; }}
      .sa-source-strip {{
        display: flex; flex-wrap: wrap; gap: 0.4rem 1.1rem;
        margin-top: 0.6rem; padding-top: 0.5rem;
        border-top: 1px dashed {t["border"]}; font-size: 0.72rem; color: {t["text_muted"]};
      }}
      .sa-state-box {{
        border: 1px dashed {t["border_strong"]}; background: #FFFFFF;
        border-radius: 12px; padding: 1.75rem 1.25rem; text-align: center;
      }}
      .sa-sec-title {{ font-size: 0.95rem; font-weight: 650; margin: 0 0 0.2rem 0; }}
      .sa-sec-sub {{ font-size: 0.78rem; color: {t["text_muted"]}; margin: 0 0 0.6rem 0; }}

      @media (max-width: 1120px) {{
        .block-container,
        [data-testid="stMainBlockContainer"] {{
          padding: 1.75rem 1.05rem 2.5rem 1.05rem !important;
        }}
        .sa-steps-wrap {{ grid-template-columns: repeat(3, minmax(0, 1fr)) !important; }}
        /* 较窄桌面/分屏下，主区多列输入行与卡片行自动折行，绝不横向裁切 */
        section.main [data-testid="stHorizontalBlock"],
        [data-testid="stMain"] [data-testid="stHorizontalBlock"] {{
          flex-wrap: wrap !important;
          gap: 0.65rem !important;
        }}
        section.main [data-testid="stHorizontalBlock"] > div[data-testid="stColumn"],
        section.main [data-testid="stHorizontalBlock"] > div[data-testid="column"],
        [data-testid="stMain"] [data-testid="stHorizontalBlock"] > div[data-testid="stColumn"],
        [data-testid="stMain"] [data-testid="stHorizontalBlock"] > div[data-testid="column"] {{
          flex: 1 1 165px !important;
          width: auto !important;
          min-width: 140px !important;
        }}
      }}
      @media (max-width: 640px) {{
        .stApp {{
          overflow-x: hidden !important;
        }}
        .block-container,
        [data-testid="stMainBlockContainer"] {{
          padding: 1.2rem 0.7rem 3rem 0.7rem !important;
        }}
        .sa-kpi-grid,
        .sa-kpi-grid.sa-kpi-cols-2 {{
          grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)) !important;
        }}
        .sa-sup-grid {{
          grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
        }}
        [data-testid="stDataFrame"] {{
          overflow-x: auto !important;
        }}
      }}
      /* 主工作区纵向滚动保持畅通且滚动条清晰可见 */
      section[data-testid="stMain"] {{
        overflow-y: auto !important;
        scrollbar-width: auto !important;
      }}
      /* 主工作区「开始分析」按钮始终防截断 */
      div[data-testid="stForm"] button[kind="primaryFormSubmit"],
      div[data-testid="stForm"] button[type="submit"],
      section.main .stFormSubmitButton > button,
      [data-testid="stMain"] .stFormSubmitButton > button {{
        min-width: 96px !important;
        white-space: nowrap !important;
      }}
      @media (max-width: 900px) {{
        /* 窄屏输入栏自动折行，防止「开始分析」和站点下拉被压扁截断 */
        div[data-testid="stForm"] [data-testid="stHorizontalBlock"] {{
          flex-wrap: wrap !important;
          gap: 0.5rem !important;
        }}
        div[data-testid="stForm"] [data-testid="stHorizontalBlock"] > div {{
          flex: 1 1 140px !important;
          width: auto !important;
          min-width: 120px !important;
        }}
      }}
    </style>
    """
    render_html(css)


def badge_html(text: str, variant: str = "neutral") -> str:
    cls = "" if variant == "neutral" else f"sa-badge-{variant}"
    return f'<span class="sa-badge {cls}">{esc(text)}</span>'


def render_online_handoff() -> None:
    from datetime import datetime
    from workbench_core import validate_handoff_binding

    h = st.session_state.get("handoff_research") or {}
    if h.get("mode") != "real":
        return
    valid, reason = validate_handoff_binding(st.session_state, h)
    if not valid:
        st.warning(reason)
        return
    with st.container(border=True):
        st.write("选品试算 · " + h["keyword"] + " · " + h["marketplace"])
        st.caption("选品页确认的单件估算，不计入 ERP 账目，不自动绑定 SKU 或下采购单。")
        for col, (label, key) in zip(st.columns(4), [
            ("售价", "sale_price_usd"), ("成本", "confirmed_cost_usd"),
            ("采购上限", "ref_price_usd"), ("预计净利", "net_profit_usd")]):
            col.metric(label, "$" + str(h[key]))
        if h.get("supplier_name"):
            try:
                age = datetime.now().timestamp() - datetime.fromisoformat(h["supplier_at"]).timestamp()
            except (KeyError, TypeError, ValueError):
                age = 3600
            if 0 <= age < 3600:
                st.text(f"1688 线索 · {h['supplier_name']} · 起订量 {h.get('moq') or '待核实'} · 参考单价 ¥{h.get('suggested_cost_cny') or '待核实'}")
            else:
                st.warning("1688 报价已过期或缺少时间，请重新核价。")


def render_page_header(title: str, subtitle: str = "", badges: Sequence[tuple[str, str]] | None = None) -> None:
    b_html = "".join(badge_html(txt, var) for txt, var in (badges or []))
    sub_html = f'<div class="sa-page-sub">{esc(subtitle)}</div>' if subtitle else ""
    render_html(
        f"""
        <div class="sa-page-head">
          <div><h1 class="sa-page-title">{esc(title)}</h1>{sub_html}</div>
          <div class="sa-badges">{b_html}</div>
        </div>
        """
    )


def render_section_header(title: str, subtitle: str = "") -> None:
    sub = f'<div class="sa-sec-sub">{esc(subtitle)}</div>' if subtitle else ""
    render_html(f'<div class="sa-sec-title">{esc(title)}</div>{sub}')


def render_conclusion_banner(level: str, badge_text: str, title: str, summary: str, right_note: str = "") -> None:
    lv = level if level in {"success", "warning", "error", "info"} else "info"
    note = f'<span style="font-size:0.75rem;color:#64748B;">{esc(right_note)}</span>' if right_note else ""
    render_html(
        f"""
        <div class="sa-banner sa-banner-{lv}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;flex-wrap:wrap;">
            {badge_html(badge_text, lv)}{note}
          </div>
          <div class="sa-banner-title">{esc(title)}</div>
          <div class="sa-banner-desc">{esc(summary)}</div>
        </div>
        """
    )


def render_kpi_grid(items: Sequence[Mapping[str, str]], cols: int = 4) -> None:
    tone_color = {
        "default": TOKENS["text"],
        "success": TOKENS["success_fg"],
        "warning": TOKENS["warn_fg"],
        "error": TOKENS["err_fg"],
    }
    cards = []
    for it in items:
        c = tone_color.get(it.get("tone", "default"), TOKENS["text"])
        u = f'<span class="sa-kpi-unit">{esc(it["unit"])}</span>' if it.get("unit") else ""
        s = f'<div class="sa-kpi-sub">{esc(it["sub"])}</div>' if it.get("sub") else ""
        cards.append(
            f'<div class="sa-kpi-card"><div class="sa-kpi-label">{esc(it["label"])}</div>'
            f'<div class="sa-kpi-val" style="color:{c};">{esc(it["value"])}{u}</div>{s}</div>'
        )
    grid_cls = "sa-kpi-grid sa-kpi-cols-2" if cols == 2 else "sa-kpi-grid"
    render_html(f'<div class="{grid_cls}">' + "".join(cards) + "</div>")


def render_step_tracker(steps: Sequence[Mapping[str, str]], columns: int | None = None, caption: str = "") -> None:
    icon_map = {"done": "✓", "warn": "!", "stop": "■", "active": "●", "skip": "–", "pending": "○"}
    cnt = columns or max(1, len(steps))
    cells = []
    for stp in steps:
        status = stp.get("status", "pending")
        cls = f"sa-step-{status}" if status in icon_map else ""
        cells.append(
            f'<div class="sa-step {cls}" title="{esc(stp.get("tip", ""))}">'
            f'<div>{icon_map.get(status, "○")}</div><div>{esc(stp["label"])}</div></div>'
        )
    if caption:
        st.caption(caption)
    render_html(
        f'<div class="sa-steps-wrap" style="grid-template-columns:repeat({cnt},minmax(0,1fr));">'
        + "".join(cells)
        + "</div>"
    )


def render_score_bars(rows: Sequence[Mapping[str, object]]) -> None:
    out = []
    for r in rows:
        score = float(r.get("score", 0))
        color = "#0F172A" if score >= 75 else ("#D97706" if score >= 60 else "#DC2626")
        out.append(
            f'<div class="sa-score-row">'
            f'<div><b>{esc(r["label"])}</b> <span style="color:#64748B;font-size:0.72rem;">({esc(r["weight"])})</span></div>'
            f'<div class="sa-score-track"><div class="sa-score-fill" style="width:{min(100,max(0,score)):.1f}%;background:{color};"></div></div>'
            f'<div class="tabular-nums" style="text-align:right;font-weight:650;">{score:.0f}</div></div>'
        )
    render_html("".join(out))


def render_source_strip(source: str, confidence: str, updated_at: str) -> None:
    color = TOKENS["success_fg"] if confidence == "High" else (TOKENS["warn_fg"] if confidence == "Medium" else TOKENS["err_fg"])
    render_html(
        f'<div class="sa-source-strip">'
        f'<span>来源：<b>{esc(source)}</b></span>'
        f'<span>置信度：<b style="color:{color};">{esc(confidence)}</b></span>'
        f'<span>更新时间：<b>{esc(updated_at)}</b></span></div>'
    )


def render_state_card(title: str, description: str) -> None:
    render_html(
        f'<div class="sa-state-box">'
        f'<div style="font-size:0.95rem;font-weight:650;margin-bottom:0.25rem;">{esc(title)}</div>'
        f'<div style="font-size:0.82rem;color:#64748B;max-width:540px;margin:0 auto;">{esc(description)}</div></div>'
    )


def render_evidence_table(records: Iterable[Mapping[str, str]]) -> None:
    rows = list(records)
    with st.expander(f"查看数据来源、证据与缺项明细（{len(rows)} 项，默认收起）", expanded=False):
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
