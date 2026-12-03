"""读取飞控参数列表并按序号补拉。"""

from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from logging import getLogger
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..link._param_encoding import decode_param_value
from ..link.cancel import CancelToken
from ..link.connection import Connection
from ..model.params import Param, apply_param_map
from ..model.vehicle import VehicleInfo
from ._replies import Replies

_logger = getLogger(__name__)
_LIST_IDLE_S = 0.45
_REPAIR_RESPONSE_S = 0.45
_MAX_PENDING = 10
_MAX_RETRIES = 3
_POLL_S = 0.05


@dataclass(frozen=True, slots=True)
class ParamFetchResult:
    """按原始名索引的参数、飞控报告总数、缺失编号、补拉次数和用时（秒）。"""

    params: dict[str, Param]
    total: int
    missing: list[int]
    retries: int
    elapsed_s: float
    skipped_reason: str | None


class _Table:
    def __init__(self, bytewise: bool, progress: Callable[[int, int], None] | None) -> None:
        self.bytewise = bytewise
        self.progress = progress
        self.total = 0
        self.values: dict[int, Param] = {}

    def accept(self, packet: mav.MAVLink_param_value_message) -> None:
        index = packet.param_index
        if not 0 <= index < packet.param_count or (self.total and packet.param_count != self.total):
            return
        first = self.total == 0
        self.total = packet.param_count
        previous_count = len(self.values)
        name = packet.param_id
        if isinstance(name, bytes):
            name = name.decode("ascii", errors="replace")
        name = name.split("\0", 1)[0].strip()
        try:
            if not name or any(char in name for char in ",\n\r"):
                raise ValueError("参数原始名无效")
            value = decode_param_value(packet, bytewise=self.bytewise)
        except (ValueError, OverflowError) as error:
            _logger.warning("param_value_invalid 参数值无法使用", exc_info=error, extra={"data": {
                "index": index, "param": name,
            }})
        else:
            self.values[index] = Param(name, value)
        if self.progress is not None and (first or len(self.values) != previous_count):
            try:
                self.progress(len(self.values), self.total)
            except Exception:
                _logger.exception("param_progress_failed 参数进度回调失败")


def _missing(table: _Table) -> list[int]:
    return [index for index in range(table.total) if index not in table.values]


def _read_full(table: _Table, replies: Replies, deadline: float) -> None:
    silence = deadline
    while not table.total or len(table.values) < table.total:
        packet = replies.receive(silence)
        if packet is None:
            return
        before = len(table.values)
        table.accept(packet)
        if len(table.values) > before or (table.total and silence == deadline):
            silence = min(deadline, monotonic() + _LIST_IDLE_S)


def _repair(conn: Connection, table: _Table, replies: Replies, deadline: float) -> int:
    waiting = deque(index for index in _missing(table) if index <= 0x7FFF)
    attempts: Counter[int] = Counter()
    in_flight: dict[int, tuple[Future[bool], float | None]] = {}
    sent: list[Future[bool]] = []
    while (waiting or in_flight) and monotonic() < deadline and not replies.stopped():
        now = monotonic()
        for index, (future, expires) in tuple(in_flight.items()):
            if index in table.values:
                del in_flight[index]
            elif expires is None and future.done():
                in_flight[index] = (future, now + _REPAIR_RESPONSE_S)
            elif expires is not None and now >= expires:
                del in_flight[index]
                if attempts[index] < _MAX_RETRIES:
                    waiting.append(index)

        while waiting and len(in_flight) < _MAX_PENDING and not replies.stopped():
            index = waiting.popleft()
            if index not in table.values:
                future = conn.request_param(index, cancel=replies.cancel)
                in_flight[index] = (future, None)
                sent.append(future)
                attempts[index] += 1

        if not in_flight and not waiting:
            break
        packet = replies.receive(now + _POLL_S)
        if packet is not None:
            table.accept(packet)

    return sum(
        request.done() and not request.cancelled()
        and (request.exception() is not None or request.result())
        for request in sent
    )


def fetch_params(
    conn: Connection, *, cancel: CancelToken | None = None, timeout: float = 60.0,
    progress: Callable[[int, int], None] | None = None,
) -> ParamFetchResult:
    """在 timeout 秒内读取参数和补拉缺项，progress 接收已收条目数和飞控总数。

    取消、超时或解锁后的部分结果仍保留。参数映射读取失败时传播文件异常。
    """
    started = monotonic()
    deadline = started + max(0.0, timeout)
    info = conn.vehicle_info
    if info is None:
        try:
            info = conn.identify(timeout=0)
        except Exception:
            _logger.exception("param_identity_unavailable 读取参数时无法取得飞机识别信息")
            info = VehicleInfo()
    version = conn.autopilot_version_raw
    bits = version.get("capabilities") if version is not None else info.capabilities_bits
    bytewise = bool(int(bits or 0) & mav.MAV_PROTOCOL_CAPABILITY_PARAM_ENCODE_BYTEWISE)
    table = _Table(bytewise, progress)
    retries = 0
    with Replies(conn, "PARAM_VALUE", deadline, cancel) as replies:
        if not replies.stopped() and monotonic() < deadline:
            conn.request_param_list(cancel=replies.cancel)
            _read_full(table, replies, deadline)
            if not replies.stopped() and len(table.values) < table.total:
                retries = _repair(conn, table, replies, deadline)
            while (packet := replies.receive(monotonic())) is not None:
                table.accept(packet)
        skipped = replies.stop_reason()

    params = {param.raw_name: param for _, param in sorted(table.values.items())}
    if params:
        apply_param_map(params, info.family)
    result = ParamFetchResult(params, table.total, _missing(table), retries, monotonic() - started, skipped)
    _logger.info("params_collected 参数读取结束", extra={"data": {
        "method": "PARAM_REQUEST_LIST",
        "bytewise": bytewise,
        "total": result.total,
        "received": len(table.values),
        "elapsed_s": result.elapsed_s,
        "retries": result.retries,
        "missing": result.missing,
        "skipped_reason": result.skipped_reason,
    }})
    return result
