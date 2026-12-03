"""区分已知飞控和 USB 串口桥的厂商号。"""

from collections.abc import Iterable
from threading import Lock
from typing import Literal

FLIGHT_CONTROLLER_VIDS = frozenset({0x26AC, 0x2DAE, 0x1209, 0x3162})
USB_SERIAL_BRIDGE_VIDS = frozenset({0x0403, 0x10C4, 0x1A86, 0x067B})

_extra_fc: set[int] = set()
_extra_bridges: set[int] = set()
_lock = Lock()


def add_known_vids(*, flight_controllers: Iterable[int] = (), serial_bridges: Iterable[int] = ()) -> None:
    """从设置追加飞控和串口桥的 USB 厂商号，应用于后续端点规划。"""
    controllers, bridges = set(flight_controllers), set(serial_bridges)
    if any(not 0 <= vid <= 0xFFFF for vid in controllers | bridges):
        raise ValueError("USB 厂商号必须在 0 到 65535 之间")
    with _lock:
        _extra_fc.update(controllers)
        _extra_bridges.update(bridges)


def classify_vid(vid: int | None) -> Literal["fc", "bridge", "unknown"]:
    """返回 USB 厂商号的类别。飞控条目优先于串口桥，空值属于未知类别。"""
    with _lock:
        if vid in FLIGHT_CONTROLLER_VIDS or vid in _extra_fc:
            return "fc"
        if vid in USB_SERIAL_BRIDGE_VIDS or vid in _extra_bridges:
            return "bridge"
    return "unknown"
