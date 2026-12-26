"""补货工作台每日销量校验异常处理集成测试（01-R12c-4-1）。

通过临时 JSON 文件 + patch default_demo_snapshot_path，完整走真实
JsonFileReplenishmentSnapshotRepository 读取层与 Streamlit AppTest，覆盖：
1. 取消件数超限、缺布尔标记（is_stockout / is_campaign_peak）、重复日期、
   非法销售日期、非法上市日期（含空字符串及对象型异常载荷）；
2. 空会话、已有草稿（含过期成功结果）、修正输入后同会话重新运行恢复；
3. 旧汇总矛盾对照（net_sales_30d=999999、window_days=1 仍按自然窗口得出 240 件 / 4800 元）；
4. 非 DailySalesValidationError 异常（如 sales 为非字典触发 TypeError）不被宽泛吞掉。
"""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from ecommerce_agent_platform.context.supply_chain.application.replenishment.dto import (
    ReplenishmentSimulationResult,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    ReplenishmentDraft,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure import (
    mock_snapshot_repository as repo,
)
from ecommerce_agent_platform.context.supply_chain.infrastructure.memory_draft_repository import (
    InMemoryReplenishmentDraftRepository,
)

APP_PATH = str(Path(__file__).resolve().parents[2] / "streamlit_app.py")


def _load_base_payload() -> dict:
    return json.loads(repo.default_demo_snapshot_path().read_text(encoding="utf-8"))


def _mutate_case(case: str) -> dict:
    """构造仅针对目标字段的独立内存 JSON 副本。"""
    payload = copy.deepcopy(_load_base_payload())
    sales = payload["snapshots"][0]["sales"]
    # 与 Codex 验收口径一致：同时写入矛盾的旧汇总字段，验证不会被兜底回退。
    sales.update(net_sales_30d=999999, window_days=1)
    rows = sales["daily_sales"]

    if case == "legacy_ok":
        return payload
    if case == "cancel_exceeds_ordered":
        rows[0]["cancelled_qty"] = 99
    elif case == "missing_is_stockout":
        del rows[0]["is_stockout"]
    elif case == "missing_is_campaign_peak":
        del rows[0]["is_campaign_peak"]
    elif case == "duplicate_date":
        rows.append(copy.deepcopy(rows[0]))
    elif case == "invalid_date":
        rows[0]["date"] = "2026-02-30"
    elif case == "invalid_listed_on_calendar":
        sales["listed_on"] = "2026-02-30"
    elif case == "invalid_listed_on_empty":
        sales["listed_on"] = ""
    elif case == "invalid_listed_on_raw_object":
        sales["listed_on"] = {"raw_secret": "RAW_PAYLOAD_SHOULD_NOT_LEAK"}
    else:
        raise AssertionError(f"未知测试场景: {case}")
    return payload


def _rendered_all_text(at: AppTest) -> str:
    parts = [
        str(elem.value)
        for elem in list(at.markdown)
        + list(at.success)
        + list(at.error)
        + list(at.warning)
        + list(at.info)
    ]
    return "\n".join(parts)


def _create_seed_draft_and_result(
    tmp_path: Path,
) -> tuple[ReplenishmentDraft, ReplenishmentSimulationResult]:
    """用真实应用服务和正常样例生成一条草稿与对应成功结果。"""
    valid_path = tmp_path / "seed_valid.json"
    valid_path.write_text(
        json.dumps(_mutate_case("legacy_ok"), ensure_ascii=False),
        encoding="utf-8",
    )
    with patch.object(repo, "default_demo_snapshot_path", return_value=valid_path):
        at = AppTest.from_file(APP_PATH, default_timeout=15).run()
        assert not at.exception
        at.button(key="sc_run_simulation_btn").click().run()
        assert not at.exception
        drafts = at.session_state["sc_draft_repo"].list_all()
        assert len(drafts) == 1
        result = at.session_state["sc_last_result"]
        assert result.calculation.suggested_qty == 240
        return drafts[0], result


_INVALID_CASES = [
    ("cancel_exceeds_ordered", ("cancelled_exceeds_ordered", "cancelled_qty", "2026-08-18")),
    ("missing_is_stockout", ("missing_field", "is_stockout", "索引 `0`")),
    ("missing_is_campaign_peak", ("missing_field", "is_campaign_peak", "索引 `0`")),
    ("duplicate_date", ("duplicate_date", "2026-08-18", "索引 `30`")),
    ("invalid_date", ("invalid_date", "date", "索引 `0`")),
    ("invalid_listed_on_calendar", ("invalid_listed_on", "listed_on")),
    ("invalid_listed_on_empty", ("invalid_listed_on", "listed_on")),
    ("invalid_listed_on_raw_object", ("invalid_listed_on", "listed_on")),
]


@pytest.mark.parametrize("case,expected_tokens", _INVALID_CASES)
def test_invalid_daily_sales_empty_session_controlled_error(
    tmp_path: Path,
    case: str,
    expected_tokens: tuple[str, ...],
) -> None:
    """空会话加载非法每日销量 JSON 时应受控提示、不崩溃、不建草稿、不泄堆栈或原始载荷。"""
    demo_path = tmp_path / "demo.json"
    demo_path.write_text(json.dumps(_mutate_case(case), ensure_ascii=False), encoding="utf-8")

    with patch.object(repo, "default_demo_snapshot_path", return_value=demo_path):
        at = AppTest.from_file(APP_PATH, default_timeout=15).run()

    assert not at.exception
    assert len(at.error) == 1
    err_text = str(at.error[0].value)
    for token in expected_tokens:
        assert token in err_text, f"{case} 错误提示缺少关键定位信息 {token!r}: {err_text}"
    assert "核实" in err_text
    assert "禁止补零" in err_text
    assert "Traceback" not in err_text
    assert "Uncaught app execution" not in err_text
    assert "RAW_PAYLOAD_SHOULD_NOT_LEAK" not in err_text

    # 阻止本次试算，不渲染成功卡片，不缓存失败仓储，不创建草稿。
    rendered = _rendered_all_text(at)
    assert 'class="wb-ok-card"' not in rendered
    assert "sc_run_simulation_btn" not in [b.key for b in at.button]
    assert "sc_snapshot_repo" not in at.session_state
    assert (
        "sc_draft_repo" not in at.session_state
        or at.session_state["sc_draft_repo"].count() == 0
    )


@pytest.mark.parametrize(
    "case,expected_tokens",
    [
        ("cancel_exceeds_ordered", ("cancelled_exceeds_ordered", "cancelled_qty", "2026-08-18")),
        ("missing_is_stockout", ("missing_field", "is_stockout", "索引 `0`")),
        ("duplicate_date", ("duplicate_date", "2026-08-18", "索引 `30`")),
        ("invalid_date", ("invalid_date", "date", "索引 `0`")),
        ("invalid_listed_on_calendar", ("invalid_listed_on", "listed_on")),
    ],
)
def test_invalid_daily_sales_preserves_existing_draft_and_hides_stale_result(
    tmp_path: Path,
    case: str,
    expected_tokens: tuple[str, ...],
) -> None:
    """已有草稿与过期成功结果会话遇非法 JSON 时，保留原草稿且不展示过期成功结果。"""
    seed_draft, stale_result = _create_seed_draft_and_result(tmp_path)
    draft_repo = InMemoryReplenishmentDraftRepository()
    draft_repo.save(seed_draft)

    bad_path = tmp_path / "demo_bad.json"
    bad_path.write_text(json.dumps(_mutate_case(case), ensure_ascii=False), encoding="utf-8")

    with patch.object(repo, "default_demo_snapshot_path", return_value=bad_path):
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.session_state["sc_draft_repo"] = draft_repo
        at.session_state["sc_last_result"] = stale_result
        at.run()

    assert not at.exception
    assert len(at.error) == 1
    err_text = str(at.error[0].value)
    for token in expected_tokens:
        assert token in err_text
    assert "当前已保留 1 条模拟草稿" in err_text
    assert "Traceback" not in err_text

    # 过期成功结果不得展示，且原草稿完整保留未被覆盖或清空。
    rendered = _rendered_all_text(at)
    assert 'class="wb-ok-card"' not in rendered
    assert "240 件" not in rendered
    assert "4,800.00 元" not in rendered
    assert at.session_state["sc_draft_repo"].count() == 1
    assert at.session_state["sc_draft_repo"].list_all() == [seed_draft]
    assert at.session_state["sc_last_result"] is None


@pytest.mark.parametrize(
    "bad_case",
    [
        "cancel_exceeds_ordered",
        "missing_is_stockout",
        "duplicate_date",
        "invalid_date",
        "invalid_listed_on_calendar",
    ],
)
def test_invalid_daily_sales_recovers_after_json_fixed_in_same_session(
    tmp_path: Path,
    bad_case: str,
) -> None:
    """修正非法 JSON 后在同一会话重新运行可正常恢复并完成试算。"""
    valid_payload = _mutate_case("legacy_ok")
    bad_payload = _mutate_case(bad_case)
    demo_path = tmp_path / "demo_recover.json"
    demo_path.write_text(json.dumps(bad_payload, ensure_ascii=False), encoding="utf-8")

    with patch.object(repo, "default_demo_snapshot_path", return_value=demo_path):
        at = AppTest.from_file(APP_PATH, default_timeout=15).run()
        assert not at.exception
        assert len(at.error) == 1
        assert "sc_snapshot_repo" not in at.session_state

        # 覆盖为合法 JSON（保留矛盾旧汇总用于同时验证无回退）。
        demo_path.write_text(
            json.dumps(valid_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        at.run()
        assert not at.exception
        assert len(at.error) == 0

        at.button(key="sc_run_simulation_btn").click().run()
        assert not at.exception
        calc = at.session_state["sc_last_result"].calculation
        assert calc.suggested_qty == 240
        assert calc.daily_avg_sales == 10
        assert calc.cargo_value_cny == Decimal("4800.00")


def test_legacy_contradictory_summary_does_not_override_natural_window(tmp_path: Path) -> None:
    """旧汇总净销量 999999、窗口 1 天时，页面试算仍严格按自然销量窗口得出 240 件 / 4800 元。"""
    demo_path = tmp_path / "demo_legacy.json"
    demo_path.write_text(
        json.dumps(_mutate_case("legacy_ok"), ensure_ascii=False),
        encoding="utf-8",
    )

    with patch.object(repo, "default_demo_snapshot_path", return_value=demo_path):
        at = AppTest.from_file(APP_PATH, default_timeout=15).run()
        assert not at.exception
        at.button(key="sc_run_simulation_btn").click().run()
        assert not at.exception
        calc = at.session_state["sc_last_result"].calculation
        assert calc.suggested_qty == 240
        assert calc.daily_avg_sales == 10
        assert calc.cargo_value_cny == Decimal("4800.00")


def test_non_daily_sales_exception_is_not_swallowed(tmp_path: Path) -> None:
    """非 DailySalesValidationError 异常（如 sales 非字典触发 TypeError）必须继续暴露。"""
    payload = copy.deepcopy(_load_base_payload())
    payload["snapshots"][0]["sales"] = "not_a_dict"
    demo_path = tmp_path / "demo_type_error.json"
    demo_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with patch.object(repo, "default_demo_snapshot_path", return_value=demo_path):
        at = AppTest.from_file(APP_PATH, default_timeout=15).run()

    assert len(at.exception) == 1
    assert at.exception[0].proto.type == "TypeError"
    assert "sales 字段类型非法" in str(at.exception[0].message)
