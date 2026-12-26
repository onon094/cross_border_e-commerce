"""综合评分：市场需求30 / 趋势15 / 竞争25 / 利润20 / 供应链10。
A≥80、B 65–<80、C 50–<65、D<50。任一维证据不足 → 总分 null、待核实，不补零硬打分。
推荐映射（假设，报告注明）：A=推荐，B/C=谨慎，D=放弃，证据不足=待核实。
"""
from __future__ import annotations
from dataclasses import dataclass, field
from decimal import Decimal
from .money import to_decimal

WEIGHTS = {"市场需求": Decimal(30), "趋势": Decimal(15), "竞争": Decimal(25),
           "利润": Decimal(20), "供应链": Decimal(10)}
assert sum(WEIGHTS.values()) == Decimal(100)

@dataclass
class ScoreResult:
    status: str  # ok / pending_verification
    total: Decimal | None
    grade: str | None  # A/B/C/D/待核实
    recommendation: str  # 推荐/谨慎/放弃/待核实
    dimension_scores: dict = field(default_factory=dict)
    missing: list = field(default_factory=list)
    note: str = "评分是筛选起点，不是销量或盈利保证"

def grade_of(total: Decimal) -> str:
    if total >= Decimal(80): return "A"
    if total >= Decimal(65): return "B"
    if total >= Decimal(50): return "C"
    return "D"

def score_dimensions(scores: dict | None) -> ScoreResult:
    scores = scores or {}
    missing, clean = [], {}
    for dim in WEIGHTS:
        v = scores.get(dim)
        if v is None:
            missing.append(f"{dim}证据不足")
            clean[dim] = None
            continue
        dv = to_decimal(v)
        if dv < 0 or dv > 100:
            raise ValueError(f"{dim}评分须在 0–100，收到 {dv}")
        clean[dim] = dv
    if missing:
        return ScoreResult("pending_verification", None, "待核实", "待核实", clean, missing)
    total = sum(clean[d] * WEIGHTS[d] for d in WEIGHTS) / Decimal(100)
    grade = grade_of(total)
    rec = {"A": "推荐", "B": "谨慎", "C": "谨慎", "D": "放弃"}[grade]
    return ScoreResult("ok", total, grade, rec, clean, [])
