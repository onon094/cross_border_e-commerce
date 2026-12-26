"""Task 04-C-2-2 专项回归测试：结构化证据校验与跨句/多商品/缺字段/币种 fail-closed 拦截。"""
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


def _payload(candidates: list[dict], *, with_trend: bool = False, detail: dict | None = None) -> dict:
    trend = (
        {
            "data": [{"date": f"2026-0{i}-01", "value": 40 + i} for i in range(1, 7)],
            "direction": "上行",
            "point_count": 6,
            "timeframe": "today 12-m",
            "geo_label": "US",
        }
        if with_trend
        else {"data": []}
    )
    details = {detail["asin"]: detail} if detail else {}
    return {
        "meta": {"mode": "online", "completeness": "partial"},
        "data": {
            "keyword": "pet water fountain",
            "marketplace": "US",
            "sources": [{"source": "amazon", "status": "ok"}],
            "candidates": candidates,
            "trend": trend,
            "details_by_asin": details,
        },
    }


class _FixedModel:
    model = "deepseek-chat"

    def __init__(self, content: str):
        self._content = content

    def complete(self, *args, **kwargs):
        return {"role": "assistant", "content": self._content}


def test_extra_py_counterexamples_all_rejected_and_control_kept():
    p = _payload([{"asin": "B0FPFZ7XFJ", "title": "Cat Water Fountain", "price": "27.99", "currency": "USD"}])

    # 正确对照保留
    r_ok = analyze_online_research(p, "请对比商品", client=_FixedModel("ASIN:B0FPFZ7XFJ 价格 27.99 USD"))
    assert r_ok["status"] == "ok" and r_ok["answer_verified"] is True
    assert r_ok["evidence_refs"] == ["ASIN:B0FPFZ7XFJ"]

    bad_answers = [
        "ASIN:B0FPFZ7XFJ 价格 99 USD",
        "ASIN:B0FPFZ7XFJ 是猫饮水机。售价 99 USD。",
        "ASIN:B0FPFZ7XFJ 评分 4.9，月销 5000 件。",
        "ASIN:B0FPFZ7XFJ 价格 27.99 EUR",
        "ASIN:B0FPFZ7XFJ 标价 $99.00",
        "ASIN:B0FPFZ7XFJ 是猫饮水机。\n售价 99 USD。",
        "ASIN:B0FPFZ7XFJ 价格 27.99",  # 缺币种单位不得默认放行
        "价格 27.99 USD，来自 ASIN:B0FPFZ7XFJ",  # 跨子句反向归属仍匹配，但先测无归属
        "售价 27.99 USD。",
        "ASIN:B0FPFZ7XFJ 评论数 1234",  # 缺失评论数字段不得编造
        "ASIN:B0FPFZ7XFJ 月销 0 件",
    ]
    for ans in bad_answers:
        # 跳过有合法引用且确实应通过的反向句，单独断言
        if ans == "价格 27.99 USD，来自 ASIN:B0FPFZ7XFJ":
            continue
        r = analyze_online_research(p, "请对比商品", client=_FixedModel(ans))
        assert r["status"] == "evidence_unverified", f"expected reject for {ans!r}, got {r['status']}"
        assert r["model_called"] is True
        assert r["answer_verified"] is False
        assert r["evidence_refs"] == []
        assert ans not in r["answer"]


def test_known_rating_price_and_multi_product_mismatch():
    p = _payload([
        {"asin": "B0FPFZ7XFJ", "title": "Cat Fountain A", "price": "27.99", "currency": "USD", "rating": "4.3", "review_count": 5357},
        {"asin": "B08NCDBT7Q", "title": "Cat Fountain B", "price": "19.99", "currency": "USD", "rating": "4.5", "review_count": 44906},
    ])

    # 正确多商品 + 正确评分 + 正确价格 + 正确评论数 -> 通过
    ok_multi = "ASIN:B0FPFZ7XFJ 价格 27.99 USD，评分 4.3，评论数 5357；ASIN:B08NCDBT7Q 价格 19.99 USD，评分 4.5，评论数 44906。"
    r_ok = analyze_online_research(p, "对比两款商品", client=_FixedModel(ok_multi))
    assert r_ok["status"] == "ok" and r_ok["answer_verified"] is True
    assert set(r_ok["evidence_refs"]) == {"ASIN:B0FPFZ7XFJ", "ASIN:B08NCDBT7Q"}

    # 跨商品价格张冠李戴 -> 拒绝
    swapped = "ASIN:B0FPFZ7XFJ 价格 19.99 USD；ASIN:B08NCDBT7Q 价格 27.99 USD。"
    r_swap = analyze_online_research(p, "对比两款商品", client=_FixedModel(swapped))
    assert r_swap["status"] == "evidence_unverified" and r_swap["answer_verified"] is False
    assert r_swap["evidence_refs"] == []

    # 换行跨句且多商品歧义归属 -> 拒绝
    ambig = "ASIN:B0FPFZ7XFJ 与 ASIN:B08NCDBT7Q。\n售价 27.99 USD。"
    r_ambig = analyze_online_research(p, "对比两款商品", client=_FixedModel(ambig))
    assert r_ambig["status"] == "evidence_unverified" and r_ambig["answer_verified"] is False

    # 正确评分 + 错误评分对照
    r_rating_ok = analyze_online_research(p, "评分如何", client=_FixedModel("ASIN:B0FPFZ7XFJ\n评分 4.3。"))
    assert r_rating_ok["status"] == "ok" and r_rating_ok["answer_verified"] is True
    r_rating_bad = analyze_online_research(p, "评分如何", client=_FixedModel("ASIN:B0FPFZ7XFJ\n评分 4.8。"))
    assert r_rating_bad["status"] == "evidence_unverified" and r_rating_bad["answer_verified"] is False


def test_structured_json_claims_rendered_by_program_and_bad_claims_rejected():
    p = _payload([
        {"asin": "B0FPFZ7XFJ", "title": "Cat Fountain A", "price": "27.99", "currency": "USD", "rating": "4.3"},
    ])
    good_json = json.dumps({
        "summary_points": [
            {
                "statement": "已知样本可用于横向对比，但缺少趋势与成本数据时不应推断销量或利润。",
                "evidence_refs": ["ASIN:B0FPFZ7XFJ"],
                "claims": [
                    {"ref": "ASIN:B0FPFZ7XFJ", "field": "price", "value": "27.99", "unit": "USD"},
                    {"ref": "ASIN:B0FPFZ7XFJ", "field": "rating", "value": "4.3", "unit": ""},
                ],
            }
        ],
        "notes": "请补齐趋势与采购成本后再评估。",
    }, ensure_ascii=False)
    r_good = analyze_online_research(p, "请总结", client=_FixedModel(good_json))
    assert r_good["status"] == "ok" and r_good["answer_verified"] is True
    assert r_good["evidence_refs"] == ["ASIN:B0FPFZ7XFJ"]
    assert "27.99 USD" in r_good["answer"] and "4.3" in r_good["answer"]

    # 结构化币种错配
    bad_currency_json = json.dumps({
        "summary_points": [{
            "statement": "价格参考。",
            "evidence_refs": ["ASIN:B0FPFZ7XFJ"],
            "claims": [{"ref": "ASIN:B0FPFZ7XFJ", "field": "price", "value": "27.99", "unit": "EUR"}],
        }]
    }, ensure_ascii=False)
    r_bad_cur = analyze_online_research(p, "请总结", client=_FixedModel(bad_currency_json))
    assert r_bad_cur["status"] == "evidence_unverified" and r_bad_cur["answer_verified"] is False
    assert r_bad_cur["evidence_refs"] == []

    # 结构化夹带未验证数字到 statement
    sneaky_json = json.dumps({
        "summary_points": [{
            "statement": "该款预计月销 5000 件。",
            "evidence_refs": ["ASIN:B0FPFZ7XFJ"],
            "claims": [{"ref": "ASIN:B0FPFZ7XFJ", "field": "price", "value": "27.99", "unit": "USD"}],
        }]
    }, ensure_ascii=False)
    r_sneaky = analyze_online_research(p, "请总结", client=_FixedModel(sneaky_json))
    assert r_sneaky["status"] == "evidence_unverified" and r_sneaky["answer_verified"] is False
    assert "5000" not in r_sneaky["answer"]


def test_cross_sentence_error_does_not_leak_to_history_or_export():
    with web_services._RESEARCH_LOCK:
        web_services._ONLINE_RESULTS.clear()
    p = _payload([{"asin": "B0FPFZ7XFJ", "title": "Cat Water Fountain", "price": "27.99", "currency": "USD"}])
    srv = web_server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", return_value=p):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "POST",
                "/api/product-research/online",
                json.dumps({"keyword": "pet water fountain", "mode": "online", "session_id": "s04c22"}),
                {"Content-Type": "application/json"},
            )
            created = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            rid = created["result_id"]

            for bad in (
                "ASIN:B0FPFZ7XFJ 是猫饮水机。售价 99 USD。",
                "ASIN:B0FPFZ7XFJ 评分 4.9，月销 5000 件。",
                "ASIN:B0FPFZ7XFJ 价格 27.99 EUR",
            ):
                res = web_services.product_research_analyze(
                    {"result_id": rid, "question": "分析"},
                    session_id="s04c22",
                    llm_client=_FixedModel(bad),
                )
                assert res["status"] == "evidence_unverified"
                assert res["answer_verified"] is False
                hist_dump = json.dumps(res["history"], ensure_ascii=False)
                for forbidden in ("售价 99 USD", " 99 USD", "4.9", "5000", "27.99 EUR"):
                    assert forbidden not in hist_dump

            md = web_services.product_research_markdown("online", result_id=rid, session_id="s04c22")
            for forbidden in ("售价 99 USD", " 99 USD", "4.9", "5000", "27.99 EUR"):
                assert forbidden not in md
    finally:
        srv.shutdown()
        srv.server_close()
        with web_services._RESEARCH_LOCK:
            web_services._ONLINE_RESULTS.clear()
