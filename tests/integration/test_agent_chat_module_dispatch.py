from __future__ import annotations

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
