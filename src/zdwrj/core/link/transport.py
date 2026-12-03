"""串口、TCP 和 UDP 的字节传输。"""

import select
import socket
from abc import ABC, abstractmethod
from collections import Counter
from concurrent.futures import Future
from dataclasses import dataclass
from logging import getLogger
from threading import Thread
from time import monotonic

import serial
from serial.tools import list_ports

_logger = getLogger(__name__)
_MAX_IO_WAIT_S = 0.1
_READ_SIZE = 65_536
_Address = tuple[str, int] | tuple[str, int, int, int]
_AddressInfo = tuple[int, int, int, str, _Address]


@dataclass(frozen=True, slots=True)
class PortInfo:
    """串口设备名及 USB 标识、厂商、描述、序列号和硬件标识。"""

    device: str
    vid: int | None
    pid: int | None
    manufacturer: str | None
    description: str | None
    serial_number: str | None
    hwid: str | None


def list_serial_ports() -> list[PortInfo]:
    """枚举操作系统报告的串口并返回设备信息，枚举失败时传播 OSError。"""
    return [
        PortInfo(
            device=port.device,
            vid=port.vid,
            pid=port.pid,
            manufacturer=port.manufacturer,
            description=port.description,
            serial_number=port.serial_number,
            hwid=port.hwid,
        )
        for port in list_ports.comports()
    ]


class Transport(ABC):
    """连接的字节传输接口，读写由所属 I/O 线程调用。"""

    _reported_write_losses = 0

    def __init__(self) -> None:
        self._write_losses: Counter[str] = Counter()

    def _log_write_loss(self, reason: str, error: Exception | None = None) -> None:
        self._reported_write_losses += 1
        self._write_losses[reason] += 1
        count = self._write_losses[reason]
        if count == 1 or count % 100 == 0:
            detail = f"：{error}" if error is not None else ""
            _logger.warning("%s%s，累计 %d 次", reason, detail, count)

    @abstractmethod
    def open(self) -> None:
        """打开传输连接，失败时传播 OSError。"""

    @abstractmethod
    def read(self, timeout: float) -> bytes:
        """返回接收字节，等待上限为 timeout 秒与 0.1 秒中的较小值。

        无数据时返回空字节，断开或读取失败时抛出 OSError。
        """

    @abstractmethod
    def write(self, data: bytes) -> int:
        """发送 data 并返回传输接受的字节数，无法发送时返回 0。"""

    @abstractmethod
    def close(self) -> None:
        """关闭连接，可重复调用。关闭失败时记日志。"""

    @abstractmethod
    def describe(self) -> dict[str, object]:
        """返回便于记录的端点描述字典。"""


class SerialTransport(Transport):
    """连接串口 port，baud 单位为波特，dtr_mode 指定打开时的控制线状态。

    dtr_mode 可取 assert 或 untouched，其他值会抛出 ValueError。
    """

    def __init__(self, port: str, baud: int, dtr_mode: str) -> None:
        super().__init__()
        if dtr_mode not in {"assert", "untouched"}:
            raise ValueError(f"无效的 DTR 模式：{dtr_mode!r}")
        self._port = port
        self._baud = baud
        self._dtr_mode = dtr_mode
        self._serial: serial.Serial | None = None

    def open(self) -> None:
        """按配置设置 DTR 和 RTS 后打开串口，失败时传播 OSError。"""
        if self._serial is not None:
            return
        # pySerial 3.5 在 POSIX 上的零超时写入遇到缓冲区满时可能持续重试。
        port = serial.Serial(
            port=None, baudrate=self._baud, timeout=0.05, write_timeout=_MAX_IO_WAIT_S,
            xonxoff=False, rtscts=False, dsrdtr=False,
        )
        port.port = self._port
        port.dtr = self._dtr_mode == "assert"
        if self._dtr_mode == "untouched":
            # 先设定软件端状态。驱动打开设备时可能产生的瞬时置位由系统控制。
            port.rts = False
        port.open()
        self._serial = port

    def read(self, timeout: float) -> bytes:
        """等待读取串口数据至多 timeout 秒，单次最多 0.1 秒。读取失败抛出 OSError。"""
        port = self._serial
        if port is None:
            raise ConnectionError("串口尚未打开")
        wait = _read_timeout(timeout)
        if port.timeout != wait:
            port.timeout = wait
        available = min(max(port.in_waiting, 1), _READ_SIZE)
        return port.read(available)

    def write(self, data: bytes) -> int:
        """用至多 0.1 秒将 data 交给串口驱动，返回驱动确认的字节数。"""
        port = self._serial
        if port is None:
            self._log_write_loss("串口尚未打开，丢弃发送")
            return 0
        try:
            sent = port.write(data)
        except OSError as error:
            self._log_write_loss("串口写入失败", error)
            return 0
        if data and sent == 0:
            self._log_write_loss("串口未接受发送数据")
        return sent

    def close(self) -> None:
        """关闭串口，可重复调用，关闭失败时记日志。"""
        port, self._serial = self._serial, None
        if port is not None:
            try:
                port.close()
            except Exception:
                _logger.exception("关闭串口 %s 失败", self._port)

    def describe(self) -> dict[str, object]:
        """返回串口、波特率和 DTR 模式。"""
        return {"type": "serial", "port": self._port, "baud": self._baud, "dtr_mode": self._dtr_mode}


def _read_timeout(timeout: float) -> float:
    return max(0.0, min(timeout, _MAX_IO_WAIT_S))


def _close_socket(sock: socket.socket) -> None:
    try:
        sock.close()
    except Exception:
        _logger.exception("关闭套接字失败")


def _resolve_stream(host: str, port: int, deadline: float) -> list[_AddressInfo]:
    resolved: Future[list[_AddressInfo]] = Future()

    def resolve() -> None:
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except Exception as error:
            _logger.debug("解析 TCP 主机 %s 失败：%s", host, error)
            resolved.set_exception(error)
        else:
            resolved.set_result(addresses)

    # 系统 DNS 查询没有 socket 超时。守护线程只解析地址，连接仍由 I/O 线程创建。
    Thread(target=resolve, name="zdwrj-tcp-resolve", daemon=True).start()
    return resolved.result(timeout=max(0.0, deadline - monotonic()))


class _SocketTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self._socket: socket.socket | None = None

    def _readable_socket(self, timeout: float) -> socket.socket | None:
        sock = self._socket
        if sock is None:
            raise ConnectionError("套接字尚未打开")
        try:
            readable, _, _ = select.select([sock], [], [], _read_timeout(timeout))
        except ValueError as error:
            _logger.debug("套接字在读取前已失效：%s", error)
            raise ConnectionError("套接字在读取前已失效") from error
        return sock if readable else None

    def close(self) -> None:
        """关闭套接字，可重复调用，关闭失败时记日志。"""
        sock, self._socket = self._socket, None
        if sock is not None:
            _close_socket(sock)


class TcpTransport(_SocketTransport):
    """连接 host 和端口 port，解析和连接共用 connect_timeout 秒的预算。"""

    def __init__(self, host: str, port: int, connect_timeout: float = 3.0) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._connect_timeout = connect_timeout

    def open(self) -> None:
        """解析地址并建立 TCP 连接，失败时抛出 OSError，超时抛出 TimeoutError。"""
        if self._socket is not None:
            return
        deadline = monotonic() + self._connect_timeout
        last_error: OSError | None = None
        for family, kind, protocol, _, address in _resolve_stream(self._host, self._port, deadline):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("TCP 连接超时")
            sock: socket.socket | None = None
            try:
                sock = socket.socket(family, kind, protocol)
                sock.settimeout(remaining)
                sock.connect(address)
                sock.setblocking(False)
            except OSError as error:
                _logger.debug("连接 TCP 端点 %s 失败：%s", address, error)
                if sock is not None:
                    _close_socket(sock)
                last_error = error
            else:
                self._socket = sock
                return
        if last_error is not None:
            raise last_error
        raise ConnectionError(f"没有可用的 TCP 地址：{self._host}")

    def read(self, timeout: float) -> bytes:
        """读取 TCP 字节，至多等待 timeout 秒且单次最多 0.1 秒。

        对端关闭时抛出 ConnectionError，其他读取失败时抛出 OSError。
        """
        sock = self._readable_socket(timeout)
        if sock is None:
            return b""
        data = sock.recv(_READ_SIZE)
        if not data:
            raise ConnectionError("TCP 对端已关闭连接")
        return data

    def write(self, data: bytes) -> int:
        """在单次 I/O 时间预算内发送 data，返回 TCP 实际接受的字节数。"""
        sock = self._socket
        if sock is None:
            self._log_write_loss("TCP 尚未连接，丢弃发送")
            return 0

        deadline = monotonic() + _MAX_IO_WAIT_S
        view = memoryview(data)
        sent = 0
        try:
            while sent < len(view):
                remaining = max(0.0, deadline - monotonic())
                if remaining == 0 or not select.select([], [sock], [], remaining)[1]:
                    self._log_write_loss("TCP 写入超时")
                    break
                count = sock.send(view[sent:])
                if count == 0:
                    self._log_write_loss("TCP 未接受发送数据")
                    break
                sent += count
        except (OSError, ValueError) as error:
            self._log_write_loss("TCP 写入失败", error)
        return sent

    def describe(self) -> dict[str, object]:
        """返回 TCP 主机及端口。"""
        return {"type": "tcp", "host": self._host, "port": self._port}


class UdpTransport(_SocketTransport):
    """监听 bind_host 和 bind_port，将发出的数据报送给最近来包的端点。"""

    def __init__(self, bind_host: str = "0.0.0.0", bind_port: int = 14550) -> None:
        super().__init__()
        self._bind_host = bind_host
        self._bind_port = bind_port
        self._local_address: _Address | None = None
        self._peer: _Address | None = None

    @property
    def peer(self) -> _Address | None:
        """返回最近一次来包地址，尚未收到数据报时为 None。"""
        return self._peer if self._socket is not None else None

    def open(self) -> None:
        """绑定本地 UDP 端口，失败时抛出 OSError。"""
        if self._socket is not None:
            return
        family = socket.AF_INET6 if ":" in self._bind_host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            sock.bind((self._bind_host, self._bind_port))
            sock.setblocking(False)
            self._local_address = sock.getsockname()
        except Exception:
            _logger.debug("绑定 UDP 端点失败", exc_info=True)
            _close_socket(sock)
            raise
        self._peer = None
        self._socket = sock

    def read(self, timeout: float) -> bytes:
        """读取一个数据报并更新 peer，等待至多 timeout 秒且单次最多 0.1 秒。"""
        sock = self._readable_socket(timeout)
        if sock is None:
            return b""
        data, sender = sock.recvfrom(_READ_SIZE)
        self._peer = sender
        return data

    def write(self, data: bytes) -> int:
        """向最近来包的端点发送 data，返回字节数。无法发送时返回 0 并限频记日志。"""
        sock, peer = self._socket, self._peer
        if sock is None:
            self._log_write_loss("UDP 尚未打开，丢弃发送")
            return 0
        if peer is None:
            self._log_write_loss("UDP 尚无 peer，丢弃发送")
            return 0
        try:
            sent = sock.sendto(data, peer)
        except OSError as error:
            self._log_write_loss("UDP 写入失败", error)
            return 0
        if data and sent == 0:
            self._log_write_loss("UDP 未接受发送数据")
        return sent

    def close(self) -> None:
        """关闭 UDP 并清空端点状态，可重复调用，关闭失败时记日志。"""
        super().close()
        self._peer = None
        self._local_address = None

    def describe(self) -> dict[str, object]:
        """返回 UDP 本地端点和最近一次来包地址。"""
        address = self._local_address
        bind_port = address[1] if address is not None else self._bind_port
        return {"type": "udp", "bind_host": self._bind_host, "bind_port": bind_port, "peer": self.peer}
