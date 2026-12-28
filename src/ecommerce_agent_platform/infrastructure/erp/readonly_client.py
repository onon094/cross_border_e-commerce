"""ERP 通用只读客户端（三期 erp_data｜复用 03-H-R1 认证，供全模块共享）。

安全与契约边界：
- 仅允许对明确白名单内的 GET 只读路径发起请求；禁止任何 POST/PUT/PATCH/DELETE 及采购写入接口
  （认证 POST /api/auth-server/oauth/access-token 仅委托既有 ErpAuthClient 执行）；
- 强制 HTTPS、证书与主机名验证（可选 ERP_CA_BUNDLE）、超时、禁重定向、响应大小上限；
- 所有网络/TLS/HTTP 协议异常均使用 from None 转为脱敏消息，绝不泄露凭据、令牌或原始响应；
- JSON 小数直接解析为 Decimal，拒绝 NaN / Infinity 常量，金额对外交换使用十进制字符串；
- sales-orders（实测约 115 万条）强制携带至少一个收窄筛选条件并限制单次读取条数；
- 分页未完整读取时显式标记 completeness="partial"，绝不冒充完整数据。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    DEFAULT_TIMEOUT_SECONDS,
    ErpAccessToken,
    ErpAuthClient,
    ErpAuthConfig,
    ErpAuthConfigError,
    ErpAuthError,
    ErpAuthNetworkError,
    HttpSender,
    _build_https_opener,
    _build_ssl_context,
    _classify_tls_error as _auth_classify_tls_error,
    _normalize_cert_sha256,
    _validate_base_url,
    _validate_timeout,
)
from ecommerce_agent_platform.infrastructure.erp.credential_store import (
    compute_account_scope_id,
)

MAX_READ_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_PAGE_SIZE = 100
DEFAULT_MAX_PAGES = 10
HARD_MAX_PAGES = 10
HARD_PAGE_SIZE = 500
DEFAULT_MAX_RECORDS = 1000
HARD_MAX_RECORDS = 5000
DEFAULT_SALES_ORDERS_MAX_RECORDS = 500
HARD_SALES_ORDERS_MAX_RECORDS = 5000
DEFAULT_HIGH_VOLUME_MAX_RECORDS = 500
HARD_HIGH_VOLUME_MAX_RECORDS = 5000
HIGH_VOLUME_DATASETS = frozenset({
    "exchange_rates_history",
    "accounts_receivable",
    "ad_traffic",
    "sales_returns",
})

_ENDPOINT_QUERY_ALLOWLISTS = {
    "sales_report": frozenset({"date_from", "date_to", "store_name"}),
    "ad_report": frozenset({"date_from", "date_to", "store_name"}),
    "exchange_rates": frozenset(),
    "exchange_rates_history": frozenset({"start_date", "end_date", "limit", "offset"}),
    "ad_traffic": frozenset({"sku_key", "start_date", "end_date", "limit", "offset"}),
    "sales_orders": frozenset({"sku_key", "sku", "store_id", "store_name", "start_date", "end_date", "date_from", "date_to", "order_id", "order_sn", "q", "limit", "offset"}),
    "accounts_receivable": frozenset({"store_id", "store_name", "start_date", "end_date", "date_from", "date_to", "order_id", "order_sn", "limit", "offset"}),
    "sales_returns": frozenset({"store_id", "store_name", "sku_key", "sku", "start_date", "end_date", "date_from", "date_to", "order_id", "order_sn", "limit", "offset"}),
    "commercial_invoices": frozenset({"store_id", "store_name", "start_date", "end_date", "date_from", "date_to", "order_id", "order_sn", "limit", "offset"}),
    "accounts_payable": frozenset({"store_id", "store_name", "start_date", "end_date", "date_from", "date_to", "order_id", "order_sn", "limit", "offset"}),
}

_SALES_ORDERS_NARROW_KEYS = frozenset(
    {
        "sku",
        "q",
        "ids",
        "store_id",
        "store_name",
        "date_from",
        "date_to",
        "order_sn",
        "platform_order_sn",
    }
)


@dataclass(frozen=True)
class ErpEndpointSpec:
    """单个只读 ERP 接口白名单定义。"""

    dataset: str
    path: str
    paginated: bool
    requires_auth: bool
    tested_in_xlsx: bool
    owner: str


# 基于《ERP接口测试记录.xlsx》及三期任务书的 25 个只读 GET 端点（不含认证 POST）。
ERP_READ_ENDPOINTS: dict[str, ErpEndpointSpec] = {
    # Antigravity · 优先
    "health": ErpEndpointSpec("health", "/api/health", False, False, True, "erp_data"),
    "me": ErpEndpointSpec("me", "/api/v1/me", False, True, True, "erp_data"),
    "products": ErpEndpointSpec("products", "/api/v1/products", True, True, True, "erp_data"),
    "inventory": ErpEndpointSpec("inventory", "/api/v1/inventory", True, True, True, "erp_data"),
    "stock_balances": ErpEndpointSpec("stock_balances", "/api/v1/stock/balances", True, True, True, "erp_data"),
    "stock_transfers": ErpEndpointSpec("stock_transfers", "/api/v1/stock/transfers", True, True, True, "erp_data"),
    "shipments": ErpEndpointSpec("shipments", "/api/v1/shipments", True, True, True, "erp_data"),
    "suppliers": ErpEndpointSpec("suppliers", "/api/v1/suppliers", True, True, True, "erp_data"),
    "supplier_quotes": ErpEndpointSpec("supplier_quotes", "/api/v1/supplier-quotes", True, True, True, "erp_data"),
    "sales_orders": ErpEndpointSpec("sales_orders", "/api/v1/sales-orders", True, True, True, "erp_data"),
    # Antigravity · 后续
    "replenishment": ErpEndpointSpec("replenishment", "/api/v1/replenishment", True, True, True, "erp_data"),
    "purchase_orders": ErpEndpointSpec("purchase_orders", "/api/v1/purchase-orders", True, True, True, "erp_data"),
    "approvals": ErpEndpointSpec("approvals", "/api/v1/approvals", True, True, True, "erp_data"),
    "audit_logs": ErpEndpointSpec("audit_logs", "/api/v1/audit-logs", True, True, True, "erp_data"),
    "inventory_aging": ErpEndpointSpec("inventory_aging", "/api/v1/inventory-aging", True, True, False, "erp_data"),
    "dashboard": ErpEndpointSpec("dashboard", "/api/v1/dashboard", False, True, True, "erp_data"),
    # SWE 财务 / 广告 / 退货（共用本只读客户端）
    "sales_report": ErpEndpointSpec("sales_report", "/api/v1/sales-report", False, True, True, "module_data"),
    "exchange_rates": ErpEndpointSpec("exchange_rates", "/api/v1/exchange-rates", True, True, False, "module_data"),
    "exchange_rates_history": ErpEndpointSpec("exchange_rates_history", "/api/v1/exchange-rates/history", True, True, False, "module_data"),
    "commercial_invoices": ErpEndpointSpec("commercial_invoices", "/api/v1/commercial-invoices", True, True, False, "module_data"),
    "accounts_receivable": ErpEndpointSpec("accounts_receivable", "/api/v1/accounts-receivable", True, True, False, "module_data"),
    "accounts_payable": ErpEndpointSpec("accounts_payable", "/api/v1/accounts-payable", True, True, False, "module_data"),
    "ad_traffic": ErpEndpointSpec("ad_traffic", "/api/v1/ad-traffic", True, True, False, "module_data"),
    "ad_report": ErpEndpointSpec("ad_report", "/api/v1/ad-report", False, True, False, "module_data"),
    "sales_returns": ErpEndpointSpec("sales_returns", "/api/v1/sales-returns", True, True, False, "module_data"),
}

_ENDPOINTS_BY_PATH: dict[str, ErpEndpointSpec] = {
    spec.path: spec for spec in ERP_READ_ENDPOINTS.values()
}


class ErpReadOnlyError(RuntimeError):
    """通用只读 ERP 客户端异常基类（消息严格脱敏）。"""

    reason_code: str = "erp_error"

    def __init__(self, message: str = "", *, detail_code: str | None = None) -> None:
        self.error_detail_code = detail_code or self.reason_code
        super().__init__(message)


class ErpReadOnlyForbiddenError(ErpReadOnlyError):
    """尝试访问非白名单路径或写接口。"""

    reason_code = "erp_forbidden_path"


class ErpReadOnlyConfigError(ErpReadOnlyError):
    """配置缺失、CA 证书无效或筛选/分页参数非法。"""

    reason_code = "erp_config_error"


class ErpReadOnlyAuthError(ErpReadOnlyError):
    """认证失败或权限不足（401 / 403）。"""

    reason_code = "erp_auth_error"


class ErpReadOnlyNetworkError(ErpReadOnlyError):
    """TLS 校验失败、超时、重定向拦截、HTTP 协议异常或网络连接失败。"""

    reason_code = "erp_network_error"


class ErpReadOnlyResponseError(ErpReadOnlyError):
    """非 200 HTTP 状态、响应超限、非法 JSON 或响应结构非法。"""

    reason_code = "erp_response_error"


@dataclass(frozen=True)
class ErpPaginatedResponse:
    """分页读取结果（显式区分 complete / partial / missing 与来源时间）。"""

    dataset: str
    path: str
    items: tuple[dict[str, Any], ...]
    total: int | None
    limit: int
    start_offset: int
    pages_fetched: int
    completeness: str  # complete / partial / missing
    updated_at: str | None
    message: str | None = None


class _ReadOnlyNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止跟随任何 HTTP 重定向，防止 Bearer 令牌转发泄露。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ErpReadOnlyNetworkError(f"ERP 只读请求收到重定向（HTTP {code}），已禁止跟随") from None


def _classify_tls_error(exc: ssl.SSLError) -> tuple[str, str]:
    """复用认证层的脱敏 TLS 分类，确保认证与读取分类口径一致。"""
    return _auth_classify_tls_error(exc, scope="ERP 只读请求")


def _default_send(
    request: urllib.request.Request,
    *,
    timeout: float,
    ssl_context: ssl.SSLContext,
    pinned_cert_sha256: str | None = None,
) -> tuple[int, bytes]:
    opener = _build_https_opener(
        ssl_context,
        _ReadOnlyNoRedirectHandler(),
        pinned_cert_sha256=pinned_cert_sha256,
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            if 300 <= status < 400:
                raise ErpReadOnlyNetworkError(
                    f"ERP 只读请求收到重定向（HTTP {status}），已禁止跟随"
                ) from None
            raw = response.read(MAX_READ_RESPONSE_BYTES + 1)
            if len(raw) > MAX_READ_RESPONSE_BYTES:
                raise ErpReadOnlyResponseError("ERP 只读响应体超过允许大小上限") from None
            return int(status), raw
    except ErpReadOnlyError:
        raise
    except urllib.error.HTTPError as exc:
        code = exc.code
        if 300 <= code < 400:
            raise ErpReadOnlyNetworkError(
                f"ERP 只读请求收到重定向（HTTP {code}），已禁止跟随"
            ) from None
        if code == 401:
            raise ErpReadOnlyAuthError(
                "ERP 只读请求认证失败：HTTP 401",
                detail_code="erp_auth_failed",
            ) from None
        if code == 403:
            raise ErpReadOnlyAuthError(
                "ERP 只读请求权限不足：HTTP 403",
                detail_code="erp_permission_denied",
            ) from None
        if code == 429:
            raise ErpReadOnlyResponseError(
                "ERP 只读请求触发限流：HTTP 429（已停止拉取，不自动重试）",
                detail_code="erp_rate_limited",
            ) from None
        raise ErpReadOnlyResponseError(f"ERP 只读请求失败：HTTP {code}") from None
    except (ssl.SSLCertVerificationError, ssl.SSLError) as exc:
        detail_code, msg = _classify_tls_error(exc)
        raise ErpReadOnlyNetworkError(msg, detail_code=detail_code) from None
    except (TimeoutError, socket.timeout):
        raise ErpReadOnlyNetworkError("ERP 只读请求超时", detail_code="erp_timeout") from None
    except http.client.HTTPException:
        raise ErpReadOnlyNetworkError("ERP 只读请求 HTTP 协议响应异常") from None
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (ssl.SSLCertVerificationError, ssl.SSLError)):
            detail_code, msg = _classify_tls_error(reason)
            raise ErpReadOnlyNetworkError(msg, detail_code=detail_code) from None
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ErpReadOnlyNetworkError("ERP 只读请求超时", detail_code="erp_timeout") from None
        raise ErpReadOnlyNetworkError("ERP 只读请求网络连接失败") from None


def _reject_json_constant(constant: str) -> Any:
    raise ErpReadOnlyResponseError("ERP 响应包含非法 JSON 数值常量") from None


def _serialize_json_safe(value: Any) -> Any:
    """将 Decimal 转为十进制字符串，禁止出现 float（NaN/Infinity 已在解析层拦截）。"""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {str(k): _serialize_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_json_safe(v) for v in value]
    return value


def _normalize_iso_timestamp(raw: Any) -> str | None:
    """仅接受合法 ISO 8601 时间字符串；无时区信息时按缺失时区保留或拒绝猜测。"""
    if type(raw) is not str or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # 不擅自猜本地时区；返回 None 并保留原始字段在数据行内供核实。
        return None
    return dt.isoformat()


def _extract_latest_updated_at(payload: Mapping[str, Any], items: list[dict[str, Any]]) -> str | None:
    for key in ("generated_at", "updated_at"):
        ts = _normalize_iso_timestamp(payload.get(key))
        if ts is not None:
            return ts
    candidates: list[tuple[datetime, str]] = []
    for item in items:
        for key in ("updated_at", "generated_at", "decided_at", "created_at"):
            raw = item.get(key)
            ts = _normalize_iso_timestamp(raw)
            if ts is not None:
                candidates.append((datetime.fromisoformat(ts), ts))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _resolve_endpoint(dataset_or_path: str) -> ErpEndpointSpec:
    if type(dataset_or_path) is not str or not dataset_or_path.strip():
        raise ErpReadOnlyForbiddenError("ERP dataset 或路径不能为空")
    raw = dataset_or_path.strip()
    # 拒绝包含查询参数、片段或目录穿越的路径
    if "?" in raw or "#" in raw or ".." in raw or "://" in raw:
        raise ErpReadOnlyForbiddenError(f"禁止非规范 ERP 路径：{raw!r}")
    if raw in _ENDPOINTS_BY_PATH:
        return _ENDPOINTS_BY_PATH[raw]
    normalized_key = raw.lstrip("/").replace("-", "_").replace("/", "_")
    if raw in ERP_READ_ENDPOINTS:
        return ERP_READ_ENDPOINTS[raw]
    if normalized_key in ERP_READ_ENDPOINTS:
        return ERP_READ_ENDPOINTS[normalized_key]
    raise ErpReadOnlyForbiddenError(
        f"禁止访问非只读白名单 ERP 接口：{raw!r}（仅允许 25 个只读 GET 路径，禁止写入/下单接口）"
    )


def _translate_filters_to_erp_params(
    spec: ErpEndpointSpec,
    filters: Mapping[str, Any] | None,
) -> dict[str, str]:
    """将统一契约 filters 映射为老师 ERP 查询参数（保留大小写和前导零）。"""
    if not filters:
        return {}
    params: dict[str, str] = {}
    allowed = _ENDPOINT_QUERY_ALLOWLISTS.get(spec.dataset)
    for key, value in filters.items():
        if value is None:
            continue
        if allowed is not None and key not in allowed:
            continue
        if key in ("limit", "offset") and not spec.paginated:
            continue
        if key in ("sku_key", "sku"):
            text = str(value)
            if text:
                params["sku"] = text
                if spec.dataset in ("products", "inventory", "suppliers", "replenishment"):
                    params.setdefault("match", "exact")
        elif key in ("store_id", "store_name"):
            text = str(value)
            if text:
                if spec.dataset == "inventory":
                    # 实测教学 ERP inventory 的 store_id 仅接受整数 ID；店名须走 store_name（传店名到 store_id 返回 0 条）
                    target_key = "store_id" if (key == "store_id" and text.isdigit()) else "store_name"
                else:
                    target_key = "store_name"
                params[target_key] = text
        elif key == "warehouse_id":
            text = str(value)
            if text:
                # 实测教学 ERP inventory 数字仓库 ID 须走 wid（传 '322' 到 warehouse_name 返回 0 条）
                target_key = "wid" if (spec.dataset == "inventory" and text.isdigit()) else "warehouse_name"
                params[target_key] = text
        elif key in ("start_date", "date_from"):
            params["date_from"] = str(value)
        elif key in ("end_date", "date_to"):
            params["date_to"] = str(value)
        elif key in ("order_id", "order_sn"):
            text = str(value).strip()
            if text:
                params["order_sn"] = text
        elif key in ("limit", "offset"):
            if type(value) is not int or value < 0:
                raise ErpReadOnlyConfigError(f"分页参数 {key} 必须为非负整数（实际：{value!r}）")
            params[key] = str(value)
        else:
            params[str(key)] = str(value)
    return params


def _has_narrow_date_window(params: Mapping[str, str], *, max_days: int = 31) -> bool:
    start_raw = params.get("date_from")
    end_raw = params.get("date_to")
    if not start_raw or not end_raw:
        return False
    try:
        start = date.fromisoformat(str(start_raw)[:10])
        end = date.fromisoformat(str(end_raw)[:10])
    except ValueError:
        return False
    return start <= end and (end - start).days <= max_days


def _require_high_volume_scope(dataset: str, params: Mapping[str, str]) -> None:
    if dataset == "exchange_rates_history" and not _has_narrow_date_window(params):
        raise ErpReadOnlyConfigError(
            "exchange_rates_history 数据量约 115 万条，必须限定有效的 date_from/date_to 且跨度不超过 31 天"
        )
    if dataset == "accounts_receivable":
        has_order = bool(str(params.get("order_sn") or "").strip())
        has_store_and_window = bool(str(params.get("store_name") or "").strip()) and _has_narrow_date_window(params)
        if not has_order and not has_store_and_window:
            raise ErpReadOnlyConfigError(
                "accounts_receivable 数据量约 115 万条，必须按 order_sn 精确查询，或同时提供 store_id 与不超过 31 天的日期范围"
            )
    if dataset == "ad_traffic" and not _has_narrow_date_window(params):
        raise ErpReadOnlyConfigError(
            "ad_traffic 数据量较大，必须提供有效的 date_from/date_to 且跨度不超过 31 天；不支持 store_name 筛选"
        )
    if dataset == "sales_returns":
        has_order = bool(str(params.get("order_sn") or "").strip())
        has_store = bool(str(params.get("store_name") or "").strip())
        has_sku = bool(str(params.get("sku") or "").strip())
        if not has_order and not ((has_store or has_sku) and _has_narrow_date_window(params)):
            raise ErpReadOnlyConfigError(
                "sales_returns 数据量较大，必须按 order_sn 精确查询，或提供店铺/SKU 与不超过 31 天的日期范围"
            )


def _require_sales_orders_scope(params: Mapping[str, str]) -> None:
    has_order = bool(str(params.get("order_sn") or "").strip())
    has_selector = bool(str(params.get("store_name") or "").strip() or str(params.get("sku") or "").strip())
    if not has_order and not (has_selector and _has_narrow_date_window(params)):
        raise ErpReadOnlyConfigError(
            "sales_orders 数据量约 115 万条，必须按 order_sn 精确查询，或提供店铺/SKU 与不超过 31 天的有效日期范围"
        )


def _filter_sales_orders_by_sku(
    rows: list[dict[str, Any]], sku: str
) -> tuple[list[dict[str, Any]], bool]:
    """对订单 SKU 再做本地精确过滤，避免 ERP 忽略 sku 查询参数时混入别的订单。"""
    target = str(sku).strip()
    filtered: list[dict[str, Any]] = []
    uncertain = False
    sku_keys = ("sku", "sku_key", "seller_sku", "merchant_sku")

    for row in rows:
        if not isinstance(row, dict):
            uncertain = True
            continue
        top_values = [str(row[key]).strip() for key in sku_keys if row.get(key) not in (None, "")]
        line_key = next((key for key in ("item_list", "items") if key in row), None)
        line_items = row.get(line_key) if line_key is not None else None

        if line_key is not None:
            if not isinstance(line_items, list):
                uncertain = True
                continue
            matching_items: list[dict[str, Any]] = []
            has_unidentified_item = False
            for item in line_items:
                if not isinstance(item, dict):
                    has_unidentified_item = True
                    continue
                item_values = [str(item[key]).strip() for key in sku_keys if item.get(key) not in (None, "")]
                if not item_values:
                    has_unidentified_item = True
                elif target in item_values:
                    matching_items.append(item)
            if matching_items:
                copied = dict(row)
                copied[line_key] = matching_items
                filtered.append(copied)
                if has_unidentified_item:
                    uncertain = True
            elif target in top_values and not line_items:
                filtered.append(dict(row))
            elif has_unidentified_item or target in top_values:
                uncertain = True
            continue

        if target in top_values:
            filtered.append(dict(row))
        else:
            uncertain = True

    return filtered, uncertain


class ErpReadOnlyClient:
    """通用只读教学 ERP 客户端（复用 ErpAuthClient，严格 GET 白名单）。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        auth_config: ErpAuthConfig | None = None,
        auth_client: ErpAuthClient | None = None,
        access_token: str | None = None,
        ca_bundle: str | None = None,
        pinned_cert_sha256: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        http_sender: HttpSender | None = None,
        min_request_interval_s: float = 0.0,
        clock: Callable[[], float] | None = None,
        tenant_id: str | None = None,
        account_id: str | None = None,
    ) -> None:
        if auth_config is not None and not isinstance(auth_config, ErpAuthConfig):
            raise ErpReadOnlyConfigError("auth_config 必须为 ErpAuthConfig 实例")
        if auth_client is not None and not isinstance(auth_client, ErpAuthClient):
            raise ErpReadOnlyConfigError("auth_client 必须为 ErpAuthClient 实例")

        resolved_url = base_url if base_url is not None else (auth_config.base_url if auth_config else None)
        if resolved_url is None:
            raise ErpReadOnlyConfigError("必须提供 base_url 或 auth_config")

        resolved_ca = ca_bundle if ca_bundle is not None else (auth_config.ca_bundle if auth_config else None)
        resolved_pin_raw = (
            pinned_cert_sha256
            if pinned_cert_sha256 is not None
            else (auth_config.pinned_cert_sha256 if auth_config else None)
        )
        resolved_timeout = auth_config.timeout_seconds if auth_config is not None else timeout_seconds

        try:
            self._base_url = _validate_base_url(resolved_url)
            self._timeout_seconds = _validate_timeout(resolved_timeout)
            self._ca_bundle = resolved_ca
            self._pinned_cert_sha256 = _normalize_cert_sha256(resolved_pin_raw)
            if self._ca_bundle is not None:
                _build_ssl_context(self._ca_bundle)
        except ErpAuthConfigError as exc:
            raise ErpReadOnlyConfigError(str(exc)) from None

        if access_token is not None and (type(access_token) is not str or not access_token.strip()):
            raise ErpReadOnlyConfigError("access_token 必须为非空白字符串或 None")

        if http_sender is not None:
            self._http_sender: HttpSender = http_sender
        elif self._pinned_cert_sha256 is not None:
            pin = self._pinned_cert_sha256

            def _pinned_send(
                request: urllib.request.Request,
                *,
                timeout: float,
                ssl_context: ssl.SSLContext,
            ) -> tuple[int, bytes]:
                return _default_send(
                    request,
                    timeout=timeout,
                    ssl_context=ssl_context,
                    pinned_cert_sha256=pin,
                )

            self._http_sender = _pinned_send
        else:
            self._http_sender = _default_send
        self._auth_client: ErpAuthClient | None = (
            auth_client
            if auth_client is not None
            else (ErpAuthClient(auth_config, http_sender=self._http_sender) if auth_config is not None else None)
        )
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        self._min_request_interval_s = max(0.0, float(min_request_interval_s))
        self._rate_lock = threading.Lock()
        self._last_request_at = 0.0
        self._token_lock = threading.Lock()
        self._token_generation = 0
        self._token_bundle: ErpAccessToken | None = (
            ErpAccessToken(access_token=access_token, expires_in=None, fetched_at_monotonic=self._clock())
            if access_token is not None
            else None
        )
        self._access_token: str | None = access_token
        self._auth_config: ErpAuthConfig | None = auth_config
        resolved_tenant = (tenant_id or "").strip() or "default"
        explicit_account = (account_id or "").strip()
        if explicit_account and explicit_account != "default":
            resolved_account: str | None = explicit_account
        elif auth_config is not None:
            resolved_account = compute_account_scope_id(
                resolved_tenant,
                self._base_url,
                auth_config.app_id,
            )
        else:
            # 仅传入 access_token 且未显式指定 account_id 时视为未确认身份，禁止共享默认 ERP 缓存
            resolved_account = None
        self.tenant_id = resolved_tenant
        self.account_id = resolved_account

    @property
    def has_confirmed_account_scope(self) -> bool:
        return bool(self.account_id and self.account_id != "default" and self.tenant_id)

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def token_generation(self) -> int:
        with self._token_lock:
            return self._token_generation

    def __repr__(self) -> str:
        return (
            f"ErpReadOnlyClient(base_url={self._base_url!r}, "
            f"ca_bundle={self._ca_bundle!r}, "
            f"timeout_seconds={self._timeout_seconds!r}, "
            "access_token='<redacted>')"
        )

    def _throttle(self) -> None:
        if self._min_request_interval_s <= 0:
            return
        with self._rate_lock:
            now = self._clock()
            wait = self._min_request_interval_s - (now - self._last_request_at)
            if self._last_request_at > 0 and wait > 0:
                time.sleep(wait)
            self._last_request_at = self._clock()

    def _fetch_token_locked(self) -> tuple[str, int]:
        if self._auth_client is None:
            raise ErpReadOnlyConfigError("未提供 access_token 或 ERP 认证配置，无法发起受保护请求")
        try:
            if hasattr(self._auth_client, "fetch_token_bundle"):
                bundle = self._auth_client.fetch_token_bundle(now_monotonic=self._clock())
            else:
                tok = self._auth_client.fetch_access_token()
                bundle = ErpAccessToken(access_token=tok, expires_in=None, fetched_at_monotonic=self._clock())
        except ErpAuthNetworkError as exc:
            detail = getattr(exc, "error_detail_code", "erp_network_error")
            raise ErpReadOnlyNetworkError(
                f"ERP 认证连接失败：{exc}",
                detail_code=detail,
            ) from None
        except ErpAuthConfigError as exc:
            raise ErpReadOnlyConfigError(f"ERP 认证配置无效：{exc}") from None
        except ErpAuthError as exc:
            detail = getattr(exc, "error_detail_code", None)
            if detail == "erp_permission_denied":
                raise ErpReadOnlyAuthError(
                    f"ERP 认证权限不足：{exc}",
                    detail_code="erp_permission_denied",
                ) from None
            raise ErpReadOnlyAuthError(
                f"ERP 认证失败：{exc}",
                detail_code="erp_auth_failed",
            ) from None
        self._token_bundle = bundle
        self._access_token = bundle.access_token
        self._token_generation += 1
        return bundle.access_token, self._token_generation

    def _get_bearer_token_with_gen(self, *, force_after_gen: int | None = None) -> tuple[str, int]:
        with self._token_lock:
            now = self._clock()
            # 并发合并续期：若其他线程已在 force_after_gen 之后完成重新认证，直接复用新令牌
            if force_after_gen is not None:
                if self._token_bundle is not None and self._token_generation > force_after_gen and not self._token_bundle.is_expiring(now_monotonic=now):
                    return self._token_bundle.access_token, self._token_generation
                return self._fetch_token_locked()
            if self._token_bundle is not None and not self._token_bundle.is_expiring(now_monotonic=now):
                return self._token_bundle.access_token, self._token_generation
            if self._access_token is not None and self._token_bundle is None:
                return self._access_token, self._token_generation
            return self._fetch_token_locked()

    def _get_bearer_token(self) -> str:
        tok, _gen = self._get_bearer_token_with_gen()
        return tok

    def _request_json(
        self,
        spec: ErpEndpointSpec,
        params: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            ssl_context = _build_ssl_context(self._ca_bundle)
        except ErpAuthConfigError as exc:
            raise ErpReadOnlyConfigError(str(exc)) from None

        url = f"{self._base_url}{spec.path}"
        if params:
            query_string = urllib.parse.urlencode(
                [(k, v) for k, v in params.items()],
                quote_via=urllib.parse.quote,
            )
            url = f"{url}?{query_string}"

        max_attempts = 2 if (spec.requires_auth and self._auth_client is not None) else 1
        force_after_gen: int | None = None
        for attempt in range(max_attempts):
            headers = {"Accept": "application/json"}
            used_gen: int | None = None
            if spec.requires_auth:
                tok, used_gen = self._get_bearer_token_with_gen(force_after_gen=force_after_gen)
                headers["Authorization"] = f"Bearer {tok}"

            self._throttle()
            request = urllib.request.Request(url, headers=headers, method="GET")
            try:
                status_code, raw_body = self._http_sender(
                    request,
                    timeout=self._timeout_seconds,
                    ssl_context=ssl_context,
                )
            except ErpAuthNetworkError as exc:
                detail = getattr(exc, "error_detail_code", "erp_network_error")
                raise ErpReadOnlyNetworkError(str(exc), detail_code=detail) from None
            except ErpReadOnlyAuthError as exc:
                # 401 且尚未重放过且有 auth_client：合并重新认证并最多重放一次；403 绝不重试
                if (
                    exc.error_detail_code == "erp_auth_failed"
                    and attempt == 0
                    and max_attempts == 2
                    and used_gen is not None
                ):
                    force_after_gen = used_gen
                    continue
                raise

            if 300 <= status_code < 400:
                raise ErpReadOnlyNetworkError(f"ERP 只读请求收到重定向（HTTP {status_code}），已禁止跟随")
            if status_code == 401:
                if attempt == 0 and max_attempts == 2 and used_gen is not None:
                    force_after_gen = used_gen
                    continue
                raise ErpReadOnlyAuthError(
                    "ERP 只读请求认证失败：HTTP 401",
                    detail_code="erp_auth_failed",
                )
            if status_code == 403:
                raise ErpReadOnlyAuthError(
                    "ERP 只读请求权限不足：HTTP 403",
                    detail_code="erp_permission_denied",
                )
            if status_code == 429:
                raise ErpReadOnlyResponseError(
                    "ERP 只读请求触发限流：HTTP 429（已停止拉取，不自动重试）",
                    detail_code="erp_rate_limited",
                )
            if status_code != 200:
                raise ErpReadOnlyResponseError(f"ERP 只读请求失败：HTTP {status_code}")
            if len(raw_body) > MAX_READ_RESPONSE_BYTES:
                raise ErpReadOnlyResponseError("ERP 只读响应体超过允许大小上限")

            try:
                payload = json.loads(
                    raw_body.decode("utf-8"),
                    parse_float=Decimal,
                    parse_constant=_reject_json_constant,
                )
            except ErpReadOnlyResponseError:
                raise
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ErpReadOnlyResponseError("ERP 只读响应不是合法 JSON") from None

            if not isinstance(payload, dict):
                raise ErpReadOnlyResponseError("ERP 只读响应根节点必须为 JSON 对象")
            return payload

        raise ErpReadOnlyAuthError("ERP 只读请求认证失败：HTTP 401", detail_code="erp_auth_failed")

    def run_connection_probe(self, *, single_sku: str | None = None) -> dict[str, Any]:
        """按严格顺序只读验证：health -> auth -> /me ->（可选）单 SKU 商品与库存；TLS 失败绝不发凭据。"""
        steps: list[dict[str, Any]] = []

        def _err_step(name: str, exc: ErpReadOnlyError) -> dict[str, Any]:
            return {
                "step": name,
                "status": "error",
                "reason_code": exc.reason_code,
                "detail_code": exc.error_detail_code,
                "message": str(exc),
            }

        try:
            health = self.check_health()
            steps.append({"step": "health", "status": "ok", "http_status": 200, "keys": sorted(health.keys())[:10]})
        except (ErpReadOnlyError, ErpAuthError) as exc:
            if isinstance(exc, ErpReadOnlyError):
                steps.append(_err_step("health", exc))
            else:
                steps.append({
                    "step": "health",
                    "status": "error",
                    "reason_code": "erp_network_error" if isinstance(exc, ErpAuthNetworkError) else "erp_auth_error",
                    "detail_code": getattr(exc, "error_detail_code", "erp_network_error"),
                    "message": str(exc),
                })
            return {"status": "error", "credentials_sent": False, "steps": steps}

        try:
            self._get_bearer_token_with_gen(force_after_gen=self.token_generation)
            steps.append({"step": "auth", "status": "ok", "has_expiry": bool(self._token_bundle and self._token_bundle.expires_in)})
        except ErpReadOnlyError as exc:
            steps.append(_err_step("auth", exc))
            return {"status": "error", "credentials_sent": True, "steps": steps}

        try:
            me = self.get_me()
            steps.append({"step": "me", "status": "ok", "keys": sorted(me.keys())[:10]})
        except ErpReadOnlyError as exc:
            steps.append(_err_step("me", exc))
            return {"status": "error", "credentials_sent": True, "steps": steps}

        if single_sku and single_sku.strip():
            sku = single_sku.strip()
            for ds in ("products", "inventory"):
                try:
                    env = self.read_dataset(ds, {"sku_key": sku, "limit": 5, "offset": 0}, max_pages=1, max_records=5)
                    steps.append({
                        "step": ds,
                        "status": env["status"],
                        "path": env["meta"]["source"],
                        "returned_count": env["meta"].get("returned_count"),
                        "total": env["meta"].get("total"),
                        "completeness": env["meta"].get("completeness"),
                    })
                except ErpReadOnlyError as exc:
                    steps.append(_err_step(ds, exc))
                    return {"status": "error", "credentials_sent": True, "steps": steps}

        return {"status": "ok", "credentials_sent": True, "steps": steps}

    def get_json(
        self,
        dataset_or_path: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行单次只读 GET 并返回 JSON 对象（Decimal 保留精度，禁 float）。"""
        spec = _resolve_endpoint(dataset_or_path)
        query_params = _translate_filters_to_erp_params(spec, params)
        if spec.paginated:
            query_params.setdefault("limit", str(min(DEFAULT_PAGE_SIZE, HARD_PAGE_SIZE)))
            query_params.setdefault("offset", "0")
            limit = int(query_params["limit"])
            if limit < 1 or limit > HARD_PAGE_SIZE:
                raise ErpReadOnlyConfigError(f"单页读取 limit 必须在 1 到 {HARD_PAGE_SIZE} 之间")
            if spec.dataset == "sales_orders":
                _require_sales_orders_scope(query_params)
            elif spec.dataset in HIGH_VOLUME_DATASETS:
                _require_high_volume_scope(spec.dataset, query_params)
        return self._request_json(spec, query_params)

    def check_health(self) -> dict[str, Any]:
        """调用无需认证的 GET /api/health。"""
        return self.get_json("health")

    def get_me(self) -> dict[str, Any]:
        """调用 GET /api/v1/me 并校验业务 code == 0（排除 bool）。"""
        payload = self.get_json("me")
        code = payload.get("code")
        if type(code) is not int or code != 0:
            raise ErpReadOnlyResponseError("ERP /api/v1/me 业务状态失败：code 不为数字 0")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ErpReadOnlyResponseError("ERP /api/v1/me 缺少有效的 data 对象")
        return data

    def fetch_paginated(
        self,
        dataset_or_path: str,
        *,
        params: Mapping[str, Any] | None = None,
        limit: int = DEFAULT_PAGE_SIZE,
        offset: int = 0,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_records: int = DEFAULT_MAX_RECORDS,
    ) -> ErpPaginatedResponse:
        """按 limit/offset 循环拉取分页数据，未完整拉取时显式标记 partial。"""
        spec = _resolve_endpoint(dataset_or_path)
        if not spec.paginated:
            raise ErpReadOnlyConfigError(f"接口 {spec.path} 不是分页列表接口，请使用 get_json()")
        if type(limit) is not int or limit <= 0:
            raise ErpReadOnlyConfigError("limit 必须为正整数")
        if type(offset) is not int or offset < 0:
            raise ErpReadOnlyConfigError("offset 必须为非负整数")
        if type(max_pages) is not int or max_pages <= 0:
            raise ErpReadOnlyConfigError("max_pages 必须为正整数")
        if max_pages > HARD_MAX_PAGES:
            raise ErpReadOnlyConfigError(f"max_pages 不得超过 {HARD_MAX_PAGES}")
        if type(max_records) is not int or max_records <= 0:
            raise ErpReadOnlyConfigError("max_records 必须为正整数")
        if max_records > HARD_MAX_RECORDS:
            raise ErpReadOnlyConfigError(f"max_records 不得超过 {HARD_MAX_RECORDS}")
        if limit > HARD_PAGE_SIZE:
            raise ErpReadOnlyConfigError(f"limit 不得超过 {HARD_PAGE_SIZE}")

        base_params = _translate_filters_to_erp_params(spec, params)
        base_params.pop("limit", None)
        base_params.pop("offset", None)

        # sales-orders 实测约 115 万条：订单号精确筛选，或店铺/SKU + 窄日期范围。
        if spec.dataset == "sales_orders":
            _require_sales_orders_scope(base_params)
            if max_records > HARD_SALES_ORDERS_MAX_RECORDS:
                raise ErpReadOnlyConfigError(
                    f"sales_orders 单次 max_records 不得超过 {HARD_SALES_ORDERS_MAX_RECORDS}"
                )
        if spec.dataset in HIGH_VOLUME_DATASETS:
            _require_high_volume_scope(spec.dataset, base_params)
            if max_records > HARD_HIGH_VOLUME_MAX_RECORDS:
                raise ErpReadOnlyConfigError(
                    f"{spec.dataset} 单次 max_records 不得超过 {HARD_HIGH_VOLUME_MAX_RECORDS}"
                )

        collected: list[dict[str, Any]] = []
        seen_page_hashes: set[str] = set()
        total: int | None = None
        pages_fetched = 0
        current_offset = offset
        last_payload: dict[str, Any] = {}
        partial_reason: str | None = None

        for _ in range(max_pages):
            remaining = max_records - len(collected)
            if remaining <= 0:
                partial_reason = f"已达到单次读取上限 max_records={max_records}"
                break
            page_limit = min(limit, remaining)
            req_params = dict(base_params)
            req_params["limit"] = str(page_limit)
            req_params["offset"] = str(current_offset)

            payload = self._request_json(spec, req_params)
            last_payload = payload
            pages_fetched += 1

            raw_items = payload.get("items")
            if not isinstance(raw_items, list):
                raise ErpReadOnlyResponseError(f"ERP 接口 {spec.path} 响应缺少有效的 items 列表")
            for idx, entry in enumerate(raw_items):
                if not isinstance(entry, dict):
                    raise ErpReadOnlyResponseError(
                        f"ERP 接口 {spec.path} items[{idx}] 必须为对象（dict）"
                    )

            raw_total = payload.get("total")
            if type(raw_total) is int and raw_total >= 0:
                if total is not None and raw_total != total:
                    partial_reason = "分页期间 total 发生变化，结果一致性待核实"
                total = raw_total
            elif total is None:
                partial_reason = "响应缺少有效的 integer total 字段，无法确认分页完整性"

            raw_page = payload.get("page")
            raw_pages = payload.get("pages")
            if (
                type(raw_page) is int
                and type(raw_pages) is int
                and raw_pages > 0
                and raw_page > raw_pages
            ):
                partial_reason = "响应 page 大于 pages，分页元数据矛盾"
                break

            if raw_items:
                page_fp = hashlib.sha256(
                    json.dumps(_serialize_json_safe(raw_items), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                if page_fp in seen_page_hashes:
                    partial_reason = "检测到重复分页数据（可能服务端忽略 offset），已停止拉取"
                    break
                seen_page_hashes.add(page_fp)

            collected.extend(raw_items)
            if total is not None and len(collected) > total:
                partial_reason = "返回条数超过声明 total，分页总数矛盾"
                break
            if not raw_items:
                break
            current_offset += len(raw_items)
            if total is not None and current_offset >= total:
                break
            if len(raw_items) < page_limit:
                # 返回条数小于请求页大小且 total 未覆盖时，视为不完整
                if total is None or current_offset < total:
                    partial_reason = "返回条数少于请求页大小但尚未达到 total"
                break
        else:
            if total is None or current_offset < total:
                partial_reason = f"已达到分页上限 max_pages={max_pages}，仍有未拉取数据"

        if offset > 0 and (total is None or total > len(collected)):
            partial_reason = partial_reason or f"从非零偏移 offset={offset} 开始读取，仅含部分数据"
        if total is not None and len(collected) < total and partial_reason is None:
            partial_reason = f"仅拉取 {len(collected)}/{total} 条记录，分页未完成"
        if total is None and partial_reason is None:
            partial_reason = "响应缺少 total，无法确认完整性"

        completeness = "partial" if partial_reason is not None else "complete"
        if total == 0 and offset == 0 and not collected and partial_reason is None:
            completeness = "complete"

        updated_at = _extract_latest_updated_at(last_payload, collected)
        return ErpPaginatedResponse(
            dataset=spec.dataset,
            path=spec.path,
            items=tuple(collected),
            total=total,
            limit=limit,
            start_offset=offset,
            pages_fetched=pages_fetched,
            completeness=completeness,
            updated_at=updated_at,
            message=partial_reason,
        )

    def read_dataset(
        self,
        dataset: str,
        filters: Mapping[str, Any] | None = None,
        *,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_records: int | None = None,
    ) -> dict[str, Any]:
        """按三期跨模块统一信封返回教学 ERP 只读读取结果（mode='erp', is_mock=False）。"""
        spec = _resolve_endpoint(dataset)
        filters_dict = dict(filters or {})
        source = f"erp:{spec.path}"
        limit_val = filters_dict.get("limit", DEFAULT_PAGE_SIZE)
        offset_val = filters_dict.get("offset", 0)
        resolved_max_records = (
            max_records
            if max_records is not None
            else (
                DEFAULT_SALES_ORDERS_MAX_RECORDS
                if spec.dataset == "sales_orders"
                else DEFAULT_HIGH_VOLUME_MAX_RECORDS
                if spec.dataset in HIGH_VOLUME_DATASETS
                else DEFAULT_MAX_RECORDS
            )
        )

        if not spec.paginated:
            payload = self.get_json(spec.dataset, filters_dict)
            if spec.dataset == "me":
                code = payload.get("code")
                if type(code) is not int or code != 0 or not isinstance(payload.get("data"), dict):
                    raise ErpReadOnlyResponseError("ERP /api/v1/me 业务响应非法")
                data_obj: Any = payload["data"]
                updated_at = None
            else:
                data_obj = payload
                updated_at = _normalize_iso_timestamp(payload.get("generated_at"))
            return {
                "status": "ok",
                "data": _serialize_json_safe(data_obj),
                "meta": {
                    "mode": "erp",
                    "source": source,
                    "updated_at": updated_at,
                    "completeness": "complete",
                    "is_mock": False,
                    "missing_fields": [],
                },
                "reason_code": None,
                "message": None,
            }

        page_res = self.fetch_paginated(
            spec.dataset,
            params=filters_dict,
            limit=limit_val,
            offset=offset_val,
            max_pages=max_pages,
            max_records=resolved_max_records,
        )
        result_items = list(page_res.items)
        completeness = page_res.completeness
        message = page_res.message
        reason_code = "partial_pagination" if completeness == "partial" else None
        upstream_total = page_res.total
        sku_filter = filters_dict.get("sku_key") or filters_dict.get("sku")
        sku_filter_uncertain = False
        if spec.dataset == "sales_orders" and sku_filter is not None:
            result_items, sku_filter_uncertain = _filter_sales_orders_by_sku(
                result_items, str(sku_filter)
            )
            if sku_filter_uncertain:
                if completeness == "complete":
                    reason_code = "sales_orders_sku_filter_unverified"
                    message = "ERP 订单明细缺少可核对 SKU 的字段，已排除无法确认的记录"
                else:
                    message = f"{message or '订单分页不完整'}；ERP 订单明细缺少可核对 SKU 的字段"
                completeness = "partial"
            result_total = len(result_items) if completeness == "complete" else None
        else:
            result_total = page_res.total
        meta = {
            "mode": "erp",
            "source": source,
            "updated_at": page_res.updated_at,
            "completeness": completeness,
            "is_mock": False,
            "missing_fields": [],
            "total": result_total,
            "pages_fetched": page_res.pages_fetched,
            "returned_count": len(result_items),
        }
        if spec.dataset == "sales_orders" and sku_filter is not None:
            meta.update(
                {
                    "upstream_total": upstream_total,
                    "sku_filter_applied": True,
                }
            )
        return {
            "status": "ok" if completeness == "complete" else "pending_verification",
            "data": _serialize_json_safe(result_items),
            "meta": meta,
            "reason_code": reason_code,
            "message": message,
        }
