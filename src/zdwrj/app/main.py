"""ZD-WRJ 打包入口：初始化数据目录、日志与崩溃记录，限制单实例，显示 v0.1 主界面。

启动顺序（任务单 3.2）：数据目录 → 崩溃记录 → 结构化日志 → 单实例 → 界面；
界面启动后另开 StallWatchdog（界面线程每 0.5 秒报到）与 PerfSampler。
"""

from __future__ import annotations

import argparse
import importlib.util
import logging
import sys
import threading
from importlib import resources
from pathlib import Path

from ..core.session.crash import PerfSampler, StallWatchdog, install_crash_handlers
from ..core.session.jsonlog import setup_logging
from ..core.session.paths import data_dir
from ..version import __version__
from .settings import Settings, load_settings
from .single_instance import acquire_single_instance, release_single_instance

_logger = logging.getLogger(__name__)

_EXIT_GUI_UNAVAILABLE = 2

# 打包完成后不应包含模拟飞机与测试代码；startup_check 会在冻结版本中检查。
_FORBIDDEN_FROZEN_MODULES = ("zdwrj.sim",)


def _build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(prog="ZD-WRJ", description="ZD-WRJ 无人机诊断")
    parser.add_argument("--version", action="store_true", help="显示版本号后退出")
    parser.add_argument(
        "--startup-check", action="store_true",
        help="打包启动自检：初始化并加载界面依赖后退出（发布流程使用）",
    )
    return parser


def _initialize() -> tuple[Path, Settings]:
    """创建数据目录、安装崩溃记录并按设置配置日志，返回数据目录与设置。"""
    root = data_dir()
    install_crash_handlers(root)
    settings = load_settings(root)
    setup_logging(root, verbose=settings.verbose_logging, app_version=__version__)
    _logger.info("app_start 软件启动", extra={"data": {
        "version": __version__,
        "frozen": bool(getattr(sys, "frozen", False)),
        "data_dir": str(root),
        "verbose_logging": settings.verbose_logging,
    }})
    return root, settings


def _startup_check(root: Path, settings: Settings) -> int:
    """验证打包结果能加载界面依赖与内置资源；成功返回 0，失败返回非零。"""
    try:
        from PySide6.QtWidgets import QApplication

        from .window import MainWindow
    except Exception:
        _logger.exception("startup_check_failed 无法加载 PySide6 或界面模块")
        return _EXIT_GUI_UNAVAILABLE
    try:
        application = QApplication.instance() or QApplication([])
        window = MainWindow(root, settings=settings)
        window.close()
        application.quit()
    except Exception:
        _logger.exception("startup_check_failed 无法创建界面对象")
        return 3
    try:
        manifest = resources.files("zdwrj.profiles").joinpath("param_map.yaml")
        if not manifest.is_file():
            raise FileNotFoundError(str(manifest))
    except Exception:
        _logger.exception("startup_check_failed 缺少内置参数映射文件")
        return 4
    if getattr(sys, "frozen", False):
        for module in _FORBIDDEN_FROZEN_MODULES:
            if importlib.util.find_spec(module) is not None:
                _logger.error("startup_check_failed 安装包不应包含 %s", module)
                return 5
    _logger.info("startup_check_ok 打包启动自检通过", extra={"data": {
        "version": __version__, "data_dir": str(root),
    }})
    return 0


def _show_message(title: str, text: str) -> None:
    """用系统消息框提示；界面库不可用时只写日志。"""
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
    except Exception:
        _logger.warning("gui_unavailable 无法显示提示框：%s", text)
        return
    application = QApplication.instance() or QApplication([])
    QMessageBox.information(None, title, text)
    del application


def _install_exception_notifier(window) -> object:
    """把未捕获异常转成界面提示（T-006 的崩溃记录钩子仍然保留）。"""
    from PySide6.QtCore import QObject, Signal

    class _ExceptionBridge(QObject):
        raised = Signal()

    bridge = _ExceptionBridge(window)
    bridge.raised.connect(window.show_unexpected_error)
    previous_sys_hook = sys.excepthook

    def sys_hook(kind, value, traceback) -> None:
        try:
            previous_sys_hook(kind, value, traceback)
        finally:
            bridge.raised.emit()

    sys.excepthook = sys_hook
    previous_thread_hook = threading.excepthook

    def thread_hook(args) -> None:
        try:
            previous_thread_hook(args)
        finally:
            bridge.raised.emit()

    threading.excepthook = thread_hook
    # 供窗口持有引用，避免桥对象被回收导致信号连接失效。
    window.exception_bridge = bridge
    return bridge


def _run_window(root: Path, settings: Settings) -> int:
    """显示 v0.1 主窗口并进入事件循环，返回事件循环退出码。"""
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        from .window import MainWindow
    except Exception:
        _logger.exception("gui_unavailable 无法加载界面库")
        _show_message("ZD-WRJ 无人机诊断", "无法加载界面库，请重新安装或提交诊断包反馈。")
        return _EXIT_GUI_UNAVAILABLE
    application = QApplication.instance() or QApplication(sys.argv[:1])
    application.setApplicationName("ZD-WRJ 无人机诊断")
    application.setApplicationVersion(__version__)
    # 统一使用 Fusion 风格，避免不同 Windows 版本的控件风格差异过大。
    application.setStyle("Fusion")
    window = MainWindow(root, settings=settings)
    _install_exception_notifier(window)

    watchdog = StallWatchdog(root, 2.0)
    watchdog.beat()
    beat_timer = QTimer(window)
    beat_timer.setInterval(500)
    beat_timer.timeout.connect(watchdog.beat)
    beat_timer.start()
    sampler = PerfSampler(30.0)

    window.show()
    _logger.info("app_window_shown 已显示主窗口", extra={"data": {"version": __version__}})
    try:
        return int(application.exec())
    finally:
        beat_timer.stop()
        watchdog.stop()
        sampler.stop()


def run(argv: list[str] | None = None) -> int:
    """按命令行参数运行应用并返回进程退出码。

    参数 argv 为命令行参数列表（None 表示 sys.argv[1:]）。`--version` 打印
    版本号返回 0；`--startup-check` 执行打包启动自检；否则打开主窗口。
    已在运行时提示后返回 1；界面依赖无法加载时返回 2。
    """
    args = _build_parser().parse_args(argv)
    if args.version:
        if sys.stdout is not None:
            print(__version__)
        return 0
    root, settings = _initialize()
    if args.startup_check:
        if not acquire_single_instance():
            _logger.error("startup_check_failed 单实例互斥量已被占用")
            return 6
        try:
            return _startup_check(root, settings)
        finally:
            release_single_instance()
    if not acquire_single_instance():
        _logger.warning("single_instance_exists 已有实例在运行，提示后退出")
        _show_message("ZD-WRJ 无人机诊断", "ZD-WRJ 已在运行。")
        return 1
    try:
        return _run_window(root, settings)
    finally:
        release_single_instance()


def main(argv: list[str] | None = None) -> None:
    """打包入口；以 run() 的返回值作为进程退出码。"""
    raise SystemExit(run(argv))


if __name__ == "__main__":
    main()
