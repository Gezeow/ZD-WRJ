"""诊断会话目录、链路统计记录与会话摘要。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from logging import getLogger
from math import isfinite
from pathlib import Path
from secrets import token_hex
from threading import Event, Lock, RLock, Thread

from ..link.cancel import CancelToken
from ..link.connection import Connection, LinkState
from ..link.discovery import Endpoint
from ..link.tlog import TlogWriter
from ..model.snapshot import CapabilityItem
from ..model.vehicle import VehicleInfo
from . import environment
from ._files import atomic_text, json_text, local_timestamp, now_local, rooted_file
from .jsonlog import _JsonLineHandler, _ensure_logging

_logger = getLogger(__name__)
_SESSION_ID = re.compile(r"([0-9]{8}-[0-9]{6})-[0-9a-f]{6}")
_ACTIVE_LOCK = Lock()
_active: dict[Path, Session] = {}


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """会话编号、目录、带时区的开始时间、目录大小（字节）和可选机身标识。"""

    id: str
    dir: Path
    started_at: datetime
    size: int
    identity: str | None


@dataclass(frozen=True, slots=True)
class _SessionEntry:
    dir: Path
    started_at: datetime
    summary: dict[str, object]


class Session:
    """使用 create 在点击连接时开始记录一次诊断会话。"""

    def __init__(self, directory: Path, started: datetime, handler: _JsonLineHandler) -> None:
        self.dir = directory
        self.id = directory.name
        self._started = started
        self._handler = handler
        self._lock = RLock()
        self._version = handler.add_session(directory)
        self._tlog: TlogWriter | None = None
        self._tracking: tuple[Connection, int, Event] | None = None
        self._connected = False
        self._summary: dict[str, object] | None = None
        self._summary_written = False

    @classmethod
    def create(cls, data_dir: Path) -> Session:
        """创建会话目录、开始镜像应用日志并在后台采集环境。目录无法创建时抛出 OSError。"""
        root = Path(data_dir).resolve()
        sessions = root / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        started = now_local()
        while True:
            directory = sessions / f"{started:%Y%m%d-%H%M%S}-{token_hex(3)}"
            try:
                directory.mkdir()
                break
            except FileExistsError:
                _logger.debug("session_id_collision 会话编号重复，重新生成", extra={"data": {"id": directory.name}})

        session = cls(directory, started, _ensure_logging(root))
        with _ACTIVE_LOCK:
            _active[directory] = session
        _logger.info("session_created 已开始诊断会话", extra={
            "_zdwrj_session": directory, "data": {"started_at": local_timestamp(started)},
        })
        try:
            Thread(target=session._record_environment, args=(root,), name=f"session-env-{session.id}", daemon=True).start()
        except RuntimeError:
            _logger.exception("session_environment_start_failed 启动会话环境采集失败", extra={"_zdwrj_session": directory})
        return session

    def _record_environment(self, root: Path) -> None:
        try:
            self.write_json("environment.json", environment._collect_environment(root, 5.0, None))
        except Exception:
            _logger.exception("session_environment_failed 保存会话环境失败", extra={"_zdwrj_session": self.dir})

    def open_tlog(self) -> TlogWriter:
        """创建或返回会话的遥测写入器。已关闭时抛出 ValueError，文件打开失败时抛出 OSError。"""
        with self._lock:
            if self._summary is not None:
                raise ValueError("会话已关闭")
            if self._tlog is None:
                self._tlog = TlogWriter(self.dir / "telemetry.tlog")
            return self._tlog

    def write_json(self, name: str, obj: object) -> None:
        """将 obj 序列化为 JSON 并原子替换相对路径 name。序列化或文件错误由调用方处理。"""
        self.write_text(name, json_text(obj))

    def write_text(self, name: str, text: str) -> None:
        """用 UTF-8 原子替换会话内相对路径 name。路径越界抛出 ValueError，文件错误抛出 OSError。"""
        path, _ = rooted_file(self.dir, name)
        atomic_text(path, text)

    def write_vehicle(
        self, vehicle: VehicleInfo, endpoint: Endpoint, *,
        autopilot_version_raw: Mapping[str, object] | None = None,
        capability: Mapping[str, CapabilityItem] | None = None,
    ) -> None:
        """按版本 1 写入飞机识别、原始版本字段、能力和所选端点。文件错误由调用方处理。"""
        identity_source = "none"
        if vehicle.uid:
            identity_source = "uid"
        elif vehicle.identity and vehicle.identity.startswith("fp-"):
            identity_source = "fingerprint"
        self.write_json("vehicle.json", asdict(vehicle) | {
            "schema_version": 1,
            "identity_source": identity_source,
            "link": endpoint.describe() | {"low_bandwidth": endpoint.low_bandwidth},
            "autopilot_version_raw": dict(autopilot_version_raw) if autopilot_version_raw is not None else None,
            "capability": {name: asdict(item) for name, item in (capability or {}).items()},
        })

    def track_link(self, conn: Connection, interval: float = 5.0) -> None:
        """标记连接成功，并每 interval 秒记录链路统计，直到会话或连接关闭。

        后一次调用替换前一次跟踪。间隔须为有限正数，否则抛出 ValueError。
        """
        if not isfinite(interval) or interval <= 0:
            raise ValueError("链路统计间隔必须是有限正数")
        stop = Event()

        def state_changed(state: LinkState, detail: dict[str, object]) -> None:
            if state is LinkState.closed:
                stop.set()

        with self._lock:
            if self._summary is not None:
                return
            self._connected = True
            self._stop_tracking()
            if not conn.wait_for_telemetry(0, None):
                return
            subscriber = conn.on_state(state_changed)
            if not conn.wait_for_telemetry(0, None):
                conn.off_state(subscriber)
                return
            self._tracking = (conn, subscriber, stop)
            worker = Thread(
                target=self._track_link, args=(conn, interval, subscriber, stop),
                name=f"session-link-{self.id}", daemon=True,
            )
            try:
                worker.start()
            except RuntimeError:
                self._stop_tracking()
                _logger.exception("link_stats_start_failed 启动链路统计失败", extra={"_zdwrj_session": self.dir})

    def _track_link(self, conn: Connection, interval: float, subscriber: int, stop: Event) -> None:
        try:
            while not stop.wait(interval):
                with self._lock:
                    if stop.is_set():
                        break
                    try:
                        stats = conn.stats()
                    except Exception:
                        _logger.exception("link_stats_failed 读取链路统计失败", extra={"_zdwrj_session": self.dir})
                    else:
                        _logger.info("link_stats 链路统计", extra={"_zdwrj_session": self.dir, "data": stats})
        finally:
            conn.off_state(subscriber)

    def _stop_tracking(self) -> None:
        if self._tracking is not None:
            conn, subscriber, stop = self._tracking
            self._tracking = None
            stop.set()
            conn.off_state(subscriber)

    def close(self) -> None:
        """停止会话日志和链路统计，关闭 tlog 并保存摘要。可重复调用。"""
        with self._lock:
            if self._summary is None:
                self._stop_tracking()
                tlog = None
                if self._tlog is not None:
                    try:
                        self._tlog.close()
                    except OSError:
                        _logger.exception("session_tlog_close_failed 关闭会话 tlog 失败", extra={"_zdwrj_session": self.dir})
                    tlog = self._tlog.summary()
                identity = _vehicle_identity(self.dir)
                with _ACTIVE_LOCK:
                    _active.pop(self.dir, None)
                self._summary = {
                    "started_at": local_timestamp(self._started),
                    "ended_at": local_timestamp(now_local()),
                    "version": self._version,
                    "connected": self._connected,
                    "identity": identity,
                    "tlog": tlog,
                    "error_count": self._handler.remove_session(self.dir),
                }
            if not self._summary_written:
                try:
                    self.write_json("summary.json", self._summary)
                except OSError:
                    _logger.exception("session_summary_failed 保存会话摘要失败", extra={"data": {"session": self.id}})
                else:
                    self._summary_written = True


def _flush_active_tlog(directory: Path) -> int | None:
    with _ACTIVE_LOCK:
        session = _active.get(directory)
    if session is None:
        return None
    with session._lock:
        writer = session._tlog
        if writer is None:
            return None
        # 采用刷新前已经完成的帧字节数，导出时只读到这一帧边界。
        length = int(writer.summary()["bytes"])
        writer.flush()
        return length


def _read_object(path: Path) -> dict[str, object]:
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("会话元数据必须是普通文件")
        with path.open(encoding="utf-8") as file:
            value = json.load(file)
        if not isinstance(value, dict):
            raise ValueError("需要 JSON 对象")
        return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        _logger.warning("session_metadata_unreadable 无法读取会话元数据", exc_info=True, extra={"data": {"path": path}})
        return {}


def _get_identity(data: Mapping[str, object]) -> str | None:
    value = data.get("identity")
    return (value.strip() or None) if isinstance(value, str) else None


def _vehicle_identity(directory: Path) -> str | None:
    return _get_identity(_read_object(directory / "vehicle.json"))


def _entry_start(directory: Path, stamp: str, summary: Mapping[str, object]) -> datetime:
    value = summary.get("started_at")
    log = directory / "session.jsonl"
    if not isinstance(value, str):
        try:
            if not log.is_symlink() and log.is_file():
                with log.open(encoding="utf-8") as file:
                    line = file.readline()
                if line and isinstance(record := json.loads(line), dict):
                    value = record.get("ts")
                    fields = record.get("data")
                    if record.get("event") == "session_created" and isinstance(fields, dict):
                        value = fields.get("started_at", value)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            _logger.warning("session_start_unreadable 无法读取会话开始时间", exc_info=True, extra={"data": {"dir": directory}})
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).astimezone()
        except ValueError:
            _logger.warning("session_start_invalid 会话开始时间无效", extra={"data": {"dir": directory}})
    return datetime.strptime(stamp, "%Y%m%d-%H%M%S").astimezone()


def _session_entries(root: Path, cancel: CancelToken | None = None) -> list[_SessionEntry]:
    entries = []
    sessions = root / "sessions"
    try:
        if sessions.is_symlink() or sessions.is_junction():
            raise ValueError("sessions 目录不能指向其他位置")
        for path in sessions.iterdir():
            if cancel is not None:
                cancel.raise_if_cancelled()
            match = _SESSION_ID.fullmatch(path.name)
            if match is None or path.is_symlink() or path.is_junction() or not path.is_dir():
                continue
            summary = _read_object(path / "summary.json")
            try:
                entries.append(_SessionEntry(path, _entry_start(path, match[1], summary), summary))
            except ValueError:
                _logger.warning("session_id_invalid 会话目录时间无效", extra={"data": {"dir": path}})
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        _logger.warning("session_list_failed 无法完整读取会话目录", exc_info=True, extra={"data": {"dir": sessions}})
    return sorted(entries, key=lambda item: (item.started_at, item.dir.name), reverse=True)


def _directory_size(directory: Path) -> int:
    def walk_error(error: OSError) -> None:
        _logger.warning("session_size_unreadable 无法读取会话目录大小", exc_info=error)

    size = 0
    for parent, children, files in os.walk(directory, onerror=walk_error):
        children[:] = [name for name in children if not (Path(parent) / name).is_junction()]
        for name in files:
            try:
                path = Path(parent) / name
                if not path.is_symlink() and path.is_file():
                    size += path.stat().st_size
            except OSError as error:
                walk_error(error)
    return size


def list_sessions(data_dir: Path) -> list[SessionInfo]:
    """按开始时间由近到远列出会话，大小以字节计。个别元数据不可读时保留可用信息。"""
    return [
        SessionInfo(item.dir.name, item.dir, item.started_at, _directory_size(item.dir), _get_identity(item.summary))
        for item in _session_entries(Path(data_dir).resolve())
    ]
