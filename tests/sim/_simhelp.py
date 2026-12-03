"""模拟飞机测试的公共工具：回环传输、原始 MAVLink 客户端与发现辅助。"""

from __future__ import annotations

import socket
from collections.abc import Callable
from contextlib import closing
from queue import Empty, Queue
from threading import Condition, Event, Thread
from time import monotonic, sleep

from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link.discovery import (
    DiscoveryResult,
    discover,
    make_probe,
    plan_endpoints,
)
from zdwrj.core.link.transport import TcpTransport, Transport

GCS_SYSID = 255
GCS_COMPID = 190


class PairTransport(Transport):
    """与另一端的回环传输配对，用于 `SimVehicle.attach()`。"""

    def __init__(self, name: str = "pair") -> None:
        super().__init__()
        self.name = name
        self.incoming: Queue[bytes] = Queue()
        self.peer: PairTransport | None = None
        self._closed = Event()

    def open(self) -> None:
        """回环传输无需打开。"""

    def read(self, timeout: float) -> bytes:
        """读取对端写入的数据，无数据时返回空字节。"""
        if self._closed.is_set():
            raise ConnectionError("回环传输已关闭")
        try:
            return self.incoming.get(timeout=timeout)
        except Empty:
            return b""

    def write(self, data: bytes) -> int:
        """把 data 交给对端；对端不存在或已关闭时返回 0。"""
        peer = self.peer
        if self._closed.is_set() or peer is None:
            return 0
        peer.incoming.put(data)
        return len(data)

    def close(self) -> None:
        """关闭本端，可重复调用。"""
        self._closed.set()

    def describe(self) -> dict[str, object]:
        """返回回环传输名称。"""
        return {"type": "pair", "name": self.name}


def make_pair() -> tuple[PairTransport, PairTransport]:
    """创建一对互相连通的回环传输，返回（模拟飞机端，地面站端）。"""
    vehicle_end = PairTransport("sim")
    gcs_end = PairTransport("gcs")
    vehicle_end.peer = gcs_end
    gcs_end.peer = vehicle_end
    return vehicle_end, gcs_end


class _FrameSink:
    """把 pymavlink 编码出的帧写进传输。"""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def write(self, data: bytes | bytearray) -> None:
        self._transport.write(bytes(data))


class _DiscardSink:
    """解析用的输出目标，直接丢弃。"""

    def write(self, data: bytes | bytearray) -> None:
        pass


class RawLink:
    """直接用 pymavlink 与模拟飞机通信的测试客户端。

    发送使用独立的编码器、接收使用独立的解析器，二者在不同线程也不会互相
    影响。收到的消息缓存在内存中，`wait()` 取出匹配的第一条。
    """

    def __init__(self, port: int, host: str = "127.0.0.1") -> None:
        self.transport = TcpTransport(host, port, connect_timeout=2.0)
        self.transport.open()
        self.encoder = mav.MAVLink(
            _FrameSink(self.transport), srcSystem=GCS_SYSID, srcComponent=GCS_COMPID,
        )
        self.decoder = mav.MAVLink(
            _DiscardSink(), srcSystem=GCS_SYSID, srcComponent=GCS_COMPID,
        )
        self.decoder.robust_parsing = True
        self._condition = Condition()
        self._messages: list[mav.MAVLink_message] = []
        self._closed = Event()
        self._reader = Thread(target=self._read_loop, name="raw-link-reader", daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        while not self._closed.is_set():
            try:
                data = self.transport.read(0.05)
            except Exception:
                break
            if not data:
                continue
            try:
                received = self.decoder.parse_buffer(data) or []
            except Exception:
                break
            if received:
                with self._condition:
                    self._messages.extend(received)
                    self._condition.notify_all()

    def send(self, operation: Callable[[mav.MAVLink], None]) -> None:
        """用地面站身份执行一次编码发送，例如 `send(lambda m: m.param_request_list_send(1, 1))`。"""
        operation(self.encoder)

    def _take(self, kind: str, predicate: Callable[[mav.MAVLink_message], bool] | None) -> mav.MAVLink_message | None:
        for index, message in enumerate(self._messages):
            if message.get_type() == kind and (predicate is None or predicate(message)):
                return self._messages.pop(index)
        return None

    def wait(
        self,
        kind: str,
        timeout: float = 2.0,
        predicate: Callable[[mav.MAVLink_message], bool] | None = None,
    ) -> mav.MAVLink_message:
        """等待一条匹配 kind 的消息并返回；超时抛出 AssertionError。"""
        deadline = monotonic() + timeout
        with self._condition:
            while True:
                message = self._take(kind, predicate)
                if message is not None:
                    return message
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise AssertionError(f"等待 {kind} 超时（{timeout} 秒）")
                self._condition.wait(remaining)

    def wait_for_count(
        self,
        kind: str,
        count: int,
        timeout: float = 2.0,
        predicate: Callable[[mav.MAVLink_message], bool] | None = None,
    ) -> list[mav.MAVLink_message]:
        """等待累计 count 条匹配 kind 的消息，返回这些消息；超时抛出 AssertionError。"""
        deadline = monotonic() + timeout
        found: list[mav.MAVLink_message] = []
        with self._condition:
            while True:
                while len(found) < count:
                    message = self._take(kind, predicate)
                    if message is None:
                        break
                    found.append(message)
                if len(found) >= count:
                    return found
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise AssertionError(f"等待 {count} 条 {kind} 超时，已收到 {len(found)} 条")
                self._condition.wait(remaining)

    def count(
        self,
        kind: str,
        predicate: Callable[[mav.MAVLink_message], bool] | None = None,
    ) -> int:
        """返回缓存中匹配 kind 的消息条数，不取出。"""
        with self._condition:
            return sum(
                1 for message in self._messages
                if message.get_type() == kind and (predicate is None or predicate(message))
            )

    def clear(self) -> None:
        """清空消息缓存。"""
        with self._condition:
            self._messages.clear()

    def close(self) -> None:
        """关闭连接，可重复调用。"""
        self._closed.set()
        self.transport.close()
        self._reader.join(1.0)


def free_udp_port() -> int:
    """返回一个当前空闲的本地 UDP 端口。"""
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def discover_tcp(port: int) -> DiscoveryResult:
    """按任务单方式规划唯一 TCP 端点并完成真实探测。"""
    endpoints = plan_endpoints([], net=[("tcp", f"127.0.0.1:{port}")])
    return discover(
        endpoints, make_probe(),
        total_timeout=5.0, select_window=0.2, probe_timeout=2.5,
    )


def discover_udp(port: int) -> DiscoveryResult:
    """按任务单方式规划唯一 UDP 端点并完成真实探测。"""
    endpoints = plan_endpoints([], net=[("udp", f"127.0.0.1:{port}")])
    return discover(
        endpoints, make_probe(),
        total_timeout=5.0, select_window=0.2, probe_timeout=2.5,
    )


def wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.02) -> bool:
    """轮询 predicate 直到为真或超时；返回是否在超时前变为真。"""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return True
        sleep(interval)
    return predicate()
