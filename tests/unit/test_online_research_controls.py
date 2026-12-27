"""Task 04-C 离线单元测试：限频、冷却、SQLite TTL 缓存、结构化错误码、解析修复与链路守卫。"""
from __future__ import annotations

import email.utils
import io
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.context.agent_orchestrator.tools import AgentToolDispatcher
from ecommerce_agent_platform.context.product_research.online_controls import (
    ERROR_CAPTCHA_OR_BOT,
    ERROR_COOLDOWN,
    ERROR_OK,
    ERROR_PARSE,
    ERROR_RATE_LIMITED,
    ERROR_SERVICE_UNAVAILABLE,
    ERROR_TIMEOUT,
    ERROR_UNSUPPORTED_MARKETPLACE,
    OnlineResearchCache,
    SourceRateLimiter,
    parse_retry_after,
)
from ecommerce_agent_platform.context.product_research.providers import (
    AmazonSearchCrawler,
    GoogleTrendsProvider,
    collect_sources,
)
from ecommerce_agent_platform.interface.web.research_online import handle_online_research


class _FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.now += secs


class _FakeResp:
    def __init__(self, body: str, status: int = 200, url: str = "https://example.invalid/ok"):
        self._body = body.encode("utf-8")
        self.status = status
        self._url = url
        self.headers = {}

    def read(self) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(url: str, code: int, body: str = "", headers: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},
        fp=io.BytesIO(body.encode("utf-8")),
    )


def test_parse_retry_after_variants():
    assert parse_retry_after({"Retry-After": "120"}) == 120
    assert parse_retry_after({"retry-after": "99999"}) == 3600
    assert parse_retry_after({"Retry-After": "not-a-date"}) is None
    assert parse_retry_after({}) is None
    future = datetime.now(timezone.utc) + timedelta(seconds=90)
    parsed = parse_retry_after({"Retry-After": email.utils.format_datetime(future)})
    assert parsed is not None and 80 <= parsed <= 95


def test_rate_limiter_interval_and_cooldown():
    clock = _FakeClock()
    limiter = SourceRateLimiter({"amazon": 3.0}, clock=clock, sleeper=clock.sleep)
    assert limiter.wait_turn("amazon") == 0.0
    assert limiter.wait_turn("amazon") == pytest.approx(3.0)
    assert clock.sleeps == [pytest.approx(3.0)]

    limiter.set_cooldown("google_trends", 30.0)
    assert limiter.check_cooldown("google_trends") == 30
    clock.now += 31.0
    assert limiter.check_cooldown("google_trends") is None


def test_cache_roundtrip_normalization_isolation_and_ttl(tmp_path: Path):
    clock = _FakeClock(start=1_700_000_000.0)
    db = tmp_path / "cache.sqlite3"
    cache = OnlineResearchCache(db_path=db, ttls={"amazon": 60, "google_trends": 120}, wall_clock=clock)

    items = [{"asin": "B0CACHE0001", "title": "Cached Fountain", "collected_at": "2026-12-26T10:00:00+08:00"}]
    cache.set("amazon", "US", "  Pet  Water Fountain ", items, "2026-12-26T10:00:00+08:00")
    hit = cache.get("amazon", "us", "pet water fountain")
    assert hit is not None
    assert hit[1] == "2026-12-26T10:00:00+08:00"
    assert hit[0][0]["asin"] == "B0CACHE0001"
    # 站点/空值隔离
    assert cache.get("amazon", "UK", "pet water fountain") is None
    cache.set("amazon", "US", "empty kw", [], "2026-12-26T10:00:00+08:00")
    assert cache.get("amazon", "US", "empty kw") is None
    # 过期返回 None
    clock.now += 61.0
    assert cache.get("amazon", "US", "pet water fountain") is None


def test_amazon_parser_fixes_real_dom_bugs():
    html = """
    <div class="s-result-item" data-asin="B0WRAPPER1">
      <div class="a-section"><span>Check each product page for other buying options.</span></div>
    </div>
    <div data-asin="B0REAL0001" data-component-type="s-search-result">
      <h2 aria-label="Pet &amp; Cat&#39;s Fountain" class="a-size-base-plus a-text-normal">
        <span>Pet &amp; Cat&#39;s Fountain</span>
      </h2>
      <h2><span>Global Recycled Standard</span></h2>
      <span class="a-price">
        <span class="a-price-whole">27<span class="a-price-decimal">.</span></span>
        <span class="a-price-fraction">99</span>
      </span>
      <span class="a-icon-alt">4.3 out of 5 stars</span>
      <a href="/dp/B0REAL0001#customerReviews"><span class="s-underline-text">(5.3K)</span></a>
      <span aria-label="5,357 ratings"></span>
      <img class="s-image" src="https://example.invalid/a.jpg?x=1&amp;y=2">
    </div>
    <div data-asin="B0APPROX02" data-component-type="s-search-result">
      <h2 aria-label="Approx Review Only Item" class="a-text-normal"><span>Approx Review Only Item</span></h2>
      <span class="a-price-whole">19<span class="a-price-decimal">.</span></span>
      <span class="a-price-fraction">50</span>
      <a href="/dp/B0APPROX02#customerReviews"><span class="s-underline-text">(2.1K)</span></a>
    </div>
    """
    items = AmazonSearchCrawler()._parse_search_html(html, "US")
    assert [it["asin"] for it in items] == ["B0REAL0001", "B0APPROX02"]
    assert items[0]["title"] == "Pet & Cat's Fountain"
    assert items[0]["price_cents"] == 2799
    assert items[0]["review_count"] == 5357
    assert items[0]["image_url"] == "https://example.invalid/a.jpg?x=1&y=2"
    assert items[0]["brand"] is None and items[0]["sku_key"] is None
    # 仅有近似 "(2.1K)" 时不得编造精确评论数 2100
    assert items[1]["price_cents"] == 1950
    assert items[1]["review_count"] is None


def test_amazon_429_no_retry_and_cooldown_skips_network():
    calls = []
    clock = _FakeClock()
    limiter = SourceRateLimiter({"amazon": 0.0}, clock=clock, sleeper=clock.sleep)

    def opener(req, timeout):
        calls.append(req.full_url)
        raise _http_error(req.full_url, 429, "Too Many Requests", {"Retry-After": "45"})

    crawler = AmazonSearchCrawler(rate_limiter=limiter, max_retries=2, opener=opener, sleeper=clock.sleep)
    assert crawler.search("pet water fountain", "US") == []
    assert len(calls) == 1  # 429 严禁重试
    assert crawler.last_error_code == ERROR_RATE_LIMITED
    assert crawler.last_http_status == 429
    assert crawler.last_retry_after_seconds == 45

    assert crawler.search("pet water fountain", "US") == []
    assert len(calls) == 1  # 冷却期内直接跳过网络
    assert crawler.last_error_code == ERROR_COOLDOWN


def test_amazon_503_bounded_retry_vs_bot_block_no_retry():
    calls = []
    clock = _FakeClock()

    def transient_then_ok(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise _http_error(req.full_url, 503, "Service Temporarily Unavailable")
        return _FakeResp(
            '<div data-asin="B0RETRYOK1" data-component-type="s-search-result">'
            '<h2 aria-label="Recovered Item" class="a-text-normal"><span>Recovered Item</span></h2></div>'
        )

    c1 = AmazonSearchCrawler(max_retries=1, opener=transient_then_ok, sleeper=clock.sleep)
    items = c1.search("pet water fountain", "US")
    assert len(calls) == 2 and items[0]["asin"] == "B0RETRYOK1"
    assert c1.last_error_code == ERROR_OK

    bot_calls = []

    def bot_503(req, timeout):
        bot_calls.append(1)
        raise _http_error(req.full_url, 503, "To discuss automated access to Amazon data please contact us")

    c2 = AmazonSearchCrawler(max_retries=2, opener=bot_503, sleeper=clock.sleep)
    assert c2.search("pet water fountain", "US") == []
    assert len(bot_calls) == 1  # 反爬拦截严禁重试
    assert c2.last_error_code == ERROR_CAPTCHA_OR_BOT

    cap_calls = []

    def captcha_200(req, timeout):
        cap_calls.append(1)
        return _FakeResp("<html><title>Robot Check</title></html>", 200, "https://www.amazon.com/errors/validateCaptcha")

    c3 = AmazonSearchCrawler(max_retries=2, opener=captcha_200, sleeper=clock.sleep)
    assert c3.search("pet water fountain", "US") == []
    assert len(cap_calls) == 1
    assert c3.last_error_code == ERROR_CAPTCHA_OR_BOT


def test_amazon_timeout_and_cache_hit(tmp_path: Path):
    cache = OnlineResearchCache(tmp_path / "c.sqlite3")
    clock = _FakeClock()
    calls = []

    def timeout_opener(req, timeout):
        calls.append(1)
        raise TimeoutError("timed out")

    c_to = AmazonSearchCrawler(max_retries=1, opener=timeout_opener, sleeper=clock.sleep)
    assert c_to.search("pet water fountain", "US") == []
    assert c_to.last_error_code == ERROR_TIMEOUT and len(calls) == 2

    c_non_us = AmazonSearchCrawler(opener=timeout_opener)
    assert c_non_us.search("pet water fountain", "UK") == []
    assert c_non_us.last_error_code == ERROR_UNSUPPORTED_MARKETPLACE

    ok_calls = []

    def ok_opener(req, timeout):
        ok_calls.append(1)
        return _FakeResp(
            '<div data-asin="B0LIVE0001" data-component-type="s-search-result">'
            '<h2 aria-label="Live Fountain" class="a-text-normal"><span>Live Fountain</span></h2>'
            '<span class="a-price-whole">25<span class="a-price-decimal">.</span></span>'
            '<span class="a-price-fraction">00</span></div>'
        )

    c_live = AmazonSearchCrawler(cache=cache, opener=ok_opener)
    first = c_live.search("pet water fountain", "US")
    assert len(ok_calls) == 1 and c_live.last_cached is False
    second = c_live.search("pet water fountain", "US")
    assert len(ok_calls) == 1 and c_live.last_cached is True
    assert second[0]["collected_at"] == first[0]["collected_at"]


def test_google_trends_explore_timeframe_token_quote_cache_and_429(tmp_path: Path, monkeypatch):
    # 强制模拟 pytrends 未安装，走 explore 路径
    monkeypatch.setitem(sys.modules, "pytrends", None)
    monkeypatch.setitem(sys.modules, "pytrends.request", None)

    seen_urls = []
    clock = _FakeClock()
    limiter = SourceRateLimiter({"google_trends": 0.0}, clock=clock, sleeper=clock.sleep)
    cache = OnlineResearchCache(tmp_path / "t.sqlite3")

    def explore_ok(req, timeout):
        seen_urls.append(req.full_url)
        if "/api/explore" in req.full_url:
            assert "today+3-m" in req.full_url or "today%203-m" in req.full_url
            payload = {"widgets": [{"id": "TIMESERIES", "token": "tok+with/slash=1", "request": {"k": "v"}}]}
            return _FakeResp(")]}'\n" + json.dumps(payload))
        assert "token=tok%2Bwith%2Fslash%3D1" in req.full_url
        pts = [{"time": str(1735689600 + i * 86400 * 7), "value": [40 + i]} for i in range(6)]
        return _FakeResp(")]}',\n" + json.dumps({"default": {"timelineData": pts}}))

    p = GoogleTrendsProvider(rate_limiter=limiter, cache=cache, opener=explore_ok)
    d1 = p.fetch("pet water fountain", "US", timeframe="3m")
    assert d1 is not None and d1["source"] == "google_trends_explore"
    assert p.last_dependency_missing == "pytrends"
    assert len(seen_urls) == 2

    d2 = p.fetch("pet water fountain", "US", timeframe="3m")
    assert d2 is not None and p.last_cached is True
    assert d2["collected_at"] == d1["collected_at"]
    assert len(seen_urls) == 2  # 命中缓存，未再请求外网

    # 429 冷却 + 不重试 + 无 mock
    rate_calls = []

    def explore_429(req, timeout):
        rate_calls.append(1)
        raise _http_error(req.full_url, 429, "Too Many Requests", {"Retry-After": "90"})

    p429 = GoogleTrendsProvider(rate_limiter=limiter, cache=cache, opener=explore_429)
    assert p429.fetch("other kw", "US", timeframe="12m") is None
    assert len(rate_calls) == 1
    assert p429.last_error_code == ERROR_RATE_LIMITED
    assert p429.last_retry_after_seconds == 90
    assert p429.fetch("other kw", "US", timeframe="12m") is None
    assert len(rate_calls) == 1
    assert p429.last_error_code == ERROR_COOLDOWN

    # 非 JSON 响应 -> parse_error
    limiter2 = SourceRateLimiter({"google_trends": 0.0}, clock=clock, sleeper=clock.sleep)
    p_bad = GoogleTrendsProvider(rate_limiter=limiter2, opener=lambda r, timeout: _FakeResp("not json"))
    assert p_bad.fetch("other kw", "US") is None
    assert p_bad.last_error_code == ERROR_PARSE


def test_collect_sources_handler_and_chat_partial_online_metadata(tmp_path: Path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pytrends", None)
    monkeypatch.setitem(sys.modules, "pytrends.request", None)
    cache = OnlineResearchCache(tmp_path / "e2e.sqlite3")
    clock = _FakeClock()
    limiter = SourceRateLimiter({"amazon": 0.0, "google_trends": 0.0}, clock=clock, sleeper=clock.sleep)

    amz = AmazonSearchCrawler(
        cache=cache,
        rate_limiter=limiter,
        opener=lambda r, timeout: _FakeResp(
            '<div data-asin="B0ONLINE01" data-component-type="s-search-result">'
            '<h2 aria-label="Online Fountain" class="a-text-normal"><span>Online Fountain</span></h2>'
            '<span class="a-price-whole">31<span class="a-price-decimal">.</span></span>'
            '<span class="a-price-fraction">99</span></div>'
        ),
    )
    gt = GoogleTrendsProvider(
        cache=cache,
        rate_limiter=limiter,
        opener=lambda r, timeout: (_ for _ in ()).throw(_http_error(r.full_url, 429, "Too Many Requests")),
    )
    r1 = handle_online_research(
        {"keyword": "pet water fountain", "marketplace": "US", "mode": "online"},
        amazon_crawler=amz,
        trends_provider=gt,
    )
    assert r1["status"] == "error"
    assert r1["meta"]["partial_success"] is True
    assert r1["meta"]["completeness"] == "partial"
    assert r1["meta"]["cache_hit"] is False
    assert r1["data"]["contains_simulated"] is False
    assert r1["data"]["candidates"][0]["asin"] == "B0ONLINE01"
    assert r1["data"]["trend"]["data"] == []
    assert r1["data"]["recommendation"] == "待核实"
    src_map = {s["source"]: s for s in r1["data"]["sources"]}
    assert src_map["amazon"]["mode"] == "实时" and src_map["amazon"]["error_code"] == ERROR_OK
    assert src_map["google_trends"]["error_code"] == ERROR_RATE_LIMITED
    assert src_map["google_trends"]["http_status"] == 429
    assert src_map["google_trends"]["dependency_missing"] == "pytrends"

    # 第二次：Amazon 走缓存，Trends 处于冷却期
    r2 = collect_sources(
        "pet water fountain", marketplace="US", mode="online",
        amazon_crawler=amz, trends_provider=gt,
    )
    assert r2["overall_label"] == "缓存（部分源失败）"
    st_map = {s.source: s for s in r2["statuses"]}
    assert st_map["amazon"].cached is True and st_map["amazon"].mode == "缓存"
    assert st_map["google_trends"].error_code == ERROR_COOLDOWN

    # Agent 对话在单源失败时阻断模型编造建议
    class _FakeLLM:
        def __init__(self):
            self.n = 0
        def complete(self, messages, tools=None, tool_choice=None):
            self.n += 1
            if self.n == 1:
                return {
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "agent_product_research", "arguments": '{"keyword":"pet water fountain","marketplace":"US"}'},
                    }],
                }
            return {"role": "assistant", "content": "建议立刻大规模备货上架！"}

    monkeypatch.setattr(
        "ecommerce_agent_platform.interface.web.research_online.handle_online_research",
        lambda body: r1,
    )
    orch = AgentOrchestrator(client=_FakeLLM(), dispatcher=AgentToolDispatcher(), external_modes=True)
    resp = orch.handle_turn("在线调研 pet water fountain", mode="online")
    assert resp.status == "pending_verification"
    assert resp.error_code is None
    assert resp.answer_verified is False
    assert "大规模备货" not in resp.text
    assert "趋势" in resp.text
    assert resp.tool_calls[0].result["data"]["candidates"]
    assert resp.tool_calls[0].result["data"]["recommendation"] == "待核实"
    tr_sources = {s["source"]: s for s in resp.tool_calls[0].sources}
    assert tr_sources["google_trends"]["error_code"] == ERROR_RATE_LIMITED
    assert tr_sources["google_trends"]["http_status"] == 429
