"""诊断包导出的选项与工作线程。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from ..core.link.cancel import CancelToken, Cancelled
from ..core.session.bundle import export_bundle

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ExportOptions:
    """导出诊断包所需的选项。

    session_ids 为要包含的会话编号列表（None 表示最近一个会话，[] 表示不含
    会话）；destination 为保存目录；include_flightlogs 为 None 时按 T-006 的
    自动规则（合计不超过 100 MB 时包含）。
    """

    session_ids: list[str] | None
    destination: Path
    include_flightlogs: bool | None = None


class ExportThread(QThread):
    """在工作线程中调用 export_bundle，支持取消。

    信号：succeeded(路径)、failed(中文原因)、cancelled()。
    """

    succeeded = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self, data_dir: Path, options: ExportOptions, parent: object | None = None,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._data_dir = Path(data_dir)
        self._options = options
        self._cancel = CancelToken()

    def cancel(self) -> None:
        """请求取消导出；export_bundle 会删除临时 ZIP 后抛出 Cancelled。"""
        self._cancel.cancel("用户取消导出")

    def run(self) -> None:
        """执行导出并通过信号报告结果。"""
        try:
            path = export_bundle(
                self._data_dir,
                self._options.destination,
                self._options.session_ids,
                self._options.include_flightlogs,
                cancel=self._cancel,
            )
        except Cancelled:
            _logger.info("export_cancelled 导出诊断包已取消")
            self.cancelled.emit()
        except OSError as error:
            _logger.exception("export_failed 导出诊断包失败", extra={"data": {"error": str(error)}})
            self.failed.emit("导出诊断包失败：无法写入目标位置，请检查磁盘空间或权限。")
        except Exception:
            _logger.exception("export_failed 导出诊断包失败")
            self.failed.emit("导出诊断包时发生错误，详情见日志。")
        else:
            _logger.info("export_succeeded 已导出诊断包", extra={"data": {"path": str(path)}})
            self.succeeded.emit(str(path))
