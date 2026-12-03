import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

import pytest

from zdwrj.core.link.cancel import Cancelled, CancelToken
from zdwrj.core.session import bundle
from zdwrj.core.session.bundle import export_bundle
from zdwrj.core.session.session import Session


def _read_json(archive, path):
    return json.loads(archive.read(path))


def _check_manifest(path):
    with ZipFile(path) as archive:
        manifest = _read_json(archive, "manifest.json")
        assert manifest["version"] and datetime.fromisoformat(manifest["exported_at"]).utcoffset() is not None
        assert {item["path"] for item in manifest["files"]} == set(archive.namelist()) - {"manifest.json"}
        assert len(manifest["files"]) == len(archive.namelist()) - 1
        for item in manifest["files"]:
            payload = archive.read(item["path"])
            assert item["size"] == len(payload)
            assert item["sha256"] == hashlib.sha256(payload).hexdigest()
        assert archive.testzip() is None
        return manifest


def _session(root, name, identity=None, logs=None):
    target = root / "sessions" / name
    target.mkdir()
    (target / "vehicle.json").write_text(json.dumps({"identity": identity}), encoding="utf-8")
    if logs is not None:
        (target / "flightlogs.json").write_text(
            json.dumps({"schema_version": 1, "logs": logs}), encoding="utf-8",
        )
    return target


def test_without_sessions_exports_seven_days_crash_settings_and_current_environment(
    app_data, tmp_path, quick_environment, monkeypatch,
):
    now = datetime(2026, 12, 4, 10).astimezone()
    monkeypatch.setattr(bundle, "now_local", lambda: now)
    included = {f"logs/app-{now - timedelta(days=age):%Y%m%d}.jsonl" for age in range(7)}
    for age in range(-1, 9):
        (app_data / "logs" / f"app-{now - timedelta(days=age):%Y%m%d}.jsonl").write_bytes(b"log\n")
    (app_data / "crash/exception-test.txt").write_text("exception", encoding="utf-8")
    (app_data / "settings.json").write_text("{}", encoding="utf-8")
    path = export_bundle(app_data, tmp_path / "out")
    assert path.name == "ZD-WRJ-诊断包-20261204-100000-nosession.zip"
    with ZipFile(path) as archive:
        assert set(archive.namelist()) == included | {
            "environment.json", "crash/exception-test.txt", "settings.json", "manifest.json",
        }
        assert _read_json(archive, "environment.json")["fresh"] is True
    manifest = _check_manifest(path)
    assert manifest["sessions"] == [] and manifest["skipped"] == []


def test_active_session_flushes_tlog_and_exports_whole_directory(app_data, tmp_path, quick_environment, pack_frame, heartbeat):
    target = Session.create(app_data)
    frame = pack_frame(heartbeat)
    writer = target.open_tlog()
    writer.write_frame(frame, "HEARTBEAT", t=7.0)
    target.write_text("snapshot/note.txt", "完整会话目录")
    target.write_json("vehicle.json", {"identity": "abcdeffedcba"})
    prefix = f"sessions/{target.id}"
    try:
        path = export_bundle(app_data, tmp_path / "out")
        assert re.fullmatch(r"ZD-WRJ-诊断包-\d{8}-\d{6}-abcdeffe\.zip", path.name)
        with ZipFile(path) as archive:
            assert archive.read(f"{prefix}/telemetry.tlog") == (7_000_000).to_bytes(8, "big") + frame
            assert archive.read(f"{prefix}/snapshot/note.txt").decode() == "完整会话目录"
            assert f"{prefix}/session.jsonl" in archive.namelist()
            assert f"{prefix}/summary.json" not in archive.namelist()
        assert _check_manifest(path)["sessions"] == [target.id]
    finally:
        target.close()


def test_latest_selected_session_controls_identity_and_output_can_be_repeated(app_data, tmp_path, quick_environment, monkeypatch):
    app = _session(app_data, "20261203-090000-1a1a1a", "aabbcc11dd")
    recent = _session(app_data, "20261203-120000-2a2a2a")
    latest = _session(app_data, "20261204-120000-3a3a3a", "13abcdeffed")
    now = datetime(2026, 12, 4, 14).astimezone()
    monkeypatch.setattr(bundle, "now_local", lambda: now)
    out = tmp_path / "out"
    chosen = export_bundle(app_data, out, [app.name, recent.name])
    again = export_bundle(app_data, out, [app.name, recent.name])
    assert chosen.name == "ZD-WRJ-诊断包-20261204-140000-noid.zip"
    assert again.name == "ZD-WRJ-诊断包-20261204-140001-noid.zip"
    assert _check_manifest(chosen)["sessions"] == [recent.name, app.name]
    assert _check_manifest(again)["sessions"] == [recent.name, app.name]
    default = export_bundle(app_data, out)
    assert default.name.endswith("-13abcdef.zip") and _check_manifest(default)["sessions"] == [latest.name]


def test_valid_flightlogs_dedupe_and_threshold_with_invalid_refs(app_data, tmp_path, quick_environment, monkeypatch):
    cache = app_data / "cache/flightlogs"
    (cache / "apm").mkdir()
    (cache / "apm/log.bin").write_bytes(b"1234")
    (cache / "px4.ulg").write_bytes(b"abcde")
    recent = _session(app_data, "20261204-120000-abcdef", logs=[
        {"cache_path": "apm/log.bin", "name": "log", "size": 999, "sha256": "未使用的记录"},
        {"cache_path": "px4.ulg"},
        {"cache_path": str(cache / "px4.ulg")},
        {"cache_path": "../outside.bin"},
        {"cache_path": "missing.bin"},
        {"cache_path": r"C:\external\flight.bin"},
    ])
    earlier = _session(app_data, "20261203-120000-abcdef", logs=[{"cache_path": "apm/../apm/log.bin"}])
    selected = [earlier.name, recent.name]
    out = tmp_path / "out"
    assert bundle._AUTO_FLIGHTLOG_LIMIT == 100_000_000
    monkeypatch.setattr(bundle, "_AUTO_FLIGHTLOG_LIMIT", 9)
    at_threshold = export_bundle(app_data, out, selected)
    manifest = _check_manifest(at_threshold)
    with ZipFile(at_threshold) as archive:
        assert archive.read("flightlogs/apm/log.bin") == b"1234"
        assert archive.read("flightlogs/px4.ulg") == b"abcde"
    assert len([reason for reason in manifest["skipped"] if "#logs[" in reason["path"]]) == 4

    monkeypatch.setattr(bundle, "_AUTO_FLIGHTLOG_LIMIT", 8)
    over_threshold = export_bundle(app_data, out, selected)
    exceeded = _check_manifest(over_threshold)
    assert not any(item["path"].startswith("flightlogs/") for item in exceeded["files"])
    assert [item["path"] for item in exceeded["skipped"] if "超过自动包含上限" in item["reason"]] == [
        "flightlogs/apm/log.bin", "flightlogs/px4.ulg",
    ]
    for explicit, expected in [(True, True), (False, False)]:
        content = _check_manifest(export_bundle(app_data, out, selected, explicit))
        assert any(item["path"] == "flightlogs/apm/log.bin" for item in content["files"]) is expected
        if not explicit:
            assert any("关闭了飞行日志" in item["reason"] for item in content["skipped"])


@pytest.mark.parametrize("action", ["fail", "cancel"])
def test_read_failure_or_cancel_during_copy_leaves_no_partial_zip_members(
    app_data, tmp_path, quick_environment, monkeypatch, action,
):
    bad = app_data / "crash/busy.log"
    bad.write_bytes(b"0123456789" * 4)
    good = app_data / "crash/normal.log"
    good.write_bytes(b"good")
    original = Path.open
    monkeypatch.setattr(bundle, "_CHUNK_BYTES", 6)
    token = CancelToken()
    reads = []

    class Interrupted:
        def __init__(self, file):
            self.file = file

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.file.close()

        def fileno(self):
            return self.file.fileno()

        def read(self, length):
            reads.append(length)
            if len(reads) == 2:
                raise PermissionError("模拟被占用")
            if action == "cancel":
                token.cancel("用户取消导出")
            return self.file.read(length)

    def open_file(path, *args, **kwargs):
        file = original(path, *args, **kwargs)
        if path == bad and args == ("rb",):
            return Interrupted(file)
        return file

    monkeypatch.setattr(Path, "open", open_file)
    out = tmp_path / "out"
    if action == "cancel":
        with pytest.raises(Cancelled, match="用户取消导出"):
            export_bundle(app_data, out, cancel=token)
        assert reads and not list(out.iterdir())
    else:
        result = export_bundle(app_data, out, cancel=token)
        manifest = _check_manifest(result)
        assert len(reads) == 2
        assert any(item["path"] == "crash/busy.log" and "模拟被占用" in item["reason"] for item in manifest["skipped"])
        with ZipFile(result) as archive:
            assert "crash/busy.log" not in archive.namelist() and archive.read("crash/normal.log") == b"good"
        assert list(out.iterdir()) == [result]
