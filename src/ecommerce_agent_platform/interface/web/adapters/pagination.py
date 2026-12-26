"""limit/offset 分页。未读完的结果标记为 partial。"""

from __future__ import annotations

from typing import Any

DEFAULT_LIMIT = 100
MAX_LIMIT = 200


def parse_limit(value: Any, default: int = DEFAULT_LIMIT) -> int:
    if value in (None, ""):
        return default
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit 必须是整数") from exc
    if limit < 1:
        raise ValueError("limit 必须 >= 1")
    return min(limit, MAX_LIMIT)


def parse_offset(value: Any) -> int:
    if value in (None, ""):
        return 0
    try:
        offset = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("offset 必须是整数") from exc
    if offset < 0:
        raise ValueError("offset 必须 >= 0")
    return offset


def page_completeness(*, total: int | None, offset: int, returned: int, limit: int) -> str:
    if total is None:
        return "partial" if returned >= limit else "complete"
    if offset + returned < total:
        return "partial"
    return "complete"


def require_sales_order_filter(filters: dict[str, Any]) -> str | None:
    if filters.get("store_id") or filters.get("sku_key") or filters.get("start_date") or filters.get("end_date") or filters.get("order_id"):
        return None
    return "销售订单约 115 万条，必须按 store_id、sku_key 或日期筛选后再读取"
