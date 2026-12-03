"""故障注入的表现：传感器声明、数据缺失与数值变化。"""

from __future__ import annotations

import time

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav

import _simhelp

SYSID = 1
COMPID = 1


def test_gps_missing_keeps_present_bit_but_stops_gps_messages(sim_factory) -> None:
    vehicle, port = sim_factory(faults={"gps_missing"})
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        status = link.wait("SYS_STATUS", timeout=2.0)
        assert status.onboard_control_sensors_present & mav.MAV_SYS_STATUS_SENSOR_GPS
        # 再等到一条 SYS_STATUS，确认这段时间确实没有任何 GPS 消息。
        link.wait_for_count("SYS_STATUS", 1, timeout=1.5)
        assert link.count("GPS_RAW_INT") == 0
    finally:
        link.close()
    assert "gps_missing" in vehicle.active_faults


def test_no_compass_clears_declaration_and_magnetometer_fields(sim_factory) -> None:
    _, port = sim_factory(faults={"no_compass"})
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        status = link.wait("SYS_STATUS", timeout=2.0)
        assert not status.onboard_control_sensors_present & mav.MAV_SYS_STATUS_SENSOR_3D_MAG
        raw = link.wait("RAW_IMU", timeout=2.0)
        assert (raw.xmag, raw.ymag, raw.zmag) == (0, 0, 0)
    finally:
        link.close()


@pytest.mark.parametrize(
    ("family", "offset_name"),
    [("ardupilot", "COMPASS_OFS_X"), ("px4", "CAL_MAG0_XOFF")],
)
def test_compass_uncalibrated_zeroes_offset_parameters(sim_factory, family: str, offset_name: str) -> None:
    _, port = sim_factory(family=family, faults={"compass_uncalibrated"})
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        link.send(lambda encoder: encoder.param_request_read_send(
            SYSID, COMPID, offset_name.encode(), -1,
        ))
        param = link.wait("PARAM_VALUE", predicate=lambda message: message.param_id == offset_name)
        assert param.param_value == 0.0
    finally:
        link.close()


def test_cell_imbalance_lowers_one_cell(sim_factory) -> None:
    _, port = sim_factory(faults={"cell_imbalance"})
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        battery = link.wait("BATTERY_STATUS", timeout=2.0)
        cells = list(battery.voltages[:4])
        assert cells == [3850, 3850, 3850, 3650]
        assert cells[-1] == cells[0] - 200  # 0.2 V
    finally:
        link.close()


def test_high_vibration_sets_45_and_increments_clipping(sim_factory) -> None:
    _, port = sim_factory(faults={"high_vibration"})
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        first, second = link.wait_for_count("VIBRATION", 2, timeout=2.0)
        assert (first.vibration_x, first.vibration_y, first.vibration_z) == (45.0, 45.0, 45.0)
        assert second.clipping_0 > first.clipping_0
    finally:
        link.close()


def test_ekf_bad_sets_variance_to_09(sim_factory) -> None:
    _, port = sim_factory(faults={"ekf_bad"})
    assert port is not None
    link = _simhelp.RawLink(port)
    try:
        ekf = link.wait("EKF_STATUS_REPORT", timeout=2.0)
        assert ekf.velocity_variance == pytest.approx(0.9, abs=1e-6)
        assert ekf.pos_horiz_variance == pytest.approx(0.9, abs=1e-6)
        assert ekf.pos_vert_variance == pytest.approx(0.9, abs=1e-6)
        assert ekf.compass_variance == pytest.approx(0.9, abs=1e-6)
    finally:
        link.close()


def test_heartbeat_drop_resumes_immediately_after_clear(tcp_sim, raw_link) -> None:
    vehicle, _ = tcp_sim
    raw_link.wait("HEARTBEAT", timeout=2.0)
    vehicle.inject("heartbeat_drop", seconds=5.0)
    time.sleep(0.15)  # 让注入在模拟飞机线程中生效
    raw_link.clear()
    with pytest.raises(AssertionError):
        raw_link.wait("HEARTBEAT", timeout=0.5)
    vehicle.clear("heartbeat_drop")
    assert raw_link.wait("HEARTBEAT", timeout=1.5)


def test_garbage_mixes_non_mavlink_bytes(tcp_sim, raw_link) -> None:
    vehicle, _ = tcp_sim
    vehicle.inject("garbage")
    bad = raw_link.wait("BAD_DATA", timeout=2.5)
    assert len(bad.get_msgbuf()) > 0
