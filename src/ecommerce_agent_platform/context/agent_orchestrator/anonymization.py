"""Buyer-data anonymization that preserves explicitly labeled business identifiers."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from ecommerce_agent_platform.context.customer_service.application.privacy import redact_pii


_IDENTIFIER = re.compile(
    r"(?i)\b(?:SKU|ASIN|ticket(?:\s+id)?|order(?:\s+id)?|record(?:\s+id)?|seller\s+sku|ID)\s*[:：#-]?\s*[A-Z0-9][A-Z0-9_-]{2,}\b"
)
_ISO_DATETIME = re.compile(
    r"(?<![A-Za-z0-9.+-])"
    r"(?P<y>\d{4})-(?P<m>0[1-9]|1[0-2])-(?P<d>0[1-9]|[12]\d|3[01])"
    r"[T ](?P<hh>[01]\d|2[0-3]):(?P<mm>[0-5]\d)"
    r"(?::(?P<ss>[0-5]\d)(?:\.\d+)?)?"
    r"(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d|\s*UTC)?"
    r"(?![A-Za-z0-9_-])"
)
_ISO_DATE = re.compile(
    r"(?<![A-Za-z0-9.+_-])"
    r"(?P<y>\d{4})-(?P<m>0[1-9]|1[0-2])-(?P<d>0[1-9]|[12]\d|3[01])"
    r"(?![A-Za-z0-9.+_-])"
)
_SINGLE_DOT_DECIMAL = re.compile(
    r"(?<![A-Za-z0-9.+_-])-?\d+\.\d+(?![A-Za-z0-9.+_-])"
)
_EMAIL = re.compile(
    r"(?i)(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_-])"
)
_PHONE_SPAN = re.compile(
    r"(?<![A-Za-z0-9_])(?:\(\d{2,4}\)\s*|\+?\d)[\d .()\-]{6,}\d(?![A-Za-z0-9_])"
)
_PHONE_PREFIX_LABEL = re.compile(
    r"(?:联系电话|手机号|手机|电话|座机|传真|tel|phone|mobile|call|fax)\s*(?:[:：]|是)?\s*$",
    re.IGNORECASE,
)
_CN_DOT_MOBILE = re.compile(r"^1[3-9]\d\.\d{8}$")
_STRUCTURED_DATE_KEYS = frozenset({
    "as_of",
    "date",
    "listed_on",
    "target_arrival_date",
    "estimated_arrival_date",
    "available_date",
    "period_start",
    "period_end",
    "sales_window_start_date",
    "sales_window_end_date",
    "valid_from",
    "valid_to",
})
_STRUCTURED_DATETIME_KEYS = frozenset({
    "updated_at",
    "created_at",
    "collected_at",
    "generated_at",
    "decided_at",
    "timestamp",
    "order_time",
    "cached_at",
})
_STRUCTURED_DECIMAL_KEYS = frozenset({
    "contribution_margin",
    "margin_rate",
    "acos",
    "roas",
    "ctr",
    "cvr",
    "growth_rate",
    "rate",
    "ratio",
    "fx_rate",
    "tax_rate",
})


def _is_valid_calendar_date(text: str) -> bool:
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return False
    return 1900 <= parsed.year <= 2100


def _is_valid_iso_datetime(text: str) -> bool:
    normalized = text.strip()
    if normalized.endswith(" UTC"):
        normalized = normalized[:-4] + "+00:00"
    elif normalized.endswith("UTC"):
        normalized = normalized[:-3] + "+00:00"
    elif normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    normalized = normalized.replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return 1900 <= parsed.year <= 2100


def _is_valid_finite_decimal(text: str) -> bool:
    stripped = text.strip()
    if not stripped or not _SINGLE_DOT_DECIMAL.fullmatch(stripped):
        return False
    try:
        return Decimal(stripped).is_finite()
    except InvalidOperation:
        return False


def _is_structured_safe_value(field_key: str | None, value: str) -> bool:
    """结构化字段仅在值严格匹配日期、时间戳或有限小数时跳过电话正则误伤。"""
    if not field_key:
        return False
    low = field_key.lower()
    stripped = value.strip()
    if low in _STRUCTURED_DATE_KEYS and _is_valid_calendar_date(stripped):
        return True
    if low in _STRUCTURED_DATETIME_KEYS and _is_valid_iso_datetime(stripped):
        return True
    if low in _STRUCTURED_DECIMAL_KEYS and _is_valid_finite_decimal(stripped):
        return True
    return False
_JP_PREFECTURE = r"(?:北海道|東京都|京都府|大阪府|[\u4e00-\u9fffぁ-んァ-ヶ]{2,3}県)"
_ADDRESS_FIELD = re.compile(
    r"(?P<label>shipping\s+address|delivery\s+address|recipient\s+address|postal\s+address|address|住所(?:地)?|所在地|配送先(?:住所)?|お届け先(?:住所)?|届け先|宛先|送付先|配達先|納品先|受取先|郵便番号)"
    r"(?P<separator>\s*(?:は|が|[:：=])\s*)"
    r"(?P<value>[^\n。.!?！？;；]+)",
    re.IGNORECASE,
)
_JP_POSTAL_SEGMENT = re.compile(
    r"(?:〒\s*\d{3}[-－ー]?\d{4}|\d{3}[-－ー]\d{4})[^\n。.!?！？;；]*"
)
_JP_PREFECTURE_SEGMENT = re.compile(rf"{_JP_PREFECTURE}[^\n。.!?！？;；]*")
_JP_LOCALITY_ADDRESS = re.compile(
    r"[\u3041-\u3096\u30A1-\u30FA\u4E00-\u9FFF々ー]{2,20}(?:市|区|町|村|郡)"
    r"[^\n、，。.!?！？;；]{0,40}"
    r"(?:\d{1,4}\s*丁目|\d{1,4}\s*番地?|\d{1,4}\s*号|\d{1,4}[-－−]\d{1,4}(?:[-－−]\d{1,4})?)"
)
_JP_BLOCK_ADDRESS = re.compile(r"\d{1,4}\s*丁目\s*\d{1,4}\s*番(?:地)?(?:\s*\d{1,4}\s*号)?")
_US_ADDRESS_LIKE = re.compile(
    r"\b\d{1,6}\s+[A-Za-z0-9.'-]+(?:\s+[A-Za-z0-9.'-]+){0,5}\s+"
    r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Drive|Dr\.?|Lane|Ln\.?|Boulevard|Blvd\.?)\b",
    re.IGNORECASE,
)


class AddressRedactionRequired(ValueError):
    """Raised when address-like text remains after conservative redaction."""


def _is_safe_phone_span(span: str, *, prefix: str = "") -> bool:
    """仅当整段号码跨度未紧跟电话标签、非点分手机号，且每段均为合法日期或单点小数时才豁免。"""
    if _PHONE_PREFIX_LABEL.search(prefix):
        return False
    tokens = span.split()
    if not tokens:
        return False
    for token in tokens:
        if _ISO_DATE.fullmatch(token) and _is_valid_calendar_date(token):
            continue
        if _CN_DOT_MOBILE.fullmatch(token):
            return False
        if _is_valid_finite_decimal(token):
            continue
        return False
    return True


_REDACTION_PLACEHOLDERS: tuple[str, ...] = (
    "[已隐去电话]",
    "[电话已遮蔽]",
    "[已隐去邮箱]",
    "[已隐去地址]",
    "[邮箱已遮蔽]",
    "[地址已遮蔽]",
)


def contains_redaction_placeholder(value: Any) -> bool:
    """检查编号或文本中是否混入脱敏占位符，防止改写后的编号继续参与查询。"""
    if not isinstance(value, str) or not value:
        return False
    return any(marker in value for marker in _REDACTION_PLACEHOLDERS)


class SkuAliasSession:
    """按会话维护的本地目录 SKU 精确匹配可逆占位符表（绝不对未知编号放行免检）。"""

    def __init__(self, known_skus: Any = ()) -> None:
        self._known_skus: set[str] = set()
        self._sku_to_alias: dict[str, str] = {}
        self._alias_to_sku: dict[str, str] = {}
        self._counter = 0
        self.update_known_skus(known_skus)

    def update_known_skus(self, known_skus: Any) -> None:
        for raw in known_skus or ():
            if isinstance(raw, str):
                sku = raw.strip()
                if sku and not contains_redaction_placeholder(sku):
                    self._known_skus.add(sku)

    def _alias_for(self, sku: str) -> str:
        existing = self._sku_to_alias.get(sku)
        if existing is not None:
            return existing
        self._counter += 1
        alias = f"SKU_REF_{self._counter:03d}"
        self._sku_to_alias[sku] = alias
        self._alias_to_sku[alias] = sku
        return alias

    def shield_text(self, text: str) -> str:
        """仅对本地目录精确匹配的 SKU 做边界安全的占位符替换（含数字易误伤时启用）。"""
        if not text or not self._known_skus:
            return text
        candidates = sorted(
            (sku for sku in self._known_skus if sku in text and anonymize_text(sku) != sku),
            key=lambda item: (-len(item), item),
        )
        if not candidates:
            return text
        result = text
        for sku in candidates:
            pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(sku)}(?![A-Za-z0-9_-])")
            if pattern.search(result):
                alias = self._alias_for(sku)
                result = pattern.sub(alias, result)
        return result

    def restore_text(self, text: str) -> str:
        """仅把本会话由本地目录签发的临时标识还原为原精确 SKU。"""
        if not text or not self._alias_to_sku:
            return text
        result = text
        for alias in sorted(self._alias_to_sku, key=lambda item: (-len(item), item)):
            pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])")
            result = pattern.sub(lambda _m, target=self._alias_to_sku[alias]: target, result)
        return result

    def restore_tree(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.restore_text(value)
        if isinstance(value, list):
            return [self.restore_tree(item) for item in value]
        if isinstance(value, tuple):
            return [self.restore_tree(item) for item in value]
        if isinstance(value, dict):
            return {
                self.restore_text(str(key)): self.restore_tree(item)
                for key, item in value.items()
            }
        return value


def anonymize_text(text: str, *, sku_alias_session: SkuAliasSession | None = None) -> str:
    """Redact contact details and recognized address forms, preserving labeled IDs."""
    if not isinstance(text, str):
        raise TypeError("anonymize_text 只接受字符串")
    protected: list[str] = []

    def hold(match: re.Match[str]) -> str:
        protected.append(match.group(0))
        return f"AGENTCHATIDENTIFIER{len(protected) - 1}TOKEN"

    def hold_datetime(match: re.Match[str]) -> str:
        candidate = match.group(0)
        return hold(match) if _is_valid_iso_datetime(candidate) else candidate

    def handle_phone_span(match: re.Match[str]) -> str:
        # 必须按完整候选跨度与前导标签判定，严禁把号码内部片段豁免为小数
        prefix = match.string[max(0, match.start() - 24):match.start()]
        return hold(match) if _is_safe_phone_span(match.group(0), prefix=prefix) else "[已隐去电话]"

    value = sku_alias_session.shield_text(text) if sku_alias_session is not None else text
    value = _IDENTIFIER.sub(hold, value)
    value = _EMAIL.sub("[已隐去邮箱]", value)
    value = _ISO_DATETIME.sub(hold_datetime, value)
    value = _PHONE_SPAN.sub(handle_phone_span, value)
    value = redact_pii(value)
    value = _ADDRESS_FIELD.sub(
        lambda match: f"{match.group('label')}{match.group('separator')}[已隐去地址]",
        value,
    )
    value = _JP_POSTAL_SEGMENT.sub("[已隐去地址]", value)
    value = _JP_PREFECTURE_SEGMENT.sub("[已隐去地址]", value)
    for index, original in enumerate(protected):
        value = value.replace(f"AGENTCHATIDENTIFIER{index}TOKEN", original)
    return value


def has_unredacted_address_like_text(text: str) -> bool:
    """Return true for residual structured address cues that should fail closed."""
    if not isinstance(text, str):
        raise TypeError("地址检查只接受字符串")
    candidate = text.replace("[已隐去地址]", "")
    # 先移除合法 ISO 日期/时间戳，防止「上市日（2026-06-19）」误触发日本「市...1-2-3」地址正则
    candidate = _ISO_DATETIME.sub(
        lambda m: " " if _is_valid_iso_datetime(m.group(0)) else m.group(0),
        candidate,
    )
    candidate = _ISO_DATE.sub(
        lambda m: " " if _is_valid_calendar_date(m.group(0)) else m.group(0),
        candidate,
    )
    return any(
        pattern.search(candidate)
        for pattern in (
            _ADDRESS_FIELD,
            _JP_POSTAL_SEGMENT,
            re.compile(_JP_PREFECTURE),
            _JP_LOCALITY_ADDRESS,
            _JP_BLOCK_ADDRESS,
            _US_ADDRESS_LIKE,
        )
    )


def prepare_text_for_model(text: str, *, sku_alias_session: SkuAliasSession | None = None) -> str:
    """Return redacted model input or fail closed without exposing the source text."""
    safe = anonymize_text(text, sku_alias_session=sku_alias_session)
    if has_unredacted_address_like_text(safe):
        raise AddressRedactionRequired("地址样式内容无法确认已完整脱敏")
    return safe


def prepare_tree_for_model(
    value: Any,
    *,
    field_key: str | None = None,
    sku_alias_session: SkuAliasSession | None = None,
) -> Any:
    """Recursively redact and validate strings before model/UI/tool propagation."""
    if isinstance(value, str):
        if _is_structured_safe_value(field_key, value):
            return value
        return prepare_text_for_model(value, sku_alias_session=sku_alias_session)
    if isinstance(value, list):
        return [prepare_tree_for_model(item, field_key=field_key, sku_alias_session=sku_alias_session) for item in value]
    if isinstance(value, tuple):
        return [prepare_tree_for_model(item, field_key=field_key, sku_alias_session=sku_alias_session) for item in value]
    if isinstance(value, dict):
        return {
            prepare_text_for_model(str(key), sku_alias_session=sku_alias_session): prepare_tree_for_model(
                item,
                field_key=str(key),
                sku_alias_session=sku_alias_session,
            )
            for key, item in value.items()
        }
    return value


def anonymize_tree(
    value: Any,
    *,
    field_key: str | None = None,
    sku_alias_session: SkuAliasSession | None = None,
) -> Any:
    """Recursively redact string leaves before traces or tool results reach the UI."""
    if isinstance(value, str):
        if _is_structured_safe_value(field_key, value):
            return value
        return anonymize_text(value, sku_alias_session=sku_alias_session)
    if isinstance(value, list):
        return [anonymize_tree(item, field_key=field_key, sku_alias_session=sku_alias_session) for item in value]
    if isinstance(value, tuple):
        return [anonymize_tree(item, field_key=field_key, sku_alias_session=sku_alias_session) for item in value]
    if isinstance(value, dict):
        return {
            anonymize_text(str(key), sku_alias_session=sku_alias_session): anonymize_tree(
                item,
                field_key=str(key),
                sku_alias_session=sku_alias_session,
            )
            for key, item in value.items()
        }
    return value
