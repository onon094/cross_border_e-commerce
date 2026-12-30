"""Minimal DeepSeek Chat Completions client with explicit, typed, sanitized failures
and stage-level network observability.

The client never substitutes a mock response when configuration or networking fails,
never disables TLS verification, never retries POST calls implicitly, and never leaks
API keys, Authorization headers, or raw provider bodies in error messages or diagnostics.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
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


class DeepSeekDNSError(DeepSeekNetworkError):
    code = "dns_error"


class DeepSeekConnectionRefusedError(DeepSeekNetworkError):
    code = "connection_refused"


class DeepSeekTLSError(DeepSeekNetworkError):
    code = "tls_error"


class DeepSeekProxyError(DeepSeekNetworkError):
    code = "proxy_error"


class DeepSeekProxyAuthError(DeepSeekProxyError):
    code = "proxy_auth_error"


class DeepSeekHTTPError(DeepSeekClientError):
    code = "http_error"

    def __init__(self, status_code: int, message: str | None = None) -> None:
        self.status_code = int(status_code)
        if status_code in (401, 403):
            self.code = "invalid_api_key"
            default_msg = f"API 凭据无效或无权限（HTTP {status_code}）"
        elif status_code == 402:
            self.code = "insufficient_balance"
            default_msg = "API 账户余额不足（HTTP 402）"
        elif status_code == 404:
            self.code = "model_not_found"
            default_msg = "模型或接口路径不存在（HTTP 404）"
        elif status_code == 407:
            self.code = "proxy_auth_error"
            default_msg = "代理认证失败（HTTP 407）"
        elif status_code == 429:
            self.code = "rate_limited"
            default_msg = "请求频率超限（HTTP 429）"
        elif 500 <= status_code < 600:
            self.code = "server_error"
            default_msg = f"模型服务端异常（HTTP {status_code}）"
        else:
            default_msg = f"DeepSeek 返回 HTTP {status_code}"
        super().__init__(message or default_msg)


class DeepSeekResponseError(DeepSeekClientError):
    code = "invalid_response"


class DeepSeekInvalidJSONError(DeepSeekResponseError):
    code = "invalid_json"


class DeepSeekAPIError(DeepSeekClientError):
    code = "provider_error"


def _default_dpapi_path() -> Path:
    local_app = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return local_app / "EcommerceAgent" / "deepseek.dpapi"


def _sanitize_diag_reason(reason: Any) -> str:
    """脱敏网络异常文本：绝不输出密钥、Bearer Token 或完整本地敏感路径。"""
    text = f"{type(reason).__name__}: {reason}" if not isinstance(reason, str) else reason
    text = re.sub(r"sk-[A-Za-z0-9_-]{6,}", "***REDACTED***", text)
    text = re.sub(r"Bearer\s+[A-Za-z0-9._-]+", "Bearer ***REDACTED***", text, flags=re.IGNORECASE)
    return text[:180]


def classify_network_exception(exc: BaseException) -> DeepSeekClientError:
    """将底层 URLError/socket/SSL/代理异常细分为可诊断的脱敏类型（保持兼容基类）。"""
    if isinstance(exc, DeepSeekClientError):
        return exc
    raw_reason: Any = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    text = _sanitize_diag_reason(raw_reason)
    low = text.lower()

    if isinstance(raw_reason, (TimeoutError, socket.timeout)) or "timed out" in low or "timeout" in low:
        return DeepSeekTimeoutError(f"连接 DeepSeek 超时（{type(raw_reason).__name__}）")
    if isinstance(raw_reason, socket.gaierror) or "getaddrinfo failed" in low or "name or service not known" in low:
        return DeepSeekDNSError(f"DNS 解析失败（{type(raw_reason).__name__}）")
    if isinstance(raw_reason, ssl.SSLError) or "ssl" in low or "certificate" in low or "tls" in low:
        return DeepSeekTLSError(f"TLS 证书或握手错误（{type(raw_reason).__name__}）")
    if "proxy authentication" in low or "407" in low:
        return DeepSeekProxyAuthError("代理认证失败（HTTP 407）")
    if "proxy" in low or "tunnel connection failed" in low or "cannot connect to proxy" in low:
        return DeepSeekProxyError(f"代理连接失败（{type(raw_reason).__name__}）")
    if isinstance(raw_reason, ConnectionRefusedError) or "10061" in low or "connection refused" in low:
        return DeepSeekConnectionRefusedError(f"目标或代理拒绝连接（{type(raw_reason).__name__}）")
    return DeepSeekNetworkError(f"网络连接失败（{text}）")


def load_deepseek_api_key_from_dpapi(dpapi_path: Path | None = None) -> tuple[str | None, str | None]:
    """按需通过当前 Windows 用户 DPAPI 安全加载 DeepSeek Key（不落盘、不写日志、不回传明文）。"""
    path = Path(dpapi_path) if dpapi_path is not None else _default_dpapi_path()
    if not path.is_file():
        return None, "dpapi_file_missing"
    if os.name != "nt":
        return None, "dpapi_unsupported_os"
    ps_script = (
        "$p = $env:_ECOM_DPAPI_PROBE_PATH; "
        "$sec = Get-Content -LiteralPath $p -Raw | ConvertTo-SecureString; "
        "$val = [System.Net.NetworkCredential]::new('', $sec).Password; "
        "$sec.Dispose(); "
        "[Console]::Out.Write($val)"
    )
    env = dict(os.environ)
    env["_ECOM_DPAPI_PROBE_PATH"] = str(path)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        if proc.returncode != 0:
            return None, "dpapi_decrypt_failed"
        key = (proc.stdout or "").strip()
        if not key:
            return None, "dpapi_empty_value"
        return key, None
    except subprocess.TimeoutExpired:
        return None, "dpapi_decrypt_timeout"
    except Exception as exc:
        return None, f"dpapi_error:{type(exc).__name__}"


def get_deepseek_credential_status(*, try_dpapi_decrypt: bool = False) -> dict[str, Any]:
    """返回不含密钥内容的凭据状态摘要（严格区分文件存在 vs 实际可加载到运行进程）。"""
    env_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    dpapi_path = _default_dpapi_path()
    dpapi_exists = dpapi_path.is_file()
    if env_key:
        return {
            "configured": True,
            "loaded_in_process": True,
            "source": "env",
            "dpapi_exists": dpapi_exists,
            "error": None,
        }
    if not dpapi_exists:
        return {
            "configured": False,
            "loaded_in_process": False,
            "source": "missing",
            "dpapi_exists": False,
            "error": "missing_api_key",
        }
    if not try_dpapi_decrypt:
        return {
            "configured": True,
            "loaded_in_process": False,
            "source": "dpapi_unloaded",
            "dpapi_exists": True,
            "error": None,
        }
    key, err = load_deepseek_api_key_from_dpapi(dpapi_path)
    if key:
        return {
            "configured": True,
            "loaded_in_process": True,
            "source": "dpapi_loaded",
            "dpapi_exists": True,
            "error": None,
        }
    return {
        "configured": False,
        "loaded_in_process": False,
        "source": "dpapi_error",
        "dpapi_exists": True,
        "error": err,
    }


def resolve_effective_proxy(target_host: str, *, direct_no_proxy: bool) -> str | None:
    """解析实际生效的 HTTPS 代理 URL（严格遵守 DEEPSEEK_DIRECT_NO_PROXY 与 NO_PROXY）。"""
    if direct_no_proxy:
        return None
    if urllib.request.proxy_bypass(target_host):
        return None
    proxies = urllib.request.getproxies()
    return proxies.get("https") or proxies.get("http") or proxies.get("all") or None


def _build_opener(use_direct_no_proxy: bool = False) -> Callable[..., Any]:
    if use_direct_no_proxy:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open
    return urllib.request.urlopen


def _base_diagnostics(
    *,
    model: str,
    method: str,
    via_proxy: bool,
    proxy_endpoint: str | None,
    stream: bool,
    max_tokens: int | None,
    request_bytes: int,
) -> dict[str, Any]:
    """初始化脱敏诊断记录；无法获取的字段统一标注「未知」，绝不推测。"""
    return {
        "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "model": model,
        "method": method,
        "via_proxy": via_proxy,
        "proxy_endpoint": proxy_endpoint,
        "stream": stream,
        "max_tokens": max_tokens if max_tokens is not None else "未限制",
        "request_bytes": request_bytes,
        "dns_ms": "未知",
        "tcp_ms": "未知",
        "proxy_connect_ms": "未知",
        "tls_ms": "未知",
        "request_send_ms": "未知",
        "ttfb_ms": "未知",
        "response_read_ms": "未知",
        "http_status": "未知",
        "total_ms": "未知",
        "usage": "未知",
        "degraded": False,
        "retried": False,
        "actual_calls": 1,
        "failed_stage": None,
        "error_code": None,
    }


def _instrumented_https_request(
    url: str,
    *,
    method: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
    direct_no_proxy: bool,
    diag: dict[str, Any],
) -> tuple[int, bytes]:
    """分阶段计时 HTTPS 请求（严格 SSL 证书验证，零隐式重试，支持 HTTP CONNECT 代理隧道）。"""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    proxy_url = resolve_effective_proxy(host, direct_no_proxy=direct_no_proxy)
    diag["via_proxy"] = bool(proxy_url)
    if proxy_url:
        pp = urllib.parse.urlparse(proxy_url)
        # 仅保留代理 host:port，绝不记录代理账号或密码
        diag["proxy_endpoint"] = f"{pp.hostname}:{pp.port or 80}"
    else:
        diag["proxy_endpoint"] = None

    t_total = time.perf_counter()
    sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    conn: http.client.HTTPConnection | None = None
    stage = "dns"
    try:
        if proxy_url:
            pp = urllib.parse.urlparse(proxy_url)
            p_host = pp.hostname or "127.0.0.1"
            p_port = pp.port or 80

            stage = "dns"
            t0 = time.perf_counter()
            addr_info = socket.getaddrinfo(p_host, p_port, type=socket.SOCK_STREAM)
            diag["dns_ms"] = int((time.perf_counter() - t0) * 1000)

            stage = "tcp"
            t0 = time.perf_counter()
            sock = socket.create_connection((addr_info[0][4][0], p_port), timeout=timeout)
            sock.settimeout(timeout)
            diag["tcp_ms"] = int((time.perf_counter() - t0) * 1000)

            stage = "proxy_connect"
            t0 = time.perf_counter()
            connect_req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
            sock.sendall(connect_req.encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            first_line = buf.split(b"\r\n", 1)[0].decode("latin-1", errors="ignore")
            diag["proxy_connect_ms"] = int((time.perf_counter() - t0) * 1000)
            parts = first_line.split(" ", 2)
            if len(parts) < 2 or not parts[1].isdigit():
                raise DeepSeekProxyError(f"代理 CONNECT 响应异常（{_sanitize_diag_reason(first_line)}）")
            p_code = int(parts[1])
            if p_code == 407:
                raise DeepSeekProxyAuthError("代理认证失败（HTTP 407）")
            if p_code != 200:
                raise DeepSeekProxyError(f"代理隧道建立失败（HTTP {p_code}）")
        else:
            stage = "dns"
            t0 = time.perf_counter()
            addr_info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            diag["dns_ms"] = int((time.perf_counter() - t0) * 1000)

            stage = "tcp"
            t0 = time.perf_counter()
            sock = socket.create_connection((addr_info[0][4][0], port), timeout=timeout)
            sock.settimeout(timeout)
            diag["tcp_ms"] = int((time.perf_counter() - t0) * 1000)

        stage = "tls"
        t0 = time.perf_counter()
        ctx = ssl.create_default_context()  # 严格校验证书与主机名，绝不禁用
        tls_sock = ctx.wrap_socket(sock, server_hostname=host)
        tls_sock.settimeout(timeout)
        sock = None  # 所有权移交 tls_sock
        diag["tls_ms"] = int((time.perf_counter() - t0) * 1000)

        conn = http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ctx)
        conn.sock = tls_sock
        tls_sock = None  # 所有权移交 conn

        stage = "request_send"
        t0 = time.perf_counter()
        conn.putrequest(method, path)
        for k, v in headers.items():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(message_body=body)
        diag["request_send_ms"] = int((time.perf_counter() - t0) * 1000)

        stage = "wait_ttfb"
        t0 = time.perf_counter()
        resp = conn.getresponse()
        diag["ttfb_ms"] = int((time.perf_counter() - t0) * 1000)
        diag["http_status"] = int(resp.status)

        stage = "response_read"
        t0 = time.perf_counter()
        raw_body = resp.read()
        diag["response_read_ms"] = int((time.perf_counter() - t0) * 1000)
        diag["total_ms"] = int((time.perf_counter() - t_total) * 1000)
        return int(resp.status), raw_body
    except BaseException as exc:
        diag["failed_stage"] = stage
        diag["total_ms"] = int((time.perf_counter() - t_total) * 1000)
        diag["degraded"] = True
        typed = classify_network_exception(exc)
        diag["error_code"] = typed.code
        raise typed from None
    finally:
        for handle in (conn, tls_sock, sock):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass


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
        use_dpapi_fallback: bool = False,
        direct_no_proxy: bool | None = None,
    ) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout 必须是正数")
        self._api_key = api_key
        self._use_dpapi_fallback = bool(use_dpapi_fallback)
        self.base_url = (base_url or os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")
        self.model = model or os.environ.get("DEEPSEEK_MODEL") or "deepseek-flash"
        self.timeout = float(timeout)
        env_direct = (os.environ.get("DEEPSEEK_DIRECT_NO_PROXY") or "").strip().lower() in {"1", "true", "yes"}
        self._direct_no_proxy = env_direct if direct_no_proxy is None else bool(direct_no_proxy)
        self._custom_opener = opener
        self._opener = opener or _build_opener(self._direct_no_proxy)
        self.last_response_meta: dict[str, Any] | None = None
        self.last_call_diagnostics: dict[str, Any] | None = None

    def _endpoint(self) -> str:
        if not self.base_url.startswith("https://"):
            raise DeepSeekConfigurationError("DEEPSEEK_BASE_URL 必须使用 HTTPS")
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _models_endpoint(self) -> str:
        if not self.base_url.startswith("https://"):
            raise DeepSeekConfigurationError("DEEPSEEK_BASE_URL 必须使用 HTTPS")
        base = self.base_url[:-len("/chat/completions")] if self.base_url.endswith("/chat/completions") else self.base_url
        return f"{base}/models"

    def _resolve_api_key(self) -> str:
        key = self._api_key if self._api_key is not None else os.environ.get("DEEPSEEK_API_KEY")
        if (not isinstance(key, str) or not key.strip()) and self._use_dpapi_fallback:
            loaded, err = load_deepseek_api_key_from_dpapi()
            if loaded:
                key = loaded
            elif err:
                raise DeepSeekConfigurationError(f"无法从 DPAPI 安全加载凭据（{err}）；不会自动切换为模拟回复")
        if not isinstance(key, str) or not key.strip():
            raise DeepSeekConfigurationError(
                "未配置 DEEPSEEK_API_KEY；请配置后重试，不会自动切换为模拟回复"
            )
        return key.strip()

    def probe_connectivity(self, *, timeout: float = 8.0) -> dict[str, Any]:
        """无推理费用连通性探测：仅向官方 /models 发起无凭据 GET（不发送 Key、不触发推理）。"""
        url = self._models_endpoint()
        headers = {"Accept": "application/json", "Connection": "close"}
        diag = _base_diagnostics(
            model=self.model, method="GET", via_proxy=False, proxy_endpoint=None,
            stream=False, max_tokens=None, request_bytes=0,
        )
        if self._custom_opener is None and url.startswith("https://"):
            try:
                status_code, _body = _instrumented_https_request(
                    url, method="GET", headers=headers, body=None,
                    timeout=timeout, direct_no_proxy=self._direct_no_proxy, diag=diag,
                )
                self.last_call_diagnostics = diag
                if status_code == 407:
                    return {
                        "network_reachable": False, "http_status": status_code, "error_code": "proxy_auth_error",
                        "message": "代理认证失败（HTTP 407）", "inference_verified": False,
                        "direct_no_proxy": self._direct_no_proxy, "endpoint": url, "diagnostics": diag,
                    }
                return {
                    "network_reachable": True, "http_status": status_code, "error_code": None,
                    "message": (
                        f"官方接口可达（HTTP {status_code}，未执行推理）"
                        if 200 <= status_code < 300
                        else f"官方接口网络可达（未携带凭据返回 HTTP {status_code}；真实推理未验证）"
                    ),
                    "inference_verified": False, "direct_no_proxy": self._direct_no_proxy,
                    "endpoint": url, "diagnostics": diag,
                }
            except DeepSeekClientError as typed:
                self.last_call_diagnostics = diag
                return {
                    "network_reachable": False, "http_status": None, "error_code": typed.code,
                    "message": str(typed), "inference_verified": False,
                    "direct_no_proxy": self._direct_no_proxy, "endpoint": url, "diagnostics": diag,
                }

        req = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with self._opener(req, timeout=timeout) as resp:
                diag["http_status"] = int(resp.status)
                self.last_call_diagnostics = diag
                return {
                    "network_reachable": True, "http_status": int(resp.status), "error_code": None,
                    "message": f"官方接口可达（HTTP {int(resp.status)}，未执行推理）",
                    "inference_verified": False, "direct_no_proxy": self._direct_no_proxy,
                    "endpoint": url, "diagnostics": diag,
                }
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            diag["http_status"] = code
            self.last_call_diagnostics = diag
            if code == 407:
                return {
                    "network_reachable": False, "http_status": code, "error_code": "proxy_auth_error",
                    "message": "代理认证失败（HTTP 407）", "inference_verified": False,
                    "direct_no_proxy": self._direct_no_proxy, "endpoint": url, "diagnostics": diag,
                }
            return {
                "network_reachable": True, "http_status": code, "error_code": None,
                "message": f"官方接口网络可达（未携带凭据返回 HTTP {code}；真实推理未验证）",
                "inference_verified": False, "direct_no_proxy": self._direct_no_proxy,
                "endpoint": url, "diagnostics": diag,
            }
        except Exception as exc:
            typed = classify_network_exception(exc)
            diag["failed_stage"] = "opener"
            diag["error_code"] = typed.code
            diag["degraded"] = True
            self.last_call_diagnostics = diag
            return {
                "network_reachable": False, "http_status": None, "error_code": typed.code,
                "message": str(typed), "inference_verified": False,
                "direct_no_proxy": self._direct_no_proxy, "endpoint": url, "diagnostics": diag,
            }

    def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: str | Mapping[str, Any] = "auto",
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Return the first assistant message from one provider completion (zero implicit retries)."""
        api_key = self._resolve_api_key()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "stream": False,
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if tools:
            payload["tools"] = list(tools)
            payload["tool_choice"] = tool_choice
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = self._endpoint()
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "close",
        }
        diag = _base_diagnostics(
            model=self.model, method="POST", via_proxy=False, proxy_endpoint=None,
            stream=False, max_tokens=max_tokens, request_bytes=len(body),
        )
        self.last_response_meta = None
        self.last_call_diagnostics = diag
        http_status: int | None = None

        if self._custom_opener is None and url.startswith("https://"):
            http_status, raw_body = _instrumented_https_request(
                url, method="POST", headers=headers, body=body,
                timeout=self.timeout, direct_no_proxy=self._direct_no_proxy, diag=diag,
            )
            if http_status >= 400:
                diag["failed_stage"] = "http_error"
                diag["degraded"] = True
                err = DeepSeekHTTPError(http_status)
                diag["error_code"] = err.code
                self.last_response_meta = {"http_status": http_status, "model": self.model, "usage": None}
                raise err
        else:
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            t0 = time.perf_counter()
            try:
                with self._opener(request, timeout=self.timeout) as response:
                    http_status = int(getattr(response, "status", 200))
                    raw_body = response.read()
                diag["http_status"] = http_status
                diag["total_ms"] = int((time.perf_counter() - t0) * 1000)
            except urllib.error.HTTPError as exc:
                http_status = int(exc.code)
                diag["http_status"] = http_status
                diag["failed_stage"] = "http_error"
                diag["degraded"] = True
                diag["total_ms"] = int((time.perf_counter() - t0) * 1000)
                err = DeepSeekHTTPError(http_status)
                diag["error_code"] = err.code
                self.last_response_meta = {"http_status": http_status, "model": self.model, "usage": None}
                raise err from None
            except Exception as exc:
                typed = classify_network_exception(exc)
                diag["failed_stage"] = "opener"
                diag["degraded"] = True
                diag["error_code"] = typed.code
                diag["total_ms"] = int((time.perf_counter() - t0) * 1000)
                raise typed from None

        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            diag["failed_stage"] = "json_parse"
            diag["degraded"] = True
            diag["error_code"] = "invalid_json"
            self.last_response_meta = {"http_status": http_status, "model": self.model, "usage": None}
            raise DeepSeekInvalidJSONError("DeepSeek 返回无法解析的 JSON") from None
        if not isinstance(decoded, dict):
            diag["failed_stage"] = "json_parse"
            diag["degraded"] = True
            diag["error_code"] = "invalid_response"
            raise DeepSeekResponseError("DeepSeek 返回结构无效")
        if decoded.get("error"):
            diag["failed_stage"] = "provider_error"
            diag["degraded"] = True
            diag["error_code"] = "provider_error"
            self.last_response_meta = {"http_status": http_status, "model": decoded.get("model") or self.model, "usage": decoded.get("usage")}
            raise DeepSeekAPIError("DeepSeek 返回模型服务错误")
        choices = decoded.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            diag["failed_stage"] = "json_parse"
            diag["degraded"] = True
            diag["error_code"] = "invalid_response"
            raise DeepSeekResponseError("DeepSeek 响应缺少 choices")
        message = choices[0].get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            diag["failed_stage"] = "json_parse"
            diag["degraded"] = True
            diag["error_code"] = "invalid_response"
            raise DeepSeekResponseError("DeepSeek 响应缺少 assistant 消息")
        raw_usage = decoded.get("usage")
        usage_clean = dict(raw_usage) if isinstance(raw_usage, dict) else None
        diag["model"] = decoded.get("model") or self.model
        diag["usage"] = usage_clean if usage_clean is not None else "未知"
        self.last_response_meta = {
            "http_status": http_status,
            "model": decoded.get("model") or self.model,
            "response_id": decoded.get("id"),
            "finish_reason": choices[0].get("finish_reason"),
            "usage": usage_clean,
        }
        return message
