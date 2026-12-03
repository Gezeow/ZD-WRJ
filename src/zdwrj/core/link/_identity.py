"""将选中飞控的识别字段转换为统一模型。"""

import re
from dataclasses import replace

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..model.enums import Family
from ..model.vehicle import VehicleInfo
from .discovery import Endpoint

_FAMILY = {mav.MAV_AUTOPILOT_ARDUPILOTMEGA: Family.ardupilot, mav.MAV_AUTOPILOT_PX4: Family.px4}


def _git_hash(encoded: str, family: Family) -> str | None:
    original = bytes.fromhex(encoded)
    trimmed = original.rstrip(b"\0")
    if not trimmed:
        return None
    if re.fullmatch(rb"[0-9a-fA-F]+", trimmed):
        return trimmed.decode("ascii")
    # QGroundControl 的 PX4 解码顺序与线上二进制字节顺序相反。
    return original[::-1].hex() if family is Family.px4 else trimmed.hex()


def vehicle_info(
    endpoint: Endpoint,
    sysid: int,
    compid: int,
    heartbeat: dict[str, object],
    version: dict[str, int | str] | None,
) -> VehicleInfo:
    """用心跳和可选版本字段生成飞机信息，原始标识和位掩码保持整数。"""
    autopilot = int(heartbeat["autopilot"])
    family = _FAMILY.get(autopilot, Family.generic)
    port = endpoint.port if endpoint.link == "usb" else None
    info = VehicleInfo(
        family=family,
        vehicle_type=int(heartbeat["type"]),
        autopilot=autopilot,
        sysid=sysid,
        compid=compid,
        usb_vid=port.vid if port else None,
        usb_pid=port.pid if port else None,
        armed=bool(int(heartbeat.get("base_mode", 0)) & mav.MAV_MODE_FLAG_SAFETY_ARMED),
    )
    if version is None:
        return info

    packed = int(version["flight_sw_version"])
    board_version = int(version["board_version"])
    uid2 = str(version["uid2"])
    numeric_uid = int(version["uid"])
    uid = uid2 if int(uid2, 16) else (format(numeric_uid, "x") if numeric_uid else None)
    return replace(
        info,
        firmware_version=".".join(str((packed >> shift) & 0xFF) for shift in (24, 16, 8)),
        firmware_type=packed & 0xFF,
        git_hash=_git_hash(str(version["flight_custom_version"]), family),
        board_id=board_version >> 16 if family is Family.ardupilot else board_version,
        uid=uid,
        identity=uid,
        capabilities_bits=int(version["capabilities"]),
    )
