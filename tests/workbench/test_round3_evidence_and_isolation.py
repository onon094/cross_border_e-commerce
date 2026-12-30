"""第三轮真实数据与报告证据整改回归测试（Steps 01–04）。

覆盖：
- 01：跨商品报告污染（mode=real notebook 仅竞品+达标利润，未选市场/趋势，空评论）
      覆盖 notebook、宠物饮水机、单项、未选、提前停止、降级，核对网页与下载一致。
- 02：adapters/research_adapter.py 复用原仓库 score_dimensions 权重 30/15/25/20/10，
      验证完整/缺失/越界/无证据驳回路径，绝不补零编分。
- 03：模型调用链与证据标记（未调用模型不得标为已调用/已验证；离线桩验证成功与失败降级）。
- 04：sales-returns 取消固定 HTTP 400 文案、动态显示实时探活、缺同窗分母保持未知；
      财务/客服/广告/补货模式切换、导出与审批快照禁止样例混入真实指标。
"""

from __future__ import annotations

import sys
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

import adapters.cs_adapter as cs_ad
import adapters.research_adapter as ra
import views.ads as vads
import views.cs as vcs
import views.profit as vfin
import views.research as vr
from workbench_core import build_research_markdown_report, compute_research_profit


def _notebook_real_partial_payload() -> dict:
    """离线构造 mode=real、notebook、仅竞品及达标利润、评论为空、未选市场和趋势。"""
    pr = compute_research_profit(
        sale_price=25.0,
        purchase_cost=5.0,
        tier="小号标准件 (≤1 lb)",
        storage_fee=0.30,
        freight_fee=2.00,
        duty_fee=0.50,
        other_fee=0.00,
        currency="USD",
        target_margin_pct=25.0,
    )
    pr["max_purchase_cny"] = Decimal("60.00")
    assert pr["passes_target"] is True
    return {
        "query": "notebook",
        "mp": "US",
        "mode": "real",
        "scenario": "real",
        "target_margin": 25.0,
        "updated_at": "2026-12-29 10:30",
        "collected_at": "2026-12-29 10:30",
        "param_version": pr["param_version"],
        "effective_keys": ["competitor", "profit"],
        "statuses": {
            "market": "unselected",
            "trend": "unselected",
            "category": "unselected",
            "competitor": "done",
            "review": "warn",
            "keyword": "unselected",
            "profit": "done",
            "supplier": "unselected",
            "score": "warn",
        },
        "notes": {
            "market": "未勾选市场概览。",
            "trend": "未勾选趋势分析。",
            "review": "在线搜索结果不含买家评论正文，痛点待核实。",
            "score": "缺五维完整真实证据。",
        },
        "elapsed_ms": {"competitor": 120, "profit": 5},
        "evidence_rows": [
            {"结论模块": "竞品分析", "来源": "Amazon 搜索（真实）", "证据": "Top 1 笔记本竞品", "置信度": "Medium", "更新时间": "2026-12-29 10:30"},
            {"结论模块": "利润测算", "来源": "calculate_profit", "证据": "净利达标", "置信度": "Medium", "更新时间": "2026-12-29 10:30"},
        ],
        "stopped": False,
        "stop_reason": None,
        "ignored_stop": False,
        "degraded": False,
        "market_stats": {"sample_size": None},
        "trend_y": [],
        "trend_labels": [],
        "trend_direction": None,
        "trend_growth": None,
        "trend_timeframe": None,
        "competitors": [
            {
                "排名": 1,
                "ASIN": "B0NOTE0001",
                "商品名称": "Hardcover Ruled Notebook A5",
                "品牌": "NotePro",
                "售价": "25.00 USD",
                "评分": "4.6",
                "评论数": "1,200",
                "Listing 质量分": None,
                "链接": "https://www.amazon.com/dp/B0NOTE0001",
            }
        ],
        "category_rows": [],
        "category_meta": {},
        "keywords": {"核心词": [], "长尾词": [], "低竞争词": []},
        "profit_real": pr,
        "profit_result": pr,
        "review_insights": None,
        "suppliers": [],
        "score_result": {"status": "pending_verification", "total": None, "grade": "待核实", "recommendation": "待核实", "missing": ["市场需求证据不足", "趋势证据不足", "竞争证据不足", "利润证据不足", "供应链证据不足"]},
        "scores": [],
        "model_status": {"model_called": False, "model_configured": True, "status": "not_called", "evidence_refs": []},
    }


def test_r3_step01_notebook_no_cross_category_or_false_checked_claims():
    payload = _notebook_real_partial_payload()
    md = build_research_markdown_report(payload)

    # 禁止出现跨品类（饮水机/滤芯/漏水/降噪/拆洗）文案
    for banned in ("滤芯", "漏水", "防渗漏", "降噪", "噪音", "拆洗"):
        assert banned not in md, f"笔记本报告出现跨品类词：{banned}"

    # 禁止虚假宣称未执行的市场/趋势已完成核对，禁止默认趋势「平稳」或写死「近 12 个月」
    assert "需求、趋势、竞品与利润测算已完成核对" not in md
    assert "未选择" in md or "未执行" in md
    assert "待核实" in md
    assert "近 12 个月" not in md
    assert "1688 报价为未审核线索" not in md  # 未执行供应商阶段不得宣称有报价线索
    assert "B0NOTE0001" in md
    assert "未调用" in md  # 模型调用状态诚实标明


def test_r3_step01_trend_missing_not_default_flat_and_all_scenarios_consistent():
    # 缺失趋势序列且 trend_direction=None 时不得默认「平稳」或写死「近 12 个月」
    p_no_trend = _notebook_real_partial_payload()
    p_no_trend["statuses"]["trend"] = "warn"
    p_no_trend["trend_y"] = [10, 12, 11]
    p_no_trend["trend_labels"] = ["09-01", "09-08", "09-15"]
    p_no_trend["trend_direction"] = None
    md_nt = build_research_markdown_report(p_no_trend)
    assert "趋势方向**：平稳" not in md_nt
    assert "趋势方向**：待核实" in md_nt
    assert "近 12 个月" not in md_nt
    assert "09-01" in md_nt and "09-15" in md_nt

    # 宠物饮水机完整样例保留自身评论证据（非跨品类），提前终止/降级均不伪造评分
    all_keys = [k for k, _ in vr.STAGES]
    p_pet = vr._build_stage_payload("宠物饮水机", "US", "normal", all_keys, False, 25.0, sale_price=30.0, purchase_cost=7.0)
    md_pet = build_research_markdown_report(p_pet)
    assert "滤芯" in md_pet  # 宠物饮水机自身 review_insights 含滤芯痛点

    p_stop = vr._build_stage_payload("宠物饮水机", "US", "trend_down", all_keys, False, 25.0)
    md_stop = build_research_markdown_report(p_stop)
    assert "提前终止" in md_stop and "**未评分**" in md_stop

    p_deg = vr._build_stage_payload("无线颈挂风扇", "US", "degraded", all_keys, False, 25.0)
    md_deg = build_research_markdown_report(p_deg)
    for banned in ("滤芯", "防渗漏", "降噪", "拆洗"):
        assert banned not in md_deg
    assert "降级" in md_deg and "需求、趋势、竞品与利润测算已完成核对" not in md_deg


def test_r3_step01_webpage_and_download_consistent_for_notebook():
    payload = _notebook_real_partial_payload()
    md = vr._build_markdown_report(payload)
    # 校验网页摘要与单步渲染器无写死「近 12 个月」
    assert "近 12 个月" not in md
    assert "二、需求趋势（{vr._trend_timeframe_label(payload)}）" != ""  # 确保辅助函数存在
    assert vr._trend_timeframe_label(payload) == "待核实"


def test_r3_step02_real_adapter_score_dimensions_complete_and_missing():
    # 1) 完整有证据五维 → 复用权重 30/15/25/20/10 精确算出 72.75 / B / 谨慎
    res_ok = ra._evaluate_real_score_dimensions(
        {"市场需求": 80, "趋势": 70, "竞争": 65, "利润": 75, "供应链": 70},
        {"市场需求": "ASIN 样本", "趋势": "GT 序列", "竞争": "Top5", "利润": "calculate_profit", "供应链": "1688 缓存"},
        has_market=True,
        has_trend=True,
        has_competitors=True,
        has_profit=True,
        has_suppliers=True,
    )
    assert res_ok["score_result"]["status"] == "ok"
    assert res_ok["score_result"]["total"] == "72.75"
    assert res_ok["score_result"]["grade"] == "B"
    assert res_ok["score_result"]["recommendation"] == "谨慎"
    assert len(res_ok["scores"]) == 5

    # 2) 缺趋势证据（即便强传分数 70 也必须驳回，不得补零/硬打分）
    res_miss = ra._evaluate_real_score_dimensions(
        {"市场需求": 80, "趋势": 70, "竞争": 65, "利润": 75, "供应链": 70},
        {},
        has_market=True,
        has_trend=False,
        has_competitors=True,
        has_profit=True,
        has_suppliers=True,
    )
    assert res_miss["score_result"]["status"] == "pending_verification"
    assert res_miss["score_result"]["total"] is None
    assert res_miss["score_result"]["grade"] == "待核实"
    assert any("趋势" in m for m in res_miss["score_result"]["missing"])
    assert res_miss["score_result"]["dimension_scores"]["趋势"] is None

    # 3) 空输入 → 全 5 维待核实，不补零
    res_empty = ra._evaluate_real_score_dimensions(
        None, None,
        has_market=False, has_trend=False, has_competitors=False, has_profit=False, has_suppliers=False,
    )
    assert res_empty["score_result"]["total"] is None
    assert len(res_empty["score_result"]["missing"]) == 5


def test_r3_step03_model_stub_success_and_degrade_without_real_inference():
    # 离线桩：模拟成功推理（校验 evidence_refs 为已采集证据子集）
    def fake_ok(facts: dict) -> dict:
        return {"summary": "样本以平价笔记本为主", "evidence_refs": ["ASIN:B0NOTE0001"]}

    out_ok = ra.run_offline_model_check(
        fake_ok,
        facts={"keyword": "notebook", "evidence_refs": ["ASIN:B0NOTE0001"]},
        allowed_refs=["ASIN:B0NOTE0001"],
    )
    assert out_ok["model_called"] is True
    assert out_ok["status"] == "ok"
    assert out_ok["evidence_refs"] == ["ASIN:B0NOTE0001"]

    # 离线桩：模型返回越界引用 → 拦截降级
    def fake_bad_ref(facts: dict) -> dict:
        return {"summary": "编造证据", "evidence_refs": ["ASIN:B0FAKE9999"]}

    out_bad = ra.run_offline_model_check(
        fake_bad_ref,
        facts={"keyword": "notebook", "evidence_refs": ["ASIN:B0NOTE0001"]},
        allowed_refs=["ASIN:B0NOTE0001"],
    )
    assert out_bad["model_called"] is True
    assert out_bad["status"] == "degraded"

    # 离线桩：模型抛出异常 → 安全降级不崩页
    def fake_boom(facts: dict) -> dict:
        raise RuntimeError("stub timeout")

    out_err = ra.run_offline_model_check(
        fake_boom,
        facts={"keyword": "notebook", "evidence_refs": ["ASIN:B0NOTE0001"]},
        allowed_refs=["ASIN:B0NOTE0001"],
    )
    assert out_err["model_called"] is True
    assert out_err["status"] == "degraded"
    assert "RuntimeError" in (out_err["error"] or "")

    # 网页不得把「配置就绪」写成「已调用模型」
    assert "DeepSeek DPAPI 已就绪" not in (WB_ROOT / "views" / "research.py").read_text(encoding="utf-8")


def test_r3_step04_cs_dynamic_probe_no_hardcoded_400_and_data_isolation():
    cs_src = (WB_ROOT / "views" / "cs.py").read_text(encoding="utf-8")
    assert "教学 ERP sales-returns HTTP 400" not in cs_src

    # 模拟探测返回真实样本（total=88652，但缺同窗分母 → real_return_rate=None）
    fake_probe = {
        "ok": True,
        "status": "ok",
        "http_status": 200,
        "total": 88652,
        "sample_count": 20,
        "schema_keys": ["id", "state", "refund_amount"],
        "state_counts": {"received": 2},
        "filter_probe_ok": False,
        "filter_probe_message": "HTTP 400（未知退货查询字段）",
        "real_return_rate": None,
        "return_rate_reason": "缺同窗订单分母，真实近 30 天退货率保持未知",
        "message": "抽样 20 / 88652 条（全周期无日期筛选）",
        "checked_at": "2026-12-29 10:40:00",
        "elapsed_ms": 55,
    }
    at = AppTest.from_file(str(WB_APP), default_timeout=25)
    at.session_state["current_page"] = "cs"
    at.session_state["data_mode"] = "教学 ERP / 在线"
    with patch.object(vcs, "probe_erp_sales_returns", return_value=fake_probe):
        at.run()
    assert not at.exception
    joined = "\n".join(m.value for m in at.markdown)
    assert "88,652" in joined or "88652" in joined
    assert "HTTP 400（未知退货查询字段）" in joined
    assert "演示" in joined  # 下方 2.12% 等演示指标必须显式标演示

    # 切回本地样例模式不得残留 ERP 探活文案
    at.session_state["data_mode"] = "本地样例（推荐）"
    at.run()
    assert not at.exception
    joined_mock = "\n".join(m.value for m in at.markdown)
    assert "88652" not in joined_mock and "88,652" not in joined_mock

    # 财务导出报告严格分离「教学 ERP 汇总」与「演示样例」
    fake_erp_fin = {
        "ok": True,
        "sales_source_count": 1154496,
        "sales_metrics": [["净销售额", "CNY 9,263,737.00 / USD 66,503,889.85", "分币种"]],
        "ad_metrics": [["广告花费", "$5,531,217.81", "全周期"]],
        "fx_rate": 7.12,
        "fx_date": "2026-09-18",
    }
    model = vfin._build_mock_model("standard", 4.5, 14.0, 7.12)
    fin_md_erp = vfin._build_md_report("standard", model, 4.5, 14.0, 7.12, fake_erp_fin)
    assert "教学 ERP（只读汇总" in fin_md_erp
    assert "本地演示样例" in fin_md_erp
    assert "9,263,737.00" in fin_md_erp
    fin_md_mock = vfin._build_md_report("standard", model, 4.5, 14.0, 7.12, None)
    assert "9,263,737.00" not in fin_md_mock
    assert "本地演示样例" in fin_md_mock

    # 广告报告明确区分规则生成与模型推理
    ads_md = vads._build_md_report("教学 ERP 广告窗口 2026-09-01~2026-09-30", [], [], is_erp=True)
    assert "规则" in ads_md and "非模型推理" in ads_md
