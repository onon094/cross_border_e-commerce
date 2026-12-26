"""单商品补货确定性计算内核（领域服务）。

核心原则：
1. 纯确定性 Python 规则计算，绝不调用大模型、数据库或外部网络；
2. 禁止按商品名或样例名硬编码结果，所有结论严格由输入快照推导；
3. 中间数量运算采用精确分数（Fraction），不得提前取整；
4. 金额计算采用十进制定点数（Decimal），币种固定为人民币（CNY）；
5. 遵循 FR-019、FR-020、FR-021：计算前、在途核验、取整后均执行停止条件检测，遇阻即停。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    DailySalesValidationError,
    InTransitEvaluationItem,
    InTransitShipment,
    ReplenishmentCalculation,
    SkuReplenishmentSnapshot,
    StopReason,
    format_exact_quantity,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.sales_window_selection import (
    SalesWindowFailureReason,
    SalesWindowSelectionStatus,
    select_longest_sales_window,
)
from ecommerce_agent_platform.share.money import CURRENCY_CNY, format_cny, to_decimal

CONFIRMED_STATUS = "confirmed"
DEMO_SALES_WINDOW_DAYS = 30


def _normalize_status(status: str) -> str:
    """统一标准化在途货件状态文本。"""
    return status.strip().lower()


def _display_shipment_id(raw_shipment_id: Any) -> str:
    """仅用于排除明细与错误提示的安全展示，禁止猜补编号或将非法值变为有效编号。"""
    if isinstance(raw_shipment_id, (bool, dict, list)):
        return f"非法编号({type(raw_shipment_id).__name__}:{raw_shipment_id!r})"
    if not isinstance(raw_shipment_id, str) or not raw_shipment_id.strip():
        return "缺失/空白编号"
    return raw_shipment_id.strip()


def _is_valid_date(value: Any) -> bool:
    """判断输入是否为严格合法的 date 对象（排除 datetime 及非法文本/假值）。"""
    return isinstance(value, date) and not isinstance(value, datetime)


def _available_date_hint(value: Any) -> str:
    """仅生成预计可售日展示提示，绝不阻断或改变按预计到达日执行的抵扣判定。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return "；提示：预计可售日缺失（待核实），仅作展示，不影响按预计到达日判断"
    if not _is_valid_date(value):
        return f"；提示：预计可售日无效（待核实：{value!r}），仅作展示，不影响按预计到达日判断"
    return f"（预计可售日 {value.isoformat()}，仅作展示）"


def _is_finite_negative_number(value: Any) -> bool:
    """判断可售库存输入是否为有限负数（含负整数、负小数如 -0.5、负 Decimal 或负数字文本），排除布尔值。"""
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, int):
        return value < 0
    if isinstance(value, float):
        return math.isfinite(value) and value < 0
    if isinstance(value, Decimal):
        return value.is_finite() and value < 0
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return False
        try:
            dec = Decimal(stripped)
        except InvalidOperation:
            return False
        return dec.is_finite() and dec < 0
    return False


def _build_stopped_result(
    snapshot: SkuReplenishmentSnapshot,
    *,
    stop_reason: StopReason,
    stop_message: str,
    steps: list[str],
    target_arrival_date: date | None = None,
    daily_avg_sales: Fraction | None = None,
    target_inventory: Fraction | None = None,
    effective_in_transit: int | None = None,
    in_transit_evaluations: tuple[InTransitEvaluationItem, ...] = (),
    net_gap: Fraction | None = None,
    suggested_cartons: int | None = None,
    suggested_qty: int | None = None,
    cargo_value_cny: Decimal | None = None,
    sales_window_start_date: date | None = None,
    sales_window_end_date: date | None = None,
    sales_window_days: int | None = None,
    sales_valid_days: int | None = None,
    sales_valid_net_sales: int | None = None,
    sales_excluded_days: int | None = None,
    sales_is_new_product_fallback: bool = False,
    sales_window_failure_reason: str | None = None,
    sales_cleaning_items: tuple[Any, ...] = (),
    sales_window_evaluations: tuple[Any, ...] = (),
) -> ReplenishmentCalculation:
    """构造带完整上下文与中文说明的停止结果。"""
    return ReplenishmentCalculation(
        sku_key=snapshot.sku_key,
        product_name=snapshot.product_name,
        store_id=snapshot.store_id,
        warehouse_id=snapshot.warehouse_id,
        as_of=snapshot.as_of,
        status=CalculationStatus.STOP,
        stop_reason=stop_reason,
        stop_message=stop_message,
        target_arrival_date=target_arrival_date,
        net_sales_30d=snapshot.sales.net_sales_30d,
        window_days=(
            sales_window_days if sales_window_days is not None else snapshot.sales.window_days
        ),
        lead_time_days=snapshot.rule.lead_time_days,
        safety_days=snapshot.rule.safety_days,
        daily_avg_sales=daily_avg_sales,
        target_inventory=target_inventory,
        on_hand_available=snapshot.inventory.on_hand_available,
        fba_available=snapshot.inventory.fba_available,
        reserved=snapshot.inventory.reserved,
        unavailable=snapshot.inventory.unavailable,
        effective_in_transit=effective_in_transit,
        in_transit_evaluations=in_transit_evaluations,
        net_gap=net_gap,
        moq=snapshot.rule.moq,
        carton_qty=snapshot.rule.carton_qty,
        suggested_cartons=suggested_cartons,
        suggested_qty=suggested_qty,
        unit_cost_cny=to_decimal(snapshot.rule.unit_cost_cny),
        budget_cny=to_decimal(snapshot.rule.budget_cny),
        cargo_value_cny=cargo_value_cny,
        currency=snapshot.rule.currency,
        calculation_steps=tuple(steps),
        listed_on=snapshot.sales.listed_on,
        sales_window_start_date=sales_window_start_date,
        sales_window_end_date=sales_window_end_date,
        sales_window_days=sales_window_days,
        sales_valid_days=sales_valid_days,
        sales_valid_net_sales=sales_valid_net_sales,
        sales_excluded_days=sales_excluded_days,
        sales_is_new_product_fallback=sales_is_new_product_fallback,
        sales_window_failure_reason=sales_window_failure_reason,
        sales_cleaning_items=sales_cleaning_items,
        sales_window_evaluations=sales_window_evaluations,
    )


def _evaluate_in_transit(
    snapshot: SkuReplenishmentSnapshot,
    target_arrival_date: date,
) -> tuple[int | None, tuple[InTransitEvaluationItem, ...], StopReason | None, str | None]:
    """按 FR-021 及 D-2026-1226-04 评估在途货件并输出逐条判定明细。

    规则：
    1. 先排除明确非当前 SKU 的货件，保留明细与排除原因（即使缺店仓或编号异常也不阻断当前商品）；
    2. 当前 SKU 的货件若缺少或未填写有效店铺/仓库（含 null、空串、纯空格、非文本），
       按既有 invalid_in_transit 受控停止，提示待核实、不冒猜，不从快照猜填默认值；
    3. 排除非当前店铺、非当前仓库的货件，保留明细与排除原因（编号异常仅作安全展示，不阻断当前范围）；
    4. 仅对当前范围内货件执行原货件号校验（拦截布尔/对象/数组/缺失/空白并去除首尾空格）；
    5. 在当前范围（店、仓、货件号、SKU）内按四元组 (store_id, warehouse_id, shipment_id, sku_key)
       执行去重与冲突检测（与记录顺序无关）：业务字段（数量、归一化状态、预计到达日）一致且不存在两个有效但不同的预计可售日时仅计一次，
       备注差异不冲突，重复同步中缺失/非法可售日仅提示不触发冲突且不回填到达日；
       数量、状态、到达日或两个有效可售日不同仍按 in_transit_conflict 停止并提示待核实；
    6. 保留负数数量、未确认排除；按预计到达日（estimated_arrival_date）<= 目标到仓日判定，
       已确认货件到达日缺失或非法时受控停止（禁止回退到可售日），可售日缺失或非法仅提示。
    """
    evaluations: list[InTransitEvaluationItem] = []
    seen_by_key: dict[tuple[str, str, str, str], InTransitShipment] = {}
    # 单独记录同四元组首个合法预计可售日，确保中间插入的缺失/非法可售日不会掩盖前后两个有效不同日期的冲突
    seen_valid_available_date_by_key: dict[tuple[str, str, str, str], date] = {}
    effective_total = 0
    snapshot_store_id = (
        snapshot.store_id.strip() if isinstance(snapshot.store_id, str) else snapshot.store_id
    )
    snapshot_warehouse_id = (
        snapshot.warehouse_id.strip()
        if isinstance(snapshot.warehouse_id, str)
        else snapshot.warehouse_id
    )

    for shipment in snapshot.in_transit_shipments:
        raw_shipment_id = shipment.shipment_id
        display_shipment_id = _display_shipment_id(raw_shipment_id)

        # 第一步：先排除明确非当前 SKU 的货件，保留明细与排除原因
        if shipment.sku_key != snapshot.sku_key:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=display_shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"非本商品货件（归属 SKU：{shipment.sku_key}），不计入有效在途。",
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            continue

        # 第二步：当前 SKU 货件必须显式提供有效的店铺与仓库标识，禁止从快照猜填
        raw_store_id = shipment.store_id
        if not isinstance(raw_store_id, str) or not raw_store_id.strip():
            reason_text = (
                f"当前商品在途货件 {display_shipment_id} 缺少或未填写有效的店铺标识"
                f"（当前为 {raw_store_id!r}），无法确认归属范围与执行四元组去重，"
                "待核实，不冒猜，已停止试算。"
            )
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=display_shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=reason_text,
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            return None, tuple(evaluations), StopReason.INVALID_IN_TRANSIT, reason_text
        shipment_store_id = raw_store_id.strip()

        raw_warehouse_id = shipment.warehouse_id
        if not isinstance(raw_warehouse_id, str) or not raw_warehouse_id.strip():
            reason_text = (
                f"当前商品在途货件 {display_shipment_id} 缺少或未填写有效的仓库标识"
                f"（当前为 {raw_warehouse_id!r}），无法确认归属范围与执行四元组去重，"
                "待核实，不冒猜，已停止试算。"
            )
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=display_shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=reason_text,
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            return None, tuple(evaluations), StopReason.INVALID_IN_TRANSIT, reason_text
        shipment_warehouse_id = raw_warehouse_id.strip()

        # 第三步：排除非当前店铺、非当前仓库的货件（先过滤范围，再做编号校验与四元组去重）
        if shipment_store_id != snapshot_store_id:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=display_shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"非当前店铺货件（归属店铺：{shipment_store_id}），不计入有效在途。",
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            continue

        if shipment_warehouse_id != snapshot_warehouse_id:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=display_shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"非当前仓库货件（归属仓库：{shipment_warehouse_id}），不计入有效在途。",
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            continue

        # 第四步：仅对当前范围内的货件执行原货件号合法性校验（防止非法/缺失编号参与去重）
        if isinstance(raw_shipment_id, (bool, dict, list)):
            return (
                None,
                tuple(evaluations),
                StopReason.INVALID_IN_TRANSIT,
                f"在途货件编号类型非法（不允许布尔值、对象或数组，当前为 {type(raw_shipment_id).__name__}：{raw_shipment_id!r}），"
                "无法作为可靠去重依据，待核实，不冒猜，已停止试算。",
            )
        if not isinstance(raw_shipment_id, str) or not raw_shipment_id.strip():
            return (
                None,
                tuple(evaluations),
                StopReason.INVALID_IN_TRANSIT,
                "存在缺少货件号的在途记录，无法执行去重校验，待核实，不冒猜，已停止试算。",
            )
        shipment_id = raw_shipment_id.strip()

        norm_status = _normalize_status(shipment.status)
        dedup_key = (shipment_store_id, shipment_warehouse_id, shipment_id, shipment.sku_key)
        curr_av_valid = _is_valid_date(shipment.available_date)

        # 第五步：仅在当前范围内按四元组 (store_id, warehouse_id, shipment_id, sku_key) 去重与查冲突
        if dedup_key in seen_by_key:
            first = seen_by_key[dedup_key]
            first_status = _normalize_status(first.status)
            existing_valid_av = seen_valid_available_date_by_key.get(dedup_key)
            # 仅当两条记录均提供有效预计可售日且不相等时判为可售日冲突；缺失或非法可售日只提示不冲突
            av_conflict = (
                existing_valid_av is not None
                and curr_av_valid
                and existing_valid_av != shipment.available_date
            )
            # 备注（note）差异不构成业务冲突；两日期独立比对，互不兜底
            is_identical = (
                first.quantity == shipment.quantity
                and first_status == norm_status
                and first.estimated_arrival_date == shipment.estimated_arrival_date
                and not av_conflict
            )
            if not is_identical:
                conflict_fields: list[str] = []
                if first.quantity != shipment.quantity:
                    conflict_fields.append(f"数量({first.quantity} vs {shipment.quantity})")
                if first_status != norm_status:
                    conflict_fields.append(f"状态({first.status} vs {shipment.status})")
                if first.estimated_arrival_date != shipment.estimated_arrival_date:
                    first_eta_text = (
                        first.estimated_arrival_date
                        if first.estimated_arrival_date is not None
                        else "缺失"
                    )
                    curr_eta_text = (
                        shipment.estimated_arrival_date
                        if shipment.estimated_arrival_date is not None
                        else "缺失"
                    )
                    conflict_fields.append(f"预计到达日({first_eta_text} vs {curr_eta_text})")
                if av_conflict:
                    conflict_fields.append(
                        f"预计可售日({existing_valid_av} vs {shipment.available_date})"
                    )

                reason_text = (
                    f"同范围同号货件 {shipment_id}（{shipment_store_id}/{shipment_warehouse_id}/{shipment.sku_key}）"
                    f"存在数据冲突（{'、'.join(conflict_fields)}），"
                    "待核实，不冒猜，已停止试算。"
                )
                evaluations.append(
                    InTransitEvaluationItem(
                        shipment_id=shipment_id,
                        sku_key=shipment.sku_key,
                        quantity=shipment.quantity,
                        status=shipment.status,
                        available_date=shipment.available_date,
                        included=False,
                        effective_quantity=0,
                        reason=reason_text,
                        estimated_arrival_date=shipment.estimated_arrival_date,
                    )
                )
                return None, tuple(evaluations), StopReason.IN_TRANSIT_CONFLICT, reason_text

            if curr_av_valid and existing_valid_av is None:
                seen_valid_available_date_by_key[dedup_key] = shipment.available_date

            dup_av_hint = "" if curr_av_valid else _available_date_hint(shipment.available_date)
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=(
                        f"货件 {shipment_id}（{shipment_store_id}/{shipment_warehouse_id}/{shipment.sku_key}）"
                        f"重复记录，已按（店铺、仓库、货件号、SKU）四元组去重，不重复计入{dup_av_hint}。"
                    ),
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            continue

        seen_by_key[dedup_key] = shipment
        if curr_av_valid:
            seen_valid_available_date_by_key[dedup_key] = shipment.available_date

        # 第五步：检查在途数量合法性
        if shipment.quantity < 0:
            reason_text = f"在途货件 {shipment_id} 数量为负数（{shipment.quantity}），数据非法，已停止试算。"
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=reason_text,
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            return None, tuple(evaluations), StopReason.INVALID_IN_TRANSIT, reason_text

        # 第四步：仅已确认（confirmed）货件可计入有效在途
        if norm_status != CONFIRMED_STATUS:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"货件状态为「{shipment.status}」（未确认），不计入有效在途。",
                    estimated_arrival_date=shipment.estimated_arrival_date,
                )
            )
            continue

        # 第六步：已确认货件必须有合法的预计到达日，否则待核实并停止，禁止回退至预计可售日
        eta = shipment.estimated_arrival_date
        if eta is None:
            reason_text = (
                f"已确认在途货件 {shipment_id} 缺少预计到达日，无法判断是否不晚于目标到仓日"
                f"（{target_arrival_date.isoformat()}），待核实，不冒猜，已停止试算。"
            )
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=reason_text,
                    estimated_arrival_date=eta,
                )
            )
            return None, tuple(evaluations), StopReason.MISSING_KEY_DATE, reason_text

        if not isinstance(eta, date) or isinstance(eta, datetime):
            reason_text = (
                f"已确认在途货件 {shipment_id} 的预计到达日无效（当前输入：{eta!r}），"
                f"无法判断是否不晚于目标到仓日（{target_arrival_date.isoformat()}），"
                "日期待核实，不冒猜，已停止试算。"
            )
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=reason_text,
                    estimated_arrival_date=eta,
                )
            )
            return None, tuple(evaluations), StopReason.MISSING_KEY_DATE, reason_text

        # 第七步：按 D-2026-1226-03 比较预计到达日与目标到仓日（不晚于即计入），可售日仅作展示提示
        av_hint = _available_date_hint(shipment.available_date)
        if eta <= target_arrival_date:
            effective_total += shipment.quantity
            timing_note = (
                "恰好等于目标到仓日" if eta == target_arrival_date else "早于目标到仓日"
            )
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=True,
                    effective_quantity=shipment.quantity,
                    reason=(
                        f"已确认且预计到达日（{eta.isoformat()}）{timing_note}"
                        f"（{target_arrival_date.isoformat()}），计入有效在途 {shipment.quantity} 件{av_hint}。"
                    ),
                    estimated_arrival_date=eta,
                )
            )
        else:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=(
                        f"预计到达日（{eta.isoformat()}）晚于目标到仓日"
                        f"（{target_arrival_date.isoformat()}），排除，不计入有效在途{av_hint}。"
                    ),
                    estimated_arrival_date=eta,
                )
            )

    return effective_total, tuple(evaluations), None, None


def calculate_replenishment(snapshot: SkuReplenishmentSnapshot) -> ReplenishmentCalculation:
    """执行单店单仓单商品补货确定性计算。

    计算顺序：
    1. 计算前停止条件校验（关键观察日、销量缺失/非法、负库存、箱规非正、参数非法）；
    2. 计算目标到仓日、近 30 天日均销量、目标库存（精确分数，不提前取整）；
    3. 核验并统计有效在途（先过滤非本商品与跨店仓范围，缺店仓受控停止，再按四元组去重/查冲突，按预计到达日 <= 目标到仓日判断，缺/非法到达日拦截，可售日仅提示）；
    4. 计算净缺口（只扣可售库存与有效在途，不重复扣预留/不可用量）；
    5. 缺口为 0 直接返回 0；否则取 max(净缺口, MOQ) 并按箱规向上取整；
    6. 计算人民币货值并校验预算上限，超预算按 FR-020 停止且不自动减量。
    """
    steps: list[str] = []
    rule = snapshot.rule
    inv = snapshot.inventory
    sales = snapshot.sales

    # 统一将成本与预算转换为精确十进制定点数
    try:
        unit_cost_cny = to_decimal(rule.unit_cost_cny)
        budget_cny = to_decimal(rule.budget_cny)
    except ValueError as exc:
        msg = f"金额参数格式错误：{exc}，已停止试算。"
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_RULE_PARAMETER,
            stop_message=msg,
            steps=steps,
        )

    # ===== 阶段一：计算前校验（FR-020 / 01-R12c-4 自然销量窗口）=====
    if snapshot.as_of is None or not isinstance(snapshot.as_of, date) or isinstance(snapshot.as_of, datetime):
        msg = "缺少关键观察日（as_of），无法推算目标到仓日，待核实，不冒猜，已停止试算。"
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.MISSING_KEY_DATE,
            stop_message=msg,
            steps=steps,
        )

    # 以逐日销量记录（daily_sales）和上市日（listed_on）为唯一销量依据，绝不使用旧 30 天汇总兜底
    if sales.daily_sales is None:
        msg = "未提供逐日销量数据（与真实零销量不同），禁止编造、补零或使用旧汇总兜底，按 FR-020 停止试算。"
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.MISSING_SALES,
            stop_message=msg,
            steps=steps,
            sales_window_failure_reason=SalesWindowFailureReason.MISSING_SALES_DATA.value,
        )

    if isinstance(sales.daily_sales, (str, bytes, bytearray)) or not isinstance(
        sales.daily_sales, Sequence
    ):
        msg = (
            f"逐日销量数据容器类型非法（期望 DailySalesRecord 序列，实际为 {type(sales.daily_sales).__name__}），"
            "按 FR-020 停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_SALES,
            stop_message=msg,
            steps=steps,
        )

    if len(sales.daily_sales) == 0:
        msg = "逐日销量记录为空集合（与真实零销量不同），无法选择合格自然窗口，禁止补零或使用旧汇总兜底，按 FR-020 停止试算。"
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.MISSING_SALES,
            stop_message=msg,
            steps=steps,
            sales_window_failure_reason=SalesWindowFailureReason.MISSING_SALES_DATA.value,
        )

    try:
        window_result = select_longest_sales_window(
            sales.daily_sales,
            as_of=snapshot.as_of,
            listed_on=sales.listed_on,
        )
    except DailySalesValidationError as exc:
        msg = f"逐日销量数据非法（{exc.code}）：{exc}，按 FR-020 停止试算。"
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_SALES,
            stop_message=msg,
            steps=steps,
        )

    if window_result.status != SalesWindowSelectionStatus.OK:
        failure = window_result.failure_reason
        if failure in (
            SalesWindowFailureReason.MISSING_AS_OF,
            SalesWindowFailureReason.MISSING_LISTED_ON,
        ):
            mapped_stop = StopReason.MISSING_KEY_DATE
        elif failure == SalesWindowFailureReason.LISTED_AFTER_AS_OF:
            mapped_stop = StopReason.INVALID_SALES
        else:
            mapped_stop = StopReason.MISSING_SALES

        detail_parts = [ev.reason_text for ev in window_result.candidate_evaluations]
        base_msg = window_result.failure_message or "未选出合格自然销量窗口，已停止试算。"
        msg = (
            f"{base_msg}（候选核验：{'；'.join(detail_parts)}）"
            if detail_parts
            else base_msg
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=mapped_stop,
            stop_message=msg,
            steps=steps,
            sales_window_failure_reason=failure.value if failure is not None else None,
            sales_window_evaluations=window_result.candidate_evaluations,
        )

    assert window_result.daily_avg_sales is not None
    assert window_result.selected_window_days is not None
    assert window_result.valid_days is not None
    assert window_result.valid_net_sales is not None
    assert window_result.cleaning_result is not None
    selected_window_days = window_result.selected_window_days
    selected_valid_days = window_result.valid_days
    selected_valid_net = window_result.valid_net_sales
    selected_excluded_days = window_result.cleaning_result.excluded_days
    selected_start = window_result.start_date
    selected_end = window_result.end_date
    selected_cleaning_items = window_result.cleaning_result.items
    selected_evaluations = window_result.candidate_evaluations
    selected_is_fallback = window_result.is_new_product_fallback

    if (
        _is_finite_negative_number(inv.on_hand_available)
        or _is_finite_negative_number(inv.fba_available)
        or (inv.reserved is not None and inv.reserved < 0)
        or (inv.unavailable is not None and inv.unavailable < 0)
    ):
        msg = (
            f"检测到负库存（本地可售 {inv.on_hand_available}、亚马逊仓可售 {inv.fba_available}、"
            f"预留 {inv.reserved if inv.reserved is not None else '未提供'}、"
            f"不可用 {inv.unavailable if inv.unavailable is not None else '未提供'}），"
            "按 FR-020 停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.NEGATIVE_INVENTORY,
            stop_message=msg,
            steps=steps,
        )

    if (
        isinstance(inv.on_hand_available, bool)
        or not isinstance(inv.on_hand_available, int)
        or isinstance(inv.fba_available, bool)
        or not isinstance(inv.fba_available, int)
    ):
        msg = (
            "可售库存必须为整件（非负整数），禁止小数截断、四舍五入或补零"
            f"（当前本地可售：{inv.on_hand_available!r}，亚马逊仓可售：{inv.fba_available!r}），"
            "按 FR-020 停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_INVENTORY,
            stop_message=msg,
            steps=steps,
        )

    if (
        isinstance(rule.carton_qty, bool)
        or not isinstance(rule.carton_qty, int)
        or rule.carton_qty <= 0
    ):
        msg = (
            f"箱规必须为正整数件数，禁止小数截断、四舍五入或补值"
            f"（当前箱规输入：{rule.carton_qty!r}），无法执行整箱取整，按 FR-020 停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_CARTON,
            stop_message=msg,
            steps=steps,
        )

    if (
        not isinstance(rule.currency, str)
        or rule.currency.strip().upper() != CURRENCY_CNY
    ):
        msg = (
            f"当前试算仅支持人民币（{CURRENCY_CNY}），不做汇率转换，也不擅自改为人民币"
            f"（当前币种输入：{rule.currency!r}），按 FR-020 停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_RULE_PARAMETER,
            stop_message=msg,
            steps=steps,
        )

    if (
        rule.lead_time_days < 0
        or rule.safety_days < 0
        or rule.moq < 0
        or unit_cost_cny < Decimal("0")
        or budget_cny < Decimal("0")
    ):
        msg = (
            f"补货规则参数不能为负（交期 {rule.lead_time_days} 天、安全天数 {rule.safety_days} 天、"
            f"起订量 {rule.moq} 件、单件成本 {format_cny(unit_cost_cny)}、预算 {format_cny(budget_cny)}），"
            "已停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_RULE_PARAMETER,
            stop_message=msg,
            steps=steps,
        )

    # ===== 阶段二：目标到仓日、日均销量与目标库存 =====
    target_arrival_date = snapshot.as_of + timedelta(days=rule.lead_time_days)
    steps.append(
        f"1. 目标到仓日 = 观察日（{snapshot.as_of.isoformat()}）+ 交期（{rule.lead_time_days} 天）"
        f"= {target_arrival_date.isoformat()}。"
    )

    daily_avg_sales = window_result.daily_avg_sales
    rejected_notes = [ev.reason_text for ev in selected_evaluations if not ev.qualified]
    fallback_note = "（新品上市不足 7 天兜底区间）" if selected_is_fallback else ""
    reject_suffix = f"；候选回退说明：{'；'.join(rejected_notes)}" if rejected_notes else ""
    if selected_valid_net == 0:
        steps.append(
            f"2. 日均销量 = 窗口 {selected_start.isoformat()} 至 {selected_end.isoformat()}"
            f"（自然 {selected_window_days} 天{fallback_note}，有效 {selected_valid_days} 天，剔除 {selected_excluded_days} 天）"
            f"有效净销量（0 件，确认零销量而非缺失）÷ {selected_valid_days} = 0 件/天{reject_suffix}。"
        )
    else:
        steps.append(
            f"2. 日均销量 = 窗口 {selected_start.isoformat()} 至 {selected_end.isoformat()}"
            f"（自然 {selected_window_days} 天{fallback_note}，有效 {selected_valid_days} 天，剔除 {selected_excluded_days} 天）"
            f"有效净销量（{selected_valid_net} 件）÷ {selected_valid_days} "
            f"= {format_exact_quantity(daily_avg_sales)} 件/天（保留 Fraction 精确值，中间不提前取整）{reject_suffix}。"
        )

    coverage_days = rule.lead_time_days + rule.safety_days
    target_inventory = daily_avg_sales * coverage_days
    steps.append(
        f"3. 目标库存 = 日均销量（{format_exact_quantity(daily_avg_sales)}）× "
        f"（交期 {rule.lead_time_days} 天 + 安全天数 {rule.safety_days} 天）"
        f"= {format_exact_quantity(target_inventory)} 件。"
    )

    # ===== 阶段三：有效在途核验（FR-021）=====
    effective_in_transit, in_transit_evaluations, transit_stop_reason, transit_stop_msg = (
        _evaluate_in_transit(snapshot, target_arrival_date)
    )
    if transit_stop_reason is not None or effective_in_transit is None:
        assert transit_stop_reason is not None and transit_stop_msg is not None
        steps.append(f"4. 【在途核验拦截】{transit_stop_msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=transit_stop_reason,
            stop_message=transit_stop_msg,
            steps=steps,
            target_arrival_date=target_arrival_date,
            daily_avg_sales=daily_avg_sales,
            target_inventory=target_inventory,
            effective_in_transit=None,
            in_transit_evaluations=in_transit_evaluations,
            sales_window_start_date=selected_start,
            sales_window_end_date=selected_end,
            sales_window_days=selected_window_days,
            sales_valid_days=selected_valid_days,
            sales_valid_net_sales=selected_valid_net,
            sales_excluded_days=selected_excluded_days,
            sales_is_new_product_fallback=selected_is_fallback,
            sales_cleaning_items=selected_cleaning_items,
            sales_window_evaluations=selected_evaluations,
        )

    if not in_transit_evaluations:
        steps.append("4. 有效在途 = 0 件（当前无在途货件记录）。")
    else:
        included_ids = [item.shipment_id for item in in_transit_evaluations if item.included]
        excluded_count = len(in_transit_evaluations) - len(included_ids)
        included_text = "、".join(included_ids) if included_ids else "无"
        steps.append(
            f"4. 有效在途 = {effective_in_transit} 件（计入货件：{included_text}；"
            f"排除/去重记录：{excluded_count} 条，详见在途明细表）。"
        )

    # ===== 阶段四：净缺口计算 =====
    total_available_supply = inv.on_hand_available + inv.fba_available + effective_in_transit
    raw_gap = target_inventory - total_available_supply
    net_gap = raw_gap if raw_gap > 0 else Fraction(0)
    ref_note_parts: list[str] = []
    if inv.reserved is not None:
        ref_note_parts.append(f"预留 {inv.reserved} 件")
    if inv.unavailable is not None:
        ref_note_parts.append(f"不可用 {inv.unavailable} 件")
    ref_suffix = (
        f"（库存参照：{'、'.join(ref_note_parts)}，均不重复扣减）"
        if ref_note_parts
        else "（仅扣减可售库存，不重复扣减预留或不可用量）"
    )
    steps.append(
        f"5. 净缺口 = max(0, 目标库存 {format_exact_quantity(target_inventory)} "
        f"- 本地可售 {inv.on_hand_available} - 亚马逊仓可售 {inv.fba_available} "
        f"- 有效在途 {effective_in_transit}) = {format_exact_quantity(net_gap)} 件{ref_suffix}。"
    )

    # ===== 阶段五：MOQ 下限与整箱向上取整 =====
    if net_gap == 0:
        suggested_cartons = 0
        suggested_qty = 0
        cargo_value_cny = Decimal("0.00")
        steps.append(
            "6. 净缺口为 0，不触发最低起订量（MOQ），建议补货 0 箱（0 件），货值 0.00 元，不创建模拟草稿。"
        )
        return ReplenishmentCalculation(
            sku_key=snapshot.sku_key,
            product_name=snapshot.product_name,
            store_id=snapshot.store_id,
            warehouse_id=snapshot.warehouse_id,
            as_of=snapshot.as_of,
            status=CalculationStatus.OK,
            stop_reason=None,
            stop_message=None,
            target_arrival_date=target_arrival_date,
            net_sales_30d=sales.net_sales_30d,
            window_days=selected_window_days,
            lead_time_days=rule.lead_time_days,
            safety_days=rule.safety_days,
            daily_avg_sales=daily_avg_sales,
            target_inventory=target_inventory,
            on_hand_available=inv.on_hand_available,
            fba_available=inv.fba_available,
            reserved=inv.reserved,
            unavailable=inv.unavailable,
            effective_in_transit=effective_in_transit,
            in_transit_evaluations=in_transit_evaluations,
            net_gap=net_gap,
            moq=rule.moq,
            carton_qty=rule.carton_qty,
            suggested_cartons=suggested_cartons,
            suggested_qty=suggested_qty,
            unit_cost_cny=unit_cost_cny,
            budget_cny=budget_cny,
            cargo_value_cny=cargo_value_cny,
            currency=CURRENCY_CNY,
            calculation_steps=tuple(steps),
            listed_on=sales.listed_on,
            sales_window_start_date=selected_start,
            sales_window_end_date=selected_end,
            sales_window_days=selected_window_days,
            sales_valid_days=selected_valid_days,
            sales_valid_net_sales=selected_valid_net,
            sales_excluded_days=selected_excluded_days,
            sales_is_new_product_fallback=selected_is_fallback,
            sales_cleaning_items=selected_cleaning_items,
            sales_window_evaluations=selected_evaluations,
        )

    order_base = max(net_gap, Fraction(rule.moq))
    suggested_cartons = math.ceil(order_base / rule.carton_qty)
    suggested_qty = suggested_cartons * rule.carton_qty
    steps.append(
        f"6. 取整计算：先取 max(净缺口 {format_exact_quantity(net_gap)}, 最低起订量 {rule.moq}) = "
        f"{format_exact_quantity(order_base)} 件；再按箱规 {rule.carton_qty} 件/箱向上取整 = "
        f"{suggested_cartons} 箱，共 {suggested_qty} 件。"
    )

    # ===== 阶段六：货值计算与预算停止检测（FR-020）=====
    cargo_value_cny = Decimal(suggested_qty) * unit_cost_cny
    steps.append(
        f"7. 补货货值 = 建议量 {suggested_qty} 件 × 单件成本 {format_cny(unit_cost_cny)} "
        f"= {format_cny(cargo_value_cny)}（币种：{CURRENCY_CNY}）。"
    )

    if cargo_value_cny > budget_cny:
        stop_msg = (
            f"整箱后货值 {format_cny(cargo_value_cny)} 超过预算上限 {format_cny(budget_cny)}，"
            "按 FR-020 停止试算；不自动减量，本轮不转审批，未创建模拟草稿。"
        )
        steps.append(f"8. 【预算校验拦截】{stop_msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.BUDGET_CONFLICT,
            stop_message=stop_msg,
            steps=steps,
            target_arrival_date=target_arrival_date,
            daily_avg_sales=daily_avg_sales,
            target_inventory=target_inventory,
            effective_in_transit=effective_in_transit,
            in_transit_evaluations=in_transit_evaluations,
            net_gap=net_gap,
            suggested_cartons=suggested_cartons,
            suggested_qty=suggested_qty,
            cargo_value_cny=cargo_value_cny,
            sales_window_start_date=selected_start,
            sales_window_end_date=selected_end,
            sales_window_days=selected_window_days,
            sales_valid_days=selected_valid_days,
            sales_valid_net_sales=selected_valid_net,
            sales_excluded_days=selected_excluded_days,
            sales_is_new_product_fallback=selected_is_fallback,
            sales_cleaning_items=selected_cleaning_items,
            sales_window_evaluations=selected_evaluations,
        )

    steps.append(
        f"8. 预算校验通过：货值 {format_cny(cargo_value_cny)} ≤ 预算上限 {format_cny(budget_cny)}。"
    )
    return ReplenishmentCalculation(
        sku_key=snapshot.sku_key,
        product_name=snapshot.product_name,
        store_id=snapshot.store_id,
        warehouse_id=snapshot.warehouse_id,
        as_of=snapshot.as_of,
        status=CalculationStatus.OK,
        stop_reason=None,
        stop_message=None,
        target_arrival_date=target_arrival_date,
        net_sales_30d=sales.net_sales_30d,
        window_days=selected_window_days,
        lead_time_days=rule.lead_time_days,
        safety_days=rule.safety_days,
        daily_avg_sales=daily_avg_sales,
        target_inventory=target_inventory,
        on_hand_available=inv.on_hand_available,
        fba_available=inv.fba_available,
        reserved=inv.reserved,
        unavailable=inv.unavailable,
        effective_in_transit=effective_in_transit,
        in_transit_evaluations=in_transit_evaluations,
        net_gap=net_gap,
        moq=rule.moq,
        carton_qty=rule.carton_qty,
        suggested_cartons=suggested_cartons,
        suggested_qty=suggested_qty,
        unit_cost_cny=unit_cost_cny,
        budget_cny=budget_cny,
        cargo_value_cny=cargo_value_cny,
        currency=CURRENCY_CNY,
        calculation_steps=tuple(steps),
        listed_on=sales.listed_on,
        sales_window_start_date=selected_start,
        sales_window_end_date=selected_end,
        sales_window_days=selected_window_days,
        sales_valid_days=selected_valid_days,
        sales_valid_net_sales=selected_valid_net,
        sales_excluded_days=selected_excluded_days,
        sales_is_new_product_fallback=selected_is_fallback,
        sales_cleaning_items=selected_cleaning_items,
        sales_window_evaluations=selected_evaluations,
    )
