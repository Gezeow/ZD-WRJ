import json
import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from threading import Barrier, Event, current_thread
from time import monotonic

import pytest
from _loopback import LoopbackTransport
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link import discovery, known_ids
from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.link.discovery import Endpoint, ProbeResult, discover, make_probe, plan_endpoints
from zdwrj.core.link.transport import PortInfo

USB = Endpoint("usb", "COM1", 115200, "assert")
UDP = Endpoint("udp", "0.0.0.0:14550")
TCP = Endpoint("tcp", "192.168.4.1:5760")
RADIO = Endpoint("radio", "COM2", 57600, "untouched")


def test_plans_known_usb_bridge_unknown_and_default_network(caplog):
    caplog.set_level(logging.INFO, logger=discovery.__name__)
    fc = PortInfo("COM1", 0x26AC, 16, "3DR", "飞控", "123", "FC")
    bridge = PortInfo("COM2", 0x1A86, 17, "WCH", "数传", None, None)
    unknown = PortInfo("COM3", None, None, None, "其他设备", None, None)
    assert plan_endpoints([fc, bridge, unknown]) == [
        Endpoint("usb", "COM1", 115200, "assert", fc), UDP, TCP,
        Endpoint("tcp", "192.168.1.1:5760"), Endpoint("tcp", "10.0.0.1:5760"),
    ]
    with_opt_in = plan_endpoints([fc, bridge, unknown], True, (57600, 115200, 921600), net=[])
    assert [(item.link, item.address, item.baud, item.dtr_mode) for item in with_opt_in] == [
        ("usb", "COM1", 57600, "assert"), ("radio", "COM2", 57600, "untouched"),
        ("radio", "COM2", 115200, "untouched"), ("usb", "COM3", 57600, "untouched"),
        ("usb", "COM3", 115200, "untouched"),
    ]
    assert with_opt_in[0].describe() == {
        "link": "usb", "address": "COM1", "baud": 57600, "dtr_mode": "assert",
        "vid": 0x26AC, "pid": 16, "manufacturer": "3DR", "description": "飞控",
    }
    assert with_opt_in[1].low_bandwidth and not with_opt_in[3].low_bandwidth
    with pytest.raises(FrozenInstanceError):
        with_opt_in[0].baud = 1
    data = next(record.data for record in caplog.records if record.message.startswith("serial_ports_enumerated"))
    assert json.loads(json.dumps(data))["ports"][0]["serial_number"] == "123"


def test_vid_tables_and_settings_entry(monkeypatch):
    monkeypatch.setattr(known_ids, "_extra_fc", set())
    monkeypatch.setattr(known_ids, "_extra_bridges", set())
    for vid in (0x26AC, 0x2DAE, 0x1209, 0x3162):
        assert known_ids.classify_vid(vid) == "fc"
    for vid in (0x0403, 0x10C4, 0x1A86, 0x067B):
        assert known_ids.classify_vid(vid) == "bridge"
    assert known_ids.classify_vid(0x1234) == "unknown"
    known_ids.add_known_vids(flight_controllers=[0x1234, 0x0403], serial_bridges=[0x1235])
    assert known_ids.classify_vid(0x1234) == known_ids.classify_vid(0x0403) == "fc"
    assert known_ids.classify_vid(0x1235) == "bridge"


@pytest.mark.parametrize("usb_delay", [0.0, 1.0])
def test_selects_usb_even_after_udp_and_warns_of_multiple_aircraft(heartbeat, usb_delay):
    waits = Barrier(3)
    wire = {item: LoopbackTransport() for item in (USB, UDP, RADIO)}
    notifications = []

    def probe(endpoint, cancel, timeout):
        waits.wait(2.0)
        elapsed = usb_delay if endpoint == USB else 0.0
        assert not cancel.wait(elapsed)
        wire[endpoint].open()
        return ProbeResult(endpoint, True, elapsed, heartbeat.to_dict(), 1 if endpoint == USB else 2, 1, transport=wire[endpoint])

    result = discover(wire, probe, on_attempt=notifications.append)
    try:
        assert result.chosen is not None and result.chosen.endpoint == USB
        assert len(result.candidates) == len(result.attempts) == len(notifications) == 3
        assert "只连接优先级最高的一架" in result.reason
        assert not wire[USB].closed.is_set()
        assert all(wire[endpoint].close_calls == 1 for endpoint in (UDP, RADIO))
    finally:
        wire[USB].close()


def test_chooses_tcp_then_fastest_and_accepts_radio_alone(heartbeat):
    alternate = Endpoint("tcp", "10.0.0.1:5760")
    endpoints = [TCP, alternate, UDP, RADIO]
    transports = {item: LoopbackTransport() for item in endpoints}

    def probe(endpoint, cancel, timeout):
        wire = transports[endpoint]
        wire.open()
        return ProbeResult(endpoint, True, 0.2 if endpoint == TCP else 0.1, heartbeat.to_dict(), 1, 1, transport=wire)

    result = discover(endpoints, probe)
    try:
        assert result.chosen is not None and result.chosen.endpoint == alternate
        assert "多架" not in result.reason
    finally:
        transports[alternate].close()
    transports[RADIO] = LoopbackTransport()
    result = discover([RADIO], probe)
    try:
        assert result.chosen is not None and result.chosen.endpoint.low_bandwidth
    finally:
        transports[RADIO].close()


def test_keeps_same_serial_port_sequential_and_closes_failed_transports():
    second_baud = Endpoint("radio", "COM2", 115200, "untouched")
    endpoints = [RADIO, second_baud, UDP]
    transports = {item: LoopbackTransport() for item in endpoints}
    concurrently = Barrier(2)
    order = []

    def probe(endpoint, cancel, timeout):
        wire = transports[endpoint]
        if endpoint in (RADIO, UDP):
            concurrently.wait(2.0)
        else:
            assert transports[RADIO].closed.is_set()
        wire.open()
        if endpoint != UDP:
            order.append(endpoint.baud)
        return ProbeResult(endpoint, False, 0.02, error="无心跳", transport=wire)

    result = discover(endpoints, probe, max_workers=2)
    assert result.chosen is None and result.candidates == []
    assert order == [57600, 115200]
    assert len(result.attempts) == 3
    assert all(attempt.error == "无心跳" for attempt in result.attempts)
    assert all(wire.ready.is_set() and wire.close_calls == 1 for wire in transports.values())


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
def test_discovery_returns_within_one_second_and_eventually_closes_late_open(
    mode, caplog, monkeypatch, pack_frame, heartbeat,
):
    caplog.set_level(logging.INFO, logger=discovery.__name__)
    open_entered = Event()
    release_open = Event()
    candidate_ready = Event()
    late_logged = Event()
    cancel = CancelToken()
    log_info = discovery._logger.info

    def record_info(message, *args, **kwargs):
        log_info(message, *args, **kwargs)
        if message.startswith("probe_late_closed"):
            late_logged.set()

    monkeypatch.setattr(discovery._logger, "info", record_info)

    class LateOpen(LoopbackTransport):
        def open(self):
            open_entered.set()
            assert release_open.wait(4.0)
            super().open()

    slow = LateOpen()
    fast = LoopbackTransport()
    fast.incoming.put(pack_frame(heartbeat))
    pending = {USB: slow, UDP: fast}
    monkeypatch.setattr(discovery, "_endpoint_transport", lambda endpoint, timeout: pending[endpoint])

    def on_attempt(result):
        if result.endpoint == UDP and result.ok:
            candidate_ready.set()

    with ThreadPoolExecutor(max_workers=1) as caller:
        total_timeout = 4.0 if mode == "cancel" else 0.5
        started = monotonic()
        future = caller.submit(discover, pending, make_probe(), cancel, total_timeout, 2.0, 4.0, 2, on_attempt)
        try:
            assert open_entered.wait(1.0) and candidate_ready.wait(1.0)
            trigger = started + total_timeout
            if mode == "cancel":
                trigger = monotonic()
                cancel.cancel("用户取消")
            result = future.result(timeout=1.4)
            assert monotonic() - trigger < 1.0
            assert not slow.ready.is_set()
            if mode == "cancel":
                assert result.chosen is None and "取消" in result.reason
                assert fast.close_calls == 1
            else:
                assert result.chosen is not None and result.chosen.transport is fast
                assert not fast.closed.is_set()
        finally:
            release_open.set()
        assert slow.closed.wait(2.0) and late_logged.wait(1.0)
        assert slow.ready.is_set() and slow.close_calls == 1
        if mode == "timeout":
            fast.close()
    assert any(record.message.startswith("probe_late_closed") for record in caplog.records)


def test_slow_attempt_callback_does_not_hold_discovery_open(heartbeat):
    release = Event()
    notified = Event()
    token = CancelToken()
    wire = LoopbackTransport()

    def callback(result):
        notified.set()
        release.wait(3.0)

    def probe(endpoint, cancel, timeout):
        if endpoint == UDP:
            cancel.wait(timeout)
            return ProbeResult(endpoint, False, 1.0)
        wire.open()
        return ProbeResult(endpoint, True, 0.0, heartbeat.to_dict(), 1, 1, transport=wire)

    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(discover, [USB, UDP], probe, token, on_attempt=callback)
        try:
            assert notified.wait(1.0)
            token.cancel("用户取消")
            assert future.result(timeout=0.95).chosen is None
            assert wire.close_calls == 1
        finally:
            release.set()


def test_selection_window_returns_and_closes_late_result_from_an_injected_probe(heartbeat):
    blocked = Event()
    release = Event()
    fast, slow = LoopbackTransport(), LoopbackTransport()

    def probe(endpoint, cancel, timeout):
        if endpoint == USB:
            blocked.set()
            assert release.wait(3.0)
            wire = slow
        else:
            assert blocked.wait(1.0)
            wire = fast
        wire.open()
        return ProbeResult(endpoint, True, 0.01, heartbeat.to_dict(), 1, 1, transport=wire)

    try:
        start = monotonic()
        result = discover([USB, UDP], probe, select_window=0.14, total_timeout=3.0)
        assert 0.12 <= monotonic() - start < 1.0
        assert result.chosen is not None and result.chosen.transport is fast
        assert not slow.ready.is_set() and not fast.closed.is_set()
    finally:
        release.set()
        fast.close()
    assert slow.closed.wait(1.0) and slow.close_calls == 1


@pytest.mark.parametrize("invalid_field", ["type", "autopilot"])
def test_fake_discover_rejects_invalid_heartbeat_and_closes_transport(heartbeat, invalid_field):
    wire = LoopbackTransport()
    fields = heartbeat.to_dict()
    fields[invalid_field] = mav.MAV_TYPE_GCS if invalid_field == "type" else mav.MAV_AUTOPILOT_INVALID

    def probe(endpoint, cancel, timeout):
        wire.open()
        return ProbeResult(endpoint, True, 0.01, fields, 1, 1, transport=wire)

    result = discover([USB], probe)
    assert result.chosen is None and result.attempts[0].error == "忽略非飞机心跳"
    assert wire.close_calls == 1


def test_probe_listens_ignores_invalid_heartbeats_and_hands_over_open_transport(monkeypatch, pack_frame, heartbeat):
    wire = LoopbackTransport()
    ground = mav.MAVLink_heartbeat_message(mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_ARDUPILOTMEGA, 0, 0, 0, 3)
    invalid = mav.MAVLink_heartbeat_message(mav.MAV_TYPE_ONBOARD_CONTROLLER, mav.MAV_AUTOPILOT_INVALID, 0, 0, 0, 3)
    wire.incoming.put(pack_frame(ground, sysid=255) + pack_frame(invalid, compid=191) + pack_frame(heartbeat, sysid=4, compid=7))
    monkeypatch.setattr(discovery, "_endpoint_transport", lambda endpoint, timeout: wire)
    result = discover([USB], make_probe())
    try:
        assert result.chosen is not None and result.chosen.transport is wire
        assert (result.chosen.sysid, result.chosen.compid) == (4, 7)
        assert result.chosen.heartbeat == heartbeat.to_dict()
        assert wire.ready.is_set() and not wire.closed.is_set() and not wire.outgoing
        assert all(name.startswith("io-probe") for name in wire.reader_threads)
    finally:
        wire.close()


@pytest.mark.parametrize("noise", [b"", bytes(range(128))])
def test_probe_timeout_records_first_64_bad_bytes_and_unknown_port_hint(monkeypatch, noise):
    wire = LoopbackTransport()
    wire.incoming.put(noise)
    monkeypatch.setattr(discovery, "_endpoint_transport", lambda endpoint, timeout: wire)
    result = make_probe()(RADIO, CancelToken(), 0.14)
    assert not result.ok and result.transport is None
    assert 0.12 <= result.elapsed < 0.7 and wire.close_calls == 1
    assert "超时" in result.error and "可尝试以正常方式重试" in result.error
    assert result.bad_bytes == len(noise) and result.bad_sample_hex == noise[:64].hex()
    assert not wire.outgoing


def test_probe_stops_reading_promptly_on_cancellation(monkeypatch):
    wire = LoopbackTransport()
    cancel = CancelToken()
    monkeypatch.setattr(discovery, "_endpoint_transport", lambda endpoint, timeout: wire)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="io-probe-test") as caller:
        future = caller.submit(make_probe(), USB, cancel, 2.0)
        assert wire.ready.wait(1.0)
        cancel.cancel("用户取消")
        result = future.result(timeout=0.4)
    assert not result.ok and "取消" in result.error and wire.close_calls == 1


def test_udp_keeps_the_sender_of_the_selected_heartbeat(monkeypatch, pack_frame, heartbeat):
    transport = discovery._DiscoveryUdpTransport("127.0.0.1", 0)
    transport.open()
    monkeypatch.setattr(discovery, "_endpoint_transport", lambda endpoint, timeout: transport)
    listen_at = ("127.0.0.1", transport.describe()["bind_port"])
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as chosen, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            chosen.settimeout(1.0)
            chosen.sendto(pack_frame(heartbeat), listen_at)
            result = make_probe()(UDP, CancelToken(), 1.0)
            assert result.ok and result.transport is transport
            peer = transport.peer
            assert peer[1] == chosen.getsockname()[1]
            other.sendto(pack_frame(heartbeat, sysid=2), listen_at)
            assert transport.read(0.05) == b"" and transport.peer == peer
            assert transport.write(b"selected") == 8
            assert chosen.recv(32) == b"selected"
    finally:
        transport.close()
