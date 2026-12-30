"""选品调研 Agent 适配层：桥接原有仓库 ecommerce_agent_platform_04B9_UI。

原则：
- 不修改原仓库代码，不复制其业务计算逻辑；
- 真实接口抓不到/为空的字段在 raw/数据结构中保持 None，由前端显示层统一呈现「待核实」；
- 单阶段失败/超时/限流严格隔离，不拖垮整页，写入 warn + Low 置信度 + 具体失败原因；
- 1688 寻源默认 strictly cache_only=True，绝不自动消耗 Apify 付费额度。
"""

from __future__ import annotations

import html as htmllib
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

_LOCAL_REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_REPO_ROOT = Path(os.environ["ECOM_REPO_ROOT"]) if os.environ.get("ECOM_REPO_ROOT") else _LOCAL_REPO_ROOT
BACKEND_SRC = BACKEND_REPO_ROOT / "src"

if BACKEND_SRC.is_dir() and str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

REF_FX = Decimal("6.69")  # 仅参考假设汇率（1 USD = 6.69 CNY），非实时/非结算

STAGES: list[tuple[str, str]] = [
    ("market", "市场概览"),
    ("trend", "趋势分析"),
    ("category", "类目穿透"),
    ("competitor", "竞品分析"),
    ("review", "评论洞察"),
    ("keyword", "关键词研究"),
    ("profit", "利润测算"),
    ("supplier", "货源寻源"),
    ("score", "综合评分"),
]
STAGE_INDEX = {k: i + 1 for i, (k, _) in enumerate(STAGES)}
STAGE_LABEL = {k: v for k, v in STAGES}

FBA_FEES = {
    "小号标准件 (≤1 lb)": Decimal("3.40"),
    "大号标准件 (1~3 lb)": Decimal("5.50"),
    "大件超尺寸 (>3 lb)": Decimal("9.60"),
}


def get_backend_env_status() -> dict[str, Any]:
    """返回脱敏后的后端入口与凭据/缓存就绪状态（严禁读取或返回明文密钥）。"""
    local_app = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    ds_dpapi = local_app / "EcommerceAgent" / "deepseek.dpapi"
    apify_dpapi = local_app / "ecommerce_agent_platform" / "apify_credentials.dpapi"
    cache_db = BACKEND_REPO_ROOT / "var" / "online_research_cache.sqlite3"
    return {
        "repo_exists": BACKEND_SRC.is_dir(),
        "repo_root": str(BACKEND_REPO_ROOT),
        "dotenv_exists": (BACKEND_REPO_ROOT / ".env").is_file(),
        "deepseek_key_env": bool((os.environ.get("DEEPSEEK_API_KEY") or "").strip()),
        "deepseek_dpapi_exists": ds_dpapi.is_file(),
        "apify_token_env": bool((os.environ.get("APIFY_API_TOKEN") or "").strip()),
        "apify_dpapi_exists": apify_dpapi.is_file(),
        "online_cache_exists": cache_db.is_file(),
    }


def classify_intent(text: str, cached_keyword: str | None = None) -> dict[str, Any]:
    """优先复用原仓库 orchestrator 的意图判定规则；失败时退回等价轻量规则。"""
    raw = (text or "").strip()
    if not raw:
        return {"intent": "full", "dimension": None, "source": "fallback"}
    try:
        from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import (
            _infer_single_research_dimension,
            _is_general_concept_question,
        )

        if _is_general_concept_question(raw, cached_keyword=cached_keyword):
            return {"intent": "qna", "dimension": None, "source": "backend_orchestrator"}
        dim = _infer_single_research_dimension(raw)
        if dim is None and any(k in raw for k in ("利润", "多少钱", "赚多少")) and not any(
            k in raw for k in ("完整", "调研", "报告", "九步", "全流程")
        ):
            return {"intent": "profit", "dimension": "profit", "source": "backend_orchestrator+rule"}
        return {"intent": "full", "dimension": dim, "source": "backend_orchestrator"}
    except Exception:
        if any(k in raw for k in ("是什么", "怎么理解", "新手", "解释")) or raw.endswith(("?", "？")):
            return {"intent": "qna", "dimension": None, "source": "fallback"}
        if any(k in raw for k in ("利润", "多少钱", "赚多少")) and not any(
            k in raw for k in ("完整", "调研", "报告")
        ):
            return {"intent": "profit", "dimension": "profit", "source": "fallback"}
        return {"intent": "full", "dimension": None, "source": "fallback"}


def calc_profit_real(
    price: float,
    cost: float,
    tier: str,
    storage: float = 0.50,
    freight: float = 3.50,
    duty: float = 1.00,
    target_margin: float = 25.0,
    other: float = 0.00,
) -> dict[str, Any]:
    """调用共享利润引擎（底层复用原仓库 calculate_profit，未舍入 Decimal 判阈值）。"""
    from workbench_core import compute_research_profit

    res = compute_research_profit(
        sale_price=price,
        purchase_cost=cost,
        tier=tier,
        storage_fee=storage,
        freight_fee=freight,
        duty_fee=duty,
        other_fee=other,
        currency="USD",
        target_margin_pct=target_margin,
    )
    res["margin_display"] = f"{res['margin']:.2f}%" if res.get("margin") is not None else None
    return res


def _safe_dec_or_none(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() and d >= 0 else None
    except Exception:
        return None


def _normalize_supplier(item: dict[str, Any]) -> dict[str, Any]:
    tags: list[str] = []
    if item.get("is_factory") is True:
        tags.append("自有工厂")
    if item.get("is_factory_inspected") is True:
        tags.append("深度验厂")
    if item.get("biz_type"):
        tags.append(str(item["biz_type"]))
    if item.get("cert_type"):
        tags.append(str(item["cert_type"]))
    if item.get("tp_year") is not None:
        tags.append(f"诚信通 {item['tp_year']} 年")
    if item.get("is_cross_border") is True:
        tags.append("支持跨境")
    return {
        "name": item.get("name") or None,
        "platform": "1688",
        "tags": tags or ["未审核线索"],
        "price_min": _safe_dec_or_none(item.get("quote")),
        "price_max": _safe_dec_or_none(item.get("price_max")),
        "price_tiers": list(item.get("price_tiers") or []),
        "quote_is_independent": item.get("quote_is_independent"),
        "currency": item.get("currency"),
        "currency_conflict": bool(item.get("currency_conflict")),
        "moq": item.get("moq"),
        "unit": item.get("unit") or "件",
        "shop_score": None,
        "dispatch": item.get("logistics_text") or (f"{item['dispatch_days']} 天内发出" if item.get("dispatch_days") is not None else None),
        "lead_time": f"{item['lead_time_days']} 天" if item.get("lead_time_days") is not None else None,
        "post_fee": _safe_dec_or_none(item.get("post_fee")),
        "product_url": item.get("product_url"),
        "missing_fields": list(item.get("missing_fields") or []),
    }


def fetch_1688_suppliers_manual(keyword: str, max_results: int = 3) -> dict[str, Any]:
    """仅在用户主动点击按钮时发起付费 Apify 1688 查询（遵守原客户端限频与凭据）。"""
    from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import Apify1688Client

    t0 = time.perf_counter()
    res = Apify1688Client().search_items(keyword, max_results=max_results, cache_only=False)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "status": res.status,
        "error_code": res.error_code,
        "message": res.message,
        "cached": bool(res.cached),
        "collected_at": res.collected_at,
        "elapsed_ms": elapsed_ms,
        "suppliers": [_normalize_supplier(it) for it in (res.items or [])],
    }


_CATEGORY_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_CATEGORY_CACHE_TTL = 3600.0


def _fetch_real_category_tree(asin: str, mp: str, rate_limiter: Any, timeout: float = 12.0) -> dict[str, Any]:
    """从 Top 1 公开 Amazon 商品详情页提取真实类目面包屑（类目树）与 BSR 排名。

    严格遵守速率限制与反爬拦截检测：遇 CAPTCHA/429/非 US 站立即停止，不绕过限制、不造假数据。
    """
    cache_key = (asin, mp)
    now_ts = time.time()
    hit = _CATEGORY_CACHE.get(cache_key)
    if hit and now_ts < hit[0]:
        return {**hit[1], "cached": True}

    if (mp or "").upper() != "US":
        return {"ok": False, "rows": [], "breadcrumb": [], "bsr_text": None, "error": f"当前仅支持 US 站公开详情页类目树提取（当前 {mp}）。"}

    try:
        from ecommerce_agent_platform.context.product_research.product_detail import (
            _UA,
            _detect_amazon_bot_block,
        )

        url = f"https://www.amazon.com/dp/{asin}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        if rate_limiter is not None:
            rate_limiter.wait_turn("amazon_detail")
        from ecommerce_agent_platform.context.product_research.providers import AmazonSearchCrawler
        with AmazonSearchCrawler(timeout=timeout)._urlopen(req) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
        if _detect_amazon_bot_block(raw_html, ""):
            return {"ok": False, "rows": [], "breadcrumb": [], "bsr_text": None, "error": "详情页触发验证码/反爬拦截，已立即停止，不绕过限制。"}

        wf = re.search(r'id=["\']wayfinding-breadcrumbs_feature_div["\'][^>]*>(.*?)</div>', raw_html, re.S | re.I)
        crumbs: list[dict[str, str]] = []
        if wf:
            for href, label in re.findall(r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', wf.group(1), re.S | re.I):
                name = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", htmllib.unescape(label))).strip()
                if not name:
                    continue
                q = parse_qs(urlparse(htmllib.unescape(href)).query)
                node_id = (q.get("node") or q.get("rh") or [None])[0]
                crumbs.append({"name": name, "node_id": str(node_id) if node_id else "待核实"})

        bsr_seen: list[str] = []
        for rank_num, cat_name in re.findall(r"#([\d,]+)\s+in\s+([^<(\n]{2,80})", raw_html):
            clean_cat = re.sub(r"\s+", " ", htmllib.unescape(cat_name)).strip()
            entry = f"#{rank_num} in {clean_cat}"
            if clean_cat and entry not in bsr_seen:
                bsr_seen.append(entry)
        bsr_top = bsr_seen[0] if bsr_seen else None

        rows: list[dict[str, str]] = []
        for i, c in enumerate(crumbs, start=1):
            lvl = f"{i} 级（目标）" if i == len(crumbs) else f"{i} 级"
            matched_bsr = next((b for b in bsr_seen if b.lower().endswith(c["name"].lower())), None)
            rows.append({
                "层级": lvl,
                "节点名称": c["name"],
                "节点 ID": c["node_id"],
                "BSR 基准": matched_bsr or "待核实",
                "规模估计": "待核实",
            })

        if not rows and not bsr_top:
            return {"ok": False, "rows": [], "breadcrumb": [], "bsr_text": None, "error": "该商品详情页未解析出类目面包屑或 BSR 排名。"}

        result = {
            "ok": True,
            "asin": asin,
            "rows": rows,
            "breadcrumb": [c["name"] for c in crumbs],
            "bsr_list": bsr_seen[:3],
            "bsr_text": bsr_top,
            "error": None,
            "cached": False,
        }
        _CATEGORY_CACHE[cache_key] = (now_ts + _CATEGORY_CACHE_TTL, result)
        return result
    except urllib.error.HTTPError as exc:
        return {"ok": False, "rows": [], "breadcrumb": [], "bsr_text": None, "error": f"Amazon 详情页 HTTP {exc.code}，已跳过类目树采集。"}
    except Exception as exc:
        return {"ok": False, "rows": [], "breadcrumb": [], "bsr_text": None, "error": f"{type(exc).__name__}: {exc}"}


def load_trends_csv_bytes(
    raw_bytes: bytes,
    keyword: str,
    marketplace: str = "US",
) -> dict[str, Any]:
    """复用原仓库 trends_csv.summarize_csv_text 校验 Google Trends 官方周度 CSV（仅 US · 非实时 · 不写缓存）。

    使用实际文件内容 SHA-256 前 16 位作为稳定摘要，杜绝同名同周数不同内容误命中旧缓存。
    """
    import hashlib

    if (marketplace or "US").strip().upper() != "US":
        return {"ok": False, "error": f"当前 CSV 导入仅支持 US 站点（收到 {marketplace}），拒绝错地区数据。"}
    try:
        from ecommerce_agent_platform.context.product_research.trends_csv import summarize_csv_text

        content_digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
        text = raw_bytes.decode("utf-8-sig")
        summary = summarize_csv_text(text, keyword)
        summary["content_digest"] = content_digest
        return {"ok": True, "data": summary, "content_digest": content_digest, "error": None}
    except UnicodeDecodeError as exc:
        return {"ok": False, "error": f"CSV 编码非法（须为 UTF-8）：{exc}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


_GENERIC_EV_SET = frozenset({
    "", "ok", "true", "verified", "manual", "已核验", "已核验维度输入", "人工", "人工输入", "测试", "pass", "none", "nan", "待核实",
})


def _evaluate_real_score_dimensions(
    supplied_scores: dict[str, Any] | None,
    supplied_evidence: dict[str, str] | None,
    *,
    has_market: bool,
    has_trend: bool,
    has_competitors: bool,
    has_profit: bool,
    has_suppliers: bool,
) -> dict[str, Any]:
    """复用原仓库 WEIGHTS / score_dimensions，严格按可核验证据传分；缺维度不补零、拒绝空泛无证据分。"""
    from ecommerce_agent_platform.context.product_research.scoring import WEIGHTS, score_dimensions

    backing_ok = {
        "市场需求": has_market,
        "趋势": has_trend,
        "竞争": has_competitors,
        "利润": has_profit,
        "供应链": has_suppliers,
    }
    raw_scores = dict(supplied_scores or {})
    raw_ev = dict(supplied_evidence or {})
    clean_input: dict[str, Any] = {}
    dim_evidence: dict[str, str] = {}
    rejected_notes: list[str] = []

    for dim in WEIGHTS:
        val = raw_scores.get(dim)
        if val is None:
            dim_evidence[dim] = "未提供可核验维度分（待核实）" if backing_ok[dim] else "缺少该维度有效证据（待核实）"
            continue
        if not backing_ok[dim]:
            rejected_notes.append(f"{dim}缺少有效上游证据，已驳回未核实分")
            dim_evidence[dim] = "缺少上游证据，已驳回未核实分"
            continue
        ev_txt = str(raw_ev.get(dim) or "").strip()
        if not ev_txt or ev_txt.lower() in _GENERIC_EV_SET:
            rejected_notes.append(f"{dim}缺少具体可追溯证据（禁止空泛或无证据人工评分）")
            dim_evidence[dim] = "缺少具体证据，已驳回人工评分"
            continue
        clean_input[dim] = val
        dim_evidence[dim] = ev_txt

    sr = score_dimensions(clean_input)
    missing_all = list(sr.missing) + [n for n in rejected_notes if n not in sr.missing]
    weights_int = {k: int(v) for k, v in WEIGHTS.items()}
    dim_scores_str = {k: (str(v) if v is not None else None) for k, v in sr.dimension_scores.items()}
    scores_bars = (
        [{"label": k, "weight": f"{weights_int[k]}%", "score": float(sr.dimension_scores[k])} for k in WEIGHTS]
        if sr.status == "ok" and sr.total is not None
        else []
    )
    return {
        "score_result": {
            "status": sr.status,
            "total": f"{sr.total:.2f}" if sr.total is not None else None,
            "grade": sr.grade,
            "recommendation": sr.recommendation,
            "weights": weights_int,
            "dimension_scores": dim_scores_str,
            "dimension_evidence": dim_evidence,
            "missing": missing_all,
            "method": "score_dimensions (30/15/25/20/10)",
        },
        "scores": scores_bars,
        "notes": "；".join(missing_all) if missing_all else "五维证据齐备，已按原仓库规则加权计算。",
    }


def run_offline_model_check(
    analyzer: Callable[[dict[str, Any]], dict[str, Any]] | None,
    *,
    facts: dict[str, Any],
    allowed_refs: list[str],
    model_configured: bool = False,
) -> dict[str, Any]:
    """统一模型调用与失败降级包装：仅接受已采集证据子集引用，异常/越界均安全降级。"""
    if analyzer is None:
        return {
            "model_called": False,
            "model_provider": "deepseek",
            "model_configured": bool(model_configured),
            "status": "not_called",
            "summary": None,
            "evidence_refs": [],
            "error": None,
        }
    allowed_set = {str(x).strip() for x in allowed_refs if str(x).strip()}
    try:
        out = analyzer(facts)
        if not isinstance(out, dict):
            return {
                "model_called": True,
                "model_provider": "deepseek",
                "model_configured": bool(model_configured),
                "status": "degraded",
                "summary": None,
                "evidence_refs": [],
                "error": "ModelOutputError: 输出非 dict 结构",
            }
        refs = [str(r).strip() for r in (out.get("evidence_refs") or []) if str(r).strip()]
        invalid_refs = [r for r in refs if r not in allowed_set]
        if not refs or invalid_refs:
            return {
                "model_called": True,
                "model_provider": "deepseek",
                "model_configured": bool(model_configured),
                "status": "degraded",
                "summary": None,
                "evidence_refs": [],
                "error": f"EvidenceRefError: 缺失或越界引用 {invalid_refs or ['empty']}",
            }
        return {
            "model_called": True,
            "model_provider": "deepseek",
            "model_configured": bool(model_configured),
            "status": "ok",
            "summary": str(out.get("summary") or "").strip(),
            "evidence_refs": refs,
            "error": None,
        }
    except Exception as exc:
        return {
            "model_called": True,
            "model_provider": "deepseek",
            "model_configured": bool(model_configured),
            "status": "degraded",
            "summary": None,
            "evidence_refs": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def sourcing_term(query: str, override: str = "") -> str:
    aliases = {"pet water fountain": "宠物饮水机", "mobile phone": "手机",
               "cell phone": "手机", "smartphone": "手机", "phone": "手机"}
    return override.strip() or aliases.get(" ".join(query.lower().split()), query.strip())


def run_real_research(
    query: str,
    mp: str,
    effective_keys: list[str],
    *,
    ignore_early_stop: bool = False,
    target_margin: float = 25.0,
    profit_price: float = 30.0,
    profit_cost: float = 8.0,
    profit_tier: str = "大号标准件 (1~3 lb)",
    storage_fee: float = 0.50,
    freight_fee: float = 3.50,
    duty_fee: float = 1.00,
    other_fee: float = 0.00,
    sourcing_keyword: str = "",
    trends_csv_data: dict[str, Any] | None = None,
    dimension_scores: dict[str, Any] | None = None,
    dimension_evidence: dict[str, str] | None = None,
    refresh_amazon: bool = False,
    llm_analyzer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    progress_cb: Callable[[int, int, str, str, int], None] | None = None,
) -> dict[str, Any]:
    """调用原仓库真实只读爬虫/管道/计算器并归一化为 views/research.py 标准结构。"""
    from ecommerce_agent_platform.context.product_research.models import Candidate, Money, TrendPoint, TrendSeries
    from ecommerce_agent_platform.context.product_research.online_controls import (
        get_default_cache,
        get_default_rate_limiter,
    )
    from ecommerce_agent_platform.context.product_research.pipeline import (
        _build_competitors_step,
        _build_market_step,
        _build_trend_step,
    )
    from ecommerce_agent_platform.context.product_research.providers import (
        AmazonSearchCrawler,
        GoogleTrendsProvider,
    )
    from ecommerce_agent_platform.context.product_research.scoring import score_dimensions
    from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import Apify1688Client

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    effective_set = set(effective_keys)
    cache = get_default_cache()
    limiter = get_default_rate_limiter()

    statuses: dict[str, str] = {}
    notes: dict[str, str] = {}
    elapsed_ms: dict[str, int] = {}
    evidence_rows: list[dict[str, str]] = []
    sources_meta: list[dict[str, Any]] = []

    candidates: list[Candidate] = []
    amazon_fetched = False
    amazon_error: str | None = None
    amazon_meta: dict[str, Any] = {}

    trend_y: list[int] = []
    trend_labels: list[str] = []
    trend_direction: str | None = None
    trend_growth: str | None = None
    trend_error: str | None = None
    trend_meta: dict[str, Any] = {}

    market_stats: dict[str, Any] = {
        "sample_size": None,
        "price_min": None,
        "price_max": None,
        "price_median": None,
        "top_brand_share": None,
        "avg_rating": None,
    }
    competitors: list[dict[str, Any]] = []
    category_rows: list[dict[str, str]] = []
    category_meta: dict[str, Any] = {}
    suppliers: list[dict[str, Any]] = []
    supplier_msg = ""
    history = None
    supplier_at = None
    skw = sourcing_term(query, sourcing_keyword or "")
    supplier_error_code: str | None = None
    profit_real: dict[str, Any] | None = None
    score_result: dict[str, Any] | None = None

    stopped = False
    stop_reason = ""
    total_steps = max(1, len(effective_keys))
    done_counter = 0

    def _emit(key: str, msg: str, ms: int) -> None:
        nonlocal done_counter
        done_counter += 1
        if progress_cb:
            progress_cb(done_counter, total_steps, key, msg, ms)

    def _ensure_amazon() -> None:
        nonlocal amazon_fetched, amazon_error, candidates, amazon_meta
        if amazon_fetched:
            return
        amazon_fetched = True
        crawler = AmazonSearchCrawler(timeout=15.0, rate_limiter=limiter, cache=cache)
        t0 = time.perf_counter()
        try:
            raw_items = crawler.search(query, marketplace=mp, limit=10, **({"refresh": True} if refresh_amazon else {}))
            ms = int((time.perf_counter() - t0) * 1000)
            amazon_meta = {
                "source": "amazon",
                "cached": bool(crawler.last_cached),
                "collected_at": crawler.last_collected_at or now_str,
                "error_code": crawler.last_error_code,
                "http_status": crawler.last_http_status,
                "elapsed_ms": ms,
                "error": crawler.last_error,
            }
            if raw_items:
                for it in raw_items:
                    price_obj = None
                    if it.get("price_cents") is not None and it.get("currency") in ("USD", "CNY"):
                        price_obj = Money.from_cents(int(it["price_cents"]), str(it["currency"]))
                    candidates.append(
                        Candidate(
                            asin=it.get("asin"),
                            title=it.get("title"),
                            brand=it.get("brand"),
                            price=price_obj,
                            rating=it.get("rating"),
                            review_count=it.get("review_count"),
                            rank=it.get("rank"),
                            url=it.get("url"),
                            collected_at=it.get("collected_at") or now_str,
                            sku_key=it.get("sku_key"),
                        )
                    )
            else:
                amazon_error = crawler.last_error or "Amazon 搜索未返回商品结果（可能触发限流、空页或站点不支持）。"
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            amazon_error = f"{type(exc).__name__}: {exc}"
            amazon_meta = {"source": "amazon", "cached": False, "collected_at": now_str, "elapsed_ms": ms, "error": amazon_error}
        sources_meta.append(amazon_meta)

    for key, label in STAGES:
        if key not in effective_set:
            statuses[key] = "unselected"
            notes[key] = "未勾选本调研方向；如需查看，请在上方「自定义调研方向」中勾选。"
            elapsed_ms[key] = 0
            evidence_rows.append({"结论模块": label, "来源": "—", "证据": "未选择该调研方向", "置信度": "Low", "更新时间": now_str})
            continue

        if stopped:
            statuses[key] = "skip"
            notes[key] = f"已触发提前终止（{stop_reason}），本步未执行。"
            elapsed_ms[key] = 0
            evidence_rows.append({"结论模块": label, "来源": "流程规则", "证据": f"因提前终止跳过：{stop_reason}", "置信度": "Low", "更新时间": now_str})
            continue

        t_stage = time.perf_counter()
        if key == "market":
            _ensure_amazon()
            ms = int((time.perf_counter() - t_stage) * 1000)
            elapsed_ms[key] = ms
            if amazon_error or not candidates:
                statuses[key] = "warn"
                notes[key] = f"Amazon 搜索失败或为空：{amazon_error or '无样本'}（未填模拟数据）。"
                evidence_rows.append({"结论模块": label, "来源": "Amazon 搜索（真实）", "证据": notes[key], "置信度": "Low", "更新时间": amazon_meta.get("collected_at") or now_str})
                _emit(key, f"降级：{notes[key]}", ms)
            else:
                step1 = _build_market_step(candidates, "USD")
                det = step1.details
                ratings = [_safe_dec_or_none(c.rating) for c in candidates]
                valid_ratings = [r for r in ratings if r is not None]
                avg_rating = format((sum(valid_ratings) / Decimal(len(valid_ratings))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f") if valid_ratings else None
                share_raw = _safe_dec_or_none(det.get("top_brand_share_estimate"))
                market_stats = {
                    "sample_size": det.get("sample_size"),
                    "price_min": f"{_safe_dec_or_none(det.get('price_min')):.2f}" if _safe_dec_or_none(det.get("price_min")) is not None else None,
                    "price_max": f"{_safe_dec_or_none(det.get('price_max')):.2f}" if _safe_dec_or_none(det.get("price_max")) is not None else None,
                    "price_median": f"{_safe_dec_or_none(det.get('price_median')):.2f}" if _safe_dec_or_none(det.get("price_median")) is not None else None,
                    "top_brand_share": f"{(share_raw * Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}%" if share_raw is not None else None,
                    "avg_rating": avg_rating,
                }
                statuses[key] = "done" if step1.status == "ok" else "warn"
                notes[key] = "；".join(step1.missing)
                tag_cache = "命中缓存" if amazon_meta.get("cached") else "实时抓取"
                evidence_rows.append({"结论模块": label, "来源": f"Amazon 搜索（{tag_cache}）", "证据": step1.summary, "置信度": "Medium", "更新时间": amazon_meta.get("collected_at") or now_str})
                _emit(key, f"完成（{tag_cache}，{len(candidates)} 款样本）", ms)

        elif key == "trend":
            # 若用户显式上传并通过校验的 Google Trends 官方 CSV（仅 US · 非实时 · 不写缓存），优先采用
            if isinstance(trends_csv_data, dict) and trends_csv_data.get("data"):
                raw_tr = trends_csv_data
                pts = [TrendPoint(date=str(p.get("date") or ""), value=p.get("value")) for p in raw_tr["data"] if p.get("date")]
                ts = TrendSeries(
                    keyword=query,
                    direction=raw_tr.get("direction"),
                    growth_rate=_safe_dec_or_none(raw_tr.get("growth")),
                    yoy_growth=None,
                    points=pts,
                    peak_months=list(raw_tr.get("peak_months") or []),
                    collected_at=raw_tr.get("collected_at") or now_str,
                    source="google_trends_csv",
                )
                step2, direction = _build_trend_step(ts)
                trend_direction = direction
                trend_growth = step2.details.get("growth")
                trend_labels = [p.date for p in pts]
                trend_y = [p.value for p in pts]
                trend_source_label = "Google Trends 官方 CSV（导入非实时，不写缓存）"
                trend_peak_val = (
                    f"峰值 {raw_tr['peak_months'][0]['value']}（{raw_tr['peak_months'][0]['month']}）"
                    if raw_tr.get("peak_months")
                    else None
                )
                ms = int((time.perf_counter() - t_stage) * 1000)
                trend_meta = {
                    "source": "google_trends_csv",
                    "cached": False,
                    "collected_at": raw_tr.get("collected_at") or now_str,
                    "elapsed_ms": ms,
                    "error": None,
                }
                if direction == "下行" and not ignore_early_stop:
                    statuses[key] = "stop"
                    stopped = True
                    stop_reason = f"规则 9.1.1：Google Trends CSV 趋势方向为下行（{len(pts)} 周）"
                    notes[key] = stop_reason
                    evidence_rows.append({"结论模块": label, "来源": trend_source_label, "证据": step2.summary, "置信度": "Medium", "更新时间": trend_meta["collected_at"]})
                    _emit(key, f"触发终止：{stop_reason}", ms)
                else:
                    statuses[key] = "done" if step2.status == "ok" else "warn"
                    notes[key] = "；".join(step2.missing)
                    evidence_rows.append({"结论模块": label, "来源": trend_source_label, "证据": step2.summary, "置信度": "Medium", "更新时间": trend_meta["collected_at"]})
                    _emit(key, f"完成（CSV 导入非实时，{len(pts)} 周）", ms)
                elapsed_ms[key] = ms
                sources_meta.append(trend_meta)
                continue

            provider = GoogleTrendsProvider(timeout=15.0, rate_limiter=limiter, cache=cache)
            try:
                raw_tr = provider.fetch(query, marketplace=mp, timeframe="12m")
                ms = int((time.perf_counter() - t_stage) * 1000)
                trend_meta = {
                    "source": "google_trends",
                    "cached": bool(provider.last_cached),
                    "collected_at": provider.last_collected_at or now_str,
                    "error_code": provider.last_error_code,
                    "http_status": provider.last_http_status,
                    "retry_after_seconds": provider.last_retry_after_seconds,
                    "elapsed_ms": ms,
                    "error": provider.last_error,
                }
                if raw_tr and raw_tr.get("data"):
                    pts = [TrendPoint(date=str(p.get("date") or ""), value=p.get("value")) for p in raw_tr["data"] if p.get("date")]
                    ts = TrendSeries(
                        keyword=query,
                        direction=raw_tr.get("direction"),
                        growth_rate=_safe_dec_or_none(raw_tr.get("growth")),
                        yoy_growth=_safe_dec_or_none(raw_tr.get("yoy_growth")),
                        points=pts,
                        peak_months=list(raw_tr.get("peak_months") or []),
                        collected_at=raw_tr.get("collected_at") or now_str,
                        source="google_trends",
                    )
                    step2, direction = _build_trend_step(ts)
                    trend_direction = direction
                    trend_growth = step2.details.get("growth")
                    trend_labels = [p.date[5:10] for p in pts]
                    trend_y = [p.value for p in pts]
                    tag_cache = "命中缓存" if provider.last_cached else "实时抓取"
                    if direction == "下行" and not ignore_early_stop:
                        statuses[key] = "stop"
                        stopped = True
                        stop_reason = "规则 9.1.1：Google Trends 热度方向为下行"
                        notes[key] = stop_reason
                        evidence_rows.append({"结论模块": label, "来源": f"Google Trends（{tag_cache}）", "证据": step2.summary, "置信度": "Medium", "更新时间": trend_meta["collected_at"]})
                        _emit(key, f"触发终止：{stop_reason}", ms)
                    else:
                        statuses[key] = "done" if step2.status == "ok" else "warn"
                        notes[key] = "；".join(step2.missing)
                        evidence_rows.append({"结论模块": label, "来源": f"Google Trends（{tag_cache}）", "证据": step2.summary, "置信度": "Medium", "更新时间": trend_meta["collected_at"]})
                        _emit(key, f"完成（{tag_cache}，{len(pts)} 个数据点）", ms)
                else:
                    trend_error = provider.last_error or "Google Trends 未返回趋势序列（可能触发 429 限流或代理受限）。"
                    statuses[key] = "warn"
                    notes[key] = f"趋势采集降级：{trend_error}（未填模拟数据）。"
                    evidence_rows.append({"结论模块": label, "来源": "Google Trends（真实）", "证据": notes[key], "置信度": "Low", "更新时间": trend_meta["collected_at"]})
                    _emit(key, f"降级：{trend_error}", ms)
            except Exception as exc:
                ms = int((time.perf_counter() - t_stage) * 1000)
                trend_error = f"{type(exc).__name__}: {exc}"
                trend_meta = {"source": "google_trends", "cached": False, "collected_at": now_str, "elapsed_ms": ms, "error": trend_error}
                statuses[key] = "warn"
                notes[key] = f"趋势采集异常：{trend_error}（未填模拟数据）。"
                evidence_rows.append({"结论模块": label, "来源": "Google Trends（真实）", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
                _emit(key, f"降级：{trend_error}", ms)
            elapsed_ms[key] = ms
            sources_meta.append(trend_meta)

        elif key == "category":
            _ensure_amazon()
            top_asin = next((c.asin for c in candidates if c.asin), None)
            if not top_asin:
                ms = int((time.perf_counter() - t_stage) * 1000)
                elapsed_ms[key] = ms
                statuses[key] = "warn"
                notes[key] = f"缺少有效商品 ASIN（{amazon_error or '无搜索结果'}），无法提取真实类目树。"
                evidence_rows.append({"结论模块": label, "来源": "Amazon 详情页（类目树）", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
                _emit(key, "缺 ASIN（无法提取类目树）", ms)
            else:
                cat_res = _fetch_real_category_tree(top_asin, mp, limiter, timeout=12.0)
                ms = int((time.perf_counter() - t_stage) * 1000)
                elapsed_ms[key] = ms
                if cat_res["ok"]:
                    category_rows = cat_res["rows"]
                    category_meta = cat_res
                    tag_cache = "命中缓存" if cat_res.get("cached") else "实时提取"
                    path_str = " › ".join(cat_res["breadcrumb"]) or "待核实"
                    statuses[key] = "done" if cat_res["breadcrumb"] else "warn"
                    notes[key] = "类目月度规模平台不公开，已如实保持「待核实」。"
                    evidence_rows.append({
                        "结论模块": label,
                        "来源": f"Amazon 详情页 {top_asin}（{tag_cache}）",
                        "证据": f"类目树：{path_str}；BSR：{cat_res['bsr_text'] or '待核实'}",
                        "置信度": "Medium",
                        "更新时间": now_str,
                    })
                    _emit(key, f"完成（{tag_cache}，{len(cat_res['breadcrumb'])} 级类目树）", ms)
                else:
                    statuses[key] = "warn"
                    notes[key] = cat_res["error"] or "类目树采集失败，未填入估算值。"
                    evidence_rows.append({"结论模块": label, "来源": f"Amazon 详情页 {top_asin}", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
                    _emit(key, f"降级：{notes[key]}", ms)

        elif key == "competitor":
            _ensure_amazon()
            ms = int((time.perf_counter() - t_stage) * 1000)
            elapsed_ms[key] = ms
            if amazon_error or not candidates:
                statuses[key] = "warn"
                notes[key] = f"无真实竞品数据：{amazon_error or '空结果'}（未填模拟商品）。"
                evidence_rows.append({"结论模块": label, "来源": "Amazon 搜索（真实）", "证据": notes[key], "置信度": "Low", "更新时间": amazon_meta.get("collected_at") or now_str})
                _emit(key, "降级：无真实竞品样本", ms)
            else:
                step4, top = _build_competitors_step(candidates)
                for c in top:
                    competitors.append({
                        "排名": c.rank,
                        "ASIN": c.asin,
                        "商品名称": c.title,
                        "品牌": c.brand,
                        "售价": c.price.display() if c.price else None,
                        "评分": str(c.rating) if c.rating is not None else None,
                        "评论数": f"{int(c.review_count):,}" if c.review_count is not None else None,
                        "Listing 质量分": None,
                        "链接": c.url,
                    })
                statuses[key] = "done" if not step4.missing else "warn"
                notes[key] = "；".join(step4.missing)
                evidence_rows.append({"结论模块": label, "来源": "Amazon 搜索（真实）", "证据": step4.summary, "置信度": "Medium", "更新时间": amazon_meta.get("collected_at") or now_str})
                _emit(key, f"完成（提取 Top {len(competitors)} 竞品）", ms)

        elif key == "review":
            ms = int((time.perf_counter() - t_stage) * 1000)
            elapsed_ms[key] = ms
            statuses[key] = "warn"
            notes[key] = "在线搜索结果不含买家评论正文，好评原因/差评痛点待核实（不编造评论洞察）。"
            evidence_rows.append({"结论模块": label, "来源": "真实接口缺项", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
            _emit(key, "缺评论正文（已标注待核实）", ms)

        elif key == "keyword":
            ms = int((time.perf_counter() - t_stage) * 1000)
            elapsed_ms[key] = ms
            statuses[key] = "warn"
            notes[key] = f"真实接口不含关键词搜索量与 CPC，仅记录核心词「{query}」，未编造长尾热度或出价。"
            evidence_rows.append({"结论模块": label, "来源": "真实接口缺项", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
            _emit(key, "缺搜索量/CPC（已标注待核实）", ms)

        elif key == "profit":
            try:
                profit_real = calc_profit_real(
                    price=profit_price,
                    cost=profit_cost,
                    tier=profit_tier,
                    storage=storage_fee,
                    freight=freight_fee,
                    duty=duty_fee,
                    other=other_fee,
                    target_margin=target_margin,
                )
                ms = int((time.perf_counter() - t_stage) * 1000)
                if profit_real["status"] != "ok":
                    statuses[key] = "stop"
                    stopped = True
                    stop_reason = "；".join(profit_real["missing"]) or "利润参数不完整"
                    notes[key] = stop_reason
                    evidence_rows.append({"结论模块": label, "来源": "原仓库 calculate_profit（参数拦截）", "证据": stop_reason, "置信度": "Low", "更新时间": now_str})
                    _emit(key, f"拦截：{stop_reason}", ms)
                elif (not profit_real["passes_target"]) and (not ignore_early_stop):
                    statuses[key] = "stop"
                    stopped = True
                    if profit_real.get("target_unreachable"):
                        stop_reason = f"目标利润率 {target_margin:.0f}% 不可达（最高采购价 {profit_real['max_purchase_price']:.2f} USD）"
                    elif profit_real.get("is_loss"):
                        stop_reason = f"亏损拦截：单件净利 {profit_real['net']:.2f} USD（{profit_real['margin']:.2f}%）"
                    else:
                        stop_reason = f"净利润率 {profit_real['margin']:.2f}% 低于目标线 {target_margin:.0f}%"
                    notes[key] = f"按当前假设（售价 ${profit_price:.2f} / 成本 ${profit_cost:.2f}），{stop_reason}。"
                    evidence_rows.append({"结论模块": label, "来源": "原仓库 calculate_profit（可调假设）", "证据": "；".join(profit_real["summary_lines"]), "置信度": "Medium", "更新时间": now_str})
                    _emit(key, f"触发终止：{stop_reason}", ms)
                else:
                    statuses[key] = "done"
                    notes[key] = "；".join(profit_real["warnings"])
                    evidence_rows.append({"结论模块": label, "来源": "原仓库 calculate_profit（可调假设）", "证据": "；".join(profit_real["summary_lines"]), "置信度": "Medium", "更新时间": now_str})
                    _emit(key, f"完成（净利 ${profit_real['net']:.2f} / {profit_real['margin']:.2f}%）", ms)
            except Exception as exc:
                ms = int((time.perf_counter() - t_stage) * 1000)
                statuses[key] = "warn"
                notes[key] = f"利润计算异常：{type(exc).__name__}: {exc}"
                evidence_rows.append({"结论模块": label, "来源": "calculate_profit", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
                _emit(key, f"异常：{exc}", ms)
            elapsed_ms[key] = ms

        elif key == "supplier":
            try:
                client = Apify1688Client()
                sres = client.search_items(skw, max_results=3, cache_only=True)
                ms = int((time.perf_counter() - t_stage) * 1000)
                supplier_error_code = sres.error_code
                supplier_msg = sres.message
                supplier_at = sres.collected_at
                sources_meta.append({
                    "source": "apify_1688",
                    "cached": bool(sres.cached),
                    "collected_at": sres.collected_at or now_str,
                    "error_code": sres.error_code,
                    "elapsed_ms": ms,
                    "error": None if sres.items else sres.message,
                })
                if sres.items:
                    suppliers = [_normalize_supplier(it) for it in sres.items]
                    suppliers.sort(key=lambda x: (x["price_min"] is None, x["price_min"] or Decimal("0")))
                    miss_any = any(s["missing_fields"] for s in suppliers)
                    statuses[key] = "warn" if miss_any else "done"
                    notes[key] = "已复用未过期 1688 真实缓存（未消耗 Apify 额度）；承诺发货时间 ≠ 大货采购总交期。"
                    evidence_rows.append({"结论模块": label, "来源": "Apify 1688（真实缓存）", "证据": f"关键词「{skw}」命中 {len(suppliers)} 家（未审核线索）", "置信度": "Medium", "更新时间": sres.collected_at or now_str})
                    _emit(key, f"完成（命中缓存 {len(suppliers)} 家）", ms)
                else:
                    statuses[key] = "warn"
                    notes[key] = f"关键词「{skw}」{sres.message}（错误码：{sres.error_code}；未自动发起付费采集）。"
                    evidence_rows.append({"结论模块": label, "来源": "Apify 1688（仅读缓存）", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
                    _emit(key, "缓存未命中（未消耗额度）", ms)
            except Exception as exc:
                ms = int((time.perf_counter() - t_stage) * 1000)
                statuses[key] = "warn"
                supplier_msg = f"{type(exc).__name__}: {exc}"
                notes[key] = f"1688 缓存读取异常：{supplier_msg}"
                evidence_rows.append({"结论模块": label, "来源": "Apify 1688", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
                _emit(key, f"降级：{exc}", ms)
            elapsed_ms[key] = ms

        elif key == "score":
            try:
                if dimension_scores is not None:
                    # 显式传入人工分时，走严格证据校验（禁止空泛或无证据人工评分）
                    eval_sc = _evaluate_real_score_dimensions(
                        dimension_scores,
                        dimension_evidence,
                        has_market=bool(market_stats.get("sample_size") is not None),
                        has_trend=bool(trend_y),
                        has_competitors=bool(competitors),
                        has_profit=bool(profit_real and profit_real.get("status") == "ok"),
                        has_suppliers=bool(suppliers),
                    )
                else:
                    # 默认：完全从原始业务指标自动计算五维评分（无需前端人工传分）
                    from research_scoring import compute_auto_five_dim_score

                    tr_src_lbl = locals().get("trend_source_label") or ("Google Trends（命中缓存）" if trend_meta.get("cached") else "Google Trends（真实）")
                    tr_tf_val = f"{trend_labels[0]} 至 {trend_labels[-1]}（共 {len(trend_labels)} 点）" if len(trend_labels) >= 2 else None
                    eval_sc = compute_auto_five_dim_score(
                        market_stats=market_stats,
                        trend_y=trend_y,
                        trend_direction=trend_direction,
                        trend_growth=trend_growth,
                        trend_source=tr_src_lbl,
                        trend_timeframe=tr_tf_val,
                        competitors=competitors,
                        profit_result=profit_real,
                        suppliers=suppliers,
                        fx_rate=REF_FX,
                        source_tag="Amazon 搜索/在线采集（真实）",
                        collected_at=amazon_meta.get("collected_at") or trend_meta.get("collected_at") or now_str,
                    )
                score_result = eval_sc["score_result"]
                real_scores_bars = eval_sc["scores"]
                ms = int((time.perf_counter() - t_stage) * 1000)
                statuses[key] = "done" if score_result["status"] == "ok" else "warn"
                notes[key] = eval_sc["notes"]
                ev_conf = "Medium" if score_result["status"] == "ok" else "Low"
                ev_txt = (
                    f"总分 {score_result['total']} / {score_result['grade']} 级 / {score_result['recommendation']}（{score_result['method']}）"
                    if score_result["status"] == "ok"
                    else f"待核实（不补零、不重分配权重）：{'；'.join(score_result['missing'])}"
                )
                evidence_rows.append({"结论模块": label, "来源": f"score_dimensions（{score_result.get('rule_version') or '规则'}）", "证据": ev_txt, "置信度": ev_conf, "更新时间": now_str})
                _emit(key, f"完成（{score_result['total']} 分 / {score_result['grade']}）" if score_result["status"] == "ok" else "待核实（缺完整原始证据）", ms)
            except Exception as exc:
                ms = int((time.perf_counter() - t_stage) * 1000)
                real_scores_bars = []
                statuses[key] = "warn"
                notes[key] = f"评分异常：{type(exc).__name__}: {exc}"
                evidence_rows.append({"结论模块": label, "来源": "score_dimensions", "证据": notes[key], "置信度": "Low", "更新时间": now_str})
                _emit(key, f"异常：{exc}", ms)
            elapsed_ms[key] = ms

    env_st = get_backend_env_status()
    allowed_refs = [f"ASIN:{c['ASIN']}" for c in competitors if c.get("ASIN")]
    if trend_y:
        allowed_refs.append("CSV:trends" if trend_meta.get("source") == "google_trends_csv" else "TREND:google_trends")
    model_status = run_offline_model_check(
        llm_analyzer,
        facts={"keyword": query, "marketplace": mp, "evidence_refs": allowed_refs},
        allowed_refs=allowed_refs,
        model_configured=bool(env_st["deepseek_dpapi_exists"] or env_st["deepseek_key_env"]),
    )
    trend_timeframe = f"{trend_labels[0]} 至 {trend_labels[-1]}（共 {len(trend_labels)} 点）" if len(trend_labels) >= 2 else (f"{trend_labels[0]}（共 1 点）" if trend_labels else None)
    if "supplier" in effective_set and not suppliers:
        try:
            old = Apify1688Client().lookup_cached_items(skw, max_results=3, history_only=True)
            if old.error_code == "expired" and old.items:
                history = {"at": old.collected_at, "rows": [_normalize_supplier(i) for i in old.items]}
        except Exception as exc:
            supplier_msg += f" 历史缓存不可读（{type(exc).__name__}）。"

    any_real_source_failed = bool(amazon_error and (not trend_y or trend_error))
    return {
        "query": query,
        "mp": mp,
        "mode": "real",
        "scenario": "real",
        "target_margin": target_margin,
        "updated_at": now_str,
        "collected_at": amazon_meta.get("collected_at") or trend_meta.get("collected_at") or now_str,
        "param_version": (profit_real or {}).get("param_version"),
        "effective_keys": effective_keys,
        "statuses": statuses,
        "notes": notes,
        "elapsed_ms": elapsed_ms,
        "evidence_rows": evidence_rows,
        "sources_meta": sources_meta,
        "stopped": stopped,
        "stop_reason": stop_reason,
        "ignored_stop": bool(ignore_early_stop),
        "degraded": any_real_source_failed,
        "market_stats": market_stats,
        "trend_y": trend_y,
        "trend_labels": trend_labels,
        "trend_direction": trend_direction,
        "trend_growth": trend_growth,
        "trend_timeframe": trend_timeframe,
        "trend_source": locals().get("trend_source_label") or trend_meta.get("source"),
        "trend_peak": locals().get("trend_peak_val"),
        "competitors": competitors,
        "category_rows": category_rows,
        "category_meta": category_meta,
        "keywords": {"核心词": [{"关键词": query, "搜索量参考": "待核实", "竞争度": "待核实", "建议 CPC (USD)": "待核实"}], "长尾词": [], "低竞争词": []},
        "profit_real": profit_real,
        "profit_result": profit_real,
        "review_insights": None,
        "suppliers": suppliers,
        "supplier_msg": supplier_msg,
        "supplier_error_code": supplier_error_code,
        "sourcing_keyword": skw,
        "supplier_history": history,
        "supplier_at": supplier_at,
        "score_result": score_result,
        "scores": locals().get("real_scores_bars", []),
        "model_status": model_status,
    }
