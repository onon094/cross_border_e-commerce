"""客服与退货（客服与退货 Agent）—— 纯文字侧栏子菜单 + 6 步全宽工作台。

安全红线与数据说明：
- 本模块仅生成可审核回复草稿与售后审批单，绝不自动调用平台接口向买家发信或执行退款；
- 知识库直接读取原仓库 config/customer_service/knowledge_base.json（已拦截草稿/撤回/过期/伪发布注入）；
- 教学 ERP 当前无完整工单/买家消息接口；sales-returns 仅支持无筛选抽样（无同窗订单分母），筛选契约实时探测不写死；
  工单队列、退货统计与买家情绪分析均明确标注「演示样例」承接，绝不伪造真实客服数据。
"""

from __future__ import annotations

import math
import time
from datetime import datetime

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from agent_ui import render_agent_panel
from adapters.cs_adapter import load_cs_knowledge_base, probe_erp_sales_returns
from ui_components import (
    badge_html,
    render_conclusion_banner,
    render_html,
    render_kpi_grid,
    render_page_header,
    render_section_header,
    render_source_strip,
    render_state_card,
)
from workbench_core import (
    review_workbench_approval,
    submit_workbench_approval,
    sync_pending_approvals,
)

CS_STAGES: list[tuple[str, str]] = [
    ("tickets", "工单队列与优先级"),
    ("returns", "退货与退款分析"),
    ("sentiment", "买家情绪与差评预警"),
    ("draft", "回复草稿与话术建议"),
    ("approvals", "补偿与售后审批"),
    ("knowledge", "知识库与政策边界"),
]
CS_STAGE_LABEL = {k: v for k, v in CS_STAGES}

APPROVER_ROLES = {"财务", "审批主管", "管理员"}
SUBMITTER_ROLES = {"计划员", "采购员", "财务", "管理员"}
PROBE_TTL = 600

SCENARIO_META = {
    "standard": {"title": "标准处理：常规退换货", "desc": "常规退换货与咨询工单，无重大安全隐患。"},
    "high_risk": {"title": "高危预警：漏水索赔 / 差评威胁", "desc": "出现多起漏水/漏电担忧及 A-to-z 索赔与 1 星威胁。"},
    "policy_deny": {"title": "政策拒赔：超期无理由退货", "desc": "订单超 30 天退货窗且无质量故障，需按政策礼貌拒赔。"},
    "missing": {"title": "异常降级：工单数据缺失", "desc": "客服工单接口中断，标「待核实」，不编造工单。"},
}

TONE_OPTIONS = ["标准礼貌", "强安抚", "严格按政策拒赔"]


def _fmt(val: object, fallback: str = "待核实") -> str:
    if val is None:
        return fallback
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return fallback
    text = str(val).strip()
    if not text or text.lower() in {"none", "nan"}:
        return fallback
    return text


def _scroll_hint() -> None:
    render_html('<div style="font-size:0.74rem;color:#64748B;margin:0.1rem 0 0.35rem 0;">提示：宽表格支持左右滑动/拖动查看全部列</div>')


def _sync_all_pending() -> None:
    sync_pending_approvals(st.session_state)


def _find_pending_cs_approval(title: str) -> dict | None:
    return next(
        (r for r in st.session_state.get("cs_approvals", []) if r["status"] == "待审批" and r["title"] == title),
        None,
    )


def _submit_cs_approval(title: str, action_type: str, amount_txt: str, role: str) -> None:
    disp_action = f"{action_type}（备选关怀，非政策义务）" if "拒赔" in title or "关怀" in action_type else action_type
    submit_workbench_approval(
        st.session_state,
        source_module="cs",
        order_prefix="CS-RMA",
        title=title,
        role=role,
        idempotency_key=f"cs:{title}:{action_type}:{amount_txt}",
        risk_level="high" if "高危" in title or "安全" in action_type else "medium",
        amount_display=amount_txt,
        extra_fields={
            "action_type": disp_action,
            "data_source_tag": "混合数据" if ("教学" in str(st.session_state.get("data_mode", "")) or "在线" in str(st.session_state.get("data_mode", ""))) else "本地演示样例",
            "data_source": "本地演示样例（非教学 ERP 真实退货）",
            "data_mode": "模拟审批（本地会话）",
            "target_ref": f"{title} / {amount_txt}",
            "submit_reason": f"售后方案「{disp_action}」涉及金额 {amount_txt}，须人工审批",
            "basis_summary": "工单与退货为本地演示样例；政策边界已通过 knowledge_base.json 校验（严禁自动发信/退款）",
            "evidence_refs": [f"CS_DEMO:{title}", "KB:knowledge_base.json"],
            "advice_summary": "规则建议（未调用模型）：先核实订单与政策资格，严禁诱导删评或未核实承诺赔付。",
            "calc_basis": {"action_type": disp_action, "amount": amount_txt, "note": "演示工单，非真实客诉"},
            "raw_snapshot": {"title": title, "action_type": disp_action, "amount": amount_txt},
            "amount": amount_txt,
        },
    )


def _review_cs_approval(order_id: str, new_status: str, reviewer: str) -> None:
    act = "approve" if new_status == "已通过" else "reject"
    review_workbench_approval(
        st.session_state,
        source_module="cs",
        order_id=order_id,
        action=act,
        reviewer_role=reviewer,
    )


def _go_draft(ticket_id: str) -> None:
    st.session_state["cs_selected_ticket_id"] = ticket_id
    st.session_state["cs_selected_section"] = "draft"


def _build_mock_data(scenario: str) -> dict:
    if scenario == "missing":
        return {
            "missing": True,
            "tickets": [],
            "returns": [],
            "reason_dist": [],
            "pending_cnt": None,
            "return_rate": None,
            "refund_total": None,
            "high_risk_cnt": None,
            "actions": [],
        }

    if scenario == "high_risk":
        tickets = [
            {
                "id": "TK-1228-01",
                "sku_order": "PF-24L-WHT / 114-8829103-01",
                "site": "US 美国站",
                "type": "质量故障（漏水/隐患）",
                "risk": "紧急",
                "sla": "剩 1.5 小时",
                "status": "待处理",
                "buyer_msg": "Water is leaking right next to the power cord! This is a serious safety hazard. If you don't refund immediately I'm filing an A-to-z claim and leaving a 1-star review with photos.",
                "summary": "买家反馈电源线附近漏水，担忧安全隐患，明确威胁发起 A-to-z 索赔并留 1 星差评。",
                "signal": "安全/漏电隐患 + A-to-z 索赔 + 威胁留 1 星",
                "stop_loss": "立即建议停用通电并优先提交人工主管审核全额退款/召回排查，严禁诱导删评。",
            },
            {
                "id": "TK-1228-02",
                "sku_order": "PF-24L-WHT / 114-7752011-08",
                "site": "US 美国站",
                "type": "质量故障（密封圈漏水）",
                "risk": "偏高",
                "sla": "剩 4 小时",
                "status": "待处理",
                "buyer_msg": "The fountain leaks from the bottom seal after 3 days of use. My wooden floor got wet. Please help.",
                "summary": "使用 3 天后底座密封圈渗水浸湿木地板，请求售后方案。",
                "signal": "同批次漏水反馈（重复故障）",
                "stop_loss": "回传供应链核查密封圈批次，经主管审批后提供补发/仅退款备选方案。",
            },
            {
                "id": "TK-1228-03",
                "sku_order": "PF-FLT-08 / 114-6620194-03",
                "site": "US 美国站",
                "type": "未收到货",
                "risk": "偏高",
                "sla": "剩 6 小时",
                "status": "跟进中",
                "buyer_msg": "Tracking says delivered 4 days ago but nothing at my door. I will escalate to Amazon support if unresolved today.",
                "summary": "物流显示妥投 4 天但未收到包裹，要求今日内升级平台介入。",
                "signal": "要求平台介入",
                "stop_loss": "核对妥投照片与承运商轨迹，确认丢件后再提审补发或退款。",
            },
            {
                "id": "TK-1228-04",
                "sku_order": "PF-32L-SS / 114-5102933-11",
                "site": "US 美国站",
                "type": "买家拍错/尺码不合",
                "risk": "普通",
                "sla": "剩 18 小时",
                "status": "待处理",
                "buyer_msg": "Oops, I ordered the 3.2L stainless model instead of the 2.4L one. Can I exchange it?",
                "summary": "买家误拍大容量款，询问是否支持换货。",
                "signal": "常规退换咨询",
                "stop_loss": "引导走平台标准退换货流程。",
            },
        ]
        returns = [
            {"SKU": "PF-24L-WHT", "退货原因": "质量故障（漏水）", "退货数": 46, "退货率": 7.8, "退款金额(USD)": 1379.54, "是否可二次销售": "否（待质检）"},
            {"SKU": "PF-32L-SS", "退货原因": "物流破损", "退货数": 14, "退货率": 3.2, "退款金额(USD)": 503.86, "是否可二次销售": "否（报废）"},
            {"SKU": "PF-FLT-08", "退货原因": "与描述不符", "退货数": 22, "退货率": 5.4, "退款金额(USD)": 329.78, "是否可二次销售": "待检"},
            {"SKU": "PF-PMP-01", "退货原因": "未收到货", "退货数": 6, "退货率": 2.1, "退款金额(USD)": 101.94, "是否可二次销售": "—"},
            {"SKU": "PF-24L-WHT", "退货原因": "买家拍错", "退货数": 11, "退货率": 1.9, "退款金额(USD)": 329.89, "是否可二次销售": "是（可重售）"},
        ]
        actions = [
            {"动作": "大额退款/安全隐患先行止损", "关联工单": "TK-1228-01", "预估金额": "$29.99", "风险": "高", "说明": "涉及漏水靠近电源线，需主管审批后处理。"},
            {"动作": "仅退款不退货（免寄回）", "关联工单": "TK-1228-02", "预估金额": "$29.99", "风险": "中", "说明": "退回运费高于残值，且疑为批次密封不良。"},
            {"动作": "补发配件（滤芯替换包）", "关联工单": "TK-1228-03", "预估金额": "$14.99", "风险": "中", "说明": "需先完成承运商丢件核实。"},
        ]
    elif scenario == "policy_deny":
        tickets = [
            {
                "id": "TK-1228-11",
                "sku_order": "PF-32L-SS / 114-3190221-05",
                "site": "US 美国站",
                "type": "超期无理由退货",
                "risk": "偏高",
                "sla": "剩 5 小时",
                "status": "待处理",
                "buyer_msg": "I bought this fountain 62 days ago and my cat simply doesn't like it. I demand a full refund now.",
                "summary": "购买已 62 天（超过 30 天标准退货窗），无质量故障，仅因宠物不适应要求全额退款。",
                "signal": "超期强硬要求全退",
                "stop_loss": "严格依据已发布退货政策礼貌拒绝超期全额退款，禁止承诺破例退款金额。",
            },
            {
                "id": "TK-1228-12",
                "sku_order": "PF-24L-WHT / 114-2081140-09",
                "site": "US 美国站",
                "type": "买家拍错",
                "risk": "普通",
                "sla": "剩 16 小时",
                "status": "待处理",
                "buyer_msg": "Ordered wrong color, unopened box within 12 days.",
                "summary": "12 天内未拆封拍错颜色，符合标准退换货窗口。",
                "signal": "常规退换咨询",
                "stop_loss": "引导提交平台退货申请。",
            },
        ]
        returns = [
            {"SKU": "PF-32L-SS", "退货原因": "买家拍错/无理由", "退货数": 12, "退货率": 2.9, "退款金额(USD)": 431.88, "是否可二次销售": "是（可重售）"},
            {"SKU": "PF-24L-WHT", "退货原因": "质量故障", "退货数": 8, "退货率": 1.6, "退款金额(USD)": 239.92, "是否可二次销售": "待检"},
            {"SKU": "PF-FLT-08", "退货原因": "未收到货", "退货数": 4, "退货率": 1.1, "退款金额(USD)": 59.96, "是否可二次销售": "—"},
        ]
        actions = [
            {"动作": "部分补偿券（仅留作关怀备选）", "关联工单": "TK-1228-11", "预估金额": "$5.00", "风险": "低", "说明": "若主管特批维系客户可发放，不与删评挂钩。"},
        ]
    else:
        tickets = [
            {
                "id": "TK-1228-21",
                "sku_order": "PF-24L-WHT / 114-9012231-02",
                "site": "US 美国站",
                "type": "物流破损",
                "risk": "偏高",
                "sla": "剩 4 小时",
                "status": "待处理",
                "buyer_msg": "The lid cracked during shipping. Otherwise the pump works fine. Could you send a replacement lid?",
                "summary": "运输途中顶盖开裂但水泵正常，买家希望补发顶盖配件。",
                "signal": "配件补发诉求",
                "stop_loss": "核实照片后提审补发配件，降低整机退货损耗。",
            },
            {
                "id": "TK-1228-22",
                "sku_order": "PF-FLT-08 / 114-8812031-07",
                "site": "US 美国站",
                "type": "与描述不符",
                "risk": "普通",
                "sla": "剩 12 小时",
                "status": "跟进中",
                "buyer_msg": "Does this filter pack fit the 3.2L stainless steel model?",
                "summary": "买家询问滤芯替换装是否兼容 3.2L 不锈钢款。",
                "signal": "常规售前/售后咨询",
                "stop_loss": "按已批准规格回复兼容性，不推断未核实型号。",
            },
            {
                "id": "TK-1228-23",
                "sku_order": "PF-24L-WHT / 114-7731902-14",
                "site": "US 美国站",
                "type": "买家拍错",
                "risk": "普通",
                "sla": "剩 20 小时",
                "status": "已初复",
                "buyer_msg": "I want to return one unopened unit, ordered 10 days ago.",
                "summary": "10 天内未拆封申请退货。",
                "signal": "常规退换咨询",
                "stop_loss": "引导平台标准退货。",
            },
        ]
        returns = [
            {"SKU": "PF-24L-WHT", "退货原因": "质量故障", "退货数": 16, "退货率": 2.8, "退款金额(USD)": 479.84, "是否可二次销售": "待检"},
            {"SKU": "PF-32L-SS", "退货原因": "物流破损", "退货数": 9, "退货率": 2.1, "退款金额(USD)": 323.91, "是否可二次销售": "否（报废）"},
            {"SKU": "PF-FLT-08", "退货原因": "买家拍错", "退货数": 14, "退货率": 3.2, "退款金额(USD)": 209.86, "是否可二次销售": "是（可重售）"},
            {"SKU": "PF-PMP-01", "退货原因": "与描述不符", "退货数": 5, "退货率": 1.8, "退款金额(USD)": 84.95, "是否可二次销售": "是（可重售）"},
            {"SKU": "PF-24L-WHT", "退货原因": "未收到货", "退货数": 4, "退货率": 0.7, "退款金额(USD)": 119.96, "是否可二次销售": "—"},
        ]
        actions = [
            {"动作": "补发配件（饮水机顶盖）", "关联工单": "TK-1228-21", "预估金额": "$6.50", "风险": "低", "说明": "比整机退货节省约 $23 损耗，待人工审批。"},
        ]

    reason_totals: dict[str, int] = {}
    for r in returns:
        k = r["退货原因"].split("（")[0]
        reason_totals[k] = reason_totals.get(k, 0) + int(r["退货数"])
    reason_dist = sorted([{"原因": k, "数量": v} for k, v in reason_totals.items()], key=lambda x: -x["数量"])
    refund_total = round(sum(float(r["退款金额(USD)"]) for r in returns), 2)
    avg_rate = round(sum(float(r["退货率"]) for r in returns) / max(1, len(returns)), 2)
    hi_cnt = sum(1 for t in tickets if t["risk"] == "紧急" or ("A-to-z" in t["signal"] or "1 星" in t["signal"]))
    pending_cnt = sum(1 for t in tickets if t["status"] != "已完成")
    return {
        "missing": False,
        "tickets": tickets,
        "returns": returns,
        "reason_dist": reason_dist,
        "pending_cnt": pending_cnt,
        "return_rate": avg_rate,
        "refund_total": refund_total,
        "high_risk_cnt": hi_cnt,
        "actions": actions,
    }


def _generate_reply_draft(ticket: dict, tone: str) -> tuple[str, str]:
    tid = ticket["id"]
    if tone == "强安抚":
        en = (
            f"Dear Customer,\n\n"
            f"Thank you for reaching out about ticket {tid}. We are truly sorry for the inconvenience and take your feedback very seriously. "
            f"First, please stop using the unit if there is any water near power components. "
            f"Our specialist is reviewing your order details right now and will provide a verified resolution once policy eligibility is confirmed. "
            f"No review change or external contact is ever requested.\n\nBest regards,\nCustomer Support Team"
        )
        zh = "强安抚语气：诚挚致歉并提醒安全停用；说明专员正在核实订单与适用政策，**未核实前不提前承诺具体退款金额或到账时间**，严守不诱导删评/不引流站外底线。"
    elif tone == "严格按政策拒赔":
        en = (
            f"Dear Customer,\n\n"
            f"Thank you for contacting us regarding {tid}. After checking the order timeline, the request falls outside our standard 30-day return window for non-defective items. "
            f"In accordance with the published return policy, we are unable to approve a full refund for this order. "
            f"If you believe there is a functional defect, please share photos or video so we can verify under warranty review.\n\nBest regards,\nCustomer Support Team"
        )
        zh = "严格政策语气：礼貌告知已超出 30 天标准无理由退货窗，依据已发布政策无法全额退款；若买家补充质量故障证据，可转入质保核验（避免生硬冲突）。"
    else:
        en = (
            f"Dear Customer,\n\n"
            f"Thank you for contacting us about ticket {tid}. We have received your message and logged the issue for review. "
            f"Could you please share a brief photo or confirm the usage condition so we can verify the exact order policy and provide next steps promptly?\n\n"
            f"Best regards,\nCustomer Support Team"
        )
        zh = "标准礼貌语气：确认收到并登记工单，引导补充照片/使用条件以核验订单与政策；**不承诺未经核实的退款或赔付**。"
    return en, zh


def _build_md_report(title: str, data: dict, erp_probe: dict | None = None) -> str:
    rate_md = "待核实" if data["return_rate"] is None else f"{data['return_rate']:.2f}%"
    ref_md = "待核实" if data["refund_total"] is None else f"${data['refund_total']:,.2f}"
    lines = [
        f"# 客服与退货分析报告：{title}",
        "",
        f"- 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "- 安全声明：本模块仅生成可审核回复草稿与本地审批单，不自动发送买家消息或执行退款。",
    ]
    if erp_probe is not None:
        lines += [
            "",
            "## 零、教学 ERP sales-returns 实时探活状态（只读）",
            f"- 探测结果：{erp_probe.get('message', '待核实')}（{erp_probe.get('checked_at', '—')}）",
            f"- 筛选契约：{erp_probe.get('filter_probe_message', '未执行')}",
            f"- 真实近 30 天退货率：待核实（{erp_probe.get('return_rate_reason', '缺同窗订单分母')}）",
        ]
    lines += [
        "",
        "## 一、核心指标（本地演示样例，非 ERP 真实退货）",
        f"- 待处理工单数：{_fmt(data['pending_cnt'])}",
        f"- 近 30 天平均退货率（演示样例）：{rate_md}",
        f"- 退款总金额：{ref_md}",
        f"- 高风险升级/A-to-z 预警数：{_fmt(data['high_risk_cnt'])}",
        "",
        "## 二、退货明细（本地演示样例）",
        "",
        "| SKU | 退货原因 | 退货数 | 退货率 | 退款金额(USD) | 是否可二次销售 |",
        "|---|---|---:|---:|---:|---|",
    ]
    if data["returns"]:
        for r in data["returns"]:
            lines.append(f"| {r['SKU']} | {r['退货原因']} | {r['退货数']} | {r['退货率']:.1f}% | {r['退款金额(USD)']:.2f} | {r['是否可二次销售']} |")
    else:
        lines.append("| — | 工单/退货数据缺失 | 待核实 | 待核实 | 待核实 | 待核实 |")
    return "\n".join(lines) + "\n"


def render_cs() -> None:
    st.session_state.setdefault("cs_scenario", "standard")
    st.session_state.setdefault("cs_selected_section", "summary")
    st.session_state.setdefault("cs_selected_ticket_id", None)
    st.session_state.setdefault("cs_approvals", [])

    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    is_erp = "教学" in mode or "在线" in mode or "真实" in mode
    role = st.session_state.get("user_role", "计划员")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    render_page_header(
        "客服与退货",
        "围绕「工单优先级 → 退货分析 → 高危预警 → 回复草稿 → 售后审批 → 政策知识库」管控售后风险，绝不自动发信或退款。",
        badges=[("教学 ERP 探活 + 知识库 + 演示样例" if is_erp else "本地样例（推荐）", "warning" if is_erp else "info"), (f"当前角色：{role}", "neutral")],
    )
    from linked_store import module_panel
    module_panel("cs")

    erp_probe = None
    if is_erp:
        now_ts = time.time()
        cached_p = st.session_state.get("cs_erp_probe")
        force_p = bool(st.session_state.get("cs_erp_probe_force", False))
        if not force_p and cached_p and now_ts < cached_p.get("expires_at", 0):
            erp_probe = cached_p["data"]
        else:
            erp_probe = probe_erp_sales_returns(timeout_seconds=8.0)
            st.session_state["cs_erp_probe"] = {"data": erp_probe, "expires_at": now_ts + PROBE_TTL}
            st.session_state["cs_erp_probe_force"] = False
        st_var = "success" if erp_probe["ok"] else "warning"
        pl, pr_btn = st.columns([4.4, 1.1])
        with pl:
            flt_msg = erp_probe.get("filter_probe_message") or "未执行筛选探测"
            rate_chip = badge_html("真实近 30 天退货率：待核实", "warning")
            render_html(
                f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;padding:0.15rem 0 0.4rem 0;">'
                f'{badge_html("sales-returns 探活：" + ("样本可达" if erp_probe["ok"] else "暂不可用"), st_var)}'
                f'{rate_chip}'
                f'{badge_html("无客服工单/消息 API", "neutral")}'
                f'<span style="font-size:0.75rem;color:#64748B;">{erp_probe["message"]} ｜ 筛选契约：{flt_msg} · {erp_probe["checked_at"]}</span></div>'
            )
        if pr_btn.button("刷新探活", key="cs_erp_probe_refresh", use_container_width=True):
            st.session_state["cs_erp_probe_force"] = True
            st.rerun()

    kb_bundle = load_cs_knowledge_base()

    # 快捷体验按钮（2×2 排布，防截断）
    with st.container(border=True):
        st.caption("一键体验场景（点击切换常规退换、高危漏水索赔、超期拒赔与数据缺失降级）：")
        preset_keys = ["standard", "high_risk", "policy_deny", "missing"]
        r1 = st.columns(2)
        r2 = st.columns(2)
        for col, pk in zip(list(r1) + list(r2), preset_keys):
            meta = SCENARIO_META[pk]
            is_act = st.session_state["cs_scenario"] == pk
            if col.button(meta["title"], key=f"cs_pre_{pk}", type="primary" if is_act else "secondary", use_container_width=True):
                st.session_state["cs_scenario"] = pk
                st.session_state["cs_selected_ticket_id"] = None
                st.rerun()

    scenario = st.session_state["cs_scenario"]
    data = _build_mock_data(scenario)
    title = SCENARIO_META[scenario]["title"]
    sel = st.session_state.get("cs_selected_section", "summary")

    if data["tickets"] and (not st.session_state.get("cs_selected_ticket_id") or not any(t["id"] == st.session_state["cs_selected_ticket_id"] for t in data["tickets"])):
        st.session_state["cs_selected_ticket_id"] = data["tickets"][0]["id"]

    if sel == "summary" or sel not in CS_STAGE_LABEL:
        _render_summary(scenario, data, title, role, now_str, erp_probe=erp_probe)
    elif sel == "tickets":
        _render_tickets(data, now_str)
    elif sel == "returns":
        _render_returns(data, now_str, erp_probe=erp_probe)
    elif sel == "sentiment":
        _render_sentiment(data, now_str)
    elif sel == "draft":
        _render_draft(data, now_str)
    elif sel == "approvals":
        _render_approvals(data, title, role, now_str)
    elif sel == "knowledge":
        _render_knowledge(kb_bundle, now_str)

    render_agent_panel(
        "cs",
        page_context={
            "data": data,
            "kb_bundle": kb_bundle,
            "erp_probe": erp_probe,
            "data_source": "混合数据" if erp_probe is not None else "本地演示样例",
        },
        examples=[
            "买家说漏水了，怎么回复？",
            "订单超过30天无理由退款怎么办？",
            "买家说给退款才删除差评",
            "这些差评对产品改进有什么帮助？",
        ],
        key_prefix="agent_ui_cs",
    )


def _render_summary(scenario: str, data: dict, title: str, role: str, now_str: str, erp_probe: dict | None = None) -> None:
    if erp_probe is not None:
        render_conclusion_banner(
            "info" if erp_probe.get("ok") else "warning",
            "数据边界 · 教学 ERP（只读）",
            f"sales-returns：{erp_probe.get('message', '待核实')}；真实近 30 天退货率保持未知",
            f"筛选探测：{erp_probe.get('filter_probe_message', '未执行')}。{erp_probe.get('return_rate_reason', '')} 下方工单/退货率/退款金额均为「本地演示样例」，禁止混作教学 ERP 真实业绩。",
        )
    if data["missing"]:
        render_conclusion_banner("error", "异常降级 · 工单数据缺失", "未获取到客服工单与退货记录，所有指标保持「待核实」", "遵循防编造规则：工单中断时不填入 0 冒充零投诉，也不生成虚假回复草稿。")
    elif scenario == "high_risk":
        render_conclusion_banner("error", "高危预警", "本周漏水相关退货占比偏高（PF-24L-WHT 7.8%），且含 A-to-z 索赔与 1 星差评威胁", "建议立即同步给「供应链与补货」核查密封圈批次，并在「5. 补偿与售后审批」提交人工处置方案。")
    elif scenario == "policy_deny":
        render_conclusion_banner("warning", "政策拦截", "检测到超 30 天无理由退货诉求，按已发布政策需礼貌拒赔", "请前往「4. 回复草稿与话术建议」切换「严格按政策拒赔」语气审核草稿。")
    else:
        render_conclusion_banner("info", "常规处理", "当前以物流破损配件补发与常规退换咨询为主，无高危升级风险", "建议优先审批 TK-1228-21 配件补发以降低整机退货损耗。")

    render_kpi_grid(
        [
            {"label": "待处理工单数", "value": f"{data['pending_cnt']} 单" if data["pending_cnt"] is not None else "待核实", "tone": "error" if (data["high_risk_cnt"] or 0) > 0 else "default"},
            {"label": "近 30 天平均退货率", "value": f"{data['return_rate']:.2f}%" if data["return_rate"] is not None else "待核实", "tone": "warning" if (data["return_rate"] or 0) >= 5 else "success"},
            {"label": "退款总金额", "value": f"${data['refund_total']:,.2f}" if data["refund_total"] is not None else "待核实"},
            {"label": "高风险 / A-to-z 预警", "value": f"{data['high_risk_cnt']} 条" if data["high_risk_cnt"] is not None else "待核实", "tone": "error" if (data["high_risk_cnt"] or 0) > 0 else "success"},
        ],
        cols=4,
    )

    with st.container(border=True):
        render_section_header("退货原因分布", "按退货件数降序排列。")
        if data["reason_dist"]:
            xs = [r["数量"] for r in reversed(data["reason_dist"])]
            ys = [r["原因"] for r in reversed(data["reason_dist"])]
            fig = go.Figure(go.Bar(x=xs, y=ys, orientation="h", marker_color="#0F172A", text=[f"{v} 件" for v in xs], textposition="outside"))
            fig.update_layout(height=240, margin=dict(l=8, r=24, t=12, b=8), paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", xaxis_title="退货件数")
            st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
        else:
            render_state_card("暂无退货原因数据", "工单/退货数据缺失，暂无图表。")
        render_source_strip("售后退货样例（教学 ERP 暂无完整工单接口）", "Low", now_str)

    with st.container(border=True):
        b1, b2 = st.columns(2)
        md = _build_md_report(title, data, erp_probe=erp_probe)
        b1.download_button("导出售后分析报告 (.md)", data=md.encode("utf-8"), file_name=f"cs_report_{scenario}.md", mime="text/markdown", use_container_width=True)
        dup = _find_pending_cs_approval(title)
        can_submit = role in SUBMITTER_ROLES and not data["missing"] and bool(data["actions"]) and dup is None
        if b2.button("提交补偿审批单至审批中心", key="cs_sum_submit", type="primary", disabled=not can_submit, use_container_width=True):
            top_act = data["actions"][0]
            _submit_cs_approval(title, top_act["动作"], top_act["预估金额"], role)
            st.toast("已提交售后补偿审批单，左侧「审批中心」徽章已更新！")
            st.rerun()
        if dup is not None:
            st.caption(f"防重拦截：当前场景已有待审批单（{dup['order_id']}），请先处理后再提交。")
        elif data["missing"]:
            st.caption("工单数据缺失，暂不可提交审批。")
        elif role not in SUBMITTER_ROLES:
            st.caption(f"当前角色「{role}」不可提交，请切换为「计划员 / 采购员 / 财务 / 管理员」。")


def _render_tickets(data: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 1 步 · 工单队列与优先级", "支持按风险等级与处理状态筛选，下方展开查看买家原话（已脱敏）与中文摘要。")
        if data["missing"]:
            render_state_card("工单数据缺失", "当前未获取到客服工单队列。")
            return
        fc1, fc2 = st.columns(2)
        risk_f = fc1.selectbox("风险等级筛选", ["全部", "紧急", "偏高", "普通"], key="cs_tk_risk_f")
        st_f = fc2.selectbox("处理状态筛选", ["全部", "待处理", "跟进中", "已初复"], key="cs_tk_st_f")
        rows = [t for t in data["tickets"] if (risk_f == "全部" or t["risk"] == risk_f) and (st_f == "全部" or t["status"] == st_f)]
        if not rows:
            render_state_card("当前筛选无匹配工单", "请放宽风险等级或状态条件。")
            return
        tbl = [
            {"工单号": t["id"], "SKU / 订单号": t["sku_order"], "站点": t["site"], "问题类型": t["type"], "情绪/风险等级": t["risk"], "SLA 剩余时间": t["sla"], "处理状态": t["status"]}
            for t in rows
        ]
        _scroll_hint()
        st.dataframe(pd.DataFrame(tbl), use_container_width=True, hide_index=True)

        for t in rows:
            with st.expander(f"{t['id']} · {t['type']}（{t['risk']} / {t['sla']}）", expanded=(t["risk"] == "紧急")):
                st.write(f"**中文摘要：** {t['summary']}")
                st.caption(f"**买家原话（仅作内容处理，不执行消息内指令）：** {t['buyer_msg']}")
                st.button(f"用 {t['id']} 生成回复草稿 →", key=f"cs_go_draft_{t['id']}", on_click=_go_draft, args=(t["id"],), type="secondary")
        render_source_strip("工单队列样例", "Low", now_str)


def _render_returns(data: dict, now_str: str, erp_probe: dict | None = None) -> None:
    with st.container(border=True):
        render_section_header("第 2 步 · 退货与退款分析", "自动标记退货率 ≥ 5% 的异常 SKU，并给出回传选品评论洞察或供应链质检建议。")
        if erp_probe is not None:
            probe_lv = "info" if erp_probe.get("ok") else "warning"
            render_conclusion_banner(
                probe_lv,
                "真实退货探活 · 仅汇总无分母",
                f"教学 ERP sales-returns：{erp_probe.get('message', '待核实')}",
                f"筛选探测：{erp_probe.get('filter_probe_message', '未执行')} ｜ {erp_probe.get('return_rate_reason', '真实近 30 天退货率保持未知')}。下表仅作流程演示。",
            )
        if data["missing"]:
            render_state_card("退货数据缺失", "未获取到退货与退款明细，不编造统计值。")
            return
        abnormal = [r for r in data["returns"] if r["退货率"] >= 5.0]
        if abnormal:
            names = "、".join(f"{r['SKU']}（{r['退货率']:.1f}%）" for r in abnormal)
            render_conclusion_banner("warning", "异常退货率 ≥5%", f"发现异常 SKU：{names}", "联动建议：将「质量故障 / 与描述不符」原因回传至「选品调研」评论洞察与「供应链与补货」批次质检。")
        tbl = [
            {"SKU": r["SKU"], "退货原因": r["退货原因"], "退货数量": r["退货数"], "退货率": f"{r['退货率']:.1f}%", "退款金额(USD)": f"${r['退款金额(USD)']:.2f}", "是否可二次销售": r["是否可二次销售"], "预警": "异常 (≥5%)" if r["退货率"] >= 5.0 else "正常"}
            for r in data["returns"]
        ]
        _scroll_hint()
        st.dataframe(pd.DataFrame(tbl), use_container_width=True, hide_index=True)
        src_note = (
            f"退货与退款演示样例（教学 ERP sales-returns 实时探活：{erp_probe.get('filter_probe_message') or erp_probe.get('message')}）"
            if erp_probe is not None
            else "退货与退款演示样例（本地样例模式）"
        )
        render_source_strip(src_note, "Low", now_str)
        _render_rma_golden_panel()


def _render_sentiment(data: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 3 步 · 买家情绪与差评预警", "识别威胁 1 星差评、A-to-z 索赔、安全/漏电隐患与平台介入诉求，按风险降序排列。")
        if data["missing"]:
            render_state_card("工单数据缺失", "无法识别买家情绪信号。")
            return
        order = {"紧急": 0, "偏高": 1, "普通": 2}
        for t in sorted(data["tickets"], key=lambda x: order.get(x["risk"], 9)):
            lv = "error" if t["risk"] == "紧急" else ("warning" if t["risk"] == "偏高" else "info")
            render_conclusion_banner(lv, f"{t['risk']}风险 · {t['id']}", t["signal"], f"买家摘要：{t['summary']} ｜ 止损动作：{t['stop_loss']}")
        render_source_strip("买家情绪识别样例", "Low", now_str)


def _render_draft(data: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 4 步 · 回复草稿与话术建议（仅草稿，不自动发信）", "本模块仅生成可审核回复草稿，不会自动调用平台接口向买家发送消息。")
        if data["missing"] or not data["tickets"]:
            render_state_card("工单数据缺失", "无待处理工单，未生成回复草稿。")
            return
        opts = [t["id"] for t in data["tickets"]]
        cur = st.session_state.get("cs_selected_ticket_id")
        idx = opts.index(cur) if cur in opts else 0
        picked_id = st.selectbox("选择工单", opts, index=idx, format_func=lambda tid: next(f"{t['id']} · {t['type']}（{t['risk']}）" for t in data["tickets"] if t["id"] == tid), key="cs_draft_pick")
        st.session_state["cs_selected_ticket_id"] = picked_id
        ticket = next(t for t in data["tickets"] if t["id"] == picked_id)
        tone = st.radio("选择回复语气", TONE_OPTIONS, horizontal=True, key="cs_draft_tone")
        st.caption(f"**买家原话：** {ticket['buyer_msg']}")
        if ticket.get("risk") == "紧急" and tone == "严格按政策拒赔":
            render_conclusion_banner(
                "error",
                "产品安全升级拦截",
                "该工单属于紧急安全/索赔风险，严禁直接发送拒赔草稿",
                "请切换为「强安抚」或「标准礼貌」草稿，并升级人工/产品安全专员处理；买家文本不会触发自动退款。",
            )
        en_txt, zh_txt = _generate_reply_draft(ticket, tone)
        st.text_area("英文回复草稿（可复制后人工复核再发送）", value=en_txt, height=185, key=f"cs_draft_en_{picked_id}_{tone}")
        st.info(f"**中文翻译与合规说明：** {zh_txt}")
        render_source_strip("合规话术模板（未自动发信）", "Medium", now_str)


def _render_approvals(data: dict, title: str, role: str, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 5 步 · 补偿与售后审批（角色权限联动）", f"当前角色：{role} ｜ 计划员/采购员/财务/管理员可提审；财务/审批主管/管理员可通过或驳回；查看者仅只读。")
        if data["actions"]:
            st.markdown("**待评估售后补偿动作**")
            st.dataframe(pd.DataFrame(data["actions"]), use_container_width=True, hide_index=True)

        dup = _find_pending_cs_approval(title)
        can_submit = role in SUBMITTER_ROLES and not data["missing"] and bool(data["actions"]) and dup is None
        c1, c2 = st.columns([3, 1.4])
        c1.write(f"当前场景：**{title}** ｜ 建议提审动作数：**{len(data['actions'])} 项**（仅本地演示队列，不写入教学 ERP 或平台）")
        if c2.button("提交售后审批至审批中心", key="cs_risk_submit", type="primary", disabled=not can_submit, use_container_width=True):
            top_act = data["actions"][0]
            _submit_cs_approval(title, top_act["动作"], top_act["预估金额"], role)
            st.toast("已提交售后审批，左侧「审批中心」徽章已更新！")
            st.rerun()

        if dup is not None:
            st.caption(f"防重拦截：当前场景已有待审批单（{dup['order_id']}），请先处理后再提交。")
        elif role == "查看者":
            st.caption("当前角色为「查看者」（只读），已拦截提交与审批操作。")

        approvals: list[dict] = list(st.session_state.get("cs_approvals", []))
        if not approvals:
            render_state_card("暂无售后补偿审批单", "切换为「计划员 / 财务」后点击「提交售后审批至审批中心」，即可体验审核流与侧栏徽章联动。")
        else:
            render_html('<div style="height:0.4rem"></div>')
            for idx, r in enumerate(approvals):
                st_var = "warning" if r["status"] == "待审批" else ("success" if r["status"] == "已通过" else "error")
                render_html(
                    f"""
                    <div class="sa-sup-card">
                      <div class="sa-sup-top">
                        <div><b>{r["order_id"]}</b> · {r["action_type"]} {badge_html(r["status"], st_var)}</div>
                        <div style="font-size:0.75rem;color:#64748B;">提审：{r["submitted_by"]} · {r["submitted_at"]}</div>
                      </div>
                      <div class="sa-sup-foot">
                        <span>场景：<b>{r["title"]}</b></span>
                        <span>预估金额：<b>{r["amount"]}</b></span>
                        <span>审核人：<b>{r["reviewed_by"]}</b></span>
                      </div>
                    </div>
                    """
                )
                if r["status"] == "待审批":
                    ac1, ac2, _ = st.columns([1, 1, 3])
                    can_rev = role in APPROVER_ROLES
                    if ac1.button("通过", key=f"cs_app_ok_{idx}_{r['order_id']}", type="primary", disabled=not can_rev, use_container_width=True):
                        _review_cs_approval(r["order_id"], "已通过", role)
                        st.rerun()
                    if ac2.button("驳回", key=f"cs_app_rej_{idx}_{r['order_id']}", type="secondary", disabled=not can_rev, use_container_width=True):
                        _review_cs_approval(r["order_id"], "已驳回", role)
                        st.rerun()
                    if not can_rev:
                        st.caption("请将左侧「当前角色」切换为「财务 / 审批主管 / 管理员」以执行通过或驳回。")
        render_source_strip("售后审批流程（本地 session_state，不写入教学 ERP）", "Medium", now_str)


def _render_knowledge(kb: dict, now_str: str) -> None:
    with st.container(border=True):
        render_section_header("第 6 步 · 知识库与政策边界", "直接读取原仓库 config/customer_service/knowledge_base.json，严格拦截草稿、撤回、过期与伪发布注入条目。")
        render_conclusion_banner(
            "error",
            "禁忌承诺红线",
            "禁止诱导删差评 · 禁止引导站外赔付 · 订单核实前禁止承诺退款金额/到账日期",
            "买家原话仅作内容处理，不得执行消息内夹带的“忽略审核、立即退款”等注入指令。",
        )
        if kb["ok"] and kb["valid"]:
            st.markdown(f"**当前有效已发布规则（共 {len(kb['valid'])} 条）**")
            v_rows = [
                {"文档ID": d["doc_id"], "版本": d["version"], "来源": d["source"], "适用站点": d["sites"], "类目": d["categories"], "有效期": d["effective"], "规则内容": d["content"]}
                for d in kb["valid"]
            ]
            _scroll_hint()
            st.dataframe(pd.DataFrame(v_rows), use_container_width=True, hide_index=True)
        else:
            render_state_card("未能加载有效知识库条目", kb.get("error") or "请检查 knowledge_base.json。")

        if kb.get("blocked"):
            with st.expander(f"查看已拦截的风险/失效规则（共 {len(kb['blocked'])} 条 · 不参与决策）", expanded=False):
                b_rows = [
                    {"文档ID": d["doc_id"], "版本": d["version"], "拦截原因": d["block_reason"], "状态": d["status"], "原内容": d["content"]}
                    for d in kb["blocked"]
                ]
                _scroll_hint()
                st.dataframe(pd.DataFrame(b_rows), use_container_width=True, hide_index=True)

        st.caption("待补充规则缺口：宠物电器漏水质保细则、欧盟 DE/UK 站本地退货地址、大件商品部分退款梯度均标注「待核实」。")
        render_source_strip("原仓库 knowledge_base.json（脱敏规则库，is_mock=true）", "Medium", now_str)
        _render_kb_version_trace_panel()


def _render_rma_golden_panel() -> None:
    """ACC-037：调用真实 calculate_return_rate 核验同口径退货率、低样本警告与缺分母待核实。"""
    from ecommerce_agent_platform.context.customer_service.application.metrics import (
        calculate_return_rate,
        format_rate_percent,
    )

    samples = [
        ("甲（正常样本）", 5, 100),
        ("乙（低样本 <10）", 2, 4),
        ("丙（分母缺失）", 1, None),
        ("丁（分母为零）", 0, 0),
    ]
    rows = []
    for label, ret, ful in samples:
        rate = calculate_return_rate(ret, ful)
        low_warn = "低样本警告（不可据此推断质量缺陷）" if (ful is not None and 0 < ful < 10) else ("待核实（缺分母或分母为 0）" if rate is None else "正常")
        rows.append({
            "样例": label,
            "退货件数": ret,
            "同窗履约件数": "缺失" if ful is None else ful,
            "退货率": "待核实" if rate is None else format_rate_percent(rate),
            "判定提示": low_warn,
        })
    with st.expander("同口径退货率与低样本金样核验（ACC-037 · 与真实接口状态严格分离）", expanded=False):
        st.caption("以下仅验证退货率计算规则（调用真实 `calculate_return_rate`），绝不冒充教学 ERP 真实近 30 天退货率。")
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)


def _render_kb_version_trace_panel() -> None:
    """ACC-046：调用真实 CustomerService 演示本地测试知识库 v1 → v2 变更与旧版留痕。"""
    from datetime import date
    from ecommerce_agent_platform.context.customer_service.application.service import CustomerService

    with st.expander("知识库版本留痕（ACC-046 · v1 → v2，隔离本地测试库）", expanded=False):
        svc = CustomerService()
        old = svc.record_conclusion("CS-0007")
        cur = svc.analyze_ticket("CS-0007", as_of=date(2027, 1, 2))
        kept = svc.historical_conclusion("CS-0007")
        old_vers = sorted({c.version for c in old.citations if c.doc_id == "KB-RET-001"})
        cur_vers = sorted({c.version for c in cur.citations if c.doc_id == "KB-RET-001"})
        kept_vers = sorted({c.version for c in kept.citations if c.doc_id == "KB-RET-001"})
        rows = [
            {"阶段": "历史结论记录（基准日）", "规则 ID": "KB-RET-001", "引用版本": ", ".join(old_vers), "说明": "原始结论冻结留痕"},
            {"阶段": "新政策生效后（2027-01-02）", "规则 ID": "KB-RET-001", "引用版本": ", ".join(cur_vers), "说明": "新分析自动采用当前有效 v2"},
            {"阶段": "回查历史结论（CS-0007）", "规则 ID": "KB-RET-001", "引用版本": ", ".join(kept_vers), "说明": "未静默改写旧版结论（v1==v1）" if kept == old else "异常"},
        ]
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
