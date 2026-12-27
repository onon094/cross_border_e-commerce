"""04-B-8 AGY 后端专项回归：期间过滤核验、可比性判定、店仓收窄与分页保护、补货桥接完整/缺项闭环。"""

from __future__ import annotations

import json
import ssl
import urllib.parse
import urllib.request
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from ecommerce_agent_platform.context.agent_orchestrator.tools import (
    AgentToolDispatcher,
    tool_definitions,
)
from ecommerce_agent_platform.infrastructure.erp import readonly_client as rc
from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient
from ecommerce_agent_platform.infrastructure.erp.replenishment_bridge import (
    run_single_sku_replenishment_from_data_service,
)
from ecommerce_agent_platform.interface.web import module_data
from ecommerce_agent_platform.interface.web.adapters.envelope import envelope, error_envelope
from ecommerce_agent_platform.interface.web.adapters.gateway import _erp_params
from ecommerce_agent_platform.interface.web.services import SupplyChainRuntime


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class _PeriodGatewaySpy:
    def __init__(self, responses: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.responses = responses or {}
        self.handlers: dict[str, Any] = {}

    def read(self, dataset: str, filters: dict[str, Any], mode: str) -> dict[str, Any]:
        flt = dict(filters or {})
        self.calls.append((dataset, flt, mode))
        if dataset in self.handlers:
            return self.handlers[dataset](flt, mode)
        key = (dataset, "filtered" if flt else "unfiltered")
        if key in self.responses:
            return self.responses[key]
        if (dataset, "*") in self.responses:
            return self.responses[(dataset, "*")]
        raise AssertionError(f"未预期的数据集调用：{dataset} filters={flt}")


def _report_env(
    dataset: str,
    *,
    source_count: int,
    metrics: list[list[str]],
    rows: list[list[Any]],
    headers: list[str] | None = None,
    status: str = "pending_verification",
) -> dict[str, Any]:
    return envelope(
        status=status,
        data=[{
            "source_count": source_count,
            "metrics": metrics,
            "summary": {
                "headers": headers or ["期间", "记录数", "金额（USD）", "店铺"],
                "rows": rows,
            },
        }],
        mode="erp",
        source=f"erp:/api/v1/{dataset.replace('_', '-')}",
        updated_at="2026-12-27T08:00:00+00:00",
        completeness="complete",
        is_mock=False,
    )


def test_readonly_client_and_gateway_report_and_inventory_filter_mapping() -> None:
    sales_spec = rc.ERP_READ_ENDPOINTS["sales_report"]
    ad_spec = rc.ERP_READ_ENDPOINTS["ad_report"]
    # 既有 04-B-7 契约保留：start_date/store_id/limit/offset 仍不透传
    assert rc._translate_filters_to_erp_params(sales_spec, {"store_id": "S01", "start_date": "2026-12-01", "limit": 50}) == {}
    assert _erp_params({"store_id": "S01", "limit": 20, "offset": 5}, dataset="ad_report") == {}
    # 新增 04-B-8 契约：date_from/date_to/store_name 正确透传
    assert rc._translate_filters_to_erp_params(
        ad_spec, {"date_from": "2026-11-12", "date_to": "2026-11-18", "store_name": "MIMI Apparel US"}
    ) == {"date_from": "2026-11-12", "date_to": "2026-11-18", "store_name": "MIMI Apparel US"}
    assert _erp_params(
        {"date_from": "2026-11-12", "date_to": "2026-11-18", "store_name": "MIMI Apparel US"},
        dataset="sales_report",
    ) == {"date_from": "2026-11-12", "date_to": "2026-11-18", "store_name": "MIMI Apparel US"}

    # 实测修正：inventory 店名走 store_name、数字仓库 ID 走 wid；数字 store_id 与非数字仓库名保留原映射
    inv_spec = rc.ERP_READ_ENDPOINTS["inventory"]
    assert rc._translate_filters_to_erp_params(inv_spec, {"store_id": "MIMI Apparel US", "warehouse_id": "322"}) == {
        "store_name": "MIMI Apparel US", "wid": "322",
    }
    assert rc._translate_filters_to_erp_params(inv_spec, {"store_id": "001", "warehouse_id": "WH-01"}) == {
        "store_id": "001", "warehouse_name": "WH-01",
    }


def test_advertising_empty_window_separates_history_and_does_not_claim_zero(monkeypatch) -> None:
    spy = _PeriodGatewaySpy({
        ("ad_traffic", "filtered"): envelope(
            status="pending_verification", data=[], mode="erp", source="erp:/api/v1/ad-traffic",
            completeness="complete", is_mock=False,
        ),
        ("ad_report", "filtered"): _report_env(
            "ad_report",
            source_count=0,
            metrics=[["广告花费", "$0.00", "USD，当前筛选"], ["广告销售额", "$0.00", "USD，归因销售"]],
            rows=[],
        ),
        ("ad_report", "unfiltered"): _report_env(
            "ad_report",
            source_count=22333,
            metrics=[["广告花费", "$5,531,217.81", "USD，当前筛选"]],
            rows=[["2026-11-18", 157, "108,817.72", "MIMI Apparel US"], ["2021-09-17", 360, "166,851.09", "MIMI Apparel US"]],
        ),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)

    res = module_data.advertising_operations({"mode": "erp", "window": "7", "currency": "USD"})

    assert res["status"] == "pending_verification"
    assert res["reason_code"] == "ad_window_empty"
    assert res["period_status"] == "empty_window"
    assert res["period_filter_verified"] is True
    assert res["recommendations_blocked"] is True
    assert res["inventory_budget"] is None
    assert "不代表广告花费为 0" in res["message"]
    assert res["historical_reference"]["is_period_result"] is False
    assert res["historical_reference"]["source_count"] == 22333
    assert res["historical_reference"]["date_span"]["earliest"] == "2021-09-17"
    assert res["ad_report_summary"]["source_count"] == 0
    # 确认 ad_report 实际收到了 date_from / date_to
    ad_filtered_call = next(flt for ds, flt, _ in spy.calls if ds == "ad_report" and flt)
    assert "date_from" in ad_filtered_call and "date_to" in ad_filtered_call


def test_advertising_explicit_period_and_upstream_ignored_filter(monkeypatch) -> None:
    # 1. 上游正确执行筛选
    ok_spy = _PeriodGatewaySpy({
        ("ad_traffic", "*"): envelope(
            status="pending_verification", data=[], mode="erp", source="erp:/api/v1/ad-traffic",
            completeness="complete", is_mock=False,
        ),
        ("ad_report", "filtered"): _report_env(
            "ad_report",
            source_count=77,
            metrics=[["广告花费", "$12,620.88", "USD，当前筛选"], ["广告销售额", "$55,377.54", "USD，归因销售"]],
            rows=[["2026-11-18", 77, "55,377.54", "MIMI Apparel US"]],
        ),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: ok_spy)
    ok_res = module_data.advertising_operations({
        "mode": "erp", "start_date": "2026-11-12", "end_date": "2026-11-18", "store_id": "MIMI Apparel US",
    })
    assert ok_res["period_status"] == "has_data"
    assert ok_res["period_filter_verified"] is True
    assert ok_res["ad_report_summary"]["source_count"] == 77
    assert ok_res["period"]["origin"] == "explicit"

    # 2. 上游忽略筛选返回超期记录：不得冒充期间结果
    bad_spy = _PeriodGatewaySpy({
        ("ad_traffic", "*"): envelope(
            status="pending_verification", data=[], mode="erp", source="erp:/api/v1/ad-traffic",
            completeness="complete", is_mock=False,
        ),
        ("ad_report", "filtered"): _report_env(
            "ad_report",
            source_count=22333,
            metrics=[["广告花费", "$5,531,217.81", "USD，当前筛选"]],
            rows=[["2021-09-17", 360, "166,851.09", "MIMI Apparel US"]],
        ),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: bad_spy)
    bad_res = module_data.advertising_operations({
        "mode": "erp", "start_date": "2026-11-12", "end_date": "2026-11-18", "store_id": "MIMI Apparel US",
    })
    assert bad_res["status"] == "pending_verification"
    assert bad_res["reason_code"] == "upstream_ignored_filter"
    assert bad_res["period_filter_verified"] is False
    assert bad_res["ad_report_summary"] is None
    assert bad_res["unverified_upstream_summary"]["is_period_result"] is False
    assert bad_res["recommendations_blocked"] is True


def test_advertising_ambiguous_period_and_http_errors(monkeypatch) -> None:
    spy = _PeriodGatewaySpy()
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)
    amb = module_data.advertising_operations({"mode": "erp", "start_date": "2026-11-12"})
    assert amb["status"] == "pending_verification"
    assert amb["reason_code"] == "period_scope_ambiguous"
    assert spy.calls == []

    for http_code in (400, 503):
        err_spy = _PeriodGatewaySpy({
            ("ad_traffic", "*"): error_envelope(
                mode="erp", source="erp:/api/v1/ad-traffic",
                message=f"ERP 只读请求失败：HTTP {http_code}", reason_code="erp_response_error",
            ),
        })
        monkeypatch.setattr(module_data, "get_gateway", lambda: err_spy)
        err_res = module_data.advertising_operations({"mode": "erp", "window": "7"})
        assert err_res["status"] == "error"
        assert err_res["recommendations_blocked"] is True
        assert str(http_code) in err_res["message"]


def test_profit_overview_comparability_same_currency_vs_mixed_and_ignored_filter(monkeypatch) -> None:
    # 1. 同期同店同币种（USD）：仅顶层销售 vs 广告可并列观察，净利润 vs 广告仍不可比（缺成本/结算）
    same_spy = _PeriodGatewaySpy({
        ("sales_report", "filtered"): _report_env(
            "sales_report",
            source_count=19,
            metrics=[["净销售额", "USD 6,184.54", "扣除退款"]],
            rows=[["2026-11-18 · USD", 3, "99.97", "MIMI Apparel US"]],
            status="ok",
        ),
        ("ad_report", "filtered"): _report_env(
            "ad_report",
            source_count=77,
            metrics=[["广告花费", "$12,620.88", "USD，当前筛选"]],
            rows=[["2026-11-18", 77, "55,377.54", "MIMI Apparel US"]],
        ),
        ("exchange_rates", "unfiltered"): envelope(
            status="pending_verification", data=[], mode="erp", source="erp:/api/v1/exchange-rates",
            completeness="complete", is_mock=False,
        ),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: same_spy)
    same_res = module_data.profit_from_mode({
        "mode": "erp", "view": "overview", "store_id": "MIMI Apparel US",
        "start_date": "2026-11-12", "end_date": "2026-11-18",
    }, lambda _p: {})
    assert same_res["comparable"] is False
    assert same_res["reconciled"] is False
    assert same_res["comparison_detail"]["profit_vs_ad_comparable"] is False
    assert same_res["comparison_detail"]["sales_vs_ad_comparable"] is True
    assert same_res["comparison_detail"]["sales_currencies"] == ["USD"]
    assert same_res["comparison_detail"]["ad_currencies"] == ["USD"]

    # 2. 跨币种混币（CNY+USD vs USD）：禁止宣称可比较
    mixed_spy = _PeriodGatewaySpy({
        ("sales_report", "filtered"): _report_env(
            "sales_report",
            source_count=170,
            metrics=[["净销售额", "CNY 9,257,944.00 / USD 37,240.91", "分币种"]],
            rows=[["2026-11-18 · CNY", 4, "9,210,000.00", "大中华区一店"], ["2026-11-18 · USD", 3, "99.97", "MIMI Apparel US"]],
            status="ok",
        ),
        ("ad_report", "filtered"): _report_env(
            "ad_report",
            source_count=192,
            metrics=[["广告花费", "$27,796.78", "USD，当前筛选"]],
            rows=[["2026-11-18", 157, "108,817.72", "MIMI Apparel US"]],
        ),
        ("exchange_rates", "unfiltered"): envelope(
            status="pending_verification", data=[], mode="erp", source="erp:/api/v1/exchange-rates",
            completeness="complete", is_mock=False,
        ),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: mixed_spy)
    mixed_res = module_data.profit_from_mode({
        "mode": "erp", "view": "overview", "start_date": "2026-11-12", "end_date": "2026-11-18",
    }, lambda _p: {})
    assert mixed_res["comparison_detail"]["sales_vs_ad_comparable"] is False
    assert mixed_res["comparison_detail"]["same_single_currency"] is False
    assert mixed_res["comparison_detail"]["sales_currencies"] == ["CNY", "USD"]

    # 3. 无 window / 无起止日期的旧调用显式标注 is_all_time_overview=True
    unfiltered_spy = _PeriodGatewaySpy({
        ("sales_report", "unfiltered"): _report_env("sales_report", source_count=10, metrics=[["净销售额", "USD 10.00", ""]], rows=[], status="ok"),
        ("ad_report", "unfiltered"): _report_env("ad_report", source_count=5, metrics=[["广告花费", "$2.00", "USD"]], rows=[]),
        ("exchange_rates", "unfiltered"): envelope(status="pending_verification", data=[], mode="erp", source="erp:/api/v1/exchange-rates", completeness="complete", is_mock=False),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: unfiltered_spy)
    old_res = module_data.profit_from_mode({"mode": "erp", "currency": "USD"}, lambda _p: {})
    assert old_res["is_all_time_overview"] is True
    assert old_res["period_status"] == "all_time_unfiltered"
    assert old_res["comparable"] is False


def test_supply_catalog_narrowing_and_duplicate_page_detection(monkeypatch) -> None:
    # 1. fetch_paginated 重复页检测停止拉取并标 partial
    def dup_sender(req: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext) -> tuple[int, bytes]:
        return 200, _json_bytes({
            "items": [{"sku": "SKU-DUP", "wid": 1, "warehouse_name": "W1", "store_id": 1, "store_name": "S1", "quantity": 5, "available": 5}],
            "total": 500,
        })

    client = ErpReadOnlyClient(base_url="https://erp.example.invalid/lingxing-erp", access_token="tok", http_sender=dup_sender)
    page_res = client.fetch_paginated("inventory", limit=1, max_pages=5, max_records=10)
    assert page_res.completeness == "partial"
    assert "重复分页" in (page_res.message or "")

    # 2. SUPPLY.replenishment_candidates 按店铺收窄时透传筛选并可完整返回；全量不完整时给样本店仓与 next_step
    class _InvGw:
        def __init__(self) -> None:
            self.seen: list[dict[str, Any]] = []

        def read(self, dataset: str, filters: dict[str, Any], mode: str) -> dict[str, Any]:
            assert dataset == "inventory"
            self.seen.append(dict(filters))
            if filters.get("store_id") == "MIMI Apparel US":
                return envelope(
                    status="ok",
                    data=[{"sku_key": "YF-1", "store_id": "1", "store_name": "MIMI Apparel US", "warehouse_id": "美国FBA平台仓", "warehouse_name": "美国FBA平台仓", "quantity": 10, "available": 8, "store_match_status": "matched"}],
                    mode="erp", source="erp:/api/v1/inventory", completeness="complete", is_mock=False,
                    extra_meta={"total": 1, "returned_count": 1, "pages_fetched": 1},
                )
            return envelope(
                status="pending_verification",
                data=[{"sku_key": "MY-DEMO", "store_id": None, "store_name": "MIMI Apparel US", "warehouse_id": "322", "warehouse_name": "我的专属演示仓", "quantity": 0, "available": 0, "store_match_status": "pending_store_match"}],
                mode="erp", source="erp:/api/v1/inventory", completeness="partial", is_mock=False,
                extra_meta={"total": 1382, "returned_count": 100, "pages_fetched": 1},
            )

    gw = _InvGw()
    monkeypatch.setattr("ecommerce_agent_platform.interface.web.adapters.gateway.get_gateway", lambda: gw)
    rt = SupplyChainRuntime()
    narrowed = rt.replenishment_candidates({"mode": "erp", "store_id": "MIMI Apparel US"})
    assert narrowed["status"] == "pending_verification"
    assert len(narrowed["candidates"]) == 1
    assert gw.seen[0]["store_id"] == "MIMI Apparel US"

    incomplete = rt.replenishment_candidates({"mode": "erp"})
    assert incomplete["status"] == "error"
    assert incomplete["reason_code"] == "catalog_incomplete"
    assert incomplete["catalog_empty"] is False
    assert incomplete["max_pages_cap"] == 10
    assert incomplete["fetched_range"]["complete"] is False
    assert "MIMI Apparel US" in incomplete["observed_stores"]
    assert "我的专属演示仓" in incomplete["observed_warehouses"]
    assert "store_id" in incomplete["next_step"]


def test_replenishment_bridge_complete_offline_fixture_calculates_and_missing_stops() -> None:
    class _FakeDataService:
        def __init__(self, payloads: dict[tuple[str, str | None], dict[str, Any]]) -> None:
            self.payloads = payloads

        def read(self, dataset: str, filters: dict[str, Any], *, mode: str, use_cache: bool = False) -> dict[str, Any]:
            scope = filters.get("inventory_scope")
            return self.payloads[(dataset, scope)]

    def _ok(ds: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        return envelope(status="ok", data=rows, mode="erp", source=f"erp:{ds}", completeness="complete", is_mock=False)

    # 1. 完整授权 CNY 离线样例 -> 真实走通 calculate_replenishment
    complete_days = [
        {
            "order_sn": f"ORD-{i}",
            "order_time": f"2026-11-{i:02d}T10:00:00+08:00",
            "status_text": "completed",
            "listed_on": "2026-10-01",
            "is_campaign_peak": False,
            "is_stockout": False,
            "item_list": [{"sku": "COMPLETE-SKU-1", "quantity": 10, "cancelled_qty": 0}],
        }
        for i in range(1, 31)
    ]
    svc_ok = _FakeDataService({
        ("products", None): _ok("products", [{
            "sku": "COMPLETE-SKU-1",
            "product_name": "离线完整测试款",
            "procurement_lead_days": 14,
            "moq": 50,
            "default_carton_qty": 20,
            "cost": "25.00",
            "currency": "CNY",
            "listed_on": "2026-10-01",
        }]),
        ("inventory", "local"): _ok("inventory", [{"sku": "COMPLETE-SKU-1", "store_id": "S-01", "warehouse_id": "WH-01", "quantity": 20, "available": 20}]),
        ("inventory", "fba"): _ok("inventory", [{"sku": "COMPLETE-SKU-1", "store_id": "S-01", "warehouse_id": "WH-01", "quantity": 30, "available": 30}]),
        ("stock_balances", None): _ok("stock_balances", [{"sku": "COMPLETE-SKU-1", "warehouse_name": "WH-01", "defective": 0, "unavailable_other": 0}]),
        ("shipments", None): _ok("shipments", []),
        ("sales_orders", None): _ok("sales_orders", complete_days),
        ("supplier_quotes", None): _ok("supplier_quotes", [{
            "sku": "COMPLETE-SKU-1", "enabled": True, "supplier_code": "SUP-1", "version": 1,
            "currency": "CNY", "unit_price": "25.00", "minimum_quantity": 50, "lead_days": 14,
        }]),
    })
    res_ok = run_single_sku_replenishment_from_data_service(
        svc_ok, sku_key="COMPLETE-SKU-1", store_id="S-01", warehouse_id="WH-01",
        as_of=date(2026, 11, 30), start_date="2026-11-01", end_date="2026-11-30",
        safety_days=7, budget_cny=Decimal("10000"), mode="erp",
    )
    assert res_ok["calculation"] is not None
    assert res_ok["missing_fields"] == []
    assert res_ok["status"] == "ok"
    assert res_ok["calculation"].suggested_qty == 160

    # 2. 缺币种 / 缺箱规 / 缺销量清洗标记 -> pending_verification，不伪造默认值
    svc_miss = _FakeDataService({
        ("products", None): _ok("products", [{"sku": "DEMO-MISS", "procurement_lead_days": 14, "moq": 50, "default_carton_qty": 0, "cost": "25.00"}]),
        ("inventory", "local"): _ok("inventory", [{"sku": "DEMO-MISS", "store_id": "S-01", "warehouse_id": "WH-01", "quantity": 0, "available": 0}]),
        ("inventory", "fba"): _ok("inventory", []),
        ("stock_balances", None): _ok("stock_balances", []),
        ("shipments", None): _ok("shipments", []),
        ("sales_orders", None): _ok("sales_orders", []),
        ("supplier_quotes", None): _ok("supplier_quotes", []),
    })
    res_miss = run_single_sku_replenishment_from_data_service(
        svc_miss, sku_key="DEMO-MISS", store_id="S-01", warehouse_id="WH-01",
        as_of=date(2026, 12, 1), start_date="2026-11-01", end_date="2026-11-30",
        safety_days=7, budget_cny=Decimal("10000"), mode="erp",
    )
    assert res_miss["status"] == "pending_verification"
    assert res_miss["calculation"] is None
    assert res_miss["missing_fields"]


def test_tool_definitions_forbid_profit_on_single_ad_question() -> None:
    erp_defs = {t["function"]["name"]: t["function"] for t in tool_definitions(mode="erp", external_modes=True)}
    assert "不要额外调用 agent_profit_reconciliation" in erp_defs["agent_advertising_operations"]["description"]
    assert "仅单问广告费用时不要调用本工具" in erp_defs["agent_profit_reconciliation"]["description"]
    assert "window" in erp_defs["agent_profit_reconciliation"]["parameters"]["properties"]
    assert "view" in erp_defs["agent_profit_reconciliation"]["parameters"]["properties"]
    # dispatcher 默认存在且可导入
    assert AgentToolDispatcher() is not None


def test_advertising_partial_pagination_blocks_recommendations_and_caps_rows(monkeypatch) -> None:
    traffic_rows = [
        {
            "ad_id": f"AD-{i}",
            "store_id": "MIMI Apparel US",
            "currency": "USD",
            "attribution_window_days": 7,
            "impressions": 100,
            "clicks": 10,
            "orders": 1,
            "spend": "10.00",
            "revenue": "50.00",
            "window_matured": True,
        }
        for i in range(25)
    ]
    spy = _PeriodGatewaySpy({
        ("ad_traffic", "*"): envelope(
            status="pending_verification",
            data=traffic_rows,
            mode="erp",
            source="erp:/api/v1/ad-traffic",
            completeness="partial",
            is_mock=False,
            reason_code="partial_pagination",
            message="仅拉取 500/790 条记录",
            extra_meta={"total": 790, "returned_count": 500, "pages_fetched": 5},
        ),
        ("ad_report", "filtered"): _report_env(
            "ad_report",
            source_count=360,
            metrics=[["广告花费", "$101,081.93", "USD，当前筛选"]],
            rows=[["2021-10-01", 180, "301,816.46", "MIMI Apparel US"]],
        ),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)

    res = module_data.advertising_operations({
        "mode": "erp",
        "start_date": "2021-09-17",
        "end_date": "2021-10-01",
        "store_id": "MIMI Apparel US",
    })
    assert res["status"] == "pending_verification"
    assert res["recommendations_blocked"] is True
    assert res["inventory_budget"] is None
    assert res["experiment"] is None
    assert len(res["rows"]) == 20
    assert res["rows_total"] == 25
    assert res["rows_truncated"] is True


def test_scoped_replenishment_candidates_emits_stock_summary(monkeypatch) -> None:
    class _ScopedGw:
        def read(self, dataset: str, filters: dict[str, Any], mode: str) -> dict[str, Any]:
            assert dataset == "inventory"
            return envelope(
                status="ok",
                data=[
                    {"sku_key": "SKU-ZERO", "store_id": "10", "store_name": "A03", "warehouse_id": "315", "warehouse_name": "W315", "quantity": 0, "available": 0, "store_match_status": "matched"},
                    {"sku_key": "SKU-OK", "store_id": "10", "store_name": "A03", "warehouse_id": "315", "warehouse_name": "W315", "quantity": 14, "available": 14, "store_match_status": "matched"},
                    {"sku_key": "SKU-UNBOUND", "store_id": None, "store_name": None, "warehouse_id": "315", "warehouse_name": "W315", "quantity": 0, "available": 0, "store_match_status": "pending_store_match"},
                ],
                mode="erp",
                source="erp:/api/v1/inventory",
                completeness="complete",
                is_mock=False,
                extra_meta={"total": 3, "returned_count": 3, "pages_fetched": 1},
            )

    monkeypatch.setattr("ecommerce_agent_platform.interface.web.adapters.gateway.get_gateway", lambda: _ScopedGw())
    rt = SupplyChainRuntime()
    res = rt.replenishment_candidates({"mode": "erp", "store_id": "A03"})
    assert res["stock_summary"] == {
        "total_rows": 3,
        "matched_rows": 2,
        "pending_store_match_rows": 1,
        "unique_sku_count": 3,
        "zero_available_rows": 2,
        "zero_available_skus": ["SKU-ZERO", "SKU-UNBOUND"],
    }


def test_list_snapshots_routes_to_candidates_in_erp_mode(monkeypatch) -> None:
    called: list[tuple[str, dict[str, Any]]] = []

    def _fake_candidates(params: dict[str, Any]) -> dict[str, Any]:
        called.append(("candidates", dict(params)))
        return envelope(status="pending_verification", data=[], mode="erp", source="erp:inventory", completeness="complete", is_mock=False)

    monkeypatch.setattr(
        "ecommerce_agent_platform.interface.web.services.SUPPLY.replenishment_candidates",
        _fake_candidates,
    )
    out = AgentToolDispatcher()._supply_chain_external(
        {"operation": "list_snapshots", "warehouse_id": "322"},
        "erp",
    )
    assert out.status == "pending_verification"
    assert called == [("candidates", {"mode": "erp", "store_id": None, "warehouse_id": "322", "sku_key": None})]


def test_advertising_compacts_large_keyword_dimensions_in_erp_mode(monkeypatch) -> None:
    traffic_rows = [
        {
            "ad_id": f"AD-{i}",
            "keyword": f"kw-{i}",
            "store_id": "MIMI Apparel US",
            "currency": "USD",
            "attribution_window_days": 7,
            "impressions": 100,
            "clicks": 10,
            "orders": 1,
            "spend": "10.00",
            "revenue": "50.00",
            "window_matured": True,
        }
        for i in range(25)
    ]
    spy = _PeriodGatewaySpy({
        ("ad_traffic", "*"): envelope(
            status="pending_verification", data=traffic_rows, mode="erp", source="erp:/api/v1/ad-traffic",
            completeness="partial", is_mock=False, reason_code="partial_pagination",
            extra_meta={"total": 50, "returned_count": 25, "pages_fetched": 1},
        ),
        ("ad_report", "filtered"): _report_env(
            "ad_report", source_count=25, metrics=[["广告花费", "$250.00", "USD"]],
            rows=[["2021-10-01", 25, "1,250.00", "MIMI Apparel US"]],
        ),
    })
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)
    res = module_data.advertising_operations({
        "mode": "erp", "start_date": "2021-09-17", "end_date": "2021-10-01", "store_id": "MIMI Apparel US",
    })
    assert res["diagnosis"]["dimensions_truncated"] is True
    assert res["diagnosis"]["dimensions_total_counts"]["keyword"] == 25
    assert len(res["diagnosis"]["dimensions"]["keyword"]) == 15


def test_orchestrator_blocks_when_model_omits_explicit_store_filter() -> None:
    from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import (
        AgentOrchestrator,
        _extract_explicit_stores,
    )

    assert _extract_explicit_stores("对比 2021-09-17 到 2021-10-01 MIMI Apparel US 的销售、利润和广告费用") == ("MIMI Apparel US",)
    assert _extract_explicit_stores("查一下 A03补货验收店-A03QA-261115 店铺有哪些商品") == ("A03补货验收店-A03QA-261115",)
    assert _extract_explicit_stores("对比 2026-11-12 到 2026-11-18 全店铺的销售、利润和广告费用") == ()
    assert _extract_explicit_stores("查询 MY-DEMO-R001-BL-S 的库存") == ()
    assert _extract_explicit_stores("对比近期利润与广告费用") == ()
    assert _extract_explicit_stores("最近有哪些商品需要补货？") == ()

    class _ForgetStoreModel:
        def __init__(self, calls: list[dict[str, Any]]) -> None:
            self._calls = calls
            self.step = 0

        def complete(self, messages, tools=None, tool_choice="auto"):
            self.step += 1
            if self.step == 1:
                return {"role": "assistant", "content": None, "tool_calls": self._calls}
            return {"role": "assistant", "content": "ok"}

    class _NeverDispatch:
        def __init__(self) -> None:
            self.called = False

        def dispatch(self, *args, **kwargs):
            self.called = True
            raise AssertionError("遗漏明确店铺筛选时严禁执行 ERP 工具调用")

    # 1. q7 复现：两个工具均遗漏 store_id -> 阻断并追问，零 ERP 调用
    disp1 = _NeverDispatch()
    orch1 = AgentOrchestrator(
        client=_ForgetStoreModel([
            {"id": "c1", "type": "function", "function": {"name": "agent_profit_reconciliation", "arguments": '{"period_start":"2021-09-17","period_end":"2021-10-01"}'}},
            {"id": "c2", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
        ]),
        dispatcher=disp1,
        external_modes=True,
    )
    resp1 = orch1.handle_turn("对比 2021-09-17 到 2021-10-01 MIMI Apparel US 的销售、利润和广告费用", mode="erp")
    assert disp1.called is False
    assert resp1.status == "clarification_needed"
    assert resp1.error_code == "explicit_store_filter_omitted"
    assert "store_id" in resp1.missing_fields
    assert "MIMI Apparel US" in resp1.text
    assert len(resp1.tool_calls) == 2
    assert all(t.status == "missing_store_filter" for t in resp1.tool_calls)

    # 2. 一个带店铺、另一个遗漏 -> 同样阻断
    disp2 = _NeverDispatch()
    orch2 = AgentOrchestrator(
        client=_ForgetStoreModel([
            {"id": "c1", "type": "function", "function": {"name": "agent_profit_reconciliation", "arguments": '{"store_id":"MIMI Apparel US","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
            {"id": "c2", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
        ]),
        dispatcher=disp2,
        external_modes=True,
    )
    resp2 = orch2.handle_turn("对比 2021-09-17 到 2021-10-01 MIMI Apparel US 的销售、利润和广告费用", mode="erp")
    assert disp2.called is False
    assert resp2.error_code == "explicit_store_filter_omitted"
    assert len(resp2.tool_calls) == 1
    assert resp2.tool_calls[0].tool_name == "agent_advertising_operations"

    # 3. 传入了不一致的店铺 -> 同样阻断
    disp3 = _NeverDispatch()
    orch3 = AgentOrchestrator(
        client=_ForgetStoreModel([
            {"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"Other Store US","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
        ]),
        dispatcher=disp3,
        external_modes=True,
    )
    resp3 = orch3.handle_turn("查询 2021-09-17 到 2021-10-01 MIMI Apparel US 的广告费用", mode="erp")
    assert disp3.called is False
    assert resp3.error_code == "explicit_store_filter_omitted"

    # 4. 正确携带店铺 -> 正常放行
    class _PassDispatch:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def dispatch(self, name, args, **kwargs):
            from ecommerce_agent_platform.context.agent_orchestrator.tools import ToolOutcome
            self.calls.append((name, dict(args)))
            return ToolOutcome("pending_verification", {"status": "pending_verification"}, (), "not_requested")

    disp4 = _PassDispatch()
    orch4 = AgentOrchestrator(
        client=_ForgetStoreModel([
            {"id": "c1", "type": "function", "function": {"name": "agent_profit_reconciliation", "arguments": '{"store_id":"MIMI Apparel US","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
            {"id": "c2", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"MIMI Apparel US","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
        ]),
        dispatcher=disp4,
        external_modes=True,
    )
    resp4 = orch4.handle_turn("对比 2021-09-17 到 2021-10-01 MIMI Apparel US 的销售、利润和广告费用", mode="erp")
    assert resp4.error_code is None
    assert len(disp4.calls) == 2

    # 5. 用户明确说「全店铺」-> 不拦截
    disp5 = _PassDispatch()
    orch5 = AgentOrchestrator(
        client=_ForgetStoreModel([
            {"id": "c1", "type": "function", "function": {"name": "agent_profit_reconciliation", "arguments": '{"period_start":"2026-11-12","period_end":"2026-11-18"}'}},
        ]),
        dispatcher=disp5,
        external_modes=True,
    )
    resp5 = orch5.handle_turn("对比 2026-11-12 到 2026-11-18 全店铺的销售、利润和广告费用", mode="erp")
    assert resp5.error_code is None
    assert len(disp5.calls) == 1

    # 6. 同轮兄弟工具带了具体店铺而另一个遗漏（即使提问未匹配正则）-> 同样阻断
    disp6 = _NeverDispatch()
    orch6 = AgentOrchestrator(
        client=_ForgetStoreModel([
            {"id": "c1", "type": "function", "function": {"name": "agent_profit_reconciliation", "arguments": '{"store_id":"store-x","period_start":"2026-11-12","period_end":"2026-11-18"}'}},
            {"id": "c2", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","period_start":"2026-11-12","period_end":"2026-11-18"}'}},
        ]),
        dispatcher=disp6,
        external_modes=True,
    )
    resp6 = orch6.handle_turn("帮我对比一下销售和广告", mode="erp")
    assert disp6.called is False
    assert resp6.error_code == "explicit_store_filter_omitted"


def test_orchestrator_negated_all_stores_and_truncated_prefix_blocked() -> None:
    from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import (
        AgentOrchestrator,
        _extract_explicit_stores,
    )

    assert _extract_explicit_stores("只查 MIMI Apparel US 的广告费，不要全店铺") == ("MIMI Apparel US",)
    assert _extract_explicit_stores("查询店铺：MIMI Apparel US 的广告费") == ("MIMI Apparel US",)
    assert _extract_explicit_stores("查询店铺：MIMI Apparel US的广告费") == ("MIMI Apparel US",)
    assert _extract_explicit_stores("店铺: A03补货验收店-A03QA-261115，查看库存") == ("A03补货验收店-A03QA-261115",)
    assert _extract_explicit_stores("store_id=S-01 查库存") == ("S-01",)
    assert _extract_explicit_stores("对比 2026-11-12 到 2026-11-18 全店铺的销售、利润和广告费用") == ()

    class _Model:
        def __init__(self, calls: list[dict[str, Any]]) -> None:
            self._calls = calls
            self.step = 0

        def complete(self, messages, tools=None, tool_choice="auto"):
            self.step += 1
            if self.step == 1:
                return {"role": "assistant", "content": None, "tool_calls": self._calls}
            return {"role": "assistant", "content": "ok"}

    class _SpyDispatch:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def dispatch(self, name, args, **kwargs):
            from ecommerce_agent_platform.context.agent_orchestrator.tools import ToolOutcome
            self.calls.append((name, dict(args)))
            return ToolOutcome("pending_verification", {"status": "pending_verification"}, (), "not_requested")

    # 1. 否定全店铺 + 模型漏传 store_id -> 工具调用次数 0，返回缺失提示
    spy1 = _SpyDispatch()
    orch1 = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose"}'}}]),
        dispatcher=spy1,
        external_modes=True,
    )
    r1 = orch1.handle_turn("只查 MIMI Apparel US 的广告费，不要全店铺", mode="erp")
    assert len(spy1.calls) == 0
    assert r1.status == "clarification_needed"
    assert r1.error_code == "explicit_store_filter_omitted"
    assert "store_id" in r1.missing_fields
    assert "MIMI Apparel US" in r1.text

    # 2. 店铺名截断为短前缀 MIMI -> 工具调用次数 0，返回不一致提示
    spy2 = _SpyDispatch()
    orch2 = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"MIMI"}'}}]),
        dispatcher=spy2,
        external_modes=True,
    )
    r2 = orch2.handle_turn("查询店铺：MIMI Apparel US 的广告费", mode="erp")
    assert len(spy2.calls) == 0
    assert r2.status == "clarification_needed"
    assert r2.error_code == "explicit_store_filter_omitted"
    assert "store_id" in r2.missing_fields
    assert "不一致" in r2.tool_calls[0].result["message"]

    # 3. 跨利润与广告同轮：否定全店铺 + 一个传截断名一个漏传 -> 工具调用次数 0
    spy3 = _SpyDispatch()
    orch3 = AgentOrchestrator(
        client=_Model([
            {"id": "c1", "type": "function", "function": {"name": "agent_profit_reconciliation", "arguments": '{"store_id":"MIMI","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
            {"id": "c2", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
        ]),
        dispatcher=spy3,
        external_modes=True,
    )
    r3 = orch3.handle_turn("对比店铺：MIMI Apparel US 的利润和广告费用，不要全店铺", mode="erp")
    assert len(spy3.calls) == 0
    assert r3.error_code == "explicit_store_filter_omitted"
    assert len(r3.tool_calls) == 2

    # 4. 跨利润与广告同轮：否定全店铺 + 完整店名双传 -> 放行
    spy4 = _SpyDispatch()
    orch4 = AgentOrchestrator(
        client=_Model([
            {"id": "c1", "type": "function", "function": {"name": "agent_profit_reconciliation", "arguments": '{"store_id":"MIMI Apparel US","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
            {"id": "c2", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"MIMI Apparel US","period_start":"2021-09-17","period_end":"2021-10-01"}'}},
        ]),
        dispatcher=spy4,
        external_modes=True,
    )
    r4 = orch4.handle_turn("对比店铺：MIMI Apparel US 的利润和广告费用，不要全店铺", mode="erp")
    assert r4.error_code is None
    assert len(spy4.calls) == 2

    # 5. 对照：正常单店漏传拦截 / 完整店名放行 / 明确全店放行
    spy5 = _SpyDispatch()
    r5 = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose"}'}}]),
        dispatcher=spy5, external_modes=True,
    ).handle_turn("查 MIMI Apparel US 的广告费", mode="erp")
    assert len(spy5.calls) == 0 and r5.error_code == "explicit_store_filter_omitted"

    spy6 = _SpyDispatch()
    r6 = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"MIMI Apparel US"}'}}]),
        dispatcher=spy6, external_modes=True,
    ).handle_turn("查询店铺：MIMI Apparel US 的广告费", mode="erp")
    assert len(spy6.calls) == 1 and r6.error_code is None

    spy7 = _SpyDispatch()
    r7 = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose"}'}}]),
        dispatcher=spy7, external_modes=True,
    ).handle_turn("查询全店铺广告费用", mode="erp")
    assert len(spy7.calls) == 1 and r7.error_code is None


def test_orchestrator_case_insensitive_directive_strip_and_multi_store_ambiguity() -> None:
    from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import (
        AgentOrchestrator,
        _extract_explicit_stores,
    )

    assert _extract_explicit_stores("只查 mimi apparel us 的广告费，不要全店铺") == ("mimi apparel us",)
    assert _extract_explicit_stores("只查店铺 MIMI Apparel US 的广告费，不要全店铺") == ("MIMI Apparel US",)
    assert _extract_explicit_stores("对比 MIMI Apparel US 和 MIMI Apparel Online 的广告费") == ("MIMI Apparel US", "MIMI Apparel Online")
    assert _extract_explicit_stores("查询店铺：上海旗舰店的广告费") == ("上海旗舰店",)

    class _Model:
        def __init__(self, calls: list[dict[str, Any]]) -> None:
            self._calls = calls
            self.step = 0

        def complete(self, messages, tools=None, tool_choice="auto"):
            self.step += 1
            if self.step == 1:
                return {"role": "assistant", "content": None, "tool_calls": self._calls}
            return {"role": "assistant", "content": "ok"}

    class _Spy:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def dispatch(self, name, args, **kwargs):
            from ecommerce_agent_platform.context.agent_orchestrator.tools import ToolOutcome
            self.calls.append((name, dict(args)))
            return ToolOutcome("pending_verification", {"status": "pending_verification"}, (), "not_requested")

    # 1. 小写店名 + 错误店铺 / 漏传 -> 均阻断（0 次）
    for bad_args in ('{"operation":"diagnose","store_id":"Other Shop"}', '{"operation":"diagnose"}'):
        spy = _Spy()
        resp = AgentOrchestrator(
            client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": bad_args}}]),
            dispatcher=spy, external_modes=True,
        ).handle_turn("只查 mimi apparel us 的广告费，不要全店铺", mode="erp")
        assert len(spy.calls) == 0
        assert resp.status == "clarification_needed"
        assert resp.error_code == "explicit_store_filter_omitted"

    # 2. 中文指令“只查店铺”不得作为店名放行
    spy_dir = _Spy()
    resp_dir = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"只查店铺"}'}}]),
        dispatcher=spy_dir, external_modes=True,
    ).handle_turn("只查店铺 MIMI Apparel US 的广告费，不要全店铺", mode="erp")
    assert len(spy_dir.calls) == 0
    assert resp_dir.error_code == "explicit_store_filter_omitted"

    # 3. 否定全店但无法确定具体店名 -> 先追问，不得无条件查询
    spy_unk = _Spy()
    resp_unk = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose"}'}}]),
        dispatcher=spy_unk, external_modes=True,
    ).handle_turn("帮我查一下某未知店的数据，不要全店铺", mode="erp")
    assert len(spy_unk.calls) == 0
    assert resp_unk.status == "clarification_needed"
    assert resp_unk.error_code == "explicit_store_filter_omitted"

    # 4. 多店歧义：只查其中一家 -> 阻断追问，不得误作完整回答
    spy_m1 = _Spy()
    resp_m1 = AgentOrchestrator(
        client=_Model([{"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"MIMI Apparel US"}'}}]),
        dispatcher=spy_m1, external_modes=True,
    ).handle_turn("对比 MIMI Apparel US 和 MIMI Apparel Online 的广告费", mode="erp")
    assert len(spy_m1.calls) == 0
    assert resp_m1.status == "clarification_needed"
    assert resp_m1.error_code == "multi_store_scope_ambiguous"
    assert "MIMI Apparel Online" in resp_m1.tool_calls[0].result["message"]

    # 5. 多店歧义：分别完整覆盖两家 -> 放行
    spy_m2 = _Spy()
    resp_m2 = AgentOrchestrator(
        client=_Model([
            {"id": "c1", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"MIMI Apparel US"}'}},
            {"id": "c2", "type": "function", "function": {"name": "agent_advertising_operations", "arguments": '{"operation":"diagnose","store_id":"MIMI Apparel Online"}'}},
        ]),
        dispatcher=spy_m2, external_modes=True,
    ).handle_turn("对比 MIMI Apparel US 和 MIMI Apparel Online 的广告费", mode="erp")
    assert resp_m2.error_code is None
    assert len(spy_m2.calls) == 2
