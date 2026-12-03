from concurrent.futures import ThreadPoolExecutor
from threading import Event

import numpy as np
import pytest
from _sim_collection import linked_sim
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.adapters import live
from zdwrj.core.adapters.live import record_telemetry
from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.model.enums import Family, Source
from zdwrj.core.model.params import Param
from zdwrj.core.model.signal import parse_signal_name
from zdwrj.core.model.snapshot import CapabilityItem
from zdwrj.sim import vehicle as sim_vehicle


@pytest.mark.parametrize("convert,args,expected", [
    (live._volts, (15_600,), 15.6),
    (live._amps, (375,), 3.75),
    (live._fraction, (75, 100), 0.75),
    (live._degrees_c, (2950,), 29.5),
    (live._gauss, (370,), 0.37),
    (live._coordinate, (-122_000_000, 180), -12.2),
    (live._height, (123_456,), 123.456),
    (live._hdop, (155,), 1.55),
    (live._output, (1450, 1100, 1800), 0.5),
    (live._fraction, (127, 254), 0.5),
    (live._acceleration, (1000,), 9.80665),
    (live._angular_velocity, (-785,), -0.785),
    (live._pressure, (1013.25,), 101_325),
    (live._speed, (268,), 2.68),
])
def test_unit_conversions(convert, args, expected):
    assert convert(*args) == pytest.approx(expected)


def _battery(current, temperature=3100, voltages=None):
    return mav.MAVLink_battery_status_message(
        0, 0, 0, temperature, [4000] + [65535] * 9 if voltages is None else voltages, current, -1, -1, 50,
        voltages_ext=(4010, 0, 0, 0),
    )


def test_battery_current_source_priority_and_invalid_values():
    status = mav.MAVLink_sys_status_message(0, 0, 0, 350, 65535, 480, -1, 250, 0, 0, 0, 0, 0)
    collector = live._Telemetry(Family.ardupilot, {})
    collector.sys_status(status, 0)
    collector.battery(_battery(-1, 32767), 0.5)
    assert collector.signals["battery.current[0]"].build().v.tolist() == [4.8]
    assert "battery.temperature[0]" not in collector.signals
    collector.battery(_battery(525), 1)
    collector.sys_status(status, 2)
    selected = collector.signals["battery.current[0]"].build()
    assert selected.raw_field == "BATTERY_STATUS.current_battery"
    assert selected.t.tolist() == [1] and selected.v.tolist() == [5.25]
    assert "battery.voltage[0]" not in collector.signals and "battery.remaining[0]" not in collector.signals
    assert collector.signals["link.drop_rate[0]"].build().v.tolist() == [0.025, 0.025]
    assert "battery.cell_voltage_2[0]" not in collector.signals
    assert "battery.cell_voltage_11[0]" not in collector.signals


def test_battery_keeps_measured_zero_and_handles_extension_sentinels():
    collector = live._Telemetry(Family.ardupilot, {})
    collector.battery(_battery(100, voltages=[0] + [4000] * 9), 0)
    assert collector.signals["battery.cell_voltage_1[0]"].build().v.tolist() == [0.0]
    extension = collector.signals["battery.cell_voltage_11[0]"]
    assert extension.raw_field == "BATTERY_STATUS.voltages_ext[0]" and extension.build().v.tolist() == [4.01]
    assert "battery.cell_voltage_12[0]" not in collector.signals


@pytest.mark.parametrize("family,prefix", [(Family.ardupilot, "SERVO"), (Family.px4, "PWM_MAIN_")])
def test_servo_maps_using_parameters_and_defaults_and_skips_unused_channels(family, prefix):
    keys = (f"{prefix}1_MIN", f"{prefix}1_MAX") if family is Family.ardupilot else ("PWM_MAIN_MIN1", "PWM_MAIN_MAX1")
    params = {keys[0]: Param(keys[0], 1300), keys[1]: Param(keys[1], 1700)}
    collector = live._Telemetry(family, params)
    frame = mav.MAVLink_servo_output_raw_message(0, 0, 1400, 1500, 65535, 0, 0, 0, 0, 0)
    collector.servo(frame, 0)
    assert set(collector.signals) == {"motor.output[0]", "motor.output[1]"}
    assert collector.signals["motor.output[0]"].build().v.tolist() == [0.25]
    assert collector.signals["motor.output[1]"].build().v.tolist() == [0.5]


@pytest.mark.parametrize("fix_type", [1, 255])
def test_invalid_rc_and_gps_fields_are_ignored(fix_type):
    collector = live._Telemetry(Family.ardupilot, {})
    collector.gps(mav.MAVLink_gps_raw_int_message(0, fix_type, 0, 0, 0, 65535, 65535, 65535, 0, 255), 0)
    collector.rc(mav.MAVLink_rc_channels_message(0, 4, 0, 65535, 1500, 1100, *([1700] * 14), 255), 0)
    expected = {"rc.ch_3[0]", "rc.ch_4[0]"}
    if fix_type == 1:
        expected.add("gps.fix_type[0]")
    assert set(collector.signals) == expected
    assert collector.signals["rc.ch_3[0]"].unit == "µs"


def test_fault_recording_matches_names_units_and_expected_magnitudes(monkeypatch):
    allowed = {
        "battery": {"voltage": "V", "current": "A", "temperature": "°C", "remaining": "1"},
        "imu": {**{f"accel_{axis}": "m/s²" for axis in "xyz"}, **{f"gyro_{axis}": "rad/s" for axis in "xyz"},
                "temperature": "°C"},
        "vibration": {"x": "m/s²", "y": "m/s²", "z": "m/s²", "clip": "count"},
        "baro": {"pressure": "Pa", "temperature": "°C"},
        "gps": {"fix_type": "1", "satellites": "count", "hdop": "1", "lat": "°", "lon": "°", "alt": "m", "speed": "m/s"},
        "ekf": {name: "1" for name in ("vel_var", "pos_h_var", "pos_v_var", "compass_var", "terrain_var")},
        "motor": {"output": "1"}, "rc": {"rssi": "1"},
        "link": {"drop_rate": "1", "rssi": "1", "noise": "1"}, "sys": {"armed": "1", "load": "1"},
    }
    capabilities = {"mag": CapabilityItem(False, False, "无罗盘")}
    params = {"SERVO1_MIN": Param("SERVO1_MIN", 1100)}
    duration = 0.65
    monkeypatch.setattr(sim_vehicle, "_HEARTBEAT_PERIOD_S", 0.2)
    with linked_sim(faults={"no_compass", "cell_imbalance", "high_vibration"}) as (_, conn):
        info = conn.identify(timeout=1.0)
        amounts = []
        result = record_telemetry(
            conn, duration=duration, capability=capabilities, params=params,
            progress=lambda elapsed, total: amounts.append((elapsed, total)),
        )
    assert result.vehicle.uid == info.uid and result.params == params and result.capability == capabilities
    assert {"sys.armed[0]", "gps.lat[0]", "baro.temperature[0]", "rc.ch_1[0]", "motor.output[0]"} <= result.signals.keys()
    assert not any(name.startswith("mag.") for name in result.signals)
    cells = [float(item.v.mean()) for name, item in result.signals.items() if name.startswith("battery.cell_voltage_")]
    assert len(cells) >= 4 and max(cells) - min(cells) == pytest.approx(0.2, abs=0.04)
    assert result.signals["vibration.x[0]"].v.mean() == pytest.approx(45, abs=2)
    for signal in result.signals.values():
        sub, qty, _ = parse_signal_name(signal.name)
        if sub == "battery" and qty.startswith("cell_voltage_"):
            assert signal.unit == "V"
        elif sub == "rc" and qty.startswith("ch_"):
            assert signal.unit == "µs"
        else:
            assert allowed[sub][qty] == signal.unit
        assert signal.source is Source.live and signal.raw_field
        assert all(0 <= point <= duration for point in signal.t)
        assert np.all(signal.t[:-1] <= signal.t[1:])
    assert amounts[0] == (0, duration) and amounts[-1][0] == pytest.approx(duration, abs=0.05)


def test_cancelling_recording_keeps_partial_signals(open_vehicle, pack_vehicle):
    conn, wire = open_vehicle()
    entered = Event()
    token = CancelToken()

    def progress(elapsed, duration):
        if elapsed >= 0.12:
            token.cancel("测试取消")
        entered.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(record_telemetry, conn, duration=5, cancel=token, progress=progress)
        assert entered.wait(1)
        wire.incoming.put(pack_vehicle(mav.MAVLink_vibration_message(0, 10, 20, 30, 3, 2, 1)))
        snap = pending.result(timeout=1)
    assert snap.sources[0]["reason"] == "已取消"
    assert snap.signals["vibration.z[0]"].v.tolist() == [30]
