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
    """注入简洁、专业的企业级后台样式。"""
    st.markdown(
        """
        <style>
        .block-container {
            padding-top: 1.5rem;
            padding-bottom: 2.5rem;
            max-width: 1280px;
        }
        .enterprise-header {
            background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
            color: #f8fafc;
            padding: 1.25rem 1.5rem;
            border-radius: 10px;
            margin-bottom: 1rem;
            border: 1px solid #334155;
        }
        .enterprise-header h1 {
            margin: 0 0 0.35rem 0;
            font-size: 1.45rem;
            font-weight: 700;
            color: #f8fafc;
            letter-spacing: 0.01em;
        }
        .enterprise-header p {
            margin: 0;
            font-size: 0.9rem;
            color: #cbd5e1;
        }
        .sim-banner {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 0.5rem;
            background-color: #eff6ff;
            border: 1px solid #bfdbfe;
            border-left: 4px solid #2563eb;
            color: #1e3a8a;
            padding: 0.7rem 1rem;
            border-radius: 6px;
            margin-bottom: 1rem;
            font-size: 0.9rem;
        }
        .status-badge {
            display: inline-block;
            padding: 0.22rem 0.65rem;
            border-radius: 999px;
            font-size: 0.82rem;
            font-weight: 600;
            letter-spacing: 0.02em;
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
        .section-card {
            background-color: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 1rem 1.15rem;
            margin-bottom: 0.85rem;
        }
        .section-title {
            font-size: 0.98rem;
            font-weight: 600;
            color: #0f172a;
            margin-bottom: 0.55rem;
        }
        .step-list {
            margin: 0;
            padding-left: 1.15rem;
            color: #1e293b;
            line-height: 1.7;
            font-size: 0.92rem;
        }
        div[data-testid="stMetric"] {
            background-color: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 0.7rem 0.9rem;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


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


def _format_in_transit_available_date(value: Any) -> str:
    """格式化在途货件预计可售日展示文本（仅用于页面表格展示，不改变业务判定）。

    规则（01-R8a）：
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


def build_raw_in_transit_rows(shipments: Sequence[InTransitShipment]) -> list[dict[str, str]]:
    """整理快照中的原始在途货件明细。"""
    rows: list[dict[str, str]] = []
    for item in shipments:
        status_label = SHIPMENT_STATUS_ZH.get(item.status.strip().lower(), item.status)
        rows.append(
            {
                "货件号": item.shipment_id,
                "商品 SKU": item.sku_key,
                "数量（件）": str(item.quantity),
                "货件状态": status_label,
                "预计可售日": _format_in_transit_available_date(item.available_date),
                "备注": item.note or "—",
            }
        )
    return rows


def build_in_transit_evaluation_rows(
    evaluations: Sequence[InTransitEvaluationItem],
) -> list[dict[str, str]]:
    """整理试算后的在途货件判定明细（含排除原因）。"""
    rows: list[dict[str, str]] = []
    for item in evaluations:
        status_label = SHIPMENT_STATUS_ZH.get(item.status.strip().lower(), item.status)
        rows.append(
            {
                "货件号": item.shipment_id,
                "商品 SKU": item.sku_key,
                "原始数量": str(item.quantity),
                "状态": status_label,
                "预计可售日": _format_in_transit_available_date(item.available_date),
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
