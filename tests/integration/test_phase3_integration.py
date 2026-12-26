"""三期四线集成：对话路由、数据模式、错误码、五模块端到端。不依赖外网。"""
from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from ecommerce_agent_platform.context.customer_service.application.service import CustomerService
from ecommerce_agent_platform.infrastructure.imports.service import reset_import_service
from ecommerce_agent_platform.interface.web.adapters.doubles import FakeDataService
from ecommerce_agent_platform.interface.web.adapters.gateway import DataGateway, reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import register_data_service, reset_registry
from ecommerce_agent_platform.interface.web.bootstrap import bootstrap_runtime, reset_bootstrap
from ecommerce_agent_platform.interface.web.chat_api import get_chat_orchestrator, reset_chat_runtime, set_chat_client
from ecommerce_agent_platform.interface.web.server import make_server
from ecommerce_agent_platform.interface.web.services import SUPPLY, product_research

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


class ScriptedClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def complete(self, messages, *, tools, tool_choice="auto"):
        self.requests.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        if not self.replies:
            raise AssertionError("模拟模型没有更多回复")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _tool_then_text(name: str, arguments: dict, text: str):
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }],
        },
        {"role": "assistant", "content": text, "tool_calls": []},
    ]


class Phase3IntegrationTest(unittest.TestCase):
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
        reset_chat_runtime()

    def setUp(self):
        reset_registry()
        reset_gateway()
        reset_bootstrap()
        reset_chat_runtime()
        reset_import_service()
        bootstrap_runtime(force=True)
        call("POST", "/api/supply-chain/reset", {})

    def tearDown(self):
        reset_chat_runtime()
        reset_registry()
        reset_gateway()
        reset_bootstrap()

    def test_chat_static_and_home_entry(self):
        for path in ("/chat/", "/chat/index.html", "/chat/chat.css", "/chat/chat.js"):
            status, _, raw = call("GET", path)
            self.assertEqual(status, 200, path)
            self.assertTrue(raw)
        status, _, raw = call("GET", "/")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("/chat/", html)
        self.assertIn("对话工作台", html)

    def test_chat_missing_api_key_does_not_fall_back(self):
        status, data = jcall("POST", "/api/chat", {"message": "列出补货快照", "mode": "mock"})
        self.assertEqual(status, 503)
        self.assertEqual(data["error_code"], "missing_api_key")
        self.assertEqual(data["mode"], "mock")
        self.assertIn("没有自动切换", data["reply"])
        self.assertFalse(data.get("tool_calls"))

    def test_chat_rejects_missing_mode_and_unknown_fields(self):
        status, data = jcall("POST", "/api/chat", {"message": "列出补货快照", "simulation_selected": True})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "unknown_request_field")
        status, data = jcall("POST", "/api/chat", {"message": "列出补货快照"})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "invalid_mode")
        status, data = jcall("POST", "/api/chat", {"message": "列出补货快照", "mode": "mock", "unknown": "x"})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "unknown_request_field")

    def test_five_agents_http_dispatch_with_sources(self):
        ticket_id = CustomerService().ticket_ids()[0]
        cases = [
            ("agent_supply_chain", {"operation": "list_snapshots"}, "供应链"),
            ("agent_product_research", {"keyword": "pet water fountain", "marketplace": "US"}, "选品"),
            ("agent_profit_reconciliation", {"dataset_id": "normal"}, "利润"),
            ("agent_advertising_operations", {"operation": "diagnose"}, "广告"),
            ("agent_customer_service", {"operation": "analyze_ticket", "ticket_id": ticket_id}, "客服"),
        ]
        for tool_name, arguments, label in cases:
            client = ScriptedClient(_tool_then_text(tool_name, arguments, f"{label}模块已返回结果。"))
            set_chat_client(client)
            status, data = jcall("POST", "/api/chat", {
                "message": f"请调用{label}模块",
                "mode": "mock",
                "conversation_id": f"e2e-{tool_name}",
            })
            self.assertEqual(status, 200, tool_name)
            self.assertEqual(data["status"], "completed", data)
            self.assertEqual(data["mode"], "mock")
            self.assertTrue(data["is_mock"])
            self.assertEqual(data["tool_calls"][0]["tool_name"], tool_name)
            self.assertTrue(data["tool_calls"][0]["sources"])
            self.assertTrue(data["result_cards"])
            self.assertTrue(data["sources"])

    def test_chat_erp_mode_errors_without_mock_fallback(self):
        client = ScriptedClient(_tool_then_text(
            "agent_supply_chain",
            {"operation": "replenishment_preview", "sku_key": "store-A_T恤_白_M", "store_id": "store-A", "warehouse_id": "US-FBA-01"},
            "教学 ERP 当前不可用，已停止建议。",
        ))
        set_chat_client(client)
        status, data = jcall("POST", "/api/chat", {
            "message": "按教学 ERP 计算补货",
            "mode": "erp",
            "conversation_id": "erp-chat-1",
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["mode"], "erp")
        self.assertFalse(data["is_mock"])
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["error_code"], "data_read_failed")
        self.assertNotIn("建议立即补货999件", data.get("reply") or "")
        self.assertTrue(data["tool_calls"])
        result = data["tool_calls"][0]["result"]
        self.assertNotEqual(result.get("is_mock"), True)
        self.assertIsNone(result.get("draft"))

    def test_online_research_dispatch_does_not_use_demo_defaults(self):
        fake = {
            "status": "error",
            "data": {
                "keyword": "pet water fountain",
                "recommendation": "待核实",
                "contains_simulated": False,
                "sources": [],
                "missing": ["在线采集失败"],
            },
            "meta": {
                "mode": "online",
                "source": "online:amazon+google_trends",
                "updated_at": "2026-12-26T16:00:00+08:00",
                "completeness": "missing",
                "warnings": ["Amazon HTTP 503"],
                "is_mock": False,
            },
        }
        with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", return_value=fake):
            status, data = jcall("POST", "/api/product-research", {
                "mode": "online",
                "keyword": "pet water fountain",
            })
        self.assertEqual(status, 200)
        self.assertEqual(data["meta"]["mode"], "online")
        self.assertFalse(data["is_mock"])
        self.assertNotEqual(data.get("recommendation"), "谨慎")
        self.assertNotIn("用户主动选择模拟", json.dumps(data, ensure_ascii=False))

    def test_supply_erp_mode_does_not_return_mock_draft(self):
        status, data = jcall("POST", "/api/supply-chain/replenishment", {
            "mode": "erp",
            "sku": "white",
            "budget_cny": "10000",
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "error")
        self.assertFalse(data["is_mock"])
        self.assertIsNone(data.get("draft"))
        self.assertNotEqual(data.get("is_mock"), True)
        self.assertNotEqual(data.get("sku_key"), "store-A_T恤_白_M")

    def test_erp_error_code_is_unconfigured(self):
        reset_registry()
        reset_gateway()
        gw = DataGateway()
        result = gw.read("sales_report", {"limit": 10, "offset": 0}, "erp")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["reason_code"], "erp_client_unconfigured")
        bootstrap_runtime(force=True)
        reset_gateway()
        mapped = DataGateway().read("sales_report", {"limit": 10, "offset": 0}, "erp")
        self.assertEqual(mapped["status"], "error")
        self.assertEqual(mapped["reason_code"], "erp_client_unconfigured")
        self.assertFalse(mapped["meta"]["is_mock"])

    def test_mock_research_and_supply_still_work(self):
        research = product_research({"dataset": "normal"})
        self.assertTrue(research["is_mock"])
        self.assertEqual(research["profit_view"]["max_purchase_price"], "9.00")
        status, supply = jcall("POST", "/api/supply-chain/replenishment", {
            "dataset": "normal", "sku": "white", "budget_cny": "10000.00",
        })
        self.assertEqual(status, 200)
        self.assertTrue(supply["is_mock"])
        self.assertEqual(supply["status"], "ok")

    def test_import_route_still_available(self):
        status, _, raw = call("GET", "/api/module-data/import/template?kind=orders&format=csv")
        self.assertEqual(status, 200)
        self.assertIn(b"store_id", raw)

    def _assert_failed_chat_blocks_recommendation(self, mode: str, conversation_id: str):
        client = ScriptedClient(_tool_then_text(
            "agent_supply_chain",
            {"operation": "replenishment_preview", "sku_key": "SKU-THIRD-01", "store_id": "store-B", "warehouse_id": "EU-FBA-02"},
            "建议立即补货999件",
        ))
        set_chat_client(client)
        status, data = jcall("POST", "/api/chat", {
            "message": "按当前模式计算补货",
            "mode": mode,
            "conversation_id": conversation_id,
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["error_code"], "data_read_failed")
        self.assertNotEqual(data["status"], "completed")
        self.assertNotIn("建议立即补货999件", data.get("reply") or "")
        self.assertTrue(data.get("missing_fields") or data["tool_calls"])
        history = json.dumps(get_chat_orchestrator()._conversations, ensure_ascii=False)
        self.assertNotIn("建议立即补货999件", history)

    def test_chat_erp_failure_blocks_model_recommendation(self):
        self._assert_failed_chat_blocks_recommendation("erp", "erp-block-1")

    def test_chat_import_failure_blocks_model_recommendation(self):
        self._assert_failed_chat_blocks_recommendation("import", "import-block-1")

    def test_chat_partial_tool_failure_shows_only_verifiable_facts(self):
        client = ScriptedClient([
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call-supply", "type": "function", "function": {"name": "agent_supply_chain", "arguments": json.dumps({"operation": "replenishment_preview", "sku_key": "SKU-THIRD-01", "store_id": "store-B", "warehouse_id": "EU-FBA-02"})}},
                    {"id": "call-ad", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": json.dumps({"operation": "propose_change", "change_type": "budget", "target_id": "ad-1", "proposed_value": "10", "rationale": "仅测试提案"})}},
                ],
            },
            {"role": "assistant", "content": "建议立即补货999件", "tool_calls": []},
        ])
        set_chat_client(client)
        status, data = jcall("POST", "/api/chat", {
            "message": "同时看补货和广告提案",
            "mode": "erp",
            "conversation_id": "partial-1",
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "pending_verification")
        self.assertEqual(data["error_code"], "partial_data_failure")
        self.assertIn("可核实", data["reply"])
        self.assertNotIn("建议立即补货999件", data["reply"])

    def test_supply_catalog_and_third_sku_parameters(self):
        fixtures = {
            "inventory": {
                "updated_at": "2026-12-26T16:00:00+08:00",
                "items": [
                    {"store_id": "store-B", "warehouse_id": "EU-FBA-02", "sku_key": "SKU-THIRD-01", "sku": "SKU-THIRD-01", "quantity": 12, "available": 10},
                ],
            },
            "products": {
                "updated_at": "2026-12-26T16:00:00+08:00",
                "items": [
                    {"sku_key": "SKU-THIRD-01", "sku": "SKU-THIRD-01", "safety_days": 9, "store_id": "store-B"},
                ],
            },
        }
        register_data_service(FakeDataService(fixtures))
        reset_gateway()
        status, catalog = jcall("GET", "/api/supply-chain/catalog?mode=erp")
        self.assertEqual(status, 200)
        self.assertEqual(catalog["status"], "ok")
        self.assertIn("store-B", catalog["stores"])
        self.assertIn("EU-FBA-02", catalog["warehouses"])
        self.assertTrue(any(row["sku_key"] == "SKU-THIRD-01" for row in catalog["skus"]))
        self.assertFalse(any(row["sku_key"] == "store-A_T恤_白_M" for row in catalog["skus"]))

        status, missing = jcall("POST", "/api/supply-chain/replenishment", {
            "mode": "erp",
            "budget_cny": "2500.00",
        })
        self.assertEqual(missing["status"], "error")
        self.assertEqual(missing["reason_code"], "missing_required_fields")

        status, data = jcall("POST", "/api/supply-chain/replenishment", {
            "mode": "erp",
            "store_id": "store-B",
            "warehouse_id": "EU-FBA-02",
            "sku_key": "SKU-THIRD-01",
            "budget_cny": "2500.00",
        })
        self.assertEqual(status, 200)
        self.assertEqual(data.get("sku_key"), "SKU-THIRD-01")
        self.assertEqual(data.get("warehouse_id"), "EU-FBA-02")
        self.assertEqual(data.get("store_id"), "store-B")
        self.assertEqual((data.get("parameter_sources") or {}).get("budget_cny"), "user_input")
        self.assertEqual((data.get("parameter_sources") or {}).get("safety_days"), "erp:products.safety_days")
        self.assertFalse(data.get("is_mock"))
        self.assertIsNone(data.get("draft"))


if __name__ == "__main__":
    unittest.main()
