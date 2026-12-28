"""三期 erp_data 通用只读 ERP 客户端单元测试（全离线、模拟 HTTP）。"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ecommerce_agent_platform.infrastructure.erp import readonly_client as rc
from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthConfig,
    ErpAuthError,
)
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ERP_READ_ENDPOINTS,
    HARD_SALES_ORDERS_MAX_RECORDS,
    ErpReadOnlyAuthError,
    ErpReadOnlyClient,
    ErpReadOnlyConfigError,
    ErpReadOnlyForbiddenError,
    ErpReadOnlyNetworkError,
    ErpReadOnlyResponseError,
)

BASE_URL = "https://erp.example.invalid/lingxing-erp"
FAKE_APP_ID = "fake-app-id-secret-xyz"
FAKE_APP_SECRET = "fake-app-secret-top-secret-999"
FAKE_TOKEN = "fake-bearer-token-do-not-leak-777"
FIXTURES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "erp_data" / "mock_erp_responses.json"


def _load_fixtures() -> dict[str, Any]:
    return json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _make_auth_config() -> ErpAuthConfig:
    return ErpAuthConfig(
        base_url=BASE_URL,
        app_id=FAKE_APP_ID,
        app_secret=FAKE_APP_SECRET,
        timeout_seconds=5.0,
    )


def _auth_ok_bytes() -> bytes:
    return _json_bytes({"code": 0, "data": {"access_token": FAKE_TOKEN}})


def test_allowlist_contains_all_25_readonly_endpoints() -> None:
    expected = {
        "health",
        "me",
        "products",
        "inventory",
        "stock_balances",
        "stock_transfers",
        "shipments",
        "suppliers",
        "supplier_quotes",
        "sales_orders",
        "replenishment",
        "purchase_orders",
        "approvals",
        "audit_logs",
        "inventory_aging",
        "dashboard",
        "sales_report",
        "exchange_rates",
        "exchange_rates_history",
        "commercial_invoices",
        "accounts_receivable",
        "accounts_payable",
        "ad_traffic",
        "ad_report",
        "sales_returns",
    }
    assert set(ERP_READ_ENDPOINTS.keys()) == expected
    assert len(ERP_READ_ENDPOINTS) == 25


@pytest.mark.parametrize(
    "forbidden",
    [
        "",
        "   ",
        "/api/v1/purchase-orders/create",
        "/api/v1/purchase-orders/123/submit",
        "/api/v1/purchase-orders/123/place-order",
        "/api/v1/products/update",
        "/api/v1/approvals/1/approve",
        "/api/auth-server/oauth/access-token",
        "/api/v1/products?limit=1",
        "/api/v1/../health",
        "https://evil.example.invalid/api/health",
        "unknown_dataset",
    ],
)
def test_forbidden_paths_rejected_before_http(forbidden: str) -> None:
    calls = 0

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        nonlocal calls
        calls += 1
        return 200, b"{}"

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    with pytest.raises(ErpReadOnlyForbiddenError):
        client.get_json(forbidden)
    assert calls == 0


def test_health_no_auth_and_me_reuses_auth_client_once() -> None:
    fixtures = _load_fixtures()
    seen: list[tuple[str, str, str | None]] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname is True
        auth_header = req.get_header("Authorization")
        seen.append((req.get_method(), req.full_url, auth_header))
        if req.full_url.endswith("/api/health"):
            return 200, _json_bytes(fixtures["health"])
        if req.full_url.endswith("/api/auth-server/oauth/access-token"):
            return 200, _auth_ok_bytes()
        if req.full_url.endswith("/api/v1/me"):
            return 200, _json_bytes(fixtures["me"])
        raise AssertionError(f"unexpected URL: {req.full_url}")

    client = ErpReadOnlyClient(auth_config=_make_auth_config(), http_sender=sender)
    health = client.check_health()
    assert health["status"] == "ok"

    me1 = client.get_me()
    me2 = client.get_me()
    assert me1["username"] == "demo_reader"
    assert me2["tenant_id"] == "T-DEMO-01"

    assert seen[0] == ("GET", f"{BASE_URL}/api/health", None)
    assert seen[1][0] == "POST"
    assert seen[1][1] == f"{BASE_URL}/api/auth-server/oauth/access-token"
    assert seen[2] == ("GET", f"{BASE_URL}/api/v1/me", f"Bearer {FAKE_TOKEN}")
    assert seen[3] == ("GET", f"{BASE_URL}/api/v1/me", f"Bearer {FAKE_TOKEN}")
    assert FAKE_TOKEN not in repr(client)


def test_auth_failure_blocks_protected_request() -> None:
    paths_called: list[str] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        paths_called.append(req.full_url)
        if req.full_url.endswith("/api/auth-server/oauth/access-token"):
            return 200, _json_bytes({"code": 500, "message": f"bad {FAKE_APP_SECRET}"})
        raise AssertionError("protected endpoint must not be called when auth fails")

    client = ErpReadOnlyClient(auth_config=_make_auth_config(), http_sender=sender)
    with pytest.raises(ErpReadOnlyAuthError) as exc_info:
        client.get_me()
    msg = str(exc_info.value)
    assert FAKE_APP_SECRET not in msg
    assert FAKE_APP_ID not in msg
    assert paths_called == [f"{BASE_URL}/api/auth-server/oauth/access-token"]


def test_me_rejects_boolean_or_nonzero_code() -> None:
    def sender_bool(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, _json_bytes({"code": False, "data": {}})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender_bool)
    with pytest.raises(ErpReadOnlyResponseError):
        client.get_me()


@pytest.mark.parametrize(
    "raised, expected_exc",
    [
        (ssl.SSLCertVerificationError(f"cert bad {FAKE_TOKEN}"), ErpReadOnlyNetworkError),
        (TimeoutError(f"timeout {FAKE_APP_SECRET}"), ErpReadOnlyNetworkError),
        (http.client.BadStatusLine(f"LEAK-{FAKE_TOKEN}"), ErpReadOnlyNetworkError),
        (urllib.error.URLError(ssl.SSLCertVerificationError(f"LEAK-{FAKE_TOKEN}")), ErpReadOnlyNetworkError),
    ],
)
def test_default_send_sanitizes_network_and_tls_errors(
    monkeypatch: pytest.MonkeyPatch,
    raised: BaseException,
    expected_exc: type[Exception],
) -> None:
    class _FailingOpener:
        def open(self, req: urllib.request.Request, timeout: float) -> Any:
            raise raised

    monkeypatch.setattr(urllib.request, "build_opener", lambda *args, **kwargs: _FailingOpener())
    ctx = ssl.create_default_context()
    req = urllib.request.Request(f"{BASE_URL}/api/v1/products", headers={"Authorization": f"Bearer {FAKE_TOKEN}"})

    with pytest.raises(expected_exc) as exc_info:
        rc._default_send(req, timeout=3.0, ssl_context=ctx)

    err = exc_info.value
    assert FAKE_TOKEN not in str(err)
    assert FAKE_APP_SECRET not in str(err)
    assert err.__cause__ is None


@pytest.mark.parametrize("status_code, expected_exc", [(302, ErpReadOnlyNetworkError), (401, ErpReadOnlyAuthError), (403, ErpReadOnlyAuthError), (502, ErpReadOnlyResponseError)])
def test_http_status_error_mapping(status_code: int, expected_exc: type[Exception]) -> None:
    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return status_code, f"secret={FAKE_TOKEN}".encode("utf-8")

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    with pytest.raises(expected_exc) as exc_info:
        client.get_json("products")
    assert FAKE_TOKEN not in str(exc_info.value)


def test_decimal_precision_and_nan_rejection() -> None:
    def sender_dec(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, b'{"items":[{"sku":"SKU-01","cost":19.95,"updated_at":"2026-09-30T10:00:00+08:00"}],"total":1}'

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender_dec)
    raw = client.get_json("products", {"sku_key": "SKU-01"})
    assert isinstance(raw["items"][0]["cost"], Decimal)
    assert raw["items"][0]["cost"] == Decimal("19.95")

    env = client.read_dataset("products", {"sku_key": "SKU-01"})
    assert env["status"] == "ok"
    assert env["data"][0]["cost"] == "19.95"
    assert isinstance(env["data"][0]["cost"], str)
    assert env["meta"]["is_mock"] is False
    assert env["meta"]["updated_at"] == "2026-09-30T10:00:00+08:00"

    def sender_nan(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, b'{"items":[{"cost":NaN}],"total":1}'

    nan_client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender_nan)
    with pytest.raises(ErpReadOnlyResponseError):
        nan_client.get_json("products")


def test_naive_timestamp_not_guessed() -> None:
    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, b'{"items":[{"sku":"S1","updated_at":"2026-09-30T10:00:00"}],"total":1}'

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    env = client.read_dataset("products")
    assert env["meta"]["updated_at"] is None


def test_store_id_filter_mapping_preserves_leading_zeros_and_case() -> None:
    captured: list[dict[str, list[str]]] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        parsed = urllib.parse.urlparse(req.full_url)
        captured.append(urllib.parse.parse_qs(parsed.query))
        return 200, _json_bytes({"items": [], "total": 0})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    client.read_dataset("inventory", {"sku_key": "00AbC", "store_id": "001", "warehouse_id": "WH-01"})
    client.read_dataset("shipments", {"sku_key": "00AbC", "store_id": "001", "warehouse_id": "WH-01"})

    assert captured[0]["sku"] == ["00AbC"]
    assert captured[0]["match"] == ["exact"]
    assert captured[0]["store_id"] == ["001"]
    assert captured[0]["warehouse_name"] == ["WH-01"]

    assert captured[1]["sku"] == ["00AbC"]
    assert captured[1]["store_name"] == ["001"]
    assert captured[1]["warehouse_name"] == ["WH-01"]


def test_pagination_complete_and_partial_detection() -> None:
    # 多页完整读取
    def sender_complete(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
        offset = int(qs["offset"][0])
        if offset == 0:
            return 200, _json_bytes({"items": [{"id": 1}, {"id": 2}], "total": 3, "page": 1, "pages": 2})
        return 200, _json_bytes({"items": [{"id": 3}], "total": 3, "page": 2, "pages": 2})

    c1 = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender_complete)
    r1 = c1.fetch_paginated("products", limit=2, max_pages=5, max_records=10)
    assert r1.completeness == "complete"
    assert len(r1.items) == 3
    assert r1.pages_fetched == 2

    # 达到 max_records → partial
    r2 = c1.fetch_paginated("products", limit=2, max_pages=5, max_records=2)
    assert r2.completeness == "partial"
    assert len(r2.items) == 2

    # page > pages 矛盾 → partial
    def sender_bad_page(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, _json_bytes({"items": [{"id": 1}], "total": 1, "page": 3, "pages": 1})

    c2 = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender_bad_page)
    r3 = c2.read_dataset("products")
    assert r3["status"] == "pending_verification"
    assert r3["meta"]["completeness"] == "partial"
    assert r3["reason_code"] == "partial_pagination"

    # 缺 total → partial
    def sender_no_total(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, _json_bytes({"items": [{"id": 1}]})

    c3 = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender_no_total)
    r4 = c3.fetch_paginated("products")
    assert r4.completeness == "partial"


def test_sales_orders_requires_narrow_filter_and_caps_max_records() -> None:
    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, _json_bytes({"items": [], "total": 0})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset("sales_orders", {})
    with pytest.raises(ErpReadOnlyConfigError):
        client.fetch_paginated(
            "sales_orders",
            params={"sku_key": "DEMO-01"},
            max_records=HARD_SALES_ORDERS_MAX_RECORDS + 1,
        )
    env = client.read_dataset("sales_orders", {"sku_key": "DEMO-01", "start_date": "2026-09-01", "end_date": "2026-09-30"})
    assert env["status"] == "ok"
    assert env["meta"]["completeness"] == "complete"


def test_sales_orders_sku_filter_is_applied_to_order_items_locally() -> None:
    upstream_rows = [
        {
            "order_sn": "ORDER-1",
            "item_list": [
                {"sku": "TARGET-SKU", "quantity": 2},
                {"sku": "OTHER-SKU", "quantity": 9},
            ],
        },
        {"order_sn": "ORDER-2", "item_list": [{"sku": "OTHER-SKU", "quantity": 4}]},
    ]

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        # 模拟 ERP 接受 sku 参数但仍返回整个日期范围的订单。
        return 200, _json_bytes({"items": upstream_rows, "total": len(upstream_rows)})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    result = client.read_dataset(
        "sales_orders",
        {"sku_key": "TARGET-SKU", "start_date": "2026-09-01", "end_date": "2026-09-30"},
    )

    assert result["status"] == "ok"
    assert result["meta"]["sku_filter_applied"] is True
    assert result["meta"]["upstream_total"] == 2
    assert result["meta"]["total"] == 1
    assert len(result["data"]) == 1
    assert result["data"][0]["order_sn"] == "ORDER-1"
    assert result["data"][0]["item_list"] == [{"sku": "TARGET-SKU", "quantity": 2}]


def test_sales_orders_sku_filter_marks_unidentifiable_lines_pending() -> None:
    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, _json_bytes({"items": [{"order_sn": "ORDER-1", "item_list": [{"quantity": 2}]}], "total": 1})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    result = client.read_dataset(
        "sales_orders",
        {"sku_key": "TARGET-SKU", "start_date": "2026-09-01", "end_date": "2026-09-30"},
    )

    assert result["status"] == "pending_verification"
    assert result["reason_code"] == "sales_orders_sku_filter_unverified"
    assert result["meta"]["completeness"] == "partial"
    assert result["meta"]["total"] is None
    assert result["data"] == []


def test_read_dataset_rejects_boolean_limit_and_invalid_ca_bundle() -> None:
    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, _json_bytes({"items": [], "total": 0})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, http_sender=sender)
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset("products", {"limit": True})

    with pytest.raises(ErpReadOnlyConfigError):
        ErpReadOnlyClient(base_url=BASE_URL, access_token=FAKE_TOKEN, ca_bundle="Z:/does/not/exist/ca.pem")
