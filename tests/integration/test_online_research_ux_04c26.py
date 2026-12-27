"""Task 04-C-2-6 专项测试：答案优先输出、非纯比价定性分析契约、错价/错号/跨商品/跨币种/利润拦截及全状态回放。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from ecommerce_agent_platform.context.product_research.evidence_analysis import (
    analyze_online_research,
    build_direct_program_reply,
    is_pure_factual_research_query,
)
from ecommerce_agent_platform.interface.web import services as web_services


def _two_item_payload(p1="27.99", c1="USD", p2="19.99", c2="USD", *, mode="缓存") -> dict:
    ts = "2026-12-27T10:12:12+08:00"
    item1 = {"rank": 1, "asin": "B0FPFZ7XFJ", "title": "Veken Stainless Steel Cat Water Fountain", "collected_at": ts}
    if p1 is not None:
        item1.update({"price": p1, "currency": c1})
    item2 = {"rank": 2, "asin": "B08NCDBT7Q", "title": "Veken Cat Water Fountain Classic", "collected_at": ts}
    if p2 is not None:
        item2.update({"price": p2, "currency": c2})
    return {
        "status": "error",
        "data": {
            "keyword": "pet water fountain",
            "marketplace": "US",
            "overall_label": f"{mode}（部分源失败）",
            "contains_simulated": False,
            "sources": [
                {"source": "amazon", "mode": mode, "status": "ok", "collected_at": ts, "error_code": "ok", "http_status": 200, "cached": mode == "缓存"},
                {"source": "google_trends", "mode": "失败", "status": "error", "collected_at": "2026-12-27T10:12:13+08:00", "error_code": "http_429_rate_limited", "http_status": 429, "cached": False},
            ],
            "candidates": [item1, item2],
            "trend": {"data": []},
            "recommendation": "待核实",
            "missing": ["趋势数据缺失"],
        },
        "meta": {"mode": "online", "source": "online:amazon+google_trends", "updated_at": ts, "completeness": "partial", "reused_session_result": True},
    }


class _FixedLLM:
    model = "deepseek-chat"

    def __init__(self, obj_or_str):
        self._content = obj_or_str if isinstance(obj_or_str, str) else json.dumps(obj_or_str, ensure_ascii=False)

    def complete(self, *args, **kwargs):
        return {"role": "assistant", "content": self._content}


def test_direct_program_reply_answer_first_for_normal_swapped_equal_missing_and_fx():
    q = "只比较美国站 pet water fountain 搜索前两款，哪款更便宜，差多少美元？"
    assert is_pure_factual_research_query(q) is True
    assert is_pure_factual_research_query("分析前两款的优缺点和选品风险") is False

    # 1. 给定样本：27.99 vs 19.99 USD -> 第二名少 8.00 USD，非全样本最低价
    r_std = build_direct_program_reply(_two_item_payload("27.99", "USD", "19.99", "USD"), q, reused_session_result=True)
    lines = r_std["answer"].splitlines()
    assert r_std["answer_verified"] is False and r_std["answer_source"] == "program_facts"
    assert "B08NCDBT7Q（19.99 USD）" in lines[0] and "B0FPFZ7XFJ（27.99 USD）" in lines[0] and "便宜 8.00 USD" in lines[0]
    assert "非全样本最低价" in lines[0]
    assert "数据来源：Amazon US（缓存，复用本会话结果，采集时间 2026-12-27T10:12:12+08:00）" in r_std["answer"]
    assert "HTTP 429 限流" in r_std["answer"] and "不做综合推荐" in r_std["answer"]
    assert "项校验问题" not in r_std["answer"]

    # 2. 改价换序：19.99 vs 27.99 USD -> 第一名少 8.00 USD
    r_swap = build_direct_program_reply(_two_item_payload("19.99", "USD", "27.99", "USD"), q)
    assert "第 1 名 ASIN:B0FPFZ7XFJ（19.99 USD）" in r_swap["answer"].splitlines()[0]
    assert "便宜 8.00 USD" in r_swap["answer"].splitlines()[0]

    # 3. 同价：27.99 vs 27.99 USD
    r_eq = build_direct_program_reply(_two_item_payload("27.99", "USD", "27.99", "USD"), q)
    assert "同价，均为 27.99 USD" in r_eq["answer"].splitlines()[0]

    # 4. 缺价
    r_miss = build_direct_program_reply(_two_item_payload("27.99", "USD", None, None), q)
    assert "缺少已采集价格" in r_miss["answer"].splitlines()[0]
    assert r_miss["verified_comparison"]["comparison"]["comparable"] is False

    # 5. 跨币种
    r_fx = build_direct_program_reply(_two_item_payload("27.99", "USD", "19.99", "EUR"), q)
    assert "币种不同，未换汇" in r_fx["answer"].splitlines()[0]
    assert r_fx["verified_comparison"]["comparison"]["comparable"] is False


def test_qualitative_analysis_accepts_valid_and_rejects_bad_with_categories_and_consistent_export():
    p = _two_item_payload("27.99", "USD", "19.99", "USD")
    with web_services._RESEARCH_LOCK:
        web_services._ONLINE_RESULTS.clear()
    try:
        with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", return_value=p):
            created = web_services.product_research({"mode": "online", "keyword": "pet water fountain", "marketplace": "US", "session_id": "s-04c26"})
        rid = created["result_id"]

        # 合法定性分析（无自由数字、允许引用、明确趋势缺失不做综合推荐）-> 通过并置于程序事实之后
        ok_obj = {
            "summary_points": [{
                "statement": "两款样本均为不锈钢宠物饮水机，建议补抓商品详情和公开评论后再评估差异化卖点。",
                "evidence_refs": ["ASIN:B0FPFZ7XFJ", "ASIN:B08NCDBT7Q"],
                "claims": [],
            }],
            "notes": "当前趋势数据缺失，不做综合推荐；缺少完整费用项，不计算利润。",
        }
        r_ok = web_services.product_research_analyze(
            {"result_id": rid, "question": "分析前两款的区别和后续核查建议"},
            session_id="s-04c26",
            llm_client=_FixedLLM(ok_obj),
        )
        assert r_ok["status"] == "ok" and r_ok["answer_verified"] is True
        assert r_ok["answer_source"] == "verified_model_with_program_facts"
        assert r_ok["verification_error_categories"] == []
        assert r_ok["answer"].splitlines()[0].startswith("按 Amazon 搜索排名")
        assert "AI 分析（已核验）：" in r_ok["answer"]
        assert "补抓商品详情和公开评论" in r_ok["answer"]

        # 各类错误仍严格拦截，且诊断仅返回脱敏分类（不含错价/错号/秘密原文）
        bad_cases = [
            (
                {"summary_points": [{"statement": "价格分析", "evidence_refs": ["ASIN:B0FPFZ7XFJ"], "claims": [{"ref": "ASIN:B0FPFZ7XFJ", "field": "price", "value": "99", "unit": "USD"}]}]},
                "price_mismatch",
                "99",
            ),
            (
                {"summary_points": [{"statement": "看好该新品", "evidence_refs": ["ASIN:B012345678"], "claims": []}]},
                "invalid_ref",
                "B012345678",
            ),
            (
                {"summary_points": [{"statement": "ASIN:B0FPFZ7XFJ 价格核验", "evidence_refs": ["ASIN:B0FPFZ7XFJ", "ASIN:B08NCDBT7Q"], "claims": [{"ref": "ASIN:B08NCDBT7Q", "field": "price", "value": "19.99", "unit": "USD"}]}]},
                "cross_product_binding",
                "19.99",
            ),
            (
                {"summary_points": [{"statement": "币种分析", "evidence_refs": ["ASIN:B0FPFZ7XFJ"], "claims": [{"ref": "ASIN:B0FPFZ7XFJ", "field": "price", "value": "27.99", "unit": "EUR"}]}]},
                "currency_mismatch",
                "EUR",
            ),
            (
                {"summary_points": [{"statement": "预计利润率 35%，值得大干一场", "evidence_refs": ["ASIN:B0FPFZ7XFJ"], "claims": []}]},
                "unauthorized_profit_or_sales",
                "利润率 35%",
            ),
        ]
        for bad_obj, expected_cat, leaked_marker in bad_cases:
            rb = web_services.product_research_analyze(
                {"result_id": rid, "question": "分析前两款的利润与定价风险"},
                session_id="s-04c26",
                llm_client=_FixedLLM(bad_obj),
            )
            assert rb["status"] == "evidence_unverified" and rb["answer_verified"] is False
            assert rb["answer_source"] == "program_facts_model_rejected"
            assert expected_cat in rb["verification_error_categories"]
            assert leaked_marker not in json.dumps(rb["verification_error_categories"], ensure_ascii=False)
            assert "预计利润率 35%" not in rb["answer"]
            assert "项校验问题" not in rb["answer"]
            # 答案优先：即使模型被拒，首屏仍是程序核算的商品清单/价格状态
            assert rb["answer"].splitlines()[0].startswith("按 Amazon 搜索排名") or "B0FPFZ7XFJ" in rb["answer"].splitlines()[0]

        md = web_services.product_research_markdown("online", result_id=rid, session_id="s-04c26")
        assert "补抓商品详情和公开评论" in md
        assert "预计利润率 35%" not in md
        assert "项校验问题" not in md

        chat_js = Path(__file__).resolve().parents[2] / "src/ecommerce_agent_platform/interface/web/static/chat/chat.js"
        res = subprocess.run(["node", "--check", str(chat_js)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
    finally:
        with web_services._RESEARCH_LOCK:
            web_services._ONLINE_RESULTS.clear()
