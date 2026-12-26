from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.advertising_operations.funnel import (
    DEFAULT_LOW_SAMPLE_CUTOFF,
    FunnelRecord,
    calculate_funnel,
    read_funnel_records,
)


def _group(report, currency="USD", window=7):
    return next(g for g in report.groups if g.currency == currency and g.attribution_window_days == window)


def test_acc033_aggregated_metrics_are_decimal_and_exact_business_values():
    report = calculate_funnel(read_funnel_records([{
        "ad_id": "0007", "currency": "USD", "attribution_window_days": "7",
        "spend": Decimal("100"), "impressions": 10000, "clicks": 200,
        "conversions": 20, "revenue": Decimal("800"), "source": "mock",
        "is_mock": True, "collected_at": "2026-12-26T00:00:00Z",
    }]))
    group = _group(report)
    assert group.spend == Decimal("100")
    assert group.ctr == Decimal("0.02")
    assert group.cpc == Decimal("0.50")
    assert group.cvr == Decimal("0.1")
    assert group.acos == Decimal("0.125")
    assert group.row_average_acos == Decimal("0.125")
    assert group.roas == Decimal("8")
    assert group.sources == ("mock",)
    assert group.is_mock is True
    assert group.collected_at == ("2026-12-26T00:00:00Z",)


def test_acc034_aggregates_before_ratio_and_exposes_row_average_acos():
    report = calculate_funnel(read_funnel_records([
        {"ad_id": "a", "currency": "USD", "attribution_window_days": 7, "spend": "10", "impressions": 10, "clicks": 1, "conversions": 1, "revenue": "20"},
        {"ad_id": "b", "currency": "USD", "attribution_window_days": 7, "spend": "40", "impressions": 20, "clicks": 2, "conversions": 2, "revenue": "320"},
        {"ad_id": "zero-sales", "currency": "USD", "attribution_window_days": 7, "spend": "5", "impressions": 10, "clicks": 1, "conversions": 0, "revenue": "0"},
    ]))
    group = _group(report)
    assert group.spend == Decimal("55")
    assert group.revenue == Decimal("340")
    assert group.acos == Decimal(55) / Decimal(340)
    assert group.row_average_acos == (Decimal("10") / Decimal("20") + Decimal("40") / Decimal("320")) / 2
    assert group.acos != group.row_average_acos
    assert group.to_dict()["row_average_acos"] == group.row_average_acos


def test_acc035_currency_and_window_groups_are_isolated_and_missing_is_rejected_only_locally():
    report = calculate_funnel(read_funnel_records([
        {"ad_id": "usd7", "currency": "USD", "attribution_window_days": 7, "spend": "10", "impressions": 10, "clicks": 2, "conversions": 1, "revenue": "20"},
        {"ad_id": "usd14", "currency": "USD", "attribution_window_days": 14, "spend": "20", "impressions": 10, "clicks": 2, "conversions": 1, "revenue": "40"},
        {"ad_id": "cny7", "currency": "CNY", "attribution_window_days": 7, "spend": "30", "impressions": 10, "clicks": 3, "conversions": 1, "revenue": "60"},
        {"ad_id": "missing-window", "currency": "USD", "spend": "999", "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "999"},
        {"ad_id": "missing-currency", "attribution_window_days": 7, "spend": "999", "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "999"},
    ]))
    assert {(g.currency, g.attribution_window_days) for g in report.groups} == {("USD", 7), ("USD", 14), ("CNY", 7)}
    assert {r["ad_id"] for r in report.rejected_records} == {"missing-window", "missing-currency"}
    assert {r["status"] for r in report.rejected_records} == {"stop"}
    assert _group(report, "USD", 7).spend == Decimal("10")


@pytest.mark.parametrize("impressions,clicks,conversions,spend,revenue", [(0, 0, 0, "0", "0"), (10, 0, 0, "10", "0"), (10, 2, 0, "0", "0")])
def test_acc042_zero_denominators_return_none(impressions, clicks, conversions, spend, revenue):
    group = _group(calculate_funnel(read_funnel_records([{"ad_id": "zero", "currency": "USD", "attribution_window_days": 7, "spend": spend, "impressions": impressions, "clicks": clicks, "conversions": conversions, "revenue": revenue}])))
    if impressions == 0: assert group.ctr is None
    if clicks == 0: assert group.cpc is None and group.cvr is None
    if revenue == "0": assert group.acos is None and group.row_average_acos is None
    if spend == "0": assert group.roas is None


def test_window_immature_uses_allowed_pending_status():
    report = calculate_funnel(read_funnel_records([{"ad_id": "immature", "currency": "USD", "attribution_window_days": 14, "spend": "10", "impressions": 10, "clicks": 2, "conversions": 1, "revenue": "20", "window_matured": False}]))
    group = _group(report, window=14)
    assert group.status == "pending_verification"
    assert group.status in {"ok", "pending_verification", "stop", "error"}
    assert any("未成熟" in warning for warning in group.warnings)
    assert "因果增量" in report.note


def test_low_sample_cutoff_is_configurable_and_targets_clicks():
    assert DEFAULT_LOW_SAMPLE_CUTOFF == 30
    for clicks, expected in [(29, True), (30, False), (31, False)]:
        report = calculate_funnel(read_funnel_records([{"ad_id": str(clicks), "currency": "USD", "attribution_window_days": 7, "spend": "1", "impressions": 100, "clicks": clicks, "conversions": 0, "revenue": "1"}]), low_sample_cutoff=30)
        assert ("低样本提示" in " ".join(_group(report).warnings)) is expected


def test_missing_amount_or_count_is_not_filled_with_zero():
    report = calculate_funnel(read_funnel_records([{"ad_id": "missing-spend", "currency": "USD", "attribution_window_days": 7, "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "1"}, {"ad_id": "good", "currency": "USD", "attribution_window_days": 7, "spend": "2", "impressions": 2, "clicks": 1, "conversions": 1, "revenue": "4"}]))
    group = _group(report)
    assert group.status == "stop"
    assert group.spend is None and group.revenue is None
    assert group.impressions is None and group.clicks is None and group.conversions is None
    assert group.ctr is None and group.cpc is None and group.cvr is None
    assert group.acos is None and group.row_average_acos is None and group.roas is None
    assert group.to_dict()["spend"] is None and group.to_dict()["revenue"] is None
    assert report.rejected_records[0]["status"] == "stop"
    assert "spend缺失" in report.rejected_records[0]["missing_reasons"]


@pytest.mark.parametrize("missing", ["spend", "revenue", "clicks"])
def test_missing_required_field_blocks_only_its_known_group(missing):
    incomplete = {"ad_id": f"missing-{missing}", "currency": "USD", "attribution_window_days": 7,
                  "spend": "10", "impressions": 100, "clicks": 10, "conversions": 2, "revenue": "20"}
    incomplete[missing] = None
    report = calculate_funnel(read_funnel_records([
        incomplete,
        {"ad_id": "good-usd", "currency": "USD", "attribution_window_days": 7,
         "spend": "2", "impressions": 20, "clicks": 2, "conversions": 1, "revenue": "4"},
        {"ad_id": "good-cny", "currency": "CNY", "attribution_window_days": 7,
         "spend": "3", "impressions": 30, "clicks": 3, "conversions": 1, "revenue": "6"},
    ]))
    blocked = _group(report, "USD")
    assert blocked.status == "stop"
    assert all(getattr(blocked, field) is None for field in
               ("spend", "impressions", "clicks", "conversions", "revenue", "ctr", "cpc", "cvr", "acos", "row_average_acos", "roas"))
    serialized = blocked.to_dict()
    assert serialized["spend"] is None and serialized["revenue"] is None
    assert "缺失" in " ".join(blocked.warnings)
    good = _group(report, "CNY")
    assert good.status == "ok" and good.spend == Decimal("3") and good.revenue == Decimal("6")


def test_reader_validates_timestamp_date_and_calculation_types():
    with pytest.raises(ValueError, match="必须包含时区"):
        read_funnel_records([{"ad_id": "x", "currency": "USD", "attribution_window_days": 7, "spend": "1", "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "1", "collected_at": "2026-12-26T00:00:00"}])
    with pytest.raises(ValueError, match="有效 ISO 日期"):
        read_funnel_records([{"ad_id": "x", "currency": "USD", "attribution_window_days": 7, "spend": "1", "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "1", "event_date": "2026-99-99"}])
    record = read_funnel_records([{"ad_id": "000123", "currency": "USD", "attribution_window_days": 7, "spend": "1.2300", "impressions": "2", "clicks": "1", "conversions": "0", "revenue": "0"}])[0]
    assert record.ad_id == "000123" and record.spend == Decimal("1.2300")
    with pytest.raises(TypeError, match="禁止 float"):
        read_funnel_records([{"ad_id": "x", "currency": "USD", "attribution_window_days": 7, "spend": 1.2, "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "1"}])


def test_calculation_layer_rejects_numeric_strings_but_accepts_normalized_mapping():
    normalized = {"ad_id": "mapping", "currency": "USD", "attribution_window_days": 7,
                  "spend": Decimal("2"), "impressions": 10, "clicks": 2,
                  "conversions": 1, "revenue": Decimal("4")}
    assert _group(calculate_funnel([normalized])).spend == Decimal("2")
    with pytest.raises(TypeError):
        calculate_funnel([{**normalized, "spend": "2"}])
    assert _group(calculate_funnel(read_funnel_records([{**normalized, "spend": "2"}]))).spend == Decimal("2")


def test_manual_missing_funnel_record_is_rejected_with_reasons_not_type_error():
    record = FunnelRecord("manual-missing", "USD", 7, None, 10, 1, 0, Decimal("0"))
    report = calculate_funnel([record])
    assert report.groups == ()
    assert report.rejected_records[0]["status"] == "stop"
    assert "spend缺失" in report.rejected_records[0]["missing_reasons"]


def test_calculation_amounts_accept_int_but_reject_negative_or_nonfinite():
    report = calculate_funnel([{ "ad_id": "int-amount", "currency": "USD", "attribution_window_days": 7,
                                 "spend": 2, "impressions": 1, "clicks": 1, "conversions": 0, "revenue": 3 }])
    assert _group(report).spend == Decimal("2")
    with pytest.raises(ValueError):
        calculate_funnel([{ "ad_id": "negative", "currency": "USD", "attribution_window_days": 7,
                            "spend": Decimal("-1"), "impressions": 1, "clicks": 1, "conversions": 0, "revenue": 3 }])
    with pytest.raises(ValueError):
        calculate_funnel([{ "ad_id": "nan", "currency": "USD", "attribution_window_days": 7,
                            "spend": Decimal("NaN"), "impressions": 1, "clicks": 1, "conversions": 0, "revenue": 3 }])


def test_report_source_and_mock_are_derived_and_rejected_rows_retain_provenance():
    report = calculate_funnel(read_funnel_records([
        {"ad_id": "real", "currency": "USD", "attribution_window_days": 7, "spend": "1", "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "2", "source": "warehouse", "is_mock": False},
        {"ad_id": "mock", "currency": "USD", "attribution_window_days": 7, "spend": "1", "impressions": 1, "clicks": 1, "conversions": 1, "revenue": "2", "source": "warehouse", "is_mock": True},
        {"ad_id": "bad", "currency": "USD", "attribution_window_days": 7, "spend": "1", "impressions": None, "clicks": 1, "conversions": 1, "revenue": "2", "source": "warehouse", "is_mock": True},
    ]))
    assert report.source == "warehouse" and report.is_mock is True
    assert report.rejected_records[0]["source"] == "warehouse"
    assert report.rejected_records[0]["is_mock"] is True
    group = _group(report)
    assert group.status == "stop" and group.spend is None
    zero_report = calculate_funnel(read_funnel_records([{"ad_id": "z", "currency": "USD", "attribution_window_days": 7, "spend": "0", "impressions": 0, "clicks": 0, "conversions": 0, "revenue": "0"}]))
    assert any("分母为 0" in warning for warning in _group(zero_report).warnings)
