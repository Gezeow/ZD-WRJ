from collections.abc import Callable

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link import _stats
from zdwrj.core.link.codec import MavCodec


def test_heartbeat_intervals_are_calculated_within_each_source(
    pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
) -> None:
    stats = _stats._LinkStats()
    decoder = MavCodec(lambda data: None)
    for timestamp, compid in [(10.0, 1), (11.0, 2), (14.0, 2), (17.0, 1)]:
        frame = pack_frame(heartbeat, compid=compid)
        message, = decoder.parse(frame)
        stats.message(message, message.get_type(), frame, timestamp)
        if timestamp == 11.0:
            assert stats.snapshot()["heartbeat_interval_mean_s"] is None
            assert stats.snapshot()["heartbeat_interval_max_s"] is None
    assert stats.snapshot()["heartbeat_interval_mean_s"] == 5.0
    assert stats.snapshot()["heartbeat_interval_max_s"] == 7.0


def test_finished_duration_freezes_and_errors_keep_only_recent_twenty(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 10.0
    monkeypatch.setattr(_stats, "monotonic", lambda: now)
    stats = _stats._LinkStats()
    assert stats.snapshot()["duration_s"] == 0.0
    assert stats.snapshot()["drop_rate"] == 0.0
    stats.start()
    for index in range(30):
        stats.error(f"错误 {index}")
    now = 12.0
    stats.stop()
    now = 87.0
    assert stats.snapshot()["duration_s"] == 2.0
    assert stats.snapshot()["errors"] == [f"错误 {index}" for index in range(10, 30)]
