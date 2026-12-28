"""04-B-13 剩余五项验收（ACC-008/009/010/023/017）离线集成回归测试。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import AgentOrchestrator
from ecommerce_agent_platform.context.agent_orchestrator.tools import AgentToolDispatcher
from ecommerce_agent_platform.context.product_research import providers
from ecommerce_agent_platform.context.product_research.online_controls import (
    ERROR_OK,
    ERROR_RATE_LIMITED,
    OnlineResearchCache,
    SourceRateLimiter,
)
from ecommerce_agent_platform.interface import cli as product_cli
from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web import services as web_services
from ecommerce_agent_platform.interface.web.research_online import handle_online_research

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

_FAKE_AMAZON_HTML = """
<div data-asin="B0TEST0001" data-component-type="s-search-result">
  <h2 class="a-text-normal"><span>Pet Water Fountain Stainless 2.4L</span></h2>
  <span class="a-price-whole">29<span class="a-price-decimal">.</span></span><span class="a-price-fraction">99</span>
  <span class="a-icon-alt">4.6 out of 5 stars</span>
  <span aria-label="1,250 ratings"></span>
</div>
<div data-asin="B0TEST0002" data-component-type="s-search-result">
  <h2 class="a-text-normal"><span>Quiet Cat Fountain 3.0L</span></h2>
  <span class="a-price-whole">34<span class="a-price-decimal">.</span></span><span class="a-price-fraction">50</span>
  <span class="a-icon-alt">4.4 out of 5 stars</span>
  <span aria-label="640 ratings"></span>
</div>
"""


class _FakeClock:
    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.now += secs


class _FakeResp:
    def __init__(self, body: str, status: int = 200, url: str = "https://example.invalid/ok") -> None:
        self._body = body.encode("utf-8")
        self.status = status
        self._url = url
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _ScriptedLLM:
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self._replies = list(replies)
        self.calls: list[list[dict[str, Any]]] = []

    def complete(self, messages, *, tools=None, tool_choice="auto") -> dict[str, Any]:
        self.calls.append(list(messages))
        if not self._replies:
            raise AssertionError("ScriptedLLM ran out of replies")
        return self._replies.pop(0)


@contextmanager
def _web_server(db=None, role="reviewer"):
    with web_server.make_server("127.0.0.1", 0, course_db=db, course_role=role) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(method: str, path: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
            hdrs = {"Content-Type": "application/json"}
            if headers:
                hdrs.update(headers)
            data = None if body is None else json.dumps(body).encode("utf-8")
            r = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}", data=data, headers=hdrs, method=method)
            try:
                resp = opener.open(r, timeout=10)
            except urllib.error.HTTPError as exc:
                resp = exc
            with resp:
                raw = resp.read().decode("utf-8")
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = raw
                return resp.status, parsed

        try:
            yield srv.server_port, req
        finally:
            srv.shutdown()
            thread.join()


# ---------------------------------------------------------------- ACC-008
def test_acc008_single_tool_trend_and_competitors_and_429(monkeypatch):
    counts = {"amazon": 0, "trends": 0}
    trend_mode = {"value": "ok"}

    class CountingAmazon:
        def __init__(self, **kwargs):
            self.last_error = None
            self.last_error_code = ERROR_OK
            self.last_http_status = 200
            self.last_retry_after_seconds = None
            self.last_cached = False
            self.last_collected_at = "2026-12-28T01:00:00+00:00"
            self.last_elapsed_ms = 5
            self.last_dependency_missing = None

        def search(self, keyword, marketplace="US", limit=10):
            counts["amazon"] += 1
            return [{
                "asin": "B0DEMO9991", "title": "Stainless Pet Fountain", "brand": "Demo",
                "price_cents": 2999, "currency": "USD", "rating": "4.5", "review_count": 320,
                "rank": 1, "url": "https://www.amazon.com/dp/B0DEMO9991",
                "collected_at": self.last_collected_at,
            }]

    class CountingTrends:
        def __init__(self, **kwargs):
            self.last_error = None
            self.last_error_code = None
            self.last_http_status = None
            self.last_retry_after_seconds = None
            self.last_cached = False
            self.last_collected_at = "2026-12-28T01:00:00+00:00"
            self.last_elapsed_ms = 5
            self.last_dependency_missing = None

        def fetch(self, keyword, marketplace="US", timeframe="12m"):
            counts["trends"] += 1
            if trend_mode["value"] == "429":
                self.last_error_code = ERROR_RATE_LIMITED
                self.last_http_status = 429
                self.last_retry_after_seconds = 120
                self.last_error = "Google Trends HTTP 429（限流，Retry-After=120s），已停止该源"
                return None
            self.last_error_code = ERROR_OK
            self.last_http_status = 200
            return {
                "keyword": keyword,
                "data": [{"date": f"2026-{m:02d}-01", "value": 50 + m * 2} for m in range(1, 13)],
                "direction": "上行", "growth": "0.35", "yoy_growth": None,
                "peak_months": [{"month": "2026-12", "value": 74}],
                "source": "google_trends_test", "collected_at": self.last_collected_at,
                "data_timestamp": self.last_collected_at,
            }

    monkeypatch.setattr(providers, "AmazonSearchCrawler", CountingAmazon)
    monkeypatch.setattr(providers, "GoogleTrendsProvider", CountingTrends)

    # 1) 趋势单工具查询（即使模型漏传 dimension，也强制收束为 trend，Amazon 调用为 0）
    llm_trend = _ScriptedLLM([{
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "agent_product_research",
            "arguments": json.dumps({"keyword": "pet water fountain", "marketplace": "US"}),
        }}],
    }])
    orch = AgentOrchestrator(client=llm_trend, dispatcher=AgentToolDispatcher(), external_modes=True)
    resp = orch.handle_turn(
        "只查美国站 pet water fountain 的搜索趋势，不做竞品和利润分析",
        conversation_id="acc008-trend", mode="online",
    )
    assert counts == {"amazon": 0, "trends": 1}
    assert resp.status == "completed"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].arguments["dimension"] == "trend"
    data = resp.tool_calls[0].result["data"]
    assert data["executed_steps"] == [2]
    assert data["candidates"] == []
    assert [s["source"] for s in data["sources"]] == ["google_trends"]
    for needle in ("US / pet water fountain", "google_trends", "2026-12-28T01:00:00+00:00", "未执行竞品分析、利润测算与综合评分"):
        assert needle in resp.text

    # 2) 趋势 429 阻塞：不重试、不跑九步、不补假数据
    counts["amazon"] = counts["trends"] = 0
    trend_mode["value"] = "429"
    llm_429 = _ScriptedLLM([{
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c2", "type": "function", "function": {
            "name": "agent_product_research",
            "arguments": json.dumps({"keyword": "pet water fountain", "marketplace": "US", "dimension": "trend"}),
        }}],
    }])
    orch_429 = AgentOrchestrator(client=llm_429, dispatcher=AgentToolDispatcher(), external_modes=True)
    resp_429 = orch_429.handle_turn(
        "只查美国站 pet water fountain 的搜索趋势，不做竞品和利润分析",
        conversation_id="acc008-429", mode="online",
    )
    assert counts == {"amazon": 0, "trends": 1}
    assert resp_429.status == "pending_verification"
    assert "429" in resp_429.text and "阻塞说明" in resp_429.text and "不填模拟数据" in resp_429.text and "已停止该源" in resp_429.text
    assert resp_429.tool_calls[0].result["data"]["recommendation"] == "待核实"
    assert resp_429.tool_calls[0].result["data"]["candidates"] == []

    # 3) 对照：仅查竞品（Trends 调用为 0）
    counts["amazon"] = counts["trends"] = 0
    trend_mode["value"] = "ok"
    llm_comp = _ScriptedLLM([{
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c3", "type": "function", "function": {
            "name": "agent_product_research",
            "arguments": json.dumps({"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"}),
        }}],
    }])
    orch_comp = AgentOrchestrator(client=llm_comp, dispatcher=AgentToolDispatcher(), external_modes=True)
    resp_comp = orch_comp.handle_turn(
        "只查美国站 pet water fountain 的竞品，不做趋势和利润分析",
        conversation_id="acc008-comp", mode="online",
    )
    assert counts == {"amazon": 1, "trends": 0}
    assert resp_comp.status == "completed"
    comp_data = resp_comp.tool_calls[0].result["data"]
    assert comp_data["executed_steps"] == [4]
    assert [s["source"] for s in comp_data["sources"]] == ["amazon"]
    assert "B0DEMO9991" in resp_comp.text and "未执行趋势分析、利润测算与综合评分" in resp_comp.text

    # 4) 04-B-13-1 路由回归矩阵（覆盖模型传错维度与多种否定表述；每例独立会话）
    matrix = [
        ("r1", "只查美国站 pet water fountain 的搜索趋势，不做竞品和利润分析", "all", {"amazon": 0, "trends": 1}, "trend", [2]),
        ("r2", "只查美国站 pet water fountain 的搜索趋势，不做竞品和利润分析", "competitors", {"amazon": 0, "trends": 1}, "trend", [2]),
        ("r3", "只查美国站 pet water fountain 的竞品，不看趋势", "all", {"amazon": 1, "trends": 0}, "competitors", [4]),
        ("r4", "仅查美国站 pet water fountain 的竞品，不做搜索趋势分析", "all", {"amazon": 1, "trends": 0}, "competitors", [4]),
        # 04-B-13-2：双维度（搜索趋势和竞品，不做利润分析）必须仅执行步骤 [2, 4]
        ("r5", "只查美国站 pet water fountain 的搜索趋势和竞品，不做利润分析。", "all", {"amazon": 1, "trends": 1}, "trend_competitors", [2, 4]),
    ]
    for cid, prompt, model_dim, expected_counts, expected_dim, expected_steps in matrix:
        counts["amazon"] = counts["trends"] = 0
        trend_mode["value"] = "ok"
        llm_case = _ScriptedLLM([{
            "role": "assistant", "content": None,
            "tool_calls": [{"id": f"c-{cid}", "type": "function", "function": {
                "name": "agent_product_research",
                "arguments": json.dumps({"keyword": "pet water fountain", "marketplace": "US", "dimension": model_dim}),
            }}],
        }])
        orch_case = AgentOrchestrator(client=llm_case, dispatcher=AgentToolDispatcher(), external_modes=True)
        resp_case = orch_case.handle_turn(prompt, conversation_id=f"acc008-{cid}", mode="online")
        assert counts == expected_counts, f"{cid}: expected {expected_counts}, got {counts}"
        assert resp_case.tool_calls[0].arguments["dimension"] == expected_dim
        assert resp_case.status == "completed"
        res_data = resp_case.tool_calls[0].result["data"]
        assert res_data["dimension"] == expected_dim
        assert res_data["executed_steps"] == expected_steps
        assert [s["index"] for s in res_data["steps"]] == expected_steps
        if expected_dim == "trend_competitors":
            assert "未执行市场概览、类目穿透、评论分析、关键词研究、利润测算、供应商寻源与综合评分" in resp_case.text

    # 5) 04-B-13-2：双维度下趋势 429 部分失败仍仅执行 [2, 4]，不补假数据
    counts["amazon"] = counts["trends"] = 0
    trend_mode["value"] = "429"
    llm_dual_429 = _ScriptedLLM([{
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c-r5-429", "type": "function", "function": {
            "name": "agent_product_research",
            "arguments": json.dumps({"keyword": "pet water fountain", "marketplace": "US", "dimension": "all"}),
        }}],
    }])
    resp_dual_429 = AgentOrchestrator(
        client=llm_dual_429, dispatcher=AgentToolDispatcher(), external_modes=True,
    ).handle_turn(
        "只查美国站 pet water fountain 的搜索趋势和竞品，不做利润分析。",
        conversation_id="acc008-r5-429", mode="online",
    )
    assert counts == {"amazon": 1, "trends": 1}
    assert resp_dual_429.status == "pending_verification"
    dual_429_data = resp_dual_429.tool_calls[0].result["data"]
    assert dual_429_data["dimension"] == "trend_competitors"
    assert dual_429_data["executed_steps"] == [2, 4]
    assert [s["index"] for s in dual_429_data["steps"]] == [2, 4]
    assert "429" in resp_dual_429.text and "B0DEMO9991" in resp_dual_429.text

    # 6) 04-B-13-2：明确要求完整九步仍保留 [1,2,3,4,5,6,7,8,9]
    counts["amazon"] = counts["trends"] = 0
    trend_mode["value"] = "ok"
    llm_full = _ScriptedLLM([{
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c-full", "type": "function", "function": {
            "name": "agent_product_research",
            "arguments": json.dumps({"keyword": "pet water fountain", "marketplace": "US", "dimension": "all"}),
        }}],
    }, {"role": "assistant", "content": "已完成完整九步调研。"}])
    resp_full = AgentOrchestrator(
        client=llm_full, dispatcher=AgentToolDispatcher(), external_modes=True,
    ).handle_turn(
        "执行美国站 pet water fountain 的完整九步选品调研",
        conversation_id="acc008-full", mode="online",
    )
    assert counts == {"amazon": 1, "trends": 1}
    full_data = resp_full.tool_calls[0].result["data"]
    assert full_data["dimension"] == "all"
    assert full_data["executed_steps"] == [1, 2, 3, 4, 5, 6, 7, 8, 9]

    # 7) 04-B-13-3：区分肯定与否定语义（含否定全流程 / 否定九步流程 / 肯定九步覆盖模型误传 trend）
    neg_cases = [
        ("n1", "只查美国站 pet water fountain 的趋势，不要全流程", "all", {"amazon": 0, "trends": 1}, "trend", [2]),
        ("n2", "只查美国站 pet water fountain 的竞品和趋势，不做九步流程", "all", {"amazon": 1, "trends": 1}, "trend_competitors", [2, 4]),
        ("n3", "执行美国站 pet water fountain 的完整九步选品调研", "trend", {"amazon": 1, "trends": 1}, "all", [1, 2, 3, 4, 5, 6, 7, 8, 9]),
    ]
    for cid, prompt, model_dim, expected_counts, expected_dim, expected_steps in neg_cases:
        counts["amazon"] = counts["trends"] = 0
        trend_mode["value"] = "ok"
        replies = [{
            "role": "assistant", "content": None,
            "tool_calls": [{"id": f"c-{cid}", "type": "function", "function": {
                "name": "agent_product_research",
                "arguments": json.dumps({"keyword": "pet water fountain", "marketplace": "US", "dimension": model_dim}),
            }}],
        }]
        if expected_dim == "all":
            replies.append({"role": "assistant", "content": "已完成完整九步调研。"})
        resp_neg = AgentOrchestrator(
            client=_ScriptedLLM(replies), dispatcher=AgentToolDispatcher(), external_modes=True,
        ).handle_turn(prompt, conversation_id=f"acc008-{cid}", mode="online")
        assert counts == expected_counts, f"{cid}: expected {expected_counts}, got {counts}"
        assert resp_neg.tool_calls[0].arguments["dimension"] == expected_dim
        neg_data = resp_neg.tool_calls[0].result["data"]
        assert neg_data["dimension"] == expected_dim
        assert neg_data["executed_steps"] == expected_steps
        assert [s["index"] for s in neg_data["steps"]] == expected_steps


# ---------------------------------------------------------------- ACC-009
def test_acc009_general_qa_and_missing_keyword_clarification():
    # 1) 新会话：零工具调用直接回答概念
    llm_new = _ScriptedLLM([{
        "role": "assistant",
        "content": "贡献利润率 = 贡献利润 ÷ 净销售额，反映扣除变动成本与平台费用后对固定成本及利润的贡献比例。",
    }])
    orch = AgentOrchestrator(client=llm_new, dispatcher=AgentToolDispatcher(), external_modes=True)
    r_new = orch.handle_turn("什么是贡献利润率？只解释概念", conversation_id="acc009-new", mode="online")
    assert r_new.status == "completed"
    assert r_new.tool_calls == ()
    assert "贡献利润 ÷ 净销售额" in r_new.text

    # 2) 有选品历史的会话：不得劫持概念问答并挂上 reused-online-1
    dispatcher = AgentToolDispatcher()
    dispatcher._online_session_results[("anon::online::acc009-hist", "US", "pet water fountain", "all")] = {
        "status": "ok",
        "data": {
            "keyword": "pet water fountain", "marketplace": "US",
            "sources": [{"source": "amazon", "status": "ok", "mode": "实时", "collected_at": "2026-12-28T01:00:00Z"}],
            "candidates": [{"asin": "B0HIST0001", "rank": 1, "title": "Hist Fountain", "price": "29.99", "currency": "USD"}],
        },
        "meta": {"source": "online:amazon+google_trends", "completeness": "partial"},
    }
    dispatcher._online_session_latest["anon::online::acc009-hist"] = ("anon::online::acc009-hist", "US", "pet water fountain", "all")
    llm_hist = _ScriptedLLM([{
        "role": "assistant",
        "content": "贡献利润率 = (净销售额 − 变动成本 − 平台/履约/广告变动费) ÷ 净销售额，例如 300 ÷ 850 = 35.29%。",
    }])
    orch_hist = AgentOrchestrator(client=llm_hist, dispatcher=dispatcher, external_modes=True)
    r_hist = orch_hist.handle_turn("什么是贡献利润率？只解释概念", conversation_id="acc009-hist", mode="online")
    assert r_hist.status == "completed"
    assert r_hist.tool_calls == ()
    assert "35.29%" in r_hist.text

    # 2b) 04-B-13-4：有选品历史时，含 ASIN/搜索趋势/FBA/报价 的概念问答均不得被历史结果劫持
    concept_cases = [
        ("什么是 ASIN？只解释概念", "ASIN 是亚马逊平台为每件商品分配的 10 位唯一标准识别码。"),
        ("什么是搜索趋势？只解释概念", "搜索趋势反映某关键词在不同时间段内的相对搜索热度变化，并非实际销量。"),
        ("FBA 是什么？", "FBA 是亚马逊提供的仓储与履约配送服务，由卖家将库存发往亚马逊仓库。"),
        ("什么是报价？只解释概念", "报价是供应商针对特定产品、数量与交易条款给出的单价及费用说明。"),
    ]
    for idx, (question, concept_ans) in enumerate(concept_cases, 1):
        r_concept = AgentOrchestrator(
            client=_ScriptedLLM([{"role": "assistant", "content": concept_ans}]),
            dispatcher=dispatcher,
            external_modes=True,
        ).handle_turn(question, conversation_id="acc009-hist", mode="online")
        assert r_concept.status == "completed", f"concept_{idx}: {r_concept.status}"
        assert r_concept.tool_calls == ()
        assert concept_ans in r_concept.text
        for leaked in ("B0HIST0001", "29.99", "Hist Fountain", "pet water fountain"):
            assert leaked not in r_concept.text, f"concept_{idx} leaked {leaked!r}"

    # 2c) 正常追问仍应引用会话内历史选品结果
    r_followup = AgentOrchestrator(
        client=_ScriptedLLM([{"role": "assistant", "content": "占位回答"}]),
        dispatcher=dispatcher,
        external_modes=True,
    ).handle_turn("刚才第一款价格是多少", conversation_id="acc009-hist", mode="online")
    assert "29.99" in r_followup.text and "B0HIST0001" in r_followup.text

    # 3) 缺关键词/空白关键词业务请求：触发追问，不作为普通问答糊弄
    llm_miss = _ScriptedLLM([{
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c-miss", "type": "function", "function": {
            "name": "agent_product_research",
            "arguments": json.dumps({"keyword": "   ", "marketplace": "US"}),
        }}],
    }])
    orch_miss = AgentOrchestrator(client=llm_miss, dispatcher=AgentToolDispatcher(), external_modes=True)
    r_miss = orch_miss.handle_turn("帮我做选品调研", conversation_id="acc009-miss", mode="online")
    assert r_miss.status == "clarification_needed"
    assert r_miss.missing_fields == ("keyword",)


# ---------------------------------------------------------------- ACC-010
def test_acc010_cli_web_parity_and_repl_commands():
    env = dict(os.environ, PYTHONPATH=str(SRC))
    with _web_server() as (_port, req):
        cli_cmd = [
            sys.executable, "-X", "utf8", "-m", "ecommerce_agent_platform.interface.cli",
            "--mode", "mock", "--keyword", "pet water fountain", "--marketplace", "US",
            "--dataset", "normal", "--sale-price", "30.00", "--fees-total", "15.00",
            "--target-profit", "6.00", "--actual-quote", "8.00", "--format", "json",
        ]
        cli_proc = subprocess.run(cli_cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)
        assert cli_proc.returncode == 0, cli_proc.stderr
        cli_data = json.loads(cli_proc.stdout)

        status, web_data = req("POST", "/api/product-research", {
            "mode": "mock", "keyword": "pet water fountain", "marketplace": "US",
            "dataset": "normal", "sale_price": "30.00", "fees_total": "15.00",
            "target_profit": "6.00", "actual_quote": "8.00",
        })
        assert status == 200
        for key in ("keyword", "marketplace", "overall_label", "contains_simulated", "recommendation", "profit_view", "missing_all"):
            assert cli_data[key] == web_data[key], f"mismatch on {key}"
        assert cli_data["score"]["total"] == web_data["score"]["total"] == "72.75"
        assert cli_data["profit_view"]["max_purchase_price"] == "9.00"
        assert cli_data["profit_view"]["net_profit"] == "7.00"
        assert cli_data["profit_view"]["profit_margin_pct"] == "23.33"

        # 缺失数据集对比
        miss_proc = subprocess.run(
            cli_cmd[:cli_cmd.index("normal")] + ["missing"] + cli_cmd[cli_cmd.index("normal") + 1:],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        assert miss_proc.returncode == 0
        miss_cli = json.loads(miss_proc.stdout)
        miss_status, miss_web = req("POST", "/api/product-research", {
            "mode": "mock", "keyword": "pet water fountain", "marketplace": "US", "dataset": "missing",
        })
        assert miss_status == 200
        assert miss_cli["score"]["total"] is None and miss_web["score"]["total"] is None
        assert miss_cli["recommendation"] == miss_web["recommendation"] == "待核实"

        # 在线空关键词错误路径对比（CLI exit 2 vs Web HTTP 400）
        err_proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "ecommerce_agent_platform.interface.cli",
             "--mode", "online", "--keyword", "   ", "--format", "json"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        assert err_proc.returncode == 2
        assert json.loads(err_proc.stdout)["error"] == "missing_keyword"
        err_status, err_web = req("POST", "/api/product-research", {"mode": "online", "keyword": "   "})
        assert err_status == 400 and err_web["error"] == "missing_keyword"

    # REPL 命令覆盖（/help /tools /clear /cache /exit）
    inputs = iter(["/help", "/tools", "pet water fountain", "/clear", "/cache", "/exit"])
    buf = io.StringIO()
    rc = product_cli.main(["--repl", "--mode", "mock", "--dimension", "trend"], input_fn=lambda _p: next(inputs), stdout=buf)
    assert rc == 0
    out = buf.getvalue()
    for needle in ("可用命令", "允许的工具清单", "维度：trend", "已清空当前 CLI 会话历史", "已退出"):
        assert needle in out


def test_acc010_cli_online_profit_params_no_default_pollution(monkeypatch):
    """04-B-13-5：online 模式禁止自动填入售价30/费用15/目标利润6/实际报价8，仅透传显式参数并与 Web 一致。"""
    class FakeAmazon:
        def __init__(self, **kwargs):
            self.last_error = None
            self.last_error_code = ERROR_OK
            self.last_http_status = 200
            self.last_retry_after_seconds = None
            self.last_cached = False
            self.last_collected_at = "2026-12-28T01:00:00+00:00"
            self.last_elapsed_ms = 5
            self.last_dependency_missing = None

        def search(self, keyword, marketplace="US", limit=10):
            return [{
                "asin": "B0DEMO9991", "title": "Stainless Pet Fountain", "brand": "Demo",
                "price_cents": 2999, "currency": "USD", "rating": "4.5", "review_count": 320,
                "rank": 1, "url": "https://www.amazon.com/dp/B0DEMO9991",
                "collected_at": self.last_collected_at,
            }]

    class FakeTrends:
        def __init__(self, **kwargs):
            self.last_error = None
            self.last_error_code = ERROR_OK
            self.last_http_status = 200
            self.last_retry_after_seconds = None
            self.last_cached = False
            self.last_collected_at = "2026-12-28T01:00:00+00:00"
            self.last_elapsed_ms = 5
            self.last_dependency_missing = None

        def fetch(self, keyword, marketplace="US", timeframe="12m"):
            return {
                "keyword": keyword,
                "data": [{"date": f"2026-{m:02d}-01", "value": 50 + m * 2} for m in range(1, 13)],
                "direction": "上行", "growth": "0.35", "yoy_growth": None,
                "peak_months": [{"month": "2026-12", "value": 74}],
                "source": "google_trends_test", "collected_at": self.last_collected_at,
                "data_timestamp": self.last_collected_at,
            }

    monkeypatch.setattr(providers, "AmazonSearchCrawler", FakeAmazon)
    monkeypatch.setattr(providers, "GoogleTrendsProvider", FakeTrends)

    profit_keys = ("sale_price", "fees_total", "target_profit", "actual_quote")
    cases = [
        ("none", [], {}, "pending_verification", None, None),
        (
            "partial",
            ["--sale-price", "35.00", "--fees-total", "12.00"],
            {"sale_price": "35.00", "fees_total": "12.00"},
            "pending_verification",
            None,
            None,
        ),
        (
            "full",
            ["--sale-price", "35.00", "--fees-total", "12.00", "--target-profit", "8.00", "--actual-quote", "14.00"],
            {"sale_price": "35.00", "fees_total": "12.00", "target_profit": "8.00", "actual_quote": "14.00"},
            "ok",
            "15.00",
            "9.00",
        ),
    ]
    with _web_server() as (_port, req):
        for label, cli_extra, web_extra, expected_profit_status, expect_max_sub, expect_net_sub in cases:
            captured_bodies: list[dict[str, Any]] = []

            def spy_research(body: dict[str, Any]) -> dict[str, Any]:
                captured_bodies.append(dict(body))
                return web_services.product_research(body)

            buf = io.StringIO()
            rc = product_cli.main(
                ["--mode", "online", "--keyword", "pet water fountain", "--marketplace", "US", "--format", "json", *cli_extra],
                research_fn=spy_research,
                stdout=buf,
            )
            assert rc == 0, f"{label}: rc={rc}"
            assert len(captured_bodies) == 1
            sent = captured_bodies[0]
            for pk in profit_keys:
                if pk in web_extra:
                    assert sent[pk] == web_extra[pk], f"{label}: missing {pk}"
                else:
                    assert pk not in sent, f"{label}: leaked default {pk}={sent.get(pk)!r}"

            cli_res = json.loads(buf.getvalue())
            web_status, web_res = req("POST", "/api/product-research", {
                "mode": "online", "keyword": "pet water fountain", "marketplace": "US", **web_extra,
            })
            assert web_status == 200
            assert cli_res["status"] == web_res["status"] == "pending_verification"
            assert cli_res["data"]["profit"] == web_res["data"]["profit"]
            assert cli_res["data"]["score"] == web_res["data"]["score"]
            assert cli_res["data"]["recommendation"] == web_res["data"]["recommendation"] == "待核实"
            assert cli_res["data"]["profit"]["status"] == expected_profit_status
            if expect_max_sub is None:
                assert cli_res["data"]["profit"]["max_purchase_price"] is None
                assert cli_res["data"]["profit"]["net_profit"] is None
            else:
                assert expect_max_sub in cli_res["data"]["profit"]["max_purchase_price"]
                assert expect_net_sub in cli_res["data"]["profit"]["net_profit"]

    # mock 模式保留原有默认值（30/15/6/8）
    mock_bodies: list[dict[str, Any]] = []
    buf_mock = io.StringIO()
    rc_mock = product_cli.main(
        ["--mode", "mock", "--keyword", "pet water fountain", "--marketplace", "US", "--dataset", "normal", "--format", "json"],
        research_fn=lambda b: (mock_bodies.append(dict(b)) or web_services.product_research(b)),
        stdout=buf_mock,
    )
    assert rc_mock == 0
    assert {k: mock_bodies[0][k] for k in profit_keys} == {
        "sale_price": "30.00", "fees_total": "15.00", "target_profit": "6.00", "actual_quote": "8.00",
    }
    mock_res = json.loads(buf_mock.getvalue())
    assert mock_res["profit_view"]["max_purchase_price"] == "9.00"
    assert mock_res["profit_view"]["net_profit"] == "7.00"


# ---------------------------------------------------------------- ACC-023
def test_acc023_cache_hit_counting_isolation_ttl_and_session_security(tmp_path: Path):
    clock = _FakeClock()
    cache = OnlineResearchCache(db_path=tmp_path / "online_cache.sqlite3", ttls={"amazon": 60, "google_trends": 120}, wall_clock=clock)
    limiter = SourceRateLimiter({"amazon": 0.0, "google_trends": 0.0}, clock=clock, sleeper=clock.sleep)
    http_calls = {"amazon": 0, "trends": 0, "fail_next": False}

    def fake_opener(request, timeout=15.0):
        url = request.full_url
        if "amazon." in url:
            http_calls["amazon"] += 1
            if http_calls["fail_next"]:
                raise urllib.error.HTTPError(url, 503, "Unavailable", {}, io.BytesIO(b""))
            return _FakeResp(_FAKE_AMAZON_HTML, 200, url)
        http_calls["trends"] += 1
        if "explore" in url:
            body = ")]}'\n" + json.dumps({"widgets": [{"id": "TIMESERIES", "token": "tok", "request": {"q": "x"}}]})
            return _FakeResp(body, 200, url)
        body = ")]}'\n" + json.dumps({"default": {"timelineData": [{"time": "1735689600", "value": [60]}]}})
        return _FakeResp(body, 200, url)

    amz = providers.AmazonSearchCrawler(rate_limiter=limiter, cache=cache, opener=fake_opener)
    trd = providers.GoogleTrendsProvider(rate_limiter=limiter, cache=cache, opener=fake_opener)

    # 1) 首次采集
    r1 = handle_online_research({"keyword": "pet water fountain", "marketplace": "US", "mode": "online"}, amazon_crawler=amz, trends_provider=trd)
    assert r1["status"] == "pending_verification"  # online 缺评论/供应商/利润
    assert http_calls["amazon"] == 1 and http_calls["trends"] == 2  # explore + widgetdata
    ts_amz = r1["data"]["sources"][0]["collected_at"]
    ts_trd = r1["data"]["sources"][1]["collected_at"]
    assert r1["meta"]["cache_hit"] is False

    # 2) 二次相同请求命中缓存：底层计数不增加、原采集时间保留
    r2 = handle_online_research({"keyword": "  Pet  Water Fountain ", "marketplace": "US", "mode": "online"}, amazon_crawler=amz, trends_provider=trd)
    assert http_calls["amazon"] == 1 and http_calls["trends"] == 2
    assert r2["meta"]["cache_hit"] is True
    assert r2["data"]["sources"][0]["cached"] is True and r2["data"]["sources"][0]["collected_at"] == ts_amz
    assert r2["data"]["sources"][1]["cached"] is True and r2["data"]["sources"][1]["collected_at"] == ts_trd
    assert cache.stats()["hits"] == 2

    # 3) mock 模式不得读取或污染在线缓存
    hits_before = cache.stats()["hits"]
    entries_before = cache.stats()["entry_count"]
    mock_r = handle_online_research({"keyword": "pet water fountain", "marketplace": "US", "mode": "mock"})
    assert mock_r["data"]["contains_simulated"] is True
    assert cache.stats()["hits"] == hits_before and cache.stats()["entry_count"] == entries_before

    # 4) 换站点不串缓存
    assert cache.get("amazon", "UK", "pet water fountain") is None
    uk_r = handle_online_research({"keyword": "pet water fountain", "marketplace": "UK", "mode": "online"}, amazon_crawler=amz, trends_provider=trd)
    assert uk_r["status"] == "stop"

    # 5) 换关键词重新采集，失败不缓存
    http_calls["fail_next"] = True
    fail_r = handle_online_research({"keyword": "dog bed", "marketplace": "US", "mode": "online"}, amazon_crawler=amz, trends_provider=trd)
    assert fail_r["status"] == "error"
    assert cache.get("amazon", "US", "dog bed") is None
    http_calls["fail_next"] = False
    ok_r = handle_online_research({"keyword": "dog bed", "marketplace": "US", "mode": "online"}, amazon_crawler=amz, trends_provider=trd)
    assert http_calls["amazon"] == 3  # 1(fountain) + 1(dog bed fail) + 1(dog bed ok)
    assert ok_r["data"]["sources"][0]["cached"] is False

    # 6) TTL 过期后重新采集
    clock.now += 61.0
    exp_r = handle_online_research({"keyword": "pet water fountain", "marketplace": "US", "mode": "online"}, amazon_crawler=amz, trends_provider=trd)
    assert http_calls["amazon"] == 4
    assert exp_r["data"]["sources"][0]["cached"] is False
    assert exp_r["data"]["sources"][1]["cached"] is True  # trends TTL=120 未过期

    # 7) 跨会话导出与历史隔离
    rid = web_services._store_online_result(r1, "session-A")
    with pytest.raises(web_services.ApiError) as exc_info:
        web_services._get_online_result(rid, "session-B")
    assert exc_info.value.status == 404
    assert web_services._get_online_result(rid, "session-A")["data"]["keyword"] == "pet water fountain"


def test_acc023_session_cache_error_no_reuse_and_ttl_expiry(tmp_path: Path, monkeypatch):
    """04-B-13-6：失败结果（503）不得复用；TTL 过期后同会话必须重查；保留有效期内命中、429 冷却及会话/维度隔离。"""
    import ecommerce_agent_platform.context.product_research.online_controls as online_controls

    clock = _FakeClock()
    cache = OnlineResearchCache(
        db_path=tmp_path / "sess_cache.sqlite3",
        ttls={"amazon": 60, "google_trends": 120},
        wall_clock=clock,
    )
    limiter = SourceRateLimiter({"amazon": 0.0, "google_trends": 0.0}, clock=clock, sleeper=clock.sleep)
    monkeypatch.setattr(online_controls, "get_default_cache", lambda: cache)

    state = {"amz_503": True, "trd_429": False, "price_cents": 2999}
    http_calls = {"amazon": 0, "trends": 0}

    def fake_opener(request, timeout=15.0):
        url = request.full_url
        if "amazon." in url:
            http_calls["amazon"] += 1
            if state["amz_503"]:
                raise urllib.error.HTTPError(url, 503, "Unavailable", {}, io.BytesIO(b""))
            cents = state["price_cents"]
            html = _FAKE_AMAZON_HTML.replace("29<span class=\"a-price-decimal\">.</span></span><span class=\"a-price-fraction\">99</span>", f"{cents // 100}<span class=\"a-price-decimal\">.</span></span><span class=\"a-price-fraction\">{cents % 100:02d}</span>")
            return _FakeResp(html, 200, url)
        http_calls["trends"] += 1
        if state["trd_429"]:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "120"}, io.BytesIO(b""))
        if "explore" in url:
            body = ")]}'\n" + json.dumps({"widgets": [{"id": "TIMESERIES", "token": "tok", "request": {"q": "x"}}]})
            return _FakeResp(body, 200, url)
        body = ")]}'\n" + json.dumps({"default": {"timelineData": [{"time": "1735689600", "value": [60]}]}})
        return _FakeResp(body, 200, url)

    real_handle = handle_online_research

    def wired_handle(payload, amazon_crawler=None, trends_provider=None):
        return real_handle(
            payload,
            amazon_crawler=providers.AmazonSearchCrawler(rate_limiter=limiter, cache=cache, opener=fake_opener),
            trends_provider=providers.GoogleTrendsProvider(rate_limiter=limiter, cache=cache, opener=fake_opener),
        )

    monkeypatch.setattr(
        "ecommerce_agent_platform.interface.web.research_online.handle_online_research",
        wired_handle,
    )

    disp = AgentToolDispatcher()
    # 1) 首次竞品查询 503 -> 失败不得写入会话缓存；接口恢复后同会话重查应成功
    out_503 = disp.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"},
        mode="online",
        simulation_selected=False,
        conversation_scope="conv-A",
    )
    assert out_503.status == "error"
    assert http_calls["amazon"] == 1
    assert disp.latest_online_research("conv-A") is None

    state["amz_503"] = False
    out_ok1 = disp.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"},
        mode="online",
        simulation_selected=False,
        conversation_scope="conv-A",
    )
    assert out_ok1.status == "success"
    assert out_ok1.sources[0]["reused_session_result"] is False
    assert http_calls["amazon"] == 2
    ts_first = out_ok1.sources[0]["updated_at"]

    # 2) TTL 内同会话同维度命中会话缓存，零新增请求，保留原 collected_at
    clock.now += 30.0
    out_hit = disp.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"},
        mode="online",
        simulation_selected=False,
        conversation_scope="conv-A",
    )
    assert out_hit.status == "success"
    assert out_hit.sources[0]["reused_session_result"] is True
    assert out_hit.sources[0]["updated_at"] == ts_first
    assert http_calls["amazon"] == 2

    # 3) 跨会话隔离 & 不同维度隔离
    out_other_sess = disp.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"},
        mode="online",
        simulation_selected=False,
        conversation_scope="conv-B",
    )
    assert out_other_sess.sources[0]["reused_session_result"] is False
    assert http_calls["amazon"] == 2  # 命中底层 SQLite cache
    assert out_other_sess.sources[0]["cached"] is True

    state["trd_429"] = True
    out_trend_429 = disp.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US", "dimension": "trend"},
        mode="online",
        simulation_selected=False,
        conversation_scope="conv-A",
    )
    assert out_trend_429.status == "error"
    assert out_trend_429.sources[0]["http_status"] == 429
    # 429 冷却保护：立即重查趋势仍被冷却拦截，不新增 HTTP 请求
    trd_calls_after_429 = http_calls["trends"]
    out_trend_cd = disp.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US", "dimension": "trend"},
        mode="online",
        simulation_selected=False,
        conversation_scope="conv-A",
    )
    assert out_trend_cd.status == "error"
    assert http_calls["trends"] == trd_calls_after_429

    # 4) 底层缓存 TTL 过期后，同会话不得继续复用过期数据，必须重新请求并拿到新值
    state["price_cents"] = 3999
    clock.now += 31.0  # 累计 +61s > amazon TTL(60s)
    out_expired = disp.dispatch(
        "agent_product_research",
        {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"},
        mode="online",
        simulation_selected=False,
        conversation_scope="conv-A",
    )
    assert out_expired.status == "success"
    assert out_expired.sources[0]["reused_session_result"] is False
    assert out_expired.sources[0]["cached"] is False
    assert http_calls["amazon"] == 3
    assert out_expired.result["data"]["candidates"][0]["price"] == "39.99"


def test_acc023_multi_session_cache_expiry_sync(tmp_path: Path, monkeypatch):
    """04-B-13-7：B 在 t=50 命中缓存须继承 t=0 的原始过期时刻；t=61 A 重采 39.99 后 B 再查须得 39.99 且无第三次网络采集。"""
    import ecommerce_agent_platform.context.product_research.online_controls as online_controls

    clock = _FakeClock()
    t0 = clock.now
    cache = OnlineResearchCache(
        db_path=tmp_path / "sync_cache.sqlite3",
        ttls={"amazon": 60, "google_trends": 120},
        wall_clock=clock,
    )
    limiter = SourceRateLimiter({"amazon": 0.0, "google_trends": 0.0}, clock=clock, sleeper=clock.sleep)
    monkeypatch.setattr(online_controls, "get_default_cache", lambda: cache)

    state = {"price_cents": 2999}
    http_calls = {"amazon": 0}

    def fake_opener(request, timeout=15.0):
        url = request.full_url
        http_calls["amazon"] += 1
        cents = state["price_cents"]
        html = _FAKE_AMAZON_HTML.replace(
            '29<span class="a-price-decimal">.</span></span><span class="a-price-fraction">99</span>',
            f'{cents // 100}<span class="a-price-decimal">.</span></span><span class="a-price-fraction">{cents % 100:02d}</span>',
        )
        return _FakeResp(html, 200, url)

    real_handle = handle_online_research

    def wired_handle(payload, amazon_crawler=None, trends_provider=None):
        return real_handle(
            payload,
            amazon_crawler=providers.AmazonSearchCrawler(rate_limiter=limiter, cache=cache, opener=fake_opener),
            trends_provider=providers.GoogleTrendsProvider(rate_limiter=limiter, cache=cache, opener=fake_opener),
        )

    monkeypatch.setattr(
        "ecommerce_agent_platform.interface.web.research_online.handle_online_research",
        wired_handle,
    )

    disp = AgentToolDispatcher()
    # t=0: A 首次采集 29.99
    a0 = disp.dispatch("agent_product_research", {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"}, mode="online", simulation_selected=False, conversation_scope="conv-A")
    assert a0.result["data"]["candidates"][0]["price"] == "29.99"
    assert http_calls["amazon"] == 1

    # t=50: B 命中底层缓存 29.99（须继承 t=0+60 的有效期）
    clock.now = t0 + 50.0
    b50 = disp.dispatch("agent_product_research", {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"}, mode="online", simulation_selected=False, conversation_scope="conv-B")
    assert b50.result["data"]["candidates"][0]["price"] == "29.99"
    assert b50.sources[0]["cached"] is True
    assert b50.sources[0]["reused_session_result"] is False
    assert http_calls["amazon"] == 1

    # t=61: A 过期重采 39.99（第 2 次网络采集）
    state["price_cents"] = 3999
    clock.now = t0 + 61.0
    a61 = disp.dispatch("agent_product_research", {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"}, mode="online", simulation_selected=False, conversation_scope="conv-A")
    assert a61.result["data"]["candidates"][0]["price"] == "39.99"
    assert a61.sources[0]["reused_session_result"] is False
    assert a61.sources[0]["cached"] is False
    assert http_calls["amazon"] == 2

    # t=61: B 再查须取得更新后的 39.99，且复用底层缓存不产生第 3 次网络采集
    b61 = disp.dispatch("agent_product_research", {"keyword": "pet water fountain", "marketplace": "US", "dimension": "competitors"}, mode="online", simulation_selected=False, conversation_scope="conv-B")
    assert b61.result["data"]["candidates"][0]["price"] == "39.99"
    assert b61.sources[0]["reused_session_result"] is False
    assert b61.sources[0]["cached"] is True
    assert http_calls["amazon"] == 2


# ---------------------------------------------------------------- ACC-017
def test_acc017_role_matrix_forged_auth_and_non_course_boundary(tmp_path: Path):
    db = tmp_path / "perm.sqlite3"
    # 未指定 --course-db 却指定 --course-role 必须拒绝启动
    with pytest.raises(ValueError, match="course-db"):
        web_server.main(["--course-role", "viewer"])

    # 未启用课程库时显式标注 auth_mode=demo_unauthenticated_memory
    with _web_server(db=None) as (_port, req):
        st_h, health = req("GET", "/api/health")
        assert st_h == 200
        assert health["course_auth_enforced"] is False
        assert health["auth_mode"] == "demo_unauthenticated_memory"
        st_s, state = req("GET", "/api/supply-chain/state")
        assert st_s == 200 and state["course_auth_enforced"] is False

    # 课程库 reviewer：伪造授权/错误角色一律 403 PermissionDenied，合法批准+模拟执行成功
    with _web_server(db=db, role="reviewer") as (_port, req):
        _, rep = req("POST", "/api/supply-chain/replenishment", {"sku": "white", "budget_cny": "4000"})
        _, built = req("POST", "/api/supply-chain/purchase-orders", {"run_id": rep["run_id"], "supplier_id": "SUP-STD-01"})
        aid = built["order"]["approval_id"]
        for bad in (
            {"actor_role": "finance"},
            {"actor_role": "director"},
            {"authorized": False},
            {"authorized": "true"},
            {"authorized": 1},
            {"authorized": "false"},
        ):
            st, res = req("POST", "/api/supply-chain/approvals/decide", {"approval_id": aid, "action": "approve", "note": "x", **bad})
            assert st == 403 and res["error"] == "PermissionDenied"
        _, st_mid = req("GET", "/api/supply-chain/state")
        assert st_mid["orders"][0]["state"] == "PENDING"
        assert st_mid["orders"][0]["erp_receipt"] is None

        st_ok, ok_res = req("POST", "/api/supply-chain/approvals/decide", {"approval_id": aid, "action": "approve", "note": "合规"})
        assert st_ok == 200 and ok_res["order"]["state"] == "APPROVED"
        st_ex, ex_res = req("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
        assert st_ex == 200 and ex_res["erp_receipt"]["po_id"] == "SIM-PO-0001"
        assert st_mid["course_auth_enforced"] is True and st_mid["course_role"] == "reviewer"

    # viewer 与 finance：全部越权操作 403 PermissionDenied（含 viewer 禁止创建运行批次）
    for denied_role in ("viewer", "finance"):
        with _web_server(db=db, role=denied_role) as (_port, req):
            _, before_state = req("GET", "/api/supply-chain/state")
            _, before_arch = req("GET", "/api/course/archive")
            st_rep, res_rep = req("POST", "/api/supply-chain/replenishment", {"sku": "white", "budget_cny": "4000"})
            assert st_rep == 403 and res_rep["error"] == "PermissionDenied"
            st_po, res_po = req("POST", "/api/supply-chain/purchase-orders", {"run_id": "REQ-0001", "supplier_id": "SUP-STD-01"})
            assert st_po == 403 and res_po["error"] == "PermissionDenied"
            st_rst, res_rst = req("POST", "/api/supply-chain/reset", {})
            assert st_rst == 403 and res_rst["error"] == "PermissionDenied"
            st_ex2, res_ex2 = req("POST", "/api/supply-chain/erp/execute", {"approval_id": "SIM-APR-0001"})
            assert st_ex2 == 403 and res_ex2["error"] == "PermissionDenied"
            _, after_state = req("GET", "/api/supply-chain/state")
            _, after_arch = req("GET", "/api/course/archive")
            assert after_state["orders"] == before_state["orders"]
            assert after_arch["total"] == before_arch["total"]

    # purchase_manager 不得审批广告实验（advertising_owner）
    with _web_server(db=db, role="purchase_manager") as (_port, req):
        st_ad, res_ad = req("POST", "/api/course/experiment", {"mode": "mock", "currency": "USD", "window": 7, "action": "submit"})
        assert st_ad == 403 and res_ad["error"] == "PermissionDenied"


def test_acc017_fr036_planner_buyer_viewer_matrix(tmp_path: Path):
    """04-B-13-8：落实 FR-036（planner: run+resume；buyer: 仅 run；viewer: 只读禁止创建运行批次）。"""
    db = tmp_path / "fr036.sqlite3"

    # 1) viewer：只读，禁止创建运行批次 / 提交 / 审批 / 续跑，状态与归档零变化
    with _web_server(db=db, role="viewer") as (_port, req):
        assert req("GET", "/api/supply-chain/state")[0] == 200
        assert req("POST", "/api/supply-chain/suppliers", {"sku_key": "store-A_T恤_白_M"})[0] == 200
        assert req("POST", "/api/supply-chain/cases", {"mode": "mock"})[0] == 200
        before_arch = req("GET", "/api/course/archive")[1]["total"]
        for path, body in (
            ("/api/supply-chain/replenishment", {"sku": "white", "budget_cny": "4000"}),
            ("/api/supply-chain/purchase-orders", {"run_id": "REQ-0001", "supplier_id": "SUP-STD-01"}),
            ("/api/supply-chain/drafts", {"run_id": "REQ-0001", "supplier_id": "SUP-STD-01"}),
            ("/api/supply-chain/approvals/decide", {"approval_id": "SIM-APR-0001", "action": "approve"}),
            ("/api/supply-chain/erp/execute", {"approval_id": "SIM-APR-0001"}),
            ("/api/supply-chain/reset", {}),
        ):
            st, res = req("POST", path, body)
            assert st == 403 and res["error"] == "PermissionDenied", (path, st, res)
        assert req("GET", "/api/course/archive")[1]["total"] == before_arch
        assert req("GET", "/api/supply-chain/state")[1]["orders"] == []

    # 2) buyer：仅允许 run（试算 + 创建/提交草稿）；禁止审批与 resume（erp/execute）
    with _web_server(db=db, role="buyer") as (_port, req):
        st_rep, rep = req("POST", "/api/supply-chain/replenishment", {"sku": "white", "budget_cny": "4000"})
        assert st_rep == 200
        st_po, built = req("POST", "/api/supply-chain/purchase-orders", {"run_id": rep["run_id"], "supplier_id": "SUP-STD-01"})
        assert st_po == 200
        aid = built["order"]["approval_id"]
        assert built["order"]["state"] == "PENDING"
        # 禁止审批
        st_dec, res_dec = req("POST", "/api/supply-chain/approvals/decide", {"approval_id": aid, "action": "approve"})
        assert st_dec == 403 and res_dec["error"] == "PermissionDenied"
        # 禁止 resume（即使已伪造 authorized=True）
        st_ex, res_ex = req("POST", "/api/supply-chain/erp/execute", {"approval_id": aid, "authorized": True})
        assert st_ex == 403 and res_ex["error"] == "PermissionDenied"
        # 禁止 reset / 广告实验审批
        assert req("POST", "/api/supply-chain/reset", {})[0] == 403
        assert req("POST", "/api/course/experiment", {"mode": "mock", "currency": "USD", "window": 7, "action": "submit"})[0] == 403
        ord_now = req("GET", "/api/supply-chain/state")[1]["orders"][0]
        assert ord_now["state"] == "PENDING" and ord_now["erp_receipt"] is None

    # 3) planner：允许 run + resume（仅审批通过后可续跑模拟 ERP），禁止越权审批/重置
    with web_server.make_server("127.0.0.1", 0, course_db=db, course_role="planner") as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body: dict[str, Any] | None = None):
            data = None if body is None else json.dumps(body).encode("utf-8")
            r = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}{path}",
                data=data,
                headers={"Content-Type": "application/json"},
                method=method,
            )
            try:
                resp = opener.open(r, timeout=10)
            except urllib.error.HTTPError as exc:
                resp = exc
            with resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            st_rep, rep = call("POST", "/api/supply-chain/replenishment", {"sku": "white", "budget_cny": "4000"})
            assert st_rep == 200
            st_po, built = call("POST", "/api/supply-chain/purchase-orders", {"run_id": rep["run_id"], "supplier_id": "SUP-STD-01"})
            assert st_po == 200
            aid = built["order"]["approval_id"]
            assert built["order"]["state"] == "PENDING"

            # planner 不得越权审批
            st_dec, res_dec = call("POST", "/api/supply-chain/approvals/decide", {"approval_id": aid, "action": "approve"})
            assert st_dec == 403 and res_dec["error"] == "PermissionDenied"
            # planner 不得 reset / 广告实验审批
            assert call("POST", "/api/supply-chain/reset", {})[0] == 403
            assert call("POST", "/api/course/experiment", {"mode": "mock", "currency": "USD", "window": 7, "action": "submit"})[0] == 403

            # PENDING 状态下 resume 必须被阻断（不得写模拟 ERP 回执）
            st_pend, res_pend = call("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
            assert st_pend == 200 and res_pend["status"] == "stop" and res_pend["erp_receipt"] is None
            assert call("GET", "/api/supply-chain/state")[1]["orders"][0]["state"] == "PENDING"

            # 经合法审批角色批准后，planner 执行 resume 续跑模拟 ERP 成功
            rec = srv.workspace.supply.workflow._control_plane.get_approval_record(aid)
            srv.workspace.supply.decide({"approval_id": aid, "action": "approve", "actor_role": rec.next_required_role, "note": "合法批准"})
            st_ok, res_ok = call("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
            assert st_ok == 200 and res_ok["status"] == "ok" and res_ok["erp_receipt"]["po_id"] == "SIM-PO-0001"
        finally:
            srv.shutdown()
            thread.join()


def test_acc017_cross_server_shared_course_db_http_flow(tmp_path: Path):
    """04-B-13-9：两个独立 HTTP 服务（planner 与 purchase_manager）共用同一 course-db 完成审批与幂等续跑。"""
    db = tmp_path / "shared_cross_role.sqlite3"
    with _web_server(db=db, role="planner") as (_port_a, req_planner), \
         _web_server(db=db, role="purchase_manager") as (_port_b, req_pm):
        # 1) planner 通过 HTTP 创建待审批采购单
        st_rep, rep = req_planner("POST", "/api/supply-chain/replenishment", {"sku": "white", "budget_cny": "4000"})
        assert st_rep == 200
        st_po, built = req_planner("POST", "/api/supply-chain/purchase-orders", {"run_id": rep["run_id"], "supplier_id": "SUP-STD-01"})
        assert st_po == 200
        aid = built["order"]["approval_id"]
        assert built["order"]["state"] == "PENDING"

        # planner 越权审批必须 403；PENDING 续跑必须被阻断
        st_p_dec, res_p_dec = req_planner("POST", "/api/supply-chain/approvals/decide", {"approval_id": aid, "action": "approve"})
        assert st_p_dec == 403 and res_p_dec["error"] == "PermissionDenied"
        st_p_stop, res_p_stop = req_planner("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
        assert st_p_stop == 200 and res_p_stop["status"] == "stop" and res_p_stop["erp_receipt"] is None

        # 2) purchase_manager 通过 HTTP 读取并批准同一单据（不调用任何内部方法）
        st_b_state, b_state = req_pm("GET", "/api/supply-chain/state")
        assert st_b_state == 200
        assert len(b_state["orders"]) == 1
        assert b_state["orders"][0]["approval_id"] == aid
        assert b_state["orders"][0]["state"] == "PENDING"

        st_b_app, b_app = req_pm("POST", "/api/supply-chain/approvals/decide", {"approval_id": aid, "action": "approve", "note": "cross-server-secret-note"})
        assert st_b_app == 200 and b_app["order"]["state"] == "APPROVED"

        # 自由文本审批备注不得落入 archive 存档
        st_arch, arch = req_pm("GET", "/api/course/archive")
        assert st_arch == 200 and "cross-server-secret-note" not in json.dumps(arch, ensure_ascii=False)

        # 3) planner 通过 HTTP 续跑，获得模拟 PO 回执
        st_res, res_exec = req_planner("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
        assert st_res == 200 and res_exec["status"] == "ok"
        po_id = res_exec["erp_receipt"]["po_id"]
        orig_occurred_at = res_exec["erp_receipt"]["occurred_at"]
        orig_ordered_on = res_exec["order"]["arrival"]["ordered_on"]
        orig_eta = res_exec["order"]["arrival"]["eta"]
        assert po_id == "SIM-PO-0001"

        # 4) 重复执行不得生成第二张采购单，且回执时间、下单日、ETA 保持完全一致
        import time as _time
        _time.sleep(0.05)
        st_dup_a, dup_a = req_planner("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
        st_dup_b, dup_b = req_pm("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
        assert st_dup_a == 200 and dup_a["erp_receipt"]["po_id"] == po_id
        assert st_dup_b == 200 and dup_b["erp_receipt"]["po_id"] == po_id
        assert dup_a["erp_receipt"]["occurred_at"] == orig_occurred_at
        assert dup_b["erp_receipt"]["occurred_at"] == orig_occurred_at
        assert dup_b["order"]["arrival"]["ordered_on"] == orig_ordered_on
        assert dup_b["order"]["arrival"]["eta"] == orig_eta

        _, final_a = req_planner("GET", "/api/supply-chain/state")
        _, final_b = req_pm("GET", "/api/supply-chain/state")
        assert len(final_a["orders"]) == 1 and len(final_b["orders"]) == 1
        assert final_a["orders"][0]["erp_receipt"]["po_id"] == po_id
        assert final_b["orders"][0]["erp_receipt"]["po_id"] == po_id
        assert final_a["orders"][0]["erp_receipt"]["occurred_at"] == orig_occurred_at
        assert final_b["orders"][0]["erp_receipt"]["occurred_at"] == orig_occurred_at

    # 5) 04-B-13-11：新进程重启回放并再次重复执行，回执时间、下单日、ETA 仍零漂移
    _time.sleep(0.05)
    with _web_server(db=db, role="planner") as (_port_c, req_restarted):
        _, st_c = req_restarted("GET", "/api/supply-chain/state")
        assert len(st_c["orders"]) == 1
        assert st_c["orders"][0]["erp_receipt"]["po_id"] == po_id
        assert st_c["orders"][0]["erp_receipt"]["occurred_at"] == orig_occurred_at
        assert st_c["orders"][0]["arrival"]["ordered_on"] == orig_ordered_on
        assert st_c["orders"][0]["arrival"]["eta"] == orig_eta
        st_dup_c, dup_c = req_restarted("POST", "/api/supply-chain/erp/execute", {"approval_id": aid})
        assert st_dup_c == 200
        assert dup_c["erp_receipt"]["po_id"] == po_id
        assert dup_c["erp_receipt"]["occurred_at"] == orig_occurred_at
        assert dup_c["order"]["arrival"]["ordered_on"] == orig_ordered_on
        assert dup_c["order"]["arrival"]["eta"] == orig_eta


def test_acc017_concurrent_two_process_replenishment_no_collision(tmp_path: Path):
    """04-B-13-10：双独立进程并发试算（白4000 vs 白6000、白240 vs 红72）连测三轮不串单、重启后保持一致。"""
    import concurrent.futures

    env = dict(os.environ, PYTHONPATH=str(SRC))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start_proc(db_path: Path, role: str):
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-c",
             "import sys; from ecommerce_agent_platform.interface.web.server import make_server; "
             "s = make_server('127.0.0.1', 0, course_db=sys.argv[1], course_role=sys.argv[2]); "
             "print(s.server_port, flush=True); s.serve_forever()",
             str(db_path), role],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        port_line = proc.stdout.readline().strip()
        assert port_line.isdigit(), f"failed to start {role}: {proc.stderr.read()}"
        return proc, int(port_line)

    def stop_proc(proc):
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def http_call(port: int, method: str, path: str, body: dict[str, Any] | None = None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        r = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=data,
            headers={"Content-Type": "application/json"}, method=method,
        )
        try:
            resp = opener.open(r, timeout=15)
        except urllib.error.HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    # A) 连续三轮：white(4000 超预算) 与 white(6000 未超预算) 屏障并发试算 + 按原编号并发建单 + 重启核对
    for round_idx in range(1, 4):
        db = tmp_path / f"concurrent_budget_r{round_idx}.sqlite3"
        pa, port_a = start_proc(db, "planner")
        pb, port_b = start_proc(db, "purchase_manager")
        try:
            barrier = threading.Barrier(2)

            def post_rep(port: int, sku: str, budget: str):
                barrier.wait(timeout=10)
                return http_call(port, "POST", "/api/supply-chain/replenishment", {"sku": sku, "budget_cny": budget})

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(post_rep, port_a, "white", "4000")
                fb = pool.submit(post_rep, port_b, "white", "6000")
                (sa, ra), (sb, rb) = fa.result(), fb.result()

            assert sa == 200 and sb == 200
            assert ra["run_id"] != rb["run_id"], f"round {round_idx}: collided {ra['run_id']}"
            assert {ra["run_id"], rb["run_id"]} == {"REQ-0001", "REQ-0002"}

            barrier2 = threading.Barrier(2)

            def post_po(port: int, run_id: str):
                barrier2.wait(timeout=10)
                return http_call(port, "POST", "/api/supply-chain/purchase-orders", {"run_id": run_id, "supplier_id": "SUP-STD-01"})

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa2 = pool.submit(post_po, port_a, ra["run_id"])
                fb2 = pool.submit(post_po, port_b, rb["run_id"])
                (sa2, oa), (sb2, ob) = fa2.result(), fb2.result()

            assert sa2 == 200 and sb2 == 200
            assert oa["order"]["approval_id"] != ob["order"]["approval_id"]
            assert oa["order"]["run_id"] == ra["run_id"]
            assert ob["order"]["run_id"] == rb["run_id"]

            for port in (port_a, port_b):
                _, st = http_call(port, "GET", "/api/supply-chain/state")
                by_run = {o["run_id"]: o for o in st["orders"]}
                assert len(by_run) == 2
                o_4000 = by_run[ra["run_id"]]
                o_6000 = by_run[rb["run_id"]]
                assert o_4000["total_amount_cny"] == "4800.00" and o_4000["budget_cny"] == "4000" and o_4000["over_budget"] is True
                assert o_6000["total_amount_cny"] == "4800.00" and o_6000["budget_cny"] == "6000" and o_6000["over_budget"] is False
        finally:
            stop_proc(pa)
            stop_proc(pb)

        # 重启后核对对应关系不变
        pr, port_r = start_proc(db, "viewer")
        try:
            _, st_r = http_call(port_r, "GET", "/api/supply-chain/state")
            by_run_r = {o["run_id"]: o for o in st_r["orders"]}
            assert len(by_run_r) == 2
            assert by_run_r[ra["run_id"]]["budget_cny"] == "4000" and by_run_r[ra["run_id"]]["over_budget"] is True
            assert by_run_r[rb["run_id"]]["budget_cny"] == "6000" and by_run_r[rb["run_id"]]["over_budget"] is False
        finally:
            stop_proc(pr)

    # B) 连续三轮：white(240件) 与 red(72件) 屏障并发试算
    for round_idx in range(1, 4):
        db = tmp_path / f"concurrent_sku_r{round_idx}.sqlite3"
        pa, port_a = start_proc(db, "planner")
        pb, port_b = start_proc(db, "purchase_manager")
        try:
            barrier = threading.Barrier(2)

            def post_sku(port: int, sku: str, budget: str):
                barrier.wait(timeout=10)
                return http_call(port, "POST", "/api/supply-chain/replenishment", {"sku": sku, "budget_cny": budget})

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(post_sku, port_a, "white", "10000")
                fb = pool.submit(post_sku, port_b, "red", "10000")
                (sa, ra), (sb, rb) = fa.result(), fb.result()

            assert sa == 200 and sb == 200
            assert ra["run_id"] != rb["run_id"]
            assert ra["calculation"]["suggested_qty"] == 240 and rb["calculation"]["suggested_qty"] == 72
        finally:
            stop_proc(pa)
            stop_proc(pb)
