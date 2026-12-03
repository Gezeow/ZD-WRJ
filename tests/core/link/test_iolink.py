import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, Queue
from threading import Barrier, Event, Thread, current_thread
from time import monotonic
from unittest.mock import Mock

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.link.codec import MavCodec
from zdwrj.core.link.iolink import IoLink
from zdwrj.core.link.tlog import TlogWriter
from zdwrj.core.link.transport import SerialTransport, Transport, UdpTransport


class LoopbackTransport(Transport):
    def __init__(self, write_limit: int | None = None) -> None:
        super().__init__()
        self.incoming: Queue[bytes | Exception] = Queue()
        self.outgoing: list[bytes] = []
        self.reader_threads: set[str] = set()
        self.writer_threads: set[str] = set()
        self.ready = Event()
        self.closed = Event()
        self.close_calls = 0
        self.write_limit = write_limit

    def open(self) -> None:
        self.ready.set()

    def read(self, timeout: float) -> bytes:
        self.reader_threads.add(current_thread().name)
        try:
            item = self.incoming.get(timeout=timeout)
        except Empty:
            return b""
        if isinstance(item, Exception):
            raise item
        return item

    def write(self, data: bytes) -> int:
        self.writer_threads.add(current_thread().name)
        sent = len(data) if self.write_limit is None else min(len(data), self.write_limit)
        if sent:
            self.outgoing.append(data[:sent])
        return sent

    def close(self) -> None:
        self.close_calls += 1
        self.incoming.put(b"")
        self.closed.set()

    def describe(self) -> dict[str, object]:
        return {"type": "loopback"}


@pytest.fixture
def make_link() -> Iterator[Callable[..., IoLink]]:
    links: list[IoLink] = []

    def create(transport: Transport, **kwargs: object) -> IoLink:
        link = IoLink(transport, MavCodec, **kwargs)
        links.append(link)
        return link

    yield create
    for link in links:
        link.close(timeout=1.0)


def test_dispatches_per_type_on_io_thread_even_if_callback_fails(
    make_link: Callable[..., IoLink], pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = LoopbackTransport()
    link = make_link(transport, name="dispatch")
    types: list[str] = []
    heartbeats: list[int] = []
    owners: set[tuple[str, bool]] = set()
    done = Event()

    def fail(message: mav.MAVLink_message) -> None:
        raise RuntimeError("模拟订阅者异常")

    def collect(message: mav.MAVLink_message) -> None:
        thread = current_thread()
        owners.add((thread.name, thread.daemon))
        types.append(message.get_type())
        if len(types) == 2:
            done.set()

    link.subscribe(fail, "HEARTBEAT")
    link.subscribe(lambda message: heartbeats.append(message.get_seq()), "HEARTBEAT")
    link.subscribe(collect)
    removed = Mock()
    link.unsubscribe(link.subscribe(removed))
    link.start()
    status = mav.MAVLink_statustext_message(mav.MAV_SEVERITY_INFO, b"telemetry")
    transport.incoming.put(pack_frame(heartbeat, seq=4) + pack_frame(status, seq=5))
    assert done.wait(2.0)
    assert types == ["HEARTBEAT", "STATUSTEXT"]
    assert heartbeats == [4]
    assert owners == {("io-dispatch", True)}
    assert "模拟订阅者异常" in caplog.text
    assert link.stats()["errors"] == ["HEARTBEAT 订阅回调失败：模拟订阅者异常"]
    removed.assert_not_called()


def test_io_link_reuses_serial_transport_opened_before_start(
    make_link: Callable[..., IoLink], pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = LoopbackTransport()
    frame = pack_frame(heartbeat, sysid=42, seq=7)
    port = Mock(timeout=0.05, in_waiting=len(frame))
    port.read.side_effect = lambda amount: wire.read(port.timeout)
    port.write.side_effect = wire.write
    constructor = Mock(return_value=port)
    monkeypatch.setattr("zdwrj.core.link.transport.serial.Serial", constructor)

    transport = SerialTransport("COM11", 115200, "untouched")
    transport.open()
    port.open.assert_called_once()
    link = make_link(transport, name="handoff")
    received, sent = Event(), Event()
    incoming: list[mav.MAVLink_message] = []

    def receive(message: mav.MAVLink_message) -> None:
        incoming.append(message)
        received.set()

    def send(encoder: mav.MAVLink) -> None:
        encoder.send(heartbeat)
        sent.set()

    link.subscribe(receive, "HEARTBEAT")
    link.start()
    wire.incoming.put(frame)
    link.send(send)
    assert received.wait(2.0) and sent.wait(2.0)
    assert [(message.get_srcSystem(), message.get_seq()) for message in incoming] == [(42, 7)]
    outgoing, = MavCodec(lambda data: None).parse(wire.outgoing[0])
    assert outgoing.get_type() == "HEARTBEAT"
    assert wire.reader_threads == wire.writer_threads == {"io-handoff"}
    constructor.assert_called_once()
    port.open.assert_called_once()
    port.close.assert_not_called()
    link.close()
    port.close.assert_called_once()


def test_send_and_receive_record_complete_frames_and_skip_bulk_both_directions(
    tmp_path: Path, make_link: Callable[..., IoLink], pack_frame: Callable[..., bytes],
    heartbeat: mav.MAVLink_message, bulk_messages: tuple[mav.MAVLink_message, mav.MAVLink_message],
    replay_tlog: Callable,
) -> None:
    path = tmp_path / "link.tlog"
    writer = TlogWriter(path)
    transport = LoopbackTransport()
    link = make_link(transport, tlog=writer, name="record")
    send_done, receive_done = Event(), Event()
    operation_threads: set[str] = set()

    def send_messages(encoder: mav.MAVLink) -> None:
        operation_threads.add(current_thread().name)
        encoder.send(heartbeat)
        encoder.send(bulk_messages[0], force_mavlink1=True)
        encoder.send(bulk_messages[1])
        send_done.set()

    try:
        incoming = [pack_frame(heartbeat, seq=3)] + [
            pack_frame(message, seq=index) for index, message in enumerate(bulk_messages, 4)
        ]
        link.subscribe(lambda message: receive_done.set(), "FILE_TRANSFER_PROTOCOL")
        link.start()
        link.send(send_messages)
        assert send_done.wait(2.0)
        noise = b"\x00\x01\x02"
        transport.incoming.put(noise + b"".join(incoming))
        assert receive_done.wait(2.0)
        link.close()

        assert operation_threads == transport.reader_threads == transport.writer_threads == {"io-record"}
        stats = link.stats()
        assert stats["rx_bytes"] == len(noise) + sum(map(len, incoming))
        assert stats["bad_bytes"] == len(noise)
        assert stats["tx_bytes"] == sum(map(len, transport.outgoing))
        assert stats["counts"] == {"HEARTBEAT": 1, "LOG_DATA": 1, "FILE_TRANSFER_PROTOCOL": 1}
        recorded = replay_tlog(path)
        assert [message.get_type() for message in recorded] == ["HEARTBEAT", "HEARTBEAT"]
        assert [message.get_srcSystem() for message in recorded] == [255, 1]
        assert writer.summary()["frames"] == 2
        assert writer.summary()["skipped_by_type"] == {
            "LOG_DATA": {"frames": 2, "bytes": len(incoming[1]) + len(transport.outgoing[1])},
            "FILE_TRANSFER_PROTOCOL": {"frames": 2, "bytes": len(incoming[2]) + len(transport.outgoing[2])},
        }
    finally:
        link.close()
        writer.close()


def test_wait_for_returns_none_on_timeout_and_cancellation(
    make_link: Callable[..., IoLink], monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = make_link(LoopbackTransport())
    link.start()
    assert link.wait_for("HEARTBEAT", 0.05) is None

    registered = Event()
    original = link.subscribe

    def subscribe(callback: Callable, kind: str | None = None) -> int:
        sub_id = original(callback, kind)
        registered.set()
        return sub_id

    monkeypatch.setattr(link, "subscribe", subscribe)
    cancel = CancelToken()
    results: list[mav.MAVLink_message | None] = []
    waiter = Thread(target=lambda: results.append(link.wait_for("HEARTBEAT", 5.0, cancel=cancel)), daemon=True)
    waiter.start()
    assert registered.wait(2.0)
    cancel.cancel("停止等待")
    waiter.join(1.0)
    assert results == [None]


def test_wait_for_predicate_runs_in_caller_while_io_keeps_dispatching(
    make_link: Callable[..., IoLink], pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = LoopbackTransport()
    link = make_link(transport)
    dispatched, registered, checking, release = (Event() for _ in range(4))
    link.subscribe(lambda message: dispatched.set(), "STATUSTEXT")
    original = link.subscribe

    def subscribe(callback: Callable, kind: str | None = None) -> int:
        sub_id = original(callback, kind)
        registered.set()
        return sub_id

    monkeypatch.setattr(link, "subscribe", subscribe)
    predicate_threads: list[str] = []
    result: list[mav.MAVLink_message | None] = []

    def predicate(message: mav.MAVLink_message) -> bool:
        predicate_threads.append(current_thread().name)
        checking.set()
        release.wait(2.0)
        return message.get_seq() == 9

    caller = Thread(
        target=lambda: result.append(link.wait_for("HEARTBEAT", 4.0, predicate)),
        name="test-waiter", daemon=True,
    )
    link.start()
    caller.start()
    try:
        assert registered.wait(2.0)
        transport.incoming.put(pack_frame(heartbeat, seq=7))
        assert checking.wait(2.0)
        status = mav.MAVLink_statustext_message(mav.MAV_SEVERITY_INFO, b"continue")
        transport.incoming.put(pack_frame(status, seq=8) + pack_frame(heartbeat, seq=9))
        assert dispatched.wait(1.0)
    finally:
        release.set()
        caller.join(2.0)
    assert len(result) == 1 and result[0] is not None and result[0].get_seq() == 9
    assert predicate_threads == ["test-waiter", "test-waiter"]


def test_close_only_cancels_its_own_child_token(make_link: Callable[..., IoLink]) -> None:
    parent = CancelToken()
    first_transport, second_transport = LoopbackTransport(), LoopbackTransport()
    first = make_link(first_transport, cancel=parent, name="first")
    second = make_link(second_transport, cancel=parent, name="second")
    first.start()
    second.start()
    assert first_transport.ready.wait(2.0) and second_transport.ready.wait(2.0)
    first.close()
    assert first_transport.closed.is_set()
    assert not parent.cancelled and second.alive
    parent.cancel("关闭本次诊断")
    assert second_transport.closed.wait(2.0)
    assert not second.alive


def test_stats_tracks_gaps_wraparound_restart_and_bad_byte_sample(
    make_link: Callable[..., IoLink], pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
) -> None:
    transport = LoopbackTransport()
    link = make_link(transport)
    done = Event()
    sequences: list[int] = []

    def collect(message: mav.MAVLink_message) -> None:
        sequences.append(message.get_seq())
        if len(sequences) == 6:
            done.set()

    link.subscribe(collect, "HEARTBEAT")
    link.start()
    noise = bytes(range(70))
    frames = [pack_frame(heartbeat, seq=seq) for seq in (253, 1, 129, 130)] + [
        pack_frame(heartbeat, compid=2, seq=seq) for seq in (255, 0)
    ]
    data = noise + b"".join(frames)
    transport.incoming.put(data)
    assert done.wait(2.0)
    link.close()

    stats = link.stats()
    assert set(stats) == {
        "duration_s", "rx_bytes", "tx_bytes", "bad_bytes", "bad_sample_hex", "rates_hz", "counts",
        "seq_gaps", "seq_gaps_by_source", "drop_rate", "heartbeat_interval_max_s",
        "heartbeat_interval_mean_s", "errors",
    }
    assert stats["rx_bytes"] == len(data)
    assert stats["bad_bytes"] == len(noise)
    assert stats["bad_sample_hex"] == noise[:64].hex()
    assert stats["seq_gaps"] == 3
    assert stats["seq_gaps_by_source"] == {"1:1": 3, "1:2": 0}
    assert json.loads(json.dumps(stats, allow_nan=False)) == stats
    assert stats["drop_rate"] == pytest.approx(3 / 9)
    assert stats["counts"] == {"HEARTBEAT": 6}
    assert stats["rates_hz"]["HEARTBEAT"] == pytest.approx(6 / stats["duration_s"])
    stats["counts"]["HEARTBEAT"] = 0
    assert link.stats()["counts"] == {"HEARTBEAT": 6}


def test_read_failure_is_fatal_and_closes_transport(
    make_link: Callable[..., IoLink], caplog: pytest.LogCaptureFixture,
) -> None:
    transport = LoopbackTransport()
    link = make_link(transport)
    error = OSError("模拟拔线")
    link.start()
    transport.incoming.put(error)
    assert transport.closed.wait(2.0)
    assert not link.alive
    assert link.fatal_error is error
    assert "模拟拔线" in caplog.text
    assert link.stats()["errors"] == ["I/O 线程退出：模拟拔线"]


@pytest.mark.parametrize("real_udp", [False, True])
def test_zero_writes_only_log_at_first_and_every_hundred(
    make_link: Callable[..., IoLink], tmp_path: Path, heartbeat: mav.MAVLink_message,
    caplog: pytest.LogCaptureFixture, real_udp: bool,
) -> None:
    transport = UdpTransport("127.0.0.1", 0) if real_udp else LoopbackTransport(write_limit=0)
    writer = TlogWriter(tmp_path / "no-peer.tlog")
    link = make_link(transport, tlog=writer)
    done = Event()

    def send_all(encoder: mav.MAVLink) -> None:
        for _ in range(201):
            encoder.send(heartbeat)
        done.set()

    try:
        link.start()
        link.send(send_all)
        assert done.wait(3.0)
        link.close()
        assert link.stats()["tx_bytes"] == 0
        assert link.stats()["errors"] == []
        assert writer.summary()["frames"] == writer.summary()["skipped_frames"] == 0
        dropped_logs = [record.message for record in caplog.records if "累计" in record.message]
        assert len(dropped_logs) == 3
        assert [msg.split("累计 ")[1] for msg in dropped_logs] == ["1 次", "100 次", "200 次"]
        if real_udp:
            assert all("UDP 尚无 peer" in record for record in dropped_logs)
    finally:
        link.close()
        writer.close()


def test_partial_write_counts_only_accepted_bytes_and_stays_out_of_tlog(
    make_link: Callable[..., IoLink], tmp_path: Path, heartbeat: mav.MAVLink_message,
) -> None:
    transport = LoopbackTransport(write_limit=5)
    writer = TlogWriter(tmp_path / "partial.tlog")
    link = make_link(transport, tlog=writer)
    done = Event()

    def send(encoder: mav.MAVLink) -> None:
        encoder.send(heartbeat)
        done.set()

    try:
        link.start()
        link.send(send)
        assert done.wait(2.0)
        link.close()
        assert link.stats()["tx_bytes"] == 5
        assert writer.summary()["frames"] == 0
    finally:
        link.close()
        writer.close()


def test_codec_sink_cannot_access_transport_from_another_thread() -> None:
    transport = LoopbackTransport()
    sinks: list[Callable[[bytes], None]] = []
    ready = Event()

    def factory(sink: Callable[[bytes], None]) -> MavCodec:
        sinks.append(sink)
        ready.set()
        return MavCodec(sink)

    link = IoLink(transport, factory)
    try:
        link.start()
        assert ready.wait(2.0)
        with pytest.raises(RuntimeError, match="只有 I/O 线程"):
            sinks[0](b"misdirected")
        assert transport.writer_threads == set()
    finally:
        link.close()


def test_io_link_can_use_a_replacement_codec(
    pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
) -> None:
    class ReplacementCodec:
        mav = Mock()

        def parse(self, data: bytes) -> list[mav.MAVLink_message]:
            assert data == b"input"
            return MavCodec(lambda payload: None).parse(pack_frame(heartbeat))

    codec = ReplacementCodec()
    transport = LoopbackTransport()
    link = IoLink(transport, lambda sink: codec)
    received, sent = Event(), Event()
    seen: list[object] = []

    def send(encoder: mav.MAVLink) -> None:
        seen.append(encoder)
        sent.set()

    try:
        link.subscribe(lambda message: received.set(), "HEARTBEAT")
        link.start()
        link.send(send)
        transport.incoming.put(b"input")
        assert sent.wait(2.0) and received.wait(2.0)
        assert seen == [codec.mav]
    finally:
        link.close()


def test_concurrent_send_and_subscription_updates_finish_on_one_io_thread(
    make_link: Callable[..., IoLink], heartbeat: mav.MAVLink_message,
) -> None:
    transport = LoopbackTransport()
    link = make_link(transport, name="stress")
    start = Barrier(10, timeout=3.0)
    count = 0
    done = Event()

    def send(encoder: mav.MAVLink) -> None:
        nonlocal count
        encoder.send(heartbeat)
        count += 1
        if count == 100:
            done.set()

    def producer() -> None:
        start.wait()
        for _ in range(10):
            sub_id = link.subscribe(lambda message: None, "HEARTBEAT")
            link.send(send)
            link.unsubscribe(sub_id)

    link.start()
    with ThreadPoolExecutor(max_workers=10) as workers:
        producers = [workers.submit(producer) for _ in range(10)]
        for producer_result in producers:
            producer_result.result(4.0)
    assert done.wait(3.0)
    link.close()
    assert len(transport.outgoing) == 100
    assert transport.writer_threads == {"io-stress"}
    assert link.stats()["errors"] == []
    ignored = Mock()
    link.send(ignored)
    link.close()
    ignored.assert_not_called()
    assert transport.close_calls == 1


def test_close_returns_with_stuck_read_and_calls_transport_close_once(
    make_link: Callable[..., IoLink], caplog: pytest.LogCaptureFixture,
) -> None:
    entered, release = Event(), Event()

    class StuckRead(LoopbackTransport):
        def read(self, timeout: float) -> bytes:
            entered.set()
            release.wait(8.0)
            return b""

    transport = StuckRead()
    recorder = Mock()
    link = make_link(transport, tlog=recorder)
    link.start()
    try:
        assert entered.wait(2.0)
        started = monotonic()
        link.close()
        assert monotonic() - started < 3.0
        assert transport.closed.is_set() and link.alive
        assert "I/O 线程尚未退出" in caplog.text
        link.close()
        assert transport.close_calls == 1
        recorder.flush.assert_called_once()
    finally:
        release.set()


def test_cleanup_continues_after_close_deadline_and_calls_each_operation_once(
    make_link: Callable[..., IoLink], caplog: pytest.LogCaptureFixture,
) -> None:
    closing, allow_close, flushing, allow_flush = (Event() for _ in range(4))
    order: list[str] = []

    class SlowClose(LoopbackTransport):
        def close(self) -> None:
            closing.set()
            allow_close.wait(5.0)
            order.append("close")
            super().close()

    def flush() -> None:
        flushing.set()
        allow_flush.wait(5.0)
        order.append("flush")

    transport = SlowClose()
    recorder = Mock(flush=Mock(side_effect=flush))
    link = make_link(transport, tlog=recorder)
    link.start()
    try:
        assert transport.ready.wait(2.0)
        started = monotonic()
        link.close(timeout=0.1)
        assert monotonic() - started < 0.75
        assert closing.wait(1.0) and not flushing.is_set()
        assert "后台继续清理" in caplog.text
        allow_close.set()
        assert flushing.wait(2.0)
        link.close(timeout=0.03)
        assert order == ["close"]
    finally:
        allow_close.set()
        allow_flush.set()
        link.close()
    assert order == ["close", "flush"]
    assert transport.close_calls == 1
    recorder.flush.assert_called_once()


def test_cleanup_proceeds_to_flush_even_if_transport_close_raises(
    make_link: Callable[..., IoLink], caplog: pytest.LogCaptureFixture,
) -> None:
    class CloseFailure(LoopbackTransport):
        def close(self) -> None:
            super().close()
            raise OSError("模拟关闭异常")

    transport = CloseFailure()
    recorder = Mock(flush=Mock(side_effect=OSError("模拟刷新异常")))
    link = make_link(transport, tlog=recorder)
    link.start()
    link.close()
    recorder.flush.assert_called_once()
    assert "模拟关闭异常" in caplog.text
    assert "模拟刷新异常" in caplog.text


def test_subscription_can_request_close_without_joining_its_io_thread(
    make_link: Callable[..., IoLink], pack_frame: Callable[..., bytes], heartbeat: mav.MAVLink_message,
) -> None:
    transport = LoopbackTransport()
    link = make_link(transport)
    returned = Event()

    def close_from_callback(message: mav.MAVLink_message) -> None:
        link.close()
        returned.set()

    link.subscribe(close_from_callback, "HEARTBEAT")
    link.start()
    transport.incoming.put(pack_frame(heartbeat))
    assert returned.wait(2.0)
    assert transport.closed.wait(2.0)
    assert not link.alive
    assert link.stats()["errors"] == []


def test_close_during_open_does_not_leave_late_open_transport_running(
    make_link: Callable[..., IoLink],
) -> None:
    opening, allow_open = Event(), Event()

    class SlowOpen(LoopbackTransport):
        def open(self) -> None:
            opening.set()
            allow_open.wait(5.0)
            super().open()

    transport = SlowOpen()
    link = make_link(transport)
    link.start()
    try:
        assert opening.wait(2.0)
        link.close(timeout=0.05)
        assert not transport.closed.is_set()
    finally:
        allow_open.set()
        link.close()
    assert transport.ready.is_set() and transport.closed.is_set()
    assert transport.reader_threads == set()
    assert transport.close_calls == 1
