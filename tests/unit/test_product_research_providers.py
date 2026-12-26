import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from ecommerce_agent_platform.context.product_research import (
    AmazonSearchCrawler, GoogleTrendsProvider, collect_sources,
)
from ecommerce_agent_platform.context.product_research.providers import load_mock_amazon, load_mock_trends

SAMPLE_HTML = """
<div data-component-type="s-search-result" data-asin="B0TEST0001">
 <h2><span>Test Pet Fountain</span></h2>
 <span class="a-price"><span class="a-offscreen">$29.99</span>
 <span class="a-price-whole">29</span><span class="a-price-fraction">99</span></span>
 <span class="a-icon-alt">4.5 out of 5 stars</span>
 <span id="acrCustomerReviewText">1,234</span>
 <img class="s-image" src="https://example.invalid/img.jpg">
</div>
<div class="s-result-item" data-asin="B0TEST0002">
 <h2><span>No Price Item</span></h2>
</div>
"""


def test_amazon_parse_html():
    items = AmazonSearchCrawler()._parse_search_html(SAMPLE_HTML, "US")
    assert len(items) == 2
    assert items[0]["asin"] == "B0TEST0001" and items[0]["price_cents"] == 2999
    assert items[0]["rating"] == "4.5" and items[0]["review_count"] == 1234
    assert items[0]["brand"] is None and items[0]["sku_key"] is None
    assert items[1]["price_cents"] is None and items[1]["rating"] is None  # 缺失null不补零


def test_mock_fixtures_simulated():
    cands = load_mock_amazon()
    assert cands and all(c["sku_key"] is None for c in cands)
    trend = load_mock_trends()
    assert trend["simulated"] is True and trend["yoy_growth"] is None


class FakeAmazonFail:
    last_error = "Amazon 触发验证码/robot check，已立即停止该源，不绕过验证码"
    def search(self, keyword, marketplace="US", limit=10):
        return []


class FakeAmazonOK:
    last_error = None
    def search(self, keyword, marketplace="US", limit=10):
        return [{"asin": "B0REAL0001", "title": "Real (fake transport)", "brand": "X",
                 "price_cents": 3000, "currency": "USD", "rating": "4.0", "review_count": 10,
                 "rank": 1, "url": "https://www.amazon.com/dp/B0REAL0001",
                 "collected_at": "2026-12-26T10:00:00+08:00", "sku_key": None}]


class FakeTrendsFail:
    last_error = "Google Trends HTTP 429（可能限流），已停止该源"
    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return None


class FakeTrendsOK:
    last_error = None
    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return {"keyword": keyword, "data": [{"date": "2026-01-01", "value": 50},
                {"date": "2026-02-01", "value": 60}], "direction": "上行",
                "growth": "0.2", "yoy_growth": None, "peak_months": [{"month": "2026-02", "value": 60}],
                "collected_at": "2026-12-26T10:00:00+08:00"}


def test_offline_both_mock_contains_simulated():
    r = collect_sources("pet water fountain", online=False)
    assert r["contains_simulated"] is True and r["overall_label"] == "含模拟"
    assert all(s.mode == "模拟" for s in r["statuses"])


def test_amazon_single_failure_no_mock_fill_trends_real():
    # 三期口径变更：在线失败不切 Mock（旧断言 模拟/含模拟 已更新）
    r = collect_sources("pet water fountain", online=True,
                        amazon_crawler=FakeAmazonFail(), trends_provider=FakeTrendsOK())
    modes = {s.source: s.mode for s in r["statuses"]}
    assert modes == {"amazon": "失败", "google_trends": "实时"}
    assert r["contains_simulated"] is False and r["candidates"] == []
    assert r["overall_label"] == "实时（部分源失败）"
    assert "验证码" in [s for s in r["statuses"] if s.source == "amazon"][0].failure_reason


def test_trends_single_failure_no_mock_fill_amazon_real():
    # 三期口径变更：在线失败不切 Mock
    r = collect_sources("pet water fountain", online=True,
                        amazon_crawler=FakeAmazonOK(), trends_provider=FakeTrendsFail())
    modes = {s.source: s.mode for s in r["statuses"]}
    assert modes == {"amazon": "实时", "google_trends": "失败"}
    assert r["contains_simulated"] is False and r["trend"].points == []
    assert r["candidates"]  # 真实源保留


def test_both_fail_no_mock_fill():
    # 三期口径变更：双源失败不兜底 Mock，候选/趋势为空标失败
    r = collect_sources("pet water fountain", online=True,
                        amazon_crawler=FakeAmazonFail(), trends_provider=FakeTrendsFail())
    assert all(s.mode == "失败" and s.status == "error" for s in r["statuses"])
    assert r["candidates"] == [] and r["trend"].points == []
    assert r["contains_simulated"] is False and r["overall_label"] == "在线采集失败"


def test_provider_signatures_compatible():
    import inspect
    assert list(inspect.signature(AmazonSearchCrawler.search).parameters) == ["self", "keyword", "marketplace", "limit"]
    assert list(inspect.signature(GoogleTrendsProvider.fetch).parameters) == ["self", "keyword", "marketplace", "timeframe"]
