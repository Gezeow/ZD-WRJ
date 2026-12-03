"""v0.1 占位窗口：显示版本号并提供“检查更新”流程。

正式界面由 T-009 实现并替换本模块。本模块在导入时才加载 PySide6，供打包入口
使用；不显示界面的命令行路径（--version、--startup-check）不会依赖它。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.link.cancel import CancelToken, Cancelled
from ..update import (
    UpdateCheckError,
    UpdateInfo,
    check_for_update,
    download_installer,
    launch_installer,
)
from ..version import __version__

_logger = logging.getLogger(__name__)


class _UpdateCheckThread(QThread):
    """后台检查更新，避免界面在等待网络时卡住。"""

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, cancel: CancelToken, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cancel = cancel

    def run(self) -> None:
        try:
            info = check_for_update(__version__, cancel=self._cancel)
        except Cancelled:
            return  # 窗口关闭时取消，不再更新界面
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
        parent: QWidget | None = None,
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


class PlaceholderWindow(QMainWindow):
    """占位主窗口：标题“ZD-WRJ 无人机诊断”、版本号和“检查更新”按钮。

    参数 root 为数据目录，下载的安装包放在其 cache/updates 下。发现新版本时
    询问用户是否下载；下载并校验完成后打开安装向导，随后退出软件。
    """

    def __init__(self, root: Path) -> None:
        super().__init__()
        self._root = Path(root)
        self._cancel = CancelToken()
        self._check_thread: _UpdateCheckThread | None = None
        self._download_thread: _DownloadThread | None = None
        self._progress: QProgressDialog | None = None
        self.setWindowTitle("ZD-WRJ 无人机诊断")
        self.resize(520, 260)
        central = QWidget(self)
        layout = QVBoxLayout(central)
        heading = QLabel("ZD-WRJ 无人机诊断", central)
        heading.setStyleSheet("font-size: 22px; font-weight: 600;")
        version_label = QLabel(f"版本 {__version__}", central)
        self._status = QLabel("就绪", central)
        self._check_button = QPushButton("检查更新", central)
        self._check_button.clicked.connect(self._check_for_update)
        layout.addWidget(heading)
        layout.addWidget(version_label)
        layout.addWidget(self._status)
        layout.addStretch(1)
        layout.addWidget(self._check_button)
        self.setCentralWidget(central)

    # ------------------------------------------------------------ 检查更新

    def _check_for_update(self) -> None:
        if self._check_thread is not None and self._check_thread.isRunning():
            return
        self._check_button.setEnabled(False)
        self._status.setText("正在检查更新…")
        self._cancel = CancelToken()
        thread = _UpdateCheckThread(self._cancel, self)
        thread.succeeded.connect(self._on_update_checked)
        thread.failed.connect(self._on_update_failed)
        thread.finished.connect(self._on_check_finished)
        thread.finished.connect(thread.deleteLater)
        self._check_thread = thread
        thread.start()

    def _on_check_finished(self) -> None:
        self._check_thread = None
        self._check_button.setEnabled(True)

    def _on_update_checked(self, info: object) -> None:
        if info is None:
            self._status.setText("已是最新版本")
            QMessageBox.information(self, "检查更新", f"当前已是最新版本（{__version__}）。")
            return
        assert isinstance(info, UpdateInfo)
        self._status.setText(f"发现新版本 {info.version}")
        notes = info.notes.strip() or "（本次发布没有提供更新说明）"
        megabytes = info.size / (1024 * 1024)
        answer = QMessageBox.question(
            self, "发现新版本",
            f"发现新版本 {info.version}（安装包约 {megabytes:.1f} MB）。\n\n{notes}\n\n"
            "是否下载并打开安装向导？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._status.setText("已取消更新")
            return
        self._start_download(info)

    def _on_update_failed(self, message: str) -> None:
        self._status.setText("检查更新失败")
        QMessageBox.warning(self, "检查更新失败", message)

    # -------------------------------------------------------------- 下载

    def _start_download(self, info: UpdateInfo) -> None:
        destination = self._root / "cache" / "updates"
        self._cancel = CancelToken()
        thread = _DownloadThread(info, destination, self._cancel, self)
        progress = QProgressDialog("正在下载安装包…", "取消", 0, 100, self)
        progress.setWindowTitle("下载更新")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.canceled.connect(self._cancel_download)
        thread.progress_changed.connect(self._on_download_progress)
        thread.succeeded.connect(self._on_download_succeeded)
        thread.failed.connect(self._on_download_failed)
        thread.cancelled.connect(self._on_download_cancelled)
        thread.finished.connect(self._on_download_finished)
        thread.finished.connect(thread.deleteLater)
        self._download_thread = thread
        self._progress = progress
        self._status.setText(f"正在下载 {info.version}…")
        progress.show()
        thread.start()

    def _on_download_progress(self, downloaded: int, total: int) -> None:
        if self._progress is not None and total > 0:
            self._progress.setValue(min(100, int(downloaded * 100 / total)))

    def _cancel_download(self) -> None:
        if self._download_thread is not None and self._download_thread.isRunning():
            self._download_thread.cancel()

    def _close_progress(self) -> None:
        if self._progress is not None:
            self._progress.close()
            self._progress = None

    def _on_download_succeeded(self, path: str) -> None:
        self._close_progress()
        try:
            launch_installer(path)
        except UpdateCheckError as error:
            self._status.setText("启动安装向导失败")
            QMessageBox.warning(self, "启动安装向导失败", str(error))
            return
        self._status.setText("安装向导已打开")
        QMessageBox.information(self, "安装程序已启动", "请按安装向导完成更新。软件将退出。")
        QApplication.quit()

    def _on_download_failed(self, message: str) -> None:
        self._close_progress()
        self._status.setText("下载失败")
        QMessageBox.warning(self, "下载安装包失败", message)

    def _on_download_cancelled(self) -> None:
        self._close_progress()
        self._status.setText("已取消下载")

    def _on_download_finished(self) -> None:
        self._download_thread = None
        self._check_button.setEnabled(True)

    # -------------------------------------------------------------- 生命周期

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 规定的虚函数名
        """关闭窗口时取消正在进行的网络操作并等待线程收尾。"""
        self._cancel.cancel("窗口已关闭")
        if self._download_thread is not None:
            self._download_thread.cancel()
        for thread in (self._check_thread, self._download_thread):
            if thread is not None and thread.isRunning():
                thread.wait(1500)
        super().closeEvent(event)
