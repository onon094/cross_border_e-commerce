"""Public data contracts shared with the chat UI."""
from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping


def json_safe(value: Any) -> Any:
    """Convert business result objects to JSON-safe values without rounding money."""
    if is_dataclass(value):
        return {key: json_safe(item) for key, item in asdict(value).items()}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return json_safe(value.to_dict())
    return str(value)


@dataclass(frozen=True)
class ToolTrace:
    """One allowlisted tool call and its UI-visible audit metadata."""

    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    status: str
    result: Any
    sources: tuple[dict[str, Any], ...]
    updated_at: str
    approval_status: str
    mode: str

    def to_dict(self) -> dict[str, Any]:
        normalized_sources = []
        for source in self.sources:
            item = dict(source)
            if "name" not in item:
                item["name"] = item.get("label", item.get("source", ""))
            normalized_sources.append(item)
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "name": self.tool_name,
            "arguments": json_safe(self.arguments),
            "status": self.status,
            "result": json_safe(self.result),
            "sources": json_safe(normalized_sources),
            "updated_at": self.updated_at,
            "approval_status": self.approval_status,
            "mode": self.mode,
        }


@dataclass(frozen=True)
class AgentResponse:
    """One user-facing agent turn, ready for JSON serialization by the UI."""

    status: str
    text: str
    tool_calls: tuple[ToolTrace, ...] = ()
    missing_fields: tuple[str, ...] = ()
    source: str = "deepseek"
    updated_at: str = ""
    approval_status: str = "not_requested"
    mode: str = "live"
    error_code: str | None = None
    conversation_id: str | None = None
    real_model_succeeded: bool = False
    answer_verified: bool | None = None
    answer_source: str | None = None
    verified_comparison: dict[str, Any] | None = None
    verification_error_categories: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        calls = [call.to_dict() for call in self.tool_calls]
        result_cards = []
        sources: list[dict[str, Any]] = []
        for call in calls:
            call_sources = call["sources"]
            sources.extend(call_sources)
            res = call["result"] if isinstance(call["result"], dict) else {}
            res_meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
            card_missing: list[str] = []
            for item in list(res.get("missing_fields") or []) + list(res_meta.get("missing_fields") or []):
                text = str(item)
                if text and text not in card_missing:
                    card_missing.append(text)
            raw_comp = res_meta.get("completeness")
            card_completeness = (
                raw_comp
                if raw_comp in {"complete", "partial", "missing"}
                else ("complete" if call["status"] in {"success", "suggestion_only"} else "partial")
            )
            card: dict[str, Any] = {
                "title": call["tool_name"],
                "status": call["status"],
                "result": call["result"],
                "fields": call["result"],
                "meta": res_meta,
                "missing_fields": card_missing,
                "sources": call_sources,
                "updated_at": call["updated_at"],
                "completeness": card_completeness,
                "approval_status": call["approval_status"],
                "is_mock": call["mode"] == "mock" or any(item.get("is_mock") is True for item in call_sources),
                "mode": call["mode"],
            }
            if res.get("reason_code"):
                card["reason_code"] = res["reason_code"]
            if isinstance(res.get("fetched_range"), dict):
                card["fetched_range"] = res["fetched_range"]
            if "catalog_empty" in res:
                card["catalog_empty"] = res["catalog_empty"]
            result_cards.append(card)
        completeness = "partial" if self.missing_fields or self.error_code else "complete"
        payload = {
            "status": self.status,
            "text": self.text,
            "reply": self.text,
            "message": self.text,
            "tool_calls": calls,
            "tools": calls,
            "result_cards": result_cards,
            "sources": sources,
            "missing_fields": list(self.missing_fields),
            "follow_up_question": self.text if self.status == "clarification_needed" else None,
            "source": self.source,
            "updated_at": self.updated_at,
            "completeness": completeness,
            "approval_status": self.approval_status,
            "is_mock": self.mode == "mock",
            "mode": self.mode,
            "error_code": self.error_code,
            "conversation_id": self.conversation_id,
            "real_model_succeeded": self.real_model_succeeded,
        }
        if self.error_code:
            payload["error"] = self.error_code
        if self.answer_verified is not None:
            payload["answer_verified"] = self.answer_verified
        if self.answer_source is not None:
            payload["answer_source"] = self.answer_source
        if self.verified_comparison is not None:
            payload["verified_comparison"] = json_safe(self.verified_comparison)
        if self.verification_error_categories:
            payload["verification_error_categories"] = list(self.verification_error_categories)
        return payload
