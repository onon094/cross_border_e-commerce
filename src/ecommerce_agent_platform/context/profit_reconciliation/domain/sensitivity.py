"""敏感性分析：单因素变动退款、广告费、商品成本，并给出责任方向建议。"""

from __future__ import annotations

from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    ProfitBridgeResult,
    ResultStatus,
    SensitivityCase,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import to_decimal
from ecommerce_agent_platform.context.profit_reconciliation.domain.profit_bridge import (
    compute_profit_bridge,
)

FACTOR_REFUND = "refund"
FACTOR_ADS = "ad_fee"
FACTOR_COGS = "cogs"

FACTOR_SPECS = (
    (
        FACTOR_REFUND,
        "退款",
        "查退货",
        "退款增加会直接降低净销售。建议核查退货原因、退回是否可售及是否仅退款不退货；退款增加不自动冲回商品成本。",
    ),
    (
        FACTOR_ADS,
        "广告费",
        "查投放",
        "广告费增加会直接降低贡献利润。建议核查投放花费、归因窗口与是否脱离利润扩量。",
    ),
    (
        FACTOR_COGS,
        "商品成本",
        "查采购",
        "商品成本增加会直接降低贡献利润。建议核查采购单价、供应商报价与到货成本，不把成本缺失按 0 处理。",
    ),
)


def _shift(base: ProfitBridgeResult, factor: str, delta: Decimal) -> ProfitBridgeResult:
    refund = base.refund
    ad_fee = base.ad_fee
    cogs = base.cogs
    if factor == FACTOR_REFUND and refund is not None:
        refund = refund + delta
    elif factor == FACTOR_ADS and ad_fee is not None:
        ad_fee = ad_fee + delta
    elif factor == FACTOR_COGS and cogs is not None:
        cogs = cogs + delta
    return compute_profit_bridge(
        list_sales=base.list_sales,
        discount=base.discount,
        refund=refund,
        cogs=cogs,
        platform_fee=base.platform_fee,
        fulfillment_fee=base.fulfillment_fee,
        ad_fee=ad_fee,
        collected=base.collected,
        settlement_amount=base.settlement_amount,
        currency=base.currency,
        source=base.source,
        is_mock=base.is_mock,
        sku_key=base.sku_key,
        store_id=base.store_id,
    )


def analyze_sensitivity(
    base: ProfitBridgeResult,
    *,
    refund_delta: Decimal = Decimal("50"),
    ad_delta: Decimal = Decimal("50"),
    cogs_delta: Decimal = Decimal("50"),
) -> list[SensitivityCase]:
    """每次只改一个因素。课堂基准下三项各 +50 均使利润从 300 降至 250。"""
    deltas = {
        FACTOR_REFUND: to_decimal(refund_delta),
        FACTOR_ADS: to_decimal(ad_delta),
        FACTOR_COGS: to_decimal(cogs_delta),
    }
    cases: list[SensitivityCase] = []
    for factor, label, action, advice in FACTOR_SPECS:
        delta = deltas[factor]
        if base.status == ResultStatus.STOP or base.contribution_profit is None:
            cases.append(
                SensitivityCase(
                    factor=factor,
                    factor_label=label,
                    delta=delta,
                    base_profit=base.contribution_profit,
                    resulting_profit=None,
                    resulting_rate=None,
                    responsible_action=action,
                    advice="基准利润待核实，敏感性分析停止，不补零。" + advice,
                    status=ResultStatus.STOP,
                    source=base.source,
                    is_mock=base.is_mock,
                )
            )
            continue
        shifted = _shift(base, factor, delta)
        cases.append(
            SensitivityCase(
                factor=factor,
                factor_label=label,
                delta=delta,
                base_profit=base.contribution_profit,
                resulting_profit=shifted.contribution_profit,
                resulting_rate=shifted.contribution_rate,
                responsible_action=action,
                advice=advice,
                status=shifted.status,
                source=base.source,
                is_mock=base.is_mock,
            )
        )
    return cases
