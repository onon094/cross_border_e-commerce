"""Buyer-data anonymization that preserves explicitly labeled business identifiers."""
from __future__ import annotations

import re
from typing import Any

from ecommerce_agent_platform.context.customer_service.application.privacy import redact_pii


_IDENTIFIER = re.compile(
    r"(?i)\b(?:SKU|ASIN|ticket(?:\s+id)?|order(?:\s+id)?|record(?:\s+id)?|seller\s+sku|ID)\s*[:：#-]?\s*[A-Z0-9][A-Z0-9_-]{2,}\b"
)
_JP_PREFECTURE = r"(?:北海道|東京都|京都府|大阪府|[\u4e00-\u9fffぁ-んァ-ヶ]{2,3}県)"
_ADDRESS_FIELD = re.compile(
    r"(?P<label>shipping\s+address|delivery\s+address|recipient\s+address|postal\s+address|address|"
    r"(?:详细|家庭|收货|收件|送货|配送|买家|联系|寄送)?地址|住所(?:地)?|所在地|配送先(?:住所)?|"
    r"お届け先(?:住所)?|届け先|宛先|送付先|配達先|納品先|受取先|郵便番号)"
    r"(?P<separator>\s*(?:是|为|は|が|[:：=])\s*)"
    r"(?P<value>[^\n。.!?！？;；]+)",
    re.IGNORECASE,
)
_CN_ADDRESS_SEGMENT = re.compile(
    r"[\u4e00-\u9fff]{2,}?(?:省|自治区|市|州|地区|区|县|镇|乡|街道|路|街|巷)"
    r"[^\n，,。.!?！？;；]{0,48}?\d{1,6}\s*(?:号|栋|幢|单元|室)"
    r"(?:\s*\d{1,6}\s*(?:号|栋|幢|单元|室))*"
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


def anonymize_text(text: str) -> str:
    """Redact contact details and recognized address forms, preserving labeled IDs."""
    if not isinstance(text, str):
        raise TypeError("anonymize_text 只接受字符串")
    protected: list[str] = []

    def hold(match: re.Match[str]) -> str:
        protected.append(match.group(0))
        return f"AGENTCHATIDENTIFIER{len(protected) - 1}TOKEN"

    value = _IDENTIFIER.sub(hold, text)
    value = _CN_ADDRESS_SEGMENT.sub("[已隐去地址]", value)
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
    return any(
        pattern.search(candidate)
        for pattern in (
            _ADDRESS_FIELD,
            _CN_ADDRESS_SEGMENT,
            _JP_POSTAL_SEGMENT,
            re.compile(_JP_PREFECTURE),
            _JP_LOCALITY_ADDRESS,
            _JP_BLOCK_ADDRESS,
            _US_ADDRESS_LIKE,
        )
    )


def prepare_text_for_model(text: str) -> str:
    """Return redacted model input or fail closed without exposing the source text."""
    safe = anonymize_text(text)
    if has_unredacted_address_like_text(safe):
        raise AddressRedactionRequired("地址样式内容无法确认已完整脱敏")
    return safe


def prepare_tree_for_model(value: Any) -> Any:
    """Recursively redact and validate strings before model/UI/tool propagation."""
    if isinstance(value, str):
        return prepare_text_for_model(value)
    if isinstance(value, list):
        return [prepare_tree_for_model(item) for item in value]
    if isinstance(value, tuple):
        return [prepare_tree_for_model(item) for item in value]
    if isinstance(value, dict):
        return {
            prepare_text_for_model(str(key)): prepare_tree_for_model(item)
            for key, item in value.items()
        }
    return value


def anonymize_tree(value: Any) -> Any:
    """Recursively redact string leaves before traces or tool results reach the UI."""
    if isinstance(value, str):
        return anonymize_text(value)
    if isinstance(value, list):
        return [anonymize_tree(item) for item in value]
    if isinstance(value, tuple):
        return [anonymize_tree(item) for item in value]
    if isinstance(value, dict):
        return {anonymize_text(str(key)): anonymize_tree(item) for key, item in value.items()}
    return value
