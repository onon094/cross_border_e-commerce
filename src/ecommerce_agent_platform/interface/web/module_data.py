"""把数据模式接到利润、广告、客服业务模块。失败时停止给出经营建议。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.context.advertising_operations.decisions import (
    create_experiment,
    decide_inventory_budget,
    diagnose_advertising,
    propose_change,
)
from ecommerce_agent_platform.context.advertising_operations.funnel import (
    calculate_funnel,
    read_funnel_records,
)
from ecommerce_agent_platform.context.customer_service.application.service import CustomerService
from ecommerce_agent_platform.context.customer_service.domain.models import (
    FulfillmentEvent,
    Period as CsPeriod,
    RmaEvent,
)
from ecommerce_agent_platform.context.customer_service.infrastructure.fixture_loader import (
    CustomerServiceBundle,
    load_bundle,
)
from ecommerce_agent_platform.context.profit_reconciliation.application.service import (
    DashboardQuery,
    ProfitReconciliationService,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    DatasetBundle,
    FxQuote,
    OrderLine,
    Period,
    RefundDisposition,
    RefundRecord,
    SettlementRecord,
)
from ecommerce_agent_platform.interface.web.serialize import to_jsonable

from .adapters.envelope import envelope, error_envelope, now_iso
from .adapters.gateway import get_gateway
from .adapters.knowledge import knowledge_status, search_knowledge
from .adapters.registry import get_knowledge_client

PROFIT = ProfitReconciliationService()
COLLECTED_AT = "2026-12-26T00:00:00+08:00"


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config").is_dir() and (parent / "src").is_dir():
            return parent
    raise RuntimeError("未找到仓库根目录")


def _mode(params: dict[str, Any]) -> str:
    mode = str(params.get("mode") or params.get("data_mode") or "mock").strip().lower()
    if mode not in {"erp", "online", "import", "mock"}:
        raise ValueError("mode 只能是 erp / online / import / mock")
    return mode


def _filters(params: dict[str, Any]) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    for key in ("store_id", "sku_key", "warehouse_id", "start_date", "end_date", "limit", "offset", "order_id"):
        if params.get(key) not in (None, ""):
            filters[key] = params[key]
    if params.get("store") and "store_id" not in filters and params.get("store") not in {"全部店铺", "all"}:
        filters["store_id"] = params["store"]
    return filters


def _resolve_erp_period(params: dict[str, Any], *, default_window: bool = False) -> dict[str, Any]:
    raw_start = str(params.get("start_date") or params.get("period_start") or "").strip()
    raw_end = str(params.get("end_date") or params.get("period_end") or "").strip()
    store_raw = str(params.get("store_id") or params.get("store") or "").strip()
    store_name = None if store_raw in {"", "全部店铺", "all"} else store_raw
    currency = str(params.get("currency") or "USD").strip().upper() or "USD"

    if raw_start or raw_end:
        if not (raw_start and raw_end):
            return {
                "start_date": raw_start or None,
                "end_date": raw_end or None,
                "days": None,
                "origin": "ambiguous",
                "store_name": store_name,
                "currency": currency,
            }
        try:
            start_d = date.fromisoformat(raw_start[:10])
            end_d = date.fromisoformat(raw_end[:10])
        except ValueError:
            return {
                "start_date": raw_start,
                "end_date": raw_end,
                "days": None,
                "origin": "ambiguous",
                "store_name": store_name,
                "currency": currency,
            }
        if start_d > end_d or (end_d - start_d).days >= 31:
            return {
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "days": (end_d - start_d).days + 1 if start_d <= end_d else None,
                "origin": "ambiguous",
                "store_name": store_name,
                "currency": currency,
            }
        return {
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "days": (end_d - start_d).days + 1,
            "origin": "explicit",
            "store_name": store_name,
            "currency": currency,
        }

    raw_window = params.get("window") or params.get("attribution_window_days")
    if raw_window not in (None, "") or default_window:
        try:
            win_days = int(str(raw_window or "7").replace("天", "").replace("d", "").strip())
        except ValueError:
            win_days = 7 if default_window else 0
        if 1 <= win_days <= 31:
            end_d = date.today()
            start_d = end_d - timedelta(days=win_days - 1)
            return {
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "days": win_days,
                "origin": f"default_recent_{win_days}d",
                "store_name": store_name,
                "currency": currency,
            }

    return {
        "start_date": None,
        "end_date": None,
        "days": None,
        "origin": "unfiltered_all_time",
        "store_name": store_name,
        "currency": currency,
    }


def _report_filters_for_period(period: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if period.get("start_date") and period.get("end_date"):
        out["date_from"] = period["start_date"]
        out["date_to"] = period["end_date"]
    if period.get("store_name"):
        out["store_name"] = period["store_name"]
    return out


def _extract_report_date_span(rows: list[Any]) -> dict[str, str | None]:
    dates: list[str] = []
    has_undated = False
    for row in rows:
        if not isinstance(row, (list, tuple)) or not row:
            continue
        label = str(row[0] or "").strip()
        if len(label) >= 10:
            prefix = label[:10]
            try:
                date.fromisoformat(prefix)
                dates.append(prefix)
                continue
            except ValueError:
                pass
        if "未填写日期" in label:
            has_undated = True
    return {
        "earliest": min(dates) if dates else None,
        "latest": max(dates) if dates else None,
        "has_undated_rows": has_undated,
    }


def _extract_report_currencies(body: dict[str, Any]) -> list[str]:
    found: set[str] = set()
    metrics = body.get("metrics") or []
    if isinstance(metrics, list):
        for item in metrics:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            text = f"{item[1]} {item[2] if len(item) > 2 else ''}"
            for code in ("USD", "CNY", "EUR", "GBP", "JPY"):
                if code in text:
                    found.add(code)
            if "$" in str(item[1]):
                found.add("USD")
    summary = body.get("summary")
    if isinstance(summary, dict) and isinstance(summary.get("rows"), list):
        for row in summary["rows"]:
            if isinstance(row, (list, tuple)) and row:
                first = str(row[0] or "")
                for code in ("USD", "CNY", "EUR", "GBP", "JPY"):
                    if f"· {code}" in first or first.endswith(code):
                        found.add(code)
        headers = summary.get("headers") or []
        if any("USD" in str(h) for h in headers) and summary["rows"]:
            found.add("USD")
        if any("CNY" in str(h) for h in headers) and summary["rows"]:
            found.add("CNY")
    return sorted(found)


def _verify_report_period(
    report_result: dict[str, Any],
    *,
    start_date: str | None,
    end_date: str | None,
    store_name: str | None,
) -> tuple[str, bool, list[Any]]:
    raw_data = report_result.get("data")
    body = raw_data[0] if (isinstance(raw_data, list) and raw_data and isinstance(raw_data[0], dict)) else (raw_data if isinstance(raw_data, dict) else {})
    source_count = body.get("source_count")
    summary = body.get("summary")
    rows = summary.get("rows") if isinstance(summary, dict) and isinstance(summary.get("rows"), list) else []
    if (source_count == 0 or source_count is None) and not rows:
        if source_count == 0:
            return "empty_window", True, []
        return "has_data", True, []
    if not (start_date and end_date):
        return "all_time_unfiltered", False, []
    outside: list[Any] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or not row:
            continue
        label = str(row[0] or "").strip()
        row_date: str | None = None
        if len(label) >= 10:
            try:
                date.fromisoformat(label[:10])
                row_date = label[:10]
            except ValueError:
                row_date = None
        if row_date is None or row_date < start_date or row_date > end_date:
            outside.append(row)
            continue
        if store_name and len(row) >= 4:
            stores_text = str(row[3] or "")
            if stores_text:
                store_tokens = [s.strip() for s in stores_text.split(",") if s.strip()]
                if store_tokens and store_name not in store_tokens:
                    outside.append(row)
    if outside:
        return "upstream_ignored_filter", False, outside[:5]
    return "has_data", True, []


def _build_historical_reference(gateway: Any, dataset: str, mode: str) -> dict[str, Any] | None:
    try:
        raw = gateway.read(dataset, {}, mode)
    except Exception:
        return None
    if not isinstance(raw, dict) or raw.get("status") == "error":
        return None
    summary = _extract_report_summary(raw, max_rows=5)
    span = summary.get("date_span") or {}
    span_text = (
        f"{span.get('earliest')} 至 {span.get('latest')}"
        if span.get("earliest") and span.get("latest")
        else "跨历史全量记录"
    )
    return {
        "is_period_result": False,
        "dataset": dataset,
        "label": f"全量历史汇总参考（{span_text}，非所选期间）",
        "source": summary.get("source"),
        "source_count": summary.get("source_count"),
        "metrics": summary.get("metrics"),
        "date_span": span,
        "currencies": summary.get("currencies"),
        "updated_at": summary.get("updated_at"),
    }


def _ad_read_filters(params: dict[str, Any]) -> dict[str, Any]:
    filters = _filters(params)
    if _mode(params) != "erp":
        return filters
    if params.get("start_date") or params.get("end_date"):
        return filters
    try:
        window_days = int(str(params.get("window") or params.get("attribution_window_days") or "7").replace("天", "").replace("d", ""))
    except ValueError:
        return filters
    if not 1 <= window_days <= 31:
        return filters
    end_day = date.today()
    start_day = end_day - timedelta(days=window_days - 1)
    filters["start_date"] = start_day.isoformat()
    filters["end_date"] = end_day.isoformat()
    return filters


def _failed(result: dict[str, Any]) -> bool:
    return result.get("status") == "error"


def read_dataset(dataset: str, params: dict[str, Any]) -> dict[str, Any]:
    return get_gateway().read(dataset, _filters(params), _mode(params))


def advertising_operations(params: dict[str, Any]) -> dict[str, Any]:
    mode = _mode(params)
    dataset_flag = params.get("dataset") or "normal"
    source_meta: dict[str, Any]
    period_info = _resolve_erp_period(params, default_window=(mode == "erp"))
    ad_period_status: str | None = None
    ad_period_verified: bool | None = None
    ad_historical_ref: dict[str, Any] | None = None
    ad_unverified_upstream: dict[str, Any] | None = None
    if mode == "mock":
        rows = _load_ad_fixture(dataset_flag)
        source_meta = envelope(
            status="ok",
            data=rows,
            mode="mock",
            source="mock:tests/fixtures/advertising_operations",
            updated_at=COLLECTED_AT,
            completeness="complete",
            is_mock=True,
            message="当前为用户选择的模拟数据，结果已标注为模拟。",
        )
        ad_report_result = None
    elif mode == "erp" and period_info["origin"] == "ambiguous":
        pending_period = envelope(
            status="pending_verification",
            data=[],
            mode="erp",
            source="erp:advertising_operations",
            updated_at=None,
            completeness="missing",
            is_mock=False,
            missing_fields=["start_date", "end_date"],
            reason_code="period_scope_ambiguous",
            message="广告查询日期口径不明确：请同时提供有效起止日期（跨度不超过 31 天），或留空以查询默认近 7 天窗口。",
        )
        pending_period["period"] = period_info
        pending_period["period_status"] = "scope_ambiguous"
        pending_period["period_filter_verified"] = False
        pending_period["recommendations_blocked"] = True
        pending_period["is_mock"] = False
        pending_period["inventory_budget"] = None
        pending_period["experiment"] = None
        return pending_period
    else:
        traffic_filters = _ad_read_filters(params)
        if mode == "erp" and period_info.get("start_date") and period_info.get("end_date"):
            traffic_filters["start_date"] = period_info["start_date"]
            traffic_filters["end_date"] = period_info["end_date"]
        traffic = get_gateway().read("ad_traffic", traffic_filters, mode)
        if _failed(traffic):
            traffic["recommendations_blocked"] = True
            return traffic
        rows = traffic.get("data") or []
        source_meta = dict(traffic)
        report_filters = _report_filters_for_period(period_info) if mode == "erp" else _filters(params)
        ad_report_result = get_gateway().read("ad_report", report_filters, mode)
        source_meta["ad_report"] = ad_report_result
        if _failed(ad_report_result):
            # 明细可用但汇总失败：标记 partial，不编造汇总建议
            source_meta["meta"] = dict(source_meta.get("meta") or {})
            source_meta["meta"]["completeness"] = "partial"
            source_meta["status"] = "pending_verification"
            source_meta["message"] = "广告汇总读取失败，仅展示已取得的明细，不给出扩量建议。"
        elif mode == "erp":
            ad_period_status, ad_period_verified, outside_rows = _verify_report_period(
                ad_report_result,
                start_date=period_info.get("start_date"),
                end_date=period_info.get("end_date"),
                store_name=period_info.get("store_name"),
            )
            if ad_period_status == "upstream_ignored_filter":
                ad_unverified_upstream = {
                    "is_period_result": False,
                    "reason": "上游 ad_report 返回了超出所选期间或店铺范围的记录，禁止作为期间结果展示。",
                    "sample_outside_rows": outside_rows,
                    "raw_summary": _extract_report_summary(ad_report_result, max_rows=5),
                }
            elif ad_period_status == "empty_window" and not rows:
                ad_historical_ref = _build_historical_reference(get_gateway(), "ad_report", mode)

    store = params.get("store_id") or params.get("store")
    sku = params.get("sku_key")
    currency = (params.get("currency") or "USD").upper()
    window = int(str(params.get("window") or params.get("attribution_window_days") or "7").replace("天", "").replace("d", ""))
    scoped = []
    for row in rows:
        if store and store not in {"全部店铺", "all"} and row.get("store_id") not in (None, store) and row.get("store") not in (None, store):
            continue
        if sku and row.get("sku_key") not in (None, sku) and row.get("sku") not in (None, sku):
            continue
        scoped.append(row)

    funnel_rows = []
    diagnose_rows = []
    collected_at = (source_meta.get("meta") or {}).get("updated_at") or COLLECTED_AT
    is_mock = mode == "mock"
    source_name = "offline_mock" if is_mock else str((source_meta.get("meta") or {}).get("source") or mode)
    for i, row in enumerate(scoped):
        ad_id = str(row.get("ad_id") or row.get("id") or f"row-{i}")
        window_days = row.get("attribution_window_days")
        if window_days is None and row.get("window"):
            window_days = int(str(row["window"]).replace("天", ""))
        funnel_rows.append({
            "ad_id": ad_id,
            "currency": row.get("currency"),
            "attribution_window_days": window_days,
            "spend": row.get("spend"),
            "impressions": None if row.get("impressions") is None else int(row["impressions"]),
            "clicks": None if row.get("clicks") is None else int(row["clicks"]),
            "orders": None if row.get("orders", row.get("conversions")) is None else int(row.get("orders", row.get("conversions"))),
            "revenue": row.get("revenue"),
            "window_matured": bool(row.get("window_matured", True)),
            "source": source_name,
            "is_mock": is_mock,
            "collected_at": collected_at if "T" in str(collected_at) else COLLECTED_AT,
        })
        diagnose_rows.append({
            "id": ad_id,
            "keyword": None if not row.get("keyword") else str(row.get("keyword")),
            "search_term": None if not row.get("search_term") else str(row.get("search_term")),
            "placement": None if not row.get("placement") else str(row.get("placement")),
            "brand_class": row.get("brand_class") or "unknown",
            "currency": row.get("currency"),
            "attribution_window_days": window_days,
            "impressions": None if row.get("impressions") is None else int(row["impressions"]),
            "clicks": None if row.get("clicks") is None else int(row["clicks"]),
            "conversions": None if row.get("orders", row.get("conversions")) is None else int(row.get("orders", row.get("conversions"))),
            "spend": None if row.get("spend") is None else Decimal(str(row.get("spend"))),
            "attributed_sales": None if row.get("revenue") is None else Decimal(str(row.get("revenue"))),
        })

    records = read_funnel_records(
        funnel_rows,
        source=source_name,
        is_mock=is_mock,
        collected_at=funnel_rows[0]["collected_at"] if funnel_rows else collected_at,
    )
    funnel_report = calculate_funnel(
        records,
        source=source_name if records else None,
        is_mock=is_mock if records else None,
        collected_at=records[0].collected_at if records else collected_at,
    )
    diagnosis = diagnose_advertising(
        diagnose_rows,
        filters={"currency": currency, "attribution_window_days": window},
        source=source_name,
        is_mock=is_mock,
    )
    selected = next((g for g in funnel_report.groups if g.currency == currency and g.attribution_window_days == window), None)
    inventory = _inventory_hint(scoped)
    budget = None
    experiment = None
    blocked_proposal = propose_change(
        change_type="budget",
        target_id="AD-L2-DEMO",
        proposed_value="blocked",
        rationale="演示未授权修改",
        owner="advertising_owner",
        authorized=False,
    )
    if selected and selected.status != "stop" and selected.revenue is not None and selected.acos is not None:
        budget = decide_inventory_budget(
            attributed_sales=selected.revenue,
            advertising_contribution_rate=Decimal(str(inventory.get("advertising_contribution_rate") or "0.20")),
            acos=selected.acos,
            sellable_days=inventory.get("sellable_days"),
            replenishment_eta_days=inventory.get("replenishment_eta_days"),
            mode=params.get("business_mode") or "精品",
            owner=str(inventory.get("owner") or "advertising_owner"),
            currency=currency,
            attribution_window=window,
            sales_currency=currency,
            sales_window=window,
            source=source_name,
            is_mock=is_mock,
        )
        experiment = create_experiment(
            experiment_id="EXP-AD-0001",
            primary_variable="非品牌词竞价 −10%",
            primary_metric="ACOS",
            guardrail_metric="订单量、可售天数",
            budget_cap=budget.get("budget_cap"),
            stop_line="ACOS 超过广告前贡献率或可售天数不足",
            owner="advertising_owner",
            rollback="恢复原竞价并记录",
            confounders=["大促", "竞品调价", "补货到货"],
            observation_period="7 天",
            limitations="样本可能不足，不伪造统计显著性；平台归因不等于因果增量",
        )
    meta_out = dict(source_meta.get("meta") or {})
    status_out = source_meta.get("status") or "ok"
    message_out = source_meta.get("message")
    reason_out = source_meta.get("reason_code")
    recommendations_blocked = (
        status_out in {"error", "stop"}
        or (mode == "erp" and (meta_out.get("completeness") == "partial" or reason_out == "partial_pagination"))
    )
    if mode == "erp" and ad_report_result is not None and not _failed(ad_report_result):
        period_label = f"{period_info['start_date']} 至 {period_info['end_date']}" if period_info.get("start_date") else "未指定期间"
        origin_label = "显式指定" if period_info["origin"] == "explicit" else (f"默认近 {period_info['days']} 天" if period_info["origin"].startswith("default_recent_") else period_info["origin"])
        store_label = f"，店铺：{period_info['store_name']}" if period_info.get("store_name") else ""
        if ad_period_status == "upstream_ignored_filter":
            status_out = "pending_verification"
            reason_out = "upstream_ignored_filter"
            recommendations_blocked = True
            missing_out = list(dict.fromkeys(list(meta_out.get("missing_fields") or []) + ["period_filter_unverified"]))
            meta_out["missing_fields"] = missing_out
            message_out = (
                f"所选期间 {period_label}（{origin_label}{store_label}）：上游广告汇总返回了超出筛选范围的记录，"
                "已拦截并单列为未核验数据，不作为期间结果，不给出扩量建议。"
            )
        elif ad_period_status == "empty_window" and not records:
            status_out = "pending_verification"
            reason_out = "ad_window_empty"
            recommendations_blocked = True
            missing_out = list(dict.fromkeys(list(meta_out.get("missing_fields") or []) + ["ad_traffic_window_empty", "ad_report_window_empty"]))
            meta_out["missing_fields"] = missing_out
            if meta_out.get("completeness") == "complete":
                meta_out["completeness"] = "partial"
            message_out = (
                f"所选期间 {period_label}（{origin_label}{store_label}）广告明细与汇总均为空（ad_window_empty），"
                "不代表广告花费为 0，也未使用历史全量金额替代；如附 historical_reference 仅作历史全量参考。"
            )
        elif not records:
            missing_out = list(dict.fromkeys(list(meta_out.get("missing_fields") or []) + ["ad_traffic_window_empty"]))
            meta_out["missing_fields"] = missing_out
            if meta_out.get("completeness") == "complete":
                meta_out["completeness"] = "partial"
            if status_out == "ok":
                status_out = "pending_verification"
            reason_out = reason_out or "ad_traffic_window_empty"
            recommendations_blocked = True
            message_out = (
                f"所选期间 {period_label}（{origin_label}{store_label}）广告明细（ad_traffic）无记录，"
                "已附同期已校验的 ad_report 汇总报表供核对；因缺明细不给出扩量建议。"
            )
    elif mode != "mock" and not records and ad_report_result is not None and not _failed(ad_report_result):
        missing_out = list(dict.fromkeys(list(meta_out.get("missing_fields") or []) + ["ad_traffic_window_empty"]))
        meta_out["missing_fields"] = missing_out
        if meta_out.get("completeness") == "complete":
            meta_out["completeness"] = "partial"
        if status_out == "ok":
            status_out = "pending_verification"
        reason_out = reason_out or "ad_traffic_window_empty"
        if not message_out:
            message_out = "当前日期窗口内广告明细（ad_traffic）无记录，已附 ad_report 汇总报表供核对；不给出扩量建议。"
    rows_out = to_jsonable(scoped[:20] if (mode == "erp" and len(scoped) > 20) else scoped)
    diagnosis_out = to_jsonable(diagnosis)
    if mode == "erp" and isinstance(diagnosis_out, dict) and isinstance(diagnosis_out.get("dimensions"), dict):
        dims = dict(diagnosis_out["dimensions"])
        dim_totals: dict[str, int] = {}
        dim_truncated = False
        for d_name, d_val in dims.items():
            if isinstance(d_val, dict) and len(d_val) > 15:
                dim_totals[d_name] = len(d_val)
                dims[d_name] = dict(list(d_val.items())[:15])
                dim_truncated = True
            elif isinstance(d_val, list) and len(d_val) > 15:
                dim_totals[d_name] = len(d_val)
                dims[d_name] = d_val[:15]
                dim_truncated = True
        if dim_truncated:
            diagnosis_out = {
                **diagnosis_out,
                "dimensions": dims,
                "dimensions_total_counts": dim_totals,
                "dimensions_truncated": True,
            }
    payload = {
        "status": status_out,
        "funnel": to_jsonable(funnel_report.to_dict()),
        "selected_group": None if selected is None else to_jsonable(selected.to_dict()),
        "diagnosis": diagnosis_out,
        "inventory_budget": to_jsonable(budget),
        "experiment": to_jsonable(experiment),
        "blocked_change": to_jsonable(blocked_proposal),
        "rows": rows_out,
        "engine": "context.advertising_operations.funnel / decisions",
        "meta": meta_out,
        "reason_code": reason_out,
        "message": message_out,
        "recommendations_blocked": recommendations_blocked,
        "is_mock": is_mock,
    }
    if mode == "erp" and len(scoped) > 20:
        payload["rows_total"] = len(scoped)
        payload["rows_truncated"] = True
    if mode == "erp":
        payload["period"] = period_info
        payload["period_status"] = ad_period_status or ("has_data" if records else "empty_window")
        payload["period_filter_verified"] = ad_period_verified
        if ad_historical_ref is not None:
            payload["historical_reference"] = ad_historical_ref
        if ad_unverified_upstream is not None:
            payload["unverified_upstream_summary"] = ad_unverified_upstream
    if ad_report_result is not None:
        if ad_period_status == "upstream_ignored_filter":
            payload["ad_report_summary"] = None
            payload["ad_report"] = {
                "status": "pending_verification",
                "meta": ad_report_result.get("meta"),
                "reason_code": "upstream_ignored_filter",
                "message": "上游忽略期间或店铺筛选，原始汇总已隔离至 unverified_upstream_summary。",
                "data_summary": None,
            }
        else:
            ad_report_summary = _extract_report_summary(ad_report_result)
            payload["ad_report_summary"] = ad_report_summary
            payload["ad_report"] = {
                "status": ad_report_result.get("status"),
                "meta": ad_report_result.get("meta"),
                "reason_code": ad_report_result.get("reason_code"),
                "message": ad_report_result.get("message"),
                "data_summary": ad_report_summary,
            }
    if payload["recommendations_blocked"]:
        payload["inventory_budget"] = None
        payload["experiment"] = None
    return payload


def customer_service_workbench(params: dict[str, Any]) -> dict[str, Any]:
    mode = _mode(params)
    store_id = str(params.get("store_id") or "store-A")
    sku_key = str(params.get("sku_key") or "store-A_T恤_白_M")
    start = date.fromisoformat(str(params.get("start_date") or "2026-12-01"))
    end = date.fromisoformat(str(params.get("end_date") or "2026-12-15"))
    ticket_id = params.get("ticket_id")
    is_mock = mode == "mock"
    sources: list[dict[str, Any]] = []

    if mode == "mock":
        bundle = load_bundle()
        meta = {
            "mode": "mock",
            "source": "mock:tests/fixtures/customer_service/demo_dataset.json",
            "updated_at": COLLECTED_AT,
            "completeness": "complete",
            "is_mock": True,
            "missing_fields": [],
        }
        message = "当前为用户选择的模拟数据，结果已标注为模拟。"
        status = "ok"
    else:
        orders = get_gateway().read("sales_orders", {**_filters(params), "store_id": store_id, "sku_key": sku_key, "start_date": start.isoformat(), "end_date": end.isoformat()}, mode)
        returns = get_gateway().read("sales_returns", {**_filters(params), "store_id": store_id, "sku_key": sku_key, "start_date": start.isoformat(), "end_date": end.isoformat()}, mode)
        messages = get_gateway().read("customer_messages", {**_filters(params), "store_id": store_id, "sku_key": sku_key}, mode) if mode == "import" else {
            "status": "pending_verification",
            "data": [],
            "meta": {"mode": mode, "source": "erp:none", "updated_at": None, "completeness": "missing", "is_mock": False, "missing_fields": ["customer_messages"]},
            "reason_code": "no_customer_message_api",
            "message": "教学 ERP 没有客户消息接口，客服消息需导入或改用模拟模式。",
        }
        sources.extend([orders, returns, messages])
        if _failed(orders) or _failed(returns):
            failed = orders if _failed(orders) else returns
            failed["recommendations_blocked"] = True
            return failed
        bundle = _bundle_from_sources(orders, returns, messages, store_id=store_id, sku_key=sku_key, is_mock=False)
        completeness = "complete"
        missing_fields: list[str] = []
        if messages.get("status") != "ok" or not (messages.get("data") or []):
            completeness = "partial"
            missing_fields.append("customer_messages")
        if (returns.get("meta") or {}).get("completeness") == "partial" or (orders.get("meta") or {}).get("completeness") == "partial":
            completeness = "partial"
        meta = {
            "mode": mode,
            "source": f"{mode}:sales_orders+sales_returns",
            "updated_at": (orders.get("meta") or {}).get("updated_at"),
            "completeness": completeness,
            "is_mock": False,
            "missing_fields": missing_fields,
            "sources": [
                {"dataset": "sales_orders", "meta": orders.get("meta"), "status": orders.get("status")},
                {"dataset": "sales_returns", "meta": returns.get("meta"), "status": returns.get("status")},
                {"dataset": "customer_messages", "meta": messages.get("meta"), "status": messages.get("status")},
            ],
        }
        status = "pending_verification" if completeness != "complete" or returns.get("status") == "pending_verification" else "ok"
        message = messages.get("message")

    service = CustomerService(bundle)
    period = CsPeriod(start, end)
    metrics = service.metrics(store_id=store_id, sku_key=sku_key, period=period)
    tickets = list(service.ticket_ids())
    chosen = ticket_id if ticket_id in tickets else (tickets[0] if tickets else None)
    analysis = service.analyze_ticket(chosen) if chosen else None
    knowledge = search_knowledge(str(params.get("query") or "退货政策"), int(params.get("limit") or 5), mode=mode, client=get_knowledge_client())
    payload = {
        "status": status,
        "metrics": to_jsonable(metrics),
        "return_rate_pct": None if metrics.return_rate is None else format((metrics.return_rate * Decimal(100)).quantize(Decimal("0.01")), "f"),
        "segments": to_jsonable(service.segments(store_id=store_id, sku_key=sku_key, period=period)),
        "ticket_ids": tickets,
        "ticket_id": chosen,
        "analysis": None if analysis is None else to_jsonable(analysis),
        "knowledge": knowledge,
        "engine": "context.customer_service.application.service.CustomerService",
        "meta": meta,
        "message": message,
        "is_mock": is_mock,
        "recommendations_blocked": False,
        "actions_disabled": {"message_sent": False, "refund_executed": False},
    }
    if analysis is not None:
        payload["drafts"] = analysis.drafts
        payload["safety_escalation"] = analysis.safety_escalation
        payload["injection_intercepted"] = analysis.injection_intercepted
    return payload


def _profit_row_missing_fields(orders, returns, ads, settlements) -> list[str]:
    missing: set[str] = set()
    order_rows = orders.get("data") if isinstance(orders.get("data"), list) else []
    return_rows = returns.get("data") if isinstance(returns.get("data"), list) else []
    ad_rows = ads.get("data") if isinstance(ads.get("data"), list) else []
    settlement_rows = settlements.get("data") if isinstance(settlements.get("data"), list) else []

    if not order_rows:
        missing.add("sales_orders.records")
    for row in order_rows:
        if not isinstance(row, dict):
            missing.add("sales_orders.record_shape")
            continue
        for field in ("order_id", "store_id", "sku_key", "business_date", "currency", "qty"):
            if row.get(field) in (None, ""):
                missing.add(f"sales_orders.{field}")
        if row.get("business_date") not in (None, ""):
            try:
                date.fromisoformat(str(row["business_date"])[:10])
            except ValueError:
                missing.add("sales_orders.business_date")
        try:
            if type(row.get("qty")) is bool:
                raise ValueError
            int(row["qty"])
        except (KeyError, TypeError, ValueError):
            missing.add("sales_orders.qty")
        for field in ("list_amount", "discount_amount", "collected_amount", "cogs_amount", "cogs_currency", "platform_fee", "fulfillment_fee"):
            if row.get(field) in (None, ""):
                missing.add(f"sales_orders.{field}")
            elif field != "cogs_currency":
                try:
                    value = Decimal(str(row[field]))
                    if not value.is_finite():
                        missing.add(f"sales_orders.{field}")
                except (ArithmeticError, TypeError, ValueError):
                    missing.add(f"sales_orders.{field}")
        if row.get("ad_fee") not in (None, ""):
            try:
                ad_fee = Decimal(str(row["ad_fee"]))
                if not ad_fee.is_finite():
                    missing.add("sales_orders.ad_fee")
            except (ArithmeticError, TypeError, ValueError):
                missing.add("sales_orders.ad_fee")

    for row in return_rows:
        if not isinstance(row, dict):
            missing.add("sales_returns.record_shape")
            continue
        for field in ("event_id", "order_id", "store_id", "sku_key", "event_date", "currency", "refunded_amount", "returned_units"):
            if row.get(field) in (None, ""):
                missing.add(f"sales_returns.{field}")
        if row.get("event_date") not in (None, ""):
            try:
                date.fromisoformat(str(row["event_date"])[:10])
            except ValueError:
                missing.add("sales_returns.event_date")
        try:
            refund = Decimal(str(row["refunded_amount"]))
            if not refund.is_finite():
                missing.add("sales_returns.refunded_amount")
        except (KeyError, ArithmeticError, TypeError, ValueError):
            missing.add("sales_returns.refunded_amount")
        try:
            if type(row.get("returned_units")) is bool:
                raise ValueError
            int(row["returned_units"])
        except (KeyError, TypeError, ValueError):
            missing.add("sales_returns.returned_units")

    spend_rows = []
    for row in ad_rows:
        if not isinstance(row, dict):
            missing.add("ad_traffic.record_shape")
            continue
        if row.get("spend") in (None, ""):
            missing.add("ad_traffic.spend")
        else:
            spend_rows.append(row)
    if spend_rows and (not order_rows or any(not isinstance(row, dict) or row.get("ad_fee") in (None, "") for row in order_rows)):
        missing.add("sales_orders.ad_fee_attribution")

    for row in settlement_rows:
        if not isinstance(row, dict):
            missing.add("settlements.record_shape")
            continue
        for field in ("record_id", "store_id", "currency", "amount", "transaction_type", "settlement_period", "side"):
            if row.get(field) in (None, ""):
                missing.add(f"settlements.{field}")
        if row.get("side") not in ("expected", "actual"):
            missing.add("settlements.side")
        if row.get("amount") not in (None, ""):
            try:
                amount = Decimal(str(row["amount"]))
                if not amount.is_finite():
                    missing.add("settlements.amount")
            except (ArithmeticError, TypeError, ValueError):
                missing.add("settlements.amount")
    return sorted(missing)


def profit_from_mode(params: dict[str, Any], fallback) -> dict[str, Any]:
    mode = _mode(params)
    if mode == "mock":
        result = fallback(params)
        result["meta"] = {
            "mode": "mock",
            "source": result.get("source") or "mock:profit_reconciliation",
            "updated_at": result.get("as_of"),
            "completeness": "complete" if result.get("status") == "ok" else "partial",
            "is_mock": True,
            "missing_fields": [item.get("field_name") for item in result.get("missing_items") or [] if isinstance(item, dict)],
        }
        result["data_mode"] = "mock"
        return result
    if mode == "online":
        return error_envelope(
            mode="online",
            source="online:amazon/google-trends",
            message="利润与对账不使用 online 采集。请选择教学 ERP、导入或模拟。",
            reason_code="online_not_applicable",
        )

    filters = _filters(params)
    if mode == "erp" and (str(params.get("view") or "").strip().lower() == "overview" or not _has_any_profit_scope_filter(filters)):
        return _erp_profit_overview(
            mode=mode,
            currency=(params.get("currency") or "USD").upper(),
            params=params,
        )
    if mode == "erp" and not _has_bounded_profit_scope(filters):
        missing_fields = _profit_scope_missing_fields(filters)
        blocked = error_envelope(
            mode=mode,
            source="erp:profit_reconciliation",
            message="ERP 利润查询必须提供不超过 31 天的有效日期范围，并指定店铺、SKU 或订单；未满足前不发起数据读取。",
            reason_code="profit_filter_required",
            missing_fields=missing_fields,
        )
        blocked["recommendations_blocked"] = True
        blocked["reconciled"] = False
        blocked["data_mode"] = mode
        return blocked

    orders = get_gateway().read("sales_orders", filters, mode)
    report_filters = (
        _report_filters_for_period(_resolve_erp_period(params))
        if mode == "erp"
        else filters
    )
    report = get_gateway().read("sales_report", report_filters, mode)
    fx_latest = get_gateway().read("exchange_rates", filters, mode)
    fx = get_gateway().read("exchange_rates_history", filters, mode)
    invoices = get_gateway().read("commercial_invoices", filters, mode)
    receivables = get_gateway().read("accounts_receivable", filters, mode)
    payables = get_gateway().read("accounts_payable", filters, mode)
    returns = get_gateway().read("sales_returns", filters, mode)
    ads = get_gateway().read("ad_traffic", filters, mode)
    settlements = get_gateway().read("settlements", filters, mode) if mode == "import" else {
        "status": "pending_verification",
        "data": [],
        "meta": {"mode": mode, "source": "erp:unverified-settlements", "updated_at": None, "completeness": "missing", "is_mock": False, "missing_fields": ["settlements"]},
        "reason_code": "settlements_unverified",
        "message": "缺少平台结算与费用明细，严禁宣称已对账，结果待核实。",
    }
    reads = {
        "sales_orders": orders,
        "sales_report": report,
        "exchange_rates": fx_latest,
        "exchange_rates_history": fx,
        "commercial_invoices": invoices,
        "accounts_receivable": receivables,
        "accounts_payable": payables,
        "sales_returns": returns,
        "ad_traffic": ads,
        "settlements": settlements,
    }
    for name, result in reads.items():
        if result.get("status") == "error":
            detail_code = result.get("error_detail_code") or (result.get("meta") or {}).get("error_detail_code")
            err = error_envelope(
                mode=mode,
                source=str((result.get("meta") or {}).get("source") or name),
                message=result.get("message") or f"{name} 读取失败，已停止利润与对账建议",
                reason_code=result.get("reason_code") or "source_failed",
                error_detail_code=detail_code,
            )
            err["recommendations_blocked"] = True
            err["reconciled"] = False
            err["sources"] = {k: {"status": v.get("status"), "meta": v.get("meta"), "message": v.get("message")} for k, v in reads.items()}
            return err

    incomplete_sources: list[str] = []
    missing_fields: list[str] = []
    for name, result in reads.items():
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        source_missing = meta.get("missing_fields") or []
        if result.get("status") != "ok" or meta.get("completeness") != "complete" or source_missing:
            incomplete_sources.append(name)
            missing_fields.extend(str(field) for field in source_missing if field not in (None, ""))
    row_missing_fields = _profit_row_missing_fields(orders, returns, ads, settlements)
    if row_missing_fields:
        incomplete_sources.append("profit_row_fields")
        missing_fields.extend(row_missing_fields)
    if incomplete_sources:
        source_details = {
            k: {"status": v.get("status"), "meta": v.get("meta"), "message": v.get("message")}
            for k, v in reads.items()
        }
        counts = {
            "exchange_rates_count": len(fx_latest.get("data") or []) if isinstance(fx_latest.get("data"), list) else 0,
            "commercial_invoices_count": len(invoices.get("data") or []) if isinstance(invoices.get("data"), list) else 0,
            "accounts_receivable_count": len(receivables.get("data") or []) if isinstance(receivables.get("data"), list) else 0,
            "accounts_payable_count": len(payables.get("data") or []) if isinstance(payables.get("data"), list) else 0,
        }
        pending = envelope(
            status="pending_verification",
            data=[],
            mode=mode,
            source=f"{mode}:profit_reconciliation",
            updated_at=(orders.get("meta") or {}).get("updated_at"),
            completeness="partial",
            is_mock=False,
            missing_fields=sorted(set(missing_fields)),
            reason_code="profit_sources_incomplete",
            message="利润所需来源存在 pending、partial、missing 或字段缺失；已停止利润计算与建议。",
            extra_meta={"incomplete_sources": incomplete_sources, "sources": source_details},
        )
        pending["data_mode"] = mode
        pending["recommendations_blocked"] = True
        pending["reconciled"] = False
        pending["finance_records"] = counts
        pending["incomplete_sources"] = incomplete_sources
        if ads.get("status") == "ok" and (ads.get("meta") or {}).get("completeness") == "complete":
            pending["ad_spend_summary"] = _ad_spend_summary(ads)
        return pending

    bundle = _profit_bundle(orders, returns, fx, ads, settlements, mode=mode)
    currency = (params.get("currency") or "USD").upper()
    query = DashboardQuery(
        dataset_id=f"{mode}-live",
        currency=currency,
        sku_key=params.get("sku_key") or None,
        store_id=None if params.get("store_id") in (None, "", "全部店铺", "all") else params.get("store_id"),
    )
    analyzed = PROFIT.analyze_bundle(bundle, query)
    payload = to_jsonable(analyzed)
    payload["status"] = analyzed.status.value
    payload["bridge"]["status"] = analyzed.bridge.status.value
    payload["engine"] = "ProfitReconciliationService.analyze_bundle"
    payload["data_mode"] = mode
    payload["finance_records"] = {
        "exchange_rates_count": len(fx_latest.get("data") or []) if isinstance(fx_latest.get("data"), list) else 0,
        "commercial_invoices_count": len(invoices.get("data") or []) if isinstance(invoices.get("data"), list) else 0,
        "accounts_receivable_count": len(receivables.get("data") or []) if isinstance(receivables.get("data"), list) else 0,
        "accounts_payable_count": len(payables.get("data") or []) if isinstance(payables.get("data"), list) else 0,
    }
    payload["ad_spend_summary"] = _ad_spend_summary(ads)
    payload["reconciled"] = bool(settlements.get("status") == "ok" and analyzed.status.value == "ok")
    completeness = "complete"
    missing_fields: list[str] = []
    for result in reads.values():
        meta = result.get("meta") or {}
        if meta.get("completeness") in {"partial", "missing"}:
            completeness = "partial" if completeness == "complete" else completeness
            missing_fields.extend(meta.get("missing_fields") or [])
        if result.get("status") == "pending_verification":
            completeness = "partial"
    if settlements.get("status") != "ok":
        completeness = "partial"
        missing_fields.append("settlements")
        if payload["status"] == "ok":
            payload["status"] = "pending_verification"
    payload["meta"] = {
        "mode": mode,
        "source": f"{mode}:sales_orders+sales_report+exchange_rates+invoices+ar+ap+sales_returns+ad_traffic",
        "updated_at": (orders.get("meta") or {}).get("updated_at"),
        "completeness": completeness,
        "is_mock": False,
        "missing_fields": sorted(set(missing_fields)),
        "erp_label": "教学 ERP" if mode == "erp" else None,
        "sources": {k: {"status": v.get("status"), "meta": v.get("meta"), "message": v.get("message")} for k, v in reads.items()},
    }
    payload["is_mock"] = False
    payload["recommendations_blocked"] = payload["status"] != "ok" or completeness != "complete"
    return payload


def _has_any_profit_scope_filter(filters: dict[str, Any]) -> bool:
    return any(str(filters.get(key) or "").strip() for key in ("store_id", "sku_key", "order_id", "start_date", "end_date"))


def _extract_report_summary(result: dict[str, Any], *, max_rows: int = 15) -> dict[str, Any]:
    raw_data = result.get("data")
    body = raw_data[0] if (isinstance(raw_data, list) and raw_data and isinstance(raw_data[0], dict)) else (raw_data if isinstance(raw_data, dict) else {})
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    raw_summary = body.get("summary")
    raw_rows = raw_summary.get("rows") if isinstance(raw_summary, dict) and isinstance(raw_summary.get("rows"), list) else []
    date_span = _extract_report_date_span(raw_rows)
    currencies = _extract_report_currencies(body)
    summary_out: Any = raw_summary
    if isinstance(raw_summary, dict) and isinstance(raw_summary.get("rows"), list) and len(raw_summary["rows"]) > max_rows:
        total_rows = len(raw_summary["rows"])
        summary_out = {
            **raw_summary,
            "rows": raw_summary["rows"][:max_rows],
            "total_rows": total_rows,
            "truncated": True,
            "truncation_note": f"仅展示最新 {max_rows}/{total_rows} 行摘要；完整计数与指标见 source_count 与 metrics。",
        }
    return {
        "status": result.get("status"),
        "source": meta.get("source"),
        "updated_at": meta.get("updated_at"),
        "completeness": meta.get("completeness"),
        "source_count": body.get("source_count"),
        "metrics": body.get("metrics"),
        "summary": summary_out,
        "date_span": date_span,
        "currencies": currencies,
        "missing_fields": list(meta.get("missing_fields") or []),
        "reason_code": result.get("reason_code"),
        "message": result.get("message"),
    }


def _exchange_rates_summary(result: dict[str, Any]) -> dict[str, Any]:
    rows = result.get("data") if isinstance(result.get("data"), list) else []
    rates = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rates.append({
            "base_currency": row.get("base_currency") or row.get("from_currency"),
            "quote_currency": row.get("quote_currency") or row.get("to_currency"),
            "rate": row.get("rate") if row.get("rate") is not None else row.get("fx_rate"),
            "effective_date": row.get("effective_date") or row.get("fx_date"),
            "source": row.get("fx_source") or row.get("source"),
        })
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    return {
        "status": result.get("status"),
        "source": meta.get("source"),
        "updated_at": meta.get("updated_at"),
        "count": len(rates),
        "rates": rates,
        "missing_fields": list(meta.get("missing_fields") or []),
    }


def _erp_profit_overview(*, mode: str, currency: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """聚合概览仅读取非分页报表与当前汇率，严禁全表扫描高容量明细表；带窗口/日期时校验上游筛选并严防全量冒充近期。"""
    period_info = _resolve_erp_period(params or {}, default_window=False)
    if period_info["origin"] == "ambiguous":
        pending_period = envelope(
            status="pending_verification",
            data=[],
            mode=mode,
            source="erp:profit_reconciliation",
            updated_at=None,
            completeness="missing",
            is_mock=False,
            missing_fields=["start_date", "end_date"],
            reason_code="period_scope_ambiguous",
            message="查询期间口径不明确：请同时提供有效起止日期（跨度不超过 31 天），或留空使用默认近 7 天窗口。",
        )
        pending_period["data_mode"] = mode
        pending_period["scope"] = "aggregate_overview"
        pending_period["period"] = period_info
        pending_period["period_status"] = "scope_ambiguous"
        pending_period["period_filter_verified"] = False
        pending_period["comparable"] = False
        pending_period["recommendations_blocked"] = True
        pending_period["reconciled"] = False
        pending_period["is_mock"] = False
        return pending_period

    report_filters = _report_filters_for_period(period_info)
    gateway = get_gateway()
    sales_report = gateway.read("sales_report", report_filters, mode)
    ad_report = gateway.read("ad_report", report_filters, mode)
    fx_latest = gateway.read("exchange_rates", {}, mode)
    reads = {
        "sales_report": sales_report,
        "ad_report": ad_report,
        "exchange_rates": fx_latest,
    }
    for name, result in reads.items():
        if result.get("status") == "error":
            detail_code = result.get("error_detail_code") or (result.get("meta") or {}).get("error_detail_code")
            err = error_envelope(
                mode=mode,
                source=str((result.get("meta") or {}).get("source") or name),
                message=result.get("message") or f"{name} 读取失败，已停止利润与对账建议",
                reason_code=result.get("reason_code") or "source_failed",
                error_detail_code=detail_code,
            )
            err["recommendations_blocked"] = True
            err["reconciled"] = False
            err["comparable"] = False
            err["data_mode"] = mode
            err["period"] = period_info
            err["sources"] = {k: {"status": v.get("status"), "meta": v.get("meta"), "message": v.get("message")} for k, v in reads.items()}
            return err

    sales_summary = _extract_report_summary(sales_report)
    ad_summary = _extract_report_summary(ad_report)
    fx_summary = _exchange_rates_summary(fx_latest)

    has_period = bool(period_info.get("start_date") and period_info.get("end_date"))
    sales_ps, sales_verified, sales_outside = _verify_report_period(
        sales_report,
        start_date=period_info.get("start_date"),
        end_date=period_info.get("end_date"),
        store_name=period_info.get("store_name"),
    )
    ad_ps, ad_verified, ad_outside = _verify_report_period(
        ad_report,
        start_date=period_info.get("start_date"),
        end_date=period_info.get("end_date"),
        store_name=period_info.get("store_name"),
    )

    unverified_upstream: dict[str, Any] = {}
    if sales_ps == "upstream_ignored_filter":
        unverified_upstream["sales_report"] = {
            "is_period_result": False,
            "sample_outside_rows": sales_outside,
            "raw_summary": sales_summary,
        }
        sales_summary = None
    if ad_ps == "upstream_ignored_filter":
        unverified_upstream["ad_report"] = {
            "is_period_result": False,
            "sample_outside_rows": ad_outside,
            "raw_summary": ad_summary,
        }
        ad_summary = None

    historical_ref: dict[str, Any] = {}
    if has_period and (sales_ps == "empty_window" or ad_ps == "empty_window"):
        if sales_ps == "empty_window":
            s_ref = _build_historical_reference(gateway, "sales_report", mode)
            if s_ref is not None:
                historical_ref["sales_report"] = s_ref
        if ad_ps == "empty_window":
            a_ref = _build_historical_reference(gateway, "ad_report", mode)
            if a_ref is not None:
                historical_ref["ad_report"] = a_ref

    missing_fields: list[str] = ["sales_orders_narrow_scope", "settlements", "ad_fee_attribution"]
    if unverified_upstream:
        missing_fields.append("period_filter_unverified")
    if has_period and sales_ps == "empty_window":
        missing_fields.append("sales_report_window_empty")
    if has_period and ad_ps == "empty_window":
        missing_fields.append("ad_report_window_empty")
    for result in reads.values():
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        for item in meta.get("missing_fields") or []:
            if item not in (None, ""):
                missing_fields.append(str(item))

    sales_currs = list((sales_summary or {}).get("currencies") or [])
    ad_currs = list((ad_summary or {}).get("currencies") or [])
    same_single_currency = bool(len(sales_currs) == 1 and sales_currs == ad_currs)
    sales_vs_ad_comparable = bool(
        has_period
        and sales_ps == "has_data"
        and ad_ps == "has_data"
        and sales_verified
        and ad_verified
        and same_single_currency
    )
    if unverified_upstream:
        overall_ps = "upstream_ignored_filter"
        reason_code = "upstream_ignored_filter"
    elif not has_period:
        overall_ps = "all_time_unfiltered"
        reason_code = "overview_only_no_settlements"
    elif sales_ps == "empty_window" and ad_ps == "empty_window":
        overall_ps = "empty_window"
        reason_code = "period_window_empty"
    elif sales_ps == "empty_window" or ad_ps == "empty_window":
        overall_ps = "partial_window_empty"
        reason_code = "overview_only_no_settlements"
    else:
        overall_ps = "has_data"
        reason_code = "overview_only_no_settlements"

    updated_at = (
        (sales_report.get("meta") or {}).get("updated_at")
        or (ad_report.get("meta") or {}).get("updated_at")
        or (fx_latest.get("meta") or {}).get("updated_at")
    )
    if has_period:
        origin_zh = "显式指定" if period_info["origin"] == "explicit" else f"默认近 {period_info['days']} 天"
        store_zh = f"，店铺：{period_info['store_name']}" if period_info.get("store_name") else "，全店铺汇总"
        period_prefix = f"【所选期间：{period_info['start_date']} 至 {period_info['end_date']}（{origin_zh}{store_zh}）】"
        if overall_ps == "upstream_ignored_filter":
            msg = period_prefix + "上游报表返回了超出筛选范围的记录，已隔离至 unverified_upstream_summary，不作为期间结果，也不可比较。"
        elif overall_ps == "empty_window":
            msg = period_prefix + "销售与广告汇总均无记录（不代表销售额或花费为 0），已单独附 historical_reference 全量历史参考（非所选期间），禁止混用。"
        elif sales_vs_ad_comparable:
            msg = (
                period_prefix
                + f"销售与广告汇总均已通过同期同店铺同币种（{sales_currs[0]}）校验，仅可做顶层销售额与广告费并列观察；"
                "因缺少成本、平台费用、结算明细与广告费分摊依据，严禁把销售额当利润、宣称已对账或编造净利润。"
            )
        else:
            block_reasons = []
            if sales_ps == "empty_window":
                block_reasons.append("该期间无销售记录")
            if ad_ps == "empty_window":
                block_reasons.append("该期间无广告记录（不代表花费为 0）")
            if sales_currs and ad_currs and not same_single_currency:
                block_reasons.append(f"币种不一致或混币（销售 {sales_currs} vs 广告 {ad_currs}）")
            msg = (
                period_prefix
                + ("不可直接比较净利润与广告费（" + "；".join(block_reasons) + "）；" if block_reasons else "仅展示已核实汇总；")
                + "缺少结算明细、成本与广告费分摊依据，严禁宣称已对账、混币相加或用历史全量金额替代。"
            )
    else:
        msg = (
            "【未指定日期范围：全量历史聚合参考（非近期结果）】"
            "已读取教学 ERP 聚合销售报表、广告报表及当前汇率；查询近期请传起止日期或 window。"
            "订单/SKU 级净利润与对账需限定不超过 31 天的日期范围及店铺/SKU/订单，"
            "且缺少平台结算明细与广告费分摊依据，严禁宣称已对账或编造净利润。"
        )

    comparison_detail = {
        "profit_vs_ad_comparable": False,
        "profit_vs_ad_blockers": ["sales_report_has_no_profit_or_cogs", "settlements", "ad_fee_attribution"],
        "sales_vs_ad_comparable": sales_vs_ad_comparable,
        "sales_currencies": sales_currs,
        "ad_currencies": ad_currs,
        "same_single_currency": same_single_currency,
        "sales_period_status": sales_ps,
        "ad_period_status": ad_ps,
        "store_scope": period_info.get("store_name") or "all_stores",
    }

    pending = envelope(
        status="pending_verification",
        data=[],
        mode=mode,
        source="erp:sales_report+ad_report+exchange_rates",
        updated_at=updated_at,
        completeness="partial",
        is_mock=False,
        missing_fields=sorted(set(missing_fields)),
        reason_code=reason_code,
        message=msg,
        extra_meta={
            "scope": "aggregate_overview",
            "period": period_info,
            "period_status": overall_ps,
            "sources": {k: {"status": v.get("status"), "meta": v.get("meta"), "message": v.get("message")} for k, v in reads.items()},
        },
    )
    pending["data_mode"] = mode
    pending["scope"] = "aggregate_overview"
    pending["currency_requested"] = currency
    pending["period"] = period_info
    pending["period_status"] = overall_ps
    pending["period_filter_verified"] = bool(has_period and sales_verified and ad_verified)
    pending["is_all_time_overview"] = not has_period
    pending["comparable"] = False
    pending["comparison_detail"] = comparison_detail
    pending["recommendations_blocked"] = True
    pending["reconciled"] = False
    pending["is_mock"] = False
    pending["sales_report_summary"] = sales_summary
    pending["ad_report_summary"] = ad_summary
    pending["exchange_rates_summary"] = fx_summary
    pending["finance_records"] = {"exchange_rates_count": fx_summary["count"]}
    if historical_ref:
        pending["historical_reference"] = historical_ref
    if unverified_upstream:
        pending["unverified_upstream_summary"] = unverified_upstream
    return pending


def _has_bounded_profit_scope(filters: dict[str, Any], *, max_days: int = 31) -> bool:
    if not any(str(filters.get(key) or "").strip() for key in ("store_id", "sku_key", "order_id")):
        return False
    try:
        start = date.fromisoformat(str(filters.get("start_date") or "")[:10])
        end = date.fromisoformat(str(filters.get("end_date") or "")[:10])
    except ValueError:
        return False
    return start <= end and (end - start).days < max_days


def _profit_scope_missing_fields(filters: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    if not filters.get("start_date"):
        missing.append("start_date")
    if not filters.get("end_date"):
        missing.append("end_date")
    if not any(str(filters.get(key) or "").strip() for key in ("store_id", "sku_key", "order_id")):
        missing.append("store_id_or_sku_key_or_order_id")
    if not missing and not _has_bounded_profit_scope(filters):
        missing.append("date_range_max_31_days")
    return missing


def knowledge_search_api(body: dict[str, Any]) -> dict[str, Any]:
    query = str(body.get("query") or "").strip()
    if not query:
        return error_envelope(mode=str(body.get("mode") or "mock"), source="knowledge", message="query 不能为空", reason_code="missing_query")
    limit = int(body.get("limit") or 5)
    mode = str(body.get("mode") or "mock")
    return search_knowledge(query, limit, mode=mode, client=get_knowledge_client())


def knowledge_status_api(params: dict[str, Any]) -> dict[str, Any]:
    return knowledge_status(mode=str(params.get("mode") or "mock"), client=get_knowledge_client())


def _load_ad_fixture(dataset_flag: str) -> list[dict[str, Any]]:
    name = "missing" if dataset_flag == "missing" else "normal"
    path = _repo_root() / "tests" / "fixtures" / "advertising_operations" / f"{name}.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    normalized = []
    for row in rows:
        window = row.get("window")
        normalized.append({
            **row,
            "store_id": row.get("store"),
            "sku_key": row.get("sku"),
            "attribution_window_days": None if window is None else int(str(window).replace("天", "")),
            "orders": row.get("conversions"),
            "business_date": row.get("report_date"),
        })
    return normalized


def _inventory_hint(rows: list[dict[str, Any]]) -> dict[str, Any]:
    for row in rows:
        inventory = row.get("inventory")
        if isinstance(inventory, dict):
            return inventory
    return {"sellable_days": None, "replenishment_eta_days": None, "advertising_contribution_rate": "0.20", "owner": "advertising_owner"}


def _bundle_from_sources(orders: dict[str, Any], returns: dict[str, Any], messages: dict[str, Any], *, store_id: str, sku_key: str, is_mock: bool) -> CustomerServiceBundle:
    base = load_bundle()
    fulfillments = []
    for idx, line in enumerate(orders.get("data") or []):
        qty = line.get("qty")
        day = line.get("business_date") or "2026-12-01"
        fulfillments.append(FulfillmentEvent(
            event_id=str(line.get("record_id") or f"FUL-{idx+1}"),
            store_id=str(line.get("store_id") or store_id),
            sku_key=str(line.get("sku_key") or sku_key),
            fulfilled_date=date.fromisoformat(str(day)[:10]),
            fulfilled_units=None if qty is None else int(qty),
            product_style=None,
            size=None,
            batch_id=None,
            source=str(line.get("source") or "erp"),
            is_mock=is_mock,
        ))
    rma_events = []
    for idx, row in enumerate(returns.get("data") or []):
        day = row.get("event_date") or "2026-12-01"
        amount = row.get("refunded_amount")
        rma_events.append(RmaEvent(
            event_id=str(row.get("event_id") or f"RMA-{idx+1}"),
            store_id=str(row.get("store_id") or store_id),
            sku_key=str(row.get("sku_key") or sku_key),
            event_date=date.fromisoformat(str(day)[:10]),
            application_units=row.get("application_units"),
            returned_units=row.get("returned_units"),
            refunded_amount=None if amount in (None, "") else Decimal(str(amount)),
            currency=row.get("currency"),
            sellable_restocked_units=row.get("sellable_restocked_units"),
            reason_code=row.get("reason_code"),
            product_style=row.get("product_style"),
            size=row.get("size"),
            batch_id=row.get("batch_id"),
            order_id=row.get("order_id"),
            source=str(row.get("source") or "erp"),
            is_mock=is_mock,
        ))
    tickets = []
    for row in messages.get("data") or []:
        tickets.append({
            "ticket_id": row.get("ticket_id"),
            "store_id": row.get("store_id") or store_id,
            "sku_key": row.get("sku_key") or sku_key,
            "category": row.get("category") or "clothing",
            "received_at": row.get("received_at"),
            "order_id": row.get("order_id"),
            "order_state": "fulfilled",
            "policy_verified": False,
            "sale_region": row.get("sale_region") or "US",
            "buyer_message": row.get("buyer_message") or "",
            "issue_tags": row.get("issue_tags") or [],
            "compliance_pre_review": False,
            "source": row.get("source") or "import",
            "is_mock": False,
        })
    return CustomerServiceBundle(
        dataset_id="module-data-cs",
        as_of=base.as_of,
        fulfillments=tuple(fulfillments),
        rma_events=tuple(rma_events),
        tickets=tuple(tickets),
        knowledge=base.knowledge,
        settings=base.settings,
        source="module_data",
        is_mock=is_mock,
    )


def _profit_bundle(orders, returns, fx, ads, settlements, *, mode: str) -> DatasetBundle:
    order_lines: list[OrderLine] = []
    for idx, line in enumerate(orders.get("data") or []):
        occurred = line.get("occurred_at") or f"{line['business_date']}T00:00:00+08:00"
        if "T" not in str(occurred):
            occurred = f"{occurred}T00:00:00+08:00"
        parsed = datetime.fromisoformat(str(occurred).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        qty = int(line["qty"])
        currency = str(line["currency"])
        order_lines.append(OrderLine(
            record_id=str(line.get("record_id") or ""),
            order_id=str(line.get("order_id") or ""),
            store_id=str(line.get("store_id") or ""),
            sku_key=str(line.get("sku_key") or ""),
            warehouse_id=str(line.get("warehouse_id") or ""),
            business_date=date.fromisoformat(str(line["business_date"])[:10]),
            occurred_at=parsed,
            currency=currency,
            qty=qty,
            list_amount=_dec(line.get("list_amount")),
            discount_amount=_dec(line.get("discount_amount")),
            collected_amount=_dec(line.get("collected_amount")),
            cogs_amount=_dec(line.get("cogs_amount")),
            cogs_currency=line.get("cogs_currency"),
            platform_fee=_dec(line.get("platform_fee")),
            fulfillment_fee=_dec(line.get("fulfillment_fee")),
            ad_fee=_dec(line.get("ad_fee")),
            fee_rate_version=line.get("fee_rate_version"),
            list_amount_minor=None,
            discount_amount_minor=None,
            collected_amount_minor=None,
            cogs_amount_minor=None,
            source=str(line.get("source") or mode),
            is_mock=False,
        ))
    refunds: list[RefundRecord] = []
    for idx, row in enumerate(returns.get("data") or []):
        day = str(row["event_date"])[:10]
        refunds.append(RefundRecord(
            record_id=str(row.get("event_id") or ""),
            order_id=str(row.get("order_id") or ""),
            store_id=str(row.get("store_id") or ""),
            sku_key=str(row.get("sku_key") or ""),
            warehouse_id=str(row.get("warehouse_id") or ""),
            business_date=date.fromisoformat(day),
            occurred_at=datetime.fromisoformat(f"{day}T00:00:00+08:00"),
            currency=str(row["currency"]),
            refund_amount=_dec(row.get("refunded_amount")),
            refund_amount_minor=None,
            qty=int(row["returned_units"]),
            disposition=RefundDisposition.UNKNOWN,
            inspection_evidence=None,
            inventory_disposition_evidence=None,
            source=str(row.get("source") or mode),
            is_mock=False,
        ))
    quotes: list[FxQuote] = []
    for idx, row in enumerate(fx.get("data") or []):
        quotes.append(FxQuote(
            record_id=str(row.get("record_id") or f"FX-{idx+1}"),
            order_id=row.get("order_id"),
            from_currency=row.get("from_currency"),
            to_currency=row.get("to_currency"),
            fx_rate=_dec(row.get("fx_rate")),
            fx_direction=row.get("fx_direction"),
            fx_source=row.get("fx_source"),
            fx_date=None if not row.get("fx_date") else date.fromisoformat(str(row["fx_date"])[:10]),
            source=str(row.get("source") or mode),
            is_mock=False,
        ))
    expected: list[SettlementRecord] = []
    actual: list[SettlementRecord] = []
    for idx, row in enumerate(settlements.get("data") or []):
        rec = SettlementRecord(
            record_id=str(row.get("record_id") or ""),
            order_id=row.get("order_id"),
            store_id=str(row.get("store_id") or ""),
            sku_key=row.get("sku_key"),
            transaction_type=row.get("transaction_type"),
            currency=row.get("currency"),
            settlement_period=row.get("settlement_period"),
            amount=_dec(row.get("amount")),
            amount_minor=None,
            fee_rate_version=row.get("fee_rate_version"),
            business_date=None if not row.get("business_date") else date.fromisoformat(str(row["business_date"])[:10]),
            occurred_at=None,
            source=str(row.get("source") or mode),
            is_mock=False,
            side=str(row.get("side") or ""),
        )
        if rec.side == "expected":
            expected.append(rec)
        elif rec.side == "actual":
            actual.append(rec)
        else:
            raise ValueError("结算记录缺少有效 side，不能推断为 expected 或 actual")
    if not order_lines:
        raise ValueError("利润 bundle 缺少订单行，不能构造合成统计期间")
    dates = [line.business_date for line in order_lines]
    return DatasetBundle(
        dataset_id=f"{mode}-bundle",
        is_mock=False,
        source=f"{mode}:module_data",
        as_of=max(dates),
        default_period=Period(start=min(dates), end=max(dates)),
        orders=order_lines,
        refunds=refunds,
        fx_quotes=quotes,
        expected_settlements=expected,
        actual_settlements=actual,
    )


def _dec(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    return Decimal(str(value))


def _ad_spend_summary(ads: dict[str, Any]) -> dict[str, Any]:
    totals: dict[str | None, Decimal] = {}
    counts: dict[str | None, int] = {}
    missing_spend_records = 0
    for row in ads.get("data") or []:
        if not isinstance(row, dict):
            continue
        spend = _dec(row.get("spend"))
        if spend is None:
            missing_spend_records += 1
            continue
        raw_currency = row.get("currency")
        currency = str(raw_currency).strip() if raw_currency not in (None, "") else None
        totals[currency] = totals.get(currency, Decimal("0")) + spend
        counts[currency] = counts.get(currency, 0) + 1
    return {
        "label": "广告费为汇总未分摊，不计入订单级利润",
        "allocation_status": "unallocated_summary",
        "totals": [
            {"currency": currency, "spend": format(amount, "f"), "records": counts[currency]}
            for currency, amount in sorted(totals.items(), key=lambda item: (item[0] is not None, item[0] or ""))
        ],
        "missing_spend_records": missing_spend_records,
    }
