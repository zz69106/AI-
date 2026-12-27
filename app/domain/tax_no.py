"""GB 32100-2015 统一社会信用代码（下称"税号"）的规范化与校验位校验。

两处都要用它，所以放在 domain 而不是某个适配器里：

- 开票主体清单入库前（本目录上一层的 ``app.storage.repo_org``）——错号会在电子税务局
  侧变成一张红冲单，代价远高于在这里拦下；
- 查客户事实时（``app.adapters.invoice_tools_lemon``）——税号不合法就不要继续开票。

校验位算法：前 17 位按权重加权求和，``(31 - sum % 31) % 31`` 取字符集下标；
字符集不含 ``I / O / S / V / Z``（防与数字 1/0/5 混淆）。
"""

from __future__ import annotations

#: GB 32100-2015 字符集（31 个字符，无 I/O/S/V/Z）
USCC_CHARS = "0123456789ABCDEFGHJKLMNPQRTUWXY"
#: 前 17 位对应的加权因子
USCC_WEIGHTS = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)
USCC_LENGTH = 18


def normalize_tax_no(value: object) -> str:
    """去空白 + 转大写；不判断合法性（合法性交给 :func:`check_uscc`）。"""
    return "".join(str(value or "").split()).upper()


def check_uscc(tax_no: str) -> tuple[bool, str]:
    """GB 32100 校验位校验；``(True, "ok")`` 表示合法，否则返回第一条不合法原因。"""
    text = normalize_tax_no(tax_no)
    if len(text) != USCC_LENGTH:
        return False, f"长度应为 {USCC_LENGTH} 位，实际 {len(text)} 位"
    for char in text:
        if char not in USCC_CHARS:
            return False, f"含非法字符 {char!r}（I/O/S/V/Z 不在字符集内）"
    total = sum(USCC_CHARS.index(text[i]) * USCC_WEIGHTS[i] for i in range(USCC_LENGTH - 1))
    expect = USCC_CHARS[(31 - total % 31) % 31]
    if text[-1] != expect:
        return False, f"校验位不匹配：期望 {expect}，实际 {text[-1]}"
    return True, "ok"
