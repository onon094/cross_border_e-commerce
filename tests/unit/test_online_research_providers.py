"""三期在线选品单元测试：UK→GB、非 US 在线不支持、mode 语义（离线 fake）。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from ecommerce_agent_platform.context.product_research import collect_sources
from ecommerce_agent_platform.context.product_research.providers import (
    AmazonSearchCrawler, GoogleTrendsProvider, online_marketplace_supported, trends_geo, trends_hl,
)


def test_trends_uk_maps_to_gb():
    assert trends_geo("UK") == "GB"
    assert trends_geo("uk") == "GB"
    assert trends_geo("GB") == "GB"
    assert trends_hl("UK") == "en-GB"
    assert trends_geo("US") == "US" and trends_hl("US") == "en-US"
    assert trends_geo("GLOBAL") == ""
    assert trends_geo("DE") == "DE"


class _FakeTrendsCache:
    def __init__(self, payload, collected_at="2026-01-01T00:00:00+00:00"):
        self.payload = payload
        self.collected_at = collected_at

    def get(self, source, marketplace, keyword, timeframe=""):
        return (self.payload, self.collected_at)


class _CooldownLimiter:
    def check_cooldown(self, source):
        return 30


def test_trends_cache_hit_requires_matching_geo():
    stale_cache = _FakeTrendsCache({"keyword": "pet water fountain", "geo": "", "data": []})
    provider = GoogleTrendsProvider(timeout=1, cache=stale_cache, rate_limiter=_CooldownLimiter())
    assert provider.fetch("pet water fountain", marketplace="US") is None
    assert provider.last_cached is False
    assert provider.last_error_code == "cooldown_active"

    global_hit = provider.fetch("pet water fountain", marketplace="GLOBAL")
    assert global_hit is not None and global_hit["geo"] == "" and provider.last_cached is True

    us_cache = _FakeTrendsCache({"keyword": "pet water fountain", "geo": "US", "data": []})
    provider_us = GoogleTrendsProvider(timeout=1, cache=us_cache, rate_limiter=_CooldownLimiter())
    us_hit = provider_us.fetch("pet water fountain", marketplace="US")
    assert us_hit is not None and us_hit["geo"] == "US" and provider_us.last_cached is True


def test_amazon_online_non_us_unsupported_explicit():
    for mp in ("UK", "DE", "JP", "CA", "AU"):
        crawler = AmazonSearchCrawler(timeout=1)
        assert crawler.search("pet water fountain", marketplace=mp) == []
        assert "仅支持美国站" in crawler.last_error
        assert "未按 USD 解析" in crawler.last_error
        assert online_marketplace_supported(mp) is False
    assert online_marketplace_supported("US") is True


class _FailAmazon:
    last_error = "Amazon HTTP 503，已停止该源"
    def search(self, keyword, marketplace="US", limit=10):
        return []


class _FailTrends:
    last_error = "Google Trends HTTP 429（可能限流），已停止该源"
    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return None


def test_mode_online_failure_never_auto_switches_mock():
    # 即使命中演示词，在线失败也不填演示模拟数据
    r = collect_sources("pet water fountain", marketplace="US", mode="online",
                        amazon_crawler=_FailAmazon(), trends_provider=_FailTrends())
    assert r["mode"] == "online" and r["contains_simulated"] is False
    assert r["candidates"] == [] and r["trend"].points == []
    assert all(s.mode == "失败" and not s.simulated for s in r["statuses"])
    assert all("不自动切换模拟" in (s.failure_reason or "") for s in r["statuses"])


def test_mode_mock_is_user_selected_demo():
    r = collect_sources("pet water fountain", marketplace="US", mode="mock")
    assert r["mode"] == "mock" and r["contains_simulated"] is True
    assert r["candidates"] and r["trend"].points
    assert all("用户主动选择模拟模式" in (s.failure_reason or "") for s in r["statuses"])


def test_mode_invalid_rejected():
    import pytest
    with pytest.raises(ValueError):
        collect_sources("pet water fountain", mode="auto")
