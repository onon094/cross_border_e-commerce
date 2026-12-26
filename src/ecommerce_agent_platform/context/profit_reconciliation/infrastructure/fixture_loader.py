"""从本地 JSON 读取利润对账离线脱敏模拟数据。缺失保持 None，禁止补零。"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    DatasetBundle,
    FxQuote,
    OrderLine,
    Period,
    RefundDisposition,
    RefundRecord,
    SettlementRecord,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import (
    minor_to_decimal,
    parse_optional_amount,
    preserve_id,
    require_non_negative_int,
)


def project_root() -> Path:
    return Path(__file__).resolve().parents[5]


def fixture_root() -> Path:
    return project_root() / "tests" / "fixtures" / "profit_reconciliation"


def config_root() -> Path:
    return project_root() / "config" / "profit_reconciliation"


def dataset_path(dataset_id: str) -> Path:
    if dataset_id not in {"normal", "missing"}:
        raise ValueError(f"未知数据集: {dataset_id}")
    return fixture_root() / dataset_id / "dataset.json"


def _parse_date(value: Any) -> date | None:
    if value is None or str(value).strip() == "":
        return None
    return date.fromisoformat(str(value).strip())


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"事件时间必须带时区: {value!r}")
    return parsed


def _optional_id(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    text = str(value)
    if text.strip() == "":
        return None
    return preserve_id(text, field_name)


def _amount_from_record(raw: dict[str, Any], amount_key: str, minor_key: str) -> tuple[Decimal | None, int | None]:
    minor = raw.get(minor_key)
    amount_raw = raw.get(amount_key)
    minor_value: int | None
    if minor is None or minor == "":
        minor_value = None
    else:
        if isinstance(minor, bool) or isinstance(minor, float):
            raise ValueError(f"{minor_key} 必须为分币整数")
        minor_value = int(minor)
    amount = parse_optional_amount(amount_raw)
    if amount is None and minor_value is not None:
        amount = minor_to_decimal(minor_value)
    return amount, minor_value


def _parse_order(raw: dict[str, Any], default_source: str, default_mock: bool) -> OrderLine:
    list_amount, list_minor = _amount_from_record(raw, "list_amount", "list_amount_minor")
    discount, discount_minor = _amount_from_record(raw, "discount_amount", "discount_amount_minor")
    collected, collected_minor = _amount_from_record(raw, "collected_amount", "collected_amount_minor")
    cogs, cogs_minor = _amount_from_record(raw, "cogs_amount", "cogs_amount_minor")
    business_date = _parse_date(raw.get("business_date"))
    occurred_at = _parse_datetime(raw.get("occurred_at"))
    if business_date is None or occurred_at is None:
        raise ValueError(f"订单行缺少业务日或事件时间: {raw.get('record_id')}")
    qty = require_non_negative_int(raw.get("qty"), "qty")
    currency = raw.get("currency")
    return OrderLine(
        record_id=preserve_id(raw.get("record_id"), "record_id"),
        order_id=preserve_id(raw.get("order_id"), "order_id"),
        store_id=preserve_id(raw.get("store_id"), "store_id"),
        sku_key=preserve_id(raw.get("sku_key"), "sku_key"),
        warehouse_id=preserve_id(raw.get("warehouse_id"), "warehouse_id"),
        business_date=business_date,
        occurred_at=occurred_at,
        currency="" if currency is None else str(currency),
        qty=qty,
        list_amount=list_amount,
        discount_amount=discount,
        collected_amount=collected,
        cogs_amount=cogs,
        cogs_currency=None if raw.get("cogs_currency") in (None, "") else str(raw.get("cogs_currency")),
        platform_fee=parse_optional_amount(raw.get("platform_fee")),
        fulfillment_fee=parse_optional_amount(raw.get("fulfillment_fee")),
        ad_fee=parse_optional_amount(raw.get("ad_fee")),
        fee_rate_version=None if raw.get("fee_rate_version") in (None, "") else str(raw.get("fee_rate_version")),
        list_amount_minor=list_minor,
        discount_amount_minor=discount_minor,
        collected_amount_minor=collected_minor,
        cogs_amount_minor=cogs_minor,
        source=str(raw.get("source") or default_source),
        is_mock=bool(raw.get("is_mock", default_mock)),
        po_id=_optional_id(raw.get("po_id"), "po_id"),
    )


def _parse_refund(raw: dict[str, Any], default_source: str, default_mock: bool) -> RefundRecord:
    amount, minor = _amount_from_record(raw, "refund_amount", "refund_amount_minor")
    business_date = _parse_date(raw.get("business_date"))
    occurred_at = _parse_datetime(raw.get("occurred_at"))
    if business_date is None or occurred_at is None:
        raise ValueError(f"退款缺少业务日或事件时间: {raw.get('record_id')}")
    disposition_raw = raw.get("disposition") or "unknown"
    try:
        disposition = RefundDisposition(str(disposition_raw))
    except ValueError:
        disposition = RefundDisposition.UNKNOWN
    return RefundRecord(
        record_id=preserve_id(raw.get("record_id"), "record_id"),
        order_id=preserve_id(raw.get("order_id"), "order_id"),
        store_id=preserve_id(raw.get("store_id"), "store_id"),
        sku_key=preserve_id(raw.get("sku_key"), "sku_key"),
        warehouse_id=preserve_id(raw.get("warehouse_id"), "warehouse_id"),
        business_date=business_date,
        occurred_at=occurred_at,
        currency="" if raw.get("currency") is None else str(raw.get("currency")),
        refund_amount=amount,
        refund_amount_minor=minor,
        qty=require_non_negative_int(raw.get("qty", 0), "qty"),
        disposition=disposition,
        inspection_evidence=None if raw.get("inspection_evidence") in (None, "") else str(raw.get("inspection_evidence")),
        inventory_disposition_evidence=(
            None
            if raw.get("inventory_disposition_evidence") in (None, "")
            else str(raw.get("inventory_disposition_evidence"))
        ),
        source=str(raw.get("source") or default_source),
        is_mock=bool(raw.get("is_mock", default_mock)),
    )


def _parse_fx(raw: dict[str, Any], default_source: str, default_mock: bool) -> FxQuote:
    return FxQuote(
        record_id=preserve_id(raw.get("record_id"), "record_id"),
        order_id=_optional_id(raw.get("order_id"), "order_id"),
        from_currency=None if raw.get("from_currency") in (None, "") else str(raw.get("from_currency")),
        to_currency=None if raw.get("to_currency") in (None, "") else str(raw.get("to_currency")),
        fx_rate=parse_optional_amount(raw.get("fx_rate")),
        fx_direction=None if raw.get("fx_direction") in (None, "") else str(raw.get("fx_direction")),
        fx_source=None if raw.get("fx_source") in (None, "") else str(raw.get("fx_source")),
        fx_date=_parse_date(raw.get("fx_date")),
        source=str(raw.get("source") or default_source),
        is_mock=bool(raw.get("is_mock", default_mock)),
    )


def _parse_settlement(
    raw: dict[str, Any],
    *,
    side: str,
    default_source: str,
    default_mock: bool,
) -> SettlementRecord:
    amount, minor = _amount_from_record(raw, "amount", "amount_minor")
    return SettlementRecord(
        record_id=preserve_id(raw.get("record_id"), "record_id"),
        order_id=_optional_id(raw.get("order_id"), "order_id"),
        store_id=preserve_id(raw.get("store_id"), "store_id"),
        sku_key=_optional_id(raw.get("sku_key"), "sku_key"),
        transaction_type=None if raw.get("transaction_type") in (None, "") else str(raw.get("transaction_type")),
        currency=None if raw.get("currency") in (None, "") else str(raw.get("currency")),
        settlement_period=None if raw.get("settlement_period") in (None, "") else str(raw.get("settlement_period")),
        amount=amount,
        amount_minor=minor,
        fee_rate_version=None if raw.get("fee_rate_version") in (None, "") else str(raw.get("fee_rate_version")),
        business_date=_parse_date(raw.get("business_date")),
        occurred_at=_parse_datetime(raw.get("occurred_at")),
        source=str(raw.get("source") or default_source),
        is_mock=bool(raw.get("is_mock", default_mock)),
        side=side,
    )


def load_dataset(dataset_id: str = "normal") -> DatasetBundle:
    path = dataset_path(dataset_id)
    payload = json.loads(path.read_text(encoding="utf-8"))
    default_source = str(payload.get("source") or path.as_posix())
    default_mock = bool(payload.get("is_mock", True))
    period_raw = payload.get("period") or {}
    start = _parse_date(period_raw.get("start"))
    end = _parse_date(period_raw.get("end"))
    as_of = _parse_date(payload.get("as_of"))
    if start is None or end is None or as_of is None:
        raise ValueError("数据集缺少 period 或 as_of")
    return DatasetBundle(
        dataset_id=str(payload.get("dataset_id") or dataset_id),
        is_mock=default_mock,
        source=default_source,
        as_of=as_of,
        default_period=Period(start=start, end=end),
        orders=[_parse_order(item, default_source, default_mock) for item in payload.get("orders", [])],
        refunds=[_parse_refund(item, default_source, default_mock) for item in payload.get("refunds", [])],
        fx_quotes=[_parse_fx(item, default_source, default_mock) for item in payload.get("fx_quotes", [])],
        expected_settlements=[
            _parse_settlement(item, side="expected", default_source=default_source, default_mock=default_mock)
            for item in payload.get("expected_settlements", [])
        ],
        actual_settlements=[
            _parse_settlement(item, side="actual", default_source=default_source, default_mock=default_mock)
            for item in payload.get("actual_settlements", [])
        ],
        restore_patch=dict(payload.get("restore_patch") or {}),
    )


def load_fee_rate_config() -> dict[str, Any]:
    path = config_root() / "fee_rates.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def load_defaults() -> dict[str, Any]:
    path = config_root() / "defaults.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))
