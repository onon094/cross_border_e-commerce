"""模拟供应商与模拟 ERP 供应商主数据只读仓储（严格离线）。

读取 config/supply_chain/demo_suppliers.json，金额统一解析为 Decimal，禁止 float；
所有条目显式标注 is_mock=True，仅用于周二课程演示与自动化测试。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from ecommerce_agent_platform.share.money import CURRENCY_CNY, to_decimal


def default_demo_suppliers_path() -> Path:
    """定位仓库 config/supply_chain/demo_suppliers.json 路径。"""
    return Path(__file__).resolve().parents[5] / "config" / "supply_chain" / "demo_suppliers.json"


@dataclass(frozen=True)
class SupplierCatalogEntry:
    """单条模拟候选供应商记录（兼容 FR-024 合规过滤与 FR-025 评分协议）。"""

    supplier_id: str
    supplier_name: str
    price: Decimal
    currency: str
    lead_time_days: int
    moq: int
    compliance: str | None
    quality_note: str
    in_erp_master: bool
    is_mock: bool = True


class JsonMockSupplierRepository:
    """基于本地 JSON 的只读模拟供应商与 ERP 主数据仓储。"""

    def __init__(self, json_path: Path | None = None) -> None:
        self._json_path = json_path or default_demo_suppliers_path()
        self._suppliers_by_sku: dict[str, tuple[SupplierCatalogEntry, ...]] = {}
        self._erp_supplier_master_ids: frozenset[str] = frozenset()
        self._load()

    def _load(self) -> None:
        if not self._json_path.exists():
            raise FileNotFoundError(f"未找到模拟供应商配置文件：{self._json_path}")
        raw_text = self._json_path.read_text(encoding="utf-8")
        # 禁止将 JSON 小数解析为 float，统一用 Decimal 保真。
        payload = json.loads(raw_text, parse_float=Decimal)

        master_ids = payload.get("erp_supplier_master_ids", [])
        self._erp_supplier_master_ids = frozenset(str(item) for item in master_ids)

        loaded: dict[str, tuple[SupplierCatalogEntry, ...]] = {}
        raw_map = payload.get("suppliers_by_sku", {})
        for sku_key, entries in raw_map.items():
            parsed: list[SupplierCatalogEntry] = []
            for entry in entries:
                parsed.append(
                    SupplierCatalogEntry(
                        supplier_id=str(entry["supplier_id"]),
                        supplier_name=str(entry.get("supplier_name", entry["supplier_id"])),
                        price=to_decimal(entry["price"]),
                        currency=str(entry.get("currency", CURRENCY_CNY)),
                        lead_time_days=int(entry["lead_time_days"]),
                        moq=int(entry["moq"]),
                        compliance=entry.get("compliance"),
                        quality_note=str(entry.get("quality_note", "")),
                        in_erp_master=bool(entry.get("in_erp_master", False)),
                        is_mock=bool(entry.get("is_mock", True)),
                    )
                )
            loaded[str(sku_key)] = tuple(parsed)
        self._suppliers_by_sku = loaded

    def list_by_sku(self, sku_key: str) -> tuple[SupplierCatalogEntry, ...]:
        return self._suppliers_by_sku.get(sku_key, ())

    def erp_supplier_master_ids(self) -> frozenset[str]:
        return self._erp_supplier_master_ids
