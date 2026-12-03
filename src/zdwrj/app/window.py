"""v0.1 主窗口：连接并采集、结果展示、导出诊断包、检查更新。

采集使用 T-007 定义的 `run_v01_collection` 接口；界面通过构造参数注入采集函数，
测试时使用假采集函数，生产环境默认在真正开始采集时才导入 T-007 的真实实现。

线程约定：采集、导出、检查更新都在工作线程中执行，通过 Qt 信号回到界面线程；
界面线程只做界面更新与轻量文件读取（会话产物在采集结束后读取）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QAction, QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.session.bundle import default_export_dir
from ..core.session.session import Session, list_sessions
from ..update import LATEST_URL
from ..version import __version__
from .collection import CollectionThread, CollectionUnavailableError, default_collector
from .dialogs import ExportDialog
from .export import ExportOptions, ExportThread
from .presentation import (
    STEP_LABELS,
    STEP_ORDER,
    CollectionReport,
    build_step_views,
    load_report,
    normalize_step_name,
    steps_from_result,
)
from .settings import Settings, load_settings, save_settings
from .update_flow import UpdateFlow

_logger = logging.getLogger(__name__)

_STATUS_BACKGROUND = {
    "waiting": None,
    "running": QColor("#e3f2fd"),
    "ok": QColor("#e8f5e9"),
    "skipped": QColor("#f5f5f5"),
    "failed": QColor("#fdecea"),
}
_PRIORITY_BACKGROUND = QColor("#fff3cd")
_EMPTY = "—"

# 简洁的浅色样式：表格、分组框与主按钮，保持系统字体。
_STYLE_SHEET = """
QWidget#headerBar {
    background: #f7f9fc;
    border: 1px solid #e1e6ee;
    border-radius: 8px;
}
QGroupBox {
    border: 1px solid #d6dbe3;
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 8px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #1f3a5f;
}
QTableWidget {
    border: 1px solid #d6dbe3;
    border-radius: 4px;
    gridline-color: #e6e9ee;
}
QHeaderView::section {
    background: #f2f4f7;
    border: none;
    border-bottom: 1px solid #d6dbe3;
    padding: 4px 6px;
    font-weight: 600;
}
QPushButton {
    padding: 6px 14px;
    border: 1px solid #c4c9d1;
    border-radius: 5px;
    background: #ffffff;
}
QPushButton:hover {
    background: #eef3fa;
}
QPushButton:disabled {
    color: #9aa3ae;
    background: #f4f5f7;
}
QPushButton#primaryButton {
    background: #1f6feb;
    color: #ffffff;
    border: none;
    border-radius: 6px;
    padding: 10px 22px;
    font-size: 15px;
    font-weight: 600;
}
QPushButton#primaryButton:hover {
    background: #185bd0;
}
QPushButton#primaryButton:disabled {
    background: #a9bfe3;
    color: #f2f4f7;
}
QProgressBar {
    border: 1px solid #d6dbe3;
    border-radius: 5px;
    background: #f6f7f9;
    text-align: center;
    min-height: 18px;
}
QProgressBar::chunk {
    background: #1f6feb;
    border-radius: 4px;
}
QStatusBar {
    border-top: 1px solid #e1e6ee;
}
"""


class MainWindow(QMainWindow):
    """v0.1 正式界面。

    参数 data_dir 为数据目录；collector 为可注入的采集函数（默认使用 T-007 的
    真实实现）；update_url 为更新清单地址（测试时可指向本机 HTTP 服务器）；
    auto_update_delay_ms 为启动后自动检查更新的延迟；settings 为已读取的设置
    （不传时从数据目录读取）。
    """

    def __init__(
        self,
        data_dir: Path,
        *,
        collector: Callable[..., object] | None = None,
        update_url: str = LATEST_URL,
        auto_update_delay_ms: int = 5000,
        settings: Settings | None = None,
    ) -> None:
        super().__init__()
        self._root = Path(data_dir)
        self._collector = collector
        self._settings = settings if settings is not None else load_settings(self._root)
        self._session: Session | None = None
        self._collection_thread: CollectionThread | None = None
        self._export_thread: ExportThread | None = None
        self._report: CollectionReport | None = None
        self._last_session_dir: Path | None = None
        self._step_statuses = {step: "waiting" for step in STEP_ORDER}
        self._step_reasons = {step: "" for step in STEP_ORDER}
        self._collection_state = "idle"
        self._link_interrupted = False

        self.setWindowTitle("ZD-WRJ 无人机诊断")
        self.setMinimumSize(900, 600)
        self.resize(1040, 760)
        self._build_ui()
        self._build_menus()
        self._restore_settings()
        self.setStyleSheet(_STYLE_SHEET)

        self.update_flow = UpdateFlow(self, self._root, url=update_url)
        self.update_flow.status_changed.connect(self._set_status)
        if self._settings.auto_check_update:
            self.update_flow.schedule_auto_check(auto_update_delay_ms)
        self._set_status("未连接")

    # ------------------------------------------------------------------ 界面

    def _build_ui(self) -> None:
        central = QWidget(self)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(14, 12, 14, 10)
        outer.setSpacing(10)
        outer.addWidget(self._build_header(central))
        outer.addWidget(self._build_progress(central))
        outer.addWidget(self._build_results(central), 1)
        outer.addLayout(self._build_bottom_actions(central))
        self.setCentralWidget(central)

        status_bar = self.statusBar()
        self.status_message = QLabel("未连接", self)
        status_bar.addWidget(self.status_message, 1)
        self.data_dir_label = QLabel(str(self._root), self)
        self.data_dir_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.data_dir_label.setToolTip("数据目录（会话、日志、缓存）")
        status_bar.addPermanentWidget(self.data_dir_label)

    def _build_header(self, parent: QWidget) -> QWidget:
        header = QWidget(parent)
        header.setObjectName("headerBar")
        row = QHBoxLayout(header)
        row.setContentsMargins(14, 10, 14, 10)
        title_column = QVBoxLayout()
        self.title_label = QLabel("ZD-WRJ 无人机诊断", header)
        self.title_label.setStyleSheet("font-size: 22px; font-weight: 600;")
        self.version_label = QLabel(f"版本 {__version__}", header)
        self.version_label.setStyleSheet("color: #666;")
        title_column.addWidget(self.title_label)
        title_column.addWidget(self.version_label)
        row.addLayout(title_column)
        row.addStretch(1)
        self.connect_button = QPushButton("连接并采集", header)
        self.connect_button.setObjectName("primaryButton")
        self.connect_button.setMinimumSize(170, 46)
        self.connect_button.clicked.connect(self._start_collection)
        row.addWidget(self.connect_button)

        options = QHBoxLayout()
        self.scan_checkbox = QCheckBox("扫描其他串口", header)
        self.scan_checkbox.setToolTip(
            "默认只探测已知飞控和网络端点。仅在使用数传电台或非标准飞控时勾选。",
        )
        scan_hint = QLabel("仅在用数传电台或非标准飞控时勾选", header)
        scan_hint.setStyleSheet("color: #666;")
        options.addWidget(self.scan_checkbox)
        options.addWidget(scan_hint)
        options.addStretch(1)

        container = QWidget(parent)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(header)
        layout.addLayout(options)
        return container

    def _build_progress(self, parent: QWidget) -> QWidget:
        group = QGroupBox("采集进度", parent)
        layout = QVBoxLayout(group)
        self.step_table = QTableWidget(len(STEP_ORDER), 3, group)
        self.step_table.setHorizontalHeaderLabels(["步骤", "状态", "说明"])
        self.step_table.verticalHeader().setVisible(False)
        self.step_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.step_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.step_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.step_table.verticalHeader().setVisible(False)
        self.step_table.verticalHeader().setDefaultSectionSize(24)
        self.step_table.setFixedHeight(len(STEP_ORDER) * 24 + 36)
        self.step_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.step_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self.step_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.step_table.setColumnWidth(0, 96)
        self.step_table.setColumnWidth(1, 72)
        layout.addWidget(self.step_table)

        self.progress_bar = QProgressBar(group)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        layout.addWidget(self.progress_bar)

        message_row = QHBoxLayout()
        self.current_message = QLabel("尚未开始采集", group)
        self.current_message.setWordWrap(True)
        self.cancel_button = QPushButton("取消", group)
        self.cancel_button.setVisible(False)
        self.cancel_button.clicked.connect(self._cancel_collection)
        message_row.addWidget(self.current_message, 1)
        message_row.addWidget(self.cancel_button)
        layout.addLayout(message_row)
        self._refresh_step_table()
        return group

    def _build_results(self, parent: QWidget) -> QWidget:
        scroll = QScrollArea(parent)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        container = QWidget(scroll)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.vehicle_group = QGroupBox("飞机信息", container)
        form = QFormLayout(self.vehicle_group)
        self.vehicle_labels: dict[str, QLabel] = {}
        for name in ("飞控家族", "固件版本", "板卡", "机身标识", "连接方式", "解锁状态"):
            value = QLabel(_EMPTY, self.vehicle_group)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(f"{name}：", value)
            self.vehicle_labels[name] = value
        layout.addWidget(self.vehicle_group)

        self.capability_group = QGroupBox("能力表（声明存在却无数据的项目会醒目标出）", container)
        capability_layout = QVBoxLayout(self.capability_group)
        self.capability_hint = QLabel("采集结束后显示每项检查能力。", self.capability_group)
        self.capability_hint.setStyleSheet("color: #666;")
        self.capability_table = QTableWidget(0, 4, self.capability_group)
        self.capability_table.setHorizontalHeaderLabels(["检查项", "能否检查", "是否应有", "原因"])
        self.capability_table.verticalHeader().setVisible(False)
        self.capability_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.capability_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.capability_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.capability_table.verticalHeader().setVisible(False)
        self.capability_table.verticalHeader().setDefaultSectionSize(24)
        self.capability_table.setMinimumHeight(190)
        cap_header = self.capability_table.horizontalHeader()
        for column in range(3):
            cap_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        cap_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        capability_layout.addWidget(self.capability_hint)
        capability_layout.addWidget(self.capability_table)
        layout.addWidget(self.capability_group, 1)

        self.summary_group = QGroupBox("采集概况", container)
        summary_layout = QVBoxLayout(self.summary_group)
        self.summary_label = QLabel("尚未采集。点击右上角“连接并采集”开始。", self.summary_group)
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary_layout.addWidget(self.summary_label)
        layout.addWidget(self.summary_group)

        self.link_note = QLabel("", container)
        self.link_note.setWordWrap(True)
        self.link_note.setStyleSheet("color: #8a5a00;")
        self.link_note.setVisible(False)
        layout.addWidget(self.link_note)
        layout.addStretch(1)

        scroll.setWidget(container)
        return scroll

    def _build_bottom_actions(self, parent: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        self.export_button = QPushButton("导出诊断包", parent)
        self.export_button.setToolTip("随时可用，包括从未连接过的情况")
        self.export_button.clicked.connect(self._export_bundle)
        self.open_folder_button = QPushButton("打开本次记录所在文件夹", parent)
        self.open_folder_button.setEnabled(False)
        self.open_folder_button.clicked.connect(self._open_session_folder)
        self.reconnect_button = QPushButton("重新连接", parent)
        self.reconnect_button.setVisible(False)
        self.reconnect_button.clicked.connect(self._start_collection)
        row.addWidget(self.export_button)
        row.addWidget(self.open_folder_button)
        row.addStretch(1)
        row.addWidget(self.reconnect_button)
        return row

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("文件")
        open_data_action = QAction("打开数据目录", self)
        open_data_action.triggered.connect(self._open_data_dir)
        file_menu.addAction(open_data_action)
        file_menu.addSeparator()
        exit_action = QAction("退出", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        help_menu = self.menuBar().addMenu("帮助")
        export_action = QAction("导出诊断包", self)
        export_action.triggered.connect(self._export_bundle)
        help_menu.addAction(export_action)
        update_action = QAction("检查更新", self)
        update_action.triggered.connect(lambda: self.update_flow.check(manual=True))
        help_menu.addAction(update_action)
        about_action = QAction("关于", self)
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    def _restore_settings(self) -> None:
        self.scan_checkbox.setChecked(self._settings.scan_unknown_ports)
        self.scan_checkbox.toggled.connect(self._on_scan_unknown_toggled)

    # ------------------------------------------------------------ 采集流程

    def _reset_collection_ui(self) -> None:
        self._step_statuses = {step: "waiting" for step in STEP_ORDER}
        self._step_reasons = {step: "" for step in STEP_ORDER}
        self._link_interrupted = False
        self._refresh_step_table()
        self.progress_bar.setValue(0)
        self.current_message.setText("正在准备…")
        for label in self.vehicle_labels.values():
            label.setText(_EMPTY)
        self.capability_table.setRowCount(0)
        self.capability_hint.setText("采集结束后显示每项检查能力。")
        self.summary_label.setText("正在采集…")
        self.link_note.setVisible(False)
        self.link_note.setText("")

    def _start_collection(self) -> None:
        if self._collection_thread is not None and self._collection_thread.isRunning():
            return
        try:
            collector = self._collector if self._collector is not None else default_collector()
        except CollectionUnavailableError as error:
            _logger.warning("collection_unavailable 无法开始采集：%s", error)
            QMessageBox.warning(self, "无法开始采集", str(error))
            return
        try:
            session = Session.create(self._root)
        except OSError:
            _logger.exception("session_create_failed 无法创建诊断会话")
            QMessageBox.warning(self, "无法开始采集", "无法创建本次诊断会话目录，详情见日志。")
            return
        self._session = session
        self._last_session_dir = session.dir
        self._report = None
        self._reset_collection_ui()
        self._collection_state = "collecting"
        self._set_collecting(True)
        self._set_status("采集中…")
        self.reconnect_button.setVisible(False)
        self.open_folder_button.setEnabled(True)

        thread = CollectionThread(session, collector, self.scan_checkbox.isChecked(), self)
        thread.progress.connect(self._on_collection_progress)
        thread.completed.connect(self._on_collection_completed)
        thread.finished.connect(lambda: self._on_collection_finished(thread))
        thread.finished.connect(thread.deleteLater)
        self._collection_thread = thread
        thread.start()

    def _on_collection_progress(self, step_name: str, fraction: float, message: str) -> None:
        step = normalize_step_name(step_name)
        if step is not None:
            earlier = STEP_ORDER[: STEP_ORDER.index(step)]
            for name in earlier:
                if self._step_statuses[name] in ("waiting", "running"):
                    self._step_statuses[name] = "ok"
                    self._step_reasons[name] = ""
            self._step_statuses[step] = "running"
            if message:
                self._step_reasons[step] = message
            self.current_message.setText(message or f"正在{STEP_LABELS[step]}…")
        elif message:
            self.current_message.setText(message)
        self.progress_bar.setValue(int(round(fraction * 100)))
        self._refresh_step_table()

    def _on_collection_completed(self, result: object, status: str, message: str) -> None:
        session_dir = self._session.dir if self._session is not None else self._last_session_dir
        final_views = steps_from_result(result)
        for view in final_views:
            self._step_statuses[view.step] = view.status
            self._step_reasons[view.step] = view.reason
        self._link_interrupted = False
        if status == "cancelled":
            for step in STEP_ORDER:
                if self._step_statuses[step] in ("waiting", "running"):
                    self._step_statuses[step] = "skipped"
                    self._step_reasons[step] = "用户取消采集"
            self._collection_state = "cancelled"
            status_text = "已取消采集"
        elif status == "failed":
            self._link_interrupted = "中断" in message or "连接中断" in message
            for step in STEP_ORDER:
                if self._step_statuses[step] == "running":
                    self._step_statuses[step] = "failed"
                    self._step_reasons[step] = message or "采集中止"
                elif self._step_statuses[step] == "waiting":
                    self._step_statuses[step] = "skipped"
                    self._step_reasons[step] = "未执行（采集已中止）"
            if self._link_interrupted:
                self._collection_state = "link_lost"
                status_text = "链路中断"
            else:
                self._collection_state = "failed"
                status_text = "采集失败"
        else:
            for step in STEP_ORDER:
                if self._step_statuses[step] in ("waiting", "running"):
                    self._step_statuses[step] = "ok"
                    self._step_reasons[step] = ""
            self._collection_state = "finished"
            status_text = "已完成，连接已关闭"

        final_steps = build_step_views(self._step_statuses, self._step_reasons)
        # 正常结束但结果里有“连接中断”的失败步骤时，按链路中断展示（任务单 3.3）。
        report = load_report(
            session_dir, result=result, steps=final_steps,
            link_interrupted=None if status == "ok" else self._link_interrupted,
        )
        if status == "ok" and report.link_interrupted:
            self._collection_state = "link_lost"
            self._link_interrupted = True
            status_text = "链路中断"
        self._report = report
        if session_dir is not None:
            self._last_session_dir = session_dir
        self._refresh_step_table()
        self._render_report(report)
        if status == "ok":
            self.progress_bar.setValue(100)
        self.current_message.setText(message or status_text)
        self._set_collecting(False)
        self.reconnect_button.setVisible(True)
        self._set_status(status_text)
        self._update_link_note(report)

    def _update_link_note(self, report: CollectionReport) -> None:
        if report.link_interrupted:
            self.link_note.setText(
                "与飞机的连接中断：请检查线缆或网络后点击“重新连接”，重新执行完整采集。",
            )
            self.link_note.setVisible(True)
        elif report.link_is_udp:
            self.link_note.setText(
                "提示：本次使用 UDP 连接。若更换了网络或飞机重启，请点击“重新连接”。",
            )
            self.link_note.setVisible(True)
        else:
            self.link_note.setVisible(False)

    def _on_collection_finished(self, thread: CollectionThread) -> None:
        if self._collection_thread is thread:
            self._collection_thread = None

    def _cancel_collection(self) -> None:
        if self._collection_thread is None or not self._collection_thread.isRunning():
            return
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText("正在取消…")
        self.current_message.setText("正在取消采集…")
        self._collection_thread.cancel()

    def _set_collecting(self, collecting: bool) -> None:
        self.connect_button.setEnabled(not collecting)
        self.scan_checkbox.setEnabled(not collecting)
        self.cancel_button.setVisible(collecting)
        self.cancel_button.setEnabled(collecting)
        self.cancel_button.setText("取消")

    # ------------------------------------------------------------ 结果展示

    def _refresh_step_table(self) -> None:
        self.step_table.setRowCount(len(STEP_ORDER))
        for row, step in enumerate(STEP_ORDER):
            status = self._step_statuses[step]
            label_item = QTableWidgetItem(STEP_LABELS[step])
            status_item = QTableWidgetItem(
                {"waiting": "等待", "running": "进行中", "ok": "完成",
                 "skipped": "跳过", "failed": "失败"}.get(status, status)
            )
            reason_item = QTableWidgetItem(self._step_reasons[step] or "")
            background = _STATUS_BACKGROUND.get(status)
            if background is not None:
                for item in (label_item, status_item, reason_item):
                    item.setBackground(background)
            if status == "running":
                font = status_item.font()
                font.setBold(True)
                status_item.setFont(font)
            self.step_table.setItem(row, 0, label_item)
            self.step_table.setItem(row, 1, status_item)
            self.step_table.setItem(row, 2, reason_item)

    def _render_report(self, report: CollectionReport) -> None:
        for name, value in report.vehicle_rows:
            label = self.vehicle_labels.get(name)
            if label is not None:
                label.setText(value)

        rows = report.capability
        self.capability_table.setRowCount(len(rows))
        for row, item in enumerate(rows):
            name_item = QTableWidgetItem(("⚠ " if item.priority else "") + item.label)
            can_item = QTableWidgetItem("能" if item.can_check else "不能")
            expected_item = QTableWidgetItem("应有数据" if item.expected else "不应有")
            reason_item = QTableWidgetItem(item.reason or _EMPTY)
            if item.priority:
                font = name_item.font()
                font.setBold(True)
                name_item.setFont(font)
                for cell in (name_item, can_item, expected_item, reason_item):
                    cell.setBackground(_PRIORITY_BACKGROUND)
                name_item.setToolTip("飞控声明该传感器存在，但本次采集没有收到数据")
            self.capability_table.setItem(row, 0, name_item)
            self.capability_table.setItem(row, 1, can_item)
            self.capability_table.setItem(row, 2, expected_item)
            self.capability_table.setItem(row, 3, reason_item)
        if rows:
            priority_count = len(report.priority_rows)
            if priority_count:
                self.capability_hint.setText(
                    f"共 {len(rows)} 项检查；其中 {priority_count} 项声明存在/已配置却无数据（已用 ⚠ 醒目标出）。"
                )
            else:
                self.capability_hint.setText(f"共 {len(rows)} 项检查；未发现声明存在却无数据的情况。")
        else:
            self.capability_hint.setText("本次没有取得能力表数据。")

        summary_lines: list[str] = []
        if report.session_id:
            summary_lines.append(f"本次会话：{report.session_id}")
        if report.param_count is None:
            params_text = "参数：未取得"
            if report.param_missing is not None:
                params_text += f"（缺失 {report.param_missing} 条）"
            summary_lines.append(params_text)
        else:
            params_text = f"参数：共 {report.param_count} 条"
            if report.param_missing is None:
                params_text += "（缺失数未知）"
            elif report.param_missing:
                params_text += f"，缺失 {report.param_missing} 条（可能是链路抖动，可重新连接）"
            else:
                params_text += "，无缺失"
            summary_lines.append(params_text)
        summary_lines.append(
            f"录到的信号：{report.signal_count} 条" if report.signal_count is not None
            else "录到的信号：未取得"
        )
        summary_lines.append(
            f"飞机上的日志：{report.log_count} 条" if report.log_count is not None
            else "飞机上的日志：未取得"
        )
        self.summary_label.setText("\n".join(summary_lines))

    # ------------------------------------------------------------ 导出诊断包

    def _ask_export_options(self) -> ExportOptions | None:
        """弹出导出对话框并返回选项；测试中可替换本方法跳过对话框。"""
        try:
            sessions = list_sessions(self._root)
        except OSError:
            _logger.exception("list_sessions_failed 读取会话列表失败")
            sessions = []
        dialog = ExportDialog(sessions, default_export_dir(), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.export_options()

    def _export_bundle(self) -> None:
        options = self._ask_export_options()
        if options is None:
            return
        self._start_export(options)

    def _start_export(self, options: ExportOptions) -> None:
        if self._export_thread is not None and self._export_thread.isRunning():
            return
        thread = ExportThread(self._root, options, self)
        dialog = QProgressDialog("正在导出诊断包…", "取消", 0, 0, self)
        dialog.setWindowTitle("导出诊断包")
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.canceled.connect(thread.cancel)
        thread.succeeded.connect(lambda path: self._on_export_succeeded(path, dialog))
        thread.failed.connect(lambda message: self._on_export_failed(message, dialog))
        thread.cancelled.connect(lambda: self._on_export_cancelled(dialog))
        thread.finished.connect(lambda: self._on_export_finished(thread))
        thread.finished.connect(thread.deleteLater)
        self._export_thread = thread
        self._set_status("正在导出诊断包…")
        dialog.show()
        thread.start()

    def _close_export_dialog(self, dialog: QProgressDialog) -> None:
        dialog.close()

    def _on_export_succeeded(self, path: str, dialog: QProgressDialog) -> None:
        self._close_export_dialog(dialog)
        self._set_status("诊断包已导出")
        self._show_export_result(path)

    def _on_export_failed(self, message: str, dialog: QProgressDialog) -> None:
        self._close_export_dialog(dialog)
        self._set_status("导出诊断包失败")
        self._show_export_failure(message)

    def _on_export_cancelled(self, dialog: QProgressDialog) -> None:
        self._close_export_dialog(dialog)
        self._set_status("已取消导出")

    def _on_export_finished(self, thread: ExportThread) -> None:
        if self._export_thread is thread:
            self._export_thread = None

    def _show_export_result(self, path: str) -> None:
        """提示导出成功；测试中可替换本方法避免弹窗。"""
        box = QMessageBox(self)
        box.setWindowTitle("导出诊断包")
        box.setText(f"已导出到：\n{path}")
        open_button = box.addButton("打开所在文件夹", QMessageBox.ButtonRole.ActionRole)
        box.addButton("确定", QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if box.clickedButton() is open_button:
            self._open_path(Path(path).parent)

    def _show_export_failure(self, message: str) -> None:
        """显示导出失败；测试中可替换本方法避免弹窗。"""
        QMessageBox.warning(self, "导出诊断包失败", message)

    # -------------------------------------------------------------- 其它动作

    def _open_session_folder(self) -> None:
        directory = None
        if self._report is not None and self._report.session_dir is not None:
            directory = self._report.session_dir
        elif self._last_session_dir is not None:
            directory = self._last_session_dir
        if directory is None or not directory.is_dir():
            QMessageBox.information(self, "打开文件夹", "本次还没有产生采集记录。")
            return
        self._open_path(directory)

    def _open_data_dir(self) -> None:
        self._open_path(self._root)

    def _open_path(self, path: Path) -> None:
        _logger.info("open_folder 打开文件夹", extra={"data": {"path": str(path)}})
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _show_about(self) -> None:
        QMessageBox.about(
            self, "关于 ZD-WRJ",
            f"ZD-WRJ 无人机诊断\n版本 {__version__}\n\n数据目录：\n{self._root}\n\n"
            "当前为 0.x 测试版：只做采集与能力展示，不做故障诊断。",
        )

    def show_unexpected_error(self) -> None:
        """未捕获异常时由 main.py 的异常桥调用，提示用户程序已记录错误。"""
        QMessageBox.warning(
            self, "程序遇到错误",
            "程序遇到错误，已自动记录。可点击“导出诊断包”发送给负责人。",
        )

    def _on_scan_unknown_toggled(self, checked: bool) -> None:
        self._settings.scan_unknown_ports = bool(checked)
        save_settings(self._root, self._settings)

    def _set_status(self, text: str) -> None:
        self.status_message.setText(text)

    # -------------------------------------------------------------- 生命周期

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 规定的虚函数名
        """关闭窗口：采集/导出进行中时先询问，取消并等待（最长 3 秒）后退出。"""
        if self._collection_thread is not None and self._collection_thread.isRunning():
            answer = QMessageBox.question(
                self, "正在采集",
                "正在采集中，退出将取消本次采集。是否退出？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._collection_thread.cancel()
            if not self._collection_thread.wait(3000):
                _logger.warning("collection_close_timeout 关闭窗口时采集未在 3 秒内结束")
        if self._export_thread is not None and self._export_thread.isRunning():
            self._export_thread.cancel()
            if not self._export_thread.wait(3000):
                _logger.warning("export_close_timeout 关闭窗口时导出未在 3 秒内结束")
        self.update_flow.shutdown()
        super().closeEvent(event)


__all__ = ["MainWindow"]
