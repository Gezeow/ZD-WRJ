"""会话文件共用的路径校验及原子写入。"""

import json
import os
import posixpath
from datetime import datetime
from logging import getLogger
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import NamedTemporaryFile

_logger = getLogger(__name__)


def now_local() -> datetime:
    return datetime.now().astimezone()


def local_timestamp(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds")


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def relative_file(name: str) -> PurePosixPath:
    if not name or "\0" in name or ":" in name or PureWindowsPath(name).anchor:
        raise ValueError("需要有效的相对文件路径")
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute():
        raise ValueError("需要有效的相对文件路径")
    normalized = PurePosixPath(posixpath.normpath(path))
    if not normalized.parts or normalized.parts[0] == "..":
        raise ValueError("文件路径超出目录")
    return path


def rooted_file(root: Path, name: str) -> tuple[Path, PurePosixPath]:
    relative = relative_file(name)
    try:
        path = root.joinpath(*relative.parts).resolve()
    except RuntimeError as error:
        raise ValueError("无法解析文件路径") from error
    if path == root or not path.is_relative_to(root):
        raise ValueError("文件路径超出目录")
    return path, PurePosixPath(posixpath.normpath(relative))


def atomic_text(path: Path, text: str) -> None:
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=".zdwrj-", suffix=".tmp",
            encoding="utf-8", newline="\n", delete=False,
        ) as target:
            temporary = Path(target.name)
            target.write(text)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                _logger.exception("temporary_cleanup_failed 临时文件清理失败", extra={"data": {"path": temporary}})
