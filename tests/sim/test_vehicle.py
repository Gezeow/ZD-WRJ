"""模拟飞机自身的协议行为：直接使用 pymavlink 收发，不经过诊断软件连接层。"""

from __future__ import annotations

import time
from time import monotonic

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav

import _simhelp
from zdwrj.core.link.codec import MavCodec
from zdwrj.sim.params import default_drop_indexes
from zdwrj.sim.vehicle import SimVehicle

SYSID = 1
COMPID = 1


def _send_command(link: _simhelp.RawLink, command: int, param1: float = 0.0, param2: float = 0.0) -> None:
    link.send(lambda encoder: encoder.command_long_send(
        SYSID, COMPID, command, 0, param1, param2, 0, 0, 0, 0, 0,
    ))


def _set_interval(link: _simhelp.RawLink, msg_id: int, interval_us: float) -> None:
    _send_command(link, mav.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, interval_us)
    ack = link.wait(
        "COMMAND_ACK",
        predicate=lambda message: message.command == mav.MAV_CMD_SET_MESSAGE_INTERVAL,
    )
    assert ack.result == mav.MAV_RESULT_ACCEPTED


def _read_param_by_name(link: _simhelp.RawLink, name: bytes) -> mav.MAVLink_message:
    link.send(lambda encoder: encoder.param_request_read_send(SYSID, COMPID, name, -1))
    return link.wait("PARAM_VALUE", predicate=lambda message: message.param_id == name.decode())


def _read_param_by_index(link: _simhelp.RawLink, index: int) -> mav.MAVLink_message:
    link.send(lambda encoder: encoder.param_request_read_send(SYSID, COMPID, b"", index))
    return link.wait("PARAM_VALUE", predicate=lambda message: message.param_index == index)


def test_heartbeat_uses_family_and_armed_state(tcp_sim, raw_link) -> None:
    vehicle, _ = tcp_sim
    heartbeat = raw_link.wait("HEARTBEAT")
    assert heartbeat.type == mav.MAV_TYPE_QUADROTOR
    assert heartbeat.autopilot == mav.MAV_AUTOPILOT_ARDUPILOTMEGA
    assert heartbeat.base_mode & mav.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
    assert not heartbeat.base_mode & mav.MAV_MODE_FLAG_SAFETY_ARMED

    vehicle.set_armed(True)
    armed = raw_link.wait(
        "HEARTBEAT", predicate=lambda message: bool(message.base_mode & mav.MAV_MODE_FLAG_SAFETY_ARMED),
    )
    assert armed.autopilot == mav.MAV_AUTOPILOT_ARDUPILOTMEGA
    assert vehicle.armed


def test_px4_family_and_default_telemetry(sim_factory) -> None:
    vehicle, port = sim_factory(family="px4")
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        heartbeat = link.wait("HEARTBEAT")
        assert heartbeat.autopilot == mav.MAV_AUTOPILOT_PX4
        link.wait("ESTIMATOR_STATUS", timeout=2.0)
        # PX4 默认不发 ArduPilot 的 VIBRATION / EKF_STATUS_REPORT。
        assert link.count("VIBRATION") == 0
        assert link.count("EKF_STATUS_REPORT") == 0
    finally:
        link.close()
    assert vehicle.family == "px4"


def test_message_interval_changes_rate_stops_and_restores(raw_link) -> None:
    raw_link.clear()
    _set_interval(raw_link, mav.MAVLINK_MSG_ID_SYS_STATUS, 100_000)  # 10 Hz
    received = raw_link.wait_for_count("SYS_STATUS", 4, timeout=1.5)
    assert len(received) == 4

    _set_interval(raw_link, mav.MAVLINK_MSG_ID_SYS_STATUS, -1)  # 停发
    time.sleep(0.15)  # 等待在途帧到达
    raw_link.clear()
    time.sleep(0.5)
    assert raw_link.count("SYS_STATUS") == 0

    _set_interval(raw_link, mav.MAVLINK_MSG_ID_SYS_STATUS, 0)  # 恢复默认
    assert raw_link.wait("SYS_STATUS", timeout=1.5)


def test_parameters_list_complete_and_readable(raw_link) -> None:
    raw_link.clear()
    raw_link.send(lambda encoder: encoder.param_request_list_send(SYSID, COMPID))
    first = raw_link.wait("PARAM_VALUE", timeout=2.0)
    count = first.param_count
    assert count >= 50
    params = [first] + raw_link.wait_for_count("PARAM_VALUE", count - 1, timeout=3.0)
    assert sorted(param.param_index for param in params) == list(range(count))
    by_name = {param.param_id: param for param in params}
    assert len(by_name) == count
    assert all(len(name) <= 16 for name in by_name)
    for required in ("FS_EKF_THRESH", "MOT_SPIN_ARM", "FRAME_CLASS", "GPS_TYPE", "GPS1_TYPE",
                     "BATT_MONITOR", "LOG_DISARMED", "COMPASS_OFS_X"):
        assert required in by_name
    assert by_name["FS_EKF_THRESH"].param_value == pytest.approx(0.8, abs=1e-5)
    assert by_name["MOT_SPIN_ARM"].param_value == pytest.approx(0.10, abs=1e-5)
    assert by_name["COMPASS_OFS_X"].param_value == pytest.approx(-20.5, abs=1e-4)

    by_name_message = _read_param_by_name(raw_link, b"COMPASS_OFS_X")
    assert by_name_message.param_value == pytest.approx(-20.5, abs=1e-4)
    assert by_name_message.param_index == by_name["COMPASS_OFS_X"].param_index

    by_index_message = _read_param_by_index(raw_link, 0)
    assert by_index_message.param_id == "SYSID_THISMAV"
    assert by_index_message.param_index == 0


def test_param_drop_omits_configured_indexes(tcp_sim, raw_link) -> None:
    vehicle, _ = tcp_sim
    vehicle.inject("param_drop", indexes=(2, 11))
    raw_link.clear()
    raw_link.send(lambda encoder: encoder.param_request_list_send(SYSID, COMPID))
    first = raw_link.wait("PARAM_VALUE", timeout=2.0)
    count = first.param_count
    received = [first] + raw_link.wait_for_count("PARAM_VALUE", count - 3, timeout=3.0)
    indexes = sorted(param.param_index for param in received)
    assert indexes == sorted(set(range(count)) - {2, 11})

    # 未指定 indexes 时使用参数模块的默认缺失序号。
    vehicle.clear("param_drop")
    vehicle.inject("param_drop")
    raw_link.clear()
    raw_link.send(lambda encoder: encoder.param_request_list_send(SYSID, COMPID))
    first = raw_link.wait("PARAM_VALUE", timeout=2.0)
    default_missing = set(default_drop_indexes(first.param_count))
    received = [first] + raw_link.wait_for_count(
        "PARAM_VALUE", first.param_count - len(default_missing) - 1, timeout=3.0,
    )
    assert {param.param_index for param in received} == set(range(first.param_count)) - default_missing


def test_px4_parameters_include_mapping_table_names(sim_factory) -> None:
    _, port = sim_factory(family="px4")
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        link.send(lambda encoder: encoder.param_request_list_send(SYSID, COMPID))
        first = link.wait("PARAM_VALUE", timeout=2.0)
        assert first.param_count >= 50
        params = [first] + link.wait_for_count("PARAM_VALUE", first.param_count - 1, timeout=3.0)
    finally:
        link.close()
    by_name = {param.param_id: param for param in params}
    for required in ("CA_AIRFRAME", "GPS_1_CONFIG", "BAT1_SOURCE", "SDLOG_MODE", "CAL_MAG0_XOFF"):
        assert required in by_name
    assert by_name["CAL_MAG0_XOFF"].param_value != 0.0


def test_log_list_and_data_are_deterministic(raw_link) -> None:
    raw_link.clear()
    raw_link.send(lambda encoder: encoder.log_request_list_send(SYSID, COMPID, 0, 0xFFFF))
    entries = raw_link.wait_for_count("LOG_ENTRY", 3, timeout=2.0)
    assert sorted(entry.id for entry in entries) == [1, 2, 3]
    assert all(entry.num_logs == 3 and entry.last_log_num == 3 for entry in entries)
    assert all(entry.size > 0 and entry.time_utc > 0 for entry in entries)

    raw_link.send(lambda encoder: encoder.log_request_list_send(SYSID, COMPID, 3, 3))
    requested = raw_link.wait("LOG_ENTRY", timeout=2.0)
    assert requested.id == 3 and requested.last_log_num == 3 and requested.num_logs == 3

    raw_link.send(lambda encoder: encoder.log_request_data_send(SYSID, COMPID, 1, 0, 90))
    first = raw_link.wait("LOG_DATA", timeout=2.0)
    assert (first.id, first.ofs, first.count) == (1, 0, 90)
    chunk = bytes(first.data[:first.count])

    raw_link.send(lambda encoder: encoder.log_request_data_send(SYSID, COMPID, 1, 0, 90))
    second = raw_link.wait("LOG_DATA", timeout=2.0)
    assert (second.id, second.ofs, second.count) == (1, 0, 90)
    assert bytes(second.data[:second.count]) == chunk

    raw_link.send(lambda encoder: encoder.log_request_data_send(SYSID, COMPID, 1, 90, 90))
    next_chunk = bytes(raw_link.wait("LOG_DATA", timeout=2.0).data[:90])
    raw_link.send(lambda encoder: encoder.log_request_data_send(SYSID, COMPID, 1, 100, 10))
    third = raw_link.wait("LOG_DATA", timeout=2.0)
    assert (third.id, third.ofs, third.count) == (1, 100, 10)
    assert bytes(third.data[:third.count]) == next_chunk[10:20]


def test_log_download_refused_while_armed(tcp_sim, raw_link) -> None:
    vehicle, _ = tcp_sim
    raw_link.clear()
    vehicle.set_armed(True)
    raw_link.send(lambda encoder: encoder.log_request_data_send(SYSID, COMPID, 1, 0, 90))
    text = raw_link.wait("STATUSTEXT", timeout=2.0)
    assert text.text == "Disarm for log download"
    assert raw_link.count("LOG_DATA") == 0

    vehicle.set_armed(False)
    raw_link.send(lambda encoder: encoder.log_request_data_send(SYSID, COMPID, 1, 0, 90))
    assert raw_link.wait("LOG_DATA", timeout=2.0)


def test_version_requests_legacy_only(sim_factory) -> None:
    vehicle, port = sim_factory(version_response="legacy_only")
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        link.send(lambda encoder: encoder.command_long_send(
            SYSID, COMPID, mav.MAV_CMD_REQUEST_MESSAGE, 0,
            mav.MAVLINK_MSG_ID_AUTOPILOT_VERSION, 0, 0, 0, 0, 0, 0,
        ))
        link.wait("COMMAND_ACK")
        time.sleep(0.3)
        assert link.count("AUTOPILOT_VERSION") == 0

        link.send(lambda encoder: encoder.command_long_send(
            SYSID, COMPID, mav.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES, 0, 1, 0, 0, 0, 0, 0, 0,
        ))
        version = link.wait("AUTOPILOT_VERSION", timeout=1.5).to_dict()
        assert version["flight_sw_version"] == 0x04050700
        assert version["board_version"] == 51 << 16
        assert version["capabilities"]
    finally:
        link.close()
    assert vehicle.family == "ardupilot"


def test_no_version_fault_silences_all_version_requests(sim_factory) -> None:
    vehicle, port = sim_factory(faults={"no_version"})
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        link.send(lambda encoder: encoder.command_long_send(
            SYSID, COMPID, mav.MAV_CMD_REQUEST_MESSAGE, 0,
            mav.MAVLINK_MSG_ID_AUTOPILOT_VERSION, 0, 0, 0, 0, 0, 0,
        ))
        link.send(lambda encoder: encoder.command_long_send(
            SYSID, COMPID, mav.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES, 0, 1, 0, 0, 0, 0, 0, 0,
        ))
        link.wait_for_count("COMMAND_ACK", 2, timeout=1.5)
        time.sleep(0.4)
        assert link.count("AUTOPILOT_VERSION") == 0
    finally:
        link.close()
    assert vehicle.active_faults == ("no_version",)


def test_stop_releases_tcp_port() -> None:
    vehicle = SimVehicle()
    port = vehicle.serve_tcp(port=0)
    vehicle.start()
    client = _simhelp.RawLink(port)
    client.wait("HEARTBEAT")
    client.close()

    started = monotonic()
    vehicle.stop()
    assert monotonic() - started < 1.0

    other = SimVehicle()
    try:
        assert other.serve_tcp(port=port) == port
        other.start()
    finally:
        other.stop()


def test_attach_with_pair_transport() -> None:
    vehicle_end, gcs_end = _simhelp.make_pair()
    vehicle = SimVehicle()
    vehicle.attach(vehicle_end)
    vehicle.start()
    try:
        codec = MavCodec(lambda data: gcs_end.write(data))
        deadline = monotonic() + 2.0
        heartbeat = None
        while heartbeat is None and monotonic() < deadline:
            for message in codec.parse(gcs_end.read(0.05)):
                if message.get_type() == "HEARTBEAT":
                    heartbeat = message
        assert heartbeat is not None
        assert heartbeat.autopilot == mav.MAV_AUTOPILOT_ARDUPILOTMEGA

        codec.mav.param_request_read_send(SYSID, COMPID, b"MOT_SPIN_ARM", -1)
        deadline = monotonic() + 2.0
        param = None
        while param is None and monotonic() < deadline:
            for message in codec.parse(gcs_end.read(0.05)):
                if message.get_type() == "PARAM_VALUE" and message.param_id == "MOT_SPIN_ARM":
                    param = message
        assert param is not None
        assert param.param_value == pytest.approx(0.10, abs=1e-5)
    finally:
        vehicle.stop()
