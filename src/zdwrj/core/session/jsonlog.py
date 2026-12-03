"""将应用和会话事件写成线程安全的 JSON 行。"""

from __future__ import annotations

import json
import logging
import math
import re
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from threading import RLock
from typing import TextIO

from ...version import __version__
from ._files import local_timestamp, now_local

_logger = logging.getLogger(__name__)
_project_logger = logging.getLogger("zdwrj")
_CONFIG_LOCK = RLock()
_EVENT_NAME = re.compile(r"^([a-z][a-z0-9_]*)(?=\s|$)")
_APP_LOG_NAME = re.compile(r"app-([0-9]{8})\.jsonl")


def _safe_str(value: object) -> str:
    try:
        return str(value)
    except Exception:
        # 在日志编码器内部避免用同一个处理器递归记录。
        return f"<{type(value).__name__} 无法格式化>"


def _readable(value: object, depth: int = 0, seen: set[int] | None = None) -> object:
    if depth >= 32:
        return "<数据层级过深>"
    if isinstance(value, Enum):
        return _readable(value.value, depth + 1, seen)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if not isinstance(value, (Mapping, list, tuple, set, frozenset)):
        return _safe_str(value)
    active = seen if seen is not None else set()
    if id(value) in active:
        return "<循环引用>"
    active.add(id(value))
    try:
        if isinstance(value, Mapping):
            return {_safe_str(key): _readable(item, depth + 1, active) for key, item in value.items()}
        return [_readable(item, depth + 1, active) for item in value]
    finally:
        active.remove(id(value))


def _app_log_date(name: str) -> date | None:
    match = _APP_LOG_NAME.fullmatch(name)
    if match:
        try:
            return datetime.strptime(match[1], "%Y%m%d").date()
        except ValueError:
            _logger.debug("app_log_invalid_date 日志文件名含无效日期", extra={"data": {"name": name}})
    return None


@dataclass(slots=True)
class _FileLog:
    path: Path
    version: str
    file: TextIO | None = None
    errors: int = 0

    def open(self) -> None:
        if self.file is None:
            self.file = self.path.open("a", encoding="utf-8", errors="backslashreplace", newline="\n")

    def write(self, line: str) -> None:
        self.open()
        assert self.file is not None
        self.file.write(line)
        self.file.flush()

    def close(self) -> None:
        if self.file is not None:
            file, self.file = self.file, None
            file.close()


class _JsonLineHandler(logging.Handler):
    def __init__(self, root: Path, version: str, level: int) -> None:
        super().__init__(level)
        self.root = root
        self.version = version
        self._app: _FileLog | None = None
        self._sessions: dict[Path, _FileLog] = {}

    def configure(self, root: Path, version: str, level: int) -> None:
        with self.lock:
            if self.root != root and self._app is not None:
                self._app.close()
                self._app = None
            self.root = root
            self.version = version
            self.setLevel(level)

    def add_session(self, directory: Path) -> str:
        with self.lock:
            log = _FileLog(directory / "session.jsonl", self.version)
            self._sessions[directory] = log
            try:
                log.open()
            except OSError:
                _logger.exception("session_log_open_failed 打开会话日志失败", extra={"data": {"path": log.path}})
            return log.version

    def remove_session(self, directory: Path) -> int:
        with self.lock:
            log = self._sessions.pop(directory, None)
            if log is None:
                return 0
            try:
                log.close()
            except OSError:
                _logger.exception("session_log_close_failed 关闭会话日志失败", extra={"data": {"path": log.path}})
            return log.errors

    def emit(self, record: logging.LogRecord) -> None:
        timestamp = datetime.fromtimestamp(record.created).astimezone()
        try:
            msg = record.getMessage()
        except Exception:
            msg = f"{_safe_str(record.msg)}（日志参数无法格式化）"
        event = _EVENT_NAME.match(msg)
        try:
            data = _readable(getattr(record, "data", None))
        except Exception:
            data = "<日志附加数据无法转换>"
        payload = {
            "ts": local_timestamp(timestamp),
            "level": record.levelname,
            "logger": record.name,
            "event": event[1] if event else None,
            "msg": msg,
            "data": data,
            "session": None,
            "version": self.version,
            "thread": record.threadName,
            "exc": "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else None,
        }
        target = getattr(record, "_zdwrj_session", None)
        selected = [
            (path, log) for path, log in self._sessions.items()
            if (path.parent.parent == self.root if target is None else path == target)
        ]
        payload["session"] = selected[-1][0].name if selected else (target.name if target else None)
        try:
            path = self.root / "logs" / f"app-{timestamp:%Y%m%d}.jsonl"
            if self._app is None or self._app.path != path:
                if self._app is not None:
                    self._app.close()
                self._app = _FileLog(path, self.version)
            self._write(self._app, payload, record)
        except OSError:
            self.handleError(record)

        for directory, log in selected:
            if record.levelno >= logging.ERROR:
                log.errors += 1
            self._write(log, payload | {"session": directory.name, "version": log.version}, record)

    def _write(self, log: _FileLog, payload: dict[str, object], record: logging.LogRecord) -> None:
        try:
            try:
                line = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            except (ValueError, TypeError):
                safe = payload | {"data": "<日志附加数据无法编码>"}
                line = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
            log.write(line + "\n")
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        with self.lock:
            if self._app is not None:
                self._app.close()
            for item in self._sessions.values():
                item.close()
            self._sessions.clear()
        super().close()


def _find_handler() -> _JsonLineHandler | None:
    return next((item for item in _project_logger.handlers if isinstance(item, _JsonLineHandler)), None)


def _prune(root: Path) -> None:
    cutoff = now_local().date() - timedelta(days=30)
    for path in (root / "logs").glob("app-*.jsonl"):
        day = _app_log_date(path.name)
        if day is not None and day < cutoff:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _logger.exception("app_log_prune_failed 清理旧日志失败", extra={"data": {"path": path}})


def setup_logging(data_dir: Path, *, verbose: bool, app_version: str) -> None:
    """配置数据目录的 JSON 行日志。verbose 为真时记录 DEBUG，否则从 INFO 开始。

    多次调用复用同一处理器。目录无法创建时抛出 OSError。
    """
    root = Path(data_dir).resolve()
    level = logging.DEBUG if verbose else logging.INFO
    (root / "logs").mkdir(parents=True, exist_ok=True)
    with _CONFIG_LOCK:
        handler = _find_handler()
        if handler is None:
            _project_logger.addHandler(_JsonLineHandler(root, app_version, level))
        else:
            handler.configure(root, app_version, level)
        _project_logger.setLevel(level)
        _prune(root)


def _ensure_logging(root: Path) -> _JsonLineHandler:
    with _CONFIG_LOCK:
        handler = _find_handler()
        if handler is not None and handler.root == root:
            return handler
        setup_logging(root, verbose=__version__.startswith("0."), app_version=__version__)
        handler = _find_handler()
        assert handler is not None
        return handler
