"""MAVLink 2 编解码及帧类型识别。"""

from collections.abc import Callable
from typing import Protocol

from pymavlink.dialects.v20 import ardupilotmega

BULK_PAYLOAD_TYPES = {"FILE_TRANSFER_PROTOCOL", "LOG_DATA"}
GCS_SYSID = 255
GCS_COMPID = 190


class Codec(Protocol):
    """单条连接的编解码协议，由 I/O 线程使用。"""

    @property
    def mav(self) -> ardupilotmega.MAVLink:
        """返回用于封装和发送消息的 MAVLink 对象。"""
        ...

    def parse(self, data: bytes) -> list[ardupilotmega.MAVLink_message]:
        """接收原始字节 data，返回本次解析出的消息。"""
        ...


class _Sink:
    def __init__(self, sink: Callable[[bytes], None]) -> None:
        self._sink = sink

    def write(self, data: bytes | bytearray) -> None:
        self._sink(bytes(data))


class MavCodec:
    """用 ArduPilotMega 方言编解码，生成的原始帧通过 sink 发送。"""

    def __init__(self, sink: Callable[[bytes], None]) -> None:
        self.mav = ardupilotmega.MAVLink(_Sink(sink), srcSystem=GCS_SYSID, srcComponent=GCS_COMPID)
        self.mav.robust_parsing = True

    def parse(self, data: bytes) -> list[ardupilotmega.MAVLink_message]:
        """追加原始字节 data，返回完整消息。坏数据以 BAD_DATA 消息返回。"""
        return self.mav.parse_buffer(data) or []


def _frame_type(frame: bytes) -> str | None:
    # MAVLink 2 消息 ID 在帧头的偏移 7 至 9，MAVLink 1 在偏移 5。
    if len(frame) >= 10 and frame[0] == 0xFD:
        message_id = int.from_bytes(frame[7:10], "little")
    elif len(frame) >= 6 and frame[0] == 0xFE:
        message_id = frame[5]
    else:
        return None
    message_type = ardupilotmega.mavlink_map.get(message_id)
    return message_type.msgname if message_type is not None else None
