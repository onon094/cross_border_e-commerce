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


@pytest.mark.parametrize(
    "raised, expected_reason, expected_detail",
    [
        (TimeoutError("auth timeout"), "erp_network_error", "erp_timeout"),
        (ssl.SSLCertVerificationError("self-signed certificate"), "erp_network_error", "erp_tls_untrusted"),
        (ssl.SSLCertVerificationError("Hostname mismatch"), "erp_network_error", "erp_tls_hostname_mismatch"),
        (urllib.error.HTTPError("https://erp.example.invalid", 401, "unauth", {}, None), "erp_auth_error", "erp_auth_failed"),
        (urllib.error.HTTPError("https://erp.example.invalid", 403, "denied", {}, None), "erp_auth_error", "erp_permission_denied"),
    ],
)
def test_auth_and_read_detail_codes_propagate_through_service_gateway_and_http(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    raised: BaseException,
    expected_reason: str,
    expected_detail: str,
) -> None:
    import json
    import threading
    from ecommerce_agent_platform.infrastructure.database.contracts import make_envelope
    from ecommerce_agent_platform.infrastructure.database.service import DataService
    from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
    from ecommerce_agent_platform.infrastructure.erp import auth_client as ac
    from ecommerce_agent_platform.infrastructure.erp.auth_client import ErpAuthConfig
    from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient
    from ecommerce_agent_platform.interface.web.adapters.gateway import DataGateway, reset_gateway
    from ecommerce_agent_platform.interface.web.adapters.registry import register_data_service, reset_registry
    from ecommerce_agent_platform.interface.web.module_data import profit_from_mode
    from ecommerce_agent_platform.interface.web.server import make_server
    from ecommerce_agent_platform.interface.web.services import SUPPLY

    real_build_opener = urllib.request.build_opener

    class _FailOpener:
        def open(self, req: urllib.request.Request, timeout: float) -> Any:
            raise raised

    monkeypatch.setattr(urllib.request, "build_opener", lambda *args, **kwargs: _FailOpener())
    monkeypatch.setattr(ac.urllib.request, "build_opener", lambda *args, **kwargs: _FailOpener())

    # 1. 认证阶段错误透传（auth_client -> readonly_client._get_bearer_token）
    auth_cfg = ErpAuthConfig(
        base_url="https://erp.example.invalid/lingxing-erp",
        app_id="fake-id",
        app_secret=FAKE_SECRET,
    )
    auth_readonly = ErpReadOnlyClient(auth_config=auth_cfg)
    store = SqliteDataStore(tmp_path / "detail_audit.sqlite3")
    svc = DataService(erp_client=auth_readonly, sqlite_store=store)
    try:
        auth_env = svc.read("inventory", {"sku_key": "DEMO-01", "limit": 1, "offset": 0}, mode="erp")
        assert auth_env["status"] == "error"
        assert auth_env["reason_code"] == expected_reason
        assert auth_env["error_detail_code"] == expected_detail
        assert auth_env["meta"]["error_detail_code"] == expected_detail
        assert auth_env["meta"]["is_mock"] is False
        assert FAKE_SECRET not in json.dumps(auth_env, ensure_ascii=False)

        # 2. 数据读取阶段错误透传（DataService -> DataGateway -> SUPPLY / profit / HTTP）
        read_readonly = ErpReadOnlyClient(
            base_url="https://erp.example.invalid/lingxing-erp",
            access_token="fake-token-no-leak",
        )
        read_svc = DataService(erp_client=read_readonly, sqlite_store=store)
        register_data_service(read_svc)
        reset_gateway()

        gw_res = DataGateway().read("inventory", {"sku_key": "DEMO-01", "limit": 1, "offset": 0}, "erp")
        assert gw_res["reason_code"] == expected_reason
        assert gw_res["error_detail_code"] == expected_detail
        assert gw_res["meta"]["error_detail_code"] == expected_detail
        assert gw_res["meta"]["is_mock"] is False

        sup_res = SUPPLY.replenishment({
            "mode": "erp",
            "sku_key": "DEMO-01",
            "store_id": "001",
            "warehouse_id": "WH-01",
            "budget_cny": "1000.00",
            "safety_days": 7,
        })
        assert sup_res["status"] == "error"
        assert sup_res["error_detail_code"] == expected_detail
        assert sup_res["meta"]["error_detail_code"] == expected_detail
        assert sup_res["is_mock"] is False

        cat_res = SUPPLY.catalog({"mode": "erp"})
        assert cat_res["status"] == "error"
        assert cat_res["error_detail_code"] == expected_detail
        assert cat_res["meta"]["error_detail_code"] == expected_detail

        prof_res = profit_from_mode(
            {"mode": "erp", "currency": "USD"},
            lambda _p: {"status": "error", "message": "no fallback"},
        )
        assert prof_res["status"] == "error"
        assert prof_res["error_detail_code"] == expected_detail
        assert prof_res["meta"]["error_detail_code"] == expected_detail

        # HTTP 实际响应也必须带白名单 error_detail_code（先启动服务触发 bootstrap，再注入测试 DataService）
        httpd = make_server("127.0.0.1", 0)
        port = httpd.server_address[1]
        register_data_service(read_svc)
        reset_gateway()
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            # 用真实 build_opener（绕过代理）访问回环测试端口
            loop_opener = real_build_opener(urllib.request.ProxyHandler({}))
            with loop_opener.open(f"http://127.0.0.1:{port}/api/supply-chain/catalog?mode=erp", timeout=10) as resp:
                http_payload = json.loads(resp.read().decode("utf-8"))
            assert http_payload["status"] == "error"
            assert http_payload["reason_code"] == expected_reason
            assert http_payload["error_detail_code"] == expected_detail
            assert http_payload["meta"]["error_detail_code"] == expected_detail
            assert http_payload["is_mock"] is False

            post_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/supply-chain/replenishment",
                data=json.dumps({
                    "mode": "erp",
                    "sku_key": "DEMO-01",
                    "store_id": "001",
                    "warehouse_id": "WH-01",
                    "budget_cny": "1000.00",
                    "safety_days": 7,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with loop_opener.open(post_req, timeout=10) as resp:
                rep_payload = json.loads(resp.read().decode("utf-8"))
            assert rep_payload["status"] == "error"
            assert rep_payload["reason_code"] == expected_reason
            assert rep_payload["error_detail_code"] == expected_detail
            assert rep_payload["meta"]["error_detail_code"] == expected_detail
            assert rep_payload["is_mock"] is False
        finally:
            httpd.shutdown()
            httpd.server_close()

        # 非白名单细分码不得透出
        sanitized = make_envelope(
            status="error",
            data=[],
            mode="erp",
            source="erp:inventory",
            reason_code="erp_network_error",
            error_detail_code=f"leak-{FAKE_SECRET}",
            message="脱敏",
        )
        assert "error_detail_code" not in sanitized
        assert "error_detail_code" not in sanitized["meta"]
    finally:
        reset_registry()
        reset_gateway()
        store.close()


def test_powershell_setup_script_validates_atomically_and_clears_stale_values(tmp_path: Path) -> None:
    import shutil
    import subprocess

    pwsh = shutil.which("powershell.exe") or shutil.which("powershell")
    if pwsh is None:
        pytest.skip("PowerShell unavailable")

    script_path = Path(__file__).resolve().parents[2] / "config" / "erp_data" / "setup_teaching_erp_env.example.ps1"
    valid_ca = tmp_path / "dummy_ca.pem"
    valid_ca.write_text("dummy-not-a-real-cert", encoding="utf-8")
    missing_ca = tmp_path / "missing_ca.pem"

    ps_test = f"""
$ErrorActionPreference = 'Stop'
$script = '{str(script_path)}'
$secOld = ConvertTo-SecureString 'fake-old-secret-123' -AsPlainText -Force
$secNew = ConvertTo-SecureString 'fake-new-secret-456' -AsPlainText -Force
$secId1 = ConvertTo-SecureString 'fake-id-1' -AsPlainText -Force
$secId2 = ConvertTo-SecureString 'fake-id-2' -AsPlainText -Force

# 1. 首次合法配置
$out1 = (& $script -BaseUrl 'https://old.example.invalid/lingxing-erp' -AppId $secId1 -AppSecret $secOld -CaBundle '{str(valid_ca)}' -DemoSku 'OLD-SKU' -NonInteractive) 6>&1 | Out-String
if ($env:ERP_BASE_URL -ne 'https://old.example.invalid/lingxing-erp') {{ throw 'step1 base_url mismatch' }}
if ($env:ERP_DEMO_SKU -ne 'OLD-SKU') {{ throw 'step1 sku mismatch' }}
if ($env:ERP_CA_BUNDLE -ne '{str(valid_ca)}') {{ throw 'step1 ca mismatch' }}
if ($out1 -match 'len=|fake-old-secret') {{ throw 'step1 leaked secret or length' }}

# 2. CA 路径无效时抛出异常且保留旧配置（不得半写入）
$failed = $false
try {{
    . $script -BaseUrl 'https://new.example.invalid/lingxing-erp' -AppId $secId2 -AppSecret $secNew -CaBundle '{str(missing_ca)}' -DemoSku 'NEW-SKU' -NonInteractive
}} catch {{
    $failed = $true
}}
if (-not $failed) {{ throw 'step2 expected failure' }}
if ($env:ERP_BASE_URL -ne 'https://old.example.invalid/lingxing-erp') {{ throw 'step2 corrupted base_url' }}
if ($env:ERP_APP_ID -ne 'fake-id-1') {{ throw 'step2 corrupted app_id' }}
if ($env:ERP_APP_SECRET -ne 'fake-old-secret-123') {{ throw 'step2 corrupted app_secret' }}
if ($env:ERP_DEMO_SKU -ne 'OLD-SKU') {{ throw 'step2 corrupted sku' }}

# 3. 留空 SKU 与 CA 的重复配置应清除旧值，且不打印长度或密钥
$out3 = (. $script -BaseUrl 'https://new.example.invalid/lingxing-erp' -AppId $secId2 -AppSecret $secNew -CaBundle '' -DemoSku '' -NonInteractive) 6>&1 | Out-String
if ($env:ERP_BASE_URL -ne 'https://new.example.invalid/lingxing-erp') {{ throw 'step3 base_url mismatch' }}
if ($env:ERP_APP_ID -ne 'fake-id-2') {{ throw 'step3 app_id mismatch' }}
if ($null -ne $env:ERP_DEMO_SKU) {{ throw 'step3 stale sku not cleared' }}
if ($null -ne $env:ERP_CA_BUNDLE) {{ throw 'step3 stale ca not cleared' }}
if ($out3 -match 'len=|fake-new-secret|fake-id-2') {{ throw 'step3 leaked secret or length' }}
Write-Output 'PS1_TEST_PASS'
"""
    proc = subprocess.run([pwsh, "-NoProfile", "-Command", ps_test], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    assert "PS1_TEST_PASS" in proc.stdout
