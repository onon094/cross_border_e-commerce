"""Minimal DeepSeek Chat Completions client with explicit, typed failures.

The client never substitutes a mock response when configuration or networking fails.
"""
from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence


class DeepSeekClientError(RuntimeError):
    """Base error with a stable, UI-safe error code."""

    code = "provider_error"


class DeepSeekConfigurationError(DeepSeekClientError):
    code = "missing_api_key"


class DeepSeekTimeoutError(DeepSeekClientError):
    code = "timeout"


class DeepSeekNetworkError(DeepSeekClientError):
    code = "network_error"


class DeepSeekHTTPError(DeepSeekClientError):
    code = "http_error"

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"DeepSeek 返回 HTTP {status_code}")


class DeepSeekResponseError(DeepSeekClientError):
    code = "invalid_response"


class DeepSeekAPIError(DeepSeekClientError):
    code = "provider_error"


class DeepSeekClient:
    """Standard-library DeepSeek client using the OpenAI-compatible endpoint."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 30.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout 必须是正数")
        self._api_key = api_key
        self.base_url = (base_url or os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")
        self.model = model or os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat"
        self.timeout = float(timeout)
        self._opener = opener or urllib.request.urlopen

    def _endpoint(self) -> str:
        if not self.base_url.startswith("https://"):
            raise DeepSeekConfigurationError("DEEPSEEK_BASE_URL 必须使用 HTTPS")
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _resolve_api_key(self) -> str:
        key = self._api_key if self._api_key is not None else os.environ.get("DEEPSEEK_API_KEY")
        if not isinstance(key, str) or not key.strip():
            raise DeepSeekConfigurationError(
                "未配置 DEEPSEEK_API_KEY；请配置后重试，不会自动切换为模拟回复"
            )
        return key.strip()

    def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: str | Mapping[str, Any] = "auto",
    ) -> dict[str, Any]:
        """Return the first assistant message from one provider completion."""
        api_key = self._resolve_api_key()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "stream": False,
        }
        if tools:
            payload["tools"] = list(tools)
            payload["tool_choice"] = tool_choice
        request = urllib.request.Request(
            self._endpoint(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with self._opener(request, timeout=self.timeout) as response:
                raw_body = response.read()
        except urllib.error.HTTPError as exc:
            raise DeepSeekHTTPError(int(exc.code)) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise DeepSeekTimeoutError("连接 DeepSeek 超时") from None
            raise DeepSeekNetworkError("连接 DeepSeek 失败") from None
        except (TimeoutError, socket.timeout):
            raise DeepSeekTimeoutError("连接 DeepSeek 超时") from None
        except Exception:
            raise DeepSeekNetworkError("连接 DeepSeek 失败") from None

        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise DeepSeekResponseError("DeepSeek 返回无法解析的 JSON") from None
        if not isinstance(decoded, dict):
            raise DeepSeekResponseError("DeepSeek 返回结构无效")
        if decoded.get("error"):
            # Deliberately do not echo the provider body, which may contain user data.
            raise DeepSeekAPIError("DeepSeek 返回模型服务错误")
        choices = decoded.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise DeepSeekResponseError("DeepSeek 响应缺少 choices")
        message = choices[0].get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise DeepSeekResponseError("DeepSeek 响应缺少 assistant 消息")
        return message
