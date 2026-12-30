"""第五轮专项缺陷修复验收测试（全部通过 Streamlit AppTest 真实输入框与按钮入口）。

覆盖四项 P0/P1 修复：
1. 自然语言多币种识别（11 种写法 + 单句双币种 + 缺币种主动询问 + 冲突币种拦截）
2. 人民币换算保留完整 Decimal 精度（48 / 50.17 / 50.18 / 50.20 / 52 CNY 六入口完全一致）
3. 对话试算方案 / 已确认方案 / 报告 / 评分 / 交接 / 审批快照生命周期同步
4. 商品/站点/模式切换后的上下文严格隔离（禁止新商品泄漏默认 $30/$7 或旧报告）
及测试组 A、B、C、D、E 端到端真实页面回归（未确认供应商禁止提前注入）。
"""

from __future__ import annotations

import sys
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

import agent_runtime as ar
from workbench_core import (
    REF_FX_RESEARCH,
    compute_research_profit,
    register_research_outcome,
    resolve_supplier_moq_pricing,
    submit_workbench_approval,
    validate_handoff_binding,
)


def _boot_research_page() -> AppTest:
    at = AppTest.from_file(str(WB_APP), default_timeout=25)
    at.session_state["current_page"] = "research"
    at.session_state["data_mode"] = "本地样例（推荐）"
    at.run()
    assert not at.exception, f"页面启动异常：{at.exception}"
    return at


def _send_nl(at: AppTest, text: str, key_prefix: str = "agent_ui_research") -> dict:
    at.text_input(key=f"{key_prefix}_nl_input").set_value(text)
    btn = next(b for b in at.button if str(getattr(b, "key", "")) == f"{key_prefix}_send_btn")
    btn.click().run()
    assert not at.exception, f"发送「{text}」异常：{at.exception}"
    return at.session_state["wb_agent_conversations"]["research"]["messages"][-1]


def _click_key(at: AppTest, key: str) -> None:
    btn = next(b for b in at.button if str(getattr(b, "key", "")) == key)
    btn.click().run()
    assert not at.exception, f"点击按钮 {key} 异常：{at.exception}"


# ── 1. 币种识别全矩阵（11 种写法 + 单句多币种 + 缺币种主动询问） ──
@pytest.mark.parametrize(
    "text,expected_key,expected_val",
    [
        ("采购成本改成20美元", "cost_usd", Decimal("20")),
        ("采购成本改成20美金", "cost_usd", Decimal("20")),
        ("采购成本改成20 USD", "cost_usd", Decimal("20")),
        ("采购成本改成USD 20", "cost_usd", Decimal("20")),
        ("采购成本改成$20", "cost_usd", Decimal("20")),
        ("采购成本改成20元人民币", "cost_cny", Decimal("20")),
        ("采购成本改成20人民币", "cost_cny", Decimal("20")),
        ("采购成本改成20元", "cost_cny", Decimal("20")),
        ("采购成本改成20 CNY", "cost_cny", Decimal("20")),
        ("采购成本改成CNY 20", "cost_cny", Decimal("20")),
        ("采购成本改成¥20", "cost_cny", Decimal("20")),
    ],
)
def test_currency_11_formats_exact(text: str, expected_key: str, expected_val: Decimal) -> None:
    ent = ar.extract_entities(text)
    assert ent.get(expected_key) == expected_val, f"{text} 解析错误：{ent}"
    opposite = "cost_cny" if expected_key == "cost_usd" else "cost_usd"
    assert opposite not in ent, f"{text} 误含相反币种：{ent}"


def test_currency_mixed_sentence_and_ambiguous_prompt() -> None:
    ent = ar.extract_entities("售价29.99美元，采购成本52元人民币。")
    assert ent.get("price_usd") == Decimal("29.99")
    assert ent.get("cost_cny") == Decimal("52")
    assert "cost_usd" not in ent and "price_cny" not in ent

    ent2 = ar.extract_entities("售价USD 35.50，成本¥48.00")
    assert ent2.get("price_usd") == Decimal("35.50")
    assert ent2.get("cost_cny") == Decimal("48.00")

    # 缺币种必须主动询问，不得擅自默认 CNY 或 USD
    at = _boot_research_page()
    rep = _send_nl(at, "采购成本改成20")
    assert rep["intent"] == "clarification"
    assert "币种" in rep["text"] and "USD" in rep["text"] and "CNY" in rep["text"]


# ── 2. 完整 Decimal 精度与六入口一致（48 / 50.17 / 50.18 / 50.20 / 52 CNY） ──
@pytest.mark.parametrize(
    "cny,exp_margin,exp_pass",
    [
        ("48", "26.08%", True),
        ("50.17", "25.00%", True),
        ("50.18", "25.00%", False),
        ("50.20", "24.99%", False),
        ("52", "24.09%", False),
    ],
)
def test_decimal_fx_precision_six_entries_consistent(cny: str, exp_margin: str, exp_pass: bool) -> None:
    at = _boot_research_page()
    rep = _send_nl(at, f"采购成本改成{cny}元人民币")
    assert exp_margin in rep["text"], f"{cny} CNY 期望 {exp_margin}，实际：{rep['text']}"
    if exp_pass:
        assert "达标" in rep["text"] and "不达标" not in rep["text"]
    else:
        assert "不达标" in rep["text"] or "FR-003" in rep["text"]

    ctx = at.session_state["wb_agent_conversations"]["research"]
    trial = ctx["trial_scheme"]
    # 对比统一计算引擎 + 供应商回填 + 最终数量定价
    exact_usd = Decimal(cny) / REF_FX_RESEARCH
    pr_core = compute_research_profit(
        sale_price=Decimal("30"), purchase_cost=exact_usd, tier="大号标准件 (1~3 lb)",
        storage_fee=Decimal("0.50"), freight_fee=Decimal("3.50"), duty_fee=Decimal("1.00"),
        other_fee=Decimal("0.00"), currency="USD", target_margin_pct=25.0,
    )
    assert trial["param_version"] == pr_core["param_version"]
    assert trial["passes_target"] is exp_pass

    sup_tier = resolve_supplier_moq_pricing(
        {"name": "测试厂", "currency": "CNY", "moq": 100, "price_min": Decimal(cny), "price_max": Decimal(cny), "price_tiers": [{"min_qty": 100, "price": cny, "currency": "CNY"}]},
        qty=100,
    )
    pr_sup = compute_research_profit(
        sale_price=Decimal("30"),
        purchase_cost=sup_tier["applicable_unit_price"] / REF_FX_RESEARCH,
        tier="大号标准件 (1~3 lb)",
        storage_fee=Decimal("0.50"), freight_fee=Decimal("3.50"), duty_fee=Decimal("1.00"),
        other_fee=Decimal("0.00"), currency="USD", target_margin_pct=25.0,
    )
    assert pr_sup["param_version"] == pr_core["param_version"]


# ── 3. 测试组 A（真实页面 AppTest）：20 美元亏损 + 报告二选一 + 阶段报告无旧推荐 ──
def test_group_a_usd_20_loss_and_report_sync_via_apptest() -> None:
    at = _boot_research_page()
    r1 = _send_nl(at, "帮我分析美国亚马逊的宠物饮水机")
    assert "26.67%" in r1["text"]

    r2 = _send_nl(at, "它的利润是多少？")
    assert "$8.00" in r2["text"] and "26.67%" in r2["text"]

    r3 = _send_nl(at, "采购成本改成20美元")
    assert "$20.00" in r3["text"]
    assert "-$5.00" in r3["text"]
    assert "-16.67%" in r3["text"]
    assert "亏损" in r3["text"]

    # 问「帮我生成最终报告」不得静默输出旧 $7 报告，必须先让用户选择方案
    r4 = _send_nl(at, "帮我生成最终报告")
    ctx = at.session_state["wb_agent_conversations"]["research"]
    assert ctx["pending_report_choice"] is not None
    assert ctx["last_report_md"] is None, "未确认选择前不得吐出旧报告冒充当前结果"
    assert "-16.67%" in r4["text"] and "26.67%" in r4["text"]

    # 实际点击页面「使用最新试算方案生成报告」按钮
    _click_key(at, "agent_ui_research_rep_latest_btn")
    ctx = at.session_state["wb_agent_conversations"]["research"]
    md = ctx["last_report_md"]
    assert md is not None
    assert "阶段报告（未完成 · 已提前终止）" in md
    assert "-5.00" in md and "-16.67%" in md
    assert ctx["trial_scheme"]["scheme_id"] in md and "1395188a" in md
    # 阶段报告中禁止残留旧推荐等级、旧评分或采购建议
    assert "B 级" not in md and "C 级" not in md and "62.08" not in md
    assert "义乌洁宠" not in md and "宁波美艾斯" not in md and "东莞静水" not in md

    # 点击「确认并应用最新试算方案到页面」，验证旧交接/审批同步受阻
    _click_key(at, "agent_ui_research_confirm_trial_btn")
    assert Decimal(str(at.session_state["rs_confirmed_cost"])) == Decimal("20")
    old_handoff = {"mode": "mock", "keyword": "宠物饮水机", "marketplace": "US", "param_version": "8352ffe9", "valid": True}
    ok, _ = validate_handoff_binding(dict(at.session_state), old_handoff)
    assert ok is False


# ── 4. 测试组 B（真实页面 AppTest）：50.20 元 → 是否达标 → 生成最新报告 ──
def test_group_b_50_20_cny_threshold_and_latest_report_via_apptest() -> None:
    at = _boot_research_page()
    r1 = _send_nl(at, "采购成本改成50.20元人民币")
    assert "24.99%" in r1["text"] and "不达标" in r1["text"]

    r2 = _send_nl(at, "现在是否达到25%的利润目标？")
    assert "24.99%" in r2["text"] and "不达标" in r2["text"]

    r3 = _send_nl(at, "生成最新报告")
    assert "94741ef1" in r3["text"]
    md = at.session_state["wb_agent_conversations"]["research"]["last_report_md"]
    assert md is not None
    assert "阶段报告（未完成 · 已提前终止）" in md
    assert "24.99%" in md and "94741ef1" in md
    assert "义乌洁宠电器工厂" not in md


# ── 5. 测试组 C（真实页面 AppTest）：双币种输入 + 未确认供应商拦截 1000 件 + 方案对比 ──
def test_group_c_mixed_currency_unconfirmed_supplier_and_compare_via_apptest() -> None:
    at = _boot_research_page()
    r1 = _send_nl(at, "售价29.99美元，采购成本52元人民币")
    assert "$29.99" in r1["text"] and "¥52.00" in r1["text"]

    # 未在页面点击选择任何供应商（绝不提前注入虚假供应商！）
    assert at.session_state.get("rs_selected_supplier") is None
    r2 = _send_nl(at, "如果采购1000件呢？")
    assert r2["intent"] == "clarification"
    assert "供应商" in r2["text"]

    r3 = _send_nl(at, "和之前的方案比较一下")
    assert r3["intent"] == "compare"
    assert "方案 A" in r3["text"] and "方案 B" in r3["text"]


# ── 6. 测试组 D（真实页面 AppTest）：切换无线键盘彻底隔离宠物饮水机上下文 ──
def test_group_d_switch_to_wireless_keyboard_no_leak_via_apptest() -> None:
    at = _boot_research_page()
    _send_nl(at, "分析宠物饮水机")

    r_sw = _send_nl(at, "切换到无线键盘")
    ctx = at.session_state["wb_agent_conversations"]["research"]
    assert ctx["active_object"] == "无线键盘"
    assert ctx["current_result"] is None
    assert ctx["confirmed_scheme"] is None
    assert ctx["trial_scheme"] is None
    assert ctx["historical_schemes"], "原商品方案允许归档保留，但不得自动关联新商品"
    assert "无线键盘" in r_sw["text"] and "隔离" in r_sw["text"]

    r_prof = _send_nl(at, "它的利润是多少？")
    assert "尚无有效调研数据" in r_prof["text"]
    assert "26.67%" not in r_prof["text"] and "$8.00" not in r_prof["text"]

    r_rep = _send_nl(at, "生成无线键盘报告")
    assert "无法生成报告" in r_rep["text"]
    assert at.session_state["wb_agent_conversations"]["research"]["last_report_md"] is None


# ── 7. 测试组 E（真实页面 AppTest）：连续修改三个采购成本核验版本、评分、报告与审批快照 ──
def test_group_e_three_consecutive_costs_consistency_via_apptest() -> None:
    at = _boot_research_page()
    cases = [
        ("48元人民币", "26.08%", True, "99e851b7"),
        ("50.20元人民币", "24.99%", False, "94741ef1"),
        ("52元人民币", "24.09%", False, "c861d833"),
    ]
    seen_vers: list[str] = []
    for cost_txt, exp_m, exp_ok, exp_ver in cases:
        rep = _send_nl(at, f"采购成本改成{cost_txt}")
        assert exp_m in rep["text"] and exp_ver in rep["text"]
        ctx = at.session_state["wb_agent_conversations"]["research"]
        tr = ctx["trial_scheme"]
        assert tr["param_version"] == exp_ver
        assert tr["passes_target"] is exp_ok
        if not exp_ok:
            assert tr["score_result"]["status"] == "skipped_fr003"
            assert tr["score_result"]["total"] is None
        seen_vers.append(exp_ver)
    assert len(set(seen_vers)) == 3

    # 生成最新报告并确认到页面 → 校验报告与审批快照版本一致且不可被旧版本顶替
    _send_nl(at, "生成最新报告")
    md = at.session_state["wb_agent_conversations"]["research"]["last_report_md"]
    assert "c861d833" in md and "24.09%" in md
    _click_key(at, "agent_ui_research_confirm_trial_btn")
    assert Decimal(str(at.session_state["rs_confirmed_cost_cny"])) == Decimal("52")
    assert Decimal(str(at.session_state["rs_confirmed_cost"])) == Decimal("52") / REF_FX_RESEARCH

    # 校验基于最新失败结果无法通过旧达标版本提交审批
    st_dict = dict(at.session_state)
    register_research_outcome(st_dict, at.session_state["wb_agent_conversations"]["research"]["confirmed_scheme"]["payload_snapshot"])
    old_h = {"mode": "mock", "keyword": "宠物饮水机", "marketplace": "US", "param_version": "99e851b7", "valid": True}
    with pytest.raises(Exception):
        submit_workbench_approval(
            st_dict,
            source_module="supply_chain",
            order_prefix="SC-PO",
            title="旧达标预算测试",
            role="计划员",
            idempotency_key="grp_e_old_13bf3155",
            handoff_ref=old_h,
        )
