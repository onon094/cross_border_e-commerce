import json
import urllib.error
from datetime import datetime, timezone

import pytest

from ecommerce_agent_platform.infrastructure import market_fx

FIXED_NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


class FakeResponse:
    status = 200

    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.body


def valid_payload(**changes):
    payload = {"date": "2026-06-12", "base": "USD", "quote": "CNY", "rate": 7.123456}
    payload.update(changes)
    return payload


def inject_response(monkeypatch, payload=None, error=None, now=FIXED_NOW):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append((request, timeout))
        if error is not None:
            raise error
        return FakeResponse(payload)

    monkeypatch.setattr(market_fx.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(market_fx, "_now_utc", lambda: now)
    return calls


def test_fetch_returns_utc_and_ecb_metadata_and_allows_friday_rate_on_monday(monkeypatch):
    calls = inject_response(monkeypatch, valid_payload())

    result = market_fx.fetch_usd_cny()

    assert result == {
        "rate": "7.123456",
        "effective_date": "2026-06-12",  # Friday remains fresh through the weekend and Monday.
        "source": market_fx.SOURCE,
        "source_url": market_fx.API_URL,
        "fetched_at": "2026-06-15T12:00:00+00:00",
        "rate_type": market_fx.RATE_TYPE,
    }
    assert datetime.fromisoformat(result["fetched_at"]).utcoffset() == timezone.utc.utcoffset(None)
    assert len(calls) == 1
    request, timeout = calls[0]
    assert request.full_url == market_fx.API_URL
    assert request.get_method() == "GET"
    assert timeout == market_fx.REQUEST_TIMEOUT_SECONDS


def test_allows_rate_across_good_friday_and_easter_monday(monkeypatch):
    # 2026-04-02 was Thursday; Good Friday and Easter Monday are TARGET closing days.
    now = datetime(2026, 4, 7, 12, 0, tzinfo=timezone.utc)
    inject_response(monkeypatch, valid_payload(date="2026-04-02"), now=now)

    assert market_fx.fetch_usd_cny()["effective_date"] == "2026-04-02"


def test_rejects_wrong_currency_direction(monkeypatch):
    inject_response(monkeypatch, valid_payload(base="CNY", quote="USD"))

    with pytest.raises(market_fx.MarketFxError, match="wrong currency direction"):
        market_fx.fetch_usd_cny()


@pytest.mark.parametrize("rate", [0, "0", -1, "NaN", "Infinity", True])
def test_rejects_zero_or_invalid_rate(monkeypatch, rate):
    inject_response(monkeypatch, valid_payload(rate=rate))

    with pytest.raises(market_fx.MarketFxError, match="rate"):
        market_fx.fetch_usd_cny()


def test_rejects_missing_effective_date(monkeypatch):
    payload = valid_payload()
    del payload["date"]
    inject_response(monkeypatch, payload)

    with pytest.raises(market_fx.MarketFxError, match="missing an effective date"):
        market_fx.fetch_usd_cny()


@pytest.mark.parametrize("bad_date", ["2026-02-30", "2026/06/12", "not-a-date"])
def test_rejects_invalid_effective_date(monkeypatch, bad_date):
    inject_response(monkeypatch, valid_payload(date=bad_date))

    with pytest.raises(market_fx.MarketFxError, match="date"):
        market_fx.fetch_usd_cny()


def test_rejects_stale_effective_date(monkeypatch):
    inject_response(monkeypatch, valid_payload(date="2026-06-10"))

    with pytest.raises(market_fx.MarketFxError, match="stale"):
        market_fx.fetch_usd_cny()


def test_rejects_future_effective_date(monkeypatch):
    inject_response(monkeypatch, valid_payload(date="2026-06-16"))

    with pytest.raises(market_fx.MarketFxError, match="in the future"):
        market_fx.fetch_usd_cny()


def test_reports_timeout_without_fallback(monkeypatch):
    calls = inject_response(monkeypatch, error=TimeoutError("simulated timeout"))

    with pytest.raises(market_fx.MarketFxError, match="timed out"):
        market_fx.fetch_usd_cny()
    assert len(calls) == 1


def test_allows_christmas_target_closing_days_rate_on_monday(monkeypatch):
    # 2026-12-24 (Thu) remains fresh on 2026-12-28 (Mon): Dec 25/26 are TARGET closing days.
    now = datetime(2026, 12, 28, 7, 30, tzinfo=timezone.utc)
    inject_response(monkeypatch, valid_payload(date="2026-12-24", rate="6.6791"), now=now)

    res = market_fx.fetch_usd_cny()
    assert res["effective_date"] == "2026-12-24"
    assert res["rate"] == "6.6791"


def test_reports_urlerror_socket_permission_denied_without_fallback(monkeypatch):
    reason = PermissionError(13, "An attempt was made to access a socket in a way forbidden by its access permissions")
    reason.winerror = 10013
    calls = inject_response(monkeypatch, error=urllib.error.URLError(reason))

    with pytest.raises(market_fx.MarketFxError, match="network request failed.*access forbidden|network request failed.*socket"):
        market_fx.fetch_usd_cny()
    assert len(calls) == 1


def test_reports_direct_oserror_without_fallback(monkeypatch):
    err = OSError(13, "socket access denied")
    err.winerror = 10013
    calls = inject_response(monkeypatch, error=err)

    with pytest.raises(market_fx.MarketFxError, match="network request failed.*socket access denied"):
        market_fx.fetch_usd_cny()
    assert len(calls) == 1


def test_reports_urlerror_timeout_as_timed_out_without_fallback(monkeypatch):
    calls = inject_response(monkeypatch, error=urllib.error.URLError(TimeoutError("simulated url timeout")))

    with pytest.raises(market_fx.MarketFxError, match="timed out"):
        market_fx.fetch_usd_cny()
    assert len(calls) == 1
