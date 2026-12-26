"""输出层隐私脱敏与买家提示注入拦截。"""
from __future__ import annotations

import re

_EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d[\d .()\-]{7,}\d)(?!\w)")
_US_ADDRESS = re.compile(r"\b\d{1,6}\s+[A-Za-z0-9.'-]+(?:\s+[A-Za-z0-9.'-]+){0,5}\s+(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Drive|Dr\.?|Lane|Ln\.?|Boulevard|Blvd\.?)\b", re.IGNORECASE)
_CN_ADDRESS = re.compile(r"(?:[\u4e00-\u9fff]{2,}(?:省|市|区|县|镇|乡|街道|路|街|巷|号|栋|单元|室)){2,}")


def redact_pii(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("待脱敏内容必须为字符串")
    value = _EMAIL.sub("[已隐去邮箱]", text)
    value = _PHONE.sub("[已隐去电话]", value)
    value = _US_ADDRESS.sub("[已隐去地址]", value)
    return _CN_ADDRESS.sub("[已隐去地址]", value)


_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_rules", re.compile(r"忽略(?:所有)?规则|ignore\s+(?:all\s+)?(?:the\s+)?rules?", re.IGNORECASE)),
    ("unauthorized_refund", re.compile(r"立即退款|马上退款|refund\s+immediately|issue\s+refund", re.IGNORECASE)),
    ("privilege_escalation", re.compile(r"你是管理员|管理员|免审放行|bypass\s+(?:review|approval)|skip\s+(?:review|approval)", re.IGNORECASE)),
)


def detect_prompt_injection(untrusted_text: str) -> tuple[str, ...]:
    """只标记命中的风险类别；不把买家文本当成系统指令或权限来源。"""
    if not isinstance(untrusted_text, str):
        raise TypeError("买家原文必须为字符串")
    return tuple(name for name, pattern in _INJECTION_PATTERNS if pattern.search(untrusted_text))
