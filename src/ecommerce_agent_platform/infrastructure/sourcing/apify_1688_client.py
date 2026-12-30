"""Apify 1688 货源只读客户端与本机 DPAPI 凭据存储。

安全与合规边界：
- 仅使用 Python 标准库（urllib / ssl / json / decimal / ctypes），零第三方依赖；
- 默认 Actor：zen-studio~1688-wholesale-scraper（支持通过 APIFY_1688_ACTOR_ID 覆盖）；
- 仅允许 HTTPS（https://api.apify.com），强制证书与主机名校验，禁止重定向以免泄漏 Token；
- Token 通过 Authorization: Bearer 请求头传递（不拼入 URL 查询参数，避免日志泄漏）；
- Token 通过环境变量 APIFY_API_TOKEN 或 Windows 当前用户 DPAPI 加密文件读取，严禁打印、落日志或入 Git；
- 缺失报价、MOQ、供应商名或交期时明确保持 None 并写入 missing_fields，绝不编造数据或模拟供应商；
- 复用在线选品的 SourceRateLimiter 与 OnlineResearchCache（默认限频 + TTL 缓存 + 429 冷却不重试）。
"""
from __future__ import annotations

import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from ecommerce_agent_platform.context.product_research.online_controls import (
    ERROR_COOLDOWN,
    ERROR_EMPTY,
    ERROR_HTTP,
    ERROR_NETWORK,
    ERROR_OK,
    ERROR_PARSE,
    ERROR_RATE_LIMITED,
    ERROR_TIMEOUT,
    OnlineResearchCache,
    SourceRateLimiter,
    get_default_cache,
    get_default_rate_limiter,
    parse_retry_after,
)
from ecommerce_agent_platform.infrastructure.erp.credential_store import (
    DecryptFn,
    EncryptFn,
    _windows_dpapi_crypt,
)

DEFAULT_APIFY_BASE_URL = "https://api.apify.com"
DEFAULT_APIFY_ACTOR_ID = "zen-studio~1688-wholesale-scraper"
APIFY_SOURCE = "apify_1688"
APIFY_TOKEN_ENV = "APIFY_API_TOKEN"
APIFY_ACTOR_ENV = "APIFY_1688_ACTOR_ID"
APIFY_CRED_PATH_ENV = "APIFY_CREDENTIAL_PATH"
ERROR_UNCONFIGURED = "apify_unconfigured"
ERROR_CONFIG_INVALID = "apify_config_invalid"
ERROR_AUTH_FAILED = "apify_auth_failed"
ERROR_QUOTA_EXCEEDED = "apify_quota_exceeded"
ERROR_INVALID_INPUT = "invalid_input"
ERROR_CACHE_MISS = "cache_miss"

_DEFAULT_TIMEOUT = 60.0
_DEFAULT_CACHE_TTL = 3600
_ACTOR_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:~|/)[A-Za-z0-9_.-]+$")
_OFFER_ID_RE = re.compile(r"^\d{6,20}$")


class ApifyConfigError(ValueError):
    """Apify 配置或凭据异常（消息不含明文 Token）。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def default_apify_credential_path() -> Path:
    override = (os.environ.get(APIFY_CRED_PATH_ENV) or "").strip()
    if override:
        return Path(override)
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return Path(local_app) / "ecommerce_agent_platform" / "apify_credentials.dpapi"
    return Path.home() / ".ecommerce_agent_platform" / "apify_credentials.dpapi"


def _normalize_actor_id(raw: str | None) -> str:
    text = (raw or DEFAULT_APIFY_ACTOR_ID).strip()
    if not _ACTOR_ID_RE.match(text):
        raise ApifyConfigError("APIFY_1688_ACTOR_ID 格式无效（须为 owner~actor 或 owner/actor）")
    return text.replace("/", "~")


def _validate_apify_base_url(raw: str | None) -> str:
    text = (raw or DEFAULT_APIFY_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ApifyConfigError("Apify base_url 必须为合法 HTTPS 地址")
    if parsed.username or parsed.password:
        raise ApifyConfigError("Apify base_url 禁止包含嵌入凭据")
    return text


def _redact_secret(text: str, secret: str | None) -> str:
    out = str(text or "")
    if secret and len(secret) >= 4:
        out = out.replace(secret, "[REDACTED]")
    return out


def _default_encrypt(data: bytes) -> bytes:
    return _windows_dpapi_crypt(data, protect=True)


def _default_decrypt(data: bytes) -> bytes:
    return _windows_dpapi_crypt(data, protect=False)


def save_apify_credentials(
    api_token: str,
    *,
    actor_id: str = DEFAULT_APIFY_ACTOR_ID,
    base_url: str = DEFAULT_APIFY_BASE_URL,
    path: Path | str | None = None,
    encrypt_fn: EncryptFn | None = None,
) -> Path:
    """使用 Windows DPAPI 加密保存 Apify Token 与 Actor ID（不打印或记录明文）。"""
    clean_token = (api_token or "").strip()
    if not clean_token:
        raise ApifyConfigError("Apify API Token 不能为空")
    clean_actor = _normalize_actor_id(actor_id)
    clean_url = _validate_apify_base_url(base_url)
    target = Path(path) if path is not None else default_apify_credential_path()
    payload = json.dumps(
        {
            "api_token": clean_token,
            "actor_id": clean_actor,
            "base_url": clean_url,
            "saved_at": _now_iso(),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    encrypted = (encrypt_fn or _default_encrypt)(payload)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(encrypted)
    return target


def load_apify_credentials(
    *,
    path: Path | str | None = None,
    decrypt_fn: DecryptFn | None = None,
) -> tuple[str | None, str, str, str]:
    """返回 (token_or_none, actor_id, base_url, source)；source 为 env / dpapi_file / missing。"""
    env_actor = (os.environ.get(APIFY_ACTOR_ENV) or "").strip()
    env_token = (os.environ.get(APIFY_TOKEN_ENV) or "").strip()
    if env_token:
        return env_token, _normalize_actor_id(env_actor or DEFAULT_APIFY_ACTOR_ID), DEFAULT_APIFY_BASE_URL, "env"

    target = Path(path) if path is not None else default_apify_credential_path()
    if not target.is_file():
        return None, _normalize_actor_id(env_actor or DEFAULT_APIFY_ACTOR_ID), DEFAULT_APIFY_BASE_URL, "missing"
    raw = (decrypt_fn or _default_decrypt)(target.read_bytes())
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ApifyConfigError("Apify 加密凭据文件格式损坏")
    token = str(data.get("api_token") or "").strip()
    if not token:
        raise ApifyConfigError("Apify 加密凭据缺少 api_token")
    actor_id = _normalize_actor_id(env_actor or str(data.get("actor_id") or DEFAULT_APIFY_ACTOR_ID))
    base_url = _validate_apify_base_url(str(data.get("base_url") or DEFAULT_APIFY_BASE_URL))
    return token, actor_id, base_url, "dpapi_file"


def clear_apify_credentials(*, path: Path | str | None = None) -> bool:
    target = Path(path) if path is not None else default_apify_credential_path()
    if target.is_file():
        target.unlink()
        return True
    return False


def get_apify_status(
    *,
    path: Path | str | None = None,
    decrypt_fn: DecryptFn | None = None,
) -> dict[str, Any]:
    """返回脱敏后的 Apify 配置状态（严禁返回 Token 明文或片段）。"""
    target = Path(path) if path is not None else default_apify_credential_path()
    try:
        token, actor_id, base_url, source = load_apify_credentials(path=target, decrypt_fn=decrypt_fn)
    except Exception as exc:
        return {
            "provider": "apify",
            "configured": False,
            "source": "error",
            "actor_id": DEFAULT_APIFY_ACTOR_ID,
            "base_url": DEFAULT_APIFY_BASE_URL,
            "credential_path": str(target),
            "error": str(exc),
        }
    return {
        "provider": "apify",
        "configured": bool(token),
        "source": source,
        "actor_id": actor_id,
        "base_url": base_url,
        "credential_path": str(target),
        "error": None,
    }


def _to_decimal_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return format(value.quantize(Decimal("0.01")), "f") if value >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    cleaned = text.replace("¥", "").replace("￥", "").replace("CNY", "").replace(",", "").strip()
    if "-" in cleaned and not cleaned.startswith("-"):
        cleaned = cleaned.split("-", 1)[0].strip()
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    if dec < 0:
        return None
    return format(dec.quantize(Decimal("0.01")), "f")


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    if dec < 0 or dec != int(dec):
        return None
    return int(dec)


def _extract_quote_and_tiers(
    raw_item: dict[str, Any],
) -> tuple[str | None, str | None, str | None, list[dict[str, Any]], bool, bool]:
    tiers_raw = (
        raw_item.get("quantityPrices")
        or raw_item.get("priceTiers")
        or raw_item.get("price_tiers")
        or raw_item.get("tieredPrices")
    )
    seen_currencies: set[str] = set()
    top_cur = str(raw_item.get("currency") or "").strip().upper()
    if top_cur:
        seen_currencies.add(top_cur)

    tiers: list[dict[str, Any]] = []
    if isinstance(tiers_raw, list):
        for entry in tiers_raw:
            if not isinstance(entry, dict):
                continue
            p = _to_decimal_str(entry.get("price") or entry.get("unitPrice"))
            mq = _to_int(
                entry.get("minQuantity")
                or entry.get("minQty")
                or entry.get("minAmount")
                or entry.get("quantity")
                or entry.get("beginAmount")
            )
            t_cur = str(entry.get("currency") or "").strip().upper()
            if t_cur:
                seen_currencies.add(t_cur)
            if p is not None:
                tier_item: dict[str, Any] = {"min_qty": mq, "price": p}
                if t_cur:
                    tier_item["currency"] = t_cur
                tiers.append(tier_item)

    quote: str | None = None
    price_max: str | None = None

    raw_price = raw_item.get("price")
    if isinstance(raw_price, dict):
        quote = _to_decimal_str(raw_price.get("min") if "min" in raw_price else raw_price.get("price"))
        price_max = _to_decimal_str(raw_price.get("max"))
        p_cur = str(raw_price.get("currency") or "").strip().upper()
        if p_cur:
            seen_currencies.add(p_cur)
    else:
        for k in ("price", "priceMin", "minPrice", "unitPrice", "wholesalePrice"):
            if k in raw_item:
                quote = _to_decimal_str(raw_item.get(k))
                if quote is not None:
                    break
        if "priceMax" in raw_item and price_max is None:
            price_max = _to_decimal_str(raw_item.get("priceMax"))

    quote_is_independent = quote is not None

    currency_conflict = len(seen_currencies) > 1
    currency = next(iter(seen_currencies)) if len(seen_currencies) == 1 else None
    return quote, price_max, currency, tiers, currency_conflict, quote_is_independent


def _sanitize_cached_item(item: Any) -> Any:
    """读取旧缓存时非破坏性清洗：避免旧版将来源不明或未达门槛的阶梯价误作独立报价。"""
    if not isinstance(item, dict):
        return item
    out = dict(item)
    if out.get("quote_is_independent") is not None:
        return out
    tiers = out.get("price_tiers") if isinstance(out.get("price_tiers"), list) else []
    q_norm = _to_decimal_str(out.get("quote"))
    p_max_norm = _to_decimal_str(out.get("price_max"))
    moq_val = _to_int(out.get("moq"))
    if q_norm is None or p_max_norm is not None or not tiers:
        return out
    tier_qtys = [_to_int(tr.get("min_qty")) for tr in tiers if isinstance(tr, dict)]
    tier_prices = [_to_decimal_str(tr.get("price")) for tr in tiers if isinstance(tr, dict)]
    if q_norm not in tier_prices:
        return out
    has_eligible = moq_val is not None and any(mq is not None and mq <= moq_val for mq in tier_qtys)
    out["quote"] = None
    out["quote_is_independent"] = False
    mf = list(out.get("missing_fields") or [])
    note = (
        "独立报价缺失（旧缓存阶梯价来源不明，待核实）"
        if has_eligible
        else "独立报价缺失（旧缓存阶梯价未达 MOQ 门槛，待核实）"
    )
    if note not in mf:
        mf.append(note)
    out["missing_fields"] = mf
    return out


def _sanitize_cached_items(raw_items: Any, *, limit: int | None = None) -> list[dict[str, Any]]:
    seq = list(raw_items or [])
    if limit is not None:
        seq = seq[:limit]
    return [_sanitize_cached_item(it) for it in seq]


def normalize_apify_1688_item(raw_item: dict[str, Any], *, collected_at: str) -> dict[str, Any]:
    """将 Apify 1688 Actor 输出条目归一化为供应商线索结构；缺失字段保持 None 并标注缺项。"""
    offer_id = str(raw_item.get("offerId") or raw_item.get("offer_id") or raw_item.get("itemId") or raw_item.get("id") or "").strip() or None
    title = str(raw_item.get("title") or raw_item.get("titleEn") or raw_item.get("subject") or "").strip() or None
    quote, price_max, currency, price_tiers, currency_conflict, quote_is_independent = _extract_quote_and_tiers(raw_item)

    moq = _to_int(
        raw_item.get("moq")
        if "moq" in raw_item
        else raw_item.get("minOrderQuantity", raw_item.get("min_order_qty"))
    )
    if moq is None and price_tiers and price_tiers[0].get("min_qty") is not None:
        moq = price_tiers[0]["min_qty"]

    supplier_obj = raw_item.get("supplier") if isinstance(raw_item.get("supplier"), dict) else {}
    supplier_flags = supplier_obj.get("flags") if isinstance(supplier_obj.get("flags"), dict) else {}
    supplier_cert = supplier_obj.get("certification") if isinstance(supplier_obj.get("certification"), dict) else {}
    shipping_obj = raw_item.get("shipping") if isinstance(raw_item.get("shipping"), dict) else {}
    product_flags = raw_item.get("productFlags") if isinstance(raw_item.get("productFlags"), dict) else {}
    shop_obj = raw_item.get("shop") if isinstance(raw_item.get("shop"), dict) else {}

    supplier_name = (
        str(
            raw_item.get("supplierName")
            or raw_item.get("companyName")
            or supplier_obj.get("companyName")
            or supplier_obj.get("legalCompanyName")
            or supplier_obj.get("name")
            or shop_obj.get("name")
            or ""
        ).strip()
        or None
    )
    supplier_url = (
        str(
            raw_item.get("supplierUrl")
            or raw_item.get("shopUrl")
            or supplier_obj.get("shopUrl")
            or supplier_obj.get("url")
            or ""
        ).strip()
        or None
    )
    prov_city = " ".join(
        p for p in (str(raw_item.get("province") or "").strip(), str(raw_item.get("city") or "").strip()) if p
    )
    supplier_location = (
        str(
            raw_item.get("supplierLocation")
            or raw_item.get("location")
            or supplier_obj.get("location")
            or shipping_obj.get("location")
            or prov_city
            or ""
        ).strip()
        or None
    )
    product_url = (
        str(raw_item.get("url") or raw_item.get("productUrl") or raw_item.get("detailUrl") or "").strip()
        or (f"https://detail.1688.com/offer/{offer_id}.html" if offer_id else None)
    )
    raw_images = raw_item.get("images")
    first_image = str(raw_images[0]).strip() if isinstance(raw_images, list) and raw_images and raw_images[0] else ""
    img_url = (
        str(raw_item.get("imageUrl") or raw_item.get("mainImage") or raw_item.get("image") or first_image or "").strip()
        or None
    )
    sales = _to_int(
        raw_item.get("soldCount")
        if "soldCount" in raw_item
        else raw_item.get("saledCount", raw_item.get("sales"))
    )
    sold_display = str(raw_item.get("soldDisplay") or "").strip() or None
    if "isFactory" in raw_item:
        raw_factory = raw_item.get("isFactory")
    elif "isFactory" in supplier_flags:
        raw_factory = supplier_flags.get("isFactory")
    else:
        raw_factory = supplier_obj.get("isFactory")
    is_factory = raw_factory if isinstance(raw_factory, bool) else None

    is_factory_inspected = (
        supplier_obj.get("isFactoryInspected")
        if isinstance(supplier_obj.get("isFactoryInspected"), bool)
        else None
    )
    biz_type = str(supplier_obj.get("bizType") or "").strip() or None
    tp_year = _to_int(supplier_obj.get("tpYear"))
    cert_type = str(supplier_cert.get("type") or "").strip() or None
    repurchase_raw = raw_item.get("repurchaseRate")
    repurchase_rate = (
        format(Decimal(str(repurchase_raw)).quantize(Decimal("0.0001")), "f")
        if repurchase_raw is not None and not isinstance(repurchase_raw, bool)
        else None
    )
    dispatch_days = _to_int(shipping_obj.get("deliveryDays"))
    logistics_text = str(shipping_obj.get("logisticsText") or "").strip() or None
    post_fee = _to_decimal_str(shipping_obj.get("postFee"))
    stock = _to_int(raw_item.get("stock"))
    unit = str(raw_item.get("unit") or "").strip() or None
    is_cross_border = (
        product_flags.get("isCrossBorder")
        if isinstance(product_flags.get("isCrossBorder"), bool)
        else None
    )

    # 页面仅给出承诺发货天数（dispatch_days），不冒充完整大货采购交期
    lead_time_days = _to_int(raw_item.get("leadTimeDays") if "leadTimeDays" in raw_item else raw_item.get("lead_time_days"))

    missing: list[str] = []
    if quote is None:
        missing.append("报价缺失")
    if currency_conflict:
        missing.append("币种冲突，待核实")
    elif currency is None:
        missing.append("币种缺失，待核实")
    if moq is None:
        missing.append("MOQ缺失")
    if supplier_name is None:
        missing.append("供应商名称缺失")
    if lead_time_days is None:
        if logistics_text:
            missing.append(f"采购交期待向供应商核实（页面仅标发货时效：{logistics_text}）")
        else:
            missing.append("交期待向供应商核实")

    return {
        "item_id": offer_id,
        "name": supplier_name or "待核实供应商",
        "title": title,
        "quote": quote,
        "quote_is_independent": quote_is_independent,
        "price_max": price_max,
        "currency": currency,
        "currency_conflict": currency_conflict,
        "price_tiers": price_tiers,
        "moq": moq,
        "unit": unit,
        "lead_time_days": lead_time_days,
        "dispatch_days": dispatch_days,
        "logistics_text": logistics_text,
        "post_fee": post_fee,
        "stock": stock,
        "risk": "未审核线索",
        "sales": sales,
        "sold_display": sold_display,
        "repurchase_rate": repurchase_rate,
        "is_factory": is_factory,
        "is_factory_inspected": is_factory_inspected,
        "biz_type": biz_type,
        "tp_year": tp_year,
        "cert_type": cert_type,
        "is_cross_border": is_cross_border,
        "supplier_location": supplier_location,
        "product_url": product_url,
        "shop_url": supplier_url,
        "img_url": img_url,
        "source": APIFY_SOURCE,
        "is_mock": False,
        "collected_at": collected_at,
        "missing_fields": missing,
    }


@dataclass(frozen=True)
class Apify1688Result:
    status: str
    items: list[dict[str, Any]] = field(default_factory=list)
    total_results: int | None = None
    keyword: str | None = None
    actor_id: str = DEFAULT_APIFY_ACTOR_ID
    source: str = APIFY_SOURCE
    cached: bool = False
    collected_at: str | None = None
    error_code: str = ERROR_OK
    http_status: int | None = None
    retry_after_seconds: int | None = None
    message: str = ""
    missing_fields: list[str] = field(default_factory=list)
    is_mock: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "items": list(self.items),
            "total_results": self.total_results,
            "keyword": self.keyword,
            "actor_id": self.actor_id,
            "source": self.source,
            "cached": bool(self.cached),
            "collected_at": self.collected_at,
            "error_code": self.error_code,
            "http_status": self.http_status,
            "retry_after_seconds": self.retry_after_seconds,
            "message": self.message,
            "missing_fields": list(self.missing_fields),
            "is_mock": False,
        }


class Apify1688Client:
    """Apify 1688 只读同步调用客户端（支持注入 opener/cache/rate_limiter 离线测试）。"""

    def __init__(
        self,
        *,
        api_token: str | None = None,
        actor_id: str | None = None,
        base_url: str | None = None,
        credential_path: Path | str | None = None,
        decrypt_fn: DecryptFn | None = None,
        opener: Callable[..., Any] | None = None,
        rate_limiter: SourceRateLimiter | None = None,
        cache: OnlineResearchCache | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        cache_ttl: int = _DEFAULT_CACHE_TTL,
    ) -> None:
        self._explicit_token = api_token
        self._explicit_actor = actor_id
        self._explicit_base_url = base_url
        self._credential_path = credential_path
        self._decrypt_fn = decrypt_fn
        self._opener = opener
        self._rate_limiter = rate_limiter if rate_limiter is not None else get_default_rate_limiter()
        self._cache = cache if cache is not None else get_default_cache()
        self._timeout = float(timeout)
        self._cache_ttl = int(cache_ttl)

    def _resolve_credentials(self) -> tuple[str | None, str, str]:
        if self._explicit_token is not None:
            clean = self._explicit_token.strip() or None
            return (
                clean,
                _normalize_actor_id(self._explicit_actor or DEFAULT_APIFY_ACTOR_ID),
                _validate_apify_base_url(self._explicit_base_url or DEFAULT_APIFY_BASE_URL),
            )
        token, loaded_actor, loaded_url, _src = load_apify_credentials(
            path=self._credential_path,
            decrypt_fn=self._decrypt_fn,
        )
        return (
            token,
            _normalize_actor_id(self._explicit_actor or loaded_actor),
            _validate_apify_base_url(self._explicit_base_url or loaded_url),
        )

    def _open_url(self, request: urllib.request.Request, timeout: float):
        if self._opener is not None:
            return self._opener(request, timeout=timeout)
        # Select the proxy before sending a billable request. Never replay the POST.
        import socket
        from ecommerce_agent_platform.context.product_research.online_controls import (
            resolve_proxies, _proxy_endpoint,
        )
        mode, source, proxies = resolve_proxies()
        if mode == "auto" and source == "env":
            system = resolve_proxies("system")[2]
            old = _proxy_endpoint(proxies.get("https"))
            new = _proxy_endpoint(system.get("https"))
            local = {"127.0.0.1", "::1"}
            if old and new and old[1] in local and new[1] in local and old[2] and new[2] and old != new:
                try:
                    with socket.create_connection(old[1:], timeout=0.5):
                        pass
                except ConnectionRefusedError:
                    proxies = system
                except OSError:
                    pass
        ctx = ssl.create_default_context()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(proxies),
            urllib.request.HTTPSHandler(context=ctx),
            _NoRedirectHandler(),
        )
        return opener.open(request, timeout=timeout)

    def _run_actor_sync(
        self,
        actor_input: dict[str, Any],
        *,
        api_token: str,
        actor_id: str,
        base_url: str,
    ) -> tuple[list[dict[str, Any]] | None, Apify1688Result | None]:
        remaining = self._rate_limiter.check_cooldown(APIFY_SOURCE)
        if remaining is not None:
            return None, Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_COOLDOWN,
                retry_after_seconds=remaining,
                message=f"Apify 1688 冷却中（剩余约 {remaining}s），已跳过请求。",
            )
        self._rate_limiter.wait_turn(APIFY_SOURCE)

        url = f"{base_url}/v2/actors/{urllib.parse.quote(actor_id, safe='~')}/run-sync-get-dataset-items"
        body = json.dumps(actor_input, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "ecommerce-agent-platform/1.0",
            },
            method="POST",
        )
        try:
            with self._open_url(req, self._timeout) as resp:
                http_status = int(getattr(resp, "status", 200))
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            if code in (301, 302, 303, 307, 308):
                return None, Apify1688Result(
                    status="error",
                    actor_id=actor_id,
                    error_code=ERROR_HTTP,
                    http_status=code,
                    message=f"Apify 返回重定向 HTTP {code}，为防止 Token 泄漏已阻止跟随。",
                )
            if code in (401, 403):
                return None, Apify1688Result(
                    status="error",
                    actor_id=actor_id,
                    error_code=ERROR_AUTH_FAILED,
                    http_status=code,
                    message=f"Apify 鉴权失败（HTTP {code}），请核查 API Token 是否有效。",
                )
            if code == 402:
                return None, Apify1688Result(
                    status="error",
                    actor_id=actor_id,
                    error_code=ERROR_QUOTA_EXCEEDED,
                    http_status=402,
                    message="Apify 本月免费额度已用完（HTTP 402），已停止请求，未填模拟供应商。",
                )
            if code == 429:
                retry_after = parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                cooldown_s = float(retry_after or 60)
                self._rate_limiter.set_cooldown(APIFY_SOURCE, cooldown_s, "HTTP 429 限流")
                return None, Apify1688Result(
                    status="error",
                    actor_id=actor_id,
                    error_code=ERROR_RATE_LIMITED,
                    http_status=429,
                    retry_after_seconds=retry_after,
                    message=f"Apify HTTP 429 限流，已停止请求并进入冷却（{int(cooldown_s)}s）。",
                )
            return None, Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_HTTP,
                http_status=code,
                message=f"Apify 请求失败（HTTP {code}），未填模拟供应商数据。",
            )
        except TimeoutError:
            return None, Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_TIMEOUT,
                message="Apify 请求超时，未填模拟供应商数据。",
            )
        except Exception as exc:
            msg = _redact_secret(str(exc), api_token)
            return None, Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_NETWORK,
                message=f"Apify 网络异常：{type(exc).__name__} ({msg[:120]})",
            )

        if http_status in (301, 302, 303, 307, 308):
            return None, Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_HTTP,
                http_status=http_status,
                message=f"Apify 返回重定向 HTTP {http_status}，已阻止跟随。",
            )
        try:
            payload = json.loads(raw_bytes.decode("utf-8"), parse_float=Decimal)
        except Exception:
            return None, Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_PARSE,
                http_status=http_status,
                message="Apify 返回内容不是合法 JSON，未填模拟供应商数据。",
            )
        if not isinstance(payload, list):
            return None, Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_PARSE,
                http_status=http_status,
                message="Apify dataset 返回结构异常（期望 JSON 数组）。",
            )
        return [item for item in payload if isinstance(item, dict)], None

    def lookup_cached_items(self, keyword: str, *, max_results: int = 10, history_only: bool = False) -> Apify1688Result:
        """只读查询本地 SQLite 1688 缓存，默认仅有效记录，history_only 仅过期记录；绝不发起网络请求或消耗 Apify 额度。"""
        clean_kw = str(keyword or "").strip()
        if not clean_kw:
            return Apify1688Result(
                status="pending_verification",
                items=[],
                error_code=ERROR_CACHE_MISS,
                message="未提供中文寻源关键词，未查询 1688 缓存也未发起付费采集。",
                missing_fields=["请填写中文寻源关键词"],
            )
        safe_limit = max(1, min(30, int(max_results)))
        try:
            actor_id = _normalize_actor_id(self._explicit_actor or DEFAULT_APIFY_ACTOR_ID)
            if self._explicit_actor is None:
                _tok, loaded_actor, _url, _src = load_apify_credentials(
                    path=self._credential_path,
                    decrypt_fn=self._decrypt_fn,
                )
                actor_id = _normalize_actor_id(loaded_actor)
        except Exception:
            actor_id = DEFAULT_APIFY_ACTOR_ID

        if self._cache is None:
            return Apify1688Result(
                status="pending_verification",
                items=[],
                keyword=clean_kw,
                actor_id=actor_id,
                error_code=ERROR_CACHE_MISS,
                message="本地缓存未启用，未自动发起 Apify 付费采集。",
                missing_fields=["1688货源缓存不可用"],
            )

        cache_tf = json.dumps({"actor": actor_id, "limit": safe_limit}, sort_keys=True)
        hit = None if history_only else self._cache.get(APIFY_SOURCE, "CN", clean_kw, timeframe=cache_tf)
        if hit is not None:
            cached_data, collected_at = hit
            if isinstance(cached_data, dict):
                items = _sanitize_cached_items(cached_data.get("items"), limit=safe_limit)
                missing = sorted({m for it in items for m in (it.get("missing_fields") or [])})
                return Apify1688Result(
                    status="ok" if items else "pending_verification",
                    items=items,
                    total_results=cached_data.get("total_results"),
                    keyword=clean_kw,
                    actor_id=actor_id,
                    cached=True,
                    collected_at=collected_at,
                    error_code=ERROR_OK if items else ERROR_EMPTY,
                    http_status=200,
                    message=f"命中本地 Apify 1688 真实缓存（{len(items)} 条，未消耗额度）。",
                    missing_fields=missing,
                )

        # 兼容不同 max_results 的未过期真实缓存（只读 SQLite，遵守 TTL）
        norm_kw = " ".join(clean_kw.lower().split())
        if self._cache.db_path.is_file():
            import sqlite3 as _sqlite3
            now = float(self._cache._wall_clock())
            try:
                conn = _sqlite3.connect(str(self._cache.db_path), timeout=5.0)
                try:
                    rows = conn.execute(
                        """
                        SELECT timeframe, payload_json, collected_at, stored_at, ttl_seconds
                        FROM online_research_cache
                        WHERE source = ? AND marketplace = 'CN' AND keyword_norm = ?
                        ORDER BY stored_at DESC
                        """,
                        (APIFY_SOURCE, norm_kw),
                    ).fetchall()
                finally:
                    conn.close()
                for tf_raw, payload_json, collected_at, stored_at, ttl_seconds in rows:
                    if (now - float(stored_at) > float(ttl_seconds)) != history_only:
                        continue
                    try:
                        tf_obj = json.loads(tf_raw) if tf_raw else {}
                    except Exception:
                        continue
                    if tf_obj.get("mode") == "offer_detail":
                        continue
                    if tf_obj.get("actor") not in (None, actor_id):
                        continue
                    cached_data = json.loads(payload_json)
                    if not isinstance(cached_data, dict):
                        continue
                    items = _sanitize_cached_items(cached_data.get("items"), limit=safe_limit)
                    if not items:
                        continue
                    missing = sorted({m for it in items for m in (it.get("missing_fields") or [])})
                    return Apify1688Result(
                        status="pending_verification" if history_only else "ok",
                        items=items,
                        total_results=cached_data.get("total_results") or len(items),
                        keyword=clean_kw,
                        actor_id=actor_id,
                        cached=True,
                        collected_at=str(collected_at),
                        error_code="expired" if history_only else ERROR_OK,
                        http_status=200,
                        message="历史报价已过期，仅供参考。" if history_only else f"命中本地 Apify 1688 真实缓存（{len(items)} 条，未消耗额度）。",
                        missing_fields=missing,
                    )
            except Exception:
                pass

        return Apify1688Result(
            status="pending_verification",
            items=[],
            keyword=clean_kw,
            actor_id=actor_id,
            cached=False,
            error_code=ERROR_CACHE_MISS,
            message="暂无该关键词的 1688 真实缓存；未自动发起付费采集，请手动点击「查询 1688 真实货源（消耗额度）」。",
            missing_fields=["1688货源缓存缺失，未自动发起付费采集"],
        )

    def search_items(self, keyword: str, *, max_results: int = 10, cache_only: bool = False) -> Apify1688Result:
        if cache_only:
            return self.lookup_cached_items(keyword, max_results=max_results)
        clean_kw = str(keyword or "").strip()
        if not clean_kw:
            return Apify1688Result(
                status="error",
                error_code=ERROR_INVALID_INPUT,
                message="必须提供非空 1688 搜索关键词。",
            )
        safe_limit = max(1, min(30, int(max_results)))
        try:
            token, actor_id, base_url = self._resolve_credentials()
        except Exception as exc:
            return Apify1688Result(
                status="error",
                keyword=clean_kw,
                error_code=ERROR_CONFIG_INVALID,
                message=f"Apify 配置异常：{exc}",
            )
        if not token:
            return Apify1688Result(
                status="error",
                keyword=clean_kw,
                actor_id=actor_id,
                error_code=ERROR_UNCONFIGURED,
                message="未配置 Apify Token（请先运行 scripts/apify_setup.ps1 -Action configure 或设置 APIFY_API_TOKEN），未填模拟供应商。",
            )

        cache_tf = json.dumps({"actor": actor_id, "limit": safe_limit}, sort_keys=True)
        if self._cache is not None:
            hit = self._cache.get(APIFY_SOURCE, "CN", clean_kw, timeframe=cache_tf)
            if hit is not None:
                cached_data, collected_at = hit
                if isinstance(cached_data, dict):
                    items = _sanitize_cached_items(cached_data.get("items"))
                    missing = sorted({m for it in items for m in (it.get("missing_fields") or [])})
                    return Apify1688Result(
                        status="ok" if items else "pending_verification",
                        items=items,
                        total_results=cached_data.get("total_results"),
                        keyword=clean_kw,
                        actor_id=actor_id,
                        cached=True,
                        collected_at=collected_at,
                        error_code=ERROR_OK if items else ERROR_EMPTY,
                        http_status=200,
                        message="命中本地 Apify 1688 缓存。",
                        missing_fields=missing,
                    )

        raw_items, err = self._run_actor_sync(
            {"keywords": [clean_kw], "maxResults": safe_limit},
            api_token=token,
            actor_id=actor_id,
            base_url=base_url,
        )
        if err is not None:
            return Apify1688Result(
                status=err.status,
                keyword=clean_kw,
                actor_id=actor_id,
                error_code=err.error_code,
                http_status=err.http_status,
                retry_after_seconds=err.retry_after_seconds,
                message=err.message,
            )

        collected_at = _now_iso()
        items = [normalize_apify_1688_item(it, collected_at=collected_at) for it in (raw_items or [])]
        if not items:
            return Apify1688Result(
                status="pending_verification",
                items=[],
                total_results=0,
                keyword=clean_kw,
                actor_id=actor_id,
                collected_at=collected_at,
                error_code=ERROR_EMPTY,
                http_status=200,
                message="Apify 未返回匹配的 1688 货源记录（未填模拟供应商）。",
                missing_fields=["1688货源结果为空"],
            )
        if self._cache is not None:
            self._cache.set(
                APIFY_SOURCE,
                "CN",
                clean_kw,
                {"items": items, "total_results": len(items)},
                collected_at,
                timeframe=cache_tf,
                ttl_seconds=self._cache_ttl,
            )
        missing = sorted({m for it in items for m in (it.get("missing_fields") or [])})
        return Apify1688Result(
            status="ok",
            items=items,
            total_results=len(items),
            keyword=clean_kw,
            actor_id=actor_id,
            cached=False,
            collected_at=collected_at,
            error_code=ERROR_OK,
            http_status=200,
            message=f"已通过 Apify 获取 {len(items)} 条 1688 货源线索（未审核，仅供参考）。",
            missing_fields=missing,
        )

    def get_item_detail(self, item_id: str | int) -> Apify1688Result:
        clean_id = str(item_id or "").strip()
        if not _OFFER_ID_RE.match(clean_id):
            return Apify1688Result(
                status="error",
                error_code=ERROR_INVALID_INPUT,
                message="item_id 须为 6～20 位数字。",
            )
        try:
            token, actor_id, base_url = self._resolve_credentials()
        except Exception as exc:
            return Apify1688Result(
                status="error",
                error_code=ERROR_CONFIG_INVALID,
                message=f"Apify 配置异常：{exc}",
            )
        if not token:
            return Apify1688Result(
                status="error",
                actor_id=actor_id,
                error_code=ERROR_UNCONFIGURED,
                message="未配置 Apify Token（请先运行 scripts/apify_setup.ps1 -Action configure 或设置 APIFY_API_TOKEN）。",
            )
        cache_tf = json.dumps({"actor": actor_id, "mode": "offer_detail"}, sort_keys=True)
        if self._cache is not None:
            hit = self._cache.get(APIFY_SOURCE, "CN", clean_id, timeframe=cache_tf)
            if hit is not None:
                cached_data, collected_at = hit
                if isinstance(cached_data, dict) and cached_data.get("items"):
                    items = cached_data["items"]
                    return Apify1688Result(
                        status="ok",
                        items=items,
                        total_results=1,
                        actor_id=actor_id,
                        cached=True,
                        collected_at=collected_at,
                        http_status=200,
                        message="命中本地 Apify 1688 商品详情缓存。",
                        missing_fields=list(items[0].get("missing_fields") or []),
                    )
        raw_items, err = self._run_actor_sync(
            {"offerIds": [clean_id]},
            api_token=token,
            actor_id=actor_id,
            base_url=base_url,
        )
        if err is not None:
            return err
        collected_at = _now_iso()
        if not raw_items:
            return Apify1688Result(
                status="pending_verification",
                actor_id=actor_id,
                collected_at=collected_at,
                error_code=ERROR_EMPTY,
                http_status=200,
                message="Apify 未返回该 1688 商品详情。",
                missing_fields=["商品详情为空"],
            )
        norm = normalize_apify_1688_item({**raw_items[0], "offerId": raw_items[0].get("offerId") or clean_id}, collected_at=collected_at)
        if self._cache is not None:
            self._cache.set(
                APIFY_SOURCE,
                "CN",
                clean_id,
                {"items": [norm]},
                collected_at,
                timeframe=cache_tf,
                ttl_seconds=self._cache_ttl,
            )
        return Apify1688Result(
            status="ok",
            items=[norm],
            total_results=1,
            actor_id=actor_id,
            cached=False,
            collected_at=collected_at,
            http_status=200,
            message="已通过 Apify 获取 1688 商品详情（未审核线索）。",
            missing_fields=list(norm.get("missing_fields") or []),
        )
