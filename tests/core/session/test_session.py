import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from zdwrj.core.link.discovery import Endpoint
from zdwrj.core.model.snapshot import CapabilityItem
from zdwrj.core.model.vehicle import VehicleInfo
from zdwrj.core.session import session
from zdwrj.core.session.jsonlog import setup_logging
from zdwrj.core.session.session import Session, list_sessions

_logger = logging.getLogger("zdwrj.test.session")


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_create_records_failed_connection_and_close_removes_sink(app_data, quick_environment, wait_until):
    setup_logging(app_data, verbose=True, app_version="1.2.3-test")
    target = Session.create(app_data)
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", target.id)
    assert target.dir.parent == app_data / "sessions"
    wait_until((target.dir / "environment.json").is_file)
    assert json.loads((target.dir / "environment.json").read_text(encoding="utf-8"))["fresh"] is False
    _logger.error("probe_failed 连接失败")

    target.close()
    target.close()
    _logger.warning("after_close 已结束")
    events = _records(target.dir / "session.jsonl")
    mirror = _records(next((app_data / "logs").glob("app-*.jsonl")))
    assert all(record["session"] == target.id for record in events)
    assert next(r for r in mirror if r["event"] == "probe_failed") == events[-1]
    assert mirror[-1]["event"] == "after_close" and mirror[-1]["session"] is None
    summary = json.loads((target.dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["connected"] is False and summary["identity"] is None and summary["error_count"] == 1
    assert summary["version"] == "1.2.3-test" and summary["tlog"] is None
    assert datetime.fromisoformat(summary["started_at"]) <= datetime.fromisoformat(summary["ended_at"])


def test_atomic_write_preserves_old_file_and_rejects_escape(app_data, quick_environment, monkeypatch):
    target = Session.create(app_data)
    try:
        target.write_json("record.json", {"value": 1})
        initial = (target.dir / "record.json").read_bytes()
        replace = Path.replace

        def fail_when_publishing(path, dest):
            if dest == target.dir / "record.json":
                assert json.loads(path.read_text(encoding="utf-8")) == {"value": 2}
                raise OSError("模拟替换失败")
            return replace(path, dest)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", fail_when_publishing)
            with pytest.raises(OSError, match="模拟替换失败"):
                target.write_json("record.json", {"value": 2})
        assert (target.dir / "record.json").read_bytes() == initial
        assert not list(target.dir.glob(".zdwrj-*.tmp"))
        target.write_text("snapshot/notes.txt", "完整内容")
        assert (target.dir / "snapshot/notes.txt").read_text(encoding="utf-8") == "完整内容"
        with pytest.raises(ValueError):
            target.write_text("../escape.txt", "bad")
    finally:
        target.close()


@pytest.mark.parametrize("first_to_close", ["connection", "session"])
def test_link_stats_and_connected_summary_with_live_loopback(
    app_data, quick_environment, wait_until, open_vehicle, first_to_close,
):
    conn, wire = open_vehicle()
    target = Session.create(app_data)
    tlog = target.open_tlog()
    assert target.open_tlog() is tlog
    tlog.write_frame(b"frame")
    endpoint = Endpoint("radio", "COM7", 57600, "untouched")
    vehicle = VehicleInfo(uid="aabbccdd1234", identity="aabbccdd1234", sysid=42)
    target.write_vehicle(
        vehicle, endpoint, autopilot_version_raw={"uid2": "aabbccdd1234"},
        capability={"gps": CapabilityItem(False, True, "飞控声明存在但无数据")},
    )
    meta = json.loads((target.dir / "vehicle.json").read_text(encoding="utf-8"))
    assert meta["schema_version"] == 1 and meta["link"] == endpoint.describe() | {"low_bandwidth": True}
    assert meta["identity"] == vehicle.identity and meta["sysid"] == 42 and meta["autopilot_version_raw"]["uid2"]
    assert meta["capability"]["gps"] == {"can_check": False, "expected": True, "reason": "飞控声明存在但无数据"}
    path = target.dir / "session.jsonl"

    def samples():
        return [item for item in _records(path) if item["event"] == "link_stats"]

    try:
        target.track_link(conn, interval=0.025)
        wait_until(lambda: len(samples()) >= 2)
        assert json.loads(json.dumps(conn.stats()))["seq_gaps"] == 0
        assert isinstance(samples()[0]["data"]["seq_gaps_by_source"], dict)
        if first_to_close == "session":
            target.close()
            before = path.read_bytes()
            conn.close()
            assert path.read_bytes() == before
        else:
            conn.close()
            wait_until(lambda: target._tracking is not None and target._tracking[2].is_set())
            before = path.read_bytes()
            target.close()
            assert path.read_bytes() == before
        summary = json.loads((target.dir / "summary.json").read_text(encoding="utf-8"))
        assert summary["connected"] and summary["identity"] == vehicle.identity and summary["tlog"]["frames"] == 1
        assert wire.close_calls == 1
    finally:
        target.close()


def test_list_order_uses_start_time_and_keeps_unfinished_sessions(app_data, quick_environment, monkeypatch):
    today = datetime(2026, 12, 4, 12).astimezone()
    times = iter([today - timedelta(days=1), today, today, today])
    monkeypatch.setattr(session, "now_local", lambda: next(times))
    earlier = Session.create(app_data)
    earlier.write_json("vehicle.json", {"identity": "older"})
    earlier.close()
    later = Session.create(app_data)
    try:
        items = list_sessions(app_data)
        assert [item.id for item in items] == [later.id, earlier.id]
        assert items[0].identity is None and items[1].identity == "older"
        assert items[0].dir == later.dir and items[1].size >= (earlier.dir / "summary.json").stat().st_size
    finally:
        later.close()
