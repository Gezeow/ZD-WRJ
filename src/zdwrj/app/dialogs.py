"""导出诊断包对话框。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.session.bundle import default_export_dir
from ..core.session.session import SessionInfo
from .export import ExportOptions


class ExportDialog(QDialog):
    """选择要包含的会话、保存位置和飞行日志选项。

    参数 sessions 为 list_sessions() 的结果（默认勾选最近一个）；default_destination
    为初始保存目录（一般是桌面）。点击“导出”后通过 export_options() 取结果。
    """

    def __init__(
        self,
        sessions: list[SessionInfo],
        default_destination: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("导出诊断包")
        self.resize(600, 440)
        destination = Path(default_destination) if default_destination is not None else default_export_dir()
        layout = QVBoxLayout(self)

        if sessions:
            layout.addWidget(QLabel("选择要包含的会话（默认最近一个，可多选）：", self))
        else:
            layout.addWidget(QLabel(
                "还没有任何诊断会话。将导出软件日志、最近的环境信息与崩溃记录。", self,
            ))
        self._list = QListWidget(self)
        self._list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        for index, info in enumerate(sessions):
            size_mb = info.size / (1024 * 1024)
            text = f"{info.id}    {info.started_at:%Y-%m-%d %H:%M}    {size_mb:.1f} MB"
            if info.identity:
                text += f"    机身标识 {info.identity[:16]}"
            item = QListWidgetItem(text)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if index == 0 else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, info.id)
            self._list.addItem(item)
        layout.addWidget(self._list, 1)

        destination_row = QHBoxLayout()
        destination_row.addWidget(QLabel("保存到：", self))
        self._destination = QLineEdit(str(destination), self)
        destination_row.addWidget(self._destination, 1)
        browse = QPushButton("浏览…", self)
        browse.clicked.connect(self._browse)
        destination_row.addWidget(browse)
        layout.addLayout(destination_row)

        flightlog_row = QHBoxLayout()
        flightlog_row.addWidget(QLabel("飞行日志原文件：", self))
        self._flightlogs = QComboBox(self)
        self._flightlogs.addItem("自动：合计不超过 100 MB 时包含", None)
        self._flightlogs.addItem("包含", True)
        self._flightlogs.addItem("不包含", False)
        flightlog_row.addWidget(self._flightlogs, 1)
        layout.addLayout(flightlog_row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("导出")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "选择诊断包保存位置", self._destination.text(),
        )
        if directory:
            self._destination.setText(directory)

    def export_options(self) -> ExportOptions:
        """返回当前选择对应的导出选项。未勾选会话时 session_ids 为空列表。"""
        session_ids: list[str] = []
        for index in range(self._list.count()):
            item = self._list.item(index)
            if item.checkState() == Qt.CheckState.Checked:
                session_ids.append(str(item.data(Qt.ItemDataRole.UserRole)))
        destination_text = self._destination.text().strip()
        destination = Path(destination_text) if destination_text else default_export_dir()
        return ExportOptions(
            session_ids=session_ids,
            destination=destination,
            include_flightlogs=self._flightlogs.currentData(),
        )
