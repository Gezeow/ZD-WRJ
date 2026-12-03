"""读取飞控的飞行日志目录。"""

from concurrent.futures import TimeoutError
from dataclasses import dataclass
from logging import getLogger
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..link.cancel import CancelToken
from ..link.connection import Connection
from ._replies import Replies

_logger = getLogger(__name__)
_LIST_IDLE_S = 0.4
_RETRY_WAIT_S = 0.3
_END_WAIT_S = 0.4


@dataclass(frozen=True, slots=True)
class FlightLogEntry:
    """日志编号、大小（字节）和可选的飞控 UTC Unix 秒。"""

    id: int
    size: int
    time_utc: int | None


@dataclass(frozen=True, slots=True)
class FlightLogListResult:
    """返回收到的目录、可选跳过原因、耗时（秒），以及目录是否已收齐。"""

    entries: list[FlightLogEntry]
    skipped_reason: str | None
    elapsed_s: float
    complete: bool = True


class _Directory:
    def __init__(self) -> None:
        self.count: int | None = None
        self.highest = 0
        self.entries: dict[int, FlightLogEntry] = {}

    def accept(self, packet: mav.MAVLink_log_entry_message) -> None:
        if self.count is None:
            self.count = packet.num_logs
            self.highest = packet.last_log_num
        if self.count and packet.num_logs == self.count:
            self.entries[packet.id] = FlightLogEntry(packet.id, packet.size, packet.time_utc or None)

    @property
    def complete(self) -> bool:
        return self.count is not None and len(self.entries) >= self.count

    def missing(self) -> list[int]:
        if self.count is None or self.complete:
            return []
        first = self.highest - self.count + 1
        indexes = [(first + i) & 0xFFFF for i in range(self.count)]
        return [index for index in indexes if index not in self.entries]


def _read_directory(conn: Connection, replies: Replies, directory: _Directory, deadline: float) -> None:
    silence = deadline
    while not directory.complete:
        packet = replies.receive(silence)
        if packet is None:
            break
        previous = (directory.count, len(directory.entries))
        directory.accept(packet)
        if (directory.count, len(directory.entries)) != previous:
            silence = min(deadline, monotonic() + _LIST_IDLE_S)

    for log_id in directory.missing():
        if replies.stopped() or monotonic() >= deadline or directory.complete:
            break
        if log_id in directory.entries:
            continue
        conn.request_log_list(log_id, log_id, cancel=replies.cancel)
        response_due = min(deadline, monotonic() + _RETRY_WAIT_S)
        while log_id not in directory.entries:
            packet = replies.receive(response_due)
            if packet is None:
                break
            directory.accept(packet)

    while (packet := replies.receive(monotonic())) is not None:
        directory.accept(packet)


def list_flight_logs(
    conn: Connection, *, cancel: CancelToken | None = None, timeout: float = 10.0,
) -> FlightLogListResult:
    """在 timeout 秒内读取飞行日志目录，结束时在未解锁的连接上请求恢复机载日志。

    保留取消、超时或解锁前的条目。条目按日志编号排序。
    """
    started = monotonic()
    deadline = started + max(0.0, timeout)
    directory = _Directory()
    with Replies(conn, "LOG_ENTRY", deadline, cancel) as replies:
        if not replies.stopped() and monotonic() < deadline:
            try:
                conn.request_log_list(cancel=replies.cancel)
                _read_directory(conn, replies, directory, deadline)
            finally:
                try:
                    conn.end_log_list().result(timeout=_END_WAIT_S)
                except TimeoutError:
                    _logger.warning("flightlog_list_end_timeout 等待发送日志列表结束帧超时")
                except Exception:
                    _logger.exception("flightlog_list_end_failed 发送日志列表结束帧失败")
        skipped = replies.stop_reason()

    entries = [directory.entries[log_id] for log_id in sorted(directory.entries)]
    result = FlightLogListResult(entries, skipped, monotonic() - started, directory.complete)
    _logger.info("flightlog_list_collected 飞行日志列表读取结束", extra={"data": {
        "method": "LOG_REQUEST_LIST",
        "received": len(entries),
        "total": directory.count,
        "missing": directory.missing(),
        "elapsed_s": result.elapsed_s,
        "complete": result.complete,
        "skipped_reason": result.skipped_reason,
    }})
    return result
