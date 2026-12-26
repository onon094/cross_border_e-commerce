"""退款成本回转：区分退回可售、残次品、仅退款不退货；无证据不自动回转。"""

from __future__ import annotations

from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    CostReversalResult,
    OrderLine,
    RefundDisposition,
    RefundRecord,
    ResultStatus,
)


def _has_text(value: str | None) -> bool:
    return value is not None and value.strip() != ""


def evaluate_cost_reversal(
    refund: RefundRecord,
    order_line: OrderLine | None,
) -> CostReversalResult:
    """根据处置类型与证据决定是否回转商品成本。退款金额本身不自动冲回成本。"""
    source = refund.source
    is_mock = refund.is_mock
    cogs = None if order_line is None else order_line.cogs_amount

    if refund.disposition == RefundDisposition.REFUND_ONLY:
        return CostReversalResult(
            status=ResultStatus.OK,
            refund_record_id=refund.record_id,
            order_id=refund.order_id,
            sku_key=refund.sku_key,
            disposition=refund.disposition,
            reversed_cogs=Decimal("0"),
            reason_code="refund_only_no_reversal",
            message="仅退款不退货：商品未退回，禁止回转商品成本。",
            source=source,
            is_mock=is_mock,
        )

    if refund.disposition == RefundDisposition.DEFECTIVE:
        if not (
            _has_text(refund.inspection_evidence)
            and _has_text(refund.inventory_disposition_evidence)
        ):
            return CostReversalResult(
                status=ResultStatus.PENDING_VERIFICATION,
                refund_record_id=refund.record_id,
                order_id=refund.order_id,
                sku_key=refund.sku_key,
                disposition=refund.disposition,
                reversed_cogs=None,
                reason_code="missing_disposition_evidence",
                message="残次品缺少检验或库存处置证据，禁止自动回转成本。",
                source=source,
                is_mock=is_mock,
            )
        return CostReversalResult(
            status=ResultStatus.OK,
            refund_record_id=refund.record_id,
            order_id=refund.order_id,
            sku_key=refund.sku_key,
            disposition=refund.disposition,
            reversed_cogs=Decimal("0"),
            reason_code="defective_no_full_reversal",
            message="残次品不可再售，不按可售退货原样回转商品成本。",
            source=source,
            is_mock=is_mock,
        )

    if refund.disposition == RefundDisposition.RESTOCKABLE:
        if not (
            _has_text(refund.inspection_evidence)
            and _has_text(refund.inventory_disposition_evidence)
        ):
            return CostReversalResult(
                status=ResultStatus.PENDING_VERIFICATION,
                refund_record_id=refund.record_id,
                order_id=refund.order_id,
                sku_key=refund.sku_key,
                disposition=refund.disposition,
                reversed_cogs=None,
                reason_code="missing_restock_evidence",
                message="声称退回可售但缺少实收检验或入库证据，禁止自动回转成本。",
                source=source,
                is_mock=is_mock,
            )
        if cogs is None:
            return CostReversalResult(
                status=ResultStatus.STOP,
                refund_record_id=refund.record_id,
                order_id=refund.order_id,
                sku_key=refund.sku_key,
                disposition=refund.disposition,
                reversed_cogs=None,
                reason_code="missing_cogs",
                message="退回可售但商品成本缺失，成本回转停止，不补零。",
                source=source,
                is_mock=is_mock,
            )
        return CostReversalResult(
            status=ResultStatus.OK,
            refund_record_id=refund.record_id,
            order_id=refund.order_id,
            sku_key=refund.sku_key,
            disposition=refund.disposition,
            reversed_cogs=cogs,
            reason_code="restockable_reversed",
            message="退回可售且具备检验与入库证据，按核定成本回转。",
            source=source,
            is_mock=is_mock,
        )

    return CostReversalResult(
        status=ResultStatus.PENDING_VERIFICATION,
        refund_record_id=refund.record_id,
        order_id=refund.order_id,
        sku_key=refund.sku_key,
        disposition=refund.disposition,
        reversed_cogs=None,
        reason_code="unknown_disposition",
        message="退货处置未知，禁止自动回转成本。",
        source=source,
        is_mock=is_mock,
    )
