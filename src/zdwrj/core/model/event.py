"""诊断事件。"""

from dataclasses import dataclass, field

from .enums import Severity, Source

_EVENT_KINDS = frozenset({
    "mode_change",
    "arm",
    "disarm",
    "failsafe",
    "ekf_lane_switch",
    "ekf_error",
    "gps_glitch",
    "crash",
    "error",
    "log_truncated_in_air",
    "statustext",
    "prearm",
})


@dataclass(slots=True)
class Event:
    """记录时间 t（秒）、类型 kind、级别 severity 和来源 source。

    text 是显示文字，raw 是可保存为 JSON 的原始内容。kind 未在统一数据模型中
    定义时，构造抛出 ValueError。
    """

    t: float
    kind: str
    severity: Severity
    source: Source
    text: str = ""
    raw: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in _EVENT_KINDS:
            raise ValueError(f"未知的事件类型：{self.kind!r}")
