"""只听探测飞控和移交选中的连接。"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from logging import getLogger
from os.path import normcase
from queue import Queue
from threading import Condition, Thread
from time import monotonic
from typing import Literal

from pymavlink.dialects.v20.ardupilotmega import MAV_AUTOPILOT_INVALID, MAV_TYPE_GCS

from .cancel import CancelToken
from .codec import MavCodec
from .known_ids import classify_vid
from .transport import PortInfo, SerialTransport, TcpTransport, Transport, UdpTransport

_logger = getLogger(__name__)
_SERIAL_LINKS = {"usb", "radio"}
_PRIORITY = {"usb": 0, "tcp": 1, "udp": 2, "radio": 3}
_POLL_S = 0.05
_NETWORK_ENDPOINTS = (
    ("udp", "0.0.0.0:14550"),
    ("tcp", "192.168.4.1:5760"),
    ("tcp", "192.168.1.1:5760"),
    ("tcp", "10.0.0.1:5760"),
)


@dataclass(frozen=True, slots=True)
class Endpoint:
    """一个串口或网络探测端点，串口波特率单位为波特。"""

    link: Literal["usb", "radio", "tcp", "udp"]
    address: str
    baud: int | None = None
    dtr_mode: str | None = None
    port: PortInfo | None = None

    @property
    def low_bandwidth(self) -> bool:
        """数传电台端点返回 True。"""
        return self.link == "radio"

    def describe(self) -> dict[str, object]:
        """返回端点、波特率、DTR 和串口的 USB 描述信息。"""
        return {
            "link": self.link,
            "address": self.address,
            "baud": self.baud,
            "dtr_mode": self.dtr_mode,
            "vid": self.port.vid if self.port else None,
            "pid": self.port.pid if self.port else None,
            "manufacturer": self.port.manufacturer if self.port else None,
            "description": self.port.description if self.port else None,
        }


@dataclass(slots=True)
class ProbeResult:
    """一次探测的结果。elapsed 用秒，坏数据长度用字节。"""

    endpoint: Endpoint
    ok: bool
    elapsed: float
    heartbeat: dict[str, object] | None = None
    sysid: int | None = None
    compid: int | None = None
    error: str | None = None
    bad_bytes: int = 0
    bad_sample_hex: str = ""
    transport: Transport | None = None


@dataclass(slots=True)
class DiscoveryResult:
    """择优结果、成功候选和完成的探测。只有 chosen 持有可继续使用的传输。"""

    chosen: ProbeResult | None
    candidates: list[ProbeResult]
    attempts: list[ProbeResult]
    reason: str


def plan_endpoints(
    ports: Iterable[PortInfo],
    scan_unknown_ports: bool = False,
    bauds: Sequence[int] = (115200, 57600, 921600),
    net: Iterable[tuple[Literal["tcp", "udp"], str]] | None = None,
) -> list[Endpoint]:
    """用串口枚举结果和网络端点生成探测清单，当前阶段只规划端点。

    bauds 单位为波特。net 元素为（链路类型，地址），None 使用默认网络端点。
    """
    serial_ports = list(ports)
    serial_endpoints: list[Endpoint] = []
    for port in serial_ports:
        kind = classify_vid(port.vid)
        if kind == "fc":
            serial_endpoints.extend(Endpoint("usb", port.device, baud, "assert", port) for baud in bauds[:1])
        elif scan_unknown_ports:
            link = "radio" if kind == "bridge" else "usb"
            serial_endpoints.extend(Endpoint(link, port.device, baud, "untouched", port) for baud in bauds[:2])

    _logger.info("serial_ports_enumerated 串口枚举完成", extra={"data": {
        "ports": [
            {"device": port.device, "vid": port.vid, "pid": port.pid, "manufacturer": port.manufacturer,
             "description": port.description, "serial_number": port.serial_number, "hwid": port.hwid}
            for port in serial_ports
        ],
        "scan_unknown_ports": scan_unknown_ports,
    }})
    network = _NETWORK_ENDPOINTS if net is None else net
    return serial_endpoints + [Endpoint(link, address) for link, address in network]


def _is_aircraft_heartbeat(fields: Mapping[str, object]) -> bool:
    return (
        isinstance(fields.get("type"), int)
        and isinstance(fields.get("autopilot"), int)
        and fields["type"] != MAV_TYPE_GCS
        and fields["autopilot"] != MAV_AUTOPILOT_INVALID
    )


def _attempt_data(result: ProbeResult) -> dict[str, object]:
    return result.endpoint.describe() | {
        "ok": result.ok,
        "elapsed_s": result.elapsed,
        "sysid": result.sysid,
        "compid": result.compid,
        "error": result.error,
        "bad_bytes": result.bad_bytes,
        "bad_sample_hex": result.bad_sample_hex,
    }


def _close_transport(transport: Transport, endpoint: Endpoint) -> None:
    try:
        transport.close()
    except Exception:
        _logger.exception("probe_close_error 关闭探测传输失败", extra={"data": endpoint.describe()})


def _endpoint_transport(endpoint: Endpoint, timeout: float) -> Transport:
    if endpoint.link in _SERIAL_LINKS:
        if endpoint.baud is None or endpoint.dtr_mode is None:
            raise ValueError("串口探测缺少波特率或 DTR 模式")
        return SerialTransport(endpoint.address, endpoint.baud, endpoint.dtr_mode)
    host, port_text = endpoint.address.rsplit(":", 1)
    port = int(port_text)
    host = host.removeprefix("[").removesuffix("]")
    if endpoint.link == "tcp":
        return TcpTransport(host, port, connect_timeout=timeout)
    return _DiscoveryUdpTransport(host, port)


class _DiscoveryUdpTransport(UdpTransport):
    """只接受选中 UDP 飞机所在端点的数据报。"""

    def __init__(self, host: str, port: int) -> None:
        super().__init__(host, port)
        self._pinned = False

    def pin_peer(self) -> None:
        self._pinned = True

    def read(self, timeout: float) -> bytes:
        peer = self.peer
        data = super().read(timeout)
        if self._pinned and self.peer != peer:
            self._peer = peer
            return b""
        return data


def make_probe() -> Callable[[Endpoint, CancelToken, float], ProbeResult]:
    """返回在专属探测 I/O 线程中运行的只听探测函数。timeout 以秒为单位。"""
    return _probe_endpoint


def _probe_endpoint(endpoint: Endpoint, cancel: CancelToken, timeout: float) -> ProbeResult:
    started = monotonic()
    deadline = started + timeout
    result = ProbeResult(endpoint, False, 0.0)
    transport: Transport | None = None
    opened = heard_mavlink = opened_late = False
    bad_sample = bytearray()
    try:
        if not cancel.cancelled and timeout > 0:
            transport = _endpoint_transport(endpoint, timeout)
            transport.open()
            opened = True
            opened_late = cancel.cancelled or monotonic() >= deadline
            codec = MavCodec(lambda data: None)
            while not cancel.cancelled:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                data = transport.read(min(_POLL_S, remaining))
                if not data or cancel.cancelled:
                    continue
                for message in codec.parse(data):
                    if message.get_type() == "BAD_DATA":
                        broken = message.get_msgbuf()
                        result.bad_bytes += len(broken)
                        bad_sample.extend(broken[:64 - len(bad_sample)])
                        continue
                    heard_mavlink = True
                    if message.get_type() == "HEARTBEAT" and _is_aircraft_heartbeat(fields := message.to_dict()):
                        if not cancel.cancelled and monotonic() <= deadline:
                            result.ok = True
                            result.heartbeat = fields
                            result.sysid = message.get_srcSystem()
                            result.compid = message.get_srcComponent()
                            result.transport = transport
                            if isinstance(transport, _DiscoveryUdpTransport):
                                transport.pin_peer()
                            return result
        result.error = f"探测已取消：{cancel.reason}" if cancel.cancelled else "超时未收到合法飞机心跳"
        if opened and not heard_mavlink and endpoint.dtr_mode == "untouched" and not cancel.cancelled:
            result.error += "，可尝试以正常方式重试"
    except Exception as error:
        result.error = f"打开或读取传输失败：{error}"
        _logger.exception("probe_io_error 探测传输失败", extra={"data": endpoint.describe()})
    finally:
        result.elapsed = monotonic() - started
        result.bad_sample_hex = bad_sample.hex()
        if not result.ok and transport is not None:
            _close_transport(transport, endpoint)
            if opened_late:
                _logger.info("probe_late_closed 已关闭迟到的连接", extra={"data": _attempt_data(result)})
            elif opened and cancel.cancelled:
                _logger.info("probe_cancelled_closed 已关闭取消的探测传输", extra={"data": _attempt_data(result)})
    return result


def _close_candidates(results: Iterable[ProbeResult], keep: Transport | None, timeout: float) -> None:
    deadline = monotonic() + timeout
    seen = {id(keep)}
    closing: list[Thread] = []
    for result in results:
        transport = result.transport
        if transport is None or id(transport) in seen:
            continue
        seen.add(id(transport))
        worker = Thread(
            target=_close_transport, args=(transport, result.endpoint),
            name="io-probe-cleanup", daemon=True,
        )
        worker.start()
        closing.append(worker)
    for worker in closing:
        worker.join(max(0.0, deadline - monotonic()))


def discover(
    endpoints: Iterable[Endpoint],
    probe: Callable[[Endpoint, CancelToken, float], ProbeResult],
    cancel: CancelToken | None = None,
    total_timeout: float = 20.0,
    select_window: float = 2.0,
    probe_timeout: float = 3.0,
    max_workers: int = 8,
    on_attempt: Callable[[ProbeResult], None] | None = None,
) -> DiscoveryResult:
    """并行探测不同端点，同一串口的波特率依次探测。

    时限和择优窗口均用秒。取消或到期时传递取消令牌，迟到的连接在原探测
    线程上关闭。on_attempt 在专用线程按完成顺序接收结果。
    max_workers 小于 1 时抛出 ValueError。
    """
    if max_workers < 1:
        raise ValueError("探测线程数必须大于零")
    deadline = monotonic() + max(0.0, total_timeout)
    token = cancel.child() if cancel is not None else CancelToken()
    groups: dict[tuple[str, object], list[Endpoint]] = {}
    for index, endpoint in enumerate(endpoints):
        key = ("serial", normcase(endpoint.address)) if endpoint.link in _SERIAL_LINKS else ("network", index)
        groups.setdefault(key, []).append(endpoint)

    condition = Condition()
    ready: list[tuple[float, ProbeResult]] = []
    remaining_groups = len(groups)
    accepting = True
    notifications: Queue[ProbeResult | None] = Queue()

    def notify_attempts(callback: Callable[[ProbeResult], None]) -> None:
        while (result := notifications.get()) is not None:
            try:
                callback(result)
            except Exception:
                _logger.exception("probe_callback_error 探测回调失败", extra={"data": _attempt_data(result)})

    def run_group(group: list[Endpoint]) -> None:
        nonlocal remaining_groups
        try:
            for endpoint in group:
                started = monotonic()
                budget = min(probe_timeout, deadline - started)
                if token.cancelled or budget <= 0:
                    break
                try:
                    result = probe(endpoint, token, budget)
                except Exception as error:
                    _logger.exception("probe_failed 探测函数失败", extra={"data": endpoint.describe()})
                    result = ProbeResult(endpoint, False, monotonic() - started, error=f"探测失败：{error}")
                completed = monotonic()
                if result.ok and not _is_aircraft_heartbeat(result.heartbeat or {}):
                    result = replace(result, ok=False, error="忽略非飞机心跳")
                if not result.ok and result.transport is not None:
                    _close_transport(result.transport, endpoint)
                    result = replace(result, transport=None)
                with condition:
                    reported = accepting and not token.cancelled and completed <= deadline
                    if reported:
                        ready.append((completed, result))
                        condition.notify()
                if not reported:
                    if result.transport is not None:
                        _close_transport(result.transport, endpoint)
                        _logger.info("probe_late_closed 已关闭迟到的连接", extra={"data": _attempt_data(result)})
                _logger.info("probe_attempt 探测完成", extra={"data": _attempt_data(result)})
                if not reported or result.ok:
                    break
        finally:
            with condition:
                remaining_groups -= 1
                condition.notify()

    attempts: list[ProbeResult] = []
    candidates: list[ProbeResult] = []
    unused: list[ProbeResult] = []
    chosen: ProbeResult | None = None
    cutoff = deadline
    workers = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="io-probe")
    notifier = None
    try:
        if on_attempt is not None:
            notifier = Thread(target=notify_attempts, args=(on_attempt,), name="discovery-notify", daemon=True)
            notifier.start()
        for group in groups.values():
            workers.submit(run_group, group)

        while not token.cancelled:
            with condition:
                if not ready:
                    remaining = cutoff - monotonic()
                    if remaining <= 0 or not remaining_groups:
                        break
                    condition.wait(min(_POLL_S, remaining))
                    continue
                completed_attempts = sorted(ready, key=lambda item: item[0])
                ready.clear()

            for completed, result in completed_attempts:
                if completed > cutoff:
                    unused.append(result)
                    continue
                attempts.append(result)
                if result.ok:
                    if not candidates:
                        cutoff = min(deadline, completed + max(0.0, select_window))
                    candidates.append(result)
                if on_attempt is not None:
                    notifications.put(result)

        if candidates and not token.cancelled:
            chosen = min(candidates, key=lambda candidate: (_PRIORITY[candidate.endpoint.link], candidate.elapsed))
    finally:
        with condition:
            accepting = False
            unused.extend(result for _, result in ready)
        token.cancel("发现过程结束")
        workers.shutdown(wait=False, cancel_futures=True)
        _close_candidates([*candidates, *unused], chosen.transport if chosen is not None else None, 0.2)
        if notifier is not None:
            notifications.put(None)
            notifier.join(_POLL_S)

    if chosen is not None and cancel is not None and cancel.cancelled:
        _close_candidates([chosen], None, 0.2)
        chosen = None

    if chosen is None:
        reason = "发现已取消" if cancel is not None and cancel.cancelled else "未找到可连接的飞机"
    else:
        reason = f"按链路优先级和响应耗时选择 {chosen.endpoint.link} {chosen.endpoint.address}"
        aircraft = {(item.sysid, item.heartbeat.get("autopilot"), item.heartbeat.get("type"))
                    for item in candidates if item.heartbeat is not None}
        if len(aircraft) > 1:
            reason += "。发现多架飞机，只连接优先级最高的一架。"
    _logger.info("discovery_result %s", reason, extra={"data": {
        "chosen": _attempt_data(chosen) if chosen else None,
        "candidates": [_attempt_data(candidate) for candidate in candidates],
        "reason": reason,
    }})
    return DiscoveryResult(chosen, candidates, attempts, reason)
