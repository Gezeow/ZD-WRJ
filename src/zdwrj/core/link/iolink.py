"""每条连接的单一 I/O 线程。"""

from collections import deque
from collections.abc import Callable
from logging import getLogger
from threading import Condition, Event, Lock, Thread, current_thread
from time import monotonic

from pymavlink.dialects.v20.ardupilotmega import MAVLink, MAVLink_message

from ._stats import _LinkStats
from .cancel import CancelToken, Cancelled
from .codec import Codec, _frame_type
from .tlog import TlogWriter
from .transport import Transport

_logger = getLogger(__name__)
_POLL_S = 0.05
_SEND_BATCH = 64


class IoLink:
    """在独立 I/O 线程上使用 transport 和 codec_factory 管理一条连接。

    codec_factory 接收发送原始帧的回调。tlog 是可选的记录器，由其调用方
    持有。cancel 是本链路的父令牌，name 用于线程和日志标识。
    """

    def __init__(
        self,
        transport: Transport,
        codec_factory: Callable[[Callable[[bytes], None]], Codec],
        tlog: TlogWriter | None = None,
        cancel: CancelToken | None = None,
        name: str = "link",
    ) -> None:
        self._transport = transport
        self._codec_factory = codec_factory
        self._tlog = tlog
        self._cancel = cancel.child() if cancel is not None else CancelToken()
        self._name = name
        self._lock = Lock()
        self._record_lock = Lock()
        self._open_done = Event()
        self._cleanup_done = Event()
        self._cleanup_started = False
        self._thread: Thread | None = None
        self._fatal_error: Exception | None = None
        self._next_sub_id = 1
        self._subscribers: dict[int, tuple[str | None, Callable[[MAVLink_message], None]]] = {}
        self._outgoing: deque[Callable[[MAVLink], None]] = deque()
        self._stats = _LinkStats()
        self._unreported_zero_writes = 0

    @property
    def alive(self) -> bool:
        """返回 I/O 线程是否仍在运行。"""
        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def fatal_error(self) -> Exception | None:
        """返回导致 I/O 线程退出的异常，正常运行或关闭时为 None。"""
        with self._lock:
            return self._fatal_error

    def start(self) -> None:
        """启动本链路的守护 I/O 线程。线程创建失败时传播 RuntimeError。"""
        with self._lock:
            if self._thread is not None or self._cleanup_started:
                return
            self._stats.start()
            self._thread = Thread(target=self._run, name=f"io-{self._name}", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:
                _logger.exception("启动 I/O 线程 %s 失败", self._name)
                self._thread = None
                self._stats.stop()
                raise

    def subscribe(self, callback: Callable[[MAVLink_message], None], msg_type: str | None = None) -> int:
        """注册 I/O 线程执行的 callback，返回订阅编号。msg_type 为空时接收所有消息。"""
        with self._lock:
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            if not self._cancel.cancelled:
                self._subscribers[sub_id] = (msg_type, callback)
            return sub_id

    def unsubscribe(self, sub_id: int) -> None:
        """移除编号为 sub_id 的订阅，已经选中的回调可以执行完毕。"""
        with self._lock:
            self._subscribers.pop(sub_id, None)

    def send(self, op: Callable[[MAVLink], None]) -> None:
        """将 op 加入发送队列，由 I/O 线程用该连接的 MAVLink 对象执行。"""
        with self._lock:
            if not self._cancel.cancelled:
                self._outgoing.append(op)

    def wait_for(
        self,
        msg_type: str,
        timeout: float,
        predicate: Callable[[MAVLink_message], bool] | None = None,
        cancel: CancelToken | None = None,
    ) -> MAVLink_message | None:
        """在调用方线程等待 msg_type，等待上限为 timeout 秒。

        predicate 在调用方线程筛选消息。超时、cancel 或链路取消时返回 None。
        I/O 线程自身调用时抛出 RuntimeError，判定函数异常由调用方处理。
        """
        if current_thread() is self._thread:
            raise RuntimeError("不能在 I/O 线程中等待消息")
        condition = Condition()
        pending: deque[MAVLink_message] = deque()
        deadline = monotonic() + timeout

        def enqueue(message: MAVLink_message) -> None:
            with condition:
                pending.append(message)
                condition.notify()

        sub_id = self.subscribe(enqueue, msg_type)
        try:
            while not self._cancel.cancelled and (cancel is None or not cancel.cancelled):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return None
                with condition:
                    if not pending:
                        condition.wait(min(remaining, _POLL_S))
                        continue
                    message = pending.popleft()
                if predicate is None or predicate(message):
                    if not self._cancel.cancelled and (cancel is None or not cancel.cancelled):
                        return message
                    return None
            return None
        finally:
            self.unsubscribe(sub_id)

    def stats(self) -> dict[str, object]:
        """返回累计收发和错误统计的快照，时长用秒，频率用 Hz。"""
        return self._stats.snapshot()

    def close(self, timeout: float = 3.0) -> None:
        """取消链路并等待清理，调用方等待上限为 timeout 秒。

        超时后，守护清理线程继续关闭传输并刷新 tlog。可重复调用。
        """
        budget = max(0.0, timeout)
        deadline = monotonic() + budget
        self._cancel.cancel("链路已关闭")
        self._start_cleanup(min(2 * _POLL_S, budget / 2))
        if current_thread() is self._thread:
            return
        if not self._cleanup_done.wait(max(0.0, deadline - monotonic())):
            _logger.warning("链路 %s 在 %.3f 秒内未完成关闭，后台继续清理", self._name, budget)

    def _run(self) -> None:
        try:
            try:
                self._cancel.raise_if_cancelled()
                self._transport.open()
            finally:
                self._open_done.set()

            self._cancel.raise_if_cancelled()
            codec = self._codec_factory(self._write_frame)
            while not self._cancel.cancelled:
                self._drain_send_queue(codec.mav)
                if self._cancel.cancelled:
                    break
                data = self._transport.read(_POLL_S)
                if data:
                    self._receive(codec, data)
        except Cancelled as error:
            _logger.debug("链路 %s 已取消：%s", self._name, error)
        except Exception as error:
            if self._cancel.cancelled:
                _logger.debug("链路 %s 关闭时 I/O 结束：%s", self._name, error)
            else:
                with self._lock:
                    self._fatal_error = error
                self._log_error("I/O 线程退出", error)
        finally:
            self._cancel.cancel("I/O 线程已退出")
            self._stats.stop()
            self._start_cleanup(2 * _POLL_S)

    def _drain_send_queue(self, mav: MAVLink) -> None:
        # 限制单轮处理的请求数，持续发送时仍能轮到接收。
        for _ in range(_SEND_BATCH):
            with self._lock:
                if not self._outgoing or self._cancel.cancelled:
                    return
                op = self._outgoing.popleft()
            try:
                op(mav)
            except Exception as error:
                self._log_error("发送请求失败", error)

    def _write_frame(self, frame: bytes) -> None:
        if current_thread() is not self._thread:
            raise RuntimeError("只有 I/O 线程可以向传输写入帧")
        with self._record_lock:
            if self._cancel.cancelled:
                return
            reported = getattr(self._transport, "_reported_write_losses", 0)
            sent = self._transport.write(frame)
            if sent == 0:
                # 内置传输可记录具体原因。自定义传输只返回 0 时在此记录。
                if getattr(self._transport, "_reported_write_losses", 0) == reported:
                    self._unreported_zero_writes += 1
                    count = self._unreported_zero_writes
                    if count == 1 or count % 100 == 0:
                        _logger.warning("链路 %s 传输未接受帧，累计 %d 次", self._name, count)
                return
            if not 0 < sent <= len(frame):
                raise ValueError(f"传输返回无效字节数：{sent}")
            self._stats.transmit(sent)
            if sent == len(frame):
                self._record_frame(frame, _frame_type(frame))
            else:
                _logger.warning("链路 %s 只发出帧的 %d/%d 字节", self._name, sent, len(frame))

    def _receive(self, codec: Codec, data: bytes) -> None:
        if self._cancel.cancelled:
            return
        self._stats.receive(len(data))
        received_at = monotonic()
        for message in codec.parse(data):
            if self._cancel.cancelled:
                return
            kind = message.get_type()
            frame = bytes(message.get_msgbuf())
            self._stats.message(message, kind, frame, received_at)
            if kind != "BAD_DATA":
                with self._record_lock:
                    if not self._cancel.cancelled:
                        self._record_frame(frame, kind)
            self._dispatch(kind, message)

    def _record_frame(self, frame: bytes, kind: str | None) -> None:
        if self._tlog is not None:
            try:
                self._tlog.write_frame(frame, kind)
            except Exception as error:
                self._log_error("写入 tlog 失败", error)

    def _dispatch(self, kind: str, message: MAVLink_message) -> None:
        with self._lock:
            callbacks = [
                callback for msg_type, callback in self._subscribers.values()
                if msg_type is None or msg_type == kind
            ]
        for callback in callbacks:
            try:
                callback(message)
            except Exception as error:
                self._log_error(f"{kind} 订阅回调失败", error)

    def _start_cleanup(self, io_wait: float) -> None:
        with self._lock:
            if self._cleanup_started:
                return
            thread = Thread(
                target=self._cleanup, args=(self._thread, io_wait),
                name=f"io-cleanup-{self._name}", daemon=True,
            )
            thread.start()
            self._cleanup_started = True

    def _cleanup(self, io_thread: Thread | None, io_wait: float) -> None:
        try:
            if io_thread is not None:
                io_thread.join(io_wait)
                if io_thread.is_alive():
                    _logger.warning("链路 %s 的 I/O 线程尚未退出，继续关闭传输", self._name)
                # 等待有界的打开操作交还资源，避免关闭后才装上新连接。
                self._open_done.wait()

            try:
                self._transport.close()
            except Exception as error:
                self._log_error("关闭传输失败", error)

            if self._tlog is not None:
                try:
                    with self._record_lock:
                        self._tlog.flush()
                except Exception as error:
                    self._log_error("刷新 tlog 失败", error)
        finally:
            with self._lock:
                self._outgoing.clear()
                self._subscribers.clear()
            self._cleanup_done.set()

    def _log_error(self, action: str, error: Exception) -> None:
        self._stats.error(f"{action}：{error}")
        _logger.exception("链路 %s %s：%s", self._name, action, error)
