"""最长合格自然销量窗口选择纯函数领域模块（01-R12c-3，实施 Alpha Q3）。

职责边界：
- 仅在截至 as_of（含首尾）的店铺自然日序列中按 90 → 60 → 30 → 14 → 7 顺序选择最长合格窗口；
- 仅当上市天数不足 7 天时，使用 [listed_on, as_of] 实际区间作为兜底候选并同样检查完整性；
- 复用 01-R12c-2 的 clean_daily_sales，绝不复制清洗规则、绝不读取旧汇总兜底；
- 缺日仅淘汰涉及该日的候选，不补零；已记录但被清洗剔除的日期不视为缺日；
- 日均销量使用 Fraction 精确相除（valid_net_sales / valid_days），禁止提前舍入；
- 不接入 calculator.py、不修改清洗函数/读取层/页面/ERP/预算规则。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import datetime as _dt
from datetime import timedelta
from enum import Enum
from fractions import Fraction

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.daily_sales_cleaning import (
    DailySalesCleaningResult,
    DailySalesCleaningStatus,
    clean_daily_sales,
)
from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    DailySalesRecord,
    DailySalesValidationError,
    validate_daily_sales_records,
)

CANDIDATE_SALES_WINDOWS: tuple[int, ...] = (90, 60, 30, 14, 7)


class SalesWindowSelectionStatus(str, Enum):
    """销量窗口选择最终状态（失败时保留原因供 01-R12c-4 映射，禁止伪装成功）。"""

    OK = "ok"
    STOP = "stop"


class SalesWindowFailureReason(str, Enum):
    """无法产出合格窗口与精确日均销量的原因编码。"""

    MISSING_AS_OF = "missing_as_of"
    MISSING_LISTED_ON = "missing_listed_on"
    LISTED_AFTER_AS_OF = "listed_after_as_of"
    MISSING_SALES_DATA = "missing_sales_data"
    NO_COMPLETE_WINDOW = "no_complete_window"
    NO_VALID_SALES_DAYS = "no_valid_sales_days"


class CandidateWindowRejectionReason(str, Enum):
    """单个候选窗口的淘汰原因编码（严格区分上市时间不足、缺日与清洗全剔除）。"""

    INSUFFICIENT_LISTING_AGE = "insufficient_listing_age"
    MISSING_DATES = "missing_dates"
    NO_VALID_DAYS_AFTER_CLEANING = "no_valid_days_after_cleaning"


@dataclass(frozen=True)
class CandidateWindowEvaluation:
    """单个候选自然窗口的评估记录（保留淘汰原因与缺失日期清单）。"""

    window_days: int
    start_date: _dt.date | None
    end_date: _dt.date | None
    is_new_product_fallback: bool
    qualified: bool
    rejection_reason: CandidateWindowRejectionReason | None
    missing_dates: tuple[_dt.date, ...]
    cleaning_result: DailySalesCleaningResult | None
    reason_text: str


@dataclass(frozen=True)
class SalesWindowSelectionResult:
    """销量窗口选择完整输出（含选中窗口区间、精确分数日均、清洗明细及候选淘汰记录）。"""

    status: SalesWindowSelectionStatus
    failure_reason: SalesWindowFailureReason | None
    failure_message: str | None
    as_of: _dt.date | None
    listed_on: _dt.date | None
    is_new_product_fallback: bool
    selected_window_days: int | None
    start_date: _dt.date | None
    end_date: _dt.date | None
    valid_days: int | None
    valid_net_sales: int | None
    daily_avg_sales: Fraction | None
    cleaning_result: DailySalesCleaningResult | None
    candidate_evaluations: tuple[CandidateWindowEvaluation, ...]


def _is_calendar_date(value: object) -> bool:
    return isinstance(value, _dt.date) and not isinstance(value, _dt.datetime)


def _stopped_result(
    *,
    reason: SalesWindowFailureReason,
    message: str,
    as_of: _dt.date | None,
    listed_on: _dt.date | None,
    candidate_evaluations: tuple[CandidateWindowEvaluation, ...] = (),
) -> SalesWindowSelectionResult:
    return SalesWindowSelectionResult(
        status=SalesWindowSelectionStatus.STOP,
        failure_reason=reason,
        failure_message=message,
        as_of=as_of,
        listed_on=listed_on,
        is_new_product_fallback=False,
        selected_window_days=None,
        start_date=None,
        end_date=None,
        valid_days=None,
        valid_net_sales=None,
        daily_avg_sales=None,
        cleaning_result=None,
        candidate_evaluations=candidate_evaluations,
    )


def select_longest_sales_window(
    records: Sequence[DailySalesRecord] | None,
    as_of: _dt.date | None,
    listed_on: _dt.date | None,
) -> SalesWindowSelectionResult:
    """从逐日销量记录中选择最长合格自然窗口并计算精确日均销量（Fraction）。

    规则（Alpha Q3）：
    1. 严格校验 as_of、listed_on 为自然日 date（排除 datetime）且 listed_on <= as_of；
    2. 拒绝非法序列类型与重复日期，不修改输入容器，未来日期（> as_of）与范围外旧日期不干扰选窗也不填补缺口；
    3. 截至 as_of（含首尾）计算 listing_age_days = (as_of - listed_on).days + 1：
       - 若 >= 7 天，按 (90, 60, 30, 14, 7) 顺序检查标准窗口；
       - 若 < 7 天，仅检查 [listed_on, as_of] 实际新品区间；
    4. 按自然日逐日核验记录完整性；缺失日期仅淘汰当前候选，不补零；
    5. 对逐日齐全的窗口调用 clean_daily_sales；清洗后 valid_days >= 1 即合格（不设额外覆盖率门槛）；
    6. 返回首个合格的最长窗口及 Fraction(valid_net_sales, valid_days)，不提前舍入、禁止除零。
    """
    valid_as_of = as_of if _is_calendar_date(as_of) else None
    valid_listed_on = listed_on if _is_calendar_date(listed_on) else None

    if valid_as_of is None:
        return _stopped_result(
            reason=SalesWindowFailureReason.MISSING_AS_OF,
            message=f"缺少或非法的观察日 as_of（当前为 {as_of!r}），禁止猜日期，无法选择销量窗口。",
            as_of=None,
            listed_on=valid_listed_on,
        )

    if valid_listed_on is None:
        return _stopped_result(
            reason=SalesWindowFailureReason.MISSING_LISTED_ON,
            message=f"缺少或非法的上市日 listed_on（当前为 {listed_on!r}），禁止猜日期，无法选择销量窗口。",
            as_of=valid_as_of,
            listed_on=None,
        )

    if valid_listed_on > valid_as_of:
        return _stopped_result(
            reason=SalesWindowFailureReason.LISTED_AFTER_AS_OF,
            message=(
                f"上市日（{valid_listed_on.isoformat()}）晚于观察日（{valid_as_of.isoformat()}），"
                "尚未开始销售，无法计算日均销量。"
            ),
            as_of=valid_as_of,
            listed_on=valid_listed_on,
        )

    if records is None:
        return _stopped_result(
            reason=SalesWindowFailureReason.MISSING_SALES_DATA,
            message="未提供逐日销量数据，禁止补零或使用旧汇总兜底。",
            as_of=valid_as_of,
            listed_on=valid_listed_on,
        )

    if isinstance(records, (str, bytes, bytearray)) or not isinstance(records, Sequence):
        raise DailySalesValidationError(
            "invalid_daily_sales_type",
            f"records 必须为 DailySalesRecord 序列或 None，实际为 {type(records).__name__}。",
            field="daily_sales",
        )

    record_tuple = tuple(records)
    if not record_tuple:
        return _stopped_result(
            reason=SalesWindowFailureReason.MISSING_SALES_DATA,
            message="逐日销量记录为空集合，禁止补零或使用旧汇总兜底。",
            as_of=valid_as_of,
            listed_on=valid_listed_on,
        )

    validate_daily_sales_records(record_tuple)
    by_date = {rec.date: rec for rec in record_tuple}

    listing_age_days = (valid_as_of - valid_listed_on).days + 1
    if listing_age_days < 7:
        candidates: tuple[tuple[int, bool], ...] = ((listing_age_days, True),)
    else:
        candidates = tuple((w, False) for w in CANDIDATE_SALES_WINDOWS)

    evaluations: list[CandidateWindowEvaluation] = []
    for window_days, is_fallback in candidates:
        start_date = valid_as_of - timedelta(days=window_days - 1)
        if start_date < valid_listed_on:
            evaluations.append(
                CandidateWindowEvaluation(
                    window_days=window_days,
                    start_date=start_date,
                    end_date=valid_as_of,
                    is_new_product_fallback=is_fallback,
                    qualified=False,
                    rejection_reason=CandidateWindowRejectionReason.INSUFFICIENT_LISTING_AGE,
                    missing_dates=(),
                    cleaning_result=None,
                    reason_text=(
                        f"{window_days} 天窗口起点（{start_date.isoformat()}）早于上市日"
                        f"（{valid_listed_on.isoformat()}），上市天数不足，淘汰该候选。"
                    ),
                )
            )
            continue

        expected_dates = [start_date + timedelta(days=i) for i in range(window_days)]
        missing_dates = tuple(d for d in expected_dates if d not in by_date)
        if missing_dates:
            sample = "、".join(d.isoformat() for d in missing_dates[:3])
            suffix = "等" if len(missing_dates) > 3 else ""
            evaluations.append(
                CandidateWindowEvaluation(
                    window_days=window_days,
                    start_date=start_date,
                    end_date=valid_as_of,
                    is_new_product_fallback=is_fallback,
                    qualified=False,
                    rejection_reason=CandidateWindowRejectionReason.MISSING_DATES,
                    missing_dates=missing_dates,
                    cleaning_result=None,
                    reason_text=(
                        f"{window_days} 天窗口（{start_date.isoformat()} 至 {valid_as_of.isoformat()}）"
                        f"缺少 {len(missing_dates)} 个自然日记录（{sample}{suffix}），禁止补零，淘汰该候选。"
                    ),
                )
            )
            continue

        window_records = tuple(by_date[d] for d in expected_dates)
        cleaning = clean_daily_sales(window_records)
        if cleaning.status != DailySalesCleaningStatus.OK or cleaning.valid_days <= 0:
            evaluations.append(
                CandidateWindowEvaluation(
                    window_days=window_days,
                    start_date=start_date,
                    end_date=valid_as_of,
                    is_new_product_fallback=is_fallback,
                    qualified=False,
                    rejection_reason=CandidateWindowRejectionReason.NO_VALID_DAYS_AFTER_CLEANING,
                    missing_dates=(),
                    cleaning_result=cleaning,
                    reason_text=(
                        f"{window_days} 天窗口（{start_date.isoformat()} 至 {valid_as_of.isoformat()}）"
                        f"逐日记录齐全，但清洗后剔除 {cleaning.excluded_days} 天、有效天数为 0，淘汰该候选。"
                    ),
                )
            )
            continue

        label = f"新品实际 {window_days} 天区间" if is_fallback else f"{window_days} 天标准窗口"
        evaluations.append(
            CandidateWindowEvaluation(
                window_days=window_days,
                start_date=start_date,
                end_date=valid_as_of,
                is_new_product_fallback=is_fallback,
                qualified=True,
                rejection_reason=None,
                missing_dates=(),
                cleaning_result=cleaning,
                reason_text=(
                    f"选中 {label}（{start_date.isoformat()} 至 {valid_as_of.isoformat()}）："
                    f"有效净销量 {cleaning.valid_net_sales} 件，有效天数 {cleaning.valid_days} 天"
                    f"（清洗剔除 {cleaning.excluded_days} 天）。"
                ),
            )
        )
        return SalesWindowSelectionResult(
            status=SalesWindowSelectionStatus.OK,
            failure_reason=None,
            failure_message=None,
            as_of=valid_as_of,
            listed_on=valid_listed_on,
            is_new_product_fallback=is_fallback,
            selected_window_days=window_days,
            start_date=start_date,
            end_date=valid_as_of,
            valid_days=cleaning.valid_days,
            valid_net_sales=cleaning.valid_net_sales,
            daily_avg_sales=Fraction(cleaning.valid_net_sales, cleaning.valid_days),
            cleaning_result=cleaning,
            candidate_evaluations=tuple(evaluations),
        )

    if any(
        ev.rejection_reason == CandidateWindowRejectionReason.NO_VALID_DAYS_AFTER_CLEANING
        for ev in evaluations
    ):
        return _stopped_result(
            reason=SalesWindowFailureReason.NO_VALID_SALES_DAYS,
            message="全部完整候选窗口在清洗后均无有效销售天数（如全缺货/全取消/全活动），停止计算，禁止除零。",
            as_of=valid_as_of,
            listed_on=valid_listed_on,
            candidate_evaluations=tuple(evaluations),
        )

    return _stopped_result(
        reason=SalesWindowFailureReason.NO_COMPLETE_WINDOW,
        message="所有候选自然窗口均存在缺日或上市时间不足，无完整可用窗口，禁止补零。",
        as_of=valid_as_of,
        listed_on=valid_listed_on,
        candidate_evaluations=tuple(evaluations),
    )
