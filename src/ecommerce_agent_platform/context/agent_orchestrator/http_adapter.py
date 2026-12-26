"""HTTP payload adapter for the SWE-owned POST /api/chat route.

The web handler should keep one AgentOrchestrator instance alive and pass it to
``handle_chat_request`` for each request. This module does not open sockets or
perform network I/O; it only validates the JSON shape, maps UI ``message`` to
``user_message``, and serializes the orchestrator response.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


_ALLOWED_MODES = frozenset({"erp", "online", "import", "mock"})
_ALLOWED_FIELDS = frozenset({"message", "conversation_id", "mode"})


class ChatRequestError(ValueError):
    """Invalid POST /api/chat payload; safe to return as a generic 400 error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = 400


def handle_chat_request(payload: Any, *, orchestrator: Any) -> dict[str, Any]:
    """Adapt one UI JSON object to ``AgentOrchestrator.handle_turn``.

    ``orchestrator`` is required so the web service can reuse a single
    instance across requests and preserve server-side multi-turn histories.
    The request schema intentionally accepts no ``simulation_selected`` field:
    simulation is enabled only by the explicit UI choice ``mode="mock"``.
    """
    if not isinstance(payload, Mapping):
        raise ChatRequestError("invalid_request", "请求体须为 JSON 对象。")
    if set(payload) - _ALLOWED_FIELDS:
        raise ChatRequestError("unknown_request_field", "请求包含不支持的字段。")
    if "message" not in payload or type(payload["message"]) is not str:
        raise ChatRequestError("invalid_message", "message 必须是字符串。")
    if "mode" not in payload or type(payload["mode"]) is not str or payload["mode"] not in _ALLOWED_MODES:
        raise ChatRequestError("invalid_mode", "mode 必须是 erp、online、import 或 mock。")

    conversation_id = payload.get("conversation_id")
    if conversation_id is not None and type(conversation_id) is not str:
        raise ChatRequestError("invalid_conversation_id", "conversation_id 必须是字符串或 null。")

    response = orchestrator.handle_turn(
        user_message=payload["message"],
        conversation_id=conversation_id,
        mode=payload["mode"],
        simulation_selected=(payload["mode"] == "mock"),
    )
    return response.to_dict()


def http_status_for_chat_result(payload: Mapping[str, Any]) -> int:
    """Map stable orchestration error codes to HTTP status codes for the route."""
    code = payload.get("error_code") or payload.get("error")
    if not code:
        return 200
    if code in {
        "invalid_input",
        "invalid_mode",
        "invalid_conversation_id",
        "invalid_simulation_selection",
        "invalid_history",
    }:
        return 400
    if code in {
        "prompt_injection_detected",
        "illegal_tool_call",
        "invalid_tool_arguments",
        "address_redaction_uncertain",
    }:
        return 422
    if code == "simulation_required":
        return 409
    if code == "timeout":
        return 504
    if code in {"missing_api_key", "erp_source_unavailable", "online_source_unavailable", "import_source_unavailable"}:
        return 503
    if code in {"network_error", "http_error", "invalid_response", "provider_error"}:
        return 502
    return 200
