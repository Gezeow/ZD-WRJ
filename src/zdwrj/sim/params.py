"""模拟飞控的参数表：ArduPilot 与 PX4 各一套，数值为飞机上的原值。"""

from __future__ import annotations

from dataclasses import dataclass, replace

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..core.link._param_encoding import integer_wire_value


@dataclass(frozen=True, slots=True)
class SimParam:
    """模拟飞机上的一个参数：原始名、原值和 MAVLink 参数类型。"""

    name: str
    value: float
    param_type: int = mav.MAV_PARAM_TYPE_REAL32


class _BytewiseValue(mav.MAVLink_param_value_message):
    def __init__(self, param: SimParam, total: int, index: int, encoded: bytes) -> None:
        super().__init__(param.name.encode("ascii"), 0.0, param.param_type, total, index)
        self._encoded_integer = encoded

    def pack(self, mav: mav.MAVLink, force_mavlink1: bool = False) -> bytes:
        # 保留整数的原始位模式，并由方言负责帧头、序号及校验。
        payload = self.unpacker.pack(0.0, self.param_count, self.param_index, self._param_id_raw, self.param_type)
        return self._pack(mav, self.crc_extra, self._encoded_integer + payload[4:], force_mavlink1=force_mavlink1)


def send_param_value(encoder: mav.MAVLink, param: SimParam, total: int, index: int, *, bytewise: bool) -> None:
    """按飞控设置编码参数并发送，只有字节编码的整数使用原始位模式。"""
    encoded = integer_wire_value(param.value, param.param_type) if bytewise else None
    if encoded is None:
        encoder.param_value_send(param.name.encode("ascii"), float(param.value), param.param_type, total, index)
    else:
        encoder.send(_BytewiseValue(param, total, index, encoded))


def _real(name: str, value: float) -> SimParam:
    """生成浮点参数。"""
    return SimParam(name, float(value), mav.MAV_PARAM_TYPE_REAL32)


def _int8(name: str, value: int) -> SimParam:
    """生成 8 位整数参数。"""
    return SimParam(name, float(value), mav.MAV_PARAM_TYPE_INT8)


def _int16(name: str, value: int) -> SimParam:
    """生成 16 位整数参数。"""
    return SimParam(name, float(value), mav.MAV_PARAM_TYPE_INT16)


def _int32(name: str, value: int) -> SimParam:
    """生成 32 位整数参数。"""
    return SimParam(name, float(value), mav.MAV_PARAM_TYPE_INT32)


# `数据模型.md` 第 4 节参数映射表中的 ArduPilot 参数，必须在表中出现。
_REQUIRED_ARDUPILOT = (
    "FS_EKF_THRESH", "MOT_SPIN_ARM", "FRAME_CLASS", "GPS_TYPE", "GPS1_TYPE",
    "BATT_MONITOR", "LOG_DISARMED",
)
# `数据模型.md` 第 4 节参数映射表中的 PX4 参数，必须在表中出现。
_REQUIRED_PX4 = ("CA_AIRFRAME", "GPS_1_CONFIG", "BAT1_SOURCE", "SDLOG_MODE")

REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "ardupilot": _REQUIRED_ARDUPILOT,
    "px4": _REQUIRED_PX4,
}

# 罗盘偏移参数，compass_uncalibrated 故障把它们置零。
_COMPASS_OFFSET_NAMES = frozenset({
    "COMPASS_OFS_X", "COMPASS_OFS_Y", "COMPASS_OFS_Z",
    "COMPASS_OFS2_X", "COMPASS_OFS2_Y", "COMPASS_OFS2_Z",
    "CAL_MAG0_XOFF", "CAL_MAG0_YOFF", "CAL_MAG0_ZOFF",
    "CAL_MAG1_XOFF", "CAL_MAG1_YOFF", "CAL_MAG1_ZOFF",
})

_ARDUPILOT_PARAMS: tuple[SimParam, ...] = (
    # 系统与机架
    _int32("SYSID_THISMAV", 1),
    _int8("FRAME_CLASS", 2),
    _int8("FRAME_TYPE", 1),
    _int32("ARMING_CHECK", 1),
    _real("THR_MID", 500),
    _int16("PILOT_TKOFF_ALT", 0),
    # 动力与电机
    _real("MOT_SPIN_ARM", 0.10),
    _real("MOT_SPIN_MIN", 0.15),
    _real("MOT_SPIN_MAX", 0.95),
    _int8("MOT_PWM_TYPE", 0),
    _real("MOT_THST_HOVER", 0.35),
    _real("MOT_THST_EXPO", 0.65),
    _real("MOT_BAT_VOLT_MAX", 16.8),
    _real("MOT_BAT_VOLT_MIN", 13.2),
    # 失控保护
    _real("FS_EKF_THRESH", 0.8),
    _int8("FS_THR_ENABLE", 1),
    _int16("FS_THR_VALUE", 975),
    _int8("FS_GCS_ENABLE", 0),
    _int8("FS_BATT_ENABLE", 0),
    _real("FS_BATT_VOLTAGE", 14.0),
    _int32("FS_BATT_MAH", 0),
    _int32("FS_OPTIONS", 0),
    # GPS
    _int8("GPS_TYPE", 1),
    _int8("GPS1_TYPE", 1),
    _int8("GPS_TYPE2", 0),
    _int32("GPS_BAUD", 460800),
    _int8("GPS_GNSS_MODE", 0),
    _int16("GPS_HDOP_GOOD", 140),
    # 电池
    _int8("BATT_MONITOR", 4),
    _int32("BATT_CAPACITY", 5000),
    _real("BATT_LOW_VOLT", 14.0),
    _real("BATT_CRT_VOLT", 13.2),
    _real("BATT_ARM_VOLT", 0.0),
    _int8("BATT_VOLT_PIN", 2),
    _int8("BATT_CURR_PIN", 3),
    _real("BATT_VOLT_MULT", 10.1),
    _real("BATT_AMP_PERVLT", 17.0),
    # 罗盘
    _real("COMPASS_OFS_X", -20.5),
    _real("COMPASS_OFS_Y", 34.2),
    _real("COMPASS_OFS_Z", 9.8),
    _real("COMPASS_OFS2_X", 15.0),
    _real("COMPASS_OFS2_Y", -8.0),
    _real("COMPASS_OFS2_Z", 4.0),
    _real("COMPASS_DIA_X", 1.02),
    _real("COMPASS_DIA_Y", 0.98),
    _real("COMPASS_DIA_Z", 1.01),
    _real("COMPASS_ODI_X", 0.01),
    _real("COMPASS_ODI_Y", -0.02),
    _real("COMPASS_ODI_Z", 0.0),
    _int8("COMPASS_USE", 1),
    _int8("COMPASS_USE2", 1),
    _int8("COMPASS_ORIENT", 0),
    _real("COMPASS_MOT_X", 0.0),
    _real("COMPASS_MOT_Y", 0.0),
    _real("COMPASS_MOT_Z", 0.0),
    _real("COMPASS_DEC", 0.0),
    # EKF
    _int8("AHRS_EKF_TYPE", 3),
    _int8("EK3_ENABLE", 1),
    _int8("EK3_MAG_CAL", 3),
    _int8("EK3_IMU_MASK", 3),
    _int8("EK3_GPS_TYPE", 0),
    _int8("EK3_ALT_SOURCE", 0),
    # 日志
    _int8("LOG_DISARMED", 1),
    _int32("LOG_BITMASK", 176126),
    _int8("LOG_BACKEND_TYPE", 1),
    _int8("LOG_FILE_DSRMROT", 1),
    # 传感器标定
    _int16("INS_ACCEL_FILTER", 20),
    _int16("INS_GYRO_FILTER", 20),
    _real("INS_ACCSCAL_X", 1.0),
    _real("INS_ACCSCAL_Y", 1.0),
    _real("INS_ACCSCAL_Z", 1.0),
    _real("INS_ACCOFFS_X", 0.0),
    _real("INS_ACCOFFS_Y", 0.0),
    _real("INS_ACCOFFS_Z", 0.0),
    # 姿态控制
    _real("ATC_RAT_RLL_P", 0.135),
    _real("ATC_RAT_PIT_P", 0.135),
    _real("ATC_RAT_YAW_P", 0.18),
    _real("ATC_ANG_RLL_P", 4.5),
    _real("ATC_ANG_PIT_P", 4.5),
    # 遥控
    _int16("RC1_MIN", 1000),
    _int16("RC1_MAX", 2000),
    _int16("RC1_TRIM", 1500),
    _int8("RC1_REVERSED", 0),
    _int16("RC2_MIN", 1000),
    _int16("RC2_MAX", 2000),
    _int16("RC2_TRIM", 1500),
    _int16("RC3_MIN", 1000),
    _int16("RC3_MAX", 2000),
    _int16("RC3_TRIM", 1000),
    _int16("RC4_MIN", 1000),
    _int16("RC4_MAX", 2000),
    _int16("RC4_TRIM", 1500),
    _int8("RC_MAP_THROTTLE", 3),
    _real("RC_FS_TIMEOUT", 1.0),
    # 航线
    _int16("RTL_ALT", 1500),
    _int16("WPNAV_SPEED", 500),
    _int16("LAND_SPEED", 50),
    _int32("SERIAL0_BAUD", 115),
)

_PX4_PARAMS: tuple[SimParam, ...] = (
    # 系统与机架
    _int32("SYS_AUTOSTART", 4001),
    _int32("SYS_HAS_MAG", 1),
    _int32("SYS_HAS_BARO", 1),
    _int32("SYS_HAS_GPS", 1),
    _int32("MAV_SYS_ID", 1),
    _int32("MAV_COMP_ID", 1),
    _int32("MAV_TYPE", 2),
    _int32("MAV_PROTO_VER", 2),
    _int32("CA_AIRFRAME", 0),
    _int32("CA_ROTOR_COUNT", 4),
    _real("CA_ROTOR0_PX", 0.15),
    _real("CA_ROTOR0_PY", 0.15),
    _real("CA_ROTOR1_PX", -0.15),
    _real("CA_ROTOR1_PY", 0.15),
    _real("CA_ROTOR2_PX", -0.15),
    _real("CA_ROTOR2_PY", -0.15),
    _real("CA_ROTOR3_PX", 0.15),
    _real("CA_ROTOR3_PY", -0.15),
    # GPS
    _int32("GPS_1_CONFIG", 2),
    _int32("GPS_1_GNSS", 0),
    _int32("GPS_2_CONFIG", 0),
    _int32("GPS_1_BAUD", 115200),
    # 电池
    _int32("BAT1_SOURCE", 0),
    _int32("BAT1_N_CELLS", 4),
    _real("BAT1_CAPACITY", 5000.0),
    _real("BAT1_V_DIV", 18.1),
    _real("BAT1_A_PER_V", 36.0),
    _real("BAT1_R_INTERNAL", 0.0),
    _real("BAT_CRIT_THR", 0.07),
    _real("BAT_LOW_THR", 0.15),
    _real("BAT_EMERGEN_THR", 0.05),
    # 日志
    _int32("SDLOG_MODE", 1),
    _int32("SDLOG_PROFILE", 131),
    _int32("SDLOG_DIRS_MAX", 7),
    # 通信与失控保护
    _real("COM_DISARM_LAND", 2.0),
    _real("COM_DISARM_PRFLT", 10.0),
    _real("COM_FAIL_ACT_T", 5.0),
    _real("COM_RC_LOSS_T", 0.5),
    _int32("COM_RC_IN_MODE", 1),
    _int32("COM_POSCTL_NAVL", 0),
    _real("COM_OF_LOSS_T", 1.0),
    _int32("COM_ARM_WO_GPS", 1),
    # EKF
    _int32("EKF2_HGT_MODE", 0),
    _int32("EKF2_MAG_TYPE", 0),
    _int32("EKF2_GPS_DELAY", 60),
    _int32("EKF2_IMU_CTRL", 1),
    _int32("EKF2_BARO_CTRL", 1),
    _int32("EKF2_EV_DELAY", 0),
    _int32("EKF2_NOAID_TOUT", 5000000),
    # 罗盘标定
    _real("CAL_MAG0_XOFF", 12.5),
    _real("CAL_MAG0_YOFF", -7.25),
    _real("CAL_MAG0_ZOFF", 33.0),
    _real("CAL_MAG0_XSCALE", 1.02),
    _real("CAL_MAG0_YSCALE", 0.99),
    _real("CAL_MAG0_ZSCALE", 1.01),
    _real("CAL_MAG1_XOFF", 8.0),
    _real("CAL_MAG1_YOFF", 4.5),
    _real("CAL_MAG1_ZOFF", -30.0),
    # 加速度计标定
    _real("CAL_ACC0_XOFF", 0.1),
    _real("CAL_ACC0_YOFF", -0.05),
    _real("CAL_ACC0_ZOFF", 0.02),
    # 位置与姿态控制
    _real("MPC_XY_CRUISE", 5.0),
    _real("MPC_Z_VEL_MAX_UP", 3.0),
    _real("MPC_XY_VEL_MAX", 12.0),
    _real("MPC_THR_HOVER", 0.5),
    _real("MPC_TILTMAX_AIR", 45.0),
    _real("MPC_LAND_SPEED", 1.4),
    _real("MC_ROLL_P", 6.5),
    _real("MC_PITCH_P", 6.5),
    _real("MC_YAW_P", 2.8),
    _real("MC_ROLLRATE_P", 0.15),
    _real("MC_PITCHRATE_P", 0.15),
    _real("MC_YAWRATE_P", 0.25),
    # 遥控与航线
    _real("RC1_MIN", 1000.0),
    _real("RC1_MAX", 2000.0),
    _real("RC1_TRIM", 1500.0),
    _real("RC1_REV", 1.0),
    _real("RC2_MIN", 1000.0),
    _real("RC2_MAX", 2000.0),
    _real("RC2_TRIM", 1500.0),
    _real("RC_MAP_THROTTLE", 3.0),
    _int32("RC_CHAN_CNT", 8),
    _real("RTL_RETURN_ALT", 60.0),
    _real("RTL_DESCEND_ALT", 10.0),
    _real("RTL_LAND_DELAY", -1.0),
    _real("NAV_ACC_RAD", 10.0),
    _real("MIS_TAKEOFF_ALT", 2.5),
)

_PARAM_TABLES: dict[str, tuple[SimParam, ...]] = {
    "ardupilot": _ARDUPILOT_PARAMS,
    "px4": _PX4_PARAMS,
}


def parameter_table(family: str) -> tuple[SimParam, ...]:
    """返回 family 的完整参数表，family 非法时抛出 ValueError。"""
    try:
        return _PARAM_TABLES[family]
    except KeyError as error:
        raise ValueError(f"未知的飞控家族：{family!r}") from error


def apply_uncalibrated(params: tuple[SimParam, ...]) -> list[SimParam]:
    """返回把罗盘偏移参数全置零后的参数表副本。"""
    return [
        replace(param, value=0.0) if param.name in _COMPASS_OFFSET_NAMES else param
        for param in params
    ]


def default_drop_indexes(count: int) -> tuple[int, ...]:
    """返回 param_drop 未指定序号时默认缺失的参数序号，均小于 count。"""
    return tuple(index for index in (5, 22, 39, 56, 73) if index < count)
