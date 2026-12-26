"""补货测试工作台页面视图（01-UI2A 重构版）。

职责边界：
- 仅负责界面输入、会话状态维护与结果展示；
- 所有计算规则、停止条件与幂等校验均委托给应用层 ReplenishmentSimulationService；
- 商品选择与常显测试场景分离，不再使用隐藏场景的下拉框；
- 沿用现有六份快照（2 份正常样例 + 4 份基于白色 M 码独立内存副本派生的演示预设），
  不修改磁盘 JSON 或任何业务规则；
- 即使测试仅注入单个快照（如 01-R8a），工作台仍可正常运行。
"""

from __future__ import annotations

import copy
import html
import re
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal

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
    DailySalesRecord,
    DailySalesValidationError,
    SkuReplenishmentSnapshot,
    StopReason,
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
    inject_selection_highlight_styles,
)
from ecommerce_agent_platform.share.money import format_cny, to_decimal

_WHITE_BASE_ID = "white_tshirt_m"
_RED_BASE_ID = "red_tshirt_s"

_DEMO_DUPLICATE_F01_ID = "white_tshirt_m_demo_duplicate_f01"
_DEMO_QTY_CONFLICT_F01_ID = "white_tshirt_m_demo_qty_conflict_f01"
_DEMO_MIXED_SKU_F01_ID = "white_tshirt_m_demo_mixed_sku_f01"
_DEMO_MISSING_SALES_ID = "white_tshirt_m_demo_missing_sales"
_DEMO_ZERO_SALES_ID = "white_tshirt_m_demo_zero_sales"

_SCENARIO_NORMAL = "normal"
_SCENARIO_DUPLICATE = "duplicate_f01"
_SCENARIO_QTY_CONFLICT = "qty_conflict_f01"
_SCENARIO_MIXED_SKU = "mixed_sku_f01"
_SCENARIO_MISSING_SALES = "missing_sales"
_SCENARIO_ZERO_SALES = "zero_sales"

_SCENARIO_SPECS: tuple[tuple[str, str], ...] = (
    (_SCENARIO_NORMAL, "正常补货"),
    (_SCENARIO_DUPLICATE, "在途货件完全重复"),
    (_SCENARIO_QTY_CONFLICT, "同号货件数量冲突"),
    (_SCENARIO_MIXED_SKU, "同号不同商品混装"),
    (_SCENARIO_MISSING_SALES, "近 30 天销量缺失"),
    (_SCENARIO_ZERO_SALES, "近30天真实零销量"),
)

_AUTO_REQ_ID_RE = re.compile(r"^REQ-(\d+)$")


@dataclass(frozen=True)
class _ProductOption:
    key: str
    label: str
    dot_text: str
    base_snapshot_id: str
    scenarios: dict[str, SkuReplenishmentSnapshot]


def _append_in_transit_demo_presets(
    base_snapshots: list[SkuReplenishmentSnapshot],
) -> list[SkuReplenishmentSnapshot]:
    """基于白色 M 码独立内存副本追加演示预设（3 个在途 + 1 个销量缺失，不修改原快照或磁盘 JSON）。"""
    result = list(base_snapshots)
    by_id = {snap.snapshot_id: snap for snap in base_snapshots}
    white = by_id.get(_WHITE_BASE_ID)
    red = by_id.get(_RED_BASE_ID)
    if white is None or red is None:
        return result

    f01 = next(
        (item for item in white.in_transit_shipments if item.shipment_id == "F01"),
        None,
    )
    if f01 is None:
        return result

    existing_ids = set(by_id.keys())
    red_sku = red.sku_key

    # 1) 在途货件完全重复：原样复制 F01（白 T 20 件），保留 F02
    if _DEMO_DUPLICATE_F01_ID not in existing_ids:
        dup_white = copy.deepcopy(white)
        dup_f01 = replace(
            copy.deepcopy(f01),
            note="【演示副本】原样复制 F01（白 T 20 件），用于演示同号重复去重",
        )
        result.append(
            replace(
                dup_white,
                snapshot_id=_DEMO_DUPLICATE_F01_ID,
                product_name="白色 M 码 T 恤【演示：在途货件完全重复】",
                description="演示预设 1：在白色样例基础上原样追加一行 F01（20 件），保留 F02（40 件）。",
                in_transit_shipments=(*dup_white.in_transit_shipments, dup_f01),
            )
        )

    # 2) 同号货件数量冲突：仅把副本 F01 数量改为 30 件，保留 F02
    if _DEMO_QTY_CONFLICT_F01_ID not in existing_ids:
        qty_white = copy.deepcopy(white)
        conflict_qty_f01 = replace(
            copy.deepcopy(f01),
            quantity=30,
            note="【演示副本】仅将 F01 数量改为 30 件，用于演示同号数量冲突",
        )
        result.append(
            replace(
                qty_white,
                snapshot_id=_DEMO_QTY_CONFLICT_F01_ID,
                product_name="白色 M 码 T 恤【演示：同号货件数量冲突】",
                description="演示预设 2：在白色样例基础上追加一行 F01（仅将数量改为 30 件），保留 F02（40 件）。",
                in_transit_shipments=(*qty_white.in_transit_shipments, conflict_qty_f01),
            )
        )

    # 3) 同号不同商品混装：仅将副本商品标识改为红色样例 SKU，仍为 20 件，保留 F02（按 D-2026-1226-04 四元组隔离）
    if _DEMO_MIXED_SKU_F01_ID not in existing_ids:
        mixed_white = copy.deepcopy(white)
        mixed_f01 = replace(
            copy.deepcopy(f01),
            sku_key=red_sku,
            note=(
                f"【演示副本】仅将商品标识改为红色样例 SKU（{red_sku}），仍为 20 件，"
                "用于演示同号不同商品四元组隔离（当前白色视角排除，不判冲突）"
            ),
        )
        result.append(
            replace(
                mixed_white,
                snapshot_id=_DEMO_MIXED_SKU_F01_ID,
                product_name="白色 M 码 T 恤【演示：同号不同商品混装】",
                description=(
                    f"演示预设 3：追加一行 F01（仅将商品标识改为 {red_sku}，仍为 20 件），保留 F02（40 件）；"
                    "按（店铺、仓库、货件号、SKU）四元组隔离去重，白色视角仅计入本商品 F01（20 件），排除其他 SKU 行。"
                ),
                in_transit_shipments=(*mixed_white.in_transit_shipments, mixed_f01),
            )
        )

    # 4) 近 30 天销量缺失：真正清空逐日销量与上市日（不再保留旧逐日记录），禁止补零或使用旧汇总兜底
    if _DEMO_MISSING_SALES_ID not in existing_ids:
        missing_sales_white = copy.deepcopy(white)
        result.append(
            replace(
                missing_sales_white,
                snapshot_id=_DEMO_MISSING_SALES_ID,
                product_name="白色 M 码 T 恤【演示：近30天销量缺失】",
                description="演示预设 4：逐日销量数据缺失（与真实零销量不同），保留其他业务字段，禁止补零或回退旧汇总。",
                sales=replace(
                    copy.deepcopy(missing_sales_white.sales),
                    net_sales_30d=None,
                    listed_on=None,
                    daily_sales=None,
                ),
            )
        )

    # 5) 近 30 天真实零销量：构造截至观察日的连续 30 天正常零销量逐日记录（非缺失、非缺货）
    if _DEMO_ZERO_SALES_ID not in existing_ids:
        zero_sales_white = copy.deepcopy(white)
        zero_end = zero_sales_white.as_of
        if zero_end is not None:
            zero_start = zero_end - timedelta(days=29)
            zero_daily = tuple(
                DailySalesRecord(
                    date=zero_start + timedelta(days=i),
                    ordered_qty=0,
                    cancelled_qty=0,
                    is_campaign_peak=False,
                    is_stockout=False,
                )
                for i in range(30)
            )
        else:
            zero_start = None
            zero_daily = ()
        result.append(
            replace(
                zero_sales_white,
                snapshot_id=_DEMO_ZERO_SALES_ID,
                product_name="白色 M 码 T 恤【演示：近30天真实零销量】",
                description="演示预设 5：连续 30 天正常在售零销量逐日记录（真实零销量，非缺失），保留其他业务字段。",
                sales=replace(
                    copy.deepcopy(zero_sales_white.sales),
                    net_sales_30d=0,
                    listed_on=zero_start,
                    daily_sales=zero_daily,
                ),
            )
        )

    return result


def _build_product_options(
    snapshots: list[SkuReplenishmentSnapshot],
) -> list[_ProductOption]:
    """将扁平快照列表组织为「商品 × 场景」目录，兼容仅注入单快照的场景。"""
    by_id = {snap.snapshot_id: snap for snap in snapshots}
    products: list[_ProductOption] = []

    if _WHITE_BASE_ID in by_id:
        white_scenarios: dict[str, SkuReplenishmentSnapshot] = {
            _SCENARIO_NORMAL: by_id[_WHITE_BASE_ID]
        }
        for sk, sid in (
            (_SCENARIO_DUPLICATE, _DEMO_DUPLICATE_F01_ID),
            (_SCENARIO_QTY_CONFLICT, _DEMO_QTY_CONFLICT_F01_ID),
            (_SCENARIO_MIXED_SKU, _DEMO_MIXED_SKU_F01_ID),
            (_SCENARIO_MISSING_SALES, _DEMO_MISSING_SALES_ID),
            (_SCENARIO_ZERO_SALES, _DEMO_ZERO_SALES_ID),
        ):
            if sid in by_id:
                white_scenarios[sk] = by_id[sid]
        products.append(
            _ProductOption(
                key="white",
                label="白色 M 码",
                dot_text="○",
                base_snapshot_id=_WHITE_BASE_ID,
                scenarios=white_scenarios,
            )
        )

    if _RED_BASE_ID in by_id:
        products.append(
            _ProductOption(
                key="red",
                label="红色小码",
                dot_text="🔴",
                base_snapshot_id=_RED_BASE_ID,
                scenarios={_SCENARIO_NORMAL: by_id[_RED_BASE_ID]},
            )
        )

    # 兼容测试注入非标准 snapshot_id 的单快照情况
    if not products and snapshots:
        first = snapshots[0]
        products.append(
            _ProductOption(
                key="custom_0",
                label=first.product_name,
                dot_text="○",
                base_snapshot_id=first.snapshot_id,
                scenarios={_SCENARIO_NORMAL: first},
            )
        )

    return products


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


def _build_params_signature(
    snapshot_id: str,
    lead_time_days: int,
    safety_days: int,
    budget_cny_value: float,
) -> tuple[str, int, int, str]:
    """生成用于检测参数/场景变更与旧结果过期状态的签名。"""
    return (
        snapshot_id,
        int(lead_time_days),
        int(safety_days),
        str(to_decimal(budget_cny_value)),
    )


def _sync_form_to_snapshot(snapshot: SkuReplenishmentSnapshot) -> None:
    """同步当前选中快照的默认参数，并按需推进自动请求标识。"""
    st.session_state["sc_selected_snapshot_id"] = snapshot.snapshot_id
    st.session_state["sc_lead_time_days"] = snapshot.rule.lead_time_days
    st.session_state["sc_safety_days"] = snapshot.rule.safety_days
    st.session_state["sc_budget_cny"] = float(snapshot.rule.budget_cny)
    _bump_request_id_if_needed()


def _on_select_product(product: _ProductOption) -> None:
    """切换商品时若当前场景不适用于新商品，则显式重置为正常补货并同步参数。"""
    st.session_state["sc_selected_product_key"] = product.key
    current_scenario = st.session_state.get("sc_selected_scenario_key", _SCENARIO_NORMAL)
    if current_scenario not in product.scenarios:
        current_scenario = _SCENARIO_NORMAL
    # 红色商品只有正常样例，切入红色时始终重置到正常补货
    if product.key == "red":
        current_scenario = _SCENARIO_NORMAL
    st.session_state["sc_selected_scenario_key"] = current_scenario
    _sync_form_to_snapshot(product.scenarios[current_scenario])


def _on_select_scenario(product: _ProductOption, scenario_key: str) -> None:
    """切换当前商品下的测试场景并同步对应快照参数。"""
    if scenario_key not in product.scenarios:
        return
    st.session_state["sc_selected_scenario_key"] = scenario_key
    _sync_form_to_snapshot(product.scenarios[scenario_key])


def _on_param_change() -> None:
    """主动修改交期、安全天数或预算后按需推进自动请求标识。"""
    _bump_request_id_if_needed()


def _on_reset_defaults(snapshot: SkuReplenishmentSnapshot) -> None:
    """恢复当前场景的默认参数。"""
    st.session_state["sc_lead_time_days"] = snapshot.rule.lead_time_days
    st.session_state["sc_safety_days"] = snapshot.rule.safety_days
    st.session_state["sc_budget_cny"] = float(snapshot.rule.budget_cny)
    _bump_request_id_if_needed()


def _on_auto_request_id_toggle() -> None:
    """重新开启自动请求标识时，若参数已相对上次试算变更，则推进到下一个可用标识。"""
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


_DAILY_SALES_ERROR_LABELS: dict[str, str] = {
    "cancelled_exceeds_ordered": "取消件数大于下单件数，违反非负净销量约束",
    "missing_field": "必填字段缺失或为空（null）",
    "duplicate_date": "出现重复销售日期，禁止静默覆盖或去重",
    "invalid_date": "销售日期格式非法或自然日不存在（期望 YYYY-MM-DD）",
    "invalid_listed_on": "上市日期格式非法或自然日不存在（期望 YYYY-MM-DD）",
    "invalid_quantity": "销量件数非合法非负整数（拒绝布尔值、小数、负数或非法文本）",
    "invalid_flag": "布尔标记未显式使用 true/false",
    "invalid_daily_sales_type": "每日销量数据结构类型非法",
}

_DAILY_SALES_FIELD_LABELS: dict[str, str] = {
    "date": "销售日期 (`date`)",
    "listed_on": "上市日期 (`listed_on`)",
    "ordered_qty": "下单件数 (`ordered_qty`)",
    "cancelled_qty": "取消件数 (`cancelled_qty`)",
    "is_campaign_peak": "活动峰值标记 (`is_campaign_peak`)",
    "is_stockout": "缺货标记 (`is_stockout`)",
    "daily_sales": "每日销量列表 (`daily_sales`)",
}


def _format_daily_sales_validation_error(
    exc: DailySalesValidationError,
    *,
    existing_draft_count: int,
) -> str:
    """将每日销量校验异常格式化为用户可读提示（不输出堆栈或原始响应载荷）。"""
    reason_label = _DAILY_SALES_ERROR_LABELS.get(exc.code, "每日销量数据校验未通过")
    lines = [
        "**每日销量数据校验失败，已停止加载与试算**",
        f"- 异常原因：{reason_label}（`{exc.code}`）",
    ]
    if exc.field:
        field_label = _DAILY_SALES_FIELD_LABELS.get(exc.field, f"`{exc.field}`")
        lines.append(f"- 异常字段：{field_label}")
    if exc.record_date:
        lines.append(f"- 异常日期：`{exc.record_date}`")
    if exc.record_index is not None:
        lines.append(f"- 记录位置：第 {exc.record_index + 1} 条（索引 `{exc.record_index}`）")
    draft_note = (
        f"（当前已保留 {existing_draft_count} 条模拟草稿）"
        if existing_draft_count > 0
        else ""
    )
    lines.append(
        "- 核实提示：请核实并修正原始每日销量数据后重新运行页面"
        "（禁止补零、跳过错误记录或回退旧汇总）；"
        f"本次已阻止试算，未新增或覆盖任何模拟草稿，亦不展示旧试算结果{draft_note}。"
    )
    return "\n".join(lines)


def _ensure_session_state() -> (
    tuple[
        ReplenishmentSimulationService,
        list[SkuReplenishmentSnapshot],
        list[_ProductOption],
        _ProductOption,
        str,
        SkuReplenishmentSnapshot,
    ]
    | None
):
    """初始化当前会话独立的仓储、应用服务、商品场景选择与表单参数。

    若快照 JSON 读取触发 DailySalesValidationError，则在页面边界精确提示并中止初始化，
    不缓存失败仓储、不修改已有草稿、不展示旧试算结果；修复数据重跑即可自动恢复。
    """
    if "sc_snapshot_repo" not in st.session_state:
        try:
            st.session_state["sc_snapshot_repo"] = JsonFileReplenishmentSnapshotRepository()
        except DailySalesValidationError as exc:
            st.session_state["sc_last_result"] = None
            st.session_state["sc_last_result_params_signature"] = None
            existing_drafts = (
                st.session_state["sc_draft_repo"].count()
                if "sc_draft_repo" in st.session_state
                else 0
            )
            st.error(
                _format_daily_sales_validation_error(
                    exc,
                    existing_draft_count=existing_drafts,
                )
            )
            return None
    if "sc_draft_repo" not in st.session_state:
        st.session_state["sc_draft_repo"] = InMemoryReplenishmentDraftRepository()
    if "sc_service" not in st.session_state:
        st.session_state["sc_service"] = ReplenishmentSimulationService(
            draft_repository=st.session_state["sc_draft_repo"],
            snapshot_repository=st.session_state["sc_snapshot_repo"],
        )

    service: ReplenishmentSimulationService = st.session_state["sc_service"]
    snapshots = _append_in_transit_demo_presets(service.list_snapshots())
    if not snapshots:
        raise RuntimeError("未加载到任何补货演示数据快照，请检查 config/demo_replenishment_snapshots.json")

    products = _build_product_options(snapshots)
    product_map = {p.key: p for p in products}

    if (
        "sc_selected_product_key" not in st.session_state
        or st.session_state["sc_selected_product_key"] not in product_map
    ):
        st.session_state["sc_selected_product_key"] = products[0].key
    current_product = product_map[st.session_state["sc_selected_product_key"]]

    if (
        "sc_selected_scenario_key" not in st.session_state
        or st.session_state["sc_selected_scenario_key"] not in current_product.scenarios
    ):
        st.session_state["sc_selected_scenario_key"] = _SCENARIO_NORMAL
    current_scenario_key = st.session_state["sc_selected_scenario_key"]
    current_snapshot = current_product.scenarios[current_scenario_key]

    st.session_state["sc_selected_snapshot_id"] = current_snapshot.snapshot_id
    if "sc_lead_time_days" not in st.session_state:
        st.session_state["sc_lead_time_days"] = current_snapshot.rule.lead_time_days
    if "sc_safety_days" not in st.session_state:
        st.session_state["sc_safety_days"] = current_snapshot.rule.safety_days
    if "sc_budget_cny" not in st.session_state:
        st.session_state["sc_budget_cny"] = float(current_snapshot.rule.budget_cny)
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

    return (
        service,
        snapshots,
        products,
        current_product,
        current_scenario_key,
        current_snapshot,
    )


def _format_cny_symbol(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"¥{value:,.2f}"


def _next_step_guidance(stop_reason: StopReason | None) -> str:
    mapping = {
        StopReason.MISSING_SALES: "请核对逐日销量数据、上市日与合格自然窗口后重试。",
        StopReason.INVALID_SALES: "请核对逐日销量记录类型、整件口径及上市日后重试。",
        StopReason.NEGATIVE_INVENTORY: "请核对并修正负库存记录后重试。",
        StopReason.INVALID_INVENTORY: "请核对可售库存整件口径后重试。",
        StopReason.INVALID_CARTON: "请核对正整数箱规配置后重试。",
        StopReason.MISSING_KEY_DATE: "请核对缺失或无效的日期字段后重试。",
        StopReason.INVALID_IN_TRANSIT: "请核对在途货件编号与类型后重试。",
        StopReason.IN_TRANSIT_CONFLICT: "请核对同一店铺、仓库、货件号及商品的在途明细后重试。",
        StopReason.BUDGET_CONFLICT: "请提高预算上限或调整试算参数后重试（不自动减量）。",
        StopReason.INVALID_RULE_PARAMETER: "请核对币种（仅支持 CNY）与规则参数后重试。",
        StopReason.IDEMPOTENCY_CONFLICT: "请切换新的请求标识后再试算，或恢复原参数重试。",
    }
    return mapping.get(stop_reason, "请核对输入数据后重试。")


def _base_display_title(snapshot: SkuReplenishmentSnapshot) -> str:
    """去掉演示后缀，右侧主标题保留简洁的商品名称。"""
    return re.sub(r"【演示：.*?】", "", snapshot.product_name).strip() or snapshot.product_name


def _render_result_card(
    result: ReplenishmentSimulationResult | None,
    *,
    is_stale: bool,
) -> None:
    """渲染待试算、浅绿成功卡或浅红停止卡。"""
    if result is None:
        st.markdown(
            """
            <div class="wb-pending-card">
                <div class="wb-pending-title">待试算</div>
                <p class="wb-pending-desc">
                    请确认左侧商品、测试场景与参数后点击「试算补货」。当前为本地模拟试算，未下单。
                </p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    if is_stale:
        st.warning(
            "参数或场景已变更，下方展示的是上一次试算的旧结果（已过期）。"
            "请点击「试算补货」重新计算。"
        )

    calc = result.calculation
    if calc.status == CalculationStatus.OK:
        assert calc.suggested_qty is not None and calc.suggested_cartons is not None
        assert calc.cargo_value_cny is not None
        remaining_budget = calc.budget_cny - calc.cargo_value_cny
        if result.is_idempotent_replay and result.draft is not None:
            draft_note = (
                f"幂等命中：复用模拟草稿 {result.draft.draft_id}，未重复创建草稿"
                f"（当前共 {result.draft_count} 份）。"
            )
        elif result.draft_created and result.draft is not None:
            draft_note = f"已生成 {result.draft_count} 份模拟草稿（本次新增 {result.draft.draft_id}）。"
        elif calc.suggested_qty == 0:
            draft_note = "净缺口为 0，无需补货，未创建模拟草稿。"
        else:
            draft_note = f"当前共 {result.draft_count} 份模拟草稿。"

        st.markdown(
            f"""
            <div class="wb-ok-card">
                <div class="wb-ok-grid">
                    <div>
                        <div class="wb-ok-kpi-label">建议补货</div>
                        <div class="wb-ok-kpi-value">{calc.suggested_qty} 件</div>
                    </div>
                    <div>
                        <div class="wb-ok-kpi-label">整箱数量</div>
                        <div class="wb-ok-kpi-value">{calc.suggested_cartons} 箱</div>
                    </div>
                    <div>
                        <div class="wb-ok-kpi-label">预计货值</div>
                        <div class="wb-ok-kpi-value">{_format_cny_symbol(calc.cargo_value_cny)}</div>
                    </div>
                </div>
                <p class="wb-ok-note">
                    预计货值 {html.escape(format_cny(calc.cargo_value_cny))}，预算内（上限 {html.escape(format_cny(calc.budget_cny))}），剩余额度 {html.escape(format_cny(remaining_budget))}。
                    {html.escape(draft_note)} 模拟试算，未下单。
                </p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        if result.is_idempotent_replay and result.draft is not None:
            st.info(
                f"请求标识 `{result.idempotency_key}` 原样重试，已直接返回既有模拟草稿 "
                f"`{result.draft.draft_id}`，未重复创建草稿（当前会话草稿数：{result.draft_count}）。"
            )
        return

    # 停止状态：使用 st.error 本身并美化为浅红卡片，避免出现双层红框重复
    stop_code = calc.stop_reason.value if calc.stop_reason else "unknown"
    reason_label = calc.stop_reason_label or "触发停止条件"
    next_hint = _next_step_guidance(calc.stop_reason)
    st.error(
        f"**已停止试算（{stop_code}｜{reason_label}）**\n\n"
        f"{calc.stop_message}\n\n"
        f"{next_hint} 模拟试算，未下单；本次未新增或覆盖草稿（当前会话草稿数：{result.draft_count}）。"
    )

    # 超预算停止时保留原有试算对照值（不伪造、不隐瞒，也不减量）
    if (
        calc.stop_reason == StopReason.BUDGET_CONFLICT
        and calc.suggested_qty is not None
        and calc.suggested_cartons is not None
        and calc.cargo_value_cny is not None
    ):
        over_amount = calc.cargo_value_cny - calc.budget_cny
        st.markdown(
            f"""
            <div class="wb-conflict-compare">
                <span>超预算试算对照值（未建草稿）：</span>
                <span>建议补货 <strong>{calc.suggested_qty} 件</strong></span>
                <span>整箱数量 <strong>{calc.suggested_cartons} 箱</strong></span>
                <span>预计货值 <strong>{html.escape(format_cny(calc.cargo_value_cny))}</strong></span>
                <span>预算上限 <strong>{html.escape(format_cny(calc.budget_cny))}</strong></span>
                <span>超出预算 <strong>{html.escape(format_cny(over_amount))}</strong></span>
            </div>
            """,
            unsafe_allow_html=True,
        )


def _render_calculation_basis(
    snapshot: SkuReplenishmentSnapshot,
    result: ReplenishmentSimulationResult | None,
) -> None:
    """展示计算依据公式条与完整规则说明（试算前与停止态亦展示已知库存与规则）。"""
    st.markdown('<div class="wb-section-heading">计算依据</div>', unsafe_allow_html=True)

    calc = result.calculation if result is not None else None
    target_inv_text = (
        f"{calc.target_inventory_display} 件"
        if calc is not None and calc.target_inventory is not None
        else "—"
    )
    on_hand_text = f"{snapshot.inventory.on_hand_available} 件"
    fba_text = f"{snapshot.inventory.fba_available} 件"
    in_transit_text = (
        f"{calc.effective_in_transit} 件"
        if calc is not None and calc.effective_in_transit is not None
        else "—"
    )
    net_gap_text = (
        f"{calc.net_gap_display} 件"
        if calc is not None and calc.net_gap is not None
        else "—"
    )

    st.markdown(
        f"""
        <div class="wb-equation-row">
            <div class="wb-eq-term">
                <span class="wb-eq-label">目标库存</span>
                <span class="wb-eq-value">{html.escape(target_inv_text)}</span>
            </div>
            <span class="wb-eq-op">−</span>
            <div class="wb-eq-term">
                <span class="wb-eq-label">本地可售</span>
                <span class="wb-eq-value">{html.escape(on_hand_text)}</span>
            </div>
            <span class="wb-eq-op">−</span>
            <div class="wb-eq-term">
                <span class="wb-eq-label">亚马逊仓可售</span>
                <span class="wb-eq-value">{html.escape(fba_text)}</span>
            </div>
            <span class="wb-eq-op">−</span>
            <div class="wb-eq-term">
                <span class="wb-eq-label">有效在途</span>
                <span class="wb-eq-value">{html.escape(in_transit_text)}</span>
            </div>
            <span class="wb-eq-op">=</span>
            <div class="wb-eq-term">
                <span class="wb-eq-label">净缺口</span>
                <span class="wb-eq-value">{html.escape(net_gap_text)}</span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    unit_cost_text = format_cny(snapshot.rule.unit_cost_cny)
    if calc is not None and calc.target_arrival_date is not None and calc.daily_avg_sales is not None:
        win_range = (
            f"{calc.sales_window_start_date.isoformat()} 至 {calc.sales_window_end_date.isoformat()}"
            if calc.sales_window_start_date and calc.sales_window_end_date
            else "—"
        )
        fallback_tag = "（新品不足 7 天兜底）" if calc.sales_is_new_product_fallback else ""
        meta = (
            f"目标到仓日 {calc.target_arrival_date.isoformat()}（在途按预计到达日 ≤ 目标到仓日判定，预计可售日仅作展示），"
            f"销量窗口 {win_range}（自然 {calc.sales_window_days} 天{fallback_tag}，有效 {calc.sales_valid_days} 天，"
            f"剔除 {calc.sales_excluded_days} 天，有效净销量 {calc.sales_valid_net_sales} 件），"
            f"日均销量 {calc.daily_avg_sales_display} 件/天。"
        )
    elif calc is not None and calc.status == CalculationStatus.STOP:
        meta = (
            f"观察日 {snapshot.as_of.isoformat() if snapshot.as_of else '缺失'}，"
            "在途按预计到达日判定（预计可售日仅作展示），前置校验已停止，未计算目标到仓日与日均销量。"
        )
    else:
        meta = (
            f"观察日 {snapshot.as_of.isoformat() if snapshot.as_of else '缺失'}，"
            "在途按预计到达日判定（预计可售日仅作展示），待按最长合格自然窗口计算目标到仓日与日均销量。"
        )

    if calc is not None and calc.net_gap is not None and calc.suggested_cartons is not None:
        if calc.net_gap == 0:
            rounding = (
                f"净缺口为 0 件，不触发最低起订量 {snapshot.rule.moq} 件，"
                f"箱规 {snapshot.rule.carton_qty} 件/箱，单价 {unit_cost_text}。"
            )
        else:
            cmp_word = (
                "高于"
                if calc.net_gap > snapshot.rule.moq
                else ("等于" if calc.net_gap == snapshot.rule.moq else "低于")
            )
            rounding = (
                f"缺口 {calc.net_gap_display} 件，{cmp_word}起订量 {snapshot.rule.moq} 件；"
                f"每箱 {snapshot.rule.carton_qty} 件，向上取整为 {calc.suggested_cartons} 箱"
                f"（{calc.suggested_qty} 件），单价 {unit_cost_text}。"
            )
    else:
        rounding = (
            f"最低起订量 {snapshot.rule.moq} 件，箱规 {snapshot.rule.carton_qty} 件/箱，"
            f"单价 {unit_cost_text}。"
        )

    st.markdown(
        f'<p class="wb-basis-note">{html.escape(meta)} {html.escape(rounding)}</p>',
        unsafe_allow_html=True,
    )


def _render_detail_tabs(
    snapshot: SkuReplenishmentSnapshot,
    result: ReplenishmentSimulationResult | None,
    drafts: list,
    *,
    is_stale: bool,
) -> None:
    """展示在途货件、库存明细、模拟草稿三个标签页（试算前也可查看原始数据）。"""
    tab_transit, tab_inventory, tab_drafts = st.tabs(["在途货件", "库存明细", "模拟草稿"])

    with tab_transit:
        st.caption(
            "判定口径：按「预计到达日 ≤ 目标到仓日」计入有效在途；"
            "「预计可售日」仅作展示，两字段不互相兜底（到达日缺失或无效受控停止，可售日缺失或无效仅提示）。"
        )
        calc = result.calculation if result is not None else None
        has_eval = (
            calc is not None
            and not is_stale
            and len(calc.in_transit_evaluations) > 0
        )
        if has_eval:
            assert calc is not None
            av_warnings = [
                f"{item.shipment_id}：{item.reason}"
                for item in calc.in_transit_evaluations
                if "提示：预计可售日" in item.reason
            ]
            if av_warnings:
                st.info(
                    "预计可售日提示（不影响按预计到达日计算的抵扣结果）：" + "；".join(av_warnings)
                )
            st.dataframe(
                build_in_transit_evaluation_rows(calc.in_transit_evaluations),
                width="stretch",
                hide_index=True,
            )
            reason_lines = "".join(
                f"<div><strong>{html.escape(item.shipment_id)}</strong>：{html.escape(item.reason)}</div>"
                for item in calc.in_transit_evaluations
            )
            st.markdown(f'<div class="wb-reason-list">{reason_lines}</div>', unsafe_allow_html=True)
            if snapshot.in_transit_shipments:
                with st.expander(
                    f"查看原始在途货件快照（{len(snapshot.in_transit_shipments)} 条）",
                    expanded=False,
                ):
                    st.dataframe(
                        build_raw_in_transit_rows(snapshot.in_transit_shipments),
                        width="stretch",
                        hide_index=True,
                    )
        elif snapshot.in_transit_shipments:
            judgment = "待试算" if result is None else ("待重新试算" if is_stale else "未计算")
            st.dataframe(
                build_raw_in_transit_rows(
                    snapshot.in_transit_shipments,
                    judgment_label=judgment,
                ),
                width="stretch",
                hide_index=True,
            )
        else:
            st.info("当前样例无在途货件记录。")

    with tab_inventory:
        st.caption("净缺口仅扣减本地可售与亚马逊仓可售库存，不重复扣减预留或不可用量。")
        st.dataframe(
            build_inventory_fact_rows(snapshot.inventory),
            width="stretch",
            hide_index=True,
        )

    with tab_drafts:
        st.caption(
            f"当前会话共 {len(drafts)} 条模拟草稿（仅在当前浏览器会话内存有效，"
            "不同会话互相隔离，重启后清空；模拟试算，未下单）。"
        )
        if drafts:
            st.dataframe(
                build_draft_table_rows(drafts),
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption("当前会话暂无模拟草稿（触发停止条件或净缺口为 0 时均不新建草稿）。")


def render_replenishment_tab() -> None:
    """渲染补货测试工作台（左 30% 操作区，右 70% 结果与明细区）。"""
    session_state = _ensure_session_state()
    if session_state is None:
        return
    (
        service,
        _snapshots,
        products,
        current_product,
        current_scenario_key,
        current_snapshot,
    ) = session_state

    inject_selection_highlight_styles(
        selected_product_key=current_product.key,
        selected_scenario_key=current_scenario_key,
    )

    left_col, right_col = st.columns([3, 7], gap="small")

    with left_col:
        with st.container(key="sc_left_rail"):
            # 1. 商品选择
            st.markdown('<div class="wb-rail-heading">选择商品</div>', unsafe_allow_html=True)
            prod_cols = st.columns(max(1, len(products)), gap="small")
            for col, product in zip(prod_cols, products):
                is_selected = product.key == current_product.key
                prefix = (
                    "●"
                    if product.key == "red"
                    else ("◉" if is_selected else "○")
                )
                dot_label = f"{prefix} {product.label}"
                col.button(
                    dot_label,
                    key=f"sc_product_btn_{product.key}",
                    width="stretch",
                    on_click=_on_select_product,
                    args=(product,),
                )

            # 2. 常显测试场景（禁用不可用场景并说明原因）
            st.markdown(
                '<div class="wb-rail-heading wb-rail-heading-tight">测试场景</div>',
                unsafe_allow_html=True,
            )
            for scenario_key, scenario_label in _SCENARIO_SPECS:
                is_available = scenario_key in current_product.scenarios
                is_active = is_available and scenario_key == current_scenario_key
                marker = "◉" if is_active else "○"
                if is_available:
                    btn_text = f"{marker}  {scenario_label}"
                elif current_product.key == "red":
                    btn_text = f"{marker}  {scenario_label}（仅白色可用）"
                else:
                    btn_text = f"{marker}  {scenario_label}（当前快照未加载）"
                st.button(
                    btn_text,
                    key=f"sc_scenario_btn_{scenario_key}",
                    width="stretch",
                    disabled=not is_available,
                    on_click=_on_select_scenario,
                    args=(current_product, scenario_key),
                )

            # 3. 逐行试算参数 + 恢复默认
            param_head_left, param_head_right = st.columns([1.2, 1.0])
            param_head_left.markdown(
                '<div class="wb-rail-heading wb-rail-heading-tight">试算参数</div>',
                unsafe_allow_html=True,
            )
            param_head_right.button(
                "恢复默认",
                key="sc_reset_defaults_btn",
                on_click=_on_reset_defaults,
                args=(current_snapshot,),
            )

            p1_l, p1_r = st.columns([1.0, 1.15], gap="small")
            p1_l.markdown('<div class="wb-param-label">交期（天）</div>', unsafe_allow_html=True)
            lead_time_days = p1_r.number_input(
                "交期（天）",
                min_value=0,
                max_value=365,
                step=1,
                key="sc_lead_time_days",
                label_visibility="collapsed",
                on_change=_on_param_change,
            )

            p2_l, p2_r = st.columns([1.0, 1.15], gap="small")
            p2_l.markdown('<div class="wb-param-label">安全天数（天）</div>', unsafe_allow_html=True)
            safety_days = p2_r.number_input(
                "安全天数（天）",
                min_value=0,
                max_value=365,
                step=1,
                key="sc_safety_days",
                label_visibility="collapsed",
                on_change=_on_param_change,
            )

            p3_l, p3_r = st.columns([1.0, 1.15], gap="small")
            p3_l.markdown('<div class="wb-param-label">预算上限（元）</div>', unsafe_allow_html=True)
            budget_cny = p3_r.number_input(
                "预算上限（元）",
                min_value=0.0,
                step=100.0,
                format="%.2f",
                key="sc_budget_cny",
                label_visibility="collapsed",
                on_change=_on_param_change,
            )

            # 4. 绿色主试算按钮
            run_clicked = st.button(
                "试算补货",
                key="sc_run_simulation_btn",
                type="primary",
                width="stretch",
            )

            # 5. 折叠的请求编号与查重设置（保留全部原逻辑）
            with st.container(key="sc_req_expander"):
                with st.expander("请求编号与查重设置", expanded=False):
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

    # 处理试算点击
    current_signature = _build_params_signature(
        current_snapshot.snapshot_id,
        int(lead_time_days),
        int(safety_days),
        float(budget_cny),
    )

    submit_error: str | None = None
    if run_clicked:
        cleaned_key = str(request_id).strip()
        if not cleaned_key:
            submit_error = "请求标识（幂等键）不能为空，请填写后再点击「试算补货」。"
        else:
            command = SimulateReplenishmentCommand(
                idempotency_key=cleaned_key,
                snapshot=current_snapshot,
                lead_time_days_override=int(lead_time_days),
                safety_days_override=int(safety_days),
                budget_cny_override=to_decimal(budget_cny),
            )
            result = service.simulate(command)
            st.session_state["sc_last_result"] = result
            st.session_state["sc_last_result_params_signature"] = current_signature
            st.session_state["sc_submitted_keys"].add(cleaned_key)

    last_result: ReplenishmentSimulationResult | None = st.session_state.get("sc_last_result")
    last_sig = st.session_state.get("sc_last_result_params_signature")
    is_stale = last_result is not None and last_sig != current_signature
    drafts = service.list_drafts()

    with right_col:
        with st.container(key="sc_right_canvas"):
            # 顶部商品标题与基础事实摘要
            display_title = _base_display_title(current_snapshot)
            scenario_label = dict(_SCENARIO_SPECS).get(current_scenario_key, "")
            demo_pill_html = (
                f'<span class="wb-demo-pill">演示：{html.escape(scenario_label)}</span>'
                if current_scenario_key != _SCENARIO_NORMAL
                else ""
            )
            as_of_text = (
                current_snapshot.as_of.isoformat()
                if current_snapshot.as_of is not None
                else "缺失"
            )
            if current_snapshot.sales.daily_sales is None or len(current_snapshot.sales.daily_sales) == 0:
                sales_html = '<span class="wb-fact-missing">缺失</span>'
            elif (
                last_result is not None
                and not is_stale
                and last_result.calculation.sales_valid_net_sales is not None
                and last_result.calculation.sales_window_days is not None
            ):
                calc_now = last_result.calculation
                sales_html = (
                    f"<strong>{calc_now.sales_valid_net_sales} 件</strong>"
                    f"（自然 {calc_now.sales_window_days} 天 / 有效 {calc_now.sales_valid_days} 天）"
                )
            else:
                listed_text = (
                    current_snapshot.sales.listed_on.isoformat()
                    if current_snapshot.sales.listed_on is not None
                    else "缺失"
                )
                sales_html = (
                    f"<strong>{len(current_snapshot.sales.daily_sales)} 条逐日记录</strong>"
                    f"（上市日 {html.escape(listed_text)}）"
                )

            st.markdown(
                f"""
                <div class="wb-product-header">
                    <h2 class="wb-product-title">{html.escape(display_title)}{demo_pill_html}</h2>
                    <div class="wb-asof">观察日 {html.escape(as_of_text)}</div>
                </div>
                <div class="wb-fact-strip">
                    <span>店铺 <strong>{html.escape(current_snapshot.store_id)}</strong></span>
                    <span class="wb-fact-sep">/</span>
                    <span>仓库 <strong>{html.escape(current_snapshot.warehouse_id)}</strong></span>
                    <span class="wb-fact-sep">/</span>
                    <span>自然窗口销量 {sales_html}</span>
                </div>
                """,
                unsafe_allow_html=True,
            )

            if submit_error is not None:
                st.error(submit_error)
            else:
                _render_result_card(last_result, is_stale=is_stale)

            _render_calculation_basis(current_snapshot, None if is_stale else last_result)

            _render_detail_tabs(
                current_snapshot,
                last_result,
                drafts,
                is_stale=is_stale,
            )

            # 自然销量窗口选择与剔除明细折叠区
            if last_result is not None and not is_stale:
                calc_win = last_result.calculation
                if calc_win.sales_window_evaluations or calc_win.sales_cleaning_items:
                    with st.expander("查看自然销量窗口选择与逐日清洗明细", expanded=False):
                        if calc_win.sales_window_evaluations:
                            eval_lines = "".join(
                                f"<li><strong>{ev.window_days} 天</strong>"
                                f"（{'合格选中' if ev.qualified else (ev.rejection_reason.value if ev.rejection_reason else '淘汰')}）："
                                f"{html.escape(ev.reason_text)}</li>"
                                for ev in calc_win.sales_window_evaluations
                            )
                            st.markdown(f"<ul>{eval_lines}</ul>", unsafe_allow_html=True)
                        excluded_items = [
                            it for it in calc_win.sales_cleaning_items if not it.is_valid
                        ]
                        if excluded_items:
                            excl_lines = "".join(
                                f"<li>{it.date.isoformat()}：{html.escape(it.reason_text)}</li>"
                                for it in excluded_items
                            )
                            st.markdown(
                                f"<div><strong>已剔除自然日（{len(excluded_items)} 天）：</strong></div><ul>{excl_lines}</ul>",
                                unsafe_allow_html=True,
                            )

            # 完整计算过程与请求记录折叠区
            with st.expander("查看完整计算过程与请求记录", expanded=False):
                req_now = str(st.session_state.get("sc_request_id_input", ""))
                auto_mode = "开启" if st.session_state.get("sc_auto_request_id", True) else "关闭"
                st.caption(
                    f"当前待提交请求标识：`{req_now}`｜参数变更自动新编号：{auto_mode}｜"
                    f"当前场景快照标识：`{current_snapshot.snapshot_id}`"
                )
                if last_result is not None:
                    draft_status = (
                        f"{last_result.draft.draft_id}"
                        if last_result.draft is not None
                        else "未创建草稿"
                    )
                    st.caption(
                        f"上次试算请求标识：`{last_result.idempotency_key}`｜草稿：`{draft_status}`｜"
                        f"当前会话草稿总数：{last_result.draft_count}"
                    )
                    steps_html = "".join(
                        f"<li>{html.escape(step)}</li>"
                        for step in last_result.calculation.calculation_steps
                    )
                    st.markdown(f'<ul class="step-list">{steps_html}</ul>', unsafe_allow_html=True)
                else:
                    st.caption("尚未执行试算；点击「试算补货」后可在此展开查看完整计算步骤。")
