"""模拟补货数据快照仓储（从本地 JSON 配置文件读取数据快照）。

说明：
- 仅提供“输入数据快照”，不包含任何预期计算答案；
- 与领域计算逻辑完全解耦，未来接入真实 ERP 或 MySQL 时只需新增仓储实现替换即可。
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    DailySalesRecord,
    DailySalesValidationError,
    InTransitShipment,
    InventorySnapshot,
    ReplenishmentRule,
    SalesSnapshot,
    SkuReplenishmentSnapshot,
    validate_daily_sales_records,
)
from ecommerce_agent_platform.share.money import CURRENCY_CNY, to_decimal


def default_demo_snapshot_path() -> Path:
    """定位工程 config/ 下的默认演示快照 JSON 文件。"""
    # 文件位于 <root>/src/ecommerce_agent_platform/context/supply_chain/infrastructure/mock_snapshot_repository.py
    project_root = Path(__file__).resolve().parents[5]
    return project_root / "config" / "demo_replenishment_snapshots.json"


def _parse_optional_date(raw: str | None) -> date | None:
    if raw is None or str(raw).strip() == "":
        return None
    return date.fromisoformat(str(raw).strip())


def _parse_optional_in_transit_date(raw: Any) -> Any:
    """独立解析在途货件日期字段（用于 estimated_arrival_date 或 available_date，互不兜底）。

    规则（FR-021 / D-2026-1226-03）：
    - None 或空字符串/纯空格 → 返回 None；
    - 合法 ISO 日期文本（YYYY-MM-DD）或 date 对象（不含 datetime）→ 返回 date；
    - 不存在日期（如 2026-02-30）、非日期文本或非法类型 → 不抛 ValueError、不猜测日期，
      保留原始值交由领域层按对应字段规则处理（到达日受控停止，可售日仅提示）。
    """
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            return date.fromisoformat(stripped)
        except ValueError:
            return raw
    return raw


def _parse_in_transit_available_date(raw: Any) -> Any:
    """解析在途货件预计可售日（仅用于 in_transit_shipments[].available_date，不与到达日互填）。"""
    return _parse_optional_in_transit_date(raw)


_EXACT_INT_STR_RE = re.compile(r"^[+-]?\d+$")
_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DAILY_SALES_REQUIRED_FIELDS = (
    "date",
    "ordered_qty",
    "cancelled_qty",
    "is_campaign_peak",
    "is_stockout",
)


def _parse_strict_calendar_date(
    raw: Any,
    *,
    error_code: str,
    field_name: str,
    record_index: int | None = None,
) -> date:
    """严格解析自然日（仅接受合法 YYYY-MM-DD 字符串或非 datetime 的 date 对象）。"""
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if _STRICT_ISO_DATE_RE.match(stripped):
            try:
                return date.fromisoformat(stripped)
            except ValueError:
                pass
    raise DailySalesValidationError(
        error_code,
        f"{field_name} 日期格式非法或日期不存在（期望 YYYY-MM-DD，当前为 {raw!r}）。",
        field=field_name,
        record_index=record_index,
    )


def _parse_daily_qty_in_reader(
    raw: Any,
    *,
    field_name: str,
    record_index: int,
    record_date: str,
) -> int:
    """读取层专用非负整数解析：仅允许非 bool 的 int 或纯整数字符串，拒绝布尔/小数/负数。"""
    if isinstance(raw, bool):
        raise DailySalesValidationError(
            "invalid_quantity",
            f"第 {record_index} 条（{record_date}）的 {field_name} 不允许使用布尔值（当前为 {raw!r}）。",
            field=field_name,
            record_index=record_index,
            record_date=record_date,
        )
    if isinstance(raw, int):
        parsed = raw
    elif isinstance(raw, str) and _EXACT_INT_STR_RE.match(raw.strip()):
        parsed = int(raw.strip())
    else:
        raise DailySalesValidationError(
            "invalid_quantity",
            f"第 {record_index} 条（{record_date}）的 {field_name} 必须为非负整数或纯整数字符串（当前为 {raw!r}）。",
            field=field_name,
            record_index=record_index,
            record_date=record_date,
        )
    if parsed < 0:
        raise DailySalesValidationError(
            "invalid_quantity",
            f"第 {record_index} 条（{record_date}）的 {field_name} 不得为负数（当前为 {parsed}）。",
            field=field_name,
            record_index=record_index,
            record_date=record_date,
        )
    return parsed


def _parse_daily_bool_flag(
    raw: Any,
    *,
    field_name: str,
    record_index: int,
    record_date: str,
) -> bool:
    """标记字段必须显式提供布尔值（禁止缺省默认 False 或传 0/1/字符串）。"""
    if not isinstance(raw, bool):
        raise DailySalesValidationError(
            "invalid_flag",
            f"第 {record_index} 条（{record_date}）的 {field_name} 必须显式为布尔值（当前为 {raw!r}）。",
            field=field_name,
            record_index=record_index,
            record_date=record_date,
        )
    return raw


def _parse_listed_on_and_daily_sales(
    sales_raw: dict[str, Any],
) -> tuple[date | None, tuple[DailySalesRecord, ...] | None]:
    """解析 sales.listed_on 与 sales.daily_sales（不修改或反推旧汇总字段，缺日保留缺口）。"""
    listed_on_raw = sales_raw.get("listed_on")
    if listed_on_raw is None:
        listed_on: date | None = None
    else:
        listed_on = _parse_strict_calendar_date(
            listed_on_raw,
            error_code="invalid_listed_on",
            field_name="listed_on",
        )

    if "daily_sales" not in sales_raw or sales_raw["daily_sales"] is None:
        return listed_on, None

    daily_raw = sales_raw["daily_sales"]
    if not isinstance(daily_raw, list):
        raise DailySalesValidationError(
            "invalid_daily_sales_type",
            f"daily_sales 必须为列表或 null，实际为 {type(daily_raw).__name__}。",
            field="daily_sales",
        )

    records: list[DailySalesRecord] = []
    for idx, entry in enumerate(daily_raw):
        if not isinstance(entry, dict):
            raise DailySalesValidationError(
                "invalid_daily_sales_type",
                f"第 {idx} 条 daily_sales 元素必须为对象 dict，实际为 {type(entry).__name__}。",
                field="daily_sales",
                record_index=idx,
            )
        for req_field in _DAILY_SALES_REQUIRED_FIELDS:
            if req_field not in entry or entry[req_field] is None:
                raise DailySalesValidationError(
                    "missing_field",
                    f"第 {idx} 条每日销量记录缺少必填字段 {req_field}（或值为 null），禁止补零或猜值。",
                    field=req_field,
                    record_index=idx,
                )
        rec_date = _parse_strict_calendar_date(
            entry["date"],
            error_code="invalid_date",
            field_name="date",
            record_index=idx,
        )
        date_text = rec_date.isoformat()
        ordered_qty = _parse_daily_qty_in_reader(
            entry["ordered_qty"],
            field_name="ordered_qty",
            record_index=idx,
            record_date=date_text,
        )
        cancelled_qty = _parse_daily_qty_in_reader(
            entry["cancelled_qty"],
            field_name="cancelled_qty",
            record_index=idx,
            record_date=date_text,
        )
        is_campaign_peak = _parse_daily_bool_flag(
            entry["is_campaign_peak"],
            field_name="is_campaign_peak",
            record_index=idx,
            record_date=date_text,
        )
        is_stockout = _parse_daily_bool_flag(
            entry["is_stockout"],
            field_name="is_stockout",
            record_index=idx,
            record_date=date_text,
        )
        records.append(
            DailySalesRecord(
                date=rec_date,
                ordered_qty=ordered_qty,
                cancelled_qty=cancelled_qty,
                is_campaign_peak=is_campaign_peak,
                is_stockout=is_stockout,
            )
        )

    validate_daily_sales_records(records)
    return listed_on, tuple(records)


def _parse_sales_snapshot(sku_key: str, item: dict[str, Any]) -> SalesSnapshot:
    """解析销量数据块，显式区分销量缺失（None）、真实零销量（0）与非整件输入。

    规则（FR-020）：
    - 整个 sales 缺失或为 None → 返回 net_sales_30d=None，交由领域层按 missing_sales 停止；
    - sales 字典缺少 net_sales_30d 或其值为 None → 返回 net_sales_30d=None；
    - 仅接受严格整数（非 bool 的 int 或纯整数字符串）；对小数/浮点等非整件值绝不调用 int() 截断、
      四舍五入、补零或冒充缺失，而是保留原始值交由领域层按 invalid_sales 正常停止；
    - sales 块本身非 dict/None 时仍显式抛出 TypeError，不宽泛吞异常。
    """
    sales_raw = item.get("sales")
    if sales_raw is None:
        return SalesSnapshot(sku_key=sku_key, net_sales_30d=None, window_days=30)
    if not isinstance(sales_raw, dict):
        raise TypeError(
            f"sales 字段类型非法，期望 dict 或 None，实际为 {type(sales_raw).__name__}"
        )

    net_sales_raw = sales_raw.get("net_sales_30d")
    if net_sales_raw is None:
        net_sales_30d: Any = None
    elif isinstance(net_sales_raw, bool):
        # 布尔值不是整件数量，保留原值交由领域层按非法销量停止（不按 0/1 转换）
        net_sales_30d = net_sales_raw
    elif isinstance(net_sales_raw, int):
        net_sales_30d = net_sales_raw
    elif isinstance(net_sales_raw, str) and _EXACT_INT_STR_RE.match(net_sales_raw.strip()):
        net_sales_30d = int(net_sales_raw.strip())
    else:
        # 非整件值（如 -0.5、300.9 等小数或非整数文本）禁止截断，保留原值由领域层校验停止
        net_sales_30d = net_sales_raw

    # 销量窗口解析（任务 01 演示口径）：缺省/null 沿用 30 天默认值；
    # 显式传入的窗口值先校验类型再转换，禁止对 30.9 等小数截断、禁止将布尔值转 0/1、
    # 禁止对无效文本抛未处理异常，统一保留原始值交由领域层按要求 30 天窗口受控停止。
    if "window_days" not in sales_raw or sales_raw["window_days"] is None:
        window_days: Any = 30
    else:
        window_days_raw = sales_raw["window_days"]
        if isinstance(window_days_raw, bool):
            window_days = window_days_raw
        elif isinstance(window_days_raw, int):
            window_days = window_days_raw
        elif isinstance(window_days_raw, str) and _EXACT_INT_STR_RE.match(
            window_days_raw.strip()
        ):
            window_days = int(window_days_raw.strip())
        else:
            window_days = window_days_raw

    listed_on, daily_sales = _parse_listed_on_and_daily_sales(sales_raw)
    return SalesSnapshot(
        sku_key=sku_key,
        net_sales_30d=net_sales_30d,
        window_days=window_days,
        listed_on=listed_on,
        daily_sales=daily_sales,
    )


def _parse_available_inventory_qty(raw: Any) -> Any:
    """解析可售库存件数（仅用于 on_hand_available 与 fba_available）。

    在有损转换前先检查类型：仅对非 bool 的 int 与纯整数字符串转为 int；
    对 -0.5、12.9 等小数、布尔值或非整数文本绝不截断、四舍五入、补零或抛未处理异常，
    保留原始值交由领域层按 FR-020 受控停止。
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and _EXACT_INT_STR_RE.match(raw.strip()):
        return int(raw.strip())
    return raw


def _parse_carton_qty(raw: Any) -> Any:
    """解析箱规件数（仅用于 rule.carton_qty）。

    在有损转换前先校验类型：仅非 bool 的 int 与纯整数字符串转为 int；
    对 12.9、0.5、布尔值、缺失/null 或非法文本绝不截断、补值或抛未处理异常，
    保留原始值交由领域层按 FR-020（invalid_carton）受控停止。
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and _EXACT_INT_STR_RE.match(raw.strip()):
        return int(raw.strip())
    return raw


def _parse_shipment_id(raw: Any) -> Any:
    """解析在途货件号（仅用于 shipment_id）。

    - 缺失或 None 保留为 None（禁止转为文本 "None" 或生成替代货件号）；
    - 布尔值、对象（dict）、数组（list）保留原值（禁止强转字符串），
      交由领域层按 FR-021（invalid_in_transit）提示编号类型非法并停止；
    - 文本（含空串/纯空格）原样保留；数值型编号维持现有字符串兼容策略。
    """
    if raw is None:
        return None
    if isinstance(raw, (bool, dict, list)):
        return raw
    if isinstance(raw, str):
        return raw
    return str(raw)


def _parse_currency(rule_raw: dict[str, Any]) -> Any:
    """解析补货规则币种（仅用于 rule.currency）。

    - currency 字段完全省略时沿用原有默认人民币（CNY）规则；
    - 显式指定的值（如 USD、空串、纯空格、null 或非字符串）保留原值，
      不将 null 强转为文本 "None"，亦不擅自改写为 CNY，交由领域层校验并受控停止。
    """
    if "currency" not in rule_raw:
        return CURRENCY_CNY
    return rule_raw["currency"]


def parse_snapshot_dict(item: dict[str, Any]) -> SkuReplenishmentSnapshot:
    """将单条 JSON 字典解析为不可变的 SkuReplenishmentSnapshot 领域对象。"""
    inv_raw = item["inventory"]
    rule_raw = item["rule"]
    shipments_raw = item.get("in_transit_shipments", [])

    sales = _parse_sales_snapshot(item["sku_key"], item)
    inventory = InventorySnapshot(
        sku_key=item["sku_key"],
        store_id=item["store_id"],
        warehouse_id=item["warehouse_id"],
        on_hand_available=_parse_available_inventory_qty(inv_raw.get("on_hand_available")),
        fba_available=_parse_available_inventory_qty(inv_raw.get("fba_available")),
        reserved=None if inv_raw.get("reserved") is None else int(inv_raw["reserved"]),
        unavailable=(
            None if inv_raw.get("unavailable") is None else int(inv_raw["unavailable"])
        ),
    )
    shipments = tuple(
        InTransitShipment(
            shipment_id=_parse_shipment_id(s.get("shipment_id")),
            sku_key=str(s["sku_key"]),
            quantity=int(s["quantity"]),
            status=str(s["status"]),
            available_date=_parse_in_transit_available_date(s.get("available_date")),
            store_id=s.get("store_id"),
            warehouse_id=s.get("warehouse_id"),
            note=str(s.get("note", "")),
            estimated_arrival_date=_parse_optional_in_transit_date(
                s.get("estimated_arrival_date")
            ),
        )
        for s in shipments_raw
    )
    rule = ReplenishmentRule(
        lead_time_days=int(rule_raw["lead_time_days"]),
        safety_days=int(rule_raw["safety_days"]),
        moq=int(rule_raw["moq"]),
        carton_qty=_parse_carton_qty(rule_raw.get("carton_qty")),
        unit_cost_cny=to_decimal(rule_raw["unit_cost_cny"]),
        budget_cny=to_decimal(rule_raw["budget_cny"]),
        currency=_parse_currency(rule_raw),
    )
    return SkuReplenishmentSnapshot(
        snapshot_id=str(item["snapshot_id"]),
        sku_key=str(item["sku_key"]),
        product_name=str(item["product_name"]),
        store_id=str(item["store_id"]),
        warehouse_id=str(item["warehouse_id"]),
        as_of=_parse_optional_date(item.get("as_of")),
        sales=sales,
        inventory=inventory,
        in_transit_shipments=shipments,
        rule=rule,
        description=str(item.get("description", "")),
    )


class JsonFileReplenishmentSnapshotRepository:
    """基于本地 JSON 快照文件的只读仓储实现。"""

    def __init__(self, json_path: Path | None = None) -> None:
        self._json_path = json_path or default_demo_snapshot_path()
        self._snapshots: dict[str, SkuReplenishmentSnapshot] = {}
        self._load()

    def _load(self) -> None:
        if not self._json_path.exists():
            raise FileNotFoundError(f"未找到模拟数据快照文件: {self._json_path}")
        raw_text = self._json_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
        items = payload.get("snapshots", [])
        loaded: dict[str, SkuReplenishmentSnapshot] = {}
        for item in items:
            snapshot = parse_snapshot_dict(item)
            loaded[snapshot.snapshot_id] = snapshot
        self._snapshots = loaded

    def list_snapshots(self) -> list[SkuReplenishmentSnapshot]:
        return list(self._snapshots.values())

    def get_by_id(self, snapshot_id: str) -> SkuReplenishmentSnapshot:
        if snapshot_id not in self._snapshots:
            raise KeyError(f"未找到编号为 {snapshot_id} 的数据快照")
        return self._snapshots[snapshot_id]
