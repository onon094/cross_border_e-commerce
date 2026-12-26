"""Web 接入：广告/客服走业务模块，导入幂等，ERP 失败可见，模拟模式可完整演示。"""
from __future__ import annotations

import base64
import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from ecommerce_agent_platform.infrastructure.imports.service import reset_import_service
from ecommerce_agent_platform.interface.web.adapters.doubles import FakeDataService, FakeErpReadClient
from ecommerce_agent_platform.interface.web.adapters.gateway import reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import (
    register_data_service,
    register_erp_read_client,
    reset_registry,
)
from ecommerce_agent_platform.interface.web.server import make_server

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "module_data"
BASE = ""


def call(method: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def jcall(method: str, path: str, body=None):
    status, headers, raw = call(method, path, body)
    return status, json.loads(raw.decode("utf-8"))


class ModuleDataApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global BASE
        cls.httpd = make_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        BASE = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        reset_registry()
        reset_gateway()
        reset_import_service()

    def tearDown(self):
        reset_registry()
        reset_gateway()
        reset_import_service()

    def test_health_marks_ads_and_cs_connected(self):
        status, data = jcall("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["modules"]["advertising_operations"], "connected")
        self.assertEqual(data["modules"]["customer_service"], "connected")
        self.assertEqual(data["default_data_mode"], "mock")

    def test_mock_ads_and_cs_use_business_modules(self):
        status, ads = jcall("GET", "/api/advertising-operations?mode=mock&dataset=normal&currency=USD&window=7")
        self.assertEqual(status, 200)
        self.assertEqual(ads["engine"], "context.advertising_operations.funnel / decisions")
        self.assertTrue(ads["is_mock"])
        self.assertEqual(ads["meta"]["mode"], "mock")
        self.assertTrue(ads["funnel"]["groups"])
        self.assertTrue(ads["blocked_change"]["execution_blocked"])

        status, cs = jcall("GET", "/api/customer-service?mode=mock&store_id=store-A&sku_key=" + quote("store-A_T恤_白_M"))
        self.assertEqual(status, 200)
        self.assertEqual(cs["engine"], "context.customer_service.application.service.CustomerService")
        self.assertTrue(cs["is_mock"])
        self.assertIsNotNone(cs["metrics"]["return_rate"])
        self.assertFalse(cs["actions_disabled"]["refund_executed"])
        self.assertTrue(cs["ticket_ids"])

    def test_offline_mock_profit_demo_still_works(self):
        status, data = jcall("GET", "/api/profit-reconciliation?dataset=normal&currency=USD")
        self.assertEqual(status, 200)
        self.assertEqual(data["bridge"]["contribution_profit"], "1499.25")
        self.assertTrue(data["is_mock"])
        self.assertEqual(data["meta"]["mode"], "mock")

    def test_erp_mode_without_client_shows_error(self):
        status, ads = jcall("GET", "/api/advertising-operations?mode=erp&currency=USD&window=7")
        self.assertEqual(status, 200)
        self.assertEqual(ads["status"], "error")
        self.assertTrue(ads["recommendations_blocked"])
        self.assertFalse(ads["meta"]["is_mock"])
        self.assertIn("未配置", ads["message"])

        status, profit = jcall("GET", "/api/profit-reconciliation?mode=erp&currency=USD&store_id=store-A")
        self.assertEqual(status, 200)
        self.assertEqual(profit["status"], "error")
        self.assertTrue(profit["recommendations_blocked"])

    def test_erp_failure_is_visible_and_not_mocked(self):
        register_erp_read_client(FakeErpReadClient(fail=True))
        reset_gateway()
        status, data = jcall("GET", "/api/v1/sales-report?mode=erp")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["meta"]["mode"], "erp")
        self.assertFalse(data["meta"]["is_mock"])

    def test_injected_data_service_serves_v1_endpoints(self):
        register_data_service(FakeDataService())
        reset_gateway()
        for path in (
            "/api/v1/sales-report?mode=erp",
            "/api/v1/exchange-rates?mode=erp",
            "/api/v1/exchange-rates/history?mode=erp",
            "/api/v1/commercial-invoices?mode=erp",
            "/api/v1/accounts-receivable?mode=erp",
            "/api/v1/accounts-payable?mode=erp",
            "/api/v1/ad-traffic?mode=erp",
            "/api/v1/ad-report?mode=erp",
            "/api/v1/sales-returns?mode=erp",
        ):
            status, data = jcall("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(data["status"], {"ok", "pending_verification"})
            self.assertEqual(data["meta"]["mode"], "erp")
            self.assertEqual(data["meta"]["erp_label"], "教学 ERP")

        status, orders = jcall("GET", "/api/v1/sales-orders?mode=erp&store_id=store-A&sku_key=" + quote("store-A_T恤_白_M"))
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(orders["data"]), 2)

    def test_import_twice_is_idempotent_and_invalid_rows_reported(self):
        content = (FIXTURE / "import_orders.csv").read_bytes()
        body = {"kind": "orders", "filename": "import_orders.csv", "content_base64": base64.b64encode(content).decode("ascii")}
        status, first = jcall("POST", "/api/module-data/import", body)
        self.assertEqual(status, 200)
        self.assertEqual(first["data"]["imported"], 2)
        status, second = jcall("POST", "/api/module-data/import", body)
        self.assertEqual(second["data"]["imported"], 0)
        self.assertEqual(second["data"]["duplicates"], 2)

        bad = (FIXTURE / "import_orders_invalid.csv").read_bytes()
        status, invalid = jcall("POST", "/api/module-data/import", {
            "kind": "orders",
            "filename": "bad.csv",
            "content_base64": base64.b64encode(bad).decode("ascii"),
        })
        self.assertTrue(invalid["data"]["invalid_rows"])
        self.assertTrue(all("row" in row and "reason" in row for row in invalid["data"]["invalid_rows"]))

        status, stored = jcall("GET", "/api/module-data/read?dataset=sales_orders&mode=import&store_id=store-A")
        self.assertEqual(len(stored["data"]), 2)

    def test_import_mode_feeds_advertising_module(self):
        content = (FIXTURE / "import_advertising.csv").read_bytes()
        jcall("POST", "/api/module-data/import", {
            "kind": "advertising",
            "filename": "ads.csv",
            "content_base64": base64.b64encode(content).decode("ascii"),
        })
        status, ads = jcall("GET", "/api/advertising-operations?mode=import&currency=USD&window=7&store_id=store-A")
        self.assertEqual(status, 200)
        self.assertNotEqual(ads["status"], "error")
        self.assertFalse(ads["is_mock"])
        group = ads["selected_group"]
        self.assertEqual(group["impressions"], 10000)
        self.assertEqual(group["clicks"], 200)

    def test_knowledge_search_and_status_mock(self):
        status, data = jcall("POST", "/api/knowledge/search", {"query": "退货", "limit": 3, "mode": "mock"})
        self.assertEqual(status, 200)
        self.assertTrue(data["data"])
        status, st = jcall("GET", "/api/knowledge/status?mode=mock")
        self.assertEqual(status, 200)
        self.assertEqual(st["status"], "ok")

    def test_static_page_has_data_mode_selector(self):
        status, headers, raw = call("GET", "/")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("dataModeSel", html)
        self.assertIn("教学 ERP", html)
        self.assertIn("/api/advertising-operations", html)
        self.assertIn("/api/customer-service", html)


if __name__ == "__main__":
    unittest.main()
