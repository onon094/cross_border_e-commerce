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


def test_two_golden_cases_on_streamlit_page() -> None:
    """验证白色 M 码与红色小码两组验收样例在页面上的完整展示与计算结果。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # 默认加载白色 M 码 T 恤，点击试算补货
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
    assert at.session_state["sc_draft_repo"].count() == 1

    # 切换到红色小码 T 恤
    at.selectbox(key="sc_selected_snapshot_id").select("red_tshirt_s").run()
    assert not at.exception
    assert at.session_state["sc_lead_time_days"] == 20
    assert at.session_state["sc_safety_days"] == 14
    assert float(at.session_state["sc_budget_cny"]) == 10000.0
    # 切换样例后，旧结果应标记为已过期，且请求标识已推进为新请求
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
    assert at.session_state["sc_draft_repo"].count() == 2


def test_white_case_budget_4800_to_4799_stops_without_adding_draft() -> None:
    """白色样例预算从 4800 改为 4799 时必须停止（FR-020），且不新增草稿。"""
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()

    # 预算设为 4800 -> 通过并生成 1 条草稿
    at.number_input(key="sc_budget_cny").set_value(4800.0).run()
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert at.session_state["sc_draft_repo"].count() == 1
    assert len(at.error) == 0

    # 预算改为 4799 -> 旧结果标过期，点击试算必须停止且草稿数保持 1
    at.number_input(key="sc_budget_cny").set_value(4799.0).run()
    assert any("已过期" in str(w.value) for w in at.warning)

    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) >= 1
    error_text = "\n".join(str(e.value) for e in at.error)
    assert "budget_conflict" in error_text
    assert "4,800.00 元" in error_text
    assert "4,799.00 元" in error_text
    assert at.session_state["sc_draft_repo"].count() == 1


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


def _make_mutated_white_snapshot_with_f01_date(bad_date) -> SkuReplenishmentSnapshot:
    payload = json.loads(default_demo_snapshot_path().read_text(encoding="utf-8"))
    for item in payload["snapshots"]:
        if item["snapshot_id"] == "white_tshirt_m":
            mutated = copy.deepcopy(item)
            mutated["in_transit_shipments"][0]["available_date"] = bad_date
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
    "bad_available_date",
    ["2026-02-30", "bad"],
    ids=["page_f01_date_2026_02_30", "page_f01_date_bad"],
)
def test_page_handles_invalid_in_transit_available_date_without_crashing(
    bad_available_date: str,
) -> None:
    """AppTest 内存注入非法可售日（2026-02-30 / bad）：页面加载与点击试算均不报错，显示货件号与待核实且不建/不改草稿。"""
    mutated_white = _make_mutated_white_snapshot_with_f01_date(bad_available_date)

    # 1) 空草稿仓储：页面首次加载（原始货件表）与点击试算（试算结果表）均不得报错
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.session_state["sc_snapshot_repo"] = _InMemorySnapshotRepository([mutated_white])
    at.run()
    assert not at.exception

    # 原始货件表：F01 显示无效待核实，F02 保持正常日期
    raw_transit_df = at.dataframe[1].value
    f01_raw_date = str(raw_transit_df.loc[raw_transit_df["货件号"] == "F01", "预计可售日"].iloc[0])
    f02_raw_date = str(raw_transit_df.loc[raw_transit_df["货件号"] == "F02", "预计可售日"].iloc[0])
    assert "无效" in f01_raw_date and "待核实" in f01_raw_date
    assert "缺失" not in f01_raw_date
    assert f02_raw_date == "2026-10-10"

    # 点击试算补货：不得崩溃，展示停止提示（含 F01 与待核实）、结果表展示无效待核实、无采购建议、不建草稿
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    assert len(at.error) >= 1
    error_text = "\n".join(str(e.value) for e in at.error)
    assert "missing_key_date" in error_text
    assert "F01" in error_text
    assert "待核实" in error_text

    metrics_map = {m.label: m.value for m in at.metric}
    assert metrics_map["建议箱数"] == "—"
    assert metrics_map["建议补货件数"] == "—"
    assert metrics_map["补货货值（CNY）"] == "—"

    eval_df = at.dataframe[2].value
    f01_eval_date = str(eval_df.loc[eval_df["货件号"] == "F01", "预计可售日"].iloc[0])
    assert "无效" in f01_eval_date and "待核实" in f01_eval_date
    assert "缺失" not in f01_eval_date
    assert at.session_state["sc_draft_repo"].count() == 0

    # 2) 已存在草稿：加载与点击试算（含复用已有请求标识）均不得新增或覆盖原草稿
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


def test_raw_and_evaluation_in_transit_tables_format_dates_safely() -> None:
    """直接测试两张在途明细表日期展示：正常日期照常、缺失/空白示缺失待核实、非法文本与 falsy 非法值示无效待核实。"""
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
        InTransitShipment(sid, "SKU-1", 20, "confirmed", raw_dt)
        for sid, raw_dt, _ in samples
    ]
    eval_items = [
        InTransitEvaluationItem(sid, "SKU-1", 20, "confirmed", raw_dt, False, 0, "测试说明")
        for sid, raw_dt, _ in samples
    ]

    for table_rows in (
        build_raw_in_transit_rows(raw_shipments),
        build_in_transit_evaluation_rows(eval_items),
    ):
        by_id = {row["货件号"]: row["预计可售日"] for row in table_rows}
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


