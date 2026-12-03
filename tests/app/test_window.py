"""主窗口：成功流程、能力表标注、部分失败/跳过、取消、防重复与关闭时取消。"""

from __future__ import annotations

import time

from PySide6.QtWidgets import QMessageBox

from helpers import FakeCollector, process_events_until
from zdwrj.app.presentation import STEP_ORDER


def _wait_finished(window, timeout: float = 20.0) -> bool:
    return process_events_until(
        lambda: window._collection_state != "collecting"
        and (window._collection_thread is None or not window._collection_thread.isRunning()),
        timeout=timeout,
    )


def test_success_flow_shows_steps_vehicle_capability_and_summary(window_factory) -> None:
    window = window_factory(collector=FakeCollector())
    window.show()
    window.connect_button.click()
    assert _wait_finished(window)
    assert window.connect_button.isEnabled()
    assert window._collection_state == "finished"

    statuses = [window.step_table.item(row, 1).text() for row in range(len(STEP_ORDER))]
    assert statuses == ["完成"] * len(STEP_ORDER)
    assert window.vehicle_labels["飞控家族"].text() == "ArduPilot"
    assert window.vehicle_labels["固件版本"].text() == "4.5.7"
    assert "uid" in window.vehicle_labels["机身标识"].text()
    assert "USB" in window.vehicle_labels["连接方式"].text()
    assert window.vehicle_labels["解锁状态"].text() == "未上锁"
    assert window.capability_table.rowCount() == 6

    summary = window.summary_label.text()
    assert "参数：共 3 条" in summary
    assert "录到的信号：3 条" in summary
    assert "飞机上的日志：2 条" in summary
    assert window.reconnect_button.isVisible()
    assert "已完成" in window.status_message.text()
    assert window.progress_bar.value() == 100


def test_priority_capability_row_is_marked(window_factory) -> None:
    window = window_factory(collector=FakeCollector())
    window.show()
    window.connect_button.click()
    assert _wait_finished(window)
    table = window.capability_table
    rows = range(table.rowCount())
    priority_row = next(row for row in rows if "罗盘" in table.item(row, 0).text())
    priority_name = table.item(priority_row, 0).text()
    assert priority_name.startswith("⚠")
    assert table.item(priority_row, 1).text() == "不能"
    assert table.item(priority_row, 2).text() == "应有数据"
    assert "声明存在但无数据" in table.item(priority_row, 3).text()
    assert table.item(priority_row, 0).background().color().name() == "#fff3cd"
    assert "1 项" in window.capability_hint.text()

    gps_row = next(
        row for row in range(table.rowCount()) if "GPS" in table.item(row, 0).text()
    )
    assert not table.item(gps_row, 0).text().startswith("⚠")


def test_partial_failures_and_skips_show_chinese_reasons(window_factory) -> None:
    collector = FakeCollector(
        steps={
            "identify": "failed",
            "params": "skipped",
            "telemetry": "skipped",
            "flightlog_list": "skipped",
        },
        reasons={
            "identify": "未收到固件版本，已按心跳字段识别",
            "params": "飞机已解锁，为安全起见不读取",
            "telemetry": "飞机已解锁，为安全起见不录制",
            "flightlog_list": "飞机已解锁，为安全起见不读取日志列表",
        },
    )
    window = window_factory(collector=collector)
    window.show()
    window.connect_button.click()
    assert _wait_finished(window)
    assert window._collection_state == "finished"

    assert window.step_table.item(2, 1).text() == "失败"
    assert "未收到固件版本" in window.step_table.item(2, 2).text()
    for row in (4, 5, 6):
        assert window.step_table.item(row, 1).text() == "跳过"
    assert "飞机已解锁" in window.step_table.item(4, 2).text()
    assert "已完成" in window.status_message.text()


def test_cancel_recovers_ui_within_three_seconds(window_factory) -> None:
    collector = FakeCollector(delay_s=0.2)
    window = window_factory(collector=collector)
    window.show()
    window.connect_button.click()
    assert process_events_until(
        lambda: collector.started.is_set() and window.cancel_button.isVisible(), timeout=10,
    )
    started = time.monotonic()
    window.cancel_button.click()
    assert process_events_until(
        lambda: window.connect_button.isEnabled() and window._collection_state == "cancelled",
        timeout=10,
    )
    assert time.monotonic() - started < 3.0
    assert collector.cancelled_seen
    assert not window.cancel_button.isVisible()
    session = collector.last_session
    assert session is not None
    assert (session.dir / "summary.json").is_file(), "取消后会话应已关闭"
    assert any(window.step_table.item(row, 1).text() == "跳过" for row in range(8))


def test_second_click_while_collecting_is_ignored(window_factory) -> None:
    collector = FakeCollector(delay_s=0.1)
    window = window_factory(collector=collector)
    window.show()
    window.connect_button.click()
    assert process_events_until(collector.started.is_set, timeout=10)
    window.connect_button.click()  # 按钮已禁用，点击无效
    window._start_collection()  # 直接调用也不能启动第二次
    assert collector.calls == 1
    assert not window.connect_button.isEnabled()
    assert _wait_finished(window)


def test_link_interrupted_after_collection_shows_reconnect_hint(window_factory) -> None:
    collector = FakeCollector(
        steps={"connect": "failed", "identify": "skipped", "capability": "skipped"},
        reasons={"connect": "与飞机的连接中断", "identify": "未执行", "capability": "未执行"},
    )
    window = window_factory(collector=collector)
    window.show()
    window.connect_button.click()
    assert _wait_finished(window)
    assert window._collection_state == "link_lost"
    assert "链路中断" in window.status_message.text()
    assert window.link_note.isVisible()
    assert "重新连接" in window.link_note.text()
    assert window.reconnect_button.isVisible()


def test_udp_link_shows_reconnect_hint(window_factory) -> None:
    collector = FakeCollector(link_type="udp")
    window = window_factory(collector=collector)
    window.show()
    window.connect_button.click()
    assert _wait_finished(window)
    assert window.link_note.isVisible()
    assert "UDP" in window.link_note.text()
    assert "重新连接" in window.link_note.text()


def test_unexpected_error_message_is_chinese(window_factory, monkeypatch) -> None:
    window = window_factory()
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        QMessageBox, "warning",
        staticmethod(lambda *args, **kwargs: calls.append(args)),
    )
    window.show_unexpected_error()
    assert calls
    assert calls[0][1] == "程序遇到错误"
    assert "导出诊断包" in str(calls[0][2])


def test_close_while_collecting_asks_and_cancels(window_factory, monkeypatch) -> None:
    collector = FakeCollector(delay_s=0.25)
    window = window_factory(collector=collector)
    window.show()
    window.connect_button.click()
    assert process_events_until(collector.started.is_set, timeout=10)
    asked: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *args, **kwargs: asked.append(args) or QMessageBox.StandardButton.Yes),
    )
    started = time.monotonic()
    window.close()
    elapsed = time.monotonic() - started
    assert asked, "关闭正在采集的窗口应先询问"
    assert elapsed < 3.5
    assert collector.cancelled_seen
    session = collector.last_session
    assert session is not None and (session.dir / "summary.json").is_file()
    assert not window.isVisible()
