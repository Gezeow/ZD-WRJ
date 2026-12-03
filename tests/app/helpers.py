"""界面测试的公共工具：假采集函数、假会话产物、等待与本地 HTTP 服务器。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import numpy as np
from PySide6.QtWidgets import QApplication

from zdwrj.app.presentation import STEP_ORDER
from zdwrj.core.link.cancel import CancelToken, Cancelled
from zdwrj.core.link.discovery import Endpoint
from zdwrj.core.link.transport import PortInfo
from zdwrj.core.model.enums import Family, Source
from zdwrj.core.model.signal import Signal
from zdwrj.core.model.snapshot import CapabilityItem, Snapshot, save_snapshot
from zdwrj.core.model.vehicle import VehicleInfo
from zdwrj.core.session.session import Session

STEP_MESSAGES: dict[str, str] = {
    "discover": "正在发现飞机…",
    "connect": "正在连接飞机…",
    "identify": "正在识别飞机…",
    "capability": "正在探测能力…",
    "params": "正在读取参数…",
    "telemetry": "正在录制遥测…",
    "flightlog_list": "正在读取日志列表…",
    "save": "正在保存采集结果…",
}


def process_events_until(predicate: Callable[[], bool], *, timeout: float = 10.0) -> bool:
    """处理 Qt 事件直到 predicate 为真或超时；返回是否在超时前为真。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return predicate()


@dataclass(slots=True)
class FakeStep:
    """假采集结果中的一步：状态（ok/skipped/failed）与中文原因。"""

    status: str = "ok"
    reason: str = ""


@dataclass(slots=True)
class FakeCollectionResult:
    """按 T-007 任务单 2.6 的字段形状构造的假 CollectionResult。"""

    steps: dict[str, FakeStep]
    vehicle: VehicleInfo | None = None
    session_dir: Path | None = None
    params: object | None = None


def sample_vehicle(**overrides: Any) -> VehicleInfo:
    """返回一架典型的 ArduPilot 四旋翼识别信息。"""
    fields: dict[str, Any] = {
        "family": Family.ardupilot,
        "vehicle_type": 2,
        "autopilot": 3,
        "sysid": 1,
        "compid": 1,
        "firmware_version": "4.5.7",
        "firmware_type": 0,
        "git_hash": "3f2a9c1d",
        "board_id": 51,
        "usb_vid": 0x26AC,
        "usb_pid": 0x0010,
        "uid": "3a7b9c12",
        "identity": "3a7b9c12",
        "armed": False,
        "capabilities_bits": 57567,
    }
    fields.update(overrides)
    return VehicleInfo(**fields)


def sample_capability() -> dict[str, CapabilityItem]:
    """返回包含一项“声明存在却无数据”的能力表。"""
    return {
        "imu": CapabilityItem(True, True, "已收到对应遥测（RAW_IMU）"),
        "mag": CapabilityItem(False, True, "飞控声明存在但无数据，可能断线或掉电"),
        "baro": CapabilityItem(True, True, "已收到对应遥测（SCALED_PRESSURE）"),
        "gps": CapabilityItem(True, True, "已收到对应遥测（GPS_RAW_INT）"),
        "battery": CapabilityItem(True, True, "已收到对应遥测（BATTERY_STATUS）"),
        "ekf": CapabilityItem(True, True, "已收到对应遥测（EKF_STATUS_REPORT）"),
    }


def write_fake_session(
    session: Session,
    *,
    vehicle: VehicleInfo | None = None,
    capability: dict[str, CapabilityItem] | None = None,
    identity_source: str = "uid",
    link_type: str = "usb",
    address: str = "COM3",
    low_bandwidth: bool = False,
    signal_count: int = 3,
    param_count: int = 3,
    log_count: int = 2,
) -> None:
    """按 T-007 采集流程会写出的文件，向真实会话目录写入假产物。"""
    vehicle = vehicle or sample_vehicle()
    capability = capability if capability is not None else sample_capability()
    endpoint = Endpoint(
        link_type, address, 115200, "assert",
        PortInfo(address, 0x26AC, 0x0010, "3DR", "Pixhawk", None, None)
        if link_type == "usb" else None,
    )
    from dataclasses import asdict

    payload = asdict(vehicle) | {
        "schema_version": 1,
        "link": endpoint.describe() | {"low_bandwidth": low_bandwidth},
        "autopilot_version_raw": None,
        "capability": {name: asdict(item) for name, item in capability.items()},
        "identity_source": identity_source,
    }
    session.write_json("vehicle.json", payload)
    session.write_text("params.parm", "".join(
        f"PARAM_{index},{index}\n" for index in range(param_count)
    ))
    session.write_json("flightlog_list.json", {
        "schema_version": 1,
        "entries": [{"id": index + 1, "size": 1024 * (index + 1)} for index in range(log_count)],
    })
    names = ("battery.voltage[0]", "battery.current[0]", "gps.satellites[0]", "sys.armed[0]")
    signals = {
        name: Signal(name, "V", np.array([0.0, 0.5]), np.array([1.0, 2.0]), Source.live, name)
        for name in names[:max(0, signal_count)]
    }
    save_snapshot(
        Snapshot(vehicle=vehicle, signals=signals, capability=capability),
        session.dir / "snapshot",
    )


class FakeCollector:
    """按 T-007 接口实现的假采集函数，可模拟成功/失败/跳过/慢/取消。

    参数：
    - steps：步骤名→状态（ok/skipped/failed），默认全部 ok；
    - reasons：步骤名→中文原因；
    - delay_s：每一步的模拟耗时（秒）；
    - fail_at：发出该步骤进度后抛出 RuntimeError；
    - fail_message：抛出异常的消息（可含“连接中断”以模拟链路中断）；
    - write_files：是否向会话目录写入假产物（默认是）。
    """

    def __init__(
        self,
        *,
        steps: dict[str, str] | None = None,
        reasons: dict[str, str] | None = None,
        delay_s: float = 0.0,
        fail_at: str | None = None,
        fail_message: str = "模拟采集失败",
        write_files: bool = True,
        vehicle: VehicleInfo | None = None,
        capability: dict[str, CapabilityItem] | None = None,
        link_type: str = "usb",
    ) -> None:
        self.steps = dict(steps or {step: "ok" for step in STEP_ORDER})
        self.reasons = dict(reasons or {})
        self.delay_s = delay_s
        self.fail_at = fail_at
        self.fail_message = fail_message
        self.write_files = write_files
        self.vehicle = vehicle
        self.capability = capability
        self.link_type = link_type
        self.calls = 0
        self.cancelled_seen = False
        self.started = threading.Event()
        self.finished_steps: list[str] = []
        self.last_session: Session | None = None
        self.scan_unknown_ports = False

    def __call__(
        self,
        session: Session,
        *,
        scan_unknown_ports: bool = False,
        cancel: CancelToken | None = None,
        progress: Callable[[str, float, str], None] | None = None,
    ) -> object:
        self.calls += 1
        self.last_session = session
        self.scan_unknown_ports = scan_unknown_ports
        self.started.set()
        if self.write_files:
            write_fake_session(
                session, vehicle=self.vehicle, capability=self.capability,
                link_type=self.link_type,
            )
        total = len(STEP_ORDER)
        for index, step in enumerate(STEP_ORDER):
            if cancel is not None and cancel.cancelled:
                self.cancelled_seen = True
                raise Cancelled(cancel.reason or "已取消")
            if progress is not None:
                progress(step, index / total, STEP_MESSAGES[step])
            self.finished_steps.append(step)
            if self.delay_s:
                time.sleep(self.delay_s)
            if self.fail_at == step:
                raise RuntimeError(self.fail_message)
        if cancel is not None and cancel.cancelled:
            self.cancelled_seen = True
            raise Cancelled(cancel.reason or "已取消")
        return FakeCollectionResult(
            steps={
                step: FakeStep(self.steps.get(step, "ok"), self.reasons.get(step, ""))
                for step in STEP_ORDER
            },
            vehicle=self.vehicle or sample_vehicle(),
            session_dir=session.dir,
            # 模拟 T-007 的 ParamFetchResult：全部读到、没有缺失序号。
            params=SimpleNamespace(missing=[]),
        )


class FailureHttpServer:
    """对任何 GET 返回 404 的本机 HTTP 服务器，用于测试检查更新失败。"""

    def __init__(self) -> None:
        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_error(404)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
            name="fake-update-server", daemon=True,
        )
        self._thread.start()

    @property
    def url(self) -> str:
        """返回 latest.json 的地址（服务器会返回 404）。"""
        return f"http://127.0.0.1:{self._server.server_address[1]}/latest.json"

    def stop(self) -> None:
        """停止服务器。"""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(2.0)
