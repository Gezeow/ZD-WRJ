import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic

import pytest

from zdwrj.core.link.cancel import CancelToken
from zdwrj.core.session import _windows, environment


def test_isolated_failure_and_slow_query_return_before_deadline(app_data, monkeypatch):
    release = Event()

    def fail():
        raise OSError("端口查询失败")

    def slow():
        release.wait(2.0)
        return "迟到的命令结果"

    monkeypatch.setattr(
        environment, "_collectors",
        lambda root, deadline, token: {"ok": lambda: 42, "bad": fail, "slow": slow},
    )
    started = monotonic()
    try:
        result = environment.collect_environment(timeout=0.18)
        elapsed = monotonic() - started
    finally:
        release.set()
    assert 0.10 <= elapsed < 0.23
    assert result == {"ok": 42, "bad": {"error": "端口查询失败"}, "slow": {"error": "timeout"}}


def test_cancel_keeps_completed_items_and_marks_pending(app_data, monkeypatch):
    query_entered = Event()
    allow = Event()
    token = CancelToken()
    result_queued = Event()
    queue_type = environment.Queue

    class TracedQueue(queue_type):
        def put(self, item, *args, **kwargs):
            super().put(item, *args, **kwargs)
            if item[0] == "quick":
                result_queued.set()

    def slow():
        query_entered.set()
        allow.wait(2.0)
        return "late"

    monkeypatch.setattr(environment, "Queue", TracedQueue)
    monkeypatch.setattr(
        environment, "_collectors",
        lambda root, deadline, internal: {"quick": lambda: {"complete": True}, "pending": slow},
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(environment.collect_environment, 4, cancel=token)
        try:
            assert query_entered.wait(1) and result_queued.wait(1)
            token.cancel("用户取消")
            assert future.result(timeout=0.4) == {"quick": {"complete": True}, "pending": {"error": "cancelled"}}
        finally:
            allow.set()
    assert environment.collect_environment(cancel=token) == {
        "quick": {"error": "cancelled"}, "pending": {"error": "cancelled"},
    }


def test_windows_command_uses_hidden_window_and_kills_on_timeout(tmp_path, monkeypatch):
    calls = []

    class SlowPowerShell:
        returncode = None

        def __init__(self, args, **kwargs):
            calls.append((args, kwargs))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def communicate(self, timeout=None):
            if self.returncode is None:
                assert 0 < timeout <= 0.05
                raise subprocess.TimeoutExpired("powershell", timeout)
            return b"", b""

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = 1
            calls.append("killed")

    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "Popen", SlowPowerShell)
    with pytest.raises(TimeoutError):
        _windows._powershell_json("Write-Output X", monotonic() + 0.025, CancelToken())
    args, kwargs = calls[0]
    assert args[0].endswith("powershell.exe") and "-NonInteractive" in args and "-NoProfile" in args
    assert kwargs["creationflags"] == 0x08000000 and calls[-1] == "killed"


@pytest.mark.skipif(sys.platform == "win32", reason="验证非 Windows 下的降级")
def test_non_windows_environment_keeps_portable_data_and_marks_windows_items(app_data):
    result = environment.collect_environment(timeout=2)
    assert result["app"]["dependencies"]["pymavlink"]
    assert result["disk"]["path"] == str(app_data)
    assert result["memory"]["available_bytes"] > 0 and result["locale"]["encoding"]
    for name in ("windows", "display", "proxy", "serial_drivers", "network_adapters"):
        assert result[name] == {"error": "unsupported_platform"}
