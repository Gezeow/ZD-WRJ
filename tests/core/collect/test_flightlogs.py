from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from _sim_collection import linked_sim
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.collect import flightlogs
from zdwrj.core.collect._replies import ARMED_DURING_READ, ARMED_SKIP, CANCELLED_REASON
from zdwrj.core.collect.flightlogs import list_flight_logs
from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.link.discovery import Endpoint


def _entry(number, count, highest, time=1, size=1024):
    return mav.MAVLink_log_entry_message(number, count, highest, time, size)


def test_sim_flightlog_list_is_complete():
    with linked_sim() as (_, conn):
        result = list_flight_logs(conn, timeout=1.5)
    assert result.complete and result.skipped_reason is None
    assert [item.id for item in result.entries] == [1, 2, 3]
    assert all(item.size > 0 and item.time_utc > 0 for item in result.entries)


def test_radio_loglist_repairs_by_id_and_ends_once(open_vehicle, pack_vehicle, monkeypatch):
    monkeypatch.setattr(flightlogs, "_LIST_IDLE_S", 0.1)

    def respond(message):
        if message.get_type() == "LOG_REQUEST_LIST":
            if (message.start, message.end) == (0, 0xFFFF):
                return pack_vehicle(_entry(6, 3, 6)) + pack_vehicle(_entry(4, 3, 6))
            if (message.start, message.end) == (5, 5):
                return pack_vehicle(_entry(5, 3, 6, time=0, size=812))
        return None

    endpoint = Endpoint("radio", "COM2", 57600, "untouched")
    conn, wire = open_vehicle(endpoint=endpoint, respond=respond)
    result = list_flight_logs(conn, timeout=1.5)
    assert result.complete
    assert [(item.id, item.time_utc, item.size) for item in result.entries] == [
        (4, 1, 1024), (5, None, 812), (6, 1, 1024),
    ]
    requests = wire.sent_frames("LOG_REQUEST_LIST")
    assert [(msg.start, msg.end) for _, msg in requests] == [(0, 0xFFFF), (5, 5)]
    end, = wire.sent_frames("LOG_REQUEST_END")
    assert (end[1].target_system, end[1].target_component) == (42, 17)
    assert not wire.sent_frames("LOG_REQUEST_DATA")


def test_loglist_explicit_empty_response_is_a_success(open_vehicle, pack_vehicle):
    def respond(message):
        return pack_vehicle(_entry(0, 0, 0, time=0, size=0)) if message.get_type() == "LOG_REQUEST_LIST" else None

    conn, wire = open_vehicle(respond=respond)
    result = list_flight_logs(conn, timeout=1)
    assert result.complete and result.entries == []
    assert len(wire.sent_frames("LOG_REQUEST_END")) == 1


def test_armed_loglist_sends_neither_start_nor_end(open_vehicle):
    conn, wire = open_vehicle(armed=True)
    result = list_flight_logs(conn)
    assert result.skipped_reason == ARMED_SKIP
    wire.sent_frames("HEARTBEAT", minimum=1)
    assert not wire.sent_frames("LOG_REQUEST_LIST") and not wire.sent_frames("LOG_REQUEST_END")


@pytest.mark.parametrize("termination", ["timeout", "cancel", "error", "arm"])
def test_loglist_cleanup_applies_only_while_disarmed(
    termination, open_vehicle, pack_vehicle, heartbeat, monkeypatch,
):
    requested = Event()
    token = CancelToken()

    def respond(message):
        if message.get_type() == "LOG_REQUEST_LIST":
            requested.set()
            if termination == "arm":
                heartbeat.base_mode = mav.MAV_MODE_FLAG_SAFETY_ARMED
                return pack_vehicle(_entry(1, 3, 3)) + pack_vehicle(heartbeat)
        return None

    conn, wire = open_vehicle(respond=respond)
    if termination == "error":
        def fail(*unused):
            raise RuntimeError("模拟日志列表错误")

        monkeypatch.setattr(flightlogs, "_read_directory", fail)
        with pytest.raises(RuntimeError, match="模拟日志列表错误"):
            list_flight_logs(conn, timeout=1)
    elif termination == "cancel":
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(list_flight_logs, conn, cancel=token, timeout=4)
            assert requested.wait(1)
            token.cancel("测试取消")
            assert pending.result(timeout=1).skipped_reason == CANCELLED_REASON
    else:
        result = list_flight_logs(conn, timeout=0.3 if termination == "timeout" else 2)
        assert not result.complete
        if termination == "arm":
            assert result.skipped_reason == ARMED_DURING_READ
            assert [item.id for item in result.entries] == [1]
        else:
            assert result.skipped_reason is None
    assert requested.is_set()
    assert len(wire.sent_frames("LOG_REQUEST_END")) == (0 if termination == "arm" else 1)
