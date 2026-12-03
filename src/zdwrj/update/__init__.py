"""软件更新：检查新版本、下载并启动安装向导。

v0.1 的更新方式是在安装向导中由用户确认安装（非静默）。检查更新走 GitHub
Release 的下载地址（`latest.json`），不调用 GitHub 接口，避免公司网络共用
出口时被限流；Windows 上使用系统证书库与系统代理设置。
"""

from .checker import LATEST_URL, UpdateInfo, check_for_update
from .errors import UpdateCheckError
from .installer import download_installer, launch_installer
from .versioning import is_newer, parse_version

__all__ = [
    "LATEST_URL",
    "UpdateCheckError",
    "UpdateInfo",
    "check_for_update",
    "download_installer",
    "is_newer",
    "launch_installer",
    "parse_version",
]
