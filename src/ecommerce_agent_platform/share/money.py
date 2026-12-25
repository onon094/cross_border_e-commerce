"""金额精度与人民币格式化工具。

统一使用十进制定点数（Decimal）进行货币计算，避免浮点数二进制误差。
阈值比较使用精确值，展示金额统一保留两位小数（四舍五入）。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CURRENCY_CNY = "CNY"
_CENT_QUANTIZER = Decimal("0.01")


def to_decimal(value: Decimal | int | str | float) -> Decimal:
    """将输入值安全转换为精确的 Decimal。

    说明：禁止布尔值、NaN 和无穷大；若传入 float 则经由 str 转换以减少精度偏差。
    """
    if isinstance(value, bool):
        raise ValueError("金额不能为布尔值")
    try:
        if isinstance(value, Decimal):
            result = value
        elif isinstance(value, int):
            result = Decimal(value)
        elif isinstance(value, str):
            result = Decimal(value.strip())
        elif isinstance(value, float):
            result = Decimal(str(value))
        else:
            raise ValueError(f"不支持的金额类型: {type(value).__name__}")
    except InvalidOperation as exc:
        raise ValueError(f"非法金额数值: {value!r}") from exc

    if not result.is_finite():
        raise ValueError(f"金额必须为有限数值: {value!r}")
    return result


def quantize_cny(amount: Decimal) -> Decimal:
    """将人民币金额按财务展示口径四舍五入到分（两位小数）。"""
    return to_decimal(amount).quantize(_CENT_QUANTIZER, rounding=ROUND_HALF_UP)


def format_cny(amount: Decimal | None) -> str:
    """将金额格式化为中文可读的人民币文本。"""
    if amount is None:
        return "—"
    return f"{quantize_cny(amount):,.2f} 元"
