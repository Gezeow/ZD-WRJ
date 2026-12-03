import os
import sys
from pathlib import Path

import pytest

from zdwrj.core.session import paths
from zdwrj.core.session.bundle import default_export_dir


def test_data_override_creates_every_directory(app_data):
    assert app_data == Path(os.environ["ZDWRJ_DATA_DIR"])
    for folder in ("logs", "sessions", "cache/flightlogs", "db", "crash"):
        assert (app_data / folder).is_dir()


@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 提供已知文件夹接口")
def test_windows_known_folder_is_current_users_localappdata(monkeypatch):
    expected = Path(os.environ["LOCALAPPDATA"])
    assert paths._known_folder(paths._LOCAL_APP_DATA) == expected
    monkeypatch.delenv("ZDWRJ_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", r"C:\unused-environment-value")
    assert paths._known_folder(paths._LOCAL_APP_DATA) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="XDG 用于非 Windows")
def test_non_windows_uses_xdg_or_home_default(tmp_path, monkeypatch):
    monkeypatch.delenv("ZDWRJ_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert paths.data_dir() == tmp_path / "xdg/ZD-WRJ"
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert paths.data_dir() == tmp_path / ".local/share/ZD-WRJ"


def test_default_export_directory_prefers_desktop_then_falls_back(app_data, tmp_path, monkeypatch):
    desktop = tmp_path / "Desk"
    desktop.mkdir()
    monkeypatch.setattr(paths, "_desktop_dir", lambda: desktop)
    assert default_export_dir() == desktop
    desktop.rmdir()
    assert default_export_dir() == app_data
