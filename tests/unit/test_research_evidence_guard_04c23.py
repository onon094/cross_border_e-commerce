"""Task 04-C-2-3 专项回归测试：结构化回答主体、evidence_refs、claims.ref 与 notes 严格绑定。"""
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
FAKE = "ASIN:B012345678"


def _dual_payload() -> dict:
    return {
        "meta": {"mode": "online", "completeness": "partial"},
        "data": {
            "keyword": "pet",
            "marketplace": "US",
            "sources": [{"source": "amazon", "status": "ok"}],
            "candidates": [
                {"asin": A[5:], "title": "Cat Water Fountain", "price": "27.99", "currency": "USD"},
                {"asin": B[5:], "title": "Hair Remover", "price": "24.99", "currency": "USD"},
            ],
            "trend": {"data": []},
            "details_by_asin": {},
        },
    }


class _FixedModel:
    model = "deepseek-chat"

    def __init__(self, obj_or_str):
        self._content = obj_or_str if isinstance(obj_or_str, str) else json.dumps(obj_or_str, ensure_ascii=False)

    def complete(self, *args, **kwargs):
        return {"role": "assistant", "content": self._content}


def test_structured_py_five_cases():
    p = _dual_payload()

    # 1. 合法单商品绑定
    r1 = analyze_online_research(p, "请对比商品", client=_FixedModel({
        "summary_points": [{"statement": f"{A} 的价格", "evidence_refs": [A], "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}]}]
    }))
    assert r1["status"] == "ok" and r1["answer_verified"] is True
    assert r1["evidence_refs"] == [A]
    assert "Cat Water Fountain" in r1["answer"] and "27.99 USD" in r1["answer"]

    # 2. 错价
    r2 = analyze_online_research(p, "请对比商品", client=_FixedModel({
        "summary_points": [{"statement": f"{A} 的价格", "evidence_refs": [A], "claims": [{"ref": A, "field": "price", "value": "99", "unit": "USD"}]}]
    }))
    assert r2["status"] == "evidence_unverified" and r2["answer_verified"] is False
    assert r2["evidence_refs"] == []

    # 3. statement 写不存在的编号，refs/claim 用真实商品 A
    r3 = analyze_online_research(p, "请对比商品", client=_FixedModel({
        "summary_points": [{"statement": f"{FAKE} 的价格", "evidence_refs": [A], "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}]}]
    }))
    assert r3["status"] == "evidence_unverified" and r3["answer_verified"] is False
    assert r3["evidence_refs"] == []
    assert FAKE not in r3["answer"]

    # 4. statement 和 refs 仅为 A，claim 借用 B 的正确价格
    r4 = analyze_online_research(p, "请对比商品", client=_FixedModel({
        "summary_points": [{"statement": f"{A} 的价格", "evidence_refs": [A], "claims": [{"ref": B, "field": "price", "value": "24.99", "unit": "USD"}]}]
    }))
    assert r4["status"] == "evidence_unverified" and r4["answer_verified"] is False
    assert r4["evidence_refs"] == []

    # 5. notes 夹带不存在的编号
    r5 = analyze_online_research(p, "请对比商品", client=_FixedModel({
        "summary_points": [{"statement": f"{A} 的价格", "evidence_refs": [A], "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}]}],
        "notes": f"另可考虑 {FAKE}",
    }))
    assert r5["status"] == "evidence_unverified" and r5["answer_verified"] is False
    assert r5["evidence_refs"] == []
    assert FAKE not in r5["answer"]


def test_structured_dual_product_valid_and_ref_stuffing_controls():
    p = _dual_payload()

    # 合法双商品对比：statement/refs/claims 均一一对应 A 与 B
    r_ok = analyze_online_research(p, "对比 A 和 B", client=_FixedModel({
        "summary_points": [{
            "statement": f"对比 {A} 与 {B} 的样本价格，属混合类目不可统一定价。",
            "evidence_refs": [A, B],
            "claims": [
                {"ref": A, "field": "price", "value": "27.99", "unit": "USD"},
                {"ref": B, "field": "price", "value": "24.99", "unit": "USD"},
            ],
        }],
        "notes": f"需先收窄类目后再评估 {A} 或 {B}。",
    }))
    assert r_ok["status"] == "ok" and r_ok["answer_verified"] is True
    assert set(r_ok["evidence_refs"]) == {A, B}
    assert "Cat Water Fountain" in r_ok["answer"] and "27.99 USD" in r_ok["answer"]
    assert "Hair Remover" in r_ok["answer"] and "24.99 USD" in r_ok["answer"]

    # 反例：refs 同含 A/B，但 statement 主体仅 A，claim 仅 B（塞入无关引用绕过校验）
    r_stuff1 = analyze_online_research(p, "对比 A 和 B", client=_FixedModel({
        "summary_points": [{
            "statement": f"{A} 的价格",
            "evidence_refs": [A, B],
            "claims": [{"ref": B, "field": "price", "value": "24.99", "unit": "USD"}],
        }]
    }))
    assert r_stuff1["status"] == "evidence_unverified" and r_stuff1["answer_verified"] is False

    # 反例：refs 同含 A/B，statement 主体仅 A，claims 同含 A 和 B（主体错配）
    r_stuff2 = analyze_online_research(p, "对比 A 和 B", client=_FixedModel({
        "summary_points": [{
            "statement": f"{A} 的价格",
            "evidence_refs": [A, B],
            "claims": [
                {"ref": A, "field": "price", "value": "27.99", "unit": "USD"},
                {"ref": B, "field": "price", "value": "24.99", "unit": "USD"},
            ],
        }]
    }))
    assert r_stuff2["status"] == "evidence_unverified" and r_stuff2["answer_verified"] is False

    # 反例：statement 提及 A/B，但 claims 漏掉 B（无法证明双商品显式绑定）
    r_incomplete = analyze_online_research(p, "对比 A 和 B", client=_FixedModel({
        "summary_points": [{
            "statement": f"对比 {A} 与 {B} 的价格",
            "evidence_refs": [A, B],
            "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}],
        }]
    }))
    assert r_incomplete["status"] == "evidence_unverified" and r_incomplete["answer_verified"] is False

    # 反例：notes 引用了本轮 summary_points 未核实的真实商品 B
    r_note_unverified = analyze_online_research(p, "分析 A", client=_FixedModel({
        "summary_points": [{
            "statement": f"{A} 的价格",
            "evidence_refs": [A],
            "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}],
        }],
        "notes": f"另可考虑 {B}",
    }))
    assert r_note_unverified["status"] == "evidence_unverified" and r_note_unverified["answer_verified"] is False

    # 反例：无主体 statement 却在 evidence_refs 塞入无关商品 B
    r_extra_ref = analyze_online_research(p, "分析 A", client=_FixedModel({
        "summary_points": [{
            "statement": "样本价格参考。",
            "evidence_refs": [A, B],
            "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}],
        }]
    }))
    assert r_extra_ref["status"] == "evidence_unverified" and r_extra_ref["answer_verified"] is False


def test_structured_bad_attribution_blocked_from_history_and_export():
    with web_services._RESEARCH_LOCK:
        web_services._ONLINE_RESULTS.clear()
    srv = web_server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", return_value=_dual_payload()):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "POST",
                "/api/product-research/online",
                json.dumps({"keyword": "pet", "mode": "online", "session_id": "s04c23"}),
                {"Content-Type": "application/json"},
            )
            rid = json.loads(conn.getresponse().read().decode("utf-8"))["result_id"]
            conn.close()

            bad_cases = [
                {"summary_points": [{"statement": f"{FAKE} 的价格", "evidence_refs": [A], "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}]}]},
                {"summary_points": [{"statement": f"{A} 的价格", "evidence_refs": [A], "claims": [{"ref": B, "field": "price", "value": "24.99", "unit": "USD"}]}]},
                {"summary_points": [{"statement": f"{A} 的价格", "evidence_refs": [A], "claims": [{"ref": A, "field": "price", "value": "27.99", "unit": "USD"}]}], "notes": f"另可考虑 {FAKE}"},
            ]
            for obj in bad_cases:
                res = web_services.product_research_analyze(
                    {"result_id": rid, "question": "分析"},
                    session_id="s04c23",
                    llm_client=_FixedModel(obj),
                )
                assert res["status"] == "evidence_unverified"
                assert res["answer_verified"] is False
                assert FAKE not in json.dumps(res["history"], ensure_ascii=False)
                assert "另可考虑" not in json.dumps(res["history"], ensure_ascii=False)

            md = web_services.product_research_markdown("online", result_id=rid, session_id="s04c23")
            assert FAKE not in md
            assert "另可考虑" not in md
    finally:
        srv.shutdown()
        srv.server_close()
        with web_services._RESEARCH_LOCK:
            web_services._ONLINE_RESULTS.clear()
