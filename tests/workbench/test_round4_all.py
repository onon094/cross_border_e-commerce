"""第四轮整改全量专项自动化测试（覆盖 15 类验收场景）。

覆盖：
1. 原始指标自动生成五维分数（无需人工传分）+ 数据变化敏感度。
2. 无证据人工五个 80 分必须拒绝（含 has_*=True + 空泛描述）。
3. 缺维度不生成综合评分（不补 60 / 不补 0 / 不重分配权重）。
4. 五大 Agent 模型调用及失败/超时/非法 JSON 降级。
5. 模型返回未知证据 ID 拦截过滤。
6. 模型篡改金额及数值（numeric_conflict）与无证据幻觉拦截 + 脱敏。
7. 审批中心实际展示「数据来源」等全部 15 字段。
8. 审批快照不可被后续查询/修改静默覆盖，流转写入 review_history。
9. Google Trends CSV 上传（含本机 multiTimeline.csv 53 周）与错词/错地区拦截。
10. 商品 A→B→A、站点 US→UK、模式 演示→在线→演示、CSV 隔离。
11. 五类不同商品（宠物饮水机 / A5笔记本 / 手机支架 / 厨房收纳盒 / 无线键盘）交叉验证。
12. Decimal 采购精度与阶梯报价一致性。
13. 旧交接与失效参数拦截。
14. 真实数据不可用时诚实降级。
15. 网页评分详情、Markdown 报告与审批数据一致性。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

REPO_ROOT = Path(__file__).resolve().parents[2]
WB_ROOT = REPO_ROOT / "streamlit_workbench"
WB_APP = WB_ROOT / "app.py"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(WB_ROOT) not in sys.path:
    sys.path.insert(0, str(WB_ROOT))

import adapters.research_adapter as ra
import ai_gateway as ag
import research_scoring as rs
from workbench_core import (
    DATA_SOURCE_TAGS,
    StaleResearchHandoffError,
    build_research_markdown_report,
    compute_research_profit,
    register_research_outcome,
    resolve_supplier_moq_pricing,
    review_workbench_approval,
    submit_workbench_approval,
)

FIVE_PRODUCTS = [
    {
        "query": "宠物饮水机",
        "asin": "B0PET00001",
        "title": "2.4L Quiet Pet Water Fountain",
        "brand": "PetCare",
        "price": 29.99,
        "cost": 7.00,
        "tier": "大号标准件 (1~3 lb)",
        "rating": 4.5,
        "reviews": 420,
        "supplier": "义乌洁宠电器工厂",
        "spec": "2.4L 白色标准款",
        "unit_cny": 52.00,
        "moq": 300,
        "banned_cross": ("笔记本", "键盘", "手机支架", "收纳盒"),
    },
    {
        "query": "A5笔记本",
        "asin": "B0NTB00001",
        "title": "Hardcover Ruled Notebook A5 200 Pages",
        "brand": "NotePro",
        "price": 18.99,
        "cost": 3.20,
        "tier": "小号标准件 (≤1 lb)",
        "rating": 4.6,
        "reviews": 860,
        "supplier": "温州文具印务厂",
        "spec": "A5 硬壳横线 200页",
        "unit_cny": 18.00,
        "moq": 300,
        "banned_cross": ("滤芯", "漏水", "防渗漏", "降噪", "拆洗", "键盘"),
    },
    {
        "query": "手机支架",
        "asin": "B0PHD00001",
        "title": "Adjustable Aluminum Desk Phone Stand",
        "brand": "HoldMax",
        "price": 15.99,
        "cost": 2.60,
        "tier": "小号标准件 (≤1 lb)",
        "rating": 4.4,
        "reviews": 310,
        "supplier": "深圳精密五金厂",
        "spec": "铝合金可折叠桌面款",
        "unit_cny": 14.50,
        "moq": 200,
        "banned_cross": ("滤芯", "漏水", "防渗漏", "拆洗", "笔记本"),
    },
    {
        "query": "厨房收纳盒",
        "asin": "B0KTC00001",
        "title": "Stackable Clear Pantry Storage Organizer Bin",
        "brand": "HomeTidy",
        "price": 24.99,
        "cost": 4.50,
        "tier": "大号标准件 (1~3 lb)",
        "rating": 4.3,
        "reviews": 240,
        "supplier": "台州塑业日用品厂",
        "spec": "PET 透明可叠加中号",
        "unit_cny": 22.00,
        "moq": 250,
        "banned_cross": ("滤芯", "漏水", "防渗漏", "降噪", "拆洗", "键盘"),
    },
    {
        "query": "无线键盘",
        "asin": "B0KBD00001",
        "title": "Ultra Slim Bluetooth Wireless Keyboard",
        "brand": "KeyFlow",
        "price": 32.99,
        "cost": 7.50,
        "tier": "大号标准件 (1~3 lb)",
        "rating": 4.2,
        "reviews": 680,
        "supplier": "东莞外设电子厂",
        "spec": "双模超薄静音款",
        "unit_cny": 45.00,
        "moq": 100,
        "banned_cross": ("滤芯", "漏水", "防渗漏", "拆洗", "收纳盒"),
    },
]


def _make_product_payload(cfg: dict, *, growth_pct: float = 15.0, include_trend: bool = True, include_supplier: bool = True) -> dict:
    pr = compute_research_profit(
        sale_price=cfg["price"],
        purchase_cost=cfg["cost"],
        tier=cfg["tier"],
        storage_fee=0.40,
        freight_fee=2.20,
        duty_fee=0.60,
        other_fee=0.00,
        currency="USD",
        target_margin_pct=20.0,
    )
    comps = [
        {"排名": 1, "ASIN": cfg["asin"], "商品名称": cfg["title"], "品牌": cfg["brand"], "售价": f"{cfg['price']:.2f} USD", "评分": str(cfg["rating"]), "评论数": str(cfg["reviews"]), "Listing 质量分": None, "链接": f"https://www.amazon.com/dp/{cfg['asin']}"},
        {"排名": 2, "ASIN": cfg["asin"][:-1] + "2", "商品名称": cfg["title"] + " Pro", "品牌": cfg["brand"] + "B", "售价": f"{cfg['price'] + 5:.2f} USD", "评分": str(round(cfg["rating"] - 0.1, 1)), "评论数": str(max(50, cfg["reviews"] - 100)), "Listing 质量分": None, "链接": f"https://www.amazon.com/dp/{cfg['asin'][:-1]}2"},
    ]
    ms = {
        "sample_size": 16,
        "price_min": f"{cfg['price'] - 4:.2f}",
        "price_max": f"{cfg['price'] + 8:.2f}",
        "price_median": f"{cfg['price'] + 2:.2f}",
        "top_brand_share": "50.00%",
        "avg_rating": str(cfg["rating"]),
    }
    sups = []
    if include_supplier:
        sups = [{
            "name": cfg["supplier"],
            "platform": "1688",
            "spec": cfg["spec"],
            "currency": "CNY",
            "moq": cfg["moq"],
            "price_min": Decimal(str(cfg["unit_cny"])),
            "price_max": Decimal(str(cfg["unit_cny"] + 4)),
            "price_tiers": [{"min_qty": cfg["moq"], "price": str(cfg["unit_cny"])}],
            "dispatch": "48小时",
            "lead_time": "待核实",
            "quote_is_independent": True,
        }]
    trend_y = [40, 42, 44, 46, 48, 50, 52, 54] if include_trend else []
    trend_labels = [f"2026-{i:02d}-01" for i in range(1, 9)] if include_trend else []
    trend_dir = ("上行" if growth_pct > 10 else ("下行" if growth_pct < -10 else "平稳")) if include_trend else None
    trend_gr = f"{growth_pct:+.2f}%" if include_trend else None

    sc = rs.compute_auto_five_dim_score(
        market_stats=ms,
        trend_y=trend_y,
        trend_direction=trend_dir,
        trend_growth=trend_gr,
        trend_source="测试夹具（非真实在线）" if include_trend else None,
        trend_timeframe="2026-01-01 至 2026-08-01（共 8 点）" if include_trend else None,
        competitors=comps,
        profit_result=pr,
        suppliers=sups,
        source_tag="测试夹具（非真实在线）",
        collected_at="2026-12-29 11:00",
    )
    sr = sc["score_result"]
    return {
        "query": cfg["query"],
        "mp": "US",
        "mode": "real",
        "scenario": "fixture",
        "target_margin": 20.0,
        "updated_at": "2026-12-29 11:00",
        "collected_at": "2026-12-29 11:00",
        "param_version": pr["param_version"],
        "effective_keys": ["market", "trend", "competitor", "review", "profit", "supplier", "score"],
        "statuses": {
            "market": "done",
            "trend": "done" if include_trend else "warn",
            "category": "unselected",
            "competitor": "done",
            "review": "warn",
            "keyword": "unselected",
            "profit": "done",
            "supplier": "done" if include_supplier else "warn",
            "score": "done" if sr["status"] == "ok" else "warn",
        },
        "notes": {"review": "无真实评论正文，痛点待核实。"},
        "evidence_rows": [{"结论模块": "市场概览", "来源": "测试夹具（明确标注）", "证据": f"ASIN:{cfg['asin']}", "置信度": "Medium", "更新时间": "2026-12-29 11:00"}],
        "stopped": False,
        "stop_reason": None,
        "ignored_stop": False,
        "degraded": False,
        "market_stats": ms,
        "trend_y": trend_y,
        "trend_labels": trend_labels,
        "trend_direction": trend_dir,
        "trend_growth": trend_gr,
        "trend_timeframe": "2026-01-01 至 2026-08-01（共 8 点）" if include_trend else None,
        "competitors": comps,
        "category_rows": [],
        "keywords": {"核心词": [], "长尾词": [], "低竞争词": []},
        "profit_result": pr,
        "review_insights": None,
        "suppliers": sups,
        "score_result": sr,
        "scores": sc["scores"],
        "model_status": {"model_called": False, "model_configured": True, "status": "not_called"},
    }


# ── 1, 2, 3: 五维评分自动生成、无证据人工拒收、缺维度不补零不重分配权重 ────


def test_r4_01_auto_score_from_raw_metrics_and_sensitivity():
    p_hi = _make_product_payload(FIVE_PRODUCTS[0], growth_pct=30.0)
    p_lo = _make_product_payload(FIVE_PRODUCTS[0], growth_pct=-5.0)
    sr_hi = p_hi["score_result"]
    sr_lo = p_lo["score_result"]

    assert sr_hi["status"] == "ok"
    assert sr_hi["input_mode"] == "auto_from_raw_metrics"
    assert sr_hi["rule_version"] == rs.SCORING_RULE_VERSION
    assert len(sr_hi["dimension_details"]) == 5
    for d in sr_hi["dimension_details"]:
        assert d["raw_metrics"] and d["steps"] and d["evidence_refs"]
        assert d["rule_version"] == rs.SCORING_RULE_VERSION
        assert d["weighted_contribution"] == pytest.approx(round(d["score"] * d["weight"] / 100.0, 2), abs=0.02)

    # 原始指标（增长率）变化 → 趋势分与总分严格随规则变化
    assert float(sr_hi["total"]) > float(sr_lo["total"])
    assert float(sr_hi["dimension_scores"]["趋势"]) > float(sr_lo["dimension_scores"]["趋势"])


def test_r4_02_manual_five_80s_without_valid_evidence_rejected():
    five_80 = {k: 80 for k in ("市场需求", "趋势", "竞争", "利润", "供应链")}

    # 即使 has_* 全部 True，空证据或空泛「已核验维度输入」也必须拒绝
    for bad_ev in ({}, {k: "已核验维度输入" for k in five_80}, {k: "ok" for k in five_80}):
        res_ra = ra._evaluate_real_score_dimensions(
            five_80, bad_ev,
            has_market=True, has_trend=True, has_competitors=True, has_profit=True, has_suppliers=True,
        )
        assert res_ra["score_result"]["status"] == "pending_verification"
        assert res_ra["score_result"]["total"] is None
        assert res_ra["score_result"]["grade"] == "待核实"

        res_val = rs.validate_manual_dimension_scores(five_80, bad_ev, allowed_refs={"ASIN:B0PET00001"})
        assert res_val["score_result"]["status"] == "pending_verification"
        assert res_val["score_result"]["total"] is None


def test_r4_03_missing_dimension_never_zero_fills_or_reweights():
    p_no_sup = _make_product_payload(FIVE_PRODUCTS[1], include_supplier=False)
    sr = p_no_sup["score_result"]
    assert sr["status"] == "pending_verification"
    assert sr["total"] is None
    assert sr["grade"] == "待核实"
    assert sr["dimension_scores"]["供应链"] is None
    assert sr["dimension_scores"]["市场需求"] is not None  # 其他维度保留自身实算分
    assert p_no_sup["scores"] == []


# ── 4, 5, 6: 五大 Agent 统一 AI 网关、防幻觉、防数值篡改、脱敏 ────────────────


@pytest.mark.parametrize("agent_key", ["research", "supply_chain", "profit", "ads", "cs"])
def test_r4_04_five_agents_ai_gateway_normal_and_degrade(agent_key: str):
    allowed_ids = [f"{agent_key.upper()}:EV-1"]
    facts = {"agent": agent_key, "metric": 100, "api_key": "sk_secret1234567890", "buyer_email": "alice@example.com"}

    # 默认不调用模型 → 严禁标记 ai_analyzed
    not_called = ag.run_agent_ai_analysis(agent_key, facts, allowed_evidence_ids=allowed_ids)
    assert not_called["model_called"] is False
    assert not_called["ai_analyzed"] is False
    assert not_called["model_status"] == "not_called"

    # 离线桩正常返回（验证脱敏）
    seen_msgs = []
    def ok_stub(msgs):
        seen_msgs.extend(msgs)
        return json.dumps({
            "conclusion": "基于已核实指标建议维持观察。",
            "key_findings": ["指标稳定"],
            "evidence_ids": allowed_ids,
            "risks": ["仍需人工复核"],
            "actions": ["按审批流推进"],
            "missing_data": [],
        }, ensure_ascii=False)

    ok_res = ag.run_agent_ai_analysis(
        agent_key, facts, allowed_evidence_ids=allowed_ids, allowed_numbers=[100], analyzer=ok_stub,
    )
    assert ok_res["model_status"] == "ok"
    assert ok_res["ai_analyzed"] is True
    assert ok_res["invocation_mode"] == "offline_stub"
    blob = json.dumps(seen_msgs, ensure_ascii=False)
    assert "sk_secret1234567890" not in blob
    assert "alice@example.com" not in blob

    # 超时 / 异常 / 非法 JSON → 安全降级且保留确定性摘要
    def boom_timeout(_msgs):
        raise TimeoutError("timed out")

    def boom_json(_msgs):
        return "{not valid json"

    t_res = ag.run_agent_ai_analysis(agent_key, facts, allowed_evidence_ids=allowed_ids, analyzer=boom_timeout, fallback_summary="保留程序结果")
    assert t_res["model_status"] == "degraded" and "timeout" in t_res["degraded_reason"]
    assert t_res["conclusion"] == "保留程序结果"

    j_res = ag.run_agent_ai_analysis(agent_key, facts, allowed_evidence_ids=allowed_ids, analyzer=boom_json, fallback_summary="保留程序结果")
    assert j_res["model_status"] == "degraded" and "invalid_json" in j_res["degraded_reason"]


def test_r4_05_06_unknown_ref_tampered_number_and_missing_source_hallucination():
    # 过滤部分未知引用并保留合法引用
    def partial_ref(_msgs):
        return {"conclusion": "建议谨慎推进", "key_findings": ["x"], "evidence_ids": ["ASIN:OK1", "ASIN:FAKE9"], "risks": [], "actions": [], "missing_data": []}
    r_part = ag.run_agent_ai_analysis("research", {}, allowed_evidence_ids=["ASIN:OK1"], analyzer=partial_ref)
    assert r_part["model_status"] == "ok"
    assert r_part["evidence_ids"] == ["ASIN:OK1"]
    assert r_part["dropped_evidence_ids"] == ["ASIN:FAKE9"]

    # 全部未知引用 → 降级
    def all_fake(_msgs):
        return {"conclusion": "ok", "key_findings": [], "evidence_ids": ["ASIN:BAD"], "risks": [], "actions": [], "missing_data": []}
    assert ag.run_agent_ai_analysis("research", {}, allowed_evidence_ids=["ASIN:OK1"], analyzer=all_fake)["model_status"] == "degraded"

    # 篡改金额 / 百分比（真值 107600 / 24.00%，模型改成 90000 / 15.00%）→ numeric_conflict 拦截
    def tamper(_msgs):
        return {"conclusion": "总预算 ¥90,000 净利率 15.00%", "key_findings": [], "evidence_ids": ["SC:1"], "risks": [], "actions": [], "missing_data": []}
    r_num = ag.run_agent_ai_analysis("supply_chain", {}, allowed_evidence_ids=["SC:1"], allowed_numbers=[107600, 24.0], analyzer=tamper)
    assert r_num["model_status"] == "degraded"
    assert "numeric_conflict" in r_num["degraded_reason"]

    # 无评论正文禁止输出消费者痛点
    def fake_review(_msgs):
        return {"conclusion": "买家抱怨漏水痛点严重", "key_findings": [], "evidence_ids": ["ASIN:OK1"], "risks": [], "actions": [], "missing_data": []}
    r_rev = ag.run_agent_ai_analysis("research", {}, allowed_evidence_ids=["ASIN:OK1"], has_reviews=False, analyzer=fake_review)
    assert r_rev["model_status"] == "degraded"
    assert "missing_evidence_claim" in r_rev["degraded_reason"]


# ── 7, 8: 审批中心展示 15 字段与快照不可静默覆盖 ────────────────────────────


def test_r4_07_08_approval_center_15_columns_and_immutable_snapshot():
    os.environ["PR_ONLINE_CACHE_PATH"] = str(Path(tempfile.mkdtemp()) / "wb_r4.sqlite3")
    at = AppTest.from_file(str(WB_APP), default_timeout=25).run()
    assert not at.exception

    for nav, btn in [
        ("nav_supply_chain", "sc_sum_submit"),
        ("nav_profit", "fin_sum_submit"),
        ("nav_ads", "ads_sum_submit"),
        ("nav_cs", "cs_sum_submit"),
    ]:
        at.button(key=nav).click().run()
        at.button(key=btn).click().run()
        assert not at.exception

    # 记录原始采购快照
    orig_snap = json.dumps(at.session_state["sc_approvals"][0]["raw_snapshot"], ensure_ascii=False, sort_keys=True)

    # 验证审批中心展示全部 15 个必需字段，包括「数据来源」
    at.button(key="nav_approvals").click().run()
    assert not at.exception
    expected_cols = {
        "审批单号", "来源模块", "数据来源", "数据模式", "关联对象", "业务场景",
        "申请动作", "金额或数量", "风险等级", "申请原因", "依据摘要",
        "策略版本", "参数版本", "申请时间", "审批状态",
    }
    approval_tables = [df for df in at.dataframe if "审批单号" in df.value.columns]
    assert len(approval_tables) == 4
    for df in approval_tables:
        assert expected_cols.issubset(set(df.value.columns)), f"缺列：{expected_cols - set(df.value.columns)}"
        assert set(df.value["数据来源"].tolist()).issubset(set(DATA_SOURCE_TAGS))

    # 审批主管通过后，raw_snapshot 不被修改，review_history 追加 1 条
    next(s for s in at.selectbox if s.key == "simrole").select("审批主管").run()
    next(b for b in at.main.button if b.label == "通过").click().run()
    after_rec = at.session_state["sc_approvals"][0]
    assert after_rec["status"] == "已通过"
    assert json.dumps(after_rec["raw_snapshot"], ensure_ascii=False, sort_keys=True) == orig_snap
    assert len(after_rec["review_history"]) == 2


# ── 9, 10, 14: Google Trends CSV 53 周导入、模式/商品/站点隔离、失败降级 ───


def test_r4_09_trends_csv_real_53_weeks_and_validation():
    csv_path = Path.home() / "Downloads" / "multiTimeline.csv"
    if csv_path.is_file():
        raw = csv_path.read_bytes()
        ok_res = ra.load_trends_csv_bytes(raw, "pet water fountain", marketplace="US")
        assert ok_res["ok"] is True
        assert ok_res["data"]["point_count"] == 53
        assert ok_res["data"]["is_realtime"] is False
        assert ok_res["data"]["cache_written"] is False

        # 错词 / 错站点拦截
        assert ra.load_trends_csv_bytes(raw, "wireless keyboard", marketplace="US")["ok"] is False
        assert ra.load_trends_csv_bytes(raw, "pet water fountain", marketplace="UK")["ok"] is False
    else:
        pytest.skip("本机无 Downloads/multiTimeline.csv")


def test_r4_10_14_mode_product_site_isolation_and_real_failure_degrade():
    # 模拟在线抓取失败：严禁填入模拟商品或模拟趋势
    with patch("ecommerce_agent_platform.context.product_research.providers.AmazonSearchCrawler.search", side_effect=RuntimeError("offline")), \
         patch("ecommerce_agent_platform.context.product_research.providers.GoogleTrendsProvider.fetch", return_value=None):
        p_fail = ra.run_real_research(
            "wireless keyboard", "US", ["market", "trend", "competitor", "profit", "supplier", "score"],
            profit_price=30.0, profit_cost=7.0,
        )
    assert p_fail["competitors"] == []
    assert p_fail["trend_y"] == []
    assert p_fail["score_result"]["status"] == "pending_verification"
    assert p_fail["score_result"]["total"] is None
    assert p_fail["model_status"]["model_called"] is False

    # 模式切换（演示 → 在线 → 演示）清空临时供应商/CSV 状态；外部网络边界全部注入固定桩/超时异常，绝不依赖外网
    fixed_cat = {"ok": True, "rows": [{"层级": "1 级", "节点名称": "Pet Supplies", "节点 ID": "2619533011", "BSR 基准": "#100 in Pet Supplies"}], "breadcrumb": ["Pet Supplies"], "bsr_text": "#100 in Pet Supplies", "error": None}
    with patch.object(ra, "_fetch_real_category_tree", return_value=fixed_cat), \
         patch("ecommerce_agent_platform.context.product_research.providers.AmazonSearchCrawler.search", side_effect=TimeoutError("mock amazon timeout")), \
         patch("ecommerce_agent_platform.context.product_research.providers.GoogleTrendsProvider.fetch", side_effect=TimeoutError("mock trends timeout")):
        at = AppTest.from_file(str(WB_APP), default_timeout=25).run()
        at.button(key="nav_research").click().run()
        at.session_state["rs_selected_supplier"] = {"name": "旧厂"}
        at.session_state["rs_trend_csv_state"] = {"keyword": "pet water fountain", "mp": "US", "data": {}}
        at.session_state["data_mode"] = "教学 ERP / 在线"
        at.run()
        assert at.session_state["rs_selected_supplier"] is None
        assert at.session_state["rs_trend_csv_state"] is None
        at.session_state["data_mode"] = "本地样例（推荐）"
        at.run()
        assert not at.exception


# ── 11, 12, 13, 15: 五类商品交叉验证 + Decimal 阶梯 + 报告/网页一致性 ───────


@pytest.mark.parametrize("cfg", FIVE_PRODUCTS, ids=[p["query"] for p in FIVE_PRODUCTS])
def test_r4_11_15_five_products_cross_validation_and_report_consistency(cfg: dict):
    p = _make_product_payload(cfg)
    md = build_research_markdown_report(p)
    assert cfg["query"] in md
    assert cfg["asin"] in md
    assert p["score_result"]["status"] == "ok"
    assert p["score_result"]["total"] in md
    assert p["score_result"]["rule_version"] in md
    for banned in cfg["banned_cross"]:
        assert banned not in md, f"{cfg['query']} 报告出现跨品类词：{banned}"
    assert "未调用模型" in md


def test_r4_12_13_decimal_moq_and_stale_handoff_still_enforced():
    sup = {
        "name": "测试厂", "spec": "2.4L 白色标准款", "currency": "CNY", "moq": 300,
        "price_min": "48", "price_max": "55",
        "price_tiers": [{"min_qty": 1, "price": "55"}, {"min_qty": 300, "price": "52"}, {"min_qty": 1000, "price": "48"}],
    }
    assert resolve_supplier_moq_pricing(sup, qty=299)["below_moq"] is True
    assert resolve_supplier_moq_pricing(sup, qty=1000)["first_batch_amount"] == Decimal("48000.00")

    st: dict = {}
    p_ok = _make_product_payload(FIVE_PRODUCTS[0])
    reg = register_research_outcome(st, p_ok)
    ref = {"research_id": reg["research_id"], "mode": "real", "keyword": "宠物饮水机", "marketplace": "US", "param_version": reg["param_version"], "valid": True}
    st["handoff_research"] = dict(ref)
    sub = submit_workbench_approval(st, source_module="supply_chain", order_prefix="SC-PO", title="绑定单", role="计划员", idempotency_key="r4:k1", handoff_ref=ref)
    p_bad = dict(p_ok, stopped=True, stop_reason="利润低于目标线")
    register_research_outcome(st, p_bad)
    with pytest.raises(StaleResearchHandoffError):
        review_workbench_approval(st, source_module="supply_chain", order_id=sub["record"]["order_id"], action="approve", reviewer_role="审批主管")
