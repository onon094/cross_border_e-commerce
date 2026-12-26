import sys
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest
from ecommerce_agent_platform.context.product_research import (
    Candidate, Money, calculate_profit, format_money, format_percent, score_dimensions,
)
from ecommerce_agent_platform.context.product_research.money import cents_to_decimal, to_decimal


def test_decimal_and_cents():
    assert cents_to_decimal(2999) == Decimal("29.99")
    m = Money.from_cents(2999, "USD")
    assert m.cents == 2999 and m.amount == Decimal("29.99")
    assert m.to_exchange() == {"amount": "29.99", "amount_cents": 2999, "currency": "USD"}
    assert format_money(Decimal("2.005"), "USD") == "2.01 USD"  # ROUND_HALF_UP
    assert format_money(Decimal("2.004"), "CNY") == "2.00 CNY"
    with pytest.raises(TypeError):
        to_decimal(1.5)  # 禁 float
    with pytest.raises(ValueError):
        Money.from_string("10.00", "EUR")  # 币种必须显式 USD/CNY


def test_profit_acceptance_case_exact():
    """验收：售价30、目标利润6、其他费用15 → 最高采购价9；报价8 → 净利7、利润率23.33%。"""
    r = calculate_profit(Money.from_string("30.00", "USD"), Money.from_string("6.00", "USD"),
                         {"其他费用": Money.from_string("15.00", "USD")},
                         Money.from_string("8.00", "USD"))
    assert r.status == "ok"
    assert r.max_purchase_price.amount == Decimal("9.00")
    assert r.max_purchase_price.display() == "9.00 USD"
    assert r.net_profit.amount == Decimal("7.00")
    assert format_percent(r.profit_margin) == "23.33%"


def test_profit_fee_breakdown_and_negative_not_clamped():
    fees = {"佣金": Money.from_string("4.50", "USD"), "FBA": Money.from_string("5.00", "USD"),
            "头程": Money.from_string("2.00", "USD"), "广告": Money.from_string("2.50", "USD"),
            "退货": Money.from_string("1.00", "USD")}
    r = calculate_profit(Money.from_string("30.00", "USD"), Money.from_string("6.00", "USD"), fees)
    assert r.fees_total.amount == Decimal("15.00")
    assert r.max_purchase_price.amount == Decimal("9.00")
    r2 = calculate_profit(Money.from_string("10.00", "USD"), Money.from_string("6.00", "USD"),
                          {"其他费用": Money.from_string("15.00", "USD")})
    assert r2.max_purchase_price.amount == Decimal("-11.00")  # 不截断为0
    assert r2.warnings


def test_profit_cross_currency_pending_without_fx():
    r = calculate_profit(Money.from_string("30.00", "USD"), Money.from_string("6.00", "USD"),
                         {"其他费用": Money.from_string("15.00", "USD")},
                         Money.from_string("40.00", "CNY"))  # 供应商40元无汇率
    assert r.status == "pending_verification"
    assert r.net_profit is None and r.profit_margin is None
    assert any("无汇率" in m for m in r.missing)
    # 有汇率才算：40 CNY × 0.14 = 5.6 USD → 净利 30-5.6-15=9.4
    r2 = calculate_profit(Money.from_string("30.00", "USD"), Money.from_string("6.00", "USD"),
                          {"其他费用": Money.from_string("15.00", "USD")},
                          Money.from_string("40.00", "CNY"), fx_rate=Decimal("0.14"))
    assert r2.net_profit.amount == Decimal("9.40")


def test_profit_missing_and_zero_sale():
    r = calculate_profit(None, None, {})
    assert r.status == "pending_verification" and r.max_purchase_price is None
    r2 = calculate_profit(Money.from_string("0.00", "USD"), Money.from_string("0.00", "USD"), {},
                          Money.from_string("0.00", "USD"))
    assert r2.profit_margin is None  # 不除零补值


def test_scoring_weights_and_grade_boundaries():
    # 全80 → 80 A；全65 → 65 B；全50 → 50 C；全49 → D
    for val, grade, rec in [(80, "A", "推荐"), (65, "B", "谨慎"), (50, "C", "谨慎"), (49, "D", "放弃")]:
        s = score_dimensions({k: Decimal(val) for k in ["市场需求", "趋势", "竞争", "利润", "供应链"]})
        assert s.total == Decimal(val) and s.grade == grade and s.recommendation == rec
    # 加权：需求100其余0 → 30；利润100其余0 → 20（验证30/15/25/20/10）
    s = score_dimensions({"市场需求": 100, "趋势": 0, "竞争": 0, "利润": 0, "供应链": 0})
    assert s.total == Decimal("30")
    s = score_dimensions({"市场需求": 0, "趋势": 0, "竞争": 0, "利润": 100, "供应链": 0})
    assert s.total == Decimal("20")


def test_scoring_insufficient_evidence_no_hard_score():
    s = score_dimensions({"市场需求": 90, "趋势": None, "竞争": 80, "利润": 80, "供应链": 80})
    assert s.total is None and s.grade == "待核实" and s.recommendation == "待核实"
    assert any("趋势" in m for m in s.missing)
    assert score_dimensions(None).total is None
    with pytest.raises(ValueError):
        score_dimensions({"市场需求": 101, "趋势": 1, "竞争": 1, "利润": 1, "供应链": 1})


def test_ids_leading_zero_and_asin_not_sku():
    c = Candidate.from_dict({"asin": "B0DEMO0001", "title": "x", "price_cents": 100,
                             "currency": "USD", "store_id": "store-A", "record_id": "000101",
                             "sku_key": None})
    assert c.record_id == "000101" and c.store_id == "store-A" and c.sku_key is None
    assert c.to_dict()["sales_volume"] is None
    with pytest.raises(ValueError):
        Candidate(asin="B0DEMO0001", title="x", sku_key="B0DEMO0001")  # ASIN冒充SKU
    with pytest.raises(TypeError):
        Candidate(asin="B0DEMO0001", title="x", record_id=101)  # ID必须字符串
