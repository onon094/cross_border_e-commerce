"""03-H-R5｜ERP 单商品认证与查询离线集成测试（全程离线，虚构凭据 + 模拟 HTTP 传输）。"""

from __future__ import annotations

import json
import ssl
import urllib.parse
import urllib.request
from decimal import Decimal

import pytest

from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthConfig,
    ErpAuthNetworkError,
    ErpAuthResponseError,
)
from ecommerce_agent_platform.infrastructure.erp.product_client import (
    ErpProductAuthError,
    ErpProductConfigError,
    ErpProductQueryResult,
    ErpProductQueryStatus,
)
from ecommerce_agent_platform.infrastructure.erp.product_parser import (
    ErpProductAmbiguousError,
    ErpProductNotFoundError,
)
from ecommerce_agent_platform.infrastructure.erp.product_query_service import (
    fetch_single_erp_product,
)

FAKE_BASE_URL = "https://47.107.76.124/lingxing-erp"
FAKE_APP_ID = "fake-app-id-r5"
FAKE_APP_SECRET = "fake-app-secret-r5"
FAKE_TOKEN = "fake-bearer-token-r5-987654"
AUTH_URL = "https://47.107.76.124/lingxing-erp/api/auth-server/oauth/access-token"
PRODUCTS_URL_PREFIX = "https://47.107.76.124/lingxing-erp/api/v1/products?"


def _auth_cfg(*, timeout_seconds: float = 9.0) -> ErpAuthConfig:
    return ErpAuthConfig(
        base_url=FAKE_BASE_URL,
        app_id=FAKE_APP_ID,
        app_secret=FAKE_APP_SECRET,
        timeout_seconds=timeout_seconds,
    )


def _auth_ok_body(token: str = FAKE_TOKEN) -> bytes:
    return json.dumps({"code": 0, "data": {"access_token": token}}).encode("utf-8")


def _prod_row(sku: str = "DEMO-R5", **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "sku": sku,
        "procurement_lead_days": 20,
        "moq": 120,
        "default_carton_qty": 24,
        "cost": 20.05,
        "official_attributes": {"currency": "CNY"},
    }
    row.update(overrides)
    return row


def _prod_body(
    items: list[dict[str, object]],
    *,
    total: int = 1,
    page: int = 1,
    pages: int = 1,
    offset: int = 0,
) -> bytes:
    return json.dumps(
        {"items": items, "total": total, "page": page, "pages": pages, "offset": offset},
        ensure_ascii=False,
    ).encode("utf-8")


def test_normal_flow_calls_auth_then_product_once_and_forwards_token_and_config() -> None:
    """正常链路：严格先认证再查询（各 1 次），共享基地址与超时，正确透传令牌并保留高精度 Decimal。"""
    calls: list[dict[str, object]] = []

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        calls.append(
            {
                "method": request.get_method(),
                "url": request.full_url,
                "auth": request.get_header("Authorization"),
                "timeout": timeout,
                "check_hostname": ssl_context.check_hostname,
                "verify_mode": ssl_context.verify_mode,
            }
        )
        if request.full_url == AUTH_URL:
            return 200, _auth_ok_body()
        return 200, (
            '{"items":[{"sku":"DEMO-R5","procurement_lead_days":20,"moq":120,'
            '"default_carton_qty":24,"cost":20.1234567890123456789,'
            '"official_attributes":{"currency":"CNY"}}],"total":1,"page":1,"pages":1,"offset":0}'
        ).encode("utf-8")

    result = fetch_single_erp_product(_auth_cfg(timeout_seconds=9.0), "DEMO-R5", page_limit=5, http_sender=_sender)

    assert isinstance(result, ErpProductQueryResult)
    assert result.status is ErpProductQueryStatus.OK
    assert result.pagination_complete is True
    assert result.ready_for_replenishment is True
    assert result.product is not None
    assert result.product.unit_cost == Decimal("20.1234567890123456789")

    assert len(calls) == 2
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == AUTH_URL
    assert calls[0]["timeout"] == 9.0
    assert calls[0]["check_hostname"] is True
    assert calls[0]["verify_mode"] == ssl.CERT_REQUIRED

    assert calls[1]["method"] == "GET"
    assert str(calls[1]["url"]).startswith(PRODUCTS_URL_PREFIX)
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(str(calls[1]["url"])).query)
    assert qs == {"sku": ["DEMO-R5"], "match": ["exact"], "limit": ["5"], "offset": ["0"]}
    assert calls[1]["auth"] == f"Bearer {FAKE_TOKEN}"
    assert calls[1]["timeout"] == 9.0
    assert calls[1]["check_hostname"] is True
    assert calls[1]["verify_mode"] == ssl.CERT_REQUIRED


def test_auth_failure_stops_without_calling_product_endpoint_and_redacts() -> None:
    """认证失败时仅调用认证 1 次，绝不发起商品查询，异常消息不包含密钥。"""
    calls: list[str] = []

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        calls.append(request.full_url)
        return 200, json.dumps({"code": 401, "message": f"bad {FAKE_APP_SECRET}"}).encode("utf-8")

    with pytest.raises(ErpAuthResponseError) as exc_info:
        fetch_single_erp_product(_auth_cfg(), "DEMO-R5", http_sender=_sender)

    assert calls == [AUTH_URL]
    assert FAKE_APP_ID not in str(exc_info.value)
    assert FAKE_APP_SECRET not in str(exc_info.value)
    assert FAKE_TOKEN not in str(exc_info.value)


def test_product_query_rejection_does_not_retry_and_redacts_token() -> None:
    """商品查询被拒绝（403）时不重试、仅认证 1 次 + 查询 1 次，异常脱敏。"""
    calls: list[str] = []

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        calls.append(request.full_url)
        if request.full_url == AUTH_URL:
            return 200, _auth_ok_body()
        return 403, f'{{"token":"{FAKE_TOKEN}","secret":"{FAKE_APP_SECRET}"}}'.encode("utf-8")

    with pytest.raises(ErpProductAuthError, match="403") as exc_info:
        fetch_single_erp_product(_auth_cfg(), "DEMO-R5", http_sender=_sender)

    assert len(calls) == 2
    assert calls[0] == AUTH_URL
    assert calls[1].startswith(PRODUCTS_URL_PREFIX)
    assert FAKE_TOKEN not in str(exc_info.value)
    assert FAKE_APP_SECRET not in str(exc_info.value)


def test_timeout_on_auth_or_product_stops_without_retry_or_leak() -> None:
    """认证超时不发起商品查询；商品查询异常也直接向上抛出且脱敏不重试。"""
    auth_calls: list[str] = []

    def _auth_timeout(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        auth_calls.append(request.full_url)
        raise ErpAuthNetworkError("认证请求超时")

    with pytest.raises(ErpAuthNetworkError, match="超时") as exc_info:
        fetch_single_erp_product(_auth_cfg(), "DEMO-R5", http_sender=_auth_timeout)

    assert auth_calls == [AUTH_URL]
    assert FAKE_APP_SECRET not in str(exc_info.value)

    prod_calls: list[str] = []

    def _prod_timeout(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        prod_calls.append(request.full_url)
        if request.full_url == AUTH_URL:
            return 200, _auth_ok_body()
        from ecommerce_agent_platform.infrastructure.erp.product_client import ErpProductNetworkError

        raise ErpProductNetworkError("商品查询请求超时")

    from ecommerce_agent_platform.infrastructure.erp.product_client import ErpProductNetworkError

    with pytest.raises(ErpProductNetworkError, match="超时") as e2:
        fetch_single_erp_product(_auth_cfg(), "DEMO-R5", http_sender=_prod_timeout)

    assert len(prod_calls) == 2
    assert prod_calls[0] == AUTH_URL
    assert prod_calls[1].startswith(PRODUCTS_URL_PREFIX)
    assert FAKE_TOKEN not in str(e2.value)


def test_duplicate_and_empty_results_propagate_from_parser() -> None:
    """重复命中与空结果均保留 03-H-R3 解析语义，各发起 1 次认证与 1 次查询。"""
    for items, exc_cls in (
        ([_prod_row("DEMO-R5"), _prod_row("DEMO-R5")], ErpProductAmbiguousError),
        ([], ErpProductNotFoundError),
    ):
        calls: list[str] = []

        def _sender(
            request: urllib.request.Request,
            *,
            timeout: float,
            ssl_context: ssl.SSLContext,
            _items: list[dict[str, object]] = items,
        ):
            calls.append(request.full_url)
            if request.full_url == AUTH_URL:
                return 200, _auth_ok_body()
            total = len(_items)
            pages = 0 if total == 0 else 1
            return 200, _prod_body(_items, total=total, page=1, pages=pages, offset=0)

        with pytest.raises(exc_cls):
            fetch_single_erp_product(_auth_cfg(), "DEMO-R5", http_sender=_sender)
        assert len(calls) == 2


def test_unknown_currency_returns_pending_verification_top_level_not_ready() -> None:
    """币种缺失时顶层 status=pending_verification 且 ready_for_replenishment=False。"""
    item = {k: v for k, v in _prod_row("DEMO-R5").items() if k != "official_attributes"}

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        if request.full_url == AUTH_URL:
            return 200, _auth_ok_body()
        return 200, _prod_body([item], total=1, page=1, pages=1, offset=0)

    res = fetch_single_erp_product(_auth_cfg(), "DEMO-R5", http_sender=_sender)
    assert res.status is ErpProductQueryStatus.PENDING_VERIFICATION
    assert res.pagination_complete is True
    assert res.ready_for_replenishment is False
    assert res.product is not None and res.product.currency_status == "pending_verification"


@pytest.mark.parametrize(
    ("total", "page"),
    [
        (0, 1),  # 总数矛盾：total=0 但 items 有 1 条
        (1, 2),  # 页码矛盾：page=2 > pages=1
    ],
)
def test_pagination_contradictions_return_pending_verification_top_level_not_ready(
    total: int,
    page: int,
) -> None:
    """两类分页矛盾即使子对象 parsed.ready_for_replenishment=True，顶层仍必须为 pending_verification / False。"""
    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        if request.full_url == AUTH_URL:
            return 200, _auth_ok_body()
        return 200, _prod_body([_prod_row("DEMO-R5")], total=total, page=page, pages=1, offset=0)

    res = fetch_single_erp_product(_auth_cfg(), "DEMO-R5", http_sender=_sender)
    assert res.status is ErpProductQueryStatus.PENDING_VERIFICATION
    assert res.pagination_complete is False
    assert res.ready_for_replenishment is False


def test_invalid_sku_or_page_limit_fails_before_auth_call() -> None:
    """目标 SKU 空白或非法 page_limit 在发起认证请求前即拦截。"""
    calls: list[str] = []

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        calls.append(request.full_url)
        return 200, _auth_ok_body()

    with pytest.raises(ErpProductConfigError):
        fetch_single_erp_product(_auth_cfg(), "   ", http_sender=_sender)
    with pytest.raises(ErpProductConfigError):
        fetch_single_erp_product(_auth_cfg(), "DEMO-R5", page_limit=0, http_sender=_sender)

    assert calls == []
