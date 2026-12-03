"""保存未捕获异常、原生崩溃、界面卡顿和进程性能记录。"""

from __future__ import annotations

import faulthandler
import os
import sys
import threading
import traceback
from collections.abc import Callable
from logging import getLogger
from math import isfinite
from pathlib import Path
from time import monotonic, process_time
from types import TracebackType
from typing import BinaryIO

from . import _windows
from ._files import atomic_text, now_local
from .jsonlog import _ensure_logging

_logger = getLogger(__name__)
_FAULT_LOCK = threading.Lock()
_STALL_LOCK = threading.Lock()
_fault_file: BinaryIO | None = None
_crash_dir: Path | None = None
_previous_sys_hook: Callable[..., None] | None = None
_previous_thread_hook: Callable[..., None] | None = None
_stall_owner: StallWatchdog | None = None


def _stamp() -> str:
    return now_local().strftime("%Y%m%d-%H%M%S-%f")


def _record_exception(
    kind: type[BaseException], value: BaseException | None, stack: TracebackType | None, thread: str,
) -> None:
    _logger.critical(
        "uncaught_exception 线程出现未捕获异常", exc_info=(kind, value, stack), extra={"data": {"thread": thread}},
    )
    directory = _crash_dir
    if directory is not None:
        try:
            text = f"线程 {thread}\n" + "".join(traceback.format_exception(kind, value, stack))
            atomic_text(directory / f"exception-{_stamp()}-{os.getpid()}-{threading.get_native_id()}.txt", text)
        except OSError:
            _logger.exception("exception_file_failed 写入异常记录失败", extra={"data": {"dir": directory}})


def _sys_hook(kind: type[BaseException], value: BaseException, stack: TracebackType | None) -> None:
    try:
        _record_exception(kind, value, stack, threading.current_thread().name)
    finally:
        if _previous_sys_hook is not None:
            _previous_sys_hook(kind, value, stack)


def _thread_hook(args: threading.ExceptHookArgs) -> None:
    try:
        if args.exc_type is not SystemExit:
            name = args.thread.name if args.thread is not None else "unknown"
            _record_exception(args.exc_type, args.exc_value, args.exc_traceback, name)
    finally:
        if _previous_thread_hook is not None:
            _previous_thread_hook(args)


def install_crash_handlers(data_dir: Path) -> None:
    """安装原生崩溃与未捕获异常记录器，保留现有异常钩子的行为。可重复调用。"""
    global _crash_dir, _fault_file, _previous_sys_hook, _previous_thread_hook
    root = Path(data_dir).resolve()
    directory = root / "crash"
    try:
        _ensure_logging(root)
    except OSError:
        _logger.exception("crash_logging_setup_failed 配置异常日志失败")

    with _FAULT_LOCK:
        _crash_dir = directory
        if sys.excepthook is not _sys_hook:
            _previous_sys_hook = sys.excepthook
            sys.excepthook = _sys_hook
        if threading.excepthook is not _thread_hook:
            _previous_thread_hook = threading.excepthook
            threading.excepthook = _thread_hook

        if _fault_file is not None and Path(_fault_file.name).parent == directory:
            return
        fault = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            fault = (directory / f"fault-{_stamp()}-{os.getpid()}.log").open("ab", buffering=0)
            faulthandler.enable(file=fault, all_threads=True)
        except (OSError, RuntimeError):
            if fault is not None:
                fault.close()
            _logger.exception("faulthandler_setup_failed 启用原生崩溃记录失败", extra={"data": {"dir": directory}})
        else:
            previous, _fault_file = _fault_file, fault
            if previous is not None:
                previous.close()


class StallWatchdog:
    """记录界面主线程停止报到时的所有线程堆栈。threshold 以秒计，须为有限正数。"""

    def __init__(self, data_dir: Path, threshold: float = 2.0) -> None:
        if not isfinite(threshold) or threshold <= 0:
            raise ValueError("卡顿阈值必须是有限正数")
        self._directory = Path(data_dir).resolve() / "crash"
        self._threshold = threshold
        self._file: BinaryIO | None = None
        self._last: float | None = None
        self._stopped = False

    def beat(self) -> None:
        """由界面主线程定期报到并重置计时。卡顿恢复时记录持续秒数和堆栈文件名。"""
        global _stall_owner
        today = monotonic()
        recovered = None
        with _STALL_LOCK:
            if self._stopped:
                return
            try:
                if _stall_owner is not None:
                    faulthandler.cancel_dump_traceback_later()
                    if _stall_owner is not self:
                        _stall_owner._close_output()
                _stall_owner = self
                if self._file is not None and os.fstat(self._file.fileno()).st_size:
                    if self._last is not None:
                        recovered = {"duration_s": today - self._last, "stack_file": Path(self._file.name).name}
                    self._close_output()
                if self._file is None:
                    self._directory.mkdir(parents=True, exist_ok=True)
                    path = self._directory / f"stall-{_stamp()}-{os.getpid()}.log"
                    self._file = path.open("ab", buffering=0)
                faulthandler.dump_traceback_later(self._threshold, file=self._file)
                self._last = today
            except (OSError, RuntimeError, OverflowError):
                _logger.exception("stall_watchdog_failed 重置卡顿看门狗失败")
        if recovered is not None:
            _logger.warning("ui_stall 界面卡顿后恢复", extra={"data": recovered})

    def _close_output(self) -> None:
        file, self._file = self._file, None
        self._last = None
        if file is not None:
            path = Path(file.name)
            with file:
                empty = os.fstat(file.fileno()).st_size == 0
            if empty:
                path.unlink(missing_ok=True)

    def stop(self) -> None:
        """取消计时并释放堆栈输出文件。可重复调用。"""
        global _stall_owner
        with _STALL_LOCK:
            if self._stopped:
                return
            self._stopped = True
            if _stall_owner is self:
                faulthandler.cancel_dump_traceback_later()
                _stall_owner = None
            try:
                self._close_output()
            except OSError:
                _logger.exception("stall_output_close_failed 关闭卡顿堆栈文件失败")


def _process_memory() -> int:
    if sys.platform == "win32":
        return _windows.process_memory()
    if sys.platform.startswith("linux"):
        resident_pages = Path("/proc/self/statm").read_text(encoding="ascii").split()[1]
        return int(resident_pages) * os.sysconf("SC_PAGE_SIZE")
    import resource

    # macOS 的 ru_maxrss 以字节报告。其他 POSIX 系统通常使用 KiB。
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss) if sys.platform == "darwin" else int(rss * 1024)


class PerfSampler:
    """在后台每 interval 秒记录进程内存、累计 CPU 时间和 Python 线程数。"""

    def __init__(self, interval: float = 30.0) -> None:
        if not isfinite(interval) or interval <= 0:
            raise ValueError("性能采样间隔必须是有限正数")
        self._stop = threading.Event()
        self._worker = threading.Thread(target=self._run, args=(interval,), name="perf-sampler", daemon=True)
        self._worker.start()

    def _run(self, interval: float) -> None:
        while not self._stop.wait(interval):
            data = {"cpu_s": process_time(), "threads": threading.active_count(), "memory_bytes": None}
            try:
                data["memory_bytes"] = _process_memory()
            except (OSError, ValueError, IndexError) as error:
                data["memory_error"] = str(error)
                _logger.warning("perf_memory_unavailable 无法采集进程内存", exc_info=error)
            if not self._stop.is_set():
                _logger.info("perf 进程性能", extra={"data": data})

    def stop(self) -> None:
        """停止后续性能采样。可重复调用。"""
        self._stop.set()
        if threading.current_thread() is not self._worker:
            self._worker.join(timeout=0.1)
