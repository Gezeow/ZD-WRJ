"""按 v0.1 的顺序采集并保存一次诊断所需的数据。"""

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, dataclass, replace
from logging import getLogger
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import Literal

from ..adapters.capability import apply_param_expectations, probe_capabilities
from ..adapters.live import record_telemetry
from ..link._identity import vehicle_info
from ..link.cancel import Cancelled, CancelToken
from ..link.connection import Connection
from ..link.discovery import DiscoveryResult, ProbeResult, discover, make_probe, plan_endpoints
from ..link.transport import list_serial_ports
from ..model.params import Param, apply_param_map
from ..model.snapshot import CapabilityItem, save_snapshot
from ..model.vehicle import VehicleInfo
from ..session.session import Session
from ._replies import CANCELLED_REASON
from .flightlogs import FlightLogListResult, list_flight_logs
from .identity import identify_airframe
from .params import fetch_params

_logger = getLogger(__name__)
_POLL_S = 0.05
_CAPABILITY_DURATION_S = 10.0
_TELEMETRY_DURATION_S = 15.0
_CANCEL_CLOSE_S = 2.0
_STEPS = {
    "discover": "发现飞机",
    "connect": "连接飞机",
    "identify": "识别飞机",
    "capability": "探测能力",
    "params": "读取参数",
    "telemetry": "录制遥测",
    "flightlog_list": "读取飞行日志列表",
    "save": "保存会话资料",
    "close": "关闭连接",
}
_STEP_INDEX = {step: index for index, step in enumerate(_STEPS)}
StepStatus = Literal["ok", "skipped", "failed"]
Progress = Callable[[str, float, str], None]


@dataclass(frozen=True, slots=True)
class StepResult:
    """单个采集步骤的状态、中文理由和耗时（秒）。"""

    status: StepStatus
    reason: str
    elapsed_s: float


@dataclass(frozen=True, slots=True)
class CollectionResult:
    """各采集步骤的状态、可用的飞机识别信息及会话目录。"""

    steps: dict[str, StepResult]
    vehicle: VehicleInfo | None
    session_dir: Path


class _Skipped(Exception):
    """当前步骤按业务条件停止或跳过。"""


class _Failed(Exception):
    """当前步骤未能完成，但调用方仍可使用部分结果。"""


def _interruptible[T](operation: Callable[[], T], cancel: CancelToken | None) -> T:
    if cancel is None:
        return operation()
    cancel.raise_if_cancelled()
    ready = Event()
    future: Future[T] = Future()

    def execute() -> None:
        try:
            cancel.raise_if_cancelled()
            future.set_result(operation())
        except Exception as error:
            future.set_exception(error)
            if cancel.cancelled and not isinstance(error, Cancelled):
                _logger.warning("collect_late_step_failed 取消后结束的采集操作失败", exc_info=error)
        finally:
            ready.set()

    Thread(target=execute, name="collection-wait", daemon=True).start()
    while not ready.wait(_POLL_S):
        cancel.raise_if_cancelled()
    cancel.raise_if_cancelled()
    return future.result()


class _Reporter:
    def __init__(self, session: Session, cancel: CancelToken | None, progress: Progress | None) -> None:
        self.session = session
        self.cancel = cancel
        self.callback = progress
        self.steps: dict[str, StepResult] = {}

    def progress(self, step: str, fraction: float, message: str) -> None:
        if self.callback is not None:
            total = (_STEP_INDEX[step] + min(1.0, max(0.0, fraction))) / len(_STEPS)
            try:
                self.callback(step, total, message)
            except Exception:
                _logger.exception("collect_progress_failed 采集进度回调失败", extra={"_zdwrj_session": self.session.dir})
                self.callback = None

    def _finish(
        self, step: str, status: StepStatus, reason: str, elapsed: float, *, detail: bool = False,
    ) -> None:
        self.steps[step] = StepResult(status, reason, elapsed)
        log = _logger.warning if status == "failed" else _logger.info
        log("collect_step %s：%s", _STEPS[step], reason, exc_info=detail, extra={
            "_zdwrj_session": self.session.dir,
            "data": {"step": step, "status": status, "reason": reason, "elapsed_s": elapsed},
        })
        self.progress(step, 1, reason)

    def skip(self, step: str, reason: str) -> None:
        self._finish(step, "skipped", reason, 0.0)

    def run(self, step: str, action: Callable[[], str], *, on_cancel: bool = False) -> bool:
        if not on_cancel and self.cancel is not None and self.cancel.cancelled:
            self.skip(step, CANCELLED_REASON)
            return False
        self.progress(step, 0, f"正在{_STEPS[step]}")
        started = monotonic()
        try:
            reason = action()
        except Cancelled:
            self._finish(step, "skipped", CANCELLED_REASON, monotonic() - started)
        except _Skipped as error:
            self._finish(step, "skipped", str(error), monotonic() - started)
        except _Failed as error:
            self._finish(step, "failed", str(error), monotonic() - started)
        except Exception as error:
            reason = f"{_STEPS[step]}失败：{error}"
            self._finish(step, "failed", reason, monotonic() - started, detail=True)
        else:
            self._finish(step, "ok", reason, monotonic() - started)
            return True
        return False


class _Collection:
    def __init__(
        self, session: Session, scan_unknown_ports: bool, cancel: CancelToken | None, progress: Progress | None,
    ) -> None:
        self.session = session
        self.scan_unknown_ports = scan_unknown_ports
        self.cancel = cancel
        self.report = _Reporter(session, cancel, progress)
        self.found: DiscoveryResult | None = None
        self.conn: Connection | None = None
        self.vehicle: VehicleInfo | None = None
        self.capability: dict[str, CapabilityItem] = {}
        self.params: dict[str, Param] = {}
        self.flightlogs: FlightLogListResult | None = None

    def run(self) -> CollectionResult:
        try:
            connected = self.report.run("discover", self._discover) and self.report.run("connect", self._connect)
            if connected:
                self.report.run("identify", self._identify)
                self.report.run("capability", self._capabilities)
                self.report.run("params", self._parameters)
                self.report.run("telemetry", self._telemetry)
                self.report.run("flightlog_list", self._log_list)
                self.report.run("save", self._save, on_cancel=True)
        finally:
            reason = CANCELLED_REASON if self.cancel is not None and self.cancel.cancelled else "未连接飞机"
            for step in _STEPS:
                if step != "close" and step not in self.report.steps:
                    self.report.skip(step, reason)
            if self.conn is None:
                self._release_probe()
                self.report.skip("close", reason)
            else:
                self.report.run("close", self._close, on_cancel=True)
        return CollectionResult(self.report.steps, self.vehicle, self.session.dir)

    def _discover(self) -> str:
        try:
            ports = _interruptible(list_serial_ports, self.cancel)
        except OSError:
            ports = []
            _logger.warning("collect_ports_unavailable 无法枚举串口，继续探测网络链路", exc_info=True,
                            extra={"_zdwrj_session": self.session.dir})
        endpoints = plan_endpoints(ports, scan_unknown_ports=self.scan_unknown_ports)
        self.found = discover(endpoints, make_probe(), cancel=self.cancel)
        if self.cancel is not None:
            self.cancel.raise_if_cancelled()
        if self.found.chosen is None:
            raise _Failed(self.found.reason)
        return self.found.reason

    def _chosen(self) -> ProbeResult:
        assert self.found is not None and self.found.chosen is not None
        return self.found.chosen

    def _connect(self) -> str:
        chosen = self._chosen()
        self.conn = Connection.open(chosen, self.session.open_tlog())
        assert chosen.sysid is not None and chosen.compid is not None and chosen.heartbeat is not None
        self.vehicle = vehicle_info(chosen.endpoint, chosen.sysid, chosen.compid, chosen.heartbeat, None)
        self.session.track_link(self.conn)
        return f"已连接 {chosen.endpoint.address}"

    def _identify(self) -> str:
        assert self.conn is not None
        self.vehicle = _interruptible(self.conn.identify, self.cancel)
        if self.conn.autopilot_version_raw is None:
            return "已根据心跳识别飞机，未收到固件版本"
        return "已识别飞机及固件版本"

    def _capabilities(self) -> str:
        assert self.conn is not None
        self.capability = probe_capabilities(self.conn, duration=_CAPABILITY_DURATION_S, cancel=self.cancel)
        if self.cancel is not None and self.cancel.cancelled:
            raise _Skipped(CANCELLED_REASON)
        return f"已生成 {len(self.capability)} 项能力结果"

    def _parameters(self) -> str:
        assert self.conn is not None and self.vehicle is not None

        def progress(received: int, total: int) -> None:
            self.report.progress("params", received / total if total else 0, f"已读取参数 {received}/{total}")

        result = fetch_params(self.conn, cancel=self.cancel, progress=progress)
        self.params = result.params
        if self.params and self.conn.vehicle_info is None:
            apply_param_map(self.params, self.vehicle.family)
        apply_param_expectations(self.capability, self.params, self.vehicle.family)
        self.vehicle = identify_airframe(self.vehicle, self.params)
        if result.skipped_reason:
            raise _Skipped(result.skipped_reason)
        if not result.total:
            raise _Failed("未收到飞机参数列表")
        if result.missing:
            raise _Failed(f"已读取 {len(self.params)} 项参数，仍缺少 {len(result.missing)} 个序号")
        return f"已读取 {len(self.params)} 项参数"

    def _telemetry(self) -> str:
        assert self.conn is not None and self.vehicle is not None

        def progress(elapsed: float, duration: float) -> None:
            self.report.progress("telemetry", elapsed / duration if duration else 1, f"已录制 {elapsed:.1f}/{duration:g} 秒")

        snapshot = record_telemetry(
            self.conn, duration=_TELEMETRY_DURATION_S, cancel=self.cancel, progress=progress,
            params=self.params, capability=self.capability,
        )
        self.vehicle = replace(self.vehicle, armed=snapshot.vehicle.armed)
        snapshot.vehicle = self.vehicle
        save_snapshot(snapshot, self.session.dir / "snapshot")
        reasons = [source.get("reason") for source in snapshot.sources if isinstance(source, dict)]
        if "已取消" in reasons:
            raise _Skipped("录制已取消，已保存部分遥测")
        if "链路已关闭" in reasons:
            raise _Failed("链路已关闭，已保存收到的遥测")
        return f"已保存 {len(snapshot.signals)} 条遥测信号"

    def _log_list(self) -> str:
        assert self.conn is not None
        self.flightlogs = list_flight_logs(self.conn, cancel=self.cancel)
        if self.flightlogs.skipped_reason:
            raise _Skipped(self.flightlogs.skipped_reason)
        if not self.flightlogs.complete:
            raise _Failed(f"未收齐飞行日志目录，已收到 {len(self.flightlogs.entries)} 条")
        return f"已读取 {len(self.flightlogs.entries)} 条飞行日志条目"

    def _save(self) -> str:
        assert self.conn is not None and self.vehicle is not None
        self.vehicle = replace(self.vehicle, armed=self.conn.telemetry_snapshot()[2])
        actions: dict[str, Callable[[], None]] = {
            "vehicle.json": lambda: self.session.write_vehicle(
                self.vehicle, self._chosen().endpoint,
                autopilot_version_raw=self.conn.autopilot_version_raw, capability=self.capability,
            ),
        }
        if self.params:
            text = "".join(f"{name},{item.value}\n" for name, item in sorted(self.params.items()))
            actions["params.parm"] = lambda: self.session.write_text("params.parm", text)
        if self.flightlogs is not None and (self.flightlogs.complete or self.flightlogs.entries):
            document = {"schema_version": 1, "entries": [asdict(entry) for entry in self.flightlogs.entries]}
            actions["flightlog_list.json"] = lambda: self.session.write_json("flightlog_list.json", document)

        failures = []
        for name, action in actions.items():
            try:
                action()
            except Exception:
                failures.append(name)
                _logger.exception("collect_file_failed 无法保存采集文件", extra={
                    "_zdwrj_session": self.session.dir, "data": {"file": name},
                })
        if failures:
            raise _Failed(f"部分会话文件保存失败（{'、'.join(failures)}）")
        return "已保存会话资料"

    def _close(self) -> str:
        assert self.conn is not None
        if self.cancel is not None and self.cancel.cancelled:
            self.conn.close(timeout=_CANCEL_CLOSE_S)
        else:
            self.conn.close()
        return "已结束连接"

    def _release_probe(self) -> None:
        if self.found is None or self.found.chosen is None or self.found.chosen.transport is None:
            return
        transport = self.found.chosen.transport

        def close() -> None:
            try:
                transport.close()
            except Exception:
                _logger.exception("collect_probe_release_failed 关闭未移交的探测传输失败", extra={
                    "_zdwrj_session": self.session.dir,
                })

        worker = Thread(target=close, name="collection-probe-close", daemon=True)
        worker.start()
        worker.join(_POLL_S)


def run_v01_collection(
    session: Session, *, scan_unknown_ports: bool = False, cancel: CancelToken | None = None,
    progress: Progress | None = None,
) -> CollectionResult:
    """依次采集并保存 v0.1 会话数据，返回各步结果及可用的飞机信息。

    progress 接收步骤名、0 到 1 的总体进度及中文消息，回调应立即返回。取消时
    保留可保存的结果。本函数关闭飞机连接，session 仍由创建它的调用方持有。
    """
    return _Collection(session, scan_unknown_ports, cancel, progress).run()
