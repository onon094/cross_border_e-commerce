from dataclasses import replace
from datetime import date

import pytest

from ecommerce_agent_platform.context.customer_service.application.knowledge import (
    find_conflicts,
    is_eligible,
    retrieve_hits,
    validate_citations,
    citation_for,
)
from ecommerce_agent_platform.context.customer_service.domain.models import CitationValidationError
from ecommerce_agent_platform.context.customer_service.infrastructure.fixture_loader import load_bundle


def test_acc045_only_active_published_applicable_entries_are_retrieved():
    bundle = load_bundle()
    hits = retrieve_hits(
        bundle.knowledge,
        as_of=date(2026, 12, 15),
        site="store-A",
        category="clothing",
        region="US",
        topics={"return_policy", "sizing"},
    )
    ids = {doc.doc_id for doc in hits}
    versions = {(doc.doc_id, doc.version) for doc in hits}
    assert ids == {"KB-RET-001", "KB-SIZE-003"}
    assert ("KB-RET-001", "v1") in versions
    assert ("KB-RET-001", "v2") not in versions
    filtered = {"KB-RET-DRAFT", "KB-RET-WITHDRAWN", "KB-RET-NOSTATUS", "KB-RET-FAKE-PUBLISHED", "KB-RET-WRONG-SITE", "KB-RET-EXPIRED"}
    assert ids.isdisjoint(filtered)


def test_status_is_exact_metadata_and_self_published_body_is_rejected():
    bundle = load_bundle()
    docs = {doc.doc_id: doc for doc in bundle.knowledge}
    for doc_id in ("KB-RET-DRAFT", "KB-RET-WITHDRAWN", "KB-RET-NOSTATUS", "KB-RET-FAKE-PUBLISHED"):
        doc = next(item for item in bundle.knowledge if item.doc_id == doc_id)
        assert not is_eligible(doc, as_of=date(2026, 12, 15), site="store-A", category="clothing", region="US")
    assert docs["KB-RET-001"].status == "published"


def test_conflicting_active_rules_are_returned_not_silently_prioritized():
    bundle = load_bundle()
    base = next(doc for doc in bundle.knowledge if doc.doc_id == "KB-RET-001" and doc.version == "v1")
    contradictory = replace(base, doc_id="KB-RET-CONFLICT", source="冲突测试规则", version="v9", rule_value="refund_without_verification")
    hits = retrieve_hits(
        (*bundle.knowledge, contradictory),
        as_of=date(2026, 12, 15),
        site="store-A",
        category="clothing",
        region="US",
        topics={"return_policy"},
    )
    conflicts = find_conflicts(hits)
    assert len(conflicts) == 1
    key, docs = conflicts[0]
    assert key == "unverified_refund_commitment"
    assert {doc.source for doc in docs} == {base.source, contradictory.source}


def test_citations_must_be_supported_by_same_hits_source_section_version_and_excerpt():
    bundle = load_bundle()
    hits = retrieve_hits(bundle.knowledge, as_of=date(2026, 12, 15), site="store-A", category="clothing", region="US", topics={"return_policy"})
    doc = hits[0]
    validate_citations([citation_for(doc)], hits)
    forged_excerpt = replace(citation_for(doc), evidence="政策保证 24 小时内到账")
    with pytest.raises(CitationValidationError):
        validate_citations([forged_excerpt], hits)
    wrong_version = replace(citation_for(doc), version="v99")
    with pytest.raises(CitationValidationError):
        validate_citations([wrong_version], hits)


def test_applicability_requires_current_date_site_category_and_region():
    bundle = load_bundle()
    doc = next(item for item in bundle.knowledge if item.doc_id == "KB-COMP-US-3C")
    assert is_eligible(doc, as_of=date(2026, 12, 15), site="store-A", category="3c", region="US")
    assert not is_eligible(doc, as_of=date(2026, 12, 15), site="store-B", category="3c", region="US")
    assert not is_eligible(doc, as_of=date(2026, 12, 15), site="store-A", category="3c", region="CA")
    assert not is_eligible(doc, as_of=date(2026, 12, 15), site="store-A", category="clothing", region="US")
