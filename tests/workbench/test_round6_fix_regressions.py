"""第六轮专项缺陷修复回归测试（覆盖全部 16 项要求 + Codex 3 行复现 + AppTest 真实页面入口）。

硬性安全约束：
- 零真实付费模型调用（live_calls 必须始终为 0，仅使用离线 DI 桩与 fake opener）；
- 零真实 ERP 写入、采购、退款、发信或线上广告修改；
- 不删除、跳过或弱化任何既有 1461 项测试。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

REPO_ROOT = Path(__file__).resolve().parents[2]
WB_ROOT = REPO_ROOT / "streamlit_workbench"
WB_APP = WB_ROOT / "app.py"
MATRIX_BUILDER = REPO_ROOT / "docs" / "workbench_acceptance" / "round6_fix" / "build_acceptance_matrix.py"
MATRIX_JSON = REPO_ROOT / "docs" / "workbench_acceptance" / "round6_fix" / "acceptance_matrix.json"
MATRIX_MD = REPO_ROOT / "docs" / "workbench_acceptance" / "round6_fix" / "05_统一46项验收矩阵.md"

if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(WB_ROOT) not in sys.path:
    sys.path.insert(0, str(WB_ROOT))

import adapters.ads_adapter as ads_ad
import agent_runtime as ar
import ai_gateway as ag
import views.ads as ads_view


def _ad_row(**overrides):
    base = {
        "campaign_name": "CAMP-OK",
        "keyword_text": "cat fountain",
        "match_type": "EXACT",
        "currency": "USD",
        "attribution_window_days": 7,
        "impressions": 100,
        "clicks": 10,
        "attributed_orders": 1,
        "spend_cents": 1000,
        "attributed_sales_cents": 10000,
    }
    base.update(overrides)
    return base


# ── 一、广告非法数据隔离（Codex 3 行精确复现 + A~O 全矩阵） ──
def test_r6f_ads_codex_3row_repro_and_matrix() -> None:
    # Codex 复现三条数据：10/100=10%，其余 2 条必须隔离，严禁污染为 50%
    codex_rows = [
        _ad_row(campaign_name="R1", keyword_text="ok", currency="USD", attribution_window_days=7, spend_cents=1000, attributed_sales_cents=10000),
        _ad_row(campaign_name="R2", keyword_text="bad_win", currency="USD", attribution_window_days=7.9, spend_cents=9000, attributed_sales_cents=10000),
        _ad_row(campaign_name="R3", keyword_text="bad_cur", currency="???", attribution_window_days=7, spend_cents=1000, attributed_sales_cents=10000),
    ]
    res = ads_ad.aggregate_ad_traffic_rows(codex_rows)
    assert res["valid_count"] == 1
    assert res["excluded_count"] == 2
    assert res["all_invalid"] is False
    assert res["can_compute"] is True
    assert len(res["grouped_metrics"]) == 1
    g = res["grouped_metrics"][0]
    assert (g["currency"], g["window"]) == ("USD", "7d")
    assert g["spend"] == 10.0 and g["sales"] == 100.0 and g["acos_pct"] == 10.0
    assert {a["campaign_name"] for a in res["anomaly_rows"]} == {"R2", "R3"}
    assert all(r["campaign_name"] == "R1" for r in res["keyword_rows"])
    assert all(r["campaign_name"] == "R1" for r in res["campaign_rows"])

    # A~D: 合法四组（含大小写标准化与 7d/14d 格式）
    valid_4 = [
        _ad_row(campaign_name="U7", currency="usd", attribution_window_days="7d"),
        _ad_row(campaign_name="U14", currency="USD", attribution_window_days="14D"),
        _ad_row(campaign_name="C7", currency="cny", attribution_window_days=7),
        _ad_row(campaign_name="C14", currency="CNY", attribution_window_days=14),
    ]
    v4 = ads_ad.aggregate_ad_traffic_rows(valid_4)
    assert v4["valid_count"] == 4 and v4["excluded_count"] == 0
    assert {(x["currency"], x["window"]) for x in v4["grouped_metrics"]} == {
        ("USD", "7d"), ("USD", "14d"), ("CNY", "7d"), ("CNY", "14d"),
    }

    # E~J: 非法窗口与非法币种（含 7.9, 14.5, bool, 0, -7, NaN, Infinity, ???, XXX, 123, UNKNOWN, NONE, NULL, 待核实, 空串, 缺失）
    bad_cases = [
        ("win_7_9", {"attribution_window_days": 7.9}),
        ("win_14_5", {"attribution_window_days": 14.5}),
        ("win_str_7_9", {"attribution_window_days": "7.9"}),
        ("win_str_7_0", {"attribution_window_days": "7.0"}),
        ("win_bool", {"attribution_window_days": True}),
        ("win_zero", {"attribution_window_days": 0}),
        ("win_neg", {"attribution_window_days": -7}),
        ("win_nan", {"attribution_window_days": float("nan")}),
        ("win_inf", {"attribution_window_days": float("inf")}),
        ("win_str_inf", {"attribution_window_days": "Infinity"}),
        ("win_missing", {"attribution_window_days": None}),
        ("cur_q", {"currency": "???"}),
        ("cur_xxx", {"currency": "XXX"}),
        ("cur_123_int", {"currency": 123}),
        ("cur_123_str", {"currency": "123"}),
        ("cur_unk", {"currency": "UNKNOWN"}),
        ("cur_none", {"currency": "NONE"}),
        ("cur_null", {"currency": "NULL"}),
        ("cur_zh", {"currency": "待核实"}),
        ("cur_empty", {"currency": ""}),
        ("cur_bad_char", {"currency": "US$"}),
        ("cur_unsupported", {"currency": "FOO"}),
        ("cur_missing", {"currency": None}),
        ("both_missing", {"currency": None, "attribution_window_days": None}),
    ]
    bad_rows = [_ad_row(campaign_name=name, **kw) for name, kw in bad_cases]
    all_bad = ads_ad.aggregate_ad_traffic_rows(bad_rows)
    assert all_bad["valid_count"] == 0
    assert all_bad["excluded_count"] == len(bad_cases)
    assert all_bad["all_invalid"] is True
    assert all_bad["can_compute"] is False
    assert all_bad["grouped_metrics"] == []
    assert all_bad["keyword_rows"] == []
    assert all(a["invalid_fields"] and a["anomaly_reason"] for a in all_bad["anomaly_rows"])

    # M: 五项数值字段异常（缺失 / bool / 负数 / 小数 / NaN / Infinity）禁止静默补 0
    metric_bads = [
        ("m_miss_imp", {"impressions": None}),
        ("m_neg_clk", {"clicks": -1}),
        ("m_flt_ord", {"attributed_orders": 1.5}),
        ("m_bool_sp", {"spend_cents": True}),
        ("m_nan_sa", {"attributed_sales_cents": float("nan")}),
        ("m_inf_sp", {"spend_cents": float("inf")}),
        ("m_str_dec", {"spend_cents": "100.5"}),
    ]
    mb_res = ads_ad.aggregate_ad_traffic_rows([_ad_row(campaign_name=n, **kw) for n, kw in metric_bads])
    assert mb_res["valid_count"] == 0 and mb_res["excluded_count"] == len(metric_bads)
    assert mb_res["all_invalid"] is True

    # N: 零分母合法行 → None / 未知
    zero_row = ads_ad.aggregate_ad_traffic_rows([
        _ad_row(campaign_name="ZERO", impressions=0, clicks=0, attributed_orders=0, spend_cents=0, attributed_sales_cents=0)
    ])
    assert zero_row["valid_count"] == 1 and zero_row["excluded_count"] == 0
    zg = zero_row["grouped_metrics"][0]
    assert zg["ctr_pct"] is None and zg["cpc"] is None and zg["cvr_pct"] is None and zg["acos_pct"] is None and zg["roas"] is None

    # O: 导出报告、Agent 回复及审批阻断一致
    exps_ok = ads_view._build_erp_experiments(res["keyword_rows"])
    md_ok = ads_view._build_md_report("R6F", res["grouped_metrics"], exps_ok, is_erp=True, anomaly_rows=res["anomaly_rows"], excluded_count=res["excluded_count"], all_invalid=False)
    assert "10.00%" in md_ok and "50.00%" not in md_ok and "已隔离 2 条" in md_ok and "R2" in md_ok and "R3" in md_ok
    ag_ok = ar.run_agent_turn({}, "ads", "哪些关键词花费很多但没有转化？", page_context={"groups": res["grouped_metrics"], "exps": exps_ok, "is_erp": True, "excluded_count": 2, "all_invalid": False})
    assert "10.00%" in ag_ok["text"] and "已排除 2 条" in ag_ok["text"]

    # 全无效：实验单为空，MD 与 Agent 均阻断
    exps_bad = [] if all_bad["all_invalid"] else ads_view._build_erp_experiments(all_bad["keyword_rows"])
    assert exps_bad == []
    md_bad = ads_view._build_md_report("R6F-BAD", [], exps_bad, is_erp=True, anomaly_rows=all_bad["anomaly_rows"], excluded_count=all_bad["excluded_count"], all_invalid=True)
    assert "全部记录无效" in md_bad
    ag_bad = ar.run_agent_turn({}, "ads", "当前浪费最多的是什么？", page_context={"groups": [], "exps": [], "is_erp": True, "excluded_count": len(bad_cases), "all_invalid": True})
    assert "无法计算" in ag_bad["text"]


# ── 二、实际 Streamlit AppTest 页面调用模型意图解析桩 + 预算 + 防重绘重复调用 ──
def test_r6f_ui_model_intent_routing_and_fallback() -> None:
    calls = {"intent": 0, "analysis": 0}

    def _intent_stub(_msgs):
        calls["intent"] += 1
        return json.dumps({
            "intent": "cross_module",
            "agent": "supply_chain",
            "tool": "none",
            "parameters": {},
            "needs_clarification": False,
            "reason": "用户需要从选品过渡到采购补货评估",
        }, ensure_ascii=False)

    def _ai_stub(_msgs):
        calls["analysis"] += 1
        return json.dumps({
            "conclusion": "离线测试桩解析完成",
            "key_findings": [],
            "evidence_ids": ["SESSION:current"],
            "risks": [],
            "actions": [],
            "missing_data": [],
        }, ensure_ascii=False)

    # 通过真实 app.py -> agent_ui -> run_agent_turn -> ai_gateway.run_agent_intent_analysis
    at = AppTest.from_file(str(WB_APP), default_timeout=25).run()
    assert not at.exception
    res_btn = [b for b in at.sidebar.button if "选品调研" in (b.label or "")][0]
    res_btn.click().run()
    assert not at.exception

    # 注入离线桩（注意：真实推理开关保持默认 False）
    at.session_state["_wb_di_intent_analyzer"] = _intent_stub
    at.session_state["_wb_di_ai_analyzer"] = _ai_stub
    at.session_state["wb_model_budget"] = {
        "max_calls": 1, "used_calls": 0, "intent_calls": 0, "analysis_calls": 0,
        "live_calls": 0, "stub_calls": 0, "blocked_by_budget": 0, "auto_retry_disabled": True,
    }
    at.run()
    # 页面重绘不得触发任何模型调用
    assert calls == {"intent": 0, "analysis": 0}

    # 输入开放式语义提问触发混合路由调用模型意图桩，共享预算=1 时绝不再调结果分析桩！
    nl_inputs = [t for t in at.text_input if t.key and t.key.endswith("_nl_input")]
    send_btns = [b for b in at.button if b.key and b.key.endswith("_send_btn")]
    assert nl_inputs and send_btns
    nl_inputs[0].set_value("目前这个状况接下来怎么推进更合适").run()
    assert calls == {"intent": 0, "analysis": 0}  # 仅输入未点击发送不得调模型
    send_btns[0].click().run()
    assert not at.exception

    assert calls["intent"] == 1
    assert calls["analysis"] == 0  # 共享预算 1/1 已由意图识别占用，禁止二次消耗！
    b = at.session_state["wb_model_budget"]
    assert b["used_calls"] == 1 and b["max_calls"] == 1
    assert b["live_calls"] == 0 and b["stub_calls"] == 1  # 真实/离线严格隔离！
    conv = at.session_state["wb_agent_conversations"]["research"]
    last = conv["messages"][-1]
    assert last["intent_status"] == "model_ok"
    assert last["intent_status_label"] == "模型辅助识别成功"
    assert last["ai_status"] != "live_ok"  # 绝不冒充真实 AI分析完成

    # 连续重绘 2 次不得重复调用
    at.run()
    at.run()
    assert calls == {"intent": 1, "analysis": 0}

    # 强确定性规则任务（「什么是 FBA？」）不得重复请求意图模型
    det_calls = {"n": 0}
    det_state: dict = {}
    ar.run_agent_turn(
        det_state, "research", "什么是 FBA？",
        intent_gateway_analyzer=lambda _m: (det_calls.__setitem__("n", det_calls["n"] + 1) or '{"intent":"general_qna"}'),
        max_model_calls=1,
    )
    assert det_calls["n"] == 0

    # 清空会话不得重置已消耗的预算
    clr_btns = [b for b in at.button if b.key and b.key.endswith("_clear_btn")]
    clr_btns[0].click().run()
    assert at.session_state["wb_model_budget"]["used_calls"] == 1

    # 异常意图桩（非法 JSON / 编造金额）安全降级，不丢会话、不改已确认参数
    bad_state: dict = {}
    ctx = ar.ensure_conversation_ctx(bad_state, "research")
    ctx["active_object"] = "宠物饮水机"
    ctx["confirmed_params"] = {"cost_usd": "7.00"}
    r_bad = ar.run_agent_turn(
        bad_state, "research", "目前这个状况怎么处理更合适",
        intent_gateway_analyzer=lambda _m: '{"intent":"param_update","amount":999}',  # 未出现在用户文本中的编造金额
        max_model_calls=2,
    )
    assert r_bad["intent_degraded"] is True
    assert r_bad["intent_status"] == "model_fallback"
    assert r_bad["intent_status_label"] == "模型识别失败，已规则降级"
    assert ctx["active_object"] == "宠物饮水机"
    assert ctx["confirmed_params"] == {"cost_usd": "7.00"}


# ── 三、关闭真实推理零网络请求 + 授权上限禁自动重试 + 五大模块可追踪 ──
def test_r6f_live_disabled_zero_calls_and_five_modules_traceable() -> None:
    with patch("ecommerce_agent_platform.infrastructure.llm.deepseek_client.DeepSeekClient.complete") as mock_complete:
        for mod in ("research", "supply_chain", "profit", "ads", "cs"):
            st_d: dict = {}
            msg = ar.run_agent_turn(st_d, mod, "目前这个状况怎么推进更合适", live_enabled=False)
            assert msg["trace"] and msg["intent_status_label"]
            assert st_d["wb_model_budget"]["live_calls"] == 0
            assert msg["ai_status"] != "live_ok"
        assert mock_complete.call_count == 0

    # 模拟真实授权开关开启但上限=1 且首次超时：严禁自动重试超过 1 次！
    call_cnt = {"n": 0}
    def _fake_complete(_self, _msgs):
        call_cnt["n"] += 1
        raise TimeoutError("simulated timeout")

    with patch("ecommerce_agent_platform.infrastructure.llm.deepseek_client.DeepSeekClient.complete", new=_fake_complete):
        with patch.object(ar, "is_live_deepseek_configured", return_value=True):
            st_live: dict = {}
            ar.run_agent_turn(st_live, "research", "目前这个状况怎么推进更合适", live_enabled=True, max_model_calls=1, max_retries=3)
            assert call_cnt["n"] == 1  # 即使传 max_retries=3，真实调用也必须禁重试且 <= 1！
            assert st_live["wb_model_budget"]["used_calls"] == 1
            assert st_live["wb_model_budget"]["live_calls"] == 1


# ── 四、46 项验收矩阵唯一性、自动统计一致性、证据有效性、模型标记隔离 ──
def test_r6f_acceptance_matrix_json_and_md_integrity() -> None:
    spec = importlib.util.spec_from_file_location("build_acceptance_matrix", MATRIX_BUILDER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    data = json.loads(MATRIX_JSON.read_text(encoding="utf-8"))
    items = data["items"]
    assert len(items) == 46
    assert len({x["acc_id"] for x in items}) == 46
    recomputed = mod.validate_matrix(items, check_tests=True)
    assert recomputed == data["summary"]
    assert all(x["live_model_called"] is False for x in items)

    md_text = MATRIX_MD.read_text(encoding="utf-8")
    cs = recomputed["course_status_counts"]
    ws = recomputed["workbench_status_counts"]
    ls = recomputed["live_status_counts"]
    assert f"| **原始课程状态** | {cs['A']} | {cs['B']} | {cs['C']} | {cs['D']} | {cs['E']} | 0 | 46 |" in md_text
    assert f"| **新版工作台状态** | {ws['A']} | {ws['B']} | {ws['C']} | {ws['D']} | {ws['E']} | 0 | 46 |" in md_text
    assert f"| **真实外部/线上状态** | {ls['A']} | {ls['B']} | {ls['C']} | {ls['D']} | {ls['E']} | {ls['不适用']} | 46 |" in md_text
