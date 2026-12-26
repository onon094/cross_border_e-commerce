"""平台结算对账：按匹配键关联，先按 record_id 防重，支持分笔结算。"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.models import (
    MatchStatus,
    ReconciliationDiff,
    ResultStatus,
    SettlementRecord,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.money import to_decimal

ACTIONABILITY = {
    MatchStatus.AMOUNT_DIFF: 90,
    MatchStatus.PENDING: 85,
    MatchStatus.ORDER_MISSING: 80,
    MatchStatus.PLATFORM_MISSING: 75,
    MatchStatus.DUPLICATE: 70,
    MatchStatus.MATCHED: 10,
}


def is_unattributed_sku(sku_key: str | None) -> bool:
    return sku_key is None or str(sku_key).strip() == ""


def _match_key(record: SettlementRecord) -> tuple[str, str, str, str, str] | None:
    if (
        record.order_id is None
        or str(record.order_id).strip() == ""
        or record.transaction_type is None
        or str(record.transaction_type).strip() == ""
        or record.currency is None
        or str(record.currency).strip() == ""
        or record.settlement_period is None
        or str(record.settlement_period).strip() == ""
    ):
        return None
    return (
        record.store_id,
        record.order_id,
        record.transaction_type,
        record.currency,
        record.settlement_period,
    )


def settlement_fingerprint(record: SettlementRecord) -> tuple[object, ...]:
    """用于判断同一 record_id 的关键字段是否一致。"""
    return (
        record.order_id,
        record.store_id,
        record.sku_key,
        record.transaction_type,
        record.currency,
        record.settlement_period,
        None if record.amount is None else str(record.amount),
        record.amount_minor,
        record.fee_rate_version,
        record.side,
    )


def _canonical_record(records: list[SettlementRecord]) -> SettlementRecord:
    return sorted(
        records,
        key=lambda item: (
            settlement_fingerprint(item),
            item.source,
            "" if item.business_date is None else item.business_date.isoformat(),
            "" if item.occurred_at is None else item.occurred_at.isoformat(),
        ),
    )[0]


def classify_record_ids(
    records: list[SettlementRecord],
) -> tuple[list[SettlementRecord], list[list[SettlementRecord]], list[list[SettlementRecord]]]:
    """按 record_id 分组。

    返回：(幂等去重后的唯一记录, 金额一致的重复组, 金额或关键字段冲突组)。
    结果与输入顺序无关。
    """
    grouped: dict[str, list[SettlementRecord]] = defaultdict(list)
    for record in records:
        grouped[record.record_id].append(record)

    unique: list[SettlementRecord] = []
    identical_groups: list[list[SettlementRecord]] = []
    conflict_groups: list[list[SettlementRecord]] = []
    for record_id in sorted(grouped):
        items = grouped[record_id]
        fingerprints = {settlement_fingerprint(item) for item in items}
        if len(fingerprints) == 1:
            unique.append(_canonical_record(items))
            if len(items) > 1:
                identical_groups.append(sorted(items, key=settlement_fingerprint))
        else:
            conflict_groups.append(
                sorted(items, key=lambda item: (settlement_fingerprint(item), item.source))
            )
    return unique, identical_groups, conflict_groups


def _sum_amounts(records: list[SettlementRecord]) -> Decimal | None:
    total = Decimal("0")
    for record in records:
        if record.amount is None:
            return None
        total += record.amount
    return total


def _fee_rate_version(records: list[SettlementRecord]) -> str | None:
    versions = {record.fee_rate_version for record in records if record.fee_rate_version}
    if len(versions) == 1:
        return next(iter(versions))
    return None


def _resolved_sku(records: list[SettlementRecord]) -> str | None:
    attributed = sorted(
        {record.sku_key for record in records if not is_unattributed_sku(record.sku_key)}
    )
    if len(attributed) == 1:
        return attributed[0]
    return None


def _build_diff(
    *,
    store_id: str,
    order_id: str | None,
    expected_records: list[SettlementRecord],
    actual_records: list[SettlementRecord],
    match_status: MatchStatus,
    status: ResultStatus,
    reason_code: str,
    pending_reason: str,
    next_action: str,
    expected_amount: Decimal | None,
    actual_amount: Decimal | None,
    difference: Decimal | None,
    fee_rate_version: str | None,
    transaction_type: str | None,
    currency: str | None,
    settlement_period: str | None,
    source: str,
    is_mock: bool,
    sku_key: str | None,
) -> ReconciliationDiff:
    expected_ids = tuple(sorted({record.record_id for record in expected_records}))
    actual_ids = tuple(sorted({record.record_id for record in actual_records}))
    diff_id = "|".join(
        [
            store_id,
            order_id or "NO_ORDER",
            transaction_type or "NO_TYPE",
            currency or "NO_CCY",
            settlement_period or "NO_PERIOD",
            match_status.value,
            reason_code,
            ",".join(expected_ids + actual_ids) or "NO_RECORD",
        ]
    )
    evidence = ",".join(
        sorted({record.source for record in expected_records + actual_records if record.source})
    )
    return ReconciliationDiff(
        diff_id=diff_id,
        store_id=store_id,
        order_id=order_id,
        expected_record_ids=expected_ids,
        actual_record_ids=actual_ids,
        transaction_type=transaction_type,
        currency=currency,
        settlement_period=settlement_period,
        expected_amount=expected_amount,
        actual_amount=actual_amount,
        difference=difference,
        fee_rate_version=fee_rate_version,
        match_status=match_status,
        status=status,
        reason_code=reason_code,
        pending_reason=pending_reason,
        next_action=next_action,
        evidence_source=evidence or source,
        actionability=ACTIONABILITY[match_status],
        source=source,
        is_mock=is_mock,
        sku_key=sku_key,
    )


def _conflict_diff(records: list[SettlementRecord], source: str, is_mock: bool) -> ReconciliationDiff:
    canonical = records[0]
    amounts = sorted({("null" if item.amount is None else str(item.amount)) for item in records})
    fingerprints = sorted({str(settlement_fingerprint(item)) for item in records})
    return _build_diff(
        store_id=canonical.store_id,
        order_id=canonical.order_id,
        expected_records=[item for item in records if item.side == "expected"],
        actual_records=[item for item in records if item.side == "actual"],
        match_status=MatchStatus.DUPLICATE,
        status=ResultStatus.STOP,
        reason_code="duplicate_record_id_conflict",
        pending_reason=(
            f"记录 {canonical.record_id} 重复且关键字段冲突，金额集合 {amounts}。"
            f"冲突证据：{' | '.join(fingerprints)}。已阻断该记录，不按输入顺序取第一条。"
        ),
        next_action="核对该 record_id 的原始导出，确认唯一金额与匹配键后再对账。",
        expected_amount=None,
        actual_amount=None,
        difference=None,
        fee_rate_version=None,
        transaction_type=canonical.transaction_type,
        currency=canonical.currency,
        settlement_period=canonical.settlement_period,
        source=canonical.source or source,
        is_mock=canonical.is_mock if records else is_mock,
        sku_key=None if is_unattributed_sku(canonical.sku_key) else canonical.sku_key,
    )


def reconcile_settlements(
    expected_records: list[SettlementRecord],
    actual_records: list[SettlementRecord],
    *,
    source: str = "mock_settlement",
    is_mock: bool = True,
) -> list[ReconciliationDiff]:
    """店铺内按 order_id + 交易类型 + 原币 + 结算周期匹配。差额 = 实际 − 预期。"""
    expected_unique, expected_identical, expected_conflicts = classify_record_ids(expected_records)
    actual_unique, actual_identical, actual_conflicts = classify_record_ids(actual_records)
    diffs: list[ReconciliationDiff] = []

    for group in expected_conflicts + actual_conflicts:
        diffs.append(_conflict_diff(group, source, is_mock))

    for group in expected_identical + actual_identical:
        canonical = _canonical_record(group)
        diffs.append(
            _build_diff(
                store_id=canonical.store_id,
                order_id=canonical.order_id,
                expected_records=[canonical] if canonical.side == "expected" else [],
                actual_records=[canonical] if canonical.side == "actual" else [],
                match_status=MatchStatus.DUPLICATE,
                status=ResultStatus.PENDING_VERIFICATION,
                reason_code="duplicate_record_id",
                pending_reason=(
                    f"记录 {canonical.record_id} 重复出现且金额与关键字段一致，"
                    "已按幂等去重，不重复累计。"
                ),
                next_action="按 record_id 核对平台结算文件与订单侧导出，确认是否重复导入。",
                expected_amount=canonical.amount if canonical.side == "expected" else None,
                actual_amount=canonical.amount if canonical.side == "actual" else None,
                difference=None,
                fee_rate_version=canonical.fee_rate_version,
                transaction_type=canonical.transaction_type,
                currency=canonical.currency,
                settlement_period=canonical.settlement_period,
                source=canonical.source or source,
                is_mock=canonical.is_mock,
                sku_key=None if is_unattributed_sku(canonical.sku_key) else canonical.sku_key,
            )
        )

    expected_groups: dict[tuple[str, str, str, str, str], list[SettlementRecord]] = defaultdict(list)
    actual_groups: dict[tuple[str, str, str, str, str], list[SettlementRecord]] = defaultdict(list)
    unmatched_expected: list[SettlementRecord] = []
    unmatched_actual: list[SettlementRecord] = []

    for record in expected_unique:
        key = _match_key(record)
        if key is None:
            unmatched_expected.append(record)
        else:
            expected_groups[key].append(record)
    for record in actual_unique:
        key = _match_key(record)
        if key is None:
            unmatched_actual.append(record)
        else:
            actual_groups[key].append(record)

    for record in unmatched_expected + unmatched_actual:
        diffs.append(
            _build_diff(
                store_id=record.store_id,
                order_id=record.order_id,
                expected_records=[record] if record.side == "expected" else [],
                actual_records=[record] if record.side == "actual" else [],
                match_status=MatchStatus.PENDING,
                status=ResultStatus.STOP,
                reason_code="missing_match_key",
                pending_reason="缺少订单号、交易类型、原币或结算周期，无法匹配。",
                next_action="补齐匹配键后再对账，禁止仅按订单号去重或强行匹配。",
                expected_amount=record.amount if record.side == "expected" else None,
                actual_amount=record.amount if record.side == "actual" else None,
                difference=None,
                fee_rate_version=record.fee_rate_version,
                transaction_type=record.transaction_type,
                currency=record.currency,
                settlement_period=record.settlement_period,
                source=record.source or source,
                is_mock=record.is_mock,
                sku_key=None if is_unattributed_sku(record.sku_key) else record.sku_key,
            )
        )

    all_keys = sorted(set(expected_groups) | set(actual_groups))
    for key in all_keys:
        store_id, order_id, txn_type, currency, period = key
        expected_group = sorted(expected_groups.get(key, []), key=lambda item: item.record_id)
        actual_group = sorted(actual_groups.get(key, []), key=lambda item: item.record_id)
        sku_key = _resolved_sku(expected_group + actual_group)
        fee_version = _fee_rate_version(expected_group + actual_group)
        expected_amount = _sum_amounts(expected_group) if expected_group else None
        actual_amount = _sum_amounts(actual_group) if actual_group else None

        if expected_group and not actual_group:
            diffs.append(
                _build_diff(
                    store_id=store_id,
                    order_id=order_id,
                    expected_records=expected_group,
                    actual_records=[],
                    match_status=MatchStatus.PLATFORM_MISSING,
                    status=ResultStatus.PENDING_VERIFICATION,
                    reason_code="platform_missing",
                    pending_reason="订单侧有预期结算，平台侧缺少对应入账明细。",
                    next_action="向平台结算报告核对该订单、交易类型、币种与周期是否尚未入账或跨期。",
                    expected_amount=expected_amount,
                    actual_amount=None,
                    difference=None,
                    fee_rate_version=fee_version,
                    transaction_type=txn_type,
                    currency=currency,
                    settlement_period=period,
                    source=source,
                    is_mock=is_mock,
                    sku_key=sku_key,
                )
            )
            continue

        if actual_group and not expected_group:
            diffs.append(
                _build_diff(
                    store_id=store_id,
                    order_id=order_id,
                    expected_records=[],
                    actual_records=actual_group,
                    match_status=MatchStatus.ORDER_MISSING,
                    status=ResultStatus.PENDING_VERIFICATION,
                    reason_code="order_missing",
                    pending_reason="平台侧有结算明细，订单侧缺少对应预期记录。",
                    next_action="回查订单经济字段与费用明细，确认是否漏单、跨店或交易类型不一致。",
                    expected_amount=None,
                    actual_amount=actual_amount,
                    difference=None,
                    fee_rate_version=fee_version,
                    transaction_type=txn_type,
                    currency=currency,
                    settlement_period=period,
                    source=source,
                    is_mock=is_mock,
                    sku_key=sku_key,
                )
            )
            continue

        if expected_amount is None or actual_amount is None:
            diffs.append(
                _build_diff(
                    store_id=store_id,
                    order_id=order_id,
                    expected_records=expected_group,
                    actual_records=actual_group,
                    match_status=MatchStatus.PENDING,
                    status=ResultStatus.STOP,
                    reason_code="missing_settlement_amount",
                    pending_reason="预期或实际金额缺失，停止比较，不补零。",
                    next_action="补齐结算金额后再计算差额。",
                    expected_amount=expected_amount,
                    actual_amount=actual_amount,
                    difference=None,
                    fee_rate_version=fee_version,
                    transaction_type=txn_type,
                    currency=currency,
                    settlement_period=period,
                    source=source,
                    is_mock=is_mock,
                    sku_key=sku_key,
                )
            )
            continue

        difference = actual_amount - expected_amount
        split_note = ""
        if len(expected_group) > 1 or len(actual_group) > 1:
            split_note = "已按匹配键汇总分笔明细，未做多对多重复累计。"

        if difference == Decimal("0"):
            diffs.append(
                _build_diff(
                    store_id=store_id,
                    order_id=order_id,
                    expected_records=expected_group,
                    actual_records=actual_group,
                    match_status=MatchStatus.MATCHED,
                    status=ResultStatus.OK,
                    reason_code="amount_matched",
                    pending_reason=split_note or "预期与实际金额一致。",
                    next_action="无需取证。",
                    expected_amount=expected_amount,
                    actual_amount=actual_amount,
                    difference=difference,
                    fee_rate_version=fee_version,
                    transaction_type=txn_type,
                    currency=currency,
                    settlement_period=period,
                    source=source,
                    is_mock=is_mock,
                    sku_key=sku_key,
                )
            )
            continue

        if fee_version is None:
            diffs.append(
                _build_diff(
                    store_id=store_id,
                    order_id=order_id,
                    expected_records=expected_group,
                    actual_records=actual_group,
                    match_status=MatchStatus.PENDING,
                    status=ResultStatus.PENDING_VERIFICATION,
                    reason_code="missing_fee_rate_version",
                    pending_reason=(
                        f"金额差异 {difference}，但缺少适用费率版本，只标记差异并待核实，"
                        "不能认定平台多收费。"
                        + ((" " + split_note) if split_note else "")
                    ),
                    next_action="补齐适用地区、日期、尺寸重量档与费率版本后，再判断是否构成费用争议。",
                    expected_amount=expected_amount,
                    actual_amount=actual_amount,
                    difference=difference,
                    fee_rate_version=None,
                    transaction_type=txn_type,
                    currency=currency,
                    settlement_period=period,
                    source=source,
                    is_mock=is_mock,
                    sku_key=sku_key,
                )
            )
            continue

        diffs.append(
            _build_diff(
                store_id=store_id,
                order_id=order_id,
                expected_records=expected_group,
                actual_records=actual_group,
                match_status=MatchStatus.AMOUNT_DIFF,
                status=ResultStatus.PENDING_VERIFICATION,
                reason_code="amount_difference",
                pending_reason=(
                    f"预期 {expected_amount}，实际 {actual_amount}，差额 {difference}。"
                    "该差异是核对事实，需结合费率版本取证，不能直接认定平台错误。"
                    + ((" " + split_note) if split_note else "")
                ),
                next_action="核对费率版本、尺寸重量档、退款或调整是否跨期，再决定是否提交财务复核。",
                expected_amount=expected_amount,
                actual_amount=actual_amount,
                difference=difference,
                fee_rate_version=fee_version,
                transaction_type=txn_type,
                currency=currency,
                settlement_period=period,
                source=source,
                is_mock=is_mock,
                sku_key=sku_key,
            )
        )

    return sort_differences(diffs)


def sort_differences(diffs: list[ReconciliationDiff]) -> list[ReconciliationDiff]:
    """按绝对差额影响，再按可行动性排序。"""

    def sort_key(item: ReconciliationDiff) -> tuple[Decimal, int, str]:
        impact = abs(item.difference) if item.difference is not None else Decimal("0")
        if item.difference is None and item.actual_amount is not None:
            impact = abs(item.actual_amount)
        elif item.difference is None and item.expected_amount is not None:
            impact = abs(item.expected_amount)
        return (impact, to_decimal(item.actionability), item.diff_id)

    return sorted(diffs, key=sort_key, reverse=True)


def seller_difference(actual: Decimal, expected: Decimal) -> Decimal:
    """统一卖家视角：入账为正、扣款为负，差额 = 实际 − 预期。"""
    return to_decimal(actual) - to_decimal(expected)


def unique_settlement_records(records: list[SettlementRecord]) -> tuple[list[SettlementRecord], bool]:
    """返回可累计的唯一结算记录。存在冲突时标记 blocked=True。"""
    unique, _identical, conflicts = classify_record_ids(records)
    return unique, bool(conflicts)
