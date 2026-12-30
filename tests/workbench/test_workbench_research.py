"""步骤 03 & 04 专项测试：统一利润口径、FR-003 拦截、交接校验与十章完整报告。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WB_ROOT = REPO_ROOT / "streamlit_workbench"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(WB_ROOT) not in sys.path:
    sys.path.insert(0, str(WB_ROOT))

import views.research as vr
from workbench_core import (
    build_research_markdown_report,
    can_handoff_research,
    compute_research_profit,
    pick_target_category_row,
    resolve_supplier_moq_pricing,
    sanitize_filename,
)

EXPECTED_CHAPTERS = [
    "## 1. 执行摘要",
    "## 2. 市场概览",
    "## 3. 趋势分析",
    "## 4. 竞品分析",
    "## 5. 利润测算",
    "## 6. 关键词策略",
    "## 7. 评论洞察",
    "## 8. 供应商信息",
    "## 9. 综合评分与建议",
    "## 10. 下一步行动建议",
]
ALL_KEYS = [k for k, _ in vr.STAGES]


@pytest.mark.parametrize(
    "cost,target,exp_net,exp_margin,exp_max,exp_pass,exp_loss",
    [
        (8.0, 25.0, 7.0, 23.33, 7.50, False, False),
        (8.0, 20.0, 7.0, 23.33, 9.00, True, False),
        (7.50, 25.0, 7.50, 25.00, 7.50, True, False),
        (7.0, 25.0, 8.0, 26.67, 7.50, True, False),
        (20.0, 25.0, -5.0, -16.67, 7.50, False, True),
    ],
)
def test_step03_profit_reverification_table(cost, target, exp_net, exp_margin, exp_max, exp_pass, exp_loss):
    res = compute_research_profit(
        sale_price=30.0,
        purchase_cost=cost,
        tier="大号标准件 (1~3 lb)",
        storage_fee=0.50,
        freight_fee=3.50,
        duty_fee=1.00,
        other_fee=0.00,
        currency="USD",
        target_margin_pct=target,
    )
    assert res["status"] == "ok"
    assert res["fees"] == pytest.approx(15.00)
    assert res["net"] == pytest.approx(exp_net)
    assert res["margin"] == pytest.approx(exp_margin)
    assert res["max_purchase_price"] == pytest.approx(exp_max)
    assert res["passes_target"] is exp_pass
    assert res["is_loss"] is exp_loss
    if exp_pass:
        assert res["max_purchase_for_handoff"] == pytest.approx(exp_max)
    else:
        assert res["max_purchase_for_handoff"] is None


def test_step03_dynamic_referral_unreachable_and_invalid_inputs():
    # 售价改变时佣金同步按 15% 重算（40 * 15% = 6.00）
    r40 = compute_research_profit(sale_price=40.0, purchase_cost=8.0, tier="大号标准件 (1~3 lb)")
    assert r40["referral"] == pytest.approx(6.00)
    assert r40["fees"] == pytest.approx(16.50)

    # 目标利润率不可达 → max < 0，禁止带入补货
    unreach = compute_research_profit(sale_price=10.0, purchase_cost=1.0, tier="大号标准件 (1~3 lb)", target_margin_pct=25.0)
    assert unreach["target_unreachable"] is True
    assert unreach["max_purchase_price"] < 0
    assert unreach["max_purchase_for_handoff"] is None
    assert unreach["passes_target"] is False

    # 售价非正 / 必填缺失均拦截
    bad_zero = compute_research_profit(sale_price=0.0, purchase_cost=5.0, tier="大号标准件 (1~3 lb)")
    assert bad_zero["status"] == "invalid"
    assert bad_zero["max_purchase_price"] is None

    bad_none = compute_research_profit(sale_price=30.0, purchase_cost=None, tier="大号标准件 (1~3 lb)")
    assert bad_none["status"] == "invalid"


def test_step03_fr003_payload_gating_and_handoff_rules():
    # 成本 8 / 目标 25% → 第 7 步停止，8/9 跳过，禁止交接
    p_stop = vr._build_stage_payload("宠物饮水机", "US", "below_target", ALL_KEYS, False, 25.0, sale_price=30.0, purchase_cost=8.0)
    assert p_stop["stopped"] is True
    assert p_stop["stop_stage"] == "profit"
    assert p_stop["statuses"]["profit"] == "stop"
    assert p_stop["statuses"]["supplier"] == "skip"
    assert p_stop["statuses"]["score"] == "skip"
    assert p_stop["scores"] == []
    assert p_stop["suppliers"] == []
    allow, _ = can_handoff_research(p_stop)
    assert allow is False

    # 成本 7.50 / 目标 25% → 等于目标可继续，交接上限严格 7.50
    p_eq = vr._build_stage_payload("宠物饮水机", "US", "normal", ALL_KEYS, False, 25.0, sale_price=30.0, purchase_cost=7.50)
    assert p_eq["stopped"] is False
    assert p_eq["profit_result"]["max_purchase_for_handoff"] == pytest.approx(7.50)
    assert can_handoff_research(p_eq)[0] is True

    # dirty 状态禁止交接
    assert can_handoff_research(p_eq, is_dirty=True)[0] is False

    # 成本 7 / 目标 25% → 完整九阶段
    p_ok = vr._build_stage_payload("宠物饮水机", "US", "normal", ALL_KEYS, False, 25.0, sale_price=30.0, purchase_cost=7.0)
    assert p_ok["stopped"] is False
    assert len(p_ok["scores"]) == 5
    assert p_ok["score_result"]["status"] == "ok"

    # 趋势下行 → 第 2 步停止，3..9 跳过
    p_td = vr._build_stage_payload("一次性塑料吸管", "US", "trend_down", ALL_KEYS, False, 25.0)
    assert p_td["stopped"] is True
    assert p_td["stop_stage"] == "trend"
    assert p_td["statuses"]["profit"] == "skip"
    assert p_td["statuses"]["score"] == "skip"
    assert can_handoff_research(p_td)[0] is False


def test_step04_ten_chapter_reports_and_fr013_fallback():
    # 1. 达标报告：十章齐全、无写死旧值冲突
    p_ok = vr._build_stage_payload("宠物饮水机", "US", "normal", ALL_KEYS, False, 25.0, sale_price=30.0, purchase_cost=7.0)
    r_ok = vr._build_markdown_report(p_ok)
    pos = [r_ok.index(ch) for ch in EXPECTED_CHAPTERS]
    assert pos == sorted(pos)
    assert "采购成本：7.00 USD" in r_ok
    assert "单件净利润：8.00 USD（净利润率 26.67%）" in r_ok
    assert "最高可接受采购价：7.50 USD" in r_ok
    assert "与原基准样例对比" in r_ok  # 明确区分基准与当前测算

    # 2. 亏损报告（成本 20）：标题标明未完成，正文明确亏损，无伪造评分
    p_loss = vr._build_stage_payload("宠物饮水机", "US", "loss", ALL_KEYS, False, 25.0, sale_price=30.0, purchase_cost=20.0)
    r_loss = vr._build_markdown_report(p_loss)
    assert "未完成 · 已提前终止" in r_loss
    assert "亏损" in r_loss
    assert "采购成本：20.00 USD" in r_loss
    assert "-5.00 USD" in r_loss
    assert "**未评分**" in r_loss

    # 3. 趋势下行阶段报告
    p_td = vr._build_stage_payload("一次性塑料吸管", "US", "trend_down", ALL_KEYS, False, 25.0)
    r_td = vr._build_markdown_report(p_td)
    assert "未完成 · 已提前终止" in r_td
    assert "趋势" in r_td
    assert "**未评分**" in r_td

    # 4. 缺数据降级报告
    p_deg = vr._build_stage_payload("无线颈挂风扇", "US", "degraded", ALL_KEYS, False, 25.0)
    r_deg = vr._build_markdown_report(p_deg)
    assert "降级" in r_deg
    assert "待核实" in r_deg

    # 5. FR-013 回退：畸形 payload 不崩溃且输出脱敏 JSON
    bad_payload = {"query": "x", "mp": "US", "mode": "mock", "profit_result": "NOT_A_DICT", "evidence_rows": [{"证据": "token sk_1234567890abcdefghij"}]}
    r_fb = build_research_markdown_report(bad_payload)
    assert "FR-013 脱敏 JSON 回退" in r_fb
    assert "sk_1234567890abcdefghij" not in r_fb
    assert "***REDACTED***" in r_fb

    # 6. 非法文件名字符过滤
    assert all(ch not in sanitize_filename('pet/water:fountain*?"<>|test') for ch in '\\/:*?"<>|')


def test_1688_tiered_moq_pricing_and_category_and_trend_math():
    """回归：严禁拿大宗最低阶梯价乘以 MOQ；类目选目标节点而非滤芯；趋势增长与曲线一致。"""
    sups = vr._demo_suppliers()
    expected = {
        "义乌洁宠电器工厂": (300, "52.00", "15600.00"),
        "宁波美艾斯宠物用品有限公司": (200, "75.00", "15000.00"),
        "东莞静水科技实业": (100, "90.00", "9000.00"),
    }
    assert len(sups) == 3
    for s in sups:
        pr = resolve_supplier_moq_pricing(s)
        exp_qty, exp_unit, exp_total = expected[s["name"]]
        assert pr["qty"] == exp_qty
        assert f"{pr['applicable_unit_price']:.2f}" == exp_unit
        assert f"{pr['first_batch_amount']:.2f}" == exp_total

    # 边界：未达最低门槛 / 缺 MOQ / 无阶梯仅区间 / 币种冲突 → 一律待核实（None）
    assert resolve_supplier_moq_pricing(sups[2], qty=50)["first_batch_amount"] is None
    assert resolve_supplier_moq_pricing({**sups[0], "moq": None})["first_batch_amount"] is None
    assert resolve_supplier_moq_pricing({"name": "X", "currency": "CNY", "moq": 100, "price_min": "48", "price_max": "62"})["first_batch_amount"] is None
    assert resolve_supplier_moq_pricing({**sups[0], "currency_conflict": True})["first_batch_amount"] is None

    # 报告第 2/3/8 章实测内容核对
    p_ok = vr._build_stage_payload("宠物饮水机", "US", "normal", ALL_KEYS, False, 25.0, sale_price=30.0, purchase_cost=7.0)
    assert pick_target_category_row(p_ok["category_rows"])["节点名称"] == "Fountains"
    rpt = vr._build_markdown_report(p_ok)
    assert "Fountains（2975263011" in rpt
    assert "Filter Cartridges" not in rpt.split("## 3. 趋势分析")[0]
    assert "15,600.00 CNY" in rpt and "15,000.00 CNY" in rpt and "9,000.00 CNY" in rpt
    assert "14,400.00" not in rpt and "13,600.00" not in rpt and "8,200.00" not in rpt
    assert "+13.73%" in rpt and "+3.23%" not in rpt

    # 未达标/趋势下行：动态计算一致
    p_td = vr._build_stage_payload("一次性塑料吸管", "US", "trend_down", ALL_KEYS, False, 25.0)
    assert "-19.78%" in p_td["trend_growth"]
    assert "-21.4%" not in p_td["trend_growth"]

    # 供应链交接未确认 matched_sku / binding_mode / 规格时，不得静默覆盖 PF-24L-WHT 默认单价
    import views.supply_chain as vsc
    skus_unconfirmed = vsc._build_skus("standard", {"keyword": "宠物饮水机", "suggested_cost_cny": "52.00", "moq": 300, "matched_sku": None})
    pf = next(x for x in skus_unconfirmed if x["sku"] == "PF-24L-WHT")
    assert pf["unit_cny"] == pytest.approx(68.00)
    skus_missing_spec = vsc._build_skus("standard", {"keyword": "宠物饮水机", "suggested_cost_cny": "52.00", "moq": 300, "matched_sku": "PF-24L-WHT"})
    pf_ms = next(x for x in skus_missing_spec if x["sku"] == "PF-24L-WHT")
    assert pf_ms["unit_cny"] == pytest.approx(68.00)
    skus_confirmed = vsc._build_skus(
        "standard",
        {
            "keyword": "宠物饮水机",
            "suggested_cost_cny": "52.00",
            "moq": 300,
            "matched_sku": "PF-24L-WHT",
            "binding_mode": "applied",
            "supplier_spec": "2.4L 白色标准款",
            "supplier_currency": "CNY",
        },
    )
    pf_ok = next(x for x in skus_confirmed if x["sku"] == "PF-24L-WHT")
    assert pf_ok["unit_cny"] == pytest.approx(52.00)


def test_market_simulation_separate_from_real_report_and_scores():
    from copy import deepcopy
    from workbench_core import market_demo_text, simulated_market_rows
    p = vr._build_stage_payload("测试商品", "US", "normal", ALL_KEYS, False, 25.0)
    original = deepcopy(p)
    text = market_demo_text(p)
    rows = simulated_market_rows("测试商品", "US")
    assert "全部为模拟数据" in text and text in vr._build_markdown_report(p)
    assert f"{sum(r[2] for r in rows):,} 件" in text
    assert f"{sum(r[1]*r[2] for r in rows)/100:,.2f}" in text
    assert original == p
    p["mode"] = "real"
    assert market_demo_text(p) == text
    assert "模拟近 30 天销量" not in vr._build_markdown_report(p)
    p["market_stats"]["sales_volume"] = 0
    assert not market_demo_text(p)
    p["market_stats"] = {}
    p["statuses"]["market"] = "skip"
    assert not market_demo_text(p)
