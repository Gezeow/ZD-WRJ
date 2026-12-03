import json
from pathlib import Path

import numpy as np
import pytest

from zdwrj.core.model.enums import Family, Severity, Source
from zdwrj.core.model.event import Event
from zdwrj.core.model.params import Param
from zdwrj.core.model.signal import Signal, signal_name
from zdwrj.core.model.snapshot import CapabilityItem, Snapshot, load_snapshot, save_snapshot
from zdwrj.core.model.vehicle import VehicleInfo
from zdwrj.version import DATA_MODEL_VERSION


def test_enums_use_public_values() -> None:
    assert {member.value for member in Source} == {"live", "dataflash", "ulog", "tlog"}
    assert {member.value for member in Severity} == {"info", "warning", "critical"}
    assert {member.value for member in Family} == {"ardupilot", "px4", "generic"}


@pytest.mark.parametrize(
    "kind",
    ["mode_change", "arm", "disarm", "failsafe", "ekf_lane_switch", "ekf_error", "gps_glitch",
     "crash", "error", "log_truncated_in_air", "statustext", "prearm"],
)
def test_event_accepts_supported_kinds(kind: str) -> None:
    assert Event(0.0, kind, Severity.info, Source.live).kind == kind


def test_event_rejects_unknown_kind_and_uses_independent_raw_dicts() -> None:
    with pytest.raises(ValueError, match="事件类型"):
        Event(0.0, "unknown", Severity.info, Source.live)
    first = Event(0.0, "arm", Severity.info, Source.live)
    first.raw["code"] = 42
    assert Event(0.0, "arm", Severity.info, Source.live).raw == {}


def test_snapshot_add_signals_skips_empty_and_rejects_duplicate_batches() -> None:
    snap = Snapshot()
    voltage = Signal("battery.voltage[0]", "V", [1], [12], Source.live)
    empty = Signal("battery.voltage[0]", "V", [], [], Source.live)
    other = Signal("battery.current[0]", "A", [1], [5], Source.live)
    snap.add_signals([empty, voltage, empty])
    assert snap.signals == {voltage.name: voltage}

    with pytest.raises(ValueError, match="重名"):
        snap.add_signals([other, voltage])
    assert snap.signals == {voltage.name: voltage}
    with pytest.raises(ValueError, match="重名"):
        snap.add_signals([other, other])
    assert other.name not in snap.signals


def test_snapshot_sorts_matching_instances_numerically() -> None:
    instance_numbers = [12, 0, 2]
    signals = [Signal(signal_name("imu", "accel_x", i), "m/s²", [0], [i], Source.live) for i in instance_numbers]
    snap = Snapshot()
    snap.add_signals([*signals, Signal("imu.accel_y[0]", "m/s²", [0], [1], Source.live)])
    assert snap.instances("imu", "accel_x") == [signals[1], signals[2], signals[0]]
    assert snap.instances("gps", "speed") == []


def test_snapshot_param_checks_raw_names_first_and_exposes_values() -> None:
    mapped = Param("GPS_TYPE", 1.25, "gps.type")
    raw = Param("gps.type", 0)
    snap = Snapshot(params={mapped.raw_name: mapped, raw.raw_name: raw})
    assert snap.param("GPS_TYPE") is mapped
    assert snap.param("gps.type") is raw
    assert snap.param_value("gps.type") == 0.0
    del snap.params[raw.raw_name]
    assert snap.param("gps.type") is mapped
    assert snap.param_value("gps.type") == 1.25
    assert snap.param("missing") is None
    assert snap.param_value("missing") is None


def test_snapshot_roundtrip_preserves_fields_and_json_numeric_types(tmp_path: Path) -> None:
    vehicle = VehicleInfo(
        family=Family.ardupilot, vehicle_type=2, autopilot=3, sysid=250, compid=1,
        firmware_version="4.6.0", firmware_type=255, git_hash="bcd101fe", board_id=1001,
        usb_vid=0x1209, usb_pid=0x5740, uid="0xfedcba9876543210", identity=None,
        armed=True, capabilities_bits=(1 << 63) | 1,
    )
    snap = Snapshot(
        vehicle=vehicle,
        events=[Event(2, "statustext", Severity.warning, Source.live, "电池电压偏低", {"code": 42, "data": []})],
        params={"FS_EKF_THRESH": Param("FS_EKF_THRESH", 1, "fs.ekf_thresh"), "OTHER": Param("OTHER", 2.5)},
        capability={"电池": CapabilityItem(True, True), "日志": CapabilityItem(False, False, "数据不足")},
        sources=["实时数据", {"说明": "飞行日志", "文件": []}],
    )
    snap.add_signals([
        Signal("battery.voltage[0]", "V", [0, 1], [11.5, 12], Source.live, "voltage_battery"),
        Signal("gps.alt[0]", "m", [1, 2], [42.5, 45], Source.dataflash, "GPS.Alt"),
    ])
    directory = tmp_path / "中文目录"
    save_snapshot(snap, directory)

    assert {path.name for path in directory.iterdir()} == {"snapshot.npz", "snapshot.json"}
    assert load_snapshot(directory) == snap
    metadata = json.loads((directory / "snapshot.json").read_text(encoding="utf-8"))
    assert type(metadata["model_version"]) is int
    assert type(metadata["events"][0]["t"]) is float
    assert type(metadata["events"][0]["raw"]["code"]) is int
    assert type(metadata["params"]["FS_EKF_THRESH"]["value"]) is float
    assert metadata["vehicle"]["uid"] == vehicle.uid
    for name in ("sysid", "compid", "board_id", "usb_vid", "usb_pid", "capabilities_bits"):
        assert type(metadata["vehicle"][name]) is int
        assert metadata["vehicle"][name] == getattr(vehicle, name)
    assert type(snap.params["FS_EKF_THRESH"].value) is int
    with np.load(directory / "snapshot.npz", allow_pickle=False) as arrays:
        assert len(arrays.files) == 2 * len(snap.signals)
        assert all(arrays[name].dtype == np.dtype(np.float64) for name in arrays.files)


def test_empty_snapshot_roundtrip_and_default_vehicle(tmp_path: Path) -> None:
    snap = Snapshot()
    assert snap.vehicle.family is Family.generic
    assert snap.vehicle.armed is False
    assert snap.vehicle.uid is None
    assert snap.events == snap.sources == []
    save_snapshot(snap, tmp_path)
    assert load_snapshot(str(tmp_path)) == snap


def test_snapshot_rejects_other_model_versions(tmp_path: Path) -> None:
    save_snapshot(Snapshot(model_version=DATA_MODEL_VERSION + 1), tmp_path)
    with pytest.raises(ValueError, match="模型版本"):
        load_snapshot(tmp_path)


def test_snapshot_rejects_non_finite_json_without_replacing_existing_data(tmp_path: Path) -> None:
    saved = Snapshot(sources=["已保存"])
    save_snapshot(saved, tmp_path)
    invalid = Snapshot(events=[Event(np.nan, "arm", Severity.warning, Source.live)])
    with pytest.raises(ValueError):
        save_snapshot(invalid, tmp_path)
    assert load_snapshot(tmp_path) == saved


def test_snapshot_rejects_mismatched_file_pair(tmp_path: Path) -> None:
    changed = Snapshot()
    changed.add_signals([Signal("baro.altitude[0]", "m", [1], [2], Source.ulog)])
    first, second = tmp_path / "first", tmp_path / "second"
    save_snapshot(Snapshot(), first)
    save_snapshot(changed, second)
    (second / "snapshot.npz").replace(first / "snapshot.npz")
    with pytest.raises(ValueError, match="不匹配"):
        load_snapshot(first)


def test_snapshot_restores_previous_arrays_after_metadata_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    initial = Snapshot()
    save_snapshot(initial, tmp_path)
    changed = Snapshot()
    changed.add_signals([Signal("baro.altitude[0]", "m", [1], [2], Source.ulog)])
    replace = Path.replace

    def replace_path(path: Path, target: Path) -> Path:
        if target == tmp_path / "snapshot.json":
            raise PermissionError("模拟文件被占用")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", replace_path)
    with pytest.raises(PermissionError, match="文件被占用"):
        save_snapshot(changed, tmp_path)
    assert "写入快照元数据失败" in caplog.text
    assert load_snapshot(tmp_path) == initial
