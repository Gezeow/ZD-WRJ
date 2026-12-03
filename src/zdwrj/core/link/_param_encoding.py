"""MAVLink 参数消息的四字节整数编码。"""

import struct
from math import isfinite

from pymavlink.dialects.v20 import ardupilotmega as mav

_INTEGER_LAYOUT = {
    mav.MAV_PARAM_TYPE_UINT8: (1, False),
    mav.MAV_PARAM_TYPE_INT8: (1, True),
    mav.MAV_PARAM_TYPE_UINT16: (2, False),
    mav.MAV_PARAM_TYPE_INT16: (2, True),
    mav.MAV_PARAM_TYPE_UINT32: (4, False),
    mav.MAV_PARAM_TYPE_INT32: (4, True),
}


def integer_wire_value(value: float, param_type: int) -> bytes | None:
    """将受支持的整数按小端置入四字节字段，其他参数类型返回 None。"""
    layout = _INTEGER_LAYOUT.get(param_type)
    if layout is None:
        return None
    width, signed = layout
    return int(value).to_bytes(width, "little", signed=signed).ljust(4, b"\0")


def decode_param_value(message: mav.MAVLink_param_value_message, *, bytewise: bool) -> float | int:
    """解码参数的飞控原值。非有限的数值编码或损坏的帧抛出 ValueError。"""
    layout = _INTEGER_LAYOUT.get(message.param_type)
    if layout is not None and bytewise:
        width, signed = layout
        # 直接读取原始帧。经 Python float 转换时，部分 NaN 的载荷位会变化。
        frame = message.get_msgbuf()
        if frame:
            payload_at = {0xFE: 6, 0xFD: 10}.get(frame[0])
            if payload_at is None or len(frame) < payload_at + 4 or frame[1] < 4:
                raise ValueError("参数帧缺少四字节数值")
            raw = frame[payload_at:payload_at + width]
        else:
            raw = struct.pack("<f", message.param_value)[:width]
        return int.from_bytes(raw, "little", signed=signed)

    value = float(message.param_value)
    if not isfinite(value):
        raise ValueError("参数数值不是有限数")
    return int(value) if layout is not None else value
