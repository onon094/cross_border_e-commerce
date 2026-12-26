"""FR-026 供应商推荐理由生成（领域层确定性中文模板）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》§8.2.8：
  - 基于已有评分排序结果输出推荐供应商与可解释的中文推荐理由；
  - 当胜者相对同一其他候选价格更高但交期更短时，明确点明「降低缺货风险」的取舍；
- 工程约定：
  - 默认推荐排名首位供应商，不重新评分、不重新排序、不修改输入；
  - 仅引用已有分项与综合得分，禁止编造原始价格、交期天数或缺货概率；
  - 按排名顺序取首个同时满足「价格分更低且交期分更高」的同一比较对象，严禁跨对象拼接；
  - 无合规供应商时返回无推荐结果及提示；单家时禁止虚构竞争优势；同分时说明沿用原序；
  - 纯确定性中文模板，相同输入必然产生相同输出，不接入大模型、ERP 或数据库。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.scoring import (
    SupplierScoreResult,
)


@dataclass(frozen=True)
class SupplierRecommendation:
    """FR-026 推荐输出：推荐供应商标识与确定性中文推荐理由。"""

    recommended_supplier_id: str | None
    reason: str


def _format_score(value: Decimal) -> str:
    """按非科学计数法格式化得分，去除多余尾随零而不提前舍入有效小数。"""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def recommend_supplier(ranked_results: Sequence[SupplierScoreResult]) -> SupplierRecommendation:
    """基于已有评分排序结果生成推荐供应商及确定性中文推荐理由。"""
    if not ranked_results:
        return SupplierRecommendation(
            recommended_supplier_id=None,
            reason="当前无合规供应商可供推荐，请核实供应商合规状态后再试。",
        )

    winner = ranked_results[0]
    others = ranked_results[1:]

    parts = [
        (
            f"推荐供应商 {winner.supplier_id}，综合得分 {_format_score(winner.total_score)} 分"
            f"（价格分 {_format_score(winner.price_score)}、交期分 {_format_score(winner.lead_time_score)}、"
            f"质量分 {_format_score(winner.quality_score)}、MOQ 分 {_format_score(winner.moq_score)}）。"
        )
    ]

    if not others:
        parts.append("当前仅有一家合规供应商，无其他合规候选可供对比。")
        return SupplierRecommendation(
            recommended_supplier_id=winner.supplier_id,
            reason="".join(parts),
        )

    tied_ids = [peer.supplier_id for peer in others if peer.total_score == winner.total_score]
    if tied_ids:
        parts.append(
            f"其与 {'、'.join(tied_ids)} 综合得分相同（均为 {_format_score(winner.total_score)} 分），"
            f"沿用原有排序推荐首位 {winner.supplier_id}。"
        )

    # 严格在同一比较对象上同时检查价格分更低且交期分更高，按排名顺序取首个匹配者。
    tradeoff_peer = next(
        (
            peer
            for peer in others
            if winner.price_score < peer.price_score and winner.lead_time_score > peer.lead_time_score
        ),
        None,
    )
    if tradeoff_peer is not None:
        parts.append(
            f"相较于 {tradeoff_peer.supplier_id}"
            f"（价格分 {_format_score(tradeoff_peer.price_score)}、"
            f"交期分 {_format_score(tradeoff_peer.lead_time_score)}），"
            f"{winner.supplier_id} 价格分更低、交期分更高（即价格更高但交期更短），"
            "以较高采购成本换取更短交期，有助于降低缺货风险。"
        )
    elif not tied_ids:
        runner_up = others[0]
        if winner.total_score > runner_up.total_score:
            diff = winner.total_score - runner_up.total_score
            parts.append(
                f"综合得分高于次名 {runner_up.supplier_id}"
                f"（{_format_score(runner_up.total_score)} 分）{_format_score(diff)} 分。"
            )
        else:
            parts.append(
                f"沿用原有排序推荐首位 {winner.supplier_id}，"
                f"次位为 {runner_up.supplier_id}（{_format_score(runner_up.total_score)} 分）。"
            )

    return SupplierRecommendation(
        recommended_supplier_id=winner.supplier_id,
        reason="".join(parts),
    )
