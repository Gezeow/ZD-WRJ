"""会话产物到界面展示数据的转换（不依赖 Qt 窗口）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from helpers import FakeCollectionResult, FakeStep, sample_capability, sample_vehicle, write_fake_session
from zdwrj.app.presentation import (
    STEP_ORDER,
    build_step_views,
    load_report,
    normalize_step_name,
    steps_from_result,
)
from zdwrj.core.session.session import Session


def _closed_session_with_artifacts(tmp_path: Path, **kwargs: object) -> Session:
    session = Session.create(tmp_path / "data")
    try:
        write_fake_session(session, **kwargs)  # type: ignore[arg-type]
    finally:
        session.close()
    return session


def test_load_report_reads_session_artifacts(tmp_path: Path) -> None:
    session = _closed_session_with_artifacts(tmp_path)
    report = load_report(session.dir)
    rows = dict(report.vehicle_rows)
    assert rows["飞控家族"] == "ArduPilot"
    assert rows["固件版本"] == "4.5.7"
    assert rows["板卡"] == "ID 51"
    assert "uid" in rows["机身标识"]
    assert "USB" in rows["连接方式"]
    assert rows["解锁状态"] == "未上锁"
    assert report.identity_source == "uid"
    assert report.param_count == 3
    assert report.signal_count == 3
    assert report.log_count == 2
    assert report.session_id == session.id
    assert report.capability
    assert any(row.priority for row in report.capability)
    assert "声明存在但无数据" in next(row.reason for row in report.capability if row.priority)


def test_udp_link_and_low_bandwidth_text(tmp_path: Path) -> None:
    session = _closed_session_with_artifacts(
        tmp_path / "udp", link_type="udp", address="192.168.4.1:14550",
    )
    report = load_report(session.dir)
    assert report.link_is_udp
    assert "UDP" in report.link_text
    assert not report.low_bandwidth

    session = _closed_session_with_artifacts(
        tmp_path / "radio", link_type="radio", address="COM7", low_bandwidth=True,
    )
    report = load_report(session.dir)
    assert report.low_bandwidth
    assert "低带宽" in report.link_text


def test_identity_source_fingerprint_from_vehicle_json(tmp_path: Path) -> None:
    session = Session.create(tmp_path / "data")
    try:
        vehicle = sample_vehicle(identity="fp-0123456789ab", uid=None)
        write_fake_session(
            session, vehicle=vehicle, identity_source="fingerprint",
            capability=sample_capability(),
        )
    finally:
        session.close()
    report = load_report(session.dir)
    assert report.identity_source == "fingerprint"
    rows = dict(report.vehicle_rows)
    assert "参数指纹" in rows["机身标识"]


def test_link_interrupted_is_inferred_from_failed_step_reason() -> None:
    steps = build_step_views(
        {"discover": "ok", "connect": "failed"},
        {"connect": "与飞机的连接中断"},
    )
    report = load_report(None, steps=steps)
    assert report.link_interrupted
    assert report.steps[1].status == "failed"
    assert "中断" in report.steps[1].reason


def test_missing_session_files_give_unknown_values(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    report = load_report(empty)
    rows = dict(report.vehicle_rows)
    assert rows["飞控家族"] == "未知"
    assert rows["固件版本"] == "未知"
    assert rows["机身标识"].startswith("无")
    assert report.capability == ()
    assert report.param_count is None
    assert report.signal_count is None
    assert report.log_count is None
    assert report.session_id == "empty"


def test_steps_from_result_supports_mapping() -> None:
    result = FakeCollectionResult(steps={
        "discover": FakeStep("ok"),
        "connect": FakeStep("ok"),
        "identify": FakeStep("skipped", "飞机未提供版本信息"),
    })
    steps = steps_from_result(result)
    statuses = {step.step: step.status for step in steps}
    assert statuses["discover"] == "ok"
    assert statuses["identify"] == "skipped"
    assert statuses["params"] == "waiting"
    assert steps[-1].step == "save"


def test_steps_from_result_supports_sequence_of_objects() -> None:
    result = SimpleNamespace(steps=[
        SimpleNamespace(step="discover", status="ok", reason=""),
        SimpleNamespace(name="connect", status="failed", reason="连接超时"),
        SimpleNamespace(step="close", status="ok", reason=""),
    ])
    steps = steps_from_result(result)
    statuses = {step.step: step.status for step in steps}
    assert statuses["discover"] == "ok"
    assert statuses["connect"] == "failed"
    assert "close" not in statuses


def test_missing_param_count_parsed_from_params_step_reason() -> None:
    steps = build_step_views(
        {"discover": "ok", "params": "failed"},
        {"params": "已读取 90 项参数，仍缺少 8 个序号"},
    )
    report = load_report(None, steps=steps)
    assert report.param_missing == 8


def test_successful_params_step_means_no_missing() -> None:
    steps = build_step_views({"params": "ok"}, {"params": "已读取 98 项参数"})
    report = load_report(None, steps=steps)
    assert report.param_missing == 0


def test_result_vehicle_is_used_when_session_files_missing(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    result = FakeCollectionResult(steps={}, vehicle=sample_vehicle(), session_dir=empty)
    report = load_report(empty, result=result)
    rows = dict(report.vehicle_rows)
    assert rows["飞控家族"] == "ArduPilot"
    assert rows["固件版本"] == "4.5.7"
    assert rows["板卡"] == "ID 51"
    assert "uid" in rows["机身标识"]


def test_link_closed_reason_counts_as_interruption() -> None:
    steps = build_step_views(
        {"discover": "ok", "connect": "ok", "telemetry": "failed"},
        {"telemetry": "链路已关闭，已保存收到的遥测"},
    )
    report = load_report(None, steps=steps)
    assert report.link_interrupted


def test_normalize_step_name_aliases() -> None:
    assert normalize_step_name("flight_logs") == "flightlog_list"
    assert normalize_step_name("flightlog_list") == "flightlog_list"
    assert normalize_step_name("保存") == "save"
    assert normalize_step_name("close") is None
    assert normalize_step_name(None) is None


def test_build_step_views_defaults_to_waiting() -> None:
    steps = build_step_views({})
    assert [step.step for step in steps] == list(STEP_ORDER)
    assert all(step.status == "waiting" for step in steps)
    assert steps[0].status_text == "等待"
