import socket
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import serial

from zdwrj.core.link import transport as module
from zdwrj.core.link.transport import PortInfo, SerialTransport, TcpTransport, UdpTransport, list_serial_ports


@pytest.fixture
def io_worker() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="io-transport-test") as worker:
        yield worker


def test_port_enumeration_copies_fields_into_immutable_port_info(monkeypatch: pytest.MonkeyPatch) -> None:
    info = PortInfo("COM11", 0x1209, 0x5740, "厂商", "测试串口", "串号", "硬件号")
    raw = SimpleNamespace(
        device=info.device, vid=info.vid, pid=info.pid, manufacturer=info.manufacturer,
        description=info.description, serial_number=info.serial_number, hwid=info.hwid,
    )
    monkeypatch.setattr(module.list_ports, "comports", lambda: [raw])
    ports = list_serial_ports()
    assert ports == [info]
    with pytest.raises(FrozenInstanceError):
        setattr(ports[0], "device", "COM12")


@pytest.mark.parametrize(("mode", "dtr", "rts"), [("untouched", False, False), ("assert", True, True)])
def test_serial_sets_dtr_rts_before_open(
    monkeypatch: pytest.MonkeyPatch, mode: str, dtr: bool, rts: bool,
) -> None:
    port = Mock(dtr=True, rts=True)
    states: list[tuple[bool, bool]] = []
    port.open.side_effect = lambda: states.append((port.dtr, port.rts))
    constructor = Mock(return_value=port)
    monkeypatch.setattr(module.serial, "Serial", constructor)

    transport = SerialTransport("COM11", 115200, mode)
    transport.open()
    assert constructor.call_args.kwargs["port"] is None
    assert constructor.call_args.kwargs["write_timeout"] == 0.1
    assert port.port == "COM11"
    assert states == [(dtr, rts)]
    assert (port.dtr, port.rts) == (dtr, rts)
    transport.close()
    transport.close()
    port.close.assert_called_once()


def test_serial_rejects_invalid_dtr_mode() -> None:
    with pytest.raises(ValueError, match="DTR"):
        SerialTransport("COM11", 115200, "automatic")


def test_serial_returns_actual_accepted_bytes_and_logs_failure(
    monkeypatch: pytest.MonkeyPatch, io_worker: ThreadPoolExecutor, caplog: pytest.LogCaptureFixture,
) -> None:
    port = Mock(in_waiting=2, timeout=0.05)
    port.read.return_value = b"ok"
    port.write.side_effect = [2, serial.SerialException("模拟串口写入失败")]
    monkeypatch.setattr(module.serial, "Serial", Mock(return_value=port))
    transport = SerialTransport("COM11", 115200, "untouched")
    try:
        transport.open()
        assert io_worker.submit(transport.read, 0.2).result(2) == b"ok"
        assert port.timeout == 0.1
        assert io_worker.submit(transport.write, b"two").result(2) == 2
        assert io_worker.submit(transport.write, b"no").result(2) == 0
        assert "模拟串口写入失败" in caplog.text
    finally:
        transport.close()


def test_tcp_loopback_transfers_data_and_reports_remote_close(io_worker: ThreadPoolExecutor) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(2)
        transport = TcpTransport(*server.getsockname())
        try:
            io_worker.submit(transport.open).result(3)
            remote, _ = server.accept()
            with remote:
                remote.settimeout(2)
                assert io_worker.submit(transport.read, 0.01).result(2) == b""
                remote.sendall(b"server")
                assert io_worker.submit(transport.read, 0.1).result(2) == b"server"
                assert io_worker.submit(transport.write, b"client").result(2) == 6
                assert remote.recv(32) == b"client"
            with pytest.raises(ConnectionError, match="对端已关闭"):
                io_worker.submit(transport.read, 0.1).result(2)
        finally:
            transport.close()
            transport.close()


def test_tcp_resolution_also_obeys_connect_timeout(
    monkeypatch: pytest.MonkeyPatch, io_worker: ThreadPoolExecutor,
) -> None:
    started = Event()
    release = Event()

    def slow_resolve(*args: object, **kwargs: object) -> list[object]:
        started.set()
        release.wait(2.0)
        return []

    monkeypatch.setattr(module.socket, "getaddrinfo", slow_resolve)
    transport = TcpTransport("host.example", 1, connect_timeout=0.05)
    try:
        start = io_worker.submit(transport.open)
        assert started.wait(1.0)
        with pytest.raises(TimeoutError):
            start.result(1.0)
        assert start.done()
    finally:
        release.set()
        transport.close()


def test_udp_replies_to_most_recent_peer_and_limits_no_peer_logs(
    io_worker: ThreadPoolExecutor, caplog: pytest.LogCaptureFixture,
) -> None:
    transport = UdpTransport("127.0.0.1", 0)

    def drop_before_peer() -> list[int]:
        return [transport.write(b"ignored") for _ in range(201)]

    try:
        io_worker.submit(transport.open).result(2)
        address = ("127.0.0.1", transport.describe()["bind_port"])
        assert io_worker.submit(drop_before_peer).result(2) == [0] * 201
        warnings = [record.message for record in caplog.records if "尚无 peer" in record.message]
        assert warnings == [f"UDP 尚无 peer，丢弃发送，累计 {count} 次" for count in (1, 100, 200)]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as first, socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM
        ) as second:
            for client, payload in [(first, b"first"), (second, b"second")]:
                client.bind(("127.0.0.1", 0))
                client.settimeout(2)
                client.sendto(payload, address)
                assert io_worker.submit(transport.read, 0.1).result(2) == payload
                assert transport.peer == client.getsockname()
                assert io_worker.submit(transport.write, b"reply").result(2) == 5
                assert client.recvfrom(32) == (b"reply", address)
    finally:
        transport.close()
        transport.close()
    assert transport.peer is None
