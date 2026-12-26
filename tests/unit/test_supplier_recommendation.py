"""02-E｜FR-026 供应商推荐理由生成单元测试（依据需求书 §8.2.8）。"""

from __future__ import annotations

import copy
from decimal import Decimal

from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.recommendation import (
    SupplierRecommendation,
    recommend_supplier,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.scoring import (
    SupplierScoreResult,
    SupplierScoringCandidate,
    score_and_rank_suppliers,
)


def test_fast_vs_cheap_high_price_short_lead_time_tradeoff_from_real_scoring() -> None:
    """场景一：使用 02-D 真实输出，Fast(92) 胜 Cheap(85)，必须点明高价短交期换取降缺货风险。"""
    ranked = score_and_rank_suppliers(
        [
            SupplierScoringCandidate("Fast", Decimal("12.5"), Decimal("5"), Decimal("100"), "ok", None),
            SupplierScoringCandidate("Cheap", Decimal("10"), Decimal("10"), Decimal("100"), "ok", None),
        ]
    )

    assert [(r.supplier_id, r.total_score) for r in ranked] == [
        ("Fast", Decimal("92")),
        ("Cheap", Decimal("85")),
    ]

    rec = recommend_supplier(ranked)
    assert isinstance(rec, SupplierRecommendation)
    assert rec.recommended_supplier_id == "Fast"
    assert "Fast" in rec.reason
    assert "Cheap" in rec.reason
    assert "92" in rec.reason
    assert "80" in rec.reason
    assert "100" in rec.reason
    assert "价格更高" in rec.reason
    assert "交期更短" in rec.reason
    assert "降低缺货风险" in rec.reason
    # 仅有评分数据时，禁止编造原始价格、交期天数与缺货概率。
    for fabricated in ("12.5", "5天", "5 天", "10天", "10 天", "%", "概率"):
        assert fabricated not in rec.reason


def test_abc_case_from_02_d_does_not_misstate_high_price_short_lead_time() -> None:
    """场景二：沿用 02-D 的 A/B/C 样例，推荐 A（85 分），不得误述为高价短交期。"""
    ranked = score_and_rank_suppliers(
        [
            SupplierScoringCandidate("B", Decimal("20"), Decimal("5"), Decimal("200"), "ok", "质量下降"),
            SupplierScoringCandidate("C", Decimal("1"), Decimal("1"), Decimal("1"), "blocked", None),
            SupplierScoringCandidate("A", Decimal("10"), Decimal("10"), Decimal("100"), "ok", None),
        ]
    )

    assert [(r.supplier_id, r.total_score) for r in ranked] == [
        ("A", Decimal("85")),
        ("B", Decimal("67")),
    ]

    rec = recommend_supplier(ranked)
    assert rec.recommended_supplier_id == "A"
    assert "A" in rec.reason
    assert "85" in rec.reason
    assert "100" in rec.reason
    assert "50" in rec.reason
    assert "B" in rec.reason
    assert "67" in rec.reason
    assert "18" in rec.reason
    for forbidden in ("价格更高", "交期更短", "较高采购成本", "降低缺货风险"):
        assert forbidden not in rec.reason


def test_empty_and_all_non_compliant_return_no_recommendation() -> None:
    """空列表或全部不合规导致评分结果为空时，返回无推荐及明确提示。"""
    ranked = score_and_rank_suppliers(
        [SupplierScoringCandidate("BAD-1", Decimal("1"), Decimal("1"), Decimal("1"), "blocked", None)]
    )
    assert ranked == []

    rec_empty = recommend_supplier([])
    rec_all_bad = recommend_supplier(ranked)
    assert rec_empty.recommended_supplier_id is None
    assert rec_all_bad.recommended_supplier_id is None
    assert "无合规供应商" in rec_empty.reason
    assert rec_empty == rec_all_bad


def test_single_compliant_supplier_does_not_fabricate_comparison() -> None:
    """只有一家合规供应商时，引用其得分，禁止虚构竞争对手或优势比较。"""
    ranked = score_and_rank_suppliers(
        [SupplierScoringCandidate("SOLO", Decimal("25"), Decimal("14"), Decimal("500"), "ok", None)]
    )

    rec = recommend_supplier(ranked)
    assert rec.recommended_supplier_id == "SOLO"
    assert "SOLO" in rec.reason
    assert "100" in rec.reason
    assert "仅有一家合规供应商" in rec.reason
    for forbidden in ("相较于", "次名", "价格更高", "交期更短", "降低缺货风险"):
        assert forbidden not in rec.reason


def test_tied_first_place_mentions_tie_and_preserves_original_order() -> None:
    """并列第一时推荐首位，并明确说明综合得分相同、沿用原有排序。"""
    ranked = score_and_rank_suppliers(
        [
            SupplierScoringCandidate("TIE-FIRST", Decimal("10"), Decimal("5"), Decimal("100"), "ok", None),
            SupplierScoringCandidate("TIE-SECOND", Decimal("10"), Decimal("5"), Decimal("100"), "ok", None),
            SupplierScoringCandidate("LOWER", Decimal("20"), Decimal("10"), Decimal("200"), "ok", None),
        ]
    )

    rec = recommend_supplier(ranked)
    assert rec.recommended_supplier_id == "TIE-FIRST"
    assert "TIE-FIRST" in rec.reason
    assert "TIE-SECOND" in rec.reason
    assert "综合得分相同" in rec.reason
    assert "沿用原有排序" in rec.reason
    assert "价格更高" not in rec.reason


def test_multi_supplier_does_not_splice_advantages_from_different_peers() -> None:
    """不得拼接不同候选的局部优势：仅 P1 便宜更快不能与 P2 更慢拼成假取舍。"""
    ranked = [
        SupplierScoreResult("WIN", Decimal("80"), Decimal("70"), Decimal("100"), Decimal("100"), Decimal("83")),
        SupplierScoreResult("P1", Decimal("100"), Decimal("80"), Decimal("60"), Decimal("60"), Decimal("82")),
        SupplierScoreResult("P2", Decimal("70"), Decimal("50"), Decimal("60"), Decimal("60"), Decimal("61")),
    ]

    rec = recommend_supplier(ranked)
    assert rec.recommended_supplier_id == "WIN"
    for forbidden in ("价格更高", "交期更短", "较高采购成本", "降低缺货风险"):
        assert forbidden not in rec.reason


def test_multi_supplier_picks_first_matching_tradeoff_peer_in_rank_order() -> None:
    """多个候选同时满足价更高且交期更短时，按排名顺序取首个满足条件的比较对象。"""
    ranked = [
        SupplierScoreResult("WIN", Decimal("80"), Decimal("100"), Decimal("100"), Decimal("100"), Decimal("92")),
        SupplierScoreResult("NO-MATCH", Decimal("80"), Decimal("90"), Decimal("100"), Decimal("100"), Decimal("89")),
        SupplierScoreResult("FIRST-MATCH", Decimal("100"), Decimal("60"), Decimal("100"), Decimal("100"), Decimal("88")),
        SupplierScoreResult("SECOND-MATCH", Decimal("95"), Decimal("50"), Decimal("100"), Decimal("100"), Decimal("83")),
    ]

    rec = recommend_supplier(ranked)
    assert rec.recommended_supplier_id == "WIN"
    assert "FIRST-MATCH" in rec.reason
    assert "SECOND-MATCH" not in rec.reason
    assert "NO-MATCH" not in rec.reason
    assert "降低缺货风险" in rec.reason


def test_does_not_rescore_resort_or_mutate_and_is_deterministic() -> None:
    """不重新评分或改变输入排序，不修改输入，重复调用返回完全相同结果。"""
    ranked = [
        SupplierScoreResult("FIRST-IN-INPUT", Decimal("80"), Decimal("100"), Decimal("60"), Decimal("100"), Decimal("84.00")),
        SupplierScoreResult("HIGHER-SCORE-SECOND", Decimal("100"), Decimal("50"), Decimal("100"), Decimal("100"), Decimal("85.00")),
    ]
    snapshot = copy.deepcopy(ranked)

    rec1 = recommend_supplier(ranked)
    rec2 = recommend_supplier(ranked)

    assert rec1 == rec2
    assert rec1.recommended_supplier_id == "FIRST-IN-INPUT"
    assert "HIGHER-SCORE-SECOND" in rec1.reason
    assert "高于次名" not in rec1.reason
    assert ranked == snapshot
