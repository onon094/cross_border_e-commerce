"""ERP GET /api/v1/products 单商品只读查询客户端（03-H-R4｜离线验证，严禁泄露令牌）。

契约依据：
- 《ERP接口测试记录.xlsx》（2026-12-11）：
  - 基础地址示例：https://47.107.76.124/lingxing-erp（须保留 /lingxing-erp 路径前缀）
  - 查询路径：GET /api/v1/products
  - 认证方式：Authorization: Bearer <access_token>
  - 查询参数：sku（精确目标）、match=exact、limit、offset
  - 分页字段：items[]、total、limit、offset、page、pages
- 待核实契约（已在报告中单列）：
  - 服务端是否保证 match=exact 下 total 为严格精确命中总数，以及 items[].cost 的正式币种来源。
- 工程与安全约定：
  - 强制 HTTPS、严格证书与主机名校验、超时、禁重定向、响应大小上限；
  - 异常（含 http.client.HTTPException）均使用 from None 转为脱敏消息；
  - JSON 小数直接以 parse_float=Decimal 解析，拒绝 NaN/Infinity 常量；
  - 复用 03-H-R3 parse_erp_product() 完成精确唯一匹配与四字段映射；
  - 分页结果不完整且无法确认全局唯一时，明确返回 pending_verification。
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Callable

from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_RESPONSE_BYTES,
    ErpAuthConfigError,
    _build_ssl_context,
    _validate_base_url,
    _validate_timeout,
)
from ecommerce_agent_platform.infrastructure.erp.product_parser import (
    ErpProductNotFoundError,
    ErpProductResponseError as ParserResponseError,
    ParsedErpProduct,
    parse_erp_product,
)

PRODUCTS_PATH = "/api/v1/products"
DEFAULT_PAGE_LIMIT = 5

HttpSender = Callable[..., tuple[int, bytes]]


class ErpProductQueryStatus(str, Enum):
    """单商品查询客户端结果状态。"""

    OK = "ok"
    PENDING_VERIFICATION = "pending_verification"


@dataclass(frozen=True)
class ErpProductQueryResult:
    """单商品查询结构化结果（区分分页完整、待核实与可补货就绪状态）。"""

    status: ErpProductQueryStatus
    product: ParsedErpProduct | None
    pagination_complete: bool
    ready_for_replenishment: bool
    total: int | None
    page: int | None
    pages: int | None
    message: str


class ErpProductClientError(RuntimeError):
    """ERP 单商品查询客户端异常基类（消息严格脱敏）。"""


class ErpProductConfigError(ErpProductClientError):
    """查询配置、目标 SKU 或 CA 证书非法。"""


class ErpProductAuthError(ErpProductClientError):
    """认证或权限失败（HTTP 401/403）。"""


class ErpProductNetworkError(ErpProductClientError):
    """TLS 校验失败、超时、重定向拦截、HTTP 协议异常或网络连接失败。"""


class ErpProductResponseError(ErpProductClientError):
    """非 200 HTTP 状态、响应超限、非法 JSON 或响应结构非法。"""


@dataclass(frozen=True)
class ErpProductClientConfig:
    """ERP 单商品查询客户端配置（Bearer Token 仅驻留内存且不在 repr 暴露）。"""

    base_url: str
    access_token: str = field(repr=False)
    ca_bundle: str | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    page_limit: int = DEFAULT_PAGE_LIMIT

    def __post_init__(self) -> None:
        try:
            normalized_url = _validate_base_url(self.base_url)
            valid_timeout = _validate_timeout(self.timeout_seconds)
            if self.ca_bundle is not None:
                _build_ssl_context(self.ca_bundle)
        except ErpAuthConfigError as exc:
            raise ErpProductConfigError(str(exc)) from None

        if type(self.access_token) is not str or not self.access_token.strip():
            raise ErpProductConfigError("配置项 access_token 缺失或为空白")
        if type(self.page_limit) is not int or self.page_limit <= 0:
            raise ErpProductConfigError("配置项 page_limit 必须为正整数")

        object.__setattr__(self, "base_url", normalized_url)
        object.__setattr__(self, "timeout_seconds", valid_timeout)

    def __repr__(self) -> str:
        return (
            f"ErpProductClientConfig(base_url={self.base_url!r}, "
            f"ca_bundle={self.ca_bundle!r}, "
            f"timeout_seconds={self.timeout_seconds!r}, "
            f"page_limit={self.page_limit!r}, "
            "access_token='<redacted>')"
        )


class _ProductNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止商品查询请求跟随任何重定向，防止 Bearer Token 泄露。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ErpProductNetworkError(f"商品查询请求收到重定向响应（HTTP {code}），已禁止跟随") from None


def _default_send(
    request: urllib.request.Request,
    *,
    timeout: float,
    ssl_context: ssl.SSLContext,
) -> tuple[int, bytes]:
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl_context),
        _ProductNoRedirectHandler(),
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            if 300 <= status < 400:
                raise ErpProductNetworkError(
                    f"商品查询请求收到重定向响应（HTTP {status}），已禁止跟随"
                ) from None
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ErpProductResponseError("商品查询响应体超过允许大小上限") from None
            return int(status), raw
    except ErpProductClientError:
        raise
    except urllib.error.HTTPError as exc:
        code = exc.code
        if 300 <= code < 400:
            raise ErpProductNetworkError(
                f"商品查询请求收到重定向响应（HTTP {code}），已禁止跟随"
            ) from None
        if code in (401, 403):
            raise ErpProductAuthError(f"商品查询认证或权限失败：HTTP {code}") from None
        raise ErpProductResponseError(f"商品查询请求失败：HTTP {code}") from None
    except (ssl.SSLCertVerificationError, ssl.SSLError):
        raise ErpProductNetworkError("商品查询请求 TLS 证书或主机名校验失败") from None
    except (TimeoutError, socket.timeout):
        raise ErpProductNetworkError("商品查询请求超时") from None
    except http.client.HTTPException:
        raise ErpProductNetworkError("商品查询请求 HTTP 协议响应异常") from None
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (ssl.SSLCertVerificationError, ssl.SSLError)):
            raise ErpProductNetworkError("商品查询请求 TLS 证书或主机名校验失败") from None
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ErpProductNetworkError("商品查询请求超时") from None
        raise ErpProductNetworkError("商品查询请求网络连接失败") from None


def _reject_json_constant(constant: str) -> Any:
    raise ErpProductResponseError("商品查询响应包含非法 JSON 数值常量") from None


def _decode_json_payload(status_code: int, raw_body: bytes) -> dict[str, Any]:
    if 300 <= status_code < 400:
        raise ErpProductNetworkError(f"商品查询请求收到重定向响应（HTTP {status_code}），已禁止跟随")
    if status_code in (401, 403):
        raise ErpProductAuthError(f"商品查询认证或权限失败：HTTP {status_code}")
    if status_code != 200:
        raise ErpProductResponseError(f"商品查询请求失败：HTTP {status_code}")
    if len(raw_body) > MAX_RESPONSE_BYTES:
        raise ErpProductResponseError("商品查询响应体超过允许大小上限")

    try:
        payload = json.loads(
            raw_body.decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
        )
    except ErpProductResponseError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ErpProductResponseError("商品查询响应不是合法 JSON") from None

    if not isinstance(payload, dict):
        raise ErpProductResponseError("商品查询响应根节点必须为 JSON 对象")
    if not isinstance(payload.get("items"), list):
        raise ErpProductResponseError("商品查询响应缺少有效的 items 列表")
    return payload


def _check_pagination_complete(
    payload: dict[str, Any],
) -> tuple[bool, int | None, int | None, int | None]:
    items = payload["items"]
    total = payload.get("total")
    page = payload.get("page")
    pages = payload.get("pages")
    offset = payload.get("offset")

    valid_total = total if type(total) is int and total >= 0 else None
    valid_page = page if type(page) is int and page >= 0 else None
    valid_pages = pages if type(pages) is int and pages >= 0 else None

    if valid_total is None:
        return False, valid_total, valid_page, valid_pages
    if offset is not None and (type(offset) is not int or offset != 0):
        return False, valid_total, valid_page, valid_pages
    if pages is not None and (type(pages) is not int or not (pages == 1 or (pages == 0 and valid_total == 0))):
        return False, valid_total, valid_page, valid_pages
    if page is not None:
        if type(page) is not int:
            return False, valid_total, valid_page, valid_pages
        if valid_total == 0 and page not in (0, 1):
            return False, valid_total, valid_page, valid_pages
        if valid_total > 0 and page != 1:
            return False, valid_total, valid_page, valid_pages
        if pages is not None and type(pages) is int and pages > 0 and page > pages:
            return False, valid_total, valid_page, valid_pages
    if len(items) != valid_total:
        return False, valid_total, valid_page, valid_pages
    return True, valid_total, valid_page, valid_pages


class ErpProductClient:
    """ERP 单商品只读查询客户端（复用 03-H-R3 解析，禁止写入与敏感信息泄露）。"""

    def __init__(
        self,
        config: ErpProductClientConfig,
        *,
        http_sender: HttpSender | None = None,
    ) -> None:
        if not isinstance(config, ErpProductClientConfig):
            raise ErpProductConfigError("config 必须为 ErpProductClientConfig 实例")
        self._config = config
        self._http_sender: HttpSender = _default_send if http_sender is None else http_sender
        # 直接拼接保留 /lingxing-erp 前缀（禁止 urljoin）。
        self._products_url = f"{config.base_url}{PRODUCTS_PATH}"

    @property
    def products_url(self) -> str:
        return self._products_url

    def __repr__(self) -> str:
        return (
            f"ErpProductClient(products_url={self._products_url!r}, "
            f"timeout_seconds={self._config.timeout_seconds!r})"
        )

    def fetch_product(self, target_sku: str) -> ErpProductQueryResult:
        """按目标 SKU 精确查询单件商品，复用 03-H-R3 解析并核验分页完整性。"""
        if type(target_sku) is not str or not target_sku.strip():
            raise ErpProductConfigError("目标 SKU 必须为非空字符串")

        try:
            ssl_context = _build_ssl_context(self._config.ca_bundle)
        except ErpAuthConfigError as exc:
            raise ErpProductConfigError(str(exc)) from None

        query_string = urllib.parse.urlencode(
            {
                "sku": target_sku,
                "match": "exact",
                "limit": str(self._config.page_limit),
                "offset": "0",
            },
            quote_via=urllib.parse.quote,
        )
        request_url = f"{self._products_url}?{query_string}"
        request = urllib.request.Request(
            request_url,
            headers={
                "Authorization": f"Bearer {self._config.access_token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        status_code, raw_body = self._http_sender(
            request,
            timeout=self._config.timeout_seconds,
            ssl_context=ssl_context,
        )
        payload = _decode_json_payload(status_code, raw_body)
        is_complete, total, page, pages = _check_pagination_complete(payload)

        if not is_complete:
            try:
                parsed = parse_erp_product(payload, target_sku)
            except ErpProductNotFoundError:
                return ErpProductQueryResult(
                    status=ErpProductQueryStatus.PENDING_VERIFICATION,
                    product=None,
                    pagination_complete=False,
                    ready_for_replenishment=False,
                    total=total,
                    page=page,
                    pages=pages,
                    message="分页结果不完整或分页信息矛盾，当前页未命中目标 SKU，无法确认全局是否存在（待核实）",
                )
            except ParserResponseError as exc:
                raise ErpProductResponseError(str(exc)) from None
            return ErpProductQueryResult(
                status=ErpProductQueryStatus.PENDING_VERIFICATION,
                product=parsed,
                pagination_complete=False,
                ready_for_replenishment=False,
                total=total,
                page=page,
                pages=pages,
                message="分页结果不完整或分页信息矛盾，虽在当前页命中 1 条，但无法确认全局唯一（待核实）",
            )

        parsed = parse_erp_product(payload, target_sku)
        if not parsed.ready_for_replenishment:
            return ErpProductQueryResult(
                status=ErpProductQueryStatus.PENDING_VERIFICATION,
                product=parsed,
                pagination_complete=True,
                ready_for_replenishment=False,
                total=total,
                page=page,
                pages=pages,
                message="商品字段或币种待核实，暂不可直接用于补货计算",
            )

        return ErpProductQueryResult(
            status=ErpProductQueryStatus.OK,
            product=parsed,
            pagination_complete=True,
            ready_for_replenishment=True,
            total=total,
            page=page,
            pages=pages,
            message="单商品查询与字段解析完成",
        )
