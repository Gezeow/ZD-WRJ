"""诊断快照及磁盘格式。"""

import hashlib
import json
import logging
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from os import PathLike
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Lock
from typing import NoReturn

import numpy as np
from numpy.typing import NDArray

from zdwrj.version import DATA_MODEL_VERSION

from .enums import Family, Severity, Source
from .event import Event
from .params import Param
from .signal import Signal, parse_signal_name
from .vehicle import VehicleInfo

_logger = logging.getLogger(__name__)
_snapshot_file_lock = Lock()


@dataclass(slots=True)
class CapabilityItem:
    """描述该项能否检查 can_check、是否应有数据 expected 及原因 reason。"""

    can_check: bool
    expected: bool
    reason: str = ""


@dataclass(slots=True)
class Snapshot:
    """一次诊断的飞机信息、信号、事件、参数、能力、来源说明和模型版本。

    signals 按信号名索引，params 按参数原始名索引，capability 按检查项索引。
    sources 是可保存为 JSON 的来源说明列表。时间用秒，信号值用各自的统一单位。
    """

    vehicle: VehicleInfo = field(default_factory=VehicleInfo)
    signals: dict[str, Signal] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    params: dict[str, Param] = field(default_factory=dict)
    capability: dict[str, CapabilityItem] = field(default_factory=dict)
    sources: list[object] = field(default_factory=list)
    model_version: int = DATA_MODEL_VERSION

    def add_signals(self, iterable: Iterable[Signal]) -> None:
        """添加 iterable 中的非空信号，遇到重名抛出 ValueError。"""
        pending: dict[str, Signal] = {}
        for signal in iterable:
            if len(signal) == 0:
                continue
            if signal.name in self.signals or signal.name in pending:
                raise ValueError(f"快照中有重名信号：{signal.name}")
            pending[signal.name] = signal
        self.signals.update(pending)

    def instances(self, sub: str, qty: str) -> list[Signal]:
        """返回子系统 sub 中量名 qty 的信号，按实例号升序排列。"""
        matches: list[tuple[int, Signal]] = []
        for signal in self.signals.values():
            signal_sub, signal_qty, instance = parse_signal_name(signal.name)
            if signal_sub == sub and signal_qty == qty:
                matches.append((instance, signal))
        return [signal for _, signal in sorted(matches, key=lambda match: match[0])]

    def param(self, name: str) -> Param | None:
        """按 name 先查原始名，再查统一名，返回参数或 None。"""
        param = self.params.get(name)
        if param is not None:
            return param
        return next((param for param in self.params.values() if param.unified == name), None)

    def param_value(self, name: str) -> float | None:
        """按 name 先查原始名，再查统一名，返回飞控原单位下的数值或 None。"""
        param = self.param(name)
        return float(param.value) if param is not None else None


def save_snapshot(snap: Snapshot, directory: str | PathLike[str]) -> None:
    """将快照 snap 保存到 directory，信号数组写 NPZ，其余对象写 JSON。

    时间以秒计，数值使用各自的模型单位。无返回值。文件操作失败时抛出
    OSError，JSON 含非有限值时抛出 ValueError，无法序列化的内容抛出 TypeError。
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)

    arrays: dict[str, NDArray[np.float64]] = {}
    signals: dict[str, dict[str, object]] = {}
    for index, (key, signal) in enumerate(snap.signals.items()):
        signals[key] = {
            "index": index,
            "name": signal.name,
            "unit": signal.unit,
            "source": signal.source,
            "raw_field": signal.raw_field,
        }
        arrays[f"t_{index}"] = signal.t
        arrays[f"v_{index}"] = signal.v

    metadata = {
        "model_version": snap.model_version,
        "vehicle": asdict(snap.vehicle),
        "signals": signals,
        "events": [asdict(event) | {"t": float(event.t)} for event in snap.events],
        "params": {
            key: asdict(param) | {"value": float(param.value)} for key, param in snap.params.items()
        },
        "capability": {key: asdict(item) for key, item in snap.capability.items()},
        "sources": snap.sources,
    }

    with TemporaryDirectory(dir=directory) as staging:
        archive_path = Path(staging) / "snapshot.npz"
        metadata_path = Path(staging) / "snapshot.json"
        np.savez_compressed(archive_path, allow_pickle=False, **arrays)
        with archive_path.open("rb") as archive_file:
            metadata["arrays_sha256"] = hashlib.file_digest(archive_file, "sha256").hexdigest()
        metadata_text = json.dumps(metadata, ensure_ascii=False, allow_nan=False, indent=2)
        metadata_path.write_text(metadata_text + "\n", encoding="utf-8")

        _replace_snapshot_files(directory, archive_path, metadata_path)


def _replace_snapshot_files(directory: Path, archive_path: Path, metadata_path: Path) -> None:
    archive_target = directory / archive_path.name
    metadata_target = directory / metadata_path.name
    previous_archive = archive_path.with_name("previous.npz")
    with _snapshot_file_lock:
        if archive_target.is_file():
            copyfile(archive_target, previous_archive)
        archive_path.replace(archive_target)
        try:
            metadata_path.replace(metadata_target)
        except OSError:
            _logger.exception("写入快照元数据失败：%s", metadata_target)
            if previous_archive.is_file():
                previous_archive.replace(archive_target)
            else:
                archive_target.unlink()
            raise


def _reject_non_finite_json(value: str) -> NoReturn:
    raise ValueError(f"快照 JSON 含非有限数值：{value}")


def load_snapshot(directory: str | PathLike[str]) -> Snapshot:
    """从 directory 读回完整快照，保持模型类型、时间和数值单位。

    文件读取失败时抛出 OSError，版本不一致或内容无效时抛出 ValueError，
    缺少必需字段或数组时抛出 KeyError。
    """
    directory = Path(directory)
    signals: dict[str, Signal] = {}
    with _snapshot_file_lock:
        with (directory / "snapshot.json").open(encoding="utf-8") as metadata_file:
            metadata = json.load(metadata_file, parse_constant=_reject_non_finite_json)
        version = metadata["model_version"]
        if type(version) is not int or version != DATA_MODEL_VERSION:
            raise ValueError(f"快照模型版本 {version!r} 与当前版本 {DATA_MODEL_VERSION} 不一致")

        with (directory / "snapshot.npz").open("rb") as archive_file:
            digest = hashlib.file_digest(archive_file, "sha256").hexdigest()
            if digest != metadata["arrays_sha256"]:
                raise ValueError("快照 NPZ 与 JSON 不匹配")
            archive_file.seek(0)
            with np.load(archive_file, allow_pickle=False) as arrays:
                for key, signal in metadata["signals"].items():
                    index = signal["index"]
                    signals[key] = Signal(
                        signal["name"],
                        signal["unit"],
                        arrays[f"t_{index}"],
                        arrays[f"v_{index}"],
                        Source(signal["source"]),
                        signal["raw_field"],
                    )

    vehicle = metadata["vehicle"]
    vehicle["family"] = Family(vehicle["family"])
    events = [
        Event(**(event | {"severity": Severity(event["severity"]), "source": Source(event["source"])}))
        for event in metadata["events"]
    ]
    return Snapshot(
        vehicle=VehicleInfo(**vehicle),
        signals=signals,
        events=events,
        params={key: Param(**param) for key, param in metadata["params"].items()},
        capability={key: CapabilityItem(**item) for key, item in metadata["capability"].items()},
        sources=metadata["sources"],
        model_version=version,
    )
