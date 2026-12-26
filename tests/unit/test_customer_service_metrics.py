from datetime import date
from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.customer_service.application.metrics import (
    calculate_return_rate,
    calculate_rma_metrics,
    format_rate_percent,
)
from ecommerce_agent_platform.context.customer_service.domain.models import Period
from ecommerce_agent_platform.context.customer_service.infrastructure.fixture_loader import load_bundle


PERIOD = Period(date(2026, 12, 1), date(2026, 12, 15))


def test_acc037_100_fulfilled_five_returns_is_exactly_five_percent():
    bundle = load_bundle()
    result = calculate_rma_metrics(
        store_id="store-A",
        sku_key="store-A_T恤_白_M",
        period=PERIOD,
        fulfillments=bundle.fulfillments,
        rma_events=bundle.rma_events,
    )
    assert result.fulfilled_units == 100
    assert result.returned_units == 5
    assert result.return_rate == Decimal("0.05")
    assert format_rate_percent(result.return_rate) == "5.00%"
    assert result.application_units == 6
    assert result.sellable_restocked_units == 3
    assert result.refunded_amount_by_currency == {"USD": Decimal("99.95")}


def test_acc037_two_fulfilled_one_return_is_low_sample_not_quality_conclusion():
    bundle = load_bundle()
    result = calculate_rma_metrics(
        store_id="store-A",
        sku_key="store-A_Cap_LowSample",
        period=PERIOD,
        fulfillments=bundle.fulfillments,
        rma_events=bundle.rma_events,
    )
    assert result.fulfilled_units == 2
    assert result.returned_units == 1
    assert result.return_rate == Decimal("0.5")
    assert format_rate_percent(result.return_rate) == "50.00%"
    assert result.low_sample is True
    assert "low_sample_warning_no_quality_defect_inference" in result.missing_reasons
    assert not hasattr(result, "quality_defect")


def test_missing_or_zero_denominator_is_unknown_and_never_imputed():
    assert calculate_return_rate(5, None) is None
    assert calculate_return_rate(5, 0) is None
    assert format_rate_percent(None) == "未知"
    bundle = load_bundle()
    returns = tuple(row for row in bundle.rma_events if row.sku_key == "store-A_T恤_白_M")
    result = calculate_rma_metrics(
        store_id="store-A",
        sku_key="store-A_T恤_白_M",
        period=PERIOD,
        fulfillments=(),
        rma_events=returns,
    )
    assert result.fulfilled_units is None
    assert result.returned_units == 5
    assert result.return_rate is None
    assert "fulfilled_units_missing_or_incomplete" in result.missing_reasons


def test_low_sample_threshold_below_at_and_above_default_are_explicitly_configurable():
    bundle = load_bundle()
    fulfillments = tuple(row for row in bundle.fulfillments if row.sku_key == "store-A_Cap_LowSample")
    rmas = tuple(row for row in bundle.rma_events if row.sku_key == "store-A_Cap_LowSample")
    below = calculate_rma_metrics(store_id="store-A", sku_key="store-A_Cap_LowSample", period=PERIOD, fulfillments=fulfillments, rma_events=rmas, low_sample_threshold=3)
    at = calculate_rma_metrics(store_id="store-A", sku_key="store-A_Cap_LowSample", period=PERIOD, fulfillments=fulfillments, rma_events=rmas, low_sample_threshold=2)
    above = calculate_rma_metrics(store_id="store-A", sku_key="store-A_Cap_LowSample", period=PERIOD, fulfillments=fulfillments, rma_events=rmas, low_sample_threshold=1)
    assert below.low_sample is True
    assert at.low_sample is False
    assert above.low_sample is False


def test_return_rate_uses_decimal_and_half_up_display_without_intermediate_rounding():
    assert calculate_return_rate(1, 6) == Decimal(1) / Decimal(6)
    assert format_rate_percent(calculate_return_rate(1, 6)) == "16.67%"
    assert format_rate_percent(Decimal("0.12345")) == "12.35%"
    with pytest.raises(TypeError):
        calculate_return_rate(1.0, 6)  # type: ignore[arg-type]
