from collections.abc import Callable
from queue import Empty, Queue
from threading import Condition, Event, current_thread
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link.codec import MavCodec
from zdwrj.core.link.transport import Transport


class LoopbackTransport(Transport):
    def __init__(self, write_limit: int | None = None) -> None:
        super().__init__()
        self.incoming: Queue[bytes | Exception] = Queue()
        self.outgoing: list[bytes] = []
        self.reader_threads: set[str] = set()
        self.writer_threads: set[str] = set()
        self.ready = Event()
        self.closed = Event()
        self.close_calls = 0
        self.write_limit = write_limit

    def open(self) -> None:
        self.ready.set()

    def read(self, timeout: float) -> bytes:
        self.reader_threads.add(current_thread().name)
        try:
            item = self.incoming.get(timeout=timeout)
        except Empty:
            return b""
        if isinstance(item, Exception):
            raise item
        return item

    def write(self, data: bytes) -> int:
        self.writer_threads.add(current_thread().name)
        sent = len(data) if self.write_limit is None else min(len(data), self.write_limit)
        if sent:
            self.outgoing.append(data[:sent])
        return sent

    def close(self) -> None:
        self.close_calls += 1
        self.incoming.put(b"")
        self.closed.set()

    def describe(self) -> dict[str, object]:
        return {"type": "loopback"}


class ScriptedTransport(LoopbackTransport):
    def __init__(self, respond: Callable[[mav.MAVLink_message], bytes | None] | None = None) -> None:
        super().__init__()
        self.respond = respond
        self._codec = MavCodec(lambda data: None)
        self._sent: list[tuple[float, mav.MAVLink_message]] = []
        self._condition = Condition()
        self.open_count = 0

    def open(self) -> None:
        if not self.ready.is_set():
            self.open_count += 1
        super().open()

    def write(self, data: bytes) -> int:
        sent = super().write(data)
        for msg in self._codec.parse(data[:sent]):
            with self._condition:
                self._sent.append((monotonic(), msg))
                self._condition.notify_all()
            if self.respond is not None and (response := self.respond(msg)):
                self.incoming.put(response)
        return sent

    def sent_frames(self, kind: str, minimum: int = 0, timeout: float = 2.0) -> list[tuple[float, mav.MAVLink_message]]:
        def matching() -> list[tuple[float, mav.MAVLink_message]]:
            return [(timestamp, msg) for timestamp, msg in self._sent if msg.get_type() == kind]

        with self._condition:
            assert self._condition.wait_for(lambda: len(matching()) >= minimum, timeout), f"缺少 {kind} 帧"
            return matching()
