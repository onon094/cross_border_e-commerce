from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.advertising_operations.decisions import (
    ContractError,
    as_decimal,
    create_experiment,
    decide_inventory_budget,
    diagnose_advertising,
    propose_change,
    read_decimal,
)


def test_read_layer_accepts_numeric_strings_but_compute_layer_rejects_them_and_float():
    assert read_decimal("2.50", field="x") == Decimal("2.50")
    assert as_decimal(2, field="x") == Decimal("2")
    assert as_decimal(Decimal("2.5"), field="x") == Decimal("2.5")
    with pytest.raises(ContractError):
        as_decimal("2.50", field="x")
    with pytest.raises(ContractError):
        as_decimal(1.0, field="x")


def test_diagnosis_drills_dimensions_and_preserves_zero_id():
    rows = [
        {"id": "0012", "keyword": "k", "search_term": "s", "placement": "top", "brand_class": "brand", "impressions": 10, "clicks": 0, "conversions": 0},
        {"id": "0020", "keyword": "k2", "search_term": "s2", "placement": "rest", "brand_class": "non_brand", "impressions": 29, "clicks": 0, "conversions": 0},
        {"id": "0030", "keyword": "k3", "search_term": "s3", "placement": "product", "brand_class": "non_brand", "impressions": 31, "clicks": 1, "conversions": 0},
    ]
    result = diagnose_advertising(rows, filters={"brand_class": "non_brand"}, low_sample_cutoff=30)
    assert result["status"] == "ok"
    assert [x["id"] for x in result["dimensions"]["keyword"]] == ["0020", "0030"]
    assert result["dimensions"]["keyword"][0]["funnel_status"] == "low_exposure_low_sample"
    assert result["dimensions"]["keyword"][1]["funnel_status"] == "clicked_no_conversion"
    assert result["low_sample_cutoff"]["value"] == 30


@pytest.mark.parametrize("impressions, expected", [(29, "low_exposure_low_sample"), (30, "shown_no_click"), (31, "shown_no_click")])
def test_low_exposure_cutoff_below_equal_above_is_configurable(impressions, expected):
    result = diagnose_advertising([{"id": "0001", "keyword": "k", "impressions": impressions, "clicks": 0, "conversions": 0}], low_sample_cutoff=30)
    assert result["dimensions"]["keyword"][0]["funnel_status"] == expected


@pytest.mark.parametrize("clicks, expected", [(29, True), (30, False), (31, False)])
def test_low_sample_warning_uses_click_threshold(clicks, expected):
    result = diagnose_advertising([{"id": "0001", "keyword": "k", "impressions": 100, "clicks": clicks, "conversions": 0}], low_sample_cutoff=30)
    warning = result["dimensions"]["keyword"][0]["low_sample_warning"]
    assert warning["triggered"] is expected
    assert warning["metric"] == "clicks"
    assert warning["threshold"] == 30


def test_missing_data_has_none_reason_source_and_pending_status():
    result = diagnose_advertising([{"id": "0001", "keyword": "k"}], source="warehouse")
    row = result["dimensions"]["keyword"][0]
    assert result["status"] == "pending_verification"
    assert result["source"] == "warehouse" and result["is_mock"] is False
    assert row["impressions"] is None and row["clicks"] is None and row["conversions"] is None
    assert {item["field"] for item in row["missing_data"]} == {"impressions", "clicks", "conversions"}
    assert row["diagnostic"]["conclusion"] == "缺失数据，不做效能结论"


def test_filters_are_applied_before_validation_and_missing_accumulation():
    result = diagnose_advertising([
        {"id": "irrelevant", "brand_class": "brand", "keyword": "bad", "impressions": -1},
        {"id": "selected", "brand_class": "non_brand", "keyword": "good", "impressions": 40, "clicks": 2, "conversions": 0},
    ], filters={"brand_class": "non_brand"})
    assert result["status"] == "ok"
    assert [row["id"] for row in result["dimensions"]["keyword"]] == ["selected"]
    assert result["missing_data"] == []
    assert result["dimensions"]["keyword"][0]["low_sample_warning"]["metric"] == "clicks"


def test_offline_mock_source_is_mock_and_explicit_flag_can_be_propagated():
    result = diagnose_advertising([], source="offline_mock")
    assert result["source"] == "offline_mock" and result["is_mock"] is True
    real = diagnose_advertising([], source="offline_mock", is_mock=False)
    assert real["is_mock"] is False


def test_diagnosis_rejects_float_negative_and_string_quantities():
    with pytest.raises(ContractError):
        diagnose_advertising([{"id": "1", "keyword": "k", "impressions": -1, "clicks": 0, "conversions": 0}])
    with pytest.raises(ContractError):
        diagnose_advertising([{"id": "1", "keyword": "k", "spend": 1.2, "impressions": 1, "clicks": 0, "conversions": 0}])
    with pytest.raises(ContractError):
        diagnose_advertising([{"id": "1", "keyword": "k", "spend": "1.2", "impressions": 1, "clicks": 0, "conversions": 0}])


def test_budget_same_basis_and_stock_risk_blocks_blind_increase():
    result = decide_inventory_budget(
        attributed_sales=Decimal("1000"), advertising_contribution_rate=Decimal("0.2"), acos=Decimal("0.1"),
        sellable_days=3, replenishment_eta_days=7, mode="精品", owner="owner-01", currency="USD", attribution_window="7"
    )
    assert result["status"] == "ok" and result["budget_cap"] == Decimal("200")
    assert result["blind_budget_increase"] is False and result["stockout_risk"] is True
    assert result["alternatives"] and "同一归因窗口" in result["assumption"]


def test_budget_missing_inventory_is_pending_and_never_increases():
    result = decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), mode="品牌")
    assert result["status"] == "stop"
    assert result["budget_cap"] is None and result["blind_budget_increase"] is False
    assert result["stockout_risk"] is None
    assert {x["field"] for x in result["missing_data"]} == {"basis", "sellable_days", "replenishment_eta_days"}


def test_budget_default_mode_advice_differs_for_each_mode():
    advice = [
        decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), mode=mode)["alternatives"][0]
        for mode in ("铺货", "精品", "品牌")
    ]
    assert len(set(advice)) == 3


def test_budget_mode_advice_can_override_default_and_must_be_nonempty_string():
    result = decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), mode="精品", mode_advice="先验证新品素材")
    assert result["alternatives"][0] == "先验证新品素材"
    with pytest.raises(ContractError):
        decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), mode_advice=" ")
    with pytest.raises(ContractError):
        decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), mode_advice=123)


def test_budget_rejects_mixed_currency_or_window_and_string_numbers():
    with pytest.raises(ContractError):
        decide_inventory_budget(attributed_sales="100", advertising_contribution_rate=Decimal(".2"))
    currency_mismatch = decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), currency="USD", attribution_window="7", sales_currency="EUR")
    assert currency_mismatch["status"] == "stop" and currency_mismatch["budget_cap"] is None
    window_mismatch = decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), currency="USD", attribution_window="7", sales_window="30")
    assert window_mismatch["status"] == "stop" and window_mismatch["budget_cap"] is None


def test_budget_missing_basis_stops_without_fabricating_budget():
    result = decide_inventory_budget(attributed_sales=100, advertising_contribution_rate=Decimal(".2"), currency="USD")
    assert result["status"] == "stop"
    assert result["budget_cap"] is None
    assert result["stockout_risk"] is None
    assert any(item["field"] == "basis" for item in result["missing_data"])


def test_experiment_single_variable_and_invalid_budget_stops():
    result = create_experiment(experiment_id="0007", primary_variable="bid", primary_metric="CVR", guardrail_metric="ACOS", budget_cap=None, stop_line="ACOS > 0.4", owner="owner", rollback="restore control", confounders=["seasonality"], observation_period="14d", limitations="attribution lag")
    assert result["status"] == "stop" and result["ok"] is False
    with pytest.raises(ContractError):
        create_experiment(experiment_id="1", primary_variable=["bid", "budget"], primary_metric="x", guardrail_metric="y", budget_cap=1, stop_line="s", owner="o", rollback="r", confounders=[], observation_period="1d", limitations="l")
    with pytest.raises(ContractError):
        create_experiment(experiment_id="1", primary_variable="bid", primary_metric="x", guardrail_metric="y", budget_cap="1", stop_line="s", owner="o", rollback="r", confounders=[], observation_period="1d", limitations="l")


def test_all_changes_are_blocked_even_when_authorized_and_native_status_is_preserved():
    for change_type in ("bid", "budget", "negative_keyword"):
        result = propose_change(change_type=change_type, target_id="0009", proposed_value="x", rationale="test", owner="owner", authorized=True, native_approval_status="pending")
        assert result["status"] == "stop" and result["ok"] is False
        assert result["executed"] is False and result["execution_blocked"] is True
        assert result["interception_log"]["recorded"] is True and result["native_approval_status"] == "pending"


def test_ok_is_not_approved_and_invalid_change_is_rejected():
    diagnosis = diagnose_advertising([])
    assert diagnosis["status"] == "ok" and diagnosis["ok"] is True
    with pytest.raises(ContractError):
        propose_change(change_type="execute", target_id="1", proposed_value=1, rationale="", owner="o")
