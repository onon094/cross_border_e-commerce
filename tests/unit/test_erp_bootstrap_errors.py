"""bootstrap.py 与只读 ERP 客户端错误分类离线单元测试（零外网、零真实凭据）。"""

from __future__ import annotations

import socket
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from ecommerce_agent_platform.infrastructure.erp import readonly_client as rc
from ecommerce_agent_platform.infrastructure.erp.auth_client import ErpAuthConfigError
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ErpReadOnlyAuthError,
    ErpReadOnlyNetworkError,
)
from ecommerce_agent_platform.interface.web.bootstrap import (
    bootstrap_runtime,
    classify_erp_error,
    erp_bootstrap_status,
    reset_bootstrap,
)

FAKE_SECRET = "fake-erp-secret-do-not-leak-999"


def _clear_erp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET", "ERP_CA_BUNDLE", "ERP_DEMO_SKU"):
        monkeypatch.delenv(name, raising=False)


def teardown_function() -> None:
    reset_bootstrap()


def test_bootstrap_missing_env_reports_unconfigured_without_mock_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_erp_env(monkeypatch)
    monkeypatch.setenv("ERP_DATA_SQLITE_PATH", str(tmp_path / "cache.sqlite3"))
    svc = bootstrap_runtime(force=True)
    status = erp_bootstrap_status()
    assert status["configured"] is False
    assert status["category"] == "配置缺失"
    assert status["reason_code"] == "erp_client_unconfigured"
    assert set(status["missing_env_vars"]) == {"ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET"}

    res = svc.read("products", {"sku_key": "DEMO-01"}, mode="erp")
    assert res["status"] == "error"
    assert res["reason_code"] == "erp_client_unconfigured"
    assert res["meta"]["is_mock"] is False


def test_bootstrap_invalid_ca_or_http_url_reports_config_invalid_not_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_erp_env(monkeypatch)
    monkeypatch.setenv("ERP_DATA_SQLITE_PATH", str(tmp_path / "cache.sqlite3"))
    monkeypatch.setenv("ERP_BASE_URL", "https://erp.example.invalid/lingxing-erp")
    monkeypatch.setenv("ERP_APP_ID", "fake-id")
    monkeypatch.setenv("ERP_APP_SECRET", FAKE_SECRET)
    monkeypatch.setenv("ERP_CA_BUNDLE", str(tmp_path / "missing-ca.pem"))

    svc = bootstrap_runtime(force=True)
    status = erp_bootstrap_status()
    assert status["configured"] is False
    assert status["category"] == "配置无效"
    assert status["reason_code"] == "erp_config_invalid"
    assert FAKE_SECRET not in str(status)

    res = svc.read("products", {"sku_key": "DEMO-01"}, mode="erp")
    assert res["status"] == "error"
    assert res["reason_code"] == "erp_config_invalid"
    assert res["meta"]["is_mock"] is False
    assert FAKE_SECRET not in str(res)


def test_classify_all_six_required_erp_error_categories() -> None:
    # 1. 配置缺失
    assert classify_erp_error(None)["reason_code"] == "erp_client_unconfigured"
    # 2. 配置无效
    assert classify_erp_error(ErpAuthConfigError("bad url"))["reason_code"] == "erp_config_invalid"
    # 3. 证书不受信任
    untrusted = ssl.SSLCertVerificationError("certificate verify failed: self-signed certificate")
    assert classify_erp_error(untrusted)["reason_code"] == "erp_tls_untrusted"
    # 4. 证书地址不匹配
    mismatch = ssl.SSLCertVerificationError("Hostname mismatch, certificate is not valid for host")
    assert classify_erp_error(mismatch)["reason_code"] == "erp_tls_hostname_mismatch"
    # 5. 网络超时
    assert classify_erp_error(TimeoutError("timed out"))["reason_code"] == "erp_timeout"
    assert classify_erp_error(socket.timeout("timed out"))["reason_code"] == "erp_timeout"
    # 6. 认证失败 & 权限不足
    err_401 = urllib.error.HTTPError("https://erp.example.invalid", 401, "unauth", {}, None)
    err_403 = urllib.error.HTTPError("https://erp.example.invalid", 403, "forbidden", {}, None)
    assert classify_erp_error(err_401)["reason_code"] == "erp_auth_failed"
    assert classify_erp_error(err_403)["reason_code"] == "erp_permission_denied"
    assert classify_erp_error(ErpReadOnlyAuthError("401", detail_code="erp_auth_failed"))["reason_code"] == "erp_auth_failed"
    assert classify_erp_error(ErpReadOnlyAuthError("403", detail_code="erp_permission_denied"))["reason_code"] == "erp_permission_denied"
    assert classify_erp_error(ErpReadOnlyNetworkError("tls", detail_code="erp_tls_untrusted"))["reason_code"] == "erp_tls_untrusted"


@pytest.mark.parametrize(
    "raised, expected_reason, expected_detail",
    [
        (ssl.SSLCertVerificationError("self-signed certificate"), "erp_network_error", "erp_tls_untrusted"),
        (ssl.SSLCertVerificationError("Hostname mismatch"), "erp_network_error", "erp_tls_hostname_mismatch"),
        (TimeoutError("timeout"), "erp_network_error", "erp_timeout"),
        (urllib.error.HTTPError("https://erp.example.invalid", 401, "unauth", {}, None), "erp_auth_error", "erp_auth_failed"),
        (urllib.error.HTTPError("https://erp.example.invalid", 403, "denied", {}, None), "erp_auth_error", "erp_permission_denied"),
    ],
)
def test_readonly_default_send_preserves_reason_code_and_adds_detail_code(
    monkeypatch: pytest.MonkeyPatch,
    raised: BaseException,
    expected_reason: str,
    expected_detail: str,
) -> None:
    class _FailOpener:
        def open(self, req: urllib.request.Request, timeout: float) -> Any:
            raise raised

    monkeypatch.setattr(urllib.request, "build_opener", lambda *args, **kwargs: _FailOpener())
    req = urllib.request.Request("https://erp.example.invalid/lingxing-erp/api/v1/products")
    with pytest.raises((ErpReadOnlyNetworkError, ErpReadOnlyAuthError)) as exc_info:
        rc._default_send(req, timeout=3.0, ssl_context=ssl.create_default_context())
    err = exc_info.value
    assert err.reason_code == expected_reason
    assert err.error_detail_code == expected_detail
    assert classify_erp_error(err)["reason_code"] == expected_detail
    assert err.__cause__ is None
