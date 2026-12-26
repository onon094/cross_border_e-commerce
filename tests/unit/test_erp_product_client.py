"""03-H-R4｜ERP 单商品查询客户端离线单元测试（模拟 HTTP 响应，严禁联网）。"""

from __future__ import annotations

import http.client
import json
import ssl
import traceback
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

import pytest

import ecommerce_agent_platform.infrastructure.erp.product_client as client_mod
from ecommerce_agent_platform.infrastructure.erp.product_client import (
    ErpProductAuthError,
    ErpProductClient,
    ErpProductClientConfig,
    ErpProductConfigError,
    ErpProductNetworkError,
    ErpProductQueryResult,
    ErpProductQueryStatus,
    ErpProductResponseError,
    _ProductNoRedirectHandler,
)
from ecommerce_agent_platform.infrastructure.erp.product_parser import (
    ErpProductAmbiguousError,
    ErpProductNotFoundError,
)

FAKE_BASE_URL = "https://47.107.76.124/lingxing-erp"
FAKE_TOKEN = "fake-bearer-token-secret-999"
EXPECTED_PRODUCTS_PREFIX = "https://47.107.76.124/lingxing-erp/api/v1/products?"


def _make_config(
    *,
    base_url: str = FAKE_BASE_URL,
    access_token: str = FAKE_TOKEN,
    timeout_seconds: float = 6.0,
    page_limit: int = 5,
) -> ErpProductClientConfig:
    return ErpProductClientConfig(
        base_url=base_url,
        access_token=access_token,
        timeout_seconds=timeout_seconds,
        page_limit=page_limit,
    )


def _ok_body(items: list[dict[str, object]], *, total: int | None = None, pages: int | None = 1, offset: int | None = 0) -> bytes:
    payload: dict[str, object] = {"items": items}
    if total is not None:
        payload["total"] = total
    if pages is not None:
        payload["pages"] = pages
    if offset is not None:
        payload["offset"] = offset
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _sample_item(sku: str = "DEMO-SKU-001", **overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "sku": sku,
        "procurement_lead_days": 20,
        "moq": 120,
        "default_carton_qty": 24,
        "cost": 20.05,
        "official_attributes": {"currency": "CNY"},
    }
    item.update(overrides)
    return item


def test_normal_query_preserves_prefix_auth_tls_timeout_and_reuses_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正常查询：保留 /lingxing-erp 前缀、Bearer 认证、严格 TLS、超时并复用 03-H-R3 解析。"""
    captured: dict[str, object] = {}
    parser_calls = {"count": 0}
    real_parser = client_mod.parse_erp_product

    def _spy_parser(payload: object, sku: str):
        parser_calls["count"] += 1
        return real_parser(payload, sku)

    monkeypatch.setattr(client_mod, "parse_erp_product", _spy_parser)

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["auth"] = request.get_header("Authorization")
        captured["timeout"] = timeout
        captured["check_hostname"] = ssl_context.check_hostname
        captured["verify_mode"] = ssl_context.verify_mode
        return 200, _ok_body([_sample_item("DEMO-SKU-001")], total=1, pages=1, offset=0)

    cfg = _make_config(base_url=f"{FAKE_BASE_URL}/", timeout_seconds=7.5, page_limit=5)
    client = ErpProductClient(cfg, http_sender=_sender)
    result = client.fetch_product("DEMO-SKU-001")

    assert isinstance(result, ErpProductQueryResult)
    assert result.status is ErpProductQueryStatus.OK
    assert result.pagination_complete is True
    assert result.ready_for_replenishment is True
    assert result.product is not None
    assert result.product.sku == "DEMO-SKU-001"
    assert result.product.lead_time_days == 20
    assert result.product.moq == 120
    assert result.product.carton == 24
    assert result.product.unit_cost == Decimal("20.05")
    assert parser_calls["count"] == 1

    url = str(captured["url"])
    assert url.startswith(EXPECTED_PRODUCTS_PREFIX)
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert qs == {"sku": ["DEMO-SKU-001"], "match": ["exact"], "limit": ["5"], "offset": ["0"]}
    assert captured["method"] == "GET"
    assert captured["auth"] == f"Bearer {FAKE_TOKEN}"
    assert captured["timeout"] == 7.5
    assert captured["check_hostname"] is True
    assert captured["verify_mode"] == ssl.CERT_REQUIRED
    assert FAKE_TOKEN not in repr(cfg)
    assert FAKE_TOKEN not in repr(client)


def test_special_character_sku_is_percent_encoded_properly() -> None:
    """含空格、&、=、#、/ 与中文的 SKU 正确百分比编码且准确匹配返回。"""
    sku = "白T/M 码&A=1#2"
    captured_url: dict[str, str] = {}

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        captured_url["url"] = request.full_url
        return 200, _ok_body([_sample_item(sku)], total=1, pages=1, offset=0)

    result = ErpProductClient(_make_config(), http_sender=_sender).fetch_product(sku)

    assert result.status is ErpProductQueryStatus.OK
    assert result.product is not None and result.product.sku == sku
    raw_query = urllib.parse.urlsplit(captured_url["url"]).query
    assert "%20" in raw_query
    assert "%26" in raw_query
    assert "%23" in raw_query
    assert "%2F" in raw_query
    assert urllib.parse.parse_qs(raw_query)["sku"] == [sku]


def test_json_decimal_number_parsed_directly_without_float_precision_loss() -> None:
    """JSON 小数直接按 Decimal 解析（0.10000000000000000001），无浮点精度丢失。"""
    precise_raw = (
        '{"items":[{"sku":"DEMO-PREC","procurement_lead_days":10,"moq":50,'
        '"default_carton_qty":10,"cost":0.10000000000000000001,'
        '"official_attributes":{"currency":"CNY"}}],"total":1,"pages":1,"offset":0}'
    ).encode("utf-8")

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, precise_raw

    result = ErpProductClient(_make_config(), http_sender=_sender).fetch_product("DEMO-PREC")

    assert result.status is ErpProductQueryStatus.OK
    assert result.product is not None
    assert result.product.unit_cost == Decimal("0.10000000000000000001")


def test_zero_match_and_duplicate_match_on_complete_page_raise_parser_errors() -> None:
    """完整分页下零命中抛 ErpProductNotFoundError，重复命中抛 ErpProductAmbiguousError。"""
    def _empty(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, _ok_body([], total=0, pages=0, offset=0)

    with pytest.raises(ErpProductNotFoundError):
        ErpProductClient(_make_config(), http_sender=_empty).fetch_product("DEMO-MISSING")

    def _dup(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, _ok_body([_sample_item("DEMO-DUP"), _sample_item("DEMO-DUP")], total=2, pages=1, offset=0)

    with pytest.raises(ErpProductAmbiguousError):
        ErpProductClient(_make_config(), http_sender=_dup).fetch_product("DEMO-DUP")


def test_incomplete_pagination_returns_pending_verification_for_zero_or_single_hit() -> None:
    """分页不完整（total > len(items)、pages > 1 或缺 total）无法确认全局唯一时返回 pending_verification。"""
    # 1. total=10 但只返回 1 条（命中 1 条仍不能确认全局唯一）
    def _partial_hit(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, _ok_body([_sample_item("DEMO-SKU-001")], total=10, pages=2, offset=0)

    r1 = ErpProductClient(_make_config(), http_sender=_partial_hit).fetch_product("DEMO-SKU-001")
    assert r1.status is ErpProductQueryStatus.PENDING_VERIFICATION
    assert r1.pagination_complete is False
    assert r1.ready_for_replenishment is False
    assert r1.product is not None
    assert "无法确认全局唯一" in r1.message

    # 2. total=10 但当前页未命中，禁止断言不存在
    def _partial_miss(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, _ok_body([_sample_item("OTHER")], total=10, pages=2, offset=0)

    r2 = ErpProductClient(_make_config(), http_sender=_partial_miss).fetch_product("DEMO-SKU-001")
    assert r2.status is ErpProductQueryStatus.PENDING_VERIFICATION
    assert r2.pagination_complete is False
    assert r2.ready_for_replenishment is False
    assert r2.product is None
    assert "无法确认全局是否存在" in r2.message

    # 3. 缺失 total 字段无法确认分页是否完整
    def _missing_total(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, _ok_body([_sample_item("DEMO-SKU-001")], total=None, pages=None, offset=None)

    r3 = ErpProductClient(_make_config(), http_sender=_missing_total).fetch_product("DEMO-SKU-001")
    assert r3.status is ErpProductQueryStatus.PENDING_VERIFICATION
    assert r3.pagination_complete is False
    assert r3.ready_for_replenishment is False


def test_unknown_currency_returns_pending_verification_and_not_ready() -> None:
    """币种缺失时即使分页完整，仍标记 pending_verification 且不可直接用于补货计算。"""
    item = {k: v for k, v in _sample_item("DEMO-NO-CCY").items() if k != "official_attributes"}

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, _ok_body([item], total=1, pages=1, offset=0)

    res = ErpProductClient(_make_config(), http_sender=_sender).fetch_product("DEMO-NO-CCY")
    assert res.status is ErpProductQueryStatus.PENDING_VERIFICATION
    assert res.pagination_complete is True
    assert res.ready_for_replenishment is False
    assert res.product is not None and res.product.currency_status == "pending_verification"


@pytest.mark.parametrize("auth_status", [401, 403])
def test_auth_failure_raises_redacted_auth_error(auth_status: int) -> None:
    """401/403 抛出脱敏 ErpProductAuthError，不泄露 Token 或响应体。"""
    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return auth_status, f'{{"token":"{FAKE_TOKEN}"}}'.encode("utf-8")

    with pytest.raises(ErpProductAuthError, match=str(auth_status)) as exc_info:
        ErpProductClient(_make_config(), http_sender=_sender).fetch_product("DEMO-SKU-001")
    assert FAKE_TOKEN not in str(exc_info.value)


def test_timeout_redirect_tls_and_bad_status_line_are_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认传输层遇到超时、重定向、TLS 异常及 BadStatusLine 均脱敏拦截。"""

    class _FakeOpener:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def open(self, request: urllib.request.Request, timeout: float = 0):
            raise self._exc

    marker = "SYNTHETIC_PRODUCT_MARKER"
    for exc_obj, expected_kw in (
        (urllib.error.URLError(TimeoutError(f"{FAKE_TOKEN} {marker}")), "超时"),
        (urllib.error.URLError(ssl.SSLCertVerificationError(f"{FAKE_TOKEN} {marker}")), "TLS"),
        (http.client.BadStatusLine(f"{FAKE_TOKEN} {marker}"), "HTTP 协议"),
    ):
        monkeypatch.setattr(urllib.request, "build_opener", lambda *h, _e=exc_obj: _FakeOpener(_e))
        with pytest.raises(ErpProductNetworkError, match=expected_kw) as exc_info:
            ErpProductClient(_make_config()).fetch_product("DEMO-SKU-001")
        tb_text = "".join(traceback.format_exception(type(exc_info.value), exc_info.value, exc_info.value.__traceback__))
        assert FAKE_TOKEN not in str(exc_info.value)
        assert marker not in str(exc_info.value)
        assert marker not in tb_text
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    # 重定向被拦截
    handler = _ProductNoRedirectHandler()
    dummy_req = urllib.request.Request(f"{FAKE_BASE_URL}/api/v1/products", method="GET")
    with pytest.raises(ErpProductNetworkError, match="重定向") as e_redir:
        handler.redirect_request(dummy_req, None, 302, "Found", {}, "https://evil.example/leak")  # type: ignore[arg-type]
    assert "evil.example" not in str(e_redir.value)

    def _redir_sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 307, b""

    with pytest.raises(ErpProductNetworkError, match="重定向"):
        ErpProductClient(_make_config(), http_sender=_redir_sender).fetch_product("DEMO-SKU-001")


@pytest.mark.parametrize(
    "raw_body",
    [
        b"<html>bad gateway</html>",
        b'["not-an-object"]',
        b'{"items":[{"sku":"DEMO","cost":NaN}],"total":1}',
        b'{"items":[{"sku":"DEMO","cost":Infinity}],"total":1}',
        f'{{"error":"{FAKE_TOKEN}"}}'.encode("utf-8"),
    ],
)
def test_invalid_json_or_response_structure_is_rejected_without_leak(raw_body: bytes) -> None:
    """非法 JSON、非对象、NaN/Infinity 常量及缺 items 均拒绝且不泄露 Token 或原始响应。"""
    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, raw_body

    with pytest.raises(ErpProductResponseError) as exc_info:
        ErpProductClient(_make_config(), http_sender=_sender).fetch_product("DEMO")
    msg = str(exc_info.value)
    assert FAKE_TOKEN not in msg
    assert "html" not in msg


def test_invalid_config_and_target_sku_fail_before_request() -> None:
    """非 HTTPS、空白令牌、非法 page_limit 与空白目标 SKU 在请求前报错。"""
    with pytest.raises(ErpProductConfigError):
        _make_config(base_url="http://47.107.76.124/lingxing-erp")
    with pytest.raises(ErpProductConfigError):
        _make_config(access_token="   ")
    with pytest.raises(ErpProductConfigError):
        _make_config(page_limit=0)
    with pytest.raises(ErpProductConfigError):
        _make_config(page_limit=True)  # type: ignore[arg-type]

    called = {"count": 0}

    def _spy(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        called["count"] += 1
        return 200, b"{}"

    with pytest.raises(ErpProductConfigError):
        ErpProductClient(_make_config(), http_sender=_spy).fetch_product("   ")
    assert called["count"] == 0


@pytest.mark.parametrize(
    ("total", "page", "pages", "offset"),
    [
        (0, 1, 1, 0),   # total < len(items)：总数矛盾
        (2, 1, 1, 0),   # total > len(items)：分页未拉全
        (1, 2, 1, 0),   # page > pages：页码超出总页数
        (1, 0, 1, 0),   # 非正页码矛盾
        (1, 1, 0, 0),   # total=1 但 pages=0 矛盾
        (1, 2, 2, 0),   # page != 1 且 offset=0 矛盾
    ],
)
def test_pagination_count_or_page_contradiction_returns_pending_verification(
    total: int,
    page: int,
    pages: int,
    offset: int,
) -> None:
    """03-H-R4a：total != len(items) 或页码超出总页数/不一致时必须返回 pending_verification。"""
    payload = {"items": [_sample_item("DEMO-SKU-001")], "total": total, "page": page, "pages": pages, "offset": offset}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, raw

    res = ErpProductClient(_make_config(), http_sender=_sender).fetch_product("DEMO-SKU-001")
    assert res.status is ErpProductQueryStatus.PENDING_VERIFICATION
    assert res.pagination_complete is False
    assert res.ready_for_replenishment is False
    assert res.product is not None
    assert res.product.sku == "DEMO-SKU-001"


def test_pagination_contradiction_with_duplicate_matches_still_raises_ambiguous() -> None:
    """即使 total 与 len(items) 矛盾，若当前页已存在多条精确匹配仍必须拒绝。"""
    payload = {"items": [_sample_item("DEMO-DUP"), _sample_item("DEMO-DUP")], "total": 1, "page": 1, "pages": 1, "offset": 0}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, raw

    with pytest.raises(ErpProductAmbiguousError):
        ErpProductClient(_make_config(), http_sender=_sender).fetch_product("DEMO-DUP")

