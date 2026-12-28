"""Public USD/CNY daily reference rate, isolated from ERP budget FX logic.

Source: the ECB daily reference rates, accessed through Frankfurter's provider
endpoint. The USD/CNY pair is a cross-rate derived from the ECB's EUR-based
quotes. It is informational, not a live market or transaction quote.

The ECB normally publishes on working days around 16:00 CET, except TARGET
closing days. Freshness allows one missed ECB publication day after the
observation; weekends and TARGET closing holidays do not count. A 31-calendar-
day hard limit also prevents accepting rates through an unusually long outage.
No fallback rate or shared application cache is used.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import re
import socket
import urllib.error
import urllib.request

API_URL = "https://api.frankfurter.dev/v2/providers/ecb/rate/usd/cny"
SOURCE = "European Central Bank (ECB) reference rates via Frankfurter"
RATE_TYPE = (
    "Daily ECB reference cross-rate (USD/CNY derived via EUR; normally published "
    "each working day around 16:00 CET except TARGET closing days; not a live "
    "market or transaction quote)"
)
REQUEST_TIMEOUT_SECONDS = 8
MAX_RESPONSE_BYTES = 64 * 1024
MAX_MISSED_PUBLICATION_DAYS = 1
MAX_CALENDAR_AGE_DAYS = 31


class MarketFxError(ValueError):
    """The public market reference rate could not be fetched or validated."""


def _now_utc() -> datetime:
    """Return a timezone-aware UTC timestamp; kept injectable for offline tests."""
    return datetime.now(timezone.utc)


def _easter_sunday(year: int) -> date:
    """Return Gregorian Easter Sunday, used by the TARGET closing-day calendar."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _target_closing_days(year: int) -> set[date]:
    easter = _easter_sunday(year)
    return {
        date(year, 1, 1),
        easter - timedelta(days=2),  # Good Friday
        easter + timedelta(days=1),  # Easter Monday
        date(year, 5, 1),
        date(year, 12, 25),
        date(year, 12, 26),
    }


def _publication_days_elapsed(effective_date: date, today: date) -> int:
    """Count scheduled ECB publication days strictly after the observation date."""
    years = range(effective_date.year, today.year + 1)
    closing_days = set().union(*(_target_closing_days(year) for year in years))
    elapsed = 0
    for offset in range(1, (today - effective_date).days + 1):
        day = effective_date + timedelta(days=offset)
        if day.weekday() < 5 and day not in closing_days:
            elapsed += 1
    return elapsed


def _download_payload() -> dict:
    request = urllib.request.Request(
        API_URL,
        headers={"Accept": "application/json", "User-Agent": "ecommerce-agent-platform/market-fx"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (TimeoutError, socket.timeout) as exc:
        raise MarketFxError("USD/CNY ECB reference-rate request timed out") from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise MarketFxError("USD/CNY ECB reference-rate request timed out") from exc
        raise MarketFxError(f"USD/CNY ECB reference-rate network request failed: {reason}") from exc
    except OSError as exc:
        raise MarketFxError(f"USD/CNY ECB reference-rate network request failed: {exc}") from exc

    if len(raw) > MAX_RESPONSE_BYTES:
        raise MarketFxError("USD/CNY ECB reference-rate response exceeded the size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MarketFxError("USD/CNY ECB reference-rate response was not valid JSON") from exc
    if not isinstance(payload, dict):
        raise MarketFxError("USD/CNY ECB reference-rate response must be a JSON object")
    return payload


def _parse_rate(payload: dict) -> str:
    base = payload.get("base")
    quote = payload.get("quote")
    if not isinstance(base, str) or not isinstance(quote, str) or (base.upper(), quote.upper()) != ("USD", "CNY"):
        raise MarketFxError("ECB response has the wrong currency direction; expected USD → CNY")

    raw_rate = payload.get("rate")
    if isinstance(raw_rate, bool) or raw_rate is None:
        raise MarketFxError("ECB response is missing a valid positive USD/CNY rate")
    try:
        rate = Decimal(str(raw_rate))
    except (InvalidOperation, ValueError):
        raise MarketFxError("ECB response is missing a valid positive USD/CNY rate") from None
    if not rate.is_finite() or rate <= 0:
        raise MarketFxError("ECB response rate must be finite and greater than zero")
    return format(rate, "f")


def _parse_effective_date(payload: dict, now: datetime) -> str:
    raw_date = payload.get("date")
    if not isinstance(raw_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        raise MarketFxError("ECB response is missing an effective date in YYYY-MM-DD format")
    try:
        effective_date = date.fromisoformat(raw_date)
    except ValueError:
        raise MarketFxError("ECB response contains an invalid effective date") from None

    today_utc = now.astimezone(timezone.utc).date()
    if effective_date > today_utc:
        raise MarketFxError("ECB response effective date is in the future")
    age_days = (today_utc - effective_date).days
    if age_days > MAX_CALENDAR_AGE_DAYS:
        raise MarketFxError(
            f"ECB reference rate is stale: effective date {raw_date} is {age_days} days old "
            f"(hard limit {MAX_CALENDAR_AGE_DAYS} calendar days)"
        )
    elapsed_publications = _publication_days_elapsed(effective_date, today_utc)
    if elapsed_publications > MAX_MISSED_PUBLICATION_DAYS:
        raise MarketFxError(
            f"ECB reference rate is stale: {elapsed_publications} scheduled publication days "
            f"have elapsed since {raw_date}; weekends and TARGET holidays are excluded"
        )
    return effective_date.isoformat()


def fetch_usd_cny() -> dict[str, str]:
    """Fetch and validate the latest ECB daily reference cross-rate for USD/CNY.

    Performs one unauthenticated, public HTTPS GET with an eight-second timeout.
    Returns the source observation date and the UTC time this client fetched it.
    Raises :class:`MarketFxError` on network, direction, value, date, or freshness
    failures; deliberately does not fall back to an ERP or hard-coded rate.
    """
    payload = _download_payload()
    fetched_at = _now_utc()
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise MarketFxError("Internal fetch timestamp must be timezone-aware")
    return {
        "rate": _parse_rate(payload),
        "effective_date": _parse_effective_date(payload, fetched_at),
        "source": SOURCE,
        "source_url": API_URL,
        "fetched_at": fetched_at.astimezone(timezone.utc).isoformat(),
        "rate_type": RATE_TYPE,
    }
