"""选中飞控的会话、识别、心跳监视和临时消息频率。"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, replace
from enum import StrEnum
from logging import getLogger
from math import isfinite
from threading import Condition, Event, Thread, current_thread
from time import monotonic

from pymavlink.dialects.v20 import ardupilotmega as mav

from ..model.vehicle import VehicleInfo
from ._identity import vehicle_info
from .cancel import CancelToken
from .codec import MavCodec
from .discovery import Endpoint, ProbeResult, _is_aircraft_heartbeat
from .iolink import IoLink
from .tlog import TlogWriter
from .transport import Transport

_logger = getLogger(__name__)
_POLL_S = 0.05
_HEARTBEAT_INTERVAL_S = 1.0
_HEARTBEAT_LOSS_S = 3.0
_VERSION_FALLBACK_S = 2.0
_CLOSE_TIMEOUT_S = 3.0
_TARGET_MESSAGES = frozenset({"HEARTBEAT", "AUTOPILOT_VERSION", "SYS_STATUS", "PARAM_VALUE", "LOG_ENTRY"})
_MAGNETIC_MESSAGES = frozenset({"RAW_IMU", "SCALED_IMU", "SCALED_IMU2", "SCALED_IMU3", "HIGHRES_IMU"})


class LinkState(StrEnum):
    """连接状态和解锁状态的回调事件。"""

    connected = "connected"
    lost = "lost"
    restored = "restored"
    armed = "armed"
    disarmed = "disarmed"
    closed = "closed"


class Connection:
    """管理发现后的一条飞控连接。用 open 移交已打开的传输。"""

    def __init__(
        self, endpoint: Endpoint, transport: Transport, sysid: int, compid: int,
        heartbeat: dict[str, object], tlog: TlogWriter | None, cancel: CancelToken | None,
    ) -> None:
        self._endpoint = endpoint
        self._sysid = sysid
        self._compid = compid
        self._heartbeat = heartbeat.copy()
        self._last_heartbeat = monotonic()
        self._armed = bool(int(heartbeat.get("base_mode", 0)) & mav.MAV_MODE_FLAG_SAFETY_ARMED)
        self._lost = False
        self._heartbeat_pending = False
        self._version: dict[str, str | int] | None = None
        self._identified_vehicle: VehicleInfo | None = None
        self._version_requested = False
        self._version_request_at: float | None = None
        self._fallback_requested = False
        self._adjusted: set[int] = set()
        self._counts: Counter[str] = Counter({"HEARTBEAT": 1})
        self._magnetic_seen = 0
        self._magnetic_nonzero = 0
        self._arm_generation = 0
        self._log_list_open = False
        self._sensor_masks: tuple[int, int, int] | None = None
        self._condition = Condition()
        self._closing = False
        self._close_done = Event()
        self._next_sub_id = 1
        self._callbacks: dict[int, Callable[[LinkState, dict[str, object]], None]] = {}
        self._states: deque[tuple[LinkState, dict[str, object], tuple[int, ...]]] = deque()
        self._cancel = cancel.child() if cancel is not None else CancelToken()
        self._link = IoLink(transport, MavCodec, tlog, self._cancel, name=f"vehicle-{sysid}-{compid}")
        self._link.subscribe(self._on_message)
        self._monitor = Thread(
            target=self._monitor_link, name=f"connection-monitor-{sysid}-{compid}", daemon=True,
        )

    @classmethod
    def open(
        cls, result: ProbeResult, tlog: TlogWriter | None = None, cancel: CancelToken | None = None,
    ) -> Connection:
        """移交成功探测的已打开传输并启动会话，cancel 为可选父令牌。

        可选 tlog 由调用方持有。探测结果缺少飞机心跳、源 ID 或传输时抛出
        ValueError，I/O 或监视线程启动失败时传播 RuntimeError。
        """
        if (
            not result.ok or result.transport is None or result.heartbeat is None
            or result.sysid is None or result.compid is None
            or not _is_aircraft_heartbeat(result.heartbeat)
        ):
            raise ValueError("需要含合法飞机心跳和已打开传输的成功探测结果")
        conn = cls(result.endpoint, result.transport, result.sysid, result.compid, result.heartbeat, tlog, cancel)
        try:
            conn._link.start()
            conn._monitor.start()
        except RuntimeError:
            _logger.exception("connection_start_failed 启动连接线程失败", extra={"data": result.endpoint.describe()})
            conn.close()
            raise
        _logger.info("connection_open 已移交发现的飞机连接", extra={"data": result.endpoint.describe() | {
            "sysid": result.sysid, "compid": result.compid, "heartbeat": result.heartbeat,
        }})
        return conn

    @property
    def autopilot_version_raw(self) -> dict[str, int | str] | None:
        """返回 AUTOPILOT_VERSION 全字段副本，数组为十六进制，未收到时为 None。"""
        with self._condition:
            return self._version.copy() if self._version is not None else None

    @property
    def vehicle_info(self) -> VehicleInfo | None:
        """返回最近一次 identify 的识别结果副本，未识别时返回 None。"""
        with self._condition:
            return replace(self._identified_vehicle) if self._identified_vehicle is not None else None

    def subscribe(self, callback: Callable[[mav.MAVLink_message], None], msg_type: str | None = None) -> int:
        """订阅所选飞机的消息，返回订阅编号。msg_type 为空表示订阅所有类型。

        callback 在 I/O 线程执行，须立即返回并把消息视为只读。参数、日志条目和
        飞控状态只接受选中组件的消息，数传链路也接收本链路调制解调器状态。
        """
        def deliver(message: mav.MAVLink_message) -> None:
            kind = message.get_type()
            if not self._from_vehicle(message, kind):
                return
            if kind in _TARGET_MESSAGES and not self._from_target(message):
                return
            if kind != "HEARTBEAT" or _is_aircraft_heartbeat(message.to_dict()):
                callback(message)

        return self._link.subscribe(deliver, msg_type)

    def unsubscribe(self, sub_id: int) -> None:
        """取消指定编号的消息订阅。已被 I/O 线程取出的回调可以执行完毕。"""
        self._link.unsubscribe(sub_id)

    def request_param_list(self, *, cancel: CancelToken | None = None) -> Future[bool]:
        """将参数列表请求交给 I/O 线程。仅在未解锁且未取消时发送，返回发送结果。"""
        return self._queue_read(lambda encoder: encoder.param_request_list_send(self._sysid, self._compid), cancel)

    def request_param(self, index: int, *, cancel: CancelToken | None = None) -> Future[bool]:
        """按飞控原始序号请求一个参数。序号超出协议范围时抛出 ValueError。"""
        if not 0 <= index <= 0x7FFF:
            raise ValueError("参数序号必须在 0 至 32767 之间")
        return self._queue_read(
            lambda encoder: encoder.param_request_read_send(self._sysid, self._compid, b"", index), cancel,
        )

    def request_log_list(
        self, start: int = 0, end: int = 0xFFFF, *, cancel: CancelToken | None = None,
    ) -> Future[bool]:
        """按起止日志编号请求日志列表。编号范围无效时抛出 ValueError。"""
        if not 0 <= start <= end <= 0xFFFF:
            raise ValueError("日志编号须在 0 至 65535 之间，且起点不超过终点")

        def begin(encoder: mav.MAVLink) -> None:
            self._log_list_open = True
            encoder.log_request_list_send(self._sysid, self._compid, start, end)

        return self._queue_read(begin, cancel)

    def end_log_list(self) -> Future[bool]:
        """结束已发送的日志列表请求。飞控仍未解锁时在 I/O 线程发送一次结束帧。"""
        def finish(encoder: mav.MAVLink) -> bool:
            if not self._log_list_open:
                return False
            self._log_list_open = False
            encoder.log_request_end_send(self._sysid, self._compid)
            return True

        return self._queue_read(finish, None)

    def _queue_read(
        self, operation: Callable[[mav.MAVLink], bool | None], cancel: CancelToken | None,
    ) -> Future[bool]:
        future: Future[bool] = Future()
        with self._condition:
            if not self._can_send_read(cancel):
                future.set_result(False)
                return future
            generation = self._arm_generation

            def send(encoder: mav.MAVLink) -> None:
                if not future.set_running_or_notify_cancel():
                    return
                with self._condition:
                    allowed = generation == self._arm_generation and self._can_send_read(cancel)
                if not allowed:
                    future.set_result(False)
                    return
                try:
                    result = operation(encoder)
                except Exception as error:
                    future.set_exception(error)
                    raise
                else:
                    future.set_result(result is not False)

            self._link.send(send)
        return future

    def _can_send_read(self, cancel: CancelToken | None) -> bool:
        return not (
            self._armed or self._closing or self._cancel.cancelled or (cancel is not None and cancel.cancelled)
        )

    def on_state(self, callback: Callable[[LinkState, dict[str, object]], None]) -> int:
        """注册状态回调并返回编号，由监视线程通知当前状态和后续变化。

        callback 接收状态及详情字典，须立即返回。连接关闭后注册不会收到通知。
        """
        with self._condition:
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            if not self._close_done.is_set():
                self._callbacks[sub_id] = callback
                state = LinkState.lost if self._lost else LinkState.connected
                self._queue_state(state, subscribers=(sub_id,))
            return sub_id

    def off_state(self, sub_id: int) -> None:
        """注销指定编号的回调。已由监视线程取出的回调可以执行完毕。"""
        with self._condition:
            self._callbacks.pop(sub_id, None)

    def identify(self, timeout: float = 5.0) -> VehicleInfo:
        """在 timeout 秒内尝试读取固件版本，并返回已知的飞机信息。

        每条连接最多尝试一次新命令和一次旧命令，解锁时同样允许。
        超时或会话取消时返回已有字段。已经收到的版本可供再次查询。
        """
        deadline = monotonic() + max(0.0, timeout)
        with self._condition:
            while self._version is None and not self._closing and not self._cancel.cancelled:
                now = monotonic()
                if now >= deadline:
                    break
                if not self._version_requested:
                    self._version_requested = True
                    self._link.send(self._request_version)
                elif (
                    not self._fallback_requested and self._version_request_at is not None
                    and now - self._version_request_at >= _VERSION_FALLBACK_S
                ):
                    self._fallback_requested = True
                    self._link.send(self._request_version_fallback)
                self._condition.wait(min(_POLL_S, deadline - now))
            heartbeat, version = self._heartbeat, self._version

        info = vehicle_info(self._endpoint, self._sysid, self._compid, heartbeat, version)
        with self._condition:
            self._identified_vehicle = replace(info)
        data = {"heartbeat": heartbeat, "autopilot_version": version, "vehicle": asdict(info)}
        if version is None:
            _logger.info("vehicle_version_unavailable 未收到固件版本，保留心跳识别信息", extra={"data": data})
        else:
            _logger.info("vehicle_identified 已识别飞机", extra={"data": data})
        return info

    def set_message_rate(self, msg_id: int, hz: float) -> None:
        """排队设置 MAVLink 消息 msg_id 的频率 hz。解锁或关闭时跳过。

        hz 的单位为 Hz，须为正的有限值，否则抛出 ValueError。
        """
        if not isfinite(hz) or hz <= 0:
            raise ValueError("消息频率必须是正的有限值")
        with self._condition:
            if self._closing or self._cancel.cancelled:
                return
            if not self._armed:
                self._link.send(lambda encoder: self._set_rate_on_io(encoder, msg_id, hz))
                return
        _logger.info("message_rate_skipped 已解锁，跳过消息频率调整", extra={"data": {"msg_id": msg_id, "hz": hz}})

    def restore_message_rates(self) -> None:
        """排队将本会话调整过的消息恢复为飞控默认频率。已解锁时跳过。"""
        with self._condition:
            if not self._closing and not self._cancel.cancelled:
                self._link.send(self._restore_rates_on_io)

    def close(self, timeout: float = 3.0) -> None:
        """在 timeout 秒内恢复频率并关闭链路，最多等待 3 秒。可重复调用。

        解锁时跳过恢复。超时后由后台继续关闭，监视线程中的调用立即返回。
        """
        deadline = monotonic() + min(_CLOSE_TIMEOUT_S, max(0.0, timeout))
        with self._condition:
            self._start_close(deadline)
        if current_thread() is not self._monitor:
            self._close_done.wait(max(0.0, deadline - monotonic()))

    def _from_target(self, message: mav.MAVLink_message) -> bool:
        return (message.get_srcSystem(), message.get_srcComponent()) == (self._sysid, self._compid)

    def _from_vehicle(self, message: mav.MAVLink_message, kind: str) -> bool:
        return kind != "BAD_DATA" and (
            message.get_srcSystem() == self._sysid or (self._endpoint.low_bandwidth and kind == "RADIO_STATUS")
        )

    def _on_message(self, message: mav.MAVLink_message) -> None:
        kind = message.get_type()
        if not self._from_vehicle(message, kind):
            return

        version_data = None
        with self._condition:
            self._counts[kind] += 1
            if kind in _MAGNETIC_MESSAGES:
                axes = (message.xmag, message.ymag, message.zmag)
                if all(isfinite(axis) for axis in axes):
                    self._magnetic_seen += 1
                    self._magnetic_nonzero += bool(any(axes))
            if not self._from_target(message):
                return
            if kind == "HEARTBEAT" and _is_aircraft_heartbeat(fields := message.to_dict()):
                self._heartbeat = fields
                self._last_heartbeat = monotonic()
                armed = bool(message.base_mode & mav.MAV_MODE_FLAG_SAFETY_ARMED)
                arm_changed = armed != self._armed
                self._armed = armed
                if arm_changed and armed:
                    self._arm_generation += 1
                if not self._closing and self._lost:
                    self._lost = False
                    self._queue_state(LinkState.restored)
                if not self._closing and arm_changed:
                    self._queue_state(LinkState.armed if armed else LinkState.disarmed)
            elif kind == "AUTOPILOT_VERSION":
                version = {
                    key: bytes(value).hex() if isinstance(value, (list, tuple, bytes, bytearray)) else value
                    for key, value in message.to_dict().items()
                }
                if version != self._version:
                    version_data = {"sysid": self._sysid, "compid": self._compid, "autopilot_version": version}
                self._version = version
                self._condition.notify_all()
            elif kind == "SYS_STATUS":
                self._sensor_masks = (
                    message.onboard_control_sensors_present,
                    message.onboard_control_sensors_enabled,
                    message.onboard_control_sensors_health,
                )
        if version_data is not None:
            _logger.info("autopilot_version_received 已收到飞控原始版本信息", extra={"data": version_data})

    def _queue_state(self, state: LinkState, *, subscribers: tuple[int, ...] | None = None) -> None:
        detail = {"sysid": self._sysid, "compid": self._compid, "armed": self._armed}
        targets = tuple(self._callbacks) if subscribers is None else subscribers
        self._states.append((state, detail, targets))
        self._condition.notify_all()

    def _monitor_link(self) -> None:
        next_heartbeat = monotonic()
        while True:
            with self._condition:
                now = monotonic()
                if not self._closing:
                    link_alive = self._link.alive
                    if not self._lost and not self._cancel.cancelled and (
                        not link_alive or now - self._last_heartbeat >= _HEARTBEAT_LOSS_S
                    ):
                        self._lost = True
                        self._queue_state(LinkState.lost)
                    if self._cancel.cancelled or not link_alive:
                        self._start_close(now + _CLOSE_TIMEOUT_S)
                    elif now >= next_heartbeat and not self._heartbeat_pending:
                        self._heartbeat_pending = True
                        self._link.send(self._send_heartbeat)
                        next_heartbeat = now + _HEARTBEAT_INTERVAL_S
                if self._states:
                    state, detail, targets = self._states.popleft()
                elif self._close_done.is_set():
                    self._callbacks.clear()
                    return
                else:
                    self._condition.wait(_POLL_S)
                    continue
            self._dispatch_state(state, detail, targets)

    def _dispatch_state(self, state: LinkState, detail: dict[str, object], targets: tuple[int, ...]) -> None:
        if state is LinkState.lost:
            _logger.warning("heartbeat_lost 飞机心跳中断", extra={"data": detail})
        elif state is LinkState.restored:
            _logger.info("heartbeat_restored 飞机心跳恢复", extra={"data": detail})
        for sub_id in targets:
            with self._condition:
                callback = self._callbacks.get(sub_id)
            if callback is not None:
                try:
                    callback(state, detail.copy())
                except Exception:
                    _logger.exception("connection_callback_error 状态回调失败", extra={"data": detail | {"state": state}})

    def _send_heartbeat(self, encoder: mav.MAVLink) -> None:
        with self._condition:
            self._heartbeat_pending = False
            if self._closing or self._cancel.cancelled:
                return
        encoder.heartbeat_send(mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_INVALID, 0, 0, mav.MAV_STATE_ACTIVE)

    def _request_version(self, encoder: mav.MAVLink) -> None:
        with self._condition:
            if self._closing or self._cancel.cancelled or self._version is not None:
                return
            self._version_request_at = monotonic()
        self._command(encoder, mav.MAV_CMD_REQUEST_MESSAGE, mav.MAVLINK_MSG_ID_AUTOPILOT_VERSION)

    def _request_version_fallback(self, encoder: mav.MAVLink) -> None:
        with self._condition:
            if self._closing or self._cancel.cancelled or self._version is not None:
                return
        _logger.info("vehicle_version_fallback 版本请求未获应答，尝试旧命令", extra={"data": {
            "sysid": self._sysid, "compid": self._compid,
        }})
        self._command(encoder, mav.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES, 1)

    def _command(self, encoder: mav.MAVLink, command: int, param1: float, param2: float = 0.0) -> None:
        encoder.command_long_send(self._sysid, self._compid, command, 0, param1, param2, 0, 0, 0, 0, 0)

    def _set_rate_on_io(self, encoder: mav.MAVLink, msg_id: int, hz: float) -> None:
        data = {"msg_id": msg_id, "hz": hz}
        with self._condition:
            if self._closing or self._cancel.cancelled:
                return
            armed = self._armed
            if not armed:
                self._adjusted.add(msg_id)
        if armed:
            _logger.info("message_rate_skipped 已解锁，跳过排队的消息频率调整", extra={"data": data})
            return
        # SET_MESSAGE_INTERVAL 的参数以微秒为单位，由 Hz 换算得到。
        self._command(encoder, mav.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, 1_000_000 / hz)
        _logger.info("message_rate_requested 已请求调整消息频率", extra={"data": data})

    def _restore_rates_on_io(self, encoder: mav.MAVLink, deadline: float | None = None) -> None:
        with self._condition:
            remaining = sorted(self._adjusted)
            armed = self._armed
        if armed:
            if remaining:
                _logger.info("message_rates_restore_skipped 飞机已解锁，跳过频率恢复", extra={"data": {
                    "reason": "飞机已解锁", "msg_ids": remaining,
                }})
            return
        for msg_id in remaining:
            if self._cancel.cancelled or (deadline is not None and monotonic() >= deadline):
                return
            try:
                self._command(encoder, mav.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, 0)
            except Exception:
                _logger.exception("message_rate_restore_failed 发送频率恢复失败", extra={"data": {"msg_id": msg_id}})
            else:
                with self._condition:
                    self._adjusted.discard(msg_id)
                _logger.info("message_rate_restore_requested 已请求恢复默认频率", extra={"data": {"msg_id": msg_id}})

    def _start_close(self, deadline: float) -> None:
        if self._closing:
            return
        self._closing = True
        self._condition.notify_all()
        Thread(target=self._close_link, args=(deadline,), name="connection-cleanup", daemon=True).start()

    def _close_link(self, deadline: float) -> None:
        restored = Event()
        reserve = min(2 * _POLL_S, max(0.0, deadline - monotonic()) / 2)
        restore_deadline = deadline - reserve

        def restore(encoder: mav.MAVLink) -> None:
            try:
                self._restore_rates_on_io(encoder, restore_deadline)
            finally:
                restored.set()

        try:
            with self._condition:
                needs_restore = bool(self._adjusted)
            if needs_restore and self._link.alive and not self._cancel.cancelled and monotonic() < restore_deadline:
                self._link.send(restore)
                while not self._cancel.cancelled and self._link.alive:
                    left = restore_deadline - monotonic()
                    if left <= 0 or restored.wait(min(_POLL_S, left)):
                        break
            with self._condition:
                remaining, armed = sorted(self._adjusted), self._armed
            if remaining and not (armed and restored.is_set()):
                reason = "飞机已解锁" if armed else "链路已取消或频率恢复未完成"
                _logger.info("message_rates_not_restored 关闭时跳过或未完成频率恢复（%s）", reason, extra={"data": {
                    "reason": reason, "msg_ids": remaining,
                }})
        finally:
            try:
                self._link.close(max(0.0, deadline - monotonic()))
            finally:
                self._cancel.cancel("会话已关闭")
                with self._condition:
                    self._queue_state(LinkState.closed)
                    self._close_done.set()

    def stats(self) -> dict[str, object]:
        """返回这条链路的收发统计快照，可直接序列化为 JSON。"""
        return self._link.stats()

    def telemetry_snapshot(self) -> tuple[Counter[str], tuple[int, int, int] | None, bool]:
        """返回遥测消息计数副本、可选的传感器三组位掩码和解锁状态。"""
        with self._condition:
            return self._counts.copy(), self._sensor_masks, self._armed

    def magnetic_samples(self) -> tuple[int, int]:
        """返回收到的有限值磁场样本数以及三轴非全零的样本数。"""
        with self._condition:
            return self._magnetic_seen, self._magnetic_nonzero

    def wait_for_telemetry(self, duration: float, cancel: CancelToken | None) -> bool:
        """等待 duration 秒的遥测观测期结束。会话关闭或任一令牌取消时返回 False。"""
        deadline = monotonic() + max(0.0, duration)
        with self._condition:
            while not self._closing and not self._cancel.cancelled and (cancel is None or not cancel.cancelled):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return True
                self._condition.wait(min(_POLL_S, remaining))
        return False
