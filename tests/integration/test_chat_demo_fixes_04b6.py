"""04-B-6 演示返修回归测试（纯离线合成数据，零外网、零真实凭据）。

覆盖 4 项修复：
1. /chat 与 /chat/ 均引用根相对 /chat/chat.css 与 /chat/chat.js，静态资源返回 200；
2. 顶层 missing_fields、结果卡片 missing_fields/meta 与回复区缺失提示统一；
3. 错误态保留已有 tool_calls、result_cards、sources 与 updated_at；
4. catalog_incomplete 明确显示已读取范围与并非没有商品。
"""
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from ecommerce_agent_platform.context.agent_orchestrator.contracts import AgentResponse, ToolTrace
from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web.adapters.gateway import reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import register_data_service, reset_registry
from ecommerce_agent_platform.interface.web.services import SUPPLY

CHAT_JS = Path(__file__).resolve().parents[2] / "src/ecommerce_agent_platform/interface/web/static/chat/chat.js"


def test_chat_and_chat_slash_serve_root_relative_assets() -> None:
    srv = web_server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        for page_path in ("/chat", "/chat/"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", page_path)
            resp = conn.getresponse()
            html = resp.read().decode("utf-8")
            conn.close()
            assert resp.status == 200
            assert 'href="/chat/chat.css"' in html
            assert 'src="/chat/chat.js"' in html
            for asset in ("/chat/chat.css", "/chat/chat.js"):
                c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c2.request("GET", asset)
                r2 = c2.getresponse()
                _ = r2.read()
                c2.close()
                assert r2.status == 200, f"{asset} returned {r2.status}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_catalog_incomplete_reports_fetched_range_and_not_empty() -> None:
    class _PartialErpService:
        def read(self, dataset, filters, mode="erp", **_kwargs):
            return {
                "status": "pending_verification",
                "data": [{"sku_key": "SKU-1", "warehouse_id": "W1", "store_id": "S1"}],
                "meta": {
                    "mode": "erp",
                    "source": "erp:/api/v1/inventory",
                    "updated_at": "2026-11-29T06:45:28+00:00",
                    "completeness": "partial",
                    "is_mock": False,
                    "missing_fields": ["store_id"],
                    "total": 1382,
                    "pages_fetched": 1,
                    "returned_count": 100,
                },
                "reason_code": "partial_pagination",
                "message": "仅拉取 100/1382 条记录",
            }

    register_data_service(_PartialErpService())
    reset_gateway()
    try:
        cat = SUPPLY.catalog({"mode": "erp"})
        assert cat["status"] == "error"
        assert cat["reason_code"] == "catalog_incomplete"
        assert cat["catalog_empty"] is False
        assert cat["fetched_range"] == {
            "returned_count": 100,
            "total": 1382,
            "pages_fetched": 1,
            "complete": False,
        }
        assert "100/1382" in cat["message"]
        assert "并非没有商品" in cat["message"]
    finally:
        reset_registry()
        reset_gateway()


def test_orchestrator_and_response_unify_missing_fields_on_card_and_top_level() -> None:
    from types import SimpleNamespace

    class _FakeDispatcher:
        def dispatch(self, name, arguments, *, mode="erp", simulation_selected=False, conversation_scope=None):
            return SimpleNamespace(
                status="completed",
                approval_status="not_requested",
                result={
                    "status": "ok",
                    "mode": "erp",
                    "is_mock": False,
                    "items": [{"sku_key": "MY-DEMO-R001-BL-S", "quantity": 0, "available": 0, "reserved": 0, "store_id": None, "store_match_status": "pending_store_match"}],
                    "replenishment_ready": False,
                    "meta": {
                        "mode": "erp",
                        "source": "erp:/api/v1/inventory",
                        "updated_at": "2026-11-29T06:45:28+00:00",
                        "completeness": "complete",
                        "is_mock": False,
                        "missing_fields": ["store_id"],
                    },
                },
                sources=[{"source": "erp:/api/v1/inventory", "mode": "erp", "status": "ok", "updated_at": "2026-11-29T06:45:28+00:00", "is_mock": False}],
            )

    class _FakeLLM:
        model = "deepseek-chat"

        def __init__(self):
            self.step = 0

        def complete(self, messages, *, tools, tool_choice="auto"):
            self.step += 1
            if self.step == 1:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "agent_supply_chain", "arguments": '{"operation":"inventory_preview","sku_key":"MY-DEMO-R001-BL-S"}'}}]}
            return {"role": "assistant", "content": "总量 0，可用 0，预留 0，store_id 缺失。"}

    orch = AgentOrchestrator(client=_FakeLLM(), dispatcher=_FakeDispatcher(), external_modes=True)
    resp = orch.handle_turn("查 MY-DEMO-R001-BL-S 库存", mode="erp", simulation_selected=False)
    payload = resp.to_dict()
    assert payload["missing_fields"] == ["store_id"]
    assert payload["result_cards"][0]["missing_fields"] == ["store_id"]
    assert payload["result_cards"][0]["meta"]["missing_fields"] == ["store_id"]
    assert payload["result_cards"][0]["completeness"] == "complete"

    # 错误态卡片透出 fetched_range 与 catalog_empty
    err_resp = AgentResponse(
        status="error",
        text="库存目录分页未读完",
        tool_calls=(
            ToolTrace(
                call_id="c2",
                tool_name="agent_supply_chain",
                arguments={"operation": "list_replenishment_candidates"},
                status="error",
                result={
                    "status": "error",
                    "reason_code": "catalog_incomplete",
                    "catalog_empty": False,
                    "fetched_range": {"returned_count": 100, "total": 1382, "pages_fetched": 1, "complete": False},
                    "meta": {"source": "erp:/api/v1/inventory", "completeness": "partial", "missing_fields": ["store_id"], "total": 1382, "pages_fetched": 1, "returned_count": 100},
                },
                sources=({"source": "erp:/api/v1/inventory", "status": "error", "updated_at": "2026-11-29T06:45:28+00:00", "is_mock": False},),
                updated_at="2026-12-27T05:38:00+00:00",
                approval_status="not_requested",
                mode="erp",
            ),
        ),
        missing_fields=("store_id", "catalog_incomplete"),
        error_code="data_read_failed",
        updated_at="2026-12-27T05:38:01+00:00",
        mode="erp",
    ).to_dict()
    assert err_resp["result_cards"][0]["fetched_range"]["total"] == 1382
    assert err_resp["result_cards"][0]["catalog_empty"] is False
    assert err_resp["result_cards"][0]["reason_code"] == "catalog_incomplete"


def test_chat_js_preserves_error_details_range_and_unified_missing_fields() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js unavailable")
    syntax = subprocess.run([node, "--check", str(CHAT_JS)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    from tests.unit.test_agent_chat_ui import _DOM_SHIM

    script = "(async () => {\n" + _DOM_SHIM + r"""
const { mount } = require(process.argv[1]);
const root = makeRoot();
const payloads = [
  {
    status: "completed",
    reply: "MY-DEMO-R001-BL-S 库存为 0。",
    mode: "erp",
    is_mock: false,
    approval_status: "not_requested",
    missing_fields: ["store_id"],
    tool_calls: [{ name: "agent_supply_chain", status: "completed", arguments: { operation: "inventory_preview", sku_key: "MY-DEMO-R001-BL-S" }, result: { status: "ok", meta: { missing_fields: ["store_id"] } } }],
    result_cards: [{ title: "agent_supply_chain", status: "ok", mode: "erp", fields: { status: "ok", meta: { missing_fields: ["store_id"], completeness: "complete" } }, meta: { missing_fields: ["store_id"], completeness: "complete" }, missing_fields: ["store_id"], sources: [{ source: "erp:/api/v1/inventory", updated_at: "2026-11-29T06:45:28+00:00", freshness: "live", status: "ok" }], updated_at: "2026-12-27T05:37:29+00:00" }],
    sources: [{ source: "erp:/api/v1/inventory", updated_at: "2026-11-29T06:45:28+00:00", freshness: "live", status: "ok" }],
    updated_at: "2026-12-27T05:37:30+00:00",
  },
  {
    status: "error",
    error: "data_read_failed",
    error_code: "data_read_failed",
    message: "库存目录分页未读完：已读取 100/1382 条（共 1 页，分页未读完），并非没有商品。",
    mode: "erp",
    is_mock: false,
    missing_fields: ["store_id", "catalog_incomplete"],
    tool_calls: [{ name: "agent_supply_chain", status: "error", arguments: { operation: "list_replenishment_candidates" }, result: { reason_code: "catalog_incomplete", catalog_empty: false, fetched_range: { returned_count: 100, total: 1382, pages_fetched: 1, complete: false } } }],
    result_cards: [{ title: "agent_supply_chain", status: "error", mode: "erp", reason_code: "catalog_incomplete", catalog_empty: false, fetched_range: { returned_count: 100, total: 1382, pages_fetched: 1, complete: false }, missing_fields: ["store_id"], meta: { source: "erp:/api/v1/inventory", completeness: "partial", total: 1382, returned_count: 100, pages_fetched: 1, missing_fields: ["store_id"] }, sources: [{ source: "erp:/api/v1/inventory", updated_at: "2026-11-29T06:45:28+00:00", status: "error" }], updated_at: "2026-12-27T05:38:00+00:00" }],
    sources: [{ source: "erp:/api/v1/inventory", updated_at: "2026-11-29T06:45:28+00:00", status: "error" }],
    updated_at: "2026-12-27T05:38:01+00:00",
  },
];
let idx = 0;
const app = mount(root, {
  initialMode: "erp",
  fetchImpl: async () => ({ ok: true, status: 200, json: async () => payloads[idx++] }),
});
const input = app.element.querySelector(".ac-input");
const form = app.element.querySelector(".ac-compose");
input.value = "查库存";
await form.requestSubmit();
const okText = app.element.textContent;
input.value = "列候选";
await form.requestSubmit();
const fullText = app.element.textContent;
app.destroy();
console.log(JSON.stringify({ okText, fullText }));
})().catch((e) => { console.error(e.stack || e); process.exitCode = 1; });"""

    proc = subprocess.run([node, "-e", script, str(CHAT_JS)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    # 卡片和回复区均出现统一的 store_id（店铺缺失/未绑定）提示
    assert out["okText"].count("store_id（店铺缺失/未绑定）") >= 2
    # 错误态保留工具调用过程、结果卡片、已读取范围、来源和响应时间
    assert "工具调用过程 · 1 项" in out["fullText"]
    assert "已读取范围（非完整目录）" in out["fullText"]
    assert "已读取 100 / 1382 条" in out["fullText"]
    assert "并非没有商品" in out["fullText"]
    assert "erp:/api/v1/inventory" in out["fullText"]
    assert "2026-12-27T05:38:01+00:00" in out["fullText"]
