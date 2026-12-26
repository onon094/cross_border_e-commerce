"""Amazon US 单商品公开详情与公开评论只读提取（04-C-2）。

安全边界：
- 仅请求固定站点域名 https://www.amazon.com/dp/{ASIN}，绝不请求任意用户 URL。
- 严格校验 ASIN 格式（^[A-Z0-9]{10}$）并核对返回页 ASIN，不匹配即失败。
- 单次仅查一个用户选中的 ASIN，不做批量抓取。
- 遇 429/503/验证码立即停止并记录冷却，绝不重试或绕过访问限制。
- 评论仅在详情页实际存在公开评论正文时提取，去除昵称/个人资料链接，经脱敏后输出并标明样本数。
"""
from __future__ import annotations

import html as html_mod
import re
import time
import urllib.error
import urllib.request
from decimal import Decimal
from typing import Any

from ecommerce_agent_platform.context.agent_orchestrator.anonymization import anonymize_text

from .models import now_iso
from .online_controls import (
    DEFAULT_429_COOLDOWN_S,
    ERROR_ASIN_MISMATCH,
    ERROR_CAPTCHA_OR_BOT,
    ERROR_COOLDOWN,
    ERROR_CONNECTION_REFUSED,
    ERROR_HTTP,
    ERROR_INVALID_ASIN,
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
from .providers import _UA, _detect_amazon_bot_block, _is_timeout_exception, online_marketplace_supported

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_MAX_REVIEWS = 8
_MAX_REVIEW_CHARS = 280

_CLAUSE_SPLIT_RE = re.compile(r"[.!?;,\n]+|\b(?:but|however|though|although|yet)\b", re.IGNORECASE)
_NEG_PREFIX_RE = re.compile(
    r"\b(?:no|not|never|zero|without|hardly|barely|does\s+not|doesn'?t|do\s+not|don'?t|did\s+not|didn'?t|won'?t|wouldn'?t|isn'?t|aren'?t|wasn'?t|weren'?t)\b",
    re.IGNORECASE,
)

# 仅在具有明确语义倾向时判定痛点/正向；中性名词绝不凭星级判为故障。
_NEGATIVE_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    # (label, pattern, respect_leading_negation)
    ("漏水/渗水反馈", re.compile(r"\b(?:leaks?|leaking|leaked)\b", re.IGNORECASE), True),
    ("噪音/异响反馈", re.compile(r"\b(?:noisy|loud|buzzing|humming|rattling|whining)\b", re.IGNORECASE), True),
    ("噪音/异响反馈", re.compile(r"\b(?:not|never|hardly|isn'?t|wasn'?t)\s+(?:very\s+)?(?:quiet|silent)\b", re.IGNORECASE), False),
    ("水泵故障/失效反馈", re.compile(r"\bpump\b.{0,24}\b(?:broke|broken|failed|fails|dead|died|stopped|stopped\s+working|quit|weak|malfunction\w*|clogged)\b", re.IGNORECASE), False),
    ("水泵故障/失效反馈", re.compile(r"\b(?:stopped|quit)\s+working\b|\bdead\s+on\s+arrival\b", re.IGNORECASE), True),
    ("清洗不便反馈", re.compile(r"\b(?:hard|difficult|tough|annoying|pain|nightmare|impossible)\s+to\s+clean\b", re.IGNORECASE), True),
    ("清洗不便反馈", re.compile(r"\b(?:not|isn'?t|wasn'?t|never)\s+(?:very\s+)?easy\s+to\s+clean\b", re.IGNORECASE), False),
    ("发霉/卫生问题反馈", re.compile(r"\b(?:mold|moldy|mildew|slime|slimy|algae)\b", re.IGNORECASE), True),
    ("生锈/材质问题反馈", re.compile(r"\b(?:rust|rusty|rusted|rusting|corrosion|cheap\s+plastic)\b", re.IGNORECASE), True),
    ("损坏/耐用性反馈", re.compile(r"\b(?:broke|broken|cracked|damaged|fell\s+apart|defective|malfunction\w*)\b", re.IGNORECASE), True),
    ("配送/物流延迟反馈", re.compile(r"\b(?:delivery|shipping|package|parcel|arrival|arrived)\b.{0,24}\b(?:late|delayed|delay|slow|damaged|lost|missing)\b", re.IGNORECASE), False),
    ("滤芯更换/适配反馈", re.compile(r"\bfilters?\b.{0,24}\b(?:expensive|hard\s+to\s+find|don'?t\s+fit|doesn'?t\s+fit|clog\w*|missing|wrong\s+size)\b", re.IGNORECASE), False),
    ("溅水反馈", re.compile(r"\b(?:splashes|splashing|splashed)\b", re.IGNORECASE), True),
)
_POSITIVE_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("静音表现正向反馈", re.compile(r"\b(?:quiet|silent|whisper[- ]quiet)\b", re.IGNORECASE), True),
    ("静音表现正向反馈", re.compile(r"\b(?:no|not|zero|without|never|hardly)\s+(?:noisy|loud|noise)\b", re.IGNORECASE), False),
    ("易清洗正向反馈", re.compile(r"\beasy\s+to\s+clean\b", re.IGNORECASE), True),
    ("易清洗正向反馈", re.compile(r"\b(?:not|isn'?t|wasn'?t)\s+(?:hard|difficult)\s+to\s+clean\b", re.IGNORECASE), False),
    ("无漏水正向反馈", re.compile(r"\b(?:no|never|zero|without|does\s+not|doesn'?t|do\s+not|don'?t|did\s+not|didn'?t|won'?t)\s+(?:leak|leaks|leaking|leaked)\b|\bleak[- ]?(?:free|proof)\b", re.IGNORECASE), False),
    ("宠物接受度高", re.compile(r"\b(?:loves?|loved|likes?|liked|enjoys?|enjoyed)\s+(?:it|this|the\s+fountain|drinking)\b|\bdrink(?:s|ing)?\s+more\b", re.IGNORECASE), True),
    ("结构稳固正向反馈", re.compile(r"\b(?:sturdy|well[- ]made|solid|durable)\b", re.IGNORECASE), True),
    ("不生锈正向反馈", re.compile(r"\b(?:no|never|zero|without|won'?t)\s+rust\w*|\brust[- ]?free\b", re.IGNORECASE), False),
)
_NEUTRAL_TOPIC_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("水泵", re.compile(r"\bpump\b", re.IGNORECASE)),
    ("滤芯", re.compile(r"\bfilters?\b", re.IGNORECASE)),
    ("电机", re.compile(r"\bmotor\b", re.IGNORECASE)),
    ("线材/电源", re.compile(r"\b(?:cord|cable|power|plug)\b", re.IGNORECASE)),
    ("清洗", re.compile(r"\bclean(?:ing)?\b", re.IGNORECASE)),
    ("不锈钢材质", re.compile(r"\bstainless(?:\s+steel)?\b", re.IGNORECASE)),
)


def _has_leading_negation(clause: str, match_start: int) -> bool:
    prefix = clause[max(0, match_start - 28):match_start]
    # 若前面存在 “and”，只检查 “and” 之后的局部前缀，避免跨短语误否定
    if re.search(r"\band\b", prefix, re.IGNORECASE):
        prefix = re.split(r"\band\b", prefix, flags=re.IGNORECASE)[-1]
    return bool(_NEG_PREFIX_RE.search(prefix))


def _analyze_review_semantics(body: str) -> tuple[set[str], set[str], set[str]]:
    pains: set[str] = set()
    praises: set[str] = set()
    neutrals: set[str] = set()
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(body or "") if c.strip()]
    for clause in clauses:
        # 句内再按 " and " 切分独立形容词/动词分句，保持各自极性清晰
        subclauses = [s.strip() for s in re.split(r"\s+\band\b\s+", clause, flags=re.IGNORECASE) if s.strip()]
        for sub in subclauses:
            matched_polarity = False
            for label, pat, respect_neg in _NEGATIVE_RULES:
                m = pat.search(sub)
                if m and (not respect_neg or not _has_leading_negation(sub, m.start())):
                    pains.add(label)
                    matched_polarity = True
            for label, pat, respect_neg in _POSITIVE_RULES:
                m = pat.search(sub)
                if m and (not respect_neg or not _has_leading_negation(sub, m.start())):
                    praises.add(label)
                    matched_polarity = True
            if not matched_polarity:
                for topic, pat in _NEUTRAL_TOPIC_RULES:
                    if pat.search(sub):
                        neutrals.add(topic)
    return pains, praises, neutrals


def validate_asin(asin: str | None) -> str | None:
    text = (asin or "").strip().upper()
    if _ASIN_RE.match(text):
        return text
    return None


def _clean_text(raw: str | None, max_len: int = 240) -> str | None:
    if not raw:
        return None
    text = html_mod.unescape(re.sub(r"<[^>]+>", " ", raw))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    return text[:max_len]


def _extract_page_asin(html: str, final_url: str) -> str | None:
    patterns = (
        r'<input[^>]+id=["\']ASIN["\'][^>]+value=["\']([A-Z0-9]{10})["\']',
        r'<input[^>]+value=["\']([A-Z0-9]{10})["\'][^>]+id=["\']ASIN["\']',
        r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\'][^"\']*/dp/([A-Z0-9]{10})',
        r'data-asin=["\']([A-Z0-9]{10})["\']',
    )
    for pat in patterns:
        m = re.search(pat, html, re.I)
        if m:
            return m.group(1).upper()
    m_url = re.search(r"/dp/([A-Z0-9]{10})", final_url or "", re.I)
    if m_url:
        return m_url.group(1).upper()
    return None


def _summarize_reviews(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    sample_count = len(reviews)
    if sample_count == 0:
        return {
            "reviews_available": False,
            "review_sample_count": 0,
            "positive_sample_count": 0,
            "negative_sample_count": 0,
            "pain_points": [],
            "praise_points": [],
            "neutral_topics": [],
            "samples": [],
            "note": "详情页未返回公开评论正文，不总结痛点、不编造评论依据。",
        }
    pos_reviews = [r for r in reviews if r.get("rating") is not None and Decimal(str(r["rating"])) >= Decimal("4")]
    neg_reviews = [r for r in reviews if r.get("rating") is not None and Decimal(str(r["rating"])) <= Decimal("3")]
    pain_hits: dict[str, int] = {}
    praise_hits: dict[str, int] = {}
    neutral_hits: dict[str, int] = {}
    for r in reviews:
        pains, praises, neutrals = _analyze_review_semantics(r.get("body") or "")
        for label in pains:
            pain_hits[label] = pain_hits.get(label, 0) + 1
        for label in praises:
            praise_hits[label] = praise_hits.get(label, 0) + 1
        for topic in neutrals:
            neutral_hits[topic] = neutral_hits.get(topic, 0) + 1
    pain_points = [
        f"{label}（命中明确语义 {cnt}/{sample_count} 条样本）"
        for label, cnt in sorted(pain_hits.items(), key=lambda x: (-x[1], x[0]))
    ]
    praise_points = [
        f"{label}（命中明确语义 {cnt}/{sample_count} 条样本）"
        for label, cnt in sorted(praise_hits.items(), key=lambda x: (-x[1], x[0]))
    ]
    neutral_topics = [
        f"{topic}（中性提及 {cnt}/{sample_count} 条，倾向待核实）"
        for topic, cnt in sorted(neutral_hits.items(), key=lambda x: (-x[1], x[0]))
    ]
    return {
        "reviews_available": True,
        "review_sample_count": sample_count,
        "positive_sample_count": len(pos_reviews),
        "negative_sample_count": len(neg_reviews),
        "pain_points": pain_points,
        "praise_points": praise_points,
        "neutral_topics": neutral_topics,
        "samples": reviews,
        "note": f"仅基于详情页实际抓到的 {sample_count} 条公开评论正文样本（按分句语义判定，非仅凭星级；已剥离个人资料并脱敏）。",
    }


def _parse_detail_html(html: str, requested_asin: str, final_url: str, collected_at: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    page_asin = _extract_page_asin(html, final_url)
    if not page_asin:
        return None, ERROR_PARSE, "详情页未包含可核对的 ASIN，无法确认商品一致性"
    if page_asin != requested_asin:
        return None, ERROR_ASIN_MISMATCH, f"详情页 ASIN 错配（请求 {requested_asin}，页面返回 {page_asin}），已丢弃该结果"

    title_m = re.search(r'id=["\']productTitle["\'][^>]*>(.*?)</span>', html, re.S | re.I)
    title = _clean_text(title_m.group(1), max_len=240) if title_m else None

    brand = None
    brand_m = re.search(r'id=["\']bylineInfo["\'][^>]*>(.*?)</a>', html, re.S | re.I)
    if brand_m:
        brand_raw = _clean_text(brand_m.group(1), max_len=120) or ""
        brand_raw = re.sub(r"^Visit the\s+", "", brand_raw, flags=re.I)
        brand_raw = re.sub(r"\s+Store$", "", brand_raw, flags=re.I)
        brand_raw = re.sub(r"^Brand:\s*", "", brand_raw, flags=re.I)
        brand = brand_raw.strip() or None

    price_cents = None
    currency = None
    pm = re.search(
        r'class="a-price-whole">([\d,]+)(?:<span[^>]*>\.</span>)?</span>\s*<span class="a-price-fraction">(\d{2})</span>',
        html,
    )
    if pm:
        price_cents = int(pm.group(1).replace(",", "")) * 100 + int(pm.group(2))
        currency = "USD"
    else:
        pm2 = re.search(r'class="a-offscreen">\$([\d,]+\.\d{2})</span>', html)
        if pm2:
            price_cents = int(Decimal(pm2.group(1).replace(",", "")) * 100)
            currency = "USD"

    rating = None
    rm = re.search(r'id=["\']acrPopover["\'][^>]*title=["\']([\d.]+)\s+out of 5 stars', html, re.I) or re.search(r'([\d.]+)\s+out of 5 stars', html, re.I)
    if rm:
        rating = rm.group(1)

    review_count = None
    cm = (
        re.search(r'id=["\']acrCustomerReviewText["\'][^>]*>([\d,]+)', html, re.I)
        or re.search(r'aria-label=["\']([\d,]+)\s+ratings?["\']', html, re.I)
    )
    if cm:
        review_count = int(cm.group(1).replace(",", ""))

    avail_m = re.search(r'id=["\']availability["\'][^>]*>(.*?)</div>', html, re.S | re.I)
    availability = _clean_text(avail_m.group(1), max_len=100) if avail_m else None

    # 仅解析实际存在的公开评论正文（不含昵称/主页链接/个人 ID）
    reviews: list[dict[str, Any]] = []
    review_blocks = list(re.finditer(r'data-hook=["\']review["\'][^>]*>', html, re.I))
    for i, match in enumerate(review_blocks[:_MAX_REVIEWS]):
        start = match.start()
        end = review_blocks[i + 1].start() if i + 1 < len(review_blocks) else min(len(html), start + 12000)
        block = html[start:end]
        body_m = re.search(r'data-hook=["\']review-body["\'][^>]*>(.*?)</span>', block, re.S | re.I)
        if not body_m:
            continue
        raw_body = _clean_text(body_m.group(1), max_len=_MAX_REVIEW_CHARS)
        if not raw_body:
            continue
        safe_body = anonymize_text(raw_body)
        r_star_m = re.search(r'([\d.]+)\s+out of 5 stars', block, re.I)
        star_val = r_star_m.group(1) if r_star_m else None
        date_m = re.search(r'data-hook=["\']review-date["\'][^>]*>(.*?)</span>', block, re.S | re.I)
        r_date = _clean_text(date_m.group(1), max_len=60) if date_m else None
        reviews.append({
            "rating": star_val,
            "date": r_date,
            "body": safe_body,
        })

    price_str = f"{Decimal(price_cents) / Decimal(100):.2f}" if price_cents is not None else None
    detail = {
        "asin": page_asin,
        "url": f"https://www.amazon.com/dp/{page_asin}",
        "title": title,
        "brand": brand,
        "price": price_str,
        "price_cents": price_cents,
        "currency": currency,
        "rating": rating,
        "review_count": review_count,
        "availability": availability,
        "collected_at": collected_at,
        "source": "amazon_detail",
        "review_summary": _summarize_reviews(reviews),
    }
    return detail, None, None


class AmazonDetailFetcher:
    """单 ASIN 公开商品详情只读获取器（仅限 Amazon US）。"""

    def __init__(
        self,
        timeout: float = 15.0,
        *,
        rate_limiter: SourceRateLimiter | None = None,
        cache: OnlineResearchCache | None = None,
        opener=None,
        proxy_mode: str | None = None,
    ) -> None:
        self.timeout = timeout
        self._rate_limiter = rate_limiter if rate_limiter is not None else get_default_rate_limiter()
        self._cache = cache
        self._opener = opener
        self._proxy_mode = proxy_mode

    def _urlopen(self, req: urllib.request.Request):
        if self._opener is not None:
            return self._opener(req, timeout=self.timeout)
        opener, _proxies = build_proxy_opener(self._proxy_mode)
        return opener(req, timeout=self.timeout)

    def fetch_detail(self, asin: str, marketplace: str = "US") -> dict[str, Any]:
        started = time.perf_counter()
        mp = (marketplace or "").strip().upper()
        if not online_marketplace_supported(mp):
            return self._error_result(
                asin, mp, ERROR_UNSUPPORTED_MARKETPLACE,
                f"商品详情在线采集仅支持美国站（US），站点「{marketplace}」暂不支持",
                started=started,
            )
        valid_asin = validate_asin(asin)
        if not valid_asin:
            return self._error_result(
                asin, mp, ERROR_INVALID_ASIN,
                "ASIN 格式无效（须为 10 位大写字母或数字），禁止请求任意地址",
                started=started,
            )

        if self._cache is not None:
            hit = self._cache.get("amazon_detail", mp, valid_asin, timeframe="")
            if hit is not None:
                cached_detail, collected_at = hit
                out = dict(cached_detail)
                out.update({
                    "status": "ok",
                    "mode": "缓存",
                    "cached": True,
                    "collected_at": collected_at,
                    "error_code": ERROR_OK,
                    "http_status": None,
                    "retry_after_seconds": None,
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                    "failure_reason": None,
                })
                return out

        cooldown_left = self._rate_limiter.check_cooldown("amazon_detail")
        if cooldown_left is not None:
            return self._error_result(
                valid_asin, mp, ERROR_COOLDOWN,
                f"Amazon 详情采集处于冷却期（剩余约 {cooldown_left} 秒），已跳过请求",
                retry_after_seconds=cooldown_left,
                started=started,
            )

        url = f"https://www.amazon.com/dp/{valid_asin}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        self._rate_limiter.wait_turn("amazon_detail")
        try:
            with self._urlopen(req) as resp:
                http_status = getattr(resp, "status", 200)
                final_url = resp.geturl() if hasattr(resp, "geturl") else url
                html = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            code = e.code
            retry_after = parse_retry_after(getattr(e, "headers", None))
            body_snippet = ""
            try:
                body_snippet = e.read(16384).decode("utf-8", errors="ignore")
            except Exception:
                body_snippet = ""
            if _detect_amazon_bot_block(body_snippet, ""):
                return self._error_result(
                    valid_asin, mp, ERROR_CAPTCHA_OR_BOT,
                    f"Amazon 详情页 HTTP {code} 触发验证码/反爬拦截，已立即停止，不绕过限制",
                    http_status=code, retry_after_seconds=retry_after, started=started,
                )
            if code == 429:
                cooldown = retry_after if retry_after is not None else DEFAULT_429_COOLDOWN_S
                self._rate_limiter.set_cooldown("amazon_detail", cooldown, reason=ERROR_RATE_LIMITED)
                return self._error_result(
                    valid_asin, mp, ERROR_RATE_LIMITED,
                    "Amazon 详情页 HTTP 429（限流），已立即停止，不重试、不绕过限制",
                    http_status=429, retry_after_seconds=retry_after, started=started,
                )
            if code == 503:
                return self._error_result(
                    valid_asin, mp, ERROR_SERVICE_UNAVAILABLE,
                    "Amazon 详情页 HTTP 503（服务不可用或限流），已停止，不重试、不绕过限制",
                    http_status=503, retry_after_seconds=retry_after, started=started,
                )
            return self._error_result(
                valid_asin, mp, ERROR_HTTP,
                f"Amazon 详情页 HTTP {code}，已停止该详情请求",
                http_status=code, retry_after_seconds=retry_after, started=started,
            )
        except Exception as e:
            if is_connection_refused(e):
                diag = diagnose_proxy_config(self._proxy_mode)
                extra = f"；{diag['hint']}" if diag.get("hint") else ""
                return self._error_result(
                    valid_asin, mp, ERROR_CONNECTION_REFUSED,
                    f"Amazon 详情页连接被拒绝（{type(e).__name__}）{extra}",
                    started=started,
                )
            if _is_timeout_exception(e):
                return self._error_result(
                    valid_asin, mp, ERROR_TIMEOUT,
                    f"Amazon 详情页请求超时：{type(e).__name__}",
                    started=started,
                )
            return self._error_result(
                valid_asin, mp, ERROR_NETWORK,
                f"Amazon 详情页网络失败：{type(e).__name__}",
                started=started,
            )

        if _detect_amazon_bot_block(html, final_url):
            return self._error_result(
                valid_asin, mp, ERROR_CAPTCHA_OR_BOT,
                "Amazon 详情页触发验证码/robot check，已立即停止，不绕过验证码",
                http_status=http_status, started=started,
            )

        collected_at = now_iso()
        detail, err_code, err_msg = _parse_detail_html(html, valid_asin, final_url, collected_at)
        if err_code or detail is None:
            return self._error_result(
                valid_asin, mp, err_code or ERROR_PARSE,
                err_msg or "详情页解析失败",
                http_status=http_status, started=started,
            )

        if self._cache is not None:
            self._cache.set("amazon_detail", mp, valid_asin, detail, collected_at, timeframe="")
        out = dict(detail)
        out.update({
            "status": "ok",
            "mode": "实时",
            "cached": False,
            "error_code": ERROR_OK,
            "http_status": http_status,
            "retry_after_seconds": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "failure_reason": None,
        })
        return out

    @staticmethod
    def _error_result(
        asin: str,
        marketplace: str,
        error_code: str,
        message: str,
        *,
        http_status: int | None = None,
        retry_after_seconds: int | None = None,
        started: float,
    ) -> dict[str, Any]:
        return {
            "asin": (asin or "").strip().upper() or None,
            "url": None,
            "status": "error",
            "mode": "失败",
            "cached": False,
            "collected_at": now_iso(),
            "source": "amazon_detail",
            "marketplace": marketplace,
            "error_code": error_code,
            "http_status": http_status,
            "retry_after_seconds": retry_after_seconds,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "failure_reason": message,
            "review_summary": {
                "reviews_available": False,
                "review_sample_count": 0,
                "pain_points": [],
                "praise_points": [],
                "samples": [],
                "note": "详情采集失败，未提取评论，搜索结果已保留。",
            },
        }
