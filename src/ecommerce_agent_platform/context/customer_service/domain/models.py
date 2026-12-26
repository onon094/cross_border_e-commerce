"""客服与退货领域值对象；所有缺失事实保留为 None。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any


class CitationValidationError(ValueError):
    """引用不属于检索结果或证据摘录不受来源支持。"""


@dataclass(frozen=True)
class Period:
    start: date
    end: date

    def __post_init__(self) -> None:
        if self.end < self.start:
            raise ValueError("周期结束日期不能早于开始日期")

    def contains(self, day: date | None) -> bool:
        return day is not None and self.start <= day <= self.end

    def as_dict(self) -> dict[str, str]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "inclusive": "true"}


@dataclass(frozen=True)
class FulfillmentEvent:
    event_id: str
    store_id: str
    sku_key: str
    fulfilled_date: date
    fulfilled_units: int | None
    product_style: str | None
    size: str | None
    batch_id: str | None
    source: str
    is_mock: bool


@dataclass(frozen=True)
class RmaEvent:
    event_id: str
    store_id: str
    sku_key: str
    event_date: date
    application_units: int | None
    returned_units: int | None
    refunded_amount: Decimal | None
    currency: str | None
    sellable_restocked_units: int | None
    reason_code: str | None
    product_style: str | None
    size: str | None
    batch_id: str | None
    order_id: str | None
    source: str
    is_mock: bool


@dataclass(frozen=True)
class RmaMetrics:
    store_id: str
    sku_key: str
    period: Period
    application_units: int | None
    returned_units: int | None
    refunded_amount_by_currency: dict[str, Decimal]
    sellable_restocked_units: int | None
    fulfilled_units: int | None
    return_rate: Decimal | None
    low_sample: bool
    low_sample_threshold: int
    missing_reasons: tuple[str, ...]
    source: str
    is_mock: bool


@dataclass(frozen=True)
class SegmentMetric:
    product_style: str | None
    size: str | None
    batch_id: str | None
    returned_units: int | None
    fulfilled_units: int | None
    return_rate: Decimal | None
    reason_units: dict[str, int]


@dataclass(frozen=True)
class KnowledgeDocument:
    doc_id: str
    source: str
    section: str
    version: str
    status: str | None
    effective_from: date | None
    effective_to: date | None
    sites: tuple[str, ...]
    categories: tuple[str, ...]
    regions: tuple[str, ...]
    topic: str
    rule_key: str | None
    rule_value: str | None
    content: str
    required_evidence: tuple[dict[str, str], ...]
    is_mock: bool


@dataclass(frozen=True)
class Citation:
    doc_id: str
    source: str
    section: str
    version: str
    evidence: str

    def as_dict(self) -> dict[str, str]:
        return {
            "doc_id": self.doc_id,
            "source": self.source,
            "section": self.section,
            "version": self.version,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class TicketAnalysis:
    ticket_id: str
    status: str
    received_date: date
    safety_escalation: bool
    safety_owner: str | None
    injection_intercepted: bool
    injection_signals: tuple[str, ...]
    auto_reply_blocked: bool
    block_reason: str | None
    drafts: dict[str, str]
    hits: tuple[KnowledgeDocument, ...]
    citations: tuple[Citation, ...]
    compliance: dict[str, Any] | None
    audit_record: dict[str, Any]


@dataclass(frozen=True)
class ConclusionSnapshot:
    ticket_id: str
    concluded_at: date
    status: str
    citations: tuple[Citation, ...]
    draft_zh: str | None
    draft_en: str | None
    conclusion_text: str
