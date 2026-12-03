"""将选中的诊断资料导出为带校验清单的 ZIP。"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from logging import getLogger
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import NamedTemporaryFile, SpooledTemporaryFile
from threading import Lock
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZipFile

from ...version import __version__
from ..link.cancel import Cancelled, CancelToken
from . import environment, paths
from ._files import json_text, local_timestamp, now_local, rooted_file
from .jsonlog import _app_log_date
from .session import _SessionEntry, _flush_active_tlog, _session_entries, _vehicle_identity

_logger = getLogger(__name__)
_AUTO_FLIGHTLOG_LIMIT = 100_000_000
_CHUNK_BYTES = 256 * 1024
_MEMORY_SPOOL_BYTES = 1024 * 1024
_INVALID_NAME_CHAR = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_PUBLISH_LOCK = Lock()


@dataclass(frozen=True, slots=True)
class _Source:
    path: Path
    scope: Path
    archive_path: str
    length: int | None = None


def _skip(skipped: list[dict[str, str]], path: str, reason: str) -> None:
    item = {"path": path, "reason": reason}
    skipped.append(item)
    _logger.info("bundle_file_skipped 诊断包跳过文件", extra={"data": item})


def _walk(
    directory: Path, root: Path, skipped: list[dict[str, str]], cancel: CancelToken,
) -> Iterator[Path]:
    def walk_error(error: OSError) -> None:
        path = Path(error.filename) if error.filename else directory
        name = path.relative_to(root).as_posix() if path.is_relative_to(root) else directory.relative_to(root).as_posix()
        _skip(skipped, name, f"无法访问：{error}")

    try:
        if directory.is_symlink() or directory.is_junction():
            _skip(skipped, directory.relative_to(root).as_posix(), "目录链接")
            return
        directory.stat()
    except FileNotFoundError:
        return
    except OSError as error:
        walk_error(error)
        return
    for parent, children, names in os.walk(directory, onerror=walk_error):
        cancel.raise_if_cancelled()
        base = Path(parent)
        for name in sorted(children):
            child = base / name
            try:
                if child.is_symlink() or child.is_junction():
                    _skip(skipped, child.relative_to(root).as_posix(), "目录链接")
                    children.remove(name)
            except OSError as error:
                walk_error(error)
                children.remove(name)
        children.sort()
        for name in sorted(names):
            cancel.raise_if_cancelled()
            yield base / name


def _select(
    root: Path, session_ids: list[str] | None, skipped: list[dict[str, str]], cancel: CancelToken,
) -> list[_SessionEntry]:
    entries = _session_entries(root, cancel)
    if session_ids is None:
        return entries[:1]
    wanted = set(session_ids)
    chosen = [entry for entry in entries if entry.dir.name in wanted]
    missing = wanted - {entry.dir.name for entry in chosen}
    for ident in sorted(missing):
        cancel.raise_if_cancelled()
        _skip(skipped, f"sessions/{ident}", "找不到所选会话")
    return chosen


def _collect_sources(
    root: Path, sessions: list[_SessionEntry], moment: datetime, skipped: list[dict[str, str]], cancel: CancelToken,
) -> list[_Source]:
    sources: list[_Source] = []
    for entry in sessions:
        cancel.raise_if_cancelled()
        tlog = entry.dir / "telemetry.tlog"
        try:
            cap = _flush_active_tlog(entry.dir)
        except OSError as error:
            _skip(skipped, tlog.relative_to(root).as_posix(), f"刷新 tlog 失败：{error}")
            cap = -1
        for path in _walk(entry.dir, root, skipped, cancel):
            if path.name.startswith(".zdwrj-") and path.suffix == ".tmp":
                continue
            if path == tlog and cap == -1:
                continue
            sources.append(_Source(path, entry.dir, path.relative_to(root).as_posix(), cap if path == tlog else None))

    logs = root / "logs"
    earliest = moment.date() - timedelta(days=6)
    try:
        if logs.is_symlink() or logs.is_junction():
            _skip(skipped, "logs", "目录链接")
        else:
            for path in sorted(logs.glob("app-*.jsonl")):
                cancel.raise_if_cancelled()
                day = _app_log_date(path.name)
                if day is not None and earliest <= day <= moment.date():
                    sources.append(_Source(path, logs, path.relative_to(root).as_posix()))
    except OSError as error:
        _skip(skipped, "logs", f"无法枚举：{error}")

    crash = root / "crash"
    sources.extend(_Source(path, crash, path.relative_to(root).as_posix()) for path in _walk(crash, root, skipped, cancel))
    settings = root / "settings.json"
    try:
        settings.lstat()
    except FileNotFoundError:
        pass
    except OSError as error:
        _skip(skipped, "settings.json", f"无法访问：{error}")
    else:
        sources.append(_Source(settings, root, "settings.json"))
    return sources


def _flightlogs(
    root: Path, sessions: list[_SessionEntry], include: bool | None, skipped: list[dict[str, str]], cancel: CancelToken,
) -> list[_Source]:
    if not sessions:
        return []
    cache = root / "cache/flightlogs"
    try:
        actual_cache = cache.resolve()
    except (OSError, RuntimeError) as error:
        _skip(skipped, "flightlogs", f"无法解析飞行日志缓存目录：{error}")
        return []
    found: dict[Path, _Source] = {}
    for session in sessions:
        cancel.raise_if_cancelled()
        listing = session.dir / "flightlogs.json"
        label = listing.relative_to(root).as_posix()
        try:
            if not stat.S_ISREG(listing.lstat().st_mode):
                raise ValueError("飞行日志清单必须是普通文件")
            with listing.open(encoding="utf-8") as file:
                index = json.load(file)
            if not isinstance(index, dict) or type(index.get("schema_version")) is not int or index["schema_version"] != 1:
                raise ValueError("飞行日志清单版本无效")
            if not isinstance(items := index.get("logs"), list):
                raise ValueError("缺少飞行日志列表")
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            _skip(skipped, label, f"无法使用飞行日志清单：{error}")
            continue

        for position, item in enumerate(items):
            cancel.raise_if_cancelled()
            reference = f"{label}#logs[{position}]"
            try:
                if not isinstance(item, dict) or not isinstance(item.get("cache_path"), str):
                    raise ValueError("缺少有效的 cache_path")
                if not actual_cache.is_relative_to(root):
                    raise ValueError("飞行日志缓存目录超出数据目录")
                path, relative = rooted_file(actual_cache, item["cache_path"])
                facts = path.stat()
                if not stat.S_ISREG(facts.st_mode):
                    raise ValueError("缓存路径必须指向普通文件")
            except (OSError, ValueError) as error:
                _skip(skipped, reference, f"无法使用缓存文件：{error}")
                continue
            found.setdefault(path, _Source(path, actual_cache, f"flightlogs/{relative}", facts.st_size))

    total = sum(source.length or 0 for source in found.values())
    reason = None
    if include is False:
        reason = "导出时关闭了飞行日志"
    elif include is None and total > _AUTO_FLIGHTLOG_LIMIT:
        reason = f"飞行日志合计 {total} 字节，超过自动包含上限 {_AUTO_FLIGHTLOG_LIMIT} 字节"
    if reason is not None:
        for source in found.values():
            cancel.raise_if_cancelled()
            _skip(skipped, source.archive_path, reason)
        return []
    return list(found.values())


def _stage(source: _Source, temporary: BinaryIO, cancel: CancelToken) -> dict[str, object]:
    parts = PurePosixPath(source.archive_path).parts
    if any(_INVALID_NAME_CHAR.search(part) or PureWindowsPath(part).is_reserved() for part in parts):
        raise ValueError("文件名无法在 Windows 诊断包中使用")
    resolved = source.path.resolve(strict=True)
    if not resolved.is_relative_to(source.scope) or source.path.is_symlink() or not resolved.is_file():
        raise ValueError("源文件链接、越界或不是普通文件")
    digest = hashlib.sha256()
    with resolved.open("rb") as stream:
        size = source.length if source.length is not None else os.fstat(stream.fileno()).st_size
        remaining = size
        while remaining > 0:
            cancel.raise_if_cancelled()
            chunk = stream.read(min(_CHUNK_BYTES, remaining))
            if not chunk:
                raise OSError("读取时文件长度缩短")
            temporary.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    return {"path": source.archive_path, "size": size, "sha256": digest.hexdigest()}


def _add_file(
    archive: ZipFile, source: _Source, dest_dir: Path, skipped: list[dict[str, str]], cancel: CancelToken,
) -> dict[str, object] | None:
    with SpooledTemporaryFile(max_size=_MEMORY_SPOOL_BYTES, dir=dest_dir) as copy:
        try:
            entry = _stage(source, copy, cancel)
        except (OSError, ValueError, RuntimeError) as error:
            _skip(skipped, source.archive_path, f"无法读取：{error}")
            return None
        copy.seek(0)
        with archive.open(source.archive_path, "w", force_zip64=True) as member:
            while True:
                cancel.raise_if_cancelled()
                if not (chunk := copy.read(_CHUNK_BYTES)):
                    break
                member.write(chunk)
        return entry


def _add_json(archive: ZipFile, name: str, value: object) -> dict[str, object]:
    payload = json_text(value).encode("utf-8", errors="backslashreplace")
    archive.writestr(name, payload)
    return {"path": name, "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def _suffix(sessions: list[_SessionEntry]) -> str:
    if not sessions:
        return "nosession"
    identity = _vehicle_identity(sessions[0].dir)
    if not identity:
        return "noid"
    return _INVALID_NAME_CHAR.sub("_", identity[:8]).strip(" .") or "noid"


def _publish(temporary: Path, destination: Path, moment: datetime, suffix: str, cancel: CancelToken) -> Path:
    with _PUBLISH_LOCK:
        while True:
            cancel.raise_if_cancelled()
            target = destination / f"ZD-WRJ-诊断包-{moment:%Y%m%d-%H%M%S}-{suffix}.zip"
            if not target.exists() and not target.is_symlink():
                try:
                    return temporary.rename(target)
                except FileExistsError:
                    _logger.debug("bundle_name_collision 诊断包名称已存在", extra={"data": {"path": target}})
            moment += timedelta(seconds=1)


def export_bundle(
    data_dir: Path, dest_dir: Path, session_ids: list[str] | None = None,
    include_flightlogs: bool | None = None, *, cancel: CancelToken | None = None,
) -> Path:
    """导出 ZIP 并返回路径。session_ids 省略时取最近会话，飞行日志可自动、包含或排除。

    取消时抛出 Cancelled 并删除临时 ZIP。单个源文件不可读时记入清单，输出目录或 ZIP
    无法写入时抛出 OSError。
    """
    token = cancel if cancel is not None else CancelToken()
    token.raise_if_cancelled()
    root = Path(data_dir).resolve()
    destination = Path(dest_dir).resolve()
    moment = now_local()
    skipped: list[dict[str, str]] = []
    sessions = _select(root, session_ids, skipped, token)
    suffix = _suffix(sessions)
    sources = _collect_sources(root, sessions, moment, skipped, token)
    sources.extend(_flightlogs(root, sessions, include_flightlogs, skipped, token))
    try:
        env = environment._collect_environment(root, 5.0, token)
    except Cancelled:
        raise
    except Exception as error:
        _logger.exception("bundle_environment_failed 采集诊断包环境失败")
        env = {"error": str(error)}
    token.raise_if_cancelled()

    destination.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(dir=destination, prefix=".zdwrj-bundle-", suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
            files = []
            written: set[str] = set()
            for source in sources:
                token.raise_if_cancelled()
                if source.archive_path.casefold() in written:
                    _skip(skipped, source.archive_path, "诊断包中已存在同名文件")
                    continue
                entry = _add_file(archive, source, destination, skipped, token)
                if entry is not None:
                    files.append(entry)
                    written.add(source.archive_path.casefold())
            files.append(_add_json(archive, "environment.json", env))
            _add_json(archive, "manifest.json", {
                "version": __version__,
                "exported_at": local_timestamp(moment),
                "sessions": [entry.dir.name for entry in sessions],
                "files": files,
                "skipped": skipped,
            })
        return _publish(temporary, destination, moment, suffix, token)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                _logger.exception("bundle_temporary_cleanup_failed 删除临时诊断包失败", extra={"data": {"path": temporary}})


def default_export_dir() -> Path:
    """返回当前用户桌面。无法定位桌面时返回应用数据目录。"""
    try:
        desktop = paths._desktop_dir()
        if desktop.is_dir():
            return desktop
    except OSError:
        _logger.warning("desktop_lookup_failed 无法定位用户桌面", exc_info=True)
    return paths.data_dir()
