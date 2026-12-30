"""选品五维评分自动计算引擎（教学评分规则 · 版本化可追溯）。

严格原则：
1. 复用原仓库 `scoring.py` 的 WEIGHTS（市场需求 30 / 趋势 15 / 竞争 25 / 利润 20 / 供应链 10）、
   `grade_of` 与 `score_dimensions()`，不改变原仓库等级与推荐映射规则。
2. 原始需求规格说明书第 8.1.12 节 FR-012 未规定原始指标→0–100 分数的换算阈值，
   本模块提供独立版本管理的 **教学评分假设规则（teaching-score-v1.0）**，
   绝不冒充行业公认标准，也不为凑总分倒推分项分数。
3. 缺数据时严格返回 `None` / `待核实`，严禁补 60 分、补 0 分、套用演示样例或无说明重分配权重。
4. 禁止空泛描述（如「已核验维度输入」）或单纯布尔值 `has_market=True` 冒充证据；
   人工传入分数必须附带非空、可追溯的证据引用，否则拒绝评分。
"""

from __future__ import annotations

import math
import statistics
import sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "src"
if BACKEND_SRC.is_dir() and str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from ecommerce_agent_platform.context.product_research.scoring import WEIGHTS, score_dimensions

SCORING_RULE_VERSION = "teaching-score-v1.0"
SCORING_RULE_NOTE = "教学评分规则（假设阈值，非行业公认标准；仅作选品筛选起点，不代表销量或盈利保证）"

_GENERIC_EVIDENCE_TOKENS = frozenset({
    "", "ok", "true", "verified", "manual", "已核验", "已核验维度输入", "人工", "人工输入", "测试", "pass", "none", "nan", "待核实",
})
_VALID_REF_PREFIXES = ("ASIN:", "TREND:", "CSV:", "PROFIT:", "SUPPLIER:", "MARKET:", "DETAIL:")


def _q2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _parse_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    text = str(val).replace(",", "").replace("$", "").replace("¥", "").replace("%", "").strip()
    if not text or text.lower() in {"none", "nan", "待核实"}:
        return None
    try:
        f = float(text)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _is_valid_evidence_text(ev_text: str | None) -> bool:
    s = (ev_text or "").strip()
    if not s or s.lower() in _GENERIC_EVIDENCE_TOKENS:
        return False
    if len(s) < 6:
        return False
    return any(tok in s for tok in _VALID_REF_PREFIXES) or ("=" in s and len(s) >= 10)


def _dim_record(
    dim: str,
    *,
    score: float | None,
    raw_metrics: dict[str, Any],
    formula: str,
    steps: list[str],
    source: str,
    collected_at: str,
    confidence: str,
    evidence_refs: list[str],
    missing_reason: str | None = None,
) -> dict[str, Any]:
    w = int(WEIGHTS[dim])
    if score is not None:
        s_dec = _q2(Decimal(str(round(_clamp(score, 0.0, 100.0), 4))))
        contrib = _q2(s_dec * Decimal(w) / Decimal(100))
        return {
            "dimension": dim,
            "weight": w,
            "score": float(s_dec),
            "weighted_contribution": float(contrib),
            "raw_metrics": raw_metrics,
            "formula": formula,
            "steps": steps,
            "source": source,
            "collected_at": collected_at or "待核实",
            "rule_version": SCORING_RULE_VERSION,
            "confidence": confidence,
            "evidence_refs": evidence_refs,
            "status": "ok",
            "missing_reason": None,
        }
    return {
        "dimension": dim,
        "weight": w,
        "score": None,
        "weighted_contribution": None,
        "raw_metrics": raw_metrics,
        "formula": formula,
        "steps": steps,
        "source": source,
        "collected_at": collected_at or "待核实",
        "rule_version": SCORING_RULE_VERSION,
        "confidence": "Low",
        "evidence_refs": evidence_refs,
        "status": "pending_verification",
        "missing_reason": missing_reason or f"{dim}缺少可核验原始指标",
    }


def _extract_comp_metrics(competitors: list[dict[str, Any]]) -> dict[str, Any]:
    ratings = [r for c in competitors if (r := _parse_float(c.get("评分"))) is not None and 0 < r <= 5]
    reviews = [int(round(rv)) for c in competitors if (rv := _parse_float(c.get("评论数"))) is not None and rv >= 0]
    brands = [str(c.get("品牌")).strip() for c in competitors if c.get("品牌") not in (None, "", "待核实")]
    asins = [f"ASIN:{str(c['ASIN']).strip()}" for c in competitors if c.get("ASIN") not in (None, "", "待核实")]
    top_brand_share: float | None = None
    if brands:
        from collections import Counter
        top_brand_share = Counter(brands).most_common(1)[0][1] / len(brands)
    return {
        "ratings": ratings,
        "reviews": reviews,
        "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "median_reviews": round(statistics.median(reviews), 1) if reviews else None,
        "brand_count": len(set(brands)) if brands else None,
        "top_brand_share_ratio": round(top_brand_share, 4) if top_brand_share is not None else None,
        "asin_refs": asins[:10],
    }


def compute_auto_five_dim_score(
    *,
    market_stats: dict[str, Any] | None,
    trend_y: list[Any] | None,
    trend_direction: str | None,
    trend_growth: Any,
    trend_source: str | None = None,
    trend_timeframe: str | None = None,
    competitors: list[dict[str, Any]] | None,
    profit_result: dict[str, Any] | None,
    suppliers: list[dict[str, Any]] | None,
    fx_rate: Decimal = Decimal("6.69"),
    source_tag: str = "在线采集/计算",
    collected_at: str = "",
) -> dict[str, Any]:
    """完全基于原始业务指标自动计算五维评分，返回完整可追溯记录与原仓库 ScoreResult。"""
    from workbench_core import resolve_supplier_moq_pricing

    ms = market_stats or {}
    comps = list(competitors or [])
    cm = _extract_comp_metrics(comps)
    pr = profit_result or {}
    sups = list(suppliers or [])
    ts = collected_at or "待核实"
    details: list[dict[str, Any]] = []

    # ── 1. 市场需求（30%） ──
    sample_size = _parse_float(ms.get("sample_size"))
    pmin = _parse_float(ms.get("price_min"))
    pmax = _parse_float(ms.get("price_max"))
    pmed = _parse_float(ms.get("price_median"))
    mkt_raw = {
        "sample_size": int(sample_size) if sample_size is not None else None,
        "price_min": pmin,
        "price_max": pmax,
        "price_median": pmed,
        "avg_rating": _parse_float(ms.get("avg_rating")) or cm["avg_rating"],
        "median_reviews": cm["median_reviews"],
    }
    mkt_refs = list(cm["asin_refs"])
    if sample_size is not None and sample_size >= 1 and pmin is not None and pmax is not None and pmed is not None and pmed > 0 and mkt_refs:
        # 教学公式（总分 100）：样本覆盖 40 + 需求热度信号(评分/评论) 35 + 价格带健康度 25
        s_cov = min(sample_size / 20.0, 1.0) * 40.0
        avg_r = mkt_raw["avg_rating"]
        med_rev = cm["median_reviews"]
        steps = [f"样本覆盖分 = min({int(sample_size)}/20, 1)×40 = {s_cov:.2f}"]
        dem_sig = 0.0
        sub_missing = False
        if avg_r is not None:
            r_pts = _clamp((avg_r - 3.0) / 2.0, 0.0, 1.0) * 20.0
            dem_sig += r_pts
            steps.append(f"评分认可分 = clamp(({avg_r:.2f}-3)/2,0,1)×20 = {r_pts:.2f}")
        else:
            sub_missing = True
            steps.append("评分缺失（不补零，需求热度仅按可得子项折算并下调置信度）")
        if med_rev is not None:
            rv_pts = min(med_rev / 500.0, 1.0) * 15.0
            dem_sig += rv_pts
            steps.append(f"评论热度分 = min({med_rev:.1f}/500, 1)×15 = {rv_pts:.2f}")
        else:
            sub_missing = True
            steps.append("评论数缺失（不补分，仅提示）")
        spread = (pmax - pmin) / pmed
        s_price = 25.0 if 0.4 <= spread <= 2.0 else _clamp(25.0 - abs(spread - 1.2) * 8.0, 5.0, 25.0)
        steps.append(f"价格带离散度 spread=({pmax:.2f}-{pmin:.2f})/{pmed:.2f}={spread:.2f} → 价格健康分 = {s_price:.2f}")
        mkt_score = s_cov + dem_sig + s_price
        if avg_r is None and med_rev is None:
            details.append(_dim_record(
                "市场需求", score=None, raw_metrics=mkt_raw,
                formula="样本覆盖(40) + 评分认可(20) + 评论热度(15) + 价格健康(25)",
                steps=steps, source=source_tag, collected_at=ts, confidence="Low", evidence_refs=mkt_refs,
                missing_reason="市场需求缺少评分与评论热度有效指标，无法核验需求强弱",
            ))
        else:
            details.append(_dim_record(
                "市场需求", score=mkt_score, raw_metrics=mkt_raw,
                formula="样本覆盖(40) + 评分认可(20) + 评论热度(15) + 价格健康(25)",
                steps=steps, source=source_tag, collected_at=ts,
                confidence="Low" if sub_missing else "Medium",
                evidence_refs=[f"MARKET:sample_{int(sample_size)}"] + mkt_refs[:5],
            ))
    else:
        details.append(_dim_record(
            "市场需求", score=None, raw_metrics=mkt_raw,
            formula="样本覆盖(40) + 评分认可(20) + 评论热度(15) + 价格健康(25)",
            steps=["前置校验未通过：缺少市场样本量、价格分布或 ASIN 证据引用"],
            source=source_tag, collected_at=ts, confidence="Low", evidence_refs=mkt_refs,
            missing_reason="缺少有效的市场样本量、价格分布（min/max/median）或 ASIN 引用",
        ))

    # ── 2. 趋势表现（15%） ──
    ty_nums = [float(x) for x in (trend_y or []) if _parse_float(x) is not None]
    g_ratio = _parse_float(trend_growth)
    # 兼容 "+13.73%" / "-19.78%" 百分比字符串与小数比值（如 0.1373 / -0.2481）
    if trend_growth is not None and "%" in str(trend_growth) and g_ratio is not None:
        g_pct = g_ratio
    elif g_ratio is not None and abs(g_ratio) <= 3.0:
        g_pct = g_ratio * 100.0
    else:
        g_pct = g_ratio
    tr_raw = {
        "point_count": len(ty_nums),
        "direction": trend_direction,
        "growth_pct": round(g_pct, 2) if g_pct is not None else None,
        "timeframe": trend_timeframe,
        "mean_index": round(statistics.mean(ty_nums), 2) if ty_nums else None,
        "cv": round(statistics.pstdev(ty_nums) / statistics.mean(ty_nums), 3) if len(ty_nums) >= 2 and statistics.mean(ty_nums) > 0 else None,
    }
    tr_src = trend_source or source_tag
    tr_ref_prefix = "CSV:" if (trend_source and "csv" in trend_source.lower()) else "TREND:"
    tr_refs = [f"{tr_ref_prefix}{trend_timeframe or f'{len(ty_nums)}pts'}"] if ty_nums else []
    if len(ty_nums) >= 6 and trend_direction and g_pct is not None and tr_raw["mean_index"] and tr_raw["mean_index"] > 0:
        # 教学公式（总分 100）：增长幅度(55) + 序列稳定性(25) + 方向信号(20)
        g_pts = 27.5 + _clamp(g_pct, -50.0, 50.0) * 0.55
        cv = tr_raw["cv"] or 0.0
        st_pts = max(0.0, 25.0 * (1.0 - min(cv, 1.0)))
        dir_pts = 20.0 if trend_direction in {"上行", "上升"} else (12.0 if trend_direction == "平稳" else 2.0)
        steps = [
            f"增长分 = 27.5 + clamp({g_pct:.2f}%, -50, 50)×0.55 = {g_pts:.2f}",
            f"稳定性分 = max(0, 25×(1-min(CV={cv:.3f}, 1))) = {st_pts:.2f}",
            f"方向分（{trend_direction}）= {dir_pts:.2f}",
        ]
        details.append(_dim_record(
            "趋势", score=g_pts + st_pts + dir_pts, raw_metrics=tr_raw,
            formula="增长幅度(55) + 序列稳定性(25) + 趋势方向(20)",
            steps=steps, source=tr_src, collected_at=ts, confidence="Medium", evidence_refs=tr_refs,
        ))
    else:
        details.append(_dim_record(
            "趋势", score=None, raw_metrics=tr_raw,
            formula="增长幅度(55) + 序列稳定性(25) + 趋势方向(20)",
            steps=["前置校验未通过：有效趋势序列不足 6 点，或缺少方向/增长率"],
            source=tr_src, collected_at=ts, confidence="Low", evidence_refs=tr_refs,
            missing_reason="趋势数据不足（须至少 6 个序列点、趋势方向与增长率）",
        ))

    # ── 3. 市场竞争（25%） ──
    share_r = cm["top_brand_share_ratio"]
    if share_r is None:
        raw_share_pct = _parse_float(ms.get("top_brand_share"))
        if raw_share_pct is not None:
            share_r = raw_share_pct / 100.0 if raw_share_pct > 1.0 else raw_share_pct
    comp_raw = {
        "competitor_count": len(comps),
        "brand_count": cm["brand_count"],
        "top_brand_share_ratio": round(share_r, 4) if share_r is not None else None,
        "median_reviews": cm["median_reviews"],
        "avg_rating": cm["avg_rating"],
    }
    if comps and cm["asin_refs"] and (share_r is not None or cm["median_reviews"] is not None):
        steps = []
        sub_miss = False
        total_c = 0.0
        max_avail = 0.0
        if share_r is not None:
            b_pts = max(0.0, (1.0 - _clamp(share_r, 0.0, 1.0)) * 35.0)
            total_c += b_pts
            max_avail += 35.0
            steps.append(f"品牌分散分 = (1-{share_r:.2%})×35 = {b_pts:.2f}")
        else:
            sub_miss = True
            steps.append("品牌集中度缺失（不按 0% 兜底）")
        if cm["median_reviews"] is not None:
            mr = cm["median_reviews"]
            rb_pts = 40.0 if mr <= 50 else (30.0 if mr <= 200 else (22.0 if mr <= 500 else (14.0 if mr <= 1500 else 6.0)))
            total_c += rb_pts
            max_avail += 40.0
            steps.append(f"评论壁垒分（中位评论 {mr:.0f}）= {rb_pts:.2f}")
        else:
            sub_miss = True
            steps.append("评论数分布缺失（不补分）")
        if cm["avg_rating"] is not None:
            ar = cm["avg_rating"]
            rw_pts = 25.0 if ar < 4.2 else (18.0 if ar < 4.5 else (12.0 if ar < 4.7 else 6.0))
            total_c += rw_pts
            max_avail += 25.0
            steps.append(f"评分突破空间（均分 {ar:.2f}）= {rw_pts:.2f}")
        else:
            sub_miss = True
            steps.append("竞品均分缺失（不补分）")
        if max_avail >= 60.0:
            # 仅当核心证据占比 ≥60% 时按实得权重归一化并显式提示缺项降置信度；否则拒绝打分
            norm_score = (total_c / max_avail) * 100.0 if sub_miss else total_c
            if sub_miss:
                steps.append(f"缺部分子项，按可得权重 {max_avail:.0f} 分归一化：{total_c:.2f}/{max_avail:.0f}×100 = {norm_score:.2f}（置信度降为 Low）")
            details.append(_dim_record(
                "竞争", score=norm_score, raw_metrics=comp_raw,
                formula="品牌分散度(35) + 评论壁垒(40) + 评分突破空间(25)",
                steps=steps, source=source_tag, collected_at=ts,
                confidence="Low" if sub_miss else "Medium", evidence_refs=cm["asin_refs"][:5],
            ))
        else:
            details.append(_dim_record(
                "竞争", score=None, raw_metrics=comp_raw,
                formula="品牌分散度(35) + 评论壁垒(40) + 评分突破空间(25)",
                steps=steps + ["可得核心子项权重不足 60%，拒绝估算竞争分"],
                source=source_tag, collected_at=ts, confidence="Low", evidence_refs=cm["asin_refs"][:5],
                missing_reason="竞品缺少足够的品牌/评论/评分分布指标",
            ))
    else:
        details.append(_dim_record(
            "竞争", score=None, raw_metrics=comp_raw,
            formula="品牌分散度(35) + 评论壁垒(40) + 评分突破空间(25)",
            steps=["前置校验未通过：缺少竞品 ASIN 样本或集中度/评论分布指标"],
            source=source_tag, collected_at=ts, confidence="Low", evidence_refs=cm["asin_refs"][:5],
            missing_reason="缺少有效的竞品数量、品牌集中度或评论数分布",
        ))

    # ── 4. 利润空间（20%） ──
    p_raw = {
        "sale_price": pr.get("sale_price"),
        "purchase_cost": pr.get("purchase_cost"),
        "fees": pr.get("fees"),
        "net_profit": pr.get("net"),
        "margin_pct": pr.get("margin"),
        "target_margin_pct": pr.get("target_margin_pct"),
        "max_purchase_price": pr.get("max_purchase_price"),
        "param_version": pr.get("param_version"),
    }
    p_ver = pr.get("param_version") or "unknown"
    p_refs = [f"PROFIT:{p_ver}"] if pr.get("status") == "ok" else []
    if (
        pr.get("status") == "ok"
        and pr.get("margin") is not None
        and pr.get("target_margin_pct") is not None
        and pr.get("net") is not None
        and pr.get("sale_price") not in (None, 0)
    ):
        m_pct = float(pr["margin"])
        t_pct = float(pr["target_margin_pct"])
        net_v = float(pr["net"])
        sale_v = float(pr["sale_price"])
        # 教学公式（总分 100）：相对目标利润率表现(70) + 单件净利缓冲(30)
        m_pts = _clamp(50.0 + (m_pct - t_pct) * 2.0, 0.0, 70.0)
        buf_pts = 0.0 if net_v <= 0 else min(net_v / max(sale_v * 0.35, 1.0), 1.0) * 30.0
        steps = [
            f"目标偏离分 = clamp(50 + ({m_pct:.2f}-{t_pct:.2f})×2, 0, 70) = {m_pts:.2f}",
            f"单件净利缓冲分 = min(max({net_v:.2f},0)/({sale_v:.2f}×0.35), 1)×30 = {buf_pts:.2f}",
        ]
        details.append(_dim_record(
            "利润", score=m_pts + buf_pts, raw_metrics=p_raw,
            formula="目标利润率偏离(70) + 单件净利缓冲(30)",
            steps=steps, source="calculate_profit（确定性规则）", collected_at=ts,
            confidence="Medium", evidence_refs=p_refs,
        ))
    else:
        details.append(_dim_record(
            "利润", score=None, raw_metrics=p_raw,
            formula="目标利润率偏离(70) + 单件净利缓冲(30)",
            steps=["前置校验未通过：利润测算参数不完整或未执行"],
            source="calculate_profit（确定性规则）", collected_at=ts,
            confidence="Low", evidence_refs=p_refs,
            missing_reason="利润测算尚未完成有效计算（缺售价/成本/费用）",
        ))

    # ── 5. 供应链能力（10%） ──
    valid_sups: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for s in sups:
        pricing = resolve_supplier_moq_pricing(s)
        if pricing.get("applicable_unit_price") is not None and pricing.get("first_batch_amount") is not None:
            valid_sups.append((s, pricing))
    sup_refs = [f"SUPPLIER:{s.get('name') or 'unknown'}@{p.get('quote_version') or ''}" for s, p in valid_sups[:5]]
    sup_raw = {
        "supplier_total": len(sups),
        "valid_quote_count": len(valid_sups),
        "best_unit_cny": None,
        "best_moq": None,
        "best_first_batch_cny": None,
        "has_confirmed_lead_time": False,
        "max_purchase_cny": str(pr["max_purchase_cny"]) if pr.get("max_purchase_cny") is not None else None,
    }
    if valid_sups:
        # 按 MOQ 适用单价选最优可核验 CNY 报价
        cny_sups = [(s, p) for s, p in valid_sups if p.get("currency") == "CNY"]
        best_s, best_p = min(cny_sups or valid_sups, key=lambda pair: Decimal(str(pair[1]["applicable_unit_price"])))
        unit_dec = Decimal(str(best_p["applicable_unit_price"]))
        batch_dec = Decimal(str(best_p["first_batch_amount"]))
        moq_val = int(best_p["qty"] or 0)
        has_lt = bool(best_s.get("lead_time_days") is not None or (best_s.get("lead_time") not in (None, "", "待核实")))
        has_disp = bool(best_s.get("dispatch") not in (None, "", "待核实"))
        sup_raw.update({
            "best_unit_cny": f"{unit_dec:.2f}" if best_p.get("currency") == "CNY" else None,
            "best_currency": best_p.get("currency"),
            "best_moq": moq_val,
            "best_first_batch_cny": f"{batch_dec:.2f}" if best_p.get("currency") == "CNY" else None,
            "has_confirmed_lead_time": has_lt,
        })
        cnt_pts = min(len(valid_sups) / 3.0, 1.0) * 30.0
        steps = [f"有效报价供应商分 = min({len(valid_sups)}/3, 1)×30 = {cnt_pts:.2f}"]
        max_cny_raw = pr.get("max_purchase_cny")
        if max_cny_raw is None and pr.get("max_purchase_price") is not None:
            max_cny_raw = _q2(Decimal(str(pr["max_purchase_price"])) * fx_rate)
        if best_p.get("currency") == "CNY" and max_cny_raw is not None and Decimal(str(max_cny_raw)) > Decimal("0"):
            max_cny_f = float(max_cny_raw)
            hr = (max_cny_f - float(unit_dec)) / max_cny_f
            price_pts = _clamp(20.0 + hr * 40.0, 0.0, 35.0)
            steps.append(f"采购价余量分（上限 ¥{max_cny_f:.2f} vs 最优适用 ¥{unit_dec:.2f}, 余量 {hr:.2%}）= {price_pts:.2f}")
            sub_miss_sup = False
        else:
            price_pts = 0.0
            sub_miss_sup = True
            steps.append("缺同币种最高可接受采购价对比基准（不编造价格分，置信度降为 Low）")
        moq_pts = 20.0 if moq_val <= 100 else (15.0 if moq_val <= 300 else (10.0 if moq_val <= 500 else 5.0))
        lt_pts = 15.0 if has_lt else (8.0 if has_disp else 3.0)
        steps.append(f"MOQ 资金门槛分（MOQ {moq_val}）= {moq_pts:.2f}")
        steps.append(f"交期透明度分（{'含大货总交期' if has_lt else ('仅承诺发货时间' if has_disp else '交期缺失')}）= {lt_pts:.2f}")
        sup_score = cnt_pts + price_pts + moq_pts + lt_pts if not sub_miss_sup else (cnt_pts + moq_pts + lt_pts) / 65.0 * 100.0
        details.append(_dim_record(
            "供应链", score=sup_score, raw_metrics=sup_raw,
            formula="有效供应商数(30) + 报价余量(35) + MOQ门槛(20) + 交期透明度(15)",
            steps=steps, source="1688 报价线索（未审核，按 MOQ 阶梯价）", collected_at=ts,
            confidence="Low" if (sub_miss_sup or not has_lt) else "Medium",
            evidence_refs=sup_refs,
        ))
    else:
        details.append(_dim_record(
            "供应链", score=None, raw_metrics=sup_raw,
            formula="有效供应商数(30) + 报价余量(35) + MOQ门槛(20) + 交期透明度(15)",
            steps=["前置校验未通过：无有效供应商或缺乏可核验 MOQ/阶梯价"],
            source="1688 货源寻源", collected_at=ts, confidence="Low", evidence_refs=[],
            missing_reason="缺少具备有效 MOQ 及适用阶梯单价的供应商线索",
        ))

    # ── 汇总并严格复用原仓库 score_dimensions()（绝不重分配权重） ──
    clean_input: dict[str, Decimal] = {}
    dim_scores_str: dict[str, str | None] = {}
    dim_evidence: dict[str, str] = {}
    for d in details:
        dim = d["dimension"]
        if d["score"] is not None:
            clean_input[dim] = Decimal(str(d["score"]))
            dim_scores_str[dim] = f"{d['score']:.2f}"
            dim_evidence[dim] = "、".join(d["evidence_refs"]) or d["source"]
        else:
            dim_scores_str[dim] = None
            dim_evidence[dim] = d["missing_reason"] or "待核实"

    sr = score_dimensions(clean_input)
    weights_int = {k: int(v) for k, v in WEIGHTS.items()}
    bars = (
        [{"label": d["dimension"], "weight": f"{d['weight']}%", "score": d["score"]} for d in details]
        if sr.status == "ok" and sr.total is not None
        else []
    )
    missing_list = [d["missing_reason"] or f"{d['dimension']}证据不足" for d in details if d["score"] is None]
    return {
        "score_result": {
            "status": sr.status,
            "total": f"{_q2(sr.total):.2f}" if sr.total is not None else None,
            "grade": sr.grade,
            "recommendation": sr.recommendation,
            "weights": weights_int,
            "dimension_scores": dim_scores_str,
            "dimension_evidence": dim_evidence,
            "dimension_details": details,
            "missing": missing_list,
            "rule_version": SCORING_RULE_VERSION,
            "rule_note": SCORING_RULE_NOTE,
            "method": f"auto_metrics → score_dimensions ({SCORING_RULE_VERSION})",
            "input_mode": "auto_from_raw_metrics",
        },
        "scores": bars,
        "notes": (
            f"五维证据齐备，已按 {SCORING_RULE_VERSION}（教学评分规则）自动计算。"
            if sr.status == "ok"
            else f"缺项不补零、不重分配权重：{'；'.join(missing_list)}"
        ),
    }


def validate_manual_dimension_scores(
    manual_scores: dict[str, Any] | None,
    evidence_map: dict[str, str] | None,
    *,
    allowed_refs: set[str] | None = None,
    collected_at: str = "",
) -> dict[str, Any]:
    """严格校验人工传入的五维评分：无具体/可追溯证据引用（含五个 80 分无证据）一律拒绝。"""
    raw_scores = dict(manual_scores or {})
    raw_ev = dict(evidence_map or {})
    accepted: dict[str, Any] = {}
    rejected: list[str] = []
    details: list[dict[str, Any]] = []
    dim_evidence: dict[str, str] = {}

    for dim in WEIGHTS:
        val = raw_scores.get(dim)
        ev_txt = str(raw_ev.get(dim) or "").strip()
        if val is None:
            reason = f"{dim}未提供分数"
            dim_evidence[dim] = reason
            details.append(_dim_record(dim, score=None, raw_metrics={"manual_score": None}, formula="人工输入（需强证据引用）", steps=[reason], source="人工输入", collected_at=collected_at, confidence="Low", evidence_refs=[], missing_reason=reason))
            continue
        if not _is_valid_evidence_text(ev_txt):
            reason = f"{dim}缺少具体可追溯证据引用（拒绝空泛描述或无证据人工评分）"
            rejected.append(reason)
            dim_evidence[dim] = reason
            details.append(_dim_record(dim, score=None, raw_metrics={"manual_score": val, "evidence": ev_txt or None}, formula="人工输入（需强证据引用）", steps=[reason], source="人工输入（已拒绝）", collected_at=collected_at, confidence="Low", evidence_refs=[], missing_reason=reason))
            continue
        if allowed_refs is not None:
            matched_refs = [r for r in allowed_refs if r in ev_txt]
            if not matched_refs:
                reason = f"{dim}证据引用不在本次采集证据集合中，已拒绝"
                rejected.append(reason)
                dim_evidence[dim] = reason
                details.append(_dim_record(dim, score=None, raw_metrics={"manual_score": val, "evidence": ev_txt}, formula="人工输入（需强证据引用）", steps=[reason], source="人工输入（已拒绝）", collected_at=collected_at, confidence="Low", evidence_refs=[], missing_reason=reason))
                continue
            use_refs = matched_refs
        else:
            use_refs = [ev_txt]
        accepted[dim] = val
        dim_evidence[dim] = ev_txt
        details.append(_dim_record(dim, score=float(_parse_float(val) or 0.0), raw_metrics={"manual_score": val}, formula="人工核验输入（保留原始证据引用）", steps=[f"已核验证据：{ev_txt}"], source="人工核验输入", collected_at=collected_at, confidence="Medium", evidence_refs=use_refs))

    sr = score_dimensions(accepted)
    missing_all = list(sr.missing) + [r for r in rejected if r not in sr.missing]
    weights_int = {k: int(v) for k, v in WEIGHTS.items()}
    return {
        "score_result": {
            "status": sr.status,
            "total": f"{_q2(sr.total):.2f}" if sr.total is not None else None,
            "grade": sr.grade,
            "recommendation": sr.recommendation,
            "weights": weights_int,
            "dimension_scores": {k: (str(v) if v is not None else None) for k, v in sr.dimension_scores.items()},
            "dimension_evidence": dim_evidence,
            "dimension_details": details,
            "missing": missing_all,
            "rule_version": SCORING_RULE_VERSION,
            "rule_note": SCORING_RULE_NOTE,
            "method": f"manual_verified → score_dimensions ({SCORING_RULE_VERSION})",
            "input_mode": "manual_verified",
        },
        "scores": (
            [{"label": k, "weight": f"{weights_int[k]}%", "score": float(sr.dimension_scores[k])} for k in WEIGHTS]
            if sr.status == "ok" and sr.total is not None
            else []
        ),
        "notes": "五维人工核验评分通过。" if sr.status == "ok" else f"人工评分已拦截：{'；'.join(missing_all)}",
    }
