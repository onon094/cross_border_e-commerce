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
