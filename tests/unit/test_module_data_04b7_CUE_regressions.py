"""04B7_CUE 回归：ERP 参数、汇率/退货映射与广告费未分摊口径。"""

from __future__ import annotations

import json
import ssl
import urllib.parse
import urllib.request
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from ecommerce_agent_platform.infrastructure.erp import readonly_client as rc
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ErpReadOnlyClient,
    ErpReadOnlyConfigError,
)
from ecommerce_agent_platform.interface.web.adapters.gateway import DataGateway
from ecommerce_agent_platform.interface.web import module_data

BASE_URL = "https://erp.example.invalid/lingxing-erp"
TOKEN = "test-token"


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_non_paginated_report_omits_pagination_and_preserves_summary() -> None:
    class Service:
        filters: dict[str, Any] | None = None

        def read(self, dataset, filters, mode, **kwargs):
            assert dataset == "sales_report"
            assert mode == "erp"
            self.filters = dict(filters)
            return {
                "status": "ok",
                "data": {"source_count": 2, "metrics": {"sales": "100.00"}, "summary": {"orders": 2}},
                "meta": {"source": "erp:/api/v1/sales-report", "missing_fields": ["store_id", "store_id"]},
            }

    service = Service()
    result = DataGateway(data_service=service).read(
        "sales_report", {"limit": 50, "offset": 0, "store_id": "S-01"}, mode="erp"
    )

    assert service.filters == {"store_id": "S-01"}
    assert result["data"] == [{"source_count": 2, "metrics": {"sales": "100.00"}, "summary": {"orders": 2}}]
    assert result["meta"]["missing_fields"] == ["store_id"]


def test_readonly_endpoint_allowlists_drop_unknown_store_and_report_pagination() -> None:
    report_spec = rc.ERP_READ_ENDPOINTS["sales_report"]
    assert rc._translate_filters_to_erp_params(
        report_spec,
        {"store_id": "S-01", "sku_key": "SKU-1", "limit": 50, "offset": 0},
    ) == {}

    ad_spec = rc.ERP_READ_ENDPOINTS["ad_traffic"]
    assert rc._translate_filters_to_erp_params(
        ad_spec,
        {"store_id": "S-01", "sku_key": "SKU-1", "start_date": "2026-12-01", "end_date": "2026-12-15"},
    ) == {"sku": "SKU-1", "date_from": "2026-12-01", "date_to": "2026-12-15"}


def test_readonly_client_preserves_non_paginated_report_object() -> None:
    seen: list[str] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        seen.append(req.full_url)
        return 200, _json_bytes({"source_count": 3, "metrics": {"sales": 120}, "summary": {"orders": 3}})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=TOKEN, http_sender=sender)
    result = client.read_dataset("sales_report", {"store_id": "S-01", "limit": 50, "offset": 0})

    assert result["status"] == "ok"
    assert result["data"] == {"source_count": 3, "metrics": {"sales": 120}, "summary": {"orders": 3}}
    assert seen == [f"{BASE_URL}/api/v1/sales-report"]


def test_fx_normalization_uses_observed_fields_without_inventing_currency_pair() -> None:
    rows, missing = DataGateway()._normalize(
        "exchange_rates_history",
        [
            {"base_currency": "USD", "quote_currency": "CNY", "rate": "7.1234", "effective_date": "2026-12-15"},
            {"base_currency": "EUR", "quote_currency": "USD", "rate": "1.08", "effective_date": "2026-12-15"},
        ],
        source="erp:/api/v1/exchange-rates/history",
        is_mock=False,
    )

    assert missing == []
    assert rows[0]["from_currency"] == "USD"
    assert rows[0]["to_currency"] == "CNY"
    assert rows[0]["fx_rate"] == "7.1234"
    assert rows[0]["fx_date"] == date(2026, 12, 15).isoformat()
    assert rows[0]["fx_direction"] is None
    assert rows[1]["from_currency"] == "EUR"
    assert rows[1]["to_currency"] == "USD"
    assert rows[1]["fx_direction"] is None


def test_returns_normalization_preserves_real_state_and_nested_evidence() -> None:
    item_list = [{"sku": "SKU-1", "qty": 1}]
    quality_list = [{"grade": "damaged"}]
    events = [{"event": "received", "at": "2026-12-15"}]
    rows, _missing = DataGateway()._normalize(
        "sales_returns",
        [{"id": "R-1", "state": "received", "wid": "WH-01", "returned_units": 2,
          "application_units": 3, "item_list": item_list, "quality_list": quality_list, "events": events}],
        source="erp:/api/v1/sales-returns",
        is_mock=False,
    )

    assert rows[0]["stage"] is None
    assert rows[0]["state"] == "received"
    assert rows[0]["warehouse_id"] == "WH-01"
    assert rows[0]["item_list"] == item_list
    assert rows[0]["quality_list"] == quality_list
    assert rows[0]["events"] == events
    assert "stage" in _missing
    assert "returned_units" not in _missing
    assert "application_units" not in _missing


def test_high_volume_reads_require_scope_and_map_exact_order_filter() -> None:
    requested: list[dict[str, list[str]]] = []

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        requested.append(urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query))
        return 200, _json_bytes({"items": [], "total": 0})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=TOKEN, http_sender=sender)
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset("exchange_rates_history", {})
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset("accounts_receivable", {"start_date": "2026-12-01", "end_date": "2026-12-15"})
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset("ad_traffic", {})

    result = client.read_dataset("accounts_receivable", {"order_id": "AR-001"})
    assert result["status"] == "ok"
    assert requested[0]["order_sn"] == ["AR-001"]
    assert "store_name" not in requested[0]


def test_high_volume_scope_and_hard_record_cap_are_enforced_before_http() -> None:
    calls = 0

    def sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        nonlocal calls
        calls += 1
        return 200, _json_bytes({"items": [], "total": 0})

    client = ErpReadOnlyClient(base_url=BASE_URL, access_token=TOKEN, http_sender=sender)
    with pytest.raises(ErpReadOnlyConfigError):
        client.read_dataset(
            "ad_traffic",
            {"start_date": "2026-12-01", "end_date": "2026-12-15"},
            max_records=rc.HARD_HIGH_VOLUME_MAX_RECORDS + 1,
        )
    assert calls == 0


def test_profit_scope_guard_and_unallocated_ad_spend_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    class Gateway:
        def __init__(self) -> None:
            self.seen: list[tuple[str, dict[str, Any]]] = []

        def read(self, dataset, filters, mode):
            self.seen.append((dataset, dict(filters)))
            return {"status": "error", "reason_code": "sales_orders_filter_required", "meta": {"source": "erp"}}

    gateway = Gateway()
    monkeypatch.setattr(module_data, "get_gateway", lambda: gateway)
    result = module_data.profit_from_mode(
        {"mode": "erp", "store_id": "S01"}, fallback=lambda _params: {}
    )
    assert result["status"] == "error"
    assert result["reason_code"] == "profit_filter_required"
    assert result["recommendations_blocked"] is True
    assert gateway.seen == []

    result = module_data.profit_from_mode(
        {
            "mode": "erp",
            "order_id": "O-1",
            "start_date": "2026-12-01",
            "end_date": "2026-12-15",
        },
        fallback=lambda _params: {},
    )

    assert result["status"] == "error"
    assert gateway.seen[0] == (
        "sales_orders",
        {"order_id": "O-1", "start_date": "2026-12-01", "end_date": "2026-12-15"},
    )
    assert all("store_id" not in filters for _dataset, filters in gateway.seen)
    assert {dataset for dataset, _filters in gateway.seen} == {
        "sales_orders", "sales_report", "exchange_rates", "exchange_rates_history",
        "commercial_invoices", "accounts_receivable", "accounts_payable", "sales_returns", "ad_traffic",
    }

    bundle = module_data._profit_bundle(
        {"data": [{
            "record_id": "L-1", "order_id": "O-1", "sku_key": "SKU-1",
            "warehouse_id": "WH-1", "business_date": "2026-12-15", "occurred_at": "2026-12-15T00:00:00+08:00",
            "currency": "USD", "qty": 1, "list_amount": "20", "collected_amount": "20", "cogs_amount": "5",
            "platform_fee": "2", "fulfillment_fee": "1",
        }]},
        {"data": []}, {"data": []}, {"data": [{"currency": "USD", "spend": "11.25"}]}, {"data": []}, mode="erp",
    )
    assert bundle.orders[0].ad_fee is None
    assert bundle.orders[0].store_id == ""
    summary = module_data._ad_spend_summary({"data": [
        {"currency": "USD", "spend": "11.25"},
        {"currency": "USD", "spend": "2.75"},
        {"currency": "EUR", "spend": "3.00"},
    ]})
    assert summary["allocation_status"] == "unallocated_summary"
    assert summary["totals"] == [
        {"currency": "EUR", "spend": "3.00", "records": 1},
        {"currency": "USD", "spend": "14.00", "records": 2},
    ]
    assert "未分摊" in summary["label"]
