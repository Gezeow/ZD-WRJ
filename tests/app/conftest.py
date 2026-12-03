"""界面测试夹具：离屏 Qt、临时数据目录、主窗口工厂与本地更新服务器。"""

from __future__ import annotations

import os

# 必须在导入 PySide6 之前设置，保证 CI 无显示器时也能创建 QApplication。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from helpers import FailureHttpServer
from zdwrj.app.settings import Settings
from zdwrj.app.window import MainWindow
from zdwrj.core.session.session import Session
from zdwrj.update import LATEST_URL


@pytest.fixture(autouse=True)
def skip_session_environment(monkeypatch) -> None:
    """界面测试不启动会话环境采集子进程（环境采集由 T-006 的测试覆盖）。"""
    monkeypatch.setattr(Session, "_record_environment", lambda self, root: None)


@pytest.fixture(scope="session")
def qapp() -> Iterator[QApplication]:
    """整个测试会话共用一个 QApplication（离屏渲染）。"""
    application = QApplication.instance()
    if application is None:
        application = QApplication([])
    yield application


def dispose_window(window: MainWindow) -> None:
    """测试结束时安全清理窗口：取消进行中的任务，避免弹出的对话框阻塞。"""
    thread = window._collection_thread
    if thread is not None and thread.isRunning():
        thread.cancel()
        thread.wait(3000)
    window.update_flow.shutdown()
    window.hide()
    window.deleteLater()


@pytest.fixture
def window_factory(tmp_path: Path, qapp: QApplication) -> Iterator[Callable[..., MainWindow]]:
    """返回创建主窗口的工厂；默认关闭自动检查更新并指向临时数据目录。"""
    windows: list[MainWindow] = []

    def make(
        *,
        collector: Callable[..., object] | None = None,
        settings: Settings | None = None,
        data_dir: Path | None = None,
        update_url: str = LATEST_URL,
        auto_update_delay_ms: int = 60000,
    ) -> MainWindow:
        root = Path(data_dir) if data_dir is not None else tmp_path / "data"
        root.mkdir(parents=True, exist_ok=True)
        window = MainWindow(
            root,
            collector=collector,
            settings=settings if settings is not None else Settings(auto_check_update=False),
            update_url=update_url,
            auto_update_delay_ms=auto_update_delay_ms,
        )
        windows.append(window)
        return window

    yield make
    for window in windows:
        dispose_window(window)
    QApplication.processEvents()


@pytest.fixture
def failure_server() -> Iterator[FailureHttpServer]:
    """返回对任何请求都回 404 的本机 HTTP 服务器（用于检查更新失败测试）。"""
    server = FailureHttpServer()
    yield server
    server.stop()
