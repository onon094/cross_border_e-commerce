from __future__ import annotations

import io
import json
import urllib.error

import pytest

from ecommerce_agent_platform.infrastructure.llm.deepseek_client import (
    DeepSeekClient,
    DeepSeekConfigurationError,
    DeepSeekHTTPError,
    DeepSeekNetworkError,
    DeepSeekResponseError,
    DeepSeekTimeoutError,
)


class FakeResponse(io.BytesIO):
    pass


def _response(message):
    payload = {"choices": [{"message": message}]}
    return FakeResponse(json.dumps(payload).encode("utf-8"))


def test_client_sends_openai_compatible_chat_completion_request():
    seen = {}

    def opener(request, timeout):
        seen["url"] = request.full_url
        seen["authorization"] = request.get_header("Authorization")
        seen["payload"] = json.loads(request.data.decode("utf-8"))
        seen["timeout"] = timeout
        return _response({"role": "assistant", "content": "ready"})

    client = DeepSeekClient(api_key="unit-test-placeholder", opener=opener)
    message = client.complete([{"role": "user", "content": "hello"}], tools=[])

    assert message["content"] == "ready"
    assert seen["url"] == "https://api.deepseek.com/chat/completions"
    assert seen["authorization"].startswith("Bearer ")
    assert seen["payload"]["model"] == "deepseek-flash"
    assert seen["payload"]["stream"] is False
    assert seen["timeout"] == 30.0


def test_missing_key_is_clear_and_does_not_call_network(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    called = []
    client = DeepSeekClient(opener=lambda *args, **kwargs: called.append(True))

    with pytest.raises(DeepSeekConfigurationError):
        client.complete([{"role": "user", "content": "hello"}])
    assert called == []


def test_timeout_is_classified_without_provider_body():
    def opener(*args, **kwargs):
        raise TimeoutError("timeout")

    client = DeepSeekClient(api_key="unit-test-placeholder", opener=opener)
    with pytest.raises(DeepSeekTimeoutError):
        client.complete([{"role": "user", "content": "hello"}])


def test_network_and_http_failures_have_distinct_codes():
    def network(*args, **kwargs):
        raise urllib.error.URLError("offline")

    client = DeepSeekClient(api_key="unit-test-placeholder", opener=network)
    with pytest.raises(DeepSeekNetworkError):
        client.complete([{"role": "user", "content": "hello"}])

    def http(*args, **kwargs):
        raise urllib.error.HTTPError("https://api.deepseek.com", 429, "limited", {}, None)

    client = DeepSeekClient(api_key="unit-test-placeholder", opener=http)
    with pytest.raises(DeepSeekHTTPError) as error:
        client.complete([{"role": "user", "content": "hello"}])
    assert error.value.status_code == 429


def test_malformed_provider_response_is_reported():
    client = DeepSeekClient(
        api_key="unit-test-placeholder",
        opener=lambda *args, **kwargs: FakeResponse(b"not-json"),
    )
    with pytest.raises(DeepSeekResponseError):
        client.complete([{"role": "user", "content": "hello"}])
