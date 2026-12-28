"""Per-unit 1688 budget scenarios. Never a settlement or historical order rate."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import re

from ecommerce_agent_platform.context.product_research.money import Money, format_percent
from ecommerce_agent_platform.context.product_research.profit import calculate_profit


def _positive(value, *, rate=False, zero=False):
    digits = 8 if rate else 2
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9]{{1,10}}(?:\.[0-9]{{1,{digits}}})?", value):
        raise ValueError("请填写有效数字，金额最多两位小数，汇率最多八位。")
    number = Decimal(value)
    if not zero and not number:
        raise ValueError("汇率、采购单价和售价必须大于零。")
    return number


def _day(value):
    try:
        day = date.fromisoformat(str(value))
    except ValueError:
        raise ValueError("请提供汇率生效日期。") from None
    if day > date.today():
        raise ValueError("汇率尚未生效。")
    return day.isoformat()


def budget_rate(service):
    if service is None:
        raise ValueError("教学 ERP 未连接。")
    result = service.read("exchange_rates", {}, mode="erp", force_refresh=True)
    meta = result.get("meta") or {}
    if (result.get("status") != "ok" or meta.get("completeness") != "complete"
            or meta.get("is_mock") is not False or meta.get("from_cache")
            or meta.get("freshness") not in (None, "live") or meta.get("mode") != "erp"):
        raise ValueError("未取得完整的教学 ERP 汇率，请检查连接或手动输入。")
    rows = [r for r in result.get("data") or [] if isinstance(r, dict)
            and (r.get("base_currency"), r.get("quote_currency")) == ("USD", "CNY")]
    if len(rows) != 1:
        raise ValueError("缺少唯一的 USD → CNY 预算汇率。")
    row = rows[0]
    return {"rate": str(_positive(str(row.get("rate")), rate=True)),
            "effective_date": _day(row.get("effective_date")), "source": "教学 ERP 预算汇率"}


def estimate(body):
    day = _day(body.get("effective_date"))
    rate = _positive(body.get("rate"), rate=True)
    low = _positive(body.get("cny"))
    high = low if body.get("max_cny") in (None, "") else _positive(body["max_cny"])
    if high < low:
        raise ValueError("区间最高报价不能低于最低报价。")
    sale, fees = body.get("sale"), body.get("fees")
    if (sale in (None, "")) != (fees in (None, "")):
        raise ValueError("计算利润请同时填写美元售价与非采购费用，零费用请填 0。")
    results = []
    for price in sorted({low, high}):
        usd = (price / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if usd == 0:
            raise ValueError("折算单价不足半美分，不能按零成本试算。")
        row = {"cny": f"{price:.2f}", "usd": f"{usd:.2f}"}
        if sale not in (None, ""):
            calc = calculate_profit(Money(_positive(sale), "USD"), None,
                                    {"其他费用": Money(_positive(fees, zero=True), "USD")},
                                    Money(usd, "USD"))
            row.update(profit=f"{calc.net_profit.amount:.2f}", margin=format_percent(calc.profit_margin))
        results.append(row)
    return {"effective_date": day, "rate": str(rate), "rows": results}
