"""ERP /api/v1/products 单商品响应离线解析与字段映射（03-H-R3）。

契约依据：
- 《ERP接口测试记录.xlsx》（2026-12-11，`返回字段说明` 第 52–93 行、`接口说明` 第 82 行）：
  - 响应根节点为 dict，商品数组位于 `items[]`，SKU 字段为 `items[].sku`；
  - 字段：`procurement_lead_days`（integer，天）、`moq`（integer）、`default_carton_qty`（integer）、
    `cost`（number；顶层无 `currency` 字段，`official_attributes.currency` 需以真实响应核实）。
- 《02_replenishment_decision_parameters.md》（第 68–72 行）：
  - `procurement_lead_days` → `lead_time_days`
  - `moq` → `moq`
  - `default_carton_qty` → `carton`
  - `cost` → `unit_cost`（文档备注 CNY，但缺少响应币种证据时标记待核实，不得默认当作 CNY）。
- 工程约定：
  - 仅在 `items[]` 中精确且唯一命中目标 `sku` 时提取字段（禁止取第一条、模糊或大小写匹配）；
  - 缺失、null、非正或非法类型字段统一置 None 并在 `field_issues` 明确列出，严禁补默认值或换汇；
  - 成本使用 Decimal 精确解析；仅在币种明确为 CNY 且无冲突时 `ready_for_replenishment` 可为 True。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ecommerce_agent_platform.share.money import CURRENCY_CNY, to_decimal

_MISSING = object()


class ErpProductParseError(ValueError):
    """ERP 商品响应解析异常基类。"""


class ErpProductResponseError(ErpProductParseError):
    """响应结构非法或目标 SKU 参数无效。"""


class ErpProductNotFoundError(ErpProductParseError):
    """未找到与目标 SKU 精确匹配的记录。"""


class ErpProductAmbiguousError(ErpProductParseError):
    """存在多条与目标 SKU 精确匹配的记录，拒绝任意选取第一条。"""


@dataclass(frozen=True)
class ParsedErpProduct:
    """单件 ERP 商品解析结果（保留明确异常列表，绝不填充默认值）。"""

    sku: str
    lead_time_days: int | None
    moq: int | None
    carton: int | None
    unit_cost: Decimal | None
    currency: str | None
    currency_status: str
    field_issues: tuple[str, ...]
    ready_for_replenishment: bool


def _parse_positive_int_field(
    item: dict[str, Any],
    field_name: str,
    issues: list[str],
) -> int | None:
    """校验整数字段为严格正整数；缺失、null 或非法时记录原因并返回 None。"""
    raw = item.get(field_name, _MISSING)
    if raw is _MISSING:
        issues.append(f"{field_name} 缺失")
        return None
    if raw is None:
        issues.append(f"{field_name} 为 null")
        return None
    if type(raw) is not int or raw <= 0:
        issues.append(f"{field_name} 非严格正整数（实际：{raw!r}）")
        return None
    return raw


def _parse_positive_decimal_field(
    item: dict[str, Any],
    field_name: str,
    issues: list[str],
) -> Decimal | None:
    """使用 share.money.to_decimal 解析成本为有限正数 Decimal。"""
    raw = item.get(field_name, _MISSING)
    if raw is _MISSING:
        issues.append(f"{field_name} 缺失")
        return None
    if raw is None:
        issues.append(f"{field_name} 为 null")
        return None
    if isinstance(raw, str) and not raw.strip():
        issues.append(f"{field_name} 为空白字符串")
        return None
    try:
        value = to_decimal(raw)
    except ValueError:
        issues.append(f"{field_name} 非合法有限数值（实际：{raw!r}）")
        return None
    if value <= Decimal("0"):
        issues.append(f"{field_name} 必须为正数（实际：{value}）")
        return None
    return value


def _extract_non_blank_str(source: dict[str, Any], key: str) -> str | None:
    value = source.get(key)
    if type(value) is str and value.strip():
        return value.strip()
    return None


def _parse_currency(item: dict[str, Any], issues: list[str]) -> tuple[str | None, str]:
    """解析币种证据：仅支持明确一致的 CNY，缺失/空白/冲突标记待核实，非 CNY 禁止换汇。"""
    top_currency = _extract_non_blank_str(item, "currency")
    official_attrs = item.get("official_attributes")
    attr_currency = (
        _extract_non_blank_str(official_attrs, "currency")
        if isinstance(official_attrs, dict)
        else None
    )

    if top_currency is not None and attr_currency is not None and top_currency != attr_currency:
        issues.append(
            f"unit_cost 币种待核实：顶层 currency ({top_currency!r}) "
            f"与 official_attributes.currency ({attr_currency!r}) 不一致"
        )
        return None, "pending_verification"

    resolved = top_currency if top_currency is not None else attr_currency
    if resolved is None:
        issues.append("unit_cost 币种不明确（待核实），不得默认当作 CNY 使用")
        return None, "pending_verification"

    if resolved != CURRENCY_CNY:
        issues.append(f"unit_cost 币种为 {resolved!r}（非 CNY），禁止擅自换汇")
        return resolved, "non_cny"

    return resolved, "verified_cny"


def parse_erp_product(response_payload: Any, target_sku: str) -> ParsedErpProduct:
    """从 /api/v1/products 响应中精确唯一匹配目标 SKU 并完成四字段映射。"""
    if type(target_sku) is not str or not target_sku.strip():
        raise ErpProductResponseError(f"目标 SKU 必须为非空字符串（实际：{target_sku!r}）")

    if not isinstance(response_payload, dict):
        raise ErpProductResponseError("商品响应根节点必须为 JSON 对象（dict）")

    items = response_payload.get("items")
    if not isinstance(items, list):
        raise ErpProductResponseError("商品响应缺少有效的 items 列表")

    for index, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ErpProductResponseError(
                f"商品响应 items[{index}] 必须为对象（dict），实际为 {type(entry).__name__}"
            )

    matches = [
        entry for entry in items if type(entry.get("sku")) is str and entry.get("sku") == target_sku
    ]
    if not matches:
        raise ErpProductNotFoundError(f"未在商品响应中精确命中目标 SKU：{target_sku!r}")
    if len(matches) > 1:
        raise ErpProductAmbiguousError(
            f"商品响应中精确命中目标 SKU {target_sku!r} 共 {len(matches)} 条，拒绝任意选取第一条"
        )

    item = matches[0]
    issues: list[str] = []
    lead_time_days = _parse_positive_int_field(item, "procurement_lead_days", issues)
    moq = _parse_positive_int_field(item, "moq", issues)
    carton = _parse_positive_int_field(item, "default_carton_qty", issues)
    unit_cost = _parse_positive_decimal_field(item, "cost", issues)
    currency, currency_status = _parse_currency(item, issues)

    return ParsedErpProduct(
        sku=target_sku,
        lead_time_days=lead_time_days,
        moq=moq,
        carton=carton,
        unit_cost=unit_cost,
        currency=currency,
        currency_status=currency_status,
        field_issues=tuple(issues),
        ready_for_replenishment=not issues,
    )
