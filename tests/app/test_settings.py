"""设置文件：损坏/类型错误时使用默认值，改动会持久化。"""

from __future__ import annotations

import json
import logging

from PySide6.QtWidgets import QApplication

from zdwrj.app.settings import Settings, load_settings, save_settings
from zdwrj.app.window import MainWindow


def test_missing_file_uses_defaults(tmp_path) -> None:
    assert load_settings(tmp_path) == Settings()


def test_corrupted_file_uses_defaults(tmp_path, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="zdwrj.app.settings")
    (tmp_path / "settings.json").write_text("{ 这不是 JSON", encoding="utf-8")
    assert load_settings(tmp_path) == Settings()
    assert any("settings_unreadable" in record.message for record in caplog.records)


def test_invalid_field_types_fall_back_to_defaults(tmp_path, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="zdwrj.app.settings")
    (tmp_path / "settings.json").write_text(json.dumps({
        "scan_unknown_ports": "yes",
        "verbose_logging": False,
        "auto_check_update": 1,
    }), encoding="utf-8")
    settings = load_settings(tmp_path)
    assert settings.scan_unknown_ports is False  # 类型错误 → 默认值
    assert settings.verbose_logging is False  # 合法值保留
    assert settings.auto_check_update is True  # 类型错误 → 默认值
    assert any("settings_field_invalid" in record.message for record in caplog.records)


def test_save_and_reload(tmp_path) -> None:
    settings = Settings(scan_unknown_ports=True, verbose_logging=False, auto_check_update=False)
    save_settings(tmp_path, settings)
    assert load_settings(tmp_path) == settings
    payload = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert payload == {
        "scan_unknown_ports": True,
        "verbose_logging": False,
        "auto_check_update": False,
    }


def test_window_tolerates_corrupted_settings(tmp_path, qapp) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "settings.json").write_text("{broken", encoding="utf-8")
    window = MainWindow(data_dir)
    try:
        assert not window.scan_checkbox.isChecked()
    finally:
        window.update_flow.shutdown()
        window.hide()
        window.deleteLater()
        QApplication.processEvents()


def test_scan_checkbox_change_is_persisted(window_factory) -> None:
    window = window_factory()
    window.scan_checkbox.setChecked(True)
    QApplication.processEvents()
    payload = json.loads((window._root / "settings.json").read_text(encoding="utf-8"))
    assert payload["scan_unknown_ports"] is True
