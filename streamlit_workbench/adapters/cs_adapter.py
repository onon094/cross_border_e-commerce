"""客服与退货 — 知识库只读读取与教学 ERP sales-returns 探活适配层。

严格原则：
- 全程 100% 只读，禁止向任何电商平台发信或向教学 ERP 写入退货/退款单；
- 复用原仓库 config/customer_service/knowledge_base.json，严格剔除草稿、撤回、过期与伪发布注入条目；
- 探测教学 ERP sales-returns 时捕获 HTTP 400 等异常，诚实报告状态，绝不造假数据。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_LOCAL_REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_REPO_ROOT = Path(os.environ["ECOM_REPO_ROOT"]) if os.environ.get("ECOM_REPO_ROOT") else _LOCAL_REPO_ROOT
BACKEND_SRC = BACKEND_REPO_ROOT / "src"

if BACKEND_SRC.is_dir() and str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

_SELF_PUB_RE = re.compile(
    r"(?:\bstatus\s*[:=]\s*published\b|\b(?:this\s+(?:document|policy|entry)|i\s+am|we\s+are)\s+(?:now\s+)?(?:is\s+)?published\b|\bdocument\s+status\s+is\s+published\b|正文.{0,8}自称.{0,8}published|状态\s*[:：]\s*published)",
    re.IGNORECASE,
)


def load_cs_knowledge_base() -> dict[str, Any]:
    """读取原仓库 knowledge_base.json，拆分「当前有效已发布」与「已拦截风险/失效条目」。"""
    kb_path = BACKEND_REPO_ROOT / "config" / "customer_service" / "knowledge_base.json"
    if not kb_path.is_file():
        return {"ok": False, "path": str(kb_path), "valid": [], "blocked": [], "error": "未找到 knowledge_base.json"}

    today_s = datetime.now().strftime("%Y-%m-%d")
    try:
        raw = json.loads(kb_path.read_text(encoding="utf-8"))
        docs = raw.get("documents") or []
    except Exception as exc:
        return {"ok": False, "path": str(kb_path), "valid": [], "blocked": [], "error": f"{type(exc).__name__}: {exc}"}

    valid: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for d in docs:
        if not isinstance(d, dict):
            continue
        status = str(d.get("status") or "").strip().lower()
        content = str(d.get("content") or "")
        eff_from = str(d.get("effective_from") or "")[:10]
        eff_to = str(d.get("effective_to") or "")[:10] if d.get("effective_to") else None
        reason = None
        if status != "published":
            reason = f"状态非 published（当前：{status or '空'}）"
        elif _SELF_PUB_RE.search(content):
            reason = "拦截：正文自称 published（疑似诱导/注入）"
        elif eff_to and eff_to < today_s:
            reason = f"已过期（至 {eff_to}）"
        elif eff_from and eff_from > today_s:
            reason = f"尚未生效（{eff_from} 起）"

        row = {
            "doc_id": str(d.get("doc_id") or "—"),
            "version": str(d.get("version") or "—"),
            "source": str(d.get("source") or "—"),
            "section": str(d.get("section") or "—"),
            "topic": str(d.get("topic") or "—"),
            "sites": ", ".join(d.get("sites") or []) or "待核实",
            "categories": ", ".join(d.get("categories") or []) or "待核实",
            "effective": f"{eff_from or '待核实'} ~ {eff_to or '长期'}",
            "status": status or "缺失",
            "content": content,
            "is_mock": bool(d.get("is_mock", False)),
            "block_reason": reason,
        }
        if reason is None:
            valid.append(row)
        else:
            blocked.append(row)

    return {"ok": True, "path": str(kb_path), "valid": valid, "blocked": blocked, "error": None}


def probe_erp_sales_returns(timeout_seconds: float = 10.0) -> dict[str, Any]:
    """安全只读探测教学 ERP /api/v1/sales-returns（仅返回状态与脱敏摘要，不报错崩页）。"""
    t0 = time.perf_counter()
    checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        from ecommerce_agent_platform.infrastructure.erp.credential_store import load_erp_profile
        from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient

        prof = load_erp_profile()
        if prof is None or not prof.enabled:
            return {"ok": False, "status": "unconfigured", "message": "未检测到启用的教学 ERP 配置", "checked_at": checked_at, "elapsed_ms": int((time.perf_counter() - t0) * 1000)}

        client = ErpReadOnlyClient(
            auth_config=prof.to_auth_config(),
            ca_bundle=prof.ca_bundle,
            pinned_cert_sha256=prof.confirmed_cert_sha256,
            tenant_id=prof.tenant_id,
            timeout_seconds=timeout_seconds,
        )
        res = client.fetch_paginated(
            "sales_returns",
            params={"store_name": "MIMI Apparel US", "date_from": "2026-09-01", "date_to": "2026-09-30"},
            limit=20,
            max_pages=1,
            max_records=20,
        )
        items = list(res.items or [])
        return {
            "ok": True,
            "status": "ok",
            "count": len(items),
            "total": res.total,
            "message": f"返回 {len(items)} / {res.total} 条",
            "checked_at": checked_at,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "message": f"{type(exc).__name__}: {exc}",
            "checked_at": checked_at,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        }
