"""选品调研 → 教学 ERP 内部商品资料补充桥接（04-B-3）。

硬性边界：
- 必须通过显式 asin -> sku_key 映射查询 `/api/v1/products`，严禁把 Amazon ASIN 直接当作内部 SKU；
- 复用 DataService 与 parse_erp_product（03-H-R3），严禁补默认值、严禁换汇、严禁失败回退 mock。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ecommerce_agent_platform.infrastructure.database.service import DataService
from ecommerce_agent_platform.infrastructure.erp.product_parser import (
    ErpProductParseError,
    parse_erp_product,
)


def enrich_product_research_from_erp(
    data_service: DataService,
    *,
    asins: list[str] | tuple[str, ...],
    sku_mapping: Mapping[str, str] | None,
    mode: str = "erp",
    use_cache: bool = True,
) -> dict[str, Any]:
    """按显式 ASIN -> 内部 SKU 映射读取 /api/v1/products 补充采购参数。"""
    mapping = {
        str(k).strip().upper(): str(v).strip()
        for k, v in (sku_mapping or {}).items()
        if str(k).strip() and str(v).strip()
    }
    enriched: dict[str, dict[str, Any]] = {}
    unmapped: list[str] = []
    sources: list[dict[str, Any]] = []

    for raw_asin in asins:
        asin = str(raw_asin or "").strip().upper()
        if not asin:
            continue
        sku_key = mapping.get(asin)
        if not sku_key:
            unmapped.append(asin)
            enriched[asin] = {
                "asin": asin,
                "sku_key": None,
                "status": "pending_verification",
                "reason_code": "unmapped_asin_no_internal_sku",
                "message": "缺少显式 ASIN→内部 SKU 映射，未把 ASIN 直接当作 SKU 查询 ERP。",
                "ready_for_replenishment": False,
            }
            continue
        env = data_service.read("products", {"sku_key": sku_key, "limit": 5, "offset": 0}, mode=mode, use_cache=use_cache)
        meta = env.get("meta") if isinstance(env.get("meta"), dict) else {}
        sources.append({
            "asin": asin,
            "sku_key": sku_key,
            "dataset": "products",
            "source": meta.get("source"),
            "status": env.get("status"),
            "completeness": meta.get("completeness"),
            "updated_at": meta.get("updated_at"),
            "from_cache": meta.get("from_cache", False),
            "freshness": meta.get("freshness"),
            "is_mock": bool(meta.get("is_mock")),
        })
        if env.get("status") == "error":
            enriched[asin] = {
                "asin": asin,
                "sku_key": sku_key,
                "status": "error",
                "reason_code": env.get("reason_code"),
                "message": env.get("message"),
                "ready_for_replenishment": False,
            }
            continue
        if meta.get("source") and "sales-orders" in str(meta.get("source")):
            enriched[asin] = {
                "asin": asin,
                "sku_key": sku_key,
                "status": "error",
                "reason_code": "erp_misrouted_endpoint",
                "message": "商品查询路径异常（误路由至 sales-orders），已拒绝使用。",
                "ready_for_replenishment": False,
            }
            continue
        items = env.get("data") if isinstance(env.get("data"), list) else []
        try:
            parsed = parse_erp_product({"items": items}, sku_key)
            enriched[asin] = {
                "asin": asin,
                "sku_key": parsed.sku,
                "status": "ok" if parsed.ready_for_replenishment else "pending_verification",
                "lead_time_days": parsed.lead_time_days,
                "moq": parsed.moq,
                "carton": parsed.carton,
                "unit_cost": format(parsed.unit_cost, "f") if parsed.unit_cost is not None else None,
                "currency": parsed.currency,
                "currency_status": parsed.currency_status,
                "field_issues": list(parsed.field_issues),
                "ready_for_replenishment": parsed.ready_for_replenishment,
                "source": meta.get("source"),
                "updated_at": meta.get("updated_at"),
                "from_cache": bool(meta.get("from_cache")),
                "freshness": meta.get("freshness"),
            }
        except ErpProductParseError as exc:
            enriched[asin] = {
                "asin": asin,
                "sku_key": sku_key,
                "status": "pending_verification",
                "reason_code": "erp_product_parse_issue",
                "message": str(exc),
                "ready_for_replenishment": False,
            }

    overall = "ok"
    if not enriched or unmapped or any(v.get("status") != "ok" for v in enriched.values()):
        overall = "pending_verification"
    if enriched and all(v.get("status") == "error" for v in enriched.values()):
        overall = "error"
    return {
        "status": overall,
        "mode": mode,
        "is_mock": mode == "mock",
        "items": enriched,
        "unmapped_asins": unmapped,
        "sources": sources,
    }
