"""统一数据模型的枚举类型。"""

from enum import StrEnum


class Source(StrEnum):
    """数据来源：实时、ArduPilot 飞行日志、PX4 飞行日志或遥测回放。"""

    live = "live"
    dataflash = "dataflash"
    ulog = "ulog"
    tlog = "tlog"


class Severity(StrEnum):
    """事件级别：信息、警告或严重。"""

    info = "info"
    warning = "warning"
    critical = "critical"


class Family(StrEnum):
    """飞控家族：ArduPilot、PX4 或通用飞控。"""

    ardupilot = "ardupilot"
    px4 = "px4"
    generic = "generic"
