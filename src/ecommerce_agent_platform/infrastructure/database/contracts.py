"""三期跨模块统一数据信封与校验契约（禁 float、禁混存、保时区 ISO 8601）。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

DATA_MODES = ("erp", "online", "import", "mock")
RESULT_STATUSES = ("ok", "pending_verification", "stop", "error")
COMPLETENESS_VALUES = ("complete", "partial", "missing")
ALLOWED_ERROR_DETAIL_CODES = frozenset({
    "erp_client_unconfigured",
    "erp_config_invalid",
    "erp_tls_untrusted",
    "erp_tls_hostname_mismatch",
    "erp_tls_verification_failed",
    "erp_timeout",
    "erp_network_error",
    "erp_auth_failed",
    "erp_permission_denied",
    "erp_response_error",
    "erp_forbidden_path",
    "erp_rate_limited",
    "erp_disabled",
    "erp_cert_unconfirmed",
    "erp_stale_cache",
})


def filter_error_detail_code(value: Any) -> str | None:
    """仅允许白名单内的稳定细分错误码透出，防止异常细节或凭据泄露。"""
    if type(value) is str and value in ALLOWED_ERROR_DETAIL_CODES:
        return value
    return None

ALLOWED_STANDARD_FILTERS = (
    "store_id",
    "sku_key",
    "warehouse_id",
    "start_date",
    "end_date",
    "limit",
    "offset",
)

# 这些字段在交换信封中禁止使用 Python float，必须使用十进制字符串或 Decimal。
_MONEY_FIELD_NAMES = frozenset(
    {
        "amount",
        "price",
        "unit_price",
        "cost",
        "unit_cost",
        "freight",
        "head_freight",
        "other_fee",
        "customs_price",
        "minimum_amount",
        "tax_rate",
    }
)


def normalize_dataset_name(dataset: str) -> str:
    """将 dataset 规范化为下划线小写名称（如 stock-balances → stock_balances）。"""
    if type(dataset) is not str or not dataset.strip():
        raise ValueError("dataset 必须为非空字符串")
    cleaned = dataset.strip().lstrip("/").replace("-", "_")
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    return cleaned.lower()


def validate_mode(mode: str) -> str:
    if type(mode) is not str or mode not in DATA_MODES:
        raise ValueError(f"非法数据模式 {mode!r}，仅允许：{', '.join(DATA_MODES)}")
    return mode


def normalize_filters(filters: Mapping[str, Any] | None) -> dict[str, Any]:
    """规范化过滤字典（严格保留 store_id / sku_key / warehouse_id 大小写与前导零）。"""
    if filters is None:
        return {}
    if not isinstance(filters, Mapping):
        raise ValueError("filters 必须为字典或 None")
    out: dict[str, Any] = {}
    for key, value in filters.items():
        if type(key) is not str or not key.strip():
            raise ValueError(f"filters 键名非法：{key!r}")
        if value is None:
            continue
        if key in ("store_id", "sku_key", "warehouse_id"):
            if type(value) is not str:
                raise ValueError(f"过滤项 {key} 必须为字符串以保留大小写与前导零（实际：{value!r}）")
            out[key] = value
        elif key in ("limit", "offset"):
            if type(value) is not int or value < 0:
                raise ValueError(f"过滤项 {key} 必须为非负整数（实际：{value!r}）")
            out[key] = value
        else:
            out[key] = value
    return out


def compute_filter_hash(filters: Mapping[str, Any]) -> str:
    """计算过滤参数的稳定 SHA-256 指纹（用于隔离不同筛选条件的缓存键）。"""
    canonical = json.dumps(filters, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def sanitize_envelope_value(value: Any, *, field_name: str = "") -> Any:
    """递归将 Decimal 转为十进制字符串；金额字段严格禁止 Python float。"""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"字段 {field_name or '<root>'} 包含非有限 Decimal")
        return format(value, "f")
    if isinstance(value, float):
        if field_name.lower() in _MONEY_FIELD_NAMES:
            raise ValueError(f"金额字段 {field_name} 禁止使用 float（须用 Decimal 或十进制字符串）")
        raise ValueError(f"交换信封禁止使用 float（字段 {field_name or '<root>'}），请改用十进制字符串或整数")
    if isinstance(value, Mapping):
        return {str(k): sanitize_envelope_value(v, field_name=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_envelope_value(v, field_name=field_name) for v in value]
    if isinstance(value, tuple):
        return [sanitize_envelope_value(v, field_name=field_name) for v in value]
    return value


def validate_iso_tz_or_none(updated_at: str | None) -> str | None:
    if updated_at is None:
        return None
    if type(updated_at) is not str or not updated_at.strip():
        raise ValueError("meta.updated_at 必须为带时区 ISO 8601 字符串或 None")
    text = updated_at.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"meta.updated_at 不是合法 ISO 8601：{updated_at!r}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"meta.updated_at 必须带时区偏移：{updated_at!r}")
    return updated_at.strip()


def make_envelope(
    *,
    status: str,
    data: Any,
    mode: str,
    source: str,
    updated_at: str | None = None,
    completeness: str = "complete",
    missing_fields: Sequence[str] = (),
    reason_code: str | None = None,
    message: str | None = None,
    error_detail_code: str | None = None,
    extra_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构建符合三期跨模块契约的标准返回信封。"""
    if status not in RESULT_STATUSES:
        raise ValueError(f"非法 status：{status!r}")
    valid_mode = validate_mode(mode)
    if completeness not in COMPLETENESS_VALUES:
        raise ValueError(f"非法 completeness：{completeness!r}")
    if type(source) is not str or not source.strip():
        raise ValueError("meta.source 必须为非空字符串")
    safe_detail = filter_error_detail_code(error_detail_code)

    meta: dict[str, Any] = {
        "mode": valid_mode,
        "source": source.strip(),
        "updated_at": validate_iso_tz_or_none(updated_at),
        "completeness": completeness,
        "is_mock": valid_mode == "mock",
        "missing_fields": [str(f) for f in missing_fields],
    }
    if safe_detail is not None:
        meta["error_detail_code"] = safe_detail
    if extra_meta:
        for k, v in extra_meta.items():
            if k not in meta:
                meta[str(k)] = sanitize_envelope_value(v, field_name=str(k))

    envelope = {
        "status": status,
        "data": sanitize_envelope_value(data),
        "meta": meta,
        "reason_code": reason_code,
        "message": message,
    }
    if safe_detail is not None:
        envelope["error_detail_code"] = safe_detail
    return envelope


def validate_envelope(envelope: Mapping[str, Any], *, expected_mode: str | None = None) -> dict[str, Any]:
    """严格校验返回信封结构、is_mock 与 mode 一致性及禁 float 规则。"""
    if not isinstance(envelope, Mapping):
        raise ValueError("信封必须为 dict")
    for req in ("status", "data", "meta", "reason_code", "message"):
        if req not in envelope:
            raise ValueError(f"信封缺少必填顶层字段：{req}")
    status = envelope["status"]
    if status not in RESULT_STATUSES:
        raise ValueError(f"信封 status 非法：{status!r}")
    meta = envelope["meta"]
    if not isinstance(meta, Mapping):
        raise ValueError("信封 meta 必须为 dict")
    mode = validate_mode(str(meta.get("mode", "")))
    if expected_mode is not None and mode != expected_mode:
        raise ValueError(f"数据模式不匹配：期望 {expected_mode!r}，实际为 {mode!r}（禁止混用模式）")
    if meta.get("is_mock") is not (mode == "mock"):
        raise ValueError(f"meta.is_mock 与 mode={mode!r} 不一致")
    if meta.get("completeness") not in COMPLETENESS_VALUES:
        raise ValueError(f"meta.completeness 非法：{meta.get('completeness')!r}")
    validate_iso_tz_or_none(meta.get("updated_at"))
    if not isinstance(meta.get("missing_fields"), list):
        raise ValueError("meta.missing_fields 必须为 list")
    sanitize_envelope_value(envelope["data"])
    return dict(envelope)
