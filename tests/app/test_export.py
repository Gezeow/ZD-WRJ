"""导出诊断包：无会话、有会话与对话框默认值（使用临时数据目录）。"""

from __future__ import annotations

import zipfile
from pathlib import Path

from helpers import process_events_until
from zdwrj.app.dialogs import ExportDialog
from zdwrj.app.export import ExportOptions
from zdwrj.core.session.session import Session, list_sessions


def _run_export(window, monkeypatch, options: ExportOptions, tmp_path: Path) -> tuple[list[str], list[str]]:
    results: list[str] = []
    failures: list[str] = []
    monkeypatch.setattr(window, "_ask_export_options", lambda: options)
    monkeypatch.setattr(window, "_show_export_result", lambda path: results.append(path))
    monkeypatch.setattr(window, "_show_export_failure", lambda message: failures.append(message))
    window._export_bundle()
    assert process_events_until(lambda: bool(results) or bool(failures), timeout=60)
    return results, failures


def test_export_without_any_session(window_factory, monkeypatch, tmp_path: Path) -> None:
    window = window_factory()
    destination = tmp_path / "no-session-export"
    results, failures = _run_export(
        window, monkeypatch,
        ExportOptions(session_ids=[], destination=destination, include_flightlogs=False),
        tmp_path,
    )
    assert failures == []
    path = Path(results[0])
    assert path.is_file() and path.suffix == ".zip"
    with zipfile.ZipFile(path) as archive:
        assert "manifest.json" in archive.namelist()


def test_export_with_session(window_factory, monkeypatch, tmp_path: Path) -> None:
    window = window_factory()
    session = Session.create(window._root)
    try:
        session.write_text("note.txt", "hello")
    finally:
        session.close()
    sessions = list_sessions(window._root)
    assert sessions and sessions[0].id == session.id
    destination = tmp_path / "session-export"
    results, failures = _run_export(
        window, monkeypatch,
        ExportOptions(session_ids=[session.id], destination=destination, include_flightlogs=False),
        tmp_path,
    )
    assert failures == []
    path = Path(results[0])
    assert path.is_file()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
    assert any(session.id in name for name in names), names


def test_export_dialog_defaults_to_latest_session(tmp_path: Path, qapp) -> None:
    data_dir = tmp_path / "data"
    for _ in range(2):
        session = Session.create(data_dir)
        session.write_text("note.txt", "x")
        session.close()
    sessions = list_sessions(data_dir)
    assert len(sessions) == 2
    dialog = ExportDialog(sessions, tmp_path / "destination")
    options = dialog.export_options()
    assert options.session_ids == [sessions[0].id]
    assert options.include_flightlogs is None  # 默认“自动”
    assert options.destination == tmp_path / "destination"
    dialog.deleteLater()


def test_export_dialog_with_no_sessions(tmp_path: Path, qapp) -> None:
    dialog = ExportDialog([], tmp_path / "destination")
    options = dialog.export_options()
    assert options.session_ids == []
    assert options.include_flightlogs is None
    dialog.deleteLater()
