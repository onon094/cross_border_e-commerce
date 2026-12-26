"""Buyer-data anonymization that preserves explicitly labeled business identifiers."""
from __future__ import annotations

import re
from typing import Any

from ecommerce_agent_platform.context.customer_service.application.privacy import redact_pii


_IDENTIFIER = re.compile(
    r"(?i)\b(?:SKU|ASIN|ticket(?:\s+id)?|order(?:\s+id)?|record(?:\s+id)?|seller\s+sku|ID)\s*[:：#-]?\s*[A-Z0-9][A-Z0-9_-]{2,}\b"
)


def anonymize_text(text: str) -> str:
    """Redact contact details/address while preserving labeled record identifiers."""
    if not isinstance(text, str):
        raise TypeError("anonymize_text 只接受字符串")
    protected: list[str] = []

    def hold(match: re.Match[str]) -> str:
        protected.append(match.group(0))
        return f"AGENTCHATIDENTIFIER{len(protected) - 1}TOKEN"

    value = _IDENTIFIER.sub(hold, text)
    value = redact_pii(value)
    for index, original in enumerate(protected):
        value = value.replace(f"AGENTCHATIDENTIFIER{index}TOKEN", original)
    return value


def anonymize_tree(value: Any) -> Any:
    """Recursively redact string leaves before traces or tool results reach the model/UI."""
    if isinstance(value, str):
        return anonymize_text(value)
    if isinstance(value, list):
        return [anonymize_tree(item) for item in value]
    if isinstance(value, tuple):
        return [anonymize_tree(item) for item in value]
    if isinstance(value, dict):
        return {str(key): anonymize_tree(item) for key, item in value.items()}
    return value
