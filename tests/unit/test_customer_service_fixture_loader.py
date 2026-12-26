from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.customer_service.infrastructure.fixture_loader import _amount_boundary, load_bundle


def test_offline_bundle_preserves_string_ids_sources_mock_flags_and_decimal_refunds():
    bundle = load_bundle()
    assert bundle.dataset_id == "customer-service-demo-v1"
    assert all(isinstance(row.event_id, str) for row in bundle.fulfillments + bundle.rma_events)
    assert any(row.order_id == "ORD-000001" for row in bundle.rma_events)
    assert all(row.is_mock for row in bundle.fulfillments + bundle.rma_events)
    assert all(row.source for row in bundle.fulfillments + bundle.rma_events)
    assert next(row for row in bundle.rma_events if row.refunded_amount is not None).refunded_amount == Decimal("19.99")


def test_decimal_string_is_parsed_only_at_data_boundary_and_float_is_rejected():
    assert _amount_boundary("19.90", "amount") == Decimal("19.90")
    with pytest.raises(TypeError):
        _amount_boundary(19.9, "amount")
