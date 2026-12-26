"""读取层金额规范化：交换口径为十进制字符串，缺失保持 null，禁止 float。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

MINOR_SCALE = Decimal("100")


class MoneyReadError(ValueError):
    """金额读取失败。"""


def preserve_id(value: Any, field: str) -> str:
    if value is None:
        raise MoneyReadError(f"{field} 缺失")
    if isinstance(value, bool):
        raise MoneyReadError(f"{field} 不能为布尔值")
    text = str(value)
    if text == "":
        raise MoneyReadError(f"{field} 不能为空字符串")
    return text


def optional_id(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise MoneyReadError("标识不能为布尔值")
    text = str(value)
    return None if text == "" else text


def decimal_string(value: Any, field: str) -> str | None:
    """将读取到的金额转为十进制字符串；缺失返回 None，绝不补 0。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise MoneyReadError(f"{field} 禁止使用 float/bool")
    try:
        if isinstance(value, Decimal):
            amount = value
        elif isinstance(value, int):
            amount = Decimal(value)
        elif isinstance(value, str):
            amount = Decimal(value.strip())
        else:
            raise MoneyReadError(f"{field} 类型不支持: {type(value).__name__}")
    except (InvalidOperation, ValueError) as exc:
        raise MoneyReadError(f"{field} 不是有效十进制金额: {value!r}") from exc
    if not amount.is_finite():
        raise MoneyReadError(f"{field} 必须是有限金额")
    return format(amount, "f")


def cents_to_decimal_string(value: Any, field: str) -> str | None:
    """分币整数 → 十进制字符串。仅在读取层转换。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise MoneyReadError(f"{field} 禁止使用 float/bool")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise MoneyReadError(f"{field} 分币必须是整数")
        cents = int(value)
    elif isinstance(value, int):
        cents = value
    elif isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        cents = int(value.strip())
    else:
        raise MoneyReadError(f"{field} 必须是分币整数")
    return format((Decimal(cents) / MINOR_SCALE), "f")


def parse_decimal(value: Any, field: str) -> Decimal | None:
    text = decimal_string(value, field)
    return None if text is None else Decimal(text)
