"""对话 HTTP 适配：把前端 message/conversation_id/mode 交给编排器。"""
from __future__ import annotations

import threading
from typing import Any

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


def handle_chat(body: dict[str, Any]) -> dict[str, Any]:
    message = body.get("message")
    if message is None:
        message = body.get("user_message")
    conversation_id = body.get("conversation_id")
    mode = body.get("mode")
    user_id = body.get("user_id")
    simulation_selected = body.get("simulation_selected")
    if mode is None and simulation_selected is True:
        mode = "mock"
    orchestrator = get_chat_orchestrator()
    response = orchestrator.handle_turn(
        "" if message is None else str(message),
        conversation_id=None if conversation_id in (None, "") else str(conversation_id),
        mode=None if mode in (None, "") else str(mode),
        simulation_selected=simulation_selected if isinstance(simulation_selected, bool) else None,
        user_id=None if user_id in (None, "") else str(user_id),
    )
    return response.to_dict()
