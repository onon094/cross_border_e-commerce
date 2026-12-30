"""广告运营 — 教学 ERP（只读）适配层：桥接原仓库 ecommerce_agent_platform_04B9_UI。

严格原则：
- 全程 100% 只读，禁止任何广告 API 写入或自动调价/改预算；
- 复用原仓库 `advertising_operations.funnel` 的 `CURRENCIES` / `WINDOWS` 契约并扩展跨站点合法 ISO-4217 集合与常见正整数归因窗口；
- 严格按「同币种 + 同归因窗口（currency, attribution_window_days）」分组做 Decimal 加权计算；
- 禁止静默截断非整数归因窗口（如 7.9 / 14.5），禁止将缺失/非法数值静默补为 0；
- 缺失或非法字段的记录严格隔离至 `anomaly_rows`（含精确字段名与原因），严禁进入有效指标、排名、实验单、审批单或 Agent 有效证据；
- 零分母指标严格返回 None（前端/报告/Agent 展示「未知」），绝不输出 0% 或无穷大。
"""

from __future__ import annotations

import math
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

_LOCAL_REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_REPO_ROOT = Path(os.environ["ECOM_REPO_ROOT"]) if os.environ.get("ECOM_REPO_ROOT") else _LOCAL_REPO_ROOT
BACKEND_SRC = BACKEND_REPO_ROOT / "src"

if BACKEND_SRC.is_dir() and str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from ecommerce_agent_platform.context.advertising_operations.funnel import (
    CURRENCIES as FUNNEL_CURRENCIES,
    WINDOWS as FUNNEL_WINDOWS,
)

# 复用领域层核心集合（USD/CNY、7/14），并兼容跨境站点及教学 ERP 常见合法 ISO-4217 币种与正整数归因窗口；
# 明确排除 XXX/XTS 等占位币种，拒绝任何非整数窗口、负数、零、布尔、NaN/Infinity 与非法字符。
SUPPORTED_CURRENCIES: frozenset[str] = frozenset(
    FUNNEL_CURRENCIES | {"EUR", "GBP", "JPY", "CAD", "AUD", "MXN", "SGD", "HKD"}
)
FORBIDDEN_CURRENCY_CODES: frozenset[str] = frozenset({"XXX", "XTS", "XAU", "XAG", "UNK", "NAN", "INF", "N/A"})
SUPPORTED_ATTRIBUTION_WINDOWS: frozenset[int] = frozenset(FUNNEL_WINDOWS | {1, 3, 28, 30})

_INVALID_TOKENS = {"", "none", "null", "nan", "inf", "-inf", "+inf", "infinity", "-infinity", "待核实", "未知", "unknown"}
_ISO_CODE_RE = re.compile(r"^[A-Z]{3}$")
_POS_INT_RE = re.compile(r"^\+?\d+$")
_SIGNED_INT_RE = re.compile(r"^[+-]?\d+$")

_METRIC_FIELDS: tuple[str, ...] = (
    "impressions",
    "clicks",
    "attributed_orders",
    "spend_cents",
    "attributed_sales_cents",
)


def _to_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        s = str(val).replace(",", "").replace("$", "").replace("¥", "").replace("%", "").strip()
        d = Decimal(s)
        return float(d) if d.is_finite() else None
    except Exception:
        return None


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _raw_repr(val: Any) -> str:
    if val is None:
        return "缺失"
    s = str(val).strip()
    return s if s else "空字符串"


def _validate_currency(val: Any) -> tuple[str | None, str | None]:
    """严格校验币种：仅接受受支持的 ASCII 三字母 ISO 币种并标准化为大写。"""
    if val is None:
        return None, "currency 缺失"
    if isinstance(val, bool) or not isinstance(val, str):
        return None, f"currency 类型非法（{type(val).__name__}: {_raw_repr(val)}）"
    raw = val.strip()
    if not raw or raw.lower() in _INVALID_TOKENS:
        return None, f"currency 为空或无效占位值（{_raw_repr(val)}）"
    code = raw.upper()
    if not _ISO_CODE_RE.fullmatch(code):
        return None, f"currency 含非法字符或格式非三位 ISO 代码（{raw}）"
    if code in FORBIDDEN_CURRENCY_CODES or code not in SUPPORTED_CURRENCIES:
        return None, f"currency 不在支持列表内（{code}）"
    return code, None


def _valid_currency(val: Any) -> str | None:
    code, _err = _validate_currency(val)
    return code


def _validate_window_days(val: Any) -> tuple[int | None, str | None]:
    """严格校验归因窗口：禁止静默截断非整数，仅接受正整数且须符合允许窗口契约。"""
    if val is None:
        return None, "attribution_window_days 缺失"
    if isinstance(val, bool):
        return None, "attribution_window_days 不允许布尔值"
    if isinstance(val, int):
        n = val
    elif isinstance(val, float):
        if not math.isfinite(val):
            return None, f"attribution_window_days 非有限数值（{val}）"
        if not val.is_integer():
            return None, f"attribution_window_days 不允许非整数（{val}，严禁截断）"
        n = int(val)
    elif isinstance(val, Decimal):
        if not val.is_finite():
            return None, f"attribution_window_days 非有限数值（{val}）"
        if val != val.to_integral_value():
            return None, f"attribution_window_days 不允许非整数（{val}，严禁截断）"
        n = int(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s or s.lower() in _INVALID_TOKENS:
            return None, f"attribution_window_days 为空或无效值（{_raw_repr(val)}）"
        # 允许合法格式如 7 / 14 / 7d / 14d / 7D / 14D，但拒绝 7dd、7.9、14.5、-7 等
        core = s[:-1] if s[-1] in ("d", "D") and len(s) >= 2 else s
        core = core.strip()
        if not core or core.lower() in _INVALID_TOKENS:
            return None, f"attribution_window_days 无效格式（{s}）"
        if "." in core or "e" in core.lower():
            return None, f"attribution_window_days 不允许小数或科学计数法（{s}，严禁截断）"
        if not _SIGNED_INT_RE.fullmatch(core):
            return None, f"attribution_window_days 非合法整数格式（{s}）"
        n = int(core)
    else:
        return None, f"attribution_window_days 类型非法（{type(val).__name__}）"

    if n <= 0:
        return None, f"attribution_window_days 必须为正整数（收到 {n}）"
    if n not in SUPPORTED_ATTRIBUTION_WINDOWS:
        allowed_txt = "/".join(str(x) for x in sorted(SUPPORTED_ATTRIBUTION_WINDOWS))
        return None, f"attribution_window_days={n} 不在允许契约窗口内（支持 {allowed_txt} 天）"
    return n, None


def _valid_window_days(val: Any) -> int | None:
    days, _err = _validate_window_days(val)
    return days


def _validate_non_negative_int(val: Any, field_name: str) -> tuple[int | None, str | None]:
    """严格校验计数字段与分币金额字段：不得缺失、不得为负、不得非有限、不得含小数。"""
    if val is None:
        return None, f"{field_name} 缺失（禁止静默补 0）"
    if isinstance(val, bool):
        return None, f"{field_name} 不允许布尔值"
    if isinstance(val, int):
        n = val
    elif isinstance(val, float):
        if not math.isfinite(val):
            return None, f"{field_name} 非有限数值（{val}）"
        if not val.is_integer():
            return None, f"{field_name} 不允许小数（{val}）"
        n = int(val)
    elif isinstance(val, Decimal):
        if not val.is_finite():
            return None, f"{field_name} 非有限数值（{val}）"
        if val != val.to_integral_value():
            return None, f"{field_name} 不允许小数（{val}）"
        n = int(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s or s.lower() in _INVALID_TOKENS:
            return None, f"{field_name} 为空或无效数值（{_raw_repr(val)}）"
        if "." in s or "e" in s.lower():
            try:
                d = Decimal(s)
            except InvalidOperation:
                return None, f"{field_name} 非法数值字符串（{s}）"
            if not d.is_finite():
                return None, f"{field_name} 非有限数值（{s}）"
            return None, f"{field_name} 不允许小数或科学计数法（{s}）"
        if not _SIGNED_INT_RE.fullmatch(s):
            return None, f"{field_name} 非法整数格式（{s}）"
        n = int(s)
    else:
        return None, f"{field_name} 类型非法（{type(val).__name__}）"

    if n < 0:
        return None, f"{field_name} 不得为负数（{n}）"
    return n, None


def _safe_ratio_pct(num: Decimal, den: Decimal) -> float | None:
    if den <= Decimal("0"):
        return None
    return float((num / den * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _safe_ratio(num: Decimal, den: Decimal) -> float | None:
    if den <= Decimal("0"):
        return None
    return float((num / den).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _to_int_report_display(val: Any) -> int:
    """仅供 ad-report 展示行计数的安全转换（不用于 ad-traffic 漏斗核算）。"""
    try:
        d = Decimal(str(val))
        return int(d) if d.is_finite() else 0
    except Exception:
        return 0


def aggregate_ad_traffic_rows(
    traffic_items: list[dict[str, Any]],
    *,
    site_label: str = "教学 ERP（多店聚合）",
) -> dict[str, Any]:
    """ACC-035 核心纯函数：严格校验币种、归因窗口及全部 5 项数值字段，异常行彻底隔离。"""
    grp_agg: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"impressions": 0, "clicks": 0, "orders": 0, "spend_cents": 0, "sales_cents": 0, "rows": 0}
    )
    camp_agg: dict[tuple[str, str, str, str], dict[str, Any]] = defaultdict(
        lambda: {"impressions": 0, "clicks": 0, "orders": 0, "spend_cents": 0, "sales_cents": 0, "rows": 0}
    )
    keyword_rows: list[dict[str, Any]] = []
    anomaly_rows: list[dict[str, Any]] = []

    for x in (traffic_items or []):
        if not isinstance(x, dict):
            anomaly_rows.append(
                {
                    "keyword": "待核实",
                    "campaign_name": "未知",
                    "raw_currency": "缺失",
                    "raw_window": "缺失",
                    "invalid_fields": ["record"],
                    "impressions": "待核实",
                    "clicks": "待核实",
                    "orders": "待核实",
                    "spend": "待核实",
                    "sales": "待核实",
                    "anomaly_reason": f"记录类型非法（{type(x).__name__}）",
                    "disposition": "已隔离（不计入指标、实验与审批）",
                }
            )
            continue

        invalid_fields: list[str] = []
        reasons: list[str] = []

        cur, cur_err = _validate_currency(x.get("currency"))
        if cur_err:
            invalid_fields.append("currency")
            reasons.append(cur_err)

        win_days, win_err = _validate_window_days(x.get("attribution_window_days"))
        if win_err:
            invalid_fields.append("attribution_window_days")
            reasons.append(win_err)

        parsed_metrics: dict[str, int] = {}
        for fname in _METRIC_FIELDS:
            v, ferr = _validate_non_negative_int(x.get(fname), fname)
            if ferr:
                invalid_fields.append(fname)
                reasons.append(ferr)
            else:
                parsed_metrics[fname] = int(v)  # type: ignore[arg-type]

        cname = _clean_str(x.get("campaign_name")) or f"Campaign-{x.get('campaign_id') or '未知'}"
        kw_txt = _clean_str(x.get("keyword_text")) or "待核实"

        if invalid_fields or cur is None or win_days is None:
            anomaly_rows.append(
                {
                    "keyword": kw_txt,
                    "campaign_name": cname,
                    "raw_currency": _raw_repr(x.get("currency")),
                    "raw_window": _raw_repr(x.get("attribution_window_days")),
                    "invalid_fields": invalid_fields,
                    "impressions": _raw_repr(x.get("impressions")),
                    "clicks": _raw_repr(x.get("clicks")),
                    "orders": _raw_repr(x.get("attributed_orders")),
                    "spend": _raw_repr(x.get("spend_cents")),
                    "sales": _raw_repr(x.get("attributed_sales_cents")),
                    "anomaly_reason": "；".join(reasons),
                    "disposition": "已隔离（不计入指标、实验与审批）",
                }
            )
            continue

        win = f"{win_days}d"
        imps = parsed_metrics["impressions"]
        clicks = parsed_metrics["clicks"]
        orders = parsed_metrics["attributed_orders"]
        sc = parsed_metrics["spend_cents"]
        salec = parsed_metrics["attributed_sales_cents"]
        spend_d = Decimal(sc) / Decimal("100")
        sales_d = Decimal(salec) / Decimal("100")

        g = grp_agg[(cur, win)]
        g["impressions"] += imps
        g["clicks"] += clicks
        g["orders"] += orders
        g["spend_cents"] += sc
        g["sales_cents"] += salec
        g["rows"] += 1

        mtype = _clean_str(x.get("match_type")) or "待核实"
        ca = camp_agg[(cname, mtype, cur, win)]
        ca["impressions"] += imps
        ca["clicks"] += clicks
        ca["orders"] += orders
        ca["spend_cents"] += sc
        ca["sales_cents"] += salec
        ca["rows"] += 1

        keyword_rows.append(
            {
                "keyword": kw_txt,
                "campaign_name": cname,
                "match_type": mtype,
                "currency": cur,
                "window": win,
                "impressions": imps,
                "clicks": clicks,
                "orders": orders,
                "spend": float(spend_d),
                "sales": float(sales_d),
                "ctr_pct": _safe_ratio_pct(Decimal(clicks), Decimal(imps)),
                "cpc": _safe_ratio(spend_d, Decimal(clicks)),
                "cvr_pct": _safe_ratio_pct(Decimal(orders), Decimal(clicks)),
                "acos_pct": _safe_ratio_pct(spend_d, sales_d),
                "roas": _safe_ratio(sales_d, spend_d),
            }
        )

    grouped_metrics: list[dict[str, Any]] = []
    for (cur, win), g in sorted(grp_agg.items()):
        sp_d = Decimal(g["spend_cents"]) / Decimal("100")
        sa_d = Decimal(g["sales_cents"]) / Decimal("100")
        grouped_metrics.append(
            {
                "currency": cur,
                "window": win,
                "site": site_label,
                "rows": g["rows"],
                "impressions": g["impressions"],
                "clicks": g["clicks"],
                "orders": g["orders"],
                "spend": float(sp_d),
                "sales": float(sa_d),
                "ctr_pct": _safe_ratio_pct(Decimal(g["clicks"]), Decimal(g["impressions"])),
                "cpc": _safe_ratio(sp_d, Decimal(g["clicks"])),
                "cvr_pct": _safe_ratio_pct(Decimal(g["orders"]), Decimal(g["clicks"])),
                "acos_pct": _safe_ratio_pct(sp_d, sa_d),
                "roas": _safe_ratio(sa_d, sp_d),
            }
        )

    campaign_rows: list[dict[str, Any]] = []
    for (cname, mtype, cur, win), ca in sorted(camp_agg.items(), key=lambda kv: -kv[1]["spend_cents"]):
        sp_d = Decimal(ca["spend_cents"]) / Decimal("100")
        sa_d = Decimal(ca["sales_cents"]) / Decimal("100")
        acos_v = _safe_ratio_pct(sp_d, sa_d)
        rating = "待观察" if ca["clicks"] < 15 else ("优秀" if (acos_v is not None and acos_v <= 20) else ("可控" if (acos_v is not None and acos_v <= 30) else "需优化"))
        campaign_rows.append(
            {
                "campaign_name": cname,
                "match_type": mtype,
                "currency": cur,
                "window": win,
                "impressions": ca["impressions"],
                "clicks": ca["clicks"],
                "orders": ca["orders"],
                "spend": float(sp_d),
                "sales": float(sa_d),
                "ctr_pct": _safe_ratio_pct(Decimal(ca["clicks"]), Decimal(ca["impressions"])),
                "cpc": _safe_ratio(sp_d, Decimal(ca["clicks"])),
                "cvr_pct": _safe_ratio_pct(Decimal(ca["orders"]), Decimal(ca["clicks"])),
                "acos_pct": acos_v,
                "roas": _safe_ratio(sa_d, sp_d),
                "rating": rating,
            }
        )

    valid_count = len(keyword_rows)
    excluded_count = len(anomaly_rows)
    return {
        "grouped_metrics": grouped_metrics,
        "campaign_rows": campaign_rows,
        "keyword_rows": keyword_rows,
        "anomaly_rows": anomaly_rows,
        "valid_count": valid_count,
        "excluded_count": excluded_count,
        "all_invalid": bool(valid_count == 0 and excluded_count > 0),
        "can_compute": bool(valid_count > 0),
    }


def fetch_erp_ads_snapshot(
    date_from: str = "2026-09-01",
    date_to: str = "2026-09-30",
    timeout_seconds: float = 12.0,
) -> dict[str, Any]:
    """只读拉取教学 ERP ad-report 汇总与指定 ≤31 天窗口内的 ad-traffic 明细。"""
    from ecommerce_agent_platform.infrastructure.erp.credential_store import load_erp_profile
    from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient

    t0 = time.perf_counter()
    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    prof = load_erp_profile()
    if prof is None or not prof.enabled:
        return {
            "ok": False,
            "error": "未检测到已启用的教学 ERP 加密配置（erp_credentials.dpapi）。",
            "fetched_at": fetched_at,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "errors": {},
        }

    client = ErpReadOnlyClient(
        auth_config=prof.to_auth_config(),
        ca_bundle=prof.ca_bundle,
        pinned_cert_sha256=prof.confirmed_cert_sha256,
        tenant_id=prof.tenant_id,
        timeout_seconds=timeout_seconds,
    )

    errors: dict[str, str] = {}
    ad_metrics: list[list[str]] = []
    daily_rows: list[dict[str, Any]] = []
    ad_source_count: int | None = None
    traffic_items: list[Any] = []
    traffic_total: int | None = None

    try:
        ar = client.get_json("/api/v1/ad-report")
        if isinstance(ar, dict):
            ad_source_count = ar.get("source_count")
            ad_metrics = [list(map(str, m)) for m in (ar.get("metrics") or [])]
            for r in ((ar.get("summary") or {}).get("rows") or []):
                if isinstance(r, (list, tuple)) and len(r) >= 4:
                    daily_rows.append(
                        {
                            "period": str(r[0]),
                            "records": _to_int_report_display(r[1]),
                            "ad_sales_usd": _to_float_or_none(r[2]),
                            "stores": _clean_str(r[3]),
                        }
                    )
    except Exception as exc:
        errors["ad_report"] = f"{type(exc).__name__}: {exc}"

    try:
        raw = client.fetch_paginated(
            "ad_traffic",
            params={"start_date": date_from, "end_date": date_to},
            limit=100,
            offset=0,
            max_pages=10,
            max_records=1000,
        )
        traffic_total = raw.total
        traffic_items = list(raw.items or [])
    except Exception as exc:
        errors["ad_traffic"] = f"{type(exc).__name__}: {exc}"

    agg = aggregate_ad_traffic_rows(traffic_items)

    return {
        "ok": bool(ad_metrics or traffic_items),
        "error": "; ".join(f"{k}: {v}" for k, v in errors.items()) if errors and not ad_metrics and not traffic_items else None,
        "fetched_at": fetched_at,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "errors": errors,
        "date_from": date_from,
        "date_to": date_to,
        "ad_source_count": ad_source_count,
        "ad_metrics": ad_metrics,
        "daily_rows": daily_rows,
        "traffic_count": len(traffic_items),
        "traffic_total": traffic_total,
        **agg,
    }
