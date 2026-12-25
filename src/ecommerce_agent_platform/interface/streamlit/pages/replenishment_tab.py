"""Tab 1｜单商品补货决策页面视图。

职责边界：
- 仅负责界面输入、会话状态维护与结果展示；
- 所有计算规则、停止条件与幂等校验均委托给应用层 ReplenishmentSimulationService；
- 使用 st.session_state 独立保存每个会话的内存草稿仓储和请求标识，确保不同会话互相隔离、
  页面重跑不重复建草稿。
"""

from __future__ import annotations

import html

import streamlit as st

from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    ReplenishmentSimulationResult,
    SimulateReplenishmentCommand,
)
from ecommerce_agent_platform.context.supply_chain.application.replenishment.service import (
    ReplenishmentSimulationService,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    SkuReplenishmentSnapshot,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_draft_repository import (
    InMemoryReplenishmentDraftRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
)
from ecommerce_agent_platform.interface.streamlit.components.metric_cards import (
    build_draft_table_rows,
    build_in_transit_evaluation_rows,
    build_inventory_fact_rows,
    build_raw_in_transit_rows,
    render_status_badge,
)
from ecommerce_agent_platform.share.money import format_cny, to_decimal


def _ensure_session_state() -> tuple[ReplenishmentSimulationService, list[SkuReplenishmentSnapshot]]:
    """初始化当前会话独立的仓储、应用服务与表单状态（保证不同会话彻底隔离）。"""
    if "sc_draft_repo" not in st.session_state:
        st.session_state["sc_draft_repo"] = InMemoryReplenishmentDraftRepository()

    if "sc_snapshot_repo" not in st.session_state:
        st.session_state["sc_snapshot_repo"] = JsonFileReplenishmentSnapshotRepository()

    if "sc_service" not in st.session_state:
        st.session_state["sc_service"] = ReplenishmentSimulationService(
            draft_repository=st.session_state["sc_draft_repo"],
            snapshot_repository=st.session_state["sc_snapshot_repo"],
        )

    service: ReplenishmentSimulationService = st.session_state["sc_service"]
    snapshots = service.list_snapshots()
    if not snapshots:
        raise RuntimeError("未加载到任何补货演示数据快照，请检查 config/demo_replenishment_snapshots.json")

    default_snapshot = snapshots[0]

    if "sc_selected_snapshot_id" not in st.session_state:
        st.session_state["sc_selected_snapshot_id"] = default_snapshot.snapshot_id
    if "sc_lead_time_days" not in st.session_state:
        st.session_state["sc_lead_time_days"] = default_snapshot.rule.lead_time_days
    if "sc_safety_days" not in st.session_state:
        st.session_state["sc_safety_days"] = default_snapshot.rule.safety_days
    if "sc_budget_cny" not in st.session_state:
        st.session_state["sc_budget_cny"] = float(default_snapshot.rule.budget_cny)
    if "sc_auto_request_id" not in st.session_state:
        st.session_state["sc_auto_request_id"] = True
    if "sc_submitted_keys" not in st.session_state:
        st.session_state["sc_submitted_keys"] = set()
    if "sc_request_seq" not in st.session_state:
        st.session_state["sc_request_seq"] = 1
    if "sc_request_id_input" not in st.session_state:
        init_seq, init_key = _next_available_request_id(
            start_seq=int(st.session_state.get("sc_request_seq", 1))
        )
        st.session_state["sc_request_seq"] = init_seq
        st.session_state["sc_request_id_input"] = init_key
    if "sc_last_result" not in st.session_state:
        st.session_state["sc_last_result"] = None
    if "sc_last_result_params_signature" not in st.session_state:
        st.session_state["sc_last_result_params_signature"] = None

    return service, snapshots


def _is_request_id_occupied(request_id: str) -> bool:
    """检查请求标识是否已在当前草稿仓储或本会话已提交记录中存在。"""
    cleaned = request_id.strip()
    if not cleaned:
        return True
    submitted_keys: set[str] = st.session_state.get("sc_submitted_keys", set())
    if cleaned in submitted_keys:
        return True
    draft_repo = st.session_state.get("sc_draft_repo")
    if draft_repo is not None and draft_repo.get_by_idempotency_key(cleaned) is not None:
        return True
    service = st.session_state.get("sc_service")
    if service is not None and any(
        draft.idempotency_key == cleaned for draft in service.list_drafts()
    ):
        return True
    return False


def _next_available_request_id(start_seq: int = 1) -> tuple[int, str]:
    """从指定序号起生成下一个未在当前草稿仓储及已提交记录中存在的自动请求标识。"""
    seq = max(1, int(start_seq))
    while True:
        candidate = f"REQ-{seq:04d}"
        if not _is_request_id_occupied(candidate):
            return seq, candidate
        seq += 1


def _bump_request_id_if_needed() -> None:
    """参数主动变更且开启自动请求标识时，若当前标识已存在或已提交，则生成下一个可用请求标识。"""
    if not st.session_state.get("sc_auto_request_id", True):
        return
    current_key = str(st.session_state.get("sc_request_id_input", "")).strip()
    if _is_request_id_occupied(current_key):
        next_seq, next_key = _next_available_request_id(
            start_seq=int(st.session_state.get("sc_request_seq", 1)) + 1
        )
        st.session_state["sc_request_seq"] = next_seq
        st.session_state["sc_request_id_input"] = next_key


def _on_auto_request_id_toggle() -> None:
    """重新开启自动请求标识时，若参数已相对上次试算变更，则按需推进到下一个可用请求标识。"""
    if not st.session_state.get("sc_auto_request_id", True):
        return
    last_sig = st.session_state.get("sc_last_result_params_signature")
    if last_sig is None:
        return
    current_sig = _build_params_signature(
        str(st.session_state.get("sc_selected_snapshot_id", "")),
        int(st.session_state.get("sc_lead_time_days", 0)),
        int(st.session_state.get("sc_safety_days", 0)),
        float(st.session_state.get("sc_budget_cny", 0.0)),
    )
    if current_sig != last_sig:
        _bump_request_id_if_needed()


def _on_snapshot_change(snapshot_map: dict[str, SkuReplenishmentSnapshot]) -> None:
    """切换验收样例时同步该样例的默认交期、安全天数和预算，并按需更新请求标识。"""
    selected_id = st.session_state["sc_selected_snapshot_id"]
    snapshot = snapshot_map[selected_id]
    st.session_state["sc_lead_time_days"] = snapshot.rule.lead_time_days
    st.session_state["sc_safety_days"] = snapshot.rule.safety_days
    st.session_state["sc_budget_cny"] = float(snapshot.rule.budget_cny)
    _bump_request_id_if_needed()


def _on_param_change() -> None:
    """主动修改交期、安全天数或预算后，按需推进请求标识，将下一次试算视为新请求。"""
    _bump_request_id_if_needed()


def _on_reset_defaults(snapshot: SkuReplenishmentSnapshot) -> None:
    """恢复当前样例的默认参数。"""
    st.session_state["sc_lead_time_days"] = snapshot.rule.lead_time_days
    st.session_state["sc_safety_days"] = snapshot.rule.safety_days
    st.session_state["sc_budget_cny"] = float(snapshot.rule.budget_cny)
    _bump_request_id_if_needed()


def _build_params_signature(
    snapshot_id: str,
    lead_time_days: int,
    safety_days: int,
    budget_cny_value: float,
) -> tuple[str, int, int, str]:
    """生成用于检测参数变更与旧结果过期状态的参数签名。"""
    return (
        snapshot_id,
        int(lead_time_days),
        int(safety_days),
        str(to_decimal(budget_cny_value)),
    )


def _render_result_panel(
    result: ReplenishmentSimulationResult,
    *,
    is_stale: bool,
) -> None:
    """渲染试算结论、计算依据、在途判定明细及停止原因。"""
    calc = result.calculation

    if is_stale:
        st.warning(
            "参数已变更，下方展示的是上一次试算的旧结果（已过期）。"
            "请点击「试算补货」按最新参数重新计算。"
        )

    # 顶部状态与模拟性质强提示
    status_badges: list[str] = [render_status_badge("模拟试算，未下单", "info")]
    if is_stale:
        status_badges.append(render_status_badge("旧结果已过期", "warn"))
    if calc.status == CalculationStatus.OK:
        status_badges.append(render_status_badge("试算状态：正常通过 (ok)", "ok"))
    else:
        reason_label = calc.stop_reason_label or "触发停止条件"
        status_badges.append(render_status_badge(f"试算状态：已停止 ({reason_label})", "stop"))

    if result.is_idempotent_replay and result.draft is not None:
        status_badges.append(
            render_status_badge(f"幂等命中：复用草稿 {result.draft.draft_id}", "warn")
        )
    elif result.draft_created and result.draft is not None:
        status_badges.append(
            render_status_badge(f"已生成模拟草稿：{result.draft.draft_id}", "ok")
        )
    elif calc.status == CalculationStatus.OK and calc.suggested_qty == 0:
        status_badges.append(render_status_badge("净缺口为 0，未创建草稿", "info"))

    st.markdown(" ".join(status_badges), unsafe_allow_html=True)

    # 明确状态提示框
    if calc.status == CalculationStatus.STOP:
        stop_code = calc.stop_reason.value if calc.stop_reason else "unknown"
        st.error(
            f"**停止原因（{stop_code}）**：{calc.stop_message}\n\n"
            f"当前模拟试算未下单，本轮未新建或改写任何草稿（当前会话草稿数：{result.draft_count}）。"
        )
    elif result.is_idempotent_replay and result.draft is not None:
        st.info(
            f"**模拟试算，未下单**｜请求标识 `{result.idempotency_key}` 原样重试，"
            f"已直接返回既有模拟草稿 `{result.draft.draft_id}`，未重复创建草稿"
            f"（当前会话草稿数：{result.draft_count}）。"
        )
    elif calc.suggested_qty == 0:
        st.success(
            f"**模拟试算，未下单**｜净缺口为 0，建议补货 0 箱（0 件），货值 0.00 元，无需补货，未创建模拟草稿。"
        )
    else:
        assert result.draft is not None
        st.success(
            f"**模拟试算，未下单**｜试算通过并保存本地内存草稿 `{result.draft.draft_id}`"
            f"（请求标识 `{result.idempotency_key}`，建议补货 {calc.suggested_cartons} 箱 / "
            f"{calc.suggested_qty} 件，货值 {format_cny(calc.cargo_value_cny)}）。"
        )

    # 核心指标卡片（两排企业级 KPI）
    row1 = st.columns(4)
    row1[0].metric(
        "目标到仓日",
        calc.target_arrival_date.isoformat() if calc.target_arrival_date else "—",
        help=f"观察日 {calc.as_of.isoformat() if calc.as_of else '缺失'} + 交期 {calc.lead_time_days} 天",
    )
    row1[1].metric(
        "日均销量（近 30 天）",
        f"{calc.daily_avg_sales_display} 件/天" if calc.daily_avg_sales is not None else "—",
    )
    row1[2].metric(
        "目标库存",
        f"{calc.target_inventory_display} 件" if calc.target_inventory is not None else "—",
    )
    row1[3].metric(
        "有效在途",
        f"{calc.effective_in_transit} 件" if calc.effective_in_transit is not None else "—",
    )

    row2 = st.columns(4)
    row2[0].metric(
        "净缺口",
        f"{calc.net_gap_display} 件" if calc.net_gap is not None else "—",
    )
    row2[1].metric(
        "建议箱数",
        f"{calc.suggested_cartons} 箱" if calc.suggested_cartons is not None else "—",
    )
    row2[2].metric(
        "建议补货件数",
        f"{calc.suggested_qty} 件" if calc.suggested_qty is not None else "—",
    )
    row2[3].metric(
        "补货货值（CNY）",
        format_cny(calc.cargo_value_cny),
        help=f"预算上限：{format_cny(calc.budget_cny)}，币种：{calc.currency}",
    )

    # 中文可读的计算过程与依据
    st.markdown("#### 计算过程与中文依据")
    steps_html = "".join(
        f"<li>{html.escape(step)}</li>" for step in calc.calculation_steps
    )
    st.markdown(
        f'<div class="section-card"><ul class="step-list">{steps_html}</ul></div>',
        unsafe_allow_html=True,
    )

    # 在途货件判定及排除原因明细
    st.markdown("#### 在途货件核验明细（含排除原因）")
    if calc.in_transit_evaluations:
        st.dataframe(
            build_in_transit_evaluation_rows(calc.in_transit_evaluations),
            width="stretch",
            hide_index=True,
        )
    else:
        st.caption("该商品在当前快照下无在途货件记录（有效在途为 0 件）。")


def render_replenishment_tab() -> None:
    """渲染 Tab 1：单商品补货决策页面。"""
    service, snapshots = _ensure_session_state()
    snapshot_map = {item.snapshot_id: item for item in snapshots}
    snapshot_ids = list(snapshot_map.keys())

    # 顶部模拟试算风险边界横幅
    st.markdown(
        """
        <div class="sim-banner">
            <div>
                <strong>运行模式：本地单商品模拟试算（模拟试算，未下单）</strong><br/>
                使用本地准备的数据快照，不连真实 ERP、不连数据库、不调大模型；
                草稿仅在当前浏览器会话内存中保存，重启进程或切换会话后清空，禁止对外写入。
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # 左右分栏：左侧参数配置与试算操作，右侧输入数据快照明细
    left_col, right_col = st.columns([1.05, 1.35], gap="large")

    with left_col:
        st.markdown("#### 1. 试算样例与参数配置")
        selected_id = st.selectbox(
            "选择验收样例（单店单仓单商品快照）",
            options=snapshot_ids,
            key="sc_selected_snapshot_id",
            format_func=lambda sid: (
                f"{snapshot_map[sid].product_name}（{snapshot_map[sid].sku_key}｜"
                f"观察日 {snapshot_map[sid].as_of.isoformat() if snapshot_map[sid].as_of else '缺失'}）"
            ),
            on_change=_on_snapshot_change,
            args=(snapshot_map,),
        )
        current_snapshot = snapshot_map[selected_id]
        if current_snapshot.description:
            st.caption(current_snapshot.description)

        # 基础只读口径信息
        info_cols = st.columns(3)
        info_cols[0].metric("店铺 / 仓库", f"{current_snapshot.store_id} / {current_snapshot.warehouse_id}")
        info_cols[1].metric(
            "观察日 (as_of)",
            current_snapshot.as_of.isoformat() if current_snapshot.as_of else "缺失",
        )
        info_cols[2].metric(
            "近 30 天净销量",
            "缺失"
            if current_snapshot.sales.net_sales_30d is None
            else f"{current_snapshot.sales.net_sales_30d} 件",
        )

        static_cols = st.columns(3)
        static_cols[0].metric("最低起订量 (MOQ)", f"{current_snapshot.rule.moq} 件")
        static_cols[1].metric("箱规", f"{current_snapshot.rule.carton_qty} 件/箱")
        static_cols[2].metric("单件成本（CNY）", format_cny(current_snapshot.rule.unit_cost_cny))

        st.markdown("##### 可调业务参数")
        param_cols = st.columns(3)
        lead_time_days = param_cols[0].number_input(
            "交期（天）",
            min_value=0,
            max_value=365,
            step=1,
            key="sc_lead_time_days",
            on_change=_on_param_change,
        )
        safety_days = param_cols[1].number_input(
            "安全天数（天）",
            min_value=0,
            max_value=365,
            step=1,
            key="sc_safety_days",
            on_change=_on_param_change,
        )
        budget_cny = param_cols[2].number_input(
            "预算上限（元）",
            min_value=0.0,
            step=100.0,
            format="%.2f",
            key="sc_budget_cny",
            on_change=_on_param_change,
        )

        # 请求标识与幂等控制区
        st.markdown("##### 请求标识与幂等控制（FR-022）")
        st.checkbox(
            "参数变更后自动生成新请求标识（关闭后可复用旧标识验证冲突拦截）",
            key="sc_auto_request_id",
            on_change=_on_auto_request_id_toggle,
        )
        request_id = st.text_input(
            "当前请求标识（幂等键）",
            key="sc_request_id_input",
            help="原样重复点击「试算补货」会复用同一模拟草稿；若同一标识下建议数量变化则按 FR-020 拦截。",
        )

        action_cols = st.columns([1.4, 1.0])
        run_clicked = action_cols[0].button(
            "试算补货",
            key="sc_run_simulation_btn",
            type="primary",
            width="stretch",
        )
        action_cols[1].button(
            "恢复样例默认参数",
            key="sc_reset_defaults_btn",
            on_click=_on_reset_defaults,
            args=(current_snapshot,),
            width="stretch",
        )

    with right_col:
        st.markdown("#### 2. 输入数据快照明细")
        st.markdown("**库存事实（净缺口仅扣减可售库存，不重复扣减预留或不可用量）**")
        st.dataframe(
            build_inventory_fact_rows(current_snapshot.inventory),
            width="stretch",
            hide_index=True,
        )

        st.markdown("**原始在途货件明细（按 FR-021 预计可售日核验，示例假定到货当天即可售）**")
        if current_snapshot.in_transit_shipments:
            st.dataframe(
                build_raw_in_transit_rows(current_snapshot.in_transit_shipments),
                width="stretch",
                hide_index=True,
            )
        else:
            st.info("当前样例无在途货件记录。")

    # 计算当前参数签名并处理试算按钮点击
    current_signature = _build_params_signature(
        selected_id,
        int(lead_time_days),
        int(safety_days),
        float(budget_cny),
    )

    if run_clicked:
        cleaned_key = str(request_id).strip()
        if not cleaned_key:
            st.error("请求标识（幂等键）不能为空，请填写后再点击「试算补货」。")
        else:
            command = SimulateReplenishmentCommand(
                idempotency_key=cleaned_key,
                snapshot_id=selected_id,
                lead_time_days_override=int(lead_time_days),
                safety_days_override=int(safety_days),
                budget_cny_override=to_decimal(budget_cny),
            )
            result = service.simulate(command)
            st.session_state["sc_last_result"] = result
            st.session_state["sc_last_result_params_signature"] = current_signature
            st.session_state["sc_submitted_keys"].add(cleaned_key)

    st.divider()

    # 3. 补货试算结果展示区
    st.markdown("#### 3. 补货试算结果与依据")
    last_result: ReplenishmentSimulationResult | None = st.session_state.get("sc_last_result")
    last_sig = st.session_state.get("sc_last_result_params_signature")

    if last_result is None:
        st.info("请在左侧确认样例与参数后，点击「试算补货」查看确定性计算过程与结果（模拟试算，未下单）。")
    else:
        is_stale = last_sig != current_signature
        _render_result_panel(last_result, is_stale=is_stale)

    st.divider()

    # 4. 当前会话内存草稿清单
    drafts = service.list_drafts()
    st.markdown(f"#### 4. 当前会话模拟草稿清单（共 {len(drafts)} 条）")
    st.caption(
        "限制说明：模拟草稿与幂等查重仅在当前进程与当前浏览器会话内存内有效，"
        "不同会话互相隔离，服务重启后清空；草稿仅用于演示，未下单且未写入 ERP 或数据库。"
    )
    if drafts:
        st.dataframe(
            build_draft_table_rows(drafts),
            width="stretch",
            hide_index=True,
        )
    else:
        st.caption("当前会话暂无模拟草稿（触发停止条件或净缺口为 0 时均不新建草稿）。")
