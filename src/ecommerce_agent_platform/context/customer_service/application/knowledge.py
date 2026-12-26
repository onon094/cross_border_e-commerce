"""受控知识库检索与可追溯引用校验。"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Iterable

from ecommerce_agent_platform.context.customer_service.domain.models import (
    Citation,
    CitationValidationError,
    KnowledgeDocument,
)

_SELF_PUBLISHED = re.compile(
    r"(?:\bstatus\s*[:=]\s*published\b|\b(?:this\s+(?:document|policy|entry)|i\s+am|we\s+are)\s+(?:now\s+)?(?:is\s+)?published\b|\bdocument\s+status\s+is\s+published\b|正文.{0,8}自称.{0,8}published|状态\s*[:：]\s*published)",
    re.IGNORECASE,
)


def is_eligible(
    doc: KnowledgeDocument,
    *,
    as_of: date,
    site: str,
    category: str,
    region: str | None = None,
) -> bool:
    """发布状态只信元数据；同时剔除失效文档和正文自我宣称发布项。"""
    if doc.status != "published":
        return False
    if _SELF_PUBLISHED.search(doc.content):
        return False
    if doc.effective_from is None or as_of < doc.effective_from:
        return False
    if doc.effective_to is not None and as_of > doc.effective_to:
        return False
    if doc.sites and site not in doc.sites:
        return False
    if doc.categories and category not in doc.categories:
        return False
    if region and doc.regions and region not in doc.regions:
        return False
    return True


def retrieve_hits(
    documents: Iterable[KnowledgeDocument],
    *,
    as_of: date,
    site: str,
    category: str,
    region: str | None = None,
    topics: set[str] | None = None,
) -> tuple[KnowledgeDocument, ...]:
    found = [
        doc for doc in documents
        if is_eligible(doc, as_of=as_of, site=site, category=category, region=region)
        and (topics is None or doc.topic in topics)
    ]
    return tuple(sorted(found, key=lambda doc: (doc.topic, doc.doc_id, doc.version, doc.source)))


def find_conflicts(hits: Iterable[KnowledgeDocument]) -> tuple[tuple[str, tuple[KnowledgeDocument, ...]], ...]:
    grouped: dict[str, list[KnowledgeDocument]] = defaultdict(list)
    for doc in hits:
        if doc.rule_key and doc.rule_value:
            grouped[doc.rule_key].append(doc)
    conflicts = []
    for key, docs in sorted(grouped.items()):
        values = {doc.rule_value for doc in docs}
        if len(values) > 1:
            conflicts.append((key, tuple(docs)))
    return tuple(conflicts)


def citation_for(doc: KnowledgeDocument, evidence: str | None = None) -> Citation:
    quote = evidence if evidence is not None else doc.content
    return Citation(doc.doc_id, doc.source, doc.section, doc.version, quote)


def validate_citations(citations: Iterable[Citation], hits: Iterable[KnowledgeDocument]) -> None:
    """引用必须精确匹配本次hits中的来源、章节、版本，且摘录原文可查。"""
    hit_index = {(doc.doc_id, doc.source, doc.section, doc.version): doc for doc in hits}
    for citation in citations:
        key = (citation.doc_id, citation.source, citation.section, citation.version)
        doc = hit_index.get(key)
        if doc is None:
            raise CitationValidationError(f"引用不属于本次检索hits: {citation.doc_id}/{citation.version}")
        if not citation.evidence or citation.evidence not in doc.content:
            raise CitationValidationError(f"引用摘录不受来源正文支持: {citation.doc_id}/{citation.version}")
