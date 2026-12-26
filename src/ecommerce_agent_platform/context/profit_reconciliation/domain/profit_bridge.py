"""利润桥：净销售、贡献利润、贡献率。多 SKU 先合计金额再算利润率。"""

from __future__ import annotations

from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    MissingItem,
    ProfitBridgeResult,
    ResultStatus,
    SkuProfitRow,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import to_decimal

FORMULA_VERSION = "profit-bridge-v1"


def _missing(field_name: str, reason_code: str, message: str) -> MissingItem:
    return MissingItem(field_name=field_name, reason_code=reason_code, message=message)


def compute_profit_bridge(
    *,
    list_sales: Decimal | None,
    discount: Decimal | None,
    refund: Decimal | None,
    cogs: Decimal | None,
    platform_fee: Decimal | None,
    fulfillment_fee: Decimal | None,
    ad_fee: Decimal | None,
    collected: Decimal | None = None,
    settlement_amount: Decimal | None = None,
    currency: str | None = None,
    source: str = "",
    is_mock: bool = True,
    sku_key: str | None = None,
    store_id: str | None = None,
) -> ProfitBridgeResult:
    """计算利润桥。任一关键金额缺失则受控停止，不补零，不把部分合计当完整结果。"""
    missing: list[MissingItem] = []
    required = {
        "list_sales": (list_sales, "missing_list_sales", "标价销售缺失"),
        "discount": (discount, "missing_discount", "折扣缺失"),
        "refund": (refund, "missing_refund", "退款缺失"),
        "cogs": (cogs, "missing_cogs", "商品成本缺失"),
        "platform_fee": (platform_fee, "missing_platform_fee", "平台费缺失"),
        "fulfillment_fee": (fulfillment_fee, "missing_fulfillment_fee", "履约费缺失"),
        "ad_fee": (ad_fee, "missing_ad_fee", "广告费缺失"),
    }
    for field_name, (value, code, message) in required.items():
        if value is None:
            missing.append(_missing(field_name, code, f"{message}，禁止补零。"))
    if currency is None or str(currency).strip() == "":
        missing.append(_missing("currency", "missing_currency", "币种缺失，停止利润计算。"))

    collected_value = collected
    if collected_value is None and list_sales is not None and discount is not None:
        collected_value = list_sales - discount

    order_amount = list_sales
    net_receipts = None
    if collected_value is not None and refund is not None:
        net_receipts = collected_value - refund

    if missing:
        return ProfitBridgeResult(
            status=ResultStatus.STOP,
            currency=currency,
            list_sales=list_sales,
            discount=discount,
            refund=refund,
            collected=collected_value,
            net_receipts=net_receipts,
            net_sales=None if (list_sales is None or discount is None or refund is None) else (list_sales - discount - refund),
            cogs=cogs,
            platform_fee=platform_fee,
            fulfillment_fee=fulfillment_fee,
            ad_fee=ad_fee,
            contribution_profit=None,
            contribution_rate=None,
            order_amount=order_amount,
            settlement_amount=settlement_amount,
            missing_items=tuple(missing),
            notes=("关键成本或费用缺失，贡献利润与贡献率停止计算，其他可核对明细保持可见。",),
            source=source,
            is_mock=is_mock,
            formula_version=FORMULA_VERSION,
            sku_key=sku_key,
            store_id=store_id,
        )

    assert list_sales is not None
    assert discount is not None
    assert refund is not None
    assert cogs is not None
    assert platform_fee is not None
    assert fulfillment_fee is not None
    assert ad_fee is not None

    net_sales = list_sales - discount - refund
    contribution = net_sales - cogs - platform_fee - fulfillment_fee - ad_fee
    notes: list[str] = [
        "净销售 = 标价销售 − 折扣 − 退款；退款仅扣一次。",
        "贡献利润 = 净销售 − 商品成本 − 平台费 − 履约费 − 广告费。",
        "平台结算按实际入账明细独立列示，不与贡献利润直接相减判差。",
    ]
    rate: Decimal | None
    status = ResultStatus.OK
    if net_sales <= Decimal("0"):
        rate = None
        status = ResultStatus.PENDING_VERIFICATION
        missing.append(
            _missing(
                "net_sales",
                "invalid_denominator",
                "净销售小于等于 0，分母无效，不输出正常利润率。",
            )
        )
        notes.append("净销售 ≤ 0，贡献利润率记为待核实。")
    else:
        rate = contribution / net_sales

    return ProfitBridgeResult(
        status=status,
        currency=currency,
        list_sales=list_sales,
        discount=discount,
        refund=refund,
        collected=collected_value,
        net_receipts=net_receipts,
        net_sales=net_sales,
        cogs=cogs,
        platform_fee=platform_fee,
        fulfillment_fee=fulfillment_fee,
        ad_fee=ad_fee,
        contribution_profit=contribution,
        contribution_rate=rate,
        order_amount=order_amount,
        settlement_amount=settlement_amount,
        missing_items=tuple(missing),
        notes=tuple(notes),
        source=source,
        is_mock=is_mock,
        formula_version=FORMULA_VERSION,
        sku_key=sku_key,
        store_id=store_id,
    )


def aggregate_sku_profits(rows: list[SkuProfitRow]) -> ProfitBridgeResult:
    """多 SKU 利润率：先合计贡献利润与净销售，再相除。禁止平均各 SKU 利润率。"""
    if not rows:
        return ProfitBridgeResult(
            status=ResultStatus.STOP,
            currency=None,
            list_sales=None,
            discount=None,
            refund=None,
            collected=None,
            net_receipts=None,
            net_sales=None,
            cogs=None,
            platform_fee=None,
            fulfillment_fee=None,
            ad_fee=None,
            contribution_profit=None,
            contribution_rate=None,
            order_amount=None,
            settlement_amount=None,
            missing_items=(
                _missing("sku_rows", "missing_order_lines", "没有可汇总的 SKU 利润行。"),
            ),
            notes=("缺订单明细，停止汇总。",),
            source="",
            is_mock=True,
        )

    missing: list[MissingItem] = []
    currencies = {row.currency for row in rows}
    if None in currencies or len(currencies) != 1:
        missing.append(
            _missing("currency", "mixed_or_missing_currency", "多 SKU 汇总要求同币种且币种完整。")
        )

    net_sales_total = Decimal("0")
    profit_total = Decimal("0")
    incomplete = False
    for row in rows:
        if row.net_sales is None or row.contribution_profit is None or row.status == ResultStatus.STOP:
            incomplete = True
            missing.extend(row.missing_items)
            missing.append(
                _missing(
                    "sku_profit",
                    "incomplete_sku_profit",
                    f"SKU {row.sku_key} 利润不完整，合计结果不能当作完整利润。",
                )
            )
            continue
        net_sales_total += row.net_sales
        profit_total += row.contribution_profit

    currency = next(iter(currencies)) if len(currencies) == 1 else None
    source = rows[0].source
    is_mock = all(row.is_mock for row in rows)

    if incomplete or missing:
        return ProfitBridgeResult(
            status=ResultStatus.STOP,
            currency=currency,
            list_sales=None,
            discount=None,
            refund=None,
            collected=None,
            net_receipts=None,
            net_sales=None,
            cogs=None,
            platform_fee=None,
            fulfillment_fee=None,
            ad_fee=None,
            contribution_profit=None,
            contribution_rate=None,
            order_amount=None,
            settlement_amount=None,
            missing_items=tuple(missing),
            notes=("部分 SKU 缺数，不把部分合计当作完整结果。",),
            source=source,
            is_mock=is_mock,
        )

    rate = None
    status = ResultStatus.OK
    notes = ["合计贡献率 = Σ贡献利润 ÷ Σ净销售，禁止对各 SKU 利润率取平均。"]
    if net_sales_total <= Decimal("0"):
        status = ResultStatus.PENDING_VERIFICATION
        notes.append("合计净销售 ≤ 0，不输出正常利润率。")
    else:
        rate = profit_total / net_sales_total

    return ProfitBridgeResult(
        status=status,
        currency=currency,
        list_sales=None,
        discount=None,
        refund=None,
        collected=None,
        net_receipts=None,
        net_sales=net_sales_total,
        cogs=None,
        platform_fee=None,
        fulfillment_fee=None,
        ad_fee=None,
        contribution_profit=profit_total,
        contribution_rate=rate,
        order_amount=None,
        settlement_amount=None,
        missing_items=(),
        notes=tuple(notes),
        source=source,
        is_mock=is_mock,
    )


def classroom_sample_bridge() -> ProfitBridgeResult:
    """课堂基准：1000 − 50 − 100 = 850；贡献利润 300；贡献率 35.29%。"""
    return compute_profit_bridge(
        list_sales=to_decimal("1000"),
        discount=to_decimal("50"),
        refund=to_decimal("100"),
        cogs=to_decimal("200"),
        platform_fee=to_decimal("120"),
        fulfillment_fee=to_decimal("80"),
        ad_fee=to_decimal("150"),
        collected=to_decimal("950"),
        currency="USD",
        source="classroom_sample",
        is_mock=True,
        sku_key="store-A_T恤_白_M",
        store_id="store-A",
    )
