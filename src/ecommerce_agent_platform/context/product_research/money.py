"""金额处理：读取层转 Decimal，禁 float；展示两位 ROUND_HALF_UP。"""
from __future__ import annotations
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

CURRENCIES = {"USD", "CNY"}
_CENT = Decimal("0.01")

def to_decimal(value) -> Decimal:
    if isinstance(value, float):
        raise TypeError("金额禁止 float，请用字符串/整数分币/Decimal")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation as e:
            raise ValueError(f"金额字符串无效: {value!r}") from e
    raise TypeError(f"金额类型不支持: {type(value).__name__}")

def cents_to_decimal(cents: int) -> Decimal:
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError("分币必须是整数")
    return Decimal(cents) / Decimal(100)

def format_money(amount, currency: str) -> str:
    if currency not in CURRENCIES:
        raise ValueError(f"币种必须显式标注 USD/CNY，收到 {currency!r}")
    q = to_decimal(amount).quantize(_CENT, rounding=ROUND_HALF_UP)
    return f"{q:.2f} {currency}"

def format_percent(ratio) -> str:
    """ratio 为 Decimal 比例（0.2333...），展示百分比两位。"""
    q = (to_decimal(ratio) * Decimal(100)).quantize(_CENT, rounding=ROUND_HALF_UP)
    return f"{q:.2f}%"

@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str
    cents: int | None = None  # 原始分币整数，保留不丢

    def __post_init__(self):
        if self.currency not in CURRENCIES:
            raise ValueError(f"币种必须显式标注 USD/CNY，收到 {self.currency!r}")
        object.__setattr__(self, "amount", to_decimal(self.amount))

    @classmethod
    def from_cents(cls, cents: int, currency: str) -> "Money":
        return cls(amount=cents_to_decimal(cents), currency=currency, cents=cents)

    @classmethod
    def from_string(cls, text: str, currency: str) -> "Money":
        return cls(amount=to_decimal(text), currency=currency)

    def display(self) -> str:
        return format_money(self.amount, self.currency)

    def to_exchange(self) -> dict:
        """交换格式：十进制字符串 + 原始分币整数 + 币种。"""
        return {
            "amount": str(self.amount.quantize(_CENT, rounding=ROUND_HALF_UP)),
            "amount_cents": self.cents,
            "currency": self.currency,
        }
