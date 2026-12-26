"""企业级后台展示组件（状态徽章、指标卡片与表格数据整理）。

仅负责展示格式化，不包含任何业务规则计算。
"""

from __future__ import annotations

import html
from datetime import date, datetime
from typing import Any, Sequence

import streamlit as st

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    InTransitEvaluationItem,
    InTransitShipment,
    InventorySnapshot,
    ReplenishmentDraft,
)
from ecommerce_agent_platform.share.money import format_cny

SHIPMENT_STATUS_ZH: dict[str, str] = {
    "confirmed": "已确认 (confirmed)",
    "unconfirmed": "未确认 (unconfirmed)",
    "draft": "草稿 (draft)",
    "pending": "待确认 (pending)",
    "cancelled": "已取消 (cancelled)",
}


def inject_enterprise_styles() -> None:
    """注入补货测试工作台简洁企业级样式（匹配深色紧凑顶栏 + 左 30% 右 70% 双栏设计稿）。"""
    st.markdown(
        """
        <style>
        /* 全局画布与紧凑顶栏 */
        .stApp {
            background-color: #ffffff;
            color: #102a30;
        }
        div[data-testid="stDecoration"] {
            display: none;
        }
        header[data-testid="stHeader"] {
            background-color: #102b30;
            height: 2.2rem;
            border-bottom: none;
        }
        header[data-testid="stHeader"] button,
        header[data-testid="stHeader"] a,
        header[data-testid="stHeader"] span {
            color: #cbd5e1 !important;
        }
        .block-container {
            padding: 2.2rem 0 2rem 0 !important;
            max-width: 100% !important;
            overflow-x: hidden;
        }
        .wb-topbar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 0.75rem;
            background-color: #102b30;
            color: #f8fafc;
            padding: 0 1.75rem;
            min-height: 52px;
            width: 100%;
            box-sizing: border-box;
            margin-bottom: 0;
        }
        .wb-topbar-left {
            display: flex;
            align-items: center;
            gap: 2.1rem;
            flex-wrap: wrap;
        }
        .wb-brand {
            display: inline-flex;
            align-items: center;
            gap: 0.55rem;
            font-size: 1.12rem;
            font-weight: 700;
            color: #ffffff;
            letter-spacing: 0.01em;
            white-space: nowrap;
        }
        .wb-nav-active {
            position: relative;
            display: inline-flex;
            align-items: center;
            height: 52px;
            font-size: 0.96rem;
            font-weight: 600;
            color: #ffffff;
            border-bottom: 3px solid #2dd4bf;
            box-sizing: border-box;
            white-space: nowrap;
        }
        .wb-topbar-right {
            font-size: 0.88rem;
            color: #d6e4e6;
            white-space: nowrap;
        }

        /* 双栏工作台主体容器 */
        .st-key-sc_left_rail {
            background-color: #f3f7f7;
            border-right: 1px solid #e2e8ea;
            padding: 1.25rem 1.35rem 1.75rem 1.5rem;
            min-height: calc(100vh - 88px);
            box-sizing: border-box;
            min-width: 0;
        }
        .st-key-sc_right_canvas {
            background-color: #ffffff;
            padding: 1.35rem 2.1rem 2rem 1.4rem;
            box-sizing: border-box;
            min-width: 0;
        }

        /* 左侧分区标题 */
        .wb-rail-heading {
            font-size: 0.95rem;
            font-weight: 700;
            color: #132c31;
            margin: 0.25rem 0 0.5rem 0;
            line-height: 1.35;
        }
        .wb-rail-heading-tight {
            margin: 0.95rem 0 0.35rem 0;
        }
        .wb-param-label {
            display: flex;
            align-items: center;
            height: 2.35rem;
            font-size: 0.9rem;
            color: #334e54;
            font-weight: 500;
            white-space: normal;
            line-height: 1.25;
        }

        /* 按钮基础风格：主试算按钮 + 恢复默认链接按钮 + 左侧商品/场景按钮 */
        .st-key-sc_run_simulation_btn button {
            background-color: #046c4e !important;
            border: 1px solid #046c4e !important;
            color: #ffffff !important;
            font-weight: 700 !important;
            font-size: 0.96rem !important;
            min-height: 2.85rem !important;
            border-radius: 7px !important;
            margin-top: 0.45rem;
        }
        .st-key-sc_run_simulation_btn button:hover {
            background-color: #03543d !important;
            border-color: #03543d !important;
        }
        .st-key-sc_reset_defaults_btn {
            display: flex;
            justify-content: flex-end;
            align-items: center;
            margin-top: 0.85rem;
        }
        .st-key-sc_reset_defaults_btn button {
            background: transparent !important;
            border: none !important;
            color: #046c4e !important;
            font-size: 0.86rem !important;
            font-weight: 600 !important;
            padding: 0.15rem 0.25rem !important;
            min-height: 0 !important;
            box-shadow: none !important;
        }
        .st-key-sc_reset_defaults_btn button:hover {
            text-decoration: underline;
            background: transparent !important;
        }
        [class*="st-key-sc_product_btn_"] button {
            border-radius: 7px !important;
            min-height: 2.55rem !important;
            font-size: 0.88rem !important;
            font-weight: 600 !important;
            white-space: normal !important;
            word-break: break-word !important;
            line-height: 1.25 !important;
            background-color: #ffffff !important;
            border: 1px solid #cfdadb !important;
            color: #1f373d !important;
            padding: 0.35rem 0.55rem !important;
        }
        [class*="st-key-sc_product_btn_"] button:hover:not(:disabled) {
            border-color: #046c4e !important;
        }
        [class*="st-key-sc_scenario_btn_"] button {
            justify-content: flex-start !important;
            text-align: left !important;
            border-radius: 6px !important;
            min-height: 2.3rem !important;
            font-size: 0.89rem !important;
            font-weight: 500 !important;
            background-color: transparent !important;
            border: 1px solid transparent !important;
            color: #243b41 !important;
            padding: 0.35rem 0.7rem !important;
            white-space: normal !important;
            word-break: break-word !important;
            line-height: 1.3 !important;
            box-shadow: none !important;
        }
        [class*="st-key-sc_scenario_btn_"] button > div,
        [class*="st-key-sc_scenario_btn_"] button [data-testid="stMarkdownContainer"] {
            justify-content: flex-start !important;
            text-align: left !important;
            width: 100% !important;
        }
        [class*="st-key-sc_scenario_btn_"] button p {
            text-align: left !important;
            margin: 0 !important;
            width: 100% !important;
        }
        .st-key-sc_run_simulation_btn button:focus,
        .st-key-sc_run_simulation_btn button:focus-visible {
            outline: 2px solid #046c4e !important;
            outline-offset: 2px !important;
            box-shadow: 0 0 0 3px rgba(4, 108, 78, 0.2) !important;
        }
        [class*="st-key-sc_scenario_btn_"] button:hover:not(:disabled) {
            background-color: #e7f0ef !important;
        }
        [class*="st-key-sc_scenario_btn_"] button:disabled {
            color: #8c9da1 !important;
            background-color: transparent !important;
            border-color: transparent !important;
            opacity: 1 !important;
            cursor: not-allowed !important;
        }
        .st-key-sc_req_expander details {
            border: none !important;
            background: transparent !important;
        }
        .st-key-sc_req_expander summary {
            padding-left: 0 !important;
            color: #334e54 !important;
            font-size: 0.88rem !important;
            font-weight: 500 !important;
        }

        /* 右侧商品标题与摘要行（禁止省略截断） */
        .wb-product-header {
            display: flex;
            align-items: baseline;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 0.6rem;
            margin-bottom: 0.3rem;
        }
        .wb-product-title {
            font-size: 1.48rem;
            font-weight: 800;
            color: #102a30;
            margin: 0;
            line-height: 1.3;
            word-break: break-word;
        }
        .wb-demo-pill {
            display: inline-block;
            font-size: 0.78rem;
            font-weight: 600;
            color: #0f4c5c;
            background-color: #e6f2f5;
            border: 1px solid #c5dfe6;
            border-radius: 999px;
            padding: 0.14rem 0.55rem;
            margin-left: 0.45rem;
            vertical-align: middle;
        }
        .wb-asof {
            font-size: 0.9rem;
            color: #4f6469;
            white-space: normal;
        }
        .wb-fact-strip {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 0.45rem 0.7rem;
            font-size: 0.92rem;
            color: #556b70;
            margin-bottom: 1.1rem;
            line-height: 1.45;
        }
        .wb-fact-strip strong {
            color: #162f34;
            font-weight: 700;
        }
        .wb-fact-missing {
            color: #b42318 !important;
            font-weight: 700;
        }
        .wb-fact-sep {
            color: #c2cfd2;
        }

        /* 结果卡片：待试算 / 浅绿成功 / 浅红停止 */
        .wb-pending-card {
            background-color: #f8fafb;
            border: 1px solid #dce5e7;
            border-radius: 10px;
            padding: 1.25rem 1.4rem;
            margin-bottom: 1.25rem;
        }
        .wb-pending-title {
            font-size: 1.08rem;
            font-weight: 700;
            color: #294147;
            margin-bottom: 0.3rem;
        }
        .wb-pending-desc {
            font-size: 0.9rem;
            color: #586f74;
            margin: 0;
            line-height: 1.5;
        }
        .wb-ok-card {
            background-color: #ebf7f1;
            border: 1px solid #c9ebd9;
            border-radius: 10px;
            padding: 1.35rem 1.55rem 1.15rem 1.55rem;
            margin-bottom: 1.15rem;
        }
        .wb-ok-grid {
            display: grid;
            grid-template-columns: repeat(3, minmax(0, 1fr));
            gap: 1rem 1.25rem;
            margin-bottom: 0.85rem;
        }
        .wb-ok-kpi-label {
            font-size: 0.86rem;
            color: #4f6b60;
            margin-bottom: 0.25rem;
        }
        .wb-ok-kpi-value {
            font-size: 2rem;
            font-weight: 800;
            color: #046c4e;
            line-height: 1.15;
            word-break: break-word;
            overflow-wrap: anywhere;
        }
        .wb-ok-note {
            font-size: 0.9rem;
            color: #0d684c;
            line-height: 1.5;
            margin: 0;
        }
        .wb-conflict-compare {
            display: flex;
            flex-wrap: wrap;
            gap: 0.65rem 1.35rem;
            background-color: #fff8f6;
            border: 1px solid #f2d7d1;
            border-radius: 8px;
            padding: 0.7rem 1rem;
            margin: 0.15rem 0 1rem 0;
            font-size: 0.88rem;
            color: #5b2a22;
        }
        .wb-conflict-compare strong {
            color: #912018;
        }

        /* 将 Streamlit error 提示框美化为单一浅红停止卡（去除双层嵌套边框） */
        div[data-testid="stAlert"]:has(div[data-testid="stAlertContentError"]) {
            background-color: #fdf1ed !important;
            border: 1px solid #f3d2c9 !important;
            border-radius: 10px !important;
            padding: 0.2rem 0.35rem !important;
            margin-bottom: 1rem !important;
            box-shadow: none !important;
        }
        div[data-testid="stAlert"]:has(div[data-testid="stAlertContentError"]) > div,
        div[data-testid="stAlertContentError"] {
            background-color: transparent !important;
            border: none !important;
            box-shadow: none !important;
            color: #3f1d18 !important;
            line-height: 1.6 !important;
        }
        div[data-testid="stAlertContentError"] strong {
            color: #b42318 !important;
        }

        /* 计算依据公式条 */
        .wb-section-heading {
            font-size: 1.05rem;
            font-weight: 700;
            color: #102a30;
            margin: 0.75rem 0 0.65rem 0;
        }
        .wb-equation-row {
            display: flex;
            flex-wrap: wrap;
            align-items: flex-end;
            justify-content: space-between;
            gap: 0.65rem 0.9rem;
            padding: 0.25rem 0 0.65rem 0;
        }
        .wb-eq-term {
            display: flex;
            flex-direction: column;
            gap: 0.22rem;
            min-width: 78px;
        }
        .wb-eq-label {
            font-size: 0.82rem;
            color: #5b7176;
            white-space: nowrap;
        }
        .wb-eq-value {
            font-size: 1.28rem;
            font-weight: 800;
            color: #102a30;
            line-height: 1.2;
            word-break: break-word;
        }
        .wb-eq-op {
            font-size: 1.2rem;
            font-weight: 600;
            color: #7c9095;
            padding-bottom: 0.2rem;
        }
        .wb-basis-note {
            font-size: 0.9rem;
            color: #4f6469;
            line-height: 1.6;
            margin: 0.1rem 0 1.15rem 0;
            word-break: break-word;
        }

        /* 标签页样式（覆盖 Streamlit 默认红色下划线为墨绿主题） */
        div[data-testid="stTabs"] button[role="tab"],
        div[data-testid="stTabs"] button[role="tab"] p {
            font-size: 0.92rem !important;
            font-weight: 600 !important;
            color: #5a7075 !important;
            padding-bottom: 0.55rem !important;
        }
        div[data-testid="stTabs"] button[role="tab"][aria-selected="true"],
        div[data-testid="stTabs"] button[role="tab"][aria-selected="true"] p {
            color: #046c4e !important;
        }
        div[data-testid="stTabs"] button[role="tab"][aria-selected="true"] {
            box-shadow: inset 0 -3px 0 #046c4e !important;
            border-bottom: none !important;
        }
        div[data-testid="stTabs"] div[data-baseweb="tab-highlight"],
        div[data-testid="stTabs"] [data-baseweb="tab-highlight"] {
            display: none !important;
            background-color: #046c4e !important;
            height: 0 !important;
        }
        .wb-reason-list {
            margin: 0.45rem 0 0.25rem 0;
            padding: 0.55rem 0.85rem;
            background-color: #f8fbfb;
            border: 1px solid #e2eaec;
            border-radius: 8px;
            font-size: 0.84rem;
            color: #365056;
            line-height: 1.6;
        }
        .wb-reason-list div {
            word-break: break-word;
        }

        /* 完整计算步骤折叠区 */
        .step-list {
            margin: 0.35rem 0 0 0;
            padding-left: 1.2rem;
            color: #1e373c;
            line-height: 1.75;
            font-size: 0.9rem;
        }
        .status-badge {
            display: inline-block;
            padding: 0.18rem 0.6rem;
            border-radius: 999px;
            font-size: 0.8rem;
            font-weight: 600;
        }
        .badge-ok {
            background-color: #dcfce7;
            color: #166534;
            border: 1px solid #86efac;
        }
        .badge-stop {
            background-color: #fee2e2;
            color: #991b1b;
            border: 1px solid #fca5a5;
        }
        .badge-warn {
            background-color: #fef3c7;
            color: #92400e;
            border: 1px solid #fcd34d;
        }
        .badge-info {
            background-color: #e0f2fe;
            color: #075985;
            border: 1px solid #7dd3fc;
        }

        /* 窄屏响应：上下排列、完整换行、避免整页横滚 */
        @media (max-width: 900px) {
            .wb-topbar {
                padding: 0.4rem 1rem;
            }
            .wb-topbar-left {
                gap: 1rem;
            }
            .wb-nav-active {
                height: auto;
                padding: 0.25rem 0;
            }
            .st-key-sc_left_rail {
                min-height: auto;
                border-right: none;
                border-bottom: 1px solid #e2e8ea;
                padding: 1rem;
            }
            .st-key-sc_right_canvas {
                padding: 1rem;
            }
            .wb-ok-grid {
                grid-template-columns: repeat(2, minmax(0, 1fr));
            }
            .wb-ok-kpi-value {
                font-size: 1.55rem;
            }
        }
        @media (max-width: 560px) {
            .wb-ok-grid {
                grid-template-columns: 1fr;
            }
            .wb-equation-row {
                flex-direction: column;
                align-items: stretch;
                gap: 0.4rem;
            }
            .wb-eq-term {
                flex-direction: row;
                justify-content: space-between;
                align-items: baseline;
                min-width: 0;
                padding: 0.25rem 0;
                border-bottom: 1px dashed #e2e8ea;
            }
            .wb-eq-op {
                display: none;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def inject_selection_highlight_styles(
    *,
    selected_product_key: str,
    selected_scenario_key: str,
) -> None:
    """根据当前选中的商品与测试场景注入精确高亮样式。"""
    product_css = ""
    if selected_product_key == "white":
        product_css = """
        .st-key-sc_product_btn_white button {
            background-color: #eaf6f0 !important;
            border: 1.5px solid #046c4e !important;
            color: #0b3d2e !important;
        }
        """
    elif selected_product_key == "red":
        product_css = """
        .st-key-sc_product_btn_red button {
            background-color: #fdf1ed !important;
            border: 1.5px solid #c81e1e !important;
            color: #7f1d1d !important;
        }
        """
    else:
        product_css = f"""
        .st-key-sc_product_btn_{selected_product_key} button {{
            background-color: #eaf6f0 !important;
            border: 1.5px solid #046c4e !important;
            color: #0b3d2e !important;
        }}
        """

    scenario_css = f"""
        .st-key-sc_scenario_btn_{selected_scenario_key} button {{
            background-color: #e4f5ec !important;
            border: 1px solid #bce2cf !important;
            color: #064e3b !important;
            font-weight: 700 !important;
        }}
    """
    st.markdown(f"<style>{product_css}{scenario_css}</style>", unsafe_allow_html=True)


def render_status_badge(label: str, variant: str = "info") -> str:
    """生成带转义的状态徽章 HTML。"""
    safe_label = html.escape(label)
    css_class = {
        "ok": "badge-ok",
        "stop": "badge-stop",
        "warn": "badge-warn",
        "info": "badge-info",
    }.get(variant, "badge-info")
    return f'<span class="status-badge {css_class}">{safe_label}</span>'


def build_inventory_fact_rows(inventory: InventorySnapshot) -> list[dict[str, str]]:
    """整理库存事实表格行（明确区分参与净缺口扣减与仅参照字段）。"""
    return [
        {
            "库存项": "本地仓可售 (on_hand)",
            "数量（件）": str(inventory.on_hand_available),
            "净缺口口径": "参与扣减",
            "说明": "商家本地仓库当前可售库存",
        },
        {
            "库存项": "亚马逊仓可售 (FBA)",
            "数量（件）": str(inventory.fba_available),
            "净缺口口径": "参与扣减",
            "说明": "亚马逊 FBA 仓库当前可售库存",
        },
        {
            "库存项": "预留库存 (reserved)",
            "数量（件）": "未提供" if inventory.reserved is None else str(inventory.reserved),
            "净缺口口径": "不扣减（仅参照）",
            "说明": "已被占用的账面库存，不重复扣减",
        },
        {
            "库存项": "不可用库存 (unavailable)",
            "数量（件）": (
                "未提供" if inventory.unavailable is None else str(inventory.unavailable)
            ),
            "净缺口口径": "不扣减（仅参照）",
            "说明": "残次/报废等不可售库存，不重复扣减",
        },
    ]


def _format_in_transit_date(value: Any) -> str:
    """格式化在途货件日期展示文本（预计到达日与预计可售日独立调用，仅作表格展示，不改变业务判定）。

    规则（01-R8a / 01-R12b）：
    - 合法 date 对象（排除 datetime）→ 原样显示 ISO 日期（YYYY-MM-DD）；
    - None 或空字符串/纯空格 → 显示「缺失（待核实）」；
    - 非法日期文本及其他非法类型（含 False、0、{}、[] 等假值，严禁误判为缺失）→ 显示「无效（待核实）」。
    """
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if value is None:
        return "缺失（待核实）"
    if isinstance(value, str) and not value.strip():
        return "缺失（待核实）"
    return f"无效（待核实：{value!r}）"


def build_raw_in_transit_rows(
    shipments: Sequence[InTransitShipment],
    *,
    judgment_label: str | None = None,
) -> list[dict[str, str]]:
    """整理快照中的原始在途货件明细（预计到达日与预计可售日分列展示）。"""
    rows: list[dict[str, str]] = []
    for item in shipments:
        status_label = SHIPMENT_STATUS_ZH.get(item.status.strip().lower(), item.status)
        row = {
            "货件号": item.shipment_id,
            "商品 SKU": item.sku_key,
            "数量（件）": str(item.quantity),
            "货件状态": status_label,
            "预计到达日": _format_in_transit_date(item.estimated_arrival_date),
            "预计可售日": _format_in_transit_date(item.available_date),
        }
        if judgment_label is not None:
            row["抵扣判断"] = judgment_label
        row["备注"] = item.note or "—"
        rows.append(row)
    return rows


def build_in_transit_evaluation_rows(
    evaluations: Sequence[InTransitEvaluationItem],
) -> list[dict[str, str]]:
    """整理试算后的在途货件判定明细（预计到达日与预计可售日分列展示，含排除原因）。"""
    rows: list[dict[str, str]] = []
    for item in evaluations:
        status_label = SHIPMENT_STATUS_ZH.get(item.status.strip().lower(), item.status)
        rows.append(
            {
                "货件号": item.shipment_id,
                "商品 SKU": item.sku_key,
                "原始数量": str(item.quantity),
                "状态": status_label,
                "预计到达日": _format_in_transit_date(item.estimated_arrival_date),
                "预计可售日": _format_in_transit_date(item.available_date),
                "判定结果": "计入有效在途" if item.included else "已排除",
                "计入件数": str(item.effective_quantity),
                "判定与排除原因": item.reason,
            }
        )
    return rows


def build_draft_table_rows(drafts: Sequence[ReplenishmentDraft]) -> list[dict[str, str]]:
    """整理当前会话内存模拟草稿清单。"""
    rows: list[dict[str, str]] = []
    for d in drafts:
        rows.append(
            {
                "模拟草稿号": d.draft_id,
                "请求标识（幂等键）": d.idempotency_key,
                "商品名称": d.product_name,
                "SKU": d.sku_key,
                "观察日": d.as_of.isoformat(),
                "目标到仓日": d.target_arrival_date.isoformat(),
                "交期/安全天数": f"{d.lead_time_days} / {d.safety_days} 天",
                "建议补货": f"{d.suggested_cartons} 箱（{d.suggested_qty} 件）",
                "货值（CNY）": format_cny(d.cargo_value_cny),
                "预算上限（CNY）": format_cny(d.budget_cny),
                "性质标注": "模拟试算，未下单",
            }
        )
    return rows
