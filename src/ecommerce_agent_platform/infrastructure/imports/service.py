"""导入服务：校验必填列、币种、日期；同一业务键重复导入不产生重复记录。"""

from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.interface.web.adapters.envelope import envelope, now_iso
from ecommerce_agent_platform.interface.web.adapters.money import MoneyReadError, decimal_string, preserve_id

from .tabular import TabularError, read_table, write_csv, write_xlsx

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config" / "module_data").is_dir():
            return parent
    raise RuntimeError("未找到仓库根目录")


def load_schemas() -> dict[str, Any]:
    path = _repo_root() / "config" / "module_data" / "import_schemas.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_settings() -> dict[str, Any]:
    path = _repo_root() / "config" / "module_data" / "settings.json"
    return json.loads(path.read_text(encoding="utf-8"))


class ImportService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._schemas = load_schemas()
        self._settings = load_settings()
        self._rows: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in self._schemas}
        self._updated_at: dict[str, str | None] = {kind: None for kind in self._schemas}

    def reset(self) -> None:
        with self._lock:
            self._rows = {kind: {} for kind in self._schemas}
            self._updated_at = {kind: None for kind in self._schemas}

    def kinds(self) -> list[str]:
        return list(self._schemas)

    def template(self, kind: str, fmt: str = "csv") -> tuple[bytes, str, str]:
        schema = self._schema(kind)
        headers = list(schema["required"]) + list(schema.get("optional") or [])
        sample = [_sample_value(kind, header) for header in headers]
        filename = f"{kind}_template.{fmt}"
        if fmt == "xlsx":
            return write_xlsx(headers, [sample]), filename, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return write_csv(headers, [sample]), filename, "text/csv; charset=utf-8"

    def import_bytes(self, kind: str, filename: str, content: bytes) -> dict[str, Any]:
        schema = self._schema(kind)
        try:
            headers, records = read_table(filename, content)
        except TabularError as exc:
            return envelope(
                status="error",
                data={"imported": 0, "duplicates": 0, "invalid_rows": [], "total_rows": 0},
                mode="import",
                source=f"import:{kind}",
                updated_at=None,
                completeness="missing",
                is_mock=False,
                reason_code="import_parse_error",
                message=str(exc),
            )
        missing_headers = [col for col in schema["required"] if col not in headers]
        if missing_headers:
            return envelope(
                status="error",
                data={"imported": 0, "duplicates": 0, "invalid_rows": [], "total_rows": len(records)},
                mode="import",
                source=f"import:{kind}",
                updated_at=None,
                completeness="missing",
                is_mock=False,
                missing_fields=missing_headers,
                reason_code="missing_required_columns",
                message="缺少必填列：" + "、".join(missing_headers),
            )
        invalid: list[dict[str, Any]] = []
        accepted: list[dict[str, Any]] = []
        for offset, raw in enumerate(records, start=2):
            parsed, errors = self._validate_row(kind, schema, raw, offset)
            if errors:
                invalid.extend(errors)
            elif parsed is not None:
                accepted.append(parsed)
        imported = 0
        duplicates = 0
        with self._lock:
            store = self._rows[kind]
            for row in accepted:
                key = row["_unique_key"]
                if key in store:
                    duplicates += 1
                    continue
                store[key] = row
                imported += 1
            if imported:
                self._updated_at[kind] = now_iso()
            total = len(store)
        status = "ok" if not invalid else ("pending_verification" if imported or duplicates else "error")
        completeness = "complete" if not invalid else "partial"
        return envelope(
            status=status,
            data={
                "kind": kind,
                "dataset": schema["dataset"],
                "imported": imported,
                "duplicates": duplicates,
                "invalid_rows": invalid,
                "accepted_rows": len(accepted),
                "stored_rows": total,
                "total_rows": len(records),
            },
            mode="import",
            source=f"import:{kind}",
            updated_at=self._updated_at[kind],
            completeness=completeness,
            is_mock=False,
            reason_code=None if not invalid else "invalid_rows",
            message=None if not invalid else f"{len(invalid)} 行未通过校验",
        )

    def read_dataset(self, dataset: str, filters: dict[str, Any] | None = None) -> dict[str, Any]:
        filters = dict(filters or {})
        kind = self._kind_for_dataset(dataset)
        if kind is None:
            return envelope(
                status="error",
                data=[],
                mode="import",
                source=f"import:{dataset}",
                completeness="missing",
                reason_code="unknown_dataset",
                message=f"导入库没有数据集 {dataset}",
            )
        with self._lock:
            all_rows = [self._public_row(row) for row in self._rows[kind].values()]
            updated_at = self._updated_at[kind]
        total_stored = len(all_rows)
        rows = _apply_filters(all_rows, filters)
        limit = _limit(filters.get("limit"))
        offset = _offset(filters.get("offset"))
        page = rows[offset: offset + limit]
        completeness = "complete" if offset + len(page) >= len(rows) else "partial"
        if total_stored == 0:
            return envelope(
                status="pending_verification",
                data=[],
                mode="import",
                source=f"import:{kind}",
                updated_at=updated_at,
                completeness="missing",
                is_mock=False,
                reason_code="import_empty",
                message=f"尚未导入 {kind} 数据",
                extra_meta={"stored_rows": 0, "matched_rows": 0, "total": 0},
            )
        if not rows:
            return envelope(
                status="pending_verification",
                data=[],
                mode="import",
                source=f"import:{kind}",
                updated_at=updated_at,
                completeness="complete",
                is_mock=False,
                reason_code="import_no_match",
                message=f"已导入 {total_stored} 条 {kind} 数据，但当前筛选条件未匹配到记录",
                extra_meta={"stored_rows": total_stored, "matched_rows": 0, "total": 0},
            )
        return envelope(
            status="ok",
            data=page,
            mode="import",
            source=f"import:{kind}",
            updated_at=updated_at,
            completeness=completeness,
            is_mock=False,
            extra_meta={"total": len(rows), "stored_rows": total_stored, "matched_rows": len(rows), "limit": limit, "offset": offset},
        )

    def known_sku_keys(self) -> tuple[str, ...]:
        """只读返回已导入库存与订单中的精确 SKU 键，供对话本地目录匹配使用。"""
        found: set[str] = set()
        with self._lock:
            for kind in ("inventory", "orders"):
                for row in self._rows.get(kind, {}).values():
                    raw = row.get("sku_key") or row.get("sku")
                    if isinstance(raw, str) and raw.strip():
                        found.add(raw.strip())
        return tuple(sorted(found))

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {kind: len(rows) for kind, rows in self._rows.items()}

    def _schema(self, kind: str) -> dict[str, Any]:
        if kind not in self._schemas:
            raise ValueError(f"不支持的导入类型: {kind}")
        return self._schemas[kind]

    def _kind_for_dataset(self, dataset: str) -> str | None:
        for kind, schema in self._schemas.items():
            if schema["dataset"] == dataset or kind == dataset:
                return kind
        aliases = {
            "sales_orders": "orders",
            "orders": "orders",
            "inventory": "inventory",
            "ad_traffic": "advertising",
            "advertising": "advertising",
            "settlements": "settlements",
            "customer_messages": "customer_messages",
        }
        return aliases.get(dataset)

    def _validate_row(
        self, kind: str, schema: dict[str, Any], raw: dict[str, str], row_number: int
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []
        parsed: dict[str, Any] = {"_row_number": row_number, "source": f"import:{kind}", "is_mock": False}
        allowed_currencies = set(self._settings.get("supported_currencies") or [])
        for field in schema["required"]:
            value = (raw.get(field) or "").strip()
            if value == "":
                errors.append({"row": row_number, "field": field, "reason": f"缺少必填列 {field}"})
        for field in schema.get("id_fields") or []:
            value = raw.get(field)
            if value is None or str(value).strip() == "":
                parsed[field] = None if field not in schema["required"] else ""
            else:
                parsed[field] = preserve_id(str(value), field)
        for field in schema.get("date_fields") or []:
            value = (raw.get(field) or "").strip()
            if value == "":
                parsed[field] = None
                continue
            if not DATE_RE.match(value):
                errors.append({"row": row_number, "field": field, "reason": f"{field} 必须是 YYYY-MM-DD"})
            else:
                try:
                    date.fromisoformat(value)
                    parsed[field] = value
                except ValueError:
                    errors.append({"row": row_number, "field": field, "reason": f"{field} 不是有效日期"})
        for field in schema.get("datetime_fields") or []:
            value = (raw.get(field) or "").strip()
            if value == "":
                parsed[field] = None
                continue
            try:
                parsed_dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed_dt.tzinfo is None:
                    errors.append({"row": row_number, "field": field, "reason": f"{field} 必须带时区"})
                else:
                    parsed[field] = value
            except ValueError:
                errors.append({"row": row_number, "field": field, "reason": f"{field} 不是有效 ISO 时间"})
        for field in schema.get("currency_fields") or []:
            value = (raw.get(field) or "").strip().upper()
            if value == "":
                parsed[field] = None
                if field in schema["required"]:
                    errors.append({"row": row_number, "field": field, "reason": f"缺少币种 {field}"})
                continue
            if not CURRENCY_RE.match(value) or (allowed_currencies and value not in allowed_currencies):
                errors.append({"row": row_number, "field": field, "reason": f"{field} 币种无效: {value}"})
            else:
                parsed[field] = value
        for field in schema.get("amount_fields") or []:
            value = (raw.get(field) or "").strip()
            if value == "":
                parsed[field] = None
                continue
            try:
                parsed[field] = decimal_string(value, field)
            except MoneyReadError as exc:
                errors.append({"row": row_number, "field": field, "reason": str(exc)})
        # remaining scalar fields
        for field in list(schema["required"]) + list(schema.get("optional") or []):
            if field in parsed:
                continue
            value = (raw.get(field) or "").strip()
            parsed[field] = None if value == "" else value
        if kind == "orders":
            qty = parsed.get("qty")
            if qty not in (None, ""):
                if not str(qty).isdigit():
                    errors.append({"row": row_number, "field": "qty", "reason": "qty 必须是非负整数"})
                else:
                    parsed["qty"] = int(qty)
        if kind == "inventory":
            for field in ("quantity", "available"):
                value = parsed.get(field)
                if value in (None, ""):
                    parsed[field] = None if field != "quantity" else parsed.get(field)
                    continue
                if not str(value).lstrip("-").isdigit():
                    errors.append({"row": row_number, "field": field, "reason": f"{field} 必须是整数"})
                else:
                    parsed[field] = int(value)
        if kind == "advertising":
            window = parsed.get("attribution_window_days")
            if window not in (None, ""):
                if str(window) not in {"7", "14"}:
                    errors.append({"row": row_number, "field": "attribution_window_days", "reason": "归因窗口只能是 7 或 14"})
                else:
                    parsed["attribution_window_days"] = int(window)
            for field in ("impressions", "clicks", "orders"):
                value = parsed.get(field)
                if value in (None, ""):
                    parsed[field] = None
                    continue
                if not str(value).isdigit():
                    errors.append({"row": row_number, "field": field, "reason": f"{field} 必须是非负整数"})
                else:
                    parsed[field] = int(value)
        if kind == "settlements":
            side = str(parsed.get("side") or "").strip().lower()
            if side not in {"expected", "actual"}:
                errors.append({"row": row_number, "field": "side", "reason": "side 只能是 expected 或 actual"})
            else:
                parsed["side"] = side
        if errors:
            return None, errors
        key_parts = []
        for field in schema["unique_key"]:
            key_parts.append("" if parsed.get(field) is None else str(parsed.get(field)))
        parsed["_unique_key"] = "|".join(key_parts)
        return parsed, []

    def _public_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in row.items() if not k.startswith("_")}


def _sample_value(kind: str, header: str) -> str:
    samples = {
        "store_id": "store-A",
        "order_id": "ORD-000001",
        "line_id": "1",
        "sku_key": "store-A_T恤_白_M",
        "warehouse_id": "US-FBA-01",
        "business_date": "2026-12-03",
        "currency": "USD",
        "qty": "1",
        "list_amount": "19.99",
        "quantity": "10",
        "available": "8",
        "ad_id": "AD-0001",
        "attribution_window_days": "7",
        "spend": "10.00",
        "revenue": "80.00",
        "impressions": "1000",
        "clicks": "20",
        "orders": "2",
        "record_id": "ST-0001",
        "transaction_type": "order",
        "settlement_period": "2026-12",
        "amount": "19.99",
        "side": "actual",
        "ticket_id": "CS-1001",
        "received_at": "2026-12-12T10:30:00+08:00",
        "buyer_message": "尺码偏小，想了解如何处理。",
        "cogs_currency": "CNY",
    }
    return samples.get(header, "")


def _apply_filters(rows: list[dict[str, Any]], filters: dict[str, Any]) -> list[dict[str, Any]]:
    result = rows
    mapping = {
        "store_id": "store_id",
        "sku_key": "sku_key",
        "warehouse_id": "warehouse_id",
    }
    for key, field in mapping.items():
        value = filters.get(key)
        if value not in (None, ""):
            result = [row for row in result if str(row.get(field) or "") == str(value)]
    start = filters.get("start_date")
    end = filters.get("end_date")
    if start or end:
        filtered = []
        for row in result:
            day = row.get("business_date") or (str(row.get("received_at") or "")[:10] or None)
            if day is None:
                filtered.append(row)
                continue
            if start and day < str(start):
                continue
            if end and day > str(end):
                continue
            filtered.append(row)
        result = filtered
    return result


def _limit(value: Any) -> int:
    try:
        limit = int(value) if value not in (None, "") else 100
    except (TypeError, ValueError):
        limit = 100
    return max(1, min(limit, 200))


def _offset(value: Any) -> int:
    try:
        offset = int(value) if value not in (None, "") else 0
    except (TypeError, ValueError):
        offset = 0
    return max(0, offset)


_SERVICE: ImportService | None = None
_SERVICE_LOCK = threading.Lock()


def get_import_service() -> ImportService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = ImportService()
        return _SERVICE


def reset_import_service() -> None:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is not None:
            _SERVICE.reset()
        else:
            _SERVICE = ImportService()
