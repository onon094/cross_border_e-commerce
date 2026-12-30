"""五大业务模块共用的自然语言交互面板（统一接通 `agent_runtime.run_agent_turn`）。

设计约束：
1. 仅在用户显式点击「发送分析」或快捷示例按钮时调用 `run_agent_turn()`，普通 Streamlit 重跑绝不自动重复调用模型；
2. 真实模型调用默认关闭（`value=False`），严格展示真实 8 态徽章，只有真实 DeepSeek 返回并通过校验才显示 `AI分析完成`；
3. 支持一键清空会话（隔离旧上下文与历史方案）、查看执行追踪（step/tool/status/elapsed_ms/cache_hit/count/note）、
   查看多轮对话历史、跨模块一键跳转、以及会话生成的 Markdown 报告下载预览；
4. 沿用 shadcn-admin Slate 极简视觉语言，无冗长工程黑话、不出现 None / NaN。
"""

from __future__ import annotations

from typing import Any, Callable

import pandas as pd
import streamlit as st

from ai_gateway import ensure_model_budget
from agent_runtime import (
    AI_STATUS_LABELS,
    clear_conversation_ctx,
    confirm_trial_scheme,
    ensure_conversation_ctx,
    generate_report_from_choice,
    get_deepseek_connection_state,
    probe_deepseek_network,
    run_agent_turn,
)
from ui_components import badge_html, esc, render_html, render_section_header

_AI_BADGE_VARIANT = {
    "live_ok": "success",
    "offline_stub_ok": "info",
    "waiting_user": "neutral",
    "not_called": "neutral",
    "unconfigured": "warning",
    "analyzing": "info",
    "rule_fallback": "warning",
    "failed": "error",
}

_PAGE_NAV_FLAGS = {
    "research": "research_nav_expanded",
    "supply_chain": "supply_nav_expanded",
    "profit": "profit_nav_expanded",
    "ads": "ads_nav_expanded",
    "cs": "cs_nav_expanded",
}

_AGENT_TITLE = {
    "research": "选品调研 Agent",
    "supply_chain": "供应链与补货 Agent",
    "profit": "利润与对账 Agent",
    "ads": "广告运营 Agent",
    "cs": "客服与退货 Agent",
}


def _jump_to_module(target_page: str) -> None:
    st.session_state["current_page"] = target_page
    for pid, flag in _PAGE_NAV_FLAGS.items():
        st.session_state[flag] = (pid == target_page)
    st.rerun()


def _escape_currency_dollars(text: str) -> str:
    """转义 Markdown 中非代码段内的 $，防止 Streamlit/KaTeX 将成对金额误解析为数学公式。"""
    parts = str(text or "").split("`")
    for idx in range(0, len(parts), 2):
        parts[idx] = parts[idx].replace("$", r"\$")
    return "`".join(parts)


def _format_trace_rows(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for t in trace:
        cnt = t.get("count")
        rows.append(
            {
                "步骤": str(t.get("step") or "—"),
                "工具/节点": str(t.get("tool") or "—"),
                "状态": str(t.get("status") or "—"),
                "耗时(ms)": int(t.get("elapsed_ms") or 0),
                "缓存命中": "是" if t.get("cache_hit") else "否",
                "结果条数": str(cnt) if cnt is not None else "—",
                "说明": str(t.get("note") or "—"),
            }
        )
    return rows


def render_agent_panel(
    agent_key: str,
    *,
    page_context: dict[str, Any] | None = None,
    examples: list[str] | None = None,
    key_prefix: str | None = None,
    ai_analyzer: Callable[[list[dict[str, str]]], Any] | None = None,
    intent_gateway_analyzer: Callable[[list[dict[str, str]]], Any] | None = None,
) -> dict[str, Any]:
    """在业务页面挂载统一自然语言交互区，返回当前会话上下文。"""
    kp = key_prefix or f"agent_ui_{agent_key}"
    ctx = ensure_conversation_ctx(st.session_state, agent_key)
    budget = ensure_model_budget(st.session_state, default_max_calls=1)
    # 离线测试 DI（严格仅用于离线桩注入；绝不冒充真实 DeepSeek 调用）
    eff_ai_analyzer = ai_analyzer if ai_analyzer is not None else st.session_state.get("_wb_di_ai_analyzer")
    eff_intent_gw = intent_gateway_analyzer if intent_gateway_analyzer is not None else st.session_state.get("_wb_di_intent_analyzer")
    cur_status = str(ctx.get("last_ai_status") or "waiting_user")
    status_label = AI_STATUS_LABELS.get(cur_status, cur_status)
    status_var = _AI_BADGE_VARIANT.get(cur_status, "neutral")
    ds_label = str((page_context or {}).get("data_source") or ctx.get("data_source") or "本地演示样例")
    ds_label = ds_label.replace("本地演示样例", "本地样例")
    ds_conn = get_deepseek_connection_state(st.session_state)
    agent_logs = [e for e in (st.session_state.get("wb_ai_call_log") or []) if e.get("agent") == agent_key]
    live_call_cnt = int(budget.get("live_calls", 0))

    with st.container(border=True):
        render_section_header(
            f"自然语言对话与多轮追问 · {_AGENT_TITLE.get(agent_key, agent_key)}",
            "直接输入业务问题、参数变更或跨模块指令；全程只读/仅生成草稿，普通页面重跑不会重复调用模型。",
        )

        # 上下文与真实 AI 状态徽章条
        obj_txt = str(ctx.get("active_object") or "未指定")
        ver_txt = str(ctx.get("param_version") or "—")
        chips = "".join(
            [
                badge_html(f"AI 状态：{status_label}", status_var),
                badge_html(f"来源：{ds_label}", "info" if "教学" in ds_label or "CSV" in ds_label else "neutral"),
                badge_html(f"对象：{obj_txt}", "neutral"),
                badge_html(f"参数版本：{ver_txt}", "neutral"),
                badge_html(f"真实模型调用：{live_call_cnt} 次", "neutral"),
                badge_html(f"预算：{budget['used_calls']}/{budget['max_calls']}（意图 {budget['intent_calls']} · 分析 {budget['analysis_calls']} · 离线 {budget['stub_calls']}）", "neutral"),
            ]
        )
        render_html(
            f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;margin:0.1rem 0 0.55rem 0;">'
            f'{chips}'
            f'<span style="font-size:0.74rem;color:#64748B;">会话 <code>{esc(ctx.get("conversation_id"))}</code></span></div>'
        )

        # 控制行：默认不启用真实付费模型，必须由用户主动勾选并点击发送；支持无推理费网络探测与共享预算上限
        opt1, opt2, opt3, opt4 = st.columns([1.9, 1.3, 1.0, 1.8])
        live_enabled = bool(
            opt1.checkbox(
                "启用实时 DeepSeek 推理（默认关闭 · 需已授权）",
                value=False,
                key=f"{kp}_live_toggle",
                help="仅在你明确授权且已配置 API Key / DPAPI 凭据时开启；关闭时绝不发起付费模型调用。开启后自动禁用重试。",
            )
        )
        force_ai_refresh = bool(
            opt2.checkbox(
                "强制重新分析（跳过模型缓存）",
                value=False,
                key=f"{kp}_force_ai",
            )
        )
        max_calls_val = int(
            opt3.number_input(
                "调用上限",
                min_value=0,
                max_value=10,
                value=int(budget.get("max_calls", 1)),
                step=1,
                key=f"{kp}_budget_cap",
                help="意图识别与结果分析严格共用同一调用预算上限，防止一次提问消耗两次费用。",
            )
        )
        budget["max_calls"] = max_calls_val
        with opt4:
            st.caption(
                f"连接：{ds_conn['credential_label']} · {ds_conn['network_label']} · {ds_conn['inference_label']}"
            )
            if st.button("探测网络（不调用模型）", key=f"{kp}_probe_ds_btn", use_container_width=True):
                res_p = probe_deepseek_network(st.session_state)
                if res_p.get("network_reachable"):
                    st.toast(f"网络可达（HTTP {res_p.get('http_status')}，未执行推理）")
                else:
                    st.toast(f"网络异常：{res_p.get('error_code')} — {res_p.get('message')}")
                st.rerun()

        # 输入区（仅在显式点击「发送分析」或示例按钮时执行）
        in_col, send_col, clr_col = st.columns([4.0, 1.1, 0.9])
        prompt_text = in_col.text_input(
            "向 Agent 提问",
            value="",
            placeholder="例如：它的利润是多少？ / 采购成本改成52元人民币 / 和刚才的方案比较一下 / 帮我生成最终报告",
            key=f"{kp}_nl_input",
            label_visibility="collapsed",
        )
        send_clicked = send_col.button("发送分析", key=f"{kp}_send_btn", type="primary", use_container_width=True)
        clear_clicked = clr_col.button("清空会话", key=f"{kp}_clear_btn", use_container_width=True)

        if clear_clicked:
            clear_conversation_ctx(st.session_state, agent_key)
            st.toast(f"已清空「{_AGENT_TITLE.get(agent_key, agent_key)}」会话上下文。")
            st.rerun()

        triggered_prompt: str | None = None
        if send_clicked:
            triggered_prompt = prompt_text.strip()
            if not triggered_prompt:
                st.warning("请输入具体问题后再点击「发送分析」。")
                triggered_prompt = None

        if examples:
            st.caption("快捷示例提问（点击立即执行本轮分析）：")
            for start in range(0, len(examples), 2):
                pair = examples[start:start + 2]
                ecols = st.columns(2)
                for offset, (col, ex_text) in enumerate(zip(ecols, pair)):
                    if col.button(ex_text, key=f"{kp}_ex_{start + offset}", use_container_width=True):
                        triggered_prompt = ex_text

        if triggered_prompt:
            with st.spinner("Agent 正在执行意图识别与工具编排…"):
                run_agent_turn(
                    st.session_state,
                    agent_key,
                    triggered_prompt,
                    page_context=page_context,
                    live_enabled=live_enabled,
                    force_ai_refresh=force_ai_refresh,
                    ai_analyzer=eff_ai_analyzer,
                    intent_gateway_analyzer=eff_intent_gw,
                    max_model_calls=max_calls_val if (live_enabled or eff_intent_gw is not None or eff_ai_analyzer is not None) else None,
                    max_retries=0 if live_enabled else 1,
                )
            ctx = ensure_conversation_ctx(st.session_state, agent_key)
            st.rerun()

        # 展示最新回复与跨模块跳转
        msgs: list[dict[str, Any]] = list(ctx.get("messages") or [])
        assistant_msgs = [m for m in msgs if m.get("role") == "assistant"]
        if assistant_msgs:
            latest = assistant_msgs[-1]
            ev_chips = " ".join(badge_html(str(eid), "neutral") for eid in (latest.get("evidence_ids") or [])[:6])
            l_var = _AI_BADGE_VARIANT.get(str(latest.get("ai_status") or ""), "neutral")
            render_html(
                f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:0.4rem;margin:0.55rem 0 0.35rem 0;">'
                f'{badge_html("意图：" + str(latest.get("intent_label") or "—"), "dark")}'
                f'{badge_html("意图状态：" + str(latest.get("intent_status_label") or "—"), "warning" if latest.get("intent_degraded") else "info")}'
                f'{badge_html(str(latest.get("ai_status_label") or "未调用模型"), l_var)}'
                f'{ev_chips}'
                f'<span style="font-size:0.74rem;color:#64748B;">{esc(latest.get("at") or "")}</span></div>'
            )
            st.markdown(_escape_currency_dollars(str(latest.get("text") or "")))

            handoff_act = latest.get("handoff") or ctx.get("last_handoff")
            if isinstance(handoff_act, dict) and handoff_act.get("target_page"):
                if st.button(
                    str(handoff_act.get("label") or f"前往 {handoff_act['target_page']}"),
                    key=f"{kp}_handoff_go_{handoff_act['target_page']}",
                    type="secondary",
                ):
                    _jump_to_module(str(handoff_act["target_page"]))
        else:
            st.caption("尚未发起自然语言对话；输入问题或点击上方快捷示例即可触发意图识别、确定性工具链与多轮上下文追踪。")

        # 方案生命周期操作（未确认试算提示 + 报告生成二选一 + 一键确认同步页面）
        trial_sc = ctx.get("trial_scheme")
        conf_sc = ctx.get("confirmed_scheme")
        if agent_key == "research" and isinstance(trial_sc, dict):
            pending_rep = bool(ctx.get("pending_report_choice"))
            st.warning(
                f"当前存在未确认试算方案 `{trial_sc['scheme_id']}`（版本 `{trial_sc['param_version']}`，"
                f"成本 {trial_sc['cost_input']} {trial_sc['cost_currency']}，净利率 {trial_sc['margin']:.2f}%）。"
                + ("请选择用于生成报告的方案：" if pending_rep else "尚未同步至页面参数/报告/交接。")
            )
            if pending_rep and isinstance(conf_sc, dict):
                bc1, bc2, bc3 = st.columns(3)
                if bc1.button("使用最新试算方案生成报告", key=f"{kp}_rep_latest_btn", type="primary", use_container_width=True):
                    generate_report_from_choice(st.session_state, "latest", agent_key)
                    st.rerun()
                if bc2.button("使用原已确认方案生成报告", key=f"{kp}_rep_conf_btn", type="secondary", use_container_width=True):
                    generate_report_from_choice(st.session_state, "confirmed", agent_key)
                    st.rerun()
                if bc3.button("确认并应用最新试算方案到页面", key=f"{kp}_confirm_trial_btn", type="secondary", use_container_width=True):
                    confirm_trial_scheme(st.session_state, agent_key)
                    st.toast("已将最新试算方案确认并同步至页面参数、报告与交接。")
                    st.rerun()
            else:
                bc1, bc2 = st.columns(2)
                if bc1.button("确认并应用最新试算方案到页面", key=f"{kp}_confirm_trial_btn", type="primary", use_container_width=True):
                    confirm_trial_scheme(st.session_state, agent_key)
                    st.toast("已将最新试算方案确认并同步至页面参数、报告与交接。")
                    st.rerun()
                if bc2.button("用最新试算方案生成报告", key=f"{kp}_rep_latest_btn", type="secondary", use_container_width=True):
                    generate_report_from_choice(st.session_state, "latest", agent_key)
                    st.rerun()

        # 报告下载（由「帮我生成最终报告」或上方方案选择触发，复用冻结结果不重复采集）
        if ctx.get("last_report_md"):
            rc1, rc2 = st.columns([1.6, 3.4])
            rc1.download_button(
                "下载会话生成的报告 (.md)",
                data=str(ctx["last_report_md"]).encode("utf-8"),
                file_name=str(ctx.get("last_report_name") or f"{agent_key}_report.md"),
                mime="text/markdown",
                key=f"{kp}_dl_report",
                use_container_width=True,
            )
            with rc2.expander("预览会话报告片段", expanded=False):
                st.code(str(ctx["last_report_md"])[:2500], language="markdown")

        # 可展开执行追踪（每步耗时、状态、缓存命中、条数）
        last_trace = list(ctx.get("last_trace") or [])
        if last_trace:
            with st.expander(f"查看本轮执行追踪（{len(last_trace)} 步）", expanded=False):
                st.dataframe(pd.DataFrame(_format_trace_rows(last_trace)), use_container_width=True, hide_index=True)

        # 多轮对话历史
        if len(msgs) > 2:
            with st.expander(f"查看本会话历史（共 {len(msgs) // 2} 轮）", expanded=False):
                for m in msgs:
                    if m.get("role") == "user":
                        st.markdown(f"**用户**（{m.get('at') or ''}）：{m.get('text')}")
                    else:
                        st.markdown(f"**Agent [{m.get('intent_label') or '—'} | {m.get('ai_status_label') or '未调用模型'}]**：{_escape_currency_dollars(str(m.get('text') or ''))}")
                        st.divider()

    return ctx
