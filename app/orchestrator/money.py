"""金额口径：整数分 + 价税分离。

路线图 §2.9 的硬约束：**金额与税额只能由代码计算**。
模型只允许给出用户口中的「含税金额（元）」，这里统一换算成分并做价税分离。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

MAX_AMOUNT_CENT = 10**12


class AmountError(ValueError):
    """金额文本无法换算为合法的「分」。"""


def yuan_to_cent(value: object) -> int:
    """把模型抽取的含税金额（元）换算成整数分。

    只接受十进制数字（``1000`` / ``1000.5`` / ``"1000.50"``），不走浮点乘法。
    """
    if isinstance(value, bool) or value is None:
        raise AmountError("金额缺失")
    text = (
        str(value)
        .strip()
        .replace(",", "")
        .replace("，", "")
        .replace("人民币", "")
        .replace("元", "")
        .strip()
    )
    if not text:
        raise AmountError("金额为空")
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise AmountError(f"金额不是合法数字：{value!r}") from exc
    if not amount.is_finite() or amount <= 0:
        raise AmountError(f"金额必须大于 0：{value!r}")
    cent = int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
    if cent <= 0 or cent > MAX_AMOUNT_CENT:
        raise AmountError(f"金额超出可处理范围：{value!r}")
    return cent


def split_amount(amount_with_tax: int, rate: Decimal) -> tuple[int, int]:
    """价税合计 → (不含税, 税额)，按 round-half-up 归到分，整数运算不碰浮点。"""
    rate_cent = int((rate * 100).to_integral_value(rounding=ROUND_HALF_UP))
    numerator = amount_with_tax * rate_cent
    denominator = 100 + rate_cent
    tax = (numerator + denominator // 2) // denominator
    return amount_with_tax - tax, tax


def yuan(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f} 元"
