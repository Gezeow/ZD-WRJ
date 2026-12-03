"""从 GitHub Release 的 latest.json 检查新版本。"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from urllib.parse import urlparse

from ..core.link.cancel import CancelToken, Cancelled
from ._network import http_open
from .errors import UpdateCheckError
from .versioning import is_newer, parse_version

_logger = logging.getLogger(__name__)

# 走 Release 下载地址，不调用 GitHub 接口，避免公司网络共用出口时被限流。
LATEST_URL = "https://github.com/Gezeow/ZD-WRJ/releases/latest/download/latest.json"
_CHUNK_BYTES = 16_384
_MAX_MANIFEST_BYTES = 1_048_576
_SHA256_PATTERN = re.compile(r"[0-9a-fA-F]{64}")
_DEFAULT_MIN_DIRECT_UPGRADE = "0.1.0"


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    """一个可用的新版本及安装包信息。

    version 为新版本号；notes 为中文更新说明；installer 为安装包文件名；
    installer_url 为安装包下载地址；sha256 为 64 位十六进制校验值；size 为
    安装包字节数；min_direct_upgrade 为可直接升级的最低版本。
    """

    version: str
    notes: str
    installer: str
    installer_url: str
    sha256: str
    size: int
    min_direct_upgrade: str


def _validate_timeout(timeout: float) -> float:
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("网络超时必须是有限正数")
    return timeout


def _cancel_reason(cancel: CancelToken | None) -> str:
    reason = cancel.reason if cancel is not None else None
    return reason or "已取消"


def _check_cancel(cancel: CancelToken | None) -> None:
    if cancel is not None and cancel.cancelled:
        raise Cancelled(_cancel_reason(cancel))


def _read_manifest(url: str, timeout: float, cancel: CancelToken | None) -> tuple[int, bytes]:
    """分块读取更新清单并检查取消；返回 HTTP 状态码与响应正文。"""
    response = http_open(url, timeout, description="更新清单")
    status = int(getattr(response, "status", 200))
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            _check_cancel(cancel)
            chunk = response.read(_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_MANIFEST_BYTES:
                raise UpdateCheckError("更新清单过大，已停止检查")
            chunks.append(chunk)
    finally:
        try:
            response.close()
        except OSError:
            pass
    return status, b"".join(chunks)


def _required_text(payload: dict[str, object], name: str) -> str:
    value = payload.get(name)
    if value is None:
        raise UpdateCheckError(f"更新清单缺少字段：{name}")
    if not isinstance(value, str) or not value.strip():
        raise UpdateCheckError(f"更新清单字段 {name} 必须是非空字符串")
    return value.strip()


def _parse_manifest(payload: object) -> UpdateInfo:
    """校验 latest.json 的内容并转换为 UpdateInfo，格式错误抛出 UpdateCheckError。"""
    if not isinstance(payload, dict):
        raise UpdateCheckError("更新清单格式错误：根节点应为 JSON 对象")
    version = _required_text(payload, "version")
    try:
        parse_version(version)
    except ValueError as error:
        raise UpdateCheckError(f"更新清单的版本号无效：{version}") from error

    notes = payload.get("notes", "")
    if notes is None:
        notes = ""
    if not isinstance(notes, str):
        raise UpdateCheckError("更新清单字段 notes 必须是字符串")

    installer = _required_text(payload, "installer")
    installer_name = installer.replace("\\", "/").rsplit("/", maxsplit=1)[-1]
    if not installer_name or installer_name in (".", "..") or "\x00" in installer_name:
        raise UpdateCheckError("更新清单的安装包文件名无效")

    installer_url = _required_text(payload, "installer_url")
    parsed_url = urlparse(installer_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise UpdateCheckError("更新清单的 installer_url 必须是 http 或 https 地址")

    sha256 = _required_text(payload, "sha256")
    if _SHA256_PATTERN.fullmatch(sha256) is None:
        raise UpdateCheckError("更新清单的 sha256 必须是 64 位十六进制字符串")

    size = payload.get("size")
    if size is None:
        raise UpdateCheckError("更新清单缺少字段：size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise UpdateCheckError("更新清单的 size 必须是正整数（字节）")

    min_direct_upgrade = payload.get("min_direct_upgrade", _DEFAULT_MIN_DIRECT_UPGRADE)
    if min_direct_upgrade is None or min_direct_upgrade == "":
        min_direct_upgrade = _DEFAULT_MIN_DIRECT_UPGRADE
    if not isinstance(min_direct_upgrade, str):
        raise UpdateCheckError("更新清单的 min_direct_upgrade 必须是字符串")
    min_direct_upgrade = min_direct_upgrade.strip()
    try:
        parse_version(min_direct_upgrade)
    except ValueError as error:
        raise UpdateCheckError(f"更新清单的 min_direct_upgrade 无效：{min_direct_upgrade}") from error

    return UpdateInfo(
        version=version,
        notes=notes,
        installer=installer_name,
        installer_url=installer_url,
        sha256=sha256.lower(),
        size=size,
        min_direct_upgrade=min_direct_upgrade,
    )


def check_for_update(
    current: str,
    *,
    url: str = LATEST_URL,
    timeout: float = 10.0,
    cancel: CancelToken | None = None,
) -> UpdateInfo | None:
    """检查 url 指向的更新清单是否比 current 新。

    参数 current 为当前版本号；url 默认为 LATEST_URL；timeout 为网络超时秒数；
    cancel 为可选取消令牌。发现有更新返回 UpdateInfo，没有更新返回 None。
    网络错误、证书错误、清单格式错误抛出 UpdateCheckError（中文原因）；取消时
    抛出 Cancelled。全部结果写入结构化日志（事件名 update_check）。
    """
    timeout = _validate_timeout(timeout)
    started = monotonic()
    _check_cancel(cancel)
    data: dict[str, object] = {"url": url, "current_version": current, "timeout_s": timeout}
    try:
        status, body = _read_manifest(url, timeout, cancel)
        data["http_status"] = status
        if status != 200:
            raise UpdateCheckError(f"服务器返回 HTTP {status}（更新清单）")
        text = body.decode("utf-8-sig", errors="replace")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise UpdateCheckError(f"更新清单不是有效的 JSON：{error.msg}") from error
        info = _parse_manifest(payload)
        data["remote_version"] = info.version
        elapsed = monotonic() - started
        data["elapsed_s"] = elapsed
        if not is_newer(info.version, current):
            data["result"] = "up_to_date"
            _logger.info("update_check 当前已是最新版本（%s）", current, extra={"data": data})
            return None
        data["result"] = "update_available"
        data["installer"] = info.installer
        data["installer_size"] = info.size
        _logger.info("update_check 发现新版本 %s（当前 %s）", info.version, current, extra={"data": data})
        return info
    except Cancelled:
        data["result"] = "cancelled"
        data["elapsed_s"] = monotonic() - started
        _logger.info("update_check 检查更新已取消", extra={"data": data})
        raise
    except UpdateCheckError as error:
        data["result"] = "failed"
        data["error"] = str(error)
        data["elapsed_s"] = monotonic() - started
        _logger.warning("update_check 检查更新失败：%s", error, extra={"data": data})
        raise
    except Exception as error:
        data["result"] = "error"
        data["error"] = str(error)
        data["elapsed_s"] = monotonic() - started
        _logger.exception("update_check 检查更新出现未预期错误", extra={"data": data})
        raise UpdateCheckError(f"检查更新时发生错误：{error}") from error
