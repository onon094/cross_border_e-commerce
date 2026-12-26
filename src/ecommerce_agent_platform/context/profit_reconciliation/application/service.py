"""利润对账应用服务：筛选、换算、利润桥、对账、敏感性与缺数保护。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any

from ecommerce_agent_platform.context.profit_reconciliation.domain.cost_reversal import (
    evaluate_cost_reversal,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.fx import (
    convert_amount,
    pick_quote_for_order,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    CostReversalResult,
    DatasetBundle,
    DeductionScopeRow,
    FxConversionResult,
    MissingItem,
    OrderLine,
    Period,
    ProfitBridgeResult,
    ReconciliationDiff,
    RefundRecord,
    ResultStatus,
    SensitivityCase,
    SettlementRecord,
    SkuProfitRow,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import to_decimal
from ecommerce_agent_platform.context.profit_reconciliation.domain.profit_bridge import (
    aggregate_sku_profits,
    compute_profit_bridge,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.reconciliation import (
    reconcile_settlements,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.sensitivity import (
    analyze_sensitivity,
)
from ecommerce_agent_platform.context.profit_reconciliation.infrastructure.fixture_loader import (
    load_dataset,
)

ALL_SKU = "全部SKU"
ALL_STORE = "全部店铺"


DEDUCTION_SCOPE_ROWS: tuple[DeductionScopeRow, ...] = (
    DeductionScopeRow(
        metric_name="订单额",
        discount="未扣",
        refund="未扣",
        cogs="未扣",
        platform_fee="未扣",
        fulfillment_fee="未扣",
        ad_fee="未扣",
        settlement="未扣",
        note="反映商品交易规模（标价销售），不等于净实收或银行到账。",
    ),
    DeductionScopeRow(
        metric_name="净实收",
        discount="已扣",
        refund="已扣",
        cogs="未扣",
        platform_fee="未扣",
        fulfillment_fee="未扣",
        ad_fee="未扣",
        settlement="未扣",
        note="净实收 = 收款 − 已退款。",
    ),
    DeductionScopeRow(
        metric_name="贡献利润",
        discount="已扣",
        refund="已扣",
        cogs="已扣",
        platform_fee="已扣",
        fulfillment_fee="已扣",
        ad_fee="已扣",
        settlement="独立列示",
        note="贡献利润 = 净销售 − 商品成本 − 平台费 − 履约费 − 广告费。",
    ),
    DeductionScopeRow(
        metric_name="平台结算",
        discount="按入账明细",
        refund="按入账明细",
        cogs="未纳入",
        platform_fee="按入账明细",
        fulfillment_fee="按入账明细",
        ad_fee="通常未纳入",
        settlement="实际入账",
        note="按平台实际入账明细单列，独立核算，不直接与利润相减判差。",
    ),
)


@dataclass(frozen=True)
class DashboardQuery:
    dataset_id: str = "normal"
    store_id: str | None = None
    sku_key: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    currency: str = "USD"
    restore_missing: bool = False
    refund_delta: Decimal = Decimal("50")
    ad_delta: Decimal = Decimal("50")
    cogs_delta: Decimal = Decimal("50")


@dataclass(frozen=True)
class DashboardResult:
    query: DashboardQuery
    dataset_id: str
    as_of: date
    period: Period
    status: ResultStatus
    bridge: ProfitBridgeResult
    sku_rows: tuple[SkuProfitRow, ...]
    aggregated: ProfitBridgeResult
    diffs: tuple[ReconciliationDiff, ...]
    sensitivity: tuple[SensitivityCase, ...]
    reversals: tuple[CostReversalResult, ...]
    fx_results: tuple[FxConversionResult, ...]
    missing_items: tuple[MissingItem, ...]
    deduction_scope: tuple[DeductionScopeRow, ...]
    original_currency_rows: tuple[dict[str, Any], ...]
    visible_order_lines: tuple[OrderLine, ...]
    visible_refunds: tuple[RefundRecord, ...]
    explanation: str
    source: str
    is_mock: bool
    stores: tuple[str, ...]
    skus: tuple[str, ...]
    currencies: tuple[str, ...]


def _apply_restore_patch(bundle: DatasetBundle) -> DatasetBundle:
    patch = bundle.restore_patch or {}
    if not patch:
        return bundle
    orders = []
    order_patches = {item["record_id"]: item for item in patch.get("orders", [])}
    for line in bundle.orders:
        extra = order_patches.get(line.record_id)
        if not extra:
            orders.append(line)
            continue
        updates: dict[str, Any] = {}
        if "cogs_amount" in extra:
            updates["cogs_amount"] = None if extra["cogs_amount"] is None else to_decimal(extra["cogs_amount"])
        if "cogs_currency" in extra:
            updates["cogs_currency"] = extra["cogs_currency"]
        if "cogs_amount_minor" in extra:
            updates["cogs_amount_minor"] = extra["cogs_amount_minor"]
        orders.append(replace(line, **updates))
    quotes = []
    fx_patches = {item["record_id"]: item for item in patch.get("fx_quotes", [])}
    for quote in bundle.fx_quotes:
        extra = fx_patches.get(quote.record_id)
        if not extra:
            quotes.append(quote)
            continue
        updates = {}
        for field_name in ("fx_source", "fx_direction", "from_currency", "to_currency"):
            if field_name in extra:
                updates[field_name] = extra[field_name]
        if "fx_rate" in extra:
            updates["fx_rate"] = None if extra["fx_rate"] is None else to_decimal(extra["fx_rate"])
        if "fx_date" in extra:
            updates["fx_date"] = None if extra["fx_date"] is None else date.fromisoformat(extra["fx_date"])
        quotes.append(replace(quote, **updates))
    return replace(bundle, orders=orders, fx_quotes=quotes)


def _in_period(day: date | None, period: Period) -> bool:
    if day is None:
        return True
    return period.contains(day)


def _filter_orders(bundle: DatasetBundle, query: DashboardQuery, period: Period) -> list[OrderLine]:
    rows = []
    for line in bundle.orders:
        if query.store_id and line.store_id != query.store_id:
            continue
        if query.sku_key and line.sku_key != query.sku_key:
            continue
        if not period.contains(line.business_date):
            continue
        rows.append(line)
    return rows


def _filter_refunds(bundle: DatasetBundle, query: DashboardQuery, period: Period) -> list[RefundRecord]:
    rows = []
    for refund in bundle.refunds:
        if query.store_id and refund.store_id != query.store_id:
            continue
        if query.sku_key and refund.sku_key != query.sku_key:
            continue
        if not period.contains(refund.business_date):
            continue
        rows.append(refund)
    return rows


def _filter_settlements(
    records: list[SettlementRecord],
    query: DashboardQuery,
    period: Period,
) -> list[SettlementRecord]:
    rows = []
    for record in records:
        if query.store_id and record.store_id != query.store_id:
            continue
        if query.sku_key and record.sku_key and record.sku_key != query.sku_key:
            continue
        if record.business_date is not None and not period.contains(record.business_date):
            continue
        rows.append(record)
    return rows


def _sum_optional(values: list[Decimal | None]) -> Decimal | None:
    total = Decimal("0")
    for value in values:
        if value is None:
            return None
        total += value
    return total


def _refund_total(refunds: list[RefundRecord], order_id: str, sku_key: str) -> Decimal | None:
    matched = [item for item in refunds if item.order_id == order_id and item.sku_key == sku_key]
    if not matched:
        return Decimal("0")
    return _sum_optional([item.refund_amount for item in matched])


def _convert_cogs(
    line: OrderLine,
    target_currency: str,
    bundle: DatasetBundle,
) -> tuple[Decimal | None, FxConversionResult | None, MissingItem | None]:
    if line.cogs_amount is None:
        return None, None, MissingItem(
            field_name="cogs",
            reason_code="missing_cogs",
            message=f"订单行 {line.record_id} 商品成本缺失，禁止补零。",
            record_id=line.record_id,
            order_id=line.order_id,
        )
    cogs_currency = line.cogs_currency or line.currency
    if cogs_currency == target_currency:
        return line.cogs_amount, None, None
    quote = pick_quote_for_order(bundle.fx_quotes, line.order_id)
    conversion = convert_amount(
        line.cogs_amount,
        cogs_currency,
        target_currency,
        quote,
        source=line.source,
        is_mock=line.is_mock,
    )
    if conversion.status != ResultStatus.OK:
        return None, conversion, MissingItem(
            field_name="fx",
            reason_code=conversion.reason_code or "fx_stop",
            message=conversion.message,
            record_id=line.record_id,
            order_id=line.order_id,
        )
    return conversion.converted_amount, conversion, None


def _line_bridge(
    line: OrderLine,
    refunds: list[RefundRecord],
    bundle: DatasetBundle,
    target_currency: str,
) -> tuple[ProfitBridgeResult, FxConversionResult | None, list[MissingItem], dict[str, Any]]:
    missing: list[MissingItem] = []
    original_row = {
        "record_id": line.record_id,
        "order_id": line.order_id,
        "sku_key": line.sku_key,
        "currency": line.currency,
        "cogs_amount": None if line.cogs_amount is None else str(line.cogs_amount),
        "cogs_currency": line.cogs_currency,
        "source": line.source,
        "is_mock": line.is_mock,
    }
    if line.currency != target_currency:
        missing.append(
            MissingItem(
                field_name="currency",
                reason_code="cross_currency_line",
                message=f"订单行 {line.record_id} 原币 {line.currency} 与目标币 {target_currency} 不同，跨币合计需完整汇率。",
                record_id=line.record_id,
                order_id=line.order_id,
            )
        )
    refund_amount = _refund_total(refunds, line.order_id, line.sku_key)
    cogs, conversion, cogs_missing = _convert_cogs(line, target_currency, bundle)
    if cogs_missing:
        missing.append(cogs_missing)
    if refund_amount is None:
        missing.append(
            MissingItem(
                field_name="refund",
                reason_code="missing_refund",
                message=f"订单 {line.order_id} 退款金额缺失，禁止补零。",
                record_id=line.record_id,
                order_id=line.order_id,
            )
        )
    bridge = compute_profit_bridge(
        list_sales=line.list_amount,
        discount=line.discount_amount,
        refund=refund_amount,
        cogs=cogs,
        platform_fee=line.platform_fee,
        fulfillment_fee=line.fulfillment_fee,
        ad_fee=line.ad_fee,
        collected=line.collected_amount,
        currency=target_currency if not missing else (line.currency or target_currency),
        source=line.source,
        is_mock=line.is_mock,
        sku_key=line.sku_key,
        store_id=line.store_id,
    )
    if missing and bridge.status == ResultStatus.OK:
        bridge = replace(
            bridge,
            status=ResultStatus.STOP,
            contribution_profit=None,
            contribution_rate=None,
            missing_items=bridge.missing_items + tuple(missing),
        )
    elif missing:
        bridge = replace(bridge, missing_items=bridge.missing_items + tuple(missing))
    return bridge, conversion, missing, original_row


def _aggregate_bridges(
    bridges: list[ProfitBridgeResult],
    settlement_amount: Decimal | None,
    currency: str,
    source: str,
    is_mock: bool,
) -> ProfitBridgeResult:
    if not bridges:
        return compute_profit_bridge(
            list_sales=None,
            discount=None,
            refund=None,
            cogs=None,
            platform_fee=None,
            fulfillment_fee=None,
            ad_fee=None,
            currency=currency,
            source=source,
            is_mock=is_mock,
        )
    missing: list[MissingItem] = []
    for bridge in bridges:
        if bridge.status == ResultStatus.STOP:
            missing.extend(bridge.missing_items)
    fields = {
        "list_sales": _sum_optional([item.list_sales for item in bridges]),
        "discount": _sum_optional([item.discount for item in bridges]),
        "refund": _sum_optional([item.refund for item in bridges]),
        "cogs": _sum_optional([item.cogs for item in bridges]),
        "platform_fee": _sum_optional([item.platform_fee for item in bridges]),
        "fulfillment_fee": _sum_optional([item.fulfillment_fee for item in bridges]),
        "ad_fee": _sum_optional([item.ad_fee for item in bridges]),
        "collected": _sum_optional([item.collected for item in bridges]),
    }
    result = compute_profit_bridge(
        list_sales=fields["list_sales"],
        discount=fields["discount"],
        refund=fields["refund"],
        cogs=fields["cogs"],
        platform_fee=fields["platform_fee"],
        fulfillment_fee=fields["fulfillment_fee"],
        ad_fee=fields["ad_fee"],
        collected=fields["collected"],
        settlement_amount=settlement_amount,
        currency=currency,
        source=source,
        is_mock=is_mock,
    )
    if missing:
        result = replace(
            result,
            status=ResultStatus.STOP,
            contribution_profit=None,
            contribution_rate=None,
            missing_items=tuple(list(result.missing_items) + missing),
            notes=result.notes + ("存在缺数行，不把部分合计当作完整利润。",),
        )
    return result


def _sku_rows(bridges_by_sku: dict[str, list[ProfitBridgeResult]], store_id: str | None) -> list[SkuProfitRow]:
    rows: list[SkuProfitRow] = []
    for sku_key, bridges in bridges_by_sku.items():
        aggregated = _aggregate_bridges(
            bridges,
            settlement_amount=None,
            currency=bridges[0].currency or "USD",
            source=bridges[0].source,
            is_mock=all(item.is_mock for item in bridges),
        )
        rows.append(
            SkuProfitRow(
                sku_key=sku_key,
                store_id=store_id or (bridges[0].store_id or ""),
                currency=aggregated.currency,
                net_sales=aggregated.net_sales,
                contribution_profit=aggregated.contribution_profit,
                contribution_rate=aggregated.contribution_rate,
                status=aggregated.status,
                missing_items=aggregated.missing_items,
                source=aggregated.source,
                is_mock=aggregated.is_mock,
            )
        )
    rows.sort(
        key=lambda item: (
            item.contribution_profit is not None,
            item.contribution_profit or Decimal("0"),
        ),
        reverse=True,
    )
    return rows


def _settlement_total(records: list[SettlementRecord], currency: str) -> Decimal | None:
    total = Decimal("0")
    seen: set[str] = set()
    for record in records:
        if record.record_id in seen:
            continue
        seen.add(record.record_id)
        if record.currency != currency:
            return None
        if record.amount is None:
            return None
        total += record.amount
    return total


def _build_explanation(result_bridge: ProfitBridgeResult, diffs: list[ReconciliationDiff]) -> str:
    pending = [item for item in diffs if item.status != ResultStatus.OK]
    if result_bridge.status == ResultStatus.STOP:
        missing_text = "；".join(item.message for item in result_bridge.missing_items) or "关键数据缺失"
        return (
            f"当前贡献利润受控停止：{missing_text}。"
            "其他可核对明细仍可查看。补齐缺失项后可恢复计算。本模块只做分析，不连接真实资金账户。"
        )
    profit_text = "待核实" if result_bridge.contribution_profit is None else str(result_bridge.contribution_profit)
    rate_text = "待核实" if result_bridge.contribution_rate is None else str(result_bridge.contribution_rate)
    return (
        f"净销售 {result_bridge.net_sales}，贡献利润 {profit_text}，贡献率 {rate_text}。"
        f"平台结算独立列示为 {result_bridge.settlement_amount}，不与利润直接相减判差。"
        f"当前差异 {len(pending)} 条待核实。无证据原因不作为事实，财务确认后才形成结论。"
    )


class ProfitReconciliationService:
    """利润与对账看板应用服务。"""

    def load_bundle(self, dataset_id: str, restore_missing: bool = False) -> DatasetBundle:
        bundle = load_dataset(dataset_id)
        if restore_missing:
            bundle = _apply_restore_patch(bundle)
        return bundle

    def analyze(self, query: DashboardQuery) -> DashboardResult:
        bundle = self.load_bundle(query.dataset_id, restore_missing=query.restore_missing)
        period = Period(
            start=query.period_start or bundle.default_period.start,
            end=query.period_end or bundle.default_period.end,
        )
        orders = _filter_orders(bundle, query, period)
        refunds = _filter_refunds(bundle, query, period)
        expected = _filter_settlements(bundle.expected_settlements, query, period)
        actual = _filter_settlements(bundle.actual_settlements, query, period)

        bridges: list[ProfitBridgeResult] = []
        fx_results: list[FxConversionResult] = []
        missing_items: list[MissingItem] = []
        original_rows: list[dict[str, Any]] = []
        bridges_by_sku: dict[str, list[ProfitBridgeResult]] = {}
        reversals: list[CostReversalResult] = []
        order_index = {(line.order_id, line.sku_key): line for line in orders}

        for line in orders:
            bridge, conversion, missing, original = _line_bridge(
                line, refunds, bundle, query.currency
            )
            bridges.append(bridge)
            bridges_by_sku.setdefault(line.sku_key, []).append(bridge)
            missing_items.extend(missing)
            original_rows.append(original)
            if conversion is not None:
                fx_results.append(conversion)

        for refund in refunds:
            reversals.append(
                evaluate_cost_reversal(refund, order_index.get((refund.order_id, refund.sku_key)))
            )

        settlement_amount = _settlement_total(actual, query.currency)
        bridge = _aggregate_bridges(
            bridges,
            settlement_amount=settlement_amount,
            currency=query.currency,
            source=bundle.source,
            is_mock=bundle.is_mock,
        )
        sku_rows = _sku_rows(bridges_by_sku, query.store_id)
        aggregated = aggregate_sku_profits(sku_rows) if sku_rows else bridge
        diffs = reconcile_settlements(
            expected,
            actual,
            source=bundle.source,
            is_mock=bundle.is_mock,
        )
        sensitivity = analyze_sensitivity(
            bridge,
            refund_delta=query.refund_delta,
            ad_delta=query.ad_delta,
            cogs_delta=query.cogs_delta,
        )
        status = bridge.status
        if any(item.status == ResultStatus.STOP for item in diffs):
            status = ResultStatus.STOP if status == ResultStatus.OK else status
        if any(item.status == ResultStatus.PENDING_VERIFICATION for item in diffs) and status == ResultStatus.OK:
            status = ResultStatus.PENDING_VERIFICATION

        stores = tuple(sorted({line.store_id for line in bundle.orders}))
        skus = tuple(sorted({line.sku_key for line in bundle.orders}))
        currencies = tuple(sorted({line.currency for line in bundle.orders if line.currency} | {"USD", "CNY"}))
        explanation = _build_explanation(bridge, diffs)
        return DashboardResult(
            query=query,
            dataset_id=bundle.dataset_id,
            as_of=bundle.as_of,
            period=period,
            status=status,
            bridge=bridge,
            sku_rows=tuple(sku_rows),
            aggregated=aggregated,
            diffs=tuple(diffs),
            sensitivity=tuple(sensitivity),
            reversals=tuple(reversals),
            fx_results=tuple(fx_results),
            missing_items=tuple(missing_items + list(bridge.missing_items)),
            deduction_scope=DEDUCTION_SCOPE_ROWS,
            original_currency_rows=tuple(original_rows),
            visible_order_lines=tuple(orders),
            visible_refunds=tuple(refunds),
            explanation=explanation,
            source=bundle.source,
            is_mock=bundle.is_mock,
            stores=stores,
            skus=skus,
            currencies=currencies,
        )


def classroom_two_sku_rows() -> list[SkuProfitRow]:
    return [
        SkuProfitRow(
            sku_key="SKU-A",
            store_id="store-A",
            currency="USD",
            net_sales=to_decimal("100"),
            contribution_profit=to_decimal("10"),
            contribution_rate=to_decimal("0.10"),
            status=ResultStatus.OK,
            source="classroom_sample",
            is_mock=True,
        ),
        SkuProfitRow(
            sku_key="SKU-B",
            store_id="store-A",
            currency="USD",
            net_sales=to_decimal("1000"),
            contribution_profit=to_decimal("900"),
            contribution_rate=to_decimal("0.90"),
            status=ResultStatus.OK,
            source="classroom_sample",
            is_mock=True,
        ),
    ]
