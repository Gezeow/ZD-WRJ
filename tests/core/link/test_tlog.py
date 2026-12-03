import struct
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link.tlog import TlogWriter


def test_tlog_writes_big_endian_unix_micros_and_replays_without_bulk_frames(
    tmp_path: Path, pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
    bulk_messages: tuple[mav.MAVLink_message, mav.MAVLink_message], replay_tlog: Callable,
) -> None:
    path = tmp_path / "电池.tlog"
    writer = TlogWriter(path)
    times = (1_734_000_000.123456, 1_734_000_001.234567)
    frames = [pack_frame(heartbeat, seq=sequence) for sequence in (20, 21)]
    log_data, ftp = (pack_frame(message) for message in bulk_messages)
    try:
        writer.write_frame(frames[0], "HEARTBEAT", t=times[0])
        writer.write_frame(log_data, "LOG_DATA")
        writer.write_frame(ftp, "FILE_TRANSFER_PROTOCOL")
        writer.write_frame(ftp, "FILE_TRANSFER_PROTOCOL")
        writer.write_frame(frames[1], t=times[1])
        writer.flush()

        assert path.read_bytes() == b"".join(
            struct.pack(">Q", int(t * 1_000_000)) + frame for t, frame in zip(times, frames)
        )
        messages = replay_tlog(path)
        assert [message.get_type() for message in messages] == ["HEARTBEAT", "HEARTBEAT"]
        assert [message.get_seq() for message in messages] == [20, 21]
        assert [message._timestamp for message in messages] == pytest.approx(times, rel=0, abs=1e-6)
        summary = writer.summary()
        assert summary == {
            "path": str(path),
            "frames": 2,
            "bytes": sum(len(frame) + 8 for frame in frames),
            "skipped_frames": 3,
            "skipped_bytes": len(log_data) + 2 * len(ftp),
            "skipped_by_type": {
                "LOG_DATA": {"frames": 1, "bytes": len(log_data)},
                "FILE_TRANSFER_PROTOCOL": {"frames": 2, "bytes": 2 * len(ftp)},
            },
        }
        summary["skipped_by_type"]["LOG_DATA"]["frames"] = 100
        assert writer.summary()["skipped_by_type"]["LOG_DATA"]["frames"] == 1
    finally:
        writer.close()
        writer.close()


def test_shared_tlog_writer_serializes_concurrent_writes(
    tmp_path: Path, pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message, replay_tlog: Callable,
) -> None:
    path = tmp_path / "combined.tlog"
    writer = TlogWriter(path)
    frames = [pack_frame(heartbeat, seq=index) for index in range(30)]
    try:
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(writer.write_frame, frames))
    finally:
        writer.close()
    messages = replay_tlog(path)
    assert sorted(message.get_seq() for message in messages) == list(range(len(frames)))
    assert writer.summary()["frames"] == len(frames)
    assert writer.summary()["bytes"] == path.stat().st_size
