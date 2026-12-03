"""ZD-WRJ 打包入口：初始化数据目录、日志与崩溃记录，限制单实例，显示占位窗口。

正式界面由 T-009 实现并替换 `window.py`；`main.py` 负责的启动顺序在这里固定：
数据目录 → 崩溃记录与结构化日志（T-006）→ 单实例限制 → 界面。
"""

from __future__ import annotations

import argparse
import importlib.util
import logging
import sys
from importlib import resources
from pathlib import Path

from ..core.session.crash import install_crash_handlers
from ..core.session.jsonlog import setup_logging
from ..core.session.paths import data_dir
from ..version import __version__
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


def _initialize() -> Path:
    """创建数据目录、安装崩溃记录并配置结构化日志，返回数据目录。"""
    root = data_dir()
    # 任务单要求的顺序：先崩溃记录，再显式配置日志参数。
    install_crash_handlers(root)
    setup_logging(root, verbose=__version__.startswith("0."), app_version=__version__)
    _logger.info("app_start 软件启动", extra={"data": {
        "version": __version__,
        "frozen": bool(getattr(sys, "frozen", False)),
        "data_dir": str(root),
    }})
    return root


def _startup_check(root: Path) -> int:
    """验证打包结果能加载界面依赖与内置资源；成功返回 0，失败返回非零。"""
    try:
        from PySide6.QtWidgets import QApplication

        from .window import PlaceholderWindow
    except Exception:
        _logger.exception("startup_check_failed 无法加载 PySide6 或界面模块")
        return _EXIT_GUI_UNAVAILABLE
    try:
        application = QApplication.instance() or QApplication([])
        window = PlaceholderWindow(root)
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


def _run_window(root: Path) -> int:
    """显示占位窗口并进入事件循环，返回事件循环退出码。"""
    try:
        from PySide6.QtWidgets import QApplication

        from .window import PlaceholderWindow
    except Exception:
        _logger.exception("gui_unavailable 无法加载界面库")
        _show_message("ZD-WRJ 无人机诊断", "无法加载界面库，请重新安装或提交诊断包反馈。")
        return _EXIT_GUI_UNAVAILABLE
    application = QApplication.instance() or QApplication(sys.argv[:1])
    window = PlaceholderWindow(root)
    window.show()
    _logger.info("app_window_shown 已显示占位窗口", extra={"data": {"version": __version__}})
    return int(application.exec())


def run(argv: list[str] | None = None) -> int:
    """按命令行参数运行应用并返回进程退出码。

    参数 argv 为命令行参数列表（None 表示 sys.argv[1:]）。`--version` 打印
    版本号返回 0；`--startup-check` 执行打包启动自检；否则打开占位窗口。
    已在运行时提示后返回 1；界面依赖无法加载时返回 2。
    """
    args = _build_parser().parse_args(argv)
    if args.version:
        if sys.stdout is not None:
            print(__version__)
        return 0
    root = _initialize()
    if args.startup_check:
        if not acquire_single_instance():
            _logger.error("startup_check_failed 单实例互斥量已被占用")
            return 6
        try:
            return _startup_check(root)
        finally:
            release_single_instance()
    if not acquire_single_instance():
        _logger.warning("single_instance_exists 已有实例在运行，提示后退出")
        _show_message("ZD-WRJ 无人机诊断", "ZD-WRJ 已在运行。")
        return 1
    try:
        return _run_window(root)
    finally:
        release_single_instance()


def main(argv: list[str] | None = None) -> None:
    """打包入口；以 run() 的返回值作为进程退出码。"""
    raise SystemExit(run(argv))


if __name__ == "__main__":
    main()
