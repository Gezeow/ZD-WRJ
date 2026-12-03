"""信号命名、数值序列与逐点构建。"""

import math
import re
from dataclasses import dataclass, field
from types import NotImplementedType

import numpy as np
from numpy.typing import ArrayLike, NDArray

from .enums import Source

_IDENTIFIER = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*"
_SIGNAL_NAME = re.compile(rf"({_IDENTIFIER})\.({_IDENTIFIER})\[([0-9]+)\]")


def parse_signal_name(name: str) -> tuple[str, str, int]:
    """解析信号名 name，返回子系统、量名和从 0 开始的实例号。

    名称格式不合法时抛出 ValueError。
    """
    match = _SIGNAL_NAME.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        raise ValueError(f"信号名 {name!r} 不符合“子系统.量[实例]”格式")
    sub, qty, inst = match.groups()
    return sub, qty, int(inst)


def signal_name(sub: str, qty: str, inst: int = 0) -> str:
    """根据子系统 sub、量名 qty 和非负实例号 inst 组装信号名。

    返回校验后的名称，组成部分不合法时抛出 ValueError。
    """
    name = f"{sub}.{qty}[{inst}]"
    parse_signal_name(name)
    return name


@dataclass(eq=False, init=False, slots=True)
class Signal:
    """一条按时间排列、带单位和来源的数值序列。"""

    name: str
    unit: str
    t: NDArray[np.float64]
    v: NDArray[np.float64]
    source: Source
    raw_field: str

    def __init__(
        self,
        name: str,
        unit: str,
        t: ArrayLike,
        v: ArrayLike,
        source: Source,
        raw_field: str = "",
    ) -> None:
        """根据名称、统一单位、时间 t（秒）和数值 v 构造信号。

        source 是数据来源，raw_field 是原始字段名。丢弃含非有限值的点，
        对其余点按时间稳定排序。名称非法、数组无法转换或长度不一致时
        抛出 ValueError。
        """
        parse_signal_name(name)
        times = np.asarray(t, dtype=np.float64).reshape(-1)
        values = np.asarray(v, dtype=np.float64).reshape(-1)
        if times.size != values.size:
            raise ValueError("信号时间和数值的长度不一致")

        finite = np.isfinite(times) & np.isfinite(values)
        times = times[finite]
        values = values[finite]
        if np.any(times[1:] < times[:-1]):
            order = np.argsort(times, kind="stable")
            times = times[order]
            values = values[order]

        self.name = name
        self.unit = unit
        self.t = times
        self.v = values
        self.source = source
        self.raw_field = raw_field

    def __len__(self) -> int:
        """返回信号中的采样点数。"""
        return self.t.size

    def __eq__(self, other: object) -> bool | NotImplementedType:
        """按元数据和时间、数值数组逐项比较信号。"""
        if not isinstance(other, Signal):
            return NotImplemented
        return (
            self.name == other.name
            and self.unit == other.unit
            and self.source == other.source
            and self.raw_field == other.raw_field
            and np.array_equal(self.t, other.t)
            and np.array_equal(self.v, other.v)
        )

    def window(self, t0: float, t1: float) -> "Signal":
        """返回 t0 到 t1（秒）之间的新信号，包含两端，保留原单位和来源。"""
        selected = (self.t >= t0) & (self.t <= t1)
        return Signal(
            self.name, self.unit, self.t[selected], self.v[selected], self.source, self.raw_field
        )


@dataclass(slots=True)
class SignalBuilder:
    """按 name、unit、source 和 raw_field 收集采样点，生成信号。"""

    name: str
    unit: str
    source: Source
    raw_field: str = ""
    _times: list[float] = field(default_factory=list, init=False, repr=False)
    _values: list[float] = field(default_factory=list, init=False, repr=False)

    def add(self, t: float, v: float | None) -> None:
        """追加时间 t（秒）及统一单位下的值 v，跳过空值和非有限值。"""
        if v is not None and math.isfinite(v):
            self._times.append(t)
            self._values.append(v)

    def build(self) -> Signal:
        """返回已收集数据构成的信号，名称非法时抛出 ValueError。"""
        return Signal(
            self.name, self.unit, self._times, self._values, self.source, self.raw_field
        )
