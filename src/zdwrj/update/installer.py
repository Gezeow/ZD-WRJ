"""安装包的分块下载、校验与启动安装向导。"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from time import monotonic

from ..core.link.cancel import CancelToken, Cancelled
from ._network import http_open
from .checker import UpdateInfo
from .errors import UpdateCheckError

_logger = logging.getLogger(__name__)

_CHUNK_BYTES = 65_536
_READ_TIMEOUT_S = 30.0
ProgressCallback = Callable[[int, int], None]


def _safe_installer_name(installer: str) -> str:
    """取安装包文件名，去掉可能带的路径；非法时抛出 UpdateCheckError。"""
    name = installer.replace("\\", "/").rsplit("/", maxsplit=1)[-1]
    if not name or name in (".", "..") or "\x00" in name:
        raise UpdateCheckError("更新清单的安装包文件名无效")
    return name


def _remove_temp(temp_path: Path) -> None:
    try:
        temp_path.unlink(missing_ok=True)
    except OSError:
        _logger.exception("update_download_temp_failed 删除临时文件失败", extra={"data": {
            "path": str(temp_path),
        }})


def download_installer(
    info: UpdateInfo,
    dest_dir: str | os.PathLike[str],
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
) -> Path:
    """把 info 指向的安装包下载到 dest_dir，校验大小与 SHA256 后返回文件路径。

    参数 info 为更新检查结果；dest_dir 为目标目录（不存在时创建）；progress 为
    可选回调，参数为（已下载字节数, 总字节数）；cancel 为可选取消令牌。
    下载先写入临时文件，校验通过后再改名为正式文件；大小或 SHA256 不符、网络
    错误时删除临时文件并抛出 UpdateCheckError；取消时删除临时文件并抛出 Cancelled。
    """
    started = monotonic()
    destination_root = Path(dest_dir)
    try:
        destination_root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise UpdateCheckError(f"无法创建下载目录：{error}") from error
    filename = _safe_installer_name(info.installer)
    final_path = destination_root / filename
    temp_path = destination_root / f".{filename}.part"
    data: dict[str, object] = {
        "installer": filename, "url": info.installer_url,
        "expected_size": info.size, "dest_dir": str(destination_root),
    }
    _logger.info("update_download 开始下载安装包：%s", filename, extra={"data": data})

    digest = hashlib.sha256()
    downloaded = 0
    try:
        if cancel is not None and cancel.cancelled:
            raise Cancelled(cancel.reason or "已取消")
        response = http_open(info.installer_url, _READ_TIMEOUT_S, description="安装包")
        try:
            with temp_path.open("wb") as target:
                while True:
                    if cancel is not None and cancel.cancelled:
                        raise Cancelled(cancel.reason or "已取消")
                    chunk = response.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    target.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    if downloaded > info.size:
                        raise UpdateCheckError(
                            f"安装包大小不符：期望 {info.size} 字节，服务器返回的数据更多"
                        )
                    if progress is not None:
                        try:
                            progress(downloaded, info.size)
                        except Exception:
                            # 进度回调属于界面代码，失败只记日志，不中断下载。
                            _logger.exception("update_download 进度回调失败", extra={"data": {
                                "downloaded": downloaded, "total": info.size,
                            }})
        finally:
            try:
                response.close()
            except OSError:
                pass
        if downloaded != info.size:
            raise UpdateCheckError(
                f"安装包大小不符：期望 {info.size} 字节，实际 {downloaded} 字节"
            )
        actual_sha256 = digest.hexdigest()
        if actual_sha256 != info.sha256.lower():
            raise UpdateCheckError(
                f"安装包 SHA256 校验失败：期望 {info.sha256.lower()}，实际 {actual_sha256}"
            )
        try:
            os.replace(temp_path, final_path)
        except OSError as error:
            raise UpdateCheckError(f"保存安装包失败：{error}") from error
    except Cancelled:
        _remove_temp(temp_path)
        data["result"] = "cancelled"
        data["elapsed_s"] = monotonic() - started
        data["downloaded"] = downloaded
        _logger.info("update_download 下载安装包已取消", extra={"data": data})
        raise
    except UpdateCheckError as error:
        _remove_temp(temp_path)
        data["result"] = "failed"
        data["error"] = str(error)
        data["elapsed_s"] = monotonic() - started
        data["downloaded"] = downloaded
        _logger.warning("update_download 安装包下载失败：%s", error, extra={"data": data})
        raise
    except OSError as error:
        _remove_temp(temp_path)
        data["result"] = "failed"
        data["error"] = str(error)
        data["elapsed_s"] = monotonic() - started
        data["downloaded"] = downloaded
        _logger.warning("update_download 安装包下载失败：%s", error, extra={"data": data})
        raise UpdateCheckError(f"下载安装包失败：{error}") from error
    except BaseException:
        _remove_temp(temp_path)
        raise

    data["result"] = "ok"
    data["elapsed_s"] = monotonic() - started
    data["downloaded"] = downloaded
    data["sha256"] = digest.hexdigest()
    data["path"] = str(final_path)
    _logger.info("update_download 安装包下载完成：%s", final_path.name, extra={"data": data})
    return final_path


def launch_installer(path: str | os.PathLike[str]) -> None:
    """以普通方式（非静默）启动安装包的安装向导，启动后立即返回。

    参数 path 为已下载并校验过的安装包路径。文件不存在或启动失败时抛出
    UpdateCheckError（中文原因）。调用方负责在启动后自行退出软件。
    """
    installer_path = Path(path)
    data = {"path": str(installer_path)}
    if not installer_path.is_file():
        _logger.warning("update_launch 安装包不存在：%s", installer_path, extra={"data": data})
        raise UpdateCheckError(f"安装包不存在：{installer_path}")
    _logger.info("update_launch 启动安装向导：%s", installer_path.name, extra={"data": data})
    try:
        if sys.platform == "win32":
            # Windows 上等同于在资源管理器中双击安装包，由系统弹出安装向导。
            os.startfile(str(installer_path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen([str(installer_path)])
    except OSError as error:
        _logger.warning("update_launch 启动安装向导失败：%s", error, extra={"data": {
            **data, "error": str(error),
        }})
        raise UpdateCheckError(f"启动安装向导失败：{error}") from error
