"""利润与对账独立商业看板。

提供 render() 与独立启动入口。会话键统一以 pf_ 为前缀。
全中文、离线可用，不连接真实资金账户，不发起付款、退款或争议。
"""

from __future__ import annotations

import csv
import html
import io
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parents[4]
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

import streamlit as st

from ecommerce_agent_platform.context.profit_reconciliation.application.service import (
    DashboardQuery,
    ProfitReconciliationService,
    classroom_two_sku_rows,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    MatchStatus,
    ResultStatus,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import (
    format_amount,
    format_rate_percent,
    to_decimal,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.profit_bridge import (
    aggregate_sku_profits,
    classroom_sample_bridge,
)

PAGE_PORT = 8503
ALL_SKU_LABEL = "全部SKU"
DATASET_LABELS = {
    "normal": "正常演示数据",
    "missing": "缺数演示数据",
}


def _inject_styles() -> None:
    st.markdown(
        """
        <style>
        .pf-hero {background: linear-gradient(135deg,#0f172a,#1e3a5f); color:#f8fafc;
                  padding: 1.1rem 1.3rem; border-radius: 14px; margin-bottom: 1rem;}
        .pf-hero h1 {margin:0; font-size:1.55rem;}
        .pf-hero p {margin:0.35rem 0 0; color:#cbd5e1;}
        .pf-card {border:1px solid #e2e8f0; border-radius:12px; padding:0.9rem 1rem;
                  background:#fff; min-height:118px;}
        .pf-card .label {color:#64748b; font-size:0.85rem;}
        .pf-card .value {font-size:1.45rem; font-weight:700; color:#0f172a; margin-top:0.25rem;}
        .pf-card .hint {color:#475569; font-size:0.78rem; margin-top:0.35rem;}
        .pf-stop {background:#fff7ed; border-color:#fdba74;}
        .pf-ok {background:#f0fdf4; border-color:#86efac;}
        .pf-waterfall {display:flex; flex-direction:column; gap:0.35rem;}
        .pf-bar-row {display:grid; grid-template-columns: 110px 1fr 90px; gap:0.5rem; align-items:center;}
        .pf-bar {height:16px; border-radius:8px; background:#dbeafe;}
        .pf-bar.neg {background:#fecaca;}
        .pf-bar.pos {background:#bbf7d0;}
        .pf-muted {color:#64748b; font-size:0.85rem;}
        </style>
        """,
        unsafe_allow_html=True,
    )


def _ensure_state() -> None:
    defaults = {
        "pf_dataset": "normal",
        "pf_store_id": "store-A",
        "pf_sku_key": ALL_SKU_LABEL,
        "pf_period_start": date(2026, 12, 1),
        "pf_period_end": date(2026, 12, 15),
        "pf_currency": "USD",
        "pf_restore_missing": False,
        "pf_selected_diff": "",
        "pf_sens_refund": "50",
        "pf_sens_ads": "50",
        "pf_sens_cogs": "50",
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _metric_card(label: str, value: str, hint: str, stopped: bool = False) -> str:
    css = "pf-card pf-stop" if stopped else "pf-card pf-ok"
    return (
        f'<div class="{css}"><div class="label">{html.escape(label)}</div>'
        f'<div class="value">{html.escape(value)}</div>'
        f'<div class="hint">{html.escape(hint)}</div></div>'
    )


def _waterfall_html(bridge) -> str:
    steps = [
        ("标价销售", bridge.list_sales, "pos"),
        ("折扣", None if bridge.discount is None else -bridge.discount, "neg"),
        ("退款", None if bridge.refund is None else -bridge.refund, "neg"),
        ("净销售", bridge.net_sales, "pos"),
        ("商品成本", None if bridge.cogs is None else -bridge.cogs, "neg"),
        ("平台费", None if bridge.platform_fee is None else -bridge.platform_fee, "neg"),
        ("履约费", None if bridge.fulfillment_fee is None else -bridge.fulfillment_fee, "neg"),
        ("广告费", None if bridge.ad_fee is None else -bridge.ad_fee, "neg"),
        ("贡献利润", bridge.contribution_profit, "pos"),
    ]
    amounts = [abs(item[1]) for item in steps if item[1] is not None]
    max_amount = max(amounts) if amounts else Decimal("1")
    rows = []
    for label, amount, kind in steps:
        if amount is None:
            width = 8
            text = "待核实"
        else:
            width = int((abs(amount) / max_amount) * 100) if max_amount else 8
            width = max(width, 8)
            text = format_amount(amount)
        rows.append(
            "<div class='pf-bar-row'>"
            f"<div>{html.escape(label)}</div>"
            f"<div class='pf-bar {kind}' style='width:{width}%'></div>"
            f"<div>{html.escape(text)}</div>"
            "</div>"
        )
    return "<div class='pf-waterfall'>" + "".join(rows) + "</div>"


def _csv_bytes(diffs) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "订单号",
            "原记录ID",
            "交易类型",
            "预期金额",
            "实际金额",
            "差额",
            "币种",
            "结算周期",
            "费率版本",
            "证据来源",
            "识别状态",
            "待核实原因",
            "下一步建议",
            "source",
            "is_mock",
        ]
    )
    for item in diffs:
        record_ids = ",".join(item.expected_record_ids + item.actual_record_ids)
        writer.writerow(
            [
                item.order_id or "",
                record_ids,
                item.transaction_type or "",
                format_amount(item.expected_amount, missing_label="缺失 / 待核实"),
                format_amount(item.actual_amount, missing_label="缺失 / 待核实"),
                format_amount(item.difference, missing_label="缺失 / 待核实"),
                item.currency or "",
                item.settlement_period or "",
                item.fee_rate_version or "",
                item.evidence_source,
                item.match_status.value,
                item.pending_reason,
                item.next_action,
                item.source,
                str(item.is_mock).lower(),
            ]
        )
    return buffer.getvalue().encode("utf-8-sig")


def render() -> None:
    """渲染利润与对账看板。"""
    _ensure_state()
    _inject_styles()
    st.markdown(
        """
        <div class="pf-hero">
          <h1>利润与对账看板</h1>
          <p>区分订单额、净实收、贡献利润与平台结算。全程离线模拟，不连接真实资金账户，不自动发起争议。</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    service = ProfitReconciliationService()
    preview = service.load_bundle(st.session_state["pf_dataset"], restore_missing=False)

    with st.sidebar:
        st.header("筛选与演示数据")
        dataset_label = st.radio(
            "演示数据集",
            options=list(DATASET_LABELS.values()),
            index=0 if st.session_state["pf_dataset"] == "normal" else 1,
            key="pf_dataset_radio",
        )
        st.session_state["pf_dataset"] = "normal" if dataset_label == DATASET_LABELS["normal"] else "missing"
        store_options = sorted({row.store_id for row in preview.orders}) or ["store-A"]
        st.session_state["pf_store_id"] = st.selectbox(
            "店铺",
            options=store_options,
            index=store_options.index(st.session_state["pf_store_id"])
            if st.session_state["pf_store_id"] in store_options
            else 0,
            key="pf_store_select",
        )
        sku_options = [ALL_SKU_LABEL] + sorted({row.sku_key for row in preview.orders})
        current_sku = st.session_state["pf_sku_key"]
        st.session_state["pf_sku_key"] = st.selectbox(
            "SKU",
            options=sku_options,
            index=sku_options.index(current_sku) if current_sku in sku_options else 0,
            key="pf_sku_select",
        )
        st.session_state["pf_period_start"] = st.date_input(
            "周期开始（含）",
            value=st.session_state["pf_period_start"],
            key="pf_period_start_input",
        )
        st.session_state["pf_period_end"] = st.date_input(
            "周期结束（含）",
            value=st.session_state["pf_period_end"],
            key="pf_period_end_input",
        )
        currency_options = ["USD", "CNY"]
        st.session_state["pf_currency"] = st.selectbox(
            "目标币种",
            options=currency_options,
            index=currency_options.index(st.session_state["pf_currency"])
            if st.session_state["pf_currency"] in currency_options
            else 0,
            key="pf_currency_select",
        )
        if st.session_state["pf_dataset"] == "missing":
            st.session_state["pf_restore_missing"] = st.checkbox(
                "补齐缺失的商品成本与汇率来源",
                value=st.session_state["pf_restore_missing"],
                key="pf_restore_checkbox",
            )
        else:
            st.session_state["pf_restore_missing"] = False
        st.caption("课堂复算：选择 SKU `store-A_T恤_白_M` 可看到净销售 850、贡献利润 300、贡献率 35.29%。")
        st.caption("两 SKU 合计请对照下方课堂合计卡，禁止平均利润率。")

    sku_key = None if st.session_state["pf_sku_key"] == ALL_SKU_LABEL else st.session_state["pf_sku_key"]
    query = DashboardQuery(
        dataset_id=st.session_state["pf_dataset"],
        store_id=st.session_state["pf_store_id"],
        sku_key=sku_key,
        period_start=st.session_state["pf_period_start"],
        period_end=st.session_state["pf_period_end"],
        currency=st.session_state["pf_currency"],
        restore_missing=bool(st.session_state["pf_restore_missing"]),
        refund_delta=to_decimal(st.session_state["pf_sens_refund"]),
        ad_delta=to_decimal(st.session_state["pf_sens_ads"]),
        cogs_delta=to_decimal(st.session_state["pf_sens_cogs"]),
    )
    result = service.analyze(query)
    bridge = result.bridge
    stopped = bridge.status == ResultStatus.STOP

    st.caption(
        f"数据来源 `{result.source}` ｜ 模拟数据 `{str(result.is_mock).lower()}` ｜ "
        f"观察日 {result.as_of.isoformat()} ｜ 周期 {result.period.label()} ｜ 状态 {result.status.value}"
    )

    if stopped or result.missing_items:
        st.warning("缺失数据阻断：受影响指标显示待核实，不补零，不把部分合计当作完整结果。其他可核对明细仍可查看。")
        for item in result.missing_items:
            st.write(f"- `{item.reason_code}` {item.message}")

    cols = st.columns(4)
    cards = [
        ("订单额", format_amount(bridge.order_amount), "标价销售，未扣费用", bridge.order_amount is None),
        ("净实收", format_amount(bridge.net_receipts, missing_label="待核实"), "收款 − 已退款", bridge.net_receipts is None),
        (
            "贡献利润",
            format_amount(bridge.contribution_profit, missing_label="待核实"),
            f"贡献率 {format_rate_percent(bridge.contribution_rate)}",
            bridge.contribution_profit is None,
        ),
        (
            "平台结算",
            format_amount(bridge.settlement_amount, missing_label="缺失 / 待核实"),
            "实际入账明细独立核算",
            bridge.settlement_amount is None,
        ),
    ]
    for col, (label, value, hint, is_stopped) in zip(cols, cards):
        col.markdown(_metric_card(label, value, hint, stopped=is_stopped), unsafe_allow_html=True)

    st.subheader("扣费范围对照表")
    st.dataframe(
        [
            {
                "口径": row.metric_name,
                "折扣": row.discount,
                "退款": row.refund,
                "商品成本": row.cogs,
                "平台费": row.platform_fee,
                "履约费": row.fulfillment_fee,
                "广告费": row.ad_fee,
                "平台结算": row.settlement,
                "说明": row.note,
            }
            for row in result.deduction_scope
        ],
        hide_index=True,
        use_container_width=True,
    )

    left, right = st.columns((1.3, 1))
    with left:
        st.subheader("利润桥瀑布图")
        st.markdown(_waterfall_html(bridge), unsafe_allow_html=True)
        st.caption("净销售 = 标价销售 − 折扣 − 退款；贡献利润继续扣减商品成本、平台费、履约费与广告费。退款仅扣一次。")
    with right:
        st.subheader("各项成本费用构成")
        composition = [
            {"项目": "商品成本", "金额": format_amount(bridge.cogs, missing_label="待核实")},
            {"项目": "平台费", "金额": format_amount(bridge.platform_fee, missing_label="待核实")},
            {"项目": "履约费", "金额": format_amount(bridge.fulfillment_fee, missing_label="待核实")},
            {"项目": "广告费", "金额": format_amount(bridge.ad_fee, missing_label="待核实")},
        ]
        st.dataframe(composition, hide_index=True, use_container_width=True)
        chart_rows = []
        for label, amount in (
            ("商品成本", bridge.cogs),
            ("平台费", bridge.platform_fee),
            ("履约费", bridge.fulfillment_fee),
            ("广告费", bridge.ad_fee),
        ):
            if amount is not None:
                chart_rows.append({"项目": label, "金额": str(amount)})
        if chart_rows:
            st.caption("构成金额以十进制字符串展示，计算过程不使用 float。")

    st.subheader("SKU 利润排行榜")
    st.dataframe(
        [
            {
                "SKU": row.sku_key,
                "净销售": format_amount(row.net_sales, missing_label="待核实"),
                "贡献利润": format_amount(row.contribution_profit, missing_label="待核实"),
                "贡献率": format_rate_percent(row.contribution_rate),
                "状态": row.status.value,
                "source": row.source,
                "is_mock": row.is_mock,
            }
            for row in result.sku_rows
        ],
        hide_index=True,
        use_container_width=True,
    )
    classroom = classroom_sample_bridge()
    two_sku = aggregate_sku_profits(classroom_two_sku_rows())
    c1, c2, c3 = st.columns(3)
    c1.metric("课堂净销售", format_amount(classroom.net_sales))
    c2.metric("课堂贡献利润", format_amount(classroom.contribution_profit))
    c3.metric("课堂贡献率", format_rate_percent(classroom.contribution_rate))
    st.info(
        f"两 SKU 合计：净销售 {format_amount(two_sku.net_sales)}，贡献利润 {format_amount(two_sku.contribution_profit)}，"
        f"贡献率 {format_rate_percent(two_sku.contribution_rate)}（先合计再相除，不是 50%）。"
    )

    st.subheader("未归属 SKU 结算（待核实）")
    if result.unattributed_settlements:
        st.warning("以下结算明细缺少 SKU 归属，已隔离到待核实桶，不会计入任何具体 SKU。")
        st.dataframe(
            [
                {
                    "记录ID": item.record_id,
                    "订单号": item.order_id or "",
                    "方向": item.side,
                    "金额": format_amount(item.amount, missing_label="缺失 / 待核实"),
                    "币种": item.currency or "",
                    "交易类型": item.transaction_type or "",
                    "结算周期": item.settlement_period or "",
                    "状态": "pending_verification",
                    "source": item.source,
                    "is_mock": item.is_mock,
                }
                for item in result.unattributed_settlements
            ],
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.caption("当前没有未归属 SKU 的结算明细。")

    st.subheader("平台结算差异明细表")
    st.caption("匹配键：订单号 + 交易类型 + 原币 + 结算周期。先按 record_id 防重。差额 = 实际金额 − 预期金额。卖家视角入账为正、扣款为负。")
    diff_rows = []
    for item in result.diffs:
        diff_rows.append(
            {
                "差异ID": item.diff_id,
                "订单号": item.order_id or "",
                "原记录ID": ",".join(item.expected_record_ids + item.actual_record_ids),
                "交易类型": item.transaction_type or "",
                "预期金额": format_amount(item.expected_amount, missing_label="缺失 / 待核实"),
                "实际金额": format_amount(item.actual_amount, missing_label="缺失 / 待核实"),
                "差额": format_amount(item.difference, missing_label="缺失 / 待核实"),
                "币种": item.currency or "",
                "结算周期": item.settlement_period or "",
                "费率版本": item.fee_rate_version or "缺失",
                "识别状态": item.match_status.value,
                "待核实原因": item.pending_reason,
                "下一步建议": item.next_action,
            }
        )
    st.dataframe(diff_rows, hide_index=True, use_container_width=True)
    st.download_button(
        "导出差异 CSV",
        data=_csv_bytes(result.diffs),
        file_name="profit_reconciliation_differences.csv",
        mime="text/csv",
        key="pf_csv_download",
    )

    diff_ids = [item.diff_id for item in result.diffs]
    if diff_ids:
        default_diff = st.session_state["pf_selected_diff"]
        if default_diff not in diff_ids:
            preferred = next(
                (item.diff_id for item in result.diffs if item.order_id == "ORD-FEE-DIFF"),
                diff_ids[0],
            )
            default_diff = preferred
        selected = st.selectbox(
            "选择差异并下钻证据",
            options=diff_ids,
            index=diff_ids.index(default_diff),
            key="pf_diff_select",
        )
        st.session_state["pf_selected_diff"] = selected
        chosen = next(item for item in result.diffs if item.diff_id == selected)
        st.subheader("异常原因证据下钻面板")
        st.write(f"订单号：`{chosen.order_id}`")
        st.write(f"原记录 ID：预期 {list(chosen.expected_record_ids)} ｜ 实际 {list(chosen.actual_record_ids)}")
        st.write(f"交易类型：{chosen.transaction_type} ｜ 币种：{chosen.currency} ｜ 结算周期：{chosen.settlement_period}")
        st.write(
            f"预期金额：{format_amount(chosen.expected_amount, missing_label='缺失 / 待核实')} ｜ "
            f"实际金额：{format_amount(chosen.actual_amount, missing_label='缺失 / 待核实')} ｜ "
            f"差额：{format_amount(chosen.difference, missing_label='缺失 / 待核实')}"
        )
        st.write(f"费率版本：{chosen.fee_rate_version or '缺失'}")
        st.write(f"证据来源：{chosen.evidence_source} ｜ source={chosen.source} ｜ is_mock={chosen.is_mock}")
        st.write(f"识别状态：{chosen.match_status.value} ｜ 交换状态：{chosen.status.value}")
        st.write(f"待核实原因：{chosen.pending_reason}")
        st.write(f"下一步建议：{chosen.next_action}")
        if chosen.reason_code == "missing_fee_rate_version":
            st.warning("缺少适用费率版本，只标记差异并提示待核实，不能认定平台多收费。")
        if chosen.match_status == MatchStatus.MATCHED:
            st.success("该匹配键金额一致。")

    st.subheader("原币明细（换算阻断时仍可查看）")
    st.dataframe(list(result.original_currency_rows), hide_index=True, use_container_width=True)
    if result.fx_results:
        st.dataframe(
            [
                {
                    "原金额": format_amount(item.original_amount, missing_label="待核实"),
                    "原币": item.original_currency,
                    "目标币": item.target_currency,
                    "换算结果": format_amount(item.converted_amount, missing_label="待核实"),
                    "汇率": None if item.fx_rate is None else str(item.fx_rate),
                    "方向": item.fx_direction,
                    "来源": item.fx_source,
                    "日期": None if item.fx_date is None else item.fx_date.isoformat(),
                    "状态": item.status.value,
                    "说明": item.message,
                }
                for item in result.fx_results
            ],
            hide_index=True,
            use_container_width=True,
        )

    st.subheader("退款成本回转")
    if result.reversals:
        st.dataframe(
            [
                {
                    "退款记录": item.refund_record_id,
                    "订单号": item.order_id,
                    "SKU": item.sku_key,
                    "处置": item.disposition.value,
                    "回转成本": format_amount(item.reversed_cogs, missing_label="待核实"),
                    "状态": item.status.value,
                    "说明": item.message,
                }
                for item in result.reversals
            ],
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.caption("当前筛选下没有退款记录。")

    st.subheader("敏感性分析")
    s1, s2, s3 = st.columns(3)
    st.session_state["pf_sens_refund"] = s1.text_input("退款增加额", value=st.session_state["pf_sens_refund"], key="pf_sens_refund_input")
    st.session_state["pf_sens_ads"] = s2.text_input("广告费增加额", value=st.session_state["pf_sens_ads"], key="pf_sens_ads_input")
    st.session_state["pf_sens_cogs"] = s3.text_input("商品成本增加额", value=st.session_state["pf_sens_cogs"], key="pf_sens_cogs_input")
    # 输入变更后按当前基准重算，保持单因素变动。
    query = DashboardQuery(
        dataset_id=query.dataset_id,
        store_id=query.store_id,
        sku_key=query.sku_key,
        period_start=query.period_start,
        period_end=query.period_end,
        currency=query.currency,
        restore_missing=query.restore_missing,
        refund_delta=to_decimal(st.session_state["pf_sens_refund"]),
        ad_delta=to_decimal(st.session_state["pf_sens_ads"]),
        cogs_delta=to_decimal(st.session_state["pf_sens_cogs"]),
    )
    result = service.analyze(query)
    st.dataframe(
        [
            {
                "因素": item.factor_label,
                "变动": format_amount(item.delta),
                "基准利润": format_amount(item.base_profit, missing_label="待核实"),
                "变动后利润": format_amount(item.resulting_profit, missing_label="待核实"),
                "责任方向": item.responsible_action,
                "经营建议": item.advice,
                "状态": item.status.value,
            }
            for item in result.sensitivity
        ],
        hide_index=True,
        use_container_width=True,
    )

    st.subheader("证据化说明")
    st.write(result.explanation)
    st.caption("本页只做管理分析。财务确认后才形成业务结论。禁止真实付款、退款或自动发起争议。")


def main() -> None:
    st.set_page_config(
        page_title="利润与对账看板",
        page_icon="💹",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    render()


if __name__ == "__main__":
    main()
