"""把一次采集的会话产物转换为界面展示数据（不依赖 Qt，便于单独测试）。

数据来源优先级：
1. 采集结果对象上的可选属性（T-007 的 `CollectionResult`，字段名按任务单 2.6；
   真实接口合并后若不同，只需调整本模块）；
2. 会话目录产物：`vehicle.json`（飞机信息、连接方式、能力表）、`snapshot/`
   （信号与能力表兜底）、`params.parm`（参数条数）、`flightlog_list.json`
   （飞机上的日志清单）。
所有读取失败都只记日志并返回可展示的“未知”，不抛异常。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.model.snapshot import CapabilityItem, load_snapshot

_logger = logging.getLogger(__name__)

STEP_ORDER: tuple[str, ...] = (
    "discover", "connect", "identify", "capability",
    "params", "telemetry", "flightlog_list", "save",
)
STEP_LABELS: dict[str, str] = {
    "discover": "发现飞机",
    "connect": "连接",
    "identify": "识别",
    "capability": "能力探测",
    "params": "读取参数",
    "telemetry": "录制遥测",
    "flightlog_list": "读取日志列表",
    "save": "保存",
}
STATUS_LABELS: dict[str, str] = {
    "waiting": "等待",
    "running": "进行中",
    "ok": "完成",
    "skipped": "跳过",
    "failed": "失败",
}
CAPABILITY_ORDER: tuple[str, ...] = (
    "imu", "mag", "baro", "gps", "battery", "rc", "motor_output",
    "esc_telemetry", "ekf", "vibration", "radio_link",
)
CAPABILITY_LABELS: dict[str, str] = {
    "imu": "惯性测量单元（IMU）",
    "mag": "罗盘",
    "baro": "气压计",
    "gps": "GPS",
    "battery": "电池",
    "rc": "遥控接收机",
    "motor_output": "电机输出",
    "esc_telemetry": "电调遥测",
    "ekf": "姿态估计（EKF）",
    "vibration": "振动",
    "radio_link": "数传链路",
}
FAMILY_LABELS = {"ardupilot": "ArduPilot", "px4": "PX4", "generic": "通用飞控"}
LINK_LABELS = {
    "usb": "USB 串口",
    "radio": "数传电台",
    "tcp": "WiFi / 以太网 TCP",
    "udp": "WiFi UDP",
}
IDENTITY_SOURCE_LABELS = {"uid": "uid", "fingerprint": "参数指纹", "none": "无"}

# 进度/结果里可能出现的步骤别名（中文或旧字段名），统一到 STEP_ORDER。
_STEP_ALIASES = {
    "flight_logs": "flightlog_list",
    "flightlogs": "flightlog_list",
    "log_list": "flightlog_list",
    "logs": "flightlog_list",
    "flightloglist": "flightlog_list",
    "发现飞机": "discover",
    "连接": "connect",
    "识别": "identify",
    "能力探测": "capability",
    "读取参数": "params",
    "录制遥测": "telemetry",
    "读取日志列表": "flightlog_list",
    "保存": "save",
}
_STATUS_ALIASES = {
    "ok": "ok", "success": "ok", "succeeded": "ok", "done": "ok", "完成": "ok",
    "running": "running", "进行中": "running", "started": "running",
    "failed": "failed", "fail": "failed", "error": "failed", "失败": "failed",
    "skipped": "skipped", "skip": "skipped", "跳过": "skipped",
    "waiting": "waiting", "pending": "waiting", "等待": "waiting",
}
# 这些步骤不展示（T-007 流程结束时关闭连接，界面只显示任务单列出的 8 步）。
_HIDDEN_STEPS = {"close", "关闭连接", "cleanup"}


@dataclass(frozen=True, slots=True)
class StepView:
    """界面上的一个采集步骤：步骤名、中文显示名、状态与中文原因。"""

    step: str
    label: str
    status: str
    reason: str = ""

    @property
    def status_text(self) -> str:
        """返回状态的中文文字。"""
        return STATUS_LABELS.get(self.status, self.status)


@dataclass(frozen=True, slots=True)
class CapabilityRow:
    """能力表中的一行，priority 表示“声明存在/已配置却无数据”。"""

    name: str
    label: str
    can_check: bool
    expected: bool
    reason: str
    priority: bool


@dataclass(frozen=True, slots=True)
class CollectionReport:
    """一次采集结束后界面展示的全部结果。"""

    vehicle_rows: tuple[tuple[str, str], ...] = ()
    link_type: str = ""
    link_text: str = "未知"
    low_bandwidth: bool = False
    link_is_udp: bool = False
    identity_source: str = "none"
    capability: tuple[CapabilityRow, ...] = ()
    param_count: int | None = None
    param_missing: int | None = None
    signal_count: int | None = None
    log_count: int | None = None
    steps: tuple[StepView, ...] = ()
    link_interrupted: bool = False
    session_id: str | None = None
    session_dir: Path | None = None

    @property
    def priority_rows(self) -> tuple[CapabilityRow, ...]:
        """返回所有“声明存在/已配置却无数据”的能力项。"""
        return tuple(row for row in self.capability if row.priority)


def normalize_step_name(value: object) -> str | None:
    """把进度回调里的步骤名统一成 STEP_ORDER 中的名字；未知/隐藏步骤返回 None。"""
    if not isinstance(value, str):
        return None
    key = value.strip()
    lowered = key.lower().replace("-", "_")
    if lowered in STEP_LABELS:
        return lowered
    if key in _HIDDEN_STEPS or lowered in _HIDDEN_STEPS:
        return None
    return _STEP_ALIASES.get(lowered) or _STEP_ALIASES.get(key)


def _normalize_status(value: object) -> str:
    if value is None:
        return "ok"
    text = str(value).strip()
    return _STATUS_ALIASES.get(text.lower(), _STATUS_ALIASES.get(text, "failed"))


def _field(value: object, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _step_entry(value: object) -> tuple[str, str]:
    """从一个步骤结果（对象或字典或字符串）读出（状态，原因）。"""
    if isinstance(value, str):
        return _normalize_status(value), ""
    status = _field(value, "status")
    reason = _field(value, "reason")
    if status is None and isinstance(value, Mapping):
        status = value.get("status")
    return _normalize_status(status), str(reason) if reason else ""


def steps_from_result(result: object | None) -> tuple[StepView, ...]:
    """从 T-007 的 CollectionResult 中提取步骤状态，字段缺失时返回空元组。

    兼容 `steps` / `step_results` / `results` 三个属性名；步骤容器可以是
    “步骤名→结果”的映射，也可以是带 step/name/id 字段的结果序列。
    """
    if result is None:
        return ()
    raw: object | None = None
    for name in ("steps", "step_results", "results"):
        raw = _field(result, name)
        if raw is not None:
            break
    if raw is None:
        return ()
    found: dict[str, tuple[str, str]] = {}
    if isinstance(raw, Mapping):
        for key, entry in raw.items():
            step = normalize_step_name(key)
            if step is not None:
                found[step] = _step_entry(entry)
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        for entry in raw:
            step = normalize_step_name(
                _field(entry, "step") or _field(entry, "name") or _field(entry, "id")
            )
            if step is not None:
                found[step] = _step_entry(entry)
    if not found:
        return ()
    statuses = {step: status for step, (status, _) in found.items()}
    reasons = {step: reason for step, (_, reason) in found.items()}
    return build_step_views(statuses, reasons)


def build_step_views(
    statuses: Mapping[str, str],
    reasons: Mapping[str, str] | None = None,
) -> tuple[StepView, ...]:
    """按固定顺序生成步骤视图，未给出的步骤保持“等待”。"""
    reasons = reasons or {}
    return tuple(
        StepView(
            step=step,
            label=STEP_LABELS[step],
            status=statuses.get(step, "waiting"),
            reason=reasons.get(step, ""),
        )
        for step in STEP_ORDER
    )


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as file:
            value = json.load(file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeDecodeError):
        _logger.warning("report_file_unreadable 会话文件无法读取", exc_info=True, extra={
            "data": {"path": str(path)},
        })
        return {}
    return value if isinstance(value, dict) else {}


def _as_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _load_snapshot(session_dir: Path):
    snapshot_dir = session_dir / "snapshot"
    if not snapshot_dir.is_dir():
        return None
    try:
        return load_snapshot(snapshot_dir)
    except Exception:
        _logger.warning("report_snapshot_unreadable 快照无法读取，忽略", exc_info=True, extra={
            "data": {"path": str(snapshot_dir)},
        })
        return None


def _capability_mapping(
    vehicle_data: Mapping[str, Any], snapshot,
) -> Mapping[str, object]:
    raw = vehicle_data.get("capability")
    if isinstance(raw, Mapping) and raw:
        return raw
    if snapshot is not None and snapshot.capability:
        return snapshot.capability
    return {}


def _capability_rows(mapping: Mapping[str, object]) -> tuple[CapabilityRow, ...]:
    ordered = list(CAPABILITY_ORDER) + sorted(name for name in mapping if name not in CAPABILITY_ORDER)
    rows: list[CapabilityRow] = []
    for name in ordered:
        if name not in mapping:
            continue
        entry = mapping[name]
        if isinstance(entry, CapabilityItem):
            can_check, expected, reason = entry.can_check, entry.expected, entry.reason
        else:
            can_check = bool(_field(entry, "can_check"))
            expected = bool(_field(entry, "expected"))
            reason = str(_field(entry, "reason") or "")
        rows.append(CapabilityRow(
            name=name,
            label=CAPABILITY_LABELS.get(name, name),
            can_check=can_check,
            expected=expected,
            reason=reason,
            priority=bool(expected and not can_check),
        ))
    return tuple(rows)


def _identity_source(vehicle_data: Mapping[str, Any], identity: str | None) -> str:
    source = vehicle_data.get("identity_source")
    if source in ("uid", "fingerprint", "none"):
        return str(source)
    if not identity:
        return "none"
    return "fingerprint" if identity.startswith("fp-") else "uid"


def _link_text(link_type: str, address: str, low_bandwidth: bool) -> str:
    label = LINK_LABELS.get(link_type)
    if label is None:
        return "未知"
    text = f"{label}（{address}）" if address else label
    if low_bandwidth:
        text += "，低带宽"
    return text


def _missing_count(result: object | None, steps: Sequence[StepView] | None = None) -> int | None:
    """从采集结果里尽量取出缺失参数个数。

    T-007 的 CollectionResult 不直接携带 ParamFetchResult，因此优先读取旧接口的
    可选字段，再尝试从 params 步骤的中文原因里解析（“仍缺少 N 个序号”）；params
    步骤成功时说明没有缺失。
    """
    if result is not None:
        for container_name in ("params", "param_result", "param_fetch"):
            container = _field(result, container_name)
            if container is None:
                continue
            missing = _field(container, "missing")
            if isinstance(missing, Sequence) and not isinstance(missing, (str, bytes)):
                return len(missing)
        for name in ("missing_params", "param_missing", "missing"):
            missing = _field(result, name)
            if isinstance(missing, Sequence) and not isinstance(missing, (str, bytes)):
                return len(missing)
    if steps is not None:
        params_step = next((step for step in steps if step.step == "params"), None)
        if params_step is not None and params_step.reason:
            match = re.search(r"缺少\s*(\d+)\s*个序号", params_step.reason)
            if match is not None:
                return int(match.group(1))
            if params_step.status == "ok":
                return 0
    return None


def _signal_count(result: object | None, snapshot) -> int | None:
    if snapshot is not None:
        return len(snapshot.signals)
    if result is None:
        return None
    for name in ("signal_count", "signals"):
        value = _field(result, name)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, Mapping) or (
            isinstance(value, Sequence) and not isinstance(value, (str, bytes))
        ):
            return len(value)
    return None


def _log_count(result: object | None, flightlog_list: Mapping[str, Any]) -> int | None:
    entries = flightlog_list.get("entries")
    if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
        return len(entries)
    if result is None:
        return None
    for name in ("flightlog_count", "log_count", "flightlogs"):
        value = _field(result, name)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, Mapping) or (
            isinstance(value, Sequence) and not isinstance(value, (str, bytes))
        ):
            return len(value)
    return None


def _link_interrupted(result: object | None, steps: Sequence[StepView]) -> bool:
    keywords = ("中断", "断开", "链路已关闭", "连接已关闭")
    for step in steps:
        if step.status == "failed" and any(keyword in step.reason for keyword in keywords):
            return True
    for name in ("link_interrupted", "link_lost", "interrupted"):
        if _field(result, name) is True:
            return True
    return False


def load_report(
    session_dir: Path | None,
    *,
    result: object | None = None,
    steps: Sequence[StepView] | None = None,
    link_interrupted: bool | None = None,
) -> CollectionReport:
    """读取会话产物并生成展示数据。

    参数 session_dir 为本次会话目录（可为 None）；result 为 T-007 采集结果；
    steps 为界面上最终的步骤状态（不传时尝试从 result 提取）；link_interrupted
    为链路中断的显式判断（不传时按失败原因推断）。
    """
    session_dir = Path(session_dir) if session_dir is not None else None
    vehicle_data: Mapping[str, Any] = {}
    flightlog_list: Mapping[str, Any] = {}
    snapshot = None
    param_count: int | None = None
    if session_dir is not None and session_dir.is_dir():
        vehicle_data = _read_json_object(session_dir / "vehicle.json")
        flightlog_list = _read_json_object(session_dir / "flightlog_list.json")
        snapshot = _load_snapshot(session_dir)
        params_path = session_dir / "params.parm"
        if params_path.is_file():
            try:
                param_count = sum(
                    1 for line in params_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip()
                )
            except OSError:
                _logger.warning("report_params_unreadable 参数文件无法读取", exc_info=True, extra={
                    "data": {"path": str(params_path)},
                })

    result_vehicle = _field(result, "vehicle")
    family = str(vehicle_data.get("family") or "")
    if not family and snapshot is not None:
        family = str(getattr(snapshot.vehicle.family, "value", snapshot.vehicle.family))
    if not family and result_vehicle is not None:
        raw_family = _field(result_vehicle, "family")
        family = str(getattr(raw_family, "value", raw_family) or "") if raw_family is not None else ""
    identity = vehicle_data.get("identity")
    identity = str(identity) if identity else None
    if identity is None and snapshot is not None:
        identity = snapshot.vehicle.identity
    if identity is None and result_vehicle is not None:
        raw_identity = _field(result_vehicle, "identity")
        identity = str(raw_identity) if raw_identity else None
    identity_source = _identity_source(vehicle_data, identity)

    link = vehicle_data.get("link")
    link = link if isinstance(link, Mapping) else {}
    link_type = str(link.get("link") or "")
    address = str(link.get("address") or "")
    low_bandwidth = bool(link.get("low_bandwidth")) or link_type == "radio"

    board_id = vehicle_data.get("board_id")
    if board_id is None and snapshot is not None:
        board_id = snapshot.vehicle.board_id
    if board_id is None and result_vehicle is not None:
        board_id = _field(result_vehicle, "board_id")
    firmware = vehicle_data.get("firmware_version")
    if firmware is None and snapshot is not None:
        firmware = snapshot.vehicle.firmware_version
    if firmware is None and result_vehicle is not None:
        firmware = _field(result_vehicle, "firmware_version")
    armed = vehicle_data.get("armed")
    if armed is None and snapshot is not None:
        armed = snapshot.vehicle.armed
    if armed is None and result_vehicle is not None:
        armed = _field(result_vehicle, "armed")

    if identity is None:
        identity_text = "无（未取得 uid 或参数指纹）"
    elif identity_source == "fingerprint":
        identity_text = f"{identity}（参数指纹）"
    else:
        identity_text = f"{identity}（来自飞控 uid）"

    vehicle_rows = (
        ("飞控家族", FAMILY_LABELS.get(family, family or "未知")),
        ("固件版本", str(firmware) if firmware else "未知"),
        ("板卡", f"ID {board_id}" if board_id is not None else "未知"),
        ("机身标识", identity_text),
        ("连接方式", _link_text(link_type, address, low_bandwidth)),
        ("解锁状态", "未知" if armed is None else ("已解锁" if armed else "未上锁")),
    )

    final_steps = tuple(steps) if steps is not None else steps_from_result(result)
    final_capability = _capability_rows(_capability_mapping(vehicle_data, snapshot))
    return CollectionReport(
        vehicle_rows=vehicle_rows,
        link_type=link_type,
        link_text=_link_text(link_type, address, low_bandwidth),
        low_bandwidth=low_bandwidth,
        link_is_udp=link_type == "udp",
        identity_source=identity_source,
        capability=final_capability,
        param_count=param_count,
        param_missing=_missing_count(result, final_steps),
        signal_count=_signal_count(result, snapshot),
        log_count=_log_count(result, flightlog_list),
        steps=final_steps,
        link_interrupted=(
            _link_interrupted(result, final_steps) if link_interrupted is None else link_interrupted
        ),
        session_id=session_dir.name if session_dir is not None and session_dir.name else None,
        session_dir=session_dir,
    )
