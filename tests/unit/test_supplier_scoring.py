"""02-D｜FR-025 供应商加权评分与排序单元测试（依据需求书 §8.2.7、§9.2.2）。"""

from __future__ import annotations

import copy
from decimal import Decimal

import pytest

from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.scoring import (
    SupplierScoringCandidate,
    score_and_rank_suppliers,
)


def test_hand_calculated_abc_excludes_non_compliant_before_normalization() -> None:
    """独立手算样例：A=85、B=67，不合规 C(1,1,1) 剔除且不得影响归一化基准。"""
    candidates = [
        SupplierScoringCandidate(
            supplier_id="B",
            price=Decimal("20"),
            lead_time_days=Decimal("5"),
            moq=Decimal("200"),
            compliance="ok",
            quality_note="近期批次质量下降",
        ),
        SupplierScoringCandidate(
            supplier_id="C",
            price=Decimal("1"),
            lead_time_days=Decimal("1"),
            moq=Decimal("1"),
            compliance="blocked",
            quality_note=None,
        ),
        SupplierScoringCandidate(
            supplier_id="A",
            price=Decimal("10"),
            lead_time_days=Decimal("10"),
            moq=Decimal("100"),
            compliance="ok",
            quality_note=None,
        ),
    ]

    results = score_and_rank_suppliers(candidates)

    assert [item.supplier_id for item in results] == ["A", "B"]

    score_a, score_b = results
    assert score_a.price_score == Decimal("100")
    assert score_a.lead_time_score == Decimal("50")
    assert score_a.quality_score == Decimal("100")
    assert score_a.moq_score == Decimal("100")
    assert score_a.total_score == Decimal("85")

    assert score_b.price_score == Decimal("50")
    assert score_b.lead_time_score == Decimal("100")
    assert score_b.quality_score == Decimal("60")
    assert score_b.moq_score == Decimal("50")
    assert score_b.total_score == Decimal("67")


def test_single_compliant_supplier_scores_full_or_degraded_quality() -> None:
    """单个合规供应商：三项归一化均为 100；无备注总分 100，有备注总分 92。"""
    ok_single = [
        SupplierScoringCandidate(
            supplier_id="SOLO-1",
            price=Decimal("25"),
            lead_time_days=Decimal("14"),
            moq=Decimal("500"),
            compliance="ok",
            quality_note=None,
        )
    ]
    res1 = score_and_rank_suppliers(ok_single)
    assert len(res1) == 1
    assert res1[0].supplier_id == "SOLO-1"
    assert res1[0].price_score == Decimal("100")
    assert res1[0].lead_time_score == Decimal("100")
    assert res1[0].quality_score == Decimal("100")
    assert res1[0].moq_score == Decimal("100")
    assert res1[0].total_score == Decimal("100")

    degraded_single = [
        SupplierScoringCandidate(
            supplier_id="SOLO-2",
            price=Decimal("25"),
            lead_time_days=Decimal("14"),
            moq=Decimal("500"),
            compliance="ok",
            quality_note="色差返工，质量下降",
        )
    ]
    res2 = score_and_rank_suppliers(degraded_single)
    assert res2[0].quality_score == Decimal("60")
    assert res2[0].total_score == Decimal("92")


def test_all_non_compliant_and_empty_return_empty_list() -> None:
    """全部不合规（即使价格交期 MOQ 异常）或空列表均返回空列表。"""
    assert score_and_rank_suppliers([]) == []

    all_bad = [
        {"supplier_id": "BAD-1", "compliance": "blocked", "price": -1, "lead_time_days": 0, "moq": None},
        {"supplier_id": "BAD-2", "compliance": "OK", "price": 10, "lead_time_days": 5, "moq": 100},
        {"supplier_id": "BAD-3", "compliance": " ok", "price": 10, "lead_time_days": 5, "moq": 100},
        {"supplier_id": "BAD-4", "price": 10, "lead_time_days": 5, "moq": 100},
    ]
    snapshot = copy.deepcopy(all_bad)
    assert score_and_rank_suppliers(all_bad) == []
    assert all_bad == snapshot


def test_tied_total_scores_preserve_original_input_order() -> None:
    """多个合规供应商综合得分相同时，严格保持原始输入顺序。"""
    candidates = [
        SupplierScoringCandidate("TIE-3", Decimal("10"), Decimal("5"), Decimal("100"), compliance="ok"),
        SupplierScoringCandidate("LOW", Decimal("20"), Decimal("10"), Decimal("200"), compliance="ok"),
        SupplierScoringCandidate("TIE-1", Decimal("10"), Decimal("5"), Decimal("100"), compliance="ok"),
        SupplierScoringCandidate("TIE-2", Decimal("10"), Decimal("5"), Decimal("100"), compliance="ok"),
    ]

    results = score_and_rank_suppliers(candidates)

    assert [item.supplier_id for item in results] == ["TIE-3", "TIE-1", "TIE-2", "LOW"]
    assert results[0].total_score == results[1].total_score == results[2].total_score == Decimal("100")
    # LOW：价格 50、交期 50、质量 100（无备注）、MOQ 50 → 50*0.4 + 50*0.3 + 100*0.2 + 50*0.1 = 60
    assert results[3].total_score == Decimal("60")


def test_only_quality_note_differs_changes_total_score_by_8_points() -> None:
    """其余三项完全相同时，仅有质量下降备注会导致综合得分相差 8 分。"""
    candidates = [
        SupplierScoringCandidate(
            supplier_id="NOTE-BAD",
            price=Decimal("15"),
            lead_time_days=Decimal("7"),
            moq=Decimal("120"),
            compliance="ok",
            quality_note="质量下降",
        ),
        SupplierScoringCandidate(
            supplier_id="NOTE-BLANK",
            price=Decimal("15"),
            lead_time_days=Decimal("7"),
            moq=Decimal("120"),
            compliance="ok",
            quality_note="   ",
        ),
        SupplierScoringCandidate(
            supplier_id="NOTE-NONE",
            price=Decimal("15"),
            lead_time_days=Decimal("7"),
            moq=Decimal("120"),
            compliance="ok",
            quality_note=None,
        ),
    ]

    results = score_and_rank_suppliers(candidates)

    assert [item.supplier_id for item in results] == ["NOTE-BLANK", "NOTE-NONE", "NOTE-BAD"]
    assert results[0].total_score == Decimal("100")
    assert results[1].total_score == Decimal("100")
    assert results[2].total_score == Decimal("92")
    assert results[0].total_score - results[2].total_score == Decimal("8")


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("price", None),
        ("price", 0),
        ("price", Decimal("-0.01")),
        ("price", Decimal("NaN")),
        ("price", Decimal("Infinity")),
        ("price", Decimal("-Infinity")),
        ("price", True),
        ("price", "abc"),
        ("price", ""),
        ("lead_time_days", None),
        ("lead_time_days", 0),
        ("lead_time_days", -5),
        ("lead_time_days", float("nan")),
        ("lead_time_days", float("inf")),
        ("lead_time_days", False),
        ("lead_time_days", "   "),
        ("moq", None),
        ("moq", 0),
        ("moq", -10),
        ("moq", "NaN"),
        ("moq", "Infinity"),
        ("moq", True),
        ("moq", "ten"),
    ],
)
def test_invalid_numeric_fields_raise_value_error_with_supplier_and_field(
    field_name: str, bad_value: object
) -> None:
    """价格、交期、MOQ 缺失/非有限/非正/非法类型均明确报错并包含供应商标识与字段名。"""
    item = {
        "supplier_id": "SUP-ERR-1",
        "compliance": "ok",
        "price": Decimal("10"),
        "lead_time_days": Decimal("5"),
        "moq": Decimal("100"),
    }
    item[field_name] = bad_value

    with pytest.raises(ValueError) as exc_info:
        score_and_rank_suppliers([item])

    message = str(exc_info.value)
    assert "SUP-ERR-1" in message
    assert field_name in message


@pytest.mark.parametrize("missing_field", ["price", "lead_time_days", "moq"])
def test_missing_required_field_key_raises_value_error_with_supplier_and_field(missing_field: str) -> None:
    """字典记录完全缺失 price / lead_time_days / moq 键时明确报错并指出供应商和字段。"""
    item = {
        "supplier_id": "SUP-MISS-9",
        "compliance": "ok",
        "price": Decimal("10"),
        "lead_time_days": Decimal("5"),
        "moq": Decimal("100"),
    }
    del item[missing_field]

    with pytest.raises(ValueError) as exc_info:
        score_and_rank_suppliers([item])

    message = str(exc_info.value)
    assert "SUP-MISS-9" in message
    assert missing_field in message


def test_invalid_quality_note_and_missing_supplier_id_raise_explicit_error() -> None:
    """非法 quality_note 类型及缺失供应商标识必须明确报错。"""
    with pytest.raises(ValueError, match="SUP-QN.*quality_note"):
        score_and_rank_suppliers(
            [
                {
                    "supplier_id": "SUP-QN",
                    "compliance": "ok",
                    "price": 10,
                    "lead_time_days": 5,
                    "moq": 100,
                    "quality_note": 123,
                }
            ]
        )

    with pytest.raises(ValueError, match="supplier_id"):
        score_and_rank_suppliers(
            [{"compliance": "ok", "price": 10, "lead_time_days": 5, "moq": 100}]
        )


def test_high_precision_decimal_ranking_no_premature_rounding_and_no_mutation() -> None:
    """高精度小数不提前舍入，排序顺序准确反映微弱差异，且不修改原始输入字典。"""
    # 若提前舍入到两位小数，两者价格分均为 100.00、总分均为 100.00，将错误维持输入顺序。
    raw = [
        {
            "supplier_id": "SLOWER-BY-TINY-FRACTION",
            "compliance": "ok",
            "price": Decimal("10.0000001"),
            "lead_time_days": Decimal("5"),
            "moq": Decimal("100"),
            "quality_note": None,
        },
        {
            "supplier_id": "CHEAPER-BY-TINY-FRACTION",
            "compliance": "ok",
            "price": Decimal("10.0000000"),
            "lead_time_days": Decimal("5"),
            "moq": Decimal("100"),
            "quality_note": None,
        },
    ]
    before = copy.deepcopy(raw)

    results = score_and_rank_suppliers(raw)

    assert [item.supplier_id for item in results] == [
        "CHEAPER-BY-TINY-FRACTION",
        "SLOWER-BY-TINY-FRACTION",
    ]
    assert results[0].total_score == Decimal("100")
    assert results[1].total_score < Decimal("100")
    assert results[1].price_score == (Decimal("10.0000000") / Decimal("10.0000001")) * Decimal("100")
    assert raw == before


def test_float_and_string_inputs_do_not_break_decimal_scoring_and_filter_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    """支持合法数字字符串与 float；并验证确实复用 02-C 的 filter_compliant_suppliers。"""
    import ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.scoring as scoring_mod

    called = {"count": 0}
    real_filter = scoring_mod.filter_compliant_suppliers

    def _spy(items: object) -> list[object]:
        called["count"] += 1
        return real_filter(items)  # type: ignore[arg-type]

    monkeypatch.setattr(scoring_mod, "filter_compliant_suppliers", _spy)

    results = score_and_rank_suppliers(
        [
            {"supplier_id": "STR-A", "compliance": "ok", "price": "10.0", "lead_time_days": 10, "moq": "100"},
            {"supplier_id": "FLT-B", "compliance": "ok", "price": 20.0, "lead_time_days": 5.0, "moq": 200, "quality_note": "质量下降"},
            {"supplier_id": "BAD-C", "compliance": "fail", "price": 1, "lead_time_days": 1, "moq": 1},
        ]
    )

    assert called["count"] == 1
    assert [(item.supplier_id, item.total_score) for item in results] == [
        ("STR-A", Decimal("85")),
        ("FLT-B", Decimal("67")),
    ]
