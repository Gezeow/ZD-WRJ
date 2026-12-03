"""检查更新：后台失败不弹窗、手动失败弹窗（使用本机临时 HTTP 服务器）。"""

from __future__ import annotations

import re

from PySide6.QtWidgets import QMessageBox

from helpers import process_events_until
from zdwrj.app.settings import Settings

_CHINESE = re.compile(r"[\u4e00-\u9fff]")


def _patch_message_boxes(monkeypatch, calls: list[tuple[str, tuple[object, ...]]]) -> None:
    def record(kind: str):
        def call(*args, **kwargs):
            calls.append((kind, args))
            return None
        return staticmethod(call)

    monkeypatch.setattr(QMessageBox, "warning", record("warning"))
    monkeypatch.setattr(QMessageBox, "information", record("information"))


def test_background_update_failure_only_updates_status(
    window_factory, failure_server, monkeypatch,
) -> None:
    calls: list[tuple[str, tuple[object, ...]]] = []
    _patch_message_boxes(monkeypatch, calls)
    window = window_factory(
        update_url=failure_server.url,
        auto_update_delay_ms=50,
        settings=Settings(auto_check_update=True),
    )
    assert process_events_until(
        lambda: "无法检查更新" in window.status_message.text(), timeout=20,
    ), window.status_message.text()
    assert calls == [], "后台检查更新失败不应弹窗"


def test_manual_update_failure_shows_chinese_dialog(
    window_factory, failure_server, monkeypatch,
) -> None:
    calls: list[tuple[str, tuple[object, ...]]] = []
    _patch_message_boxes(monkeypatch, calls)
    window = window_factory(update_url=failure_server.url)
    window.update_flow.check(manual=True)
    assert process_events_until(lambda: any(kind == "warning" for kind, _ in calls), timeout=20)
    kind, args = next(item for item in calls if item[0] == "warning")
    assert args[1] == "检查更新失败"
    message = str(args[2])
    assert "404" in message
    assert _CHINESE.search(message)
