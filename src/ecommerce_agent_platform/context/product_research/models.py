"""领域模型：字符串 ID 保留大小写/前导零；ASIN 不冒充 sku_key；缺失为 None。"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from .money import Money, to_decimal

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

def validate_date(text: str) -> str:
    if not _DATE_RE.match(text or ""):
        raise ValueError(f"日期须 YYYY-MM-DD: {text!r}")
    date.fromisoformat(text)
    return text

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

def _check_id(name: str, value):
    if value is not None and not isinstance(value, str):
        raise TypeError(f"{name} 必须是字符串（保留前导零），收到 {type(value).__name__}")
    return value

@dataclass
class Candidate:
    asin: str | None
    title: str | None
    brand: str | None = None
    price: Money | None = None
    rating: Decimal | None = None
    review_count: int | None = None
    rank: int | None = None  # 仅排名，绝不推销量
    url: str | None = None
    image_url: str | None = None
    collected_at: str | None = None
    store_id: str | None = None
    sku_key: str | None = None  # 未映射前恒为 None，ASIN 不得冒充
    record_id: str | None = None
    selling_points: list = field(default_factory=list)

    def __post_init__(self):
        for n in ("asin", "store_id", "sku_key", "record_id"):
            _check_id(n, getattr(self, n))
        if self.rating is not None:
            self.rating = to_decimal(self.rating)
        if self.review_count is not None and (isinstance(self.review_count, bool) or not isinstance(self.review_count, int) or self.review_count < 0):
            raise ValueError("review_count 须为非负整数或 null")
        if self.sku_key is not None and self.asin is not None and self.sku_key == self.asin:
            raise ValueError("ASIN 未映射前不得冒充 sku_key")

    @classmethod
    def from_dict(cls, d: dict) -> "Candidate":
        price = None
        if d.get("price_cents") is not None:
            price = Money.from_cents(int(d["price_cents"]), d.get("currency") or "USD")
        elif d.get("price") is not None:
            price = Money.from_string(str(d["price"]), d.get("currency") or "USD")
        return cls(
            asin=d.get("asin"), title=d.get("title"), brand=d.get("brand"),
            price=price,
            rating=to_decimal(d["rating"]) if d.get("rating") is not None else None,
            review_count=d.get("review_count"), rank=d.get("rank"),
            url=d.get("url") or d.get("link"), image_url=d.get("image_url") or d.get("image"),
            collected_at=d.get("collected_at"), store_id=d.get("store_id"),
            sku_key=d.get("sku_key"), record_id=d.get("record_id"),
            selling_points=list(d.get("selling_points") or []),
        )

    def missing_fields(self) -> list[str]:
        out = []
        for n, v in [("ASIN", self.asin), ("标题", self.title), ("品牌", self.brand),
                     ("价格", self.price), ("评分", self.rating), ("评论数", self.review_count),
                     ("链接", self.url), ("采集时间", self.collected_at)]:
            if v is None:
                out.append(n)
        return out

    def to_dict(self) -> dict:
        return {
            "asin": self.asin, "title": self.title, "brand": self.brand,
            "price": str(self.price.amount) if self.price else None,
            "price_cents": self.price.cents if self.price else None,
            "currency": self.price.currency if self.price else None,
            "rating": str(self.rating) if self.rating is not None else None,
            "review_count": self.review_count, "rank": self.rank,
            "url": self.url, "image_url": self.image_url,
            "collected_at": self.collected_at, "store_id": self.store_id,
            "sku_key": self.sku_key, "record_id": self.record_id,
            "selling_points": self.selling_points,
            "sales_volume": None,  # 无真实销量证据，恒 null，不拿排名/评论/Trends 冒充
        }

@dataclass
class TrendPoint:
    date: str  # YYYY-MM-DD
    value: int | None  # 相对热度指数 0-100，非销量
    def __post_init__(self):
        validate_date(self.date)

@dataclass
class TrendSeries:
    keyword: str
    points: list = field(default_factory=list)  # list[TrendPoint]
    direction: str | None = None  # 上行/下行/平稳/待核实
    growth_rate: Decimal | None = None
    yoy_growth: Decimal | None = None
    peak_months: list = field(default_factory=list)
    yoy_evidence: str | None = None
    seasonality_evidence: str | None = None
    evidence: str | None = None
    formula: str | None = None
    confidence: str | None = None
    collected_at: str | None = None
    geo: str | None = None
    geo_label: str | None = None
    timeframe: str | None = None
    point_count: int | None = None
    source: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "TrendSeries":
        pts = [TrendPoint(date=p["date"], value=p.get("value")) for p in d.get("data") or d.get("points") or []]
        def dec(k):
            return to_decimal(d[k]) if d.get(k) is not None else None
        return cls(keyword=d.get("keyword", ""), points=pts, direction=d.get("direction"),
                   growth_rate=dec("growth_rate") if d.get("growth_rate") is not None else dec("growth"),
                   yoy_growth=dec("yoy_growth"), peak_months=list(d.get("peak_months") or []),
                   yoy_evidence=d.get("yoy_evidence"), seasonality_evidence=d.get("seasonality_evidence"),
                   evidence=d.get("evidence"), formula=d.get("formula"),
                   confidence=d.get("confidence"), collected_at=d.get("collected_at") or d.get("data_timestamp"),
                   geo=d.get("geo"), geo_label=d.get("geo_label"),
                   timeframe=d.get("timeframe"),
                   point_count=d.get("point_count") if d.get("point_count") is not None else len(pts),
                   source=d.get("source"))

    def to_dict(self) -> dict:
        return {
            "keyword": self.keyword,
            "data": [{"date": p.date, "value": p.value} for p in self.points],
            "direction": self.direction,
            "growth": str(self.growth_rate) if self.growth_rate is not None else None,
            "yoy_growth": str(self.yoy_growth) if self.yoy_growth is not None else None,
            "peak_months": self.peak_months,
            "yoy_evidence": self.yoy_evidence, "seasonality_evidence": self.seasonality_evidence,
            "evidence": self.evidence, "formula": self.formula, "confidence": self.confidence,
            "data_timestamp": self.collected_at,
            "geo": self.geo,
            "geo_label": self.geo_label,
            "timeframe": self.timeframe,
            "point_count": self.point_count if self.point_count is not None else len(self.points),
            "source": self.source,
            "note": "相对热度指数，非实际销量",
        }

@dataclass
class SourceStatus:
    source: str  # amazon / google_trends
    mode: str  # 实时 / 缓存 / 模拟 / 失败
    collected_at: str
    failure_reason: str | None = None
    simulated: bool = False
    status: str = "ok"  # ok/pending_verification/stop/error
    error_code: str | None = None
    http_status: int | None = None
    retry_after_seconds: int | None = None
    cached: bool = False
    elapsed_ms: int | None = None
    dependency_missing: str | None = None

    def label(self) -> str:
        base = f"{self.source}：{self.mode}（采集时间 {self.collected_at}）"
        if self.failure_reason:
            base += f"；失败原因：{self.failure_reason}"
        return base
