"""Excel/CSV 导入：校验、行号、幂等。"""
from __future__ import annotations

from pathlib import Path

from ecommerce_agent_platform.infrastructure.imports.service import ImportService
from ecommerce_agent_platform.infrastructure.imports.tabular import read_table, write_xlsx

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "module_data"


def test_import_same_file_twice_does_not_duplicate():
    svc = ImportService()
    content = (FIXTURE / "import_orders.csv").read_bytes()
    first = svc.import_bytes("orders", "import_orders.csv", content)
    second = svc.import_bytes("orders", "import_orders.csv", content)
    assert first["data"]["imported"] == 2
    assert second["data"]["imported"] == 0
    assert second["data"]["duplicates"] == 2
    stored = svc.read_dataset("sales_orders", {"store_id": "store-A", "limit": 100, "offset": 0})
    assert len(stored["data"]) == 2
    line_ids = sorted(row["line_id"] for row in stored["data"])
    assert line_ids == ["1", "2"]


def test_invalid_rows_return_row_numbers_and_reasons():
    svc = ImportService()
    result = svc.import_bytes("orders", "bad.csv", (FIXTURE / "import_orders_invalid.csv").read_bytes())
    assert result["status"] in {"error", "pending_verification"}
    rows = {item["row"] for item in result["data"]["invalid_rows"]}
    assert 2 in rows and 3 in rows and 4 in rows
    reasons = " ".join(item["reason"] for item in result["data"]["invalid_rows"])
    assert "日期" in reasons or "不是有效日期" in reasons
    assert "币种" in reasons
    assert "store_id" in reasons


def test_missing_required_columns():
    svc = ImportService()
    result = svc.import_bytes("orders", "x.csv", b"store_id,order_id\nstore-A,ORD-1\n")
    assert result["status"] == "error"
    assert result["reason_code"] == "missing_required_columns"
    assert "sku_key" in result["meta"]["missing_fields"]


def test_xlsx_roundtrip_and_leading_zeros():
    headers = ["store_id", "warehouse_id", "sku_key", "quantity", "available", "batch_no"]
    blob = write_xlsx(headers, [["store-A", "001", "SKU-01", "3", "3", "B-1"]])
    read_headers, rows = read_table("inventory.xlsx", blob)
    assert read_headers[:3] == headers[:3]
    assert rows[0]["warehouse_id"] == "001"
    svc = ImportService()
    result = svc.import_bytes("inventory", "inventory.xlsx", blob)
    assert result["data"]["imported"] == 1
    stored = svc.read_dataset("inventory", {})
    assert stored["data"][0]["warehouse_id"] == "001"


def test_template_contains_required_headers():
    svc = ImportService()
    data, filename, ctype = svc.template("advertising", "csv")
    text = data.decode("utf-8-sig")
    assert "attribution_window_days" in text
    assert filename.endswith(".csv")
    assert "csv" in ctype
