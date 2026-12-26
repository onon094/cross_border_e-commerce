"""Task 04-C-1 专项集成测试：在线导出结果隔离/限时/会话校验 + 空关键词阻断。"""
from __future__ import annotations

import http.client
import json
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web import services as web_services


def _fake_online_payload(keyword: str, collected_at: str, asin: str) -> dict:
    return {
        "status": "error",
        "data": {
            "keyword": keyword,
            "marketplace": "US",
            "overall_label": "实时（部分源失败）",
            "contains_simulated": False,
            "sources": [
                {
                    "source": "amazon",
                    "mode": "实时",
                    "status": "ok",
                    "collected_at": collected_at,
                    "failure_reason": None,
                    "simulated": False,
                    "error_code": "ok",
                    "http_status": 200,
                    "retry_after_seconds": None,
                    "cached": False,
                    "elapsed_ms": 120,
                    "dependency_missing": None,
                },
                {
                    "source": "google_trends",
                    "mode": "失败",
                    "status": "error",
                    "collected_at": collected_at,
                    "failure_reason": "Google Trends HTTP 429（限流），已停止该源",
                    "simulated": False,
                    "error_code": "http_429_rate_limited",
                    "http_status": 429,
                    "retry_after_seconds": 60,
                    "cached": False,
                    "elapsed_ms": 80,
                    "dependency_missing": "pytrends",
                },
            ],
            "candidates": [
                {
                    "rank": 1,
                    "asin": asin,
                    "title": f"Real Item for {keyword}",
                    "brand": None,
                    "price": "27.99",
                    "currency": "USD",
                    "rating": "4.3",
                    "review_count": 100,
                    "collected_at": collected_at,
                }
            ],
            "trend": {"data": []},
            "steps": [
                {"index": 1, "name": "市场概览", "status": "ok", "summary": f"{keyword} 样本 1"},
                {"index": 2, "name": "趋势分析", "status": "pending_verification", "summary": "趋势缺失"},
            ],
            "profit": {"status": "pending_verification"},
            "score": {"status": "pending_verification", "total": None, "grade": None},
            "recommendation": "待核实",
            "missing": ["第2步趋势分析：趋势数据缺失"],
        },
        "meta": {
            "mode": "online",
            "source": "online:amazon+google_trends",
            "updated_at": collected_at,
            "completeness": "partial",
            "warnings": ["评论正文数据缺失", "Google Trends HTTP 429（限流），已停止该源"],
            "cache_hit": False,
            "partial_success": True,
        },
    }


@pytest.fixture
def temp_server():
    with web_services._RESEARCH_LOCK:
        web_services._ONLINE_RESULTS.clear()
    srv = web_server.make_server("127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        with web_services._RESEARCH_LOCK:
            web_services._ONLINE_RESULTS.clear()


def _http_call(port: int, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    conn.close()
    return resp.status, raw


def test_online_export_interleaved_tabs_repeat_session_isolation_and_missing(temp_server, monkeypatch):
    port = temp_server.server_address[1]
    calls = []

    def fake_handler(body):
        kw = body["keyword"]
        calls.append(kw)
        if kw == "pet water fountain":
            return _fake_online_payload(kw, "2026-12-26T22:01:35+08:00", "B0FOUNTAIN1")
        return _fake_online_payload(kw, "2026-12-26T22:05:10+08:00", "B0OTHER0001")

    with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", side_effect=fake_handler):
        s_a, raw_a = _http_call(
            port, "POST", "/api/product-research/online",
            {"keyword": "pet water fountain", "marketplace": "US", "mode": "online", "session_id": "tab-A"},
        )
        s_b, raw_b = _http_call(
            port, "POST", "/api/product-research/online",
            {"keyword": "other sample", "marketplace": "US", "mode": "online", "session_id": "tab-B"},
        )
        assert s_a == 200 and s_b == 200
        a_json = json.loads(raw_a)
        b_json = json.loads(raw_b)
        assert a_json["result_id"] and b_json["result_id"]
        assert a_json["result_id"] != b_json["result_id"]
        assert a_json["export_url"] != b_json["export_url"]
        assert calls == ["pet water fountain", "other sample"]

        # A 在 B 查询之后再用原导出 URL 导出：必须得到 A 的报告且不触发重新采集
        exp_a1_st, md_a1 = _http_call(port, "GET", f"{a_json['export_url']}&session_id=tab-A")
        exp_a2_st, md_a2 = _http_call(port, "GET", f"{a_json['export_url']}&session_id=tab-A")
        exp_b_st, md_b = _http_call(port, "GET", f"{b_json['export_url']}&session_id=tab-B")
        assert exp_a1_st == 200 and exp_a2_st == 200 and exp_b_st == 200
        assert md_a1 == md_a2
        assert "pet water fountain" in md_a1 and "other sample" not in md_a1
        assert "B0FOUNTAIN1" in md_a1 and "2026-12-26T22:01:35+08:00" in md_a1
        assert "http_429_rate_limited" in md_a1 and "Retry-After=60s" in md_a1
        assert "第2步趋势分析：趋势数据缺失" in md_a1 and "结论：待核实" in md_a1
        assert "other sample" in md_b and "pet water fountain" not in md_b
        assert "B0OTHER0001" in md_b and "2026-12-26T22:05:10+08:00" in md_b

        # 跨会话、无 session_id、无 result_id、未知 result_id 均必须拒绝且不重新采集
        st_wrong_sid, _ = _http_call(port, "GET", f"{a_json['export_url']}&session_id=tab-B")
        st_missing_sid, _ = _http_call(port, "GET", a_json["export_url"])
        st_missing_rid, _ = _http_call(port, "GET", "/api/product-research/export-markdown?dataset=online")
        st_unknown_rid, _ = _http_call(port, "GET", "/api/product-research/export-markdown?dataset=online&result_id=nope&session_id=tab-A")
        assert st_wrong_sid == 404
        assert st_missing_sid == 404
        assert st_missing_rid == 400
        assert st_unknown_rid == 404

        # 过期 result_id 必须拒绝
        monkeypatch.setattr(web_services, "_ONLINE_RESULT_TTL_S", 0.01)
        s_exp, raw_exp = _http_call(
            port, "POST", "/api/product-research/online",
            {"keyword": "expiring kw", "marketplace": "US", "mode": "online", "session_id": "tab-C"},
        )
        assert s_exp == 200
        time.sleep(0.03)
        st_exp, _ = _http_call(port, "GET", f"{json.loads(raw_exp)['export_url']}&session_id=tab-C")
        assert st_exp == 404

        # 导出与异常路径均不得触发任何额外采集
        assert calls == ["pet water fountain", "other sample", "expiring kw"]


def test_online_empty_and_whitespace_keyword_rejected_while_mock_intact(temp_server):
    port = temp_server.server_address[1]
    calls = []

    def fake_handler(body):
        calls.append(body["keyword"])
        return _fake_online_payload(body["keyword"], "2026-12-26T22:10:00+08:00", "B0NORM0001")

    with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", side_effect=fake_handler):
        for bad in ("", "   ", "\t\n", None):
            st, raw = _http_call(
                port, "POST", "/api/product-research/online",
                {"keyword": bad, "marketplace": "US", "mode": "online", "session_id": "tab-A"},
            )
            assert st == 400
            err = json.loads(raw)
            assert err["error"] == "missing_keyword"
            assert "未代填" in err["message"]
        assert calls == []

        # 正常关键词仍正常工作
        st_ok, raw_ok = _http_call(
            port, "POST", "/api/product-research/online",
            {"keyword": "  stainless dog bowl  ", "marketplace": "US", "mode": "online", "session_id": "tab-A"},
        )
        assert st_ok == 200
        assert json.loads(raw_ok)["keyword"] == "stainless dog bowl"
        assert calls == ["stainless dog bowl"]

    # 模拟模式不回归（无关键词仍可走演示样例）
    st_mock, raw_mock = _http_call(port, "POST", "/api/product-research", {"mode": "mock", "dataset": "normal"})
    assert st_mock == 200
    assert json.loads(raw_mock)["is_mock"] is True
    assert json.loads(raw_mock)["profit_view"]["max_purchase_price"] == "9.00"


def test_index_html_online_keyword_and_js_syntax():
    html_path = (
        Path(__file__).resolve().parents[2]
        / "src/ecommerce_agent_platform/interface/web/static/index.html"
    )
    html = html_path.read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I)
    assert len(scripts) == 1
    js = scripts[0]

    # 1. 全量 JS 语法检查
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(js)
        tmp_full = Path(tf.name)
    try:
        res = subprocess.run(["node", "--check", str(tmp_full)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
    finally:
        tmp_full.unlink(missing_ok=True)

    # 2. 抽取 researchBody / loadResearch 做行为验证
    m_rb = re.search(r"function researchBody\(\)\{.*?\n\}", js, re.S)
    m_lr = re.search(r"async function loadResearch\(\)\{.*?\n\}", js, re.S)
    assert m_rb and m_lr
    harness = f"""
const RESEARCH_SESSION_ID = "tab-test-1";
const ONLINE_KEYWORD_EXAMPLE = "pet water fountain";
const S = {{ dataMode: "online", ds: "normal", site: "US 美国站", rKeyword: "", rSale: "30.00", rFees: "15.00", rTarget: "6.00", rQuote: "8.00" }};
const LIVE = {{ research: {{ normal: null, missing: null }}, researchErr: null, rOnlineValidationErr: null }};
const sent = [];
async function apiPost(url, body) {{ sent.push({{url, body}}); return {{ status: "ok", keyword: body.keyword }}; }}
{m_rb.group(0)}
{m_lr.group(0)}
(async () => {{
  await loadResearch();
  const rEmpty = {{ sent: sent.length, err: LIVE.rOnlineValidationErr, kw: researchBody().keyword }};
  S.rKeyword = "   ";
  await loadResearch();
  const rSpace = {{ sent: sent.length, err: LIVE.rOnlineValidationErr, kw: researchBody().keyword }};
  S.rKeyword = "  dog bed  ";
  await loadResearch();
  const rNormal = {{ sent: sent.length, err: LIVE.rOnlineValidationErr, body: sent[0].body }};
  S.dataMode = "mock";
  S.rKeyword = "";
  const rMock = researchBody();
  console.log(JSON.stringify({{ rEmpty, rSpace, rNormal, rMock }}));
}})();
"""
    proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["rEmpty"]["sent"] == 0 and out["rEmpty"]["kw"] == "" and out["rEmpty"]["err"]
    assert out["rSpace"]["sent"] == 0 and out["rSpace"]["kw"] == "" and out["rSpace"]["err"]
    assert out["rNormal"]["sent"] == 1 and out["rNormal"]["err"] is None
    assert out["rNormal"]["body"]["keyword"] == "dog bed"
    assert out["rNormal"]["body"]["session_id"] == "tab-test-1"
    assert out["rMock"]["keyword"] == "pet water fountain"
    assert "cur.export_url" in js and "RESEARCH_SESSION_ID" in js
