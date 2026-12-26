from __future__ import annotations

import json

from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.context.agent_orchestrator.tools import AgentToolDispatcher
from ecommerce_agent_platform.context.customer_service.application.service import CustomerService
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    JsonFileReplenishmentSnapshotRepository,
)


def test_all_five_allowlisted_modules_run_only_in_explicit_demo_mode():
    dispatcher = AgentToolDispatcher()

    snapshots = dispatcher.dispatch(
        "agent_supply_chain",
        {"operation": "list_snapshots"},
        simulation_selected=True,
    )
    snapshot_id = snapshots.result["snapshots"][0]["snapshot_id"]
    replenishment = dispatcher.dispatch(
        "agent_supply_chain",
        {"operation": "replenishment_preview", "snapshot_id": snapshot_id},
        simulation_selected=True,
    )
    assert "calculation" in replenishment.result
    assert "未创建采购单或草稿" in replenishment.result["note"]

    research = dispatcher.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US"},
        simulation_selected=True,
    )
    assert research.result["keyword"] == "pet water fountain"
    assert "contains_simulated" in research.result

    profit = dispatcher.dispatch(
        "agent_profit_reconciliation",
        {"dataset_id": "normal"},
        simulation_selected=True,
    )
    assert profit.result["dataset_id"] == "normal"
    assert profit.sources

    advertising = dispatcher.dispatch(
        "agent_advertising_operations",
        {"operation": "diagnose"},
        simulation_selected=True,
    )
    assert advertising.result["is_mock"] is True
    assert advertising.sources[0]["is_mock"] is True

    customer = dispatcher.dispatch(
        "agent_customer_service",
        {"operation": "analyze_ticket", "ticket_id": CustomerService().ticket_ids()[0]},
        simulation_selected=True,
    )
    assert customer.result["audit_record"]["message_sent"] is False
    assert customer.result["audit_record"]["refund_executed"] is False
    assert customer.approval_status in {"not_requested", "pending_human_review"}


def test_supply_chain_preview_matches_existing_fixture_catalog():
    expected_ids = {
        str(getattr(item, "snapshot_id", getattr(item, "sku_key", "")))
        for item in JsonFileReplenishmentSnapshotRepository().list_snapshots()
    }
    result = AgentToolDispatcher().dispatch(
        "agent_supply_chain",
        {"operation": "list_snapshots"},
        simulation_selected=True,
    )
    actual_ids = {row["snapshot_id"] for row in result.result["snapshots"]}
    assert actual_ids == expected_ids


def test_read_only_business_tool_result_serializes_to_ui_card_contract():
    class ToolCallingClient:
        def __init__(self):
            self.calls = 0

        def complete(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call-list-snapshots",
                        "type": "function",
                        "function": {
                            "name": "agent_supply_chain",
                            "arguments": json.dumps({"operation": "list_snapshots"}),
                        },
                    }],
                }
            assert any(message.get("role") == "tool" for message in messages)
            return {"role": "assistant", "content": "已读取本地演示快照。", "tool_calls": []}

    client = ToolCallingClient()
    response = AgentOrchestrator(client=client, dispatcher=AgentToolDispatcher()).handle_turn(
        "列出可用的补货演示快照",
        mode="mock",
    )
    payload = response.to_dict()

    assert client.calls == 2
    assert payload["reply"] == "已读取本地演示快照。"
    assert payload["conversation_id"]
    assert payload["mode"] == "mock"
    assert payload["is_mock"] is True
    assert len(payload["tool_calls"]) == 1
    assert payload["tool_calls"][0]["name"] == "agent_supply_chain"
    assert payload["tool_calls"][0]["arguments"] == {"operation": "list_snapshots"}
    assert len(payload["result_cards"]) == 1
    card = payload["result_cards"][0]
    assert card["title"] == "agent_supply_chain"
    assert card["fields"]["snapshots"]
    assert "只读列出" in card["fields"]["note"]
    assert card["sources"][0]["is_mock"] is True
    assert card["mode"] == "mock"
    assert card["is_mock"] is True
    assert payload["sources"] == card["sources"]


def test_supply_chain_preview_resolves_unique_sku_key_and_rejects_missing():
    dispatcher = AgentToolDispatcher()
    outcome = dispatcher.dispatch(
        "agent_supply_chain",
        {"operation": "replenishment_preview", "sku_key": "store-A_T恤_白_M"},
        simulation_selected=True,
        mode="mock",
    )
    assert outcome.status == "success"
    assert outcome.result["snapshot_id"] == "white_tshirt_m"
    assert outcome.result["calculation"]["suggested_qty"] == 240
    assert outcome.result["calculation"]["cargo_value_cny"] == "4800.00"
    assert outcome.sources[0]["is_mock"] is True

    # 多轮模拟：先列快照，再按 sku_key 追问试算，不得触发 KeyError('snapshot_id')
    class TwoTurnSkuClient:
        def __init__(self):
            self.step = 0

        def complete(self, messages, **kwargs):
            self.step += 1
            if self.step == 1:
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call-list",
                        "type": "function",
                        "function": {
                            "name": "agent_supply_chain",
                            "arguments": json.dumps({"operation": "list_snapshots"}),
                        },
                    }],
                }
            if self.step == 2:
                return {"role": "assistant", "content": "已列出快照。", "tool_calls": []}
            if self.step == 3:
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call-preview",
                        "type": "function",
                        "function": {
                            "name": "agent_supply_chain",
                            "arguments": json.dumps(
                                {"operation": "replenishment_preview", "sku_key": "store-A_T恤_白_M"},
                                ensure_ascii=False,
                            ),
                        },
                    }],
                }
            return {"role": "assistant", "content": "建议补货 240 件，货值 4800.00 元（模拟数据，仅供建议）。", "tool_calls": []}

    orchestrator = AgentOrchestrator(client=TwoTurnSkuClient(), dispatcher=dispatcher)
    first = orchestrator.handle_turn("列出可用于补货试算的商品快照", mode="mock")
    second = orchestrator.handle_turn(
        "用刚才第一条快照试算补货，只给建议",
        conversation_id=first.conversation_id,
        mode="mock",
    )
    payload = second.to_dict()
    assert payload["status"] == "completed"
    assert payload["conversation_id"] == first.conversation_id
    assert payload["tool_calls"][0]["result"]["calculation"]["suggested_qty"] == 240
    assert payload["tool_calls"][0]["result"]["calculation"]["cargo_value_cny"] == "4800.00"

    # 不存在的 SKU 必须受控报错（invalid_tool_arguments），不得抛出 KeyError
    missing_res = AgentOrchestrator(
        client=type(
            "_MissClient",
            (),
            {
                "complete": lambda self, messages, **kwargs: {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call-miss",
                        "type": "function",
                        "function": {
                            "name": "agent_supply_chain",
                            "arguments": json.dumps({"operation": "replenishment_preview", "sku_key": "NO-SUCH-SKU"}),
                        },
                    }],
                }
            },
        )(),
        dispatcher=dispatcher,
    ).handle_turn("试算不存在的 SKU", mode="mock")
    assert missing_res.to_dict()["tool_calls"][0]["status"] == "invalid_tool_arguments"


def test_supply_chain_preview_rejects_snapshot_scope_conflicts_and_ambiguity(monkeypatch, tmp_path):
    from ecommerce_agent_platform.context.supply_chain.infrastructure import mock_snapshot_repository as msr

    dispatcher = AgentToolDispatcher()

    def _run_via_orchestrator(args: dict):
        class OneCallClient:
            def __init__(self):
                self.step = 0

            def complete(self, messages, **kwargs):
                self.step += 1
                if self.step == 1:
                    return {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call-scope",
                            "type": "function",
                            "function": {
                                "name": "agent_supply_chain",
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }],
                    }
                return {"role": "assistant", "content": "已返回白色商品结果", "tool_calls": []}

        return AgentOrchestrator(client=OneCallClient(), dispatcher=dispatcher).handle_turn(
            "试算补货", mode="mock"
        ).to_dict()

    # 1. Codex 反例组合冲突 + 三类单字段冲突
    for bad_args, expected_field in (
        (
            {
                "operation": "replenishment_preview",
                "snapshot_id": "white_tshirt_m",
                "sku_key": "TEE-RD-S",
                "warehouse_id": "absent",
            },
            "sku_key",
        ),
        (
            {
                "operation": "replenishment_preview",
                "snapshot_id": "white_tshirt_m",
                "sku_key": "TEE-RD-S",
            },
            "sku_key",
        ),
        (
            {
                "operation": "replenishment_preview",
                "snapshot_id": "white_tshirt_m",
                "store_id": "store-OTHER",
            },
            "store_id",
        ),
        (
            {
                "operation": "replenishment_preview",
                "snapshot_id": "white_tshirt_m",
                "warehouse_id": "absent",
            },
            "warehouse_id",
        ),
        (
            {
                "operation": "replenishment_preview",
                "snapshot_id": "no_such_snapshot",
            },
            "no_such_snapshot",
        ),
    ):
        payload = _run_via_orchestrator(bad_args)
        assert payload["status"] == "error", bad_args
        assert payload["error_code"] == "data_read_failed", bad_args
        assert payload["tool_calls"][0]["status"] == "invalid_tool_arguments", bad_args
        assert expected_field in payload["tool_calls"][0]["result"]["message"], bad_args
        assert "calculation" not in payload["tool_calls"][0]["result"], bad_args
        assert "已返回白色商品结果" not in payload["reply"], bad_args

    # 2. 全字段一致 / 仅 snapshot_id / 仅 sku_key 均正常通过
    for ok_args in (
        {
            "operation": "replenishment_preview",
            "snapshot_id": "white_tshirt_m",
            "sku_key": "store-A_T恤_白_M",
            "store_id": "store-A",
            "warehouse_id": "US-FBA-01",
        },
        {"operation": "replenishment_preview", "snapshot_id": "white_tshirt_m"},
        {"operation": "replenishment_preview", "sku_key": "TEE-RD-S"},
    ):
        outcome = dispatcher.dispatch("agent_supply_chain", ok_args, simulation_selected=True, mode="mock")
        assert outcome.status == "success", ok_args

    # 3. 同一 sku_key 匹配多条快照且未指定唯一 snapshot_id/店仓时必须受控拒绝
    orig_path = msr.default_demo_snapshot_path()
    raw_doc = json.loads(orig_path.read_text(encoding="utf-8"))
    dup = json.loads(json.dumps(raw_doc["snapshots"][0]))
    dup["snapshot_id"] = "white_tshirt_m_store_b"
    dup["store_id"] = "store-B"
    raw_doc["snapshots"].append(dup)
    dup_file = tmp_path / "dup_snapshots.json"
    dup_file.write_text(json.dumps(raw_doc, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(msr, "default_demo_snapshot_path", lambda: dup_file)
    ambiguous = _run_via_orchestrator(
        {"operation": "replenishment_preview", "sku_key": "store-A_T恤_白_M"}
    )
    assert ambiguous["status"] == "error"
    assert ambiguous["tool_calls"][0]["status"] == "invalid_tool_arguments"
    assert "多条本地快照" in ambiguous["tool_calls"][0]["result"]["message"]
