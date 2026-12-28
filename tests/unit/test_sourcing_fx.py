from unittest.mock import Mock

import pytest

from ecommerce_agent_platform.interface.web.sourcing_fx import budget_rate, estimate

BASE = dict(rate="7.12000000", effective_date="2025-01-01", cny="99")
ROW = dict(base_currency="USD", quote_currency="CNY", rate="7.12", effective_date="2025-01-01")


def test_range():
    rows = estimate(dict(BASE, max_cny="120", sale="29.99", fees="8"))["rows"]
    assert [(r["usd"], r["profit"], r["margin"]) for r in rows] == [
        ("13.90", "8.09", "26.98%"), ("16.85", "5.14", "17.14%")]
    assert estimate(BASE)["rows"] == [{"cny": "99.00", "usd": "13.90"}]
    assert estimate(dict(BASE, cny="2.01", rate="2", sale="1", fees="0"))["rows"][0]["profit"] == "-0.01"


@pytest.mark.parametrize("bad", [dict(rate="0"), dict(rate="NaN"), dict(max_cny=0),
    dict(max_cny="98"), dict(effective_date=""), dict(effective_date="2999-01-01"),
    dict(sale="30"), dict(fees="0"), dict(sale="30", fees="-1")])
def test_invalid(bad):
    with pytest.raises(ValueError):
        estimate(dict(BASE, **bad))


def test_read():
    service = Mock()
    meta = dict(is_mock=False, completeness="complete", mode="erp", freshness="live")
    service.read.return_value = dict(status="ok", data=[ROW], meta=meta)
    assert budget_rate(service)["rate"] == "7.12"
    service.read.assert_called_once_with("exchange_rates", {}, mode="erp", force_refresh=True)
    for rows in ([], [ROW, ROW], [dict(ROW, base_currency="CNY", quote_currency="USD")]):
        service.read.return_value["data"] = rows
        with pytest.raises(ValueError):
            budget_rate(service)
    for flags in (dict(is_mock=True), dict(from_cache=True), dict(freshness="stale"), dict(completeness="partial")):
        service.read.return_value = dict(status="ok", data=[ROW], meta=dict(meta, **flags))
        with pytest.raises(ValueError):
            budget_rate(service)
