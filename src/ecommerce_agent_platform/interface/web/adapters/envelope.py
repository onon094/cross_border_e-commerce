"""共享数据信封：status / data / meta / reason_code / message。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

STATUSES = frozenset({"ok", "pending_verification", "stop", "error"})
COMPLETENESS = frozenset({"complete", "partial", "missing"})
MODES = frozenset({"erp", "online", "import", "mock"})
ERP_LABEL = "教学 ERP"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def envelope(
    *,
    status: str,
    data: Any = None,
    mode: str,
    source: str,
    updated_at: str | None = None,
    completeness: str = "complete",
    is_mock: bool = False,
    missing_fields: list[str] | None = None,
    reason_code: str | None = None,
    message: str | None = None,
    error_detail_code: str | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status not in STATUSES:
        raise ValueError(f"非法 status: {status}")
    if completeness not in COMPLETENESS:
        raise ValueError(f"非法 completeness: {completeness}")
    if mode not in MODES:
        raise ValueError(f"非法 mode: {mode}")
    meta = {
        "mode": mode,
        "source": source,
        "updated_at": updated_at,
        "completeness": completeness,
        "is_mock": bool(is_mock),
        "missing_fields": list(missing_fields or []),
    }
    if error_detail_code:
        meta["error_detail_code"] = error_detail_code
    if extra_meta:
        meta.update(extra_meta)
    if mode == "erp":
        meta.setdefault("erp_label", ERP_LABEL)
    if mode == "mock":
        meta["is_mock"] = True
    payload = {
        "status": status,
        "data": [] if data is None else data,
        "meta": meta,
        "reason_code": reason_code,
        "message": message,
    }
    if error_detail_code:
        payload["error_detail_code"] = error_detail_code
    return payload


def error_envelope(
    *,
    mode: str,
    source: str,
    message: str,
    reason_code: str,
    error_detail_code: str | None = None,
    missing_fields: list[str] | None = None,
    completeness: str = "missing",
) -> dict[str, Any]:
    return envelope(
        status="error",
        data=[],
        mode=mode,
        source=source,
        updated_at=None,
        completeness=completeness,
        is_mock=mode == "mock",
        missing_fields=missing_fields,
        reason_code=reason_code,
        error_detail_code=error_detail_code,
        message=message,
    )


def stop_envelope(
    *,
    mode: str,
    source: str,
    message: str,
    reason_code: str,
    data: Any = None,
    missing_fields: list[str] | None = None,
    completeness: str = "partial",
    updated_at: str | None = None,
    is_mock: bool = False,
) -> dict[str, Any]:
    return envelope(
        status="stop",
        data=[] if data is None else data,
        mode=mode,
        source=source,
        updated_at=updated_at,
        completeness=completeness,
        is_mock=is_mock or mode == "mock",
        missing_fields=missing_fields,
        reason_code=reason_code,
        message=message,
    )
