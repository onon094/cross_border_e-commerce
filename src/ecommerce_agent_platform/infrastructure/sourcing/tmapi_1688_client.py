"""TMAPI 1688 货源只读 JSON 客户端与本机 DPAPI 凭据存储。

安全与合规边界：
- 仅使用 Python 标准库（urllib / ssl / json / decimal / ctypes），零第三方依赖；
- 仅允许 HTTPS（默认 https://api.tmapi.top），强制证书与主机名校验，禁止重定向以免泄漏 apikey；
- API Key 通过环境变量 TMAPI_API_KEY 或 Windows 当前用户 DPAPI 加密文件读取，严禁打印、落日志或入 Git；
- 仅提供只读查询（关键词搜索、商品详情），不做下单、付款或任何写操作；
- 缺失价格、MOQ、供应商信息或交期时明确保持 None 并写入 missing_fields，绝不编造默认值或模拟供应商；
- 复用在线选品的 SourceRateLimiter 与 OnlineResearchCache（默认限频 + TTL 缓存 + 429 冷却不重试）。
"""
from __future__ import annotations

import json
import os
import re
import ssl
import time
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

DEFAULT_TMAPI_BASE_URL = "https://api.tmapi.top"
TMAPI_SOURCE = "tmapi_1688"
TMAPI_KEY_ENV = "TMAPI_API_KEY"
TMAPI_BASE_URL_ENV = "TMAPI_BASE_URL"
TMAPI_CRED_PATH_ENV = "TMAPI_CREDENTIAL_PATH"
ERROR_UNCONFIGURED = "tmapi_unconfigured"
ERROR_CONFIG_INVALID = "tmapi_config_invalid"
ERROR_AUTH_FAILED = "tmapi_auth_failed"
ERROR_API_ERROR = "tmapi_api_error"
ERROR_INVALID_INPUT = "invalid_input"

_DEFAULT_TIMEOUT = 15.0
_DEFAULT_MIN_INTERVAL = 1.0
_DEFAULT_CACHE_TTL = 3600
_ALLOWED_LANGUAGES = frozenset({"zh", "en", "ru", "vi", "ja", "ko"})
_ALLOWED_SORTS = frozenset({"default", "sales", "price_up", "price_down"})
_ITEM_ID_RE = re.compile(r"^\d{6,20}$")


class TmapiConfigError(ValueError):
    """TMAPI 配置或凭据异常（消息不含明文密钥）。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def default_tmapi_credential_path() -> Path:
    override = (os.environ.get(TMAPI_CRED_PATH_ENV) or "").strip()
    if override:
        return Path(override)
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return Path(local_app) / "ecommerce_agent_platform" / "tmapi_credentials.dpapi"
    return Path.home() / ".ecommerce_agent_platform" / "tmapi_credentials.dpapi"


def _validate_tmapi_base_url(raw: str | None) -> str:
    text = (raw or DEFAULT_TMAPI_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise TmapiConfigError("TMAPI_BASE_URL 必须为合法 HTTPS 地址（禁止 HTTP 或空主机）")
    if parsed.username or parsed.password:
        raise TmapiConfigError("TMAPI_BASE_URL 禁止包含嵌入凭据")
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


def save_tmapi_credentials(
    api_key: str,
    *,
    base_url: str = DEFAULT_TMAPI_BASE_URL,
    path: Path | str | None = None,
    encrypt_fn: EncryptFn | None = None,
) -> Path:
    """使用 Windows DPAPI 加密保存 TMAPI 凭据（不输出或记录明文）。"""
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise TmapiConfigError("TMAPI apikey 不能为空")
    clean_url = _validate_tmapi_base_url(base_url)
    target = Path(path) if path is not None else default_tmapi_credential_path()
    payload = json.dumps(
        {
            "api_key": clean_key,
            "base_url": clean_url,
            "saved_at": _now_iso(),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    encrypted = (encrypt_fn or _default_encrypt)(payload)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(encrypted)
    return target


def load_tmapi_credentials(
    *,
    path: Path | str | None = None,
    decrypt_fn: DecryptFn | None = None,
) -> tuple[str | None, str, str]:
    """返回 (api_key_or_none, base_url, source)；source 为 env / dpapi_file / missing。"""
    env_url = (os.environ.get(TMAPI_BASE_URL_ENV) or "").strip()
    env_key = (os.environ.get(TMAPI_KEY_ENV) or "").strip()
    if env_key:
        return env_key, _validate_tmapi_base_url(env_url or DEFAULT_TMAPI_BASE_URL), "env"

    target = Path(path) if path is not None else default_tmapi_credential_path()
    if not target.is_file():
        return None, _validate_tmapi_base_url(env_url or DEFAULT_TMAPI_BASE_URL), "missing"
    raw = (decrypt_fn or _default_decrypt)(target.read_bytes())
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise TmapiConfigError("TMAPI 加密凭据文件格式损坏")
    key = str(data.get("api_key") or "").strip()
    if not key:
        raise TmapiConfigError("TMAPI 加密凭据缺少 api_key")
    base_url = _validate_tmapi_base_url(env_url or str(data.get("base_url") or DEFAULT_TMAPI_BASE_URL))
    return key, base_url, "dpapi_file"


def clear_tmapi_credentials(*, path: Path | str | None = None) -> bool:
    target = Path(path) if path is not None else default_tmapi_credential_path()
    if target.is_file():
        target.unlink()
        return True
    return False


def get_tmapi_status(
    *,
    path: Path | str | None = None,
    decrypt_fn: DecryptFn | None = None,
) -> dict[str, Any]:
    """返回脱敏后的 TMAPI 配置状态（严禁返回 apikey 明文或片段）。"""
    target = Path(path) if path is not None else default_tmapi_credential_path()
    try:
        key, base_url, source = load_tmapi_credentials(path=target, decrypt_fn=decrypt_fn)
    except Exception as exc:
        return {
            "configured": False,
            "source": "error",
            "base_url": DEFAULT_TMAPI_BASE_URL,
            "credential_path": str(target),
            "error": str(exc),
        }
    return {
        "configured": bool(key),
        "source": source,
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
    try:
        dec = Decimal(text)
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
    text = str(value).strip()
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    if dec < 0 or dec != int(dec):
        return None
    return int(dec)


def _extract_shop(raw_item: dict[str, Any]) -> dict[str, Any]:
    shop = raw_item.get("shop")
    if not isinstance(shop, dict):
        shop = raw_item.get("shop_info")
    if not isinstance(shop, dict):
        shop = raw_item.get("seller")
    return shop if isinstance(shop, dict) else {}


def _extract_price(raw_item: dict[str, Any]) -> str | None:
    price = _to_decimal_str(raw_item.get("price"))
    if price is not None:
        return price
    price_info = raw_item.get("price_info")
    if isinstance(price_info, dict):
        return _to_decimal_str(price_info.get("price") or price_info.get("price_min"))
    tiers = raw_item.get("tiered_price_info") or raw_item.get("price_tiers")
    if isinstance(tiers, list) and tiers and isinstance(tiers[0], dict):
        return _to_decimal_str(tiers[0].get("price"))
    return None


def normalize_1688_item(raw_item: dict[str, Any], *, collected_at: str) -> dict[str, Any]:
    """将 TMAPI 1688 商品条目映射为供应商线索结构；缺失字段保持 None 并记录缺项。"""
    shop = _extract_shop(raw_item)
    item_id = str(raw_item.get("item_id") or "").strip() or None
    title = str(raw_item.get("title") or "").strip() or None
    shop_name = (
        str(shop.get("shop_name") or shop.get("company_name") or shop.get("login_id") or "").strip()
        or None
    )
    quote = _extract_price(raw_item)
    moq = _to_int(raw_item.get("moq") if "moq" in raw_item else raw_item.get("min_order_qty"))
    sales = _to_int(raw_item.get("sales") if "sales" in raw_item else raw_item.get("sale_count"))
    product_url = str(raw_item.get("product_url") or raw_item.get("detail_url") or "").strip() or (
        f"https://detail.1688.com/offer/{item_id}.html" if item_id else None
    )
    shop_url = str(shop.get("shop_url") or "").strip() or None
    img_url = str(raw_item.get("img") or raw_item.get("img_url") or raw_item.get("main_img") or "").strip() or None
    is_factory = shop.get("is_factory") if isinstance(shop.get("is_factory"), bool) else None
    currency = str(raw_item.get("currency") or "CNY").strip().upper() or "CNY"

    missing: list[str] = []
    if quote is None:
        missing.append("报价缺失")
    if moq is None:
        missing.append("MOQ缺失")
    if shop_name is None:
        missing.append("供应商名称缺失")
    # 1688 搜索接口通常不返回确定采购交期，保持 None 绝不编造
    lead_time_days = _to_int(raw_item.get("lead_time_days"))
    if lead_time_days is None:
        missing.append("交期待向供应商核实")

    return {
        "item_id": item_id,
        "name": shop_name or "待核实供应商",
        "title": title,
        "quote": quote,
        "currency": currency,
        "moq": moq,
        "lead_time_days": lead_time_days,
        "risk": "未审核线索",
        "sales": sales,
        "is_factory": is_factory,
        "member_id": str(shop.get("member_id") or "").strip() or None,
        "product_url": product_url,
        "shop_url": shop_url,
        "img_url": img_url,
        "source": TMAPI_SOURCE,
        "is_mock": False,
        "collected_at": collected_at,
        "missing_fields": missing,
    }


def _extract_items_and_total(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int | None]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return [], None
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return [], None
    items = [item for item in raw_items if isinstance(item, dict)]
    total = _to_int(data.get("total_results") if "total_results" in data else data.get("total_count"))
    return items, total


@dataclass(frozen=True)
class Tmapi1688Result:
    status: str
    items: list[dict[str, Any]] = field(default_factory=list)
    total_results: int | None = None
    page: int = 1
    page_size: int = 10
    keyword: str | None = None
    source: str = TMAPI_SOURCE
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
            "page": self.page,
            "page_size": self.page_size,
            "keyword": self.keyword,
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


class Tmapi1688Client:
    """TMAPI 1688 只读查询客户端（支持依赖注入 opener/cache/rate_limiter 离线测试）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        credential_path: Path | str | None = None,
        decrypt_fn: DecryptFn | None = None,
        opener: Callable[..., Any] | None = None,
        rate_limiter: SourceRateLimiter | None = None,
        cache: OnlineResearchCache | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        min_interval: float = _DEFAULT_MIN_INTERVAL,
        cache_ttl: int = _DEFAULT_CACHE_TTL,
    ) -> None:
        self._explicit_key = api_key
        self._explicit_base_url = base_url
        self._credential_path = credential_path
        self._decrypt_fn = decrypt_fn
        self._opener = opener
        self._rate_limiter = rate_limiter if rate_limiter is not None else get_default_rate_limiter()
        self._cache = cache if cache is not None else get_default_cache()
        self._timeout = float(timeout)
        self._min_interval = float(min_interval)
        self._cache_ttl = int(cache_ttl)

    def _resolve_credentials(self) -> tuple[str | None, str]:
        if self._explicit_key is not None:
            clean = self._explicit_key.strip() or None
            return clean, _validate_tmapi_base_url(self._explicit_base_url or DEFAULT_TMAPI_BASE_URL)
        key, loaded_url, _src = load_tmapi_credentials(
            path=self._credential_path,
            decrypt_fn=self._decrypt_fn,
        )
        return key, _validate_tmapi_base_url(self._explicit_base_url or loaded_url)

    def _open_url(self, request: urllib.request.Request, timeout: float):
        if self._opener is not None:
            return self._opener(request, timeout=timeout)
        ctx = ssl.create_default_context()
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx),
            _NoRedirectHandler(),
        )
        return opener.open(request, timeout=timeout)

    def _get_json(
        self,
        path: str,
        params: dict[str, str],
        *,
        api_key: str,
        base_url: str,
    ) -> tuple[dict[str, Any] | None, Tmapi1688Result | None]:
        remaining = self._rate_limiter.check_cooldown(TMAPI_SOURCE)
        if remaining is not None:
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_COOLDOWN,
                retry_after_seconds=remaining,
                message=f"TMAPI 1688 冷却中（剩余约 {remaining}s），已跳过请求。",
            )
        self._rate_limiter.wait_turn(TMAPI_SOURCE)

        query = urllib.parse.urlencode(params)
        url = f"{base_url}{path}?{query}"
        req = urllib.request.Request(
            url,
            headers={
                "apikey": api_key,
                "Accept": "application/json",
                "User-Agent": "ecommerce-agent-platform/1.0",
            },
            method="GET",
        )
        try:
            with self._open_url(req, self._timeout) as resp:
                http_status = int(getattr(resp, "status", 200))
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            if code in (301, 302, 303, 307, 308):
                return None, Tmapi1688Result(
                    status="error",
                    error_code=ERROR_HTTP,
                    http_status=code,
                    message=f"TMAPI 返回重定向 HTTP {code}，为防止 apikey 泄漏已阻止跟随。",
                )
            if code in (401, 403):
                return None, Tmapi1688Result(
                    status="error",
                    error_code=ERROR_AUTH_FAILED,
                    http_status=code,
                    message=f"TMAPI 鉴权失败（HTTP {code}），请核查 apikey 是否有效或有对应接口权限。",
                )
            if code == 429:
                retry_after = parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                cooldown_s = float(retry_after or 60)
                self._rate_limiter.set_cooldown(TMAPI_SOURCE, cooldown_s, "HTTP 429 限流")
                return None, Tmapi1688Result(
                    status="error",
                    error_code=ERROR_RATE_LIMITED,
                    http_status=429,
                    retry_after_seconds=retry_after,
                    message=f"TMAPI HTTP 429 限流，已停止请求并进入冷却（{int(cooldown_s)}s）。",
                )
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_HTTP,
                http_status=code,
                message=f"TMAPI 请求失败（HTTP {code}），未填模拟供应商数据。",
            )
        except TimeoutError:
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_TIMEOUT,
                message="TMAPI 请求超时，未填模拟供应商数据。",
            )
        except Exception as exc:
            msg = _redact_secret(str(exc), api_key)
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_NETWORK,
                message=f"TMAPI 网络异常：{type(exc).__name__} ({msg[:120]})",
            )

        if http_status in (301, 302, 303, 307, 308):
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_HTTP,
                http_status=http_status,
                message=f"TMAPI 返回重定向 HTTP {http_status}，已阻止跟随。",
            )
        try:
            payload = json.loads(raw_bytes.decode("utf-8"), parse_float=Decimal)
        except Exception:
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_PARSE,
                http_status=http_status,
                message="TMAPI 返回内容不是合法 JSON，未填模拟供应商数据。",
            )
        if not isinstance(payload, dict):
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_PARSE,
                http_status=http_status,
                message="TMAPI 返回 JSON 顶层不是对象。",
            )
        biz_code = payload.get("code")
        if biz_code not in (0, 200, "0", "200", None):
            biz_msg = _redact_secret(str(payload.get("msg") or payload.get("message") or ""), api_key)
            if str(biz_code) in ("401", "403"):
                return None, Tmapi1688Result(
                    status="error",
                    error_code=ERROR_AUTH_FAILED,
                    http_status=http_status,
                    message=f"TMAPI 业务鉴权失败（code={biz_code}）：{biz_msg[:120]}",
                )
            if str(biz_code) == "429":
                self._rate_limiter.set_cooldown(TMAPI_SOURCE, 60.0, "业务码 429 限流")
                return None, Tmapi1688Result(
                    status="error",
                    error_code=ERROR_RATE_LIMITED,
                    http_status=http_status,
                    retry_after_seconds=60,
                    message=f"TMAPI 限流（code=429）：{biz_msg[:120]}",
                )
            return None, Tmapi1688Result(
                status="error",
                error_code=ERROR_API_ERROR,
                http_status=http_status,
                message=f"TMAPI 返回错误（code={biz_code}）：{biz_msg[:120]}",
            )
        return payload, None

    def search_items(
        self,
        keyword: str,
        *,
        page: int = 1,
        page_size: int = 10,
        language: str = "zh",
        sort: str = "default",
        price_start: str | None = None,
        price_end: str | None = None,
        support_dropshipping: bool | None = None,
    ) -> Tmapi1688Result:
        clean_kw = str(keyword or "").strip()
        if not clean_kw:
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_INVALID_INPUT,
                message="必须提供非空 1688 搜索关键词。",
            )
        safe_page = max(1, int(page))
        safe_size = max(1, min(20, int(page_size)))
        lang = str(language or "zh").strip().lower()
        if lang not in _ALLOWED_LANGUAGES:
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_INVALID_INPUT,
                keyword=clean_kw,
                message=f"language 不支持：{lang!r}",
            )
        safe_sort = str(sort or "default").strip().lower()
        if safe_sort not in _ALLOWED_SORTS:
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_INVALID_INPUT,
                keyword=clean_kw,
                message=f"sort 不支持：{safe_sort!r}",
            )

        try:
            api_key, base_url = self._resolve_credentials()
        except Exception as exc:
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_CONFIG_INVALID,
                keyword=clean_kw,
                message=f"TMAPI 配置异常：{exc}",
            )
        if not api_key:
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_UNCONFIGURED,
                keyword=clean_kw,
                message="未配置 TMAPI apikey（请先运行 scripts/tmapi_setup.ps1 -Action configure 或设置 TMAPI_API_KEY），未填模拟供应商。",
            )

        params: dict[str, str] = {
            "keyword": clean_kw,
            "page": str(safe_page),
            "page_size": str(safe_size),
            "language": lang,
            "sort": safe_sort,
        }
        if price_start is not None and str(price_start).strip():
            dec = _to_decimal_str(price_start)
            if dec is None:
                return Tmapi1688Result(status="error", error_code=ERROR_INVALID_INPUT, keyword=clean_kw, message="price_start 须为非负十进制金额")
            params["price_start"] = dec
        if price_end is not None and str(price_end).strip():
            dec = _to_decimal_str(price_end)
            if dec is None:
                return Tmapi1688Result(status="error", error_code=ERROR_INVALID_INPUT, keyword=clean_kw, message="price_end 须为非负十进制金额")
            params["price_end"] = dec
        if isinstance(support_dropshipping, bool):
            params["support_dropshipping"] = "true" if support_dropshipping else "false"

        cache_tf = json.dumps(
            {
                "p": safe_page,
                "ps": safe_size,
                "l": lang,
                "s": safe_sort,
                "p0": params.get("price_start"),
                "p1": params.get("price_end"),
                "ds": params.get("support_dropshipping"),
            },
            sort_keys=True,
        )
        if self._cache is not None:
            hit = self._cache.get(TMAPI_SOURCE, "CN", clean_kw, timeframe=cache_tf)
            if hit is not None:
                cached_data, collected_at = hit
                if isinstance(cached_data, dict):
                    items = cached_data.get("items") or []
                    missing = sorted({m for it in items for m in (it.get("missing_fields") or [])})
                    return Tmapi1688Result(
                        status="ok" if items else "pending_verification",
                        items=items,
                        total_results=cached_data.get("total_results"),
                        page=safe_page,
                        page_size=safe_size,
                        keyword=clean_kw,
                        cached=True,
                        collected_at=collected_at,
                        error_code=ERROR_OK if items else ERROR_EMPTY,
                        http_status=200,
                        message="命中本地 TMAPI 1688 缓存。",
                        missing_fields=missing,
                    )

        payload, err = self._get_json(
            "/1688/global/search/items",
            params,
            api_key=api_key,
            base_url=base_url,
        )
        if err is not None:
            return Tmapi1688Result(
                status=err.status,
                page=safe_page,
                page_size=safe_size,
                keyword=clean_kw,
                error_code=err.error_code,
                http_status=err.http_status,
                retry_after_seconds=err.retry_after_seconds,
                message=err.message,
            )

        collected_at = _now_iso()
        raw_items, total = _extract_items_and_total(payload or {})
        items = [normalize_1688_item(it, collected_at=collected_at) for it in raw_items]
        if not items:
            return Tmapi1688Result(
                status="pending_verification",
                items=[],
                total_results=total,
                page=safe_page,
                page_size=safe_size,
                keyword=clean_kw,
                collected_at=collected_at,
                error_code=ERROR_EMPTY,
                http_status=200,
                message="TMAPI 未返回匹配的 1688 货源记录（未填模拟供应商）。",
                missing_fields=["1688货源结果为空"],
            )
        if self._cache is not None:
            self._cache.set(
                TMAPI_SOURCE,
                "CN",
                clean_kw,
                {"items": items, "total_results": total},
                collected_at,
                timeframe=cache_tf,
                ttl_seconds=self._cache_ttl,
            )
        missing = sorted({m for it in items for m in (it.get("missing_fields") or [])})
        return Tmapi1688Result(
            status="ok",
            items=items,
            total_results=total,
            page=safe_page,
            page_size=safe_size,
            keyword=clean_kw,
            cached=False,
            collected_at=collected_at,
            error_code=ERROR_OK,
            http_status=200,
            message=f"已获取 {len(items)} 条 1688 货源线索（未审核，仅供参考）。",
            missing_fields=missing,
        )

    def get_item_detail(self, item_id: str | int) -> Tmapi1688Result:
        clean_id = str(item_id or "").strip()
        if not _ITEM_ID_RE.match(clean_id):
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_INVALID_INPUT,
                message="item_id 须为 6～20 位数字。",
            )
        try:
            api_key, base_url = self._resolve_credentials()
        except Exception as exc:
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_CONFIG_INVALID,
                message=f"TMAPI 配置异常：{exc}",
            )
        if not api_key:
            return Tmapi1688Result(
                status="error",
                error_code=ERROR_UNCONFIGURED,
                message="未配置 TMAPI apikey（请先运行 scripts/tmapi_setup.ps1 -Action configure 或设置 TMAPI_API_KEY）。",
            )
        cache_tf = "detail"
        if self._cache is not None:
            hit = self._cache.get(TMAPI_SOURCE, "CN", clean_id, timeframe=cache_tf)
            if hit is not None:
                cached_data, collected_at = hit
                if isinstance(cached_data, dict) and cached_data.get("items"):
                    items = cached_data["items"]
                    return Tmapi1688Result(
                        status="ok",
                        items=items,
                        total_results=1,
                        cached=True,
                        collected_at=collected_at,
                        http_status=200,
                        message="命中本地 TMAPI 1688 商品详情缓存。",
                        missing_fields=list(items[0].get("missing_fields") or []),
                    )
        payload, err = self._get_json(
            "/1688/item_detail",
            {"item_id": clean_id},
            api_key=api_key,
            base_url=base_url,
        )
        if err is not None:
            return err
        collected_at = _now_iso()
        data = (payload or {}).get("data")
        if not isinstance(data, dict) or not data:
            return Tmapi1688Result(
                status="pending_verification",
                collected_at=collected_at,
                error_code=ERROR_EMPTY,
                http_status=200,
                message="TMAPI 未返回该 1688 商品详情。",
                missing_fields=["商品详情为空"],
            )
        norm = normalize_1688_item({**data, "item_id": data.get("item_id") or clean_id}, collected_at=collected_at)
        if self._cache is not None:
            self._cache.set(
                TMAPI_SOURCE,
                "CN",
                clean_id,
                {"items": [norm]},
                collected_at,
                timeframe=cache_tf,
                ttl_seconds=self._cache_ttl,
            )
        return Tmapi1688Result(
            status="ok",
            items=[norm],
            total_results=1,
            cached=False,
            collected_at=collected_at,
            http_status=200,
            message="已获取 1688 商品详情（未审核线索）。",
            missing_fields=list(norm.get("missing_fields") or []),
        )
