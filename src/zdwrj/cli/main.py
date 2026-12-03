"""ZD-WRJ 命令行入口。"""

from argparse import ArgumentParser

from zdwrj.version import __version__


def main() -> None:
    """解析命令行选项并显示版本或帮助。

    无函数参数或返回值。argparse 在处理版本、帮助或非法选项时抛出
    SystemExit，退出码由解析结果决定。
    """
    parser = ArgumentParser(prog="zdwrj")
    parser.add_argument("--version", action="version", version=__version__, help="显示版本号")
    parser.parse_args()
