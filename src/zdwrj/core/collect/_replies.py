"""在调用方线程等待只读请求的应答，解锁后保留已排队的应答。"""

from __future__ import annotations

from queue import Empty, Queue
from threading import Event
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..link.cancel import CancelToken
from ..link.connection import Connection

ARMED_SKIP = "飞机已解锁，为安全起见不读取"
ARMED_DURING_READ = "采集中飞机被解锁，已停止"
CANCELLED_REASON = "采集已取消"
_POLL_S = 0.05


class Replies:
    def __init__(self, conn: Connection, kind: str, deadline: float, cancel: CancelToken | None) -> None:
        self._conn = conn
        self._kind = kind
        self._deadline = deadline
        self._caller_cancel = cancel
        self.cancel = cancel.child() if cancel is not None else CancelToken()
        self._pending: Queue[mav.MAVLink_message] = Queue()
        self._armed_seen = Event()
        self._initially_armed = conn.telemetry_snapshot()[2]
        if self._initially_armed:
            self.cancel.cancel(ARMED_SKIP)

    def __enter__(self) -> Replies:
        self._sub_id = self._conn.subscribe(self._on_message)
        if self._conn.telemetry_snapshot()[2]:
            self._armed_seen.set()
            self.cancel.cancel(ARMED_DURING_READ)
        return self

    def __exit__(self, *args: object) -> None:
        self._conn.unsubscribe(self._sub_id)

    def _on_message(self, message: mav.MAVLink_message) -> None:
        kind = message.get_type()
        if kind == "HEARTBEAT" and message.base_mode & mav.MAV_MODE_FLAG_SAFETY_ARMED:
            self._armed_seen.set()
            self.cancel.cancel(ARMED_DURING_READ)
        elif kind == self._kind and not self.cancel.cancelled and monotonic() <= self._deadline:
            self._pending.put_nowait(message)

    def stop_reason(self) -> str | None:
        if self._initially_armed:
            return ARMED_SKIP
        if self._armed_seen.is_set() or self._conn.telemetry_snapshot()[2]:
            return ARMED_DURING_READ
        if self._caller_cancel is not None and self._caller_cancel.cancelled:
            return CANCELLED_REASON
        return None

    def stopped(self) -> bool:
        return self.stop_reason() is not None or not self._conn.wait_for_telemetry(0, None)

    def receive(self, until: float) -> mav.MAVLink_message | None:
        while True:
            try:
                return self._pending.get_nowait()
            except Empty:
                # 队列为空时等待下一条帧，同时定期检查解锁、取消和连接状态。
                pass
            left = min(until, self._deadline) - monotonic()
            if left <= 0 or self.stopped():
                return None
            try:
                return self._pending.get(timeout=min(_POLL_S, left))
            except Empty:
                continue
