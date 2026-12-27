"""04-B-7 AGY 供应链对话定向回归测试（纯离线合成数据，零外网、零真实凭据）。

覆盖：
1. 明确 SKU（含经 list_replenishment_candidates 误路由或直接查补货候选）直走 inventory_preview，绝不扫描全量库存目录；
2. _combination_allowed 按 sku_key/store_id/warehouse_id 精确查询，不因全库分页不完整而误报 catalog_incomplete；
3. MY-DEMO-R001-BL-S 零值（quantity/available/reserved=0）完整保留、pending_store_match 与 store_id 缺失提示一致；
4. 无 SKU 查补货候选在分页不完整时显示 fetched_range、catalog_empty=False 与 next_step，不推断全局结论；
5. 脱敏损坏编号拦截（sku_identifier_corrupted）与 SkuAliasSession 保护不退化；
6. 其他四个工具调度保持不变，不回退 mock。
"""
from __future__ import annotations

from types import SimpleNamespace

from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.context.agent_orchestrator.tools import (
    AgentToolDispatcher,
    tool_definitions,
)
from ecommerce_agent_platform.infrastructure.database.contracts import make_envelope
from ecommerce_agent_platform.interface.web.adapters.gateway import reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import register_data_service, reset_registry
from ecommerce_agent_platform.interface.web.services import SUPPLY


class _TrackingErpService:
    """记录每次 read 调用的 dataset 与 filters；无 sku_key 的 inventory 读取模拟 100/1382 部分分页。"""

    def __init__(self, *, rows: list[dict], partial_unfiltered: bool = True) -> None:
        self._erp_client = object()
        self.rows = rows
        self.partial_unfiltered = partial_unfiltered
        self.calls: list[tuple[str, dict]] = []

    def read(self, dataset: str, filters: dict, mode: str = "erp", **_kwargs) -> dict:
        flt = dict(filters or {})
        self.calls.append((dataset, flt))
        if dataset != "inventory":
            return make_envelope(
                status="ok",
                mode="erp",
                source=f"erp:/api/v1/{dataset}",
                data=[],
                extra_meta={"total": 0, "pages_fetched": 1, "returned_count": 0},
            )
        sku = str(flt.get("sku_key") or "").strip()
        store = str(flt.get("store_id") or "").strip()
        wh = str(flt.get("warehouse_id") or "").strip()
        if not sku and self.partial_unfiltered:
            return make_envelope(
                status="pending_verification",
                mode="erp",
                source="erp:/api/v1/inventory",
                updated_at="2026-11-29T06:45:28+00:00",
                completeness="partial",
                missing_fields=["store_id"],
                data=self.rows[:1],
                extra_meta={"total": 1382, "pages_fetched": 1, "returned_count": 100},
                reason_code="partial_pagination",
                message="仅拉取 100/1382 条记录",
            )
        matched = []
        for row in self.rows:
            if sku and str(row.get("sku") or row.get("sku_key") or "") != sku:
                continue
            if store and str(row.get("store_id") or row.get("store_name") or "") != store:
                continue
            if wh and str(row.get("warehouse_id") or row.get("wid") or row.get("warehouse_name") or "") != wh:
                continue
            matched.append(row)
        return make_envelope(
            status="ok",
            mode="erp",
            source="erp:/api/v1/inventory",
            updated_at="2026-11-29T06:45:28+00:00",
            completeness="complete",
            data=matched,
            extra_meta={"total": len(matched), "pages_fetched": 1, "returned_count": len(matched)},
        )


_DEMO_ZERO_ROW = {
    "id": 1536,
    "tenant_id": 1,
    "sku": "MY-DEMO-R001-BL-S",
    "wid": "322",
    "warehouse_name": "我的专属演示仓",
    "store_id": 0,
    "store_name": "",
    "quantity": 0,
    "available": 0,
    "batch_no": "POST-IN-90418-MY-DEMO-R001-BL-S",
    "updated_at": "2026-11-29T06:45:28+00:00",
}

_MATCHED_ROW = {
    "sku": "SKU-MATCH-01",
    "wid": "WH-01",
    "warehouse_id": "WH-01",
    "warehouse_name": "WH-01",
    "store_id": "STORE-01",
    "store_name": "STORE-01",
    "quantity": 10,
    "available": 8,
    "updated_at": "2026-11-29T06:45:28+00:00",
}


def test_explicit_sku_bypasses_catalog_scan_and_preserves_zero_and_missing_store() -> None:
    svc = _TrackingErpService(rows=[_DEMO_ZERO_ROW, _MATCHED_ROW], partial_unfiltered=True)
    register_data_service(svc)
    reset_gateway()
    try:
        dispatcher = AgentToolDispatcher()

        # 1. 即使模型误选 list_replenishment_candidates，只要携带明确 sku_key 就直走 inventory_preview，不得无 SKU 扫目录
        outcome = dispatcher.dispatch(
            "agent_supply_chain",
            {"operation": "list_replenishment_candidates", "sku_key": "MY-DEMO-R001-BL-S"},
            mode="erp",
            simulation_selected=False,
        )
        assert outcome.status == "success"
        assert all(flt.get("sku_key") == "MY-DEMO-R001-BL-S" for ds, flt in svc.calls if ds == "inventory")
        item = outcome.result["items"][0]
        assert item["sku_key"] == "MY-DEMO-R001-BL-S"
        assert item["quantity"] == 0
        assert item["available"] == 0
        assert item["reserved"] == 0
        assert item["store_id"] is None
        assert item["store_match_status"] == "pending_store_match"
        assert outcome.result["meta"]["source"] == "erp:/api/v1/inventory"
        assert outcome.result["meta"]["missing_fields"] == ["store_id"]
        assert outcome.result["replenishment_ready"] is False

        # 2. 直接调 SUPPLY.replenishment_candidates 带 sku_key 同样不得扫全量目录
        svc.calls.clear()
        direct = SUPPLY.replenishment_candidates({"mode": "erp", "sku_key": "MY-DEMO-R001-BL-S"})
        assert direct["status"] == "ok"
        assert all(flt.get("sku_key") == "MY-DEMO-R001-BL-S" for ds, flt in svc.calls if ds == "inventory")
        assert direct["items"][0]["quantity"] == 0
        assert direct["items"][0]["available"] == 0
        assert direct["items"][0]["reserved"] == 0

        # 3. 脱敏损坏编号即使通过 list_replenishment_candidates 传入也必须拦截
        bad = dispatcher.dispatch(
            "agent_supply_chain",
            {"operation": "list_replenishment_candidates", "sku_key": "[电话已遮蔽]"},
            mode="erp",
            simulation_selected=False,
        )
        assert bad.status == "error"
        assert bad.result["reason_code"] == "sku_identifier_corrupted"
    finally:
        reset_registry()
        reset_gateway()


def test_combination_allowed_scopes_by_sku_without_full_catalog_scan() -> None:
    svc = _TrackingErpService(rows=[_MATCHED_ROW], partial_unfiltered=True)
    register_data_service(svc)
    reset_gateway()
    try:
        # 已知店仓与 SKU 时，不得触发无 sku_key 的全量目录读取
        assert SUPPLY._combination_allowed("erp", "STORE-01", "WH-01", "SKU-MATCH-01") is None
        assert all(flt.get("sku_key") == "SKU-MATCH-01" for ds, flt in svc.calls if ds == "inventory")

        # 不存在的组合返回 invalid_combination 而非 catalog_incomplete
        svc.calls.clear()
        blocked = SUPPLY._combination_allowed("erp", "BAD-STORE", "BAD-WH", "SKU-MISSING")
        assert blocked is not None
        assert blocked["status"] == "error"
        assert blocked["reason_code"] == "invalid_combination"
        assert blocked["recommendations_blocked"] is True
        assert all(flt.get("sku_key") == "SKU-MISSING" for ds, flt in svc.calls if ds == "inventory")
    finally:
        reset_registry()
        reset_gateway()


def test_no_sku_candidates_reports_fetched_range_without_global_claims() -> None:
    svc = _TrackingErpService(rows=[_DEMO_ZERO_ROW, _MATCHED_ROW], partial_unfiltered=True)
    register_data_service(svc)
    reset_gateway()
    try:
        res = SUPPLY.replenishment_candidates({"mode": "erp"})
        assert res["status"] == "error"
        assert res["reason_code"] == "catalog_incomplete"
        assert res["catalog_empty"] is False
        assert res["fetched_range"] == {
            "returned_count": 100,
            "total": 1382,
            "pages_fetched": 1,
            "complete": False,
        }
        assert "100/1382" in res["message"]
        assert "并非没有商品" in res["message"]
        assert res["skus"] == []
        assert res.get("next_step")
    finally:
        reset_registry()
        reset_gateway()


def test_prompt_and_tool_defs_prioritize_inventory_preview_for_explicit_sku() -> None:
    erp_defs = {t["function"]["name"]: t["function"]["description"] for t in tool_definitions(mode="erp", external_modes=True)}
    sc_desc = erp_defs["agent_supply_chain"]
    assert "inventory_preview" in sc_desc
    assert "不得先调用 list_replenishment_candidates" in sc_desc
    assert "list_replenishment_candidates" in sc_desc
    # 其他 4 个工具定义仍在白名单中且未被删改
    assert set(erp_defs) == {
        "agent_supply_chain",
        "agent_product_research",
        "agent_profit_reconciliation",
        "agent_advertising_operations",
        "agent_customer_service",
    }

    captured_messages: list[list[dict]] = []

    class _FakeLLM:
        model = "deepseek-chat"

        def complete(self, messages, *, tools, tool_choice="auto"):
            captured_messages.append(messages)
            if len(captured_messages) == 1:
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "agent_supply_chain",
                            "arguments": '{"operation":"list_replenishment_candidates","sku_key":"MY-DEMO-R001-BL-S"}',
                        },
                    }],
                }
            return {"role": "assistant", "content": "MY-DEMO-R001-BL-S 总量 0，可用 0，预留 0，store_id 缺失。"}

    svc = _TrackingErpService(rows=[_DEMO_ZERO_ROW], partial_unfiltered=True)
    register_data_service(svc)
    reset_gateway()
    try:
        orch = AgentOrchestrator(client=_FakeLLM(), dispatcher=AgentToolDispatcher(), external_modes=True)
        resp = orch.handle_turn("帮我看下 MY-DEMO-R001-BL-S 还有多少货，要不要补货？", mode="erp", simulation_selected=False)
        payload = resp.to_dict()
        sys_prompt = captured_messages[0][0]["content"]
        assert "inventory_preview" in sys_prompt
        assert "严禁先调用 list_replenishment_candidates" in sys_prompt
        assert payload["status"] == "completed"
        assert payload["missing_fields"] == ["store_id"]
        assert payload["result_cards"][0]["missing_fields"] == ["store_id"]
        assert all(flt.get("sku_key") == "MY-DEMO-R001-BL-S" for ds, flt in svc.calls if ds == "inventory")
    finally:
        reset_registry()
        reset_gateway()
