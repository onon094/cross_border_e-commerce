"""Streamlit AppTest 端到端冒烟：38 个目录、五种选品场景、三工具页与四模块审批权限联动。"""

from __future__ import annotations

import sys
from pathlib import Path

from streamlit.testing.v1 import AppTest

REPO_ROOT = Path(__file__).resolve().parents[2]
WB_APP = REPO_ROOT / "streamlit_workbench" / "app.py"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT / "streamlit_workbench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "streamlit_workbench"))


def _click_btn_by_key(at: AppTest, key: str) -> None:
    btn = next(b for b in at.button if b.key == key)
    btn.click().run()


def test_apptest_all_38_sections_and_tools_no_exception():
    at = AppTest.from_file(str(WB_APP), default_timeout=25)
    at.run()
    assert at.button(key="home_go_research")
    at.button(key="home_go_research").click().run()
    assert len(at.exception) == 0

    # 选品页默认达标样例：$8.00 / 26.67% / 上限 $7.50（无旧写死 $9.00）
    all_md = "\n".join(m.value for m in at.markdown)
    assert "$7.50" in all_md
    assert "$8.00" in all_md
    assert "最高可接受采购价（25% 线）" in all_md

    # 遍历 10 个选品目录
    for k in ["dir_summary", "dir_market", "dir_trend", "dir_category", "dir_competitor", "dir_review", "dir_keyword", "dir_profit", "dir_supplier", "dir_score"]:
        _click_btn_by_key(at, k)
        assert len(at.exception) == 0

    # 其余 4 模块各 7 个目录
    nav_groups = [
        ("nav_supply_chain", ["sc_dir_summary", "sc_dir_forecast", "sc_dir_safety", "sc_dir_plan", "sc_dir_logistics", "sc_dir_po", "sc_dir_risk"]),
        ("nav_profit", ["fin_dir_summary", "fin_dir_revenue", "fin_dir_costs", "fin_dir_sku_margin", "fin_dir_recon", "fin_dir_diff", "fin_dir_report"]),
        ("nav_ads", ["ads_dir_summary", "ads_dir_groups", "ads_dir_keywords", "ads_dir_campaigns", "ads_dir_experiments", "ads_dir_alerts", "ads_dir_approvals"]),
        ("nav_cs", ["cs_dir_summary", "cs_dir_tickets", "cs_dir_returns", "cs_dir_sentiment", "cs_dir_draft", "cs_dir_approvals", "cs_dir_knowledge"]),
    ]
    for nav_key, dir_keys in nav_groups:
        _click_btn_by_key(at, nav_key)
        assert len(at.exception) == 0
        for dk in dir_keys:
            _click_btn_by_key(at, dk)
            assert len(at.exception) == 0

    # 三个新工具页均无占位文案且无异常
    for tool_nav in ("nav_imports", "nav_walkthrough", "nav_audit"):
        _click_btn_by_key(at, tool_nav)
        assert len(at.exception) == 0
        joined = "\n".join(m.value for m in at.markdown)
        assert "模块骨架已就绪" not in joined


def test_apptest_research_fr003_stop_and_four_module_approvals():
    at = AppTest.from_file(str(WB_APP), default_timeout=25)
    at.run()
    at.button(key="nav_research").click().run()

    # 触发未达标样例：成本 $8（FR-003 拦截）
    at.session_state["research_scenario"] = "below_target"
    at.session_state["rs_confirmed_cost"] = 8.0
    at.run()
    assert len(at.exception) == 0
    md_stop = "\n".join(m.value for m in at.markdown)
    assert "提前终止" in md_stop
    handoff_btn = next(b for b in at.button if "带入已确认上限" in b.label)
    assert handoff_btn.disabled is True

    # 四模块各提交 1 单（计划员）→ 待审 4
    _click_btn_by_key(at, "nav_supply_chain")
    _click_btn_by_key(at, "sc_dir_risk")
    _click_btn_by_key(at, "sc_risk_submit")
    _click_btn_by_key(at, "nav_profit")
    _click_btn_by_key(at, "fin_dir_report")
    _click_btn_by_key(at, "fin_risk_submit")
    _click_btn_by_key(at, "nav_ads")
    _click_btn_by_key(at, "ads_dir_approvals")
    _click_btn_by_key(at, "ads_risk_submit")
    _click_btn_by_key(at, "nav_cs")
    _click_btn_by_key(at, "cs_dir_approvals")
    _click_btn_by_key(at, "cs_risk_submit")
    assert at.session_state["pending_approvals"] == 4

    # 审批中心：计划员按钮禁用
    _click_btn_by_key(at, "nav_approvals")
    ok_btns = [b for b in at.button if b.label == "通过"]
    assert len(ok_btns) == 4
    assert all(b.disabled for b in ok_btns)

    # 切换演示角色为「审批主管」→ 通过 1 单剩 3，驳回 1 单剩 2
    role_sb = next(sb for sb in at.selectbox if sb.key == "simrole")
    role_sb.set_value("审批主管").run()
    first_ok = next(b for b in at.button if b.label == "通过")
    first_ok.click().run()
    assert at.session_state["pending_approvals"] == 3
    first_no = next(b for b in at.button if b.label == "驳回")
    first_no.click().run()
    assert at.session_state["pending_approvals"] == 2

    # 审计页有真实记录
    _click_btn_by_key(at, "nav_audit")
    assert len(at.exception) == 0
    assert len(at.dataframe) >= 1
