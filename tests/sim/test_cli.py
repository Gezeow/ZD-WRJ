"""模拟飞机命令行入口的基本功能。"""

from __future__ import annotations

import os
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

import _simhelp

_ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "zdwrj.sim", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=20, env=_ENV,
    )


def _start_and_capture(*args: str, needle: str, timeout: float = 8.0) -> str:
    """启动命令行进程，等待输出中出现 needle 后结束进程并返回全部输出。"""
    process = subprocess.Popen(
        [sys.executable, "-m", "zdwrj.sim", *args],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", env=_ENV,
    )
    lines: list[str] = []

    def read_output() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.append(line)

    reader = Thread(target=read_output, daemon=True)
    reader.start()
    try:
        deadline = monotonic() + timeout
        while monotonic() < deadline and not any(needle in line for line in lines):
            sleep(0.02)
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        reader.join(2.0)
    return "".join(lines)


def test_help_lists_connection_options() -> None:
    result = _run("--help")
    assert result.returncode == 0
    for option in ("--family", "--tcp", "--udp", "--fault", "--armed"):
        assert option in result.stdout


def test_missing_connection_option_is_error() -> None:
    result = _run()
    assert result.returncode == 2
    assert "--tcp" in result.stderr


def test_starts_tcp_and_udp_and_prints_endpoints() -> None:
    port = _simhelp.free_udp_port()
    output = _start_and_capture(
        "--tcp", "0", "--udp", f"127.0.0.1:{port}",
        "--family", "px4", "--fault", "gps_missing", "--armed", needle="UDP:",
    )
    assert "模拟飞机已启动" in output
    assert "已解锁" in output
    assert "TCP: 127.0.0.1:" in output
    assert f"UDP: 发送到 127.0.0.1:{port}" in output
    assert "gps_missing" in output
