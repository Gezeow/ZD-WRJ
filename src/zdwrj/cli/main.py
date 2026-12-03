"""ZD-WRJ 命令行入口。"""

import json
import sys
from argparse import ArgumentParser
from pathlib import Path

from zdwrj.core.session.bundle import default_export_dir, export_bundle
from zdwrj.core.session.crash import install_crash_handlers
from zdwrj.core.session.environment import collect_environment
from zdwrj.core.session.jsonlog import setup_logging
from zdwrj.core.session.paths import data_dir
from zdwrj.core.session.session import list_sessions
from zdwrj.version import __version__


def main() -> None:
    """解析版本和诊断子命令，将结果写入标准输出。

    无函数参数或返回值。argparse 在处理版本、帮助或非法选项时抛出
    SystemExit，退出码由解析结果决定。
    """
    parser = ArgumentParser(prog="zdwrj")
    parser.add_argument("--version", action="version", version=__version__, help="显示版本号")
    commands = parser.add_subparsers(dest="command")
    export = commands.add_parser("export-bundle", help="导出诊断包")
    export.add_argument("--session", action="extend", nargs="+", metavar="ID", help="指定一个或多个会话编号")
    export.add_argument("--out", type=Path, metavar="目录", help="指定导出目录")
    options = export.add_mutually_exclusive_group()
    options.add_argument("--with-flightlogs", dest="flightlogs", action="store_true", help="包含引用的飞行日志")
    options.add_argument("--without-flightlogs", dest="flightlogs", action="store_false", help="排除飞行日志")
    export.set_defaults(flightlogs=None)
    commands.add_parser("sessions", help="列出诊断会话")
    commands.add_parser("env", help="以 JSON 显示环境信息")
    args = parser.parse_args()
    if args.command is None:
        return

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    root = data_dir()
    setup_logging(root, verbose=__version__.startswith("0."), app_version=__version__)
    install_crash_handlers(root)
    if args.command == "export-bundle":
        dest = args.out if args.out is not None else default_export_dir()
        sys.stdout.write(f"{export_bundle(root, dest, args.session, args.flightlogs)}\n")
    elif args.command == "sessions":
        for item in list_sessions(root):
            sys.stdout.write(f"{item.id}\t{item.started_at.isoformat()}\t{item.size}\t{item.identity or ''}\n")
    else:
        sys.stdout.write(json.dumps(collect_environment(), ensure_ascii=False, indent=2) + "\n")
