"""Task 04-C-2-1 专项回归测试：AI 真实证据校验与分句级评论语义分析。"""
from __future__ import annotations

import http.client
import json
import threading
from unittest.mock import patch

from ecommerce_agent_platform.context.product_research.evidence_analysis import (
    analyze_online_research,
)
from ecommerce_agent_platform.context.product_research.product_detail import (
    _summarize_reviews,
)
from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web import services as web_services


def _base_payload(*, with_trend: bool = False, detail_status: str | None = None) -> dict:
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
    details = {}
    if detail_status == "ok":
        details["B0FPFZ7XFJ"] = {
            "asin": "B0FPFZ7XFJ",
            "status": "ok",
            "price": "27.99",
            "currency": "USD",
            "brand": "Veken",
            "review_summary": {"review_sample_count": 0},
        }
    elif detail_status == "error":
        details["B0FPFZ7XFJ"] = {
            "asin": "B0FPFZ7XFJ",
            "status": "error",
            "error_code": "http_503_service_unavailable",
        }
    return {
        "meta": {"mode": "online", "completeness": "partial"},
        "data": {
            "keyword": "pet",
            "marketplace": "US",
            "sources": [{"source": "amazon", "status": "ok"}],
            "candidates": [
                {
                    "asin": "B0FPFZ7XFJ",
                    "title": "Cat Water Fountain",
                    "price": "27.99",
                    "currency": "USD",
                }
            ],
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


def test_probe_ai_evidence_verification_cases():
    payload = _base_payload()

    # 1. 合法引用与正确价格对照
    r_ok = analyze_online_research(payload, "请对比商品", client=_FixedModel("ASIN:B0FPFZ7XFJ 价格 27.99 USD"))
    assert r_ok["status"] == "ok"
    assert r_ok["model_called"] is True
    assert r_ok["answer_verified"] is True
    assert r_ok["evidence_refs"] == ["ASIN:B0FPFZ7XFJ"]

    # 2. 不存在的 ASIN
    r_fake = analyze_online_research(payload, "请对比商品", client=_FixedModel("ASIN:B012345678 价格 39 USD"))
    assert r_fake["status"] == "evidence_unverified"
    assert r_fake["model_called"] is True
    assert r_fake["answer_verified"] is False
    assert r_fake["evidence_refs"] == []
    assert "B012345678" not in r_fake["answer"]
    assert "价格 39" not in r_fake["answer"]
    assert any("B012345678" in e for e in r_fake["verification_errors"])
    assert "未通过真实证据校验" in r_fake["answer"]

    # 3. 无有效时间序列的趋势声明
    r_trend = analyze_online_research(payload, "请对比商品", client=_FixedModel("TREND:google_trends 热度增长 90%"))
    assert r_trend["status"] == "evidence_unverified"
    assert r_trend["evidence_refs"] == []
    assert "增长 90%" not in r_trend["answer"]

    # 4. 无引用 + 统一定价 + 无利润依据的利润率声明（不得误挂真实 ASIN）
    r_pricing = analyze_online_research(payload, "请对比商品", client=_FixedModel("建议统一定价 99 美元，利润率 80%"))
    assert r_pricing["status"] == "evidence_unverified"
    assert r_pricing["evidence_refs"] == []
    assert "利润率 80%" not in r_pricing["answer"]
    assert "定价 99" not in r_pricing["answer"]

    # 5. 真实 ASIN 搭配错误价格
    r_bad_price = analyze_online_research(payload, "请对比商品", client=_FixedModel("ASIN:B0FPFZ7XFJ 价格 39.99 USD"))
    assert r_bad_price["status"] == "evidence_unverified"
    assert r_bad_price["evidence_refs"] == []
    assert "39.99" not in r_bad_price["answer"]


def test_detail_and_trend_validity_gates():
    # 失败详情不可引用
    r_err_det = analyze_online_research(
        _base_payload(detail_status="error"),
        "查看详情",
        client=_FixedModel("依据 DETAIL:B0FPFZ7XFJ 品牌为 Veken"),
    )
    assert r_err_det["status"] == "evidence_unverified"
    assert r_err_det["evidence_refs"] == []

    # 成功且匹配详情可引用
    r_ok_det = analyze_online_research(
        _base_payload(detail_status="ok"),
        "查看详情",
        client=_FixedModel("依据 DETAIL:B0FPFZ7XFJ 价格 27.99 USD"),
    )
    assert r_ok_det["status"] == "ok"
    assert r_ok_det["evidence_refs"] == ["DETAIL:B0FPFZ7XFJ"]

    # 有真实有效时间序列时允许引用 TREND:google_trends
    r_ok_trend = analyze_online_research(
        _base_payload(with_trend=True),
        "查看趋势",
        client=_FixedModel("TREND:google_trends 显示 6 个时间点趋势上行"),
    )
    assert r_ok_trend["status"] == "ok"
    assert r_ok_trend["evidence_refs"] == ["TREND:google_trends"]


def test_unverified_model_answer_not_propagated_to_history_or_export():
    with web_services._RESEARCH_LOCK:
        web_services._ONLINE_RESULTS.clear()
    srv = web_server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with patch(
            "ecommerce_agent_platform.interface.web.research_online.handle_online_research",
            return_value=_base_payload(),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "POST",
                "/api/product-research/online",
                json.dumps({"keyword": "pet", "mode": "online", "session_id": "s1"}),
                {"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            created = json.loads(resp.read().decode("utf-8"))
            conn.close()
            rid = created["result_id"]
            export_url = created["export_url"]

            res_an = web_services.product_research_analyze(
                {"result_id": rid, "question": "给我统一定价"},
                session_id="s1",
                llm_client=_FixedModel("建议统一定价 99 美元，利润率 80%"),
            )
            assert res_an["status"] == "evidence_unverified"
            assert res_an["model_called"] is True
            assert res_an["answer_verified"] is False
            assert "利润率 80%" not in json.dumps(res_an["history"], ensure_ascii=False)

            md = web_services.product_research_markdown("online", result_id=rid, session_id="s1")
            assert "利润率 80%" not in md
            assert "定价 99" not in md
            assert "未通过证据校验已丢弃" in md
    finally:
        srv.shutdown()
        srv.server_close()
        with web_services._RESEARCH_LOCK:
            web_services._ONLINE_RESULTS.clear()


def test_review_semantics_negation_mixed_neutral_defect_and_empty():
    # 1. Codex 反例：两星评价夸静音/易清洗/不漏水，仅配送晚
    codex_case = _summarize_reviews([
        {"rating": "2.0", "body": "The pump is quiet, easy to clean and does not leak. Delivery was late."}
    ])
    pains = codex_case["pain_points"]
    praises = codex_case["praise_points"]
    assert any("配送/物流延迟" in p for p in pains)
    assert not any("漏水" in p for p in pains)
    assert not any("水泵故障" in p for p in pains)
    assert not any("清洗不便" in p for p in pains)
    assert any("静音" in p for p in praises)
    assert any("易清洗" in p for p in praises)
    assert any("无漏水" in p for p in praises)

    # 2. 混合评价
    mixed = _summarize_reviews([
        {"rating": "3.0", "body": "It is quiet, but the pump leaked on the floor."}
    ])
    assert any("漏水" in p for p in mixed["pain_points"])
    assert any("静音" in p for p in mixed["praise_points"])

    # 3. 否定夸赞（not quiet / not easy to clean）
    neg_praise = _summarize_reviews([
        {"rating": "2.0", "body": "It is not quiet and not easy to clean."}
    ])
    assert any("噪音" in p for p in neg_praise["pain_points"])
    assert any("清洗不便" in p for p in neg_praise["pain_points"])
    assert neg_praise["praise_points"] == []

    # 4. 中性名词不得误判为故障或赞扬
    neutral = _summarize_reviews([
        {"rating": "2.0", "body": "The pump arrived in a box with a round filter."}
    ])
    assert neutral["pain_points"] == []
    assert neutral["praise_points"] == []
    assert any("水泵" in t for t in neutral["neutral_topics"])
    assert any("滤芯" in t for t in neutral["neutral_topics"])

    # 5. 高星评价中的明确故障也应被识别
    defect_high_star = _summarize_reviews([
        {"rating": "5.0", "body": "The pump stopped working after two days and leaked everywhere."}
    ])
    assert any("水泵故障" in p for p in defect_high_star["pain_points"])
    assert any("漏水" in p for p in defect_high_star["pain_points"])

    # 6. 零评论
    empty = _summarize_reviews([])
    assert empty["reviews_available"] is False
    assert empty["review_sample_count"] == 0
    assert empty["pain_points"] == []
    assert empty["praise_points"] == []
    assert empty["neutral_topics"] == []
