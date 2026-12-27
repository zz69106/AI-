"""统一时间源与时间格式。

契约要求「ISO-8601 带时区」（§3.0），库里一律存 UTC 带时区字符串；
业务代码不得直接调用 ``datetime.now()``，统一注入 ``Clock``（便于回放与测试）。
"""

from __future__ import annotations

import datetime as _dt
from typing import Protocol


class Clock(Protocol):
    def now(self) -> _dt.datetime: ...


class SystemClock:
    def now(self) -> _dt.datetime:
        return _dt.datetime.now(_dt.timezone.utc)


class FixedClock:
    """测试与回放用：固定时间，可按需前进。"""

    def __init__(self, value: _dt.datetime) -> None:
        if value.tzinfo is None:
            value = value.replace(tzinfo=_dt.timezone.utc)
        self._value = value.astimezone(_dt.timezone.utc)

    def now(self) -> _dt.datetime:
        return self._value

    def advance(self, **kwargs: float) -> None:
        self._value = self._value + _dt.timedelta(**kwargs)


def iso(moment: _dt.datetime) -> str:
    """UTC + 毫秒 + 时区偏移，例：``2026-12-27T05:00:00.000+00:00``。"""
    if moment.tzinfo is None:
        raise ValueError("时间必须带时区（§3.0）")
    return moment.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds")


def parse_iso(text: str) -> _dt.datetime:
    value = text[:-1] + "+00:00" if text.endswith("Z") else text
    parsed = _dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"时间必须带时区：{text!r}")
    return parsed.astimezone(_dt.timezone.utc)


def plus(moment: _dt.datetime, **kwargs: float) -> _dt.datetime:
    return moment + _dt.timedelta(**kwargs)
