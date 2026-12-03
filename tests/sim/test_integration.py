"""按任务单 2.4 验收：用模拟飞机跑通诊断软件的真实流程。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

import _simhelp
from zdwrj.core.adapters.capability import probe_capabilities
from zdwrj.core.link.codec import MavCodec
from zdwrj.core.link.connection import Connection, LinkState
from zdwrj.core.link.discovery import DiscoveryResult
from zdwrj.core.link.iolink import IoLink
from zdwrj.core.link.transport import TcpTransport
from zdwrj.core.model.enums import Family


@contextmanager
def _connected(result: DiscoveryResult) -> Iterator[Connection]:
    assert result.chosen is not None, result.reason
    connection = Connection.open(result.chosen)
    try:
        yield connection
    finally:
        connection.close()


def test_tcp_discovery_identify_and_capability(tcp_sim) -> None:
    _, port = tcp_sim
    result = _simhelp.discover_tcp(port)
    assert result.chosen is not None, result.reason
    assert result.chosen.endpoint.link == "tcp"
    with _connected(result) as connection:
        info = connection.identify(timeout=2.0)
        assert info.family == Family.ardupilot
        assert info.firmware_version == "4.5.7"
        assert info.firmware_type == 0
        assert info.git_hash == "3f2a9c1d"
        assert info.board_id == 51
        assert info.uid == "3a7b9c12"
        assert info.sysid == 1 and info.compid == 1
        assert info.vehicle_type == mav.MAV_TYPE_QUADROTOR
        assert not info.armed
        capability = probe_capabilities(connection, duration=1.0)
    for name in ("imu", "mag", "baro", "gps", "battery", "rc", "motor_output", "ekf", "vibration"):
        assert capability[name].can_check, (name, capability[name])
        assert capability[name].expected, (name, capability[name])


def test_udp_discovery_identify_and_capability(sim_factory) -> None:
    port = _simhelp.free_udp_port()
    vehicle, configured_port = sim_factory(tcp=False, udp_port=port)
    assert configured_port is None
    result = _simhelp.discover_udp(port)
    assert result.chosen is not None, result.reason
    assert result.chosen.endpoint.link == "udp"
    with _connected(result) as connection:
        info = connection.identify(timeout=2.0)
        assert info.family == Family.ardupilot
        assert info.firmware_version == "4.5.7"
        assert info.uid == "3a7b9c12"
        capability = probe_capabilities(connection, duration=0.8)
        assert capability["imu"].can_check
        assert capability["gps"].can_check
    # 模拟飞机收到了地面站经 UDP 回包发来的识别请求，说明回包通道可用。
    assert any(
        command["command"] == mav.MAV_CMD_REQUEST_MESSAGE
        for command in vehicle.received_commands()
    )


def test_tcp_and_udp_channels_run_together(sim_factory) -> None:
    udp_port = _simhelp.free_udp_port()
    vehicle, tcp_port = sim_factory(udp_port=udp_port)
    assert tcp_port is not None
    udp_result = _simhelp.discover_udp(udp_port)
    tcp_result = _simhelp.discover_tcp(tcp_port)
    assert udp_result.chosen is not None, udp_result.reason
    assert tcp_result.chosen is not None, tcp_result.reason
    with _connected(udp_result) as udp_connection:
        udp_info = udp_connection.identify(timeout=2.0)
        assert udp_info.family == Family.ardupilot
        with _connected(tcp_result) as tcp_connection:
            tcp_info = tcp_connection.identify(timeout=2.0)
            assert tcp_info.uid == "3a7b9c12"
    assert vehicle.received_commands()


def test_px4_discovery_identify_and_capability(sim_factory) -> None:
    vehicle, port = sim_factory(family="px4")
    assert port is not None
    result = _simhelp.discover_tcp(port)
    with _connected(result) as connection:
        info = connection.identify(timeout=2.0)
        assert info.family == Family.px4
        assert info.firmware_version == "1.14.3"
        assert info.git_hash == "c0ffee01deadbeef"
        assert info.board_id == 53
        assert info.uid == vehicle.firmware.uid
        capability = probe_capabilities(connection, duration=0.8)
    assert capability["ekf"].can_check
    assert capability["gps"].can_check
    # PX4 不发送 ArduPilot 的 VIBRATION 消息。
    assert not capability["vibration"].can_check


def test_gps_missing_reported_as_declared_but_missing(sim_factory) -> None:
    _, port = sim_factory(faults={"gps_missing"})
    assert port is not None
    result = _simhelp.discover_tcp(port)
    with _connected(result) as connection:
        capability = probe_capabilities(connection, duration=1.0)
    assert capability["gps"].expected
    assert not capability["gps"].can_check
    assert "声明存在但无数据" in capability["gps"].reason
    assert capability["imu"].can_check


def test_heartbeat_drop_reports_lost_then_restored(tcp_sim) -> None:
    vehicle, port = tcp_sim
    result = _simhelp.discover_tcp(port)
    with _connected(result) as connection:
        states: list[LinkState] = []
        connection.on_state(lambda state, detail: states.append(state))
        assert _simhelp.wait_until(lambda: LinkState.connected in states, timeout=1.0)
        vehicle.inject("heartbeat_drop", seconds=3.6)
        assert _simhelp.wait_until(lambda: LinkState.lost in states, timeout=6.0), states
        assert _simhelp.wait_until(lambda: LinkState.restored in states, timeout=3.0), states
    assert states.index(LinkState.lost) < states.index(LinkState.restored)


def test_no_version_identify_still_returns_heartbeat_fields(sim_factory) -> None:
    _, port = sim_factory(faults={"no_version"})
    assert port is not None
    result = _simhelp.discover_tcp(port)
    with _connected(result) as connection:
        started = monotonic()
        info = connection.identify(timeout=0.6)
        assert monotonic() - started < 3.0
        assert info.family == Family.ardupilot
        assert info.firmware_version is None
        assert info.git_hash is None
        assert info.sysid == 1 and info.compid == 1
        assert info.autopilot == mav.MAV_AUTOPILOT_ARDUPILOTMEGA
        assert connection.autopilot_version_raw is None


def test_armed_connection_never_changes_message_rates(sim_factory) -> None:
    vehicle, port = sim_factory(armed=True)
    assert port is not None
    result = _simhelp.discover_tcp(port)
    with _connected(result) as connection:
        info = connection.identify(timeout=2.0)
        assert info.armed
        assert info.firmware_version == "4.5.7"
        capability = probe_capabilities(connection, duration=0.5)
        assert capability["imu"].can_check
    commands = vehicle.received_commands()
    assert commands
    assert any(command["command"] == mav.MAV_CMD_REQUEST_MESSAGE for command in commands)
    assert not any(
        command["command"] == mav.MAV_CMD_SET_MESSAGE_INTERVAL for command in commands
    )


def test_packet_loss_shows_sequence_gaps(tcp_sim) -> None:
    vehicle, port = tcp_sim
    link = IoLink(TcpTransport("127.0.0.1", port), MavCodec, name="sim-packet-loss")
    try:
        link.start()
        assert link.wait_for("HEARTBEAT", timeout=2.0) is not None
        vehicle.inject("packet_loss", p=0.5)
        assert _simhelp.wait_until(lambda: link.stats()["seq_gaps"] > 0, timeout=2.5)  # type: ignore[operator]
        stats = link.stats()
        assert stats["seq_gaps"] > 0
        assert stats["drop_rate"] > 0
    finally:
        link.close()


def test_garbage_shows_bad_bytes(tcp_sim) -> None:
    vehicle, port = tcp_sim
    link = IoLink(TcpTransport("127.0.0.1", port), MavCodec, name="sim-garbage")
    try:
        link.start()
        assert link.wait_for("HEARTBEAT", timeout=2.0) is not None
        vehicle.inject("garbage")
        assert _simhelp.wait_until(lambda: link.stats()["bad_bytes"] > 0, timeout=2.5)  # type: ignore[operator]
        stats = link.stats()
        assert stats["bad_bytes"] > 0
        assert stats["bad_sample_hex"]
    finally:
        link.close()
