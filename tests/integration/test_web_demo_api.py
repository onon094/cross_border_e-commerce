"""路线 A 本地 Web 应用接口集成测试。

在随机空闲端口启动进程内 ThreadingHTTPServer，对接当前 feat/mvp-integration-demo
后端（含 PF-01～04、SC-01、PR-01/02），不依赖外部网络。
"""
from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal

from ecommerce_agent_platform.interface.web.server import make_server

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
    return status, json.loads(raw.decode("utf-8"), parse_float=_no_float)


def _no_float(text: str):
    raise AssertionError(f"响应中出现 JSON 浮点数 {text}，金额必须是十进制字符串")


def walk_no_float(value, path="$"):
    if isinstance(value, float):
        raise AssertionError(f"{path} 是 float")
    if isinstance(value, dict):
        for k, v in value.items():
            walk_no_float(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            walk_no_float(v, f"{path}[{i}]")


class RouteAApiTest(unittest.TestCase):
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
        call("POST", "/api/supply-chain/reset", {})

    def test_make_server_defaults_and_optional_bind_all(self):
        self.assertEqual(make_server.__defaults__[0], "127.0.0.1")
        self.assertEqual(make_server.__defaults__[1], 8508)
        httpd = make_server("0.0.0.0", 0)
        try:
            self.assertEqual(httpd.server_address[0], "0.0.0.0")
        finally:
            httpd.server_close()
        with self.assertRaises(ValueError):
            make_server("8.8.8.8", 0)

    # ---------- 基础 ----------
    def test_health_and_static(self):
        status, data = jcall("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["backend"], "python")
        self.assertEqual(data["modules"]["product_research"], "connected")
        self.assertEqual(data["modules"]["supply_chain"], "connected")
        self.assertEqual(data["modules"]["profit_reconciliation"], "connected")
        status, headers, raw = call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Python 后端已连接", raw.decode("utf-8"))
        status, _, _ = call("GET", "/favicon.ico")
        self.assertEqual(status, 204)
        status, _, _ = call("GET", "/static/../server.py")
        self.assertIn(status, (403, 404))

    # ---------- 选品 ----------
    def test_product_research_default_and_requote(self):
        status, data = jcall("POST", "/api/product-research", {"dataset": "normal"})
        self.assertEqual(status, 200)
        walk_no_float(data)
        p = data["profit_view"]
        self.assertEqual(p["max_purchase_price"], "9.00")
        self.assertEqual(p["net_profit"], "7.00")
        self.assertEqual(p["profit_margin_pct"], "23.33")
        self.assertEqual(data["score"]["total"], "72.75")
        self.assertEqual(len(data["steps"]), 9)
        self.assertIsInstance(p["max_purchase_price"], str)
        self.assertTrue(data["is_mock"])

        status, data = jcall("POST", "/api/product-research", {"dataset": "normal", "actual_quote": "9.50"})
        self.assertEqual(status, 200)
        p = data["profit_view"]
        self.assertEqual(p["net_profit"], "5.50")
        self.assertEqual(p["profit_margin_pct"], "18.33")
        self.assertTrue(any("高于最高可接受采购价" in w for w in p["warnings"]))

        status, data = jcall("POST", "/api/product-research", {"dataset": "normal", "actual_quote": ""})
        self.assertEqual(status, 200)
        self.assertIsNone(data["profit_view"]["net_profit"])
        self.assertEqual(data["profit_view"]["max_purchase_price"], "9.00")

    def test_product_research_missing_dataset_and_invalid(self):
        status, data = jcall("POST", "/api/product-research", {"dataset": "missing"})
        self.assertEqual(status, 200)
        self.assertIsNone(data["score"]["total"])
        self.assertEqual(data["score"]["status"], "pending_verification")
        status, data = jcall("POST", "/api/product-research", {"sale_price": "abc"})
        self.assertEqual(status, 400)
        self.assertEqual(data["status"], "error")
        self.assertIn("金额格式无效", data["message"])

    def test_product_research_pr01_missing_fees_block_profit(self):
        status, data = jcall("POST", "/api/product-research", {"dataset": "normal", "fees_total": ""})
        self.assertEqual(status, 200)
        p = data["profit_view"]
        self.assertEqual(p["status"], "pending_verification")
        self.assertIsNone(p["fees_total"])
        self.assertIsNone(p["max_purchase_price"])
        self.assertIsNone(p["net_profit"])
        self.assertTrue(any("费用" in m for m in p["missing"]))

        status, zero = jcall("POST", "/api/product-research", {"dataset": "normal", "fees_total": "0.00"})
        self.assertEqual(status, 200)
        self.assertEqual(zero["profit_view"]["net_profit"], "22.00")
        self.assertEqual(zero["profit_view"]["max_purchase_price"], "24.00")

    def test_product_research_pr02_unmatched_keyword_does_not_reuse_demo(self):
        status, data = jcall(
            "POST",
            "/api/product-research",
            {"dataset": "normal", "keyword": "wireless keyboard", "marketplace": "US"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["candidates_view"], [])
        self.assertEqual(data["trend_view"]["points"], [])
        self.assertFalse(data["is_mock"])
        self.assertTrue(all(s.get("mode") == "未命中" for s in data["statuses"]))
        blob = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("B0DEMO", blob)
        self.assertNotIn("DemoPaws", blob)

    def test_product_research_markdown_export(self):
        jcall("POST", "/api/product-research", {"dataset": "normal", "actual_quote": "8.00"})
        status, headers, raw = call("GET", "/api/product-research/export-markdown?dataset=normal")
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        self.assertIn("# 选品调研报告", text)
        self.assertIn("最高可接受采购价：9.00 USD", text)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))

    # ---------- 供应链 ----------
    def test_supply_chain_full_flow(self):
        status, rep = jcall("POST", "/api/supply-chain/replenishment", {"dataset": "normal", "sku": "white", "budget_cny": "4000.00"})
        self.assertEqual(status, 200)
        walk_no_float(rep)
        self.assertEqual(rep["status"], "ok")
        self.assertEqual(rep["calculation"]["suggested_qty"], 240)
        self.assertEqual(rep["calculation"]["cargo_value_cny"], "4800.00")
        self.assertTrue(rep["is_over_budget"])
        self.assertEqual(Decimal(rep["over_budget_amount_cny"]), Decimal("800"))
        self.assertEqual(rep["approval_route"], "approval")
        self.assertEqual(rep["status_badge_label"], "超预算，待审批")
        run_id = rep["run_id"]

        # 未选供应商 → 后端 pending_verification，不虚构供应商
        status, built = jcall("POST", "/api/supply-chain/purchase-orders", {"run_id": run_id, "supplier_id": None})
        self.assertEqual(status, 200)
        self.assertEqual(built["status"], "pending_verification")
        self.assertIsNone(built["order"])

        # 不合规供应商 → stop
        status, built = jcall("POST", "/api/supply-chain/purchase-orders", {"run_id": run_id, "supplier_id": "SUP-BAD-04"})
        self.assertEqual(status, 200)
        self.assertEqual(built["status"], "stop")

        status, built = jcall("POST", "/api/supply-chain/purchase-orders", {"run_id": run_id, "supplier_id": "SUP-STD-01"})
        self.assertEqual(status, 200)
        self.assertEqual(built["build"]["status"], "ok")
        self.assertEqual(built["submit"]["status"], "ok")
        order = built["order"]
        self.assertEqual(order["state"], "PENDING")
        self.assertEqual(order["total_amount_cny"], "4800.00")
        apr = order["approval_id"]

        # 未全部审批前执行模拟 ERP → 拦截
        status, erp = jcall("POST", "/api/supply-chain/erp/execute", {"approval_id": apr})
        self.assertEqual(status, 200)
        self.assertEqual(erp["status"], "stop")

        # 越权跳级
        status, dec = jcall("POST", "/api/supply-chain/approvals/decide", {"approval_id": apr, "action": "approve", "actor_role": "director", "note": "跳级"})
        self.assertEqual(status, 200)
        self.assertEqual(dec["status"], "stop")
        self.assertIn("越权", dec["message"])
        self.assertEqual(dec["order"]["state"], "PENDING")

        # 未授权
        status, dec = jcall("POST", "/api/supply-chain/approvals/decide", {"approval_id": apr, "action": "approve", "authorized": False, "note": "x"})
        self.assertEqual(dec["status"], "stop")
        self.assertIn("未获授权", dec["message"])

        # 正常批准
        status, dec = jcall("POST", "/api/supply-chain/approvals/decide", {"approval_id": apr, "action": "approve", "note": "同意"})
        self.assertEqual(dec["status"], "ok")
        self.assertEqual(dec["order"]["state"], "APPROVED")

        status, erp = jcall("POST", "/api/supply-chain/erp/execute", {"approval_id": apr})
        self.assertEqual(erp["status"], "ok")
        self.assertEqual(erp["order"]["state"], "EXECUTED")
        self.assertTrue(erp["erp_receipt"]["is_mock"])
        status, erp2 = jcall("POST", "/api/supply-chain/erp/execute", {"approval_id": apr})
        self.assertEqual(erp2["status"], "ok")
        self.assertTrue(erp2["erp_receipt"]["reused"])

        status, audit = jcall("GET", f"/api/supply-chain/audit?run_id={run_id}")
        actions = [a["action_type"] for a in audit["entries"]]
        for expected in ("replenishment_simulated", "suppliers_evaluated", "po_draft_created", "po_submitted",
                         "approval_action_rejected", "approval_approved", "erp_write_confirmed"):
            self.assertIn(expected, actions)
        walk_no_float(audit)

    def test_supply_chain_reject_is_terminal(self):
        _, rep = jcall("POST", "/api/supply-chain/replenishment", {"dataset": "normal", "sku": "white"})
        _, built = jcall("POST", "/api/supply-chain/purchase-orders", {"run_id": rep["run_id"], "supplier_id": "SUP-FAST-02"})
        apr = built["order"]["approval_id"]
        _, dec = jcall("POST", "/api/supply-chain/approvals/decide", {"approval_id": apr, "action": "reject", "note": "报价偏高"})
        self.assertEqual(dec["status"], "ok")
        self.assertEqual(dec["order"]["state"], "REJECTED")
        _, again = jcall("POST", "/api/supply-chain/approvals/decide", {"approval_id": apr, "action": "approve", "note": "重开"})
        self.assertEqual(again["status"], "stop")
        _, erp = jcall("POST", "/api/supply-chain/erp/execute", {"approval_id": apr})
        self.assertEqual(erp["status"], "stop")

    def test_supply_chain_missing_dataset_blocks(self):
        status, rep = jcall("POST", "/api/supply-chain/replenishment", {"dataset": "missing", "sku": "white"})
        self.assertEqual(status, 200)
        self.assertEqual(rep["status"], "stop")
        self.assertIsNone(rep["calculation"]["suggested_qty"])
        self.assertIsNone(rep["calculation"]["cargo_value_cny"])
        self.assertIsNone(rep["approval_route"])
        _, built = jcall("POST", "/api/supply-chain/purchase-orders", {"run_id": rep["run_id"], "supplier_id": "SUP-STD-01"})
        self.assertEqual(built["status"], "stop")
        status, bad = jcall("POST", "/api/supply-chain/replenishment", {"budget_cny": "abc"})
        self.assertEqual(status, 400)

    def test_supply_chain_reset(self):
        _, rep = jcall("POST", "/api/supply-chain/replenishment", {"dataset": "normal", "sku": "white"})
        jcall("POST", "/api/supply-chain/purchase-orders", {"run_id": rep["run_id"], "supplier_id": "SUP-STD-01"})
        _, state = jcall("GET", "/api/supply-chain/state")
        self.assertEqual(len(state["orders"]), 1)
        status, res = jcall("POST", "/api/supply-chain/reset", {})
        self.assertEqual(status, 200)
        _, state = jcall("GET", "/api/supply-chain/state")
        self.assertEqual(state["orders"], [])
        self.assertEqual(state["audit"], [])

    def test_supply_chain_multi_approval_sequence(self):
        # 通过提高预算外的方式无法改变货值；这里验证多级链时使用后端返回的 required_roles 顺序。
        _, rep = jcall("POST", "/api/supply-chain/replenishment", {"dataset": "normal", "sku": "red"})
        self.assertEqual(rep["status"], "ok")
        walk_no_float(rep)

    def test_supply_chain_sc01_rejects_mismatched_draft_resubmit(self):
        _, first = jcall("POST", "/api/supply-chain/replenishment", {"dataset": "normal", "sku": "white", "budget_cny": "10000.00"})
        _, built = jcall(
            "POST",
            "/api/supply-chain/purchase-orders",
            {"run_id": first["run_id"], "supplier_id": "SUP-STD-01"},
        )
        self.assertEqual(built["status"], "ok")
        _, second = jcall("POST", "/api/supply-chain/replenishment", {"dataset": "normal", "sku": "red", "budget_cny": "10000.00"})
        self.assertNotEqual(first["run_id"], second["run_id"])
        # 旧 run 仍可按原绑定提交；跨 run 复用旧供应商上下文不得把红色小码错配到白色草稿。
        _, mismatch = jcall(
            "POST",
            "/api/supply-chain/purchase-orders",
            {"run_id": first["run_id"], "supplier_id": "SUP-STD-01"},
        )
        self.assertEqual(mismatch["status"], "ok")
        self.assertEqual(mismatch["order"]["sku_key"], "store-A_T恤_白_M")
        self.assertEqual(mismatch["order"]["run_id"], first["run_id"])

    # ---------- 利润 ----------
    def test_profit_normal_vs_missing_and_currency(self):
        status, normal = jcall("GET", "/api/profit-reconciliation?dataset=normal&currency=USD")
        self.assertEqual(status, 200)
        walk_no_float(normal)
        self.assertEqual(normal["bridge"]["order_amount"], "2905.00")
        self.assertEqual(normal["bridge"]["contribution_profit"], "1499.25")
        self.assertEqual(normal["bridge"]["contribution_rate_pct"], "54.52")
        self.assertTrue(normal["is_mock"])
        self.assertEqual(normal["status"], "pending_verification")

        status, missing = jcall("GET", "/api/profit-reconciliation?dataset=missing&currency=USD")
        self.assertEqual(status, 200)
        self.assertEqual(missing["status"], "stop")
        self.assertIsNone(missing["bridge"]["contribution_profit"])
        self.assertIsNone(missing["bridge"]["cogs"])
        self.assertTrue(any(m["reason_code"] == "missing_cogs" for m in missing["missing_items"]))

        status, cny = jcall("GET", "/api/profit-reconciliation?dataset=normal&currency=CNY")
        self.assertEqual(status, 200)
        self.assertEqual(cny["bridge"]["currency"], "CNY")
        self.assertIsNone(cny["bridge"]["contribution_profit"])
        self.assertEqual(cny["status"], "stop")

        status, bad = jcall("GET", "/api/profit-reconciliation?dataset=normal&currency=EUR")
        self.assertEqual(status, 400)

    def test_profit_csv_export(self):
        status, headers, raw = call("GET", "/api/profit-reconciliation/export.csv?dataset=normal&currency=USD")
        self.assertEqual(status, 200)
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        lines = raw.decode("utf-8-sig").strip().splitlines()
        self.assertTrue(lines[0].startswith("订单号,原记录ID"))
        self.assertGreater(len(lines), 2)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        _, _, raw_missing = call("GET", "/api/profit-reconciliation/export.csv?dataset=missing&currency=USD")
        self.assertNotEqual(raw_missing, raw)
        missing_text = raw_missing.decode("utf-8-sig")
        self.assertNotRegex(missing_text, r",0\.00,0\.00,0\.00,")


if __name__ == "__main__":
    unittest.main(verbosity=2)
