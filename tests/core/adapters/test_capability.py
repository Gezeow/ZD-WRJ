import ast
import inspect
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from _sim_collection import linked_sim
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.adapters.capability import apply_param_expectations, probe_capabilities
from zdwrj.core.collect.params import fetch_params
from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.link.discovery import Endpoint
from zdwrj.core.model.enums import Family
from zdwrj.core.model.params import Param
from zdwrj.core.model.snapshot import CapabilityItem

_MISSING = "飞控声明存在但无数据，可能断线或掉电"


def _sys_status(present, enabled=0, health=0):
    return mav.MAVLink_sys_status_message(present, enabled, health, 0, 11000, -1, 60, 0, 0, 0, 0, 0, 0)


def _raw_imu():
    return mav.MAVLink_raw_imu_message(12, 1, 2, 3, 4, 5, 6, 7, 8, 9)


def _assert_chinese_reasons(capability):
    for entry in capability.values():
        assert re.search(r"[\u4e00-\u9fff]", entry.reason)


def test_capability_reads_connection_through_public_f2_methods():
    tree = ast.parse(inspect.getsource(probe_capabilities))
    accesses = {
        node.attr for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "conn"
    }
    assert {"telemetry_snapshot", "wait_for_telemetry"} <= accesses
    assert not any(name.startswith("_") for name in accesses)


def test_zero_mag_samples_and_configured_gps_without_data():
    with linked_sim(faults={"no_compass", "gps_missing"}) as (_, conn):
        vehicle = conn.identify(timeout=1)
        capability = probe_capabilities(conn, duration=0.48)
        params = fetch_params(conn, timeout=1).params
    assert not capability["mag"].can_check and not capability["mag"].expected
    assert capability["mag"].reason == "磁场数据全为 0，可能未安装或未启用罗盘"
    apply_param_expectations(capability, params, vehicle.family)
    assert capability["gps"].expected and not capability["gps"].can_check
    assert "参数已配置 GPS_TYPE=1，" in capability["gps"].reason


@pytest.mark.parametrize("family,settings,expected", [
    (Family.ardupilot, {"GPS1_TYPE": 2, "COMPASS_ENABLE": 1, "BATT_MONITOR": 0}, {"mag", "gps"}),
    (Family.px4, {"GPS_1_CONFIG": 0, "BAT1_SOURCE": 0}, {"battery"}),
    (Family.px4, {"GPS_1_CONFIG": 2, "BAT1_SOURCE": -1}, {"gps"}),
])
def test_parameter_expectations_preserve_data_and_passive_context(family, settings, expected):
    params = {key: Param(key, value) for key, value in settings.items()}
    capability = {key: CapabilityItem(False, False, "无对应遥测（只听模式）") for key in ("gps", "mag", "battery")}
    assert apply_param_expectations(capability, params, family) is capability
    assert {group for group, item in capability.items() if item.expected} == expected
    for item in capability.values():
        assert not item.can_check and "只听模式" in item.reason
    assert all("参数已配置" in capability[name].reason for name in expected)


def test_active_probe_requests_exact_rates_and_reports_missing_declared_sensors(
    open_vehicle, pack_frame, pack_vehicle, caplog,
):
    caplog.set_level(logging.INFO, logger="zdwrj.core.adapters.capability")
    present = mav.MAV_SYS_STATUS_SENSOR_GPS | mav.MAV_SYS_STATUS_SENSOR_ABSOLUTE_PRESSURE | mav.MAV_SYS_STATUS_SENSOR_BATTERY
    enabled = mav.MAV_SYS_STATUS_SENSOR_GPS | mav.MAV_SYS_STATUS_SENSOR_BATTERY
    health = mav.MAV_SYS_STATUS_SENSOR_BATTERY
    vibration = mav.MAVLink_vibration_message(12, 1, 2, 3, 0, 0, 0)
    pressure = mav.MAVLink_scaled_pressure_message(10, 1030, 10, 2900)
    replies = {
        mav.MAVLINK_MSG_ID_SYS_STATUS: pack_vehicle(_sys_status(present, enabled, health)),
        mav.MAVLINK_MSG_ID_RAW_IMU: pack_vehicle(_raw_imu()),
        mav.MAVLINK_MSG_ID_VIBRATION: pack_vehicle(vibration),
        mav.MAVLINK_MSG_ID_SCALED_PRESSURE: pack_frame(pressure, sysid=6, compid=17),
    }

    def respond(msg):
        if msg.get_type() == "COMMAND_LONG" and msg.command == mav.MAV_CMD_SET_MESSAGE_INTERVAL and msg.param2:
            return replies.get(round(msg.param1))
        return None

    conn, wire = open_vehicle(respond=respond)
    capability = probe_capabilities(conn, duration=0.4)
    requested_hz = {
        mav.mavlink_map[int(msg.param1)].msgname: round(1_000_000 / msg.param2)
        for _, msg in wire.sent_frames("COMMAND_LONG")
    }
    assert requested_hz == {
        "SYS_STATUS": 2, "BATTERY_STATUS": 2, "GPS_RAW_INT": 5, "GPS2_RAW": 5, "VIBRATION": 5,
        "RAW_IMU": 10, "SCALED_IMU2": 10, "SCALED_IMU3": 10, "SCALED_PRESSURE": 5,
        "EKF_STATUS_REPORT": 2, "ESTIMATOR_STATUS": 2, "SERVO_OUTPUT_RAW": 10, "RC_CHANNELS": 5,
        "RADIO_STATUS": 1, "ESC_TELEMETRY_1_TO_4": 5,
    }
    assert {
        "imu", "mag", "baro", "gps", "battery", "rc", "motor_output", "esc_telemetry", "ekf", "vibration", "radio_link",
    } <= capability.keys()
    for name in ("gps", "battery", "baro"):
        assert capability[name].expected and not capability[name].can_check and capability[name].reason == _MISSING
    for name in ("imu", "mag", "vibration"):
        assert capability[name].can_check and capability[name].expected
    assert not capability["rc"].expected and not capability["rc"].can_check
    _assert_chinese_reasons(capability)
    data = next(record.data for record in caplog.records if record.message.startswith("capability_probe_complete"))
    assert json.loads(json.dumps(data))["sensor_masks"] == {"present": present, "enabled": enabled, "health": health}
    assert data["counts"]["RAW_IMU"] == 1 and "SCALED_PRESSURE" not in data["counts"]
    assert data["rates_hz"]["RAW_IMU"] == 1 / data["elapsed_s"]
    assert not data["passive"] and not data["cancelled"]


def test_armed_probe_observes_cached_telemetry_and_modem_status_without_requests(open_vehicle, pack_vehicle, pack_frame):
    conn, wire = open_vehicle(armed=True, endpoint=Endpoint("radio", "COM2", 57600, "untouched"))
    modem = mav.MAVLink_radio_status_message(81, 80, 91, 20, 20, 0, 0)
    wire.incoming.put(pack_vehicle(_sys_status(mav.MAV_SYS_STATUS_SENSOR_GPS)) + pack_vehicle(_raw_imu()))
    wire.incoming.put(pack_frame(modem, sysid=51, compid=68))
    capability = probe_capabilities(conn, duration=0.22)
    assert capability["imu"].can_check and capability["radio_link"].can_check
    assert capability["gps"].expected and not capability["gps"].can_check
    assert _MISSING in capability["gps"].reason
    assert all("只听模式" in entry.reason for entry in capability.values())
    _assert_chinese_reasons(capability)
    assert probe_capabilities(conn, duration=0) == capability
    conn.close()
    assert not wire.sent_frames("COMMAND_LONG")
    assert wire.sent_frames("HEARTBEAT")


def test_capability_cancel_returns_observations_and_pre_cancel_sends_no_rate_requests(open_vehicle, caplog):
    caplog.set_level(logging.INFO, logger="zdwrj.core.adapters.capability")
    active = CancelToken()
    conn, wire = open_vehicle()
    with ThreadPoolExecutor(max_workers=1) as caller:
        pending = caller.submit(probe_capabilities, conn, 5.0, active)
        wire.sent_frames("COMMAND_LONG", minimum=1)
        active.cancel("用户取消")
        assert pending.result(timeout=0.7)["imu"].can_check is False

    pre_cancelled_conn, pre_cancelled_wire = open_vehicle()
    probe_capabilities(pre_cancelled_conn, duration=5, cancel=active)
    pre_cancelled_wire.sent_frames("HEARTBEAT", minimum=1)
    pre_cancelled_conn.close()
    assert not pre_cancelled_wire.sent_frames("COMMAND_LONG")
    logged = [record.data for record in caplog.records if record.message.startswith("capability_probe_complete")]
    assert len(logged) == 2 and all(item["cancelled"] for item in logged)
