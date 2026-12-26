"""Opt-in provider smoke test; skipped when a DeepSeek API key is unavailable."""
from __future__ import annotations

import os

import pytest

from ecommerce_agent_platform.infrastructure.llm.deepseek_client import DeepSeekClient


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY"), reason="未配置 DeepSeek API key")
def test_deepseek_live_conversation_returns_assistant_text():
    message = DeepSeekClient(timeout=20).complete(
        [
            {"role": "system", "content": "只回复单词 pong。"},
            {"role": "user", "content": "请回复。"},
        ]
    )
    assert message["role"] == "assistant"
    assert isinstance(message.get("content"), str)
    assert message["content"].strip()
