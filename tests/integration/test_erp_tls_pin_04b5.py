"""04-B-5 阶段 A：pinned_cert 运行时指纹强校验、文件篡改拦截及过期证书分类回归测试。

全程仅使用 127.0.0.1 回环合成 HTTPS 服务与合成凭据，零外网、零真实 ERP。
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import shutil
import ssl
import subprocess
import threading
from pathlib import Path

import pytest

from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthClient,
    ErpAuthConfig,
    ErpAuthConfigError,
    ErpAuthNetworkError,
    _classify_tls_error,
)
from ecommerce_agent_platform.infrastructure.erp.credential_store import (
    ErpCredentialStoreError,
    ErpProfile,
    load_erp_profile,
    save_erp_profile,
)
from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient
from ecommerce_agent_platform.interface.web import bootstrap


def _find_openssl() -> str | None:
    exe = shutil.which("openssl")
    if exe:
        return exe
    cand = Path(os.environ.get("CONDA_PREFIX", "")) / "Library" / "bin" / "openssl.exe"
    if cand.is_file():
        return str(cand)
    alt = Path(r"D:\Anaconda\Anaconda3\envs\ecommerce_agent\Library\bin\openssl.exe")
    return str(alt) if alt.is_file() else None


def _pem_sha256(pem_path: Path) -> str:
    lines: list[str] = []
    inside = False
    for raw in pem_path.read_text(encoding="ascii").splitlines():
        s = raw.strip()
        if s == "-----BEGIN CERTIFICATE-----":
            inside = True
        elif s == "-----END CERTIFICATE-----":
            break
        elif inside:
            lines.append(s)
    der = base64.b64decode("".join(lines))
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


def _gen_cert(openssl: str, out_dir: Path, name: str) -> tuple[Path, Path, str]:
    cnf = out_dir / "req.cnf"
    if not cnf.exists():
        cnf.write_text("[req]\ndistinguished_name = dn\n[dn]\n", encoding="ascii")
    key = out_dir / f"{name}.key"
    cert = out_dir / f"{name}.pem"
    env = dict(os.environ)
    env["OPENSSL_CONF"] = str(cnf)
    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "2",
            "-subj", f"/CN={name}",
            "-addext", "subjectAltName=IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ],
        cwd=out_dir,
        env=env,
        capture_output=True,
        check=True,
    )
    return cert, key, _pem_sha256(cert)


def _fake_enc(b: bytes) -> bytes:
    return b"ENC:" + base64.b64encode(b)


def _fake_dec(b: bytes) -> bytes:
    return base64.b64decode(b[4:])


def _start_loopback_https(cert: Path, key: Path):
    counters = {"auth": 0, "health": 0}

    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, obj: dict) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            counters["auth"] += 1
            self._send_json({"code": 0, "data": {"access_token": "synth-tok", "expires_in": 3600}})

        def do_GET(self):
            counters["health"] += 1
            if self.path.startswith("/lingxing-erp/api/health"):
                self._send_json({"status": "ok"})
            elif self.path.startswith("/lingxing-erp/api/v1/me"):
                self._send_json({"code": 0, "data": {"account": "synth"}})
            else:
                self._send_json({"items": [], "total": 0})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, srv.server_address[1], counters


def test_expired_and_fingerprint_tls_classification() -> None:
    exp = ssl.SSLCertVerificationError(10, "certificate has expired")
    exp.verify_code = 10
    code, msg = _classify_tls_error(exp, scope="ERP 只读请求")
    assert code == "erp_tls_verification_failed"
    assert "过期" in msg

    fp_err = ssl.SSLCertVerificationError("TLS certificate fingerprint mismatch")
    code2, msg2 = _classify_tls_error(fp_err, scope="认证请求")
    assert code2 == "erp_tls_verification_failed"
    assert "指纹" in msg2

    with pytest.raises(ErpAuthConfigError):
        ErpAuthConfig(
            base_url="https://erp.example.invalid/lingxing-erp",
            app_id="a",
            app_secret="b",
            pinned_cert_sha256="not-a-sha256",
        )


def test_pinned_cert_blocks_post_save_swap_and_mismatched_peer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    openssl = _find_openssl()
    if openssl is None:
        pytest.skip("openssl not available")

    cert_a, key_a, fp_a = _gen_cert(openssl, tmp_path, "certA")
    cert_b, key_b, _fp_b = _gen_cert(openssl, tmp_path, "certB")
    dual = tmp_path / "dual.pem"
    dual.write_text(cert_a.read_text(encoding="ascii") + "\n" + cert_b.read_text(encoding="ascii"), encoding="ascii")

    # 1. 保存后磁盘 PEM 文件被替换：to_auth_config 与 bootstrap 立即拦截且不发认证请求
    swap_pem = tmp_path / "swap.pem"
    shutil.copyfile(cert_a, swap_pem)
    prof_file = tmp_path / "swap.dpapi"
    save_erp_profile(
        ErpProfile(
            base_url="https://127.0.0.1:443/lingxing-erp",
            app_id="SYNTH-ID",
            app_secret="SYNTH-SECRET",
            trust_mode="pinned_cert",
            ca_bundle=str(swap_pem),
            confirmed_cert_sha256=fp_a,
        ),
        path=prof_file,
        encrypt_fn=_fake_enc,
    )
    shutil.copyfile(cert_b, swap_pem)
    loaded = load_erp_profile(path=prof_file, decrypt_fn=_fake_dec)
    assert loaded is not None
    with pytest.raises(ErpCredentialStoreError, match="指纹"):
        loaded.to_auth_config()

    monkeypatch.setenv("ERP_CREDENTIAL_PROFILE_PATH", str(prof_file))
    monkeypatch.setenv("ERP_DATA_SQLITE_PATH", str(tmp_path / "swap.sqlite3"))
    monkeypatch.setattr(bootstrap, "load_erp_profile", lambda: loaded)
    try:
        bootstrap.bootstrap_runtime(force=True)
        st = bootstrap.erp_bootstrap_status()
        assert st["configured"] is False
        assert st["reason_code"] == "erp_config_invalid"
        assert "指纹" in st["message"]
        assert "SYNTH-SECRET" not in json.dumps(st, ensure_ascii=False)
    finally:
        if bootstrap._SQLITE is not None:
            bootstrap._SQLITE.close()
        bootstrap.reset_bootstrap()

    # 2. 双证书 bundle 下，服务端出示 cert_b 而 pin 为 cert_a：握手后发送 HTTP 字节前拦截
    srv_b, port_b, counters_b = _start_loopback_https(cert_b, key_b)
    try:
        cfg_bad_peer = ErpAuthConfig(
            base_url=f"https://127.0.0.1:{port_b}/lingxing-erp",
            app_id="SYNTH-ID",
            app_secret="SYNTH-SECRET",
            ca_bundle=str(dual),
            pinned_cert_sha256=fp_a,
        )
        assert "fp_a" not in repr(cfg_bad_peer) and "SYNTH-SECRET" not in repr(cfg_bad_peer)
        c_bad = ErpReadOnlyClient(auth_config=cfg_bad_peer)
        probe = c_bad.run_connection_probe()
        assert probe["status"] == "error"
        assert probe["credentials_sent"] is False
        assert "指纹" in probe["steps"][0]["message"]
        assert counters_b["auth"] == 0 and counters_b["health"] == 0

        # 直连认证客户端也必须在发请求体前拦截
        auth_client = ErpAuthClient(cfg_bad_peer)
        with pytest.raises(ErpAuthNetworkError, match="指纹"):
            auth_client.fetch_access_token()
        assert counters_b["auth"] == 0
    finally:
        srv_b.shutdown()
        srv_b.server_close()

    # 3. 对端证书与 pin 一致时正常完成 health -> auth -> /me
    srv_a, port_a, counters_a = _start_loopback_https(cert_a, key_a)
    try:
        cfg_ok = ErpAuthConfig(
            base_url=f"https://127.0.0.1:{port_a}/lingxing-erp",
            app_id="SYNTH-ID",
            app_secret="SYNTH-SECRET",
            ca_bundle=str(dual),
            pinned_cert_sha256=fp_a,
        )
        c_ok = ErpReadOnlyClient(auth_config=cfg_ok)
        ok_probe = c_ok.run_connection_probe()
        assert ok_probe["status"] == "ok"
        assert [s["step"] for s in ok_probe["steps"]] == ["health", "auth", "me"]
        assert counters_a["auth"] == 1
    finally:
        srv_a.shutdown()
        srv_a.server_close()
