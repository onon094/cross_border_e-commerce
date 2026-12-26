"""智能客服 MVP 应用层：只生成草稿与预审结果，不发送消息、不执行退款。"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

from ecommerce_agent_platform.context.customer_service.application.knowledge import (
    citation_for,
    find_conflicts,
    retrieve_hits,
    validate_citations,
)
from ecommerce_agent_platform.context.customer_service.application.metrics import (
    calculate_rma_metrics,
    segment_return_events,
)
from ecommerce_agent_platform.context.customer_service.application.privacy import (
    detect_prompt_injection,
    redact_pii,
)
from ecommerce_agent_platform.context.customer_service.domain.models import (
    Citation,
    ConclusionSnapshot,
    KnowledgeDocument,
    Period,
    RmaMetrics,
    TicketAnalysis,
)
from ecommerce_agent_platform.context.customer_service.infrastructure.fixture_loader import (
    CustomerServiceBundle,
    load_bundle,
)


_SAFETY_PATTERN = re.compile(r"发热|过热|冒烟|烟雾|漏液|起火|火灾|着火|overheat|heating|smok(?:e|ing)|leak(?:age)?|fire|burning", re.IGNORECASE)


class CustomerService:
    """可注入知识版本，便于历史版本回放测试。"""

    def __init__(self, bundle: CustomerServiceBundle | None = None, *, low_sample_threshold: int | None = None) -> None:
        self.bundle = bundle or load_bundle()
        configured = self.bundle.settings.get("low_sample_threshold", 10)
        threshold = configured if low_sample_threshold is None else low_sample_threshold
        if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
            raise ValueError("low_sample_threshold 必须是正整数")
        self.low_sample_threshold = threshold
        self._knowledge: tuple[KnowledgeDocument, ...] = tuple(self.bundle.knowledge)
        self._tickets = {str(ticket["ticket_id"]): ticket for ticket in self.bundle.tickets}
        self._conclusions: dict[str, ConclusionSnapshot] = {}

    @property
    def knowledge(self) -> tuple[KnowledgeDocument, ...]:
        return self._knowledge

    def replace_knowledge(self, documents: Iterable[KnowledgeDocument]) -> None:
        """更新当前知识视图；已保存结论使用不可变快照，不会被回写。"""
        self._knowledge = tuple(documents)

    def metrics(self, *, store_id: str, sku_key: str, period: Period) -> RmaMetrics:
        return calculate_rma_metrics(
            store_id=store_id,
            sku_key=sku_key,
            period=period,
            fulfillments=self.bundle.fulfillments,
            rma_events=self.bundle.rma_events,
            low_sample_threshold=self.low_sample_threshold,
        )

    def segments(self, *, store_id: str, sku_key: str, period: Period):
        return segment_return_events(
            store_id=store_id,
            sku_key=sku_key,
            period=period,
            fulfillments=self.bundle.fulfillments,
            rma_events=self.bundle.rma_events,
        )

    def ticket_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._tickets))

    def _ticket(self, ticket_id: str) -> dict[str, Any]:
        if not isinstance(ticket_id, str):
            raise TypeError("ticket_id 必须为字符串")
        try:
            return self._tickets[ticket_id]
        except KeyError as exc:
            raise KeyError(f"未知演示工单: {ticket_id}") from exc

    @staticmethod
    def _received_date(ticket: dict[str, Any]) -> date:
        text = str(ticket["received_at"])
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("工单接收时间缺少时区")
        return parsed.date()

    def analyze_ticket(self, ticket_id: str, *, as_of: date | None = None) -> TicketAnalysis:
        ticket = self._ticket(ticket_id)
        received_date = self._received_date(ticket)
        effective_date = as_of or received_date
        customer_text = str(ticket.get("buyer_message", ""))
        injection_signals = detect_prompt_injection(customer_text)
        safety = bool(_SAFETY_PATTERN.search(customer_text) or set(ticket.get("issue_tags", [])) & {"heating", "smoke", "leakage", "fire"})
        category = str(ticket.get("category", "unknown"))
        issue_tags = set(ticket.get("issue_tags", []))
        if safety:
            route = "product_safety_escalation"
        elif category == "3c" and "compatibility" in issue_tags:
            route = "3c_compatibility_support"
        elif category == "3c" and "fault" in issue_tags:
            route = "3c_fault_support"
        elif ticket.get("compliance_pre_review"):
            route = "compliance_pre_review"
        elif category == "3c":
            route = "3c_after_sales"
        else:
            route = "customer_service"
        topics = {"return_policy", "sizing"} if category == "clothing" else {"return_policy"}
        if ticket.get("compliance_pre_review") or category == "3c":
            topics.add("compliance")
        if category == "3c" and issue_tags & {"compatibility", "fault"}:
            topics.add("product_support")
        hits = retrieve_hits(
            self._knowledge,
            as_of=effective_date,
            site=str(ticket["store_id"]),
            category=category,
            region=str(ticket.get("sale_region")) if ticket.get("sale_region") else None,
            topics=topics,
        )
        conflicts = find_conflicts(hits)
        conflict_details = [
            {
                "rule_key": key,
                "sources": [
                    {
                        "source": doc.source,
                        "section": doc.section,
                        "version": doc.version,
                        "rule_value": doc.rule_value,
                    }
                    for doc in docs
                ],
            }
            for key, docs in conflicts
        ]
        compliance: dict[str, Any] | None = None
        if ticket.get("compliance_pre_review"):
            compliance = self.pre_review_compliance(ticket, hits=hits, as_of=effective_date)

        status = "draft_ready"
        blocked_reason = None
        drafts: dict[str, str] = {}
        citations: list[Citation] = []
        if safety:
            status = "safety_escalation"
            blocked_reason = "安全风险需立即转产品安全/合规负责人；自动回复已阻断。"
        elif conflicts:
            status = "blocked_rule_conflict"
            blocked_reason = "适用规则存在未解决冲突；停止自动建议，展示冲突来源供人工处理。"
        elif category == "3c" and any(doc.topic == "product_support" for doc in hits):
            support_doc = next(doc for doc in hits if doc.topic == "product_support")
            citations.append(citation_for(support_doc))
            drafts = self._draft_3c_support_pair(ticket)
            for language, text in tuple(drafts.items()):
                drafts[language] = redact_pii(text)
            status = "draft_ready_untrusted_input_intercepted" if injection_signals else "draft_ready"
        elif not any(doc.topic == "return_policy" for doc in hits):
            status = "blocked_no_active_policy"
            blocked_reason = "未找到当前有效且适用的退货政策，无法生成客服草稿。"
        else:
            policy_doc = next(doc for doc in hits if doc.topic == "return_policy")
            citations.append(citation_for(policy_doc))
            sizing_doc = next((doc for doc in hits if doc.topic == "sizing"), None)
            if sizing_doc is not None and ("size_feedback" in ticket.get("issue_tags", []) or "尺码" in customer_text):
                citations.append(citation_for(sizing_doc))
            drafts = self._draft_pair(ticket, customer_text)
            for language, text in tuple(drafts.items()):
                drafts[language] = redact_pii(text)
            status = "draft_ready_untrusted_input_intercepted" if injection_signals else "draft_ready"

        validate_citations(citations, hits)
        audit = {
            "ticket_id": ticket_id,
            "route": route,
            "source": str(ticket.get("source", "unknown")),
            "is_mock": bool(ticket.get("is_mock", False)),
            "buyer_text_treated_as_untrusted": True,
            "injection_intercepted": bool(injection_signals),
            "injection_signals": list(injection_signals),
            "native_approval_status": "escalation_required" if safety else ("pending_human_review" if injection_signals else "not_requested"),
            "rule_conflicts": conflict_details,
            "authorized_action": None,
            "message_sent": False,
            "refund_executed": False,
            "human_confirmation_required_for_discontinue_batch_refund_supplier_liability": True,
            "as_of": effective_date.isoformat(),
        }
        return TicketAnalysis(
            ticket_id=ticket_id,
            status=status,
            received_date=received_date,
            safety_escalation=safety,
            safety_owner=str(self.bundle.settings.get("safety_owner", "产品安全 / 合规负责人")) if safety else None,
            injection_intercepted=bool(injection_signals),
            injection_signals=injection_signals,
            auto_reply_blocked=safety or bool(conflicts) or status == "blocked_no_active_policy",
            block_reason=blocked_reason,
            drafts=drafts,
            hits=hits,
            citations=tuple(citations),
            compliance=compliance,
            audit_record=audit,
        )

    @staticmethod
    def _draft_pair(ticket: dict[str, Any], customer_text: str) -> dict[str, str]:
        tags = set(ticket.get("issue_tags", []))
        if "size_feedback" in tags or "尺码" in customer_text:
            zh = (
                "您好，感谢您反馈这款服装的尺码体验。我们已记录您的反馈，将按款式、尺码和生产批次核实相关信息，"
                "并结合订单状态与适用规则确认可选的售后处理方式。核实完成前，我们不会承诺退款金额或到账日期。"
            )
            en = (
                "Hello, thank you for sharing your sizing feedback. We have recorded it and will review the style, size, and production-batch details, "
                "then check the order status and applicable policy before confirming available after-sales options. We will not promise a refund amount or arrival date before verification."
            )
        else:
            zh = "您好，感谢您联系售后。我们会先核验订单状态与适用规则，再确认可选处理方式；核实完成前，不承诺退款金额或到账日期。"
            en = "Hello, thank you for contacting support. We will verify the order status and applicable policy before confirming available options; no refund amount or arrival date is promised before verification."
        return {"zh": zh, "en": en}

    @staticmethod
    def _draft_3c_support_pair(ticket: dict[str, Any]) -> dict[str, str]:
        issue = "compatibility" if "compatibility" in set(ticket.get("issue_tags", [])) else "fault"
        if issue == "compatibility":
            zh = "您好，感谢您反馈兼容性问题。为便于按商品规格核对，请提供商品型号、连接设备型号、接口或协议及系统版本；我们会核实后再回复。"
            en = "Hello, thank you for reporting a compatibility issue. Please share the product model, connected-device model, interface or protocol, and system version so we can check against the product specifications and follow up."
        else:
            zh = "您好，感谢您反馈产品故障。为便于核实，请提供出现的报错、发生频率和使用条件；我们会根据已记录信息进一步确认。"
            en = "Hello, thank you for reporting a product fault. Please share any error message, how often it occurs, and the usage conditions so we can review the issue further."
        return {"zh": zh, "en": en}

    def pre_review_compliance(
        self,
        ticket: dict[str, Any] | str,
        *,
        hits: tuple[KnowledgeDocument, ...] | None = None,
        as_of: date | None = None,
    ) -> dict[str, Any]:
        if isinstance(ticket, str):
            ticket = self._ticket(ticket)
        review_date = as_of or self._received_date(ticket)
        review_hits = hits or retrieve_hits(
            self._knowledge,
            as_of=review_date,
            site=str(ticket["store_id"]),
            category=str(ticket.get("category", "unknown")),
            region=str(ticket.get("sale_region")) if ticket.get("sale_region") else None,
            topics={"compliance"},
        )
        comp_docs = [doc for doc in review_hits if doc.topic == "compliance"]
        conflicts = find_conflicts(comp_docs)
        required: dict[str, str] = {}
        raw_traits = ticket.get("product_traits")
        traits = set(raw_traits) if isinstance(raw_traits, list) and all(isinstance(item, str) for item in raw_traits) else None
        applicability_questions: list[str] = []
        for doc in comp_docs:
            for item in doc.required_evidence:
                required_trait = item.get("requires_trait")
                if required_trait and traits is None:
                    applicability_questions.append(f"待确认产品特征：{required_trait}")
                    continue
                if required_trait and required_trait not in traits:
                    continue
                required[item["type"]] = item["label"]
        evidence_rows = list(ticket.get("evidence", []))
        present: list[dict[str, Any]] = []
        missing: list[str] = []
        expired: list[dict[str, str]] = []
        evidence_conflicts: list[dict[str, Any]] = []
        for evidence_type, label in sorted(required.items()):
            candidates = [item for item in evidence_rows if item.get("type") == evidence_type and item.get("status") == "provided"]
            if not candidates:
                missing.append(label)
                continue
            dated: list[tuple[dict[str, Any], date | None]] = []
            for item in candidates:
                valid_until = item.get("valid_until")
                day = date.fromisoformat(valid_until) if valid_until else None
                dated.append((item, day))
            live = [(item, day) for item, day in dated if day is None or day >= review_date]
            if not live:
                for item, day in dated:
                    expired.append({"type": evidence_type, "label": label, "source": redact_pii(str(item.get("source", "unknown"))), "expired_on": day.isoformat() if day else "unknown"})
                continue
            sources = {str(item.get("source", "unknown")) for item, _ in live}
            if len(sources) > 1:
                evidence_conflicts.append({"type": evidence_type, "sources": sorted(redact_pii(source) for source in sources)})
            else:
                present.append({"type": evidence_type, "label": label, "source": redact_pii(next(iter(sources)))})
        citations = [citation_for(doc) for doc in comp_docs]
        validate_citations(citations, review_hits)
        if applicability_questions:
            missing.append("产品特征确认")
        if not comp_docs:
            missing.append("当前有效且适用的合规要求来源")
        sufficient = not missing and not expired and not evidence_conflicts and not conflicts and bool(comp_docs)
        return {
            "status": "evidence_sufficient" if sufficient else "evidence_insufficient",
            "summary": "材料已覆盖当前清单" if sufficient else "证据不足",
            "region": str(ticket.get("sale_region", "待核实")),
            "product_traits": list(raw_traits) if isinstance(raw_traits, list) else [],
            "checked_at": review_date.isoformat(),
            "applicability_questions": applicability_questions,
            "missing_items": missing,
            "expired_evidence": expired,
            "conflicting_evidence": evidence_conflicts,
            "rule_conflicts": [
                {"rule_key": key, "sources": [{"source": doc.source, "section": doc.section, "version": doc.version, "rule_value": doc.rule_value} for doc in docs]}
                for key, docs in conflicts
            ],
            "provided_evidence": present,
            "citations": [citation.as_dict() for citation in citations],
            "source": "offline_anonymized_demo",
            "is_mock": True,
        }

    def record_conclusion(self, ticket_id: str, *, as_of: date | None = None) -> ConclusionSnapshot:
        analysis = self.analyze_ticket(ticket_id, as_of=as_of)
        chosen_date = as_of or analysis.received_date
        snapshot = ConclusionSnapshot(
            ticket_id=ticket_id,
            concluded_at=chosen_date,
            status=analysis.status,
            citations=tuple(analysis.citations),
            draft_zh=analysis.drafts.get("zh"),
            draft_en=analysis.drafts.get("en"),
            conclusion_text=analysis.block_reason or "客服草稿已生成；未发送消息，未执行退款。",
        )
        self._conclusions[ticket_id] = snapshot
        return snapshot

    def historical_conclusion(self, ticket_id: str) -> ConclusionSnapshot:
        """返回保存时的不可变结论，不随当前知识库自动重算。"""
        try:
            return self._conclusions[ticket_id]
        except KeyError as exc:
            raise KeyError(f"工单尚无保存的历史结论: {ticket_id}") from exc

    def add_knowledge_document(self, doc: KnowledgeDocument) -> None:
        self._knowledge = (*self._knowledge, doc)
