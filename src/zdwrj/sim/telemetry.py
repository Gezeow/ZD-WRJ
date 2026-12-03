"""模拟飞机的 MAVLink 遥测消息内容。

这里只负责按当前状态生成并发送消息；默认频率、故障对发送时机的影响由
`vehicle.py` 调度。单位按 MAVLink 消息定义：电压 mV、电流 cA、温度 cdegC、
高度 mm、磁场 mGauss、加速度 mG、振动 m/s²。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pymavlink.dialects.v20 import ardupilotmega as mav

if TYPE_CHECKING:
    from pymavlink.dialects.v20.ardupilotmega import MAVLink

# 传感器存在位来源为 MAVLink MAV_SYS_STATUS_SENSOR。
# https://mavlink.io/en/messages/common.html#MAV_SYS_STATUS_SENSOR
_BASE_SENSOR_BITS = (
    mav.MAV_SYS_STATUS_SENSOR_3D_GYRO
    | mav.MAV_SYS_STATUS_SENSOR_3D_ACCEL
    | mav.MAV_SYS_STATUS_SENSOR_3D_MAG
    | mav.MAV_SYS_STATUS_SENSOR_ABSOLUTE_PRESSURE
    | mav.MAV_SYS_STATUS_SENSOR_GPS
    | mav.MAV_SYS_STATUS_SENSOR_BATTERY
    | mav.MAV_SYS_STATUS_SENSOR_RC_RECEIVER
    | mav.MAV_SYS_STATUS_SENSOR_MOTOR_OUTPUTS
    | mav.MAV_SYS_STATUS_AHRS
)
_COMPASS_BITS = mav.MAV_SYS_STATUS_SENSOR_3D_MAG | mav.MAV_SYS_STATUS_SENSOR_3D_MAG2

# 位定义来源为 MAVLink EKF_STATUS_FLAGS 与 ESTIMATOR_STATUS_FLAGS 两个枚举。
_EKF_FLAGS = (
    mav.EKF_ATTITUDE
    | mav.EKF_VELOCITY_HORIZ
    | mav.EKF_VELOCITY_VERT
    | mav.EKF_POS_HORIZ_ABS
    | mav.EKF_POS_VERT_ABS
    | mav.EKF_CONST_POS_MODE
)
_ESTIMATOR_FLAGS = (
    mav.ESTIMATOR_ATTITUDE
    | mav.ESTIMATOR_VELOCITY_HORIZ
    | mav.ESTIMATOR_VELOCITY_VERT
    | mav.ESTIMATOR_POS_HORIZ_ABS
    | mav.ESTIMATOR_POS_VERT_ABS
    | mav.ESTIMATOR_CONST_POS_MODE
)

_AUTOPILOT = {"ardupilot": mav.MAV_AUTOPILOT_ARDUPILOTMEGA, "px4": mav.MAV_AUTOPILOT_PX4}
_BASE_MODE = mav.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | mav.MAV_MODE_FLAG_STABILIZE_ENABLED
_BATTERY_CELLS_MV = (3850, 3850, 3850, 3850)
_UNUSED_CELL_MV = 65535


def send_heartbeat(encoder: MAVLink, *, family: str, armed: bool) -> None:
    """发送 1 Hz 心跳；family 决定 autopilot 字段，armed 决定解锁位与状态。"""
    base_mode = _BASE_MODE | (mav.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0)
    system_status = mav.MAV_STATE_ACTIVE if armed else mav.MAV_STATE_STANDBY
    encoder.heartbeat_send(
        mav.MAV_TYPE_QUADROTOR, _AUTOPILOT[family], base_mode, 0, system_status,
    )


def send_sys_status(encoder: MAVLink, *, has_compass: bool) -> None:
    """发送 SYS_STATUS；没有罗盘时不声明磁场传感器存在位。"""
    present = _BASE_SENSOR_BITS if has_compass else _BASE_SENSOR_BITS & ~_COMPASS_BITS
    # 载荷、电压 mV、电流 cA、剩余电量 %；本次诊断只用到传感器位与电池。
    encoder.sys_status_send(present, present, present, 250, 15_400, 1_250, 75, 0, 0, 0, 0, 0, 0)


def send_battery_status(encoder: MAVLink, *, cell_imbalance: bool) -> None:
    """发送 BATTERY_STATUS；cell_imbalance 时最后一片电芯低 0.2 V（200 mV）。"""
    cells = list(_BATTERY_CELLS_MV)
    if cell_imbalance:
        cells[-1] = cells[-1] - 200
    # 未使用的电芯填 UINT16_MAX（MAVLink 约定），温度 cdegC，电流 cA，已消耗 mAh。
    voltages = cells + [_UNUSED_CELL_MV] * (10 - len(cells))
    encoder.battery_status_send(0, mav.MAV_BATTERY_FUNCTION_ALL, mav.MAV_BATTERY_TYPE_LIPO,
                                3_000, voltages, 1_250, 350, 0, 75)


def send_gps_raw_int(encoder: MAVLink, *, time_usec: int) -> None:
    """发送 GPS_RAW_INT，固定为 3D 定位、12 颗卫星。"""
    encoder.gps_raw_int_send(
        time_usec, 3, 315_000_000, 1_214_000_000, 30_500, 80, 120, 0, 0, 12,
        30_500, 800, 1_200, 0, 0, 0,
    )


def send_vibration(encoder: MAVLink, *, time_usec: int, high: bool, clipping: int) -> None:
    """发送 VIBRATION；high 时把三轴振动置为 45 m/s² 且裁剪计数递增。"""
    if high:
        x = y = z = 45.0
        clipping_0, clipping_1, clipping_2 = clipping, clipping // 2, clipping // 3
    else:
        x, y, z = 8.5, 7.2, 11.4
        clipping_0 = clipping_1 = clipping_2 = 0
    encoder.vibration_send(time_usec, x, y, z, clipping_0, clipping_1, clipping_2)


def send_raw_imu(encoder: MAVLink, *, time_usec: int, has_compass: bool) -> None:
    """发送 RAW_IMU；加速度 mG、角速度 mrad/s、磁场 mGauss，无罗盘时磁场全零。"""
    xmag, ymag, zmag = (245, -118, 372) if has_compass else (0, 0, 0)
    # 静止水平放置：加速度约 (0, 0, -1000 mG)，即 -1 g。
    encoder.raw_imu_send(time_usec, 0, -12, -1_000, 0, 0, 0, xmag, ymag, zmag)


def send_scaled_pressure(encoder: MAVLink, *, time_boot_ms: int) -> None:
    """发送 SCALED_PRESSURE：标准大气压、25 ℃。"""
    encoder.scaled_pressure_send(time_boot_ms, 1013.25, 0.0, 2_500)


def send_ekf_status_report(encoder: MAVLink, *, bad: bool) -> None:
    """发送 ArduPilot 的 EKF_STATUS_REPORT；bad 时四项方差均为 0.9。"""
    variance = 0.9 if bad else None
    encoder.ekf_status_report_send(
        _EKF_FLAGS,
        variance if variance is not None else 0.12,
        variance if variance is not None else 0.15,
        variance if variance is not None else 0.18,
        variance if variance is not None else 0.09,
        0.22,
        0.0,
    )


def send_estimator_status(encoder: MAVLink, *, time_usec: int, bad: bool) -> None:
    """发送 PX4 的 ESTIMATOR_STATUS；bad 时四项比值均为 0.9。"""
    ratio = 0.9 if bad else None
    encoder.estimator_status_send(
        time_usec,
        _ESTIMATOR_FLAGS,
        ratio if ratio is not None else 0.10,
        ratio if ratio is not None else 0.15,
        ratio if ratio is not None else 0.12,
        ratio if ratio is not None else 0.05,
        -1.0,
        -1.0,
        0.5,
        0.8,
    )


def send_servo_output_raw(encoder: MAVLink, *, time_usec: int, armed: bool) -> None:
    """发送 SERVO_OUTPUT_RAW：解锁时四个电机 1500 µs，未解锁时 1000 µs。"""
    pulse = 1500 if armed else 1000
    encoder.servo_output_raw_send(time_usec, 0, pulse, pulse, pulse, pulse, 0, 0, 0, 0)


def send_rc_channels(encoder: MAVLink, *, time_boot_ms: int) -> None:
    """发送 RC_CHANNELS：8 个通道有效，油门在最低位，其余未接通道用 UINT16_MAX。"""
    encoder.rc_channels_send(
        time_boot_ms, 8,
        1500, 1500, 1000, 1500, 1000, 1500, 1500, 1500,
        65535, 65535, 65535, 65535, 65535, 65535, 65535, 65535, 65535, 65535,
        200,
    )


def send_radio_status(encoder: MAVLink) -> None:
    """发送 RADIO_STATUS：模拟数传链路的信号强度与缓冲区占用。"""
    encoder.radio_status_send(200, 180, 20, 30, 25, 0, 0)
