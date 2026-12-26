"""共享数据信封与金额读取层。"""
from __future__ import annotations

from ecommerce_agent_platform.interface.web.adapters.envelope import envelope, error_envelope
from ecommerce_agent_platform.interface.web.adapters.money import (
    MoneyReadError,
    cents_to_decimal_string,
    decimal_string,
    preserve_id,
)


def test_envelope_fields_and_mock_label():
    payload = envelope(
        status="ok",
        data=[{"sku_key": "001"}],
        mode="mock",
        source="mock:sales_orders",
        updated_at="2026-12-26T16:00:00+08:00",
        completeness="complete",
        is_mock=False,
    )
    assert payload["status"] == "ok"
    assert payload["meta"]["is_mock"] is True
    assert payload["meta"]["mode"] == "mock"
    assert payload["reason_code"] is None
    assert payload["data"][0]["sku_key"] == "001"


def test_erp_envelope_keeps_teaching_label():
    payload = envelope(
        status="pending_verification",
        data=[],
        mode="erp",
        source="erp:/api/v1/ad-traffic",
        updated_at=None,
        completeness="partial",
        is_mock=False,
        missing_fields=["currency"],
    )
    assert payload["meta"]["erp_label"] == "教学 ERP"
    assert payload["meta"]["updated_at"] is None
    assert payload["meta"]["is_mock"] is False


def test_error_envelope_does_not_mark_erp_as_mock():
    payload = error_envelope(mode="erp", source="erp:/api/v1/sales-report", message="失败", reason_code="erp_read_failed")
    assert payload["status"] == "error"
    assert payload["meta"]["is_mock"] is False
    assert payload["data"] == []


def test_decimal_string_keeps_missing_as_none_and_rejects_float():
    assert decimal_string(None, "amount") is None
    assert decimal_string("19.90", "amount") == "19.90"
    assert cents_to_decimal_string(1999, "paid_cents") == "19.99"
    try:
        decimal_string(19.99, "amount")
        assert False, "float 必须被拒绝"
    except MoneyReadError:
        pass


def test_preserve_id_keeps_leading_zeros_and_case():
    assert preserve_id("001A", "sku_key") == "001A"
    assert preserve_id("store-A", "store_id") == "store-A"
