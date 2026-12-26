"""03-H-R1｜ERP 认证客户端离线单元测试（虚构凭据 + 模拟 HTTP 响应，严禁联网）。"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthClient,
    ErpAuthConfig,
    ErpAuthConfigError,
    ErpAuthNetworkError,
    ErpAuthResponseError,
    _NoRedirectHandler,
    _build_ssl_context,
    load_erp_auth_config,
)

FAKE_BASE_URL = "https://47.107.76.124/lingxing-erp"
FAKE_APP_ID = "fake-admin-id-000"
FAKE_APP_SECRET = "fake-super-secret-xyz-999"
FAKE_TOKEN = "fake-access-token-abc-123456"
EXPECTED_AUTH_URL = "https://47.107.76.124/lingxing-erp/api/auth-server/oauth/access-token"


def _make_config(
    *,
    base_url: str = FAKE_BASE_URL,
    ca_bundle: str | None = None,
    timeout_seconds: float = 5.0,
) -> ErpAuthConfig:
    return ErpAuthConfig(
        base_url=base_url,
        app_id=FAKE_APP_ID,
        app_secret=FAKE_APP_SECRET,
        ca_bundle=ca_bundle,
        timeout_seconds=timeout_seconds,
    )


def test_success_preserves_prefix_sends_expected_json_and_returns_token() -> None:
    """正常认证：保留 /lingxing-erp 路径前缀，发送正确 POST JSON 与超时，开启严格 TLS 并返回令牌。"""
    captured: dict[str, object] = {}

    def _fake_sender(
        request: urllib.request.Request,
        *,
        timeout: float,
        ssl_context: ssl.SSLContext,
    ) -> tuple[int, bytes]:
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["content_type"] = request.get_header("Content-type")
        captured["body"] = json.loads((request.data or b"").decode("utf-8"))
        captured["timeout"] = timeout
        captured["check_hostname"] = ssl_context.check_hostname
        captured["verify_mode"] = ssl_context.verify_mode
        return 200, json.dumps(
            {
                "code": 0,
                "message": "ok",
                "data": {"access_token": FAKE_TOKEN, "expires_in": 7200, "token_type": "Bearer"},
            }
        ).encode("utf-8")

    cfg = _make_config(base_url=f"{FAKE_BASE_URL}/", timeout_seconds=8.0)
    client = ErpAuthClient(cfg, http_sender=_fake_sender)
    token = client.fetch_access_token()

    assert token == FAKE_TOKEN
    assert captured["url"] == EXPECTED_AUTH_URL
    assert captured["method"] == "POST"
    assert captured["content_type"] == "application/json"
    assert captured["body"] == {"appId": FAKE_APP_ID, "appSecret": FAKE_APP_SECRET}
    assert captured["timeout"] == 8.0
    assert captured["check_hostname"] is True
    assert captured["verify_mode"] == ssl.CERT_REQUIRED


def test_load_config_from_env_and_redacted_repr() -> None:
    """从环境变量字典读取配置，repr 绝不暴露 appId/appSecret。"""
    cfg = load_erp_auth_config(
        {
            "ERP_BASE_URL": FAKE_BASE_URL,
            "ERP_APP_ID": FAKE_APP_ID,
            "ERP_APP_SECRET": FAKE_APP_SECRET,
        }
    )
    client = ErpAuthClient(cfg)

    assert cfg.base_url == FAKE_BASE_URL
    assert cfg.ca_bundle is None
    assert client.auth_url == EXPECTED_AUTH_URL
    for text in (repr(cfg), repr(client)):
        assert FAKE_APP_ID not in text
        assert FAKE_APP_SECRET not in text


@pytest.mark.parametrize(
    "missing_key",
    ["ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET"],
)
def test_missing_or_blank_required_env_fails_before_request(missing_key: str) -> None:
    """必要配置缺失或为空白时在发请求前报错，且不泄露其他凭据。"""
    env = {
        "ERP_BASE_URL": FAKE_BASE_URL,
        "ERP_APP_ID": FAKE_APP_ID,
        "ERP_APP_SECRET": FAKE_APP_SECRET,
    }
    del env[missing_key]
    with pytest.raises(ErpAuthConfigError) as exc_info:
        load_erp_auth_config(env)
    assert missing_key in str(exc_info.value)
    assert FAKE_APP_SECRET not in str(exc_info.value)

    env[missing_key] = "   "
    with pytest.raises(ErpAuthConfigError):
        load_erp_auth_config(env)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://47.107.76.124/lingxing-erp",
        "ftp://47.107.76.124/lingxing-erp",
        "47.107.76.124/lingxing-erp",
        "https://user:pass@47.107.76.124/lingxing-erp",
        "https://47.107.76.124/lingxing-erp?debug=1",
        "https://47.107.76.124/lingxing-erp#frag",
    ],
)
def test_invalid_or_non_https_base_url_rejected(bad_url: str) -> None:
    """非 HTTPS、内嵌凭据或携带 query/fragment 的基地址必须拒绝。"""
    with pytest.raises(ErpAuthConfigError):
        _make_config(base_url=bad_url)


def test_invalid_ca_bundle_and_timeout_fail_before_request(tmp_path: Path) -> None:
    """CA 证书文件不存在、内容无效、为空白或超时非法时在请求前报错。"""
    missing_ca = tmp_path / "missing.pem"
    with pytest.raises(ErpAuthConfigError, match="ERP_CA_BUNDLE"):
        _make_config(ca_bundle=str(missing_ca))

    bad_ca = tmp_path / "bad.pem"
    bad_ca.write_text("not a valid certificate", encoding="utf-8")
    with pytest.raises(ErpAuthConfigError, match="ERP_CA_BUNDLE"):
        _make_config(ca_bundle=str(bad_ca))

    with pytest.raises(ErpAuthConfigError, match="ERP_CA_BUNDLE"):
        _make_config(ca_bundle="   ")

    for bad_timeout in (0, -1, True, float("nan"), float("inf")):
        with pytest.raises(ErpAuthConfigError):
            _make_config(timeout_seconds=bad_timeout)  # type: ignore[arg-type]


def test_build_ssl_context_always_verifies_cert_and_hostname() -> None:
    """默认 SSL 上下文必须开启证书与主机名校验。"""
    ctx = _build_ssl_context(None)
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED


def test_default_transport_handles_tls_timeout_and_redirect_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认 urllib 传输层遇到证书异常、超时和重定向均安全拦截且不泄露凭据。"""

    class _FakeOpener:
        def __init__(self, behavior: Exception) -> None:
            self._behavior = behavior

        def open(self, request: urllib.request.Request, timeout: float = 0):
            raise self._behavior

    # 1. TLS 证书验证异常
    cert_err = urllib.error.URLError(ssl.SSLCertVerificationError(f"bad cert for {FAKE_APP_SECRET}"))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: _FakeOpener(cert_err))
    with pytest.raises(ErpAuthNetworkError, match="TLS") as e1:
        ErpAuthClient(_make_config()).fetch_access_token()
    assert FAKE_APP_SECRET not in str(e1.value)

    # 2. 请求超时
    timeout_err = urllib.error.URLError(TimeoutError(f"timed out {FAKE_APP_ID}"))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: _FakeOpener(timeout_err))
    with pytest.raises(ErpAuthNetworkError, match="超时") as e2:
        ErpAuthClient(_make_config()).fetch_access_token()
    assert FAKE_APP_ID not in str(e2.value)

    # 3. HTTP 重定向被 _NoRedirectHandler 阻止
    handler = _NoRedirectHandler()
    dummy_req = urllib.request.Request(EXPECTED_AUTH_URL, method="POST")
    with pytest.raises(ErpAuthNetworkError, match="重定向") as e3:
        handler.redirect_request(dummy_req, None, 302, "Found", {}, "https://evil.example/steal")  # type: ignore[arg-type]
    assert "evil.example" not in str(e3.value)

    # 4. 直接模拟 sender 返回 302/307 状态码也被拦截
    def _redir_sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 307, b""

    with pytest.raises(ErpAuthNetworkError, match="重定向"):
        ErpAuthClient(_make_config(), http_sender=_redir_sender).fetch_access_token()


@pytest.mark.parametrize("http_status", [401, 403, 500])
def test_non_200_http_status_rejected_without_raw_body_leak(http_status: int) -> None:
    """非 200 状态码拒绝，且异常消息不泄露原始响应体或密钥。"""
    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return http_status, f'{{"echo":"{FAKE_APP_SECRET}","token":"{FAKE_TOKEN}"}}'.encode("utf-8")

    with pytest.raises(ErpAuthResponseError, match=str(http_status)) as exc_info:
        ErpAuthClient(_make_config(), http_sender=_sender).fetch_access_token()
    assert FAKE_APP_SECRET not in str(exc_info.value)
    assert FAKE_TOKEN not in str(exc_info.value)


@pytest.mark.parametrize(
    "raw_body",
    [
        b"<html>error</html>",
        b'["not-an-object"]',
        json.dumps({"code": 1, "message": f"bad {FAKE_APP_SECRET}", "data": {"access_token": FAKE_TOKEN}}).encode("utf-8"),
        json.dumps({"code": False, "data": {"access_token": FAKE_TOKEN}}).encode("utf-8"),
        json.dumps({"code": "0", "data": {"access_token": FAKE_TOKEN}}).encode("utf-8"),
        json.dumps({"code": 0.0, "data": {"access_token": FAKE_TOKEN}}).encode("utf-8"),
        json.dumps({"code": None, "data": {"access_token": FAKE_TOKEN}}).encode("utf-8"),
        json.dumps({"code": 0, "data": None}).encode("utf-8"),
        json.dumps({"code": 0, "data": {}}).encode("utf-8"),
        json.dumps({"code": 0, "data": {"access_token": ""}}).encode("utf-8"),
        json.dumps({"code": 0, "data": {"access_token": "   "}}).encode("utf-8"),
        json.dumps({"code": 0, "data": {"access_token": 12345}}).encode("utf-8"),
    ],
)
def test_invalid_json_business_code_or_missing_token_rejected_safely(raw_body: bytes) -> None:
    """非法 JSON、非对象、业务 code 非数字 0（含 bool False/字符串/浮点）、缺失或空白令牌均拒绝且脱敏。"""
    def _sender(request: urllib.request.Request, *, timeout: float, ssl_context: ssl.SSLContext):
        return 200, raw_body

    with pytest.raises(ErpAuthResponseError) as exc_info:
        ErpAuthClient(_make_config(), http_sender=_sender).fetch_access_token()
    msg = str(exc_info.value)
    assert FAKE_APP_SECRET not in msg
    assert FAKE_TOKEN not in msg
    assert "html" not in msg
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None or exc_info.value.__suppress_context__ is True


@pytest.mark.parametrize("protocol_exc_cls", ["BadStatusLine", "HTTPException"])
def test_http_protocol_exception_is_redacted_in_message_and_traceback(
    monkeypatch: pytest.MonkeyPatch,
    protocol_exc_cls: str,
) -> None:
    """03-H-R1a：http.client 协议异常须转为脱敏 ErpAuthNetworkError，文本与格式化回溯均不含原始响应标记。"""
    import http.client
    import traceback

    marker = "SYNTHETIC_RESPONSE_MARKER"
    exc_instance = getattr(http.client, protocol_exc_cls)(marker)

    def _raise_protocol(self, request, timeout=None):  # type: ignore[no-untyped-def]
        raise exc_instance

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _raise_protocol)

    with pytest.raises(ErpAuthNetworkError) as exc_info:
        ErpAuthClient(_make_config()).fetch_access_token()

    formatted_tb = "".join(
        traceback.format_exception(
            type(exc_info.value), exc_info.value, exc_info.value.__traceback__
        )
    )
    assert marker not in str(exc_info.value)
    assert marker not in formatted_tb
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True

