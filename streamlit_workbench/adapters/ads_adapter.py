"""广告运营 — 教学 ERP（只读）适配层：桥接原仓库 ecommerce_agent_platform_04B9_UI。

严格原则：
- 全程 100% 只读，禁止任何广告 API 写入或自动调价/改预算；
- 复用本机 DPAPI 加密凭据与证书固定，绝不打印或返回密钥/Token；
- 严格按「同币种 + 同归因窗口（currency, attribution_window_days）」分组做加权计算，
  严禁把不同币种或不同归因窗口混算平均值；
- 缺失字段保持 None，由前端显示「待核实」。
"""

from __future__ import annotations

import os
import sys
import time
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

_LOCAL_REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_REPO_ROOT = Path(os.environ["ECOM_REPO_ROOT"]) if os.environ.get("ECOM_REPO_ROOT") else _LOCAL_REPO_ROOT
BACKEND_SRC = BACKEND_REPO_ROOT / "src"

if BACKEND_SRC.is_dir() and str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))


def _to_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        s = str(val).replace(",", "").replace("$", "").replace("¥", "").replace("%", "").strip()
        d = Decimal(s)
        return float(d) if d.is_finite() else None
    except Exception:
        return None


def _to_int(val: Any) -> int:
    try:
        return int(round(float(val or 0)))
    except Exception:
        return 0


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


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
    traffic_items: list[dict[str, Any]] = []
    traffic_total: int | None = None

    # 1. /api/v1/ad-report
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
                            "records": _to_int(r[1]),
                            "ad_sales_usd": _to_float_or_none(r[2]),
                            "stores": _clean_str(r[3]),
                        }
                    )
    except Exception as exc:
        errors["ad_report"] = f"{type(exc).__name__}: {exc}"

    # 2. /api/v1/ad-traffic（严格 ≤31 天窗口，使用 start_date / end_date）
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
        traffic_items = [x for x in (raw.items or []) if isinstance(x, dict)]
    except Exception as exc:
        errors["ad_traffic"] = f"{type(exc).__name__}: {exc}"

    # 严格按 (currency, attribution_window_days) 分组做精确加权聚合
    grp_agg: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"impressions": 0, "clicks": 0, "orders": 0, "spend_cents": 0, "sales_cents": 0, "rows": 0}
    )
    camp_agg: dict[tuple[str, str, str, str], dict[str, Any]] = defaultdict(
        lambda: {"impressions": 0, "clicks": 0, "orders": 0, "spend_cents": 0, "sales_cents": 0, "rows": 0}
    )
    keyword_rows: list[dict[str, Any]] = []

    for x in traffic_items:
        cur = _clean_str(x.get("currency")) or "待核实"
        win_raw = x.get("attribution_window_days")
        win = f"{int(win_raw)}d" if win_raw is not None else "待核实"
        imps = _to_int(x.get("impressions"))
        clicks = _to_int(x.get("clicks"))
        orders = _to_int(x.get("attributed_orders"))
        sc = _to_int(x.get("spend_cents"))
        salec = _to_int(x.get("attributed_sales_cents"))
        spend_f = sc / 100.0
        sales_f = salec / 100.0
        acos_pct = (spend_f / sales_f * 100.0) if sales_f > 0 else None
        roas_v = (sales_f / spend_f) if spend_f > 0 else None
        ctr_pct = (clicks / imps * 100.0) if imps > 0 else None
        cpc_v = (spend_f / clicks) if clicks > 0 else None

        g = grp_agg[(cur, win)]
        g["impressions"] += imps
        g["clicks"] += clicks
        g["orders"] += orders
        g["spend_cents"] += sc
        g["sales_cents"] += salec
        g["rows"] += 1

        cname = _clean_str(x.get("campaign_name")) or f"Campaign-{x.get('campaign_id')}"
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
                "keyword": _clean_str(x.get("keyword_text")) or "待核实",
                "campaign_name": cname,
                "match_type": mtype,
                "currency": cur,
                "window": win,
                "impressions": imps,
                "clicks": clicks,
                "orders": orders,
                "spend": round(spend_f, 2),
                "sales": round(sales_f, 2),
                "ctr_pct": round(ctr_pct, 2) if ctr_pct is not None else None,
                "cpc": round(cpc_v, 2) if cpc_v is not None else None,
                "acos_pct": round(acos_pct, 2) if acos_pct is not None else None,
                "roas": round(roas_v, 2) if roas_v is not None else None,
            }
        )

    grouped_metrics: list[dict[str, Any]] = []
    for (cur, win), g in sorted(grp_agg.items()):
        sp = g["spend_cents"] / 100.0
        sa = g["sales_cents"] / 100.0
        grouped_metrics.append(
            {
                "currency": cur,
                "window": win,
                "site": "教学 ERP（多店聚合）",
                "rows": g["rows"],
                "impressions": g["impressions"],
                "clicks": g["clicks"],
                "orders": g["orders"],
                "spend": round(sp, 2),
                "sales": round(sa, 2),
                "ctr_pct": round(g["clicks"] / g["impressions"] * 100.0, 2) if g["impressions"] > 0 else None,
                "cpc": round(sp / g["clicks"], 2) if g["clicks"] > 0 else None,
                "acos_pct": round(sp / sa * 100.0, 2) if sa > 0 else None,
                "roas": round(sa / sp, 2) if sp > 0 else None,
            }
        )

    campaign_rows: list[dict[str, Any]] = []
    for (cname, mtype, cur, win), ca in sorted(camp_agg.items(), key=lambda kv: -kv[1]["spend_cents"]):
        sp = ca["spend_cents"] / 100.0
        sa = ca["sales_cents"] / 100.0
        acos_v = (sp / sa * 100.0) if sa > 0 else None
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
                "spend": round(sp, 2),
                "sales": round(sa, 2),
                "acos_pct": round(acos_v, 2) if acos_v is not None else None,
                "roas": round(sa / sp, 2) if sp > 0 else None,
                "rating": rating,
            }
        )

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
        "grouped_metrics": grouped_metrics,
        "campaign_rows": campaign_rows,
        "keyword_rows": keyword_rows,
    }
