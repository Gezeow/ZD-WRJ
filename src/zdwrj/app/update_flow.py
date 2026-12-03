"""检查更新与下载安装包的界面流程（沿用 T-008 的 update 模块）。

失败时：手动检查弹窗显示中文原因；启动后的自动检查只在状态栏提示“无法检查
更新”，不打扰用户。发现新版本时显示版本与更新说明，询问后下载并打开安装向导。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox, QProgressDialog

from ..core.link.cancel import CancelToken, Cancelled
from ..update import (
    LATEST_URL,
    UpdateCheckError,
    UpdateInfo,
    check_for_update,
    download_installer,
    launch_installer,
)
from ..version import __version__

_logger = logging.getLogger(__name__)


class _CheckThread(QThread):
    """后台检查更新。"""

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, url: str, cancel: CancelToken, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._url = url
        self._cancel = cancel

    def run(self) -> None:
        try:
            info = check_for_update(__version__, url=self._url, cancel=self._cancel)
        except Cancelled:
            return  # 窗口关闭或取消，不再更新界面
        except UpdateCheckError as error:
            self.failed.emit(str(error))
        except Exception:
            _logger.exception("update_check_ui_failed 界面检查更新时发生未知错误")
            self.failed.emit("检查更新时发生未知错误，详情见日志。")
        else:
            self.succeeded.emit(info)


class _DownloadThread(QThread):
    """后台下载安装包并报告进度。"""

    progress_changed = Signal(int, int)
    succeeded = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self, info: UpdateInfo, destination: Path, cancel: CancelToken,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._info = info
        self._destination = destination
        self._cancel = cancel

    def cancel(self) -> None:
        """请求取消下载。"""
        self._cancel.cancel("用户取消下载")

    def run(self) -> None:
        try:
            path = download_installer(
                self._info, self._destination,
                progress=self._emit_progress, cancel=self._cancel,
            )
        except Cancelled:
            self.cancelled.emit()
        except UpdateCheckError as error:
            self.failed.emit(str(error))
        except Exception:
            _logger.exception("update_download_ui_failed 界面下载安装包时发生未知错误")
            self.failed.emit("下载安装包时发生未知错误，详情见日志。")
        else:
            self.succeeded.emit(str(path))

    def _emit_progress(self, downloaded: int, total: int) -> None:
        self.progress_changed.emit(downloaded, total)


class UpdateFlow(QObject):
    """驱动“检查更新 → 询问 → 下载 → 打开安装向导”的界面流程。

    参数 window 为父窗口；data_dir 为数据目录（安装包下载到其 cache/updates 下）；
    url 为 latest.json 地址（测试时可指向本机临时 HTTP 服务器）。
    """

    status_changed = Signal(str)

    def __init__(
        self, window: QMainWindow, data_dir: Path, *, url: str = LATEST_URL,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent if parent is not None else window)
        self._window = window
        self._data_dir = Path(data_dir)
        self._url = url
        self._check_thread: _CheckThread | None = None
        self._download_thread: _DownloadThread | None = None
        self._cancel: CancelToken | None = None
        self._dialog: QProgressDialog | None = None
        self._auto_timer: QTimer | None = None
        self._manual = False

    def schedule_auto_check(self, delay_ms: int) -> None:
        """在 delay_ms 毫秒后自动检查一次更新（失败不弹窗）。"""
        self._auto_timer = QTimer(self)
        self._auto_timer.setSingleShot(True)
        self._auto_timer.timeout.connect(lambda: self.check(manual=False))
        self._auto_timer.start(max(0, int(delay_ms)))

    def check(self, *, manual: bool) -> None:
        """检查更新。manual 为真时失败弹窗，否则只在状态栏提示。"""
        if self._check_thread is not None and self._check_thread.isRunning():
            return
        self._manual = manual
        cancel = CancelToken()
        self._cancel = cancel
        thread = _CheckThread(self._url, cancel, self)
        thread.succeeded.connect(self._on_checked)
        thread.failed.connect(self._on_check_failed)
        thread.finished.connect(self._on_check_finished)
        thread.finished.connect(thread.deleteLater)
        self._check_thread = thread
        if manual:
            self.status_changed.emit("正在检查更新…")
        thread.start()

    def _on_check_finished(self) -> None:
        self._check_thread = None

    def _on_check_failed(self, message: str) -> None:
        if self._manual:
            QMessageBox.warning(self._window, "检查更新失败", message)
        else:
            _logger.info("update_check_background_failed 后台检查更新失败", extra={
                "data": {"error": message},
            })
            self.status_changed.emit("无法检查更新")

    def _on_checked(self, info: object) -> None:
        if info is None:
            if self._manual:
                QMessageBox.information(
                    self._window, "检查更新", f"当前已是最新版本（{__version__}）。",
                )
            self.status_changed.emit("已是最新版本")
            return
        if not isinstance(info, UpdateInfo):  # 防御：接口异常时只当未知
            _logger.error("update_check_invalid_info 更新检查返回了意外结果", extra={
                "data": {"type": type(info).__name__},
            })
            self.status_changed.emit("无法检查更新")
            return
        self.status_changed.emit(f"发现新版本 {info.version}")
        notes = (info.notes or "").strip() or "（本次发布没有提供更新说明）"
        megabytes = info.size / (1024 * 1024)
        answer = QMessageBox.question(
            self._window, "发现新版本",
            f"发现新版本 {info.version}（安装包约 {megabytes:.1f} MB）。\n\n{notes}\n\n"
            "是否下载并打开安装向导？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status_changed.emit("已取消更新")
            return
        self._start_download(info)

    def _start_download(self, info: UpdateInfo) -> None:
        destination = self._data_dir / "cache" / "updates"
        cancel = CancelToken()
        self._cancel = cancel
        thread = _DownloadThread(info, destination, cancel, self)
        dialog = QProgressDialog("正在下载安装包…", "取消", 0, 100, self._window)
        dialog.setWindowTitle("下载更新")
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.canceled.connect(thread.cancel)
        thread.progress_changed.connect(self._on_download_progress)
        thread.succeeded.connect(self._on_download_succeeded)
        thread.failed.connect(self._on_download_failed)
        thread.cancelled.connect(self._on_download_cancelled)
        thread.finished.connect(thread.deleteLater)
        self._download_thread = thread
        self._dialog = dialog
        self.status_changed.emit(f"正在下载 {info.version}…")
        dialog.show()
        thread.start()

    def _on_download_progress(self, downloaded: int, total: int) -> None:
        if self._dialog is not None and total > 0:
            self._dialog.setValue(min(100, int(downloaded * 100 / total)))

    def _close_dialog(self) -> None:
        if self._dialog is not None:
            self._dialog.close()
            self._dialog = None

    def _on_download_succeeded(self, installer_path: str) -> None:
        self._close_dialog()
        try:
            launch_installer(installer_path)
        except UpdateCheckError as error:
            QMessageBox.warning(self._window, "启动安装向导失败", str(error))
            self.status_changed.emit("启动安装向导失败")
            return
        self.status_changed.emit("安装向导已打开")
        QMessageBox.information(
            self._window, "安装程序已启动", "请按安装向导完成更新。软件将退出。",
        )
        QApplication.quit()

    def _on_download_failed(self, message: str) -> None:
        self._close_dialog()
        self.status_changed.emit("下载安装包失败")
        QMessageBox.warning(self._window, "下载安装包失败", message)

    def _on_download_cancelled(self) -> None:
        self._close_dialog()
        self.status_changed.emit("已取消下载")

    def shutdown(self) -> None:
        """取消进行中的网络操作并等待线程收尾（窗口关闭时调用）。"""
        if self._auto_timer is not None:
            self._auto_timer.stop()
        if self._cancel is not None:
            self._cancel.cancel("窗口已关闭")
        for thread in (self._check_thread, self._download_thread):
            if thread is not None and thread.isRunning():
                thread.wait(1500)
        self._close_dialog()
