from __future__ import annotations

import json

import pytest

from ecommerce_agent_platform.context.agent_orchestrator.http_adapter import (
    ChatRequestError,
    handle_chat_request,
    http_status_for_chat_result,
)
from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator


class _Response:
    def to_dict(self):
        return {"status": "completed", "reply": "合成回复", "result_cards": []}


class _SpyOrchestrator:
    def __init__(self):
        self.calls = []

    def handle_turn(self, user_message, *, conversation_id, mode, simulation_selected):
        self.calls.append({
            "user_message": user_message,
            "conversation_id": conversation_id,
            "mode": mode,
            "simulation_selected": simulation_selected,
        })
        return _Response()


class _NoNetworkClient:
    def __init__(self):
        self.calls = []

    def complete(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("不支持的数据模式不得调用 DeepSeek")


def test_http_payload_maps_message_to_user_message_and_serializes_response():
    orchestrator = _SpyOrchestrator()
    payload = handle_chat_request(
        {"message": "查询合成 SKU", "conversation_id": "session-01", "mode": "mock"},
        orchestrator=orchestrator,
    )

    assert orchestrator.calls == [{
        "user_message": "查询合成 SKU",
        "conversation_id": "session-01",
        "mode": "mock",
        "simulation_selected": True,
    }]
    assert payload == {"status": "completed", "reply": "合成回复", "result_cards": []}
    assert json.loads(json.dumps(payload, ensure_ascii=False)) == payload
    assert http_status_for_chat_result(payload) == 200


def test_http_payload_rejects_untrusted_simulation_flags_and_unknown_fields():
    orchestrator = _SpyOrchestrator()
    with pytest.raises(ChatRequestError) as error:
        handle_chat_request(
            {"message": "查询合成 SKU", "conversation_id": None, "mode": "erp", "simulation_selected": True},
            orchestrator=orchestrator,
        )

    assert error.value.code == "unknown_request_field"
    assert orchestrator.calls == []


@pytest.mark.parametrize("mode", ["erp", "online", "import"])
def test_unavailable_data_modes_return_explicit_503_without_model_or_mock_fallback(mode: str):
    client = _NoNetworkClient()
    orchestrator = AgentOrchestrator(client=client)
    payload = handle_chat_request(
        {"message": "查询合成业务数据", "conversation_id": None, "mode": mode},
        orchestrator=orchestrator,
    )

    assert payload["status"] == "mode_not_available"
    assert payload["mode"] == mode
    assert payload["is_mock"] is False
    assert payload["error_code"] == f"{mode}_source_unavailable"
    assert payload["error"] == f"{mode}_source_unavailable"
    assert "没有自动切换到本地模拟数据" in payload["reply"]
    assert http_status_for_chat_result(payload) == 503
    assert client.calls == []


def test_http_status_mapping_keeps_provider_failures_distinct():
    assert http_status_for_chat_result({"error_code": "missing_api_key"}) == 503
    assert http_status_for_chat_result({"error_code": "timeout"}) == 504
    assert http_status_for_chat_result({"error_code": "network_error"}) == 502
    assert http_status_for_chat_result({"error_code": "prompt_injection_detected"}) == 422
