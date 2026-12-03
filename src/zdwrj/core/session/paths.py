"""定位当前用户的数据目录。"""

import ctypes
import os
import sys
from pathlib import Path
from uuid import UUID

_LOCAL_APP_DATA = UUID("F1B32785-6FBA-4FCF-9D55-7B8E7F157091")
_DESKTOP = UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641")
_DATA_SUBDIRS = ("logs", "sessions", "cache/flightlogs", "db", "crash")
_RPC_E_CHANGED_MODE = 0x80010106


class _Guid(ctypes.Structure):
    _fields_ = [
        ("data1", ctypes.c_uint32),
        ("data2", ctypes.c_uint16),
        ("data3", ctypes.c_uint16),
        ("data4", ctypes.c_ubyte * 8),
    ]


def _known_folder(folder: UUID) -> Path:
    from ctypes import wintypes

    ole = ctypes.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole.CoInitializeEx.restype = ctypes.c_long
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
    shell = ctypes.WinDLL("shell32")
    get_folder = shell.SHGetKnownFolderPath
    get_folder.argtypes = [
        ctypes.POINTER(_Guid), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p),
    ]
    get_folder.restype = ctypes.c_long

    initialized = ole.CoInitializeEx(None, 2)
    if initialized < 0 and initialized & 0xFFFFFFFF != _RPC_E_CHANGED_MODE:
        raise OSError(f"COM 初始化失败（0x{initialized & 0xFFFFFFFF:08x}）")
    result = ctypes.c_void_p()
    try:
        guid = _Guid.from_buffer_copy(folder.bytes_le)
        status = get_folder(ctypes.byref(guid), 0, None, ctypes.byref(result))
        if status < 0 or not result.value:
            raise OSError(f"读取 Windows 已知文件夹失败（0x{status & 0xFFFFFFFF:08x}）")
        return Path(ctypes.wstring_at(result))
    finally:
        ole.CoTaskMemFree(result)
        if initialized >= 0:
            ole.CoUninitialize()


def _desktop_dir() -> Path:
    return _known_folder(_DESKTOP) if sys.platform == "win32" else Path.home() / "Desktop"


def data_dir() -> Path:
    """返回当前用户的数据目录并创建子目录。路径查询或创建失败时抛出 OSError。"""
    override = os.environ.get("ZDWRJ_DATA_DIR")
    if override:
        root = Path(override).expanduser().absolute()
    elif sys.platform == "win32":
        root = _known_folder(_LOCAL_APP_DATA) / "ZD-WRJ"
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".local/share"
        root = base / "ZD-WRJ"

    for subdir in _DATA_SUBDIRS:
        (root / subdir).mkdir(parents=True, exist_ok=True)
    return root
