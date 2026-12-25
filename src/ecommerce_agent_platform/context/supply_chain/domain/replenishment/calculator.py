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
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    CalculationStatus,
    InTransitEvaluationItem,
    InTransitShipment,
    ReplenishmentCalculation,
    SkuReplenishmentSnapshot,
    StopReason,
    format_exact_quantity,
)
from ecommerce_agent_platform.share.money import CURRENCY_CNY, format_cny, to_decimal

CONFIRMED_STATUS = "confirmed"
DEMO_SALES_WINDOW_DAYS = 30


def _normalize_status(status: str) -> str:
    """统一标准化在途货件状态文本。"""
    return status.strip().lower()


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
        window_days=snapshot.sales.window_days,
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
    )


def _evaluate_in_transit(
    snapshot: SkuReplenishmentSnapshot,
    target_arrival_date: date,
) -> tuple[int | None, tuple[InTransitEvaluationItem, ...], StopReason | None, str | None]:
    """按 FR-021 评估在途货件并输出逐条判定明细。

    规则：
    1. 按货件号去重：同号记录完全一致时仅计入一次，其余标记为重复排除；
    2. 同号记录若商品、数量、状态、预计可售日或店仓归属存在冲突，停止并提示待核实，不冒猜；
    3. 仅计入当前店仓、当前商品、已确认（confirmed）且预计可售日 <= 目标到仓日的货件；
    4. 本商品已确认货件若缺少预计可售日，停止并提示待核实，不冒猜；
    5. 若货件数量为负，停止并提示数据非法。
    """
    evaluations: list[InTransitEvaluationItem] = []
    seen_by_id: dict[str, InTransitShipment] = {}
    effective_total = 0

    for shipment in snapshot.in_transit_shipments:
        raw_shipment_id = shipment.shipment_id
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

        # 第一步：检查同号货件是否已出现（去重 vs 数据冲突）
        if shipment_id in seen_by_id:
            first = seen_by_id[shipment_id]
            first_status = _normalize_status(first.status)
            is_identical = (
                first.sku_key == shipment.sku_key
                and first.quantity == shipment.quantity
                and first_status == norm_status
                and first.available_date == shipment.available_date
                and first.store_id == shipment.store_id
                and first.warehouse_id == shipment.warehouse_id
            )
            if not is_identical:
                conflict_fields: list[str] = []
                if first.sku_key != shipment.sku_key:
                    conflict_fields.append(f"商品({first.sku_key} vs {shipment.sku_key})")
                if first.quantity != shipment.quantity:
                    conflict_fields.append(f"数量({first.quantity} vs {shipment.quantity})")
                if first_status != norm_status:
                    conflict_fields.append(f"状态({first.status} vs {shipment.status})")
                if first.available_date != shipment.available_date:
                    conflict_fields.append(
                        f"预计可售日({first.available_date or '缺失'} vs {shipment.available_date or '缺失'})"
                    )
                if first.store_id != shipment.store_id or first.warehouse_id != shipment.warehouse_id:
                    conflict_fields.append("店铺/仓库归属不一致")

                reason_text = (
                    f"同号货件 {shipment_id} 存在数据冲突（{'、'.join(conflict_fields)}），"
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
                    )
                )
                return None, tuple(evaluations), StopReason.IN_TRANSIT_CONFLICT, reason_text

            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"货件号 {shipment_id} 重复记录，已按货件号去重，不重复计入。",
                )
            )
            continue

        seen_by_id[shipment_id] = shipment

        # 第二步：检查货件是否属于本商品及当前单店单仓范围
        if shipment.sku_key != snapshot.sku_key:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"非本商品货件（归属 SKU：{shipment.sku_key}），不计入有效在途。",
                )
            )
            continue

        if shipment.store_id is not None and shipment.store_id != snapshot.store_id:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"非当前店铺货件（归属店铺：{shipment.store_id}），不计入有效在途。",
                )
            )
            continue

        if shipment.warehouse_id is not None and shipment.warehouse_id != snapshot.warehouse_id:
            evaluations.append(
                InTransitEvaluationItem(
                    shipment_id=shipment_id,
                    sku_key=shipment.sku_key,
                    quantity=shipment.quantity,
                    status=shipment.status,
                    available_date=shipment.available_date,
                    included=False,
                    effective_quantity=0,
                    reason=f"非当前仓库货件（归属仓库：{shipment.warehouse_id}），不计入有效在途。",
                )
            )
            continue

        # 第三步：检查在途数量合法性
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
                )
            )
            continue

        # 第五步：已确认货件必须有合法的预计可售日，否则待核实并停止，不冒猜
        if shipment.available_date is None:
            reason_text = (
                f"已确认在途货件 {shipment_id} 缺少预计可售日，无法判断是否不晚于目标到仓日"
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
                )
            )
            return None, tuple(evaluations), StopReason.MISSING_KEY_DATE, reason_text

        if not isinstance(shipment.available_date, date) or isinstance(
            shipment.available_date, datetime
        ):
            reason_text = (
                f"已确认在途货件 {shipment_id} 的预计可售日无效（当前输入：{shipment.available_date!r}），"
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
                )
            )
            return None, tuple(evaluations), StopReason.MISSING_KEY_DATE, reason_text

        # 第六步：按 FR-021 比较预计可售日与目标到仓日（不晚于即计入）
        if shipment.available_date <= target_arrival_date:
            effective_total += shipment.quantity
            timing_note = (
                "恰好等于目标到仓日"
                if shipment.available_date == target_arrival_date
                else "早于目标到仓日"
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
                        f"已确认且预计可售日（{shipment.available_date.isoformat()}）{timing_note}"
                        f"（{target_arrival_date.isoformat()}），计入有效在途 {shipment.quantity} 件。"
                    ),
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
                        f"预计可售日（{shipment.available_date.isoformat()}）晚于目标到仓日"
                        f"（{target_arrival_date.isoformat()}），排除，不计入有效在途。"
                    ),
                )
            )

    return effective_total, tuple(evaluations), None, None


def calculate_replenishment(snapshot: SkuReplenishmentSnapshot) -> ReplenishmentCalculation:
    """执行单店单仓单商品补货确定性计算。

    计算顺序：
    1. 计算前停止条件校验（关键观察日、销量缺失/非法、负库存、箱规非正、参数非法）；
    2. 计算目标到仓日、近 30 天日均销量、目标库存（精确分数，不提前取整）；
    3. 核验并统计有效在途（去重、同号冲突拦截、缺可售日拦截、已确认且 <= 目标到仓日）；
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

    # ===== 阶段一：计算前校验（FR-020）=====
    if snapshot.as_of is None:
        msg = "缺少关键观察日（as_of），无法推算目标到仓日，待核实，不冒猜，已停止试算。"
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.MISSING_KEY_DATE,
            stop_message=msg,
            steps=steps,
        )

    if sales.net_sales_30d is None:
        msg = "近 30 天净销量数据缺失（与真实零销量不同），禁止编造或按 0 补齐，按 FR-020 停止试算。"
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.MISSING_SALES,
            stop_message=msg,
            steps=steps,
        )

    if isinstance(sales.net_sales_30d, bool) or not isinstance(sales.net_sales_30d, int):
        msg = (
            f"近 30 天净销量必须为整件（非负整数），禁止小数截断、四舍五入或补零"
            f"（当前输入：{sales.net_sales_30d!r}），按 FR-020 停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_SALES,
            stop_message=msg,
            steps=steps,
        )

    if (
        isinstance(sales.window_days, bool)
        or not isinstance(sales.window_days, int)
        or sales.window_days != DEMO_SALES_WINDOW_DAYS
    ):
        msg = (
            f"本次试算要求 {DEMO_SALES_WINDOW_DAYS} 天销量窗口（整数 {DEMO_SALES_WINDOW_DAYS}），"
            f"当前输入窗口为 {sales.window_days!r}，禁止小数截断或静默改为 {DEMO_SALES_WINDOW_DAYS} 天，"
            "按 FR-020 停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_SALES,
            stop_message=msg,
            steps=steps,
        )

    if sales.net_sales_30d < 0:
        msg = (
            f"销量输入非法（统计窗口 {sales.window_days} 天，净销量 {sales.net_sales_30d} 件），"
            "已停止试算。"
        )
        steps.append(f"【前置校验拦截】{msg}")
        return _build_stopped_result(
            snapshot,
            stop_reason=StopReason.INVALID_SALES,
            stop_message=msg,
            steps=steps,
        )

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

    daily_avg_sales = Fraction(sales.net_sales_30d, sales.window_days)
    if sales.net_sales_30d == 0:
        steps.append(
            f"2. 日均销量 = 近 {sales.window_days} 天净销量（0 件，确认零销量而非缺失）÷ {sales.window_days} = 0 件/天。"
        )
    else:
        steps.append(
            f"2. 日均销量 = 近 {sales.window_days} 天净销量（{sales.net_sales_30d} 件）÷ {sales.window_days} "
            f"= {format_exact_quantity(daily_avg_sales)} 件/天（保留精确值，中间不提前取整）。"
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
            window_days=sales.window_days,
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
        window_days=sales.window_days,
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
    )
