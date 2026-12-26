"""模式隔离：导入库与模拟库互不混用。"""
from __future__ import annotations

from pathlib import Path

from ecommerce_agent_platform.infrastructure.imports.service import get_import_service, reset_import_service
from ecommerce_agent_platform.interface.web.adapters.gateway import DataGateway
from ecommerce_agent_platform.interface.web.module_data import advertising_operations, customer_service_workbench

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "module_data"


def setup_function():
    reset_import_service()


def teardown_function():
    reset_import_service()


def test_import_and_mock_stores_are_separate():
    gw = DataGateway()
    mock = gw.read("ad_traffic", {"limit": 10, "offset": 0}, "mock")
    get_import_service().import_bytes("advertising", "ads.csv", (FIXTURE / "import_advertising.csv").read_bytes())
    imported = gw.read("ad_traffic", {"limit": 10, "offset": 0}, "import")
    assert mock["meta"]["is_mock"] is True
    assert imported["meta"]["is_mock"] is False
    assert imported["meta"]["mode"] == "import"
    mock_ids = {row["ad_id"] for row in mock["data"]}
    import_ids = {row["ad_id"] for row in imported["data"]}
    assert mock_ids != import_ids or mock["meta"]["source"] != imported["meta"]["source"]


def test_cs_erp_without_client_stops():
    result = customer_service_workbench({"mode": "erp", "store_id": "store-A", "sku_key": "store-A_T恤_白_M"})
    assert result["status"] == "error"
    assert result["recommendations_blocked"] is True


def test_ads_mock_complete_demo_fields():
    result = advertising_operations({"mode": "mock", "dataset": "normal", "currency": "USD", "window": "7"})
    assert result["selected_group"]["acos"] is not None
    assert result["meta"]["source"]
    assert result["meta"]["updated_at"]
    assert result["meta"]["completeness"]
