"""双数据源适配器 + 离线 Mock 兜底。

接口签名与老师参考版兼容（参考接口与解析逻辑，未照抄整文件、未运行老师代码）：
- AmazonSearchCrawler.search(keyword, marketplace="US", limit=10) -> list[dict]
- GoogleTrendsProvider.fetch(keyword, marketplace="US", timeframe="12m") -> dict | None

真实采集用标准库 urllib（带超时/UA）；pytrends 为可选依赖，缺失时尝试公开
explore 接口并在 last_error 中标注。三期口径：mode="online" 采集失败只返回
失败原因，不填模拟数据、不自动切换模拟；模拟仅用户主动选择 mode="mock"。
遇验证码/限流/空结果/解析失败立即停止该源，绝不绕过限制，不用代理凭据。
"""
from __future__ import annotations
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

from .models import Candidate, SourceStatus, TrendSeries, now_iso

MARKETPLACE_DOMAINS = {"US": "com", "UK": "co.uk", "DE": "de", "JP": "co.jp", "CA": "ca", "AU": "com.au"}
# 三期：Amazon 在线本轮仅支持美国站演示，非 US 不按 USD 乱解析（见 search 守卫）
MARKETPLACE_CURRENCY = {"US": "USD"}
ONLINE_SUPPORTED_MARKETPLACES = {"US"}
# Google Trends 地区代码：英国站 marketplace=UK 对应 geo=GB（pytrends 与 explore 均用 GB）
TRENDS_GEO = {"US": "", "GLOBAL": "", "UK": "GB", "GB": "GB", "DE": "DE",
              "JP": "JP", "CA": "CA", "AU": "AU"}
TRENDS_HL = {"US": "en-US", "UK": "en-GB", "GB": "en-GB", "DE": "de-DE",
             "JP": "ja-JP", "CA": "en-CA", "AU": "en-AU"}


def trends_geo(marketplace: str) -> str:
    """marketplace → Google Trends geo 代码（UK→GB；US 为空串表示美国默认）。"""
    return TRENDS_GEO.get((marketplace or "").strip().upper(), (marketplace or "").strip().upper())


def trends_hl(marketplace: str) -> str:
    return TRENDS_HL.get((marketplace or "").strip().upper(), "en-US")


def online_marketplace_supported(marketplace: str) -> bool:
    return (marketplace or "").strip().upper() in ONLINE_SUPPORTED_MARKETPLACES
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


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


class AmazonSearchCrawler:
    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout
        self.last_error: str | None = None

    def search(self, keyword: str, marketplace: str = "US", limit: int = 10) -> list[dict]:
        self.last_error = None
        if not online_marketplace_supported(marketplace):
            self.last_error = (f"Amazon 在线采集本轮仅支持美国站（US）演示，站点「{marketplace}」不支持，"
                               "未按 USD 解析其他站点价格；请切换 US 站在线，或由用户主动选择模拟模式")
            return []
        domain = MARKETPLACE_DOMAINS.get(marketplace.upper(), "com")
        url = f"https://www.amazon.{domain}/s?k={urllib.parse.quote_plus(keyword)}&ref=nb_sb_noss"
        req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            self.last_error = f"Amazon HTTP {e.code}（可能限流/拦截），已停止该源，不绕过限制"
            return []
        except Exception as e:  # 网络失败/超时等，隔离该源
            self.last_error = f"Amazon 网络失败/超时：{type(e).__name__}: {e}"
            return []
        lowered = html.lower()
        if "captcha" in lowered or "robot check" in lowered or "enter the characters you see below" in lowered:
            self.last_error = "Amazon 触发验证码/robot check，已立即停止该源，不绕过验证码"
            return []
        try:
            items = self._parse_search_html(html, marketplace)
        except Exception as e:
            self.last_error = f"Amazon 解析失败：{type(e).__name__}: {e}"
            return []
        if not items:
            self.last_error = "Amazon 空结果/页面结构变化，未解析到候选"
            return []
        return items[:limit]

    def _parse_search_html(self, html: str, marketplace: str) -> list[dict]:
        """谨慎提取：以 data-asin 切块，块内找标题/价格/评分/评论数，缺失留 null。"""
        currency = MARKETPLACE_CURRENCY.get(marketplace.upper(), "USD")
        domain = MARKETPLACE_DOMAINS.get(marketplace.upper(), "com")
        collected = now_iso()
        # 每个搜索结果块起始位置（参考选择器 div[data-component-type="s-search-result"] / div.s-result-item[data-asin]）
        starts = [m.start() for m in re.finditer(r'data-component-type="s-search-result"|class="[^"]*s-result-item[^"]*"[^>]*data-asin=', html)]
        if not starts:
            starts = [m.start() for m in re.finditer(r'data-asin="[A-Z0-9]{10}"', html)]
        items, seen = [], set()
        for i, start in enumerate(starts):
            block = html[start: starts[i + 1] if i + 1 < len(starts) else start + 20000]
            m = re.search(r'data-asin="([A-Z0-9]{10})"', block)
            if not m or m.group(1) in seen:
                continue
            asin = m.group(1)
            seen.add(asin)
            title = None
            tm = re.search(r'<h2[^>]*>.*?<span[^>]*>(.*?)</span>', block, re.S) or re.search(r'class="[^"]*a-text-normal[^"]*"[^>]*>(.*?)</span>', block, re.S)
            if tm:
                title = re.sub(r"<[^>]+>", "", tm.group(1)).strip() or None
            price_cents = None
            pm = re.search(r'class="a-price-whole">([\d,]+)</span>\s*<span class="a-price-fraction">(\d{2})</span>', block)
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
            review_count = None
            cm = re.search(r'id="acrCustomerReviewText"[^>]*>([\d,]+)', block) or re.search(r'aria-label="([\d,]+) ratings"', block)
            if cm:
                review_count = int(cm.group(1).replace(",", ""))
            img = None
            im = re.search(r'class="s-image"[^>]*src="([^"]+)"', block)
            if im:
                img = im.group(1)
            items.append({
                "asin": asin, "title": title, "brand": None,  # 搜索页品牌常缺失，留 null 不编造
                "price_cents": price_cents, "currency": currency,
                "rating": rating, "review_count": review_count, "rank": len(items) + 1,
                "url": f"https://www.amazon.{domain}/dp/{asin}", "image_url": img,
                "collected_at": collected, "store_id": None, "sku_key": None,
            })
        return items


class GoogleTrendsProvider:
    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout
        self.last_error: str | None = None

    def fetch(self, keyword: str, marketplace: str = "US", timeframe: str = "12m") -> dict | None:
        self.last_error = None
        geo = trends_geo(marketplace)  # UK→GB
        hl = trends_hl(marketplace)
        # 优先 pytrends（可选依赖）；缺失则尝试公开 explore 接口；失败返回 None，不填模拟
        try:
            from pytrends.request import TrendReq  # type: ignore
        except ImportError:
            return self._fetch_via_explore(keyword, geo, timeframe, hl=hl)
        try:
            pytrends = TrendReq(hl=hl, tz=0, timeout=(self.timeout, self.timeout))
            tf = {"12m": "today 12-m", "3m": "today 3-m", "5y": "today 5-y"}.get(timeframe, "today 12-m")
            pytrends.build_payload([keyword], geo=geo, timeframe=tf)
            df = pytrends.interest_over_time()
            if df is None or df.empty or keyword not in df.columns:
                self.last_error = "Google Trends 空结果"
                return None
            points = [{"date": idx.strftime("%Y-%m-%d"), "value": int(v)}
                      for idx, v in df[keyword].items()]
            return self._summarize(keyword, points, source="google_trends_pytrends")
        except Exception as e:
            self.last_error = f"Google Trends 采集失败（可能限流 429）：{type(e).__name__}: {e}"
            return None

    def _fetch_via_explore(self, keyword: str, geo: str, timeframe: str, hl: str = "en-US") -> dict | None:
        req_obj = {"comparisonItem": [{"keyword": keyword, "geo": geo, "time": "today 12-m"}],
                   "category": 0, "property": ""}
        url = (f"https://trends.google.com/trends/api/explore?hl={hl}&tz=0&req="
               + urllib.parse.quote(json.dumps(req_obj)))
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            self.last_error = f"Google Trends HTTP {e.code}（可能限流），已停止该源；pytrends 未安装"
            return None
        except Exception as e:
            self.last_error = f"Google Trends 网络失败/超时：{type(e).__name__}: {e}；pytrends 未安装"
            return None
        try:
            payload = json.loads(text[text.index("{"):])
            widget = next(w for w in payload["widgets"] if w.get("id") == "TIMESERIES")
            token, wreq = widget["token"], widget["request"]
            wurl = (f"https://trends.google.com/trends/api/widgetdata/multiline?hl={hl}&tz=0&req="
                    + urllib.parse.quote(json.dumps(wreq)) + f"&token={token}")
            req2 = urllib.request.Request(wurl, headers={"User-Agent": _UA})
            with urllib.request.urlopen(req2, timeout=self.timeout) as resp:
                text2 = resp.read().decode("utf-8", errors="ignore")
            payload2 = json.loads(text2[text2.index("{"):])
            points = []
            for row in payload2["default"]["timelineData"]:
                vals = row.get("value") or [None]
                from datetime import datetime, timezone
                d = datetime.fromtimestamp(int(row["time"]), tz=timezone.utc).strftime("%Y-%m-%d")
                points.append({"date": d, "value": vals[0]})
            if not points:
                self.last_error = "Google Trends 空结果（widgetdata 无时间序列）"
                return None
            return self._summarize(keyword, points, source="google_trends_explore")
        except Exception as e:
            self.last_error = f"Google Trends 解析失败：{type(e).__name__}: {e}；pytrends 未安装"
            return None

    def _summarize(self, keyword: str, points: list[dict], source: str) -> dict:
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
        return {
            "keyword": keyword, "data": points, "direction": direction,
            "growth": growth, "yoy_growth": None,  # 无去年同期证据不编造
            "yoy_evidence": None, "seasonality_evidence": None,
            "evidence": f"相对热度指数首尾三分段均值对比（{source}），非实际销量",
            "formula": "growth=(尾段均值-首段均值)/首段均值",
            "peak_months": [{"month": peak["date"][:7], "value": peak["value"]}] if peak else [],
            "source": source, "confidence": "medium",
            "data_timestamp": now_iso(), "collected_at": now_iso(),
        }


def collect_sources(keyword: str, marketplace: str = "US", online: bool = False,
                    amazon_crawler=None, trends_provider=None,
                    amazon_timeout: float = 15.0, trends_timeout: float = 15.0,
                    mode: str | None = None) -> dict:
    """双源独立隔离采集（三期 mode 语义）。

    mode="online"：真实采集；任一源失败只返回失败原因，该源候选/趋势为空，
        不填模拟数据、不自动切换模拟（覆盖上一轮「在线失败切 Mock」旧口径）。
    mode="mock"：用户主动选择的离线模拟；仅命中演示样例（PR-02）才返回模拟
        数据，未命中标待核实不串用。
    mode=None 时兼容旧参数：online=True→"online"，online=False→"mock"。
    """
    if mode is None:
        mode = "online" if online else "mock"
    if mode not in ("online", "mock"):
        raise ValueError(f"mode 须为 online/mock，收到 {mode!r}")
    statuses: list[SourceStatus] = []
    candidates: list[Candidate] = []
    trend: TrendSeries | None = None

    if mode == "online":
        # --- Amazon（真实） ---
        crawler = amazon_crawler or AmazonSearchCrawler(timeout=amazon_timeout)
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
            statuses.append(SourceStatus("amazon", "实时", now_iso(), None, False, "ok"))
        else:
            statuses.append(SourceStatus(
                "amazon", "失败", now_iso(),
                f"{amazon_failure}；在线模式不填模拟数据、不自动切换模拟，"
                "如需演示请由用户主动选择模拟模式",
                False, "error"))
        # --- Google Trends（真实） ---
        provider = trends_provider or GoogleTrendsProvider(timeout=trends_timeout)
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
            statuses.append(SourceStatus("google_trends", "实时", now_iso(), None, False, "ok"))
        else:
            trend = TrendSeries(keyword=keyword, points=[], direction=None,
                                evidence="在线采集失败，趋势数据缺失，不填模拟数据")
            statuses.append(SourceStatus(
                "google_trends", "失败", now_iso(),
                f"{trends_failure}；在线模式不填模拟数据、不自动切换模拟，"
                "如需演示请由用户主动选择模拟模式",
                False, "error"))
        failures = [s for s in statuses if s.status == "error"]
        if len(failures) == 2:
            overall_label = "在线采集失败"
        elif failures:
            overall_label = "实时（部分源失败）"
        else:
            overall_label = "实时"
        return {"candidates": candidates, "trend": trend, "statuses": statuses,
                "contains_simulated": False, "overall_label": overall_label,
                "mode": mode}

    # --- mode="mock"：用户主动离线模拟（PR-02 演示样例匹配） ---
    if matches_demo_sample(keyword, marketplace):
        candidates = [Candidate.from_dict(d) for d in load_mock_amazon()]
        statuses.append(SourceStatus("amazon", "模拟", now_iso(),
                                     "用户主动选择模拟模式，使用演示模拟数据", True, "ok"))
        trend = TrendSeries.from_dict(load_mock_trends())
        statuses.append(SourceStatus("google_trends", "模拟", now_iso(),
                                     "用户主动选择模拟模式，使用演示模拟数据", True, "ok"))
        overall_label = "含模拟"
    else:
        trend = TrendSeries(keyword=keyword, points=[], direction=None,
                            evidence="无对应模拟样例，趋势待核实，不串用其他商品趋势")
        for source in ("amazon", "google_trends"):
            statuses.append(SourceStatus(
                source, "未命中", now_iso(),
                _unmatched_reason(keyword, marketplace, None),
                False, "pending_verification"))
        overall_label = "待核实（未命中演示样例）"
    return {"candidates": candidates, "trend": trend, "statuses": statuses,
            "contains_simulated": any(s.simulated for s in statuses),
            "overall_label": overall_label, "mode": mode}
