"""04-B-7 三线整合修复回归：广告空窗口不崩溃、无筛选利润总览仅查聚合报表、错误细分码透传、跨模块对话协同。"""

from __future__ import annotations

from typing import Any

from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.interface.web import module_data
from ecommerce_agent_platform.interface.web.adapters.envelope import envelope, error_envelope


class _OverviewGatewaySpy:
    def __init__(self, *, ad_traffic_rows: list[dict[str, Any]] | None = None, fail_dataset: str | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.ad_traffic_rows = ad_traffic_rows if ad_traffic_rows is not None else []
        self.fail_dataset = fail_dataset

    def read(self, dataset: str, filters: dict[str, Any], mode: str) -> dict[str, Any]:
        self.calls.append((dataset, dict(filters), mode))
        if dataset == self.fail_dataset:
            return error_envelope(
                mode=mode,
                source=f"erp:/api/v1/{dataset.replace('_', '-')}",
                message="ERP 请求超时",
                reason_code="erp_network_error",
                error_detail_code="erp_timeout",
            )
        if dataset == "sales_report":
            return envelope(
                status="ok",
                data=[{"source_count": 3, "metrics": {"sales": "1200.00"}, "summary": {"orders": 12}}],
                mode=mode,
                source="erp:/api/v1/sales-report",
                updated_at="2026-12-27T00:00:00+00:00",
                completeness="complete",
                is_mock=False,
            )
        if dataset == "ad_report":
            return envelope(
                status="pending_verification",
                data=[{"source_count": 2, "metrics": {"spend": "240.00"}, "summary": {"campaigns": 2}}],
                mode=mode,
                source="erp:/api/v1/ad-report",
                updated_at="2026-12-27T00:00:00+00:00",
                completeness="complete",
                is_mock=False,
                reason_code="unverified_endpoint",
            )
        if dataset == "exchange_rates":
            return envelope(
                status="pending_verification",
                data=[{
                    "base_currency": "USD",
                    "quote_currency": "CNY",
                    "rate": "7.2000",
                    "effective_date": "2026-12-27",
                    "source": "erp:/api/v1/exchange-rates",
                }],
                mode=mode,
                source="erp:/api/v1/exchange-rates",
                updated_at="2026-12-27T00:00:00+00:00",
                completeness="complete",
                is_mock=False,
                reason_code="unverified_endpoint",
            )
        if dataset == "ad_traffic":
            return envelope(
                status="pending_verification",
                data=list(self.ad_traffic_rows),
                mode=mode,
                source="erp:/api/v1/ad-traffic",
                updated_at="2026-12-27T00:00:00+00:00",
                completeness="complete",
                is_mock=False,
                reason_code="unverified_endpoint",
            )
        raise AssertionError(f"意外访问高容量或无关数据集：{dataset}")


def test_advertising_empty_erp_window_does_not_crash_and_keeps_ad_report(monkeypatch) -> None:
    spy = _OverviewGatewaySpy(ad_traffic_rows=[])
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)

    result = module_data.advertising_operations({"mode": "erp", "currency": "USD", "window": "7"})

    assert result["status"] == "pending_verification"
    assert result["is_mock"] is False
    assert result["rows"] == []
    assert result["inventory_budget"] is None
    assert result["experiment"] is None
    assert "ad_traffic_window_empty" in result["meta"]["missing_fields"]
    assert result["ad_report_summary"]["source_count"] == 2
    assert result["ad_report_summary"]["metrics"] == {"spend": "240.00"}
    assert result["ad_report"]["status"] == "pending_verification"
    assert "data" not in result["ad_report"]
    assert "ad_report" in result["message"]


def test_extract_report_summary_truncates_large_rows() -> None:
    huge = {
        "status": "ok",
        "data": [{
            "source_count": 200,
            "metrics": {"total": "100.00"},
            "summary": {"headers": ["date", "val"], "rows": [[f"2026-01-{i}", i] for i in range(200)]},
        }],
        "meta": {"source": "erp:/api/v1/sales-report", "completeness": "complete"},
    }
    summary = module_data._extract_report_summary(huge)
    assert summary["source_count"] == 200
    assert summary["metrics"] == {"total": "100.00"}
    assert len(summary["summary"]["rows"]) == 15
    assert summary["summary"]["total_rows"] == 200
    assert summary["summary"]["truncated"] is True


def test_profit_unscoped_erp_reads_only_aggregate_endpoints_and_blocks_reconciled(monkeypatch) -> None:
    spy = _OverviewGatewaySpy()
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)

    result = module_data.profit_from_mode({"mode": "erp", "currency": "USD"}, lambda _p: {})

    assert [name for name, _, _ in spy.calls] == ["sales_report", "ad_report", "exchange_rates"]
    assert all(filters == {} for _, filters, _ in spy.calls)
    assert result["status"] == "pending_verification"
    assert result["scope"] == "aggregate_overview"
    assert result["reconciled"] is False
    assert result["recommendations_blocked"] is True
    assert result["is_mock"] is False
    assert result["sales_report_summary"]["metrics"] == {"sales": "1200.00"}
    assert result["ad_report_summary"]["metrics"] == {"spend": "240.00"}
    assert result["exchange_rates_summary"]["rates"][0]["rate"] == "7.2000"
    assert {"sales_orders_narrow_scope", "settlements", "ad_fee_attribution"}.issubset(
        set(result["meta"]["missing_fields"])
    )


def test_profit_unscoped_erp_propagates_error_detail_code(monkeypatch) -> None:
    spy = _OverviewGatewaySpy(fail_dataset="sales_report")
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)

    result = module_data.profit_from_mode({"mode": "erp", "currency": "USD"}, lambda _p: {})

    assert result["status"] == "error"
    assert result["reason_code"] == "erp_network_error"
    assert result["error_detail_code"] == "erp_timeout"
    assert result["meta"]["error_detail_code"] == "erp_timeout"
    assert result["reconciled"] is False
    assert result["recommendations_blocked"] is True


def test_orchestrator_compare_profit_and_ads_keeps_pending_verification(monkeypatch) -> None:
    spy = _OverviewGatewaySpy(ad_traffic_rows=[])
    monkeypatch.setattr(module_data, "get_gateway", lambda: spy)

    class _FakeModel:
        def __init__(self) -> None:
            self.step = 0

        def complete(self, messages, tools=None, tool_choice="auto"):
            self.step += 1
            if self.step == 1:
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-profit-1",
                            "type": "function",
                            "function": {"name": "agent_profit_reconciliation", "arguments": "{}"},
                        },
                        {
                            "id": "call-ads-1",
                            "type": "function",
                            "function": {
                                "name": "agent_advertising_operations",
                                "arguments": '{"operation":"diagnose","currency":"USD","window":"7"}',
                            },
                        },
                    ],
                }
            return {
                "role": "assistant",
                "content": "已读取聚合销售报表、广告汇总报表与当前汇率；窗口内广告明细为空，缺少结算明细与广告分摊依据，暂无法计算净利润或宣称已对账。",
            }

    orch = AgentOrchestrator(client=_FakeModel(), external_modes=True)
    resp = orch.handle_turn("对比近期利润与广告费用", mode="erp", conversation_id="conv-04b7-int")

    assert resp.status == "pending_verification"
    assert resp.error_code is None
    assert len(resp.tool_calls) == 2
    assert {t.tool_name for t in resp.tool_calls} == {
        "agent_profit_reconciliation",
        "agent_advertising_operations",
    }
    assert all(t.status == "pending_verification" for t in resp.tool_calls)
    assert "settlements" in resp.missing_fields
    assert "ad_traffic_window_empty" in resp.missing_fields
