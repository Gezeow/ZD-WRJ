"""从一条已连接飞机的遥测判定诊断能力。"""

from collections.abc import Mapping
from dataclasses import asdict
from logging import getLogger
from math import isfinite
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..link.cancel import CancelToken
from ..link.connection import Connection
from ..model.enums import Family
from ..model.params import Param
from ..model.snapshot import CapabilityItem

_logger = getLogger(__name__)

# 消息频率单位为 Hz。
_REQUEST_RATES = {
    mav.MAVLINK_MSG_ID_SYS_STATUS: 2,
    mav.MAVLINK_MSG_ID_BATTERY_STATUS: 2,
    mav.MAVLINK_MSG_ID_GPS_RAW_INT: 5,
    mav.MAVLINK_MSG_ID_GPS2_RAW: 5,
    mav.MAVLINK_MSG_ID_VIBRATION: 5,
    mav.MAVLINK_MSG_ID_RAW_IMU: 10,
    mav.MAVLINK_MSG_ID_SCALED_IMU2: 10,
    mav.MAVLINK_MSG_ID_SCALED_IMU3: 10,
    mav.MAVLINK_MSG_ID_SCALED_PRESSURE: 5,
    mav.MAVLINK_MSG_ID_EKF_STATUS_REPORT: 2,
    mav.MAVLINK_MSG_ID_ESTIMATOR_STATUS: 2,
    mav.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW: 10,
    mav.MAVLINK_MSG_ID_RC_CHANNELS: 5,
    mav.MAVLINK_MSG_ID_RADIO_STATUS: 1,
    mav.MAVLINK_MSG_ID_ESC_TELEMETRY_1_TO_4: 5,
}

# 存在位来源为 MAVLink MAV_SYS_STATUS_SENSOR。
# https://mavlink.io/en/messages/common.html#MAV_SYS_STATUS_SENSOR
# PROPULSION 涵盖整个动力系统，ESC 遥测使用 ESC 消息判断。
_PRESENT_BITS = {
    "imu": (
        mav.MAV_SYS_STATUS_SENSOR_3D_GYRO | mav.MAV_SYS_STATUS_SENSOR_3D_ACCEL
        | mav.MAV_SYS_STATUS_SENSOR_3D_GYRO2 | mav.MAV_SYS_STATUS_SENSOR_3D_ACCEL2
    ),
    "mag": mav.MAV_SYS_STATUS_SENSOR_3D_MAG | mav.MAV_SYS_STATUS_SENSOR_3D_MAG2,
    "baro": mav.MAV_SYS_STATUS_SENSOR_ABSOLUTE_PRESSURE,
    "gps": mav.MAV_SYS_STATUS_SENSOR_GPS,
    "battery": mav.MAV_SYS_STATUS_SENSOR_BATTERY,
    "rc": mav.MAV_SYS_STATUS_SENSOR_RC_RECEIVER,
    "motor_output": mav.MAV_SYS_STATUS_SENSOR_MOTOR_OUTPUTS,
    "ekf": mav.MAV_SYS_STATUS_AHRS,
}

_IMU_MESSAGES = ("RAW_IMU", "SCALED_IMU", "SCALED_IMU2", "SCALED_IMU3", "HIGHRES_IMU")
_CAPABILITY_MESSAGES = {
    "imu": _IMU_MESSAGES,
    "mag": _IMU_MESSAGES,
    "baro": ("SCALED_PRESSURE", "SCALED_PRESSURE2", "SCALED_PRESSURE3"),
    "gps": ("GPS_RAW_INT", "GPS2_RAW"),
    "battery": ("BATTERY_STATUS",),
    "rc": ("RC_CHANNELS", "RC_CHANNELS_RAW"),
    "motor_output": ("SERVO_OUTPUT_RAW", "ACTUATOR_OUTPUT_STATUS"),
    "esc_telemetry": ("ESC_STATUS", *(f"ESC_TELEMETRY_{index}_TO_{index + 3}" for index in range(1, 32, 4))),
    "ekf": ("EKF_STATUS_REPORT", "ESTIMATOR_STATUS"),
    "vibration": ("VIBRATION",),
    "radio_link": ("RADIO_STATUS",),
}


def probe_capabilities(
    conn: Connection, duration: float = 10.0, cancel: CancelToken | None = None,
) -> dict[str, CapabilityItem]:
    """在 duration 秒内观测已选飞机，返回每项诊断能力和中文原因。

    解锁时使用被动接收的遥测。外部令牌取消或会话关闭时提前返回已有结果。
    临时消息频率由会话统一恢复。
    """
    started = monotonic()
    before, _, armed_at_start = conn.telemetry_snapshot()
    magnetic_before, valid_before = conn.magnetic_samples()
    if not armed_at_start and duration > 0:
        for msg_id, hz in _REQUEST_RATES.items():
            if cancel is not None and cancel.cancelled:
                break
            conn.set_message_rate(msg_id, hz)

    remaining = duration - (monotonic() - started)
    complete = conn.wait_for_telemetry(remaining, cancel)
    after, sensor_masks, armed_at_end = conn.telemetry_snapshot()
    magnetic_after, valid_after = conn.magnetic_samples()
    elapsed = monotonic() - started
    passive = armed_at_start or armed_at_end
    counts = after - before
    visible = after if passive else counts
    present = sensor_masks[0] if sensor_masks is not None else 0
    result: dict[str, CapabilityItem] = {}
    for name, kinds in _CAPABILITY_MESSAGES.items():
        received = [kind for kind in kinds if visible[kind]]
        declared = bool(present & _PRESENT_BITS.get(name, 0))
        observed = any(after[kind] for kind in kinds)
        measured = bool(received)
        if name == "mag":
            measured = valid_after > (0 if passive else valid_before)
            observed = valid_after > 0
        if measured:
            reason = f"已收到对应遥测（{'、'.join(received)}）" if received else "已收到有效磁场遥测"
        elif name == "mag" and magnetic_after > (0 if passive else magnetic_before):
            reason = "磁场数据全为 0，可能未安装或未启用罗盘"
        elif declared:
            reason = "飞控声明存在但无数据，可能断线或掉电"
        elif observed:
            reason = "此前收到过对应遥测，本次观测无数据"
        else:
            reason = "无对应遥测及飞控存在声明"
        if passive:
            reason += "（只听模式）"
        result[name] = CapabilityItem(measured, declared or observed, reason)

    _logger.info("capability_probe_complete 已生成能力表", extra={"data": {
        "elapsed_s": elapsed,
        "cancelled": not complete,
        "passive": passive,
        "counts": dict(counts),
        "rates_hz": {kind: count / elapsed for kind, count in counts.items()} if elapsed > 0 else {},
        "sensor_masks": dict(zip(("present", "enabled", "health"), sensor_masks)) if sensor_masks else None,
        "magnetic_samples": {"received": magnetic_after - magnetic_before, "nonzero": valid_after - valid_before},
        "capability": {name: asdict(item) for name, item in result.items()},
    }})
    return result


def apply_param_expectations(
    capability: dict[str, CapabilityItem], params: Mapping[str, Param], family: Family,
) -> dict[str, CapabilityItem]:
    """按飞控家族与参数原值就地补充数据预期，并返回同一张能力表。"""
    if family is Family.ardupilot:
        rules = (
            ("gps", ("GPS_TYPE", "GPS1_TYPE"), lambda value: value != 0),
            ("mag", ("COMPASS_ENABLE",), lambda value: value == 1),
            ("battery", ("BATT_MONITOR",), lambda value: value != 0),
        )
    elif family is Family.px4:
        rules = (
            ("gps", ("GPS_1_CONFIG",), lambda value: value != 0),
            ("battery", ("BAT1_SOURCE",), lambda value: value >= 0),
        )
    else:
        return capability

    for sensor, names, configured in rules:
        for name in names:
            param = params.get(name)
            if param is None or not isfinite(param.value) or not configured(param.value):
                continue
            item = capability.setdefault(sensor, CapabilityItem(False, False))
            item.expected = True
            if not item.can_check:
                note = f"参数已配置 {name}={param.value:g}，但收不到数据"
                if note not in item.reason:
                    item.reason = f"{item.reason}。{note}" if item.reason else note
            break
    return capability
