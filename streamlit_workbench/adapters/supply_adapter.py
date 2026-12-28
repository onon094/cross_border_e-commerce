"""供应链与补货 ERP 只读适配层：桥接原仓库 ecommerce_agent_platform_04B9_UI。

严格原则：
- 全程 100% 只读，禁止任何 ERP 写入、创建采购单或审批回调；
- 复用本机已保存的 Windows DPAPI 加密凭据与证书指纹固定，绝不读取/打印明文密钥；
- 脱敏保护：过滤供应商联系人姓名与手机号（PII），仅展示业务对比字段；
- 缺字段保持 None，由前端统一展示「待核实」，绝不把「无库存记录」混同于「可用量为 0」。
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


def get_erp_env_status() -> dict[str, Any]:
    """返回脱敏后的 ERP 配置与缓存库就绪状态（严禁返回密钥/Token/AppId）。"""
    status: dict[str, Any] = {
        "repo_exists": BACKEND_SRC.is_dir(),
        "profile_loaded": False,
        "enabled": False,
        "base_url": None,
        "trust_mode": None,
        "sqlite_cache_exists": False,
        "error": None,
    }
    if not status["repo_exists"]:
        status["error"] = f"未找到原仓库：{BACKEND_SRC}"
        return status
    try:
        from ecommerce_agent_platform.infrastructure.erp.credential_store import (
            default_sqlite_cache_path,
            load_erp_profile,
        )

        status["sqlite_cache_exists"] = Path(default_sqlite_cache_path()).is_file()
        prof = load_erp_profile()
        if prof is not None:
            status["profile_loaded"] = True
            status["enabled"] = bool(prof.enabled)
            status["base_url"] = prof.base_url
            status["trust_mode"] = prof.trust_mode
    except Exception as exc:
        status["error"] = f"{type(exc).__name__}: {exc}"
    return status


def _to_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val).strip())
        return float(d) if d.is_finite() else None
    except Exception:
        return None


def _to_int_or_none(val: Any) -> int | None:
    f = _to_float_or_none(val)
    if f is None:
        return None
    return int(round(f))


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _fetch_all_pages(client: Any, dataset: str, max_total: int = 5000) -> tuple[list[dict[str, Any]], int | None]:
    """按 ErpReadOnlyClient 单次 max_pages<=10 限制分段拉取全部只读记录。"""
    out: list[dict[str, Any]] = []
    offset = 0
    total: int | None = None
    while offset < max_total:
        res = client.fetch_paginated(dataset, limit=100, offset=offset, max_pages=10, max_records=1000)
        batch = [x for x in (res.items or []) if isinstance(x, dict)]
        total = res.total
        if not batch:
            break
        out.extend(batch)
        offset += len(batch)
        if total is not None and offset >= total:
            break
        if len(batch) < 1000:
            break
    return out, total


def classify_quote_validity(q: dict[str, Any], today_iso: str | None = None) -> tuple[bool, str]:
    """判定单条教学 ERP 供应商报价当前是否有效。

    规则：
    - enabled 为 False 或 status 含 disabled/停用 -> (False, "已停用")
    - status 含 expired/过期 或 valid_to < today -> (False, "已过期")
    - valid_from > today -> (False, "未生效")
    - unit_price 为空 -> (False, "缺单价")
    - 其余且 status 含 effective（或未标禁用）-> (True, "生效中")
    """
    today_s = (today_iso or datetime.now().strftime("%Y-%m-%d"))[:10]
    st_raw = str(q.get("status") or "").strip().lower()
    if q.get("enabled") is False or any(k in st_raw for k in ("disabled", "inactive", "停用", "作废", "失效")):
        return False, "已停用"
    vf = q.get("valid_from")
    vt = q.get("valid_to")
    if any(k in st_raw for k in ("expired", "过期")):
        return False, "已过期"
    if vt and len(str(vt)) >= 10 and str(vt)[:10] < today_s:
        return False, "已过期"
    if vf and len(str(vf)) >= 10 and str(vf)[:10] > today_s:
        return False, "未生效"
    if q.get("unit_price") is None:
        return False, "缺单价"
    if st_raw and st_raw not in {"effective", "active", "生效", "有效"}:
        return False, f"待核实({q.get('status')})"
    return True, "生效中"


def fetch_erp_supply_snapshot(timeout_seconds: float = 12.0, low_stock_threshold: int = 50) -> dict[str, Any]:
    """从教学 ERP 只读拉取商品、库存、供应商与报价，按精确 SKU 聚合（保留分仓/分店明细）。"""
    from ecommerce_agent_platform.infrastructure.erp.credential_store import load_erp_profile
    from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient

    t0 = time.perf_counter()
    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    prof = load_erp_profile()
    if prof is None or not prof.enabled:
        return {
            "ok": False,
            "error": "未检测到已启用的 ERP 加密配置（erp_credentials.dpapi）。",
            "fetched_at": fetched_at,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "meta": {},
            "errors": {},
            "products": [],
            "inv_by_sku": {},
            "quotes_by_sku": {},
            "suppliers_by_code": {},
            "categories": [],
        }

    client = ErpReadOnlyClient(
        auth_config=prof.to_auth_config(),
        ca_bundle=prof.ca_bundle,
        pinned_cert_sha256=prof.confirmed_cert_sha256,
        tenant_id=prof.tenant_id,
        timeout_seconds=timeout_seconds,
    )

    raw_data: dict[str, list[dict[str, Any]]] = {}
    meta: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    for ds, max_tot in (
        ("products", 3000),
        ("inventory", 5000),
        ("suppliers", 1000),
        ("supplier_quotes", 4000),
    ):
        ts = time.perf_counter()
        try:
            items, tot = _fetch_all_pages(client, ds, max_total=max_tot)
            raw_data[ds] = items
            meta[ds] = {
                "count": len(items),
                "total": tot,
                "complete": (tot is None or len(items) >= tot),
                "elapsed_ms": int((time.perf_counter() - ts) * 1000),
            }
        except Exception as exc:
            raw_data[ds] = []
            meta[ds] = {
                "count": 0,
                "total": None,
                "complete": False,
                "elapsed_ms": int((time.perf_counter() - ts) * 1000),
            }
            errors[ds] = f"{type(exc).__name__}: {exc}"

    # 供应商索引（严格剔除 phone / contact 等 PII 字段）
    suppliers_by_code: dict[str, dict[str, Any]] = {}
    suppliers_by_name: dict[str, dict[str, Any]] = {}
    for s in raw_data["suppliers"]:
        code = _clean_str(s.get("supplier_code")) or ""
        name = _clean_str(s.get("name")) or ""
        clean_sup = {
            "supplier_code": code or None,
            "name": name or None,
            "level": _clean_str(s.get("level")),
            "status_text": _clean_str(s.get("status_text")),
        }
        if code:
            suppliers_by_code[code] = clean_sup
        if name:
            suppliers_by_name[name] = clean_sup

    # 库存明细按精确 SKU 分组（保留仓库与店铺归属，禁止静默混并展示）
    inv_rows_by_sku: dict[str, list[dict[str, Any]]] = defaultdict(list)
    inv_agg: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"qty": 0, "avail": 0, "reserved": 0, "whs": set(), "stores": set(), "rows": 0}
    )
    for r in raw_data["inventory"]:
        sku = _clean_str(r.get("sku"))
        if not sku:
            continue
        qty = _to_int_or_none(r.get("quantity"))
        avail = _to_int_or_none(r.get("available"))
        reserved = (qty - avail) if (qty is not None and avail is not None) else None
        wh = _clean_str(r.get("warehouse_name"))
        store = _clean_str(r.get("store_name"))
        inv_rows_by_sku[sku].append(
            {
                "warehouse_name": wh,
                "store_name": store,
                "batch_no": _clean_str(r.get("batch_no")),
                "quantity": qty,
                "available": avail,
                "reserved": reserved,
                "updated_at": _clean_str(r.get("updated_at")),
            }
        )
        agg = inv_agg[sku]
        agg["qty"] += qty or 0
        agg["avail"] += avail or 0
        agg["reserved"] += max(0, reserved or 0)
        if wh:
            agg["whs"].add(wh)
        if store:
            agg["stores"].add(store)
        agg["rows"] += 1

    # 报价明细按精确 SKU 分组，合并供应商等级（不含 PII），并严格标注有效性
    today_iso = datetime.now().strftime("%Y-%m-%d")
    quotes_by_sku: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for q in raw_data["supplier_quotes"]:
        sku = _clean_str(q.get("sku"))
        if not sku:
            continue
        sup_code = _clean_str(q.get("supplier_code"))
        sup_name = _clean_str(q.get("supplier_name"))
        sup_info = suppliers_by_code.get(sup_code or "") or suppliers_by_name.get(sup_name or "") or {}
        price = _to_float_or_none(q.get("unit_price"))
        item = {
            "quote_no": _clean_str(q.get("quote_no")),
            "supplier_code": sup_code,
            "supplier_name": sup_name,
            "supplier_level": sup_info.get("level"),
            "supplier_status": sup_info.get("status_text"),
            "currency": _clean_str(q.get("currency")),
            "unit_price": price,
            "moq": _to_int_or_none(q.get("minimum_quantity")),
            "minimum_amount": _to_float_or_none(q.get("minimum_amount")),
            "lead_days": _to_int_or_none(q.get("lead_days")),
            "valid_from": _clean_str(q.get("valid_from")),
            "valid_to": _clean_str(q.get("valid_to")),
            "enabled": q.get("enabled"),
            "status": _clean_str(q.get("status")),
        }
        is_eff, eff_label = classify_quote_validity(item, today_iso)
        item["is_effective"] = is_eff
        item["validity_label"] = eff_label
        quotes_by_sku[sku].append(item)
    for sku in quotes_by_sku:
        # 生效报价排最前，其次按单价升序
        quotes_by_sku[sku].sort(key=lambda x: (not x["is_effective"], x["unit_price"] is None, x["unit_price"] or 0.0))

    # 组装商品主列表（同时兼容仅存在于库存/报价表但不在商品表的孤儿 SKU？优先主商品表）
    seen_skus: set[str] = set()
    products: list[dict[str, Any]] = []
    categories: set[str] = set()

    def _classify_stock(has_rec: bool, avail: int | None) -> str:
        if not has_rec or avail is None:
            return "无库存记录"
        if avail <= 0:
            return "缺货"
        if avail <= low_stock_threshold:
            return "低库存"
        return "有货"

    for p in raw_data["products"]:
        sku = _clean_str(p.get("sku"))
        if not sku or sku in seen_skus:
            continue
        seen_skus.add(sku)
        cat = _clean_str(p.get("category"))
        if cat:
            categories.add(cat)
        has_inv = sku in inv_agg
        agg = inv_agg.get(sku)
        qs = quotes_by_sku.get(sku, [])
        eff_qs = [q for q in qs if q["is_effective"]]
        # 仅生效报价参与最低价、交期与比价统计！
        eff_cur_set = sorted({q["currency"] for q in eff_qs if q["currency"]})
        low_q = eff_qs[0] if (eff_qs and len(eff_cur_set) == 1) else (eff_qs[0] if eff_qs else None)
        if len(eff_cur_set) > 1:
            low_q = None  # 混币种禁止自动取最低价
        sup_names_all = {q["supplier_name"] for q in qs if q["supplier_name"]}
        sup_names_eff = {q["supplier_name"] for q in eff_qs if q["supplier_name"]}

        products.append(
            {
                "sku": sku,
                "name": _clean_str(p.get("name")),
                "category": cat,
                "brand": _clean_str(p.get("brand")),
                "status": _clean_str(p.get("status")),
                "price": _to_float_or_none(p.get("price")),
                "cost": _to_float_or_none(p.get("cost")),
                "unit": _clean_str(p.get("unit")) or "件",
                "supplier_name": _clean_str(p.get("supplier_name")),
                "moq": _to_int_or_none(p.get("moq")),
                "procurement_lead_days": _to_int_or_none(p.get("procurement_lead_days")),
                "has_inv_record": has_inv,
                "total_qty": agg["qty"] if agg else None,
                "available_qty": agg["avail"] if agg else None,
                "reserved_qty": agg["reserved"] if agg else None,
                "warehouses": sorted(agg["whs"]) if agg else [],
                "stores": sorted(agg["stores"]) if agg else [],
                "inv_record_count": agg["rows"] if agg else 0,
                "stock_status": _classify_stock(has_inv, agg["avail"] if agg else None),
                "quote_count": len(qs),
                "effective_quote_count": len(eff_qs),
                "quote_supplier_count": len(sup_names_all),
                "effective_supplier_count": len(sup_names_eff),
                "quote_currencies": eff_cur_set,
                "lowest_quote_price": low_q["unit_price"] if low_q else None,
                "lowest_quote_currency": low_q["currency"] if low_q else None,
                "lowest_quote_supplier": low_q["supplier_name"] if low_q else None,
                "lowest_quote_lead_days": low_q["lead_days"] if low_q else None,
            }
        )

    return {
        "ok": bool(raw_data["products"] or raw_data["inventory"]),
        "error": "; ".join(f"{k}: {v}" for k, v in errors.items()) if errors and not raw_data["products"] else None,
        "fetched_at": fetched_at,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "base_url": prof.base_url,
        "meta": meta,
        "errors": errors,
        "products": products,
        "inv_by_sku": dict(inv_rows_by_sku),
        "quotes_by_sku": dict(quotes_by_sku),
        "suppliers_by_code": suppliers_by_code,
        "categories": sorted(categories),
    }


def recompute_stock_statuses(products: list[dict[str, Any]], low_stock_threshold: int) -> list[dict[str, Any]]:
    """按用户调整的低库存阈值实时重算状态标签（不重新请求 ERP）。"""
    out = []
    for p in products:
        if not p["has_inv_record"] or p["available_qty"] is None:
            st = "无库存记录"
        elif p["available_qty"] <= 0:
            st = "缺货"
        elif p["available_qty"] <= low_stock_threshold:
            st = "低库存"
        else:
            st = "有货"
        out.append({**p, "stock_status": st})
    return out
