"""飞机识别信息。"""

import re
from dataclasses import dataclass

from .enums import Family

_HEX_UID = re.compile(r"(?:0[xX])?[0-9a-fA-F]+")


@dataclass(slots=True)
class VehicleInfo:
    """记录飞控家族、机型、固件、原始识别字段、解锁状态和能力位。

    系统、组件、板卡及 USB 的标识均为整数。uid 为飞控 UID 的十六进制
    字符串，identity 为机身标识。uid 格式非法时，构造抛出 ValueError。
    """

    family: Family = Family.generic
    vehicle_type: int | None = None
    autopilot: int | None = None
    sysid: int | None = None
    compid: int | None = None
    firmware_version: str | None = None
    firmware_type: int | None = None
    git_hash: str | None = None
    board_id: int | None = None
    usb_vid: int | None = None
    usb_pid: int | None = None
    uid: str | None = None
    identity: str | None = None
    armed: bool = False
    capabilities_bits: int | None = None

    def __post_init__(self) -> None:
        if self.uid is not None and (
            not isinstance(self.uid, str) or _HEX_UID.fullmatch(self.uid) is None
        ):
            raise ValueError("飞控 UID 必须是十六进制字符串")
