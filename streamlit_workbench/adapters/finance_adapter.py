"""利润与对账 — 教学 ERP（只读）适配层：桥接原仓库 ecommerce_agent_platform_04B9_UI。

严格原则：
- 全程 100% 只读，禁止任何财务写入、核销或远程审批；
- 复用本机 DPAPI 加密凭据与证书固定，绝不打印或返回密钥/Token；
- 脱敏保护：销售方向商业发票的个人客户姓名统一脱敏为「客户（已脱敏）」；
- 分币种展示：严禁将 CNY 与 USD 金额直接相加；
- 明确记录教学 ERP 缺失接口（结算账单、FBA 费用、AR 全量、SKU 级净利）。
"""

from __future__ import annotations

import os
import sys
import time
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


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def fetch_erp_finance_snapshot(timeout_seconds: float = 12.0) -> dict[str, Any]:
    """只读拉取教学 ERP 销售汇总、广告汇总、汇率、商业发票与应付账款。"""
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
    sales_metrics: list[list[str]] = []
    sales_rows: list[dict[str, Any]] = []
    sales_source_count: int | None = None

    ad_metrics: list[list[str]] = []
    ad_rows: list[dict[str, Any]] = []
    ad_source_count: int | None = None

    fx_rate: float | None = None
    fx_date: str | None = None
    fx_reason: str | None = None

    ap_rows: list[dict[str, Any]] = []
    ap_total: int | None = None

    inv_rows: list[dict[str, Any]] = []
    inv_total: int | None = None

    # 1. sales-report
    try:
        sr = client.get_json("/api/v1/sales-report")
        if isinstance(sr, dict):
            sales_source_count = sr.get("source_count")
            sales_metrics = [list(map(str, m)) for m in (sr.get("metrics") or [])]
            for r in ((sr.get("summary") or {}).get("rows") or []):
                if isinstance(r, (list, tuple)) and len(r) >= 4:
                    period_raw = str(r[0])
                    if "·" in period_raw:
                        dt_part, cur_part = [x.strip() for x in period_raw.split("·", 1)]
                    else:
                        dt_part, cur_part = period_raw, "待核实"
                    sales_rows.append(
                        {
                            "period": dt_part,
                            "currency": cur_part,
                            "orders": r[1],
                            "net_sales": _to_float_or_none(r[2]),
                            "stores": _clean_str(r[3]),
                        }
                    )
    except Exception as exc:
        errors["sales_report"] = f"{type(exc).__name__}: {exc}"

    # 2. ad-report
    try:
        ar = client.get_json("/api/v1/ad-report")
        if isinstance(ar, dict):
            ad_source_count = ar.get("source_count")
            ad_metrics = [list(map(str, m)) for m in (ar.get("metrics") or [])]
            for r in ((ar.get("summary") or {}).get("rows") or []):
                if isinstance(r, (list, tuple)) and len(r) >= 4:
                    ad_rows.append(
                        {
                            "period": str(r[0]),
                            "records": r[1],
                            "ad_sales_usd": _to_float_or_none(r[2]),
                            "stores": _clean_str(r[3]),
                        }
                    )
    except Exception as exc:
        errors["ad_report"] = f"{type(exc).__name__}: {exc}"

    # 3. exchange-rates
    try:
        fx = client.get_json("/api/v1/exchange-rates")
        items = fx.get("items") if isinstance(fx, dict) else []
        if items:
            first = items[0]
            fx_rate = _to_float_or_none(first.get("rate"))
            fx_date = _clean_str(first.get("effective_date"))
            fx_reason = _clean_str(first.get("reason"))
    except Exception as exc:
        errors["exchange_rates"] = f"{type(exc).__name__}: {exc}"

    # 4. accounts-payable（读取最近 200 条用于展示 + 记录真实总量，避免拖慢首屏）
    try:
        ap_res = client.fetch_paginated("accounts_payable", limit=100, offset=0, max_pages=2, max_records=200)
        ap_total = ap_res.total
        for x in (ap_res.items or []):
            if not isinstance(x, dict):
                continue
            ap_rows.append(
                {
                    "order_sn": _clean_str(x.get("order_sn")),
                    "counterparty": _clean_str(x.get("counterparty")),
                    "currency": _clean_str(x.get("currency")),
                    "ordered_amount": _to_float_or_none(x.get("ordered_amount")),
                    "due_amount": _to_float_or_none(x.get("due_amount")),
                    "recorded_paid": _to_float_or_none(x.get("recorded_paid")),
                    "balance": _to_float_or_none(x.get("balance")),
                    "evidence_status": _clean_str(x.get("evidence_status")),
                    "order_status": _clean_str(x.get("order_status")),
                }
            )
    except Exception as exc:
        errors["accounts_payable"] = f"{type(exc).__name__}: {exc}"

    # 5. commercial-invoices（销售方向个人姓名严格脱敏）
    try:
        inv_res = client.fetch_paginated("commercial_invoices", limit=100, offset=0, max_pages=2, max_records=200)
        inv_total = inv_res.total
        for x in (inv_res.items or []):
            if not isinstance(x, dict):
                continue
            direction = _clean_str(x.get("direction"))
            raw_party = _clean_str(x.get("counterparty_name"))
            safe_party = "客户（已脱敏）" if direction == "sales" else raw_party
            inv_rows.append(
                {
                    "invoice_no": _clean_str(x.get("invoice_no")),
                    "direction": direction,
                    "source_order_no": _clean_str(x.get("source_order_no")),
                    "counterparty": safe_party,
                    "currency": _clean_str(x.get("currency")),
                    "issue_date": _clean_str(x.get("issue_date")),
                    "amount": _to_float_or_none(x.get("amount")),
                    "status": _clean_str(x.get("status")),
                }
            )
    except Exception as exc:
        errors["commercial_invoices"] = f"{type(exc).__name__}: {exc}"

    return {
        "ok": bool(sales_metrics or ad_metrics or ap_rows or inv_rows),
        "error": "; ".join(f"{k}: {v}" for k, v in errors.items()) if errors and not sales_metrics else None,
        "fetched_at": fetched_at,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "errors": errors,
        "sales_source_count": sales_source_count,
        "sales_metrics": sales_metrics,
        "sales_rows": sales_rows,
        "ad_source_count": ad_source_count,
        "ad_metrics": ad_metrics,
        "ad_rows": ad_rows,
        "fx_rate": fx_rate,
        "fx_date": fx_date,
        "fx_reason": fx_reason,
        "ap_rows": ap_rows,
        "ap_total": ap_total,
        "inv_rows": inv_rows,
        "inv_total": inv_total,
    }
