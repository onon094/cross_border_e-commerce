"""三期在线选品集成测试：research_online 统一契约（离线 fake，不依赖外网）。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from ecommerce_agent_platform.interface.web.research_online import (
    handle_online_research,
)

FULL = {
    "keyword": "pet water fountain", "marketplace": "US", "mode": "online",
    "sale_price": "30.00", "target_profit": "6.00", "fees_total": "15.00",
    "actual_quote": "8.00",
    "dimension_scores": {"市场需求": "80", "趋势": "70", "竞争": "65",
                         "利润": "75", "供应链": "70"},
}


class OKAmazon:
    last_error = None
    def search(self, keyword, marketplace="US", limit=10):
        return [{"asin": "B0REAL0001", "title": "Real Fountain", "brand": "X",
                 "price_cents": 3000, "currency": "USD", "rating": "4.0",
                 "review_count": 10, "rank": 1,
                 "url": "https://www.amazon.com/dp/B0REAL0001",
                 "collected_at": "2026-12-26T10:00:00+08:00", "sku_key": None}]


class FailAmazon:
    last_error = "Amazon 触发验证码/robot check，已立即停止该源，不绕过验证码"
    def search(self, keyword, marketplace="US", limit=10):
        return []


class OKTrends:
    last_error = None
    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return {"keyword": keyword, "direction": "平稳", "growth": "0.01",
                "data": [{"date": f"2026-{m:02d}-01", "value": 50} for m in range(1, 13)],
                "peak_months": [{"month": "2026-01", "value": 50}],
                "collected_at": "2026-12-26T10:00:00+08:00"}


class FailTrends:
    last_error = "Google Trends HTTP 429（可能限流），已停止该源"
    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return None


def test_online_success_contract_no_simulated():
    r = handle_online_research(FULL, amazon_crawler=OKAmazon(),
                               trends_provider=OKTrends())
    assert r["status"] == "ok"
    assert r["meta"]["mode"] == "online"
    assert r["meta"]["completeness"] in ("complete", "partial")
    assert r["meta"]["updated_at"] and r["meta"]["source"].startswith("online:")
    assert r["data"]["contains_simulated"] is False
    assert r["data"]["candidates"][0]["asin"] == "B0REAL0001"
    assert r["data"]["profit"]["net_profit"] == "7.00 USD"
    assert r["data"]["recommendation"] == "谨慎"
    # 在线缺评论正文/供应商数据明确标缺失
    assert any("评论正文" in w for w in r["meta"]["warnings"])
    assert any("1688" in w for w in r["meta"]["warnings"])


def test_online_single_source_failure_partial_no_suggestion():
    r = handle_online_research(FULL, amazon_crawler=FailAmazon(),
                               trends_provider=OKTrends())
    assert r["status"] == "error" and r["meta"]["completeness"] == "partial"
    assert r["data"]["candidates"] == []              # 失败源不填模拟
    assert len(r["data"]["trend"]["data"]) == 12      # 真实源保留
    assert r["data"]["contains_simulated"] is False
    assert r["data"]["recommendation"] == "待核实"     # 不继续经营建议
    assert any("验证码" in w for w in r["meta"]["warnings"])


def test_online_both_fail_error_missing():
    r = handle_online_research(FULL, amazon_crawler=FailAmazon(),
                               trends_provider=FailTrends())
    assert r["status"] == "error" and r["meta"]["completeness"] == "missing"
    assert r["data"]["candidates"] == [] and r["data"]["trend"]["data"] == []
    assert r["data"]["recommendation"] == "待核实"
    assert r["data"]["contains_simulated"] is False


def test_online_unsupported_marketplace_stop():
    for mp in ("UK", "DE"):
        r = handle_online_research({**FULL, "marketplace": mp},
                                   amazon_crawler=OKAmazon(),
                                   trends_provider=OKTrends())
        assert r["status"] == "stop" and r["data"] is None
        assert r["meta"]["completeness"] == "missing"
        assert any("仅支持美国站" in w for w in r["meta"]["warnings"])


def test_mode_switch_mock_user_selected():
    r = handle_online_research({**FULL, "mode": "mock"})
    assert r["meta"]["mode"] == "mock"
    assert r["data"]["contains_simulated"] is True
    assert r["data"]["overall_label"] == "含模拟"
    assert r["data"]["recommendation"] == "谨慎"


def test_online_no_demo_defaults():
    # 不传售价/费用/报价/评分：利润与评分待核实，不用 30/15/8/默认分
    r = handle_online_research({"keyword": "wireless keyboard", "mode": "online"},
                               amazon_crawler=OKAmazon(),
                               trends_provider=OKTrends())
    assert r["status"] == "pending_verification"
    assert r["data"]["profit"]["status"] == "pending_verification"
    assert r["data"]["profit"]["net_profit"] is None
    assert r["data"]["score"]["total"] is None
    assert r["data"]["recommendation"] == "待核实"


def test_keyword_missing_error_no_default():
    r = handle_online_research({"mode": "online"})
    assert r["status"] == "error" and r["data"] is None
    assert any("不默认演示词" in w for w in r["meta"]["warnings"])


def test_unmatched_keyword_step9_no_cautious():
    # 未命中演示词 + 模拟模式 + 给了默认式评分：无市场证据不得给「谨慎」
    r = handle_online_research({**FULL, "keyword": "wireless keyboard",
                                "mode": "mock"})
    assert r["status"] == "pending_verification"
    assert r["data"]["recommendation"] == "待核实"
    step9 = r["data"]["steps"][8]
    assert step9["status"] == "pending_verification"
    assert any("无市场证据" in m for m in step9["missing"])
