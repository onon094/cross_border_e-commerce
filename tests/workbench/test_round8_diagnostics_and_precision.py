"""第八轮专项回归测试：金额精度（ROUND_FLOOR 50.17 vs 50.18）、双负号修复、
DeepSeek 分阶段诊断/代理/故障注入（纯本地模拟，零真实模型推理）及 ACC-008/009 AppTest 证据。
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import threading
import time
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

REPO_ROOT = Path(__file__).resolve().parents[2]
WB_ROOT = REPO_ROOT / "streamlit_workbench"
WB_APP = WB_ROOT / "app.py"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(WB_ROOT) not in sys.path:
    sys.path.insert(0, str(WB_ROOT))

import agent_runtime as ar
import ai_gateway as ag
from ecommerce_agent_platform.infrastructure.llm.deepseek_client import (
    DeepSeekClient,
    DeepSeekConnectionRefusedError,
    DeepSeekHTTPError,
    DeepSeekInvalidJSONError,
    DeepSeekProxyAuthError,
    DeepSeekTimeoutError,
    _base_diagnostics,
    _instrumented_https_request,
    resolve_effective_proxy,
)
from workbench_core import build_research_markdown_report, compute_research_profit


# ── 一、金额精度与 50.175 → ROUND_FLOOR 50.17 vs ROUND_HALF_UP 50.18 ──
def test_r8_money_precision_50_175_rounding_and_double_negative_fix() -> None:
    exact_prod = Decimal("7.50") * Decimal("6.69")
    assert exact_prod == Decimal("50.175")
    assert exact_prod.quantize(Decimal("0.01"), rounding=ROUND_FLOOR) == Decimal("50.17")
    assert exact_prod.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal("50.18")

    # 50.17 CNY 严守 >= 25%；50.18 CNY 略微跌破 25%
    pr_pass = compute_research_profit(
        sale_price="30.00", purchase_cost=Decimal("50.17") / Decimal("6.69"), target_margin_pct="25"
    )
    pr_fail = compute_research_profit(
        sale_price="30.00", purchase_cost=Decimal("50.18") / Decimal("6.69"), target_margin_pct="25"
    )
    assert pr_pass["passes_target"] is True
    assert pr_fail["passes_target"] is False

    pr_loss = compute_research_profit(
        sale_price="30.00", purchase_cost="20.00",
        tier="大号标准件 (1~3 lb)", storage_fee="0.50", freight_fee="3.50",
        duty_fee="1.00", other_fee="0.00", currency="USD", target_margin_pct="25",
    )
    assert pr_loss["net"] == -5.0
    assert pr_loss["margin"] == -16.67
    assert pr_loss["max_purchase_price"] == 7.5
    assert pr_loss["max_purchase_cny"] == 50.17
    assert pr_loss["max_purchase_cny_exact"] == "50.175"
    assert pr_loss["max_purchase_cny_rounding"] == "ROUND_FLOOR"
    assert pr_loss["max_purchase_cny_half_up"] == 50.18

    # 自然语言入口 + 报告导出一致，且彻底消除「亏损 $-5.00」重复负号
    st: dict = {}
    ar.ensure_conversation_ctx(st, "research")["active_object"] = "测试产品A"
    msg = ar.run_agent_turn(
        st, "research",
        "测试产品A，售价30美元，采购成本20美元，其他费用15美元，目标利润率25%",
        live_enabled=False,
    )
    assert "50.175" in msg["text"]
    assert "ROUND_FLOOR" in msg["text"] or "向下取整" in msg["text"]
    assert "50.17" in msg["text"]
    assert "亏损 $-" not in msg["text"]

    ar.generate_report_from_choice(st, "latest", "research")
    rep_md = ar.ensure_conversation_ctx(st, "research")["last_report_md"]
    assert "亏损 $-" not in rep_md
    assert "亏损 $5.00" in rep_md
    assert "50.175" in rep_md and "ROUND_FLOOR" in rep_md and "¥50.17 CNY" in rep_md
    assert "¥50.18" in rep_md  # 对照说明为何四舍五入会突破目标线

    # 无 float 污染：直接调用 build_research_markdown_report 也保持一致
    direct_md = build_research_markdown_report(
        {"query": "测试产品A", "mp": "US", "mode": "mock", "profit_result": pr_loss, "stopped": True, "statuses": {"profit": "stop"}}
    )
    assert "50.175" in direct_md and "ROUND_FLOOR" in direct_md and "亏损 $-" not in direct_md


# ── 二、代理环境变量解析与 DEEPSEEK_DIRECT_NO_PROXY 真实生效核验 ──
def test_r8_proxy_resolution_and_direct_no_proxy_flag() -> None:
    with patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7897"}):
        with patch("urllib.request.proxy_bypass", return_value=False):
            assert resolve_effective_proxy("api.deepseek.com", direct_no_proxy=False) == "http://127.0.0.1:7897"
            assert resolve_effective_proxy("api.deepseek.com", direct_no_proxy=True) is None
        with patch("urllib.request.proxy_bypass", return_value=True):
            assert resolve_effective_proxy("api.deepseek.com", direct_no_proxy=False) is None

    with patch.dict(os.environ, {"DEEPSEEK_DIRECT_NO_PROXY": "1"}, clear=False):
        c = DeepSeekClient(api_key="dummy-key")
        assert c._direct_no_proxy is True
    with patch.dict(os.environ, {"DEEPSEEK_DIRECT_NO_PROXY": "0"}, clear=False):
        c2 = DeepSeekClient(api_key="dummy-key")
        assert c2._direct_no_proxy is False


# ── 三、本地模拟代理与故障注入：验证 failed_stage、零隐式重试、脱敏诊断字段 ──
def test_r8_local_mock_proxy_407_and_stage_diagnostics_zero_secrets() -> None:
    # 1. 本地模拟 HTTP 代理返回 407 Proxy Authentication Required
    class _Proxy407(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            self.send_response(407, "Proxy Authentication Required")
            self.end_headers()

        def log_message(self, _fmt, *_args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _Proxy407)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        diag = _base_diagnostics(
            model="deepseek-chat", method="POST", via_proxy=False, proxy_endpoint=None,
            stream=False, max_tokens=256, request_bytes=42,
        )
        with patch("urllib.request.getproxies", return_value={"https": f"http://user:supersecret@127.0.0.1:{port}"}):
            with patch("urllib.request.proxy_bypass", return_value=False):
                with pytest.raises(DeepSeekProxyAuthError):
                    _instrumented_https_request(
                        "https://api.deepseek.com/chat/completions",
                        method="POST",
                        headers={"Authorization": "Bearer sk-fake-must-not-leak-123456"},
                        body=b"{}",
                        timeout=3.0,
                        direct_no_proxy=False,
                        diag=diag,
                    )
        assert diag["via_proxy"] is True
        assert diag["proxy_endpoint"] == f"127.0.0.1:{port}"  # 不得泄露代理账号密码！
        assert diag["failed_stage"] == "proxy_connect"
        assert diag["error_code"] == "proxy_auth_error"
        assert diag["degraded"] is True
        assert isinstance(diag["dns_ms"], int)
        assert isinstance(diag["tcp_ms"], int)
        assert isinstance(diag["proxy_connect_ms"], int)
        dumped = json.dumps(diag, ensure_ascii=False)
        assert "supersecret" not in dumped
        assert "sk-fake-must-not-leak" not in dumped
    finally:
        srv.shutdown()
        srv.server_close()

    # 2. 本地模拟 TCP 连接拒绝（立即失败，零隐式重试）
    dead_sock = socket.socket()
    dead_sock.bind(("127.0.0.1", 0))
    dead_port = dead_sock.getsockname()[1]
    dead_sock.close()
    diag_tcp = _base_diagnostics(
        model="deepseek-chat", method="POST", via_proxy=False, proxy_endpoint=None,
        stream=False, max_tokens=128, request_bytes=10,
    )
    with patch("urllib.request.getproxies", return_value={}):
        with pytest.raises(DeepSeekConnectionRefusedError):
            _instrumented_https_request(
                f"https://127.0.0.1:{dead_port}/chat/completions",
                method="POST", headers={}, body=b"{}", timeout=5.0,
                direct_no_proxy=True, diag=diag_tcp,
            )
    assert diag_tcp["failed_stage"] == "tcp"
    assert diag_tcp["error_code"] == "connection_refused"
    assert diag_tcp["actual_calls"] == 1

    # 3. 完整诊断字典必需字段核查（opener 路径下无法获取的分阶段耗时必须标「未知」）
    seen_payloads: list[dict] = []
    class _FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_a): return None
        def read(self):
            return json.dumps({
                "id": "cmp-r8", "model": "deepseek-chat",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"conclusion":"ok","key_findings":[],"evidence_ids":["E1"],"risks":[],"actions":[],"missing_data":[]}'}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            }).encode("utf-8")

    def _op(req, timeout=0):
        seen_payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    cli = DeepSeekClient(api_key="dummy-key", opener=_op)
    gw = ag.run_agent_ai_analysis(
        "research", {"demo": "ok"}, allowed_evidence_ids=["E1"],
        invoke_live=True, deepseek_client=cli, max_tokens=256,
    )
    assert seen_payloads[0]["max_tokens"] == 256
    assert seen_payloads[0]["stream"] is False
    cd = gw["call_diagnostics"]
    for k in (
        "started_at", "model", "method", "via_proxy", "dns_ms", "tcp_ms",
        "tls_ms", "request_send_ms", "ttfb_ms", "response_read_ms",
        "http_status", "total_ms", "usage", "degraded", "retried", "actual_calls", "failed_stage",
    ):
        assert k in cd, f"missing diagnostic field: {k}"
    assert cd["dns_ms"] == "未知"  # opener 模式下不可测，严禁推测！
    assert cd["http_status"] == 200
    assert cd["usage"]["total_tokens"] == 20
    assert cd["degraded"] is False


# ── 四、ACC-008（单查利润）与 ACC-009（通用问答）真实 AppTest 补证 ──
def test_r8_apptest_acc008_single_profit_and_acc009_qna() -> None:
    at = AppTest.from_file(str(WB_APP), default_timeout=25).run()
    assert not at.exception
    [b for b in at.sidebar.button if "选品调研" in (b.label or "")][0].click().run()
    assert not at.exception

    # ACC-008: 点击「单查利润：$29.99」快捷按钮
    sp_btns = [b for b in at.button if "单查利润" in (b.label or "")]
    assert sp_btns, "Expected 单查利润 button"
    sp_btns[0].click().run()
    assert not at.exception
    all_md = "\n".join(m.value for m in at.markdown)
    assert "29.99" in all_md or "利润" in all_md
    assert "亏损 $-" not in all_md

    # ACC-009: 点击「问答：FBA 是什么」快捷按钮
    qa_btns = [b for b in at.button if "FBA 是什么" in (b.label or "")]
    assert qa_btns, "Expected 问答：FBA 是什么 button"
    qa_btns[0].click().run()
    assert not at.exception
    all_md2 = "\n".join(m.value for m in at.markdown)
    assert "Fulfillment by Amazon" in all_md2
    # 未启用真实模型 → 必须保持 0 次真实调用
    assert at.session_state.get("wb_model_budget", {}).get("live_calls", 0) == 0
