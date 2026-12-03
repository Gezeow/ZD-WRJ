"""在硬件 UID 缺失时生成弱机身标识。"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace
from fnmatch import fnmatchcase
from math import isfinite

from ..model.enums import Family
from ..model.params import Param
from ..model.vehicle import VehicleInfo

_DEVICE_NAMES = {
    Family.ardupilot: ("*_DEV_ID*", "*_DEVID*", "INS_*_ID*"),
    Family.px4: ("CAL_*_ID",),
}


def identify_airframe(vehicle: VehicleInfo, params: Mapping[str, Param]) -> VehicleInfo:
    """返回带机身标识的飞机信息副本。有 UID 时使用 UID，否则按设备参数计算弱指纹。"""
    if vehicle.uid:
        return replace(vehicle, identity=vehicle.uid)

    patterns = _DEVICE_NAMES.get(vehicle.family, ())
    devices = sorted(
        (param.raw_name, float(param.value))
        for param in params.values()
        if isfinite(param.value) and any(fnmatchcase(param.raw_name, pattern) for pattern in patterns)
    )
    if not devices:
        return replace(vehicle, identity=None)
    serialized = json.dumps([vehicle.family.value, vehicle.board_id, devices], separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return replace(vehicle, identity=f"fp-{digest[:12]}")
