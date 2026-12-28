"""选品调研九步流水线（正式任务书口径）：
1 市场概览 2 趋势分析 3 类目穿透 4 竞品分析 5 评论分析
6 关键词研究 7 利润测算 8 供应商寻源 9 综合评分
断网可完整走九步；趋势下行先判同比/季节性，证据不足标待核实继续演示，不自动淘汰；
利润率低于目标线只提示不提前终止（与旧流程差异见交付报告）。
样本不能视作完整市场容量/真实销量；估算值一律标注；供应商只是线索未审核。
"""
from __future__ import annotations
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP

from .models import Candidate, TrendSeries, now_iso, validate_date
from .money import Money, format_money, format_percent, to_decimal
from .profit import ProfitResult, calculate_profit
from .providers import collect_sources, load_mock_extras, matches_demo_sample
from .scoring import ScoreResult, score_dimensions

STEP_NAMES = ["市场概览", "趋势分析", "类目穿透", "竞品分析", "评论分析",
              "关键词研究", "利润测算", "供应商寻源", "综合评分"]
VALID_DIMENSIONS = ("all", "trend", "competitors", "market", "trend_competitors")
_DIMENSION_SOURCES = {
    "all": None,
    "trend": ("google_trends",),
    "competitors": ("amazon",),
    "market": ("amazon",),
    "trend_competitors": ("amazon", "google_trends"),
}


@dataclass
class ResearchInput:
    keyword: str = "pet water fountain"
    marketplace: str = "US"
    currency: str = "USD"
    online: bool = False
    mode: str | None = None  # 三期：online/mock；None 时由 online 兼容映射
    dimension: str = "all"   # all / trend / competitors / market（ACC-008 单工具查询）
    store_id: str = "store-A"
    as_of: str = "2026-12-26"
    sale_price: Money | None = None          # 缺省取主竞品价；演示验收可显式给 30 USD
    target_profit: Money | None = None
    fees: dict = field(default_factory=dict)  # {佣金/FBA/头程/广告/退货/其他费用: Money}
    actual_quote: Money | None = None
    fx_rate: Decimal | None = None
    dimension_scores: dict | None = None      # 五维证据分；缺任一维 → 待核实不硬打分
    amazon_timeout: float = 15.0
    trends_timeout: float = 15.0


@dataclass
class StepResult:
    index: int
    name: str
    status: str  # ok/pending_verification/stop/error
    summary: str
    details: dict = field(default_factory=dict)
    missing: list = field(default_factory=list)


@dataclass
class ResearchResult:
    keyword: str
    marketplace: str
    as_of: str
    overall_label: str  # 含模拟 / 实时
    contains_simulated: bool
    statuses: list
    candidates: list
    trend: TrendSeries
    steps: list
    profit: object
    score: object
    missing_all: list
    recommendation: str
    generated_at: str
    mode: str = "mock"  # online / mock（三期数据模式）
    dimension: str = "all"
    executed_steps: list = field(default_factory=list)


def _median_dec(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / Decimal(2)


def _build_market_step(candidates: list[Candidate], currency: str) -> StepResult:
    prices = [c.price.amount for c in candidates if c.price and c.price.currency == currency]
    brands = Counter(c.brand for c in candidates if c.brand)
    brand_missing = sum(1 for c in candidates if not c.brand)
    top_brand_share = None
    if brands and sum(brands.values()):
        top_brand_share = Decimal(brands.most_common(1)[0][1]) / Decimal(sum(brands.values()))
    m1 = []
    if not prices:
        m1.append("样本价格缺失，价格带待核实")
    if brand_missing:
        m1.append(f"{brand_missing} 个样本品牌缺失，品牌集中度仅按已知品牌样本估算（标注估算）")
    return StepResult(
        1, STEP_NAMES[0], "ok" if prices else "pending_verification",
        f"样本量 {len(candidates)}（搜索样本，非完整市场容量/真实销量）；"
        + (f"价格带 {format_money(min(prices), currency)}–{format_money(max(prices), currency)}，"
           f"中位价 {format_money(_median_dec(prices), currency)}" if prices else "价格带待核实")
        + (f"；头部品牌样本占比（估算）{format_percent(top_brand_share)}" if top_brand_share is not None else "；品牌集中度待核实"),
        {"sample_size": len(candidates),
         "price_min": str(min(prices)) if prices else None,
         "price_max": str(max(prices)) if prices else None,
         "price_median": str(_median_dec(prices)) if prices else None,
         "currency": currency, "brands": dict(brands),
         "top_brand_share_estimate": str(top_brand_share) if top_brand_share is not None else None,
         "sales_volume": None, "note": "样本不能视作完整市场容量/真实销量"},
        m1,
    )


def _build_trend_step(trend: TrendSeries) -> tuple[StepResult, str | None]:
    vals = [p.value for p in trend.points if p.value is not None]
    direction = trend.direction
    if direction is None and len(vals) >= 6:
        third = max(1, len(vals) // 3)
        head, tail = sum(vals[:third]) / third, sum(vals[-third:]) / third
        direction = "上行" if tail > head * 1.1 else ("下行" if tail < head * 0.9 else "平稳")
    m2, trend_status, eliminated = [], "ok", False
    if not trend.points:
        trend_status = "pending_verification"
        m2.append("趋势数据缺失（在线采集失败或未命中演示样例），趋势待核实，不填模拟/不串用其他商品趋势")
    if direction == "下行" and not (trend.yoy_evidence and trend.seasonality_evidence):
        trend_status = "pending_verification"
        m2.append("趋势下行但同比/季节性证据不足，标待核实，不自动淘汰，继续九步演示")
    if trend.yoy_growth is None:
        m2.append("同比增长率缺失（null），待核实，不编造")
    peak = trend.peak_months or ([{"month": max(trend.points, key=lambda p: p.value or -1).date[:7],
                                    "value": max(vals)}] if vals else [])
    step = StepResult(
        2, STEP_NAMES[1], trend_status,
        f"相对热度方向：{direction or '待核实'}（指数非销量）；"
        f"增长率 {format_percent(trend.growth_rate) if trend.growth_rate is not None else '待核实'}；"
        f"峰值月份 {peak if peak else '待核实'}；同比 {format_percent(trend.yoy_growth) if trend.yoy_growth is not None else '待核实'}",
        {"direction": direction, "growth": str(trend.growth_rate) if trend.growth_rate is not None else None,
         "yoy_growth": str(trend.yoy_growth) if trend.yoy_growth is not None else None,
         "peak_months": peak, "eliminated": eliminated,
         "monthly": [{"date": p.date, "value": p.value} for p in trend.points],
         "note": "Google Trends 为相对热度指数，不冒充实际销量"},
        m2,
    )
    return step, direction


def _build_competitors_step(candidates: list[Candidate]) -> tuple[StepResult, list[Candidate]]:
    top = sorted(candidates, key=lambda c: (c.rank is None, c.rank or 0))[:5]
    m4 = []
    for c in top:
        miss = c.missing_fields()
        if miss:
            m4.append(f"{c.asin or '未知ASIN'} 缺：{'、'.join(miss)}")
    step = StepResult(
        4, STEP_NAMES[3], "ok" if top else "pending_verification",
        f"Top 竞品 {len(top)} 个（按搜索排名展示，排名不推销量；竞品估算销量无证据恒 null）",
        {"competitors": [c.to_dict() for c in top]},
        m4,
    )
    return step, top


def run_research(inp: ResearchInput, amazon_crawler=None, trends_provider=None,
                 extras: dict | None = None) -> ResearchResult:
    validate_date(inp.as_of)
    mode = inp.mode or ("online" if inp.online else "mock")
    if mode not in ("online", "mock"):
        raise ValueError(f"mode 须为 online/mock，收到 {mode!r}")
    dimension = str(inp.dimension or "all").strip().lower()
    if dimension not in VALID_DIMENSIONS:
        raise ValueError(f"dimension 须为 {'/'.join(VALID_DIMENSIONS)}，收到 {inp.dimension!r}")
    collected = collect_sources(inp.keyword, inp.marketplace, mode=mode,
                                amazon_crawler=amazon_crawler, trends_provider=trends_provider,
                                amazon_timeout=inp.amazon_timeout, trends_timeout=inp.trends_timeout,
                                dimensions=_DIMENSION_SOURCES[dimension])
    candidates: list[Candidate] = collected["candidates"]
    trend: TrendSeries = collected["trend"]
    imported_trend = mode == "online" and trend.source == "google_trends_csv"
    if imported_trend:
        for src in collected["statuses"]:
            if src.source == "google_trends":
                src.mode = "CSV 导入（非实时）"
        collected["overall_label"] = " + ".join(
            f"{src.source}（{src.mode}）" for src in collected["statuses"])
    if dimension != "all":
        overall = collected["overall_label"]
        status_by_src = {st.source: st.status for st in collected["statuses"]}
        if dimension == "trend_competitors":
            step2, _dir = _build_trend_step(trend)
            if status_by_src.get("google_trends") == "error":
                step2.status = "error"
            step4, _top = _build_competitors_step(candidates)
            if status_by_src.get("amazon") == "error":
                step4.status = "error"
            selected_steps = [step2, step4]
            profit_missing = ["双维度查询未执行利润测算"]
            score_missing = ["双维度查询未执行综合评分与九步流程"]
        elif dimension == "trend":
            single_step, _dir = _build_trend_step(trend)
            if any(st.status == "error" for st in collected["statuses"]):
                single_step.status = "error"
            selected_steps = [single_step]
            profit_missing = ["单工具查询未执行利润测算"]
            score_missing = ["单工具查询未执行综合评分与九步流程"]
        elif dimension == "competitors":
            single_step, _top = _build_competitors_step(candidates)
            if any(st.status == "error" for st in collected["statuses"]):
                single_step.status = "error"
            selected_steps = [single_step]
            profit_missing = ["单工具查询未执行利润测算"]
            score_missing = ["单工具查询未执行综合评分与九步流程"]
        else:
            single_step = _build_market_step(candidates, inp.currency)
            if any(st.status == "error" for st in collected["statuses"]):
                single_step.status = "error"
            selected_steps = [single_step]
            profit_missing = ["单工具查询未执行利润测算"]
            score_missing = ["单工具查询未执行综合评分与九步流程"]
        skipped_profit = ProfitResult(
            "pending_verification", inp.currency, None, None, None, None,
            missing=profit_missing,
        )
        skipped_score = ScoreResult(
            "pending_verification", None, "待核实", "待核实", {},
            missing=score_missing,
        )
        missing_all = [
            f"第{st.index}步{st.name}：{m}"
            for st in selected_steps
            for m in st.missing
        ]
        return ResearchResult(
            inp.keyword, inp.marketplace, inp.as_of, overall, collected["contains_simulated"],
            collected["statuses"], candidates, trend, selected_steps, skipped_profit, skipped_score,
            missing_all, "待核实", now_iso(), mode=mode, dimension=dimension,
            executed_steps=[st.index for st in selected_steps],
        )

    # PR-02/三期：extras 演示夹具仅用户主动模拟且命中演示样例才加载；
    # 在线模式不加载演示 extras（评论/供应商缺失标待核实）；显式传入尊重调用方
    if extras is None:
        extras = (load_mock_extras()
                  if mode == "mock" and matches_demo_sample(inp.keyword, inp.marketplace)
                  else {})
    extras_simulated = bool(extras.get("simulated", True)) if extras else False
    contains_simulated = collected["contains_simulated"] or extras_simulated
    if contains_simulated:
        overall = "含模拟"
    elif collected["overall_label"] != "实时":
        overall = collected["overall_label"]
    else:
        overall = "实时"
    steps: list[StepResult] = []

    # 1 市场概览
    steps.append(_build_market_step(candidates, inp.currency))

    # 2 趋势分析（下行先判季节性，不自动淘汰）
    step2, _direction = _build_trend_step(trend)
    if imported_trend:
        step2.summary = f"美国站 CSV 导入（非实时）· {trend.timeframe} · {len(trend.points)} 周 · " + step2.summary
    steps.append(step2)

    # 3 类目穿透（细分类目/机会/竞争门槛；BSR/规模为估算须标注，缺失待核实）
    cat = extras.get("category") or {}
    m3 = []
    if not cat:
        m3.append("细分类目数据缺失，类目穿透待核实")
    if cat.get("bsr_estimate") is None:
        m3.append("类目 BSR/规模无真实证据，待核实（估算值须标注，不编造）")
    steps.append(StepResult(3, STEP_NAMES[2], "ok" if cat else "pending_verification",
        f"细分类目：{cat.get('subcategories') or '待核实'}；机会：{cat.get('opportunities') or '待核实'}；"
        f"竞争门槛：{cat.get('barriers') or '待核实'}",
        {"category": cat or None, "bsr_estimate": cat.get("bsr_estimate"),
         "note": "类目 BSR/规模为估算，须标注"}, m3))

    # 4 竞品分析
    step4, top = _build_competitors_step(candidates)
    steps.append(step4)

    # 5 评论分析（词典情感置信度低须标注；无真实评论不编造）
    reviews = extras.get("reviews") or {}
    m5 = []
    if not reviews:
        m5.append("无真实评论数据，好评原因/差评痛点待核实，不编造评论依据")
    steps.append(StepResult(5, STEP_NAMES[4], "ok" if reviews else "pending_verification",
        (f"好评原因：{reviews.get('positive_reasons')}；差评痛点：{reviews.get('pain_points')}；"
         f"未满足需求：{reviews.get('unmet_needs')}；差异化：{reviews.get('differentiation')}；"
         "（词典情感置信度低，须标注）") if reviews else "评论分析待核实（无真实评论，不编造）",
        {"reviews": reviews or None, "sentiment_confidence": "low"}, m5))

    # 6 关键词研究（搜索量/CPC 为估算须标注）
    kws = extras.get("keywords") or {}
    m6 = []
    if not kws:
        m6.append("关键词数据缺失，核心词/长尾词待核实")
    if kws and kws.get("search_volume_estimate") is None:
        m6.append("关键词搜索量/CPC 无真实证据，待核实（估算须标注）")
    steps.append(StepResult(6, STEP_NAMES[5], "ok" if kws else "pending_verification",
        f"核心词：{kws.get('core') or inp.keyword}；长尾词：{kws.get('long_tail') or '待核实'}；"
        f"意图：{kws.get('intent') or '待核实'}；竞争机会：{kws.get('opportunity') or '待核实'}",
        {"keywords": kws or None, "note": "搜索量/CPC 为估算，须标注"}, m6))

    # 7 利润测算
    sale = inp.sale_price
    # 三期：在线模式售价缺失不悄悄用演示/竞品默认值，利润标待核实；
    # 模拟模式保留取主竞品价的演示便利
    if sale is None and mode == "mock" and top and top[0].price:
        sale = top[0].price
    profit = calculate_profit(sale, inp.target_profit, inp.fees, inp.actual_quote, inp.fx_rate)
    m7 = list(profit.missing)
    warn7 = list(profit.warnings)
    if profit.profit_margin is not None and profit.profit_margin < Decimal("0.25"):
        warn7.append(f"利润率 {format_percent(profit.profit_margin)} 低于 25% 目标线，仅提示不提前终止（与旧流程差异见报告）")
    steps.append(StepResult(7, STEP_NAMES[6], profit.status,
        "；".join(profit.summary_lines()) or "利润待核实",
        {"sale_price": sale.display() if sale else None,
         "max_purchase_price": profit.max_purchase_price.display() if profit.max_purchase_price else None,
         "net_profit": profit.net_profit.display() if profit.net_profit else None,
         "profit_margin": format_percent(profit.profit_margin) if profit.profit_margin is not None else None,
         "fee_breakdown": {k: v.display() if v is not None else "待核实（缺失/非法，不按 0 兜底）"
                           for k, v in profit.fee_breakdown.items()}},
        m7 + warn7))

    # 8 供应商寻源（只是线索未审核；区分模拟供应商与真实 1688 缓存线索，严禁把发货时间当作总交期）
    suppliers = extras.get("suppliers") or []
    m8 = []
    moq_cost = None
    has_real_sourcing = bool(suppliers) and not extras_simulated
    if not suppliers:
        m8.append("无供应商线索，报价/MOQ/交期待核实")
    if extras_simulated or not suppliers:
        sup_summary = "供应商只是线索、未审核；" + ("；".join(
            f"{s.get('name')} 报价 {s.get('quote')} {s.get('currency')}、MOQ {s.get('moq')}、交期 {s.get('lead_time_days')} 天、风险 {s.get('risk')}"
            for s in suppliers) if suppliers else "待核实")
        capital_note = None
        for s in suppliers:
            if s.get("quote") is not None and s.get("moq"):
                total = to_decimal(str(s["quote"])) * int(s["moq"])
                capital_note = f"首批资金占用（演示假设）：{s['quote']} {s.get('currency')} × MOQ {s['moq']} = {format_money(total, s.get('currency') or 'CNY')}"
        step8_status = "ok" if suppliers else "pending_verification"
    else:
        def _safe_dec(val):
            if val is None or isinstance(val, bool):
                return None
            try:
                d = to_decimal(str(val))
                return d if d >= 0 else None
            except Exception:
                return None

        def _safe_pos_int(val):
            if val is None or isinstance(val, bool):
                return None
            if isinstance(val, int):
                return val if val > 0 else None
            try:
                d = to_decimal(str(val))
                return int(d) if d > 0 and d == int(d) else None
            except Exception:
                return None

        def _safe_nonneg_int(val):
            if val is None or isinstance(val, bool):
                return None
            if isinstance(val, int):
                return val if val >= 0 else None
            try:
                d = to_decimal(str(val))
                return int(d) if d >= 0 and d == int(d) else None
            except Exception:
                return None

        parts = []
        capital_note = None
        seen_missing: set[str] = set()
        seen_summary_curs: set[str] = set()
        has_unverified_cur = False

        def _add_m8(msg: str) -> None:
            if msg and msg not in seen_missing:
                seen_missing.add(msg)
                m8.append(msg)

        for idx, s in enumerate(suppliers):
            tiers = s.get("price_tiers") if isinstance(s.get("price_tiers"), list) else []
            cur_set: set[str] = set()
            raw_cur = str(s.get("currency") or "").strip().upper()
            if raw_cur:
                cur_set.add(raw_cur)
            for tr in tiers:
                if isinstance(tr, dict):
                    tc = str(tr.get("currency") or "").strip().upper()
                    if tc:
                        cur_set.add(tc)
            if bool(s.get("currency_conflict")) or len(cur_set) > 1:
                cur_state, cur = "conflict", None
                has_unverified_cur = True
                _add_m8("币种冲突，起订金额与跨币利润待核实")
            elif len(cur_set) == 0:
                cur_state, cur = "missing", None
                has_unverified_cur = True
                _add_m8("币种缺失，起订金额与跨币利润待核实")
            else:
                cur_state, cur = "ok", next(iter(cur_set))
                seen_summary_curs.add(cur)
            cur_label = cur if cur_state == "ok" else ("币种冲突待核实" if cur_state == "conflict" else "币种待核实")

            q0_dec = _safe_dec(s.get("quote"))
            q1_dec = _safe_dec(s.get("price_max"))
            q0_txt = format(q0_dec.quantize(Decimal("0.01")), "f") if q0_dec is not None else None
            q1_txt = format(q1_dec.quantize(Decimal("0.01")), "f") if q1_dec is not None else None
            is_range = q0_dec is not None and q1_dec is not None and q1_dec != q0_dec
            tier_prices_all = [
                _safe_dec(tr.get("price"))
                for tr in tiers
                if isinstance(tr, dict) and _safe_dec(tr.get("price")) is not None
            ]
            q_indep_flag = s.get("quote_is_independent")
            legacy_unverified_quote = (
                q0_dec is not None
                and not is_range
                and bool(tiers)
                and (q_indep_flag is False or (q_indep_flag is None and q0_dec in tier_prices_all))
            )
            if is_range:
                price_txt = f"{q0_txt}–{q1_txt} {cur_label}"
            elif q0_txt is not None and not legacy_unverified_quote:
                price_txt = f"{q0_txt} {cur_label}"
            elif tiers:
                price_txt = "独立报价待核实（仅含阶梯价）"
            else:
                price_txt = "报价待核实"

            moq_val = _safe_pos_int(s.get("moq"))
            unit_val = s.get("unit") or ""
            moq_txt = f"{moq_val}{(' ' + unit_val) if unit_val else ''}" if moq_val is not None else "待核实"
            if s.get("lead_time_days") is not None:
                lt_txt = f"交期 {s.get('lead_time_days')} 天"
            elif s.get("logistics_text"):
                lt_txt = f"采购交期待核实（仅标发货：{s.get('logistics_text')}）"
            else:
                lt_txt = "采购交期待核实"
            pf_txt = f"{s.get('post_fee')} {cur_label}" if s.get("post_fee") is not None else "待核实"
            parts.append(f"{s.get('name') or '待核实供应商'} 采购价 {price_txt}、MOQ {moq_txt}、{lt_txt}、运费 {pf_txt}")

            if idx == 0:
                raw_sid = s.get("supplier_id")
                if raw_sid is None or (isinstance(raw_sid, str) and not raw_sid.strip()):
                    raw_sid = s.get("item_id")
                sid_val = str(raw_sid).strip() if raw_sid is not None and str(raw_sid).strip() else None

                if cur_state != "ok":
                    reason = "币种冲突" if cur_state == "conflict" else "币种缺失"
                    capital_note = f"首批资金估算待核实（{reason}，不默认 CNY 或落入 USD 利润）"
                elif moq_val is not None:
                    eligible: list[tuple[int, Decimal]] = []
                    for tr in tiers:
                        if not isinstance(tr, dict):
                            continue
                        mq_i = _safe_nonneg_int(tr.get("min_qty"))
                        tp_d = _safe_dec(tr.get("price"))
                        if mq_i is not None and tp_d is not None and mq_i <= moq_val:
                            eligible.append((mq_i, tp_d))
                    if eligible:
                        best_qty = max(mq_i for mq_i, _ in eligible)
                        best_prices = {tp_d for mq_i, tp_d in eligible if mq_i == best_qty}
                        if len(best_prices) == 1:
                            unit_dec = next(iter(best_prices))
                            unit_str = format(unit_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
                            total = unit_dec * Decimal(moq_val)
                            total_str = format(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
                            capital_note = (
                                f"首批资金估算（按 MOQ {moq_val} 适用阶梯 ≥{best_qty} 单价，未含运费/税费）："
                                f"{unit_str} {cur} × MOQ {moq_val} = {format_money(total, cur)}"
                            )
                            moq_cost = {
                                "supplier_id": sid_val,
                                "currency": cur,
                                "moq": moq_val,
                                "unit_price": unit_str,
                                "goods_total": total_str,
                                "price_source": "tier",
                                "tier_min_qty": best_qty,
                            }
                        else:
                            capital_note = f"首批资金估算待核实（阶梯门槛 ≥{best_qty} 存在冲突单价，未含运费/税费）"
                            _add_m8("阶梯门槛单价冲突，起订金额待核实")
                    elif q0_dec is not None and not is_range:
                        if legacy_unverified_quote:
                            capital_note = f"首批资金估算待核实（MOQ {moq_val} 无适用阶梯门槛且无明确独立单价，不采用来源不明或未达门槛的阶梯价）"
                            _add_m8("无适用阶梯门槛且无独立单价，起订金额待核实")
                        else:
                            unit_str = format(q0_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
                            total = q0_dec * Decimal(moq_val)
                            total_str = format(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
                            capital_note = f"首批资金估算（按起订价，未含运费/税费）：{unit_str} {cur} × MOQ {moq_val} = {format_money(total, cur)}"
                            moq_cost = {
                                "supplier_id": sid_val,
                                "currency": cur,
                                "moq": moq_val,
                                "unit_price": unit_str,
                                "goods_total": total_str,
                                "price_source": "independent",
                                "tier_min_qty": None,
                            }
                    elif is_range:
                        capital_note = f"首批资金估算待核实（无适用 MOQ 阶梯价，仅有区间价 {q0_txt}–{q1_txt} {cur}，不取下限作确定起订价）"
                        _add_m8("无适用 MOQ 阶梯价且仅有区间价，起订金额待核实")
                    elif tiers:
                        capital_note = f"首批资金估算待核实（MOQ {moq_val} 未达到任何阶梯门槛，且无明确独立单价，不采用未达门槛的阶梯价）"
                        _add_m8("未达到阶梯起订门槛且无独立单价，起订金额待核实")

            for mf in (s.get("missing_fields") or []):
                _add_m8(str(mf))

        if has_unverified_cur or not seen_summary_curs:
            cur_summary = "报价币种待核实（缺失/冲突，不落入 USD 利润）"
        else:
            cur_summary = f"报价币种 {'/'.join(sorted(seen_summary_curs))}，未与 USD 售价自动换汇"
        sup_summary = f"1688 真实货源线索 {len(suppliers)} 条（未审核，{cur_summary}）；" + "；".join(parts)
        step8_status = "pending_verification" if m8 else "ok"
    step8_details = {
        "suppliers": suppliers or None, "capital_note": capital_note,
        "is_simulated": bool(extras_simulated) if suppliers else False,
        "source": "mock" if (extras_simulated and suppliers) else (suppliers[0].get("source") if suppliers else None),
        "note": "供应商只是线索未审核；承诺发货时间≠大货采购总交期",
    }
    if has_real_sourcing:
        step8_details["moq_cost"] = moq_cost
    steps.append(StepResult(8, STEP_NAMES[7], step8_status,
        sup_summary + (f"；{capital_note}" if capital_note else ""),
        step8_details, m8))

    # 9 综合评分（多重守卫：任一触发则建议强制待核实，不输出确定建议）
    # PR-01 利润未核实 / 三期在线采集失败 / 无市场证据（无候选且无趋势）
    scores = dict(inp.dimension_scores or {})
    if imported_trend and (step2.status != "ok" or not _direction or trend.growth_rate is None):
        scores.pop("趋势", None)
    score = score_dimensions(scores)
    recommendation = score.recommendation
    step9_status, step9_missing = score.status, list(score.missing)
    gate_notes = []
    if imported_trend and score.dimension_scores["趋势"] is None:
        gate_notes.append("趋势占 15%，CSV 缺少可核实的趋势评分，热度变化率不能直接当作分数")
    if profit.status != "ok":
        gate_notes.append("利润待核实（费用等缺失/非法），选品建议待核实，不输出依赖利润的确定建议")
    if mode == "online" and any(st.status == "error" for st in collected["statuses"]):
        gate_notes.append("在线采集失败，不继续给出经营建议，选品建议待核实（不填模拟数据）")
    if not candidates and not trend.points:
        gate_notes.append("无市场证据（无竞品候选且无趋势数据），选品建议待核实，"
                          "不得按默认评分给出谨慎/推荐等确定建议")
    profit_gate_note = "；".join(gate_notes) or None
    if gate_notes:
        recommendation = "待核实"
        step9_status = "pending_verification"
        step9_missing.extend(gate_notes)
    steps.append(StepResult(9, STEP_NAMES[8], step9_status,
        ((f"总分 {score.total}（市场需求30/趋势15/竞争25/利润20/供应链10），等级 {score.grade}，"
          f"建议：{recommendation}；评分是筛选起点")
         + (f"；{profit_gate_note}" if profit_gate_note else "")) if score.total is not None
        else f"证据不足不硬打分：总分 null、等级待核实、建议待核实；缺：{'、'.join(step9_missing)}",
        {"total": str(score.total) if score.total is not None else None,
         "grade": score.grade, "recommendation": recommendation,
         "dimension_scores": {k: str(v) if v is not None else None for k, v in score.dimension_scores.items()}},
        step9_missing))

    missing_all = []
    for s in steps:
        for m in s.missing:
            missing_all.append(f"第{s.index}步{ s.name}：{m}")
    return ResearchResult(inp.keyword, inp.marketplace, inp.as_of, overall, contains_simulated,
                          collected["statuses"], candidates, trend, steps, profit, score,
                          missing_all, recommendation, now_iso(), mode=mode, dimension="all",
                          executed_steps=[s.index for s in steps])


def export_markdown(result: ResearchResult) -> str:
    lines = [
        f"# 选品调研报告：{result.keyword}（{result.marketplace} 站）",
        "",
        f"- 业务日 as_of：{result.as_of}；生成时间：{result.generated_at}",
        f"- 数据标注：**{result.overall_label}**" + ("（含模拟来源，绝不把模拟数据当真实数据）" if result.contains_simulated else ""),
        "- 分源状态：",
    ]
    for s in result.statuses:
        lines.append(f"  - {s.label()}")
    lines += ["", "## 九步结果", ""]
    for s in result.steps:
        lines.append(f"### {s.index}. {s.name}（{s.status}）")
        lines.append(s.summary)
        lines.append("")
    lines += ["## 竞品对比（排名不推销量，销量无证据为 null）", "",
              "| ASIN | 标题 | 品牌 | 价格 | 评分 | 评论数 | 链接 |",
              "|---|---|---|---|---|---|---|"]
    for c in result.candidates[:10]:
        lines.append(f"| {c.asin or '待核实'} | {c.title or '待核实'} | {c.brand or '待核实'} | "
                     f"{c.price.display() if c.price else '待核实'} | "
                     f"{c.rating if c.rating is not None else '待核实'} | "
                     f"{c.review_count if c.review_count is not None else '待核实'} | {c.url or '待核实'} |")
    lines += ["", "## 缺项清单（null/待核实，不补零）", ""]
    lines += [f"- {m}" for m in result.missing_all] or ["- 无"]
    lines += ["", f"## 选品建议：{result.recommendation}", "",
              "评分是筛选起点；样本非完整市场容量；Trends 指数非销量；供应商只是线索未审核。",
              "全程不下真单；模拟数据仅用户主动选择模拟模式时使用并明确标注。"]
    return "\n".join(lines) + "\n"
