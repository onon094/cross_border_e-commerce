"""ERP OAuth 认证客户端与配置解析（03-H-R1｜仅认证请求，不含商品查询/刷新/写入）。

接口依据：
- 《ERP接口测试记录.xlsx》：
  - 基础地址示例：https://47.107.76.124/lingxing-erp（须保留 /lingxing-erp 路径前缀）
  - 认证路径：POST /api/auth-server/oauth/access-token
  - 请求体 JSON：{"appId": ..., "appSecret": ...}
  - 成功响应：HTTP 200、code 为数字 0（排除布尔值）、data.access_token 为非空白字符串
- 安全与工程约定：
  - 强制 HTTPS、开启证书与主机名校验、设置超时、禁止跟随重定向、限制响应体大小；
  - 必要配置缺失或 CA 证书文件无效时，在发送请求前即报错；
  - 凭据与令牌仅驻留内存；源码、repr、日志及所有异常消息均严禁包含凭据、令牌或原始响应。
"""

from __future__ import annotations

from functools import lru_cache
import hashlib
import hmac
import http.client
import json
import math
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

AUTH_PATH = "/api/auth-server/oauth/access-token"
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 65536

HttpSender = Callable[..., tuple[int, bytes]]


class ErpAuthError(RuntimeError):
    """ERP 认证异常基类（所有子异常消息均严格脱敏）。"""

    default_detail_code: str = "erp_auth_failed"

    def __init__(self, message: str = "", *, detail_code: str | None = None) -> None:
        self.error_detail_code = detail_code or self.default_detail_code
        super().__init__(message)


class ErpAuthConfigError(ErpAuthError):
    """认证配置缺失、格式非法或 CA 证书无效。"""

    default_detail_code = "erp_config_invalid"


class ErpAuthNetworkError(ErpAuthError):
    """TLS 校验失败、超时、重定向拦截或网络连接失败。"""

    default_detail_code = "erp_network_error"

    def __init__(self, message: str = "", *, detail_code: str | None = None) -> None:
        resolved = detail_code or _infer_network_detail_code(message)
        super().__init__(message, detail_code=resolved)


class ErpAuthResponseError(ErpAuthError):
    """非 200 HTTP 状态、响应超限、非法 JSON、业务 code 非 0 或缺少令牌。"""

    default_detail_code = "erp_auth_failed"


def _infer_network_detail_code(message: str) -> str:
    """兼容仅传固定脱敏文案构造的 ErpAuthNetworkError，不读取或暴露原始异常。"""
    if "超时" in message:
        return "erp_timeout"
    if "地址与访问主机不匹配" in message:
        return "erp_tls_hostname_mismatch"
    if "不受信任" in message:
        return "erp_tls_untrusted"
    if "TLS 证书" in message:
        return "erp_tls_verification_failed"
    return "erp_network_error"


def _classify_tls_error(exc: ssl.SSLError, *, scope: str = "认证请求") -> tuple[str, str]:
    """区分 TLS 证书不受信任、证书过期、指纹不匹配与地址不匹配（严格脱敏，不回显主机或证书原始内容）。"""
    text = str(exc).lower()
    verify_code = getattr(exc, "verify_code", None)
    if "fingerprint mismatch" in text:
        return "erp_tls_verification_failed", f"{scope} TLS 证书 SHA256 指纹与已确认值不匹配，已拦截连接"
    if verify_code == 10 or "certificate has expired" in text or "has expired" in text:
        return "erp_tls_verification_failed", f"{scope} TLS 证书已过期，已拦截连接"
    if (
        verify_code in (62, 63, 64)
        or "hostname mismatch" in text
        or "ip address mismatch" in text
        or "doesn't match" in text
    ):
        return "erp_tls_hostname_mismatch", f"{scope} TLS 证书地址与访问主机不匹配"
    if (
        verify_code in (18, 19, 20, 21)
        or "self-signed" in text
        or "self signed" in text
        or "unable to get local issuer" in text
        or "untrusted" in text
        or "certificate verify failed" in text
    ):
        return "erp_tls_untrusted", f"{scope} TLS 证书不受信任（自签名或根证书缺失）"
    return "erp_tls_verification_failed", f"{scope} TLS 证书或主机名校验失败"


def _normalize_cert_sha256(value: str | None) -> str | None:
    """校验并规范化证书 DER SHA-256 指纹（64 位十六进制），空白返回 None。"""
    if value is None:
        return None
    if type(value) is not str:
        raise ErpAuthConfigError("配置项 pinned_cert_sha256 必须为字符串或 None")
    cleaned = value.replace(":", "").replace(" ", "").strip().upper()
    if not cleaned:
        return None
    if len(cleaned) != 64 or any(c not in "0123456789ABCDEF" for c in cleaned):
        raise ErpAuthConfigError("配置项 pinned_cert_sha256 格式无效（须为 64 位十六进制字符）")
    return ":".join(cleaned[i:i + 2] for i in range(0, 64, 2))


def _validate_non_blank_str(name: str, value: object) -> str:
    if value is None or type(value) is not str or not value.strip():
        raise ErpAuthConfigError(f"配置项 {name} 缺失或为空白")
    return value


def _validate_base_url(raw_url: object) -> str:
    text = _validate_non_blank_str("ERP_BASE_URL", raw_url).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() != "https":
        raise ErpAuthConfigError("配置项 ERP_BASE_URL 必须使用 https:// 协议")
    if not parsed.hostname:
        raise ErpAuthConfigError("配置项 ERP_BASE_URL 缺少有效主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ErpAuthConfigError("配置项 ERP_BASE_URL 禁止内嵌账号或密码")
    if parsed.query or parsed.fragment:
        raise ErpAuthConfigError("配置项 ERP_BASE_URL 禁止携带查询参数或片段")
    return text


def _validate_timeout(timeout_seconds: object) -> float:
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise ErpAuthConfigError("请求超时 timeout_seconds 必须为正数")
    timeout = float(timeout_seconds)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ErpAuthConfigError("请求超时 timeout_seconds 必须为有限正数")
    return timeout


def _build_ssl_context(ca_bundle: str | None) -> ssl.SSLContext:
    """构建严格校验证书与主机名的 SSL 上下文；指定 CA 文件无效时立即报错。"""
    if ca_bundle is not None:
        if type(ca_bundle) is not str or not ca_bundle.strip():
            raise ErpAuthConfigError("配置项 ERP_CA_BUNDLE 不能为空白")
        ca_path = Path(ca_bundle)
        if not ca_path.is_file():
            raise ErpAuthConfigError("配置项 ERP_CA_BUNDLE 指定的证书文件不存在")
        try:
            context = ssl.create_default_context(cafile=str(ca_path))
        except (ssl.SSLError, OSError):
            raise ErpAuthConfigError("配置项 ERP_CA_BUNDLE 证书文件无效或无法读取") from None
    else:
        context = ssl.create_default_context()

    # 强制开启主机名与证书链验证，禁止降级关闭。
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


@dataclass(frozen=True)
class ErpAuthConfig:
    """ERP 认证配置（敏感字段隐藏于 repr 中）。"""

    base_url: str
    app_id: str = field(repr=False)
    app_secret: str = field(repr=False)
    ca_bundle: str | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    pinned_cert_sha256: str | None = None

    def __post_init__(self) -> None:
        normalized_url = _validate_base_url(self.base_url)
        valid_app_id = _validate_non_blank_str("ERP_APP_ID", self.app_id)
        valid_secret = _validate_non_blank_str("ERP_APP_SECRET", self.app_secret)
        valid_timeout = _validate_timeout(self.timeout_seconds)
        normalized_pin = _normalize_cert_sha256(self.pinned_cert_sha256)
        if self.ca_bundle is not None:
            _build_ssl_context(self.ca_bundle)

        object.__setattr__(self, "base_url", normalized_url)
        object.__setattr__(self, "app_id", valid_app_id)
        object.__setattr__(self, "app_secret", valid_secret)
        object.__setattr__(self, "timeout_seconds", valid_timeout)
        object.__setattr__(self, "pinned_cert_sha256", normalized_pin)

    def __repr__(self) -> str:
        return (
            f"ErpAuthConfig(base_url={self.base_url!r}, "
            f"ca_bundle={self.ca_bundle!r}, "
            f"pinned_cert={bool(self.pinned_cert_sha256)!r}, "
            f"timeout_seconds={self.timeout_seconds!r}, "
            "app_id='<redacted>', app_secret='<redacted>')"
        )


def load_erp_auth_config(
    env: Mapping[str, str] | None = None,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> ErpAuthConfig:
    """从环境变量映射加载并校验 ERP 认证配置。"""
    source = os.environ if env is None else env
    raw_ca = source.get("ERP_CA_BUNDLE")
    if raw_ca is not None and (type(raw_ca) is not str or not raw_ca.strip()):
        raise ErpAuthConfigError("配置项 ERP_CA_BUNDLE 不能为空白")

    return ErpAuthConfig(
        base_url=source.get("ERP_BASE_URL", ""),
        app_id=source.get("ERP_APP_ID", ""),
        app_secret=source.get("ERP_APP_SECRET", ""),
        ca_bundle=raw_ca,
        timeout_seconds=timeout_seconds,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止任何 HTTP 重定向，防止凭据或请求体被转发至其他目标。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ErpAuthNetworkError(f"认证请求收到重定向响应（HTTP {code}），已禁止跟随") from None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """在标准 TLS 链、有效期与主机名校验完成后，发送任何 HTTP 字节前强校验对端证书 SHA-256。"""

    def __init__(self, *args: Any, pinned_sha256: str, **kwargs: Any) -> None:
        self._pinned_sha256 = pinned_sha256
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        super().connect()
        der = self.sock.getpeercert(binary_form=True) if self.sock is not None else None
        actual = ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest()) if der else ""
        if not actual or not hmac.compare_digest(actual, self._pinned_sha256):
            try:
                self.close()
            finally:
                raise ssl.SSLCertVerificationError("TLS certificate fingerprint mismatch")


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """绑定证书 SHA-256 指纹校验的 HTTPSHandler（保留严格 TLS 与主机名校验）。"""

    def __init__(self, *, context: ssl.SSLContext, pinned_sha256: str) -> None:
        super().__init__(context=context)
        self._pinned_sha256 = pinned_sha256

    def https_open(self, req: urllib.request.Request) -> Any:
        def _factory(host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(
                host,
                pinned_sha256=self._pinned_sha256,
                context=self._context,
                **kwargs,
            )

        return self.do_open(_factory, req)


@lru_cache(maxsize=8)
def _use_system_loopback(old, new, time_bucket: int) -> bool:
    """Probe only local TCP listeners, once per 30 seconds across ERP pages."""
    try:
        with socket.create_connection(old, timeout=0.25):
            return False
    except (ConnectionRefusedError, socket.timeout):
        try:
            with socket.create_connection(new, timeout=0.25):
                return True
        except OSError:
            return False
    except OSError:
        return False


def _erp_proxy_handler():
    proxies = urllib.request.getproxies()
    registry = getattr(urllib.request, "getproxies_registry", None)
    if registry and proxies.get("https"):
        try:
            system = registry().get("https")
            old, new = (urllib.parse.urlsplit(url or "") for url in (proxies["https"], system))
            if (old.hostname == new.hostname and old.hostname in {"127.0.0.1", "::1"}
                    and old.scheme == new.scheme == "http"
                    and old.username is None and new.username is None
                    and old.port and new.port and old.port != new.port
                    and _use_system_loopback((old.hostname, old.port), (new.hostname, new.port),
                                             int(time.monotonic() // 30))):
                proxies = {**proxies, "https": system}
        except (ValueError, OSError):
            pass
    return urllib.request.ProxyHandler(proxies)


def _build_https_opener(
    ssl_context: ssl.SSLContext,
    redirect_handler: urllib.request.HTTPRedirectHandler,
    *,
    pinned_cert_sha256: str | None = None,
) -> urllib.request.OpenerDirector:
    norm_pin = _normalize_cert_sha256(pinned_cert_sha256)
    if norm_pin is not None:
        return urllib.request.build_opener(
            _erp_proxy_handler(),
            _PinnedHTTPSHandler(context=ssl_context, pinned_sha256=norm_pin),
            redirect_handler,
        )
    return urllib.request.build_opener(
        _erp_proxy_handler(),
        urllib.request.HTTPSHandler(context=ssl_context),
        redirect_handler,
    )


def _default_send(
    request: urllib.request.Request,
    *,
    timeout: float,
    ssl_context: ssl.SSLContext,
    pinned_cert_sha256: str | None = None,
) -> tuple[int, bytes]:
    opener = _build_https_opener(
        ssl_context,
        _NoRedirectHandler(),
        pinned_cert_sha256=pinned_cert_sha256,
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            if 300 <= status < 400:
                raise ErpAuthNetworkError(
                    f"认证请求收到重定向响应（HTTP {status}），已禁止跟随"
                ) from None
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ErpAuthResponseError("认证响应体超过允许大小上限") from None
            return int(status), raw
    except ErpAuthError:
        raise
    except urllib.error.HTTPError as exc:
        code = exc.code
        if 300 <= code < 400:
            raise ErpAuthNetworkError(
                f"认证请求收到重定向响应（HTTP {code}），已禁止跟随",
                detail_code="erp_network_error",
            ) from None
        if code == 403:
            raise ErpAuthResponseError(
                "认证请求权限不足：HTTP 403",
                detail_code="erp_permission_denied",
            ) from None
        if code == 401:
            raise ErpAuthResponseError(
                "认证请求认证失败：HTTP 401",
                detail_code="erp_auth_failed",
            ) from None
        raise ErpAuthResponseError(f"认证请求失败：HTTP {code}", detail_code="erp_auth_failed") from None
    except (ssl.SSLCertVerificationError, ssl.SSLError) as exc:
        detail_code, msg = _classify_tls_error(exc, scope="认证请求")
        raise ErpAuthNetworkError(msg, detail_code=detail_code) from None
    except (TimeoutError, socket.timeout):
        raise ErpAuthNetworkError("认证请求超时", detail_code="erp_timeout") from None
    except http.client.HTTPException:
        raise ErpAuthNetworkError("认证请求 HTTP 协议响应异常", detail_code="erp_network_error") from None
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (ssl.SSLCertVerificationError, ssl.SSLError)):
            detail_code, msg = _classify_tls_error(reason, scope="认证请求")
            raise ErpAuthNetworkError(msg, detail_code=detail_code) from None
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ErpAuthNetworkError("认证请求超时", detail_code="erp_timeout") from None
        raise ErpAuthNetworkError("认证请求网络连接失败", detail_code="erp_network_error") from None


@dataclass(frozen=True)
class ErpAccessToken:
    """内存态 OAuth 访问令牌（隐藏令牌值，支持按 expires_in 提前续期）。"""

    access_token: str = field(repr=False)
    expires_in: int | None
    fetched_at_monotonic: float
    token_type: str = "Bearer"

    def is_expiring(self, *, now_monotonic: float | None = None, skew_seconds: float | None = None) -> bool:
        if self.expires_in is None:
            return False
        now = time.monotonic() if now_monotonic is None else now_monotonic
        skew = min(60.0, max(1.0, self.expires_in * 0.1)) if skew_seconds is None else max(0.0, float(skew_seconds))
        effective_ttl = max(0.0, float(self.expires_in) - skew)
        return (now - self.fetched_at_monotonic) >= effective_ttl

    def __repr__(self) -> str:
        return (
            f"ErpAccessToken(token_type={self.token_type!r}, "
            f"expires_in={self.expires_in!r}, access_token='<redacted>')"
        )


def _parse_access_token_bundle(
    status_code: int,
    raw_body: bytes,
    *,
    now_monotonic: float | None = None,
) -> ErpAccessToken:
    """严格校验 HTTP 200、code 为数字 0（排除布尔值）且 data.access_token 为非空白字符串。"""
    if 300 <= status_code < 400:
        raise ErpAuthNetworkError(f"认证请求收到重定向响应（HTTP {status_code}），已禁止跟随")
    if status_code == 403:
        raise ErpAuthResponseError("认证请求权限不足：HTTP 403", detail_code="erp_permission_denied")
    if status_code != 200:
        raise ErpAuthResponseError(f"认证请求失败：HTTP {status_code}", detail_code="erp_auth_failed")

    if len(raw_body) > MAX_RESPONSE_BYTES:
        raise ErpAuthResponseError("认证响应体超过允许大小上限")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ErpAuthResponseError("认证响应不是合法 JSON") from None

    if not isinstance(payload, dict):
        raise ErpAuthResponseError("认证响应结构非法：根节点必须为 JSON 对象")

    code = payload.get("code")
    # 排除布尔值（Python 中 isinstance(False, int) 为 True 且 False == 0）。
    if type(code) is not int or code != 0:
        raise ErpAuthResponseError("认证业务状态失败：code 不为数字 0")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise ErpAuthResponseError("认证响应缺少有效的 data 对象")

    token = data.get("access_token")
    if type(token) is not str or not token.strip():
        raise ErpAuthResponseError("认证响应缺少有效的 data.access_token")

    raw_expires = data.get("expires_in")
    expires_in: int | None = None
    if type(raw_expires) is int and raw_expires > 0:
        expires_in = raw_expires
    elif type(raw_expires) is str and raw_expires.strip().isdigit() and int(raw_expires.strip()) > 0:
        expires_in = int(raw_expires.strip())

    raw_type = data.get("token_type")
    token_type = raw_type.strip() if (type(raw_type) is str and raw_type.strip()) else "Bearer"
    return ErpAccessToken(
        access_token=token,
        expires_in=expires_in,
        fetched_at_monotonic=time.monotonic() if now_monotonic is None else now_monotonic,
        token_type=token_type,
    )


def _parse_access_token(status_code: int, raw_body: bytes) -> str:
    return _parse_access_token_bundle(status_code, raw_body).access_token


class ErpAuthClient:
    """ERP OAuth access-token 独立客户端（仅内存使用，禁止凭据泄露）。"""

    def __init__(
        self,
        config: ErpAuthConfig,
        *,
        http_sender: HttpSender | None = None,
    ) -> None:
        if not isinstance(config, ErpAuthConfig):
            raise ErpAuthConfigError("config 必须为 ErpAuthConfig 实例")
        self._config = config
        if http_sender is not None:
            self._http_sender: HttpSender = http_sender
        elif config.pinned_cert_sha256 is not None:
            pin = config.pinned_cert_sha256

            def _pinned_send(
                request: urllib.request.Request,
                *,
                timeout: float,
                ssl_context: ssl.SSLContext,
            ) -> tuple[int, bytes]:
                return _default_send(
                    request,
                    timeout=timeout,
                    ssl_context=ssl_context,
                    pinned_cert_sha256=pin,
                )

            self._http_sender = _pinned_send
        else:
            self._http_sender = _default_send
        # 直接拼接保留 /lingxing-erp 前缀（禁止使用 urljoin，否则绝对路径会吞掉前缀）。
        self._auth_url = f"{config.base_url}{AUTH_PATH}"

    @property
    def auth_url(self) -> str:
        return self._auth_url

    def __repr__(self) -> str:
        return (
            f"ErpAuthClient(auth_url={self._auth_url!r}, "
            f"timeout_seconds={self._config.timeout_seconds!r})"
        )

    def fetch_token_bundle(self, *, now_monotonic: float | None = None) -> ErpAccessToken:
        """发送 POST JSON 认证请求并返回含 expires_in 的内存令牌对象。"""
        ssl_context = _build_ssl_context(self._config.ca_bundle)
        body = json.dumps(
            {
                "appId": self._config.app_id,
                "appSecret": self._config.app_secret,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            self._auth_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        status_code, raw_body = self._http_sender(
            request,
            timeout=self._config.timeout_seconds,
            ssl_context=ssl_context,
        )
        return _parse_access_token_bundle(status_code, raw_body, now_monotonic=now_monotonic)

    def fetch_access_token(self) -> str:
        """发送 POST JSON 认证请求并返回 access_token（仅在内存中返回）。"""
        return self.fetch_token_bundle().access_token
