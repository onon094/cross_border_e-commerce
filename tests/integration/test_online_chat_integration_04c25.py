"""Task 04-C-2-5 专项集成测试：在线对话工具描述、两入口复用、程序比价与 variant.py 反例、会话与 mock 隔离。"""
from __future__ import annotations

import http.client
import json
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.context.agent_orchestrator.tools import (
    AgentToolDispatcher,
    tool_definitions,
)
from ecommerce_agent_platform.context.product_research.evidence_analysis import (
    analyze_online_research,
)
from ecommerce_agent_platform.interface.web import chat_api
from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web import services as web_services


def _codex_pet_fountain_payload() -> dict:
    """脱敏回放 Codex 04-C-2-5 的 10 条 Amazon US + Google Trends 429 样本。"""
    ts = "2026-12-27T10:12:12+08:00"
    candidates = [
        {"rank": 1, "asin": "B0FPFZ7XFJ", "title": "Veken Innovation Award Winner Stainless Steel Cat Water Fountain, 108oz, C1", "price": "27.99", "currency": "USD", "rating": "4.3", "review_count": 5357, "collected_at": ts},
        {"rank": 2, "asin": "B08NCDBT7Q", "title": "Veken Innovation Award Winner 95oz/2.8L Cat Water Fountain, C1 Classic", "price": "19.99", "currency": "USD", "rating": "4.3", "review_count": 44912, "collected_at": ts},
        {"rank": 3, "asin": "B0FJMF2T4J", "title": "Cat Water Fountain Stainless Steel: 74oz/2.2L Cat Fountain for Drinking", "price": "19.97", "currency": "USD", "rating": "4.3", "review_count": 6316, "collected_at": ts},
        {"rank": 4, "asin": "B0FDKQGRCK", "title": "PETLIBRO Cat Water Fountain Stainless Steel Tray, App Hydration Tracking", "price": "67.98", "currency": "USD", "rating": "4.3", "review_count": 18898, "collected_at": ts},
        {"rank": 5, "asin": "B0GYJDWDKZ", "title": "11L/372oz Large Dog Water Fountain, Automatic Dog Water Bowl Dispenser", "price": "95.99", "currency": "USD", "rating": "4.3", "review_count": 552, "collected_at": ts},
        {"rank": 6, "asin": "B0FPFZ3C5K", "title": "Veken Innovation Award Winner Stainless Steel Cat Water Fountain, 108oz, C1", "price": "39.99", "currency": "USD", "rating": "4.3", "review_count": 1253, "collected_at": ts},
        {"rank": 7, "asin": "B08NC54VZN", "title": "Veken Innovation Award Winner 95oz/2.8L Cat Water Fountain, C1 Classic", "price": "19.99", "currency": "USD", "rating": "4.3", "review_count": 44912, "collected_at": ts},
        {"rank": 8, "asin": "B0HFJCCHSQ", "title": "Cat Water Fountain Stainless Steel & Silicone Pet Feeding Mat Set", "price": "18.98", "currency": "USD", "rating": "4.5", "review_count": 51, "collected_at": ts},
        {"rank": 9, "asin": "B0H7WF3G6V", "title": "Wireless Cat Water Fountain No Filters, Wastewater Separation", "price": "49.99", "currency": "USD", "rating": "4.2", "review_count": 933, "collected_at": ts},
        {"rank": 10, "asin": "B0FDKVJNXB", "title": "PETLIBRO Cordless Cat Water Fountain Stainless Steel Tray, App Monitoring", "price": "76.49", "currency": "USD", "rating": "4.2", "review_count": 4193, "collected_at": ts},
    ]
    return {
        "status": "error",
        "data": {
            "keyword": "pet water fountain",
            "marketplace": "US",
            "overall_label": "实时（部分源失败）",
            "contains_simulated": False,
            "sources": [
                {"source": "amazon", "mode": "实时", "status": "ok", "collected_at": ts, "error_code": "ok", "http_status": 200, "cached": False},
                {"source": "google_trends", "mode": "失败", "status": "error", "collected_at": "2026-12-27T10:12:13+08:00", "error_code": "http_429_rate_limited", "http_status": 429, "cached": False, "dependency_missing": "pytrends", "failure_reason": "Google Trends HTTP 429（限流），已停止该源，不重试"},
            ],
            "candidates": candidates,
            "trend": {"data": []},
            "recommendation": "待核实",
            "missing": ["趋势数据缺失"],
        },
        "meta": {
            "mode": "online",
            "source": "online:amazon+google_trends",
            "updated_at": "2026-12-27T10:12:13+08:00",
            "completeness": "partial",
            "warnings": ["Google Trends HTTP 429（限流），已停止该源，不重试"],
            "cache_hit": False,
            "partial_success": True,
        },
    }


class _FixedModel:
    model = "deepseek-chat"

    def __init__(self, content: str):
        self._content = content

    def complete(self, *args, **kwargs):
        return {"role": "assistant", "content": self._content}


def test_variant_py_four_cases_and_rank_labels():
    a, b = "ASIN:B0FPFZ7XFJ", "ASIN:B00BAGTNAQ"
    p = {
        "meta": {"mode": "online", "completeness": "partial"},
        "data": {
            "keyword": "pet",
            "marketplace": "US",
            "sources": [{"source": "amazon", "status": "ok", "collected_at": "2026-12-27T10:12:12+08:00"}],
            "candidates": [
                {"rank": 1, "asin": "B0FPFZ7XFJ", "title": "Cat Water Fountain", "price": "27.99", "currency": "USD"},
                {"rank": 2, "asin": "B00BAGTNAQ", "title": "Hair Remover", "price": "24.99", "currency": "USD"},
            ],
            "trend": {"data": []},
        },
    }

    def run_stmt(statement: str) -> dict:
        answer = json.dumps({
            "summary_points": [{
                "statement": statement,
                "evidence_refs": [a, b],
                "claims": [
                    {"ref": a, "field": "price", "value": "27.99", "unit": "USD"},
                    {"ref": b, "field": "price", "value": "24.99", "unit": "USD"},
                ],
            }]
        }, ensure_ascii=False)
        return analyze_online_research(p, "哪个更便宜", client=_FixedModel(answer))

    r1 = run_stmt(f"{a} 的售价低于 {b}")
    assert r1["answer_verified"] is False and r1["status"] == "evidence_unverified"
    assert f"{a} 的售价低于 {b}" not in r1["answer"]
    assert "便宜 3.00 USD" in r1["answer"]

    r2 = run_stmt(f"{a} 的售价高于 {b}")
    assert r2["answer_verified"] is True and r2["status"] == "ok"
    assert "贵 3.00 USD" in r2["answer"]

    r3 = run_stmt(f"{a} 比 {b} 更便宜")
    assert r3["answer_verified"] is False and r3["status"] == "evidence_unverified"
    assert f"{a} 比 {b} 更便宜" not in r3["answer"]
    assert "便宜 3.00 USD" in r3["answer"]

    r4 = run_stmt(f"{b} 比 {a} 更便宜")
    assert r4["answer_verified"] is True and r4["status"] == "ok"
    assert "便宜 3.00 USD" in r4["answer"]

    # 单商品精确排名允许，错误排名仍拒绝
    ok_rank = json.dumps({
        "summary_points": [{
            "statement": f"{a} 为排名第 1 名",
            "evidence_refs": [a],
            "claims": [{"ref": a, "field": "price", "value": "27.99", "unit": "USD"}],
        }]
    }, ensure_ascii=False)
    bad_rank = ok_rank.replace("第 1 名", "第 9 名")
    assert analyze_online_research(p, "前两款", client=_FixedModel(ok_rank))["answer_verified"] is True
    assert analyze_online_research(p, "前两款", client=_FixedModel(bad_rank))["answer_verified"] is False


def test_tool_descriptions_follow_mode_and_chat_online_two_turns_plus_isolation():
    online_defs = {t["function"]["name"]: t["function"]["description"] for t in tool_definitions(mode="online", external_modes=True)}
    mock_defs = {t["function"]["name"]: t["function"]["description"] for t in tool_definitions(mode="mock", external_modes=True)}
    erp_defs = {t["function"]["name"]: t["function"]["description"] for t in tool_definitions(mode="erp", external_modes=True)}
    assert "无需 simulation_selected" in online_defs["agent_product_research"]
    assert "绝不要建议改用模拟数据" in online_defs["agent_product_research"]
    assert "离线模拟" in mock_defs["agent_product_research"]
    assert "未接入" in erp_defs["agent_product_research"]
    # 其他四模块授权描述保持不变
    assert online_defs["agent_supply_chain"] == mock_defs["agent_supply_chain"]

    calls: list[str] = []

    def fake_online(body):
        calls.append(f"{body.get('marketplace')}:{body.get('keyword')}")
        return _codex_pet_fountain_payload()

    class _SchemaAwareLLM:
        model = "deepseek-chat"

        def __init__(self):
            self.seen_system = []
            self.seen_pr_desc = []
            self.step = 0

        def complete(self, messages, *, tools, tool_choice="auto"):
            self.step += 1
            pr_tool = next(t for t in tools if t["function"]["name"] == "agent_product_research")
            desc = pr_tool["function"]["description"]
            sys_prompt = messages[0]["content"]
            self.seen_system.append(sys_prompt)
            self.seen_pr_desc.append(desc)
            # 只有真实看到 online 工具描述授权在线查询时才发起调用，不强塞预设调用
            if self.step == 1:
                if "无需 simulation_selected" in desc and "离线分析" not in desc:
                    return {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "agent_product_research", "arguments": '{"keyword":"pet water fountain","marketplace":"US"}'},
                        }],
                    }
                return {"role": "assistant", "content": "我不能执行在线调研，请设置 simulation_selected=true。"}
            if self.step == 2:
                # 第 2 轮纯比价追问不重调工具；故意给错句，但程序直接核算并忽略自由文本
                return {"role": "assistant", "content": "ASIN:B0FPFZ7XFJ 比 ASIN:B08NCDBT7Q 更便宜，差 10.00 USD。"}
            if self.step == 3:
                # 第 3 轮定性分析：故意返回含自由数字与不良建议的文案，验证被丢弃且仅留脱敏分类
                return {"role": "assistant", "content": json.dumps({
                    "summary_points": [{
                        "statement": "第1名 108oz 很热销，建议立即备货500件",
                        "evidence_refs": ["ASIN:B0FPFZ7XFJ"],
                        "claims": [{"ref": "ASIN:B0FPFZ7XFJ", "field": "price", "value": "27.99", "unit": "USD"}],
                    }]
                }, ensure_ascii=False)}
            # 新会话：重新查一次
            if self.step == 4:
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_2",
                        "type": "function",
                        "function": {"name": "agent_product_research", "arguments": '{"keyword":"pet water fountain","marketplace":"US"}'},
                    }],
                }
            return {"role": "assistant", "content": "基于 ASIN:B0FPFZ7XFJ 与 ASIN:B08NCDBT7Q 的核对完成。"}

    llm = _SchemaAwareLLM()
    chat_api.set_chat_client(llm)
    srv = web_server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", side_effect=fake_online):
            def post_chat(body: dict) -> tuple[int, dict]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("POST", "/api/chat", json.dumps(body), {"Content-Type": "application/json"})
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            # 首问：纯排名/价格/来源查询 -> DeepSeek 负责意图识别与调工具，程序直接作答（无额外模型提取，不标为模型原文通过）
            st1, j1 = post_chat({
                "mode": "online",
                "message": "请在线调研美国站 pet water fountain，列出 Amazon 搜索前两款的 ASIN 和美元价格，标明来源，趋势缺失就说明。",
            })
            assert st1 == 200
            assert j1["status"] == "pending_verification"
            assert j1["error_code"] is None
            assert j1["answer_verified"] is False
            assert j1["answer_source"] == "program_facts"
            assert llm.step == 1
            assert j1["tool_calls"] and j1["result_cards"] and j1["sources"]
            assert j1["reply"].startswith("按 Amazon 搜索排名")
            assert "B0FPFZ7XFJ" in j1["reply"] and "27.99 USD" in j1["reply"]
            assert "B08NCDBT7Q" in j1["reply"] and "19.99 USD" in j1["reply"]
            assert "2026-12-27T10:12:12+08:00" in j1["reply"]
            assert "趋势" in j1["reply"] and "不做综合推荐" in j1["reply"]
            assert "项校验问题" not in j1["reply"]
            assert "simulation_selected" not in j1["reply"]
            assert j1["tool_calls"][0]["result"]["data"]["recommendation"] == "待核实"

            # 追问：同会话不重采，程序直接答案优先给出第二名 19.99 比第一名 27.99 便宜 8.00 USD
            st2, j2 = post_chat({
                "mode": "online",
                "conversation_id": j1["conversation_id"],
                "message": "只用刚才美国站 pet water fountain 的同一批结果，比较前两款，哪款更便宜，差多少美元？不要重新采集。",
            })
            assert st2 == 200
            assert j2["status"] == "pending_verification"
            assert j2["answer_verified"] is False
            assert j2["answer_source"] == "program_facts"
            assert calls == ["US:pet water fountain"]  # 全程零重采
            assert j2["reply"].splitlines()[0].startswith("程序核实比价")
            assert "便宜 8.00 USD" in j2["reply"]
            assert "B08NCDBT7Q" in j2["reply"] and "B0FPFZ7XFJ" in j2["reply"]
            assert "18.98" in j2["reply"] and "非全样本最低价" in j2["reply"]
            assert "复用本会话结果" in j2["reply"]
            assert "差 10.00 USD" not in j2["reply"]
            assert j2["tool_calls"][0]["sources"][0]["reused_session_result"] is True

            # 第 3 轮：非纯比价定性分析 -> 触发模型校验，坏文案丢弃、仅留脱敏分类、不入历史
            st2b, j2b = post_chat({
                "mode": "online",
                "conversation_id": j1["conversation_id"],
                "message": "请分析前两款的区别和选品风险。",
            })
            assert st2b == 200
            assert j2b["status"] == "pending_verification"
            assert j2b["answer_verified"] is False
            assert j2b["answer_source"] == "program_facts_model_rejected"
            assert j2b["verification_error_categories"]
            assert "建议立即备货500件" not in j2b["reply"]
            assert "建议立即备货500件" not in json.dumps(j2b["verification_error_categories"], ensure_ascii=False)
            assert "项校验问题" not in j2b["reply"]
            assert "便宜 8.00 USD" not in j2b["reply"].splitlines()[0] or "B0FPFZ7XFJ" in j2b["reply"]
            hist_dump = json.dumps(chat_api.get_chat_orchestrator()._conversations, ensure_ascii=False)
            assert "建议立即备货500件" not in hist_dump
            assert "差 10.00 USD" not in hist_dump

            # 切换新会话：不串用旧会话缓存，会重新触发采集
            st3, j3 = post_chat({
                "mode": "online",
                "message": "重新调研美国站 pet water fountain",
            })
            assert st3 == 200 and j3["conversation_id"] != j1["conversation_id"]
            assert len(calls) == 2

        # mock 模式保持隔离：必须带 simulation_selected 才能执行且工具描述标明离线模拟
        mock_orch = AgentOrchestrator(client=_SchemaAwareLLM(), dispatcher=AgentToolDispatcher(), external_modes=True)
        # 检查 mock 未授权时 direct dispatch 仍被拒
        import pytest
        with pytest.raises(Exception):
            mock_orch.dispatcher.dispatch("agent_product_research", {"keyword": "pet water fountain"}, simulation_selected=False, mode="mock")
    finally:
        chat_api.reset_chat_runtime()
        srv.shutdown()
        srv.server_close()


def test_admin_research_and_export_match_codex_repro_when_model_oversteps():
    with web_services._RESEARCH_LOCK:
        web_services._ONLINE_RESULTS.clear()
    try:
        with patch("ecommerce_agent_platform.interface.web.research_online.handle_online_research", return_value=_codex_pet_fountain_payload()):
            created = web_services.product_research({"mode": "online", "keyword": "pet water fountain", "marketplace": "US", "session_id": "s-04c25"})
        rid = created["result_id"]

        # 复现 analysis0.json：自由数字被拦，但返回程序核实的前两款
        a0 = web_services.product_research_analyze(
            {"result_id": rid, "question": "请列出搜索结果排名前两款的ASIN和美元价格。"},
            session_id="s-04c25",
            llm_client=_FixedModel(json.dumps({
                "summary_points": [{"statement": "前两款容量108oz和95oz", "evidence_refs": ["ASIN:B0FPFZ7XFJ"], "claims": []}]
            }, ensure_ascii=False)),
        )
        assert a0["status"] == "evidence_unverified" and a0["answer_verified"] is False
        assert "B0FPFZ7XFJ" in a0["answer"] and "27.99 USD" in a0["answer"]
        assert "B08NCDBT7Q" in a0["answer"] and "19.99 USD" in a0["answer"]
        assert "容量108oz" not in a0["answer"]

        # 复现 analysis1.json：省略主语“更便宜”被拦，但程序独立算出便宜 8.00 USD
        a1 = web_services.product_research_analyze(
            {"result_id": rid, "question": "只比较刚才前两款，哪款便宜？请列出价格依据。"},
            session_id="s-04c25",
            llm_client=_FixedModel(json.dumps({
                "summary_points": [{"statement": "后者更便宜", "evidence_refs": ["ASIN:B0FPFZ7XFJ", "ASIN:B08NCDBT7Q"], "claims": []}]
            }, ensure_ascii=False)),
        )
        assert a1["status"] == "evidence_unverified" and a1["answer_verified"] is False
        assert "便宜 8.00 USD" in a1["answer"]
        assert "非全样本最低价" in a1["answer"]
        assert "后者更便宜" not in a1["answer"]
        assert a1["verified_comparison"]["comparison"]["cheaper_ref"] == "ASIN:B08NCDBT7Q"
        assert a1["verified_comparison"]["comparison"]["diff_amount"] == "8.00"

        md = web_services.product_research_markdown("online", result_id=rid, session_id="s-04c25")
        assert "便宜 8.00 USD" in md
        assert "原答案未通过证据校验已丢弃" in md
        assert "后者更便宜" not in md
        assert "容量108oz" not in md

        # chat.js 语法校验
        chat_js = Path(__file__).resolve().parents[2] / "src/ecommerce_agent_platform/interface/web/static/chat/chat.js"
        res = subprocess.run(["node", "--check", str(chat_js)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
    finally:
        with web_services._RESEARCH_LOCK:
            web_services._ONLINE_RESULTS.clear()
