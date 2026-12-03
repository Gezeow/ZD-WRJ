"""按飞控家族编码 AUTOPILOT_VERSION 的字段。

厂商编码方式与真实固件一致（参考 ArduPilot GCS_Common.cpp 与 PX4
mavlink_main.cpp 的 send_autopilot_capabilities）：
- ArduPilot：`uid` 放 64 位硬件 UID，`uid2` 全零；`flight_custom_version`
  是 8 字节 ASCII git 号。
- PX4：`uid2` 放 18 字节 GUID（优先于 `uid`）；`flight_custom_version` 是
  按小端存放的 git 版本二进制，解码时需反转字节顺序。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pymavlink.dialects.v20 import ardupilotmega as mav

if TYPE_CHECKING:
    from pymavlink.dialects.v20.ardupilotmega import MAVLink

# 能力位来源为 MAVLink MAV_PROTOCOL_CAPABILITY；不宣称 MAVFTP（本模拟器未实现）。
_CAPABILITIES = (
    mav.MAV_PROTOCOL_CAPABILITY_MISSION_FLOAT
    | mav.MAV_PROTOCOL_CAPABILITY_PARAM_FLOAT
    | mav.MAV_PROTOCOL_CAPABILITY_MISSION_INT
    | mav.MAV_PROTOCOL_CAPABILITY_COMMAND_INT
    | mav.MAV_PROTOCOL_CAPABILITY_SET_ATTITUDE_TARGET
    | mav.MAV_PROTOCOL_CAPABILITY_SET_POSITION_TARGET_LOCAL_NED
    | mav.MAV_PROTOCOL_CAPABILITY_MAVLINK2
    | mav.MAV_PROTOCOL_CAPABILITY_MISSION_FENCE
    | mav.MAV_PROTOCOL_CAPABILITY_MISSION_RALLY
)


@dataclass(frozen=True, slots=True)
class FirmwareIdentity:
    """一架模拟飞机的固件版本信息及 AUTOPILOT_VERSION 的编码结果。"""

    family: str
    firmware_version: str
    git_hash: str
    board_id: int
    uid: str | None
    capabilities: int
    flight_sw_version: int
    board_version: int
    flight_custom_version: bytes
    uid_value: int
    uid2: bytes

    def send(self, encoder: MAVLink) -> None:
        """由 encoder 发送对应的 AUTOPILOT_VERSION 消息。"""
        encoder.autopilot_version_send(
            capabilities=self.capabilities,
            flight_sw_version=self.flight_sw_version,
            middleware_sw_version=0,
            os_sw_version=0,
            board_version=self.board_version,
            flight_custom_version=self.flight_custom_version,
            middleware_custom_version=b"\x00" * 8,
            os_custom_version=b"\x00" * 8,
            vendor_id=0,
            product_id=0,
            uid=self.uid_value,
            uid2=self.uid2,
        )


def identity_for(family: str, seed: int = 0) -> FirmwareIdentity:
    """返回 family 家族的固件版本信息；family 非法时抛出 ValueError。"""
    if family == "ardupilot":
        uid_value = (0x0000_0000_3A7B_9C12 + seed) & 0xFFFF_FFFF_FFFF_FFFF
        return FirmwareIdentity(
            family=family,
            firmware_version="4.5.7",
            git_hash="3f2a9c1d",
            board_id=51,
            uid=format(uid_value, "x"),
            capabilities=_CAPABILITIES | mav.MAV_PROTOCOL_CAPABILITY_PARAM_ENCODE_C_CAST,
            # ArduPilot 版本号：主.次.修订依次在第 31～24、23～16、15～8 位，
            # 第 7～0 位为固件类型；4.5.7 的正式版类型为 0。
            flight_sw_version=(4 << 24) | (5 << 16) | (7 << 8),
            # ArduPilot 把板卡类型放在 board_version 的高 16 位。
            board_version=51 << 16,
            flight_custom_version=b"3f2a9c1d",
            uid_value=uid_value,
            uid2=b"\x00" * 18,
        )
    if family == "px4":
        git_hash = "c0ffee01deadbeef"
        identity_bytes = bytes(
            [(0x10 + seed) & 0xFF]
            + [((index * 37 + seed * 11 + 3) & 0xFF) for index in range(1, 18)]
        )
        return FirmwareIdentity(
            family=family,
            firmware_version="1.14.3",
            git_hash=git_hash,
            board_id=53,
            uid=identity_bytes.hex(),
            capabilities=_CAPABILITIES | mav.MAV_PROTOCOL_CAPABILITY_PARAM_ENCODE_BYTEWISE,
            # PX4 版本号位布局与 ArduPilot 相同，1.14.3 的类型位为 0。
            flight_sw_version=(1 << 24) | (14 << 16) | (3 << 8),
            # PX4 的 board_version 就是板卡号本身。
            board_version=53,
            # 小端存放的 git 版本二进制，发送端实际按原字节拷贝。
            flight_custom_version=bytes.fromhex(git_hash)[::-1],
            uid_value=0x1122_3344_5566_7788 + seed,
            uid2=identity_bytes,
        )
    raise ValueError(f"未知的飞控家族：{family!r}")
