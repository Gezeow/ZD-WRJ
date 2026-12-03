from collections.abc import Callable, Iterator

import pytest
from _loopback import ScriptedTransport
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.link.connection import Connection
from zdwrj.core.link.discovery import Endpoint, ProbeResult
from zdwrj.core.link.transport import PortInfo

VEHICLE_SYSID = 42
VEHICLE_COMPID = 17
VEHICLE_USB = Endpoint("usb", "COM1", 115200, "assert", PortInfo("COM1", 0x26AC, 0x0010, "3DR", "FC", None, None))


@pytest.fixture
def pack_frame() -> Callable[..., bytes]:
    def pack(
        message: mav.MAVLink_message,
        sysid: int = 1,
        compid: int = 1,
        seq: int = 0,
        v1: bool = False,
    ) -> bytes:
        encoder = mav.MAVLink(None, srcSystem=sysid, srcComponent=compid)
        encoder.seq = seq
        return bytes(message.pack(encoder, force_mavlink1=v1))

    return pack


@pytest.fixture
def heartbeat() -> mav.MAVLink_heartbeat_message:
    return mav.MAVLink_heartbeat_message(mav.MAV_TYPE_QUADROTOR, mav.MAV_AUTOPILOT_ARDUPILOTMEGA, 0, 0, 0, 3)


@pytest.fixture
def pack_vehicle(pack_frame) -> Callable[[mav.MAVLink_message], bytes]:
    def pack(message: mav.MAVLink_message) -> bytes:
        return pack_frame(message, sysid=VEHICLE_SYSID, compid=VEHICLE_COMPID)

    return pack


@pytest.fixture
def open_vehicle(heartbeat) -> Iterator[Callable[..., tuple[Connection, ScriptedTransport]]]:
    connections: list[Connection] = []

    def connect(
        *, armed: bool = False, autopilot: int | None = None, endpoint: Endpoint = VEHICLE_USB,
        transport: ScriptedTransport | None = None,
        respond: Callable[[mav.MAVLink_message], bytes | None] | None = None, cancel: CancelToken | None = None,
    ) -> tuple[Connection, ScriptedTransport]:
        wire = transport if transport is not None else ScriptedTransport(respond)
        wire.open()
        fields = heartbeat.to_dict()
        if autopilot is not None:
            fields["autopilot"] = autopilot
        if armed:
            fields["base_mode"] |= mav.MAV_MODE_FLAG_SAFETY_ARMED
        result = ProbeResult(endpoint, True, 0.01, fields, VEHICLE_SYSID, VEHICLE_COMPID, transport=wire)
        conn = Connection.open(result, None, cancel)
        connections.append(conn)
        return conn, wire

    yield connect
    for conn in connections:
        conn.close(timeout=1.0)
