"""PR-01/PR-02 返修回归（Codex 独立功能测试，集成提交 3e9a9c0）。

PR-01：费用空白/非法不得按 0 兜底高估利润；明确填 0 合法；修正后恢复。
PR-02：更换关键词/站点不得串用 pet water fountain 演示数据；未命中标待核实。
"""
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import pytest

from ecommerce_agent_platform.context.product_research import (
    Money, ResearchInput, calculate_profit, collect_sources, export_markdown, run_research,
)

PAGE = ROOT / "src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py"
DIMS = {"市场需求": Decimal(80), "趋势": Decimal(70), "竞争": Decimal(65),
        "利润": Decimal(75), "供应链": Decimal(70)}
BASE = dict(marketplace="US", online=False,
            sale_price=Money.from_string("30.00", "USD"),
            target_profit=Money.from_string("6.00", "USD"),
            actual_quote=Money.from_string("8.00", "USD"),
            dimension_scores=DIMS)


def _profit(fees):
    return calculate_profit(BASE["sale_price"], BASE["target_profit"], fees, BASE["actual_quote"])


# ---------- PR-01 单元 ----------
@pytest.mark.parametrize("fees", [{}, None, {"其他费用": None}])
def test_pr01_missing_or_invalid_fees_block_profit(fees):
    r = _profit(fees)
    assert r.status == "pending_verification"
    assert r.fees_total is None and r.max_purchase_price is None
    assert r.net_profit is None and r.profit_margin is None  # 不输出 22 的确定利润
    assert any("费用" in m for m in r.missing)


def test_pr01_explicit_zero_fee_is_legal():
    r = _profit({"其他费用": Money.from_string("0.00", "USD")})
    assert r.status == "ok"
    assert r.net_profit.display() == "22.00 USD"  # 30-8-0，明确填 0 才合法


def test_pr01_fix_fees_recovers_profit_and_recommendation():
    bad = run_research(ResearchInput(keyword="pet water fountain",
                                     fees={"其他费用": None}, **BASE))
    assert bad.profit.status == "pending_verification" and bad.profit.net_profit is None
    assert bad.steps[6].status == "pending_verification"
    assert bad.steps[8].status == "pending_verification"
    assert bad.recommendation == "待核实"  # 不输出依赖利润的确定建议
    assert bad.score.total == Decimal("72.75")  # 总分可保留展示
    good = run_research(ResearchInput(
        keyword="pet water fountain",
        fees={"其他费用": Money.from_string("15.00", "USD")}, **BASE))
    assert good.profit.net_profit.display() == "7.00 USD"
    assert good.recommendation == "谨慎"  # 修正恢复


# ---------- PR-02 单元/集成 ----------
def test_pr02_unmatched_keyword_offline_no_demo_data():
    r = run_research(ResearchInput(keyword="wireless keyboard",
                                   fees={"其他费用": Money.from_string("15.00", "USD")}, **BASE))
    assert r.candidates == [] and r.trend.points == [] and r.trend.direction is None
    assert r.contains_simulated is False
    assert all(s.mode == "未命中" and s.status == "pending_verification" for s in r.statuses)
    assert all("未命中演示样例" in (s.failure_reason or "") for s in r.statuses)
    # extras 各步待核实，不串用饮水机类目/评论/供应商
    for idx in (2, 4, 5, 7):
        assert r.steps[idx].status == "pending_verification"
    md = export_markdown(r)
    assert "B0DEMO" not in md and "DemoPaws" not in md
    assert "wireless keyboard" in md


def test_pr02_cross_marketplace_unmatched():
    r = collect_sources("pet water fountain", marketplace="UK", online=False)
    assert r["candidates"] == [] and r["trend"].points == []
    assert r["contains_simulated"] is False
    assert "未命中" in r["overall_label"]


def test_pr02_demo_keyword_normalization_still_matches():
    r = collect_sources("  Pet   Water Fountain ", marketplace="us", online=False)
    assert r["candidates"] and r["trend"].points
    assert r["contains_simulated"] is True and r["overall_label"] == "含模拟"


class _DownAmazon:
    last_error = "Amazon HTTP 503，已停止该源"

    def search(self, keyword, marketplace="US", limit=10):
        return []


class _OKTrends:
    last_error = None

    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return {"keyword": keyword, "direction": "平稳", "growth": "0.01",
                "data": [{"date": f"2026-{m:02d}-01", "value": 50} for m in range(1, 13)],
                "peak_months": [{"month": "2026-01", "value": 50}],
                "collected_at": "2026-12-26T10:00:00+08:00"}


class _DownTrends:
    last_error = "Google Trends HTTP 429（可能限流），已停止该源"

    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return None


def test_pr02_online_single_source_failure_unmatched_no_mix():
    r = collect_sources("wireless keyboard", online=True,
                        amazon_crawler=_DownAmazon(), trends_provider=_OKTrends())
    assert r["candidates"] == []          # Amazon 在线失败不填模拟/不串用演示竞品
    assert len(r["trend"].points) == 12   # Trends 真实数据保留
    assert r["contains_simulated"] is False


def test_pr02_online_both_fail_unmatched_no_mix():
    r = collect_sources("wireless keyboard", online=True,
                        amazon_crawler=_DownAmazon(), trends_provider=_DownTrends())
    assert r["candidates"] == [] and r["trend"].points == []
    assert r["contains_simulated"] is False
    # 三期口径：在线双源失败标「失败」error，不再标未命中/不切模拟
    assert all(s.mode == "失败" and s.status == "error" for s in r["statuses"])


# ---------- PR-01/PR-02 页面 AppTest ----------
def _run_page(fee_text=None, keyword=None):
    st_testing = pytest.importorskip("streamlit.testing.v1")
    at = st_testing.AppTest.from_file(str(PAGE), default_timeout=60).run()
    assert not at.exception, [str(e.value) for e in at.exception]
    if fee_text is not None:
        next(w for w in at.text_input if w.key == "pr_fees_total").set_value(fee_text)
    if keyword is not None:
        next(w for w in at.text_input if w.key == "pr_keyword").set_value(keyword)
    next(b for b in at.button if b.key == "pr_run").click().run()
    assert not at.exception, [str(e.value) for e in at.exception]
    return at


@pytest.mark.parametrize("fee_text", ["", "bad"])
def test_pr01_page_blank_or_invalid_fee_blocks(fee_text):
    at = _run_page(fee_text=fee_text)
    result = at.session_state["pr_result"]
    assert result.profit.status == "pending_verification"
    assert result.profit.net_profit is None
    assert result.recommendation == "待核实"
    texts = " ".join(str(getattr(e, "value", "")) for e in at.markdown)
    assert "22.00 USD" not in texts
    if fee_text == "bad":
        assert at.error  # 非法文本有明确错误提示


def test_pr01_page_explicit_zero_fee_legal():
    at = _run_page(fee_text="0")
    result = at.session_state["pr_result"]
    assert result.profit.status == "ok"
    assert result.profit.net_profit.display() == "22.00 USD"


def test_pr02_page_unmatched_keyword_prompt():
    at = _run_page(keyword="wireless keyboard")
    result = at.session_state["pr_result"]
    assert result.candidates == [] and result.trend.points == []
    texts = " ".join(str(getattr(e, "value", "")) for e in list(at.markdown) + list(at.error))
    assert "未命中演示样例" in texts and "pet water fountain" in texts
