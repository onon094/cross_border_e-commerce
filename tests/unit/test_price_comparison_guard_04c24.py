"""Task 04-C-2-4 专项测试：程序计算价格比较方向、同价/缺价/跨币种守卫、纯文本与结构化全覆盖及离线回放。"""
from __future__ import annotations

import http.client
import json
import threading
from unittest.mock import patch

from ecommerce_agent_platform.context.product_research.evidence_analysis import (
    analyze_online_research,
)
from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web import services as web_services

A = "ASIN:B0FPFZ7XFJ"
B = "ASIN:B00BAGTNAQ"


def _payload(price_a="27.99", cur_a="USD", price_b="24.99", cur_b="USD") -> dict:
    ca = {"asin": A[5:], "title": "Cat Water Fountain"}
    if price_a is not None:
        ca.update({"price": price_a, "currency": cur_a})
    cb = {"asin": B[5:], "title": "Hair Remover"}
    if price_b is not None:
        cb.update({"price": price_b, "currency": cur_b})
    return {
        "meta": {"mode": "online", "completeness": "partial", "source": "online:amazon+google_trends", "updated_at": "2026-12-27T09:15:00+08:00"},
        "data": {
            "keyword": "pet",
            "marketplace": "US",
            "overall_label": "实时（部分源失败）",
            "contains_simulated": False,
            "sources": [
                {"source": "amazon", "mode": "实时", "status": "ok", "cached": False, "collected_at": "2026-12-27T09:15:00+08:00", "error_code": "ok", "http_status": 200},
                {"source": "google_trends", "mode": "失败", "status": "error", "cached": False, "collected_at": "2026-12-27T09:15:01+08:00", "error_code": "http_429_rate_limited", "http_status": 429},
            ],
            "candidates": [ca, cb],
            "trend": {"data": []},
            "details_by_asin": {},
            "recommendation": "待核实",
            "missing": ["趋势数据缺失"],
        },
    }


class _FixedModel:
    model = "deepseek-chat"

    def __init__(self, obj_or_str):
        self._content = obj_or_str if isinstance(obj_or_str, str) else json.dumps(obj_or_str, ensure_ascii=False)

    def complete(self, *args, **kwargs):
        return {"role": "assistant", "content": self._content}


def _struct_cmp(text: str, val_a: str, val_b: str, cur_a: str = "USD", cur_b: str = "USD") -> dict:
    return {
        "summary_points": [{
            "statement": text,
            "evidence_refs": [A, B],
            "claims": [
                {"ref": A, "field": "price", "value": val_a, "unit": cur_a},
                {"ref": B, "field": "price", "value": val_b, "unit": cur_b},
            ],
        }]
    }


def test_comparison_py_four_cases_and_directions():
    p = _payload("27.99", "USD", "24.99", "USD")

    # 1. 中性对比：通过且包含程序计算的“贵 3.00 USD”
    r1 = analyze_online_research(p, "哪个更便宜", client=_FixedModel(_struct_cmp(f"{A} 与 {B} 的价格对比", "27.99", "24.99")))
    assert r1["status"] == "ok" and r1["answer_verified"] is True
    assert "贵 3.00 USD" in r1["answer"]

    # 2. 互换价格：拒绝
    r2 = analyze_online_research(p, "哪个更便宜", client=_FixedModel(_struct_cmp(f"{A} 与 {B} 的价格对比", "24.99", "27.99")))
    assert r2["status"] == "evidence_unverified" and r2["answer_verified"] is False

    # 3. 错误方向：A(27.99) 比 B(24.99) 更便宜 -> 必须拒绝！
    r3 = analyze_online_research(p, "哪个更便宜", client=_FixedModel(_struct_cmp(f"{A} 比 {B} 更便宜", "27.99", "24.99")))
    assert r3["status"] == "evidence_unverified" and r3["answer_verified"] is False
    assert r3["evidence_refs"] == []
    assert f"{A} 比 {B} 更便宜" not in r3["answer"]

    # 4. 正确方向：A 比 B 更贵 / B 比 A 更便宜 -> 通过且程序渲染差价 3.00 USD
    r4 = analyze_online_research(p, "哪个更便宜", client=_FixedModel(_struct_cmp(f"{A} 比 {B} 更贵", "27.99", "24.99")))
    assert r4["status"] == "ok" and r4["answer_verified"] is True
    assert "贵 3.00 USD" in r4["answer"]

    r5 = analyze_online_research(p, "哪个更便宜", client=_FixedModel(_struct_cmp(f"{B} 比 {A} 更便宜", "27.99", "24.99")))
    assert r5["status"] == "ok" and r5["answer_verified"] is True
    assert "便宜 3.00 USD" in r5["answer"]


def test_equal_missing_currency_plain_text_and_ambiguous_comparisons():
    # 同价
    p_eq = _payload("27.99", "USD", "27.99", "USD")
    r_eq_ok = analyze_online_research(p_eq, "比价", client=_FixedModel(_struct_cmp(f"{A} 与 {B} 同价", "27.99", "27.99")))
    assert r_eq_ok["status"] == "ok" and r_eq_ok["answer_verified"] is True
    assert "同价" in r_eq_ok["answer"]
    for wrong in (f"{A} 比 {B} 更贵", f"{A} 比 {B} 更便宜"):
        r_bad = analyze_online_research(p_eq, "比价", client=_FixedModel(_struct_cmp(wrong, "27.99", "27.99")))
        assert r_bad["status"] == "evidence_unverified" and r_bad["answer_verified"] is False

    # 缺价
    p_miss = _payload("27.99", "USD", None, None)
    for txt in (f"{A} 比 {B} 更贵", f"{A} 比 {B} 更便宜", f"{A} 与 {B} 同价"):
        r_m = analyze_online_research(p_miss, "比价", client=_FixedModel({
            "summary_points": [{"statement": txt, "evidence_refs": [A, B], "claims": []}]
        }))
        assert r_m["status"] == "evidence_unverified" and r_m["answer_verified"] is False

    # 不同币种
    p_fx = _payload("27.99", "USD", "24.99", "EUR")
    for txt in (f"{A} 比 {B} 更贵", f"{A} 比 {B} 更便宜", f"{A} 与 {B} 同价"):
        r_fx = analyze_online_research(p_fx, "比价", client=_FixedModel(_struct_cmp(txt, "27.99", "24.99", "USD", "EUR")))
        assert r_fx["status"] == "evidence_unverified" and r_fx["answer_verified"] is False

    # 纯文本正反方向
    p = _payload("27.99", "USD", "24.99", "USD")
    r_pt_bad = analyze_online_research(p, "比价", client=_FixedModel(f"{A} 价格 27.99 USD；{B} 价格 24.99 USD；{A} 比 {B} 更便宜。"))
    assert r_pt_bad["status"] == "evidence_unverified" and r_pt_bad["answer_verified"] is False
    r_pt_ok = analyze_online_research(p, "比价", client=_FixedModel(f"{A} 价格 27.99 USD；{B} 价格 24.99 USD；{A} 比 {B} 更贵。"))
    assert r_pt_ok["status"] == "ok" and r_pt_ok["answer_verified"] is True
    assert "贵 3.00 USD" in r_pt_ok["answer"]

    # 无法可靠解析的比较表述 / 最高级 -> fail-closed，不得盖已核实章
    for vague in (f"{A} 更便宜", f"{A} 与 {B} 对比，前者更便宜", f"{A} 是最便宜的"):
        r_v = analyze_online_research(p, "比价", client=_FixedModel({
            "summary_points": [{"statement": vague, "evidence_refs": [A, B], "claims": [
                {"ref": A, "field": "price", "value": "27.99", "unit": "USD"},
                {"ref": B, "field": "price", "value": "24.99", "unit": "USD"},
            ]}]
        }))
        assert r_v["status"] == "evidence_unverified" and r_v["answer_verified"] is False


def test_offline_query_compare_followup_and_export_consistency():
    with web_services._RESEARCH_LOCK:
        web_services._ONLINE_RESULTS.clear()
    srv = web_server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    calls = []

    def fake_online(body):
        calls.append(body["keyword"])
        return _payload("27.99", "USD", "24.99", "USD")

    try:
        with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", side_effect=fake_online):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/api/product-research/online", json.dumps({"keyword": "pet", "mode": "online", "session_id": "cmp-tab"}), {"Content-Type": "application/json"})
            created = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            rid = created["result_id"]

            # 第 1 轮：错误比价必须被拦截，不得进历史和报告
            r_bad = web_services.product_research_analyze(
                {"result_id": rid, "question": "哪个更便宜？"},
                session_id="cmp-tab",
                llm_client=_FixedModel(_struct_cmp(f"{A} 比 {B} 更便宜", "27.99", "24.99")),
            )
            assert r_bad["status"] == "evidence_unverified" and r_bad["answer_verified"] is False
            assert f"{A} 比 {B} 更便宜" not in json.dumps(r_bad["history"], ensure_ascii=False)

            # 第 2 轮：追问正确比价（复用会话结果，零重采）
            r_ok = web_services.product_research_analyze(
                {"result_id": rid, "question": "重新核对两款商品差价"},
                session_id="cmp-tab",
                llm_client=_FixedModel(_struct_cmp(f"{A} 比 {B} 更贵", "27.99", "24.99")),
            )
            assert r_ok["status"] == "ok" and r_ok["answer_verified"] is True
            assert "贵 3.00 USD" in r_ok["answer"]
            assert calls == ["pet"]  # 全程仅采集 1 次

            # 报告导出与分析历史完全一致
            md = web_services.product_research_markdown("online", result_id=rid, session_id="cmp-tab")
            assert "贵 3.00 USD" in md
            assert f"{A} 比 {B} 更便宜" not in md
            assert "未通过证据校验已丢弃" in md
            assert "2026-12-27T09:15:00+08:00" in md
    finally:
        srv.shutdown()
        srv.server_close()
        with web_services._RESEARCH_LOCK:
            web_services._ONLINE_RESULTS.clear()
