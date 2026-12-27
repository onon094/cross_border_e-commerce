"""04-B-8 返修：真实接口响应结构适配（contracts.to_dict 形态）。

样例按基线 4e268f9 contracts.py/tools.py/module_data.py 真实构造脱敏：
result_cards[].title=工具名、result/fields=工具结果、period 为对象、
库存 items[]、广告 selected_group/ad_report_summary、利润 envelope。
"""
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "src/ecommerce_agent_platform/interface/web/static/chat/chat.js"

# 真实五句形态（脱敏，结构与后端一致）
PAYLOADS = {
    "inventory": {
        "status": "pending_verification", "mode": "erp", "is_mock": False,
        "reply": "MY-DEMO-R001-BL-S 在仓库 322 的库存总量、可用、预留均为 0，店铺缺失。",
        "missing_fields": ["store_id"], "approval_status": "not_requested",
        "updated_at": "2026-12-27T08:00:01+00:00", "real_model_succeeded": True,
        "tool_calls": [{"call_id": "c1", "tool_name": "agent_supply_chain", "name": "agent_supply_chain",
                        "arguments": {"operation": "inventory_preview", "sku_key": "MY-DEMO-R001-BL-S"},
                        "status": "pending_verification",
                        "result": {"status": "pending_verification", "mode": "erp", "items": [
                            {"sku_key": "MY-DEMO-R001-BL-S", "warehouse_id": "322", "store_id": None,
                             "quantity": 0, "available": 0, "reserved": 0, "store_match_status": "pending_store_match"}],
                            "meta": {"source": "erp:inventory", "completeness": "partial",
                                     "missing_fields": ["store_id"], "updated_at": "2026-12-27T08:00:00+00:00"}},
                        "sources": [{"label": "erp:inventory", "source": "erp:inventory", "is_mock": False,
                                     "updated_at": "2026-12-27T08:00:00+00:00"}],
                        "updated_at": "2026-12-27T08:00:00+00:00", "approval_status": "not_requested", "mode": "erp"}],
        "result_cards": [{"title": "agent_supply_chain", "status": "pending_verification",
                          "result": {"status": "pending_verification", "items": [
                              {"sku_key": "MY-DEMO-R001-BL-S", "warehouse_id": "322", "store_id": None,
                               "quantity": 0, "available": 0, "reserved": 0}],
                              "meta": {"source": "erp:inventory", "completeness": "partial", "missing_fields": ["store_id"]}},
                          "fields": {"status": "pending_verification", "items": [
                              {"sku_key": "MY-DEMO-R001-BL-S", "warehouse_id": "322", "quantity": 0,
                               "available": 0, "reserved": 0}]},
                          "meta": {"source": "erp:inventory", "completeness": "partial", "missing_fields": ["store_id"]},
                          "missing_fields": ["store_id"],
                          "sources": [{"label": "erp:inventory", "source": "erp:inventory",
                                       "updated_at": "2026-12-27T08:00:00+00:00"}],
                          "updated_at": "2026-12-27T08:00:00+00:00", "completeness": "partial",
                          "approval_status": "not_requested", "is_mock": False, "mode": "erp"}],
        "sources": [{"label": "erp:inventory", "source": "erp:inventory", "updated_at": "2026-12-27T08:00:00+00:00"}],
    },
    "ad_empty": {
        "status": "pending_verification", "mode": "erp", "is_mock": False,
        "reply": "2026-12-21 至 2026-12-27 期间广告明细无记录，无法核实近期广告费；历史全量汇总仅供参考。",
        "missing_fields": ["ad_traffic_window_empty"], "approval_status": "not_requested",
        "tool_calls": [{"tool_name": "agent_advertising_operations", "name": "agent_advertising_operations",
                        "arguments": {"period_start": "2026-12-21", "period_end": "2026-12-27"},
                        "status": "pending_verification",
                        "result": {"status": "pending_verification", "selected_group": None, "rows": [],
                                   "period": {"start_date": "2026-12-21", "end_date": "2026-12-27"},
                                   "reason_code": "ad_traffic_window_empty",
                                   "message": "当前日期窗口内广告明细无记录。",
                                   "ad_report_summary": {"metrics": {"total_spend": "5531217.81", "currency": "USD"}},
                                   "meta": {"source": "erp:ad_traffic", "completeness": "partial",
                                            "missing_fields": ["ad_traffic_window_empty"]}},
                        "sources": [], "updated_at": "2026-12-27T08:00:00+00:00",
                        "approval_status": "not_requested", "mode": "erp"}],
        "result_cards": [{"title": "agent_advertising_operations", "status": "pending_verification",
                          "result": {"status": "pending_verification", "selected_group": None, "rows": [],
                                     "period": {"start_date": "2026-12-21", "end_date": "2026-12-27"},
                                     "reason_code": "ad_traffic_window_empty",
                                     "ad_report_summary": {"metrics": {"total_spend": "5531217.81", "currency": "USD"}},
                                     "meta": {"source": "erp:ad_traffic", "completeness": "partial",
                                              "missing_fields": ["ad_traffic_window_empty"]}},
                          "fields": {"period": {"start_date": "2026-12-21", "end_date": "2026-12-27"}},
                          "meta": {"source": "erp:ad_traffic", "completeness": "partial",
                                   "missing_fields": ["ad_traffic_window_empty"]},
                          "missing_fields": ["ad_traffic_window_empty"], "sources": [],
                          "updated_at": "2026-12-27T08:00:00+00:00", "completeness": "partial",
                          "approval_status": "not_requested", "is_mock": False, "mode": "erp",
                          "reason_code": "ad_traffic_window_empty"}],
        "sources": [],
    },
    "profit_empty": {
        "status": "pending_verification", "mode": "erp", "is_mock": False,
        "reply": "2026-12-21 至 2026-12-27 期间无销售与利润记录，缺结算数据，利润待核实。",
        "missing_fields": ["settlements"], "approval_status": "not_requested",
        "result_cards": [{"title": "agent_profit_reconciliation", "status": "pending_verification",
                          "result": {"status": "pending_verification", "data": [],
                                     "period": {"start_date": "2026-12-21", "end_date": "2026-12-27"},
                                     "reason_code": "profit_sources_incomplete",
                                     "message": "利润所需来源不完整，已停止利润计算。",
                                     "meta": {"source": "erp:profit_reconciliation", "completeness": "partial",
                                              "missing_fields": ["settlements"]}},
                          "fields": {"period": {"start_date": "2026-12-21", "end_date": "2026-12-27"}},
                          "meta": {"source": "erp:profit_reconciliation", "completeness": "partial",
                                   "missing_fields": ["settlements"]},
                          "missing_fields": ["settlements"], "sources": [],
                          "updated_at": "2026-12-27T08:00:00+00:00", "completeness": "partial",
                          "approval_status": "not_requested", "is_mock": False, "mode": "erp"}],
        "tool_calls": [], "sources": [],
    },
    "catalog": {
        "status": "error", "mode": "erp", "is_mock": False,
        "reply": "库存目录分页未读完，已读取 1000/1382 条，已停止补货建议，请限定店仓。",
        "missing_fields": ["catalog_incomplete"], "approval_status": "not_requested",
        "result_cards": [{"title": "agent_supply_chain", "status": "error",
                          "result": {"status": "error", "reason_code": "catalog_incomplete", "catalog_empty": False,
                                     "fetched_range": {"returned_count": 1000, "total": 1382,
                                                       "pages_fetched": 2, "complete": False},
                                     "message": "库存目录分页未读完：已读取 1000/1382 条，并非没有商品。",
                                     "meta": {"source": "erp:inventory", "completeness": "partial"}},
                          "fields": {"reason_code": "catalog_incomplete"},
                          "meta": {"source": "erp:inventory", "completeness": "partial",
                                   "total": 1382, "returned_count": 1000, "pages_fetched": 2},
                          "missing_fields": ["catalog_incomplete"], "sources": [],
                          "fetched_range": {"returned_count": 1000, "total": 1382, "pages_fetched": 2, "complete": False},
                          "catalog_empty": False, "reason_code": "catalog_incomplete",
                          "updated_at": "2026-12-27T08:00:00+00:00", "completeness": "partial",
                          "approval_status": "not_requested", "is_mock": False, "mode": "erp"}],
        "tool_calls": [], "sources": [],
    },
    "no_card": {
        "status": "pending_verification", "mode": "erp", "is_mock": False,
        "reply": ("近期广告费用无法核实：期间无记录。\n"
                  + "技术说明：ad_traffic 接口返回空集，ad_report 汇总为历史全量。\n" * 8
                  + "历史全量广告费总额 5,531,217.81 USD（无日期过滤）。"),
        "missing_fields": ["ad_traffic_window_empty"], "approval_status": "not_requested",
        "result_cards": [], "tool_calls": [], "sources": [],
    },
}


def _summaries():
    node = shutil.which("node")
    assert node, "node required"
    script = (
        "const {businessSummary}=require(process.argv[1]);"
        "const p=JSON.parse(process.argv[2]);"
        "const out={};for(const k of Object.keys(p))out[k]=businessSummary(p[k]);"
        "console.log(JSON.stringify(out));"
    )
    proc = subprocess.run([node, "-e", script, str(JS), json.dumps(PAYLOADS)],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_real_inventory_zero_visible_not_tool_name():
    s = _summaries()["inventory"]
    assert "agent_supply_chain" not in s["conclusion"]
    assert s["inventoryLine"] and "可用 0 件" in s["inventoryLine"]
    assert "总量 0 件" in s["inventoryLine"] and "预留 0 件" in s["inventoryLine"]
    assert "322" in s["inventoryLine"] and "MY-DEMO-R001-BL-S" in s["inventoryLine"]
    assert "店铺" in (s["missingNote"] or "") or "店铺" in (s["nextStep"] or "")


def test_real_ad_empty_period_object_no_object_object():
    s = _summaries()["ad_empty"]
    blob = json.dumps(s, ensure_ascii=False)
    assert "[object Object]" not in blob
    assert "2026-12-21" in s["sourceLine"] and "2026-12-27" in s["sourceLine"]
    assert "期间无记录" in s["conclusion"] or "无记录" in s["conclusion"]
    assert "agent_advertising" not in s["conclusion"]
    assert "ad_traffic_window_empty" not in (s["missingNote"] or "")
    # 历史全量只进折叠 history，不进主指标
    assert all("5531217" not in m["value"] for m in s["metrics"])
    assert any("5,531,217.81" in h["value"] for h in s["history"])  # 千分位格式化后等价断言


def test_real_profit_empty_no_tool_name():
    s = _summaries()["profit_empty"]
    assert "agent_profit" not in s["conclusion"]
    assert "[object Object]" not in json.dumps(s, ensure_ascii=False)
    assert "2026-12-21" in s["sourceLine"]


def test_catalog_range_once():
    s = _summaries()["catalog"]
    assert s["rangeLine"] and s["rangeLine"].count("1000") == 1
    assert "1382" in s["rangeLine"] and "限定" in s["rangeLine"] or "收窄" in s["rangeLine"]


def test_no_card_long_reply_folded_history_not_main():
    s = _summaries()["no_card"]
    assert s["hasFullReply"] is True
    assert "5,531,217" not in s["conclusion"]
    assert len(s["conclusion"]) <= 170


def test_regression_strings_restored_in_source():
    src = JS.read_text(encoding="utf-8")
    for text in ("数据源更新时间未提供", "工具调用时间", "对话响应时间",
                 "已读取范围（非完整目录）", "store_id（店铺缺失/未绑定）",
                 "真实模型＋模拟业务数据", "真实 DeepSeek 模型", "来源未提供"):
        assert text in src, text
    assert "innerHTML" not in src
