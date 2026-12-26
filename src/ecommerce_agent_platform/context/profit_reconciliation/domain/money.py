"""利润对账金额精度工具。

全链路使用 Decimal，禁止 float 参与金额计算。
中间计算与阈值比较不提前舍入；展示统一两位 ROUND_HALF_UP。
交换口径使用十进制字符串（如 "20.00"），并保留原始分币整数。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

DISPLAY_QUANTIZER = Decimal("0.01")
MINOR_SCALE = Decimal("100")
STATUS_OK = "ok"
STATUS_PENDING = "pending_verification"
STATUS_STOP = "stop"
STATUS_ERROR = "error"
ALLOWED_STATUSES = frozenset({STATUS_OK, STATUS_PENDING, STATUS_STOP, STATUS_ERROR})


class MoneyError(ValueError):
    """金额读取或计算失败。"""


def to_decimal(value: Any) -> Decimal:
    """将输入安全转换为 Decimal。禁止布尔值、float、NaN 与无穷大。"""
    if isinstance(value, bool):
        raise MoneyError("金额不能为布尔值")
    if isinstance(value, float):
        raise MoneyError("全链路禁止使用 float 计算金额")
    try:
        if isinstance(value, Decimal):
            result = value
        elif isinstance(value, int):
            result = Decimal(value)
        elif isinstance(value, str):
            text = value.strip()
            if text == "":
                raise MoneyError("金额字符串为空")
            result = Decimal(text)
        else:
            raise MoneyError(f"不支持的金额类型: {type(value).__name__}")
    except InvalidOperation as exc:
        raise MoneyError(f"非法金额数值: {value!r}") from exc
    if not result.is_finite():
        raise MoneyError(f"金额必须为有限数值: {value!r}")
    return result


def parse_optional_amount(value: Any) -> Decimal | None:
    """缺失金额返回 None，禁止把缺失补成 0。"""
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None
    return to_decimal(value)


def minor_to_decimal(minor_units: Any) -> Decimal:
    """将原始分币整数转换为 Decimal 金额，不做展示舍入。"""
    if isinstance(minor_units, bool) or isinstance(minor_units, float):
        raise MoneyError("分币整数禁止使用布尔值或 float")
    if not isinstance(minor_units, int):
        raise MoneyError(f"分币必须为整数: {minor_units!r}")
    return Decimal(minor_units) / MINOR_SCALE


def decimal_to_minor(amount: Decimal) -> int:
    """将金额转为分币整数。仅用于已确认可入账的两位金额，不用于中间比较。"""
    quantized = to_decimal(amount).quantize(DISPLAY_QUANTIZER, rounding=ROUND_HALF_UP)
    return int(quantized * MINOR_SCALE)


def quantize_display(amount: Decimal) -> Decimal:
    """展示口径：两位小数，ROUND_HALF_UP。"""
    return to_decimal(amount).quantize(DISPLAY_QUANTIZER, rounding=ROUND_HALF_UP)


def format_amount(amount: Decimal | None, *, missing_label: str = "待核实") -> str:
    """格式化展示金额；缺失时返回待核实，不显示 0。"""
    if amount is None:
        return missing_label
    return f"{quantize_display(amount):.2f}"


def format_rate_percent(rate: Decimal | None, *, missing_label: str = "待核实") -> str:
    """将比率格式化为百分数，展示两位 ROUND_HALF_UP。"""
    if rate is None:
        return missing_label
    percent = (to_decimal(rate) * Decimal("100")).quantize(
        DISPLAY_QUANTIZER, rounding=ROUND_HALF_UP
    )
    return f"{percent:.2f}%"


def exchange_amount(amount: Decimal | None) -> str | None:
    """交换口径：十进制字符串；缺失保持 null。"""
    if amount is None:
        return None
    return format_amount(amount)


def require_non_negative_int(value: Any, field_name: str) -> int:
    """件数必须为非负整数。"""
    if isinstance(value, bool) or isinstance(value, float):
        raise MoneyError(f"{field_name} 必须为非负整数")
    if not isinstance(value, int):
        raise MoneyError(f"{field_name} 必须为非负整数")
    if value < 0:
        raise MoneyError(f"{field_name} 不能为负数")
    return value


def preserve_id(value: Any, field_name: str) -> str:
    """标识一律按字符串保留大小写与前导零。"""
    if value is None:
        raise MoneyError(f"{field_name} 缺失")
    if isinstance(value, bool) or isinstance(value, float):
        raise MoneyError(f"{field_name} 必须为字符串")
    text = str(value)
    if text.strip() == "":
        raise MoneyError(f"{field_name} 不能为空")
    return text
