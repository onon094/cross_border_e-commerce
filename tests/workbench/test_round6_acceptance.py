"""第六轮专项验收自动化测试（DeepSeek 诊断 + ACC-003/013/015/022/027/035）。

硬性安全约束：
- 零真实付费模型调用（绝不请求 /chat/completions，所有测试使用 fake opener 或离线 stub）；
- 零 API Key 或凭据明文输出；
- 零真实 ERP 写入、采购、退款、发信或线上广告修改。
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import urllib.error
from datetime import date, timedelta
from decimal import Decimal
from email.message import Message
from io import BytesIO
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

import adapters.ads_adapter as ads_ad
import agent_runtime as ar
import ai_gateway as ag
import views.ads as ads_view
import views.profit as profit_view
from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    create_purchase_order,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.recommendation import (
    recommend_supplier,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.scoring import (
    SupplierScoringCandidate,
    score_and_rank_suppliers,
)
from ecommerce_agent_platform.control_plane.application.approval_intake import (
    InMemoryApprovalIntakeService,
)
from ecommerce_agent_platform.control_plane.domain.approvals.state_machine import (
    ApprovalAction,
    InvalidApprovalTransitionError,
)
from ecommerce_agent_platform.infrastructure.erp.mock_writer import (
    MockErpPurchaseOrderWriter,
    MockErpWriteStatus,
)
from ecommerce_agent_platform.infrastructure.erp.validator import MockErpPurchaseValidator
from ecommerce_agent_platform.infrastructure.llm.deepseek_client import (
    DeepSeekAPIError,
    DeepSeekClient,
    DeepSeekConfigurationError,
    DeepSeekConnectionRefusedError,
    DeepSeekDNSError,
    DeepSeekHTTPError,
    DeepSeekInvalidJSONError,
    DeepSeekProxyAuthError,
    DeepSeekProxyError,
    DeepSeekResponseError,
    DeepSeekTimeoutError,
    DeepSeekTLSError,
    classify_network_exception,
    get_deepseek_credential_status,
)
from ecommerce_agent_platform.interface.web import services as web_services


def _fake_http_error(code: int, url: str = "https://api.deepseek.com/chat/completions") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", Message(), BytesIO(b"{}"))


class _FakeResp:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


# ── 一、DeepSeek 14 类故障分类、脱敏、无推理费探测与凭据状态区分 ──
def test_deepseek_14_error_classifications_and_secret_redaction() -> None:
    cases = [
        (socket.gaierror(11001, "getaddrinfo failed"), DeepSeekDNSError, "dns_error"),
        (socket.timeout("timed out"), DeepSeekTimeoutError, "timeout"),
        (ConnectionRefusedError(10061, "connection refused"), DeepSeekConnectionRefusedError, "connection_refused"),
        (ssl.SSLError("CERTIFICATE_VERIFY_FAILED"), DeepSeekTLSError, "tls_error"),
        (urllib.error.URLError("Tunnel connection failed: cannot connect to proxy"), DeepSeekProxyError, "proxy_error"),
        (urllib.error.URLError("Proxy Authentication Required 407"), DeepSeekProxyAuthError, "proxy_auth_error"),
    ]
    for raw, exc_cls, code in cases:
        typed = classify_network_exception(raw)
        assert isinstance(typed, exc_cls)
        assert typed.code == code

    # 敏感 Key 与 Bearer 必须被脱敏
    leaked = classify_network_exception(
        RuntimeError("boom sk-1234567890abcdef Bearer eyJhbGciOiJIUzI1NiJ9.abc")
    )
    msg = str(leaked)
    assert "sk-1234567890abcdef" not in msg
    assert "eyJhbGciOiJIUzI1NiJ9" not in msg
    assert "***REDACTED***" in msg

    # HTTP 映射与配置/解析异常（覆盖其余 8 类）
    assert DeepSeekHTTPError(401).code == "invalid_api_key"
    assert DeepSeekHTTPError(403).code == "invalid_api_key"
    assert DeepSeekHTTPError(402).code == "insufficient_balance"
    assert DeepSeekHTTPError(404).code == "model_not_found"
    assert DeepSeekHTTPError(407).code == "proxy_auth_error"
    assert DeepSeekHTTPError(429).code == "rate_limited"
    assert DeepSeekHTTPError(503).code == "server_error"

    with pytest.raises(DeepSeekConfigurationError) as exc_cfg:
        DeepSeekClient(api_key="", use_dpapi_fallback=False).complete([{"role": "user", "content": "hi"}])
    assert exc_cfg.value.code == "missing_api_key"

    with pytest.raises(DeepSeekInvalidJSONError) as exc_json:
        DeepSeekClient(api_key="dummy-test-key", opener=lambda _r, timeout=0: _FakeResp(b"{not-json")).complete(
            [{"role": "user", "content": "hi"}]
        )
    assert exc_json.value.code == "invalid_json"

    with pytest.raises(DeepSeekResponseError) as exc_resp:
        DeepSeekClient(api_key="dummy-test-key", opener=lambda _r, timeout=0: _FakeResp(b'{"choices":[]}')).complete(
            [{"role": "user", "content": "hi"}]
        )
    assert exc_resp.value.code == "invalid_response"

    with pytest.raises(DeepSeekAPIError) as exc_api:
        DeepSeekClient(api_key="dummy-test-key", opener=lambda _r, timeout=0: _FakeResp(b'{"error":{"message":"x"}}')).complete(
            [{"role": "user", "content": "hi"}]
        )
    assert exc_api.value.code == "provider_error"


def test_deepseek_probe_connectivity_no_key_no_inference() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def _opener_401(req, timeout=0):
        seen.append((req.get_method(), req.full_url, req.get_header("Authorization")))
        raise _fake_http_error(401, req.full_url)

    state: dict = {}
    res = DeepSeekClient(opener=_opener_401, use_dpapi_fallback=False).probe_connectivity(timeout=5.0)
    assert res["network_reachable"] is True
    assert res["http_status"] == 401
    assert res["inference_verified"] is False
    assert seen == [("GET", "https://api.deepseek.com/models", None)]

    # 代理 407 必须判定不可达
    def _opener_407(req, timeout=0):
        raise _fake_http_error(407, req.full_url)

    res407 = DeepSeekClient(opener=_opener_407).probe_connectivity(timeout=5.0)
    assert res407["network_reachable"] is False
    assert res407["error_code"] == "proxy_auth_error"

    # 区分未配置 / DPAPI 存在未加载 / 环境变量已加载
    with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
        with patch("ecommerce_agent_platform.infrastructure.llm.deepseek_client.Path.is_file", return_value=False):
            st_miss = get_deepseek_credential_status(try_dpapi_decrypt=False)
            assert st_miss["configured"] is False
            assert st_miss["source"] == "missing"

        with patch("ecommerce_agent_platform.infrastructure.llm.deepseek_client.Path.is_file", return_value=True):
            st_dpapi = get_deepseek_credential_status(try_dpapi_decrypt=False)
            assert st_dpapi["configured"] is True
            assert st_dpapi["loaded_in_process"] is False
            assert st_dpapi["source"] == "dpapi_unloaded"
            conn = ar.get_deepseek_connection_state({"wb_ds_network_probe": res})
            assert conn["credential_status"] == "dpapi_unloaded"
            assert conn["network_status"] == "network_reachable"
            assert conn["inference_status"] == "live_unverified"

    with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "dummy-env-only-for-test"}, clear=False):
        st_env = get_deepseek_credential_status(try_dpapi_decrypt=False)
        assert st_env["loaded_in_process"] is True
        assert st_env["source"] == "env"


# ── 二、ACC-035 广告币种与归因窗口严格隔离（10+ 边界场景） ──
def test_acc035_ads_currency_and_window_strict_isolation_matrix() -> None:
    rows = [
        # 4 个有效组：USD/7d, USD/14d, CNY/7d, CNY/14d
        {"campaign_name": "C-U7", "keyword_text": "cat fountain", "match_type": "EXACT", "currency": "USD", "attribution_window_days": 7, "impressions": 10000, "clicks": 200, "attributed_orders": 20, "spend_cents": 10000, "attributed_sales_cents": 80000},
        {"campaign_name": "C-U14", "keyword_text": "dog fountain", "match_type": "EXACT", "currency": "USD", "attribution_window_days": 14, "impressions": 5000, "clicks": 100, "attributed_orders": 10, "spend_cents": 5000, "attributed_sales_cents": 25000},
        {"campaign_name": "C-C7", "keyword_text": "宠物饮水机", "match_type": "PHRASE", "currency": "CNY", "attribution_window_days": 7, "impressions": 8000, "clicks": 160, "attributed_orders": 12, "spend_cents": 20000, "attributed_sales_cents": 100000},
        {"campaign_name": "C-C14", "keyword_text": "静音水泵", "match_type": "BROAD", "currency": "CNY", "attribution_window_days": 14, "impressions": 4000, "clicks": 0, "attributed_orders": 0, "spend_cents": 0, "attributed_sales_cents": 0},
        # 零销售额 / 零曝光边界（有效分组，零分母严格 None）
        {"campaign_name": "C-ZERO-SALES", "keyword_text": "bad kw", "match_type": "AUTO", "currency": "EUR", "attribution_window_days": 7, "impressions": 0, "clicks": 0, "attributed_orders": 0, "spend_cents": 5000, "attributed_sales_cents": 0},
        # 3 条异常记录：缺 currency / 缺 attribution_window_days / 两者均缺
        {"campaign_name": "BAD-CUR", "keyword_text": "no cur", "match_type": "AUTO", "currency": "", "attribution_window_days": 7, "impressions": 9999, "clicks": 999, "attributed_orders": 99, "spend_cents": 99900, "attributed_sales_cents": 999000},
        {"campaign_name": "BAD-WIN", "keyword_text": "no win", "match_type": "AUTO", "currency": "USD", "attribution_window_days": None, "impressions": 8888, "clicks": 888, "attributed_orders": 88, "spend_cents": 88800, "attributed_sales_cents": 888000},
        {"campaign_name": "BAD-BOTH", "keyword_text": "no both", "match_type": "AUTO", "currency": "待核实", "attribution_window_days": "unknown", "impressions": 7777, "clicks": 777, "attributed_orders": 77, "spend_cents": 77700, "attributed_sales_cents": 777000},
    ]

    agg = ads_ad.aggregate_ad_traffic_rows(rows, site_label="TEST")
    assert agg["valid_count"] == 5
    assert agg["excluded_count"] == 3
    assert agg["all_invalid"] is False
    assert agg["can_compute"] is True

    by_key = {(g["currency"], g["window"]): g for g in agg["grouped_metrics"]}
    assert set(by_key.keys()) == {("USD", "7d"), ("USD", "14d"), ("CNY", "7d"), ("CNY", "14d"), ("EUR", "7d")}

    # USD/7d 精确复现 ACC-033 金样（10000/200/20/100/800），绝未混入 BAD-WIN 或 USD/14d
    u7 = by_key[("USD", "7d")]
    assert u7["spend"] == 100.0
    assert u7["sales"] == 800.0
    assert u7["ctr_pct"] == 2.0
    assert u7["cpc"] == 0.5
    assert u7["cvr_pct"] == 10.0
    assert u7["acos_pct"] == 12.5
    assert u7["roas"] == 8.0

    # 零分母严格返回 None
    c14 = by_key[("CNY", "14d")]
    assert c14["cpc"] is None
    assert c14["cvr_pct"] is None
    assert c14["acos_pct"] is None
    assert c14["roas"] is None
    e7 = by_key[("EUR", "7d")]
    assert e7["ctr_pct"] is None
    assert e7["acos_pct"] is None

    # 异常行绝不出现在 keyword_rows / campaign_rows / experiments
    assert {r["campaign_name"] for r in agg["anomaly_rows"]} == {"BAD-CUR", "BAD-WIN", "BAD-BOTH"}
    assert all(r["campaign_name"] not in {"BAD-CUR", "BAD-WIN", "BAD-BOTH"} for r in agg["keyword_rows"])
    assert all("已隔离" in r["disposition"] for r in agg["anomaly_rows"])

    # 导出报告与 Agent 回复一致且无「未知%」瑕疵
    md = ads_view._build_md_report(
        "ACC-035 测试", agg["grouped_metrics"], [], is_erp=True,
        anomaly_rows=agg["anomaly_rows"], excluded_count=agg["excluded_count"], all_invalid=False,
    )
    assert "已隔离 3 条" in md
    assert "BAD-CUR" in md and "BAD-WIN" in md and "BAD-BOTH" in md
    assert "未知%" not in md

    reply = ar.run_agent_turn(
        {}, "ads", "哪些关键词花费很多但没有转化？",
        page_context={"groups": [e7], "exps": [], "is_erp": True, "excluded_count": 3, "all_invalid": False},
    )
    assert "已排除 3 条" in reply["text"]
    assert "未知%" not in reply["text"]
    assert "ACOS **未知**" in reply["text"]

    # 全部记录无效时阻断计算
    all_bad = ads_ad.aggregate_ad_traffic_rows(rows[-3:])
    assert all_bad["valid_count"] == 0
    assert all_bad["excluded_count"] == 3
    assert all_bad["all_invalid"] is True
    assert all_bad["can_compute"] is False
    bad_reply = ar.run_agent_turn(
        {}, "ads", "当前浪费最多的是什么？",
        page_context={"groups": [], "exps": [], "is_erp": True, "excluded_count": 3, "all_invalid": True},
    )
    assert "已隔离 3 条" in bad_reply["text"]
    assert "无法计算" in bad_reply["text"]


# ── 三、ACC-027 财务四类口径与扣费范围对照表（AppTest + MD + Agent） ──
def test_acc027_profit_four_scopes_and_deduction_matrix_via_apptest() -> None:
    scope_rows = profit_view._build_four_scope_rows()
    assert [r["口径"] for r in scope_rows] == ["订单额", "净实收", "贡献利润", "平台结算金额"]
    required_cols = {
        "口径", "业务含义", "计算公式", "数据来源", "统计期间",
        "退款", "平台佣金", "FBA配送费", "广告费", "采购成本", "物流成本", "预留金", "缺失字段及限制",
    }
    for row in scope_rows:
        assert required_cols.issubset(row.keys())

    goldens = profit_view._compute_classroom_goldens()
    assert goldens["net_sales"] == "850.00"
    assert goldens["contribution_profit"] == "300.00"
    assert goldens["contribution_rate"] == "35.29%"
    assert goldens["multi_rate"] == "82.73%"

    # MD 报告包含四类口径表与课堂金样
    missing_model = profit_view._build_mock_model("missing", 4.5, 14.0, 7.12)
    assert missing_model["net_payout_usd"] is None
    md = profit_view._build_md_report("missing", missing_model, 4.5, 14.0, 7.12, None)
    assert "财务口径与扣费范围对照表" in md
    assert "订单额" in md and "净实收" in md and "贡献利润" in md and "平台结算金额" in md
    assert "850.00" in md and "300.00" in md and "35.29%" in md and "82.73%" in md
    assert "待核实（账单缺失）" in md

    # Agent 回复匹配
    agent_msg = ar.run_agent_turn(
        {}, "profit", "请解释四类财务口径与扣费范围",
        page_context={"model": missing_model, "erp_snap": None},
    )
    for tok in ("订单额", "净实收", "贡献利润", "平台结算金额", "850.00", "300.00", "35.29%", "82.73%"):
        assert tok in agent_msg["text"]

    # 真实 AppTest 打开「利润与对账」页面渲染验证
    at = AppTest.from_file(str(WB_APP), default_timeout=25).run()
    assert not at.exception
    profit_btn = [b for b in at.sidebar.button if "利润与对账" in (b.label or "")][0]
    profit_btn.click().run()
    assert not at.exception
    all_df_text = " ".join(df.value.to_string() for df in at.dataframe)
    for tok in ("订单额", "净实收", "贡献利润", "平台结算金额", "FBA配送费", "预留金"):
        assert tok in all_df_text
    rendered_md = "\n".join(m.value for m in at.markdown)
    assert "850.00" in rendered_md and "300.00" in rendered_md and "35.29%" in rendered_md and "82.73%" in rendered_md


# ── 四、ACC-022 全部 10 类模型解析失败降级（通过实际 Agent 入口） ──
def test_acc022_all_10_parse_failure_fallback_cases() -> None:
    base_payload = {
        "query": "宠物饮水机", "mp": "US", "mode": "mock", "param_version": "V-R6",
        "profit": {"sale_price": 30.0, "cost_usd": 7.0, "profit_usd": 8.0, "margin_pct": 26.67, "pass_target": True},
        "scores": [], "suppliers": [], "notes": {},
    }
    intent_cases = [
        ("empty_string", lambda _q: "   ", "intent_empty_output"),
        ("invalid_json", lambda _q: "{broken-json", "intent_invalid_json"),
        ("wrong_schema", lambda _q: '["not","a","dict"]', "intent_schema_invalid"),
        ("missing_intent", lambda _q: '{"tool":"calculate_profit"}', "intent_missing"),
        ("unknown_intent", lambda _q: '{"intent":"auto_pay_now"}', "intent_unknown"),
        ("unsupported_tool", lambda _q: '{"intent":"single_tool","tool":"real_erp_write_order"}', "intent_unsupported_tool"),
        ("timeout_error", lambda _q: (_ for _ in ()).throw(TimeoutError("mock intent timeout")), "intent_timeout_or_error"),
        ("abnormal_amount", lambda _q: '{"intent":"param_update","amount":-999}', "intent_abnormal_amount"),
    ]
    for name, stub, expected_prefix in intent_cases:
        state: dict = {}
        res = ar.run_agent_turn(
            state, "research", "宠物饮水机现在怎么样？",
            page_context={"payload": base_payload},
            intent_analyzer=stub,
        )
        assert res["intent_degraded"] is True, name
        assert expected_prefix in str(res["degraded_reason"]), name
        assert "意图解析已安全降级" in res["text"], name
        assert res["handoff"] is None or res["handoff"].get("target_page") != "real_erp"
        assert state.get("sc_approvals", []) == []

    # 9. unknown_evidence_id（网关剔除伪造证据 ID，不放行未授权引用）
    gw_ev = ag.run_agent_ai_analysis(
        "research", {"deterministic_summary": "规则摘要"},
        allowed_evidence_ids=["PROFIT:V-R6"], allowed_numbers=[26.67],
        fallback_summary="规则摘要",
        analyzer=lambda _m: json.dumps({
            "conclusion": "净利率 26.67%", "key_findings": [],
            "evidence_ids": ["FAKE_EV_999"], "risks": [], "actions": [], "missing_data": [],
        }),
    )
    assert gw_ev["model_status"] == "degraded"
    assert "FAKE_EV_999" not in gw_ev["evidence_ids"]

    # 10. numeric_conflict（网关拦截篡改数字并安全降级）
    gw_num = ag.run_agent_ai_analysis(
        "research", {"deterministic_summary": "规则摘要"},
        allowed_evidence_ids=["PROFIT:V-R6"], allowed_numbers=[26.67],
        fallback_summary="规则摘要",
        analyzer=lambda _m: json.dumps({
            "conclusion": "该品净利率 88.88% 稳赚", "key_findings": [],
            "evidence_ids": ["PROFIT:V-R6"], "risks": [], "actions": [], "missing_data": [],
        }),
    )
    assert gw_num["model_status"] == "degraded"
    assert "88.88%" not in gw_num["conclusion"]
    assert gw_num["conclusion"] == "规则摘要"


# ── 五、ACC-013 教学夹具 SUP-A vs SUP-B（复用真实评分与推荐引擎） ──
def test_acc013_sup_a_vs_sup_b_real_scoring_and_flip() -> None:
    ranked = score_and_rank_suppliers([
        SupplierScoringCandidate("SUP-A", Decimal("10"), Decimal("10"), Decimal("100"), "ok", None),
        SupplierScoringCandidate("SUP-B", Decimal("12.5"), Decimal("5"), Decimal("100"), "ok", None),
    ])
    assert [(r.supplier_id, r.total_score) for r in ranked] == [
        ("SUP-B", Decimal("92")),
        ("SUP-A", Decimal("85")),
    ]
    rec = recommend_supplier(ranked)
    assert rec.recommended_supplier_id == "SUP-B"
    assert "价格更高" in rec.reason and "交期更短" in rec.reason and "降低缺货风险" in rec.reason

    # 输入反转检查：若 SUP-A 缩短交期并降低价格，赢家必须翻转为 SUP-A
    flipped = score_and_rank_suppliers([
        SupplierScoringCandidate("SUP-A", Decimal("9"), Decimal("5"), Decimal("100"), "ok", None),
        SupplierScoringCandidate("SUP-B", Decimal("12.5"), Decimal("12"), Decimal("100"), "ok", None),
    ])
    rec_flip = recommend_supplier(flipped)
    assert rec_flip.recommended_supplier_id == "SUP-A"


# ── 六、ACC-015 模拟 ERP 幂等写入与 7 项生命周期检查 ──
def test_acc015_mock_erp_7_checks_and_arrival_binding() -> None:
    intake = InMemoryApprovalIntakeService()
    writer = MockErpPurchaseOrderWriter(MockErpPurchaseValidator(["SUP-B"]))
    po = create_purchase_order("SKU-PET-1", "SUP-B", 240, Decimal("20.00"), "R6-ERP-KEY-1")

    sub = intake.submit_purchase_order_with_policy(
        po, required_roles=("purchase_manager",), risk_level="low", route="approval",
        over_budget=False, budget_cny=Decimal("5000.00"),
    )
    apr_id = sub.approval_id
    assert apr_id is not None

    # 1. 未审批禁止写入/标记执行
    with pytest.raises(InvalidApprovalTransitionError):
        intake.mark_executed(apr_id, po_id="SIM-PO-0001")

    # 2. 批准后执行并生成唯一模拟 PO（SIM-PO-0001，is_mock=True）
    intake.advance_approval(apr_id, ApprovalAction.APPROVE, actor_role="purchase_manager", authorized=True)
    r1 = writer.write_purchase_order(po, approval_id=apr_id)
    assert r1.status is MockErpWriteStatus.CONFIRMED
    assert r1.po_id == "SIM-PO-0001"
    assert r1.is_mock is True
    assert r1.reused is False
    assert r1.approval_id == apr_id

    # 3. 同键重复执行保持幂等（不生成第二张 PO）
    r2 = writer.write_purchase_order(po, approval_id=apr_id)
    assert r2.po_id == "SIM-PO-0001"
    assert r2.reused is True
    assert writer.count() == 1

    # 4. 同键异载荷冲突拒绝覆盖
    po_conflict = create_purchase_order("SKU-PET-1", "SUP-B", 300, Decimal("20.00"), "R6-ERP-KEY-1")
    r_conf = writer.write_purchase_order(po_conflict, approval_id=apr_id)
    assert r_conf.status is MockErpWriteStatus.REJECTED
    assert "idempotency_conflict" in r_conf.message
    assert writer.count() == 1

    # 5. 标记已执行并关联审批 ID；到货跟踪绑定同一回执（web_services 沙箱）
    ex = intake.mark_executed(apr_id, po_id=r1.po_id)
    assert ex.executed_po_id == "SIM-PO-0001"

    rt = web_services.SupplyChainRuntime()
    rep = rt.replenishment(dict(dataset="normal", sku="white", budget_cny="4900.00"))
    ord_ref = rt.build_and_submit(dict(run_id=rep["run_id"], supplier_id="SUP-FAST-02"))["order"]
    rt.decide(dict(approval_id=ord_ref["approval_id"], action="approve", note="r6"))
    rcpt = rt.execute_erp(dict(approval_id=ord_ref["approval_id"]))["erp_receipt"]
    arr = rt.state()["orders"][0]["arrival"]
    assert rcpt["po_id"] == "SIM-PO-0001"
    assert rcpt["is_mock"] is True
    arr_res = rt.course(
        "arrival",
        dict(
            mode="mock", generation=rt.generation, run_id=rep["run_id"],
            approval_id=ord_ref["approval_id"], po_id=rcpt["po_id"], observed_on=arr["eta"],
        ),
    )
    assert arr_res["status"] == "arrived"


# ── 七、ACC-003 市场样本量 vs 整体市场容量诚实披露检查 ──
def test_acc003_market_sample_not_falsely_labeled_as_total_capacity() -> None:
    research_src = (WB_ROOT / "views" / "research.py").read_text(encoding="utf-8")
    assert "搜索样本量" in research_src
    assert "非完整市场容量" in research_src
    assert "样本" in research_src
