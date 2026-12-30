"""供应链与补货（供应链计划 Agent）—— 纯文字侧栏子菜单 + 6 步全宽交互工作台。"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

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
from workbench_core import (
    SKU_SPECS,
    StaleResearchHandoffError,
    build_quote_version,
    check_sku_spec_compatibility,
    compute_research_profit,
    find_compatible_skus,
    resolve_supplier_moq_pricing,
    review_workbench_approval,
    submit_workbench_approval,
    validate_handoff_binding,
)

SUPPLY_STAGES: list[tuple[str, str]] = [
    ("forecast", "需求与销量预测"),
    ("safety", "安全库存与补货点"),
    ("plan", "补货计划与排产"),
    ("logistics", "头程物流与时效"),
    ("po", "采购单与供应商"),
    ("risk", "风险预警与审批"),
]
SUPPLY_STAGE_INDEX = {key: idx + 1 for idx, (key, _) in enumerate(SUPPLY_STAGES)}
SUPPLY_STAGE_LABEL = {key: label for key, label in SUPPLY_STAGES}

REF_FX = Decimal("6.69")  # 1 USD = 6.69 CNY（仅参考假设汇率）
APPROVER_ROLES = {"财务", "审批主管", "管理员"}
SUBMITTER_ROLES = {"计划员", "采购员", "管理员"}

LOGISTICS_CHANNELS = {
    "ocean_std": {
        "name": "海运普船",
        "range": "28–35 天",
        "days": 32,
        "rate_cny_kg": 11.50,
        "note": "成本最低，适合常规计划补货",
    },
    "ocean_fast": {
        "name": "海运快船（美森）",
        "range": "14–18 天",
        "days": 16,
        "rate_cny_kg": 21.00,
        "note": "时效与成本均衡，推荐主力品补货",
    },
    "air": {
        "name": "空派",
        "range": "6–9 天",
        "days": 8,
        "rate_cny_kg": 48.00,
        "note": "时效最快但运费高，仅建议应急防断货",
    },
}

SCENARIO_META = {
    "standard": {
        "title": "标准补货：宠物饮水机",
        "default_season": 1.0,
        "default_channel": "ocean_fast",
        "default_lead": 15,
        "default_safety": 10,
        "desc": "常规运营节奏，1 个 SKU 偏紧急、其余可按计划补货。",
    },
    "urgent": {
        "title": "紧急缺货：滤芯替换装",
        "default_season": 1.2,
        "default_channel": "air",
        "default_lead": 12,
        "default_safety": 10,
        "desc": "核心耗材库存告急且无在途，需优先评估空派急救。",
    },
    "peak": {
        "title": "旺季备货：流量翻倍",
        "default_season": 1.8,
        "default_channel": "ocean_fast",
        "default_lead": 18,
        "default_safety": 12,
        "desc": "大促旺季流量翻倍，需提前锁定产能与预算。",
    },
    "missing": {
        "title": "异常降级：销量数据缺失",
        "default_season": 1.0,
        "default_channel": "ocean_fast",
        "default_lead": 15,
        "default_safety": 10,
        "desc": "销售订单接口异常缺失，标「待核实」、不硬算补货量。",
    },
}


def _fmt(value: object, fallback: str = "待核实") -> str:
    if value is None:
        return fallback
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return fallback
    text = str(value).strip()
    if not text or text.lower() in {"none", "nan"}:
        return fallback
    return text


def _build_skus(scenario: str, handoff: dict | None) -> list[dict]:
    """按场景生成演示 SKU 清单（仅在选品交接有效、binding_mode=='applied' 且规格兼容时才应用其阶梯报价）。"""
    kw = (handoff or {}).get("keyword") or "宠物饮水机"
    if scenario == "urgent":
        skus = [
            {
                "sku": "PF-FLT-08",
                "name": "专用活性炭滤芯（8片装）",
                "stock": 65,
                "transit": 0,
                "d30": 24.0,
                "d14": 29.0,
                "d7": 34.0,
                "weight_kg": 0.25,
                "unit_cny": 12.50,
                "currency": "CNY",
                "price_min": 12.50,
                "price_max": 12.50,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 500,
                "supplier": "东莞静水科技实业",
                "spec": "专用活性炭滤芯 8片装",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-24L-WHT",
                "name": f"2.4L 超静音{kw}（白色）",
                "stock": 180,
                "transit": 0,
                "d30": 22.0,
                "d14": 24.0,
                "d7": 26.0,
                "weight_kg": 0.95,
                "unit_cny": 68.00,
                "currency": "CNY",
                "price_min": 68.00,
                "price_max": 68.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 300,
                "supplier": "义乌洁宠电器工厂",
                "spec": "2.4L 白色标准款",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-PMP-01",
                "name": "备用超静音替换水泵",
                "stock": 45,
                "transit": 0,
                "d30": 6.0,
                "d14": 7.0,
                "d7": 8.0,
                "weight_kg": 0.18,
                "unit_cny": 16.00,
                "currency": "CNY",
                "price_min": 16.00,
                "price_max": 16.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 200,
                "supplier": "宁波美艾斯宠物用品有限公司",
                "spec": "备用静音水泵",
                "lead_time_note": "待核实",
            },
        ]
    elif scenario == "peak":
        skus = [
            {
                "sku": "PF-24L-WHT",
                "name": f"2.4L 超静音{kw}（白色）",
                "stock": 420,
                "transit": 150,
                "d30": 26.0,
                "d14": 31.0,
                "d7": 35.0,
                "weight_kg": 0.95,
                "unit_cny": 68.00,
                "currency": "CNY",
                "price_min": 68.00,
                "price_max": 68.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 300,
                "supplier": "义乌洁宠电器工厂",
                "spec": "2.4L 白色标准款",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-32L-SS",
                "name": f"3.2L 不锈钢{kw}",
                "stock": 260,
                "transit": 100,
                "d30": 16.0,
                "d14": 19.0,
                "d7": 22.0,
                "weight_kg": 1.25,
                "unit_cny": 99.00,
                "currency": "CNY",
                "price_min": 99.00,
                "price_max": 99.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 200,
                "supplier": "宁波美艾斯宠物用品有限公司",
                "spec": "3.2L 不锈钢款",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-FLT-08",
                "name": "专用活性炭滤芯（8片装）",
                "stock": 300,
                "transit": 200,
                "d30": 25.0,
                "d14": 29.0,
                "d7": 33.0,
                "weight_kg": 0.25,
                "unit_cny": 12.50,
                "currency": "CNY",
                "price_min": 12.50,
                "price_max": 12.50,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 500,
                "supplier": "东莞静水科技实业",
                "spec": "专用活性炭滤芯 8片装",
                "lead_time_note": "待核实",
            },
        ]
    elif scenario == "missing":
        skus = [
            {
                "sku": "PF-24L-WHT",
                "name": f"2.4L 超静音{kw}（白色）",
                "stock": 420,
                "transit": 150,
                "d30": None,
                "d14": None,
                "d7": None,
                "weight_kg": 0.95,
                "unit_cny": 68.00,
                "currency": "CNY",
                "price_min": 68.00,
                "price_max": 68.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 300,
                "supplier": "义乌洁宠电器工厂",
                "spec": "2.4L 白色标准款",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-32L-SS",
                "name": f"3.2L 不锈钢{kw}",
                "stock": 260,
                "transit": None,
                "d30": None,
                "d14": 15.0,
                "d7": None,
                "weight_kg": 1.25,
                "unit_cny": 99.00,
                "currency": "CNY",
                "price_min": 99.00,
                "price_max": 99.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 200,
                "supplier": "宁波美艾斯宠物用品有限公司",
                "spec": "3.2L 不锈钢款",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-FLT-08",
                "name": "专用活性炭滤芯（8片装）",
                "stock": 190,
                "transit": 0,
                "d30": 22.0,
                "d14": 24.0,
                "d7": 27.0,
                "weight_kg": 0.25,
                "unit_cny": 12.50,
                "currency": "CNY",
                "price_min": 12.50,
                "price_max": 12.50,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 500,
                "supplier": "东莞静水科技实业",
                "spec": "专用活性炭滤芯 8片装",
                "lead_time_note": "待核实",
            },
        ]
    else:
        skus = [
            {
                "sku": "PF-24L-WHT",
                "name": f"2.4L 超静音{kw}（白色）",
                "stock": 580,
                "transit": 320,
                "d30": 24.0,
                "d14": 26.0,
                "d7": 28.0,
                "weight_kg": 0.95,
                "unit_cny": 68.00,
                "currency": "CNY",
                "price_min": 68.00,
                "price_max": 68.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 300,
                "supplier": "义乌洁宠电器工厂",
                "spec": "2.4L 白色标准款",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-32L-SS",
                "name": f"3.2L 不锈钢{kw}",
                "stock": 520,
                "transit": 180,
                "d30": 14.0,
                "d14": 15.5,
                "d7": 16.0,
                "weight_kg": 1.25,
                "unit_cny": 99.00,
                "currency": "CNY",
                "price_min": 99.00,
                "price_max": 99.00,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 200,
                "supplier": "宁波美艾斯宠物用品有限公司",
                "spec": "3.2L 不锈钢款",
                "lead_time_note": "待核实",
            },
            {
                "sku": "PF-FLT-08",
                "name": "专用活性炭滤芯（8片装）",
                "stock": 190,
                "transit": 0,
                "d30": 22.0,
                "d14": 24.0,
                "d7": 27.0,
                "weight_kg": 0.25,
                "unit_cny": 12.50,
                "currency": "CNY",
                "price_min": 12.50,
                "price_max": 12.50,
                "price_tiers": [],
                "quote_is_independent": True,
                "moq": 500,
                "supplier": "东莞静水科技实业",
                "spec": "专用活性炭滤芯 8片装",
                "lead_time_note": "待核实",
            },
        ]

    # 动态匹配任意规格兼容 SKU，仅在 valid + binding_mode=='applied' 时注入完整阶梯报价
    if handoff and handoff.get("valid") is not False and handoff.get("binding_mode") == "applied":
        target_sku = handoff.get("matched_sku")
        sup_spec = handoff.get("supplier_spec")
        if target_sku and check_sku_spec_compatibility(target_sku, sup_spec)[0]:
            for item in skus:
                if item["sku"] == target_sku:
                    if handoff.get("supplier_name"):
                        item["supplier"] = handoff["supplier_name"]
                    if sup_spec:
                        item["spec"] = sup_spec
                    if handoff.get("moq"):
                        item["moq"] = int(handoff["moq"])
                    if handoff.get("supplier_currency"):
                        item["currency"] = handoff["supplier_currency"]
                    if handoff.get("price_tiers"):
                        item["price_tiers"] = list(handoff["price_tiers"])
                    if handoff.get("price_min") is not None:
                        item["price_min"] = handoff["price_min"]
                    if handoff.get("price_max") is not None:
                        item["price_max"] = handoff["price_max"]
                    item["quote_is_independent"] = handoff.get("quote_is_independent")
                    if handoff.get("suggested_cost_cny") is not None:
                        item["unit_cny"] = float(handoff["suggested_cost_cny"])
                    item["quote_version"] = handoff.get("quote_version") or build_quote_version(item)
                    item["handoff_applied"] = True
                    item["research_param_version"] = handoff.get("param_version")
                    item["research_id"] = handoff.get("research_id")
                    break
    for item in skus:
        item.setdefault("quote_version", build_quote_version(item))
        item.setdefault("handoff_applied", False)
    return skus


def _compute_plan(
    skus: list[dict],
    *,
    season_factor: float,
    lead_days: int,
    ship_days: int,
    safety_days: int,
    handoff: dict | None = None,
) -> dict:
    """精确计算安全库存、补货点、建议补货量、最终数量阶梯定价与利润复算。"""
    today = date.today()
    total_lead = lead_days + ship_days
    rows: list[dict] = []
    valid_dos: list[float] = []
    total_order_qty = 0
    total_budget_dec = Decimal("0.00")
    total_weight_kg = 0.0
    risk_count = 0
    urgent_count = 0
    missing_count = 0
    pricing_blocked_count = 0
    profit_fail_count = 0

    for item in skus:
        stock = item["stock"]
        transit = item["transit"]
        d30, d14, d7 = item["d30"], item["d14"], item["d7"]

        if d30 is None or d14 is None or d7 is None or stock is None or transit is None:
            missing_count += 1
            rows.append(
                {
                    **item,
                    "weighted_base": None,
                    "forecast_daily": None,
                    "dos": None,
                    "dos_on_hand": None,
                    "safety_stock": None,
                    "rop": None,
                    "order_qty": None,
                    "order_date": None,
                    "applied_tier_basis": "缺销量/在途字段（待核实）",
                    "pricing_status": "missing_demand",
                    "below_moq": False,
                    "final_qty_profit": None,
                    "subtotal_cny": None,
                    "weight_total_kg": None,
                    "risk": "待核实",
                    "order_type": "待核实",
                    "stockout_before_arrival": False,
                }
            )
            continue

        weighted_base = round(d7 * 0.5 + d14 * 0.3 + d30 * 0.2, 2)
        forecast_daily = round(weighted_base * season_factor, 2)
        total_avail = stock + transit
        dos = round(total_avail / forecast_daily, 1) if forecast_daily > 0 else 999.0
        dos_on_hand = round(stock / forecast_daily, 1) if forecast_daily > 0 else 999.0
        safety_stock = int(math.ceil(forecast_daily * safety_days))
        rop = int(math.ceil(forecast_daily * total_lead + safety_stock))
        raw_need = max(0, int(math.ceil(forecast_daily * (total_lead + 30) + safety_stock - total_avail)))
        if raw_need == 0:
            order_qty = 0
        else:
            rounded = int(math.ceil(raw_need / 50.0) * 50)
            order_qty = max(int(item["moq"]), rounded)

        lead_buffer = int(math.floor(dos - total_lead))
        order_date = (today + timedelta(days=max(0, lead_buffer))).strftime("%Y-%m-%d")

        if dos < total_lead:
            risk = "紧急"
            order_type = "紧急补货"
            risk_count += 1
            urgent_count += 1
            stockout = True
        elif dos < total_lead + safety_days:
            risk = "偏低"
            order_type = "常规计划补货"
            risk_count += 1
            stockout = False
        else:
            risk = "正常"
            order_type = "无需补货" if order_qty == 0 else "常规计划补货"
            stockout = False

        applied_unit_cny: float | None = float(item["unit_cny"]) if item.get("unit_cny") is not None else None
        subtotal_cny: float | None = 0.0
        tier_basis = "无需采购"
        pricing_status = "ok"
        below_moq = False
        quote_ver = str(item.get("quote_version") or build_quote_version(item))
        final_qty_profit: dict | None = None

        if order_qty > 0:
            pricing = resolve_supplier_moq_pricing(item, qty=order_qty)
            tier_basis = pricing["basis"]
            below_moq = bool(pricing.get("below_moq"))
            quote_ver = pricing.get("quote_version") or quote_ver
            if pricing["applicable_unit_price"] is None or pricing["first_batch_amount"] is None:
                applied_unit_cny = None
                subtotal_cny = None
                pricing_status = "below_moq" if below_moq else "pending_verification"
                pricing_blocked_count += 1
            else:
                applied_unit_cny = float(pricing["applicable_unit_price"])
                subtotal_dec = Decimal(str(pricing["first_batch_amount"]))
                subtotal_cny = float(subtotal_dec)
                total_budget_dec += subtotal_dec
                if item.get("handoff_applied") and handoff and handoff.get("sale_price_usd"):
                    unit_usd = Decimal(str(pricing["applicable_unit_price"])) / REF_FX
                    pr_final = compute_research_profit(
                        sale_price=handoff["sale_price_usd"],
                        purchase_cost=unit_usd,
                        tier=handoff.get("tier_name") or "大号标准件 (1~3 lb)",
                        storage_fee=handoff.get("storage_fee") or "0.50",
                        freight_fee=handoff.get("freight_fee") or "3.50",
                        duty_fee=handoff.get("duty_fee") or "1.00",
                        other_fee=handoff.get("other_fee") or "0.00",
                        currency="USD",
                        target_margin_pct=handoff.get("target_margin_pct") or "25",
                    )
                    final_qty_profit = {
                        "unit_usd": float(unit_usd),
                        "net": pr_final.get("net"),
                        "margin": pr_final.get("margin"),
                        "target_margin_pct": pr_final.get("target_margin_pct"),
                        "passes_target": bool(pr_final.get("passes_target")),
                    }
                    if not pr_final.get("passes_target"):
                        profit_fail_count += 1

        wt = round(order_qty * float(item["weight_kg"]), 2)
        valid_dos.append(dos)
        total_order_qty += order_qty
        total_weight_kg = round(total_weight_kg + wt, 2)

        rows.append(
            {
                **item,
                "unit_cny": applied_unit_cny,
                "quote_version": quote_ver,
                "applied_tier_basis": tier_basis,
                "pricing_status": pricing_status,
                "below_moq": below_moq,
                "final_qty_profit": final_qty_profit,
                "weighted_base": weighted_base,
                "forecast_daily": forecast_daily,
                "dos": dos,
                "dos_on_hand": dos_on_hand,
                "safety_stock": safety_stock,
                "rop": rop,
                "order_qty": order_qty,
                "order_date": order_date if order_qty > 0 else "暂无需下单",
                "subtotal_cny": subtotal_cny,
                "weight_total_kg": wt,
                "risk": risk,
                "order_type": order_type,
                "stockout_before_arrival": stockout,
            }
        )

    return {
        "rows": rows,
        "min_dos": min(valid_dos) if valid_dos else None,
        "avg_dos": round(sum(valid_dos) / len(valid_dos), 1) if valid_dos else None,
        "total_order_qty": total_order_qty,
        "total_budget_cny": float(total_budget_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "total_weight_kg": total_weight_kg,
        "risk_count": risk_count,
        "urgent_count": urgent_count,
        "missing_count": missing_count,
        "pricing_blocked_count": pricing_blocked_count,
        "profit_fail_count": profit_fail_count,
        "total_lead": total_lead,
        "eta_date": (today + timedelta(days=total_lead)).strftime("%Y-%m-%d"),
        "ship_eta_date": (today + timedelta(days=ship_days)).strftime("%Y-%m-%d"),
    }


def _render_inventory_chart(plan: dict, sku_filter: str = "ALL") -> None:
    valid_rows = [r for r in plan["rows"] if r["forecast_daily"] is not None]
    if sku_filter != "ALL":
        valid_rows = [r for r in valid_rows if r["sku"] == sku_filter]
    if not valid_rows:
        render_state_card("暂无可绘制的库存水位曲线", "当前选定 SKU 缺少销量预测或库存数据（已如实标注「待核实」）。")
        return

    days = list(range(0, 61))
    dates = [(date.today() + timedelta(days=d)).isoformat() for d in days]
    init_stock = sum(r["stock"] for r in valid_rows)
    transit_qty = sum(r["transit"] for r in valid_rows)
    daily_burn = sum(r["forecast_daily"] for r in valid_rows)
    safety_line = sum(r["safety_stock"] for r in valid_rows)
    order_qty = sum(r["order_qty"] for r in valid_rows)
    arrival_day = min(58, max(1, plan["total_lead"]))
    arr_date_iso = dates[arrival_day]
    arr_date_short = arr_date_iso[5:]

    inv_y = []
    cur = float(init_stock)
    for d in days:
        if d == 10 and transit_qty > 0:
            cur += transit_qty
        if d == arrival_day and order_qty > 0:
            cur += order_qty
        inv_y.append(max(0.0, round(cur, 1)))
        cur -= daily_burn

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=inv_y,
            mode="lines",
            name="预计库存水位",
            line=dict(color="#0F172A", width=2.4),
            fill="tozeroy",
            fillcolor="rgba(15, 23, 42, 0.05)",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=[safety_line] * len(days),
            mode="lines",
            name="安全库存线",
            line=dict(color="#DC2626", width=1.6, dash="dash"),
        )
    )
    fig.add_shape(
        type="line",
        x0=arr_date_iso,
        x1=arr_date_iso,
        y0=0,
        y1=1,
        yref="paper",
        line=dict(color="#2563EB", width=1.4, dash="dot"),
    )
    fig.add_annotation(
        x=arr_date_iso,
        y=1.0,
        yref="paper",
        text=f"补货到仓 ({arr_date_short})",
        showarrow=False,
        xanchor="left",
        xshift=6,
        yanchor="top",
        font=dict(size=11, color="#1D4ED8"),
        bgcolor="rgba(239, 246, 255, 0.9)",
    )
    fig.update_layout(
        height=260,
        margin=dict(l=8, r=12, t=28, b=8),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        xaxis=dict(type="date", tickformat="%m-%d"),
        yaxis_title="库存件数",
    )
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})


def _render_forecast_chart(row: dict, season_factor: float) -> None:
    if row["forecast_daily"] is None:
        render_state_card("销量数据缺失，无法生成预测曲线", "该 SKU 近 30/14/7 天日均销量存在缺失。")
        return

    base_hist = row["d30"]
    hist_days = [-(29 - i) for i in range(30)]
    hist_dates = [(date.today() + timedelta(days=d)).isoformat() for d in hist_days]
    # 使用确定性平滑波动模拟历史 30 天序列，均值贴近 d30 → d7 趋势
    hist_y = []
    for i in range(30):
        progress = i / 29.0
        trend_lvl = base_hist + (row["d7"] - base_hist) * progress
        wave = math.sin(i * 0.7) * max(1.0, trend_lvl * 0.08)
        hist_y.append(max(1.0, round(trend_lvl + wave, 1)))

    fut_days = list(range(1, 31))
    fut_dates = [(date.today() + timedelta(days=d)).isoformat() for d in fut_days]
    f_val = row["forecast_daily"]
    fut_y = [round(f_val, 1) for _ in fut_days]
    fut_hi = [round(f_val * 1.15, 1) for _ in fut_days]
    fut_lo = [round(max(0.0, f_val * 0.85), 1) for _ in fut_days]

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=hist_dates, y=hist_y, mode="lines", name="历史销量（近30天）", line=dict(color="#64748B", width=2.0)))
    fig.add_trace(go.Scatter(x=fut_dates, y=fut_hi, mode="lines", line=dict(width=0), showlegend=False, hoverinfo="skip"))
    fig.add_trace(
        go.Scatter(
            x=fut_dates,
            y=fut_lo,
            mode="lines",
            line=dict(width=0),
            fill="tonexty",
            fillcolor="rgba(37, 99, 235, 0.12)",
            name="预测区间 (±15%)",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=fut_dates,
            y=fut_y,
            mode="lines",
            name=f"未来30天预测（×{season_factor:.1f}）",
            line=dict(color="#0F172A", width=2.4),
        )
    )
    fig.update_layout(
        height=260,
        margin=dict(l=8, r=12, t=28, b=8),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        xaxis=dict(type="date", tickformat="%m-%d"),
        yaxis_title="日销量（件）",
    )
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})


def _build_markdown_export(scenario: str, plan: dict, ch_info: dict, season_factor: float, lead_days: int, safety_days: int) -> str:
    lines = [
        f"# 供应链补货计划：{SCENARIO_META[scenario]['title']}",
        "",
        f"- 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"- 旺季系数：{season_factor:.2f}",
        f"- 供应商交期：{lead_days} 天 | 头程渠道：{ch_info['name']}（{ch_info['days']} 天） | 安全缓冲：{safety_days} 天",
        f"- 预计到仓日期：{plan['eta_date']}",
        f"- 建议补货总量：{plan['total_order_qty']} 件 | 采购总预算（仅货款）：¥{plan['total_budget_cny']:,.2f}",
        f"- 估算头程运费：¥{plan['total_weight_kg'] * ch_info['rate_cny_kg']:,.2f}（{plan['total_weight_kg']:.1f} kg × ¥{ch_info['rate_cny_kg']:.2f}/kg）",
        "",
        "## SKU 补货明细",
        "",
        "| SKU | 商品名称 | 当前库存 | 在途 | 日均预测 | 可售天数 | 建议补货量 | 建议下单日 | 风险等级 |",
        "|---|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for r in plan["rows"]:
        lines.append(
            f"| {r['sku']} | {r['name']} | {_fmt(r['stock'])} | {_fmt(r['transit'])} | "
            f"{_fmt(r['forecast_daily'])} | {_fmt(r['dos'])} | {_fmt(r['order_qty'])} | "
            f"{_fmt(r['order_date'])} | {r['risk']} |"
        )
    lines += ["", "> 说明：以上为本地演示样例测算结果；大货总交期待核实，最终下单须经人工审批。"]
    return "\n".join(lines) + "\n"


def _build_line_items_snapshot(plan: dict, handoff: dict | None) -> list[dict]:
    items: list[dict] = []
    for r in plan["rows"]:
        if not r["order_qty"]:
            continue
        fqp = r.get("final_qty_profit")
        items.append(
            {
                "SKU": r["sku"],
                "商品名称": r["name"],
                "供应商": r["supplier"],
                "规格": r.get("spec") or "待核实",
                "MOQ": r["moq"],
                "采购数量": r["order_qty"],
                "命中档位与口径": r.get("applied_tier_basis") or "—",
                "单价(CNY)": f"¥{r['unit_cny']:.2f}" if r.get("unit_cny") is not None else "待核实",
                "小计(CNY)": f"¥{r['subtotal_cny']:,.2f}" if r.get("subtotal_cny") is not None else "待核实",
                "报价版本": r.get("quote_version") or "—",
                "调研版本": (handoff or {}).get("param_version") if r.get("handoff_applied") else "独立补货",
                "最终量利润复算": (
                    f"{fqp['margin']:.2f}% ({'达标' if fqp['passes_target'] else '未达标'})"
                    if fqp and fqp.get("margin") is not None
                    else "—"
                ),
                "风险": r["risk"],
            }
        )
    return items


def _active_linked_handoff(handoff: dict | None) -> dict | None:
    if isinstance(handoff, dict) and handoff.get("binding_mode") == "applied":
        return handoff
    return None


def _submit_approval(scenario: str, plan: dict, ch_info: dict, role: str, handoff: dict | None = None) -> None:
    goods_total = Decimal(str(plan["total_budget_cny"]))
    deposit_30 = (goods_total * Decimal("0.30")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    balance_70 = (goods_total - deposit_30).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    linked = _active_linked_handoff(handoff)
    p_ver = linked.get("param_version") if linked else "independent"
    q_ver = linked.get("quote_version") if linked else "default"
    idem_key = f"sc:{scenario}:{plan['total_order_qty']}:{plan['total_budget_cny']:.2f}:{ch_info['name']}:{p_ver}:{q_ver}"
    risk_lv = "high" if plan["total_budget_cny"] > 500000 or plan.get("profit_fail_count", 0) > 0 else ("medium" if plan["total_budget_cny"] >= 10000 else "low")
    submit_workbench_approval(
        st.session_state,
        source_module="supply_chain",
        order_prefix="SC-PO",
        title=SCENARIO_META[scenario]["title"],
        role=role,
        idempotency_key=idem_key,
        risk_level=risk_lv,
        amount_display=f"¥{plan['total_budget_cny']:,.2f}",
        handoff_ref=linked,
        extra_fields={
            "action_type": "模拟补货采购单（不写真实 ERP）",
            "data_source_tag": "混合数据" if linked and linked.get("mode") == "real" else "本地演示样例",
            "data_source": "本地演示样例（模拟采购审批，不写入 ERP）",
            "data_mode": "模拟审批（本地会话）",
            "target_ref": "、".join(r["sku"] for r in plan["rows"] if r.get("order_qty")) or SCENARIO_META[scenario]["title"],
            "submit_reason": f"风险 SKU {plan['risk_count']} 个，渠道 {ch_info['name']} 预计 {plan['eta_date']} 到仓",
            "basis_summary": f"采购 {plan['total_order_qty']:,} 件 / 货款 ¥{plan['total_budget_cny']:,.2f} / 定金 ¥{deposit_30:,.2f} / 尾款 ¥{balance_70:,.2f}",
            "param_version": p_ver,
            "evidence_refs": [f"SCENARIO:{scenario}", f"QUOTE:{q_ver}"] + ([f"RESEARCH:{linked.get('research_id')}"] if linked else []),
            "advice_summary": "规则建议（未调用模型）：按包装取整与阶梯价核定预算，人工复核交期后批准。",
            "calc_basis": {
                "scenario": scenario,
                "channel": ch_info["name"],
                "total_order_qty": plan["total_order_qty"],
                "total_budget_cny": f"{plan['total_budget_cny']:.2f}",
                "deposit_30_cny": f"{deposit_30:.2f}",
                "balance_70_cny": f"{balance_70:.2f}",
                "pricing_blocked_count": plan.get("pricing_blocked_count", 0),
                "profit_fail_count": plan.get("profit_fail_count", 0),
            },
            "raw_snapshot": {
                "scenario": scenario,
                "channel": ch_info["name"],
                "eta_date": plan["eta_date"],
                "line_items": _build_line_items_snapshot(plan, handoff),
            },
            "total_qty": plan["total_order_qty"],
            "budget_cny": plan["total_budget_cny"],
            "deposit_30_cny": f"¥{deposit_30:,.2f}",
            "balance_70_cny": f"¥{balance_70:,.2f}",
            "channel": ch_info["name"],
            "eta_date": plan["eta_date"],
            "risk_count": plan["risk_count"],
            "research_ref": f"{linked.get('research_id', '—')} / {linked.get('param_version', '—')}" if linked else "独立补货（无关联调研）",
            "quote_version": q_ver,
            "line_items": _build_line_items_snapshot(plan, handoff),
        },
    )


def _review_approval(order_id: str, new_status: str, reviewer: str) -> None:
    act = "approve" if new_status == "已通过" else "reject"
    review_workbench_approval(
        st.session_state,
        source_module="supply_chain",
        order_id=order_id,
        action=act,
        reviewer_role=reviewer,
    )


def _render_plan_table(rows: list[dict]) -> None:
    today = date.today()
    clean = []
    for r in rows:
        stockout_dt = (today + timedelta(days=int(math.floor(r["dos"])))).strftime("%Y-%m-%d") if r["dos"] is not None else "待核实"
        clean.append(
            {
                "SKU": r["sku"],
                "商品名称": r["name"],
                "当前库存": _fmt(r["stock"]),
                "在途库存": _fmt(r["transit"]),
                "日均预测": _fmt(r["forecast_daily"]),
                "可售天数(含在途)": f"{r['dos']:.1f} 天" if r["dos"] is not None else "待核实",
                "预计断货日": stockout_dt,
                "建议补货量": f"{r['order_qty']:,} 件" if r["order_qty"] is not None else "待核实",
                "建议下单日": _fmt(r["order_date"]),
                "风险等级": r["risk"],
            }
        )
    render_html('<div style="font-size:0.74rem;color:#64748B;margin:0.1rem 0 0.35rem 0;">提示：宽表格支持左右滑动/拖动查看全部列</div>')
    st.dataframe(pd.DataFrame(clean), use_container_width=True, hide_index=True)


def _find_pending_approval(scenario: str) -> dict | None:
    title = SCENARIO_META[scenario]["title"]
    return next(
        (r for r in st.session_state.get("sc_approvals", []) if r["status"] == "待审批" and r["title"] == title),
        None,
    )


def _render_urgent_action_note(plan: dict, lead_days: int) -> None:
    if plan["urgent_count"] <= 0 or plan["min_dos"] is None:
        return
    min_dt = (date.today() + timedelta(days=int(math.floor(plan["min_dos"])))).strftime("%Y-%m-%d")
    air_days = lead_days + LOGISTICS_CHANNELS["air"]["days"]
    if plan["min_dos"] < air_days:
        msg = (
            f"起算日 {date.today().isoformat()}：最短可售仅 {plan['min_dos']:.1f} 天（预计 {min_dt} 断货），"
            f"即使改走空派（生产 {lead_days} + 空派 8 = {air_days} 天）仍晚于断货日，短期缺货不可避免。"
            "应急处置建议：① 分批空运（先行小批量现货/半成品急救）；② 临时限售或降广告控流，延长可售天数；③ 联系国内现货替代供应商。"
        )
    else:
        msg = f"预计 {min_dt} 断货，建议立即切换为「空派（合计 {air_days} 天）」并评估分批发货以规避断货。"
    render_conclusion_banner("error", "应急处置建议", f"{plan['urgent_count']} 个 SKU 赶不上当前渠道到仓", msg)


def render_supply_chain() -> None:
    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    if "教学" in mode or "在线" in mode or "真实" in mode:
        from views.supply_chain_erp import render_supply_chain_erp
        render_supply_chain_erp()
        return

    st.session_state.setdefault("sc_scenario", "standard")
    st.session_state.setdefault("sc_selected_section", "summary")
    st.session_state.setdefault("sc_season_factor", 1.0)
    st.session_state.setdefault("sc_lead_days", 15)
    st.session_state.setdefault("sc_safety_days", 10)
    st.session_state.setdefault("sc_channel", "ocean_fast")
    st.session_state.setdefault("sc_approvals", [])

    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    role = st.session_state.get("user_role", "计划员")
    handoff = st.session_state.get("handoff_research")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    render_page_header(
        "供应链与补货",
        "围绕「预测 → 安全库存 → 排产 → 头程 → 采购单 → 审批」完成闭环规划，通过左侧子菜单逐项查看。",
        badges=[(mode, "info" if "样例" in mode else "warning"), (f"当前角色：{role}", "neutral")],
    )
    from linked_store import module_panel
    module_panel("supply_chain")

    if "真实" in mode:
        render_conclusion_banner(
            "info",
            "本地演示数据模式",
            "当前模块先以演示样例跑通 6 步补货闭环，暂未直连 ERP 采购与库存写入",
            "选品调研的参考价与 MOQ 会自动联动带入；后续可按相同适配层模式接入真实 ERP 只读接口。",
        )

    # ① 承接选品调研带入提示条（实时校验版本有效性 + 绑定前强核验 SKU 规格）
    handoff_valid, handoff_invalid_msg = validate_handoff_binding(st.session_state, _active_linked_handoff(handoff))
    if handoff and handoff.get("valid") is False:
        handoff_valid = False
        handoff_invalid_msg = str(handoff.get("invalid_reason") or "选品交接已失效")

    if handoff:
        h_kw = _fmt(handoff.get("keyword"))
        h_mp = _fmt(handoff.get("marketplace"))
        h_max_usd = handoff.get("ref_price_usd")
        h_conf_cost = handoff.get("confirmed_cost_usd")
        h_cny = handoff.get("suggested_cost_cny")
        h_moq = handoff.get("moq")
        h_sup = _fmt(handoff.get("supplier_name"), "未指定供应商")
        h_spec = _fmt(handoff.get("supplier_spec"), "规格待核实")
        h_fx_note = _fmt(handoff.get("fx_note"), "非结算参考汇率")
        h_ver = _fmt(handoff.get("param_version"), "—")
        h_qver = _fmt(handoff.get("quote_version"), "—")
        h_rid = _fmt(handoff.get("research_id"), "—")
        b_mode = handoff.get("binding_mode") or ("applied" if handoff.get("matched_sku") else "unbound")
        max_txt = f"${h_max_usd} USD" if h_max_usd else "待核实"
        conf_txt = f"${h_conf_cost} USD" if h_conf_cost else "待核实"
        cny_txt = f"¥{h_cny} CNY" if h_cny else "待核实"
        moq_txt = f" · MOQ {h_moq}" if h_moq else ""
        with st.container(border=True):
            if not handoff_valid:
                render_conclusion_banner(
                    "error",
                    "旧交接已失效",
                    f"「{h_kw}」（{h_mp} 站 · 版本 {h_ver}）旧选品交接已拦截",
                    handoff_invalid_msg + " 历史信息仅作只读保留，请回选品调研重新达标并显式交接，或清空旧交接做独立补货。",
                )
            hc1, hc2 = st.columns([4.4, 1])
            with hc1:
                if not handoff_valid:
                    badge = badge_html("交接已失效（只读）", "error")
                elif b_mode == "applied":
                    badge = badge_html("已绑定并采用报价", "success")
                elif b_mode == "reference_only":
                    badge = badge_html("仅关联，报价未采用", "warning")
                else:
                    badge = badge_html("待核验规格并绑定", "info")
                render_html(
                    f'<div style="display:flex;align-items:center;flex-wrap:wrap;gap:0.45rem;">'
                    f'{badge}'
                    f'<span style="font-size:0.84rem;color:#0F172A;"><b>{esc(h_kw)}</b> · {esc(h_mp)} 站'
                    f' ｜ 最高采购上限 <b>{esc(max_txt)}</b>'
                    f' ｜ 已确认成本 <b>{esc(conf_txt)}</b>'
                    f' ｜ 候选报价（{esc(h_sup)} · <b>{esc(h_spec)}</b>，{esc(h_fx_note)}）<b>{esc(cny_txt)}</b>{esc(moq_txt)}'
                    f' ｜ 调研 <code>{esc(h_rid)}</code> / 参数 <code>{esc(h_ver)}</code> / 报价 <code>{esc(h_qver)}</code></span>'
                    f'</div>'
                )
            if hc2.button("清空带入", key="sc_clear_handoff", use_container_width=True):
                st.session_state["handoff_research"] = None
                st.rerun()

            if handoff_valid:
                if b_mode == "unbound":
                    sku_opts = ["（请选择要关联的补货 SKU，不自动落到默认商品）"] + list(SKU_SPECS.keys())
                    compat_skus = find_compatible_skus(handoff.get("supplier_spec"))
                    if compat_skus:
                        st.caption(f"ⓘ 系统检测到规格兼容 SKU：{'、'.join(compat_skus)}")
                    picked_sku = st.selectbox("确认关联补货 SKU", sku_opts, key="sc_handoff_sku_pick")
                    if picked_sku != sku_opts[0]:
                        spec_ok, spec_msg = check_sku_spec_compatibility(picked_sku, handoff.get("supplier_spec"))
                        if spec_ok:
                            st.success(spec_msg)
                        else:
                            st.error(spec_msg)
                        bc1, bc2 = st.columns(2)
                        if bc1.button("确认绑定并采用报价", key="sc_handoff_bind_btn", type="primary", disabled=not spec_ok, use_container_width=True):
                            updated = dict(handoff)
                            updated["matched_sku"] = picked_sku
                            updated["binding_mode"] = "applied"
                            st.session_state["handoff_research"] = updated
                            st.rerun()
                        if bc2.button("仅关联参考（报价未采用）", key="sc_handoff_ref_btn", type="secondary", use_container_width=True):
                            updated = dict(handoff)
                            updated["matched_sku"] = picked_sku
                            updated["binding_mode"] = "reference_only"
                            st.session_state["handoff_research"] = updated
                            st.rerun()
                else:
                    mode_desc = "已采用该供应商阶梯报价并按最终采购量重算" if b_mode == "applied" else "仅关联参考，报价未采用，目标 SKU 维持原供应商与单价"
                    c_desc, c_unbind = st.columns([4.4, 1])
                    c_desc.caption(f"当前绑定 SKU：**{handoff.get('matched_sku')}**（{mode_desc}）")
                    if c_unbind.button("解除绑定", key="sc_handoff_unbind_btn", use_container_width=True):
                        updated = dict(handoff)
                        updated["matched_sku"] = None
                        updated["binding_mode"] = "unbound"
                        st.session_state["handoff_research"] = updated
                        st.rerun()

    # ② 顶部场景与核心参数控制条（2 行快捷体验，防截断）
    with st.container(border=True):
        st.caption("一键体验场景（点击切换不同库存风险与异常状态）：")
        preset_keys = ["standard", "urgent", "peak", "missing"]
        r1 = st.columns(2)
        r2 = st.columns(2)
        for col, pk in zip(list(r1) + list(r2), preset_keys):
            meta = SCENARIO_META[pk]
            is_act = st.session_state["sc_scenario"] == pk
            if col.button(meta["title"], key=f"sc_pre_{pk}", type="primary" if is_act else "secondary", use_container_width=True):
                st.session_state["sc_scenario"] = pk
                st.session_state["sc_season_factor"] = meta["default_season"]
                st.session_state["sc_channel"] = meta["default_channel"]
                st.session_state["sc_lead_days"] = meta["default_lead"]
                st.session_state["sc_safety_days"] = meta["default_safety"]
                st.rerun()

        st.markdown("<div style='height:0.35rem'></div>", unsafe_allow_html=True)
        pc1, pc2, pc3, pc4 = st.columns(4)
        season_factor = float(
            pc1.number_input("旺季系数", min_value=0.5, max_value=3.0, step=0.1, key="sc_season_factor")
        )
        lead_days = int(
            pc2.number_input("供应商交期（天）", min_value=1, max_value=90, step=1, key="sc_lead_days")
        )
        safety_days = int(
            pc3.number_input("安全缓冲天数", min_value=1, max_value=60, step=1, key="sc_safety_days")
        )
        ch_keys = list(LOGISTICS_CHANNELS.keys())
        channel = pc4.selectbox(
            "头程渠道",
            ch_keys,
            format_func=lambda k: f"{LOGISTICS_CHANNELS[k]['name']}（{LOGISTICS_CHANNELS[k]['days']}天）",
            key="sc_channel",
        )

    scenario = st.session_state["sc_scenario"]
    ch_info = LOGISTICS_CHANNELS[channel]
    skus = _build_skus(scenario, handoff)
    plan = _compute_plan(
        skus,
        season_factor=season_factor,
        lead_days=lead_days,
        ship_days=int(ch_info["days"]),
        safety_days=safety_days,
        handoff=handoff,
    )
    est_freight = round(plan["total_weight_kg"] * float(ch_info["rate_cny_kg"]), 2)
    sel = st.session_state.get("sc_selected_section", "summary")

    # ③ 主工作区 100% 全宽
    if sel == "summary" or sel not in SUPPLY_STAGE_LABEL:
        _render_summary(scenario, plan, ch_info, est_freight, season_factor, lead_days, safety_days, role, now_str, handoff=handoff)
    elif sel == "forecast":
        _render_forecast(plan, season_factor, now_str)
    elif sel == "safety":
        _render_safety(plan, lead_days, ch_info, safety_days, now_str)
    elif sel == "plan":
        _render_plan_detail(plan, now_str)
    elif sel == "logistics":
        _render_logistics(plan, channel, now_str)
    elif sel == "po":
        _render_po(plan, ch_info, est_freight, handoff, now_str)
    elif sel == "risk":
        _render_risk_and_approval(scenario, plan, ch_info, est_freight, role, now_str, handoff=handoff)

    from views.supply_course_panel import render_supply_course_sandbox
    render_supply_course_sandbox()

    render_agent_panel(
        "supply_chain",
        page_context={
            "plan": plan,
            "lead_days": lead_days,
            "ship_days": int(ch_info["days"]),
            "is_erp": False,
            "data_source": "本地演示样例",
        },
        examples=[
            "哪些SKU存在断货风险？优先补货哪些？",
            "如果改走空运，是否能赶上断货日？",
            "如果交期延长7天会怎样？",
            "帮我生成采购审批草稿",
        ],
        key_prefix="agent_ui_supply",
    )


def _render_summary(
    scenario: str,
    plan: dict,
    ch_info: dict,
    est_freight: float,
    season_factor: float,
    lead_days: int,
    safety_days: int,
    role: str,
    now_str: str,
    *,
    handoff: dict | None = None,
) -> None:
    if plan["missing_count"] > 0 and plan["min_dos"] is None:
        lv, btag = "error", "异常降级 · 数据缺失"
        title = "销量或库存核心字段缺失，暂停自动生成补货指令"
        desc = "遵循防编造规则：缺失日均销量或库存的 SKU 均标注「待核实」，不填入默认值强算采购量。"
    elif plan["urgent_count"] > 0:
        lv, btag = "error", f"紧急预警 · {plan['urgent_count']} 个 SKU 预计断货"
        title = f"未来 30 天有 {plan['risk_count']} 个 SKU 存在断货或偏低风险（其中 {plan['urgent_count']} 个赶不上 {ch_info['name']} 到仓），建议本周内下单"
        desc = f"当前交期合计 {plan['total_lead']} 天（供应商 {lead_days} 天 + {ch_info['name']} {ch_info['days']} 天），预计入仓 {plan['eta_date']}。可切到「4. 头程物流与时效」评估快船或空派。"
    elif plan["risk_count"] > 0:
        lv, btag = "warning", f"风险提示 · {plan['risk_count']} 个 SKU 低于安全水位"
        title = f"有 {plan['risk_count']} 个 SKU 库存接近补货点，建议按计划排产补货"
        desc = f"当前渠道 {ch_info['name']} 预计入仓 {plan['eta_date']}；部分大货总交期仍标注「待核实」，下单前需与工厂确认。"
    else:
        lv, btag = "success", "库存健康"
        title = "当前有效 SKU 均可覆盖交期与安全缓冲"
        desc = f"按 {ch_info['name']}（预计 {plan['eta_date']} 到仓）评估暂无紧急断货风险。"

    if plan["missing_count"] > 0 and plan["min_dos"] is not None:
        desc += f" 另注意：有 {plan['missing_count']} 个 SKU 缺销量/在途字段，已标「待核实」未计入汇总。"

    render_conclusion_banner(lv, btag, title, desc, right_note=f"起算日 {date.today().isoformat()} · 预计到仓 {plan['eta_date']}")
    _render_urgent_action_note(plan, lead_days)

    min_dos_txt = f"{plan['min_dos']:.1f}" if plan["min_dos"] is not None else "待核实"
    min_dos_tone = "error" if (plan["min_dos"] is not None and plan["min_dos"] < plan["total_lead"]) else ("warning" if plan["risk_count"] > 0 else "success")
    render_kpi_grid(
        [
            {"label": "当前最低可售天数", "value": min_dos_txt, "unit": "天" if plan["min_dos"] is not None else "", "sub": f"含在途；合计交期 {plan['total_lead']} 天", "tone": min_dos_tone},
            {"label": "建议补货总量", "value": f"{plan['total_order_qty']:,}", "unit": "件", "sub": f"已按 MOQ 与 50 件整批对齐"},
            {"label": "预计断货风险 SKU 数", "value": f"{plan['risk_count']}", "unit": "个", "sub": f"紧急 {plan['urgent_count']} · 待核实 {plan['missing_count']}", "tone": "error" if plan["urgent_count"] > 0 else ("warning" if plan["risk_count"] > 0 else "default")},
            {"label": "本批采购总预算 (CNY)", "value": f"¥{plan['total_budget_cny']:,.0f}", "sub": f"另估头程运费 ¥{est_freight:,.0f}（{ch_info['name']}）"},
        ],
        cols=4,
    )

    with st.container(border=True):
        render_section_header("未来 60 天库存水位 vs 安全库存线", f"按当前渠道「{ch_info['name']}」预计 {plan['eta_date']} 补货到仓，红色虚线为安全库存线。")
        _render_inventory_chart(plan)
        render_source_strip("供应链补货测算模型", "Medium" if plan["missing_count"] == 0 else "Low", now_str)

    with st.container(border=True):
        render_section_header("SKU 风险与补货摘要（估算）", f"起算日 {date.today().isoformat()}；缺字段统一显示「待核实」，不出现 None / NaN。")
        _render_plan_table(plan["rows"])
        st.caption("公式与取整规则：建议补货量 = max(MOQ, 向上取整至 50 的倍数(max(0, 日均预测 × (生产交期 + 头程 + 30天覆盖) + 安全库存 − 当前库存 − 在途库存)))；预计断货日 = 起算日 + floor(含在途可售天数)。")

    # 底部双出口
    with st.container(border=True):
        b1, b2 = st.columns(2)
        md = _build_markdown_export(scenario, plan, ch_info, season_factor, lead_days, safety_days)
        b1.download_button(
            "导出补货计划 (.md)",
            data=md.encode("utf-8"),
            file_name=f"supply_plan_{scenario}.md",
            mime="text/markdown",
            use_container_width=True,
        )
        dup_pending = _find_pending_approval(scenario)
        linked_h = _active_linked_handoff(handoff)
        h_ok, h_msg = validate_handoff_binding(st.session_state, linked_h)
        block_reason = ""
        if not h_ok:
            block_reason = f"交接失效拦截：{h_msg}"
        elif plan.get("pricing_blocked_count", 0) > 0:
            block_reason = "存在低于 MOQ 或待核实报价的采购行，禁止直接送审。"
        elif plan.get("profit_fail_count", 0) > 0:
            block_reason = "绑定 SKU 按最终采购数量复算的利润率未达目标线，禁止送审。"
        can_submit = role in SUBMITTER_ROLES and plan["total_order_qty"] > 0 and dup_pending is None and not block_reason
        if b2.button(
            "提交至审批中心",
            key="sc_sum_submit",
            type="primary",
            disabled=not can_submit,
            use_container_width=True,
        ):
            try:
                _submit_approval(scenario, plan, ch_info, role, handoff=handoff)
                st.toast("已提交至审批中心，左侧待审批数量已更新！")
                st.rerun()
            except StaleResearchHandoffError as exc:
                st.error(str(exc))
        if block_reason:
            st.caption(f"ⓘ {block_reason}")
        elif dup_pending is not None:
            st.caption(f"防重拦截：当前场景已有待审批单（{dup_pending['order_id']}），请先在「6. 风险预警与审批」或「审批中心」处理后再提交。")
        elif role not in SUBMITTER_ROLES:
            st.caption(f"当前角色「{role}」不可提交补货审批，请在左侧切换为「计划员 / 采购员 / 管理员」。")
        elif plan["total_order_qty"] == 0:
            st.caption("当前无有效建议补货量，暂不可提交审批。")


def _render_forecast(plan: dict, season_factor: float, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 1 步 · 需求与销量预测", "权重规则：50% × 近 7 天 + 30% × 近 14 天 + 20% × 近 30 天，再乘以顶部旺季系数实时重算。")
        opts = [r["sku"] for r in plan["rows"]]
        pick_sku = st.selectbox("选择查看曲线的 SKU", opts, format_func=lambda s: next(f"{r['sku']} · {r['name']}" for r in plan["rows"] if r["sku"] == s), key="sc_fc_sku")
        row = next(r for r in plan["rows"] if r["sku"] == pick_sku)

        render_kpi_grid(
            [
                {"label": "近 30 天日均销量", "value": _fmt(row["d30"]), "unit": "件/天" if row["d30"] is not None else ""},
                {"label": "7 / 14 / 30 天加权预测", "value": _fmt(row["weighted_base"]), "unit": "件/天" if row["weighted_base"] is not None else ""},
                {"label": "旺季系数", "value": f"{season_factor:.2f}", "sub": "可在顶部参数栏微调"},
                {"label": "调整后日均预测", "value": _fmt(row["forecast_daily"]), "unit": "件/天" if row["forecast_daily"] is not None else "", "tone": "warning" if season_factor > 1.2 else "default"},
            ],
            cols=4,
        )
        _render_forecast_chart(row, season_factor)
        st.caption("注：历史与预测序列为演示测算数据；缺销量 SKU 不补 0，保持「待核实」。")

        tbl = [
            {
                "SKU": r["sku"],
                "商品名称": r["name"],
                "近30天日均": _fmt(r["d30"]),
                "近14天日均": _fmt(r["d14"]),
                "近7天日均": _fmt(r["d7"]),
                "加权基准": _fmt(r["weighted_base"]),
                "旺季后日均预测": _fmt(r["forecast_daily"]),
            }
            for r in plan["rows"]
        ]
        st.dataframe(pd.DataFrame(tbl), use_container_width=True, hide_index=True)
        render_source_strip("销量预测模型", "Medium" if row["forecast_daily"] is not None else "Low", now_str)


def _render_safety(plan: dict, lead_days: int, ch_info: dict, safety_days: int, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 2 步 · 安全库存与补货点", "计算公式：安全库存 = 日均预测 × 安全缓冲天数；补货点 (ROP) = 日均预测 × (交期 + 头程时效) + 安全库存。")
        opts = [r["sku"] for r in plan["rows"]]
        pick_sku = st.selectbox("查看单个 SKU 计算明细", opts, format_func=lambda s: next(f"{r['sku']} · {r['name']}" for r in plan["rows"] if r["sku"] == s), key="sc_sf_sku")
        row = next(r for r in plan["rows"] if r["sku"] == pick_sku)

        render_kpi_grid(
            [
                {"label": "交期 + 头程（不含安全缓冲）", "value": f"{plan['total_lead']}", "unit": "天", "sub": f"生产 {lead_days} + {ch_info['name']} {ch_info['days']} 天（安全缓冲 {safety_days} 天另计入 ROP）"},
                {"label": "安全库存 (Safety Stock)", "value": _fmt(row["safety_stock"]), "unit": "件" if row["safety_stock"] is not None else "", "sub": f"缓冲 {safety_days} 天"},
                {"label": "补货点 (ROP)", "value": _fmt(row["rop"]), "unit": "件" if row["rop"] is not None else "", "sub": "可用库存低于该值即触发下单"},
                {"label": "建议起订量（含 MOQ）", "value": f"{row['order_qty']:,}" if row["order_qty"] is not None else "待核实", "unit": "件" if row["order_qty"] is not None else "", "sub": f"MOQ {row['moq']} 件"},
            ],
            cols=4,
        )

        tbl = [
            {
                "SKU": r["sku"],
                "商品名称": r["name"],
                "日均预测": _fmt(r["forecast_daily"]),
                "安全缓冲": f"{safety_days} 天",
                "安全库存": _fmt(r["safety_stock"]),
                "补货点 (ROP)": _fmt(r["rop"]),
                "供应商 MOQ": f"{r['moq']} 件",
                "建议补货量": f"{r['order_qty']:,} 件" if r["order_qty"] is not None else "待核实",
            }
            for r in plan["rows"]
        ]
        st.dataframe(pd.DataFrame(tbl), use_container_width=True, hide_index=True)
        render_source_strip("安全库存与 ROP 公式", "Medium", now_str)


def _render_plan_detail(plan: dict, now_str: str) -> None:
    urgent_rows = [r for r in plan["rows"] if r["order_type"] == "紧急补货"]
    routine_rows = [r for r in plan["rows"] if r["order_type"] in {"常规计划补货", "无需补货"}]
    missing_rows = [r for r in plan["rows"] if r["order_type"] == "待核实"]

    with st.container(border=True):
        render_section_header("第 3 步 · 补货计划与排产", "明确区分「紧急补货」（赶不上默认交期需加快）与「常规计划补货」。")
        st.markdown("**紧急补货**")
        if urgent_rows:
            _render_plan_table(urgent_rows)
        else:
            st.caption("当前无紧急补货 SKU。")

        render_html('<div style="height:0.45rem"></div>')
        st.markdown("**常规计划补货**")
        if routine_rows:
            _render_plan_table(routine_rows)
        else:
            st.caption("当前无常规计划补货 SKU。")

        if missing_rows:
            render_html('<div style="height:0.45rem"></div>')
            st.markdown("**数据缺失（待核实）**")
            _render_plan_table(missing_rows)
        render_source_strip("补货排产计划", "Medium" if not missing_rows else "Low", now_str)


def _set_logistics_channel(channel_key: str) -> None:
    st.session_state["sc_channel"] = channel_key


def _render_logistics(plan: dict, active_channel: str, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 4 步 · 头程物流与时效", f"按当前建议补货总重 {plan['total_weight_kg']:.1f} kg 对比三种头程渠道，点击下方切换后联动更新全站到仓日期与断货判断。")
        cols = st.columns(3)
        today = date.today()
        for col, (ckey, info) in zip(cols, LOGISTICS_CHANNELS.items()):
            selected = ckey == active_channel
            est_cost = round(plan["total_weight_kg"] * info["rate_cny_kg"], 2)
            eta = (today + timedelta(days=plan["total_lead"] - LOGISTICS_CHANNELS[active_channel]["days"] + info["days"])).strftime("%Y-%m-%d")
            need_lead = plan["total_lead"] - LOGISTICS_CHANNELS[active_channel]["days"] + info["days"]
            will_stockout = plan["min_dos"] is not None and plan["min_dos"] < need_lead
            tag_html = badge_html("当前已选", "dark") if selected else (badge_html("可防断货", "success") if (plan["min_dos"] is not None and not will_stockout) else badge_html("有断货风险", "error") if will_stockout else badge_html("待核实", "warning"))
            with col:
                border_col = "#0F172A" if selected else "#E2E8F0"
                render_html(
                    f"""
                    <div style="border:1.5px solid {border_col};border-radius:10px;padding:0.9rem;background:#FFFFFF;min-height:190px;">
                      <div style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;margin-bottom:0.45rem;">
                        <b style="font-size:0.95rem;">{esc(info["name"])}</b>{tag_html}
                      </div>
                      <div style="font-size:0.8rem;color:#64748B;margin-bottom:0.55rem;">{esc(info["note"])}</div>
                      <div style="font-size:0.82rem;line-height:1.75;">
                        <div>时效区间：<b>{esc(info["range"])}</b>（测算 {info["days"]} 天）</div>
                        <div>单价参考：<b class="tabular-nums">¥{info["rate_cny_kg"]:.2f} / kg</b></div>
                        <div>预计入仓：<b>{esc(eta)}</b></div>
                        <div>总运费估算：<b class="tabular-nums">¥{est_cost:,.2f}</b></div>
                      </div>
                    </div>
                    """
                )
                st.button(
                    "使用此渠道" if not selected else "已选当前渠道",
                    key=f"sc_pick_ch_{ckey}",
                    type="primary" if selected else "secondary",
                    disabled=selected,
                    on_click=_set_logistics_channel,
                    args=(ckey,),
                    use_container_width=True,
                )
        render_source_strip("头程运费参考报价", "Medium", now_str)


def _render_po(plan: dict, ch_info: dict, est_freight: float, handoff: dict | None, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 5 步 · 采购单与供应商", "推荐采购单草稿（按最终包装取整后采购量重新匹配阶梯报价）；大货采购总交期标「待核实」。")
        if handoff:
            bm = handoff.get("binding_mode")
            if handoff.get("valid") is False:
                st.warning(f"ⓘ 选品交接已失效：{handoff.get('invalid_reason')}")
            elif bm == "applied":
                st.caption(f"ⓘ 已绑定 **{handoff.get('matched_sku')}** 并采用供应商「{handoff.get('supplier_name')}」阶梯报价（按最终采购量重算单价与利润）。")
            elif bm == "reference_only":
                st.caption(f"ⓘ SKU **{handoff.get('matched_sku')}**：仅关联，报价未采用（维持原供应商与单价）。")
            else:
                st.caption("ⓘ 选品交接尚未确认绑定 SKU，当前采购草稿维持原演示单价，不会自动覆盖。")

        po_rows = []
        for r in plan["rows"]:
            if r["order_qty"] is None or r["order_qty"] == 0:
                continue
            fqp = r.get("final_qty_profit")
            po_rows.append(
                {
                    "SKU": r["sku"],
                    "商品名称": r["name"],
                    "1688 供应商（未审核）": r["supplier"],
                    "MOQ": f"{r['moq']} 件",
                    "单价 (CNY)": f"¥{r['unit_cny']:.2f}" if r.get("unit_cny") is not None else "待核实",
                    "采购数量": f"{r['order_qty']:,} 件",
                    "小计金额 (CNY)": f"¥{r['subtotal_cny']:,.2f}" if r.get("subtotal_cny") is not None else "待核实",
                    "计价依据": r.get("applied_tier_basis") or "—",
                    "利润复算": (
                        f"{fqp['margin']:.2f}% ({'达标' if fqp['passes_target'] else '未达标'})"
                        if fqp and fqp.get("margin") is not None
                        else "—"
                    ),
                    "大货总交期": r["lead_time_note"],
                }
            )
        if po_rows:
            st.dataframe(pd.DataFrame(po_rows), use_container_width=True, hide_index=True)
        else:
            render_state_card("当前无待下单采购行", "所有有效 SKU 库存充足或因缺销量数据暂停生成采购单。")

        goods_total = Decimal(str(plan["total_budget_cny"]))
        deposit_30 = (goods_total * Decimal("0.30")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        balance_70 = (goods_total - deposit_30).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_with_fx = (goods_total / REF_FX).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        render_kpi_grid(
            [
                {"label": "采购货款合计 (CNY)", "value": f"¥{goods_total:,.2f}", "sub": f"参考折合 ${total_with_fx:,.2f} USD（按 {REF_FX}）"},
                {"label": "首批预付款（30% 定金）", "value": f"¥{deposit_30:,.2f}", "sub": "锁产能与排产启动", "tone": "warning"},
                {"label": "验收尾款（70% 尾款）", "value": f"¥{balance_70:,.2f}", "sub": "大货质检合格后支付"},
                {"label": f"估算头程运费（{ch_info['name']}）", "value": f"¥{est_freight:,.2f}", "sub": "与货款分开核算，不含税"},
            ],
            cols=4,
        )
        render_source_strip("1688 货源与采购草稿", "Medium", now_str)


def _render_risk_and_approval(
    scenario: str,
    plan: dict,
    ch_info: dict,
    est_freight: float,
    role: str,
    now_str: str,
    *,
    handoff: dict | None = None,
) -> None:
    with st.container(border=True):
        render_section_header("第 6 步 · 风险预警与审批", "汇总当前触发的供应链风险，并配合左侧「演示角色」校验提审 / 审批权限与交接版本。")
        risks: list[tuple[str, str, str]] = []
        if plan["missing_count"] > 0:
            risks.append(("error", "销量/在途字段缺失", f"有 {plan['missing_count']} 个 SKU 缺少预测所需字段，已暂停自动算量（禁止编造补 0）。"))
        if plan.get("pricing_blocked_count", 0) > 0:
            risks.append(("error", "报价受阻 / 低于 MOQ", f"有 {plan['pricing_blocked_count']} 个 SKU 未达 MOQ 或缺少有效阶梯报价，已阻止送审。"))
        if plan.get("profit_fail_count", 0) > 0:
            risks.append(("error", "最终数量利润未达标", "绑定 SKU 按最终采购数量阶梯价复算利润率低于目标线，请调整售价、数量或供应商。"))
        if plan["urgent_count"] > 0:
            risks.append(("error", "断货倒计时预警", f"{plan['urgent_count']} 个 SKU 当前可售天数低于合计交期 {plan['total_lead']} 天，按「{ch_info['name']}」存在断货风险。"))
        risks.append(("warning", "大货采购总交期未知", "所有 1688 货源线索均仅含发货参考，大货生产总交期标「待核实」，须工厂书面确认。"))
        risks.append(("info", "汇率波动与现金流提示", f"采购货款 ¥{plan['total_budget_cny']:,.2f} + 估运费 ¥{est_freight:,.2f}；参考汇率 {REF_FX} 非实时/非结算价。"))

        for lv, rtitle, rdesc in risks:
            render_conclusion_banner(lv, "风险项", rtitle, rdesc)

    with st.container(border=True):
        render_section_header("审批操作（角色权限联动）", f"当前角色：{role} ｜ 计划员/采购员可提审；财务/审批主管/管理员可通过或驳回；查看者仅只读。")
        dup_pending = _find_pending_approval(scenario)
        linked_h = _active_linked_handoff(handoff)
        h_ok, h_msg = validate_handoff_binding(st.session_state, linked_h)
        block_reason = ""
        if not h_ok:
            block_reason = f"交接失效拦截：{h_msg}"
        elif plan.get("pricing_blocked_count", 0) > 0:
            block_reason = "存在低于 MOQ 或待核实报价的采购行，禁止直接送审。"
        elif plan.get("profit_fail_count", 0) > 0:
            block_reason = "绑定 SKU 按最终采购数量复算的利润率未达目标线，禁止送审。"
        can_submit = role in SUBMITTER_ROLES and plan["total_order_qty"] > 0 and dup_pending is None and not block_reason
        c1, c2 = st.columns([3, 1.4])
        c1.write(f"本批待提审采购：**{plan['total_order_qty']:,} 件** ｜ 货款预算：**¥{plan['total_budget_cny']:,.2f}** ｜ 渠道：**{ch_info['name']}**")
        if c2.button("提交补货审批", key="sc_risk_submit", type="primary", disabled=not can_submit, use_container_width=True):
            try:
                _submit_approval(scenario, plan, ch_info, role, handoff=handoff)
                st.toast("已提交补货审批，左侧「审批中心」徽章已 +1！")
                st.rerun()
            except StaleResearchHandoffError as exc:
                st.error(str(exc))
        if block_reason:
            st.caption(f"ⓘ {block_reason}")
        elif dup_pending is not None:
            st.caption(f"防重拦截：当前场景已有待审批单（{dup_pending['order_id']}），请先处理后再提交。")

        if role == "查看者":
            st.caption("当前角色为「查看者」（只读），已拦截提审与审批按钮。")

        approvals: list[dict] = list(st.session_state.get("sc_approvals", []))
        if not approvals:
            render_state_card("暂无审批单记录", "切换为「计划员」后点击「提交补货审批」，即可在此体验审核流程与侧栏徽章联动。")
        else:
            st.markdown("<div style='height:0.4rem'></div>", unsafe_allow_html=True)
            for idx, r in enumerate(approvals):
                st_var = "warning" if r["status"] == "待审批" else ("success" if r["status"] == "已通过" else "error")
                render_html(
                    f"""
                    <div class="sa-sup-card">
                      <div class="sa-sup-top">
                        <div><b>{esc(r["order_id"])}</b> · {esc(r["title"])} {badge_html(r["status"], st_var)}</div>
                        <div style="font-size:0.75rem;color:#64748B;">提审：{esc(r["submitted_by"])} · {esc(r["submitted_at"])}</div>
                      </div>
                      <div class="sa-sup-foot">
                        <span>数量：<b>{r["total_qty"]:,} 件</b></span>
                        <span>预算：<b>¥{r["budget_cny"]:,.2f}</b></span>
                        <span>渠道：<b>{esc(r["channel"])}</b></span>
                        <span>预计到仓：<b>{esc(r["eta_date"])}</b></span>
                        <span>审核人：<b>{esc(r["reviewed_by"])}</b></span>
                      </div>
                    </div>
                    """
                )
                if r["status"] == "待审批":
                    ac1, ac2, _ = st.columns([1, 1, 3])
                    can_review = role in APPROVER_ROLES
                    if ac1.button("通过", key=f"sc_app_ok_{idx}_{r['order_id']}", type="primary", disabled=not can_review, use_container_width=True):
                        _review_approval(r["order_id"], "已通过", role)
                        st.rerun()
                    if ac2.button("驳回", key=f"sc_app_rej_{idx}_{r['order_id']}", type="secondary", disabled=not can_review, use_container_width=True):
                        _review_approval(r["order_id"], "已驳回", role)
                        st.rerun()
                    if not can_review:
                        st.caption("请将左侧「当前角色」切换为「财务 / 审批主管 / 管理员」以执行通过或驳回。")
        render_source_strip("审批流程（本地 session_state）", "Medium", now_str)
