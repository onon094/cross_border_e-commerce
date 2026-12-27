"""04-B-4 供应链对话 SKU 临时标识往返、脱敏边界与导入状态区分专项离线测试（全合成数据，禁网）。"""
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from ecommerce_agent_platform.context.agent_orchestrator.anonymization import (
    SkuAliasSession,
    anonymize_text,
    contains_redaction_placeholder,
)
from ecommerce_agent_platform.infrastructure.imports.service import (
    get_import_service,
    reset_import_service,
)
from ecommerce_agent_platform.interface.web import bootstrap, chat_api
from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web.adapters.gateway import reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import reset_registry
from ecommerce_agent_platform.interface.web.services import SUPPLY

_UPDATED_AT = "2026-11-19T14:18:25+08:00"
_SKU_A = "CS-DEMO-20261119-A"
_SKU_B = "CS-DEMO-20261119-B"
_UNKNOWN_SKU = "CS-UNKNOWN-20261119-Z"


def _seed_synthetic_inventory() -> None:
    reset_import_service()
    svc = get_import_service()
    csv_text = (
        "store_id,warehouse_id,sku_key,quantity,available\n"
        f"10,315,{_SKU_A},18,18\n"
        f"10,315,{_SKU_B},14,14\n"
    )
    with patch(
        "ecommerce_agent_platform.infrastructure.imports.service.now_iso",
        return_value=_UPDATED_AT,
    ):
        res = svc.import_bytes("inventory", "synth_inventory.csv", csv_text.encode("utf-8"))
    assert res["status"] == "ok" and res["data"]["imported"] == 2


def test_anonymization_strict_unknown_vs_catalog_alias_and_phone_protection() -> None:
    # 1. 无目录白名单时：裸 SKU 与 sku_key= 仍按电话规则拦截（不允许任意声明即免检）；真实电话必须遮蔽
    for raw in (_SKU_A, f"商品 {_SKU_A} 库存", f"sku_key={_SKU_A}", _UNKNOWN_SKU):
        masked = anonymize_text(raw)
        assert "[已隐去电话]" in masked, (raw, masked)
    assert "[已隐去电话]" in anonymize_text("电话13800138000")
    assert "[已隐去电话]" in anonymize_text("联系电话：13800138000")
    assert "[已隐去电话]" in anonymize_text("备用 415.555.2671")

    # 2. 有本地目录精确匹配时：四种写法均转为可逆临时标识，同时同句真实电话与未知编号仍严格遮蔽
    session = SkuAliasSession(known_skus=(_SKU_A, _SKU_B))
    samples = (
        _SKU_A,
        f"SKU: {_SKU_A}",
        f"商品 {_SKU_A} 库存",
        f"sku_key={_SKU_A}",
    )
    for sample in samples:
        shielded = anonymize_text(sample, sku_alias_session=session)
        assert "20261119" not in shielded
        assert "SKU_REF_001" in shielded
        assert session.restore_text(shielded) == sample

    mixed = f"查 {_SKU_A} 和未知 {_UNKNOWN_SKU}，买家电话13800138000"
    shielded_mixed = anonymize_text(mixed, sku_alias_session=session)
    assert "SKU_REF_001" in shielded_mixed
    assert "20261119" not in shielded_mixed
    assert "13800138000" not in shielded_mixed
    assert shielded_mixed.count("[已隐去电话]") == 2
    restored_mixed = session.restore_text(shielded_mixed)
    assert _SKU_A in restored_mixed
    assert "13800138000" not in restored_mixed
    assert _UNKNOWN_SKU not in restored_mixed

    assert contains_redaction_placeholder("CS-DEMO-[已隐去电话]-A") is True
    assert contains_redaction_placeholder("CS-DEMO-[电话已遮蔽]-A") is True
    assert contains_redaction_placeholder(_SKU_A) is False


def test_import_status_distinction_empty_nomatch_corrupted_combo_and_ok() -> None:
    reset_import_service()
    # 1. 数据集为空 -> import_empty
    empty_res = get_import_service().read_dataset("inventory", {"store_id": "10", "warehouse_id": "315", "sku_key": _SKU_A})
    assert empty_res["reason_code"] == "import_empty"
    assert empty_res["meta"]["stored_rows"] == 0

    # 2. 导入 2 条合成库存
    _seed_synthetic_inventory()

    # 3. 筛选无匹配（未知编号）-> import_no_match / filter_no_match，绝非 import_empty
    ds_nomatch = get_import_service().read_dataset("inventory", {"store_id": "10", "warehouse_id": "315", "sku_key": "NONEXIST-SKU"})
    assert ds_nomatch["reason_code"] == "import_no_match"
    assert ds_nomatch["meta"]["stored_rows"] == 2
    prev_nomatch = SUPPLY.inventory_preview({"mode": "import", "store_id": "10", "warehouse_id": "315", "sku_key": "NONEXIST-SKU"})
    assert prev_nomatch["reason_code"] == "filter_no_match"
    assert "尚未导入" not in (prev_nomatch.get("message") or "")

    # 4. 编号损坏 -> sku_identifier_corrupted（不查询导入库、不误报 import_empty）
    prev_corrupt = SUPPLY.inventory_preview({"mode": "import", "store_id": "10", "warehouse_id": "315", "sku_key": "CS-DEMO-[已隐去电话]-A"})
    assert prev_corrupt["status"] == "error"
    assert prev_corrupt["reason_code"] == "sku_identifier_corrupted"

    # 5. 店仓组合不符 -> invalid_combination
    prev_combo = SUPPLY.inventory_preview({"mode": "import", "store_id": "99", "warehouse_id": "315", "sku_key": _SKU_A})
    assert prev_combo["status"] == "error"
    assert prev_combo["reason_code"] == "invalid_combination"

    # 6. 精确匹配 A / B -> status="ok"，明确包含总量、可用量、更新时间、来源，且标明缺销量仅阻止补货建议
    prev_a = SUPPLY.inventory_preview({"mode": "import", "store_id": "10", "warehouse_id": "315", "sku_key": _SKU_A})
    assert prev_a["status"] == "ok"
    assert prev_a["items"][0]["quantity"] == 18 and prev_a["items"][0]["available"] == 18
    assert prev_a["meta"]["updated_at"] == _UPDATED_AT
    assert prev_a["meta"]["source"] == "import:inventory"
    assert prev_a["replenishment_ready"] is False

    prev_b = SUPPLY.inventory_preview({"mode": "import", "store_id": "10", "warehouse_id": "315", "sku_key": _SKU_B})
    assert prev_b["status"] == "ok"
    assert prev_b["items"][0]["quantity"] == 14 and prev_b["items"][0]["available"] == 14

    reset_import_service()


def test_http_chat_import_sku_roundtrip_followup_and_erp_no_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERP_CREDENTIAL_PROFILE_PATH", str(tmp_path / "no_erp.dpapi"))
    monkeypatch.setenv("ERP_DATA_SQLITE_PATH", str(tmp_path / "chat_04b4.sqlite3"))
    for k in ("ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET", "ERP_CA_BUNDLE"):
        monkeypatch.delenv(k, raising=False)
    bootstrap.reset_bootstrap()
    reset_registry()
    reset_gateway()
    _seed_synthetic_inventory()

    seen_model_messages: list[str] = []

    class _RecordingLLM:
        model = "deepseek-chat"

        def __init__(self) -> None:
            self.step = 0

        def complete(self, messages, *, tools, tool_choice="auto"):
            seen_model_messages.append(json.dumps(messages, ensure_ascii=False))
            self.step += 1
            # Turn 1: 裸 SKU A -> 模型应看到 SKU_REF_001，并以该临时标识调工具
            if self.step == 1:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "agent_supply_chain", "arguments": json.dumps({"operation": "inventory_preview", "store_id": "10", "warehouse_id": "315", "sku_key": "SKU_REF_001"})}}]}
            if self.step == 2:
                return {"role": "assistant", "content": f"SKU_REF_001 库存总量 18，可用量 18，更新时间 {_UPDATED_AT}，来源 import:inventory。"}
            # Turn 2: 同会话追问显式 SKU B -> 模型应看到 SKU_REF_002
            if self.step == 3:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "agent_supply_chain", "arguments": json.dumps({"operation": "inventory_preview", "store_id": "10", "warehouse_id": "315", "sku_key": "SKU_REF_002"})}}]}
            if self.step == 4:
                return {"role": "assistant", "content": f"SKU_REF_002 库存总量 14，可用量 14，更新时间 {_UPDATED_AT}，来源 import:inventory。"}
            # Turn 3: 模型直接传字面目录 SKU A 到错误店仓 99/315 -> invalid_combination（服务端立即阻断第 2 轮）
            if self.step == 5:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "agent_supply_chain", "arguments": json.dumps({"operation": "inventory_preview", "store_id": "99", "warehouse_id": "315", "sku_key": _SKU_A})}}]}
            # Turn 4: 未知编号 + 真实电话 -> 模型只见到脱敏占位符；若误用损坏编号查工具则报 sku_identifier_corrupted（立即阻断）
            if self.step == 6:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c4", "type": "function", "function": {"name": "agent_supply_chain", "arguments": json.dumps({"operation": "inventory_preview", "store_id": "10", "warehouse_id": "315", "sku_key": "CS-UNKNOWN-[已隐去电话]-Z"})}}]}
            # Turn 5: ERP 未配置 -> 必须返回 erp_client_unconfigured，绝不回退 import 或 mock（立即阻断）
            if self.step == 7:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c5", "type": "function", "function": {"name": "agent_supply_chain", "arguments": json.dumps({"operation": "inventory_preview", "store_id": "10", "warehouse_id": "315", "sku_key": _SKU_A})}}]}
            return {"role": "assistant", "content": "不应到达此处。"}

    chat_api.set_chat_client(_RecordingLLM())
    srv = web_server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def post_chat(body: dict) -> tuple[int, dict]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/api/chat", json.dumps(body, ensure_ascii=False).encode("utf-8"), {"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, data

        # Turn 1: 裸 SKU A
        s1, j1 = post_chat({"mode": "import", "message": f"查店铺 10 仓库 315 的 {_SKU_A} 库存"})
        assert s1 == 200 and j1["is_mock"] is False
        assert "SKU_REF_001" in seen_model_messages[0]
        assert "20261119" not in seen_model_messages[0]
        assert "20261119" not in seen_model_messages[1]
        assert j1["tool_calls"][0]["arguments"]["sku_key"] == _SKU_A
        assert j1["tool_calls"][0]["result"]["items"][0]["quantity"] == 18
        assert j1["tool_calls"][0]["result"]["items"][0]["available"] == 18
        assert j1["tool_calls"][0]["result"]["meta"]["updated_at"] == _UPDATED_AT
        assert j1["tool_calls"][0]["result"]["meta"]["source"] == "import:inventory"
        assert _SKU_A in j1["reply"] and "SKU_REF_001" not in j1["reply"]

        # Turn 2: 同会话追问显式 SKU B
        s2, j2 = post_chat({"mode": "import", "conversation_id": j1["conversation_id"], "message": f"再查 SKU: {_SKU_B}"})
        assert s2 == 200 and j2["is_mock"] is False
        assert "SKU_REF_002" in seen_model_messages[2]
        assert "20261119" not in seen_model_messages[2]
        assert j2["tool_calls"][0]["arguments"]["sku_key"] == _SKU_B
        assert j2["tool_calls"][0]["result"]["items"][0]["quantity"] == 14
        assert j2["tool_calls"][0]["result"]["items"][0]["available"] == 14
        assert _SKU_B in j2["reply"] and "SKU_REF_002" not in j2["reply"]

        # Turn 3: 错误店仓组合 99/315 + 字面 SKU A
        s3, j3 = post_chat({"mode": "import", "conversation_id": j1["conversation_id"], "message": f"查店铺 99 仓库 315 的 {_SKU_A}"})
        assert s3 == 200 and j3["status"] == "error"
        assert j3["tool_calls"][0]["arguments"]["sku_key"] == _SKU_A
        assert j3["tool_calls"][0]["result"]["reason_code"] == "invalid_combination"

        # Turn 4: 未知编号 + 真实电话对照
        s4, j4 = post_chat({"mode": "import", "conversation_id": j1["conversation_id"], "message": f"查未知 {_UNKNOWN_SKU}，买家电话 13800138000"})
        assert s4 == 200 and j4["status"] == "error"
        assert "13800138000" not in seen_model_messages[5]
        assert _UNKNOWN_SKU not in seen_model_messages[5]
        assert j4["tool_calls"][0]["result"]["reason_code"] == "sku_identifier_corrupted"
        assert "import_empty" not in json.dumps(j4, ensure_ascii=False)

        # Turn 5: ERP 未配置绝不回退 import / mock，且不共享 import 模式的 SKU 目录
        s5, j5 = post_chat({"mode": "erp", "message": f"查店铺 10 仓库 315 的 SKU: {_SKU_A}"})
        assert s5 == 200 and j5["status"] == "error" and j5["is_mock"] is False
        erp_user_msg = json.loads(seen_model_messages[6])[-1]["content"]
        assert "SKU_REF_001" not in erp_user_msg
        assert j5["tool_calls"][0]["result"]["reason_code"] == "erp_client_unconfigured"
    finally:
        chat_api.reset_chat_runtime()
        srv.shutdown()
        srv.server_close()
        if bootstrap._SQLITE is not None:
            try:
                bootstrap._SQLITE.close()
            except Exception:
                pass
        bootstrap.reset_bootstrap()
        reset_registry()
        reset_gateway()
        reset_import_service()


def test_chat_js_preserves_demo_sku_variants_and_masks_real_phones() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js unavailable")
    chat_js = Path(__file__).resolve().parents[2] / "src/ecommerce_agent_platform/interface/web/static/chat/chat.js"
    script = r"""
const { redactSensitiveText } = require(process.argv[1]);
const samples = [
  "CS-DEMO-20261119-A",
  "SKU: CS-DEMO-20261119-A",
  "商品 CS-DEMO-20261119-A 库存",
  "sku_key=CS-DEMO-20261119-A",
  "CS-FAKE-13800138000-A",
  "联系电话：13800138000",
  "415-555-2671"
];
console.log(JSON.stringify(samples.map(s => redactSensitiveText(s).text)));
"""
    proc = subprocess.run([node, "-e", script, str(chat_js)], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout)
    assert out[0] == _SKU_A
    assert out[1] == f"SKU: {_SKU_A}"
    assert out[2] == f"商品 {_SKU_A} 库存"
    assert out[3] == f"sku_key={_SKU_A}"
    assert "13800138000" not in out[4]
    assert "13800138000" not in out[5]
    assert "415-555-2671" not in out[6]
