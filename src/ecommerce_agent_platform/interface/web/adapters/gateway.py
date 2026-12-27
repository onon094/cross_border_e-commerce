"""按模式读取数据集。失败返回 error/stop，绝不自动切换到 mock。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.infrastructure.database.contracts import filter_error_detail_code
from ecommerce_agent_platform.infrastructure.erp.readonly_client import ERP_READ_ENDPOINTS
from ecommerce_agent_platform.infrastructure.imports.service import get_import_service

from .envelope import envelope, error_envelope, now_iso
from .money import MoneyReadError, decimal_string
from .normalize import (
    extract_items,
    normalize_ad_traffic,
    normalize_inventory_rows,
    normalize_returns,
    normalize_sales_order_lines,
)
from .pagination import page_completeness, parse_limit, parse_offset, require_sales_order_filter
from .registry import get_data_service, get_erp_read_client

DATASET_PATHS = {
    "health": "/api/health",
    "me": "/api/v1/me",
    "products": "/api/v1/products",
    "inventory": "/api/v1/inventory",
    "stock_balances": "/api/v1/stock/balances",
    "stock_transfers": "/api/v1/stock/transfers",
    "shipments": "/api/v1/shipments",
    "suppliers": "/api/v1/suppliers",
    "supplier_quotes": "/api/v1/supplier-quotes",
    "replenishment": "/api/v1/replenishment",
    "sales_orders": "/api/v1/sales-orders",
    "sales_report": "/api/v1/sales-report",
    "dashboard": "/api/v1/dashboard",
    "purchase_orders": "/api/v1/purchase-orders",
    "approvals": "/api/v1/approvals",
    "audit_logs": "/api/v1/audit-logs",
    "inventory_aging": "/api/v1/inventory-aging",
    "exchange_rates": "/api/v1/exchange-rates",
    "exchange_rates_history": "/api/v1/exchange-rates/history",
    "commercial_invoices": "/api/v1/commercial-invoices",
    "accounts_receivable": "/api/v1/accounts-receivable",
    "accounts_payable": "/api/v1/accounts-payable",
    "ad_traffic": "/api/v1/ad-traffic",
    "ad_report": "/api/v1/ad-report",
    "sales_returns": "/api/v1/sales-returns",
}

UNVERIFIED_DATASETS = frozenset({
    "exchange_rates",
    "exchange_rates_history",
    "commercial_invoices",
    "accounts_receivable",
    "accounts_payable",
    "ad_traffic",
    "ad_report",
    "sales_returns",
})

MOCK_FIXTURES = {
    "sales_orders": "sales_orders.json",
    "sales_report": "sales_report.json",
    "exchange_rates": "exchange_rates.json",
    "exchange_rates_history": "exchange_rates_history.json",
    "commercial_invoices": "commercial_invoices.json",
    "accounts_receivable": "accounts_receivable.json",
    "accounts_payable": "accounts_payable.json",
    "ad_traffic": "ad_traffic.json",
    "ad_report": "ad_report.json",
    "sales_returns": "sales_returns.json",
    "inventory": "inventory.json",
    "settlements": "settlements.json",
    "customer_messages": "customer_messages.json",
}


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "tests" / "fixtures" / "module_data").is_dir() or (parent / "config" / "module_data").is_dir():
            return parent
    raise RuntimeError("未找到仓库根目录")


class DataGateway:
    def __init__(self, data_service: Any = None, erp_client: Any = None) -> None:
        self._data_service = data_service
        self._erp_client = erp_client

    def read(self, dataset: str, filters: dict[str, Any] | None = None, mode: str = "mock") -> dict[str, Any]:
        filters = dict(filters or {})
        mode = (mode or "mock").strip().lower()
        if mode not in {"erp", "online", "import", "mock"}:
            return error_envelope(mode="mock", source="gateway", message=f"未知数据模式 {mode}", reason_code="invalid_mode")
        if mode == "online":
            return error_envelope(
                mode="online",
                source="online:amazon/google-trends",
                message="online 模式仅用于 Amazon / Google Trends 选品采集。利润、广告、客服请改用教学 ERP、导入或模拟。",
                reason_code="online_not_applicable",
            )
        if dataset == "sales_orders":
            reason = require_sales_order_filter(filters)
            if reason and mode != "mock":
                return error_envelope(
                    mode=mode,
                    source=self._source(dataset, mode),
                    message=reason,
                    reason_code="sales_orders_filter_required",
                )
        spec = ERP_READ_ENDPOINTS.get(dataset) if mode == "erp" else None
        if spec is not None and not spec.paginated:
            filters.pop("limit", None)
            filters.pop("offset", None)
        else:
            try:
                limit = parse_limit(filters.get("limit"))
                offset = parse_offset(filters.get("offset"))
            except ValueError as exc:
                return error_envelope(mode=mode, source="gateway", message=str(exc), reason_code="invalid_pagination")
            filters["limit"] = limit
            filters["offset"] = offset

        if mode == "mock":
            return self._read_mock(dataset, filters)
        if mode == "import":
            return get_import_service().read_dataset(dataset, filters)
        return self._read_erp(dataset, filters)

    def _read_mock(self, dataset: str, filters: dict[str, Any]) -> dict[str, Any]:
        filename = MOCK_FIXTURES.get(dataset)
        if filename is None:
            return error_envelope(
                mode="mock",
                source=f"mock:{dataset}",
                message=f"模拟夹具未提供 {dataset}",
                reason_code="mock_dataset_missing",
            )
        path = _repo_root() / "tests" / "fixtures" / "module_data" / filename
        if not path.is_file():
            return error_envelope(
                mode="mock",
                source=f"mock:{dataset}",
                message=f"缺少模拟夹具 {filename}",
                reason_code="mock_fixture_missing",
            )
        payload = json.loads(path.read_text(encoding="utf-8"))
        items, total, _raw = extract_items(payload)
        items = _filter_items(items, filters)
        offset = int(filters["offset"])
        limit = int(filters["limit"])
        page = items[offset: offset + limit]
        normalized, missing = self._normalize(dataset, page, source=f"mock:{dataset}", is_mock=True)
        completeness = page_completeness(total=len(items), offset=offset, returned=len(page), limit=limit)
        return envelope(
            status="ok",
            data=normalized,
            mode="mock",
            source=f"mock:{dataset}",
            updated_at=payload.get("updated_at") if isinstance(payload, dict) else now_iso(),
            completeness=completeness,
            is_mock=True,
            missing_fields=missing,
            extra_meta={"total": len(items), "limit": limit, "offset": offset, "simulated": True},
            message="当前为用户选择的模拟数据，结果已标注为模拟。",
        )

    def _read_erp(self, dataset: str, filters: dict[str, Any]) -> dict[str, Any]:
        source = self._source(dataset, "erp")
        service = self._data_service if self._data_service is not None else get_data_service()
        client = self._erp_client if self._erp_client is not None else get_erp_read_client()
        raw: Any
        force_refresh = bool(filters.pop("force_refresh", False))
        try:
            if service is not None:
                try:
                    result = service.read(dataset, filters, "erp", use_cache=True, force_refresh=force_refresh)
                except TypeError:
                    # 兼容仅实现 read(dataset, filters, mode) 的测试替身
                    result = service.read(dataset, filters, "erp")
                if isinstance(result, dict) and result.get("status") in {"error", "stop"}:
                    result = dict(result)
                    result.setdefault("meta", {})
                    result["meta"] = dict(result.get("meta") or {})
                    result["meta"]["mode"] = "erp"
                    result["meta"]["erp_label"] = "教学 ERP"
                    result["meta"]["is_mock"] = False
                    # 内部码 erp_client_missing 对外统一为既有契约码 erp_client_unconfigured
                    if result.get("reason_code") == "erp_client_missing":
                        result["reason_code"] = "erp_client_unconfigured"
                        if not result.get("message"):
                            result["message"] = (
                                "教学 ERP 客户端未配置。请注册 DataService 或只读 ERP 客户端后再使用 erp 模式。"
                            )
                    detail_code = filter_error_detail_code(
                        result.get("error_detail_code") or result["meta"].get("error_detail_code")
                    )
                    if detail_code is not None:
                        result["error_detail_code"] = detail_code
                        result["meta"]["error_detail_code"] = detail_code
                    return result
                if isinstance(result, dict) and "data" in result and "meta" in result:
                    items = result.get("data") or []
                    if isinstance(items, dict) and dataset in {"sales_report", "ad_report"}:
                        normalized, missing = [items], []
                    else:
                        normalized, missing = self._normalize(dataset, items if isinstance(items, list) else [], source=source, is_mock=False)
                    meta = dict(result.get("meta") or {})
                    completeness = meta.get("completeness") or "complete"
                    status = result.get("status") or "ok"
                    if dataset in UNVERIFIED_DATASETS and status == "ok":
                        status = "pending_verification"
                    extra_meta = {
                        k: meta[k]
                        for k in (
                            "total",
                            "pages_fetched",
                            "returned_count",
                            "dedup_removed",
                            "from_cache",
                            "cached_at",
                            "expires_at",
                            "freshness",
                            "sync_state",
                            "preserved_previous_complete",
                            "last_error_code",
                        )
                        if k in meta
                    }
                    extra_meta["erp_label"] = "教学 ERP"
                    return envelope(
                        status=status,
                        data=normalized,
                        mode="erp",
                        source=meta.get("source") or source,
                        updated_at=meta.get("updated_at"),
                        completeness=completeness,
                        is_mock=False,
                        missing_fields=list(dict.fromkeys(list(meta.get("missing_fields") or []) + missing)),
                        reason_code=result.get("reason_code") or ("unverified_endpoint" if dataset in UNVERIFIED_DATASETS else None),
                        message=result.get("message") or (
                            "接口 18–26 无原始实测记录，字段按文档假设解析，待联调核实。"
                            if dataset in UNVERIFIED_DATASETS else None
                        ),
                        extra_meta=extra_meta,
                    )
                raw = result
            elif client is not None:
                path = DATASET_PATHS.get(dataset)
                if path is None:
                    return error_envelope(mode="erp", source=source, message=f"未知数据集 {dataset}", reason_code="unknown_dataset")
                raw = client.get(path, _erp_params(filters, dataset=dataset))
            else:
                return error_envelope(
                    mode="erp",
                    source=source,
                    message="教学 ERP 客户端未配置。请注册 DataService 或只读 ERP 客户端后再使用 erp 模式。",
                    reason_code="erp_client_unconfigured",
                )
        except Exception as exc:
            return error_envelope(
                mode="erp",
                source=source,
                message=f"教学 ERP 读取失败：{type(exc).__name__}",
                reason_code="erp_read_failed",
            )
        items, total, payload = extract_items(raw)
        items = _filter_items(items, filters)
        spec = ERP_READ_ENDPOINTS.get(dataset)
        if spec is not None and not spec.paginated:
            offset = 0
            limit = max(1, len(items))
            page = items
        else:
            offset = int(filters["offset"])
            limit = int(filters["limit"])
            page = items[offset: offset + limit] if total is None or len(items) > limit else items
        # 若客户端已分页，items 即当前页
        if isinstance(payload, dict) and "items" in payload and payload.get("limit") is not None:
            page = items
            total = payload.get("total", total)
            offset = int(payload.get("offset") or offset)
            limit = int(payload.get("limit") or limit)
        normalized, missing = self._normalize(dataset, page, source=source, is_mock=False)
        completeness = page_completeness(total=None if total is None else int(total), offset=offset, returned=len(page), limit=limit)
        status = "ok"
        reason = None
        message = None
        if dataset in UNVERIFIED_DATASETS:
            status = "pending_verification"
            reason = "unverified_endpoint"
            message = "接口 18–26 无原始实测记录，字段按文档假设解析，待联调核实。"
        if completeness == "partial":
            status = "pending_verification" if status == "ok" else status
            reason = reason or "partial_pagination"
            message = (message + "；" if message else "") + "分页未读完，结果为 partial，不能当作完整数据。"
        updated_at = None
        if isinstance(payload, dict):
            updated_at = payload.get("updated_at") or payload.get("generated_at")
        return envelope(
            status=status,
            data=normalized,
            mode="erp",
            source=source,
            updated_at=updated_at,
            completeness=completeness,
            is_mock=False,
            missing_fields=missing,
            reason_code=reason,
            message=message,
            extra_meta={"total": total, "limit": limit, "offset": offset, "erp_label": "教学 ERP"},
        )

    def _normalize(self, dataset: str, items: list[Any], *, source: str, is_mock: bool) -> tuple[list[dict[str, Any]], list[str]]:
        rows = [row for row in items if isinstance(row, dict)]
        if dataset == "sales_orders":
            # 导入行可能已经是订单行
            if rows and "line_id" in rows[0] and "item_list" not in rows[0]:
                return rows, []
            return normalize_sales_order_lines(rows, source=source, is_mock=is_mock)
        if dataset == "ad_traffic":
            return normalize_ad_traffic(rows, source=source, is_mock=is_mock)
        if dataset == "sales_returns":
            normalized, missing = normalize_returns(rows, source=source, is_mock=is_mock)
            for original, row in zip(rows, normalized):
                row.update({key: value for key, value in original.items() if key not in row})
                if row.get("warehouse_id") in (None, "") and original.get("wid") not in (None, ""):
                    row["warehouse_id"] = original["wid"]
            if rows:
                if any(row.get("stage") not in (None, "") or row.get("status_text") not in (None, "") or row.get("status") not in (None, "") for row in rows):
                    missing = [field for field in missing if field != "stage"]
                if any(row.get("returned_units") not in (None, "") or row.get("received_qty") not in (None, "") for row in rows):
                    missing = [field for field in missing if field != "returned_units"]
                if any(row.get("application_units") not in (None, "") or row.get("requested_qty") not in (None, "") or row.get("qty") not in (None, "") for row in rows):
                    missing = [field for field in missing if field != "application_units"]
                if not any(row.get("warehouse_id") not in (None, "") or row.get("wid") not in (None, "") for row in rows):
                    missing.append("warehouse_id")
            else:
                missing = []
            return normalized, list(dict.fromkeys(missing))
        if dataset == "inventory":
            return normalize_inventory_rows(rows, source=source, is_mock=is_mock)
        if dataset in {"exchange_rates", "exchange_rates_history"}:
            return _normalize_fx_rows(rows, source=source, is_mock=is_mock)
        return rows, []

    def _source(self, dataset: str, mode: str) -> str:
        path = DATASET_PATHS.get(dataset, f"/api/v1/{dataset.replace('_', '-')}")
        if mode == "erp":
            return f"erp:{path}"
        return f"{mode}:{dataset}"


def _erp_params(filters: dict[str, Any], *, dataset: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    allowed: set[str] | None = None
    if dataset in {"sales_report", "ad_report"}:
        allowed = {"date_from", "date_to", "store_name"}
    elif dataset == "exchange_rates":
        allowed = set()
    elif dataset == "exchange_rates_history":
        allowed = {"start_date", "end_date", "limit", "offset"}
    elif dataset == "ad_traffic":
        allowed = {"sku_key", "start_date", "end_date", "limit", "offset"}
    elif dataset == "sales_orders":
        allowed = {"store_id", "sku_key", "start_date", "end_date", "order_id", "limit", "offset"}
    elif dataset == "accounts_receivable":
        allowed = {"store_id", "start_date", "end_date", "order_id", "limit", "offset"}
    elif dataset in {"commercial_invoices", "accounts_payable"}:
        allowed = {"store_id", "start_date", "end_date", "order_id", "limit", "offset"}
    elif dataset == "sales_returns":
        allowed = {"store_id", "sku_key", "start_date", "end_date", "order_id", "limit", "offset"}
    mapping = {
        "store_id": "store_id",
        "sku_key": "sku",
        "warehouse_id": "wid",
        "start_date": "date_from",
        "end_date": "date_to",
        "limit": "limit",
        "offset": "offset",
        "order_id": "order_sn",
    }
    for src, dest in mapping.items():
        if allowed is not None and src not in allowed:
            continue
        if dataset in {"sales_report", "ad_report"} and src in {"limit", "offset"}:
            continue
        if filters.get(src) not in (None, ""):
            params[dest] = filters[src]
    for extra in ("kind", "granularity", "dimension", "store_name", "date_from", "date_to", "wid"):
        if allowed is not None and extra not in allowed:
            continue
        if filters.get(extra) not in (None, ""):
            params[extra] = filters[extra]
    return params


def _normalize_fx_rows(
    rows: list[dict[str, Any]], *, source: str, is_mock: bool
) -> tuple[list[dict[str, Any]], list[str]]:
    normalized: list[dict[str, Any]] = []
    missing: list[str] = []
    for index, raw in enumerate(rows, start=1):
        base = raw.get("base_currency") or raw.get("from_currency")
        quote = raw.get("quote_currency") or raw.get("to_currency")
        rate_value = raw.get("rate") if raw.get("rate") is not None else raw.get("fx_rate")
        effective_date = raw.get("effective_date") or raw.get("fx_date") or raw.get("date") or raw.get("rate_date")
        try:
            rate = decimal_string(rate_value, "rate")
        except MoneyReadError:
            rate = None
            missing.append("fx_rate")
        if base in (None, ""):
            missing.append("from_currency")
        if quote in (None, ""):
            missing.append("to_currency")
        if effective_date in (None, ""):
            missing.append("fx_date")
        direction = raw.get("fx_direction") or raw.get("direction")
        normalized.append({
            "record_id": raw.get("record_id") or raw.get("id") or f"FX-{index}",
            "from_currency": base,
            "to_currency": quote,
            "fx_rate": rate,
            "fx_direction": direction,
            "fx_source": raw.get("fx_source") or raw.get("source") or source,
            "fx_date": str(effective_date)[:10] if effective_date not in (None, "") else None,
            "effective_date": str(effective_date)[:10] if effective_date not in (None, "") else None,
            "source": source,
            "is_mock": is_mock,
            "base_currency": base,
            "quote_currency": quote,
            "rate": rate,
        })
    return normalized, list(dict.fromkeys(missing))


def _filter_items(items: list[dict[str, Any]], filters: dict[str, Any]) -> list[dict[str, Any]]:
    result = items
    store = filters.get("store_id")
    sku = filters.get("sku_key")
    warehouse = filters.get("warehouse_id")
    if store:
        result = [row for row in result if str(row.get("store_id") or row.get("store_name") or "") in {str(store), ""} or str(row.get("store_id") or "") == str(store)]
        result = [row for row in result if not row.get("store_id") or str(row.get("store_id")) == str(store) or str(row.get("store_name") or "") == str(store)]
    if sku:
        def _sku_match(row: dict[str, Any]) -> bool:
            if str(row.get("sku_key") or row.get("sku") or "") == str(sku):
                return True
            for item in row.get("item_list") or []:
                if isinstance(item, dict) and str(item.get("sku_key") or item.get("sku") or "") == str(sku):
                    return True
            return False
        result = [row for row in result if _sku_match(row)]
    if warehouse:
        result = [row for row in result if str(row.get("warehouse_id") or row.get("wid") or row.get("warehouse_name") or "") in {str(warehouse), ""} or str(row.get("warehouse_id") or "") == str(warehouse)]
    return result


_GATEWAY: DataGateway | None = None


def get_gateway() -> DataGateway:
    global _GATEWAY
    if _GATEWAY is None:
        _GATEWAY = DataGateway()
    return _GATEWAY


def reset_gateway() -> None:
    global _GATEWAY
    _GATEWAY = DataGateway()
