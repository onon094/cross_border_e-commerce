"""对话 HTTP 适配：校验请求契约后交给编排器。"""
from __future__ import annotations

import threading
from typing import Any

from ecommerce_agent_platform.context.agent_orchestrator.http_adapter import (
    ChatRequestError,
    handle_chat_request,
    http_status_for_chat_result,
)
from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.context.agent_orchestrator.tools import AgentToolDispatcher

_LOCK = threading.RLock()
_ORCHESTRATOR: AgentOrchestrator | None = None
_CLIENT_OVERRIDE: Any = None


def set_chat_client(client: Any | None) -> None:
    """测试注入模拟 DeepSeek 客户端；生产路径保持 None。"""
    global _CLIENT_OVERRIDE, _ORCHESTRATOR
    with _LOCK:
        _CLIENT_OVERRIDE = client
        _ORCHESTRATOR = None


def reset_chat_runtime() -> None:
    global _ORCHESTRATOR, _CLIENT_OVERRIDE
    with _LOCK:
        _ORCHESTRATOR = None
        _CLIENT_OVERRIDE = None


def get_chat_orchestrator() -> AgentOrchestrator:
    global _ORCHESTRATOR
    with _LOCK:
        if _ORCHESTRATOR is None:
            kwargs: dict[str, Any] = {
                "dispatcher": AgentToolDispatcher(),
                "external_modes": True,
            }
            if _CLIENT_OVERRIDE is not None:
                kwargs["client"] = _CLIENT_OVERRIDE
            _ORCHESTRATOR = AgentOrchestrator(**kwargs)
        return _ORCHESTRATOR


def handle_chat(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        payload = handle_chat_request(body, orchestrator=get_chat_orchestrator())
    except ChatRequestError as exc:
        return {"status": "error", "error": exc.code, "message": exc.message}, exc.status_code
    status = http_status_for_chat_result(payload)
    if payload.get("error_code") in {"data_read_failed", "partial_data_failure"}:
        status = 200
    return payload, status
