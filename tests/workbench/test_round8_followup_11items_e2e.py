"""第八轮收尾：剩余 11 项 B 级需求与五模块端到端工作台 AppTest 验收。

硬性边界：
- 彻底跳过 DeepSeek（DEEPSEEK_LIVE_TEST=0，零探活、零真实推理、零读取密钥）；
- 零真实 ERP 写入、零付费采集、零发送消息；
- 真实驱动 streamlit_workbench/app.py 实际页面渲染与交互。
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

from streamlit.testing.v1 import AppTest

REPO_ROOT = Path(__file__).resolve().parents[2]
WB_ROOT = REPO_ROOT / "streamlit_workbench"
WB_APP = WB_ROOT / "app.py"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(WB_ROOT) not in sys.path:
    sys.path.insert(0, str(WB_ROOT))

import adapters.ads_adapter as ads_ad
import views.supply_course_panel as scp
from workbench_core import compute_research_profit


def _nav(at: AppTest, label_contains: str) -> None:
    btn = [b for b in at.sidebar.button if label_contains in (b.label or "")][0]
    btn.click().run()
    assert not at.exception


def test_r8f_all_11_items_via_real_workbench_apptest() -> None:
    at = AppTest.from_file(str(WB_APP), default_timeout=30).run()
    assert not at.exception

    # 1. 选品（ACC-003 市场概览 + ROUND_FLOOR 50.17 + 跨商品切换隔离）
    _nav(at, "选品调研")
    [b for b in at.button if "达标样例" in (b.label or "") or "完整调研" in (b.label or "")][0].click().run()
    assert not at.exception
    at.session_state["research_nav_expanded"] = True
    at.session_state["rs_selected_section"] = "market"
    at.run()
    assert not at.exception
    md_mkt = "\n".join(m.value for m in at.markdown)
    assert "搜索样本量" in md_mkt and "非完整市场容量" in md_mkt

    pr = compute_research_profit(sale_price="30.00", purchase_cost="20.00", target_margin_pct="25")
    assert pr["max_purchase_cny_exact"] == "50.175"
    assert pr["max_purchase_cny"] == 50.17
    assert (Decimal("7.50") * Decimal("6.69")).quantize(Decimal("0.01"), rounding=ROUND_FLOOR) == Decimal("50.17")

    # 2. 供应链（ACC-012 / 013 / 015 / 016 / 018 / 025 真实沙箱面板）
    _nav(at, "供应链与补货")
    sc_dfs = " ".join(df.value.to_string() for df in at.dataframe)
    assert "normal_tx_base" in sc_dfs and "idempotency_conflict" in sc_dfs  # ACC-012 全部8类
    assert "SUP-B" in sc_dfs and "92" in sc_dfs and "SUP-A" in sc_dfs and "85" in sc_dfs  # ACC-013
    assert "SIM-PO-0001" in sc_dfs  # ACC-015
    assert "已拦截" in sc_dfs and "arrived" in sc_dfs  # ACC-016
    assert "demo-v1" in sc_dfs and "demo-v2" in sc_dfs  # ACC-018

    idem = scp.run_mock_erp_idempotency_snapshot()
    assert idem["seq_store_count"] == 1
    assert idem["conc_created_count"] == 1 and idem["conc_reused_count"] == 7 and idem["conc_store_count"] == 1  # ACC-025

    # 3. 利润与对账（ACC-029 / 040 缺 fx_source / fx_date / fx_rate 即停 + 1400÷7=200）
    _nav(at, "利润与对账")
    fin_dfs = " ".join(df.value.to_string() for df in at.dataframe)
    assert "missing_fx_source" in fin_dfs
    assert "missing_fx_date" in fin_dfs
    assert "missing_fx_rate" in fin_dfs
    assert "200.00 USD" in fin_dfs
    assert "订单额" in fin_dfs and "平台结算金额" in fin_dfs

    # 4. 广告运营（验证已知三行隔离 + 无报错）
    _nav(at, "广告运营")
    r3 = ads_ad.aggregate_ad_traffic_rows([
        {"campaign_name": "R1", "keyword_text": "ok", "currency": "USD", "attribution_window_days": 7, "impressions": 100, "clicks": 10, "attributed_orders": 1, "spend_cents": 1000, "attributed_sales_cents": 10000},
        {"campaign_name": "R2", "keyword_text": "bad_w", "currency": "USD", "attribution_window_days": 7.9, "impressions": 100, "clicks": 10, "attributed_orders": 1, "spend_cents": 9000, "attributed_sales_cents": 10000},
        {"campaign_name": "R3", "keyword_text": "bad_c", "currency": "???", "attribution_window_days": 7, "impressions": 100, "clicks": 10, "attributed_orders": 1, "spend_cents": 1000, "attributed_sales_cents": 10000},
    ])
    assert r3["valid_count"] == 1 and r3["excluded_count"] == 2 and r3["grouped_metrics"][0]["acos_pct"] == 10.0

    # 5. 客服与退货（ACC-037 退货率/低样本/缺分母待核实 + ACC-046 v1→v2 版本留痕）
    _nav(at, "客服与退货")
    at.session_state["cs_selected_section"] = "returns"
    at.run()
    assert not at.exception
    cs_ret_dfs = " ".join(df.value.to_string() for df in at.dataframe)
    assert "5.00%" in cs_ret_dfs and "50.00%" in cs_ret_dfs and "待核实" in cs_ret_dfs and "低样本警告" in cs_ret_dfs

    at.session_state["cs_selected_section"] = "knowledge"
    at.run()
    assert not at.exception
    cs_kb_dfs = " ".join(df.value.to_string() for df in at.dataframe)
    assert "KB-RET-001" in cs_kb_dfs and "v1" in cs_kb_dfs and "v2" in cs_kb_dfs and "未静默改写旧版结论" in cs_kb_dfs

    # 确认全程零真实模型调用
    assert at.session_state.get("wb_model_budget", {}).get("live_calls", 0) == 0


def test_r8f_sandbox_functions_produce_verifiable_evidence() -> None:
    cases = scp.run_course_cases_snapshot()
    assert cases["passed"] == 8 and len(cases["rows"]) == 8

    sup = scp.run_supplier_tradeoff_snapshot()
    assert sup["recommended"] == "SUP-B"
    assert [(r["供应商"], r["综合得分"]) for r in sup["rows"]] == [("SUP-B", "92.00"), ("SUP-A", "85.00")]

    pol = scp.run_policy_compare_snapshot("4800.00")
    assert [r["risk"] for r in pol["rows"]] == ["low", "low", "medium"]

    arr = scp.run_arrival_binding_snapshot()
    assert arr["po_id"] == "SIM-PO-0001"
    assert "已拦截" in arr["rows"][0]["结果"]
    assert "arrived" in arr["rows"][1]["结果"]
    assert "已拦截" in arr["rows"][3]["结果"]
