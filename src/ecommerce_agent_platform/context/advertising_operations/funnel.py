"""广告漏斗只读适配器与聚合计算。

读取边界允许十进制字符串，领域计算层只接受 Decimal/int；结果仅描述广告归因，
不代表因果增量。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

CURRENCIES = frozenset({"USD", "CNY"})
WINDOWS = frozenset({7, 14})
STATUSES = frozenset({"ok", "pending_verification", "stop", "error"})
DEFAULT_LOW_SAMPLE_CUTOFF = 30


def _decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"{field_name} 必须是 Decimal/整数/十进制字符串，禁止 float/bool")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} 不是有效十进制金额: {value!r}") from exc
    raise TypeError(f"{field_name} 类型不支持: {type(value).__name__}")


def _int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} 不允许 bool")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        result = int(value.strip())
    else:
        raise TypeError(f"{field_name} 必须是整数或整数字符串")
    if result < 0:
        raise ValueError(f"{field_name} 不得为负数")
    return result


def _ratio(numerator: Decimal | int, denominator: Decimal | int) -> Decimal | None:
    return None if denominator == 0 else Decimal(numerator) / Decimal(denominator)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate_timestamp(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"{field_name} 必须是带时区的 ISO 时间字符串")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} 不是有效 ISO 时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} 必须包含时区")
    return text


def _validate_date(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} 必须是 ISO 日期字符串")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} 不是有效 ISO 日期") from exc
    return value


@dataclass(frozen=True)
class FunnelRecord:
    ad_id: str
    currency: str | None
    attribution_window_days: int | None
    spend: Decimal | None
    impressions: int | None
    clicks: int | None
    conversions: int | None
    revenue: Decimal | None
    window_matured: bool = True
    source: str = "unknown"
    is_mock: bool = False
    collected_at: str | None = None
    missing_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FunnelGroup:
    currency: str
    attribution_window_days: int
    spend: Decimal | None
    impressions: int | None
    clicks: int | None
    conversions: int | None
    revenue: Decimal | None
    ctr: Decimal | None
    cpc: Decimal | None
    cvr: Decimal | None
    acos: Decimal | None
    row_average_acos: Decimal | None
    roas: Decimal | None
    window_matured: bool
    status: str
    warnings: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    is_mock: bool = False
    collected_at: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"currency": self.currency, "attribution_window_days": self.attribution_window_days,
                "spend": str(self.spend) if self.spend is not None else None,
                "impressions": self.impressions, "clicks": self.clicks,
                "conversions": self.conversions,
                "revenue": str(self.revenue) if self.revenue is not None else None, "ctr": self.ctr,
                "cpc": self.cpc, "cvr": self.cvr, "acos": self.acos,
                "row_average_acos": self.row_average_acos, "roas": self.roas,
                "window_matured": self.window_matured, "status": self.status,
                "warnings": list(self.warnings), "sources": list(self.sources), "is_mock": self.is_mock,
                "collected_at": list(self.collected_at), "note": "广告归因结果，不代表因果增量"}


@dataclass(frozen=True)
class FunnelReport:
    groups: tuple[FunnelGroup, ...]
    rejected_records: tuple[dict[str, Any], ...] = ()
    source: str = "unknown"
    is_mock: bool = False
    collected_at: str | None = None
    low_sample_cutoff: int = DEFAULT_LOW_SAMPLE_CUTOFF
    note: str = "广告归因结果，不代表因果增量"

    def to_dict(self) -> dict[str, Any]:
        return {"groups": [g.to_dict() for g in self.groups], "rejected_records": list(self.rejected_records),
                "source": self.source, "is_mock": self.is_mock, "collected_at": self.collected_at,
                "low_sample_cutoff": self.low_sample_cutoff, "note": self.note}


def read_funnel_records(rows: Iterable[Mapping[str, Any]], *, source: str = "unknown",
                        is_mock: bool = False, collected_at: str | None = None) -> list[FunnelRecord]:
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source 必须是非空字符串")
    if not isinstance(is_mock, bool):
        raise TypeError("is_mock 必须是 bool")
    if collected_at is not None:
        collected_at = _validate_timestamp(collected_at, "collected_at")
    result: list[FunnelRecord] = []
    for index, row in enumerate(rows):
        ad_id = row.get("ad_id", row.get("id"))
        if not isinstance(ad_id, str):
            raise TypeError(f"第 {index} 行 ad_id 必须是字符串（保留前导零）")
        currency = row.get("currency")
        if currency is not None and (not isinstance(currency, str) or not currency.strip()):
            raise TypeError("currency 必须是非空字符串")
        window_raw = row.get("attribution_window_days", row.get("window_days"))
        window = None if window_raw is None else _int(window_raw, "attribution_window_days")
        missing = [str(x) for x in (row.get("missing_reasons") or [])]
        if currency is None: missing.append("currency缺失")
        if window is None: missing.append("attribution_window_days缺失")
        values: dict[str, Any] = {}
        for name in ("spend", "impressions", "clicks", "conversions", "revenue"):
            raw = row.get("conversions")
            if name == "conversions" and raw is None:
                raw = row.get("orders")
            if name != "conversions":
                raw = row.get(name)
            if raw is None:
                values[name] = None
                missing.append(f"{name}缺失")
            elif name in ("spend", "revenue"):
                values[name] = _decimal(raw, name)
            else:
                values[name] = _int(raw, name)
        row_source = row.get("source", source)
        if not isinstance(row_source, str) or not row_source.strip():
            raise ValueError("source 必须是非空字符串")
        row_collected = row.get("collected_at", collected_at)
        if row_collected is not None: row_collected = _validate_timestamp(row_collected, "collected_at")
        if "event_date" in row and row["event_date"] is not None: _validate_date(row["event_date"], "event_date")
        row_mock = row.get("is_mock", is_mock)
        if not isinstance(row_mock, bool): raise TypeError("is_mock 必须是 bool")
        matured = row.get("window_matured", row.get("is_window_matured", True))
        if not isinstance(matured, bool): raise TypeError("window_matured 必须是 bool")
        result.append(FunnelRecord(ad_id, currency, window, values["spend"], values["impressions"], values["clicks"],
                                   values["conversions"], values["revenue"], matured, row_source.strip(), row_mock,
                                   row_collected, tuple(missing)))
    return result


def _validate_calculation_record(rec: FunnelRecord) -> None:
    for name in ("spend", "revenue"):
        value = getattr(rec, name)
        if value is not None:
            if isinstance(value, bool) or not (isinstance(value, Decimal) or isinstance(value, int)):
                raise TypeError(f"{name} 计算层只接受 Decimal/int")
            decimal_value = value if isinstance(value, Decimal) else Decimal(value)
            if not decimal_value.is_finite() or decimal_value < 0:
                raise ValueError(f"{name} 必须是非负有限数")
    for name in ("impressions", "clicks", "conversions"):
        value = getattr(rec, name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise TypeError(f"{name} 计算层只接受整数")
        if value is not None and value < 0:
            raise ValueError(f"{name} 不得为负数")


def _calculation_record(item: FunnelRecord | Mapping[str, Any]) -> FunnelRecord:
    """将已规范化的 Mapping 变成记录；这里绝不解析字符串数字。"""
    if isinstance(item, FunnelRecord):
        return item
    if not isinstance(item, Mapping):
        raise TypeError("计算层记录必须是 FunnelRecord 或数值 Mapping")
    ad_id = item.get("ad_id", item.get("id"))
    if not isinstance(ad_id, str):
        raise TypeError("ad_id 必须是字符串（保留前导零）")
    missing = [str(x) for x in (item.get("missing_reasons") or [])]
    currency = item.get("currency")
    window = item.get("attribution_window_days", item.get("window_days"))
    if currency is None:
        missing.append("currency缺失")
    elif not isinstance(currency, str) or not currency.strip():
        raise TypeError("currency 必须是非空字符串")
    if window is None:
        missing.append("attribution_window_days缺失")
    elif isinstance(window, bool) or not isinstance(window, int):
        raise TypeError("attribution_window_days 计算层只接受整数")
    values: dict[str, Any] = {}
    for name in ("spend", "impressions", "clicks", "conversions", "revenue"):
        raw = item.get(name)
        if name == "conversions" and raw is None:
            raw = item.get("orders")
        if raw is None:
            missing.append(f"{name}缺失")
        values[name] = raw
    source = item.get("source", "unknown")
    if not isinstance(source, str) or not source.strip():
        raise TypeError("source 必须是非空字符串")
    is_mock = item.get("is_mock", False)
    if not isinstance(is_mock, bool):
        raise TypeError("is_mock 必须是 bool")
    matured = item.get("window_matured", item.get("is_window_matured", True))
    if not isinstance(matured, bool):
        raise TypeError("window_matured 必须是 bool")
    return FunnelRecord(ad_id, currency, window, values["spend"], values["impressions"], values["clicks"],
                        values["conversions"], values["revenue"], matured, source.strip(), is_mock,
                        item.get("collected_at"), tuple(dict.fromkeys(missing)))


def calculate_funnel(records: Iterable[FunnelRecord | Mapping[str, Any]], *, low_sample_cutoff: int = DEFAULT_LOW_SAMPLE_CUTOFF,
                     source: str | None = None, is_mock: bool | None = None, collected_at: str | None = None) -> FunnelReport:
    if isinstance(low_sample_cutoff, bool) or not isinstance(low_sample_cutoff, int) or low_sample_cutoff < 0:
        raise ValueError("low_sample_cutoff 必须是非负整数")
    normalized: list[FunnelRecord] = []
    for item in records:
        normalized.append(_calculation_record(item) if isinstance(item, (FunnelRecord, Mapping)) else
                          _calculation_record(item))
    derived_sources = {r.source for r in normalized}
    derived_source = next(iter(derived_sources)) if len(derived_sources) == 1 else ("mixed" if derived_sources else "unknown")
    derived_mock = any(r.is_mock for r in normalized)
    if source is not None and source != derived_source:
        raise ValueError("显式 source 与记录来源不一致")
    if is_mock is not None and is_mock != derived_mock:
        raise ValueError("显式 is_mock 与记录来源标记不一致")
    buckets: dict[tuple[str, int], list[FunnelRecord]] = defaultdict(list)
    rejected: list[dict[str, Any]] = []
    for rec in normalized:
        _validate_calculation_record(rec)
        reasons = list(rec.missing_reasons)
        for name in ("spend", "impressions", "clicks", "conversions", "revenue"):
            if getattr(rec, name) is None:
                reasons.append(f"{name}缺失")
        if rec.currency not in CURRENCIES and rec.currency is not None: reasons.append("币种仅支持 USD/CNY")
        if rec.attribution_window_days not in WINDOWS and rec.attribution_window_days is not None: reasons.append("归因窗口仅支持 7/14 天")
        if reasons or rec.currency is None or rec.attribution_window_days is None:
            rejected.append({"ad_id": rec.ad_id, "currency": rec.currency, "attribution_window_days": rec.attribution_window_days,
                             "status": "stop", "missing_reasons": tuple(dict.fromkeys(reasons)),
                             "source": rec.source, "is_mock": rec.is_mock})
            continue
        buckets[(rec.currency, rec.attribution_window_days)].append(rec)
    groups: list[FunnelGroup] = []
    # 缺失字段的记录已进入 rejected_records；若同组仍有有效记录，必须阻断整组，
    # 不得用有效子集形成部分汇总。仅含被拒记录的组不创建空分组，保留 rejected_records。
    blocked_reasons: dict[tuple[str, int], set[str]] = defaultdict(set)
    for rejected_record in rejected:
        key = (rejected_record["currency"], rejected_record["attribution_window_days"])
        if key[0] in CURRENCIES and key[1] in WINDOWS:
            blocked_reasons[key].update(rejected_record["missing_reasons"])
    blocked_groups = set(blocked_reasons).intersection(buckets)
    for (currency, window), items in sorted(buckets.items()):
        mature = all(r.window_matured for r in items)
        warnings: list[str] = []
        blocked = (currency, window) in blocked_groups
        if blocked:
            warnings.append("组内必要字段缺失，阻断该组汇总：" + "、".join(sorted(blocked_reasons[(currency, window)])))
            spend = revenue = impressions = clicks = conversions = None
            ctr = cpc = cvr = acos = row_average_acos = roas = None
        else:
            spend = sum((r.spend for r in items), Decimal(0)); revenue = sum((r.revenue for r in items), Decimal(0))
            impressions = sum(r.impressions for r in items); clicks = sum(r.clicks for r in items); conversions = sum(r.conversions for r in items)
            if not mature: warnings.append("归因窗口未成熟，结果仅供阶段性观察")
            if clicks < low_sample_cutoff: warnings.append(f"低样本提示（点击数）：点击数 {clicks} < 可配置阈值 {low_sample_cutoff}")
            if impressions == 0: warnings.append("CTR 分母为 0，CTR 返回 None")
            if clicks == 0: warnings.append("CPC/CVR 分母为 0，CPC 与 CVR 返回 None")
            if revenue == 0: warnings.append("ACOS 分母为 0，ACOS 返回 None")
            if spend == 0: warnings.append("ROAS 分母为 0，ROAS 返回 None")
            ctr, cpc, cvr = _ratio(clicks, impressions), _ratio(spend, clicks), _ratio(conversions, clicks)
            acos, roas = _ratio(spend, revenue), _ratio(revenue, spend)
            row_acos = [_ratio(r.spend, r.revenue) for r in items if r.revenue != 0]
            row_acos = [value for value in row_acos if value is not None]
            row_average_acos = (sum(row_acos, Decimal(0)) / len(row_acos)) if row_acos else None
        status = "stop" if blocked else ("ok" if mature else "pending_verification")
        groups.append(FunnelGroup(currency, window, spend, impressions, clicks, conversions, revenue,
                                  ctr, cpc, cvr, acos, row_average_acos, roas, mature, status, tuple(warnings),
                                  tuple(sorted({r.source for r in items})), any(r.is_mock for r in items),
                                  tuple(sorted({r.collected_at for r in items if r.collected_at}))))
    return FunnelReport(tuple(groups), tuple(rejected), derived_source, derived_mock, collected_at or _now_iso(), low_sample_cutoff)


read_ad_funnel_data = read_funnel_records
aggregate_funnel = calculate_funnel
