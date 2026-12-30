"""双数据源适配器 + 离线 Mock 兜底。

接口签名与老师参考版兼容（参考接口与解析逻辑，未照抄整文件、未运行老师代码）：
- AmazonSearchCrawler.search(keyword, marketplace="US", limit=10) -> list[dict]
- GoogleTrendsProvider.fetch(keyword, marketplace="US", timeframe="12m") -> dict | None

真实采集用标准库 urllib（带超时/UA/限频/TTL 缓存/结构化错误分类）；pytrends 为可选依赖，
缺失时尝试公开 explore 接口并在 last_error / dependency_missing 中标注。
三期口径：mode="online" 采集失败只返回失败原因，不填模拟数据、不自动切换模拟；
模拟仅用户主动选择 mode="mock"。遇验证码/限流/空结果/解析失败立即停止该源，
绝不绕过限制，不用代理凭据，不持久化 Cookie/Token。
"""
from __future__ import annotations

import html as html_mod
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import Candidate, SourceStatus, TrendSeries, now_iso
from .online_controls import (
    DEFAULT_429_COOLDOWN_S,
    ERROR_CAPTCHA_OR_BOT,
    ERROR_CONNECTION_REFUSED,
    ERROR_COOLDOWN,
    ERROR_EMPTY,
    ERROR_HTTP,
    ERROR_NETWORK,
    ERROR_OK,
    ERROR_PARSE,
    ERROR_RATE_LIMITED,
    ERROR_SERVICE_UNAVAILABLE,
    ERROR_TIMEOUT,
    ERROR_UNSUPPORTED_MARKETPLACE,
    OnlineResearchCache,
    SourceRateLimiter,
    build_proxy_opener,
    diagnose_proxy_config,
    get_default_cache,
    get_default_rate_limiter,
    is_connection_refused,
    parse_retry_after,
)

MARKETPLACE_DOMAINS = {"US": "com", "UK": "co.uk", "DE": "de", "JP": "co.jp", "CA": "ca", "AU": "com.au"}
# 三期：Amazon 在线本轮仅支持美国站演示，非 US 不按 USD 乱解析（见 search 守卫）
MARKETPLACE_CURRENCY = {"US": "USD"}
ONLINE_SUPPORTED_MARKETPLACES = {"US"}
# Google Trends 地区代码：US→US，GLOBAL→""（全球），英国站 marketplace=UK 对应 geo=GB（pytrends 与 explore 均用 GB）
TRENDS_GEO = {"US": "US", "GLOBAL": "", "UK": "GB", "GB": "GB", "DE": "DE",
              "JP": "JP", "CA": "CA", "AU": "AU"}
TRENDS_HL = {"US": "en-US", "UK": "en-GB", "GB": "en-GB", "DE": "de-DE",
             "JP": "ja-JP", "CA": "en-CA", "AU": "en-AU"}
TRENDS_TIMEFRAME_MAP = {
    "3m": "today 3-m",
    "6m": "today 6-m",
    "12m": "today 12-m",
    "5y": "today 5-y",
}

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
_AMAZON_BOILERPLATE_TITLES = {
    "check each product page for other buying options.",
}


def trends_geo(marketplace: str) -> str:
    """marketplace → Google Trends geo 代码（US→US，GLOBAL→""，UK→GB）。"""
    return TRENDS_GEO.get((marketplace or "").strip().upper(), (marketplace or "").strip().upper())


def trends_hl(marketplace: str) -> str:
    return TRENDS_HL.get((marketplace or "").strip().upper(), "en-US")


def trends_timeframe(timeframe: str) -> str:
    return TRENDS_TIMEFRAME_MAP.get((timeframe or "").strip().lower(), "today 12-m")


def online_marketplace_supported(marketplace: str) -> bool:
    return (marketplace or "").strip().upper() in ONLINE_SUPPORTED_MARKETPLACES


class ProviderError(Exception):
    pass


def _fixtures_dir() -> Path | None:
    env = os.environ.get("PR_FIXTURES_DIR")
    if env and Path(env).is_dir():
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "tests" / "fixtures" / "product_research"
        if cand.is_dir():
            return cand
        cand2 = parent / "fixtures" / "product_research"
        if cand2.is_dir():
            return cand2
    return None


def load_mock_amazon() -> list[dict]:
    d = _fixtures_dir()
    if d is None:
        raise ProviderError("离线 Mock 夹具目录未找到（tests/fixtures/product_research）")
    data = json.loads((d / "amazon_mock.json").read_text(encoding="utf-8"))
    return data["candidates"]


def load_mock_trends() -> dict:
    d = _fixtures_dir()
    if d is None:
        raise ProviderError("离线 Mock 夹具目录未找到（tests/fixtures/product_research）")
    return json.loads((d / "google_trends_mock.json").read_text(encoding="utf-8"))


DEMO_KEYWORD = "pet water fountain"
DEMO_MARKETPLACE = "US"


def _normalize_keyword(keyword: str) -> str:
    return " ".join((keyword or "").strip().lower().split())


def matches_demo_sample(keyword: str, marketplace: str = "US") -> bool:
    """PR-02：离线/降级模拟样例仅对应演示词+演示站点，规范化后严格匹配。"""
    return (_normalize_keyword(keyword) == DEMO_KEYWORD
            and (marketplace or "").strip().upper() == DEMO_MARKETPLACE)


def _unmatched_reason(keyword: str, marketplace: str, failure: str | None) -> str:
    base = (f"无对应模拟样例：关键词「{keyword}」/站点「{marketplace}」未命中演示样例"
            f"（{DEMO_KEYWORD} / {DEMO_MARKETPLACE}），请切回演示词或待核实，禁止串用其他商品数据")
    return f"{failure}；{base}" if failure else base


def load_mock_extras() -> dict:
    """评论/关键词/供应商等演示夹具（全部模拟标注）。"""
    d = _fixtures_dir()
    if d is None:
        return {}
    p = d / "research_extras_mock.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, socket.timeout)):
        return True
    return "timed out" in str(exc).lower()


def _detect_amazon_bot_block(html: str, final_url: str = "") -> bool:
    url_lower = (final_url or "").lower()
    if "validatecaptcha" in url_lower or "/errors/" in url_lower:
        return True
    lowered = (html or "").lower()
    markers = (
        "errors/validatecaptcha",
        "robot check",
        "enter the characters you see below",
        "sorry, we just need to make sure you're not a robot",
        "automated access to amazon data",
    )
    if any(m in lowered for m in markers):
        return True
    if re.search(r"<title[^>]*>[^<]*(captcha|robot check)[^<]*</title>", lowered):
        return True
    return False


class AmazonSearchCrawler:
    def __init__(
        self,
        timeout: float = 15.0,
        *,
        rate_limiter: SourceRateLimiter | None = None,
        cache: OnlineResearchCache | None = None,
        max_retries: int = 0,
        opener=None,
        sleeper=time.sleep,
        proxy_mode: str | None = None,
    ):
        self.timeout = timeout
        self._rate_limiter = rate_limiter
        self._cache = cache
        self._max_retries = max(0, int(max_retries))
        self._opener = opener
        self._sleeper = sleeper
        self._proxy_mode = proxy_mode
        self._reset_last()

    def _reset_last(self) -> None:
        self.last_error: str | None = None
        self.last_error_code: str | None = None
        self.last_http_status: int | None = None
        self.last_retry_after_seconds: int | None = None
        self.last_cached: bool = False
        self.last_collected_at: str | None = None
        self.last_elapsed_ms: int | None = None
        self.last_dependency_missing: str | None = None

    def _urlopen(self, req: urllib.request.Request):
        if self._opener is not None:
            return self._opener(req, timeout=self.timeout)
        opener, _proxies = build_proxy_opener(self._proxy_mode)
        try:
            return opener(req, timeout=self.timeout)
        except urllib.error.URLError as exc:
            # Only recover from a refused local proxy before any HTTP response.
            from .online_controls import resolve_proxies, _proxy_endpoint
            mode, source, env = resolve_proxies(self._proxy_mode)
            if (mode != "auto" or source != "env"
                    or not isinstance(exc.reason, ConnectionRefusedError)):
                raise
            system = resolve_proxies("system")[2]
            old = _proxy_endpoint(env.get("https"))
            new = _proxy_endpoint(system.get("https"))
            local = {"127.0.0.1", "localhost", "::1"}
            if not (old and new and old != new and old[1] in local and new[1] in local):
                raise
            fallback, _ = build_proxy_opener("system")
            # urllib mutates the request when attaching a proxy.
            fresh = urllib.request.Request(req.full_url, headers=req.headers)
            return fallback(fresh, timeout=self.timeout)

    def search(self, keyword: str, marketplace: str = "US", limit: int = 10, *, refresh: bool = False) -> list[dict]:
        self._reset_last()
        started = time.perf_counter()
        mp = (marketplace or "").strip().upper()
        if not online_marketplace_supported(mp):
            self.last_error_code = ERROR_UNSUPPORTED_MARKETPLACE
            self.last_error = (f"Amazon 在线采集本轮仅支持美国站（US）演示，站点「{marketplace}」不支持，"
                               "未按 USD 解析其他站点价格；请切换 US 站在线，或由用户主动选择模拟模式")
            self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
            return []

        if self._cache is not None and not refresh:
            hit = self._cache.get("amazon", mp, keyword, timeframe="")
            if hit is not None:
                cached_items, collected_at = hit
                self.last_cached = True
                self.last_collected_at = collected_at
                self.last_error_code = ERROR_OK
                self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                return list(cached_items)[:limit]

        if self._rate_limiter is not None:
            cooldown_left = self._rate_limiter.check_cooldown("amazon")
            if cooldown_left is not None:
                self.last_error_code = ERROR_COOLDOWN
                self.last_retry_after_seconds = cooldown_left
                self.last_error = f"Amazon 处于限流冷却期（剩余约 {cooldown_left} 秒），已跳过请求，不绕过限制"
                self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                return []

        domain = MARKETPLACE_DOMAINS.get(mp, "com")
        url = f"https://www.amazon.{domain}/s?k={urllib.parse.quote_plus(keyword)}&ref=nb_sb_noss"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

        html = None
        final_url = url
        for attempt in range(self._max_retries + 1):
            if self._rate_limiter is not None:
                self._rate_limiter.wait_turn("amazon")
            try:
                with self._urlopen(req) as resp:
                    self.last_http_status = getattr(resp, "status", 200)
                    final_url = resp.geturl() if hasattr(resp, "geturl") else url
                    html = resp.read().decode("utf-8", errors="ignore")
                break
            except urllib.error.HTTPError as e:
                code = e.code
                self.last_http_status = code
                retry_after = parse_retry_after(getattr(e, "headers", None))
                self.last_retry_after_seconds = retry_after
                body_snippet = ""
                try:
                    body_snippet = e.read(16384).decode("utf-8", errors="ignore")
                except Exception:
                    body_snippet = ""
                if _detect_amazon_bot_block(body_snippet, ""):
                    self.last_error_code = ERROR_CAPTCHA_OR_BOT
                    self.last_error = f"Amazon HTTP {code} 触发验证码/反爬拦截，已立即停止该源，不绕过限制"
                    self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                    return []
                if code == 429:
                    self.last_error_code = ERROR_RATE_LIMITED
                    cooldown = retry_after if retry_after is not None else DEFAULT_429_COOLDOWN_S
                    if self._rate_limiter is not None:
                        self._rate_limiter.set_cooldown("amazon", cooldown, reason=ERROR_RATE_LIMITED)
                    ra_hint = f"，Retry-After={retry_after}s" if retry_after is not None else ""
                    self.last_error = f"Amazon HTTP 429（限流{ra_hint}），已立即停止该源，不重试、不绕过限制"
                    self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                    return []
                if code == 503:
                    self.last_error_code = ERROR_SERVICE_UNAVAILABLE
                    can_retry = attempt < self._max_retries and (retry_after is None or retry_after <= 5)
                    if can_retry:
                        self._sleeper(float(retry_after) if retry_after is not None else min(2.0 * (2 ** attempt), 5.0))
                        continue
                    ra_hint = f"，Retry-After={retry_after}s" if retry_after is not None else ""
                    self.last_error = f"Amazon HTTP 503（服务不可用或限流拦截{ra_hint}），已停止该源，不绕过限制"
                    self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                    return []
                self.last_error_code = ERROR_HTTP
                self.last_error = f"Amazon HTTP {code}（可能限流/拦截），已停止该源，不绕过限制"
                self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                return []
            except Exception as e:  # 网络失败/超时/连接拒绝等，隔离该源
                if is_connection_refused(e):
                    self.last_error_code = ERROR_CONNECTION_REFUSED
                    diag = diagnose_proxy_config(self._proxy_mode)
                    extra = f"；{diag['hint']}" if diag.get("hint") else ""
                    self.last_error = f"Amazon 连接被拒绝（{type(e).__name__}）{extra}"
                elif _is_timeout_exception(e):
                    self.last_error_code = ERROR_TIMEOUT
                    if attempt < self._max_retries:
                        self._sleeper(min(1.5 * (2 ** attempt), 5.0))
                        continue
                    self.last_error = f"Amazon 请求超时：{type(e).__name__}: {e}"
                else:
                    self.last_error_code = ERROR_NETWORK
                    self.last_error = f"Amazon 网络失败：{type(e).__name__}: {e}"
                self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                return []

        if html is None:
            self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
            return []

        if _detect_amazon_bot_block(html, final_url):
            self.last_error_code = ERROR_CAPTCHA_OR_BOT
            self.last_error = "Amazon 触发验证码/robot check，已立即停止该源，不绕过验证码"
            self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
            return []
        try:
            items = self._parse_search_html(html, mp)
        except Exception as e:
            self.last_error_code = ERROR_PARSE
            self.last_error = f"Amazon 解析失败：{type(e).__name__}: {e}"
            self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
            return []
        if not items:
            self.last_error_code = ERROR_EMPTY
            self.last_error = "Amazon 空结果/页面结构变化，未解析到候选"
            self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
            return []
        collected_at = items[0].get("collected_at") or now_iso()
        self.last_collected_at = collected_at
        self.last_error_code = ERROR_OK
        self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
        if self._cache is not None:
            self._cache.set("amazon", mp, keyword, items, collected_at, timeframe="")
        return items[:limit]

    def _parse_search_html(self, html: str, marketplace: str) -> list[dict]:
        """谨慎提取：优先按 s-search-result 卡片起始标签切块，避免跨卡片串字段，缺失留 null。"""
        currency = MARKETPLACE_CURRENCY.get(marketplace.upper(), "USD")
        domain = MARKETPLACE_DOMAINS.get(marketplace.upper(), "com")
        collected = now_iso()

        # 匹配卡片起始 <div ...>（支持 s-search-result 及兼容的 s-result-item[data-asin]），
        # 并过滤非商品提示标题，防止跨卡片串字段及旧夹具兼容性丢失。
        card_matches = list(re.finditer(
            r'<div\b[^>]*(?:data-component-type="s-search-result"|class="[^"]*s-result-item[^"]*"[^>]*data-asin="[A-Z0-9]{10}")[^>]*>',
            html,
            re.S,
        ))
        if not card_matches:
            card_matches = list(re.finditer(r'data-asin="[A-Z0-9]{10}"', html))

        items, seen = [], set()
        for i, match in enumerate(card_matches):
            start = match.start()
            end = card_matches[i + 1].start() if i + 1 < len(card_matches) else min(len(html), start + 25000)
            block = html[start:end]
            open_tag = match.group(0)
            m = re.search(r'data-asin="([A-Z0-9]{10})"', open_tag) or re.search(r'data-asin="([A-Z0-9]{10})"', block)
            if not m or m.group(1) in seen:
                continue
            asin = m.group(1)

            title = None
            title_candidates = [
                re.search(r'<h2\b[^>]*class="[^"]*a-text-normal[^"]*"[^>]*>.*?<span[^>]*>(.*?)</span>', block, re.S),
                re.search(r'<h2\b[^>]*aria-label="([^"]+)"', block, re.S),
                re.search(r'<h2\b[^>]*>.*?<span[^>]*>(.*?)</span>', block, re.S),
                re.search(r'class="[^"]*a-text-normal[^"]*"[^>]*>(.*?)</span>', block, re.S),
            ]
            for tm in title_candidates:
                if tm:
                    cleaned = html_mod.unescape(re.sub(r"<[^>]+>", "", tm.group(1)))
                    cleaned = re.sub(r"\s+", " ", cleaned).strip()
                    if cleaned and cleaned.lower() not in _AMAZON_BOILERPLATE_TITLES:
                        title = cleaned
                        break
            if not title:
                continue
            seen.add(asin)

            price_cents = None
            # 真实 Amazon 搜索页常见：<span class="a-price-whole">27<span class="a-price-decimal">.</span></span><span class="a-price-fraction">99</span>
            pm = re.search(
                r'class="a-price-whole">([\d,]+)(?:<span[^>]*>\.</span>)?</span>\s*<span class="a-price-fraction">(\d{2})</span>',
                block,
            )
            if pm:
                price_cents = int(pm.group(1).replace(",", "")) * 100 + int(pm.group(2))
            else:
                pm2 = re.search(r'class="a-offscreen">\$([\d,]+\.\d{2})</span>', block)
                if pm2:
                    price_cents = int(Decimal(pm2.group(1).replace(",", "")) * 100)

            rating = None
            rm = re.search(r'([\d.]+) out of 5 stars', block)
            if rm:
                rating = rm.group(1)

            # 仅采信精确整数字评论数，不把 "(5.3K)" 近似值编造为 5300
            review_count = None
            cm = (
                re.search(r'id="acrCustomerReviewText"[^>]*>([\d,]+)', block)
                or re.search(r'aria-label="([\d,]+)\s+ratings?"', block)
            )
            if cm:
                review_count = int(cm.group(1).replace(",", ""))

            img = None
            im = re.search(r'class="s-image"[^>]*src="([^"]+)"', block)
            if im:
                img = html_mod.unescape(im.group(1))

            items.append({
                "asin": asin, "title": title, "brand": None,  # 搜索页品牌常缺失，留 null 不编造
                "price_cents": price_cents, "currency": currency,
                "rating": rating, "review_count": review_count, "rank": len(items) + 1,
                "url": f"https://www.amazon.{domain}/dp/{asin}", "image_url": img,
                "collected_at": collected, "store_id": None, "sku_key": None,
            })
        return items


class GoogleTrendsProvider:
    def __init__(
        self,
        timeout: float = 15.0,
        *,
        rate_limiter: SourceRateLimiter | None = None,
        cache: OnlineResearchCache | None = None,
        opener=None,
        proxy_mode: str | None = None,
    ):
        self.timeout = timeout
        self._rate_limiter = rate_limiter
        self._cache = cache
        self._opener = opener
        self._proxy_mode = proxy_mode
        self._reset_last()

    def _reset_last(self) -> None:
        self.last_error: str | None = None
        self.last_error_code: str | None = None
        self.last_http_status: int | None = None
        self.last_retry_after_seconds: int | None = None
        self.last_cached: bool = False
        self.last_collected_at: str | None = None
        self.last_elapsed_ms: int | None = None
        self.last_dependency_missing: str | None = None

    def _urlopen(self, req: urllib.request.Request):
        if self._opener is not None:
            return self._opener(req, timeout=self.timeout)
        opener, _proxies = build_proxy_opener(self._proxy_mode)
        return opener(req, timeout=self.timeout)

    def fetch(self, keyword: str, marketplace: str = "US", timeframe: str = "12m") -> dict | None:
        self._reset_last()
        started = time.perf_counter()
        mp = (marketplace or "").strip().upper()
        geo = trends_geo(mp)  # UK→GB
        hl = trends_hl(mp)
        tf = trends_timeframe(timeframe)

        if self._cache is not None:
            hit = self._cache.get("google_trends", mp, keyword, timeframe=tf)
            if hit is not None:
                cached_data, collected_at = hit
                if isinstance(cached_data, dict) and cached_data.get("geo") == geo:
                    self.last_cached = True
                    self.last_collected_at = collected_at
                    self.last_error_code = ERROR_OK
                    self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                    return dict(cached_data)

        if self._rate_limiter is not None:
            cooldown_left = self._rate_limiter.check_cooldown("google_trends")
            if cooldown_left is not None:
                self.last_error_code = ERROR_COOLDOWN
                self.last_retry_after_seconds = cooldown_left
                self.last_error = f"Google Trends 处于限流冷却期（剩余约 {cooldown_left} 秒），已跳过请求，不重试、不绕过限制"
                self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                return None

        # 优先 pytrends（可选依赖）；缺失则尝试公开 explore 接口；失败返回 None，不填模拟
        try:
            from pytrends.request import TrendReq  # type: ignore
        except ImportError:
            self.last_dependency_missing = "pytrends"
            return self._fetch_via_explore(keyword, mp, geo, tf, hl=hl, started=started)

        if self._rate_limiter is not None:
            self._rate_limiter.wait_turn("google_trends")
        try:
            _opener, resolved_proxies = build_proxy_opener(self._proxy_mode)
            requests_args = {"proxies": resolved_proxies} if resolved_proxies is not None else {"proxies": {}}
            pytrends = TrendReq(hl=hl, tz=0, timeout=(self.timeout, self.timeout), requests_args=requests_args)
            pytrends.build_payload([keyword], geo=geo, timeframe=tf)
            df = pytrends.interest_over_time()
            if df is None or df.empty or keyword not in df.columns:
                self.last_error_code = ERROR_EMPTY
                self.last_error = "Google Trends 空结果"
                self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                return None
            points = []
            for idx, v in df[keyword].items():
                if isinstance(v, bool) or v is None:
                    continue
                try:
                    num = int(v)
                except (TypeError, ValueError):
                    continue
                points.append({"date": idx.strftime("%Y-%m-%d"), "value": num})
            if not points:
                self.last_error_code = ERROR_EMPTY
                self.last_error = "Google Trends 返回空/无效时间序列"
                self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
                return None
            summary = self._summarize(keyword, points, source="google_trends_pytrends", geo=geo, timeframe=tf, marketplace=mp)
            self.last_collected_at = summary["collected_at"]
            self.last_error_code = ERROR_OK
            self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
            if self._cache is not None:
                self._cache.set("google_trends", mp, keyword, summary, summary["collected_at"], timeframe=tf)
            return summary
        except Exception as e:
            err_text = str(e)
            if "429" in err_text or "toomanyrequests" in type(e).__name__.lower():
                self.last_http_status = 429
                self.last_error_code = ERROR_RATE_LIMITED
                if self._rate_limiter is not None:
                    self._rate_limiter.set_cooldown("google_trends", DEFAULT_429_COOLDOWN_S, reason=ERROR_RATE_LIMITED)
                self.last_error = f"Google Trends HTTP 429（限流）：{type(e).__name__}: {e}；已停止该源，不重试、不绕过限制"
            elif "503" in err_text:
                self.last_http_status = 503
                self.last_error_code = ERROR_SERVICE_UNAVAILABLE
                self.last_error = f"Google Trends HTTP 503：{type(e).__name__}: {e}；已停止该源"
            elif is_connection_refused(e):
                self.last_error_code = ERROR_CONNECTION_REFUSED
                diag = diagnose_proxy_config(self._proxy_mode)
                extra = f"；{diag['hint']}" if diag.get("hint") else ""
                self.last_error = f"Google Trends 连接被拒绝（{type(e).__name__}）{extra}"
            elif _is_timeout_exception(e):
                self.last_error_code = ERROR_TIMEOUT
                self.last_error = f"Google Trends 请求超时：{type(e).__name__}: {e}"
            else:
                self.last_error_code = ERROR_NETWORK
                self.last_error = f"Google Trends 采集失败：{type(e).__name__}: {e}"
            self.last_elapsed_ms = int((time.perf_counter() - started) * 1000)
            return None

    def _fetch_via_explore(
        self,
        keyword: str,
        marketplace: str,
        geo: str,
        tf: str,
        *,
        hl: str = "en-US",
        started: float | None = None,
    ) -> dict | None:
        t0 = started if started is not None else time.perf_counter()
        if self._rate_limiter is not None:
            self._rate_limiter.wait_turn("google_trends")
        req_obj = {"comparisonItem": [{"keyword": keyword, "geo": geo, "time": tf}],
                   "category": 0, "property": ""}
        url = (f"https://trends.google.com/trends/api/explore?hl={urllib.parse.quote(hl)}&tz=0&req="
               + urllib.parse.quote(json.dumps(req_obj)))
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _UA,
                "Accept": "application/json,text/plain,*/*",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        try:
            with self._urlopen(req) as resp:
                self.last_http_status = getattr(resp, "status", 200)
                text = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            self.last_http_status = e.code
            retry_after = parse_retry_after(getattr(e, "headers", None))
            self.last_retry_after_seconds = retry_after
            if e.code == 429:
                self.last_error_code = ERROR_RATE_LIMITED
                cooldown = retry_after if retry_after is not None else DEFAULT_429_COOLDOWN_S
                if self._rate_limiter is not None:
                    self._rate_limiter.set_cooldown("google_trends", cooldown, reason=ERROR_RATE_LIMITED)
                ra_hint = f"，Retry-After={retry_after}s" if retry_after is not None else ""
                self.last_error = f"Google Trends HTTP 429（限流{ra_hint}），已停止该源，不重试；pytrends 未安装"
            elif e.code == 503:
                self.last_error_code = ERROR_SERVICE_UNAVAILABLE
                self.last_error = "Google Trends HTTP 503（服务不可用），已停止该源；pytrends 未安装"
            else:
                self.last_error_code = ERROR_HTTP
                self.last_error = f"Google Trends HTTP {e.code}（可能限流），已停止该源；pytrends 未安装"
            self.last_elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return None
        except Exception as e:
            if is_connection_refused(e):
                self.last_error_code = ERROR_CONNECTION_REFUSED
                diag = diagnose_proxy_config(self._proxy_mode)
                extra = f"；{diag['hint']}" if diag.get("hint") else ""
                self.last_error = f"Google Trends 连接被拒绝（{type(e).__name__}）{extra}；pytrends 未安装"
            elif _is_timeout_exception(e):
                self.last_error_code = ERROR_TIMEOUT
                self.last_error = f"Google Trends 请求超时：{type(e).__name__}: {e}；pytrends 未安装"
            else:
                self.last_error_code = ERROR_NETWORK
                self.last_error = f"Google Trends 网络失败：{type(e).__name__}: {e}；pytrends 未安装"
            self.last_elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return None
        try:
            if "{" not in text:
                raise ValueError("响应不含 JSON 对象")
            payload = json.loads(text[text.index("{"):])
            widget = next(w for w in payload["widgets"] if w.get("id") == "TIMESERIES")
            token, wreq = widget["token"], widget["request"]
            wurl = (f"https://trends.google.com/trends/api/widgetdata/multiline?hl={urllib.parse.quote(hl)}&tz=0&req="
                    + urllib.parse.quote(json.dumps(wreq))
                    + f"&token={urllib.parse.quote(str(token), safe='')}")
            req2 = urllib.request.Request(
                wurl,
                headers={
                    "User-Agent": _UA,
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            if self._rate_limiter is not None:
                self._rate_limiter.wait_turn("google_trends")
            with self._urlopen(req2) as resp:
                self.last_http_status = getattr(resp, "status", 200)
                text2 = resp.read().decode("utf-8", errors="ignore")
            if "{" not in text2:
                raise ValueError("widgetdata 响应不含 JSON 对象")
            payload2 = json.loads(text2[text2.index("{"):])
            points = []
            for row in payload2["default"]["timelineData"]:
                if not isinstance(row, dict) or "time" not in row:
                    continue
                vals = row.get("value")
                if not isinstance(vals, list) or not vals:
                    continue
                raw_val = vals[0]
                if isinstance(raw_val, bool) or raw_val is None:
                    continue
                try:
                    num = int(raw_val)
                    d = datetime.fromtimestamp(int(row["time"]), tz=timezone.utc).strftime("%Y-%m-%d")
                except (TypeError, ValueError, OSError):
                    continue
                points.append({"date": d, "value": num})
            if not points:
                self.last_error_code = ERROR_EMPTY
                self.last_error = "Google Trends 空结果（widgetdata 无有效时间序列）"
                self.last_elapsed_ms = int((time.perf_counter() - t0) * 1000)
                return None
            summary = self._summarize(keyword, points, source="google_trends_explore", geo=geo, timeframe=tf, marketplace=marketplace)
            self.last_collected_at = summary["collected_at"]
            self.last_error_code = ERROR_OK
            self.last_elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if self._cache is not None:
                self._cache.set("google_trends", marketplace, keyword, summary, summary["collected_at"], timeframe=tf)
            return summary
        except urllib.error.HTTPError as e:
            self.last_http_status = e.code
            retry_after = parse_retry_after(getattr(e, "headers", None))
            self.last_retry_after_seconds = retry_after
            if e.code == 429:
                self.last_error_code = ERROR_RATE_LIMITED
                cooldown = retry_after if retry_after is not None else DEFAULT_429_COOLDOWN_S
                if self._rate_limiter is not None:
                    self._rate_limiter.set_cooldown("google_trends", cooldown, reason=ERROR_RATE_LIMITED)
                self.last_error = "Google Trends widgetdata HTTP 429（限流），已停止该源，不重试；pytrends 未安装"
            else:
                self.last_error_code = ERROR_HTTP
                self.last_error = f"Google Trends widgetdata HTTP {e.code}，已停止该源；pytrends 未安装"
            self.last_elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return None
        except Exception as e:
            self.last_error_code = ERROR_PARSE
            self.last_error = f"Google Trends 解析失败：{type(e).__name__}: {e}；pytrends 未安装"
            self.last_elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return None

    def _summarize(
        self,
        keyword: str,
        points: list[dict],
        source: str,
        *,
        geo: str = "",
        timeframe: str = "today 12-m",
        marketplace: str = "US",
    ) -> dict:
        vals = [p["value"] for p in points if p["value"] is not None]
        direction, growth = None, None
        if len(vals) >= 6:
            third = max(1, len(vals) // 3)
            head = sum(vals[:third]) / third
            tail = sum(vals[-third:]) / third
            if head:
                growth = str(Decimal(str(tail - head)) / Decimal(str(head)))
            direction = "上行" if tail > head * 1.1 else ("下行" if tail < head * 0.9 else "平稳")
        peak = max(points, key=lambda p: p["value"] or -1) if points else None
        ts = now_iso()
        geo_label = "全球(geo=\"\")" if not geo else geo
        return {
            "keyword": keyword, "data": points, "direction": direction,
            "growth": growth, "yoy_growth": None,  # 无去年同期证据不编造
            "yoy_evidence": None, "seasonality_evidence": None,
            "evidence": f"相对热度指数首尾三分段均值对比（{source}，地区={geo_label}，时间范围={timeframe}，点数={len(points)}），非实际销量",
            "formula": "growth=(尾段均值-首段均值)/首段均值",
            "peak_months": [{"month": peak["date"][:7], "value": peak["value"]}] if peak else [],
            "source": source, "confidence": "medium",
            "geo": geo, "geo_label": geo_label,
            "marketplace": marketplace, "timeframe": timeframe,
            "point_count": len(points),
            "data_timestamp": ts, "collected_at": ts,
        }


def _status_from_provider(source: str, obj: Any, ok: bool, failure_msg: str | None) -> SourceStatus:
    cached = bool(getattr(obj, "last_cached", False)) if ok else False
    collected_at = getattr(obj, "last_collected_at", None) or now_iso()
    error_code = getattr(obj, "last_error_code", None)
    if ok and not error_code:
        error_code = ERROR_OK
    http_status = getattr(obj, "last_http_status", None)
    retry_after = getattr(obj, "last_retry_after_seconds", None)
    elapsed_ms = getattr(obj, "last_elapsed_ms", None)
    dep_missing = getattr(obj, "last_dependency_missing", None)
    if ok:
        return SourceStatus(
            source, "缓存" if cached else "实时", collected_at, None, False, "ok",
            error_code=error_code, http_status=http_status,
            retry_after_seconds=retry_after, cached=cached,
            elapsed_ms=elapsed_ms, dependency_missing=dep_missing,
        )
    return SourceStatus(
        source, "失败", collected_at,
        f"{failure_msg}；在线模式不填模拟数据、不自动切换模拟，"
        "如需演示请由用户主动选择模拟模式",
        False, "error",
        error_code=error_code, http_status=http_status,
        retry_after_seconds=retry_after, cached=False,
        elapsed_ms=elapsed_ms, dependency_missing=dep_missing,
    )


def collect_sources(keyword: str, marketplace: str = "US", online: bool = False,
                    amazon_crawler=None, trends_provider=None,
                    amazon_timeout: float = 15.0, trends_timeout: float = 15.0,
                    mode: str | None = None,
                    rate_limiter: SourceRateLimiter | None = None,
                    cache: OnlineResearchCache | None = None,
                    use_default_cache: bool = True,
                    dimensions: tuple[str, ...] | None = None) -> dict:
    """双源独立隔离采集（三期 mode 语义；支持按 dimensions 单源查询）。

    mode="online"：真实采集；任一源失败只返回失败原因，该源候选/趋势为空，
        不填模拟数据、不自动切换模拟（覆盖上一轮「在线失败切 Mock」旧口径）。
        默认自动启用限频、冷却与本地 SQLite TTL 缓存（仅对真实默认爬虫生效）。
    mode="mock"：用户主动选择的离线模拟；仅命中演示样例（PR-02）才返回模拟
        数据，未命中标待核实不串用。
    mode=None 时兼容旧参数：online=True→"online"，online=False→"mock"。
    dimensions=None 表示同时采集 amazon 与 google_trends；传入 ("google_trends",) 或 ("amazon",)
        时仅调用所选数据源，另一源调用次数严格为 0。
    """
    if mode is None:
        mode = "online" if online else "mock"
    if mode not in ("online", "mock"):
        raise ValueError(f"mode 须为 online/mock，收到 {mode!r}")
    requested = ("amazon", "google_trends") if dimensions is None else tuple(dict.fromkeys(dimensions))
    if not requested or any(src not in ("amazon", "google_trends") for src in requested):
        raise ValueError(f"dimensions 仅允许 amazon / google_trends，收到 {dimensions!r}")
    statuses: list[SourceStatus] = []
    candidates: list[Candidate] = []
    trend: TrendSeries | None = None

    if mode == "online":
        active_limiter = rate_limiter or get_default_rate_limiter()
        active_cache = cache if cache is not None else (get_default_cache() if use_default_cache else None)

        if "amazon" in requested:
            # --- Amazon（真实） ---
            crawler = amazon_crawler or AmazonSearchCrawler(
                timeout=amazon_timeout,
                rate_limiter=active_limiter,
                cache=active_cache,
                max_retries=1,
            )
            try:
                raw = crawler.search(keyword, marketplace=marketplace, limit=10)
            except Exception as e:
                raw = []
                amazon_failure = f"Amazon 异常隔离：{type(e).__name__}: {e}"
            else:
                amazon_failure = None if raw else (
                    getattr(crawler, "last_error", None) or "Amazon 无结果")
            if raw:
                candidates = [Candidate.from_dict(d) for d in raw]
                statuses.append(_status_from_provider("amazon", crawler, True, None))
            else:
                statuses.append(_status_from_provider("amazon", crawler, False, amazon_failure))

        if "google_trends" in requested:
            # --- Google Trends（真实） ---
            provider = trends_provider or GoogleTrendsProvider(
                timeout=trends_timeout,
                rate_limiter=active_limiter,
                cache=active_cache,
            )
            try:
                raw_t = provider.fetch(keyword, marketplace=marketplace, timeframe="12m")
            except Exception as e:
                raw_t = None
                trends_failure = f"Google Trends 异常隔离：{type(e).__name__}: {e}"
            else:
                trends_failure = None if raw_t else (
                    getattr(provider, "last_error", None) or "Google Trends 无结果")
            if raw_t:
                trend = TrendSeries.from_dict(raw_t)
                statuses.append(_status_from_provider("google_trends", provider, True, None))
            else:
                trend = TrendSeries(keyword=keyword, points=[], direction=None,
                                    evidence="在线采集失败，趋势数据缺失，不填模拟数据")
                statuses.append(_status_from_provider("google_trends", provider, False, trends_failure))
        else:
            trend = TrendSeries(keyword=keyword, points=[], direction=None,
                                evidence="单工具查询未请求趋势数据源")

        failures = [s for s in statuses if s.status == "error"]
        cached_ok = [s for s in statuses if s.status == "ok" and s.cached]
        total_sources = len(statuses)
        if total_sources > 0 and len(failures) == total_sources:
            overall_label = "在线采集失败"
        elif failures:
            overall_label = "缓存（部分源失败）" if cached_ok else "实时（部分源失败）"
        elif total_sources > 0 and len(cached_ok) == total_sources:
            overall_label = "缓存"
        elif cached_ok:
            overall_label = "实时（含缓存）"
        else:
            overall_label = "实时"
        return {"candidates": candidates, "trend": trend, "statuses": statuses,
                "contains_simulated": False, "overall_label": overall_label,
                "mode": mode}

    # --- mode="mock"：用户主动离线模拟（PR-02 演示样例匹配） ---
    if matches_demo_sample(keyword, marketplace):
        if "amazon" in requested:
            candidates = [Candidate.from_dict(d) for d in load_mock_amazon()]
            statuses.append(SourceStatus("amazon", "模拟", now_iso(),
                                         "用户主动选择模拟模式，使用演示模拟数据", True, "ok"))
        if "google_trends" in requested:
            trend = TrendSeries.from_dict(load_mock_trends())
            statuses.append(SourceStatus("google_trends", "模拟", now_iso(),
                                         "用户主动选择模拟模式，使用演示模拟数据", True, "ok"))
        else:
            trend = TrendSeries(keyword=keyword, points=[], direction=None,
                                evidence="单工具查询未请求趋势数据源")
        overall_label = "含模拟"
    else:
        trend = TrendSeries(keyword=keyword, points=[], direction=None,
                            evidence="无对应模拟样例，趋势待核实，不串用其他商品趋势")
        for source in requested:
            statuses.append(SourceStatus(
                source, "未命中", now_iso(),
                _unmatched_reason(keyword, marketplace, None),
                False, "pending_verification"))
        overall_label = "待核实（未命中演示样例）"
    return {"candidates": candidates, "trend": trend, "statuses": statuses,
            "contains_simulated": any(s.simulated for s in statuses),
            "overall_label": overall_label, "mode": mode}
