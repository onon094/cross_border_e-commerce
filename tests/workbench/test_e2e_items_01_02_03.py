"""五模块端到端验收整改项 01 / 02 / 03 自动化回归测试。

覆盖：
- 01 (P0)：包装取整后按最终采购数量重新匹配阶梯报价 + 独立 MOQ 阻断 + 最终数量利润复算 + 审批快照同源（107,600 / 32,280 / 75,320）。
- 02 (P0)：选品结果失效/参数变更/未确认修改时旧交接立即失效，业务函数层（提交与批准）均拦截，且不影响独立补货与其他商品。
- 03 (P1)：绑定前动态核验 SKU 规格，禁止 2.4L 报价覆盖 3.2L，支持「仅关联参考（报价未采用）」，审批详情与审计展示完整依据与分模块策略版本。
"""

from __future__ import annotations

import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

REPO_ROOT = Path(__file__).resolve().parents[2]
WB_ROOT = REPO_ROOT / "streamlit_workbench"
WB_APP = WB_ROOT / "app.py"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(WB_ROOT) not in sys.path:
    sys.path.insert(0, str(WB_ROOT))

import views.research as vr
import views.supply_chain as vsc
from workbench_core import (
    MODULE_POLICY_VERSION,
    StaleResearchHandoffError,
    check_sku_spec_compatibility,
    compute_research_profit,
    find_compatible_skus,
    list_audit_rows,
    register_research_outcome,
    resolve_supplier_moq_pricing,
    review_workbench_approval,
    set_research_dirty,
    submit_workbench_approval,
    validate_handoff_binding,
)


def _start_app() -> AppTest:
    os.environ["PR_ONLINE_CACHE_PATH"] = str(Path(tempfile.mkdtemp()) / "wb_e2e_probe.sqlite3")
    at = AppTest.from_file(str(WB_APP), default_timeout=25).run()
    assert not at.exception, [e.message for e in at.exception]
    return at


def _click(at: AppTest, key_or_btn, *, expect_enabled: bool = True) -> None:
    btn = next(b for b in at.button if b.key == key_or_btn) if isinstance(key_or_btn, str) else key_or_btn
    if expect_enabled:
        assert not btn.disabled, f"按钮意外禁用：{btn.label} ({btn.key})"
    btn.click().run()
    assert not at.exception, [e.message for e in at.exception]


def _handoff_and_select_sku(at: AppTest, sku: str) -> None:
    if at.session_state["current_page"] == "home":
        _click(at, "home_go_research")
    handoff_btn = next(b for b in at.main.button if "带入已确认上限" in b.label)
    _click(at, handoff_btn)
    at.selectbox(key="sc_handoff_sku_pick").select(sku).run()
    assert not at.exception, [e.message for e in at.exception]


# ── 01 (P0)：最终数量阶梯重新定价 + 独立 MOQ 阻断 + 利润复算 ─────────────────


def test_item01_independent_moq_and_tier_thresholds_even_when_tiers_start_at_1():
    """即使阶梯表从 min_qty=1 起，低于 MOQ=300 也必须阻断；300/999→52，1000→48。"""
    sup = {
        "name": "测试供应商",
        "spec": "2.4L 白色标准款",
        "currency": "CNY",
        "moq": 300,
        "price_min": "48",
        "price_max": "55",
        "price_tiers": [
            {"min_qty": 1, "price": "55"},
            {"min_qty": 300, "price": "52"},
            {"min_qty": 1000, "price": "48"},
        ],
    }

    r299 = resolve_supplier_moq_pricing(sup, qty=299)
    assert r299["below_moq"] is True
    assert r299["applicable_unit_price"] is None
    assert r299["first_batch_amount"] is None
    assert r299["suggested_qty"] == 300

    r300 = resolve_supplier_moq_pricing(sup, qty=300)
    assert r300["below_moq"] is False
    assert r300["applicable_unit_price"] == Decimal("52.00")
    assert r300["first_batch_amount"] == Decimal("15600.00")

    r999 = resolve_supplier_moq_pricing(sup, qty=999)
    assert r999["applicable_unit_price"] == Decimal("52.00")
    assert r999["first_batch_amount"] == Decimal("51948.00")

    r1000 = resolve_supplier_moq_pricing(sup, qty=1000)
    assert r1000["applicable_unit_price"] == Decimal("48.00")
    assert r1000["first_batch_amount"] == Decimal("48000.00")

    # 边界：仅区间无阶梯、币种冲突、无达标档位、MOQ 缺失 → 一律待核实
    assert resolve_supplier_moq_pricing({"name": "R", "currency": "CNY", "moq": 100, "price_min": "48", "price_max": "62"}, qty=500)["first_batch_amount"] is None
    assert resolve_supplier_moq_pricing({**sup, "currency_conflict": True}, qty=1000)["first_batch_amount"] is None
    assert resolve_supplier_moq_pricing({"name": "H", "currency": "CNY", "moq": 100, "price_tiers": [{"min_qty": 500, "price": "40"}]}, qty=200)["first_batch_amount"] is None
    assert resolve_supplier_moq_pricing({**sup, "moq": None}, qty=None)["first_batch_amount"] is None

    # 直接输入美元分值，区别于按人民币原价换算。
    p300 = compute_research_profit(sale_price=30.0, purchase_cost="7.77", target_margin_pct=25.0)
    assert p300["margin"] == pytest.approx(24.10)
    assert p300["passes_target"] is False

    p1000 = compute_research_profit(sale_price=30.0, purchase_cost="7.17", target_margin_pct=25.0)
    assert p1000["margin"] == pytest.approx(26.10)
    assert p1000["passes_target"] is True


def test_item01_standard_bound_107600_and_snapshot_consistency():
    """$7 达标 → 交接并绑定 PF-24L-WHT → 标准补货 1,000 件命中 ¥48 → 合计 107,600（定金 32,280 / 尾款 75,320）。"""
    at = _start_app()
    _handoff_and_select_sku(at, "PF-24L-WHT")
    _click(at, "sc_handoff_bind_btn")
    assert at.session_state["handoff_research"]["binding_mode"] == "applied"
    assert at.session_state["handoff_research"]["matched_sku"] == "PF-24L-WHT"

    _click(at, "sc_dir_po")
    po_df = at.dataframe[0].value
    by_sku = po_df.set_index("SKU")
    assert by_sku.loc["PF-24L-WHT", "单价 (CNY)"] == "¥48.00"
    assert by_sku.loc["PF-24L-WHT", "采购数量"] == "1,000 件"
    assert by_sku.loc["PF-24L-WHT", "小计金额 (CNY)"] == "¥48,000.00"
    assert "≥1000" in by_sku.loc["PF-24L-WHT", "计价依据"]
    assert "26.08%" in by_sku.loc["PF-24L-WHT", "利润复算"] and "达标" in by_sku.loc["PF-24L-WHT", "利润复算"]

    assert by_sku.loc["PF-32L-SS", "小计金额 (CNY)"] == "¥39,600.00"
    assert by_sku.loc["PF-FLT-08", "小计金额 (CNY)"] == "¥20,000.00"

    # 提交并核验审批快照、定金/尾款、逐行明细同源
    _click(at, "sc_dir_summary")
    _click(at, "sc_sum_submit")
    rec = at.session_state["sc_approvals"][0]
    assert rec["amount_display"] == "¥107,600.00"
    assert rec["deposit_30_cny"] == "¥32,280.00"
    assert rec["balance_70_cny"] == "¥75,320.00"
    assert len(rec["line_items"]) == 3
    snap = {li["SKU"]: li for li in rec["line_items"]}
    assert snap["PF-24L-WHT"]["小计(CNY)"] == "¥48,000.00"
    assert snap["PF-24L-WHT"]["单价(CNY)"] == "¥48.00"
    assert "≥1000" in snap["PF-24L-WHT"]["命中档位与口径"]
    assert "26.08%" in snap["PF-24L-WHT"]["最终量利润复算"]
    assert snap["PF-32L-SS"]["小计(CNY)"] == "¥39,600.00"
    assert snap["PF-FLT-08"]["小计(CNY)"] == "¥20,000.00"
    assert rec["policy_version"] == MODULE_POLICY_VERSION["supply_chain"]
    assert rec["research_ref"] and rec["quote_version"]

    # 审批中心页面展示完整依据与逐行金额
    _click(at, "nav_approvals")
    all_text = (
        "\n".join(m.value for m in at.markdown)
        + "\n"
        + "\n".join(c.value for c in at.caption)
        + "\n"
        + "\n".join(e.label for e in at.expander)
    )
    df_all = "\n".join(df.value.to_string() for df in at.dataframe)
    combined = all_text + "\n" + df_all
    assert "¥107,600.00" in combined
    assert "¥48,000.00" in combined
    assert "¥32,280.00" in combined
    assert "¥75,320.00" in combined


def test_item01_compute_plan_blocks_below_moq_and_missing_tier():
    """直接验证 _compute_plan：若最终采购量落在未达标档位或区间报价，标待核实并计入 pricing_blocked_count。"""
    bad_sku = [
        {
            "sku": "PF-24L-WHT",
            "name": "2.4L 饮水机",
            "stock": 580,
            "transit": 320,
            "d30": 24.0,
            "d14": 26.0,
            "d7": 28.0,
            "weight_kg": 0.95,
            "unit_cny": None,
            "currency": "CNY",
            "price_min": 48.0,
            "price_max": 62.0,  # 仅区间无阶梯
            "price_tiers": [],
            "quote_is_independent": False,
            "moq": 300,
            "supplier": "测试厂",
            "spec": "2.4L 白色标准款",
            "lead_time_note": "待核实",
        }
    ]
    plan = vsc._compute_plan(bad_sku, season_factor=1.0, lead_days=15, ship_days=16, safety_days=10)
    assert plan["pricing_blocked_count"] == 1
    assert plan["rows"][0]["subtotal_cny"] is None
    assert plan["total_budget_cny"] == 0.0


# ── 02 (P0)：选品结果变更/失效后旧交接禁止送审或通过 ────────────────────────


def test_item02_stale_handoff_blocked_in_ui_and_business_functions():
    """$7 交接绑定 → 选品改跑 $20 亏损 → 旧交接标失效，按钮禁用且 submit/approve 函数抛 StaleResearchHandoffError。"""
    at = _start_app()
    _handoff_and_select_sku(at, "PF-24L-WHT")
    _click(at, "sc_handoff_bind_btn")
    old_ref = dict(at.session_state["handoff_research"])

    # 返回选品页点击 $20 亏损样例
    _click(at, "nav_research")
    loss_btn = next(b for b in at.main.button if "亏损样例" in b.label)
    _click(at, loss_btn)
    assert next(b for b in at.main.button if "带入已确认上限" in b.label).disabled is True

    # 切回补货页：旧交接失效，提交按钮禁用
    _click(at, "nav_supply_chain")
    assert at.session_state["handoff_research"]["valid"] is False
    assert at.button(key="sc_sum_submit").disabled is True
    md_text = "\n".join(m.value for m in at.markdown)
    assert "旧交接已失效" in md_text
    _click(at, "sc_dir_risk")
    assert at.button(key="sc_risk_submit").disabled is True

    # 业务函数层直调校验：禁止只靠 UI 禁用
    state_copy = dict(at.session_state)
    with pytest.raises(StaleResearchHandoffError):
        submit_workbench_approval(
            state_copy,
            source_module="supply_chain",
            order_prefix="SC-PO",
            title="试图提交失效交接单",
            role="计划员",
            idempotency_key="sc:stale:1",
            handoff_ref=old_ref,
        )
    # 独立补货（无 handoff_ref）不受影响
    ind = submit_workbench_approval(
        state_copy,
        source_module="supply_chain",
        order_prefix="SC-PO",
        title="独立补货单",
        role="计划员",
        idempotency_key="sc:ind:1",
        handoff_ref=None,
    )
    assert ind["created"] is True

    # 重新切回达标 $7 样例并重新确认交接后，提交恢复正常且幂等防重
    _click(at, "nav_research")
    pass_btn = next(b for b in at.main.button if "达标样例" in b.label)
    _click(at, pass_btn)
    _handoff_and_select_sku(at, "PF-24L-WHT")
    _click(at, "sc_handoff_bind_btn")
    assert at.session_state["handoff_research"]["valid"] is True
    _click(at, "sc_dir_summary")
    assert at.button(key="sc_sum_submit").disabled is False
    _click(at, "sc_sum_submit")
    assert len(at.session_state["sc_approvals"]) == 1
    assert at.session_state["sc_approvals"][0]["amount_display"] == "¥107,600.00"
    # 重复提交保持幂等（待审单已存在则禁用提交）
    assert at.button(key="sc_sum_submit").disabled is True


def test_item02_backend_guards_dirty_trend_down_param_change_and_pending_approve():
    """直接测 workbench_core：dirty、trend_down、参数版本变更均拦截 submit 与 approve；驳回仍允许；其他商品不受影响。"""
    all_keys = [k for k, _ in vr.STAGES]
    state: dict = {}

    p_ok = vr._build_stage_payload("宠物饮水机", "US", "normal", all_keys, False, 25.0, sale_price=30.0, purchase_cost=7.0)
    reg = register_research_outcome(state, p_ok)
    ref = {
        "research_id": reg["research_id"],
        "mode": "mock",
        "keyword": "宠物饮水机",
        "marketplace": "US",
        "param_version": reg["param_version"],
        "valid": True,
    }
    state["handoff_research"] = dict(ref)

    # 先正常建一笔待审批单
    sub = submit_workbench_approval(
        state,
        source_module="supply_chain",
        order_prefix="SC-PO",
        title="待审绑定单",
        role="计划员",
        idempotency_key="sc:ok:1",
        handoff_ref=ref,
    )
    oid = sub["record"]["order_id"]

    # 1. 其他商品触发趋势下行 → 不影响宠物饮水机
    p_other = vr._build_stage_payload("一次性塑料吸管", "US", "trend_down", all_keys, False, 25.0)
    register_research_outcome(state, p_other)
    assert validate_handoff_binding(state, ref)[0] is True

    # 2. 同商品 dirty 未确认 → 拦截批准
    set_research_dirty(state, "mock", "宠物饮水机", "US", True)
    assert validate_handoff_binding(state, ref)[0] is False
    with pytest.raises(StaleResearchHandoffError):
        review_workbench_approval(state, source_module="supply_chain", order_id=oid, action="approve", reviewer_role="审批主管")
    set_research_dirty(state, "mock", "宠物饮水机", "US", False)

    # 3. 同商品参数变更（7 → 7.20 仍达标但版本不同）→ 旧交接失效
    p_new = vr._build_stage_payload("宠物饮水机", "US", "normal", all_keys, False, 25.0, sale_price=30.0, purchase_cost=7.20)
    register_research_outcome(state, p_new)
    assert state["handoff_research"]["valid"] is False
    with pytest.raises(StaleResearchHandoffError):
        review_workbench_approval(state, source_module="supply_chain", order_id=oid, action="approve", reviewer_role="审批主管")

    # 4. 驳回始终允许（用于清理已失效的待审批单）
    rej = review_workbench_approval(state, source_module="supply_chain", order_id=oid, action="reject", reviewer_role="审批主管", reason="选品版本已失效")
    assert rej["status"] == "已驳回"

    # 5. 同商品趋势下行 → 禁止新建绑定单，且写入 error 审计
    p_td = vr._build_stage_payload("宠物饮水机", "US", "trend_down", all_keys, False, 25.0)
    register_research_outcome(state, p_td)
    with pytest.raises(StaleResearchHandoffError):
        submit_workbench_approval(
            state,
            source_module="supply_chain",
            order_prefix="SC-PO",
            title="趋势下行旧单",
            role="计划员",
            idempotency_key="sc:td:1",
            handoff_ref=ref,
        )
    assert any(r["状态结果"] == "error" and "交接" in r["脱敏原因"] for r in list_audit_rows(state))


# ── 03 (P1)：SKU 规格匹配 + 仅关联参考 + 审批依据与分模块策略版本 ────────────


def test_item03_spec_compatibility_reference_only_and_unbind():
    """2.4L 白色标准款仅兼容 PF-24L-WHT，禁止覆盖 PF-32L-SS；仅关联参考保持 3.2L 原供应商与 ¥99。"""
    assert find_compatible_skus("2.4L 白色标准款") == ["PF-24L-WHT"]
    assert check_sku_spec_compatibility("PF-24L-WHT", "2.4L 白色标准款")[0] is True
    assert check_sku_spec_compatibility("PF-32L-SS", "2.4L 白色标准款")[0] is False
    assert check_sku_spec_compatibility("PF-24L-WHT", None)[0] is False

    at = _start_app()
    _handoff_and_select_sku(at, "PF-32L-SS")
    # 规格不匹配：禁止「确认绑定并采用报价」
    assert at.button(key="sc_handoff_bind_btn").disabled is True

    # 允许「仅关联参考（报价未采用）」
    _click(at, "sc_handoff_ref_btn")
    assert at.session_state["handoff_research"]["binding_mode"] == "reference_only"
    _click(at, "sc_dir_po")
    by_sku = at.dataframe[0].value.set_index("SKU")
    assert by_sku.loc["PF-32L-SS", "1688 供应商（未审核）"] == "宁波美艾斯宠物用品有限公司"
    assert by_sku.loc["PF-32L-SS", "单价 (CNY)"] == "¥99.00"
    assert by_sku.loc["PF-24L-WHT", "单价 (CNY)"] == "¥68.00"

    # 解除绑定并清空后恢复未绑定状态
    _click(at, "sc_handoff_unbind_btn")
    assert at.session_state["handoff_research"]["binding_mode"] == "unbound"
    assert at.session_state["handoff_research"]["matched_sku"] is None


def test_item03_four_modules_policy_versions_and_cs_courtesy_label():
    """四模块审批策略版本独立区分，且客服超 30 天关怀券明确标注「备选关怀，非政策义务」。"""
    at = _start_app()
    for p, q, sc in [
        ("supply_chain", "sc", "urgent"),
        ("profit", "fin", "big_diff"),
        ("ads", "ads", "stop_loss"),
        ("cs", "cs", "high_risk"),
    ]:
        _click(at, f"nav_{p}")
        _click(at, f"{q}_pre_{sc}")
        _click(at, f"{q}_sum_submit")

    assert at.session_state["sc_approvals"][0]["policy_version"] == "sc-policy-v1.0"
    assert at.session_state["fin_approvals"][0]["policy_version"] == "fin-policy-v1.0"
    assert at.session_state["ads_approvals"][0]["policy_version"] == "ads-policy-v1.0"
    assert at.session_state["cs_approvals"][0]["policy_version"] == "cs-policy-v1.0"

    # 客服超期拒赔样例标注「备选关怀，非政策义务」
    _click(at, "nav_cs")
    _click(at, "cs_pre_policy_deny")
    _click(at, "cs_sum_submit")
    assert "备选关怀，非政策义务" in at.session_state["cs_approvals"][0]["action_type"]

    # 审计账本校验策略版本与四模块通过/驳回流转
    _click(at, "nav_approvals")
    next(s for s in at.selectbox if s.key == "simrole").select("审批主管").run()
    for lab in ["通过", "通过", "驳回", "驳回", "驳回"]:
        _click(at, next(b for b in at.main.button if b.label == lab))
    assert at.session_state["pending_approvals"] == 0
    _click(at, "nav_audit")
    audit_df = at.dataframe[0].value
    vers = set(audit_df["策略版本"].tolist())
    assert {"sc-policy-v1.0", "fin-policy-v1.0", "ads-policy-v1.0", "cs-policy-v1.0"}.issubset(vers)

@pytest.mark.parametrize("cny,expected", [("50.17", True), ("50.18", False), ("50.20", False)])
def test_final_quantity_fx_gate_uses_unrounded_cost(cny, expected):
    sku = dict(sku="PF-24L-WHT", name="2.4L", stock=580, transit=320,
               d30=24, d14=26, d7=28, weight_kg=.95, unit_cny=None,
               currency="CNY", price_tiers=[dict(min_qty=300, price=cny)],
               moq=300, supplier="test", spec="2.4L", lead_time_note="", handoff_applied=True)
    plan = vsc._compute_plan([sku], season_factor=1., lead_days=15, ship_days=16,
                             safety_days=10, handoff={"sale_price_usd":"30","target_margin_pct":"25"})
    assert plan["rows"][0]["final_qty_profit"]["passes_target"] is expected
    assert plan["profit_fail_count"] == int(not expected)
    exact = compute_research_profit(sale_price=30, purchase_cost=Decimal(cny)/Decimal("6.69"), target_margin_pct=25)
    rounded = compute_research_profit(sale_price=30, purchase_cost="7.50", target_margin_pct=25)
    assert exact["max_purchase_cny"] == 50.17
    assert exact["param_version"] != rounded["param_version"]
    assert exact["passes_target"] is expected
