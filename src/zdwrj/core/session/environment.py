"""并行采集诊断所需的本机环境信息。"""

import locale
import os
import platform
import shutil
import sys
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version
from logging import getLogger
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import monotonic

from ...version import __version__
from ..link.cancel import Cancelled, CancelToken
from . import _windows
from .paths import data_dir

_logger = getLogger(__name__)
_POLL_S = 0.05
_DEPENDENCIES = ("pymavlink", "pyserial", "numpy", "PyYAML", "truststore", "PySide6", "pyqtgraph")


def _application() -> dict[str, object]:
    packaged = bool(getattr(sys, "frozen", False))
    install = Path(sys.executable).resolve().parent if packaged else Path(__file__).resolve().parents[2]
    dependencies: dict[str, str | None] = {}
    for name in _DEPENDENCIES:
        try:
            dependencies[name] = version(name)
        except PackageNotFoundError:
            _logger.debug("environment_dependency_missing 依赖未安装", extra={"data": {"dependency": name}})
            dependencies[name] = None
    return {
        "version": __version__,
        "build": __version__.partition("+")[2] or None,
        "packaged": packaged,
        "install_dir": str(install),
        "python": platform.python_version(),
        "dependencies": dependencies,
        "platform": sys.platform,
        "architecture": (
            os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE")
            if sys.platform == "win32" else platform.machine()
        ),
    }


def _locale() -> dict[str, object]:
    if sys.platform == "win32":
        return _windows.windows_locale() | {"encoding": locale.getencoding()}
    return {"locale": locale.getlocale()[0], "encoding": locale.getencoding(), "ui_language": locale.getlocale()[0]}


def _available_memory() -> dict[str, int]:
    if sys.platform == "win32":
        return _windows.available_memory()
    if sys.platform.startswith("linux"):
        fields = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            name, _, value = line.partition(":")
            if name in {"MemAvailable", "MemTotal"}:
                # Linux 在 meminfo 中以 KiB 报告内存。
                fields[name] = int(value.split()[0]) * 1024
        return {"available_bytes": fields["MemAvailable"], "total_bytes": fields["MemTotal"]}
    page_size = os.sysconf("SC_PAGE_SIZE")
    return {
        "available_bytes": os.sysconf("SC_AVPHYS_PAGES") * page_size,
        "total_bytes": os.sysconf("SC_PHYS_PAGES") * page_size,
    }


def _disk(root: Path | None) -> dict[str, object]:
    requested = root if root is not None else data_dir()
    volume = next(path for path in (requested, *requested.parents) if path.exists())
    usage = shutil.disk_usage(volume)
    return {"path": str(requested), "free_bytes": usage.free, "total_bytes": usage.total}


def _unsupported() -> dict[str, str]:
    return {"error": "unsupported_platform"}


def _collectors(root: Path | None, deadline: float, cancel: CancelToken) -> dict[str, Callable[[], object]]:
    windows = sys.platform == "win32"
    return {
        "app": _application,
        "windows": _windows.windows_version if windows else _unsupported,
        "locale": _locale,
        "display": _windows.display if windows else _unsupported,
        "proxy": _windows.proxy if windows else _unsupported,
        "memory": _available_memory,
        "disk": lambda: _disk(root),
        "serial_drivers": (lambda: _windows.serial_drivers(deadline, cancel)) if windows else _unsupported,
        "network_adapters": (lambda: _windows.network_adapters(deadline, cancel)) if windows else _unsupported,
    }


def _collect_environment(root: Path | None, timeout: float, cancel: CancelToken | None) -> dict[str, object]:
    budget = max(0.0, timeout)
    # 留出返回结果的时间和 Windows 定时器的调度余量。
    deadline = monotonic() + budget - min(0.02, budget / 10)
    token = cancel.child() if cancel is not None else CancelToken()
    collectors = _collectors(root, deadline, token)
    output: Queue[tuple[str, object, float]] = Queue()
    results: dict[str, object] = {}

    def collect(name: str, operation: Callable[[], object]) -> None:
        failure = None
        try:
            token.raise_if_cancelled()
            data = operation()
        except Cancelled:
            data = {"error": "cancelled"}
        except TimeoutError as error:
            data = {"error": "timeout"}
            failure = error
        except Exception as error:
            data = {"error": str(error) or type(error).__name__}
            failure = error
        if not token.cancelled:
            output.put((name, data, monotonic()))
        if failure is not None:
            _logger.warning("environment_item_failed 环境采集项失败", exc_info=failure, extra={"data": {"item": name}})

    try:
        for name, operation in collectors.items():
            if token.cancelled or monotonic() >= deadline:
                break
            try:
                Thread(target=collect, args=(name, operation), name=f"environment-{name}", daemon=True).start()
            except RuntimeError as error:
                results[name] = {"error": str(error)}
                _logger.exception("environment_thread_failed 环境采集线程启动失败", extra={"data": {"item": name}})

        while len(results) < len(collectors) and not token.cancelled:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                name, value, finished = output.get(timeout=min(_POLL_S, remaining))
            except Empty:
                continue
            if finished <= deadline:
                results[name] = value

        # 停止等待前保留已进入结果队列的采集项。
        while not output.empty():
            name, value, finished = output.get_nowait()
            if finished <= deadline:
                results[name] = value
        reason = "cancelled" if token.cancelled else "timeout"
        return {name: results.get(name, {"error": reason}) for name in collectors}
    finally:
        token.cancel("环境采集结束")


def collect_environment(timeout: float = 5.0, *, cancel: CancelToken | None = None) -> dict[str, object]:
    """在 timeout 秒内采集环境，返回各项结果。已取消或超时的项分别标记 cancelled 或 timeout。"""
    return _collect_environment(None, timeout, cancel)
