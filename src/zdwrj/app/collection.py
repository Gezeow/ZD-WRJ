"""采集流程的工作线程封装与真实采集函数解析。

界面按 T-007 任务单 2.6 的接口调用：

    run_v01_collection(session, *, scan_unknown_ports=False, cancel=None, progress=None)

开发与测试期间通过构造参数注入假采集函数；默认值指向 T-007 的真实实现，并在
真正开始采集时才导入（T-007 未合并时给出中文提示而不是导入错误）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from PySide6.QtCore import QThread, Signal

from ..core.link.cancel import CancelToken, Cancelled
from ..core.session.session import Session

_logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str, float, str], None]


class CollectionUnavailableError(RuntimeError):
    """真实采集模块无法导入（例如 T-007 尚未合并）。"""


@runtime_checkable
class Collector(Protocol):
    """T-007 采集流程的函数签名。"""

    def __call__(
        self,
        session: Session,
        *,
        scan_unknown_ports: bool = False,
        cancel: CancelToken | None = None,
        progress: ProgressCallback | None = None,
    ) -> object:
        """执行一次 v0.1 采集并返回 CollectionResult。"""
        ...


def default_collector() -> Collector:
    """返回 T-007 的真实采集函数；模块不可用时抛出 CollectionUnavailableError。"""
    try:
        from ..core.collect.pipeline import run_v01_collection
    except Exception as error:
        _logger.exception("collection_module_unavailable 无法导入采集模块")
        raise CollectionUnavailableError("采集模块尚未就绪（T-007 未合并）。") from error
    return run_v01_collection


def describe_collection_error(error: Exception) -> str:
    """把采集过程中的异常转成可展示的中文说明（异常细节只写日志）。"""
    if isinstance(error, CollectionUnavailableError):
        return str(error)
    return "采集中发生错误，详情见日志。"


class CollectionThread(QThread):
    """在工作线程中执行一次采集，结束时确保会话已关闭。

    信号：
    - progress(step, fraction, message)：步骤名、总体进度 0～1、中文提示；
    - completed(result, status, message)：status 为 ok / cancelled / failed。
    """

    progress = Signal(str, float, str)
    completed = Signal(object, str, str)

    def __init__(
        self,
        session: Session,
        collector: Collector,
        scan_unknown_ports: bool,
        parent: object | None = None,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._session = session
        self._collector = collector
        self._scan_unknown_ports = scan_unknown_ports
        self._cancel = CancelToken()

    def cancel(self) -> None:
        """请求取消采集；真实采集流程会在安全位置结束并照常保存已完成数据。"""
        self._cancel.cancel("用户取消采集")

    @property
    def cancelled(self) -> bool:
        """返回是否已请求取消。"""
        return self._cancel.cancelled

    def run(self) -> None:
        """执行采集、关闭会话，并通过 completed 信号报告结果。"""
        status, message, result = "ok", "", None
        try:
            result = self._collector(
                self._session,
                scan_unknown_ports=self._scan_unknown_ports,
                cancel=self._cancel,
                progress=self._emit_progress,
            )
        except Cancelled:
            status, message = "cancelled", "已取消采集"
            _logger.info("collection_cancelled 采集已取消", extra={"data": {"session": self._session.id}})
        except Exception as error:
            status, message = "failed", describe_collection_error(error)
            _logger.exception("collection_failed 采集失败", extra={"data": {"session": self._session.id}})
        else:
            if self._cancel.cancelled:
                # 真实采集流程取消时可能返回已完成部分，按“已取消”展示。
                status, message = "cancelled", "已取消采集"
        finally:
            try:
                self._session.close()
            except Exception:
                _logger.exception("collection_session_close_failed 关闭诊断会话失败", extra={
                    "data": {"session": self._session.id},
                })
        self.completed.emit(result, status, message)

    def _emit_progress(self, step: str, fraction: float, message: str) -> None:
        try:
            value = float(fraction)
        except (TypeError, ValueError):
            value = 0.0
        self.progress.emit(str(step), max(0.0, min(1.0, value)), str(message or ""))
