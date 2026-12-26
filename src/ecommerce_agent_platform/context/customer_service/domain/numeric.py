"""计算边界的数值类型保护。"""
from decimal import Decimal


def calculation_decimal(value: Decimal | int, *, field: str = "value") -> Decimal:
    """计算输入仅接收 Decimal/int；字符串只允许在数据读取边界解析。"""
    if isinstance(value, bool) or isinstance(value, (float, str)) or not isinstance(value, (Decimal, int)):
        raise TypeError(f"{field} 计算输入必须是 Decimal 或 int，禁止 float/str")
    result = Decimal(value) if isinstance(value, int) else value
    if not result.is_finite():
        raise ValueError(f"{field} 必须为有限数值")
    return result
