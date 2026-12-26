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
    InTransitShipment,
    InventorySnapshot,
    ReplenishmentRule,
    SalesSnapshot,
    SkuReplenishmentSnapshot,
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

    return SalesSnapshot(
        sku_key=sku_key,
        net_sales_30d=net_sales_30d,
        window_days=window_days,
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
