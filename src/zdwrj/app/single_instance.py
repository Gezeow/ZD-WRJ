"""Windows 命名互斥量实现的单实例限制。

安装包的 `AppMutex` 使用同名互斥量判断软件是否在运行，因此这里的名字必须与
`installer/zdwrj.iss` 中的 `AppMutex` 完全一致。
"""

from __future__ import annotations

import ctypes
import logging
import sys
from threading import Lock

_logger = logging.getLogger(__name__)

DEFAULT_MUTEX_NAME = "ZDWRJ_SingleInstance"
_ERROR_ALREADY_EXISTS = 183

_handle: int | None = None
_lock = Lock()


def _kernel32() -> ctypes.WinDLL:
    """返回配置好参数类型的 kernel32。"""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def acquire_single_instance(name: str = DEFAULT_MUTEX_NAME) -> bool:
    """尝试获取名为 name 的 Windows 命名互斥量，返回是否允许本实例继续运行。

    首次获取返回 True；已存在另一个实例（或本进程已获取过）返回 False。
    创建互斥量失败时记录日志并返回 True（不阻止软件启动）。非 Windows 平台
    不限制多实例，直接返回 True。
    """
    global _handle
    if sys.platform != "win32":
        _logger.debug("single_instance_unsupported 非 Windows 平台不限制多实例", extra={"data": {
            "name": name,
        }})
        return True
    with _lock:
        if _handle is not None:
            return False
        try:
            kernel32 = _kernel32()
            handle = kernel32.CreateMutexW(None, False, name)
            last_error = ctypes.get_last_error()
        except (AttributeError, OSError):
            _logger.exception("single_instance_create_failed 创建单实例互斥量失败，继续启动")
            return True
        if not handle:
            _logger.error("single_instance_create_failed 创建单实例互斥量失败，继续启动", extra={"data": {
                "name": name, "error": ctypes.get_last_error(),  # type: ignore[attr-defined]
            }})
            return True
        if last_error == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            _logger.info("single_instance_exists 已有实例在运行", extra={"data": {"name": name}})
            return False
        _handle = int(handle)
        _logger.debug("single_instance_acquired 已获取单实例互斥量", extra={"data": {"name": name}})
        return True


def release_single_instance() -> None:
    """释放本进程获取的单实例互斥量；未获取或重复调用时直接返回。

    进程正常退出时操作系统也会释放命名互斥量，界面退出路径应显式调用本函数。
    """
    global _handle
    if sys.platform != "win32":
        return
    with _lock:
        handle, _handle = _handle, None
        if handle is None:
            return
        try:
            _kernel32().CloseHandle(ctypes.c_void_p(handle))
        except (AttributeError, OSError):
            _logger.exception("single_instance_release_failed 释放单实例互斥量失败")
        else:
            _logger.debug("single_instance_released 已释放单实例互斥量")
