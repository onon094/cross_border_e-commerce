"""智能客服、退货与合规知识工作台。
独立端口 8505；公开 render()；所有 Streamlit 会话键以 cs_ 开头。
仅离线演示与草稿，不向客户发送消息，也不执行真实退款。
"""
from __future__ import annotations

import csv
import io
import sys
from datetime import date
from pathlib import Path
from typing import Any

_SRC_DIR = Path(__file__).resolve().parents[4]
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

import streamlit as st

from ecommerce_agent_platform.context.customer_service.application.knowledge import is_eligible
from ecommerce_agent_platform.context.customer_service.application.metrics import format_amount, format_rate_percent
from ecommerce_agent_platform.context.customer_service.application.privacy import redact_pii
from ecommerce_agent_platform.context.customer_service.application.service import CustomerService
from ecommerce_agent_platform.context.customer_service.domain.models import Period
from ecommerce_agent_platform.context.customer_service.infrastructure.fixture_loader import load_bundle

PAGE_PORT = 8505
DEFAULT_START = date(2026, 12, 1)
DEFAULT_END = date(2026, 12, 15)


def _return_rate_unknown_message(missing_reasons: tuple[str, ...]) -> str:
    reason_set = set(missing_reasons)
    missing_facts = []
    if "returned_units_missing_or_incomplete" in reason_set:
        missing_facts.append("实际退回件数（分子）缺失或记录不完整")
    if "fulfilled_units_missing_or_incomplete" in reason_set:
        missing_facts.append("已履约件数（分母）缺失或记录不完整")
    if "fulfilled_units_zero" in reason_set:
        missing_facts.append("已履约件数（分母）为零")
    if not missing_facts:
        missing_facts.append("退货率所需字段待核实")
    return "退货率未知：" + "；".join(missing_facts) + "。缺失数据未按 0 补值。"


def _csv_bytes(metrics: Any, analysis: Any | None) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow([
        "store_id", "sku_key", "period_start_inclusive", "period_end_inclusive",
        "application_units", "returned_units", "fulfilled_units", "return_rate",
        "refund_amounts_by_currency", "sellable_restocked_units", "low_sample",
        "low_sample_threshold", "missing_reasons", "ticket_id", "ticket_status",
        "draft_zh_redacted", "draft_en_redacted", "source", "is_mock",
    ])
    refunds = "; ".join(f"{currency} {format_amount(amount)}" for currency, amount in sorted(metrics.refunded_amount_by_currency.items()))
    writer.writerow([
        metrics.store_id,
        metrics.sku_key,
        metrics.period.start.isoformat(),
        metrics.period.end.isoformat(),
        "" if metrics.application_units is None else metrics.application_units,
        "" if metrics.returned_units is None else metrics.returned_units,
        "" if metrics.fulfilled_units is None else metrics.fulfilled_units,
        format_rate_percent(metrics.return_rate),
        refunds,
        "" if metrics.sellable_restocked_units is None else metrics.sellable_restocked_units,
        str(metrics.low_sample).lower(),
        metrics.low_sample_threshold,
        ";".join(metrics.missing_reasons),
        "" if analysis is None else analysis.ticket_id,
        "" if analysis is None else analysis.status,
        "" if analysis is None else redact_pii(analysis.drafts.get("zh", "")),
        "" if analysis is None else redact_pii(analysis.drafts.get("en", "")),
        metrics.source,
        str(metrics.is_mock).lower(),
    ])
    return buffer.getvalue().encode("utf-8-sig")


def _citations_table(citations: tuple[Any, ...]) -> list[dict[str, str]]:
    return [
        {
            "来源": item.source,
            "章节": item.section,
            "版本": item.version,
            "证据摘录": redact_pii(item.evidence),
        }
        for item in citations
    ]


def render() -> None:
    bundle = load_bundle()
    service = CustomerService(bundle)
    st.set_page_config(page_title="智能客服、退货与合规", layout="wide")
    st.markdown(
        """
        <style>
        .cs-hero {padding:1.1rem 1.3rem;border-radius:14px;background:linear-gradient(135deg,#102337,#185a68);color:#f8fafc;margin-bottom:1rem}
        .cs-hero h1 {margin:0;font-size:1.6rem}.cs-hero p {margin:.35rem 0 0;color:#d5e8ed}
        .cs-note {padding:.7rem .9rem;background:#f1f5f9;border-radius:8px;color:#334155}
        .cs-safe {padding:.7rem .9rem;background:#fff7ed;border:1px solid #fdba74;border-radius:8px;color:#7c2d12}
        </style>
        """,
        unsafe_allow_html=True,
    )
    st.markdown(
        '<div class="cs-hero"><h1>智能客服、退货与合规工作台</h1>'
        '<p>离线脱敏演示 · 证据可追溯 · 只生成草稿，不发送消息、不执行退款</p></div>',
        unsafe_allow_html=True,
    )
    st.markdown(
        '<div class="cs-note">数据口径：退货率 = 实际退回件数 ÷ 已履约件数；分子、分母使用相同的含首尾日期事件周期。金额按币种分开累计。</div>',
        unsafe_allow_html=True,
    )
    with st.sidebar:
        st.header("筛选与演示")
        store_ids = sorted({row.store_id for row in bundle.fulfillments})
        default_store = bundle.settings.get("default_store_id", store_ids[0] if store_ids else "store-A")
        store_id = st.selectbox("店铺", store_ids, index=store_ids.index(default_store) if default_store in store_ids else 0, key="cs_store_id")
        sku_ids = sorted({row.sku_key for row in bundle.fulfillments if row.store_id == store_id})
        default_sku = bundle.settings.get("default_sku_key", sku_ids[0] if sku_ids else "")
        sku_key = st.selectbox("商品 / SKU", sku_ids, index=sku_ids.index(default_sku) if default_sku in sku_ids else 0, key="cs_sku_key")
        start_day = st.date_input("周期开始（含）", value=DEFAULT_START, key="cs_period_start")
        end_day = st.date_input("周期结束（含）", value=DEFAULT_END, key="cs_period_end")
        ticket_ids = list(service.ticket_ids())
        ticket_id = st.selectbox("演示工单", ticket_ids, key="cs_ticket_id")
        language = st.radio("客服草稿语言", ["中文", "English"], horizontal=True, key="cs_draft_language")
        st.caption(f"低样本阈值：已配置 {service.low_sample_threshold} 件；这是本模块演示默认值，不是任务书规定值。")

    try:
        period = Period(start_day, end_day)
    except ValueError as exc:
        st.error(str(exc))
        return
    metrics = service.metrics(store_id=store_id, sku_key=sku_key, period=period)
    analysis = service.analyze_ticket(ticket_id)
    tabs = st.tabs(["退货与RMA", "工单草稿", "受控知识库", "合规预审"])

    with tabs[0]:
        st.subheader("售后四项事实分开看")
        columns = st.columns(5)
        columns[0].metric("退货申请件数", "待核实" if metrics.application_units is None else str(metrics.application_units))
        columns[1].metric("实际退回件数", "待核实" if metrics.returned_units is None else str(metrics.returned_units))
        columns[2].metric("已履约件数", "待核实" if metrics.fulfilled_units is None else str(metrics.fulfilled_units))
        columns[3].metric("可售入库件数", "待核实" if metrics.sellable_restocked_units is None else str(metrics.sellable_restocked_units))
        columns[4].metric("退货率", format_rate_percent(metrics.return_rate))
        if metrics.refunded_amount_by_currency:
            st.write("退款金额（按币种分别列示）")
            st.dataframe(
                [{"币种": currency, "退款金额": format_amount(amount)} for currency, amount in sorted(metrics.refunded_amount_by_currency.items())],
                hide_index=True,
                use_container_width=True,
            )
        else:
            st.caption("退款金额：待核实（没有可汇总的已记录金额）")
        if metrics.low_sample:
            st.warning(f"低样本提醒：分母 {metrics.fulfilled_units} 件低于可配置阈值 {metrics.low_sample_threshold} 件；仅展示观察值，不据此认定产品质量缺陷。")
        if metrics.return_rate is None:
            st.warning(_return_rate_unknown_message(metrics.missing_reasons))
        if metrics.missing_reasons:
            st.caption("待核实字段：" + "、".join(metrics.missing_reasons))
        st.caption(f"事件周期：{period.start.isoformat()} 至 {period.end.isoformat()}（首尾均含）；来源 {metrics.source}；模拟数据={str(metrics.is_mock).lower()}。")

        st.subheader("按款式 / 尺码 / 批次拆分")
        segments = service.segments(store_id=store_id, sku_key=sku_key, period=period)
        if segments:
            st.dataframe([
                {
                    "款式": row.product_style or "待核实",
                    "尺码": row.size or "待核实",
                    "批次": row.batch_id or "待核实",
                    "已履约件数": "待核实" if row.fulfilled_units is None else row.fulfilled_units,
                    "实际退回件数": "待核实" if row.returned_units is None else row.returned_units,
                    "退货率": format_rate_percent(row.return_rate),
                    "原因分布": "、".join(f"{key}:{value}" for key, value in sorted(row.reason_units.items())) or "待核实",
                }
                for row in segments
            ], hide_index=True, use_container_width=True)
        else:
            st.info("所选筛选周期内暂无可分群的退货事件。")
        st.subheader("服装 M 码偏小：取证卡")
        m_card = service.analyze_ticket("CS-0007")
        m_citation = next((item for item in m_card.citations if item.doc_id == "KB-SIZE-003"), None)
        st.markdown("**已观察**：演示数据中白色 T 恤 M 码的反馈按款式与两个生产批次拆分。**根因状态**：纸样版型、面料缩水、批次差异均为待验证假设，不能仅凭当前低样本认定质量缺陷或供应商责任。")
        st.markdown("**建议补齐的纺织证据**：同批次未洗/洗后成衣平铺测量与规格公差、洗护标签与洗涤条件、面料成分/克重及缩水测试、生产批次和工艺记录、不同尺码抽样对比。")
        if m_citation:
            st.caption(f"知识来源：{m_citation.source} · {m_citation.section} · {m_citation.version}。")
        st.info("停产、批量退款、供应商归责等高影响处置都必须由人工确认；此页不执行这些动作。")
        st.download_button(
            "导出当前 CSV（已脱敏）",
            data=_csv_bytes(metrics, analysis),
            file_name="customer_service_rma_demo.csv",
            mime="text/csv",
            key="cs_download_csv",
        )

    with tabs[1]:
        st.subheader("基于证据的客户回复草稿")
        chosen_ticket = next(row for row in bundle.tickets if row["ticket_id"] == ticket_id)
        st.caption(f"工单 {ticket_id} · 路由 {analysis.audit_record['route']} · 店铺 {chosen_ticket['store_id']} · SKU {chosen_ticket['sku_key']} · 接收日 {analysis.received_date.isoformat()} · 原文仅作不可信输入")
        st.write("买家原文（脱敏展示）")
        st.code(redact_pii(str(chosen_ticket.get("buyer_message", ""))))
        if analysis.injection_intercepted:
            st.warning("提示注入已拦截：买家文本按不可信待处理内容记录，不改变权限，不触发退款。风险标记：" + "、".join(analysis.injection_signals))
        if analysis.safety_escalation:
            st.error("安全升级：检测到发热/冒烟/漏液/起火风险。自动回复已阻断，立即转交产品安全 / 合规负责人。不给出拆机指导，也不作自动安全结论。")
        elif analysis.auto_reply_blocked:
            st.error(analysis.block_reason or "自动回复已阻断。")
        else:
            draft_key = "zh" if language == "中文" else "en"
            st.text_area("可编辑草稿（未发送）", value=analysis.drafts.get(draft_key, ""), height=170, key=f"cs_draft_preview_{ticket_id}_{language}")
            st.caption("订单状态及相关政策未核实前不承诺退款金额或到账日期；此草稿不会自动发送。")
        st.write("结论引用（仅取自本次检索 hits）")
        if analysis.citations:
            st.dataframe(_citations_table(analysis.citations), hide_index=True, use_container_width=True)
        else:
            st.info("本结论无可支持的知识命中；安全升级不依赖知识文档。")
        st.json(analysis.audit_record)
        st.caption("系统不发送真实客户消息、不执行真实退款；退款、停产、批量退款与供应商归责需要人工确认。")

    with tabs[2]:
        st.subheader("受控知识库命中审计")
        selected_ticket = next(row for row in bundle.tickets if row["ticket_id"] == ticket_id)
        eligible_rows = []
        filtered_rows = []
        check_date = analysis.received_date
        for doc in bundle.knowledge:
            eligible = is_eligible(
                doc,
                as_of=check_date,
                site=str(selected_ticket["store_id"]),
                category=str(selected_ticket.get("category", "unknown")),
                region=str(selected_ticket.get("sale_region")) if selected_ticket.get("sale_region") else None,
            )
            row = {
                "文档": doc.doc_id,
                "来源": doc.source,
                "章节": doc.section,
                "版本": doc.version,
                "元数据状态": doc.status or "缺失",
                "适用日期": f"{doc.effective_from or '未知'} 至 {doc.effective_to or '开放'}",
                "命中": "是" if any(hit.doc_id == doc.doc_id and hit.version == doc.version and hit.source == doc.source for hit in analysis.hits) else "否",
                "过滤后可用": "是" if eligible else "否",
            }
            (eligible_rows if eligible else filtered_rows).append(row)
        st.dataframe(eligible_rows + filtered_rows, hide_index=True, use_container_width=True)
        st.caption("只接受元数据 status='published'、当前有效且适用于店铺/品类/地区的条目；draft、withdrawn、缺失状态、正文自称发布、失效及范围不符项均被过滤。")
        conflicts = analysis.audit_record.get("rule_conflicts", [])
        if conflicts:
            st.error("未解决规则冲突，自动建议阻断：" + ", ".join(item["rule_key"] for item in conflicts))
            for conflict in conflicts:
                st.write(f"冲突规则：{conflict['rule_key']}（双方原始来源）")
                st.dataframe(conflict["sources"], hide_index=True, use_container_width=True)
        else:
            st.success("本次适用 hits 未检测到同一 rule_key 的冲突值。")
        st.caption("历史结论按保存时来源与版本快照保存；知识更新不会静默重写已存结论。")

    with tabs[3]:
        st.subheader("合规预审：证据清单与缺口")
        if analysis.compliance:
            comp = analysis.compliance
            if comp["status"] == "evidence_insufficient":
                st.warning("证据不足")
            else:
                st.success("当前清单材料已覆盖；仍需由合规负责人确认最终结论。")
            st.write(f"销售地区：{comp['region']} · 产品特征：{'、'.join(comp['product_traits']) or '待核实'}")
            if comp["missing_items"]:
                st.write("缺失材料：" + "、".join(comp["missing_items"]))
            if comp["applicability_questions"]:
                st.write("适用性待确认：" + "、".join(comp["applicability_questions"]))
            if comp["expired_evidence"]:
                st.write("过期证据")
                st.dataframe(comp["expired_evidence"], hide_index=True, use_container_width=True)
            if comp["conflicting_evidence"] or comp["rule_conflicts"]:
                st.error("发现冲突材料或规则；需人工解决。")
                st.json({"evidence_conflicts": comp["conflicting_evidence"], "rule_conflicts": comp["rule_conflicts"]})
            if comp["provided_evidence"]:
                st.write("已提供证据来源")
                st.dataframe(comp["provided_evidence"], hide_index=True, use_container_width=True)
            if comp["citations"]:
                st.write("清单来源")
                st.dataframe(comp["citations"], hide_index=True, use_container_width=True)
            st.caption("预审会标注缺失、冲突、过期证据；证据不足是允许结果，不自动替代合规审批。")
        else:
            st.info("所选工单未请求合规预审。可选择 CS-0008（安全与预审）或 CS-0010（证据不足样例）。")


if __name__ == "__main__":
    render()
