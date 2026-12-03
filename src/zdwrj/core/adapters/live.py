"""实时 MAVLink 遥测到统一信号的转换和录制。"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from logging import getLogger
from math import hypot, isfinite
from threading import Lock
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..link.cancel import CancelToken
from ..link.connection import Connection
from ..model.enums import Family, Source
from ..model.params import Param
from ..model.signal import SignalBuilder
from ..model.snapshot import CapabilityItem, Snapshot
from ..model.vehicle import VehicleInfo

_logger = getLogger(__name__)
_POLL_S = 0.05
_U8_MAX = 0xFF
_U16_MAX = 0xFFFF
_I16_MAX = 0x7FFF
_I16_MIN = -0x8000
_AXES = ("x", "y", "z")
_IMU_INSTANCES = {"RAW_IMU": 0, "SCALED_IMU2": 1, "SCALED_IMU3": 2}
_BARO_INSTANCES = {"SCALED_PRESSURE": 0, "SCALED_PRESSURE2": 1, "SCALED_PRESSURE3": 2}


def _volts(millivolts: int) -> float | None:
    return millivolts / 1000 if 0 <= millivolts < _U16_MAX else None


def _amps(centiamps: int) -> float | None:
    return centiamps / 100 if centiamps != -1 else None


def _fraction(value: int, maximum: int) -> float | None:
    return value / maximum if 0 <= value <= maximum else None


def _degrees_c(centidegrees: int) -> float | None:
    return centidegrees / 100 if centidegrees not in {_I16_MIN, _I16_MAX} else None


def _gauss(milligauss: float) -> float:
    return milligauss / 1000


def _coordinate(degrees_e7: int, limit: int) -> float | None:
    return degrees_e7 / 10_000_000 if abs(degrees_e7) <= limit * 10_000_000 else None


def _height(millimetres: int) -> float:
    return millimetres / 1000


def _hdop(eph: int) -> float | None:
    return eph / 100 if 0 <= eph < _U16_MAX else None


def _speed(centimetres_per_second: int) -> float | None:
    return centimetres_per_second / 100 if 0 <= centimetres_per_second < _U16_MAX else None


def _acceleration(milli_g: int) -> float:
    return milli_g * 9.80665 / 1000


def _angular_velocity(milliradians_per_second: int) -> float:
    return milliradians_per_second / 1000


def _pressure(hectopascals: float) -> float | None:
    return hectopascals * 100 if hectopascals > 0 else None


def _output(pulse_us: int, minimum_us: float, maximum_us: float) -> float | None:
    if not 0 < pulse_us < _U16_MAX:
        return None
    if not (isfinite(minimum_us) and isfinite(maximum_us) and 0 < minimum_us < maximum_us):
        minimum_us, maximum_us = 1000.0, 2000.0
    return min(1.0, max(0.0, (pulse_us - minimum_us) / (maximum_us - minimum_us)))


class _Telemetry:
    def __init__(self, family: Family, params: Mapping[str, Param]) -> None:
        self.family = family
        self.params = params
        self.signals: dict[str, SignalBuilder] = {}

    def _add(
        self, t: float, name: str, unit: str, raw: str, value: float | None, *, preferred: bool = False,
    ) -> None:
        if value is None or not isfinite(value):
            return
        builder = self.signals.get(name)
        if builder is None or (preferred and builder.raw_field != raw):
            builder = SignalBuilder(name, unit, Source.live, raw)
            self.signals[name] = builder
        if builder.raw_field == raw:
            builder.add(t, value)

    def sys_status(self, message: mav.MAVLink_sys_status_message, t: float) -> None:
        # drop_rate_comm 以百分之一百分点报告，load 以十分之一百分点报告。
        for name, unit, key, value in (
            ("battery.voltage[0]", "V", "voltage_battery", _volts(message.voltage_battery)),
            ("battery.current[0]", "A", "current_battery", _amps(message.current_battery)),
            ("battery.remaining[0]", "1", "battery_remaining", _fraction(message.battery_remaining, 100)),
            ("link.drop_rate[0]", "1", "drop_rate_comm", _fraction(message.drop_rate_comm, 10_000)),
            ("sys.load[0]", "1", "load", _fraction(message.load, 1000)),
        ):
            self._add(t, name, unit, f"SYS_STATUS.{key}", value)

    def battery(self, message: mav.MAVLink_battery_status_message, t: float) -> None:
        index = message.id
        voltages = message.voltages
        for offset, mv in enumerate(voltages):
            self._add(t, f"battery.cell_voltage_{offset + 1}[{index}]", "V",
                      f"BATTERY_STATUS.voltages[{offset}]", _volts(mv))
        # 基础字段有十个有效电芯时才采信扩展槽位。扩展中的 0 表示未提供。
        if len(voltages) == 10 and all(0 <= mv < _U16_MAX for mv in voltages):
            for offset, mv in enumerate(getattr(message, "voltages_ext", ())):
                if mv > 0:
                    self._add(t, f"battery.cell_voltage_{offset + 11}[{index}]", "V",
                              f"BATTERY_STATUS.voltages_ext[{offset}]", _volts(mv))
        self._add(t, f"battery.temperature[{index}]", "°C", "BATTERY_STATUS.temperature",
                  _degrees_c(message.temperature))
        self._add(t, f"battery.current[{index}]", "A", "BATTERY_STATUS.current_battery",
                  _amps(message.current_battery), preferred=True)

    def imu(self, message: mav.MAVLink_message, t: float) -> None:
        kind = message.get_type()
        slot = _IMU_INSTANCES[kind]
        magnet = (message.xmag, message.ymag, message.zmag)
        magnetic_data = any(magnet)
        for axis, magnetic in zip(_AXES, magnet):
            self._add(t, f"imu.accel_{axis}[{slot}]", "m/s²", f"{kind}.{axis}acc",
                      _acceleration(getattr(message, f"{axis}acc")))
            self._add(t, f"imu.gyro_{axis}[{slot}]", "rad/s", f"{kind}.{axis}gyro",
                      _angular_velocity(getattr(message, f"{axis}gyro")))
            if magnetic_data:
                self._add(t, f"mag.{axis}[{slot}]", "G", f"{kind}.{axis}mag", _gauss(magnetic))
        if magnetic_data:
            self._add(t, f"mag.field[{slot}]", "G", f"{kind}.xmag,ymag,zmag", _gauss(hypot(*magnet)))
        temperature = getattr(message, "temperature", 0)
        if temperature:
            self._add(t, f"imu.temperature[{slot}]", "°C", f"{kind}.temperature", _degrees_c(temperature))

    def vibration(self, message: mav.MAVLink_vibration_message, t: float) -> None:
        for index, axis in enumerate(_AXES):
            self._add(t, f"vibration.{axis}[0]", "m/s²", f"VIBRATION.vibration_{axis}",
                      getattr(message, f"vibration_{axis}"))
            self._add(t, f"vibration.clip[{index}]", "count", f"VIBRATION.clipping_{index}",
                      getattr(message, f"clipping_{index}"))

    def baro(self, message: mav.MAVLink_message, t: float) -> None:
        kind = message.get_type()
        index = _BARO_INSTANCES[kind]
        self._add(t, f"baro.pressure[{index}]", "Pa", f"{kind}.press_abs", _pressure(message.press_abs))
        self._add(t, f"baro.temperature[{index}]", "°C", f"{kind}.temperature", _degrees_c(message.temperature))

    def gps(self, message: mav.MAVLink_message, t: float) -> None:
        kind = message.get_type()
        index = 0 if kind == "GPS_RAW_INT" else 1
        fix = message.fix_type
        self._add(t, f"gps.fix_type[{index}]", "1", f"{kind}.fix_type", fix if 0 <= fix <= 6 else None)
        satellites = message.satellites_visible
        self._add(t, f"gps.satellites[{index}]", "count", f"{kind}.satellites_visible",
                  satellites if 0 <= satellites < _U8_MAX else None)
        self._add(t, f"gps.hdop[{index}]", "1", f"{kind}.eph", _hdop(message.eph))
        if mav.GPS_FIX_TYPE_2D_FIX <= fix <= mav.GPS_FIX_TYPE_PPP:
            self._add(t, f"gps.lat[{index}]", "°", f"{kind}.lat", _coordinate(message.lat, 90))
            self._add(t, f"gps.lon[{index}]", "°", f"{kind}.lon", _coordinate(message.lon, 180))
            self._add(t, f"gps.speed[{index}]", "m/s", f"{kind}.vel", _speed(message.vel))
        if mav.GPS_FIX_TYPE_3D_FIX <= fix <= mav.GPS_FIX_TYPE_PPP:
            self._add(t, f"gps.alt[{index}]", "m", f"{kind}.alt", _height(message.alt))

    def ekf(self, message: mav.MAVLink_ekf_status_report_message, t: float) -> None:
        for quantity, field in (
            ("vel_var", "velocity_variance"), ("pos_h_var", "pos_horiz_variance"),
            ("pos_v_var", "pos_vert_variance"), ("compass_var", "compass_variance"),
            ("terrain_var", "terrain_alt_variance"),
        ):
            value = getattr(message, field, None)
            self._add(t, f"ekf.{quantity}[0]", "1", f"EKF_STATUS_REPORT.{field}",
                      value if value is not None and value >= 0 else None)

    def servo(self, message: mav.MAVLink_servo_output_raw_message, t: float) -> None:
        for slot in range(1, 17):
            field = f"servo{slot}_raw"
            pulse = getattr(message, field, 0)
            if pulse in {0, _U16_MAX}:
                continue
            channel = message.port * 8 + slot
            if self.family is Family.px4:
                minimum_key, maximum_key = f"PWM_MAIN_MIN{channel}", f"PWM_MAIN_MAX{channel}"
            else:
                minimum_key, maximum_key = f"SERVO{channel}_MIN", f"SERVO{channel}_MAX"
            minimum, maximum = self.params.get(minimum_key), self.params.get(maximum_key)
            bounds = (minimum.value, maximum.value) if minimum is not None and maximum is not None else (1000, 2000)
            self._add(t, f"motor.output[{channel - 1}]", "1", f"SERVO_OUTPUT_RAW.{field}", _output(pulse, *bounds))

    def rc(self, message: mav.MAVLink_rc_channels_message, t: float) -> None:
        for channel in range(1, min(message.chancount, 18) + 1):
            field = f"chan{channel}_raw"
            value = getattr(message, field, 0)
            if 0 < value < _U16_MAX:
                self._add(t, f"rc.ch_{channel}[0]", "µs", f"RC_CHANNELS.{field}", value)
        self._add(t, "rc.rssi[0]", "1", "RC_CHANNELS.rssi", _fraction(message.rssi, 254))

    def radio(self, message: mav.MAVLink_radio_status_message, t: float) -> None:
        self._add(t, "link.rssi[0]", "1", "RADIO_STATUS.rssi", _fraction(message.rssi, 254))
        self._add(t, "link.noise[0]", "1", "RADIO_STATUS.noise", _fraction(message.noise, 254))

    def heartbeat(self, message: mav.MAVLink_heartbeat_message, t: float) -> None:
        self._add(t, "sys.armed[0]", "1", "HEARTBEAT.base_mode",
                  int(bool(message.base_mode & mav.MAV_MODE_FLAG_SAFETY_ARMED)))


_DECODERS = {
    "SYS_STATUS": _Telemetry.sys_status,
    "BATTERY_STATUS": _Telemetry.battery,
    **dict.fromkeys(_IMU_INSTANCES, _Telemetry.imu),
    "VIBRATION": _Telemetry.vibration,
    **dict.fromkeys(_BARO_INSTANCES, _Telemetry.baro),
    "GPS_RAW_INT": _Telemetry.gps,
    "GPS2_RAW": _Telemetry.gps,
    "EKF_STATUS_REPORT": _Telemetry.ekf,
    "SERVO_OUTPUT_RAW": _Telemetry.servo,
    "RC_CHANNELS": _Telemetry.rc,
    "RADIO_STATUS": _Telemetry.radio,
    "HEARTBEAT": _Telemetry.heartbeat,
}


def record_telemetry(
    conn: Connection, *, duration: float = 15.0, cancel: CancelToken | None = None,
    progress: Callable[[float, float], None] | None = None, params: Mapping[str, Param] | None = None,
    capability: Mapping[str, CapabilityItem] | None = None,
) -> Snapshot:
    """被动录制 duration 秒的遥测。progress 接收已录制秒数及总秒数。

    信号时间从本次录制开始计，携带提供的参数和能力表。连接关闭或取消时保留部分录制。
    """
    vehicle = conn.vehicle_info
    if vehicle is None:
        try:
            vehicle = conn.identify(timeout=0)
        except Exception:
            _logger.exception("telemetry_identity_unavailable 录制无法读取飞机信息")
            vehicle = VehicleInfo()
    recording = _Telemetry(vehicle.family, params or {})
    messages: list[tuple[float, mav.MAVLink_message]] = []
    lock = Lock()
    duration = max(0.0, duration)
    started = monotonic()
    accepting = True

    def receive(message: mav.MAVLink_message) -> None:
        elapsed = monotonic() - started
        if message.get_type() in _DECODERS and elapsed <= duration:
            with lock:
                if accepting and (cancel is None or not cancel.cancelled):
                    messages.append((elapsed, message))

    def notify(elapsed: float) -> None:
        nonlocal progress
        if progress is not None:
            try:
                progress(min(elapsed, duration), duration)
            except Exception:
                _logger.exception("telemetry_progress_failed 遥测进度回调失败")
                progress = None

    subscriber = conn.subscribe(receive)
    ended = False
    try:
        notify(0)
        while monotonic() - started < duration:
            remaining = duration - (monotonic() - started)
            if not conn.wait_for_telemetry(min(_POLL_S, remaining), cancel):
                ended = True
                break
            notify(monotonic() - started)
    finally:
        with lock:
            accepting = False
        conn.unsubscribe(subscriber)

    elapsed = min(duration, monotonic() - started)
    was_cancelled = cancel is not None and cancel.cancelled
    for t, message in messages:
        try:
            _DECODERS[message.get_type()](recording, message, t)
        except (ValueError, TypeError, AttributeError, OverflowError) as error:
            _logger.warning("telemetry_frame_invalid 遥测字段无法转换", exc_info=error, extra={
                "data": {"type": message.get_type()},
            })
    source = {"source": Source.live, "duration_s": elapsed}
    if was_cancelled:
        source["reason"] = "已取消"
    elif ended:
        source["reason"] = "链路已关闭"
    snapshot = Snapshot(
        vehicle=replace(vehicle, armed=conn.telemetry_snapshot()[2]), params=dict(params or {}),
        capability=dict(capability or {}), sources=[source],
    )
    snapshot.add_signals(builder.build() for builder in recording.signals.values())
    return snapshot
