"""三期 erp_data 单 SKU 端到端离线集成测试（DataService → calculate_replenishment）。"""

from __future__ import annotations

import json
import ssl
import urllib.parse
import urllib.request
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.infrastructure.database.service import DataService
from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ErpReadOnlyClient,
    ErpReadOnlyNetworkError,
)
from ecommerce_agent_platform.infrastructure.erp.replenishment_bridge import (
    run_single_sku_replenishment_from_data_service,
)

BASE_URL = "https://erp.example.invalid/lingxing-erp"
FIXTURES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "erp_data" / "mock_erp_responses.json"


def _load_fixtures() -> dict[str, Any]:
    return json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _build_30d_complete_orders(sku: str, store_id: str) -> dict[str, Any]:
    start = date(2026, 9, 1)
    items: list[dict[str, Any]] = []
    for offset in range(30):
        day = start + timedelta(days=offset)
        items.append(
            {
                "id": 10000 + offset,
                "order_sn": f"ORD-{offset:03d}",
                "platform": "Amazon",
                "store_name": store_id,
                "status_text": "已完成",
                "order_time": f"{day.isoformat()}T12:00:00+08:00",
                "currency": "USD",
                "amount": 200.0,
                "is_campaign_peak": False,
                "is_stockout": False,
                "item_list": [{"sku": sku, "quantity": 10, "unit_price": 20.0}],
                "updated_at": f"{day.isoformat()}T23:00:00+08:00",
            }
        )
    return {"items": items, "total": len(items), "limit": 100, "offset": 0, "page": 1, "pages": 1}


def _make_complete_sender(fixtures: dict[str, Any], *, sales_override: dict[str, Any] | None = None) -> Any:
    orders_payload = (
        sales_override
        if sales_override is not None
        else _build_30d_complete_orders("DEMO-SKU-001", "001")
    )

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        parsed = urllib.parse.urlparse(req.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        if path.endswith("/api/v1/products"):
            return 200, _json_bytes(fixtures["products_complete_cny"])
        if path.endswith("/api/v1/inventory"):
            scope = qs.get("inventory_scope", [""])[0]
            if scope == "local":
                return 200, _json_bytes(fixtures["inventory_local"])
            if scope == "fba":
                return 200, _json_bytes(fixtures["inventory_fba"])
            raise AssertionError(f"unexpected scope: {scope}")
        if path.endswith("/api/v1/stock/balances"):
            return 200, _json_bytes(fixtures["stock_balances"])
        if path.endswith("/api/v1/shipments"):
            return 200, _json_bytes(fixtures["shipments_complete"])
        if path.endswith("/api/v1/sales-orders"):
            return 200, _json_bytes(orders_payload)
        if path.endswith("/api/v1/supplier-quotes"):
            return 200, _json_bytes(fixtures["supplier_quotes"])
        raise AssertionError(f"unexpected path: {path}")

    return sender


def test_complete_verified_single_sku_calls_calculate_replenishment(tmp_path: Path) -> None:
    fixtures = _load_fixtures()
    store = SqliteDataStore(tmp_path / "integration.sqlite3")
    try:
        client = ErpReadOnlyClient(
            base_url=BASE_URL,
            access_token="fake-token",
            http_sender=_make_complete_sender(fixtures),
        )
        svc = DataService(erp_client=client, sqlite_store=store)

        res = run_single_sku_replenishment_from_data_service(
            svc,
            sku_key="DEMO-SKU-001",
            store_id="001",
            warehouse_id="WH-CN-01",
            as_of=date(2026, 9, 30),
            start_date="2026-09-01",
            end_date="2026-09-30",
            safety_days=7,
            budget_cny=Decimal("10000.00"),
            mode="erp",
            use_cache=True,
        )

        assert res["status"] == "ok"
        assert res["is_mock"] is False
        assert res["missing_fields"] == []
        calc = res["calculation"]
        assert calc is not None
        assert calc.suggested_qty == 240
        assert calc.cargo_value_cny == Decimal("4800.00")
        assert calc.on_hand_available == 20
        assert calc.fba_available == 10
        assert calc.effective_in_transit == 20  # SHP-01 25-5=20 计入；SHP-02 晚于 2026-10-21 排除
        assert calc.reserved == 13  # local(25-20=5) + fba(18-10=8)
        assert calc.unavailable == 10  # defective(6) + unavailable_other(4)

        # supplier_quotes 仅取 enabled=True 的最新版本 v2（排除 v1 和 disabled v3）
        quotes = res["supplier_quotes_selected"]
        assert len(quotes) == 1
        assert quotes[0]["quote_no"] == "Q-A-2"
        assert quotes[0]["version"] == 2
        assert quotes[0]["unit_price"] == "20.0"

        # 所有 7 次读取均留下 provenance 与审计记录
        assert len(res["sources"]) == 7
        assert all(s["is_mock"] is False and s["mode"] == "erp" for s in res["sources"])
        assert len(store.list_audit(mode="erp")) == 7
    finally:
        store.close()


def test_real_schema_missing_fields_honestly_returns_pending_verification() -> None:
    fixtures = _load_fixtures()

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        path = urllib.parse.urlparse(req.full_url).path
        if path.endswith("/api/v1/products"):
            return 200, _json_bytes(fixtures["products_real_schema"])
        if path.endswith("/api/v1/inventory"):
            return 200, _json_bytes({"items": [], "total": 0})
        if path.endswith("/api/v1/stock/balances"):
            return 200, _json_bytes({"items": [], "total": 0})
        if path.endswith("/api/v1/shipments"):
            return 200, _json_bytes(fixtures["shipments_real_schema"])
        if path.endswith("/api/v1/sales-orders"):
            return 200, _json_bytes(fixtures["sales_orders_real_schema"])
        if path.endswith("/api/v1/supplier-quotes"):
            return 200, _json_bytes({"items": [], "total": 0})
        raise AssertionError(f"unexpected path: {path}")

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token="fake-token", http_sender=sender)
    svc = DataService(erp_client=client)

    res = run_single_sku_replenishment_from_data_service(
        svc,
        sku_key="DEMO-SKU-RAW",
        store_id="001",
        warehouse_id="WH-CN-01",
        as_of=date(2026, 9, 30),
        start_date="2026-09-01",
        end_date="2026-09-30",
        safety_days=7,
        budget_cny=Decimal("10000.00"),
        mode="erp",
    )

    assert res["status"] == "pending_verification"
    assert res["calculation"] is None
    assert res["is_mock"] is False
    missing = res["missing_fields"]
    # 绝不默认 CNY、绝不伪造布尔标记或 listed_on、绝不伪造货件总数
    assert any("币种" in m for m in missing)
    assert "shipments.quantity" in missing
    assert "sales_orders.is_campaign_peak" in missing
    assert "sales_orders.is_stockout" in missing
    assert "sales_orders.listed_on" in missing


def test_partial_sales_orders_pagination_blocks_calculation() -> None:
    fixtures = _load_fixtures()
    base_orders = _build_30d_complete_orders("DEMO-SKU-001", "001")
    # 声称 total=50 但仅返回 30 条（模拟未完整翻页）
    partial_orders = dict(base_orders, total=50)
    client = ErpReadOnlyClient(
        base_url=BASE_URL,
        access_token="fake-token",
        http_sender=_make_complete_sender(fixtures, sales_override=partial_orders),
    )
    svc = DataService(erp_client=client)

    res = run_single_sku_replenishment_from_data_service(
        svc,
        sku_key="DEMO-SKU-001",
        store_id="001",
        warehouse_id="WH-CN-01",
        as_of=date(2026, 9, 30),
        start_date="2026-09-01",
        end_date="2026-09-30",
        safety_days=7,
        budget_cny=Decimal("10000.00"),
        mode="erp",
    )
    assert res["status"] == "pending_verification"
    assert res["calculation"] is None
    assert "sales_orders.completeness:partial" in res["missing_fields"]


def test_erp_network_error_stops_without_mock_fallback() -> None:
    def failing_sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        raise ErpReadOnlyNetworkError("ERP 只读请求 TLS 证书或主机名校验失败")

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token="fake-token", http_sender=failing_sender)
    svc = DataService(erp_client=client)

    res = run_single_sku_replenishment_from_data_service(
        svc,
        sku_key="DEMO-SKU-001",
        store_id="001",
        warehouse_id="WH-CN-01",
        as_of=date(2026, 9, 30),
        start_date="2026-09-01",
        end_date="2026-09-30",
        safety_days=7,
        budget_cny=Decimal("10000.00"),
        mode="erp",
    )
    assert res["status"] == "error"
    assert res["is_mock"] is False
    assert res["reason_code"] == "erp_network_error"
    assert res["calculation"] is None


def test_shipments_never_copy_eta_to_available_date() -> None:
    from ecommerce_agent_platform.infrastructure.erp.replenishment_bridge import _parse_shipments

    missing: list[str] = []
    parsed = _parse_shipments(
        [
            {
                "shipment_id": "SHP-NO-AVAIL",
                "sku": "DEMO-SKU-001",
                "store_id": "001",
                "warehouse_name": "WH-CN-01",
                "quantity": 20,
                "received_qty": 0,
                "status": "confirmed",
                "expected_arrival_date": "2026-10-18",
            }
        ],
        sku_key="DEMO-SKU-001",
        warehouse_id="WH-CN-01",
        missing_fields=missing,
    )
    assert len(parsed) == 1
    assert parsed[0].estimated_arrival_date == date(2026, 10, 18)
    assert parsed[0].available_date is None
    assert missing == []
