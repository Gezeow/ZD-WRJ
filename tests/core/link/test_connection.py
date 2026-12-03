import json
import logging
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event, current_thread
from time import monotonic

import pytest
from _loopback import ScriptedTransport
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link import connection, discovery
from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.link.connection import Connection, LinkState
from zdwrj.core.link.discovery import Endpoint, discover, make_probe
from zdwrj.core.model.enums import Family


def _version(git=b"a1b2c3\0\0", uid2=bytes([11, 23]) + bytes(16), uid=0x13579):
    return mav.MAVLink_autopilot_version_message(
        8193, 0x04050700, 0x02000000, 0x01020300, 0x99420019, git,
        b"01234567", b"89abcdef", 0x1234, 0xABCD, uid, uid2,
    )


def _commands(wire, minimum=0):
    return [msg for _, msg in wire.sent_frames("COMMAND_LONG", minimum)]


def test_handoff_starts_iolink_on_discovered_transport_without_reopening(monkeypatch, pack_vehicle, heartbeat):
    def respond(msg):
        if msg.get_type() == "COMMAND_LONG" and msg.command == mav.MAV_CMD_REQUEST_MESSAGE:
            return pack_vehicle(_version())
        return None

    wire = ScriptedTransport(respond)
    wire.incoming.put(pack_vehicle(heartbeat))
    monkeypatch.setattr(discovery, "_endpoint_transport", lambda endpoint, timeout: wire)
    result = discover([Endpoint("usb", "COM3", 115200, "assert")], make_probe())
    assert result.chosen is not None and result.chosen.transport is wire
    assert wire.open_count == 1 and not wire.outgoing
    conn = Connection.open(result.chosen, None, None)
    try:
        wire.incoming.put(pack_vehicle(heartbeat))
        wire.sent_frames("HEARTBEAT", 1)
        info = conn.identify(timeout=0.8)
        assert (info.sysid, info.compid) == (42, 17)
        assert info.firmware_version == "4.5.7"
        assert wire.open_count == 1 and wire.writer_threads == {"io-vehicle-42-17"}
        assert {"io-vehicle-42-17", "io-probe"} == {name.rsplit("_", 1)[0] for name in wire.reader_threads}
    finally:
        conn.close()
    assert wire.close_calls == 1


def test_gcs_cadence_target_heartbeat_and_monitor_callbacks(open_vehicle, pack_vehicle, pack_frame, heartbeat, caplog):
    caplog.set_level(logging.INFO, logger=connection.__name__)
    conn, wire = open_vehicle()
    began = monotonic()
    seen = Queue()
    ignored = Event()

    def bad_callback(state, detail):
        raise RuntimeError("模拟状态回调异常")

    def record(state, detail):
        seen.put((state, detail, monotonic(), current_thread().name))

    conn.on_state(bad_callback)
    primary = conn.on_state(record)
    removed = conn.on_state(lambda state, detail: ignored.set() if state is not LinkState.connected else None)
    assert seen.get(timeout=1.0)[0] is LinkState.connected
    conn.off_state(removed)
    pulses = wire.sent_frames("HEARTBEAT", minimum=2)
    assert 0.85 <= pulses[1][0] - pulses[0][0] <= 1.5
    assert all(ping.type == mav.MAV_TYPE_GCS and ping.autopilot == mav.MAV_AUTOPILOT_INVALID for _, ping in pulses)
    wire.incoming.put(pack_frame(heartbeat, sysid=42, compid=18))
    wire.incoming.put(pack_frame(heartbeat, sysid=41, compid=17))
    state, detail, at, owner = seen.get(timeout=3.0)
    assert state is LinkState.lost and 2.8 <= at - began <= 3.8
    assert detail == {"sysid": 42, "compid": 17, "armed": False}
    assert owner == "connection-monitor-42-17"

    heartbeat.base_mode = mav.MAV_MODE_FLAG_SAFETY_ARMED
    wire.incoming.put(pack_vehicle(heartbeat))
    restored, flags, _, restored_owner = seen.get(timeout=1.0)
    assert restored is LinkState.restored and flags["armed"] and restored_owner == owner
    assert seen.get(timeout=1.0)[0] is LinkState.armed
    heartbeat.base_mode = 0
    wire.incoming.put(pack_vehicle(heartbeat))
    assert seen.get(timeout=1.0)[0] is LinkState.disarmed
    conn.close()
    assert seen.get(timeout=1.0)[0] is LinkState.closed
    conn.off_state(primary)
    assert not ignored.is_set()
    names = {record.message.split()[0] for record in caplog.records}
    assert {"heartbeat_lost", "heartbeat_restored", "connection_callback_error"} <= names


def test_identify_modern_request_decodes_vehicle_and_json_raw_version(open_vehicle, pack_vehicle, caplog):
    caplog.set_level(logging.INFO, logger=connection.__name__)
    version = _version()

    def respond(msg):
        if msg.get_type() == "COMMAND_LONG" and msg.command == mav.MAV_CMD_REQUEST_MESSAGE:
            return pack_vehicle(version)
        return None

    conn, wire = open_vehicle(respond=respond)
    assert conn.autopilot_version_raw is None
    info = conn.identify()
    assert info == conn.identify(timeout=0.2)
    assert info.family is Family.ardupilot and info.vehicle_type == mav.MAV_TYPE_QUADROTOR
    assert (info.firmware_version, info.firmware_type, info.git_hash) == ("4.5.7", 0, "a1b2c3")
    assert info.board_id == 0x9942 and info.capabilities_bits == 8193
    assert info.uid == info.identity == (bytes([11, 23]) + bytes(16)).hex()
    assert (info.usb_vid, info.usb_pid, info.sysid, info.compid, info.armed) == (0x26AC, 0x0010, 42, 17, False)
    assert (request := _commands(wire)) and len(request) == 1
    assert (request[0].command, request[0].param1) == (mav.MAV_CMD_REQUEST_MESSAGE, 148)
    assert (request[0].target_system, request[0].target_component) == (42, 17)

    raw = conn.autopilot_version_raw
    assert json.loads(json.dumps(raw)) == raw
    assert set(raw) == set(version.to_dict())
    assert raw["vendor_id"] == 0x1234 and raw["product_id"] == 0xABCD
    assert raw["flight_custom_version"] == b"a1b2c3\0\0".hex()
    assert raw["middleware_custom_version"] == b"01234567".hex()
    assert raw["os_custom_version"] == b"89abcdef".hex()
    assert raw["uid2"] == info.uid and raw["uid"] == 0x13579
    raw["uid"] = 0
    assert conn.autopilot_version_raw["uid"] == 0x13579
    identified = next(record.data for record in caplog.records if record.message.startswith("vehicle_identified"))
    assert identified["autopilot_version"]["board_version"] == 0x99420019
    assert json.loads(json.dumps(identified))["vehicle"]["family"] == "ardupilot"


def test_identify_armed_fallback_ignores_other_aircraft_and_sends_each_request_once(open_vehicle, pack_vehicle, pack_frame):
    version = _version(git=bytes.fromhex("8070605040302010"), uid2=bytes(18))

    def respond(msg):
        if msg.get_type() != "COMMAND_LONG":
            return None
        if msg.command == mav.MAV_CMD_REQUEST_MESSAGE:
            return pack_frame(_version(uid=0x4444), sysid=42, compid=18)
        if msg.command == mav.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES:
            return pack_vehicle(version)
        return None

    conn, wire = open_vehicle(armed=True, autopilot=mav.MAV_AUTOPILOT_PX4, respond=respond)
    conn.set_message_rate(mav.MAVLINK_MSG_ID_RAW_IMU, 10)
    info = conn.identify()
    assert info == conn.identify(timeout=0.1)
    assert info.armed and info.family is Family.px4
    assert info.git_hash == "1020304050607080" and info.uid == "13579"
    assert info.board_id == 0x99420019
    conn.close()

    requests = wire.sent_frames("COMMAND_LONG")
    assert [(msg.command, msg.param1) for _, msg in requests] == [
        (mav.MAV_CMD_REQUEST_MESSAGE, 148), (mav.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES, 1),
    ]
    assert requests[1][0] - requests[0][0] >= 1.95
    assert wire.sent_frames("HEARTBEAT")


def test_identify_without_response_returns_heartbeat_fields_and_never_retries(open_vehicle, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger=connection.__name__)
    monkeypatch.setattr(connection, "_VERSION_FALLBACK_S", 0.12)
    conn, wire = open_vehicle(autopilot=mav.MAV_AUTOPILOT_GENERIC)
    info = conn.identify(timeout=0.4)
    assert info == conn.identify(timeout=0.1)
    assert info.family is Family.generic and info.sysid == 42 and info.compid == 17
    assert info.firmware_version is None and info.identity is None and conn.autopilot_version_raw is None
    assert [cmd.command for cmd in _commands(wire)] == [
        mav.MAV_CMD_REQUEST_MESSAGE, mav.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES,
    ]
    assert any(record.message.startswith("vehicle_version_unavailable") for record in caplog.records)


def test_identify_wait_is_cancellable_and_closes_in_background(open_vehicle):
    token = CancelToken()
    conn, wire = open_vehicle(cancel=token)
    with ThreadPoolExecutor(max_workers=1) as caller:
        pending = caller.submit(conn.identify, 5.0)
        assert _commands(wire, minimum=1)
        token.cancel("用户取消")
        assert pending.result(timeout=0.6).firmware_version is None
        assert wire.closed.wait(1.0)
    assert [cmd.command for cmd in _commands(wire)] == [mav.MAV_CMD_REQUEST_MESSAGE]


def test_explicit_restore_and_close_send_zero_for_every_adjusted_id(open_vehicle):
    conn, wire = open_vehicle()
    conn.set_message_rate(30, 20)
    conn.set_message_rate(31, 5)
    conn.set_message_rate(30, 10)
    assert len(_commands(wire, minimum=3)) == 3
    conn.restore_message_rates()
    assert len(_commands(wire, minimum=5)) == 5
    conn.set_message_rate(40, 2)
    conn.set_message_rate(41, 1)
    assert len(_commands(wire, minimum=7)) == 7
    conn.close()
    conn.close()
    commands = _commands(wire)
    assert all(msg.command == mav.MAV_CMD_SET_MESSAGE_INTERVAL for msg in commands)
    assert [(int(msg.param1), int(msg.param2)) for msg in commands] == [
        (30, 50_000), (31, 200_000), (30, 100_000), (30, 0), (31, 0),
        (40, 500_000), (41, 1_000_000), (40, 0), (41, 0),
    ]
    assert wire.closed.is_set() and wire.close_calls == 1


def test_armed_blocks_queued_rate_and_close_restore(open_vehicle, pack_vehicle, heartbeat, caplog):
    caplog.set_level(logging.INFO, logger=connection.__name__)
    hold_read = Event()
    reader_holding = Event()
    release_read = Event()
    seen_armed = Event()

    class PausedTransport(ScriptedTransport):
        def read(self, timeout):
            if hold_read.is_set():
                reader_holding.set()
                assert release_read.wait(2.0)
                hold_read.clear()
            return super().read(timeout)

    conn, wire = open_vehicle(transport=PausedTransport())
    conn.on_state(lambda state, detail: seen_armed.set() if state is LinkState.armed else None)
    conn.set_message_rate(30, 20)
    conn.set_message_rate(31, 5)
    assert len(_commands(wire, 2)) == 2
    hold_read.set()
    try:
        assert reader_holding.wait(1.0)
        conn.set_message_rate(40, 10)
        heartbeat.base_mode = mav.MAV_MODE_FLAG_SAFETY_ARMED
        wire.incoming.put(pack_vehicle(heartbeat))
    finally:
        release_read.set()
    assert seen_armed.wait(1.0)
    conn.set_message_rate(41, 10)
    wire.sent_frames("HEARTBEAT", minimum=2)
    conn.close()
    assert [(int(msg.param1), int(msg.param2)) for msg in _commands(wire)] == [(30, 50_000), (31, 200_000)]
    skipped = next(record.data for record in caplog.records if record.message.startswith("message_rates_restore_skipped"))
    assert skipped["msg_ids"] == [30, 31]
    assert any("跳过排队" in record.message for record in caplog.records)


def test_close_timeout_leaves_a_single_background_cleanup(open_vehicle):
    closing = Event()
    release = Event()

    class DelayedClose(ScriptedTransport):
        def close(self):
            closing.set()
            assert release.wait(3.0)
            super().close()

    conn, wire = open_vehicle(transport=DelayedClose())
    try:
        started = monotonic()
        conn.close(timeout=0.15)
        conn.close(timeout=0.05)
        assert monotonic() - started < 0.65
        assert closing.wait(1.0) and not wire.closed.is_set()
    finally:
        release.set()
    assert wire.closed.wait(1.0) and wire.close_calls == 1


def test_close_called_by_state_callback_keeps_notifications_on_monitor(open_vehicle):
    conn, wire = open_vehicle()
    closed = Event()
    owners = []

    def close_from_monitor(state, detail):
        owners.append(current_thread().name)
        if state is LinkState.connected:
            conn.close()
        if state is LinkState.closed:
            closed.set()

    conn.on_state(close_from_monitor)
    assert closed.wait(1.0)
    assert wire.closed.is_set()
    assert owners == ["connection-monitor-42-17", "connection-monitor-42-17"]
