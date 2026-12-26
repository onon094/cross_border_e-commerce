import sys
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from ecommerce_agent_platform.context.product_research import (
    Money, ResearchInput, export_markdown, run_research, STEP_NAMES,
)
from ecommerce_agent_platform.context.product_research.money import format_percent

DEMO = dict(
    keyword="pet water fountain", marketplace="US", online=False,
    sale_price=Money.from_string("30.00", "USD"),
    target_profit=Money.from_string("6.00", "USD"),
    fees={"其他费用": Money.from_string("15.00", "USD")},
    actual_quote=Money.from_string("8.00", "USD"),
    dimension_scores={"市场需求": Decimal(80), "趋势": Decimal(70), "竞争": Decimal(65),
                      "利润": Decimal(75), "供应链": Decimal(70)},
)


def test_offline_nine_steps_complete_demo():
    r = run_research(ResearchInput(**DEMO))
    assert [s.name for s in r.steps] == STEP_NAMES and len(r.steps) == 9
    assert r.contains_simulated is True and r.overall_label == "含模拟"
    # 利润验收样例在流水线内精确通过
    assert r.profit.max_purchase_price.display() == "9.00 USD"
    assert r.profit.net_profit.display() == "7.00 USD"
    assert format_percent(r.profit.profit_margin) == "23.33%"
    # 评分：80*.3+70*.15+65*.25+75*.2+70*.1 = 72.75 → B 谨慎
    assert r.score.total == Decimal("72.75") and r.score.grade == "B"
    assert r.recommendation == "谨慎"
    md = export_markdown(r)
    assert "含模拟" in md and "9.00 USD" in md and "23.33%" in md
    assert "非销量" in md or "非实际销量" in md
    assert r.missing_all  # 缺项清单非空（品牌/同比/BSR/搜索量等）


def test_downward_trend_pending_not_eliminated():
    class DownTrends:
        last_error = None
        def fetch(self, keyword, marketplace="US", timeframe="12m"):
            return {"keyword": keyword, "direction": "下行", "growth": "-0.3",
                    "yoy_growth": None, "yoy_evidence": None, "seasonality_evidence": None,
                    "data": [{"date": f"2026-{m:02d}-01", "value": 90 - m * 5} for m in range(1, 13)],
                    "peak_months": [{"month": "2026-01", "value": 85}],
                    "collected_at": "2026-12-26T10:00:00+08:00"}
    class OKAmazon:
        last_error = None
        def search(self, keyword, marketplace="US", limit=10):
            return [{"asin": "B0REAL0001", "title": "T", "brand": "X", "price_cents": 3000,
                     "currency": "USD", "rating": "4.0", "review_count": 10, "rank": 1,
                     "url": "https://www.amazon.com/dp/B0REAL0001",
                     "collected_at": "2026-12-26T10:00:00+08:00", "sku_key": None}]
    inp = ResearchInput(**{**DEMO, "online": True})
    r = run_research(inp, amazon_crawler=OKAmazon(), trends_provider=DownTrends(), extras={"simulated": False})
    step2 = r.steps[1]
    assert step2.status == "pending_verification"
    assert step2.details["eliminated"] is False
    assert len(r.steps) == 9  # 不提前终止，九步完整


def test_insufficient_evidence_recommendation_pending():
    r = run_research(ResearchInput(**{**DEMO, "dimension_scores": None}))
    assert r.score.total is None and r.recommendation == "待核实"
    assert r.steps[8].status == "pending_verification"
