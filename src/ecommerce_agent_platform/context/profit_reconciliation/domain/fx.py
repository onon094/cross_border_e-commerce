"""汇率换算：记录原币、目标币、汇率、方向、来源与日期；缺失即停。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    FxConversionResult,
    FxQuote,
    ResultStatus,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import to_decimal

# 课堂固定口径：7 CNY/USD 表示 1 USD = 7 CNY。
DIRECTION_USD_CNY = "1 USD = rate CNY"
DIRECTION_CNY_PER_USD = "CNY_PER_USD"


def _normalize_direction(direction: str | None) -> str | None:
    if direction is None:
        return None
    text = direction.strip()
    if text == "":
        return None
    aliases = {
        DIRECTION_USD_CNY,
        DIRECTION_CNY_PER_USD,
        "1 USD = 7 CNY",
        "USD/CNY",
        "CNY per USD",
        "1USD=rateCNY",
    }
    compact = text.replace(" ", "")
    if text in aliases or compact in {"1USD=rateCNY", "CNY_PER_USD", "USD/CNY"}:
        return DIRECTION_USD_CNY
    if "1 USD" in text and "CNY" in text:
        return DIRECTION_USD_CNY
    return text


def validate_fx_quote(quote: FxQuote | None) -> tuple[bool, str | None, str]:
    """校验汇率完整性。缺来源、日期、方向、币种或汇率非正时失败。"""
    if quote is None:
        return False, "missing_fx_quote", "缺少汇率记录，停止换算，不使用今天汇率，也不默认按 1 换算。"
    if quote.from_currency is None or str(quote.from_currency).strip() == "":
        return False, "missing_fx_currency", "缺少原始币种，停止换算。"
    if quote.to_currency is None or str(quote.to_currency).strip() == "":
        return False, "missing_fx_currency", "缺少目标币种，停止换算。"
    if quote.fx_source is None or str(quote.fx_source).strip() == "":
        return False, "missing_fx_source", "缺少汇率来源，停止换算，保留原币明细。"
    if quote.fx_date is None:
        return False, "missing_fx_date", "缺少汇率日期，停止换算，保留原币明细。"
    direction = _normalize_direction(quote.fx_direction)
    if direction is None:
        return False, "missing_fx_direction", "缺少汇率方向，停止换算，保留原币明细。"
    if direction != DIRECTION_USD_CNY:
        return False, "invalid_fx_direction", f"不支持的汇率方向：{quote.fx_direction}。课堂口径为 1 USD = rate CNY。"
    if quote.fx_rate is None:
        return False, "missing_fx_rate", "缺少汇率数值，停止换算。"
    if quote.fx_rate <= Decimal("0"):
        return False, "invalid_fx_rate", "汇率必须大于 0，停止换算。"
    return True, None, "汇率校验通过"


def convert_amount(
    amount: Decimal | None,
    amount_currency: str | None,
    target_currency: str | None,
    quote: FxQuote | None,
    *,
    source: str,
    is_mock: bool,
) -> FxConversionResult:
    """按历史汇率换算。同币种直接返回；跨币种缺要素则受控停止。"""
    if amount is None:
        return FxConversionResult(
            status=ResultStatus.STOP,
            original_amount=None,
            original_currency=amount_currency,
            converted_amount=None,
            target_currency=target_currency,
            fx_rate=None if quote is None else quote.fx_rate,
            fx_direction=None if quote is None else quote.fx_direction,
            fx_source=None if quote is None else quote.fx_source,
            fx_date=None if quote is None else quote.fx_date,
            reason_code="missing_amount",
            message="待换算金额缺失，停止换算，不补零。",
            source=source,
            is_mock=is_mock,
        )
    if amount_currency is None or target_currency is None:
        return FxConversionResult(
            status=ResultStatus.STOP,
            original_amount=amount,
            original_currency=amount_currency,
            converted_amount=None,
            target_currency=target_currency,
            fx_rate=None if quote is None else quote.fx_rate,
            fx_direction=None if quote is None else quote.fx_direction,
            fx_source=None if quote is None else quote.fx_source,
            fx_date=None if quote is None else quote.fx_date,
            reason_code="missing_fx_currency",
            message="缺少币种，停止换算，保留原币明细。",
            source=source,
            is_mock=is_mock,
        )
    if amount_currency == target_currency:
        return FxConversionResult(
            status=ResultStatus.OK,
            original_amount=amount,
            original_currency=amount_currency,
            converted_amount=amount,
            target_currency=target_currency,
            fx_rate=Decimal("1"),
            fx_direction="same_currency",
            fx_source="same_currency",
            fx_date=None if quote is None else quote.fx_date,
            reason_code=None,
            message="同币种无需换算。",
            source=source,
            is_mock=is_mock,
        )

    ok, reason_code, message = validate_fx_quote(quote)
    if not ok or quote is None:
        return FxConversionResult(
            status=ResultStatus.STOP,
            original_amount=amount,
            original_currency=amount_currency,
            converted_amount=None,
            target_currency=target_currency,
            fx_rate=None if quote is None else quote.fx_rate,
            fx_direction=None if quote is None else quote.fx_direction,
            fx_source=None if quote is None else quote.fx_source,
            fx_date=None if quote is None else quote.fx_date,
            reason_code=reason_code,
            message=message,
            source=source,
            is_mock=is_mock,
        )

    rate = to_decimal(quote.fx_rate)
    converted: Decimal | None = None
    if amount_currency == "USD" and target_currency == "CNY":
        converted = amount * rate
    elif amount_currency == "CNY" and target_currency == "USD":
        converted = amount / rate
    else:
        return FxConversionResult(
            status=ResultStatus.STOP,
            original_amount=amount,
            original_currency=amount_currency,
            converted_amount=None,
            target_currency=target_currency,
            fx_rate=rate,
            fx_direction=quote.fx_direction,
            fx_source=quote.fx_source,
            fx_date=quote.fx_date,
            reason_code="unsupported_currency_pair",
            message=f"暂不支持 {amount_currency}->{target_currency} 换算，保留原币明细。",
            source=source,
            is_mock=is_mock,
        )

    return FxConversionResult(
        status=ResultStatus.OK,
        original_amount=amount,
        original_currency=amount_currency,
        converted_amount=converted,
        target_currency=target_currency,
        fx_rate=rate,
        fx_direction=DIRECTION_USD_CNY,
        fx_source=quote.fx_source,
        fx_date=quote.fx_date,
        reason_code=None,
        message=f"{amount} {amount_currency} 按 {DIRECTION_USD_CNY.replace('rate', str(rate))} 换算。",
        source=source,
        is_mock=is_mock,
    )


def classroom_cny_to_usd(amount_cny: Decimal, rate: Decimal = Decimal("7")) -> Decimal:
    """课堂样例：1400 CNY ÷ 7 = 200 USD。中间不提前舍入。"""
    if rate <= Decimal("0"):
        raise ValueError("汇率必须大于 0")
    return to_decimal(amount_cny) / to_decimal(rate)


def pick_quote_for_order(quotes: list[FxQuote], order_id: str | None) -> FxQuote | None:
    """优先使用该订单保存的历史汇率，独立未来配置不覆盖历史订单。"""
    if order_id is not None:
        for quote in quotes:
            if quote.order_id == order_id:
                return quote
    for quote in quotes:
        if quote.order_id is None:
            return quote
    return quotes[0] if quotes else None


def quote_date_or_none(value: date | None) -> date | None:
    return value
