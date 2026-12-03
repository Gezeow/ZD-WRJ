"""Windows 的本地设备、系统和进程信息采集。"""

from __future__ import annotations

import ctypes
import json
import locale
import os
import subprocess
from ctypes import wintypes
from logging import getLogger
from pathlib import Path
from time import monotonic

from ..link.cancel import CancelToken

_logger = getLogger(__name__)
_POLL_S = 0.05

_SERIAL_DRIVERS = r"""
$ports = @(Get-CimInstance Win32_PnPSignedDriver -Filter "DeviceClass = 'PORTS'" | ForEach-Object {
    [pscustomobject]@{
        device = $_.DeviceName
        device_id = $_.DeviceID
        name = if ($_.DriverName) { $_.DriverName } else { $_.InfName }
        version = $_.DriverVersion
        provider = $_.DriverProviderName
        hardware_ids = @($_.HardWareID | Where-Object { $_ })
    }
})
ConvertTo-Json -InputObject $ports -Depth 4 -Compress
"""

_NETWORK_ADAPTERS = r"""
$ssids = @{}
$wifiError = $null
try {
    $network = [Windows.Networking.Connectivity.NetworkInformation,Windows,ContentType=WindowsRuntime]
    foreach ($profile in $network::GetConnectionProfiles()) {
        if ($profile.IsWlanConnectionProfile -and $profile.NetworkAdapter) {
            $ssid = $profile.WlanConnectionProfileDetails.GetConnectedSsid()
            if ($ssid) { $ssids[$profile.NetworkAdapter.NetworkAdapterId.ToString()] = $ssid }
        }
    }
} catch { $wifiError = $_.Exception.Message }
$adapters = [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()
$result = @(foreach ($adapter in $adapters) {
    $interfaceType = [string]$adapter.NetworkInterfaceType
    $kind = if ($interfaceType -eq 'Wireless80211') {
        'wireless'
    } elseif ($interfaceType -in @('Ethernet', 'Ethernet3Megabit', 'FastEthernetT', 'FastEthernetFx', 'GigabitEthernet')) {
        'wired'
    } else { 'other' }
    $rate = $adapter.Speed
    if ($rate -le 0) { $rate = $null }
    $guid = $adapter.Id.Trim('{}')
    $item = [ordered]@{
        name = $adapter.Name
        description = $adapter.Description
        type = $kind
        status = [string]$adapter.OperationalStatus
        speed_bps = $rate
        ipv4 = @()
        default_gateway = $null
        wifi_name = $ssids[$guid]
    }
    try {
        $configuration = $adapter.GetIPProperties()
        $item.ipv4 = @($configuration.UnicastAddresses |
            Where-Object { $_.Address.AddressFamily -eq 'InterNetwork' } | ForEach-Object {
                [pscustomobject]@{address = $_.Address.ToString(); prefix_length = $_.PrefixLength}
            })
        $gateway = $configuration.GatewayAddresses |
            Where-Object { $_.Address.AddressFamily -eq 'InterNetwork' } | Select-Object -First 1
        if ($gateway) { $item.default_gateway = $gateway.Address.ToString() }
    } catch { $item['ip_error'] = $_.Exception.Message }
    if ($kind -eq 'wireless' -and $wifiError) { $item['wifi_error'] = $wifiError }
    [pscustomobject]$item
})
ConvertTo-Json -InputObject $result -Depth 5 -Compress
"""


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.DWORD),
        ("load", wintypes.DWORD),
        *((name, ctypes.c_uint64) for name in (
            "total_phys", "available_phys", "total_page", "available_page", "total_virtual", "available_virtual",
            "available_extended_virtual",
        )),
    ]


class _MemoryCounters(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("page_fault_count", wintypes.DWORD),
        *((name, ctypes.c_size_t) for name in (
            "peak_working_set", "working_set", "peak_paged_pool", "paged_pool", "peak_nonpaged_pool", "nonpaged_pool",
            "pagefile", "peak_pagefile",
        )),
    ]


class _ProxyConfig(ctypes.Structure):
    _fields_ = [
        ("auto_detect", wintypes.BOOL),
        ("pac_url", ctypes.c_void_p),
        ("server", ctypes.c_void_p),
        ("bypass", ctypes.c_void_p),
    ]


def _kernel() -> ctypes.WinDLL:
    return ctypes.WinDLL("kernel32", use_last_error=True)


def windows_version() -> dict[str, object]:
    import sys
    import winreg

    version = sys.getwindowsversion()
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
        patch = winreg.QueryValueEx(key, "UBR")[0]
        try:
            release = winreg.QueryValueEx(key, "DisplayVersion")[0]
        except FileNotFoundError:
            _logger.debug("windows_display_version_missing 系统未提供显示版本", exc_info=True)
            release = None
    return {"version": f"{version.major}.{version.minor}", "build": version.build, "patch": patch, "release": release}


def windows_locale() -> dict[str, object]:
    kernel = _kernel()
    get_locale = kernel.GetUserDefaultLocaleName
    get_locale.argtypes = [wintypes.LPWSTR, ctypes.c_int]
    get_locale.restype = ctypes.c_int
    name = ctypes.create_unicode_buffer(85)
    if not get_locale(name, len(name)):
        raise ctypes.WinError(ctypes.get_last_error())
    get_language = kernel.GetUserDefaultUILanguage
    get_language.argtypes = []
    get_language.restype = wintypes.LANGID
    language = get_language()
    return {"locale": name.value, "ui_language": locale.windows_locale.get(language, f"0x{language:04x}")}


def display() -> dict[str, object]:
    user = ctypes.WinDLL("user32", use_last_error=True)
    set_context = user.SetThreadDpiAwarenessContext
    set_context.argtypes = [ctypes.c_void_p]
    set_context.restype = ctypes.c_void_p
    get_dpi = user.GetDpiForSystem
    get_dpi.argtypes = []
    get_dpi.restype = wintypes.UINT
    # 在采集线程临时使用 SYSTEM_AWARE，避免 DPI 虚拟化返回固定的 96。
    previous = set_context(ctypes.c_void_p(-2))
    if not previous:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        dpi = get_dpi()
        return {"dpi": dpi, "scale": dpi / 96}
    finally:
        set_context(previous)


def proxy() -> dict[str, object]:
    http = ctypes.WinDLL("winhttp", use_last_error=True)
    get_config = http.WinHttpGetIEProxyConfigForCurrentUser
    get_config.argtypes = [ctypes.POINTER(_ProxyConfig)]
    get_config.restype = wintypes.BOOL
    free = _kernel().GlobalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    config = _ProxyConfig()
    try:
        if not get_config(ctypes.byref(config)):
            error = ctypes.get_last_error()
            if error == 2:
                return {"auto_detect": None, "pac_url": None, "server": None, "bypass": None}
            raise ctypes.WinError(error)
        return {
            "auto_detect": bool(config.auto_detect),
            "pac_url": ctypes.wstring_at(config.pac_url) if config.pac_url else None,
            "server": ctypes.wstring_at(config.server) if config.server else None,
            "bypass": ctypes.wstring_at(config.bypass) if config.bypass else None,
        }
    finally:
        for pointer in (config.pac_url, config.server, config.bypass):
            if pointer:
                free(pointer)


def available_memory() -> dict[str, int]:
    memory = _MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    fetch = _kernel().GlobalMemoryStatusEx
    fetch.argtypes = [ctypes.POINTER(_MemoryStatus)]
    fetch.restype = wintypes.BOOL
    if not fetch(ctypes.byref(memory)):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"available_bytes": memory.available_phys, "total_bytes": memory.total_phys}


def process_memory() -> int:
    kernel = _kernel()
    current_process = kernel.GetCurrentProcess
    current_process.argtypes = []
    current_process.restype = wintypes.HANDLE
    fetch = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    fetch.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MemoryCounters), wintypes.DWORD]
    fetch.restype = wintypes.BOOL
    counters = _MemoryCounters()
    counters.size = ctypes.sizeof(counters)
    if not fetch(current_process(), ctypes.byref(counters), counters.size):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.working_set


def _powershell_json(script: str, deadline: float, cancel: CancelToken) -> list[dict[str, object]]:
    cancel.raise_if_cancelled()
    if monotonic() >= deadline:
        raise TimeoutError("Windows 环境查询超时")
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);\n" + script
    with subprocess.Popen(
        [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as process:
        try:
            while True:
                cancel.raise_if_cancelled()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Windows 环境查询超时")
                try:
                    output, errors = process.communicate(timeout=min(_POLL_S, remaining))
                    break
                except subprocess.TimeoutExpired:
                    # 每次短等待后检查总时限和取消令牌。
                    continue
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    if process.returncode != 0:
        raise OSError(f"Windows 环境查询失败（{process.returncode}）：{errors.decode('utf-8', 'replace').strip()}")
    value = json.loads(output.decode("utf-8-sig"))
    if not isinstance(value, list):
        raise ValueError("Windows 环境查询未返回列表")
    return value


def serial_drivers(deadline: float, cancel: CancelToken) -> list[dict[str, object]]:
    return _powershell_json(_SERIAL_DRIVERS, deadline, cancel)


def network_adapters(deadline: float, cancel: CancelToken) -> list[dict[str, object]]:
    return _powershell_json(_NETWORK_ADAPTERS, deadline, cancel)
