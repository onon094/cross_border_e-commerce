"""Streamlit 补货决策页面测试（使用 Streamlit AppTest 驱动根入口 streamlit_app.py）。

验证范围：
1. 两组验收样例切换、库存/在途明细展示与试算结果（含“模拟试算，未下单”标注）；
2. 白色样例预算 4800 通过、改为 4799 停止且不新增草稿；
3. 页面重跑与重复点击不重复建草稿（幂等复用）；
4. 主动修改参数后旧结果标为已过期，并作为新请求重新试算；
5. 手动复用已有请求标识且修改数量时仍拦截冲突（idempotency_conflict）；
6. 两个独立 AppTest 会话彻底隔离。
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    InTransitEvaluationItem,
    InTransitShipment,
    ReplenishmentDraft,
    SkuReplenishmentSnapshot,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_draft_repository import (
    InMemoryReplenishmentDraftRepository,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.mock_snapshot_repository import (
    default_demo_snapshot_path,
    parse_snapshot_dict,
)
from ecommerce_agent_platform.interface.streamlit.components.metric_cards import (
    build_in_transit_evaluation_rows,
    build_raw_in_transit_rows,
)

APP_PATH = str(Path(__file__).resolve().parents[2] / "streamlit_app.py")


def _all_text(at: AppTest) -> str:
    """收集页面上所有文本类组件内容，便于断言中文展示结果。"""
    chunks: list[str] = []
    for elem in list(at.markdown) + list(at.success) + list(at.error) + list(at.warning) + list(at.info):
        chunks.append(str(elem.value))
    for metric in at.metric:
        chunks.append(f"{metric.label}:{metric.value}")
    return "\n".join(chunks)


def _extract_ok_kpis(at: AppTest) -> dict[str, str]:
    """从浅绿成功卡片 HTML 中提取 3 个主指标（未渲染成功卡时返回空字典）。"""
    joined = "\n".join(str(elem.value) for elem in at.markdown)
    if "wb-ok-card" not in joined:
        return {}
    pairs = re.findall(
        r'class="wb-ok-kpi-label">(.*?)</div>\s*<div class="wb-ok-kpi-value">(.*?)</div>',
        joined,
        flags=re.DOTALL,
    )
    return {re.sub(r"<[^>]+>", "", k).strip(): re.sub(r"<[^>]+>", "", v).strip() for k, v in pairs}


def _extract_equation_values(at: AppTest) -> dict[str, str]:
    """从「计算依据」公式条 HTML 中提取 5 项数值。"""
    joined = "\n".join(str(elem.value) for elem in at.markdown)
    pairs = re.findall(
        r'class="wb-eq-label">(.*?)</span>\s*<span class="wb-eq-value">(.*?)</span>',
        joined,
        flags=re.DOTALL,
    )
    return {re.sub(r"<[^>]+>", "", k).strip(): re.sub(r"<[^>]+>", "", v).strip() for k, v in pairs}


def test_two_golden_cases_on_streamlit_page() -> None:
    """验证白色 M 码与红色小码两组验收样例在新工作台上的完整展示与计算结果。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert len(at.selectbox) == 0

    # 默认加载白色 M 码 T 恤 + 正常补货，点击试算补货
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception

    text_white = _all_text(at)
    assert "模拟试算，未下单" in text_white
    assert "2026-10-07" in text_white
    assert "280 件" in text_white
    assert "230 件" in text_white
    assert "20 箱" in text_white
    assert "240 件" in text_white
    assert "4,800.00 元" in text_white
    assert _extract_ok_kpis(at) == {
        "建议补货": "240 件",
        "整箱数量": "20 箱",
        "预计货值": "¥4,800.00",
    }
    assert at.session_state["sc_draft_repo"].count() == 1

    # 点击可见「红色小码」商品按钮（替代旧下拉框切换）
    at.button(key="sc_product_btn_red").click().run()
    assert not at.exception
    assert at.session_state["sc_selected_snapshot_id"] == "red_tshirt_s"
    assert at.session_state["sc_lead_time_days"] == 20
    assert at.session_state["sc_safety_days"] == 14
    assert float(at.session_state["sc_budget_cny"]) == 10000.0
    # 切换商品后，旧结果应标记为已过期，且请求标识已推进为新请求
    assert any("已过期" in str(w.value) for w in at.warning)
    assert at.session_state["sc_request_id_input"] == "REQ-0002"

    # 点击试算补货
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception

    text_red = _all_text(at)
    assert "模拟试算，未下单" in text_red
    assert "2026-04-20" in text_red
    assert "136 件" in text_red
    assert "51 件" in text_red
    assert "3 箱" in text_red
    assert "72 件" in text_red
    assert "2,808.00 元" in text_red
    assert _extract_ok_kpis(at) == {
        "建议补货": "72 件",
        "整箱数量": "3 箱",
        "预计货值": "¥2,808.00",
    }
    assert at.session_state["sc_draft_repo"].count() == 2


def test_white_case_budget_4800_to_4799_stops_without_adding_draft() -> None:
    """D-2026-1226-01 替代旧停止规则：预算从 4800 改为 4799（新请求）时显示「超预算，待审批」、超支 1 元并生成风险草稿。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()

    # 预算设为 4800 -> 正常 auto 并生成 1 条草稿
    at.number_input(key="sc_budget_cny").set_value(4800.0).run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 1
    assert len(at.error) == 0

    # 预算改为 4799 -> 旧结果标过期，点击试算生成第 2 条超预算风险草稿（待审批，不减量）
    at.number_input(key="sc_budget_cny").set_value(4799.0).run()
    assert any("已过期" in str(w.value) for w in at.warning)

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    warn_text = "\n".join(str(w.value) for w in at.warning)
    assert "超预算，待审批" in warn_text
    assert "budget_conflict" in warn_text
    assert "4,800.00 元" in warn_text
    assert "4,799.00 元" in warn_text
    assert "超支 1.00 元" in warn_text
    assert at.session_state["sc_draft_repo"].count() == 2
    assert at.session_state["sc_last_result"].approval_route == "approval"


def test_rerun_and_repeat_click_do_not_duplicate_draft() -> None:
    """页面重跑和原样重复点击「试算补货」都不能重复创建草稿。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()

    at.button(key="sc_run_simulation_btn").click().run()
    assert at.session_state["sc_draft_repo"].count() == 1
    first_draft_id = at.session_state["sc_draft_repo"].list_all()[0].draft_id

    # 普通页面重跑
    at.run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 1

    # 参数未变，再次点击「试算补货」
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all()[0].draft_id == first_draft_id
    assert any("未重复创建草稿" in str(i.value) for i in at.info)


def test_param_change_creates_new_request_and_manual_same_key_conflict_blocked() -> None:
    """改参数后自动作为新请求；若手动复用旧请求标识并改数量，仍须拦截冲突。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()

    # 第一次试算（REQ-0001，240 件）
    at.button(key="sc_run_simulation_btn").click().run()
    assert at.session_state["sc_draft_repo"].count() == 1
    first_key = at.session_state["sc_request_id_input"]
    assert first_key == "REQ-0001"

    # 改交期为 25 天 -> 自动切换为 REQ-0002，旧结果过期
    at.number_input(key="sc_lead_time_days").set_value(25).run()
    assert at.session_state["sc_request_id_input"] == "REQ-0002"
    assert any("已过期" in str(w.value) for w in at.warning)

    # 手动改回 REQ-0001 -> 数量变为 288 件（目标 320，在途 F01=20、F02=40(10月10日<=10月11日)，有效在途 60，缺口 230->240!）
    # 注意：交期改 25 天时目标日变为 10 月 11 日，F02 会被计入！故改为改安全天数 12 天确保建议量严格变化（目标 330，缺口 280，24 箱 288 件）
    at.number_input(key="sc_lead_time_days").set_value(21).run()
    at.number_input(key="sc_safety_days").set_value(12).run()
    at.text_input(key="sc_request_id_input").set_value(first_key).run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception

    error_text = "\n".join(str(e.value) for e in at.error)
    assert "idempotency_conflict" in error_text
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all()[0].suggested_qty == 240

    # 改为新请求标识后正常创建第 2 条草稿
    at.text_input(key="sc_request_id_input").set_value("REQ-NEW-002").run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 2


def test_disable_auto_request_id_intercepts_param_change_conflict() -> None:
    """关闭自动生成请求标识后修改参数并直接提交，原标识冲突须被拦截。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()

    at.button(key="sc_run_simulation_btn").click().run()
    assert at.session_state["sc_draft_repo"].count() == 1

    at.checkbox(key="sc_auto_request_id").uncheck().run()
    at.number_input(key="sc_safety_days").set_value(12).run()
    assert at.session_state["sc_request_id_input"] == "REQ-0001"

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    error_text = "\n".join(str(e.value) for e in at.error)
    assert "idempotency_conflict" in error_text
    assert at.session_state["sc_draft_repo"].count() == 1


def test_different_streamlit_sessions_are_isolated() -> None:
    """验证两个独立 Streamlit 会话的草稿仓储互不共享、完全隔离。"""
    session_a = AppTest.from_file(APP_PATH, default_timeout=15)
    session_b = AppTest.from_file(APP_PATH, default_timeout=15)

    session_a.run()
    session_a.button(key="sc_run_simulation_btn").click().run()
    assert session_a.session_state["sc_draft_repo"].count() == 1

    session_b.run()
    assert not session_b.exception
    assert session_b.session_state["sc_draft_repo"].count() == 0


class _InMemorySnapshotRepository:
    """仅用于页面测试的内存快照仓储，避免改动磁盘原始样例文件。"""

    def __init__(self, snapshots: list[SkuReplenishmentSnapshot]) -> None:
        self._by_id = {snap.snapshot_id: snap for snap in snapshots}

    def list_snapshots(self) -> list[SkuReplenishmentSnapshot]:
        return list(self._by_id.values())

    def get_by_id(self, snapshot_id: str) -> SkuReplenishmentSnapshot:
        return self._by_id[snapshot_id]


def _make_mutated_white_snapshot_with_f01_dates(
    *,
    estimated_arrival_date="2026-09-20",
    available_date="2026-09-20",
) -> SkuReplenishmentSnapshot:
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    for item in payload["snapshots"]:
        if item["snapshot_id"] == "white_tshirt_m":
            mutated = copy.deepcopy(item)
            mutated["in_transit_shipments"][0]["estimated_arrival_date"] = estimated_arrival_date
            mutated["in_transit_shipments"][0]["available_date"] = available_date
            return parse_snapshot_dict(mutated)
    raise AssertionError("未在演示快照文件中找到 white_tshirt_m 样例")


def _make_existing_white_draft(idempotency_key: str = "REQ-EXISTING-01") -> ReplenishmentDraft:
    return ReplenishmentDraft(
        draft_id="SIM-DRAFT-0001",
        idempotency_key=idempotency_key,
        sku_key="store-A_T恤_白_M",
        product_name="白色 M 码 T 恤",
        store_id="store-A",
        warehouse_id="US-FBA-01",
        as_of=date(2026, 9, 16),
        target_arrival_date=date(2026, 10, 7),
        lead_time_days=21,
        safety_days=7,
        budget_cny=Decimal("10000.00"),
        suggested_cartons=20,
        suggested_qty=240,
        cargo_value_cny=Decimal("4800.00"),
        currency="CNY",
        created_at=datetime(2026, 9, 16, 8, 0, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize(
    ("bad_eta", "kind"),
    [("2026-02-30", "invalid"), ("bad", "invalid"), (None, "missing")],
    ids=["page_f01_eta_2026_02_30", "page_f01_eta_bad", "page_f01_eta_none"],
)
def test_page_handles_invalid_or_missing_estimated_arrival_date_without_crashing(
    bad_eta, kind: str
) -> None:
    """01-R12b：AppTest 内存注入非法/缺失预计到达日（可售日仍合法），页面区分双日期、受控停止且不建/不改草稿。"""
    mutated_white = _make_mutated_white_snapshot_with_f01_dates(
        estimated_arrival_date=bad_eta,
        available_date="2026-09-20",
    )

    # 1) 空草稿仓储：页面首次加载与点击试算均不得报错
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([mutated_white])
    at.run()
    assert not at.exception

    raw_transit_df = at.dataframe[0].value
    assert "预计到达日" in raw_transit_df.columns
    assert "预计可售日" in raw_transit_df.columns
    f01_raw_eta = str(raw_transit_df.loc[raw_transit_df["货件号"] == "F01", "预计到达日"].iloc[0])
    f01_raw_av = str(raw_transit_df.loc[raw_transit_df["货件号"] == "F01", "预计可售日"].iloc[0])
    f02_raw_eta = str(raw_transit_df.loc[raw_transit_df["货件号"] == "F02", "预计到达日"].iloc[0])
    if kind == "missing":
        assert "缺失" in f01_raw_eta and "待核实" in f01_raw_eta
    else:
        assert "无效" in f01_raw_eta and "待核实" in f01_raw_eta
        assert "缺失" not in f01_raw_eta
    assert f01_raw_av == "2026-09-20"
    assert f02_raw_eta == "2026-10-10"

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) >= 1
    error_text = "\n".join(str(e.value) for e in at.error)
    assert "missing_key_date" in error_text
    assert "F01" in error_text
    assert "预计到达日" in error_text
    assert "待核实" in error_text

    assert _extract_ok_kpis(at) == {}
    eq_map = _extract_equation_values(at)
    assert eq_map["有效在途"] == "—"
    assert eq_map["净缺口"] == "—"

    eval_df = at.dataframe[0].value
    assert "预计到达日" in eval_df.columns
    assert "预计可售日" in eval_df.columns
    f01_eval_eta = str(eval_df.loc[eval_df["货件号"] == "F01", "预计到达日"].iloc[0])
    if kind == "missing":
        assert "缺失" in f01_eval_eta and "待核实" in f01_eval_eta
    else:
        assert "无效" in f01_eval_eta and "待核实" in f01_eval_eta
        assert "缺失" not in f01_eval_eta
    assert at.session_state["sc_draft_repo"].count() == 0

    # 2) 已存在草稿：加载与点击试算均不得新增或覆盖原草稿
    pre_repo = InMemoryReplenishmentDraftRepository()
    existing_draft = _make_existing_white_draft("REQ-EXISTING-01")
    pre_repo.save(existing_draft)

    at_existing = AppTest.from_file(APP_PATH, default_timeout=15)
    at_existing.session_state["sc_draft_repo"] = pre_repo
    at_existing.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([mutated_white])
    at_existing.run()
    assert not at_existing.exception

    for req_key in ("REQ-BAD-DATE-NEW", "REQ-EXISTING-01"):
        at_existing.text_input(key="sc_request_id_input").set_value(req_key).run()
        at_existing.button(key="sc_run_simulation_btn").click().run()
        assert not at_existing.exception
        assert at_existing.session_state["sc_draft_repo"].count() == 1
        assert at_existing.session_state["sc_draft_repo"].list_all()[0] == existing_draft


@pytest.mark.parametrize(
    ("bad_av", "kind"),
    [("2026-02-30", "invalid"), ("bad", "invalid"), (None, "missing")],
    ids=["page_av_2026_02_30", "page_av_bad", "page_av_none"],
)
def test_r12b_page_invalid_or_missing_available_date_only_hints_and_keeps_deduction(
    bad_av, kind: str
) -> None:
    """01-R12b：预计到达日合法时，页面预计可售日缺失或非法仅作提示，不停止且仍按到达日计入 20 件。"""
    mutated_white = _make_mutated_white_snapshot_with_f01_dates(
        estimated_arrival_date="2026-09-20",
        available_date=bad_av,
    )
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([mutated_white])
    at.run()
    assert not at.exception

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert _extract_equation_values(at)["有效在途"] == "20 件"
    assert _extract_ok_kpis(at) == {
        "建议补货": "240 件",
        "整箱数量": "20 箱",
        "预计货值": "¥4,800.00",
    }
    eval_df = at.dataframe[0].value
    f01_av = str(eval_df.loc[eval_df["货件号"] == "F01", "预计可售日"].iloc[0])
    f01_eta = str(eval_df.loc[eval_df["货件号"] == "F01", "预计到达日"].iloc[0])
    assert f01_eta == "2026-09-20"
    if kind == "missing":
        assert "缺失" in f01_av and "待核实" in f01_av
    else:
        assert "无效" in f01_av and "待核实" in f01_av
    assert any("预计可售日提示" in str(i.value) for i in at.info)
    assert at.session_state["sc_draft_repo"].count() == 1


@pytest.mark.parametrize(
    ("eta", "av", "expected_in_transit", "expected_qty", "expected_value"),
    [
        ("2026-09-20", "2026-10-08", "20 件", "240 件", "¥4,800.00"),
        ("2026-10-08", "2026-09-20", "0 件", "252 件", "¥5,040.00"),
    ],
    ids=["b20_eta_early_av_late", "reverse_eta_late_av_early"],
)
def test_r12b_page_dual_dates_divergent_displays_both_columns_and_basis(
    eta: str, av: str, expected_in_transit: str, expected_qty: str, expected_value: str
) -> None:
    """01-R12b（B-20 及反向）：页面同时展示双日期列与口径说明，且按预计到达日输出正确建议量。"""
    mutated_white = _make_mutated_white_snapshot_with_f01_dates(
        estimated_arrival_date=eta,
        available_date=av,
    )
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([mutated_white])
    at.run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert "预计到达日" in _all_text(at) and "预计可售日" in _all_text(at)
    assert _extract_equation_values(at)["有效在途"] == expected_in_transit
    kpis = _extract_ok_kpis(at)
    assert kpis["建议补货"] == expected_qty
    assert kpis["预计货值"] == expected_value
    eval_df = at.dataframe[0].value
    assert str(eval_df.loc[eval_df["货件号"] == "F01", "预计到达日"].iloc[0]) == eta
    assert str(eval_df.loc[eval_df["货件号"] == "F01", "预计可售日"].iloc[0]) == av


def test_r12b1_page_duplicate_sync_abnormal_available_date_shows_hint_and_counts_20() -> None:
    """01-R12b-1：页面展示重复同步异常可售日（到达日一致）仅提示不停止，只计 20 且不回填到达日。"""
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    white_raw = next(
        copy.deepcopy(item)
        for item in payload["snapshots"]
        if item["snapshot_id"] == "white_tshirt_m"
    )
    x = copy.deepcopy(white_raw["in_transit_shipments"][0])
    y = {**copy.deepcopy(x), "available_date": "2026-02-30"}
    white_raw["in_transit_shipments"] = [x, y]

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([parse_snapshot_dict(white_raw)])
    at.run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert _extract_equation_values(at)["有效在途"] == "20 件"
    assert _extract_ok_kpis(at) == {
        "建议补货": "240 件",
        "整箱数量": "20 箱",
        "预计货值": "¥4,800.00",
    }
    eval_df = at.dataframe[0].value
    assert len(eval_df) == 2
    assert list(eval_df["计入件数"]) == ["20", "0"]
    assert "无效" in str(eval_df.iloc[1]["预计可售日"]) and "待核实" in str(eval_df.iloc[1]["预计可售日"])
    assert any("预计可售日提示" in str(i.value) for i in at.info)
    assert at.session_state["sc_draft_repo"].count() == 1


def test_raw_and_evaluation_in_transit_tables_format_dates_safely() -> None:
    """直接测试两张在途明细表的预计到达日与预计可售日展示：正常日期照常、缺失/空白示缺失待核实、非法文本与 falsy 非法值示无效待核实。"""
    samples = [
        ("S-VALID", date(2026, 9, 20), "valid"),
        ("S-NONE", None, "missing"),
        ("S-EMPTY", "", "missing"),
        ("S-SPACES", "   ", "missing"),
        ("S-BAD-DATE", "2026-02-30", "invalid"),
        ("S-BAD-TEXT", "bad", "invalid"),
        ("S-FALSE", False, "invalid"),
        ("S-ZERO", 0, "invalid"),
        ("S-EMPTY-DICT", {}, "invalid"),
        ("S-EMPTY-LIST", [], "invalid"),
    ]

    raw_shipments = [
        InTransitShipment(sid, "SKU-1", 20, "confirmed", raw_dt, estimated_arrival_date=raw_dt)
        for sid, raw_dt, _ in samples
    ]
    eval_items = [
        InTransitEvaluationItem(
            sid, "SKU-1", 20, "confirmed", raw_dt, False, 0, "测试说明", estimated_arrival_date=raw_dt
        )
        for sid, raw_dt, _ in samples
    ]

    for table_rows in (
        build_raw_in_transit_rows(raw_shipments),
        build_in_transit_evaluation_rows(eval_items),
    ):
        for col in ("预计到达日", "预计可售日"):
            by_id = {row["货件号"]: row[col] for row in table_rows}
            for sid, _, kind in samples:
                display = by_id[sid]
                if kind == "valid":
                    assert display == "2026-09-20"
                elif kind == "missing":
                    assert "缺失" in display and "待核实" in display
                else:
                    assert "无效" in display and "待核实" in display
                    assert "缺失" not in display


def test_r10_auto_request_id_first_simulation_white_golden() -> None:
    """01-R10：自动编号首次试算白色金样，生成 REQ-0001 草稿且仍为 240 件 / 4800.00 元。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert at.session_state["sc_request_id_input"] == "REQ-0001"

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0

    drafts = at.session_state["sc_draft_repo"].list_all()
    assert len(drafts) == 1
    assert drafts[0].idempotency_key == "REQ-0001"
    assert drafts[0].suggested_qty == 240
    assert drafts[0].cargo_value_cny == Decimal("4800.00")


def test_r10_auto_request_id_second_simulation_after_param_change_avoids_duplicate() -> None:
    """01-R10：已有 REQ-0002 草稿后修改交期再次自动试算，必须避开已存在编号生成新编号，不误报幂等冲突。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # 首次试算占用 REQ-0002（此时初始序号为 1），生成白色金样草稿（240 件 / 4800.00 元）
    at.text_input(key="sc_request_id_input").set_value("REQ-0002").run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    first_draft = at.session_state["sc_draft_repo"].list_all()[0]
    assert first_draft.idempotency_key == "REQ-0002"
    assert first_draft.suggested_qty == 240
    assert first_draft.cargo_value_cny == Decimal("4800.00")

    # 开启自动编号状态下修改交期（21 -> 18 天），第二次自动试算不得重复生成 REQ-0002 或误触发幂等冲突
    at.number_input(key="sc_lead_time_days").set_value(18).run()
    second_key = at.session_state["sc_request_id_input"]
    assert second_key != "REQ-0002"

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0

    drafts = at.session_state["sc_draft_repo"].list_all()
    assert len(drafts) == 2
    assert drafts[0] == first_draft
    assert drafts[1].idempotency_key == second_key
    assert drafts[1].idempotency_key != drafts[0].idempotency_key
    assert drafts[1].suggested_qty == 204
    assert drafts[1].cargo_value_cny == Decimal("4080.00")


def test_r10_auto_request_id_skips_multiple_existing_draft_keys() -> None:
    """01-R10：草稿仓储已存在多个自动编号（REQ-0001~0003）时，连续两次自动试算依次生成 REQ-0004 和 REQ-0005。"""
    pre_repo = InMemoryReplenishmentDraftRepository()
    existing_drafts = [
        ReplenishmentDraft(
            draft_id=f"SIM-DRAFT-{idx:04d}",
            idempotency_key=f"REQ-{idx:04d}",
            sku_key="store-A_T恤_白_M",
            product_name="白色 M 码 T 恤",
            store_id="store-A",
            warehouse_id="US-FBA-01",
            as_of=date(2026, 9, 16),
            target_arrival_date=date(2026, 10, 7),
            lead_time_days=21,
            safety_days=7 + idx,
            budget_cny=Decimal("10000.00"),
            suggested_cartons=20 + idx,
            suggested_qty=(20 + idx) * 12,
            cargo_value_cny=Decimal((20 + idx) * 12) * Decimal("20.00"),
            currency="CNY",
            created_at=datetime(2026, 9, 16, 8, idx, tzinfo=timezone.utc),
        )
        for idx in (1, 2, 3)
    ]
    for d in existing_drafts:
        pre_repo.save(d)

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_draft_repo"] = pre_repo
    at.run()
    assert not at.exception

    # 首次自动编号必须避开 REQ-0001 ~ REQ-0003
    first_auto_key = at.session_state["sc_request_id_input"]
    assert first_auto_key == "REQ-0004"

    # 第一次自动试算（默认白色金样：240 件 / 4800.00 元）
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert pre_repo.count() == 4
    draft_4 = pre_repo.get_by_idempotency_key("REQ-0004")
    assert draft_4 is not None
    assert draft_4.suggested_qty == 240
    assert draft_4.cargo_value_cny == Decimal("4800.00")

    # 修改交期（21 -> 18 天）进行第二次自动试算，必须生成下一个可用编号 REQ-0005
    at.number_input(key="sc_lead_time_days").set_value(18).run()
    second_auto_key = at.session_state["sc_request_id_input"]
    assert second_auto_key == "REQ-0005"
    assert second_auto_key != first_auto_key

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert pre_repo.count() == 5
    draft_5 = pre_repo.get_by_idempotency_key("REQ-0005")
    assert draft_5 is not None
    assert draft_5.suggested_qty == 204
    assert draft_5.cargo_value_cny == Decimal("4080.00")

    # 原有 3 条草稿内容完全不被覆盖
    all_drafts = pre_repo.list_all()
    assert all_drafts[:3] == existing_drafts


def test_r10_manual_duplicate_request_id_not_renamed_and_preserves_idempotency() -> None:
    """01-R10：用户手动填写重复编号不得被自动改名，同参数幂等复用、改参数拦截幂等冲突，且原草稿不被覆盖。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # 首次试算创建 REQ-0001
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    original_draft = at.session_state["sc_draft_repo"].list_all()[0]
    assert original_draft.idempotency_key == "REQ-0001"
    assert original_draft.suggested_qty == 240

    # 1) 手动填 REQ-0001 且参数不变：不自动改名，幂等复用原草稿
    at.text_input(key="sc_request_id_input").set_value("REQ-0001").run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_request_id_input"] == "REQ-0001"
    assert at.session_state["sc_draft_repo"].count() == 1
    assert any("未重复创建草稿" in str(i.value) for i in at.info)

    # 2) 修改安全天数（7 -> 12）后，手动填回 REQ-0001：不得自动改名，按 FR-020/FR-022 拦截幂等冲突
    at.number_input(key="sc_safety_days").set_value(12).run()
    at.text_input(key="sc_request_id_input").set_value("REQ-0001").run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_request_id_input"] == "REQ-0001"
    error_text = "\n".join(str(e.value) for e in at.error)
    assert "idempotency_conflict" in error_text
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all()[0] == original_draft


_UI1_DEMO_IDS = (
    "white_tshirt_m_demo_duplicate_f01",
    "white_tshirt_m_demo_qty_conflict_f01",
    "white_tshirt_m_demo_mixed_sku_f01",
)


def _metric_map(at: AppTest) -> dict[str, str]:
    return {m.label: m.value for m in at.metric}


def test_ui1_dropdown_preserves_defaults_and_exposes_three_demo_presets() -> None:
    """01-UI1（随 01-UI2A 迁移至可见商品按钮 + 常显场景按钮）：覆盖白色 5 场景与红色 1 正常场景，无旧下拉框。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert len(at.selectbox) == 0

    assert at.session_state["sc_selected_snapshot_id"] == "white_tshirt_m"
    assert "白色 M 码" in at.button(key="sc_product_btn_white").label
    assert "红色小码" in at.button(key="sc_product_btn_red").label

    expected_pairs = (
        ("normal", "正常补货", "white_tshirt_m"),
        ("duplicate_f01", "在途货件完全重复", _UI1_DEMO_IDS[0]),
        ("qty_conflict_f01", "同号货件数量冲突", _UI1_DEMO_IDS[1]),
        ("mixed_sku_f01", "同号不同商品混装", _UI1_DEMO_IDS[2]),
        ("missing_sales", "近 30 天销量缺失", _UI2_MISSING_SALES_ID),
    )
    seen_ids: set[str] = set()
    for sk, label_part, expected_sid in expected_pairs:
        btn = at.button(key=f"sc_scenario_btn_{sk}")
        assert not btn.disabled
        assert label_part in btn.label
        btn.click().run()
        assert not at.exception
        actual_sid = at.session_state["sc_selected_snapshot_id"]
        assert actual_sid == expected_sid
        seen_ids.add(actual_sid)

    # 切到红色小码：重置为正常补货并得到第 6 个唯一快照标识
    at.button(key="sc_product_btn_red").click().run()
    assert not at.exception
    assert at.session_state["sc_selected_snapshot_id"] == "red_tshirt_s"
    seen_ids.add("red_tshirt_s")
    assert len(seen_ids) == 6
    for sk, _, _ in expected_pairs[1:]:
        b = at.button(key=f"sc_scenario_btn_{sk}")
        assert b.disabled
        assert "仅白色可用" in b.label


def test_ui1_switch_three_in_transit_presets_drafts_stale_and_golden_intact() -> None:
    """01-UI1（随 01-UI2A 迁移控件）：同会话依次切换并试算三个在途预设，核对明细表、草稿数 1→1→1、过期提示、原草稿未覆盖及双金样未污染。"""
    original_json_text = default_demo_snapshot_path().read_text(encoding="utf-8")

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # 1) 在途货件完全重复（F01 白T 20件出现两次，保留 F02 40件）
    at.button(key="sc_scenario_btn_duplicate_f01").click().run()
    assert not at.exception
    raw_dup = at.dataframe[0].value
    assert len(raw_dup) == 3
    assert list(raw_dup["货件号"]) == ["F01", "F02", "F01"]
    assert list(raw_dup["商品 SKU"]) == ["store-A_T恤_白_M", "store-A_T恤_白_M", "store-A_T恤_白_M"]
    assert list(raw_dup["数量（件）"]) == ["20", "40", "20"]

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    eq_dup = _extract_equation_values(at)
    kpi_dup = _extract_ok_kpis(at)
    assert eq_dup["有效在途"] == "20 件"
    assert eq_dup["净缺口"] == "230 件"
    assert kpi_dup["整箱数量"] == "20 箱"
    assert kpi_dup["建议补货"] == "240 件"
    assert kpi_dup["预计货值"] == "¥4,800.00"
    assert at.session_state["sc_draft_repo"].count() == 1
    first_draft = at.session_state["sc_draft_repo"].list_all()[0]
    assert first_draft.suggested_qty == 240
    assert first_draft.cargo_value_cny == Decimal("4800.00")

    # 2) 同号货件数量冲突（副本 F01 仅改为 30件，保留 F02 40件）
    at.button(key="sc_scenario_btn_qty_conflict_f01").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    raw_qty_conflict = at.dataframe[0].value
    assert len(raw_qty_conflict) == 3
    assert list(raw_qty_conflict["货件号"]) == ["F01", "F02", "F01"]
    assert list(raw_qty_conflict["商品 SKU"]) == ["store-A_T恤_白_M", "store-A_T恤_白_M", "store-A_T恤_白_M"]
    assert list(raw_qty_conflict["数量（件）"]) == ["20", "40", "30"]

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    err_qty = "\n".join(str(e.value) for e in at.error)
    assert "in_transit_conflict" in err_qty
    assert "F01" in err_qty
    assert "待核实" in err_qty
    assert "数量" in err_qty
    assert _extract_ok_kpis(at) == {}
    eq_qty = _extract_equation_values(at)
    assert eq_qty["有效在途"] == "—"
    assert eq_qty["净缺口"] == "—"
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft

    # 3) 同号不同商品混装（副本仅把商品标识改为红色样例 SKU TEE-RD-S，仍为 20件；按 D-2026-1226-04 四元组隔离，白色只计 20）
    at.button(key="sc_scenario_btn_mixed_sku_f01").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    raw_mixed = at.dataframe[0].value
    assert len(raw_mixed) == 3
    assert list(raw_mixed["货件号"]) == ["F01", "F02", "F01"]
    assert list(raw_mixed["商品 SKU"]) == ["store-A_T恤_白_M", "store-A_T恤_白_M", "TEE-RD-S"]
    assert list(raw_mixed["数量（件）"]) == ["20", "40", "20"]
    assert "四元组隔离" in str(raw_mixed.iloc[2]["备注"])

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    eq_mixed = _extract_equation_values(at)
    kpi_mixed = _extract_ok_kpis(at)
    assert eq_mixed["有效在途"] == "20 件"
    assert eq_mixed["净缺口"] == "230 件"
    assert kpi_mixed["整箱数量"] == "20 箱"
    assert kpi_mixed["建议补货"] == "240 件"
    assert kpi_mixed["预计货值"] == "¥4,800.00"
    eval_mixed = at.dataframe[0].value
    assert len(eval_mixed) == 3
    assert list(eval_mixed["计入件数"]) == ["20", "0", "0"]
    assert "非本商品" in str(eval_mixed.iloc[2]["判定与排除原因"])
    assert at.session_state["sc_draft_repo"].count() == 2
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft

    # 4) 切回白色正常样例：仅保留原两行 F01/F02，结果不变
    at.button(key="sc_scenario_btn_normal").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    raw_white = at.dataframe[0].value
    assert len(raw_white) == 2
    assert list(raw_white["货件号"]) == ["F01", "F02"]
    assert list(raw_white["数量（件）"]) == ["20", "40"]

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    kpi_white = _extract_ok_kpis(at)
    assert kpi_white["建议补货"] == "240 件"
    assert kpi_white["预计货值"] == "¥4,800.00"
    assert at.session_state["sc_draft_repo"].count() == 3
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft

    # 5) 切回红色正常样例：无在途记录，结果不变
    at.button(key="sc_product_btn_red").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    assert any("当前样例无在途货件记录" in str(i.value) for i in at.info)

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    kpi_red = _extract_ok_kpis(at)
    assert kpi_red["建议补货"] == "72 件"
    assert kpi_red["预计货值"] == "¥2,808.00"
    assert at.session_state["sc_draft_repo"].count() == 4

    # 6) 独立新会话不受污染，且原始 JSON 文件未变
    fresh = AppTest.from_file(APP_PATH, default_timeout=15)
    fresh.run()
    assert not fresh.exception
    assert fresh.session_state["sc_draft_repo"].count() == 0
    fresh_raw_white = fresh.dataframe[0].value
    assert len(fresh_raw_white) == 2
    assert list(fresh_raw_white["货件号"]) == ["F01", "F02"]
    assert default_demo_snapshot_path().read_text(encoding="utf-8") == original_json_text
    assert len(json.loads(original_json_text)["snapshots"]) == 2


def test_ui1_conflict_preset_on_empty_repo_creates_zero_drafts() -> None:
    """01-UI1（随 01-UI2A 迁移控件）：空会话直接选择数量冲突预设点击试算，停止并提示 F01 与待核实，且草稿数保持 0。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    at.button(key="sc_scenario_btn_qty_conflict_f01").click().run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception

    err_text = "\n".join(str(e.value) for e in at.error)
    assert "in_transit_conflict" in err_text
    assert "F01" in err_text
    assert "待核实" in err_text
    assert at.session_state["sc_draft_repo"].count() == 0
    assert _extract_ok_kpis(at) == {}
    assert _extract_equation_values(at)["净缺口"] == "—"


_UI2_MISSING_SALES_ID = "white_tshirt_m_demo_missing_sales"
_ORIGINAL_FIVE_LABELS = (
    "正常补货",
    "在途货件完全重复",
    "同号货件数量冲突",
    "同号不同商品混装",
    "红色小码",
)


def test_ui2_dropdown_appends_missing_sales_preset_as_unique_sixth_option() -> None:
    """01-UI2（随 01-UI2A 迁移至常显按钮）：保留原五种组合名称与顺序，第六种销量缺失组合唯一且可直接选中。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert len(at.selectbox) == 0

    for label in _ORIGINAL_FIVE_LABELS[:4]:
        assert any(label in b.label for b in at.button)
    assert "红色小码" in at.button(key="sc_product_btn_red").label

    missing_btn = at.button(key="sc_scenario_btn_missing_sales")
    assert not missing_btn.disabled
    assert "近 30 天销量缺失" in missing_btn.label
    missing_btn.click().run()
    assert not at.exception
    assert at.session_state["sc_selected_snapshot_id"] == _UI2_MISSING_SALES_ID


def test_ui2_missing_sales_empty_session_stops_without_zero_fill_or_draft() -> None:
    """01-UI2（随 01-UI2A 迁移控件）：空会话选中销量缺失预设，页面明确显示缺失且不补零，试算停止返回 missing_sales、无建议量/货值且草稿为 0。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    at.button(key="sc_scenario_btn_missing_sales").click().run()
    assert not at.exception
    text_before = _all_text(at)
    assert "缺失" in text_before
    assert "2026-09-16" in text_before
    assert "120 件" in text_before
    assert "12 件/箱" in text_before
    assert "20.00 元" in text_before
    raw_df = at.dataframe[0].value
    assert len(raw_df) == 2
    assert list(raw_df["货件号"]) == ["F01", "F02"]
    assert list(raw_df["数量（件）"]) == ["20", "40"]

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    err_text = "\n".join(str(e.value) for e in at.error)
    assert "missing_sales" in err_text
    assert "缺失" in err_text
    # 验证未补零、逐日数据缺失且失败原因明确
    last_calc = at.session_state["sc_last_result"].calculation
    assert last_calc.net_sales_30d is None
    assert last_calc.sales_window_days is None
    assert last_calc.sales_valid_net_sales is None
    assert last_calc.sales_window_failure_reason == "missing_sales_data"

    assert _extract_ok_kpis(at) == {}
    eq_after = _extract_equation_values(at)
    assert eq_after["目标库存"] == "—"
    assert eq_after["有效在途"] == "—"
    assert eq_after["净缺口"] == "—"
    # 已知可售库存仍清晰展示（与停止稿一致）
    assert eq_after["本地可售"] == "20 件"
    assert eq_after["亚马逊仓可售"] == "10 件"
    assert at.session_state["sc_draft_repo"].count() == 0


def test_ui2_missing_sales_preserves_existing_white_draft_and_restores_golden() -> None:
    """01-UI2（随 01-UI2A 迁移控件）：已有白色草稿后切到销量缺失预设并试算，旧结果标过期、原草稿不变；切回白色恢复 300 件净销量及 240 件 / 4800 元。"""
    original_json_text = default_demo_snapshot_path().read_text(encoding="utf-8")

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # 1) 白色正常样例生成第 1 条草稿
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 1
    first_draft = at.session_state["sc_draft_repo"].list_all()[0]
    assert first_draft.suggested_qty == 240
    assert first_draft.cargo_value_cny == Decimal("4800.00")

    # 2) 切换到销量缺失演示预设并试算：旧结果标过期，停止 missing_sales，原草稿不变
    at.button(key="sc_scenario_btn_missing_sales").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    assert "缺失" in _all_text(at)

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    err_text = "\n".join(str(e.value) for e in at.error)
    assert "missing_sales" in err_text
    assert _extract_ok_kpis(at) == {}
    assert _extract_equation_values(at)["净缺口"] == "—"
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft

    # 3) 切回白色正常样例：恢复 30 条逐日记录，试算后恢复 300 件有效净销、240 件及 4800.00 元，旧结果标过期提示
    at.button(key="sc_scenario_btn_normal").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    assert "30 条逐日记录" in _all_text(at)

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert "300 件" in _all_text(at)
    kpi_white = _extract_ok_kpis(at)
    assert kpi_white["整箱数量"] == "20 箱"
    assert kpi_white["建议补货"] == "240 件"
    assert kpi_white["预计货值"] == "¥4,800.00"
    assert "4,800.00 元" in _all_text(at)
    assert at.session_state["sc_draft_repo"].count() == 2
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft

    # 4) 磁盘原始 JSON 未被修改
    assert default_demo_snapshot_path().read_text(encoding="utf-8") == original_json_text
    parsed = json.loads(original_json_text)["snapshots"]
    assert len(parsed) == 2
    assert parsed[0]["sales"]["net_sales_30d"] == 300


def test_ui2a_workbench_uses_visible_product_and_scenario_controls_without_selectbox() -> None:
    """01-UI2A：工作台以可见商品按钮和常显测试场景替代旧下拉框，红色商品切换重置正常并禁用其余四项。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # 不得保留旧下拉框控件
    assert len(at.selectbox) == 0

    # 商品切换与 5 个常显场景按钮全部存在
    btn_white = at.button(key="sc_product_btn_white")
    btn_red = at.button(key="sc_product_btn_red")
    assert btn_white is not None and btn_red is not None

    scenario_keys = (
        "normal",
        "duplicate_f01",
        "qty_conflict_f01",
        "mixed_sku_f01",
        "missing_sales",
    )
    for sk in scenario_keys:
        b = at.button(key=f"sc_scenario_btn_{sk}")
        assert not b.disabled

    # 切到红色小码：场景重置为正常补货，其余 4 项仍可见、禁用并标注“仅白色可用”
    at.button(key="sc_scenario_btn_missing_sales").click().run()
    assert at.session_state["sc_selected_snapshot_id"] == "white_tshirt_m_demo_missing_sales"
    at.button(key="sc_product_btn_red").click().run()
    assert not at.exception
    assert at.session_state["sc_selected_snapshot_id"] == "red_tshirt_s"
    assert not at.button(key="sc_scenario_btn_normal").disabled
    for sk in scenario_keys[1:]:
        b = at.button(key=f"sc_scenario_btn_{sk}")
        assert b.disabled
        assert "仅白色可用" in b.label


def test_ui2a_single_snapshot_injected_runs_without_crashing() -> None:
    """01-UI2A：仅注入单个快照时工作台仍可正常运行并完成试算，不得崩溃。"""
    mutated_white = _make_mutated_white_snapshot_with_f01_dates(
        estimated_arrival_date="2026-09-20",
        available_date="2026-09-20",
    )
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([mutated_white])
    at.run()
    assert not at.exception
    assert len(at.selectbox) == 0
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 1


_UI3_ZERO_SALES_ID = "white_tshirt_m_demo_zero_sales"


def test_ui3_zero_sales_button_order_seven_combos_and_red_disabled() -> None:
    """01-UI3：保留原 2 商品与 5 场景顺序名称，销量缺失下方新增第 6 个场景按钮，共 7 种唯一有效组合且红色禁用。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert len(at.selectbox) == 0

    product_buttons = [b for b in at.button if b.key and b.key.startswith("sc_product_btn_")]
    scenario_buttons = [b for b in at.button if b.key and b.key.startswith("sc_scenario_btn_")]
    assert [b.key for b in product_buttons] == ["sc_product_btn_white", "sc_product_btn_red"]
    assert [b.key for b in scenario_buttons] == [
        "sc_scenario_btn_normal",
        "sc_scenario_btn_duplicate_f01",
        "sc_scenario_btn_qty_conflict_f01",
        "sc_scenario_btn_mixed_sku_f01",
        "sc_scenario_btn_missing_sales",
        "sc_scenario_btn_zero_sales",
    ]
    assert "近30天真实零销量" in scenario_buttons[5].label

    seen_ids: set[str] = set()
    expected_white = (
        ("normal", "white_tshirt_m"),
        ("duplicate_f01", _UI1_DEMO_IDS[0]),
        ("qty_conflict_f01", _UI1_DEMO_IDS[1]),
        ("mixed_sku_f01", _UI1_DEMO_IDS[2]),
        ("missing_sales", _UI2_MISSING_SALES_ID),
        ("zero_sales", _UI3_ZERO_SALES_ID),
    )
    for sk, sid in expected_white:
        b = at.button(key=f"sc_scenario_btn_{sk}")
        assert not b.disabled
        b.click().run()
        assert not at.exception
        actual_sid = at.session_state["sc_selected_snapshot_id"]
        assert actual_sid == sid
        seen_ids.add(actual_sid)

    # 切到红色小码：重置为正常补货，其余 5 项均禁用且注明仅白色可用
    at.button(key="sc_product_btn_red").click().run()
    assert not at.exception
    assert at.session_state["sc_selected_snapshot_id"] == "red_tshirt_s"
    seen_ids.add("red_tshirt_s")
    assert len(seen_ids) == 7
    assert not at.button(key="sc_scenario_btn_normal").disabled
    for sk, _ in expected_white[1:]:
        b = at.button(key=f"sc_scenario_btn_{sk}")
        assert b.disabled
        assert "仅白色可用" in b.label


def test_ui3_zero_sales_empty_session_passes_with_zero_qty_and_zero_drafts() -> None:
    """01-UI3：空会话选中真实零销量，显示净销量 0 件、试算正常通过且建议 0 件、不生成草稿。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    at.button(key="sc_scenario_btn_zero_sales").click().run()
    assert not at.exception
    text_before = _all_text(at)
    assert "自然窗口销量" in text_before and "30 条逐日记录" in text_before
    raw_df = at.dataframe[0].value
    assert len(raw_df) == 2
    assert list(raw_df["货件号"]) == ["F01", "F02"]
    assert list(raw_df["数量（件）"]) == ["20", "40"]

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0

    last_calc = at.session_state["sc_last_result"].calculation
    assert type(last_calc.sales_valid_net_sales) is int and last_calc.sales_valid_net_sales == 0
    assert last_calc.sales_window_days == 30
    assert last_calc.sales_valid_days == 30
    assert _extract_ok_kpis(at) == {
        "建议补货": "0 件",
        "整箱数量": "0 箱",
        "预计货值": "¥0.00",
    }
    assert _extract_equation_values(at)["净缺口"] == "0 件"
    assert at.session_state["sc_draft_repo"].count() == 0


def test_ui3_zero_sales_preserves_draft_keeps_missing_sales_stopped_and_restores_white() -> None:
    """01-UI3：已有白色草稿后切至零销量（标过期、建议 0 不覆盖）、再切销量缺失（仍停止）、切回白色恢复 240 件 / 4800 元。"""
    original_json_text = default_demo_snapshot_path().read_text(encoding="utf-8")

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # 1) 白色正常样例生成第 1 条草稿
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 1
    first_draft = at.session_state["sc_draft_repo"].list_all()[0]

    # 2) 切换到真实零销量：旧结果标过期，试算正常通过 0 件，不新增/覆盖草稿
    at.button(key="sc_scenario_btn_zero_sales").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert _extract_ok_kpis(at)["建议补货"] == "0 件"
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft

    # 3) 切换到销量缺失：旧结果标过期，仍按 missing_sales 停止且草稿不变
    at.button(key="sc_scenario_btn_missing_sales").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert "missing_sales" in "\n".join(str(e.value) for e in at.error)
    assert _extract_ok_kpis(at) == {}
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft

    # 4) 切回白色正常样例：恢复 240 件 / ¥4,800.00，原草稿不变，磁盘 JSON 未改
    at.button(key="sc_scenario_btn_normal").click().run()
    assert not at.exception
    assert any("已过期" in str(w.value) for w in at.warning)
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    assert _extract_ok_kpis(at) == {
        "建议补货": "240 件",
        "整箱数量": "20 箱",
        "预计货值": "¥4,800.00",
    }
    assert at.session_state["sc_draft_repo"].count() == 2
    assert at.session_state["sc_draft_repo"].list_all()[0] == first_draft
    assert default_demo_snapshot_path().read_text(encoding="utf-8") == original_json_text


def test_r12a_ui1_duplicate_preset_empty_and_existing_draft() -> None:
    """01-R12a（B-04）：独立验证完全重复预设在空草稿与已有草稿下均去重计 20 件、缺口 230、20 箱 240 件 4800 元。"""
    # 1) 空草稿仓储
    at_empty = AppTest.from_file(APP_PATH, default_timeout=15)
    at_empty.run()
    at_empty.button(key="sc_scenario_btn_duplicate_f01").click().run()
    at_empty.button(key="sc_run_simulation_btn").click().run()
    assert not at_empty.exception
    assert len(at_empty.error) == 0
    assert _extract_equation_values(at_empty)["有效在途"] == "20 件"
    assert _extract_equation_values(at_empty)["净缺口"] == "230 件"
    assert _extract_ok_kpis(at_empty) == {
        "建议补货": "240 件",
        "整箱数量": "20 箱",
        "预计货值": "¥4,800.00",
    }
    eval_df = at_empty.dataframe[0].value
    assert len(eval_df) == 3
    assert "去重" in str(eval_df.iloc[2]["判定与排除原因"])
    assert at_empty.session_state["sc_draft_repo"].count() == 1

    # 2) 已有草稿仓储（原草稿不被覆盖）
    pre_repo = InMemoryReplenishmentDraftRepository()
    existing_draft = _make_existing_white_draft("REQ-EXISTING-01")
    pre_repo.save(existing_draft)
    at_existing = AppTest.from_file(APP_PATH, default_timeout=15)
    at_existing.session_state["sc_draft_repo"] = pre_repo
    at_existing.run()
    at_existing.button(key="sc_scenario_btn_duplicate_f01").click().run()
    at_existing.button(key="sc_run_simulation_btn").click().run()
    assert not at_existing.exception
    assert len(at_existing.error) == 0
    assert pre_repo.count() == 2
    assert pre_repo.list_all()[0] == existing_draft


def test_r12a_ui1_qty_conflict_preset_preserves_existing_draft() -> None:
    """01-R12a（B-05）：独立验证数量冲突预设在已有草稿下仍停止且不新增或覆盖原草稿。"""
    pre_repo = InMemoryReplenishmentDraftRepository()
    existing_draft = _make_existing_white_draft("REQ-EXISTING-01")
    pre_repo.save(existing_draft)

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_draft_repo"] = pre_repo
    at.run()
    at.button(key="sc_scenario_btn_qty_conflict_f01").click().run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    err_text = "\n".join(str(e.value) for e in at.error)
    assert "in_transit_conflict" in err_text
    assert "数量" in err_text
    assert "待核实" in err_text
    assert _extract_ok_kpis(at) == {}
    assert pre_repo.count() == 1
    assert pre_repo.list_all()[0] == existing_draft


def test_r12a_ui1_mixed_sku_preset_empty_repo_counts_white_only() -> None:
    """01-R12a（B-06）：空会话单独验证混装预设保留三行原始数据，白色只计 20、缺口 230、20 箱 240 件 4800 元。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    at.button(key="sc_scenario_btn_mixed_sku_f01").click().run()
    assert not at.exception
    raw_df = at.dataframe[0].value
    assert len(raw_df) == 3
    assert list(raw_df["货件号"]) == ["F01", "F02", "F01"]
    assert list(raw_df["商品 SKU"]) == ["store-A_T恤_白_M", "store-A_T恤_白_M", "TEE-RD-S"]
    assert list(raw_df["数量（件）"]) == ["20", "40", "20"]
    assert "四元组隔离" in str(raw_df.iloc[2]["备注"])

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    eq_map = _extract_equation_values(at)
    assert eq_map["有效在途"] == "20 件"
    assert eq_map["净缺口"] == "230 件"
    assert _extract_ok_kpis(at) == {
        "建议补货": "240 件",
        "整箱数量": "20 箱",
        "预计货值": "¥4,800.00",
    }
    eval_df = at.dataframe[0].value
    assert len(eval_df) == 3
    assert list(eval_df["计入件数"]) == ["20", "0", "0"]
    assert "非本商品" in str(eval_df.iloc[2]["判定与排除原因"])
    assert at.session_state["sc_draft_repo"].count() == 1


def test_r12a_red_same_shipment_id_counts_own_only_on_page() -> None:
    """01-R12a（B-03）：红色视角独立内存注入同店仓同号 F01（白 20 + 红 10），页面验证红色只计自己 10 件。"""
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    red_raw = next(
        copy.deepcopy(item)
        for item in payload["snapshots"]
        if item["snapshot_id"] == "red_tshirt_s"
    )
    red_raw["in_transit_shipments"] = [
        {
            "shipment_id": "F01",
            "sku_key": "store-A_T恤_白_M",
            "quantity": 20,
            "status": "confirmed",
            "estimated_arrival_date": "2026-04-10",
            "available_date": "2026-04-10",
            "store_id": "store-A",
            "warehouse_id": "US-FBA-01",
            "note": "同号白色货件",
        },
        {
            "shipment_id": "F01",
            "sku_key": "TEE-RD-S",
            "quantity": 10,
            "status": "confirmed",
            "estimated_arrival_date": "2026-04-10",
            "available_date": "2026-04-10",
            "store_id": "store-A",
            "warehouse_id": "US-FBA-01",
            "note": "同号红色货件",
        },
    ]
    red_snap = parse_snapshot_dict(red_raw)

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([red_snap])
    at.run()
    assert not at.exception
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) == 0
    eq_map = _extract_equation_values(at)
    assert eq_map["有效在途"] == "10 件"
    assert eq_map["净缺口"] == "41 件"
    assert _extract_ok_kpis(at) == {
        "建议补货": "48 件",
        "整箱数量": "2 箱",
        "预计货值": "¥1,872.00",
    }
    eval_df = at.dataframe[0].value
    assert len(eval_df) == 2
    assert list(eval_df["计入件数"]) == ["0", "10"]
    assert "非本商品" in str(eval_df.iloc[0]["判定与排除原因"])
    assert at.session_state["sc_draft_repo"].count() == 1


