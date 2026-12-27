"""单 SKU 供应链补货桥接（三期 erp_data：ERP 数据层 → calculate_replenishment）。

职责与诚信边界：
- 仅通过统一 DataService.read(dataset, filters, mode=mode) 拉取
  products、inventory（local / fba）、stock_balances、shipments、sales_orders、supplier_quotes；
- 绝不绕过 DataService 直接联网，绝不在 erp/online/import 失败时自动回退 mock；
- 复用既有 parse_erp_product（03-H-R3）与 calculate_replenishment（01-R12c-4/d）；
- 严禁伪造缺失字段：
  - 顶层与 official_attributes 均无币种证据时，绝不默认 CNY；
  - shipments 缺少 available_date 时保持 None（绝不从 expected_arrival_date 复制）；
  - sales_orders 缺少 listed_on、is_campaign_peak 或 is_stockout 时，绝不默认 False；
  - 任意数据集 completeness != "complete"（如分页 partial）时停止计算并返回 pending_verification；
- 仅当全部必填数据完整、通过核验且币种确认为 CNY 时，调用 calculate_replenishment 输出确定性结果。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.calculator import (
    calculate_replenishment,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    DailySalesRecord,
    InTransitShipment,
    InventorySnapshot,
    ReplenishmentCalculation,
    ReplenishmentRule,
    SalesSnapshot,
    SkuReplenishmentSnapshot,
)
from ecommerce_agent_platform.infrastructure.database.contracts import validate_mode
from ecommerce_agent_platform.infrastructure.database.service import DataService
from ecommerce_agent_platform.infrastructure.erp.product_parser import (
    ErpProductAmbiguousError,
    ErpProductNotFoundError,
    ErpProductResponseError,
    ParsedErpProduct,
    parse_erp_product,
)
from ecommerce_agent_platform.share.money import CURRENCY_CNY, to_decimal

_CANCELLED_STATUS_KEYWORDS = ("cancelled", "canceled", "已取消", "作废")


def _parse_iso_date(raw: Any) -> date | None:
    """严格解析 YYYY-MM-DD（或 ISO 时间戳前缀的日期部分）；非法返回 None。"""
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if type(raw) is not str:
        return None
    text = raw.strip()
    if len(text) < 10:
        return None
    date_part = text[:10]
    try:
        return date.fromisoformat(date_part)
    except ValueError:
        return None


def _parse_strict_int(raw: Any) -> int | None:
    """仅接受严格 int（排除 bool 与 float），或纯整数十进制字符串。"""
    if isinstance(raw, bool) or raw is None:
        return None
    if type(raw) is int:
        return raw
    if type(raw) is str:
        text = raw.strip()
        if not text:
            return None
        if text.startswith("-"):
            digits = text[1:]
            return int(text) if digits.isdigit() else None
        return int(text) if text.isdigit() else None
    return None


def _append_unique(target: list[str], item: str) -> None:
    if item not in target:
        target.append(item)


def _source_entry(
    dataset: str,
    envelope: Mapping[str, Any],
    *,
    scope: str | None = None,
) -> dict[str, Any]:
    meta = envelope.get("meta", {})
    entry: dict[str, Any] = {
        "dataset": dataset,
        "status": envelope.get("status"),
        "mode": meta.get("mode"),
        "source": meta.get("source"),
        "updated_at": meta.get("updated_at"),
        "completeness": meta.get("completeness"),
        "is_mock": meta.get("is_mock"),
        "missing_fields": list(meta.get("missing_fields") or []),
        "reason_code": envelope.get("reason_code"),
    }
    if scope is not None:
        entry["scope"] = scope
    return entry


def _select_latest_supplier_quotes(
    rows: list[dict[str, Any]],
    sku_key: str,
    missing_fields: list[str],
) -> list[dict[str, Any]]:
    """筛选 enabled=True 且精确匹配 SKU 的报价，每个供应商仅取最新 version。"""
    grouped: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for row in rows:
        if row.get("sku") != sku_key:
            continue
        if row.get("enabled") is not True:
            continue
        supplier_key = row.get("supplier_code") or row.get("supplier_id")
        if supplier_key is None or str(supplier_key).strip() == "":
            _append_unique(missing_fields, "supplier_quotes.supplier_code")
            continue
        version = _parse_strict_int(row.get("version"))
        if version is None or version < 0:
            _append_unique(missing_fields, "supplier_quotes.version")
            continue
        grouped[str(supplier_key)].append((version, row))

    selected: list[dict[str, Any]] = []
    for supplier_key in sorted(grouped):
        candidates = grouped[supplier_key]
        max_ver = max(ver for ver, _ in candidates)
        top_matches = [row for ver, row in candidates if ver == max_ver]
        if len(top_matches) > 1:
            _append_unique(missing_fields, f"supplier_quotes.duplicate_version:{supplier_key}")
            continue
        row = top_matches[0]
        raw_price = row.get("unit_price")
        price_str: str | None = None
        if raw_price is not None and not isinstance(raw_price, (bool, float)):
            try:
                price_str = format(to_decimal(raw_price), "f")
            except ValueError:
                _append_unique(missing_fields, f"supplier_quotes.unit_price:{supplier_key}")
        elif raw_price is not None:
            _append_unique(missing_fields, f"supplier_quotes.unit_price_type:{supplier_key}")
        raw_currency = row.get("currency")
        currency_val = raw_currency.strip() if type(raw_currency) is str and raw_currency.strip() else None
        if currency_val is None:
            _append_unique(missing_fields, f"supplier_quotes.currency:{supplier_key}")
        selected.append(
            {
                "supplier_code": row.get("supplier_code"),
                "supplier_name": row.get("supplier_name"),
                "quote_no": row.get("quote_no"),
                "version": max_ver,
                "currency": currency_val,
                "unit_price": price_str,
                "minimum_quantity": _parse_strict_int(row.get("minimum_quantity")),
                "lead_days": _parse_strict_int(row.get("lead_days")),
                "valid_from": row.get("valid_from"),
                "valid_to": row.get("valid_to"),
                "status": row.get("status"),
            }
        )
    return selected


def _sum_inventory_scope(
    rows: list[dict[str, Any]],
    *,
    sku_key: str,
    store_id: str,
    warehouse_id: str,
    scope: str,
    missing_fields: list[str],
) -> tuple[int | None, int | None]:
    """统计指定库存口径（local / fba）的可售量与预留量（reserved = quantity - available）。"""
    matched: list[dict[str, Any]] = []
    for row in rows:
        row_sku = row.get("sku_key") if row.get("sku_key") not in (None, "") else row.get("sku")
        if row_sku != sku_key:
            continue
        explicit_wh_id = row.get("warehouse_id")
        row_wid = row.get("wid")
        row_wh_name = row.get("warehouse_name")
        wh_present = any(v not in (None, "") for v in (explicit_wh_id, row_wid, row_wh_name))
        if wh_present:
            wh_match = (
                (explicit_wh_id not in (None, "") and str(explicit_wh_id) == warehouse_id)
                or (row_wid not in (None, "") and str(row_wid) == warehouse_id)
                or (row_wh_name not in (None, "") and str(row_wh_name) == warehouse_id)
            )
            if not wh_match:
                continue
        row_store_id = row.get("store_id")
        row_store_name = row.get("store_name")
        if row_store_id is not None or row_store_name is not None:
            id_match = row_store_id is not None and str(row_store_id) not in ("", "0") and str(row_store_id) == store_id
            name_match = row_store_name is not None and str(row_store_name) == store_id
            if not (id_match or name_match):
                continue
        matched.append(row)

    total_available = 0
    total_reserved = 0
    has_reserved = bool(matched)
    had_invalid_available = False
    for row in matched:
        avail = _parse_strict_int(row.get("available"))
        if avail is None:
            _append_unique(missing_fields, f"inventory.{scope}.available")
            had_invalid_available = True
            continue
        total_available += avail
        qty = _parse_strict_int(row.get("quantity"))
        if qty is None:
            has_reserved = False
        else:
            total_reserved += qty - avail

    if had_invalid_available:
        return None, None
    return total_available, (total_reserved if has_reserved else None)


def _sum_unavailable_balances(
    rows: list[dict[str, Any]],
    *,
    sku_key: str,
    warehouse_id: str,
) -> int | None:
    """从 stock_balances 计算不可用量（defective + unavailable_other），缺失时返回 None。"""
    total = 0
    found = False
    for row in rows:
        if row.get("sku") != sku_key:
            continue
        row_wh = row.get("warehouse_name")
        if row_wh is not None and row_wh != warehouse_id:
            continue
        defective = _parse_strict_int(row.get("defective"))
        other = _parse_strict_int(row.get("unavailable_other"))
        if defective is None and other is None:
            continue
        found = True
        total += (defective or 0) + (other or 0)
    return total if found else None


def _parse_shipments(
    rows: list[dict[str, Any]],
    *,
    sku_key: str,
    warehouse_id: str,
    missing_fields: list[str],
) -> tuple[InTransitShipment, ...]:
    """解析在途货件并保持四元组与双日期独立（绝不把 ETA 复制进 available_date）。"""
    parsed: list[InTransitShipment] = []
    for row in rows:
        row_sku = row.get("sku")
        if row_sku is None and isinstance(row.get("item_list"), list):
            # 若为含多 SKU 明细的货件行，按 item_list 拆分出匹配 SKU 的明细行
            for item in row["item_list"]:
                if not isinstance(item, dict) or item.get("sku") != sku_key:
                    continue
                merged = dict(row)
                merged["sku"] = item.get("sku")
                if "quantity" in item:
                    merged["quantity"] = item["quantity"]
                if "received_qty" in item:
                    merged["received_qty"] = item["received_qty"]
                parsed.extend(
                    _parse_shipments(
                        [merged],
                        sku_key=sku_key,
                        warehouse_id=warehouse_id,
                        missing_fields=missing_fields,
                    )
                )
            continue

        if row_sku != sku_key:
            continue

        raw_store = row.get("store_id") if row.get("store_id") is not None else row.get("store_name")
        row_store_id = str(raw_store) if raw_store is not None and str(raw_store).strip() else None
        raw_wh = row.get("warehouse_id") if row.get("warehouse_id") is not None else row.get("warehouse_name")
        row_wh_id = str(raw_wh) if raw_wh is not None and str(raw_wh).strip() else None
        if row_store_id is None:
            _append_unique(missing_fields, "shipments.store_id")
        if row_wh_id is None:
            _append_unique(missing_fields, "shipments.warehouse_id")

        raw_ship_id = row.get("shipment_id")
        ship_id: Any = raw_ship_id
        if type(raw_ship_id) is str and not raw_ship_id.strip():
            _append_unique(missing_fields, "shipments.shipment_id")

        raw_total_qty = row.get("quantity")
        if raw_total_qty is None:
            raw_total_qty = row.get("shipped_qty")
        total_qty = _parse_strict_int(raw_total_qty)
        if total_qty is None:
            _append_unique(missing_fields, "shipments.quantity")
            continue
        received_qty = _parse_strict_int(row.get("received_qty"))
        if received_qty is not None:
            if received_qty < 0 or received_qty > total_qty:
                _append_unique(missing_fields, "shipments.received_qty")
                continue
            remaining_qty = total_qty - received_qty
        else:
            remaining_qty = total_qty

        status_raw = row.get("status")
        if type(status_raw) is not str or not status_raw.strip():
            status_raw = row.get("status_text") or row.get("amazon_status") or ""
        status_text = str(status_raw).strip()

        eta_val: date | str | None = None
        raw_eta = row.get("expected_arrival_date")
        if raw_eta is None:
            raw_eta = row.get("estimated_arrival_date")
        if raw_eta is not None:
            parsed_eta = _parse_iso_date(raw_eta)
            eta_val = parsed_eta if parsed_eta is not None else str(raw_eta)

        # 严格遵守 D-2026-1226-03：仅读取显式 available_date，绝不从 ETA 回填。
        avail_val: date | str | None = None
        raw_avail = row.get("available_date")
        if raw_avail is not None:
            parsed_avail = _parse_iso_date(raw_avail)
            avail_val = parsed_avail if parsed_avail is not None else str(raw_avail)

        parsed.append(
            InTransitShipment(
                shipment_id=ship_id,
                sku_key=sku_key,
                quantity=remaining_qty,
                status=status_text,
                available_date=avail_val,
                store_id=row_store_id,
                warehouse_id=row_wh_id,
                note=str(row.get("note") or ""),
                estimated_arrival_date=eta_val,
            )
        )
    return tuple(parsed)


def _is_cancelled_order(row: Mapping[str, Any]) -> bool:
    status_text = str(row.get("status_text") or "").strip().lower()
    return any(keyword in status_text for keyword in _CANCELLED_STATUS_KEYWORDS)


def _parse_daily_sales_from_orders(
    rows: list[dict[str, Any]],
    *,
    sku_key: str,
    missing_fields: list[str],
) -> tuple[tuple[DailySalesRecord, ...] | None, date | None]:
    """从 sales_orders 聚合逐日销量；缺失布尔标记或上市日时如实登记 missing_fields。"""
    listed_on: date | None = None
    buckets: dict[date, dict[str, Any]] = {}

    for row in rows:
        row_listed = _parse_iso_date(row.get("listed_on"))
        if row_listed is not None and listed_on is None:
            listed_on = row_listed

        order_date = _parse_iso_date(row.get("order_time") or row.get("date"))
        items = row.get("item_list")
        if not isinstance(items, list):
            # 兼容直接提供逐日聚合记录（date/ordered_qty/cancelled_qty/is_campaign_peak/is_stockout）
            if row.get("sku") == sku_key and "ordered_qty" in row:
                if order_date is None:
                    _append_unique(missing_fields, "sales_orders.date")
                    continue
                ordered = _parse_strict_int(row.get("ordered_qty"))
                cancelled = _parse_strict_int(row.get("cancelled_qty"))
                if ordered is None or cancelled is None:
                    _append_unique(missing_fields, "sales_orders.ordered_or_cancelled_qty")
                    continue
                peak_val = row.get("is_campaign_peak")
                stockout_val = row.get("is_stockout")
                if not isinstance(peak_val, bool):
                    _append_unique(missing_fields, "sales_orders.is_campaign_peak")
                if not isinstance(stockout_val, bool):
                    _append_unique(missing_fields, "sales_orders.is_stockout")
                entry = buckets.setdefault(
                    order_date,
                    {"ordered": 0, "cancelled": 0, "peak": peak_val, "stockout": stockout_val},
                )
                entry["ordered"] += ordered
                entry["cancelled"] += cancelled
                if not isinstance(peak_val, bool) or not isinstance(entry["peak"], bool):
                    entry["peak"] = None
                else:
                    entry["peak"] = entry["peak"] or peak_val
                if not isinstance(stockout_val, bool) or not isinstance(entry["stockout"], bool):
                    entry["stockout"] = None
                else:
                    entry["stockout"] = entry["stockout"] or stockout_val
            continue

        order_cancelled = _is_cancelled_order(row)
        order_peak = row.get("is_campaign_peak")
        order_stockout = row.get("is_stockout")
        for item in items:
            if not isinstance(item, dict) or item.get("sku") != sku_key:
                continue
            if order_date is None:
                _append_unique(missing_fields, "sales_orders.order_time")
                continue
            qty = _parse_strict_int(item.get("quantity"))
            if qty is None or qty < 0:
                _append_unique(missing_fields, "sales_orders.item_list.quantity")
                continue
            raw_cancel = item.get("cancelled_qty")
            if raw_cancel is not None:
                cancelled_qty = _parse_strict_int(raw_cancel)
                if cancelled_qty is None or cancelled_qty < 0:
                    _append_unique(missing_fields, "sales_orders.item_list.cancelled_qty")
                    continue
            else:
                cancelled_qty = qty if order_cancelled else 0

            if not isinstance(order_peak, bool):
                _append_unique(missing_fields, "sales_orders.is_campaign_peak")
            if not isinstance(order_stockout, bool):
                _append_unique(missing_fields, "sales_orders.is_stockout")

            if order_date not in buckets:
                buckets[order_date] = {
                    "ordered": qty,
                    "cancelled": cancelled_qty,
                    "peak": order_peak if isinstance(order_peak, bool) else None,
                    "stockout": order_stockout if isinstance(order_stockout, bool) else None,
                }
            else:
                entry = buckets[order_date]
                entry["ordered"] += qty
                entry["cancelled"] += cancelled_qty
                if entry["peak"] is None or not isinstance(order_peak, bool):
                    entry["peak"] = None
                else:
                    entry["peak"] = entry["peak"] or order_peak
                if entry["stockout"] is None or not isinstance(order_stockout, bool):
                    entry["stockout"] = None
                else:
                    entry["stockout"] = entry["stockout"] or order_stockout

    if not buckets:
        _append_unique(missing_fields, "sales_orders.daily_sales")
        return None, listed_on

    records: list[DailySalesRecord] = []
    for day in sorted(buckets):
        entry = buckets[day]
        if not isinstance(entry["peak"], bool) or not isinstance(entry["stockout"], bool):
            continue
        records.append(
            DailySalesRecord(
                date=day,
                ordered_qty=entry["ordered"],
                cancelled_qty=entry["cancelled"],
                is_campaign_peak=entry["peak"],
                is_stockout=entry["stockout"],
            )
        )
    if len(records) != len(buckets):
        return None, listed_on
    return tuple(records), listed_on


def run_single_sku_replenishment_from_data_service(
    data_service: DataService,
    *,
    sku_key: str,
    store_id: str,
    warehouse_id: str,
    as_of: date,
    start_date: str,
    end_date: str,
    safety_days: int,
    budget_cny: Decimal | str,
    mode: str = "erp",
    use_cache: bool = False,
) -> dict[str, Any]:
    """通过统一 DataService 拉取单 SKU 数据，并在字段完整核验后调用 calculate_replenishment。"""
    valid_mode = validate_mode(mode)
    if type(sku_key) is not str or not sku_key.strip():
        raise ValueError("sku_key 必须为非空字符串")
    if type(store_id) is not str or not store_id.strip():
        raise ValueError("store_id 必须为非空字符串")
    if type(warehouse_id) is not str or not warehouse_id.strip():
        raise ValueError("warehouse_id 必须为非空字符串")
    if not isinstance(as_of, date) or isinstance(as_of, datetime):
        raise ValueError("as_of 必须为 date 对象")
    if type(safety_days) is not int or safety_days < 0:
        raise ValueError("safety_days 必须为非负整数")
    if isinstance(budget_cny, (bool, float)):
        raise ValueError("budget_cny 禁止使用 bool 或 float，须使用 Decimal 或十进制字符串")
    budget_dec = to_decimal(budget_cny)
    if budget_dec < Decimal("0"):
        raise ValueError("budget_cny 不得为负数")

    read_plan: list[tuple[str, dict[str, Any], str | None]] = [
        ("products", {"sku_key": sku_key}, None),
        (
            "inventory",
            {
                "inventory_scope": "local",
                "sku_key": sku_key,
                "store_id": store_id,
                "warehouse_id": warehouse_id,
            },
            "local",
        ),
        (
            "inventory",
            {
                "inventory_scope": "fba",
                "sku_key": sku_key,
                "store_id": store_id,
                "warehouse_id": warehouse_id,
            },
            "fba",
        ),
        ("stock_balances", {"sku_key": sku_key, "warehouse_id": warehouse_id}, None),
        ("shipments", {"sku_key": sku_key, "warehouse_id": warehouse_id}, None),
        (
            "sales_orders",
            {
                "sku_key": sku_key,
                "store_id": store_id,
                "start_date": start_date,
                "end_date": end_date,
            },
            None,
        ),
        ("supplier_quotes", {"sku_key": sku_key}, None),
    ]

    sources: list[dict[str, Any]] = []
    envelopes: dict[str, dict[str, Any]] = {}
    missing_fields: list[str] = []

    for dataset, flt, scope in read_plan:
        env = data_service.read(dataset, flt, mode=valid_mode, use_cache=use_cache)
        label = f"{dataset}:{scope}" if scope else dataset
        sources.append(_source_entry(dataset, env, scope=scope))
        envelopes[label] = env

        if env.get("status") == "error":
            err_result: dict[str, Any] = {
                "status": "error",
                "sku_key": sku_key,
                "store_id": store_id,
                "warehouse_id": warehouse_id,
                "as_of": as_of.isoformat(),
                "mode": valid_mode,
                "is_mock": valid_mode == "mock",
                "missing_fields": missing_fields,
                "reason_code": env.get("reason_code"),
                "message": f"读取 {label} 失败：{env.get('message')}",
                "sources": sources,
                "supplier_quotes_selected": [],
                "calculation": None,
            }
            detail_code = env.get("error_detail_code") or (env.get("meta") or {}).get("error_detail_code")
            if detail_code:
                err_result["error_detail_code"] = detail_code
            return err_result

        meta = env.get("meta", {})
        completeness = meta.get("completeness")
        if completeness != "complete":
            _append_unique(missing_fields, f"{label}.completeness:{completeness}")
        for mf in meta.get("missing_fields") or []:
            _append_unique(missing_fields, f"{label}.{mf}")

    # 1. 商品主数据解析（复用 03-H-R3 parse_erp_product）
    prod_items = envelopes["products"].get("data")
    if not isinstance(prod_items, list):
        prod_items = []
        _append_unique(missing_fields, "products.items")

    parsed_product: ParsedErpProduct | None = None
    product_name = sku_key
    product_listed_on: date | None = None
    try:
        parsed_product = parse_erp_product({"items": prod_items}, sku_key)
        for issue in parsed_product.field_issues:
            _append_unique(missing_fields, f"products.{issue}")
        matched_raw = next(
            (item for item in prod_items if isinstance(item, dict) and item.get("sku") == sku_key),
            None,
        )
        if matched_raw is not None:
            raw_name = matched_raw.get("product_name") or matched_raw.get("name")
            if type(raw_name) is str and raw_name.strip():
                product_name = raw_name.strip()
            product_listed_on = _parse_iso_date(matched_raw.get("listed_on"))
    except (ErpProductNotFoundError, ErpProductAmbiguousError, ErpProductResponseError) as exc:
        _append_unique(missing_fields, f"products.{exc}")

    # 2. 库存口径映射（local / fba + stock_balances 不可用量）
    local_rows = envelopes["inventory:local"].get("data")
    fba_rows = envelopes["inventory:fba"].get("data")
    balance_rows = envelopes["stock_balances"].get("data")
    on_hand_avail, local_reserved = _sum_inventory_scope(
        local_rows if isinstance(local_rows, list) else [],
        sku_key=sku_key,
        store_id=store_id,
        warehouse_id=warehouse_id,
        scope="local",
        missing_fields=missing_fields,
    )
    fba_avail, fba_reserved = _sum_inventory_scope(
        fba_rows if isinstance(fba_rows, list) else [],
        sku_key=sku_key,
        store_id=store_id,
        warehouse_id=warehouse_id,
        scope="fba",
        missing_fields=missing_fields,
    )
    reserved_total: int | None
    if local_reserved is None and fba_reserved is None:
        reserved_total = None
    else:
        reserved_total = (local_reserved or 0) + (fba_reserved or 0)

    unavailable_total = _sum_unavailable_balances(
        balance_rows if isinstance(balance_rows, list) else [],
        sku_key=sku_key,
        warehouse_id=warehouse_id,
    )

    # 3. 供应商报价筛选（仅取 enabled=True 且每个供应商最新 version）
    quote_rows = envelopes["supplier_quotes"].get("data")
    selected_quotes = _select_latest_supplier_quotes(
        quote_rows if isinstance(quote_rows, list) else [],
        sku_key,
        missing_fields,
    )

    # 4. 在途货件解析（保持四元组与双日期独立）
    shipment_rows = envelopes["shipments"].get("data")
    shipments = _parse_shipments(
        shipment_rows if isinstance(shipment_rows, list) else [],
        sku_key=sku_key,
        warehouse_id=warehouse_id,
        missing_fields=missing_fields,
    )

    # 5. 逐日销量聚合（缺失标记或上市日绝不默认 False）
    order_rows = envelopes["sales_orders"].get("data")
    daily_sales, orders_listed_on = _parse_daily_sales_from_orders(
        order_rows if isinstance(order_rows, list) else [],
        sku_key=sku_key,
        missing_fields=missing_fields,
    )
    listed_on = product_listed_on or orders_listed_on
    if listed_on is None:
        _append_unique(missing_fields, "sales_orders.listed_on")

    # 任意字段缺失、币种待核实或分页不完整时，诚实返回 pending_verification
    if (
        missing_fields
        or parsed_product is None
        or not parsed_product.ready_for_replenishment
        or parsed_product.lead_time_days is None
        or parsed_product.moq is None
        or parsed_product.carton is None
        or parsed_product.unit_cost is None
        or parsed_product.currency != CURRENCY_CNY
        or on_hand_avail is None
        or fba_avail is None
        or daily_sales is None
        or listed_on is None
    ):
        return {
            "status": "pending_verification",
            "sku_key": sku_key,
            "store_id": store_id,
            "warehouse_id": warehouse_id,
            "as_of": as_of.isoformat(),
            "mode": valid_mode,
            "is_mock": valid_mode == "mock",
            "missing_fields": missing_fields,
            "reason_code": "missing_or_unverified_erp_fields",
            "message": (
                f"ERP 数据尚不完整或未核实（共 {len(missing_fields)} 项待核实），"
                "未伪造默认值，暂不执行补货试算。"
            ),
            "sources": sources,
            "supplier_quotes_selected": selected_quotes,
            "calculation": None,
        }

    snapshot = SkuReplenishmentSnapshot(
        snapshot_id=f"{valid_mode}:{sku_key}:{as_of.isoformat()}",
        sku_key=sku_key,
        product_name=product_name,
        store_id=store_id,
        warehouse_id=warehouse_id,
        as_of=as_of,
        sales=SalesSnapshot(
            sku_key=sku_key,
            net_sales_30d=None,
            listed_on=listed_on,
            daily_sales=daily_sales,
        ),
        inventory=InventorySnapshot(
            sku_key=sku_key,
            store_id=store_id,
            warehouse_id=warehouse_id,
            on_hand_available=on_hand_avail,
            fba_available=fba_avail,
            reserved=reserved_total,
            unavailable=unavailable_total,
        ),
        in_transit_shipments=shipments,
        rule=ReplenishmentRule(
            lead_time_days=parsed_product.lead_time_days,
            safety_days=safety_days,
            moq=parsed_product.moq,
            carton_qty=parsed_product.carton,
            unit_cost_cny=parsed_product.unit_cost,
            budget_cny=budget_dec,
            currency=parsed_product.currency,
        ),
        description=f"DataService ({valid_mode}) 单 SKU 补货桥接快照",
    )
    calc: ReplenishmentCalculation = calculate_replenishment(snapshot)
    return {
        "status": calc.status.value,
        "sku_key": sku_key,
        "store_id": store_id,
        "warehouse_id": warehouse_id,
        "as_of": as_of.isoformat(),
        "mode": valid_mode,
        "is_mock": valid_mode == "mock",
        "missing_fields": [],
        "reason_code": calc.stop_reason.value if calc.stop_reason is not None else None,
        "message": calc.stop_message,
        "sources": sources,
        "supplier_quotes_selected": selected_quotes,
        "calculation": calc,
    }
