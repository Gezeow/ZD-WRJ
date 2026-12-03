"""模拟飞机的故障注入，记录故障名称与每个故障的参数。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from threading import Lock

# 任务单规定的全部故障名，顺序与任务单表格一致。
FAULT_NAMES: tuple[str, ...] = (
    "gps_missing",
    "no_compass",
    "compass_uncalibrated",
    "cell_imbalance",
    "high_vibration",
    "heartbeat_drop",
    "packet_loss",
    "garbage",
    "no_version",
    "param_drop",
    "ekf_bad",
)

# 各故障的默认参数：heartbeat_drop 的停发时长用秒，packet_loss 的丢包概率
# 为 0～1，param_drop 省略 indexes 时由参数模块挑选默认缺失序号。
_DEFAULT_OPTIONS: dict[str, dict[str, object]] = {
    "heartbeat_drop": {"seconds": 5.0},
    "packet_loss": {"p": 0.1},
    "param_drop": {"indexes": None},
}


def _validate_options(name: str, options: Mapping[str, object]) -> None:
    """检查故障参数的类型和取值范围，非法时抛出 ValueError。"""
    if options.get("indexes") is not None:
        try:
            indexes = tuple(options["indexes"])  # type: ignore[arg-type]
        except TypeError as error:
            raise ValueError("param_drop 的 indexes 必须是整数序列") from error
        if any(type(index) is not int or index < 0 for index in indexes):
            raise ValueError("param_drop 的 indexes 只能包含非负整数")
    if "seconds" in options:
        seconds = options["seconds"]
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("heartbeat_drop 的 seconds 必须是正数")
    if "p" in options:
        probability = options["p"]
        if type(probability) not in (int, float) or not 0.0 <= probability <= 1.0:
            raise ValueError("packet_loss 的 p 必须在 0 到 1 之间")


class FaultSet:
    """线程安全的故障集合，可带参数地增删，供模拟飞机在运行中查询。

    故障名必须是 `FAULT_NAMES` 中的一项，否则构造或添加时抛出 ValueError。
    """

    def __init__(self, faults: Iterable[str] | Mapping[str, Mapping[str, object]] | None = None) -> None:
        self._lock = Lock()
        self._active: dict[str, dict[str, object]] = {}
        if faults is None:
            return
        if isinstance(faults, Mapping):
            names: list[str] = list(faults)
        elif isinstance(faults, str):
            # 单个故障名按只含一项的集合处理，避免被逐字符拆开。
            names = [faults]
        else:
            names = list(faults)
        for name in names:
            options = dict(faults[name]) if isinstance(faults, Mapping) else {}
            self.add(name, **options)

    def _validate(self, name: str) -> None:
        if name not in FAULT_NAMES:
            raise ValueError(f"未知的故障名：{name!r}")

    def add(self, name: str, **options: object) -> None:
        """注入 name 并合并 options；未知故障名或参数非法时抛出 ValueError。"""
        self._validate(name)
        _validate_options(name, options)
        merged = dict(_DEFAULT_OPTIONS.get(name, {}))
        merged.update(options)
        with self._lock:
            self._active[name] = merged

    def remove(self, name: str) -> None:
        """清除 name，故障本来就不存在时直接返回。"""
        with self._lock:
            self._active.pop(name, None)

    def clear(self) -> None:
        """清除全部故障。"""
        with self._lock:
            self._active.clear()

    def active(self, name: str) -> bool:
        """返回 name 当前是否处于注入状态。"""
        with self._lock:
            return name in self._active

    def options(self, name: str) -> dict[str, object]:
        """返回 name 的参数字典副本，未注入时返回空字典。"""
        with self._lock:
            return dict(self._active.get(name, {}))

    def names(self) -> tuple[str, ...]:
        """返回当前注入的故障名，按任务单顺序排列。"""
        with self._lock:
            return tuple(name for name in FAULT_NAMES if name in self._active)

    def snapshot(self) -> dict[str, dict[str, object]]:
        """返回当前全部故障及其参数的副本。"""
        with self._lock:
            return {name: dict(options) for name, options in self._active.items()}

    def __contains__(self, name: object) -> bool:
        return self.active(name) if isinstance(name, str) else False
