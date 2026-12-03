import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic

import pytest
from _sim_collection import running_sim
from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as mav

from zdwrj.core.collect import pipeline
from zdwrj.core.collect.pipeline import run_v01_collection
from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.model.enums import Family
from zdwrj.core.model.snapshot import load_snapshot
from zdwrj.core.model.vehicle import VehicleInfo
from zdwrj.core.session import environment
from zdwrj.core.session.jsonlog import _JsonLineHandler
from zdwrj.core.session.session import Session
from zdwrj.sim import vehicle as sim_vehicle


@pytest.fixture
def session(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("ZDWRJ_DATA_DIR", str(root))
    monkeypatch.setattr(environment, "_collect_environment", lambda *args: {})
    logger = logging.getLogger("zdwrj")
    original_level = logger.level
    target = Session.create(root)
    try:
        yield target
    finally:
        target.close()
        for handler in logger.handlers[:]:
            if isinstance(handler, _JsonLineHandler):
                logger.removeHandler(handler)
                handler.close()
        logger.setLevel(original_level)


def _configured_sim(monkeypatch, endpoint, telemetry=0.43):
    monkeypatch.setattr(pipeline, "list_serial_ports", lambda: [])
    monkeypatch.setattr(pipeline, "plan_endpoints", lambda *args, **kwargs: [endpoint])
    monkeypatch.setattr(sim_vehicle, "_HEARTBEAT_PERIOD_S", 0.2)
    monkeypatch.setattr(pipeline, "_CAPABILITY_DURATION_S", 0.28)
    monkeypatch.setattr(pipeline, "_TELEMETRY_DURATION_S", telemetry)


@pytest.mark.parametrize("family", ["ardupilot", "px4"])
def test_full_pipeline_writes_session_artifacts_open_for_the_caller(session, monkeypatch, family):
    with running_sim(family=family) as (_, endpoint):
        _configured_sim(monkeypatch, endpoint)
        progress = []
        result = run_v01_collection(session, progress=lambda *note: progress.append(note))
    assert result.session_dir == session.dir and result.vehicle.family.value == family
    assert set(result.steps) == set(pipeline._STEPS) and all(item.status == "ok" for item in result.steps.values())
    assert [value for _, value, _ in progress] == sorted(value for _, value, _ in progress)
    assert progress[-1][1] == 1
    assert not (session.dir / "summary.json").exists()
    vehicle = json.loads((session.dir / "vehicle.json").read_text(encoding="utf-8"))
    assert vehicle["identity_source"] == "uid" and vehicle["identity"] == result.vehicle.uid
    assert vehicle["link"]["address"] == endpoint.address and vehicle["autopilot_version_raw"]["capabilities"]
    raw_params = (session.dir / "params.parm").read_text(encoding="utf-8").splitlines()
    assert raw_params == sorted(raw_params)
    record = load_snapshot(session.dir / "snapshot")
    assert record.vehicle == result.vehicle and record.params and "sys.armed[0]" in record.signals
    assert record.capability.keys() == vehicle["capability"].keys()
    raw_list = json.loads((session.dir / "flightlog_list.json").read_text(encoding="utf-8"))
    assert raw_list["schema_version"] == 1 and [item["id"] for item in raw_list["entries"]] == [1, 2, 3]
    with closing(mavutil.mavlink_connection(str(session.dir / "telemetry.tlog"))) as replay:
        types = {frame.get_type() for frame in iter(replay.recv_match, None)}
    assert {"HEARTBEAT", "PARAM_VALUE", "LOG_ENTRY"} <= types
    rows = [json.loads(line) for line in (session.dir / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["data"]["step"] for row in rows if row["event"] == "collect_step"] == list(result.steps)
    session.close()
    summary = json.loads((session.dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["connected"] and summary["identity"] == result.vehicle.uid and summary["tlog"]["frames"] > 0


def test_pipeline_cancels_during_telemetry_preserving_partial_snapshot(session, monkeypatch):
    token = CancelToken()
    cancelled_at = []

    def progress(step, fraction, message):
        if step == "telemetry" and "已录制" in message and fraction > 5.0 / 9 + 0.015 and not token.cancelled:
            cancelled_at.append(monotonic())
            token.cancel("用户取消")

    with running_sim() as (_, endpoint):
        _configured_sim(monkeypatch, endpoint, telemetry=3)
        result = run_v01_collection(session, cancel=token, progress=progress)
        assert cancelled_at and monotonic() - cancelled_at[0] < 3.0
    assert result.steps["telemetry"].status == "skipped" and "部分遥测" in result.steps["telemetry"].reason
    assert result.steps["flightlog_list"].status == "skipped" and result.steps["close"].status == "ok"
    assert (session.dir / "params.parm").is_file() and (session.dir / "vehicle.json").is_file()
    snapshot = load_snapshot(session.dir / "snapshot")
    assert snapshot.signals and snapshot.sources[0]["reason"] == "已取消"


def test_pipeline_without_aircraft_marks_later_steps_skipped(session, monkeypatch):
    monkeypatch.setattr(pipeline, "list_serial_ports", lambda: [])
    monkeypatch.setattr(pipeline, "plan_endpoints", lambda *args, **kwargs: [])
    result = run_v01_collection(session)
    assert result.vehicle is None and result.steps["discover"].status == "failed"
    assert all(item.status == "skipped" for name, item in result.steps.items() if name != "discover")
    assert not (session.dir / "summary.json").exists()


def test_pipeline_can_cancel_while_enumerating_ports(session, monkeypatch):
    entered, release = Event(), Event()
    token = CancelToken()

    def enumerate_ports():
        entered.set()
        assert release.wait(2)
        return []

    monkeypatch.setattr(pipeline, "list_serial_ports", enumerate_ports)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(run_v01_collection, session, cancel=token)
        try:
            assert entered.wait(1)
            token.cancel("测试取消")
            ended = result.result(timeout=1)
        finally:
            release.set()
    assert list(ended.steps) == list(pipeline._STEPS)
    assert all(item.status == "skipped" for item in ended.steps.values())


def test_failed_capability_and_single_file_write_leave_other_steps_usable(session, monkeypatch):
    def fail_capability(*args, **kwargs):
        raise OSError("模拟能力观测失败")

    def fail_vehicle(*args, **kwargs):
        raise PermissionError("模拟识别文件占用")

    with running_sim() as (_, endpoint):
        _configured_sim(monkeypatch, endpoint, telemetry=0.42)
        monkeypatch.setattr(pipeline, "probe_capabilities", fail_capability)
        monkeypatch.setattr(session, "write_vehicle", fail_vehicle)
        result = run_v01_collection(session)
    assert result.steps["capability"].status == result.steps["save"].status == "failed"
    assert all(result.steps[name].status == "ok" for name in ("params", "telemetry", "flightlog_list", "close"))
    assert (session.dir / "params.parm").is_file() and (session.dir / "flightlog_list.json").is_file()
    assert load_snapshot(session.dir / "snapshot").params


def test_armed_pipeline_records_passively_and_reports_read_steps_as_skipped(session, monkeypatch):
    with running_sim(armed=True) as (sim, endpoint):
        _configured_sim(monkeypatch, endpoint)
        result = run_v01_collection(session)
        commands = sim.received_commands()
    assert result.vehicle.armed
    for name in ("params", "flightlog_list"):
        assert result.steps[name].status == "skipped"
        assert result.steps[name].reason == "飞机已解锁，为安全起见不读取"
    assert result.steps["telemetry"].status == "ok"
    assert set(load_snapshot(session.dir / "snapshot").signals["sys.armed[0]"].v) == {1}
    assert not any(item["command"] == mav.MAV_CMD_SET_MESSAGE_INTERVAL for item in commands)


def test_vehicle_document_derives_identity_source_without_changing_session_interface(session):
    from zdwrj.core.link.discovery import Endpoint

    endpoint = Endpoint("tcp", "127.0.0.1:5760")
    session.write_vehicle(VehicleInfo(family=Family.px4, identity="fp-123456abcdef"), endpoint)
    path = session.dir / "vehicle.json"
    assert json.loads(path.read_text(encoding="utf-8"))["identity_source"] == "fingerprint"
    session.write_vehicle(VehicleInfo(family=Family.generic), endpoint)
    assert json.loads(path.read_text(encoding="utf-8"))["identity_source"] == "none"
