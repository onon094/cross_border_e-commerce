"""04-B-8 二次返修：q6-q8 真实响应样例对照。

结构与关键值提取自 AGY 真实 /api/chat 完整 result_cards 响应样例
（04-B-8-AGY-完整result_cards响应样例.json，q6/q7/q8），仅保留
前端展示相关最小结构；样例原文件不提交仓库。
"""
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "src/ecommerce_agent_platform/interface/web/static/chat/chat.js"

AD_METRICS_Q6 = [["广告花费", "$101,081.93", "USD，当前筛选"],
                 ["广告销售额", "$421,174.48", "USD，归因销售"],
                 ["整体 ACOS", "24.00%", "花费 / 归因销售"],
                 ["ROAS", "4.17", "归因销售 / 花费"]]
GROUP = {"currency": "USD", "spend": "36516.74", "revenue": "152150.92",
         "acos": "0.2400034124013183752027263457", "roas": "4.166607424430548838696992119"}


def ad_card(metrics, period, source_count, reason="partial_pagination"):
    return {"title": "agent_advertising_operations", "status": "pending_verification",
            "reason_code": reason, "missing_fields": [],
            "meta": {"mode": "erp", "source": "erp:/api/v1/ad-traffic", "completeness": "partial"},
            "result": {"status": "pending_verification", "selected_group": GROUP,
                       "funnel": {"groups": [GROUP]}, "period": period,
                       "period_status": "has_data", "reason_code": reason,
                       "ad_report_summary": {"status": "pending_verification",
                                             "source": "erp:/api/v1/ad-report",
                                             "completeness": "complete",
                                             "source_count": source_count, "metrics": metrics}}}


def profit_card(sales_metrics, ad_metrics, period, sales_count, ad_count, sales_currencies):
    return {"title": "agent_profit_reconciliation", "status": "pending_verification",
            "reason_code": "overview_only_no_settlements",
            "missing_fields": ["ad_fee_attribution", "settlements"],
            "meta": {"mode": "erp", "source": "erp:sales_report+ad_report+exchange_rates",
                     "completeness": "partial"},
            "result": {"status": "pending_verification", "data": [], "period": period,
                       "period_status": "has_data",
                       "reason_code": "overview_only_no_settlements",
                       "comparison_detail": {"sales_vs_ad_comparable": len(sales_currencies) == 1,
                                             "sales_currencies": sales_currencies,
                                             "ad_currencies": ["USD"]},
                       "sales_report_summary": {"status": "ok", "source_count": sales_count,
                                                "metrics": sales_metrics},
                       "ad_report_summary": {"status": "pending_verification",
                                             "source_count": ad_count, "metrics": ad_metrics}}}


P2021 = {"start_date": "2021-09-17", "end_date": "2021-10-01", "store_name": "MIMI Apparel US", "currency": "USD"}
PAYLOADS = {
    # q6：广告汇总待核验 101,081.93，分组 spend 36516.74 不得当总额
    "q6": {"status": "pending_verification", "mode": "erp",
           "reply": "**2021-09-17 至 2021-10-01｜店铺：MIMI Apparel US｜币种：USD**\n\n**广告费用合计：$101,081.93**",
           "result_cards": [ad_card(AD_METRICS_Q6, P2021, 360)]},
    # q7：两卡 has_data + overview_only_no_settlements，不得显示期间无记录
    "q7": {"status": "pending_verification", "mode": "erp",
           "reply": "**期间：2021-09-17 至 2021-10-01**",
           "result_cards": [
               profit_card([["净销售额", "USD 518,575.27", "扣除退款"], ["订单量", "9031", "完整筛选结果"]],
                           [["广告花费", "$140,985.01", "USD，当前筛选"],
                            ["整体 ACOS", "24.00%", "花费 / 归因销售"], ["ROAS", "4.17", "归因销售 / 花费"]],
                           {**P2021, "store_name": None}, 9031, 720, ["USD"]),
               ad_card([["广告花费", "$140,985.01", "USD，当前筛选"]], {**P2021, "store_name": None}, 720)]},
    # q8：混币 has_data，不得显示无记录，须提示混币不可直接比较
    "q8": {"status": "pending_verification", "mode": "erp",
           "reply": "## 对比结论：2026-11-12 至 2026-11-18（全店铺）",
           "result_cards": [
               profit_card([["净销售额", "CNY 9,257,944.00 / USD 37,240.91", "分币种"]],
                           [["广告花费", "$27,796.78", "USD，当前筛选"],
                            ["整体 ACOS", "23.74%", "花费 / 归因销售"], ["ROAS", "4.21", "归因销售 / 花费"]],
                           {"start_date": "2026-11-12", "end_date": "2026-11-18", "currency": "USD"},
                           170, 192, ["CNY", "USD"])]},
    # q4 空窗：首句直接回答，不能只有日期
    "q4": {"status": "pending_verification", "mode": "erp",
           "reply": "**2026-12-21 至 2026-12-27（默认近 7 天）｜店铺范围：全部店铺**\n\n结论：该期间广告数据为空",
           "result_cards": [{"title": "agent_advertising_operations", "status": "pending_verification",
                             "reason_code": "ad_window_empty", "missing_fields": ["ad_report_window_empty"],
                             "meta": {"mode": "erp", "source": "erp:/api/v1/ad-traffic"},
                             "result": {"status": "pending_verification", "selected_group": None,
                                        "period": {"start_date": "2026-12-21", "end_date": "2026-12-27"},
                                        "period_status": "empty_window", "reason_code": "ad_window_empty",
                                        "ad_report_summary": {"status": "pending_verification", "source_count": 0,
                                                              "metrics": [["广告花费", "$0.00", "USD，当前筛选"]]}}}]},
}


def run_node():
    node = shutil.which("node")
    assert node, "需要 node"
    script = """
const fs=require('fs');
const api=require(process.argv[1]);
const payloads=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
const out={};
for(const [k,v] of Object.entries(payloads)) out[k]=api.businessSummary(v);
out._fmt={pct24:api.formatPercentValue('24.00%'),pctRatio:api.formatPercentValue('0.24'),
  pctPoints:api.formatPercentValue('24'),roas:api.formatRatioValue('4.1666074244'),
  money:api.formatMoneyText('$101081.93','USD，当前筛选')};
console.log(JSON.stringify(out));
"""
    tmp = ROOT / "tests/unit/_q6q8_payloads_tmp.json"
    tmp.write_text(json.dumps(PAYLOADS, ensure_ascii=False), encoding="utf-8")
    try:
        r = subprocess.run([node, "-e", script, str(JS), str(tmp)],
                           capture_output=True, text=True, timeout=30)
    finally:
        tmp.unlink(missing_ok=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_q6_ad_total_from_summary_not_group():
    out = run_node()["q6"]
    values = [m["value"] for m in out["metrics"]]
    # 整合前优化等价更新：首句已含汇总金额（待核验），指标卡不再重复同金额，
    # 总额仍只认汇总 101,081.93 且全主视图只出现一次。
    assert "USD 101,081.93（待核验）" in out["conclusion"]
    assert not any("101,081.93" in v for v in values)
    assert not any("36,516" in v or "36516" in v for v in values)
    assert "101,081.93" in out["conclusion"] and "待核验" in out["conclusion"]
    assert "ROAS 4.17" in out["conclusion"] and "ACOS 24.00%" in out["conclusion"]
    assert len(out["metrics"]) <= 4


def test_q7_has_data_not_empty_window():
    out = run_node()["q7"]
    assert "期间无记录" not in out["conclusion"] and "无记录" not in out["conclusion"]
    assert "518,575.27" in out["conclusion"] and "140,985.01" in out["conclusion"]
    assert "无法给出净利润对比" in out["conclusion"]
    assert len(out["metrics"]) <= 4


def test_q8_mixed_currency_has_data():
    out = run_node()["q8"]
    assert "无记录" not in out["conclusion"]
    assert "27,796.78" in out["conclusion"] and "混币" in out["conclusion"]
    assert "ACOS 23.74%" in out["conclusion"] and "ROAS 4.21" in out["conclusion"]


def test_q4_empty_first_sentence_answers():
    out = run_node()["q4"]
    assert out["conclusion"].startswith("该期间广告无记录")
    assert "不代表花费为 0" in out["conclusion"]
    assert out["metrics"] == []


def test_percent_and_money_formatting_no_double_conversion():
    fmt = run_node()["_fmt"]
    assert fmt == {"pct24": "24.00%", "pctRatio": "24.00%", "pctPoints": "24.00%",
                   "roas": "4.17", "money": "USD 101,081.93"}


def test_no_group_spend_source_in_metric_sources():
    src = JS.read_text(encoding="utf-8")
    assert '"selected_group", "ad_spend_summary"' not in src
    assert "innerHTML" not in src
