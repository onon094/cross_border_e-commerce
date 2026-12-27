from __future__ import annotations

import json
import ssl
import urllib.parse
import urllib.request
from datetime import date
from typing import Any

import pytest

from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ErpReadOnlyClient,
    ErpReadOnlyConfigError,
)
from ecommerce_agent_platform.interface.web.adapters.envelope import envelope
from ecommerce_agent_platform.interface.web.adapters.gateway import DataGateway, _erp_params
from ecommerce_agent_platform.interface.web.module_data import _ad_read_filters, _profit_bundle, profit_from_mode


BASE_URL = "https://erp.example"


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value).encode("utf-8")


def _client(sender):
    return ErpReadOnlyClient(base_url=BASE_URL, access_token="test-token", http_sender=sender)


def test_ad_window_builds_narrow_dates_only_for_erp_reads() -> None:
    erp_filters = _ad_read_filters({"mode": "erp", "store_id": "S01", "window": "7"})
    start = date.fromisoformat(erp_filters["start_date"])
    end = date.fromisoformat(erp_filters["end_date"])
    assert (end - start).days == 6
    assert erp_filters["store_id"] == "S01"
    assert "start_date" not in _ad_read_filters({"mode": "import", "window": "7"})


def test_report_endpoints_drop_pagination_and_keep_summary_data() -> None:
    service_calls: list[tuple[str, dict[str, Any]]] = []

    class SummaryService:
        def read(self, dataset, filters, mode, **_kwargs):
            service_calls.append((dataset, dict(filters or {})))
            return {
                "status": "ok",
                "data": {
                    "summary": {"revenue": "125.00"},
                    "source_count": 1,
                    "metrics": {"orders": 3},
                },
                "meta": {
                    "source": "erp:/api/v1/sales-report",
                    "completeness": "partial",
                    "missing_fields": ["store_id", "store_id"],
                },
            }

    gateway = DataGateway(data_service=SummaryService())
    result = gateway.read("sales_report", {"limit": 50, "offset": 100}, "erp")

    assert result["data"][0]["summary"] == {"revenue": "125.00"}
    assert result["data"][0]["source_count"] == 1
    assert service_calls == [("sales_report", {})]
    assert result["meta"]["completeness"] == "partial"
    assert result["meta"]["missing_fields"] == ["store_id"]
    assert _erp_params({"limit": 20, "offset": 5, "store_id": "S01"}, dataset="sales_report") == {}
    assert _erp_params({"limit": 20, "offset": 5}, dataset="ad_report") == {}

    captured: list[str] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        captured.append(req.full_url)
        return 200, _json_bytes({"summary": {"revenue": "125.00"}, "source_count": 1, "metrics": {"orders": 3}})

    direct = _client(sender).read_dataset(
        "sales_report",
        {"store_id": "S01", "start_date": "2026-12-01", "end_date": "2026-12-15", "limit": 50, "offset": 100},
    )
    assert urllib.parse.urlsplit(captured[0]).query == ""
    assert direct["data"]["summary"]["revenue"] == "125.00"


def test_endpoint_specific_store_filters_and_high_volume_scope_guards() -> None:
    captured: list[dict[str, list[str]]] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        captured.append(urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query))
        return 200, _json_bytes({"items": [], "total": 0})

    client = _client(sender)
    client.read_dataset(
        "sales_orders",
        {"store_id": "S01", "sku_key": "SKU-1", "start_date": "2026-12-01", "end_date": "2026-12-31"},
    )
    client.read_dataset(
        "ad_traffic",
        {"store_id": "S01", "sku_key": "SKU-1", "start_date": "2026-12-01", "end_date": "2026-12-31"},
    )

    assert captured[0]["store_name"] == ["S01"]
    assert captured[0]["sku"] == ["SKU-1"]
    assert captured[1]["sku"] == ["SKU-1"]
    assert "store_name" not in captured[1] and "store_id" not in captured[1]
    assert "date_from" in captured[1] and "date_to" in captured[1]

    before = len(captured)
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset("accounts_receivable", {})
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset(
            "exchange_rates_history",
            {"start_date": "2026-12-01", "end_date": "2027-01-02"},
        )
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset("sales_orders", {"store_id": "S01"})
    assert len(captured) == before

    with pytest.raises(ErpReadOnlyConfigError):
        client.get_json("sales_orders", {"limit": 20, "offset": 0, "store_id": "S01"})
    with pytest.raises(ErpReadOnlyConfigError):
        client.get_json("sales_orders", {
            "limit": 501,
            "offset": 0,
            "store_id": "S01",
            "start_date": "2026-12-01",
            "end_date": "2026-12-15",
        })
    client.get_json("sales_orders", {
        "limit": 20,
        "offset": 0,
        "store_id": "S01",
        "start_date": "2026-12-01",
        "end_date": "2026-12-15",
    })
    assert captured[-1]["limit"] == ["20"]
    assert captured[-1]["offset"] == ["0"]


def test_pagination_has_hard_page_row_and_page_size_caps() -> None:
    calls: list[str] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        calls.append(req.full_url)
        return 200, _json_bytes({"items": [], "total": 0})

    client = _client(sender)
    with pytest.raises(ErpReadOnlyConfigError):
        client.fetch_paginated("products", max_pages=11)
    with pytest.raises(ErpReadOnlyConfigError):
        client.fetch_paginated("products", max_records=5001)
    with pytest.raises(ErpReadOnlyConfigError):
        client.fetch_paginated("products", limit=501)
    assert calls == []


def test_fx_aliases_are_canonical_without_invented_currency_defaults() -> None:
    gateway = DataGateway()
    normalized, missing = gateway._normalize(
        "exchange_rates_history",
        [
            {"base_currency": "EUR", "quote_currency": "USD", "rate": "1.07", "effective_date": "2026-12-20"},
            {"rate": "2.0", "effective_date": "2026-12-21"},
        ],
        source="erp:/api/v1/exchange-rates/history",
        is_mock=False,
    )

    assert normalized[0]["from_currency"] == "EUR"
    assert normalized[0]["to_currency"] == "USD"
    assert normalized[0]["fx_rate"] == "1.07"
    assert normalized[0]["fx_date"] == "2026-12-20"
    assert normalized[1]["from_currency"] is None
    assert normalized[1]["to_currency"] is None
    assert {"from_currency", "to_currency"}.issubset(set(missing))


def test_returns_preserve_raw_nested_fields_and_do_not_treat_state_as_stage() -> None:
    gateway = DataGateway()
    normalized, missing = gateway._normalize(
        "sales_returns",
        [{
            "event_id": "R-1",
            "state": "received",
            "wid": "WH-01",
            "returned_units": 2,
            "application_units": 3,
            "item_list": [{"sku": "SKU-1", "qty": 2}],
            "quality_list": [{"grade": "A"}],
            "events": [{"event": "received"}],
        }],
        source="erp:/api/v1/sales-returns",
        is_mock=False,
    )

    row = normalized[0]
    assert row["state"] == "received"
    assert row["stage"] is None
    assert row["warehouse_id"] == "WH-01"
    assert row["item_list"] == [{"sku": "SKU-1", "qty": 2}]
    assert row["quality_list"] == [{"grade": "A"}]
    assert row["events"] == [{"event": "received"}]
    assert "returned_units" not in missing
    assert "application_units" not in missing
    assert "stage" in missing


def test_profit_scope_is_required_before_reads_and_partial_sources_block_analysis(monkeypatch) -> None:
    class GatewaySpy:
        def __init__(self, *, pending=False, order_data=None):
            self.calls = []
            self.pending = pending
            self.order_data = order_data or []

        def read(self, dataset, filters, mode):
            self.calls.append((dataset, dict(filters), mode))
            status = "pending_verification" if self.pending and dataset == "ad_traffic" else "ok"
            data = self.order_data if dataset == "sales_orders" else []
            return envelope(
                status=status,
                data=data,
                mode="erp",
                source=f"erp:{dataset}",
                completeness="complete",
                is_mock=False,
                missing_fields=[],
            )

    unscoped_gateway = GatewaySpy()
    monkeypatch.setattr("ecommerce_agent_platform.interface.web.module_data.get_gateway", lambda: unscoped_gateway)
    no_scope = profit_from_mode({"mode": "erp", "store_id": "S01"}, lambda _params: {})
    assert no_scope["status"] == "error"
    assert no_scope["reason_code"] == "profit_filter_required"
    assert no_scope["recommendations_blocked"] is True
    assert unscoped_gateway.calls == []

    partial_gateway = GatewaySpy(pending=True)
    monkeypatch.setattr("ecommerce_agent_platform.interface.web.module_data.get_gateway", lambda: partial_gateway)
    monkeypatch.setattr(
        "ecommerce_agent_platform.interface.web.module_data._profit_bundle",
        lambda *_args, **_kwargs: pytest.fail("partial ERP data must not reach profit analysis"),
    )
    result = profit_from_mode(
        {
            "mode": "erp",
            "store_id": "S01",
            "start_date": "2026-12-01",
            "end_date": "2026-12-15",
        },
        lambda _params: {},
    )
    assert result["status"] == "pending_verification"
    assert result["reconciled"] is False
    assert result["recommendations_blocked"] is True
    assert "ad_traffic" in result["incomplete_sources"]

    row_gateway = GatewaySpy(order_data=[{
        "order_id": "O-1",
        "store_id": "S01",
        "sku_key": "SKU-1",
        "business_date": "2026-12-01",
        "currency": "USD",
        "qty": 1,
        "list_amount": "12.00",
        "discount_amount": "0.00",
        "collected_amount": "12.00",
        "cogs_amount": "4.00",
        "cogs_currency": "USD",
        "platform_fee": "1.00",
        # fulfillment_fee intentionally omitted
    }])
    monkeypatch.setattr("ecommerce_agent_platform.interface.web.module_data.get_gateway", lambda: row_gateway)
    result = profit_from_mode(
        {
            "mode": "erp",
            "store_id": "S01",
            "start_date": "2026-12-01",
            "end_date": "2026-12-15",
        },
        lambda _params: {},
    )
    assert result["status"] == "pending_verification"
    assert "profit_row_fields" in result["incomplete_sources"]
    assert "sales_orders.fulfillment_fee" in result["meta"]["missing_fields"]


def test_aggregate_ad_spend_is_not_assigned_to_first_order() -> None:
    bundle = _profit_bundle(
        orders={"data": [
            {"order_id": "O-1", "store_id": "S01", "sku_key": "SKU-1", "business_date": "2026-12-01", "currency": "USD", "qty": 1, "ad_fee": None},
            {"order_id": "O-2", "store_id": "S01", "sku_key": "SKU-2", "business_date": "2026-12-02", "currency": "USD", "qty": 1, "ad_fee": "4.25"},
        ]},
        returns={"data": []},
        fx={"data": []},
        ads={"data": [{"currency": "USD", "spend": "99.00"}]},
        settlements={"data": []},
        mode="erp",
    )

    assert bundle.orders[0].ad_fee is None
    assert str(bundle.orders[1].ad_fee) == "4.25"
