"""把教学 ERP / 导入行规范为共享字段。未知字段保留原样并记入 missing_fields。"""

from __future__ import annotations

from typing import Any

from .money import MoneyReadError, cents_to_decimal_string, decimal_string, optional_id, preserve_id


def _get(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in row and row[name] not in (None, ""):
            return row[name]
    return None


def normalize_inventory_rows(items: list[dict[str, Any]], *, source: str, is_mock: bool) -> tuple[list[dict[str, Any]], list[str]]:
    """标准化教学 ERP 库存字段：wid->warehouse_id、sku->sku_key，保留批次/总量/可用量；store_id=0 且无店名标待匹配。"""
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for raw in items:
        raw_sku = raw.get("sku_key") if raw.get("sku_key") not in (None, "") else raw.get("sku")
        sku_key = optional_id(raw_sku)
        raw_wh = raw.get("warehouse_id") if raw.get("warehouse_id") not in (None, "") else raw.get("wid")
        if raw_wh in (None, ""):
            raw_wh = raw.get("warehouse_name")
        warehouse_id = optional_id(raw_wh)
        raw_store_id = raw.get("store_id")
        raw_store_name = raw.get("store_name")
        store_name = raw_store_name.strip() if isinstance(raw_store_name, str) and raw_store_name.strip() else None
        store_id_is_zero = str(raw_store_id).strip() in ("", "0", "None") if raw_store_id is not None else True
        if store_id_is_zero and store_name is None:
            store_id = None
            store_match_status = "pending_store_match"
            missing.append("store_id")
        else:
            store_id = optional_id(raw_store_id) if not store_id_is_zero else None
            store_match_status = "matched"
        quantity = _optional_int(raw.get("quantity"))
        available = _optional_int(raw.get("available"))
        reserved = _optional_int(raw.get("reserved"))
        if reserved is None and quantity is not None and available is not None:
            reserved = quantity - available
        batch_no = optional_id(_get(raw, "batch_no", "batch_id", "lot_no"))
        if sku_key is None:
            missing.append("sku_key")
        if warehouse_id is None:
            missing.append("warehouse_id")
        rows.append({
            **raw,
            "sku_key": sku_key,
            "sku": optional_id(raw.get("sku")) or sku_key,
            "warehouse_id": warehouse_id,
            "wid": optional_id(raw.get("wid")) if raw.get("wid") not in (None, "") else None,
            "warehouse_name": optional_id(raw.get("warehouse_name")),
            "store_id": store_id if store_id is not None else (store_name if store_match_status == "matched" else None),
            "raw_store_id": raw_store_id,
            "store_name": store_name,
            "store_match_status": store_match_status,
            "batch_no": batch_no,
            "quantity": quantity,
            "available": available,
            "reserved": reserved,
            "source": source,
            "is_mock": is_mock,
        })
    return rows, sorted(set(missing))


def normalize_sales_order_lines(items: list[dict[str, Any]], *, source: str, is_mock: bool) -> tuple[list[dict[str, Any]], list[str]]:
    """按来源行展开订单，不按订单号去重。"""
    lines: list[dict[str, Any]] = []
    missing: list[str] = []
    for order in items:
        order_id = optional_id(_get(order, "order_id", "order_sn", "platform_order_sn"))
        store_id = optional_id(_get(order, "store_id", "store_name"))
        warehouse_id = optional_id(_get(order, "warehouse_id", "shipping_warehouse", "wid"))
        currency = _get(order, "currency")
        order_time = _get(order, "order_time", "occurred_at", "created_at")
        business_date = None
        if isinstance(order_time, str) and len(order_time) >= 10:
            business_date = order_time[:10]
        item_list = order.get("item_list") or order.get("items") or []
        if not item_list:
            missing.append("item_list")
            item_list = [{}]
        economics = order.get("economics") if isinstance(order.get("economics"), dict) else {}
        for index, item in enumerate(item_list):
            if not isinstance(item, dict):
                continue
            line_id = optional_id(_get(item, "line_id", "item_id", "id")) or str(index + 1)
            sku_key = optional_id(_get(item, "sku_key", "sku"))
            qty = _get(item, "qty", "quantity")
            record_id = f"{order_id or 'unknown'}:{line_id}"
            try:
                unit_price = decimal_string(_get(item, "unit_price", "price"), "unit_price")
                list_amount = decimal_string(_get(item, "list_amount", "amount") or _get(order, "amount"), "list_amount")
            except MoneyReadError:
                unit_price = None
                list_amount = None
                missing.append("amount")
            line = {
                "record_id": record_id,
                "order_id": order_id,
                "line_id": line_id,
                "store_id": store_id,
                "sku_key": sku_key,
                "warehouse_id": warehouse_id,
                "business_date": business_date,
                "occurred_at": order_time if isinstance(order_time, str) else None,
                "currency": None if currency in (None, "") else str(currency),
                "qty": None if qty in (None, "") else int(qty) if str(qty).isdigit() else None,
                "unit_price": unit_price,
                "list_amount": list_amount,
                "discount_amount": _safe_amount(_get(item, "discount_amount") or economics.get("discount_amount"), "discount_amount"),
                "collected_amount": _safe_amount(_get(item, "collected_amount") or economics.get("paid_amount") or _cents(economics, "paid_cents"), "collected_amount"),
                "cogs_amount": _safe_amount(_get(item, "cogs_amount") or economics.get("cogs_amount"), "cogs_amount"),
                "cogs_currency": optional_id(_get(item, "cogs_currency") or economics.get("cogs_currency")),
                "platform_fee": _safe_amount(_get(item, "platform_fee") or economics.get("fee_amount") or _cents(economics, "fee_cents"), "platform_fee"),
                "fulfillment_fee": _safe_amount(_get(item, "fulfillment_fee") or economics.get("fulfillment_fee"), "fulfillment_fee"),
                "ad_fee": _safe_amount(_get(item, "ad_fee") or economics.get("ad_fee"), "ad_fee"),
                "refund_amount": _safe_amount(economics.get("refund_amount") or _cents(economics, "refund_cents"), "refund_amount"),
                "settlement_amount": _safe_amount(economics.get("settlement_amount") or _cents(economics, "settlement_cents"), "settlement_amount"),
                "status_text": _get(order, "status_text", "status"),
                "fulfillment_status": _get(order, "fulfillment_status"),
                "source": source,
                "is_mock": is_mock,
            }
            if line["cogs_currency"] is None and line["cogs_amount"] is not None:
                missing.append("cogs_currency")
            lines.append(line)
    return lines, sorted(set(missing))


def normalize_ad_traffic(items: list[dict[str, Any]], *, source: str, is_mock: bool) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for index, raw in enumerate(items):
        ad_id = optional_id(_get(raw, "ad_id", "id", "fact_id")) or f"row-{index+1}"
        spend = _safe_amount(_get(raw, "spend"), "spend")
        if spend is None and raw.get("spend_cents") not in (None, ""):
            spend = cents_to_decimal_string(raw.get("spend_cents"), "spend_cents")
        revenue = _safe_amount(_get(raw, "revenue", "attributed_sales"), "revenue")
        if revenue is None and raw.get("attributed_sales_cents") not in (None, ""):
            revenue = cents_to_decimal_string(raw.get("attributed_sales_cents"), "attributed_sales_cents")
        window = _get(raw, "attribution_window_days", "window_days")
        if isinstance(window, str):
            window = window.replace("天", "").strip()
        currency = _get(raw, "currency")
        if currency is None:
            missing.append("currency")
        if window is None:
            missing.append("attribution_window_days")
        rows.append({
            "ad_id": preserve_id(ad_id, "ad_id"),
            "store_id": optional_id(_get(raw, "store_id", "store")),
            "sku_key": optional_id(_get(raw, "sku_key", "sku", "listing_id")),
            "campaign_id": optional_id(_get(raw, "campaign_id")),
            "business_date": _get(raw, "business_date", "report_date"),
            "keyword": _get(raw, "keyword", "keyword_text"),
            "search_term": _get(raw, "search_term"),
            "placement": _get(raw, "placement"),
            "match_type": _get(raw, "match_type"),
            "brand_class": _get(raw, "brand_class") or "unknown",
            "currency": None if currency in (None, "") else str(currency),
            "attribution_window_days": None if window in (None, "") else int(window),
            "impressions": _optional_int(_get(raw, "impressions")),
            "clicks": _optional_int(_get(raw, "clicks")),
            "orders": _optional_int(_get(raw, "orders", "conversions", "attributed_orders")),
            "spend": spend,
            "revenue": revenue,
            "window_matured": bool(raw.get("window_matured", True)),
            "source": source,
            "is_mock": is_mock,
        })
    return rows, sorted(set(missing))


def normalize_returns(items: list[dict[str, Any]], *, source: str, is_mock: bool) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    assumed = ["stage", "returned_units", "application_units"]
    for index, raw in enumerate(items):
        event_id = optional_id(_get(raw, "event_id", "rma_id", "return_id", "id")) or f"RMA-{index+1}"
        refund = _safe_amount(_get(raw, "refunded_amount", "refund_amount"), "refunded_amount")
        if refund is None and raw.get("refund_cents") not in (None, ""):
            refund = cents_to_decimal_string(raw.get("refund_cents"), "refund_cents")
        row = {
            "event_id": event_id,
            "order_id": optional_id(_get(raw, "order_id", "order_sn")),
            "store_id": optional_id(_get(raw, "store_id", "store_name")),
            "sku_key": optional_id(_get(raw, "sku_key", "sku")),
            "event_date": _date_of(_get(raw, "event_date", "return_date", "created_at")),
            "application_units": _optional_int(_get(raw, "application_units", "requested_qty", "qty")),
            "returned_units": _optional_int(_get(raw, "returned_units", "received_qty")),
            "refunded_amount": refund,
            "currency": optional_id(_get(raw, "currency")),
            "sellable_restocked_units": _optional_int(_get(raw, "sellable_restocked_units")),
            "reason_code": _get(raw, "reason_code", "reason"),
            "stage": _get(raw, "stage", "status_text", "status"),
            "product_style": _get(raw, "product_style"),
            "size": _get(raw, "size"),
            "batch_id": _get(raw, "batch_id"),
            "source": source,
            "is_mock": is_mock,
        }
        if row["stage"] is None:
            missing.append("stage")
        rows.append(row)
    missing.extend(assumed)
    return rows, sorted(set(missing))


def normalize_fx_history(items: list[dict[str, Any]], *, source: str, is_mock: bool) -> tuple[list[dict[str, Any]], list[str]]:
    rows = []
    missing = []
    for index, raw in enumerate(items):
        rate = _safe_amount(_get(raw, "fx_rate", "rate"), "fx_rate")
        row = {
            "record_id": optional_id(_get(raw, "record_id", "id")) or f"FX-{index+1}",
            "order_id": optional_id(_get(raw, "order_id", "order_sn")),
            "from_currency": optional_id(_get(raw, "from_currency")) or "USD",
            "to_currency": optional_id(_get(raw, "to_currency")) or "CNY",
            "fx_rate": rate,
            "fx_direction": _get(raw, "fx_direction", "direction") or "1 USD = rate CNY",
            "fx_source": _get(raw, "fx_source", "source") or source,
            "fx_date": _date_of(_get(raw, "fx_date", "effective_date", "date")),
            "source": source,
            "is_mock": is_mock,
        }
        if rate is None:
            missing.append("fx_rate")
        if row["fx_date"] is None:
            missing.append("fx_date")
        rows.append(row)
    return rows, sorted(set(missing))


def extract_items(payload: Any) -> tuple[list[dict[str, Any]], int | None, dict[str, Any]]:
    if payload is None:
        return [], 0, {}
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)], len(payload), {}
    if not isinstance(payload, dict):
        return [], None, {}
    if "data" in payload and isinstance(payload["data"], list) and "meta" in payload:
        meta = payload.get("meta") or {}
        return [row for row in payload["data"] if isinstance(row, dict)], meta.get("total"), payload
    items = payload.get("items")
    if isinstance(items, list):
        total = payload.get("total")
        return [row for row in items if isinstance(row, dict)], None if total is None else int(total), payload
    # sales-report style
    if "summary" in payload or "metrics" in payload:
        return [payload], 1, payload
    return [payload], 1, payload


def _safe_amount(value: Any, field: str) -> str | None:
    try:
        return decimal_string(value, field)
    except MoneyReadError:
        return None


def _cents(economics: dict[str, Any], key: str) -> str | None:
    if key not in economics:
        return None
    try:
        return cents_to_decimal_string(economics.get(key), key)
    except MoneyReadError:
        return None


def _optional_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text)
    return None


def _date_of(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value)
    return text[:10] if len(text) >= 10 else None
