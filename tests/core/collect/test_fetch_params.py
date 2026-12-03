import struct
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic

import pytest
from _loopback import ScriptedTransport
from _sim_collection import linked_sim
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.collect import params
from zdwrj.core.collect._replies import ARMED_DURING_READ, ARMED_SKIP
from zdwrj.core.collect.params import fetch_params
from zdwrj.core.link._param_encoding import decode_param_value, integer_wire_value
from zdwrj.core.link.codec import MavCodec
from zdwrj.sim.params import SimParam, parameter_table, send_param_value


def _param(index, count=3):
    return mav.MAVLink_param_value_message(f"P_{index}".encode(), 1 + index, mav.MAV_PARAM_TYPE_INT32, count, index)


@pytest.mark.parametrize("family,raw,value,unified", [
    ("ardupilot", "FRAME_CLASS", 2, "frame.class"),
    ("px4", "GPS_1_CONFIG", 2, "gps.type"),
])
def test_sim_parameters_include_original_integer_values_and_mapping(family, raw, value, unified):
    with linked_sim(family=family) as (_, conn):
        assert conn.vehicle_info is None
        identity = conn.identify(timeout=2.0)
        assert conn.vehicle_info == identity
        assert bool(identity.capabilities_bits & mav.MAV_PROTOCOL_CAPABILITY_PARAM_ENCODE_BYTEWISE) == (family == "px4")
        progress = []
        outcome = fetch_params(conn, timeout=2.0, progress=lambda rx, total: progress.append((rx, total)))
        assert not outcome.missing and outcome.skipped_reason is None
        assert outcome.total == len(outcome.params) == len(parameter_table(family))
        assert outcome.params[raw].value == value and type(outcome.params[raw].value) is int
        assert outcome.params[raw].unified == unified
        assert progress[0] == (1, outcome.total) and progress[-1] == (outcome.total, outcome.total)


def test_sim_dropped_parameters_are_requested_by_index(monkeypatch):
    monkeypatch.setattr(params, "_LIST_IDLE_S", 0.14)
    with linked_sim(faults={"param_drop"}) as (_, conn):
        conn.identify(timeout=2.0)
        outcome = fetch_params(conn, timeout=2.0)
        assert outcome.total == len(parameter_table("ardupilot")) == len(outcome.params)
        assert outcome.missing == [] and outcome.retries == 5


@pytest.mark.parametrize("kind,value", [
    (mav.MAV_PARAM_TYPE_UINT8, 250), (mav.MAV_PARAM_TYPE_INT8, -101),
    (mav.MAV_PARAM_TYPE_UINT16, 65_500), (mav.MAV_PARAM_TYPE_INT16, -32_000),
    (mav.MAV_PARAM_TYPE_UINT32, 0xFF800001), (mav.MAV_PARAM_TYPE_INT32, -2_000_000_000),
])
def test_integer_wire_encoding_round_trips_even_nan_payloads(kind, value):
    wire = []

    class Sink:
        def write(self, data):
            wire.append(bytes(data))

    encoder = mav.MAVLink(Sink(), srcSystem=1, srcComponent=1)
    send_param_value(encoder, SimParam("TEST", value, kind), 1, 0, bytewise=True)
    packet, = MavCodec(lambda _: None).parse(wire[0])
    assert wire[0][10:14] == integer_wire_value(value, kind)
    assert decode_param_value(packet, bytewise=True) == value


def test_numeric_cast_and_mavlink1_wire_offsets(pack_frame):
    numeric = mav.MAVLink_param_value_message(b"INT", -12.9, mav.MAV_PARAM_TYPE_INT16, 1, 0)
    assert decode_param_value(numeric, bytewise=False) == -12
    raw = struct.unpack("<f", b"\x7b\x01\x00\x00")[0]
    bytewise = mav.MAVLink_param_value_message(b"INT", raw, mav.MAV_PARAM_TYPE_UINT16, 1, 0)
    parsed, = MavCodec(lambda _: None).parse(pack_frame(bytewise, v1=True))
    assert decode_param_value(parsed, bytewise=True) == 379
    with pytest.raises(ValueError, match="有限数"):
        decode_param_value(mav.MAVLink_param_value_message(b"BAD", float("nan"), 9, 1, 0), bytewise=False)


def test_repair_limits_concurrent_requests_and_retries_remaining_indexes(open_vehicle, pack_vehicle, monkeypatch):
    monkeypatch.setattr(params, "_LIST_IDLE_S", 0.1)
    monkeypatch.setattr(params, "_REPAIR_RESPONSE_S", 0.18)
    reply = Event()

    def respond(msg):
        if msg.get_type() == "PARAM_REQUEST_LIST":
            return pack_vehicle(_param(0, count=23))
        if msg.get_type() == "PARAM_REQUEST_READ" and reply.is_set() and msg.param_index != 1:
            return pack_vehicle(_param(msg.param_index, count=23))
        return None

    conn, wire = open_vehicle(respond=respond)
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(fetch_params, conn, timeout=2.5)
        try:
            first = wire.sent_frames("PARAM_REQUEST_READ", minimum=10)
            assert [msg.param_index for _, msg in first] == list(range(1, 11))
            assert len(wire.sent_frames("PARAM_REQUEST_READ")) == 10
        finally:
            reply.set()
        for _, msg in first[1:]:
            wire.incoming.put(pack_vehicle(_param(msg.param_index, count=23)))
        result = pending.result(timeout=3.0)
    repairs = [msg.param_index for _, msg in wire.sent_frames("PARAM_REQUEST_READ")]
    assert repairs.count(1) == 3 and result.missing == [1]
    assert result.retries == len(repairs) and len(result.params) == 22


def test_armed_params_are_skipped_without_any_requests(open_vehicle):
    conn, wire = open_vehicle(armed=True)
    result = fetch_params(conn, timeout=0.5)
    assert result.skipped_reason == ARMED_SKIP and result.params == {}
    wire.sent_frames("HEARTBEAT", minimum=1)
    assert not wire.sent_frames("PARAM_REQUEST_LIST") and not wire.sent_frames("PARAM_REQUEST_READ")


def test_arming_midstream_keeps_earlier_values_and_stops_requests(open_vehicle, pack_vehicle, heartbeat):
    armed = pack_vehicle(mav.MAVLink_heartbeat_message(
        heartbeat.type, heartbeat.autopilot, mav.MAV_MODE_FLAG_SAFETY_ARMED, 0, 0, 3,
    ))

    def respond(msg):
        if msg.get_type() == "PARAM_REQUEST_LIST":
            return pack_vehicle(_param(0)) + armed + pack_vehicle(_param(1))
        return None

    conn, wire = open_vehicle(respond=respond)
    started = monotonic()
    result = fetch_params(conn, timeout=3.0)
    assert monotonic() - started < 1.0
    assert result.skipped_reason == ARMED_DURING_READ and set(result.params) == {"P_0"}
    assert result.missing == [1, 2] and not wire.sent_frames("PARAM_REQUEST_READ")


def test_queued_bulk_requests_cannot_cross_an_arming_transition(open_vehicle, pack_vehicle, heartbeat):
    pause = Event()
    waiting = Event()
    release = Event()

    class PausedTransport(ScriptedTransport):
        def read(self, timeout):
            if pause.is_set():
                waiting.set()
                assert release.wait(1)
                pause.clear()
            return super().read(timeout)

    conn, wire = open_vehicle(transport=PausedTransport())
    wire.sent_frames("HEARTBEAT", minimum=1)
    pause.set()
    try:
        assert waiting.wait(1)
        futures = [conn.request_param_list(), conn.request_param(3), conn.request_log_list()]
        original = pack_vehicle(heartbeat)
        heartbeat.base_mode = mav.MAV_MODE_FLAG_SAFETY_ARMED
        wire.incoming.put(pack_vehicle(heartbeat) + original)
    finally:
        release.set()
    assert all(future.result(timeout=1) is False for future in futures)
    for kind in ("PARAM_REQUEST_LIST", "PARAM_REQUEST_READ", "LOG_REQUEST_LIST"):
        assert not wire.sent_frames(kind)
