"""模拟一架会说 MAVLink 的飞机，供自动化测试、界面开发与演示使用。

连接方式有三种，可在启动前组合使用（命令行可同时开 TCP 与 UDP）：

- `serve_tcp()`：作为 TCP 服务器监听，等同 ArduPilot SITL 的 5760 端口；
- `send_udp()`：主动向地面站 UDP 端口发送并接收回包，等同 WiFi 数传；
- `attach()`：对接任意 T-003 `Transport`，测试中与回环传输配对。

本模块是测试与演示工具，不属于诊断软件；诊断软件的任何代码都不得导入
`zdwrj.sim`。模拟飞机在独立线程中读传输、解析地面站消息、按频率发送遥测，
同一连接的发送状态只由该连接的线程读写。
"""

from __future__ import annotations

import random
import socket
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from logging import getLogger
from threading import Event, RLock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Literal

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..core.link.transport import Transport
from . import telemetry
from .faults import FaultSet
from .firmware import FirmwareIdentity, identity_for
from .logs import SimLog, build_logs, log_content
from .params import SimParam, apply_uncalibrated, default_drop_indexes, parameter_table

if TYPE_CHECKING:
    from pymavlink.dialects.v20.ardupilotmega import MAVLink

_logger = getLogger(__name__)

Family = Literal["ardupilot", "px4"]
VersionResponse = Literal["both", "legacy_only", "none"]

_MAX_WAIT_S = 0.05
_READ_SIZE = 65_536
_HEARTBEAT_PERIOD_S = 1.0
_GARBAGE_PERIOD_S = 1.0
_CLOSE_TIMEOUT_S = 0.9
_WRITE_TIMEOUT_S = 0.1
_MIN_RATE_HZ = 0.1
_MAX_RATE_HZ = 50.0
_MAX_LOGGED_COMMANDS = 500
# MAVLink 的 PARAM_REQUEST_READ.param_index 是 int16，-1 表示改用参数名查找。
_UNUSED_PARAM_INDEX = -1

# 默认遥测频率，单位 Hz。任务单要求默认 1～4 Hz。
_DEFAULT_RATE_HZ: dict[str, dict[int, float]] = {
    "ardupilot": {
        mav.MAVLINK_MSG_ID_SYS_STATUS: 2.0,
        mav.MAVLINK_MSG_ID_BATTERY_STATUS: 2.0,
        mav.MAVLINK_MSG_ID_GPS_RAW_INT: 2.0,
        mav.MAVLINK_MSG_ID_VIBRATION: 4.0,
        mav.MAVLINK_MSG_ID_RAW_IMU: 4.0,
        mav.MAVLINK_MSG_ID_SCALED_PRESSURE: 2.0,
        mav.MAVLINK_MSG_ID_EKF_STATUS_REPORT: 2.0,
        mav.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW: 4.0,
        mav.MAVLINK_MSG_ID_RC_CHANNELS: 2.0,
    },
    "px4": {
        mav.MAVLINK_MSG_ID_SYS_STATUS: 2.0,
        mav.MAVLINK_MSG_ID_BATTERY_STATUS: 2.0,
        mav.MAVLINK_MSG_ID_GPS_RAW_INT: 2.0,
        mav.MAVLINK_MSG_ID_RAW_IMU: 4.0,
        mav.MAVLINK_MSG_ID_SCALED_PRESSURE: 2.0,
        mav.MAVLINK_MSG_ID_ESTIMATOR_STATUS: 2.0,
        mav.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW: 4.0,
        mav.MAVLINK_MSG_ID_RC_CHANNELS: 2.0,
    },
}

# 各家族可发送的消息类型；收到不支持的 SET_MESSAGE_INTERVAL 时不产生数据。
_SUPPORTED_IDS: dict[str, frozenset[int]] = {
    "ardupilot": frozenset({
        *_DEFAULT_RATE_HZ["ardupilot"],
        mav.MAVLINK_MSG_ID_RADIO_STATUS,
    }),
    "px4": frozenset({
        *_DEFAULT_RATE_HZ["px4"],
        mav.MAVLINK_MSG_ID_RADIO_STATUS,
    }),
}


class _Sink:
    """pymavlink 的输出文件接口：把编码后的原始帧交给回调。"""

    def __init__(self, write: Callable[[bytes], None]) -> None:
        self._write = write

    def write(self, data: bytes | bytearray) -> None:
        self._write(bytes(data))


class _DiscardSink:
    """pymavlink 解析用的文件接口：解析时不需要写回任何内容。"""

    def write(self, data: bytes | bytearray) -> None:
        pass


class _TcpConnectionTransport(Transport):
    """一条已接受的 TCP 连接；读取超时返回空字节，对端断开时抛出 ConnectionError。"""

    def __init__(self, sock: socket.socket, peer: tuple[object, ...]) -> None:
        super().__init__()
        self._sock: socket.socket | None = sock
        self._peer = peer
        sock.settimeout(_MAX_WAIT_S)

    def open(self) -> None:
        """已连接，无需再打开。"""

    def read(self, timeout: float) -> bytes:
        """读取至多 0.05 秒的数据，无数据时返回空字节。"""
        sock = self._sock
        if sock is None:
            raise ConnectionError("TCP 连接已关闭")
        try:
            data = sock.recv(_READ_SIZE)
        except socket.timeout:
            return b""
        except BlockingIOError:
            return b""
        except OSError as error:
            raise ConnectionError(f"TCP 连接读取失败：{error}") from error
        if not data:
            raise ConnectionError("TCP 对端已关闭连接")
        return data

    def write(self, data: bytes) -> int:
        """在 0.1 秒内发送 data，返回实际发送的字节数。"""
        sock = self._sock
        if sock is None:
            self._log_write_loss("TCP 连接已关闭，丢弃发送")
            return 0
        deadline = monotonic() + _WRITE_TIMEOUT_S
        view = memoryview(data)
        sent = 0
        try:
            while sent < len(view):
                if monotonic() >= deadline:
                    break
                count = sock.send(view[sent:])
                if count <= 0:
                    break
                sent += count
        except socket.timeout:
            pass
        except OSError as error:
            self._log_write_loss("TCP 写入失败", error)
            return sent
        if sent < len(data):
            self._log_write_loss("TCP 写入不完整")
        return sent

    def close(self) -> None:
        """关闭套接字，可重复调用。"""
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                _logger.exception("sim_socket_close_failed 关闭 TCP 连接失败")

    def describe(self) -> dict[str, object]:
        """返回对端地址。"""
        if len(self._peer) >= 2:
            return {"type": "tcp", "peer": f"{self._peer[0]}:{self._peer[1]}"}
        return {"type": "tcp"}


class _UdpClientTransport(Transport):
    """主动向地面站 UDP 端口发送的传输，本地端口由系统分配。"""

    def __init__(self, host: str, port: int) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._peer: tuple[object, ...] | None = None
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("0.0.0.0", 0))
            sock.settimeout(_MAX_WAIT_S)
        except OSError:
            sock.close()
            raise
        self._sock: socket.socket | None = sock

    def open(self) -> None:
        """套接字在构造时已绑定，无需再打开。"""

    def read(self, timeout: float) -> bytes:
        """读取一个数据报；无数据时返回空字节。"""
        sock = self._sock
        if sock is None:
            raise ConnectionError("UDP 传输已关闭")
        try:
            data, sender = sock.recvfrom(_READ_SIZE)
        except (socket.timeout, BlockingIOError):
            return b""
        except OSError as error:
            # Windows 上向尚未绑定的端口发送后可能收到 ICMP 端口不可达，
            # 表现为下一次 recvfrom 抛出 ConnectionResetError，忽略即可。
            _logger.debug("UDP 读取被忽略：%s", error)
            return b""
        self._peer = sender
        return data

    def write(self, data: bytes) -> int:
        """向配置的地面站端点发送一个数据报，返回发送字节数。"""
        sock = self._sock
        if sock is None:
            self._log_write_loss("UDP 传输已关闭，丢弃发送")
            return 0
        try:
            return sock.sendto(data, (self._host, self._port))
        except OSError as error:
            self._log_write_loss("UDP 发送失败", error)
            return 0

    def close(self) -> None:
        """关闭套接字，可重复调用。"""
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                _logger.exception("sim_socket_close_failed 关闭 UDP 套接字失败")

    def describe(self) -> dict[str, object]:
        """返回目标端点与最近一次来包的对端。"""
        return {"type": "udp", "target": f"{self._host}:{self._port}", "peer": self._peer}


class _Session:
    """一条已建立连接的收发状态，只由负责该连接的线程访问。"""

    def __init__(self, transport: Transport, label: str, rng: random.Random) -> None:
        self.transport = transport
        self.label = label
        self.rng = rng
        self.encoder: MAVLink
        self.decoder: MAVLink
        # 消息 ID -> 发送间隔（秒）；next_due 为下一次应发送的时间。
        self.rates: dict[int, float] = {}
        self.next_due: dict[int, float] = {}
        self.next_heartbeat = 0.0
        self.next_garbage = 0.0
        self.heartbeat_was_dropped = False


class SimVehicle:
    """软件模拟的飞机。

    family 取 `ardupilot` 或 `px4`，决定心跳中的 autopilot 字段、版本编码、
    默认遥测和参数表；sysid、compid 为 MAVLink 源标识；seed 决定伪随机内容，
    相同 seed 得到相同结果；faults 为启动时注入的故障名集合或映射。
    """

    def __init__(
        self,
        family: str = "ardupilot",
        sysid: int = 1,
        compid: int = 1,
        seed: int = 0,
        faults: Iterable[str] | Mapping[str, Mapping[str, object]] | None = None,
        version_response: str = "both",
    ) -> None:
        if family not in ("ardupilot", "px4"):
            raise ValueError(f"未知的飞控家族：{family!r}")
        if type(sysid) is not int or not 1 <= sysid <= 255:
            raise ValueError("sysid 必须是 1 到 255 之间的整数")
        if type(compid) is not int or not 1 <= compid <= 255:
            raise ValueError("compid 必须是 1 到 255 之间的整数")
        if type(seed) is not int:
            raise ValueError("seed 必须是整数")
        if version_response not in ("both", "legacy_only", "none"):
            raise ValueError(f"未知的版本应答方式：{version_response!r}")
        self._family: Family = family
        self._sysid = sysid
        self._compid = compid
        self._seed = seed
        self._clock_origin = monotonic()
        self._faults = FaultSet(faults)
        self._version_response: VersionResponse = version_response
        self._identity = identity_for(family, seed)
        self._params = parameter_table(family)
        self._supported = _SUPPORTED_IDS[family]
        self._logs = build_logs(seed)
        self._log_cache: dict[int, bytes] = {}
        self._lock = RLock()
        self._state: Literal["new", "running", "stopped"] = "new"
        self._stop = Event()
        self._armed = False
        self._heartbeat_resume_at: float | None = None
        self._clipping = 0
        self._commands: deque[dict[str, object]] = deque(maxlen=_MAX_LOGGED_COMMANDS)
        self._tcp_servers: list[tuple[socket.socket, str]] = []
        self._transports: list[tuple[str, Transport]] = []
        self._active_transports: list[Transport] = []
        self._threads: list[Thread] = []
        self._next_session_index = 0
        self._garbage_pattern = _make_garbage(seed)
        self._senders: dict[int, Callable[[MAVLink], None]] = {
            mav.MAVLINK_MSG_ID_SYS_STATUS: self._tx_sys_status,
            mav.MAVLINK_MSG_ID_BATTERY_STATUS: self._tx_battery_status,
            mav.MAVLINK_MSG_ID_GPS_RAW_INT: self._tx_gps_raw_int,
            mav.MAVLINK_MSG_ID_VIBRATION: self._tx_vibration,
            mav.MAVLINK_MSG_ID_RAW_IMU: self._tx_raw_imu,
            mav.MAVLINK_MSG_ID_SCALED_PRESSURE: self._tx_scaled_pressure,
            mav.MAVLINK_MSG_ID_EKF_STATUS_REPORT: self._tx_ekf_status_report,
            mav.MAVLINK_MSG_ID_ESTIMATOR_STATUS: self._tx_estimator_status,
            mav.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW: self._tx_servo_output_raw,
            mav.MAVLINK_MSG_ID_RC_CHANNELS: self._tx_rc_channels,
            mav.MAVLINK_MSG_ID_RADIO_STATUS: self._tx_radio_status,
        }

    # ------------------------------------------------------------------ 配置

    @property
    def family(self) -> str:
        """返回飞控家族。"""
        return self._family

    @property
    def sysid(self) -> int:
        """返回 MAVLink 系统标识。"""
        return self._sysid

    @property
    def compid(self) -> int:
        """返回 MAVLink 组件标识。"""
        return self._compid

    @property
    def firmware(self) -> FirmwareIdentity:
        """返回本机模拟的固件版本信息（不可变）。"""
        return self._identity

    @property
    def armed(self) -> bool:
        """返回飞机当前是否解锁。"""
        with self._lock:
            return self._armed

    @property
    def active_faults(self) -> tuple[str, ...]:
        """返回当前注入的故障名，按任务单顺序排列。"""
        return self._faults.names()

    def set_armed(self, armed: bool = True) -> None:
        """模拟飞手解锁或上锁；状态从下一次心跳起对地面站可见。

        参数 armed 为 True 表示解锁。非布尔值按布尔真值处理。
        """
        with self._lock:
            changed = bool(armed) != self._armed
            self._armed = bool(armed)
        if changed:
            _logger.info("sim_armed_changed 模拟飞机解锁状态变化", extra={"data": {
                "armed": self._armed, "sysid": self._sysid, "compid": self._compid,
            }})

    def set_version_response(self, mode: str) -> None:
        """设置版本请求的应答方式：both、legacy_only 或 none，非法值抛出 ValueError。"""
        if mode not in ("both", "legacy_only", "none"):
            raise ValueError(f"未知的版本应答方式：{mode!r}")
        with self._lock:
            self._version_response = mode  # type: ignore[assignment]

    def serve_tcp(self, host: str = "127.0.0.1", port: int = 0) -> int:
        """作为 TCP 服务器监听 host:port，返回实际端口；port 为 0 时由系统分配。"""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((host, port))
            server.listen(1)
            server.settimeout(_MAX_WAIT_S)
        except OSError:
            server.close()
            raise
        actual_port = int(server.getsockname()[1])
        label = f"tcp {host}:{actual_port}"
        with self._lock:
            if self._state != "new":
                server.close()
                raise RuntimeError("连接方式只能在启动前配置")
            self._tcp_servers.append((server, label))
        _logger.info("sim_listening_tcp 模拟飞机开始监听 TCP", extra={"data": {
            "family": self._family, "sysid": self._sysid, "compid": self._compid,
            "host": host, "port": actual_port,
        }})
        return actual_port

    def send_udp(self, host: str = "127.0.0.1", port: int = 14550) -> None:
        """主动向地面站 host:port 发送；本地端口由系统分配，也用于接收回包。"""
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("UDP 端口必须在 1 到 65535 之间")
        transport = _UdpClientTransport(host, port)
        with self._lock:
            if self._state != "new":
                transport.close()
                raise RuntimeError("连接方式只能在启动前配置")
            self._transports.append(("udp", transport))
        _logger.info("sim_udp_target 模拟飞机将向地面站发送 UDP", extra={"data": {
            "family": self._family, "sysid": self._sysid, "compid": self._compid,
            "host": host, "port": port,
        }})

    def attach(self, transport: Transport) -> None:
        """连接任意 T-003 Transport；start() 时由模拟飞机打开并开始收发。"""
        with self._lock:
            if self._state != "new":
                raise RuntimeError("连接方式只能在启动前配置")
            self._transports.append(("attach", transport))
        _logger.info("sim_attached 模拟飞机已挂接传输", extra={"data": {
            "family": self._family, "sysid": self._sysid, "compid": self._compid,
            "transport": type(transport).__name__,
        }})

    # -------------------------------------------------------------- 生命周期

    def start(self) -> None:
        """按已配置的连接方式启动收发线程；未配置连接方式时抛出 RuntimeError。"""
        with self._lock:
            if self._state == "running":
                return
            if self._state == "stopped":
                raise RuntimeError("模拟飞机已停止，请重新创建")
            if not self._tcp_servers and not self._transports:
                raise RuntimeError("请先调用 serve_tcp、send_udp 或 attach 配置连接方式")
            if self._faults.active("heartbeat_drop") and self._heartbeat_resume_at is None:
                seconds = float(self._faults.options("heartbeat_drop").get("seconds", 5.0))
                self._heartbeat_resume_at = monotonic() + max(0.0, seconds)
            self._state = "running"
            self._stop.clear()
            threads: list[Thread] = []
            for index, (server, label) in enumerate(self._tcp_servers):
                threads.append(Thread(
                    target=self._accept_loop, args=(server, label),
                    name=f"sim-tcp-{index}", daemon=True,
                ))
            for index, (kind, transport) in enumerate(self._transports):
                threads.append(Thread(
                    target=self._transport_loop, args=(kind, transport, index),
                    name=f"sim-{kind}-{index}", daemon=True,
                ))
            self._threads = threads
            describe = self._describe()
        for thread in threads:
            thread.start()
        _logger.info("sim_started 模拟飞机已启动", extra={"data": describe})

    def stop(self) -> None:
        """停止收发并释放端口，最多等待约 0.9 秒；可重复调用。"""
        with self._lock:
            if self._state == "stopped":
                return
            self._state = "stopped"
            self._stop.set()
            tcp_servers = list(self._tcp_servers)
            transports = list(self._transports)
            active = list(self._active_transports)
            threads = list(self._threads)
        for server, label in tcp_servers:
            _close_socket(server, label)
        for _, transport in transports:
            _close_transport(transport, "configured")
        for transport in active:
            _close_transport(transport, "active")
        deadline = monotonic() + _CLOSE_TIMEOUT_S
        for thread in threads:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            thread.join(remaining)
        _logger.info("sim_stopped 模拟飞机已停止", extra={"data": self._describe()})

    # ------------------------------------------------------------ 运行内状态

    def inject(self, name: str, **options: object) -> None:
        """运行中注入故障 name，options 为该故障的参数；非法名称抛出 ValueError。"""
        self._faults.add(name, **options)
        if name == "heartbeat_drop":
            seconds = float(self._faults.options(name).get("seconds", 5.0))
            with self._lock:
                self._heartbeat_resume_at = (
                    monotonic() + max(0.0, seconds) if self._state == "running" else None
                )
        _logger.info("sim_fault_injected 已注入故障", extra={"data": {
            "fault": name, "options": dict(options), "active": list(self._faults.names()),
        }})

    def clear(self, name: str) -> None:
        """清除故障 name；本来不存在时直接返回。"""
        self._faults.remove(name)
        if name == "heartbeat_drop":
            with self._lock:
                self._heartbeat_resume_at = None
        _logger.info("sim_fault_cleared 已清除故障", extra={"data": {
            "fault": name, "active": list(self._faults.names()),
        }})

    def received_commands(self) -> list[dict[str, object]]:
        """返回收到过的 COMMAND_LONG 列表副本，供测试检查地面站下发过的命令。"""
        with self._lock:
            return [dict(command) for command in self._commands]

    # ---------------------------------------------------------------- 线程体

    def _accept_loop(self, server: socket.socket, label: str) -> None:
        while not self._stop.is_set():
            try:
                client, peer = server.accept()
            except socket.timeout:
                continue
            except OSError as error:
                _logger.debug("sim_accept_stopped TCP 监听结束：%s", error, extra={"data": {
                    "channel": label,
                }})
                break  # 监听套接字已被 stop() 关闭
            transport = _TcpConnectionTransport(client, peer)
            with self._lock:
                index = self._next_session_index
                self._next_session_index += 1
            peer_text = f"{peer[0]}:{peer[1]}" if len(peer) >= 2 else "unknown"
            session = self._create_session(transport, index, f"{label} <- {peer_text}")
            _logger.info("sim_client_connected 地面站已连接", extra={"data": {
                "channel": session.label,
            }})
            try:
                self._run_session(session)
            finally:
                _close_transport(transport, session.label)

    def _transport_loop(self, kind: str, transport: Transport, index: int) -> None:
        with self._lock:
            session_index = self._next_session_index
            self._next_session_index += 1
        session = self._create_session(transport, session_index, kind)
        try:
            self._run_session(session)
        finally:
            _close_transport(transport, session.label)

    def _create_session(self, transport: Transport, index: int, label: str) -> _Session:
        session = _Session(
            transport=transport, label=label,
            rng=random.Random(self._seed * 7_919 + index + 1),
        )
        session.encoder = mav.MAVLink(
            _Sink(lambda data: self._write_frame(session, data)),
            srcSystem=self._sysid, srcComponent=self._compid,
        )
        session.decoder = mav.MAVLink(
            _DiscardSink(), srcSystem=self._sysid, srcComponent=self._compid,
        )
        session.decoder.robust_parsing = True
        return session

    def _run_session(self, session: _Session) -> None:
        with self._lock:
            if self._state == "stopped":
                return
            self._active_transports.append(session.transport)
        try:
            try:
                session.transport.open()
            except Exception:
                _logger.exception("sim_transport_open_failed 打开模拟飞机传输失败", extra={"data": {
                    "channel": session.label,
                }})
                return
            now = monotonic()
            self._reset_schedule(session, now)
            self._pump(session, now)
            while not self._stop.is_set():
                try:
                    data = session.transport.read(_MAX_WAIT_S)
                except Exception as error:
                    if not self._stop.is_set():
                        _logger.info("sim_link_closed 模拟飞机连接已断开：%s", error, extra={"data": {
                            "channel": session.label,
                        }})
                    else:
                        _logger.debug("sim_link_read_stopped 读取因停止而结束：%s", error, extra={"data": {
                            "channel": session.label,
                        }})
                    break
                if data:
                    try:
                        messages = session.decoder.parse_buffer(data) or []
                    except Exception:
                        _logger.exception("sim_parse_failed 解析地面站数据失败", extra={"data": {
                            "channel": session.label,
                        }})
                        messages = []
                    for message in messages:
                        try:
                            self._handle_message(session, message)
                        except Exception:
                            _logger.exception("sim_message_failed 处理地面站消息失败", extra={"data": {
                                "channel": session.label, "type": message.get_type(),
                            }})
                self._pump(session, monotonic())
        except Exception:
            _logger.exception("sim_session_failed 模拟飞机连接处理失败", extra={"data": {
                "channel": session.label,
            }})
        finally:
            with self._lock:
                if session.transport in self._active_transports:
                    self._active_transports.remove(session.transport)
            _close_transport(session.transport, session.label)

    def _reset_schedule(self, session: _Session, now: float) -> None:
        defaults = _DEFAULT_RATE_HZ[self._family]
        session.rates = {msg_id: 1.0 / hz for msg_id, hz in defaults.items()}
        session.next_due = {msg_id: now for msg_id in defaults}
        session.next_heartbeat = now
        session.next_garbage = now + _GARBAGE_PERIOD_S
        session.heartbeat_was_dropped = False

    def _pump(self, session: _Session, now: float) -> None:
        self._pump_heartbeat(session, now)
        if self._faults.active("garbage") and now >= session.next_garbage:
            self._write_raw(session, self._garbage_pattern, "garbage")
            session.next_garbage = now + _GARBAGE_PERIOD_S
        for msg_id, interval in session.rates.items():
            due = session.next_due.get(msg_id)
            if due is not None and now < due:
                continue
            if self._should_suppress(msg_id):
                # gps_missing：SYS_STATUS 保持声明，但完全不发 GPS 消息。
                session.next_due[msg_id] = now + interval
                continue
            sender = self._senders.get(msg_id)
            if sender is not None:
                sender(session.encoder)
            session.next_due[msg_id] = now + interval

    def _should_suppress(self, msg_id: int) -> bool:
        if self._faults.active("gps_missing") and msg_id in (
            mav.MAVLINK_MSG_ID_GPS_RAW_INT, mav.MAVLINK_MSG_ID_GPS2_RAW,
        ):
            return True
        return False

    def _pump_heartbeat(self, session: _Session, now: float) -> None:
        dropped = False
        if self._faults.active("heartbeat_drop"):
            with self._lock:
                resume_at = self._heartbeat_resume_at
            dropped = resume_at is None or now < resume_at
        if dropped:
            session.heartbeat_was_dropped = True
            session.next_heartbeat = now + _HEARTBEAT_PERIOD_S
            return
        if session.heartbeat_was_dropped:
            # 心跳恢复后立即补发一次，便于地面站尽快恢复“链路已恢复”。
            session.heartbeat_was_dropped = False
            session.next_heartbeat = now
        if now >= session.next_heartbeat:
            telemetry.send_heartbeat(
                session.encoder, family=self._family, armed=self._is_armed(),
            )
            session.next_heartbeat = now + _HEARTBEAT_PERIOD_S

    def _write_frame(self, session: _Session, frame: bytes) -> None:
        if self._faults.active("packet_loss"):
            probability = float(self._faults.options("packet_loss").get("p", 0.1))
            if probability > 0 and session.rng.random() < probability:
                # 帧被丢弃，但 pymavlink 已按正常顺序递增序号，接收端可见序号缺口。
                return
        self._write_raw(session, frame, "mavlink")

    def _write_raw(self, session: _Session, data: bytes, kind: str) -> None:
        try:
            session.transport.write(data)
        except Exception:
            _logger.exception("sim_write_failed 模拟飞机发送失败", extra={"data": {
                "channel": session.label, "kind": kind,
            }})

    # ------------------------------------------------------------ 消息处理

    def _handle_message(self, session: _Session, message: mav.MAVLink_message) -> None:
        kind = message.get_type()
        if kind == "COMMAND_LONG":
            self._handle_command(session, message)
        elif kind == "PARAM_REQUEST_LIST":
            if self._is_for_me(message):
                self._send_all_parameters(session.encoder)
        elif kind == "PARAM_REQUEST_READ":
            if self._is_for_me(message):
                self._send_parameter_read(session.encoder, message)
        elif kind == "LOG_REQUEST_LIST":
            if self._is_for_me(message):
                self._send_log_list(session.encoder, message)
        elif kind == "LOG_REQUEST_DATA":
            if self._is_for_me(message):
                self._send_log_data(session.encoder, message)

    def _handle_command(self, session: _Session, message: mav.MAVLink_message) -> None:
        self._record_command(message)
        if not self._is_for_me(message):
            return
        command = int(message.command)
        if command == mav.MAV_CMD_SET_MESSAGE_INTERVAL:
            self._set_message_interval(session, int(round(float(message.param1))), float(message.param2))
            self._send_ack(session.encoder, message, mav.MAV_RESULT_ACCEPTED)
        elif command == mav.MAV_CMD_REQUEST_MESSAGE:
            msg_id = int(round(float(message.param1)))
            self._send_ack(session.encoder, message, mav.MAV_RESULT_ACCEPTED)
            if msg_id == mav.MAVLINK_MSG_ID_AUTOPILOT_VERSION:
                self._send_version(session.encoder, "new")
        elif command == mav.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES:
            self._send_ack(session.encoder, message, mav.MAV_RESULT_ACCEPTED)
            if float(message.param1) >= 1:
                self._send_version(session.encoder, "legacy")
        else:
            self._send_ack(session.encoder, message, mav.MAV_RESULT_UNSUPPORTED)

    def _record_command(self, message: mav.MAVLink_message) -> None:
        entry: dict[str, object] = {
            "command": int(message.command),
            "target_system": int(message.target_system),
            "target_component": int(message.target_component),
            "source_system": message.get_srcSystem(),
            "source_component": message.get_srcComponent(),
        }
        for index in range(1, 8):
            entry[f"param{index}"] = float(getattr(message, f"param{index}"))
        with self._lock:
            self._commands.append(entry)

    def _send_ack(self, encoder: MAVLink, message: mav.MAVLink_message, result: int) -> None:
        encoder.command_ack_send(
            int(message.command), result,
            target_system=message.get_srcSystem(),
            target_component=message.get_srcComponent(),
        )

    def _set_message_interval(self, session: _Session, msg_id: int, interval_us: float) -> None:
        now = monotonic()
        data: dict[str, object] = {"msg_id": msg_id, "interval_us": interval_us}
        if interval_us < 0:
            session.rates.pop(msg_id, None)
            session.next_due.pop(msg_id, None)
            data["action"] = "stop"
        elif interval_us == 0:
            default_hz = _DEFAULT_RATE_HZ[self._family].get(msg_id)
            if default_hz is None:
                session.rates.pop(msg_id, None)
                session.next_due.pop(msg_id, None)
            else:
                session.rates[msg_id] = 1.0 / default_hz
                session.next_due[msg_id] = now
            data["action"] = "default"
        else:
            if msg_id not in self._supported:
                _logger.debug("sim_rate_unsupported 收到不支持消息的频率请求", extra={"data": data})
                return
            hz = min(max(1_000_000.0 / interval_us, _MIN_RATE_HZ), _MAX_RATE_HZ)
            # 立即发一次，能力探测的短观测窗口内也能看到数据。
            session.rates[msg_id] = 1.0 / hz
            session.next_due[msg_id] = now
            data |= {"action": "rate", "hz": hz}
        _logger.debug("sim_rate_set 已按地面站请求调整消息频率", extra={"data": data})

    # ---------------------------------------------------------------- 识别

    def _send_version(self, encoder: MAVLink, source: str) -> None:
        if self._faults.active("no_version"):
            _logger.debug("sim_version_silent no_version 故障：不发送版本信息")
            return
        with self._lock:
            mode = self._version_response
        if source == "new" and mode != "both":
            return
        if source == "legacy" and mode == "none":
            return
        self._identity.send(encoder)
        _logger.info("sim_version_sent 已发送版本信息", extra={"data": {
            "source": source, "family": self._identity.family,
            "firmware_version": self._identity.firmware_version,
            "git_hash": self._identity.git_hash, "uid": self._identity.uid,
        }})

    # ---------------------------------------------------------------- 参数

    def _parameter_snapshot(self) -> list[SimParam]:
        if self._faults.active("compass_uncalibrated"):
            return apply_uncalibrated(self._params)
        return list(self._params)

    def _param_drop_indexes(self, count: int) -> frozenset[int]:
        if not self._faults.active("param_drop"):
            return frozenset()
        configured = self._faults.options("param_drop").get("indexes")
        indexes = default_drop_indexes(count) if configured is None else tuple(configured)  # type: ignore[arg-type]
        return frozenset(index for index in indexes if 0 <= index < count)

    def _send_param_value(self, encoder: MAVLink, params: list[SimParam], index: int) -> None:
        param = params[index]
        encoder.param_value_send(
            param.name.encode("ascii"), float(param.value), param.param_type, len(params), index,
        )

    def _send_all_parameters(self, encoder: MAVLink) -> None:
        params = self._parameter_snapshot()
        skipped = self._param_drop_indexes(len(params))
        for index in range(len(params)):
            if index in skipped:
                continue
            self._send_param_value(encoder, params, index)
        _logger.debug("sim_params_sent 已发送参数列表", extra={"data": {
            "count": len(params), "skipped": sorted(skipped),
        }})

    def _send_parameter_read(self, encoder: MAVLink, message: mav.MAVLink_message) -> None:
        params = self._parameter_snapshot()
        raw_name = message.param_id
        if isinstance(raw_name, bytes):
            name = raw_name.split(b"\x00", 1)[0].decode("ascii", "replace").strip()
        else:
            # pymavlink 2.4 把 char 数组解码成 str，可能已去掉结尾的 0。
            name = str(raw_name).split("\x00", 1)[0].strip()
        index = int(message.param_index)
        if name:
            upper = name.upper()
            for position, param in enumerate(params):
                if param.name == name or param.name.upper() == upper:
                    self._send_param_value(encoder, params, position)
                    return
            _logger.debug("sim_param_unknown 未找到请求的参数", extra={"data": {"param_id": name}})
            return
        if index != _UNUSED_PARAM_INDEX and index >= 0 and index < len(params):
            self._send_param_value(encoder, params, index)

    # ---------------------------------------------------------------- 日志

    def _send_log_list(self, encoder: MAVLink, message: mav.MAVLink_message) -> None:
        if not self._logs:
            return
        start = max(0, int(message.start))
        end = min(len(self._logs) - 1, int(message.end))
        if end < start:
            return
        count = len(self._logs)
        last_number = self._logs[-1].number
        for index in range(start, end + 1):
            log = self._logs[index]
            encoder.log_entry_send(log.number, count, last_number, log.time_utc, log.size)

    def _send_log_data(self, encoder: MAVLink, message: mav.MAVLink_message) -> None:
        if self._is_armed():
            encoder.statustext_send(mav.MAV_SEVERITY_WARNING, b"Disarm for log download")
            _logger.info("sim_log_download_refused 已解锁，拒绝下载日志", extra={"data": {
                "log_id": int(message.id),
            }})
            return
        log = next((item for item in self._logs if item.number == int(message.id)), None)
        if log is None:
            _logger.debug("sim_log_unknown 未找到请求的日志", extra={"data": {"log_id": int(message.id)}})
            return
        offset = int(message.ofs)
        count = min(max(int(message.count), 0), 90)
        if count == 0 or offset < 0 or offset >= log.size:
            return
        chunk = self._log_bytes(log)[offset:offset + count]
        # LOG_DATA 的 data 是固定 90 字节数组，MAVLink 2 发送时会裁掉末尾的 0。
        encoder.log_data_send(log.number, offset, len(chunk), bytes(chunk) + b"\x00" * (90 - len(chunk)))

    def _log_bytes(self, log: SimLog) -> bytes:
        with self._lock:
            cached = self._log_cache.get(log.number)
        if cached is None:
            cached = log_content(self._seed, log)
            with self._lock:
                self._log_cache[log.number] = cached
        return cached

    # ------------------------------------------------------------ 遥测发送

    def _tx_sys_status(self, encoder: MAVLink) -> None:
        telemetry.send_sys_status(encoder, has_compass=not self._faults.active("no_compass"))

    def _tx_battery_status(self, encoder: MAVLink) -> None:
        telemetry.send_battery_status(encoder, cell_imbalance=self._faults.active("cell_imbalance"))

    def _tx_gps_raw_int(self, encoder: MAVLink) -> None:
        telemetry.send_gps_raw_int(encoder, time_usec=self._now_usec())

    def _tx_vibration(self, encoder: MAVLink) -> None:
        high = self._faults.active("high_vibration")
        clipping = 0
        if high:
            with self._lock:
                self._clipping += 1
                clipping = self._clipping
        telemetry.send_vibration(
            encoder, time_usec=self._now_usec(), high=high, clipping=clipping,
        )

    def _tx_raw_imu(self, encoder: MAVLink) -> None:
        telemetry.send_raw_imu(
            encoder, time_usec=self._now_usec(), has_compass=not self._faults.active("no_compass"),
        )

    def _tx_scaled_pressure(self, encoder: MAVLink) -> None:
        telemetry.send_scaled_pressure(encoder, time_boot_ms=self._now_boot_ms())

    def _tx_ekf_status_report(self, encoder: MAVLink) -> None:
        telemetry.send_ekf_status_report(encoder, bad=self._faults.active("ekf_bad"))

    def _tx_estimator_status(self, encoder: MAVLink) -> None:
        telemetry.send_estimator_status(
            encoder, time_usec=self._now_usec(), bad=self._faults.active("ekf_bad"),
        )

    def _tx_servo_output_raw(self, encoder: MAVLink) -> None:
        telemetry.send_servo_output_raw(encoder, time_usec=self._now_usec(), armed=self._is_armed())

    def _tx_rc_channels(self, encoder: MAVLink) -> None:
        telemetry.send_rc_channels(encoder, time_boot_ms=self._now_boot_ms())

    def _tx_radio_status(self, encoder: MAVLink) -> None:
        telemetry.send_radio_status(encoder)

    # -------------------------------------------------------------- 小工具

    def _is_armed(self) -> bool:
        with self._lock:
            return self._armed

    def _is_for_me(self, message: mav.MAVLink_message) -> bool:
        target_system = int(getattr(message, "target_system", 0))
        target_component = int(getattr(message, "target_component", 0))
        return target_system in (0, self._sysid) and target_component in (0, self._compid)

    def _now_usec(self) -> int:
        return int((monotonic() - self._clock_origin) * 1_000_000)

    def _now_boot_ms(self) -> int:
        return int((monotonic() - self._clock_origin) * 1_000) & 0xFFFF_FFFF

    def _describe(self) -> dict[str, object]:
        with self._lock:
            return {
                "family": self._family,
                "sysid": self._sysid,
                "compid": self._compid,
                "armed": self._armed,
                "faults": list(self._faults.names()),
                "tcp_ports": [
                    int(server.getsockname()[1]) for server, _ in self._tcp_servers
                    if server.fileno() != -1
                ],
            }


def _close_socket(sock: socket.socket, label: str) -> None:
    try:
        sock.close()
    except OSError:
        _logger.exception("sim_socket_close_failed 关闭模拟飞机套接字失败", extra={"data": {
            "channel": label,
        }})


def _close_transport(transport: Transport, label: str) -> None:
    try:
        transport.close()
    except Exception:
        _logger.exception("sim_transport_close_failed 关闭模拟飞机传输失败", extra={"data": {
            "channel": label,
        }})


def _make_garbage(seed: int) -> bytes:
    # 不以 MAVLink 帧头 0xFD/0xFE 开头，字节都在可打印 ASCII 范围，
    # 确保地面站解析器把它当成坏数据而不是有效帧。
    return b"\x00" + bytes(
        0x40 + ((seed * 13 + index * 29) % 0x3F) for index in range(23)
    )
