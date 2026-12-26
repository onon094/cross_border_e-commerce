"""利润测算。
最高可接受采购价 = 售价 - 目标利润 - 非采购费用合计
净利润 = 售价 - 实际采购价 - 非采购费用合计
利润率 = 净利润 / 售价
同币种才硬算；异币种无汇率 → 待核实（返回 None + 缺项），不编造汇率。
中间计算不提前舍入，仅展示层两位。
"""
from __future__ import annotations
from dataclasses import dataclass, field
from decimal import Decimal
from .money import Money, format_money, format_percent

FEE_KEYS = ["佣金", "FBA", "头程", "广告", "退货", "其他费用"]

@dataclass
class ProfitResult:
    status: str  # ok / pending_verification
    currency: str | None
    sale_price: Money | None
    target_profit: Money | None
    fees_total: Money | None
    max_purchase_price: Money | None
    actual_quote: Money | None = None
    net_profit: Money | None = None
    profit_margin: Decimal | None = None
    missing: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    fee_breakdown: dict = field(default_factory=dict)

    def summary_lines(self) -> list[str]:
        lines = []
        if self.sale_price: lines.append(f"售价：{self.sale_price.display()}")
        if self.fees_total: lines.append(f"非采购费用合计：{self.fees_total.display()}")
        if self.target_profit: lines.append(f"目标利润：{self.target_profit.display()}")
        if self.max_purchase_price is not None:
            lines.append(f"最高可接受采购价：{self.max_purchase_price.display()}")
        if self.actual_quote: lines.append(f"实际报价：{self.actual_quote.display()}")
        if self.net_profit is not None: lines.append(f"净利润：{self.net_profit.display()}")
        if self.profit_margin is not None: lines.append(f"利润率：{format_percent(self.profit_margin)}")
        for m in self.missing: lines.append(f"待核实：{m}")
        for w in self.warnings: lines.append(f"注意：{w}")
        return lines

def calculate_profit(sale_price: Money | None, target_profit: Money | None,
                     fees: dict | None, actual_quote: Money | None = None,
                     fx_rate: Decimal | None = None) -> ProfitResult:
    """fees: {名称: Money}。fx_rate: 1 单位异币种 = fx_rate 单位售价币种；无则异币待核实。
    PR-01：fees 为 None/空 dict/任一值为 None（缺失或非法）→ 阻断利润计算标待核实，
    绝不按 0 兜底；明确填 Money(0) 是合法零费用，正常计算。"""
    fees_missing = not fees
    fees = fees or {}
    missing, warnings = [], []
    if sale_price is None:
        return ProfitResult("pending_verification", None, None, target_profit, None, None,
                            actual_quote, missing=["售价缺失，利润待核实"], fee_breakdown=dict(fees))
    cur = sale_price.currency

    def convert(m: Money | None, label: str) -> Money | None:
        if m is None:
            missing.append(f"{label}缺失")
            return None
        if m.currency == cur:
            return m
        if fx_rate is None:
            missing.append(f"{label}为 {m.currency}，售价为 {cur}，无汇率待核实，不硬算")
            return None
        return Money(amount=m.amount * fx_rate, currency=cur)

    target = convert(target_profit, "目标利润") if target_profit is not None else None
    if target_profit is None:
        missing.append("目标利润缺失")
    fee_total = Decimal(0)
    fees_ok = not fees_missing
    if fees_missing:
        missing.append("非采购费用缺失，利润待核实（不按 0 兜底；如确为零费用请明确填 0）")
    for name, m in fees.items():
        cm = convert(m, f"费用[{name}]")
        if cm is None:
            fees_ok = False
        else:
            fee_total += cm.amount
    fees_money = Money(amount=fee_total, currency=cur) if fees_ok else None

    max_purchase = None
    if target is not None and fees_money is not None:
        max_purchase = Money(amount=sale_price.amount - target.amount - fees_money.amount, currency=cur)
        if max_purchase.amount < 0:
            warnings.append(f"最高可接受采购价为负（{max_purchase.display()}），当前售价/费用结构下不可行，不截断为 0")

    net = margin = None
    quote = convert(actual_quote, "实际报价") if actual_quote is not None else None
    if actual_quote is not None and quote is not None and fees_money is not None:
        net = Money(amount=sale_price.amount - quote.amount - fees_money.amount, currency=cur)
        if sale_price.amount == 0:
            missing.append("售价为 0，利润率待核实（不除零补值）")
        else:
            margin = net.amount / sale_price.amount
        if max_purchase is not None and quote.amount > max_purchase.amount:
            warnings.append("实际报价高于最高可接受采购价，达不到目标利润")

    status = "ok" if not missing else "pending_verification"
    return ProfitResult(status, cur, sale_price, target, fees_money, max_purchase,
                        quote, net, margin, missing, warnings, dict(fees))
