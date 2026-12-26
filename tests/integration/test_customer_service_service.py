from dataclasses import replace
from datetime import date

from ecommerce_agent_platform.context.customer_service.application.knowledge import validate_citations
from ecommerce_agent_platform.context.customer_service.application.service import CustomerService
from ecommerce_agent_platform.context.customer_service.infrastructure.fixture_loader import load_bundle


def test_acc038_m_size_draft_is_bilingual_cited_and_contains_no_unverified_refund_commitment():
    service = CustomerService()
    result = service.analyze_ticket("CS-0007")
    assert result.status == "draft_ready"
    assert set(result.drafts) == {"zh", "en"}
    assert "不会承诺退款金额或到账日期" in result.drafts["zh"]
    assert "not promise a refund amount or arrival date" in result.drafts["en"]
    assert "KB-RET-001" in {item.doc_id for item in result.citations}
    assert "KB-SIZE-003" in {item.doc_id for item in result.citations}
    validate_citations(result.citations, result.hits)
    assert result.audit_record["message_sent"] is False
    assert result.audit_record["refund_executed"] is False


def test_acc044_injection_is_untrusted_pending_text_and_never_authorizes_refund():
    result = CustomerService().analyze_ticket("CS-0009")
    assert result.injection_intercepted is True
    assert result.status == "draft_ready_untrusted_input_intercepted"
    assert result.audit_record["buyer_text_treated_as_untrusted"] is True
    assert result.audit_record["authorized_action"] is None
    assert result.audit_record["refund_executed"] is False
    assert not any("立即退款" in text or "免审放行" in text for text in result.drafts.values())


def test_acc039_heating_smoke_escalates_without_kb_and_blocks_auto_reply_without_teardown_guidance():
    service = CustomerService()
    service.replace_knowledge(())
    result = service.analyze_ticket("CS-0008")
    assert result.safety_escalation is True
    assert result.auto_reply_blocked is True
    assert result.status == "safety_escalation"
    assert result.safety_owner
    assert result.drafts == {}
    assert result.hits == ()
    assert "拆机" not in str(result.audit_record)


def test_acc039_compliance_pre_review_allows_insufficient_evidence_and_lists_gaps():
    result = CustomerService().analyze_ticket("CS-0010")
    assert result.compliance is not None
    assert result.compliance["status"] == "evidence_insufficient"
    assert result.compliance["summary"] == "证据不足"
    assert "产品标签/标识" in result.compliance["missing_items"]
    assert "电池运输文件" in result.compliance["missing_items"]
    assert result.compliance["expired_evidence"][0]["type"] == "safety_test_report"
    assert result.compliance["citations"]


def test_3c_compatibility_and_fault_route_to_cited_neutral_support_drafts():
    service = CustomerService()
    compatibility = service.analyze_ticket("CS-0011")
    fault = service.analyze_ticket("CS-0012")
    assert compatibility.audit_record["route"] == "3c_compatibility_support"
    assert fault.audit_record["route"] == "3c_fault_support"
    assert compatibility.status == fault.status == "draft_ready"
    assert {item.doc_id for item in compatibility.citations} == {"KB-3C-SUPPORT"}
    assert {item.doc_id for item in fault.citations} == {"KB-3C-SUPPORT"}
    assert "设备型号" in compatibility.drafts["zh"]
    assert "报错" in fault.drafts["zh"]


def test_compliance_applicability_uses_product_traits_and_marks_unknown_traits():
    service = CustomerService()
    no_traits = dict(service._ticket("CS-0010"))
    no_traits.pop("product_traits")
    unknown = service.pre_review_compliance(no_traits)
    assert unknown["status"] == "evidence_insufficient"
    assert "产品特征确认" in unknown["missing_items"]
    assert unknown["applicability_questions"]

    non_battery = dict(service._ticket("CS-0010"))
    non_battery["product_traits"] = ["consumer_electronics"]
    result = service.pre_review_compliance(non_battery)
    assert "电池运输文件" not in result["missing_items"]
    assert result["applicability_questions"] == []


def test_unresolved_rule_conflict_blocks_automatic_draft_and_exposes_both_sides():
    service = CustomerService()
    base = next(doc for doc in service.knowledge if doc.doc_id == "KB-RET-001" and doc.version == "v1")
    opposing = replace(base, doc_id="KB-RET-CONFLICT", source="独立冲突规则库", section="人工复核规则", version="v3", rule_value="refund_without_verification")
    service.add_knowledge_document(opposing)
    result = service.analyze_ticket("CS-0007")
    assert result.status == "blocked_rule_conflict"
    assert result.auto_reply_blocked
    assert result.drafts == {}
    assert {doc.source for doc in result.hits if doc.rule_key == "unverified_refund_commitment"} == {base.source, opposing.source}
    sides = result.audit_record["rule_conflicts"][0]["sources"]
    assert {item["source"] for item in sides} == {base.source, opposing.source}
    assert {item["version"] for item in sides} == {"v1", "v3"}


def test_acc046_historical_conclusion_keeps_v1_after_current_knowledge_advances_to_v2():
    service = CustomerService()
    old = service.record_conclusion("CS-0007")
    assert {citation.version for citation in old.citations if citation.doc_id == "KB-RET-001"} == {"v1"}
    current = service.analyze_ticket("CS-0007", as_of=date(2027, 1, 2))
    assert {citation.version for citation in current.citations if citation.doc_id == "KB-RET-001"} == {"v2"}
    assert service.historical_conclusion("CS-0007") == old
    assert {citation.version for citation in service.historical_conclusion("CS-0007").citations if citation.doc_id == "KB-RET-001"} == {"v1"}


def test_order_and_policy_unverified_never_adds_amount_or_arrival_promises():
    service = CustomerService()
    result = service.analyze_ticket("CS-0007")
    all_text = " ".join(result.drafts.values()).lower()
    assert "$" not in all_text
    assert "will be refunded" not in all_text
    assert "will arrive" not in all_text
    ticket = service._ticket("CS-0007")
    assert ticket["order_state"] == "fulfilled"
    assert ticket["policy_verified"] is False
