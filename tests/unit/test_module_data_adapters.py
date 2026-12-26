"""适配层：模式隔离、ERP 未配置、分页、销售订单筛选、失败不切 mock。"""
from __future__ import annotations

from ecommerce_agent_platform.interface.web.adapters.doubles import FakeDataService, FakeErpReadClient
from ecommerce_agent_platform.interface.web.adapters.gateway import DataGateway
from ecommerce_agent_platform.interface.web.adapters.knowledge import search_knowledge
from ecommerce_agent_platform.interface.web.adapters.doubles import FakeKnowledgeClient
from ecommerce_agent_platform.interface.web.adapters.normalize import normalize_sales_order_lines
from ecommerce_agent_platform.interface.web.adapters.registry import (
    register_data_service,
    register_erp_read_client,
    reset_registry,
)


def setup_function():
    reset_registry()


def teardown_function():
    reset_registry()


def test_mock_mode_is_labeled_simulated():
    gw = DataGateway()
    result = gw.read("sales_orders", {"store_id": "store-A", "limit": 10, "offset": 0}, "mock")
    assert result["status"] == "ok"
    assert result["meta"]["is_mock"] is True
    assert result["meta"]["mode"] == "mock"
    assert "模拟" in (result["message"] or "")


def test_erp_without_client_returns_clear_error():
    gw = DataGateway()
    result = gw.read("sales_report", {"limit": 10, "offset": 0}, "erp")
    assert result["status"] == "error"
    assert result["reason_code"] == "erp_client_unconfigured"
    assert result["meta"]["is_mock"] is False
    assert result["meta"]["mode"] == "erp"


def test_erp_failure_does_not_fall_back_to_mock():
    gw = DataGateway(erp_client=FakeErpReadClient(fail=True))
    result = gw.read("ad_traffic", {"limit": 10, "offset": 0}, "erp")
    assert result["status"] == "error"
    assert result["meta"]["is_mock"] is False
    assert result["data"] == []


def test_data_service_injection_reads_teaching_erp_fixture():
    service = FakeDataService()
    register_data_service(service)
    gw = DataGateway()
    result = gw.read("sales_returns", {"store_id": "store-A", "limit": 10, "offset": 0}, "erp")
    assert result["meta"]["mode"] == "erp"
    assert result["meta"]["erp_label"] == "教学 ERP"
    assert result["status"] == "pending_verification"
    assert result["data"][0]["event_id"] == "RMA-0001"
    assert result["data"][0]["refunded_amount"] == "19.99"


def test_sales_orders_require_filter_in_erp_mode():
    gw = DataGateway(data_service=FakeDataService())
    result = gw.read("sales_orders", {"limit": 10, "offset": 0}, "erp")
    assert result["status"] == "error"
    assert result["reason_code"] == "sales_orders_filter_required"


def test_partial_pagination_is_not_complete():
    gw = DataGateway()
    result = gw.read("sales_orders", {"store_id": "store-A", "limit": 1, "offset": 0}, "mock")
    assert result["meta"]["completeness"] == "partial"
    assert len(result["data"]) >= 1


def test_order_lines_are_not_deduped_by_order_id():
    items = [{
        "order_sn": "ORD-1",
        "store_id": "store-A",
        "currency": "USD",
        "item_list": [
            {"line_id": "1", "sku": "A", "quantity": 1, "unit_price": "1.00"},
            {"line_id": "2", "sku": "A", "quantity": 1, "unit_price": "1.00"},
        ],
    }]
    lines, _missing = normalize_sales_order_lines(items, source="test", is_mock=True)
    assert len(lines) == 2
    assert {row["line_id"] for row in lines} == {"1", "2"}


def test_online_mode_not_applicable_to_profit_datasets():
    gw = DataGateway()
    result = gw.read("sales_report", {}, "online")
    assert result["status"] == "error"
    assert result["reason_code"] == "online_not_applicable"


def test_knowledge_search_mock_and_429():
    mock = search_knowledge("退货", 3, mode="mock")
    assert mock["status"] == "ok"
    assert mock["meta"]["is_mock"] is True
    assert mock["data"]
    assert {"id", "score", "source", "title", "section", "text", "role", "sha256", "version"} <= set(mock["data"][0])
    limited = search_knowledge("退货", 3, mode="erp", client=FakeKnowledgeClient(fail_429=True))
    assert limited["status"] == "error"
    assert limited["reason_code"] == "knowledge_rate_limited"
    assert limited["retry_after"] == "5"


def test_erp_client_is_read_only():
    client = FakeErpReadClient()
    try:
        client.post("/api/v1/purchase-orders")
        assert False
    except RuntimeError as exc:
        assert "只读" in str(exc)
    payload = client.get("/api/v1/exchange-rates/history", {})
    assert payload["items"][0]["fx_rate"] == "7.00"
