"""链路累计统计及线程安全的统计快照。"""

from collections import Counter, deque
from threading import Lock
from time import monotonic

from pymavlink.dialects.v20.ardupilotmega import MAVLink_message


class _LinkStats:
    def __init__(self) -> None:
        self._lock = Lock()
        self._started_at: float | None = None
        self._stopped_at: float | None = None
        self._rx_bytes = 0
        self._tx_bytes = 0
        self._bad_bytes = 0
        self._bad_sample = bytearray()
        self._counts: Counter[str] = Counter()
        self._last_seq: dict[tuple[int, int], int] = {}
        self._seq_gaps: dict[tuple[int, int], int] = {}
        self._last_heartbeat: dict[tuple[int, int], float] = {}
        self._heartbeat_sum = 0.0
        self._heartbeat_count = 0
        self._heartbeat_max: float | None = None
        self._errors: deque[str] = deque(maxlen=20)

    def start(self) -> None:
        with self._lock:
            self._started_at = monotonic()
            self._stopped_at = None

    def stop(self) -> None:
        with self._lock:
            self._stopped_at = monotonic()

    def receive(self, size: int) -> None:
        with self._lock:
            self._rx_bytes += size

    def transmit(self, size: int) -> None:
        with self._lock:
            self._tx_bytes += size

    def error(self, description: str) -> None:
        with self._lock:
            self._errors.append(description)

    def message(self, message: MAVLink_message, kind: str, frame: bytes, received_at: float) -> None:
        with self._lock:
            if kind == "BAD_DATA":
                self._bad_bytes += len(frame)
                self._bad_sample.extend(frame[:64 - len(self._bad_sample)])
                return

            self._counts[kind] += 1
            source = (message.get_srcSystem(), message.get_srcComponent())
            sequence = message.get_seq()
            previous = self._last_seq.get(source)
            self._last_seq[source] = sequence
            self._seq_gaps.setdefault(source, 0)
            if previous is not None:
                step = (sequence - previous) & 0xFF
                if 1 < step < 128:
                    self._seq_gaps[source] += step - 1

            if kind == "HEARTBEAT":
                self._heartbeat(source, received_at)

    def _heartbeat(self, source: tuple[int, int], received_at: float) -> None:
        previous = self._last_heartbeat.get(source)
        self._last_heartbeat[source] = received_at
        if previous is not None:
            interval = received_at - previous
            self._heartbeat_sum += interval
            self._heartbeat_count += 1
            if self._heartbeat_max is None or interval > self._heartbeat_max:
                self._heartbeat_max = interval

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            stopped_at = self._stopped_at if self._stopped_at is not None else monotonic()
            duration = stopped_at - self._started_at if self._started_at is not None else 0.0
            missing = sum(self._seq_gaps.values())
            expected = self._counts.total() + missing
            return {
                "duration_s": duration,
                "rx_bytes": self._rx_bytes,
                "tx_bytes": self._tx_bytes,
                "bad_bytes": self._bad_bytes,
                "bad_sample_hex": self._bad_sample.hex(),
                "rates_hz": {kind: count / duration for kind, count in self._counts.items()} if duration else {},
                "counts": dict(self._counts),
                "seq_gaps": missing,
                "seq_gaps_by_source": {
                    f"{sysid}:{compid}": gaps for (sysid, compid), gaps in self._seq_gaps.items()
                },
                "drop_rate": missing / expected if expected else 0.0,
                "heartbeat_interval_max_s": self._heartbeat_max,
                "heartbeat_interval_mean_s": (
                    self._heartbeat_sum / self._heartbeat_count if self._heartbeat_count else None
                ),
                "errors": list(self._errors),
            }
