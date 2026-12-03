"""`python -m zdwrj.sim` 命令行入口：启动一架模拟飞机供界面联调与演示。"""

from __future__ import annotations

import argparse
import logging
import sys
from threading import Event

from .faults import FAULT_NAMES
from .vehicle import SimVehicle


def _parse_tcp(text: str) -> tuple[str, int]:
    """把 `5760` 或 `127.0.0.1:5760` 解析成（主机，端口）。"""
    host, separator, port_text = text.rpartition(":")
    if not separator:
        return "127.0.0.1", int(text)
    return host or "127.0.0.1", int(port_text)


def _parse_udp(text: str) -> tuple[str, int]:
    """把 `HOST:PORT` 解析成（主机，端口）。"""
    host, separator, port_text = text.rpartition(":")
    if not separator:
        raise argparse.ArgumentTypeError("--udp 需要 HOST:PORT 形式，例如 127.0.0.1:14550")
    return host or "127.0.0.1", int(port_text)


def _build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m zdwrj.sim", description="ZD-WRJ 模拟飞机（测试与演示工具）",
    )
    parser.add_argument("--family", choices=("ardupilot", "px4"), default="ardupilot",
                        help="模拟的飞控家族，默认 ardupilot")
    parser.add_argument("--tcp", type=_parse_tcp, metavar="[HOST:]PORT",
                        help="作为 TCP 服务器监听，等同 ArduPilot SITL 的 5760")
    parser.add_argument("--udp", type=_parse_udp, metavar="HOST:PORT",
                        help="主动向地面站 UDP 端口发送，等同 WiFi 数传")
    parser.add_argument("--fault", action="append", choices=FAULT_NAMES, default=[],
                        metavar="故障名", help="启动时注入故障，可重复指定")
    parser.add_argument("--armed", action="store_true", help="启动时处于解锁状态")
    parser.add_argument("--sysid", type=int, default=1, help="MAVLink 系统标识，默认 1")
    parser.add_argument("--compid", type=int, default=1, help="MAVLink 组件标识，默认 1")
    parser.add_argument("--seed", type=int, default=0, help="伪随机种子，默认 0")
    return parser


def main(argv: list[str] | None = None) -> int:
    """启动模拟飞机并阻塞，收到 Ctrl+C 后停止并返回 0。"""
    # 命令行输出可能被重定向到非 UTF-8 编码的管道；替换无法编码的字符，
    # 避免打印中文时因编码问题中断演示。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.tcp is None and args.udp is None:
        parser.error("至少指定 --tcp 或 --udp 之一")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        vehicle = SimVehicle(
            family=args.family, sysid=args.sysid, compid=args.compid,
            seed=args.seed, faults=args.fault,
        )
    except ValueError as error:
        parser.error(str(error))

    lines: list[str] = []
    if args.tcp is not None:
        host, port = args.tcp
        actual_port = vehicle.serve_tcp(host, port)
        lines.append(f"TCP: {host}:{actual_port}")
    if args.udp is not None:
        host, port = args.udp
        vehicle.send_udp(host, port)
        lines.append(f"UDP: 发送到 {host}:{port}")
    if args.armed:
        vehicle.set_armed(True)
    vehicle.start()

    print(f"模拟飞机已启动：{vehicle.family}，sysid={vehicle.sysid}，"
          f"compid={vehicle.compid}，固件 {vehicle.firmware.firmware_version}，"
          f"{'已解锁' if vehicle.armed else '未解锁'}", flush=True)
    for line in lines:
        print(line, flush=True)
    print(f"故障: {', '.join(vehicle.active_faults) or '无'}", flush=True)
    print("按 Ctrl+C 退出", flush=True)

    stop = Event()
    try:
        while not stop.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        vehicle.stop()
    print("模拟飞机已停止", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
