"""04-B-8 整合前优化（三次复验）：五项展示精简对照。

结构与关键值提取自 AGY 真实完整 result_cards 响应样例 q1/q2/q6/q7/q8
（原文件不提交仓库），仅保留前端展示相关最小结构。
1 首句与指标卡不重复金额；2 分页+下一步合并一条；
3 来源注明店铺与实际币种集合；4 仓库查询不露接口路径；
5 明细 500/790 明确为广告明细，与汇总完整性分开。
"""
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "src/ecommerce_agent_platform/interface/web/static/chat/chat.js"

AD_Q6 = [["广告花费", "$101,081.93", "USD，当前筛选"],
         ["广告销售额", "$421,174.48", "USD，归因销售"],
         ["整体 ACOS", "24.00%", "花费 / 归因销售"],
         ["ROAS", "4.17", "归因销售 / 花费"]]


def ad_card(metrics, period, returned=500, total=790):
    return {"title": "agent_advertising_operations", "status": "pending_verification",
            "reason_code": "partial_pagination", "missing_fields": [],
            "meta": {"mode": "erp", "source": "erp:/api/v1/ad-traffic",
                     "completeness": "partial", "total": total,
                     "pages_fetched": 5, "returned_count": returned},
            "result": {"status": "pending_verification", "period": period,
                       "period_status": "has_data", "reason_code": "partial_pagination",
                       "ad_report_summary": {"status": "pending_verification",
                                             "source": "erp:/api/v1/ad-report",
                                             "completeness": "complete",
                                             "source_count": 360, "currencies": ["USD"],
                                             "metrics": metrics}}}


def profit_card(sales_metrics, ad_metrics, period, sales_currencies):
    return {"title": "agent_profit_reconciliation", "status": "pending_verification",
            "reason_code": "overview_only_no_settlements",
            "missing_fields": ["ad_fee_attribution", "settlements"],
            "meta": {"mode": "erp", "source": "erp:sales_report+ad_report+exchange_rates",
                     "completeness": "partial", "scope": "aggregate_overview"},
            "result": {"status": "pending_verification", "period": period,
                       "period_status": "has_data", "scope": "aggregate_overview",
                       "reason_code": "overview_only_no_settlements",
                       "comparison_detail": {"sales_vs_ad_comparable": len(sales_currencies) == 1,
                                             "sales_currencies": sales_currencies,
                                             "ad_currencies": ["USD"]},
                       "sales_report_summary": {"status": "ok", "source_count": 9031,
                                                "currencies": sales_currencies,
                                                "metrics": sales_metrics},
                       "ad_report_summary": {"status": "pending_verification",
                                             "source_count": 720, "currencies": ["USD"],
                                             "metrics": ad_metrics}}}


P2021 = {"start_date": "2021-09-17", "end_date": "2021-10-01",
         "store_name": "MIMI Apparel US", "currency": "USD"}
PAYLOADS = {
    "q6": {"status": "pending_verification", "mode": "erp",
           "reply": "**广告费用合计：$101,081.93**",
           "sources": [{"source": "erp:/api/v1/ad-traffic", "name": "erp:/api/v1/ad-traffic"}],
           "result_cards": [ad_card(AD_Q6, P2021)]},
    "q7": {"status": "pending_verification", "mode": "erp", "reply": "**期间**",
           "result_cards": [
               profit_card([["净销售额", "USD 518,575.27", "扣除退款"]],
                           [["广告花费", "$140,985.01", "USD，当前筛选"],
                            ["整体 ACOS", "24.00%", "花费 / 归因销售"],
                            ["ROAS", "4.17", "归因销售 / 花费"]],
                           {**P2021, "store_name": None}, ["USD"]),
               ad_card([["广告花费", "$140,985.01", "USD，当前筛选"]],
                       {**P2021, "store_name": None})]},
    "q8": {"status": "pending_verification", "mode": "erp", "reply": "## 对比结论",
           "result_cards": [
               profit_card([["净销售额", "CNY 9,257,944.00 / USD 37,240.91", "分币种"]],
                           [["广告花费", "$27,796.78", "USD，当前筛选"],
                            ["整体 ACOS", "23.74%", "花费 / 归因销售"],
                            ["ROAS", "4.21", "归因销售 / 花费"]],
                           {"start_date": "2026-11-12", "end_date": "2026-11-18",
                            "store_name": None, "currency": "USD"}, ["CNY", "USD"])]},
    "q1": {"status": "completed", "mode": "erp", "reply": "**库存**",
           "sources": [{"source": "erp:/api/v1/inventory", "name": "erp:/api/v1/inventory"}],
           "result_cards": [{"title": "agent_supply_chain", "status": "success",
                             "missing_fields": ["store_id"],
                             "meta": {"mode": "erp", "source": "erp:/api/v1/inventory",
                                      "completeness": "complete", "total": 1,
                                      "returned_count": 1},
                             "result": {"items": [{"sku": "MY-DEMO-R001-BL-S", "wid": "322",
                                                   "warehouse_name": "我的专属演示仓",
                                                   "store_id": None, "quantity": 0,
                                                   "available": 0, "reserved": 0}]}}]},
    "q2": {"status": "error", "mode": "erp", "reply": "库存目录分页未读完",
           "result_cards": [{"title": "agent_supply_chain", "status": "error",
                             "reason_code": "catalog_incomplete",
                             "missing_fields": ["store_id"],
                             "meta": {"mode": "erp", "source": "erp:/api/v1/inventory",
                                      "completeness": "partial", "total": 1382,
                                      "pages_fetched": 10, "returned_count": 1000},
                             "result": {"reason_code": "catalog_incomplete",
                                        "fetched_range": {"returned_count": 1000, "total": 1382,
                                                          "pages_fetched": 10, "complete": False}}}]},
}


# q7 是全店铺对照，明确给出后端范围，不从报表类型推断。
PAYLOADS["q7"]["result_cards"][0]["result"].setdefault("comparison_detail", {})["store_scope"] = "all_stores"


def run_node(payloads=PAYLOADS):
    node = shutil.which("node")
    assert node, "需要 node"
    script = """
const fs=require('fs');
const api=require(process.argv[1]);
const payloads=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
const out={};
for(const [k,v] of Object.entries(payloads)) out[k]=api.businessSummary(v);
console.log(JSON.stringify(out));
"""
    tmp = ROOT / "tests/unit/_polish_payloads_tmp.json"
    tmp.write_text(json.dumps(payloads, ensure_ascii=False), encoding="utf-8")
    try:
        r = subprocess.run([node, "-e", script, str(JS), str(tmp)],
                           capture_output=True, text=True, timeout=30)
    finally:
        tmp.unlink(missing_ok=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def main_text(s):
    return " ".join([s["conclusion"], s.get("inventoryLine") or "",
                     " ".join(m["label"] + m["value"] for m in s["metrics"]),
                     s.get("rangeLine") or "", s.get("missingNote") or "",
                     s.get("nextStep") or "", s.get("sourceLine") or ""])


def test_no_duplicate_amount_between_conclusion_and_metrics():
    out = run_node()
    for q, amount in [("q6", "101,081.93"), ("q7", "518,575.27"), ("q8", "27,796.78")]:
        s = out[q]
        assert amount in s["conclusion"]  # 首句直答保留金额/待核验
        assert not any(amount in m["value"] for m in s["metrics"]), (q, s["metrics"])
        assert main_text(s).count(amount) == 1
    assert "待核验" in out["q6"]["conclusion"]
    assert "无法给出净利润对比" in out["q7"]["conclusion"]


def test_pagination_and_next_step_merged_once():
    out = run_node()
    for q in ["q2", "q6", "q7"]:
        s = out[q]
        assert s["rangeLine"], q
        # 下一步提示只出现一次：合并进 rangeLine 后不再单独 nextStep 重复
        assert main_text(s).count("下一步") == 1, (q, main_text(s))
        assert not s.get("nextStep"), (q, s.get("nextStep"))


def test_source_line_store_and_actual_currencies():
    out = run_node()
    assert "MIMI Apparel US" in out["q6"]["sourceLine"]
    assert "币种：USD" in out["q6"]["sourceLine"]
    assert "全店铺" in out["q7"]["sourceLine"]
    # q8 混币：来源币种按实际集合，不只写 USD
    assert "CNY" in out["q8"]["sourceLine"] and "USD" in out["q8"]["sourceLine"]
    assert "币种：USD ·" not in out["q8"]["sourceLine"] + " ·"


def test_warehouse_query_no_interface_path_in_main_view():
    out = run_node()
    for q in ["q1", "q2", "q6"]:
        assert "/api/" not in main_text(out[q]), (q, main_text(out[q]))
        assert "erp:" not in main_text(out[q])
    assert "ERP 库存数据" in out["q1"]["sourceLine"]
    assert "可用 0 件" in out["q1"]["inventoryLine"]


def test_ad_detail_pagination_labeled_not_summary():
    out = run_node()
    for q in ["q6", "q7"]:
        line = out[q]["rangeLine"]
        assert "广告明细已读 500 / 790" in line, line
        assert "汇总" in line  # 与汇总完整性分开表述
        assert "非完整目录" not in line
    assert "1000 / 1382" in out["q2"]["rangeLine"]
    assert "广告明细" not in out["q2"]["rangeLine"]

def test_store_scope_from_result_not_aggregation_or_request():
    from copy import deepcopy
    payloads = {name: deepcopy(PAYLOADS["q7"]) for name in ("single", "unknown", "conflict")}
    for name, payload in payloads.items():
        profit, ad = [c["result"] for c in payload["result_cards"]]
        detail = profit["comparison_detail"]
        if name == "unknown":
            detail.pop("store_scope")
            payload["tool_calls"] = [{"arguments": {"store_id": "Requested only"}}]
        else:
            detail["store_scope"] = profit["period"]["store_name"] = "MIMI Apparel US"
            ad["period"]["store_name"] = "Other Shop" if name == "conflict" else "MIMI Apparel US"
    out = run_node(payloads)
    line = out["single"]["sourceLine"]
    assert line.count("MIMI Apparel US") == 1 and "全店铺" not in line
    assert "店铺：" not in out["unknown"]["sourceLine"]
    assert "无法合并比较" in out["conflict"]["conclusion"]
    assert not out["conflict"]["metrics"]
