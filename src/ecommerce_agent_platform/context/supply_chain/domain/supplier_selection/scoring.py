"""FR-025 供应商加权评分与排序（领域层纯函数）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》§8.2.7、§9.2.2：
  - 先复用 02-C 的合规过滤函数剔除不合规供应商，再基于合规集合计算归一化基准；
  - 权重：价格 40%、交期 30%、质量 20%、MOQ 10%；
  - 无质量下降备注得 100 分，有非空白质量备注得 60 分；
  - 价格分 = 最低合规价格 ÷ 当前价格 × 100；
  - 交期分 = 最短合规交期 ÷ 当前交期 × 100；
  - MOQ 分 = 最低合规 MOQ ÷ 当前 MOQ × 100；
  - 综合得分 = 价格分×0.4 + 交期分×0.3 + 质量分×0.2 + MOQ分×0.1；
- 工程约定：
  - 全程使用 Decimal 计算，排序前不舍入；
  - 按综合得分降序排列，同分保持输入原有相对顺序；
  - 价格、交期、MOQ 须为有限正数，缺失或非法时明确报错并指出供应商和字段；
  - 无合规供应商时返回空列表，不修改原始输入；
  - 不包含 FR-026 推荐理由或任何外部系统逻辑。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.compliance_filter import (
    filter_compliant_suppliers,
)
from ecommerce_agent_platform.share.money import to_decimal

PRICE_WEIGHT = Decimal("0.4")
LEAD_TIME_WEIGHT = Decimal("0.3")
QUALITY_WEIGHT = Decimal("0.2")
MOQ_WEIGHT = Decimal("0.1")

HUNDRED = Decimal("100")
QUALITY_SCORE_NORMAL = Decimal("100")
QUALITY_SCORE_DEGRADED = Decimal("60")

_MISSING = object()


@dataclass(frozen=True)
class SupplierScoringCandidate:
    """供 FR-025 加权评分使用的最小候选供应商结构。"""

    supplier_id: str
    price: Decimal | int | float | str | None = None
    lead_time_days: Decimal | int | float | str | None = None
    moq: Decimal | int | float | str | None = None
    compliance: str | None = None
    quality_note: str | None = None


@dataclass(frozen=True)
class SupplierScoreResult:
    """单个合规供应商的四维得分与综合得分。"""

    supplier_id: str
    price_score: Decimal
    lead_time_score: Decimal
    quality_score: Decimal
    moq_score: Decimal
    total_score: Decimal


@dataclass(frozen=True)
class _ParsedSupplierMetrics:
    supplier_id: str
    price: Decimal
    lead_time_days: Decimal
    moq: Decimal
    quality_score: Decimal


def _read_field(candidate: Any, field_name: str) -> Any:
    """从映射字典或对象属性读取字段；缺失时返回哨兵对象。"""
    if isinstance(candidate, Mapping):
        return candidate.get(field_name, _MISSING)
    return getattr(candidate, field_name, _MISSING)


def _parse_supplier_id(candidate: Any) -> str:
    """读取并校验合规供应商标识（须为非空字符串）。"""
    raw = _read_field(candidate, "supplier_id")
    if raw is _MISSING or raw is None:
        raise ValueError("合规供应商缺少字段 supplier_id")
    if type(raw) is not str or not raw.strip():
        raise ValueError(f"合规供应商字段 supplier_id 必须为非空字符串，实际为 {raw!r}")
    return raw


def _parse_positive_decimal(supplier_id: str, field_name: str, raw: Any) -> Decimal:
    """校验价格/交期/MOQ 为有限正数，失败时明确指出供应商与字段名。"""
    if raw is _MISSING:
        raise ValueError(f"供应商 {supplier_id} 缺少字段 {field_name}")
    if raw is None:
        raise ValueError(f"供应商 {supplier_id} 字段 {field_name} 缺失（为 None）")
    if isinstance(raw, str) and not raw.strip():
        raise ValueError(f"供应商 {supplier_id} 字段 {field_name} 缺失（为空白）")

    try:
        value = to_decimal(raw)
    except ValueError as exc:
        raise ValueError(f"供应商 {supplier_id} 字段 {field_name} 非法或非有限: {raw!r}") from exc

    if value <= Decimal("0"):
        raise ValueError(f"供应商 {supplier_id} 字段 {field_name} 必须为正数，实际为 {value}")
    return value


def _parse_quality_score(supplier_id: str, raw_note: Any) -> Decimal:
    """按需求书 §8.2.7.4 与 §9.2.2：无备注（缺键/None/纯空白）得 100，有备注得 60。"""
    if raw_note is _MISSING or raw_note is None:
        return QUALITY_SCORE_NORMAL
    if type(raw_note) is not str:
        raise ValueError(
            f"供应商 {supplier_id} 字段 quality_note 必须为字符串或空值，实际为 {raw_note!r}"
        )
    return QUALITY_SCORE_DEGRADED if raw_note.strip() else QUALITY_SCORE_NORMAL


def score_and_rank_suppliers(candidates: Sequence[Any]) -> list[SupplierScoreResult]:
    """先合规过滤再执行四维加权评分，按综合得分降序返回（同分保持输入顺序）。"""
    # 严格复用 02-C 合规过滤函数，不合规记录不得参与归一化最优值计算。
    compliant_candidates = filter_compliant_suppliers(candidates)
    if not compliant_candidates:
        return []

    parsed_rows: list[_ParsedSupplierMetrics] = []
    for candidate in compliant_candidates:
        supplier_id = _parse_supplier_id(candidate)
        price = _parse_positive_decimal(supplier_id, "price", _read_field(candidate, "price"))
        lead_time_days = _parse_positive_decimal(
            supplier_id, "lead_time_days", _read_field(candidate, "lead_time_days")
        )
        moq = _parse_positive_decimal(supplier_id, "moq", _read_field(candidate, "moq"))
        quality_score = _parse_quality_score(supplier_id, _read_field(candidate, "quality_note"))
        parsed_rows.append(
            _ParsedSupplierMetrics(
                supplier_id=supplier_id,
                price=price,
                lead_time_days=lead_time_days,
                moq=moq,
                quality_score=quality_score,
            )
        )

    min_price = min(row.price for row in parsed_rows)
    min_lead_time = min(row.lead_time_days for row in parsed_rows)
    min_moq = min(row.moq for row in parsed_rows)

    results: list[SupplierScoreResult] = []
    for row in parsed_rows:
        price_score = (min_price / row.price) * HUNDRED
        lead_time_score = (min_lead_time / row.lead_time_days) * HUNDRED
        moq_score = (min_moq / row.moq) * HUNDRED
        total_score = (
            price_score * PRICE_WEIGHT
            + lead_time_score * LEAD_TIME_WEIGHT
            + row.quality_score * QUALITY_WEIGHT
            + moq_score * MOQ_WEIGHT
        )
        results.append(
            SupplierScoreResult(
                supplier_id=row.supplier_id,
                price_score=price_score,
                lead_time_score=lead_time_score,
                quality_score=row.quality_score,
                moq_score=moq_score,
                total_score=total_score,
            )
        )

    # Python Timsort 为稳定排序：综合得分相同时严格保留原始输入顺序。
    results.sort(key=lambda item: item.total_score, reverse=True)
    return results
