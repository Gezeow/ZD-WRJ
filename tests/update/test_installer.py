"""安装包下载、校验与启动安装向导。"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys

import pytest

from _httpserver import LocalHttpServer
from zdwrj.core.link.cancel import CancelToken, Cancelled
from zdwrj.update import UpdateCheckError, UpdateInfo, download_installer, launch_installer

_CONTENT = bytes((index * 37 + 11) & 0xFF for index in range(200_000))
_URL_PATH = "/ZD-WRJ-Setup-0.2.0.exe"


def _make_info(http_server: LocalHttpServer, content: bytes = _CONTENT, **overrides: object) -> UpdateInfo:
    info = UpdateInfo(
        version="0.2.0",
        notes="修复若干问题",
        installer="ZD-WRJ-Setup-0.2.0.exe",
        installer_url=http_server.url(_URL_PATH),
        sha256=hashlib.sha256(content).hexdigest(),
        size=len(content),
        min_direct_upgrade="0.1.0",
    )
    fields = {name: getattr(info, name) for name in info.__dataclass_fields__}
    fields.update(overrides)
    return UpdateInfo(**fields)  # type: ignore[arg-type]


def _serve_content(http_server: LocalHttpServer, content: bytes = _CONTENT) -> None:
    http_server.serve_bytes(_URL_PATH, content)


def test_download_success(http_server, tmp_path, caplog) -> None:
    caplog.set_level(logging.INFO, logger="zdwrj.update.installer")
    _serve_content(http_server)
    info = _make_info(http_server)
    downloads = tmp_path / "downloads"
    progress: list[tuple[int, int]] = []
    part_seen = False

    def on_progress(downloaded: int, total: int) -> None:
        nonlocal part_seen
        progress.append((downloaded, total))
        part_seen = part_seen or (downloads / ".ZD-WRJ-Setup-0.2.0.exe.part").exists()

    path = download_installer(info, downloads, progress=on_progress)
    assert path == downloads / "ZD-WRJ-Setup-0.2.0.exe"
    assert path.read_bytes() == _CONTENT
    assert part_seen
    assert progress
    assert [item[0] for item in progress] == sorted(item[0] for item in progress)
    assert progress[-1] == (len(_CONTENT), len(_CONTENT))
    assert [item.name for item in downloads.iterdir()] == ["ZD-WRJ-Setup-0.2.0.exe"]
    records = [record for record in caplog.records if record.message.startswith("update_download")]
    assert records[-1].data["result"] == "ok"
    assert records[-1].data["downloaded"] == len(_CONTENT)


def test_sha256_mismatch_removes_file(http_server, tmp_path) -> None:
    _serve_content(http_server)
    info = _make_info(http_server, sha256="0" * 64)
    downloads = tmp_path / "downloads"
    with pytest.raises(UpdateCheckError) as caught:
        download_installer(info, downloads)
    assert "SHA256" in str(caught.value)
    assert list(downloads.iterdir()) == []


def test_size_mismatch_removes_file(http_server, tmp_path) -> None:
    _serve_content(http_server)
    info = _make_info(http_server, size=len(_CONTENT) + 10)
    downloads = tmp_path / "downloads"
    with pytest.raises(UpdateCheckError) as caught:
        download_installer(info, downloads)
    assert "大小" in str(caught.value)
    assert list(downloads.iterdir()) == []


def test_cancel_removes_partial_file(http_server, tmp_path) -> None:
    content = bytes((index * 13 + 5) & 0xFF for index in range(600_000))
    http_server.serve_bytes(_URL_PATH, content)
    info = _make_info(http_server, content)
    downloads = tmp_path / "downloads"
    cancel = CancelToken()

    def on_progress(downloaded: int, total: int) -> None:
        cancel.cancel("用户取消下载")

    with pytest.raises(Cancelled) as caught:
        download_installer(info, downloads, progress=on_progress, cancel=cancel)
    assert "用户取消下载" in str(caught.value)
    assert list(downloads.iterdir()) == []


def test_pre_cancelled_download_does_nothing(http_server, tmp_path) -> None:
    _serve_content(http_server)
    info = _make_info(http_server)
    downloads = tmp_path / "downloads"
    cancel = CancelToken()
    cancel.cancel("提前取消")
    with pytest.raises(Cancelled):
        download_installer(info, downloads, cancel=cancel)
    assert list(downloads.iterdir()) == []


def test_http_error_raises_chinese_error(http_server, tmp_path) -> None:
    info = _make_info(http_server, installer_url=http_server.url("/missing.exe"))
    downloads = tmp_path / "downloads"
    with pytest.raises(UpdateCheckError) as caught:
        download_installer(info, downloads)
    assert "404" in str(caught.value)
    assert list(downloads.iterdir()) == []


def test_installer_name_with_path_is_reduced_to_filename(http_server, tmp_path) -> None:
    _serve_content(http_server)
    info = _make_info(http_server, installer="sub/../ZD-WRJ-Setup-0.2.0.exe")
    path = download_installer(info, tmp_path)
    assert path.parent == tmp_path
    assert path.read_bytes() == _CONTENT


def test_launch_missing_installer(tmp_path) -> None:
    with pytest.raises(UpdateCheckError) as caught:
        launch_installer(tmp_path / "not-there.exe")
    assert "不存在" in str(caught.value)


def test_launch_existing_installer(monkeypatch, tmp_path) -> None:
    installer = tmp_path / "ZD-WRJ-Setup-0.2.0.exe"
    installer.write_bytes(b"fake installer")
    calls: list[str] = []
    if sys.platform == "win32":
        monkeypatch.setattr(os, "startfile", lambda target: calls.append(target), raising=False)
    else:
        monkeypatch.setattr(subprocess, "Popen", lambda args, **kwargs: calls.append(args[0]))
    launch_installer(installer)
    assert calls == [str(installer)]


def test_launch_failure_raises_chinese_error(monkeypatch, tmp_path) -> None:
    installer = tmp_path / "ZD-WRJ-Setup-0.2.0.exe"
    installer.write_bytes(b"fake installer")

    def fail(target: str) -> None:
        raise OSError("权限不足")

    if sys.platform == "win32":
        monkeypatch.setattr(os, "startfile", fail, raising=False)
    else:
        def fail_popen(args, **kwargs):
            raise OSError("权限不足")

        monkeypatch.setattr(subprocess, "Popen", fail_popen)
    with pytest.raises(UpdateCheckError) as caught:
        launch_installer(installer)
    assert "权限不足" in str(caught.value)


def test_launch_logs_event(monkeypatch, tmp_path, caplog) -> None:
    caplog.set_level(logging.INFO, logger="zdwrj.update.installer")
    installer = tmp_path / "ZD-WRJ-Setup-0.2.0.exe"
    installer.write_bytes(b"fake installer")
    if sys.platform == "win32":
        monkeypatch.setattr(os, "startfile", lambda target: None, raising=False)
    else:
        monkeypatch.setattr(subprocess, "Popen", lambda args, **kwargs: None)
    launch_installer(installer)
    records = [record for record in caplog.records if record.message.startswith("update_launch")]
    assert records
    assert records[-1].data["path"] == str(installer)
