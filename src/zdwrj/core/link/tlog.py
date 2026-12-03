"""线程安全的 MAVLink 遥测记录文件。"""

import struct
from os import PathLike
from pathlib import Path
from threading import Lock
from time import time_ns

from .codec import BULK_PAYLOAD_TYPES

_TIMESTAMP = struct.Struct(">Q")


class TlogWriter:
    """创建或覆盖 path 指定的 tlog。文件打开失败时抛出 OSError。"""

    def __init__(self, path: str | PathLike[str]) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self._path.open("wb")
        self._lock = Lock()
        self._frames = 0
        self._bytes = 0
        self._skipped: dict[str, tuple[int, int]] = {}

    def write_frame(self, frame: bytes, msg_type: str | None = None, t: float | None = None) -> None:
        """写入原始 MAVLink 帧。t 为 Unix 秒，留空时使用当前时间。

        msg_type 标识消息类型，大块载荷只更新跳过统计。文件关闭后抛出
        ValueError，写入失败抛出 OSError，时间戳超出范围时抛出 struct.error。
        """
        with self._lock:
            if self._file.closed:
                raise ValueError("tlog 已关闭")
            if msg_type is not None and msg_type in BULK_PAYLOAD_TYPES:
                frames, byte_count = self._skipped.get(msg_type, (0, 0))
                self._skipped[msg_type] = (frames + 1, byte_count + len(frame))
                return

            timestamp_us = time_ns() // 1_000 if t is None else int(t * 1_000_000)
            record = _TIMESTAMP.pack(timestamp_us) + frame
            self._file.write(record)
            self._frames += 1
            self._bytes += len(record)

    def flush(self) -> None:
        """刷新已经写入的记录。文件写入失败时抛出 OSError。"""
        with self._lock:
            if not self._file.closed:
                self._file.flush()

    def close(self) -> None:
        """刷新并关闭文件，可重复调用。文件操作失败时抛出 OSError。"""
        with self._lock:
            if not self._file.closed:
                self._file.close()

    def summary(self) -> dict[str, object]:
        """返回路径、实际记录帧数和字节数，以及按类型统计的跳过量。"""
        with self._lock:
            return {
                "path": str(self._path),
                "frames": self._frames,
                "bytes": self._bytes,
                "skipped_frames": sum(frames for frames, _ in self._skipped.values()),
                "skipped_bytes": sum(byte_count for _, byte_count in self._skipped.values()),
                "skipped_by_type": {
                    name: {"frames": frames, "bytes": byte_count}
                    for name, (frames, byte_count) in self._skipped.items()
                },
            }
