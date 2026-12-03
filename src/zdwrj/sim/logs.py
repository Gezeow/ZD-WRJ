"""模拟飞控上保存的飞行日志：条目与可复现的伪随机内容。"""

from __future__ import annotations

from dataclasses import dataclass
from random import Random
from time import time

# 默认日志大小，单位字节；真实飞控上的 .bin 日志通常为数百 KB 到数十 MB，
# 这里取较小值，以免测试和演示传输太慢。
_DEFAULT_SIZES = (16_384, 8_192, 4_096)


@dataclass(frozen=True, slots=True)
class SimLog:
    """一条模拟飞行日志：编号（从 1 开始）、字节数和 UTC 时间戳。"""

    number: int
    size: int
    time_utc: int


def build_logs(seed: int = 0, *, now: float | None = None) -> tuple[SimLog, ...]:
    """生成固定数量的模拟日志，编号从 1 递增，时间随 seed 与现在时刻确定。"""
    base = int(time() if now is None else now)
    logs: list[SimLog] = []
    for index, size in enumerate(_DEFAULT_SIZES):
        jitter = (seed + index * 37) % 512
        logs.append(SimLog(index + 1, size + jitter, base - 600 * (len(_DEFAULT_SIZES) - 1 - index)))
    return tuple(logs)


def log_content(seed: int, log: SimLog) -> bytes:
    """返回日志 log 的完整内容；相同 seed 与编号总是得到相同字节。"""
    generator = Random(seed * 1_000_003 + log.number * 7_919 + 17)
    return bytes(generator.getrandbits(8) for _ in range(log.size))
