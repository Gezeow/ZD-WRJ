import json
import os
import subprocess
import sys
from time import sleep

from zdwrj.core.session.crash import PerfSampler
from zdwrj.core.session.jsonlog import setup_logging


def _child(script, root, timeout=12):
    return subprocess.run(
        [sys.executable, "-B", "-c", script, str(root)], capture_output=True, encoding="utf-8",
        errors="replace", timeout=timeout, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def _app_records(root):
    return [
        json.loads(line) for path in (root / "logs").glob("app-*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


def test_uncaught_main_and_thread_exceptions_are_recorded(app_data):
    result = _child("""
import faulthandler
import sys
from pathlib import Path
from threading import Thread
from zdwrj.core.session.crash import install_crash_handlers
directory = Path(sys.argv[1])
install_crash_handlers(directory)
install_crash_handlers(directory)
assert faulthandler.is_enabled()
def worker():
    raise ValueError("worker-crash-check")
thread = Thread(target=worker, name="test-worker")
thread.start()
thread.join()
raise RuntimeError("main-crash-check")
""", app_data)
    assert result.returncode == 1 and "main-crash-check" in result.stderr
    crash = app_data / "crash"
    assert len(list(crash.glob("fault-*.log"))) == 1
    files = [path.read_text(encoding="utf-8") for path in crash.glob("exception-*.txt")]
    assert len(files) == 2
    assert any("ValueError: worker-crash-check" in report and "test-worker" in report for report in files)
    assert any("RuntimeError: main-crash-check" in report and "Traceback" in report for report in files)
    errors = [record for record in _app_records(app_data) if record["event"] == "uncaught_exception"]
    assert len(errors) == 2 and all(item["level"] == "CRITICAL" and "Traceback" in item["exc"] for item in errors)


def test_native_stall_watchdog_dumps_main_and_other_thread_before_recovery(app_data):
    result = _child("""
import sys
from pathlib import Path
from threading import Event, Thread
from time import sleep
from zdwrj.core.session.crash import StallWatchdog, install_crash_handlers
directory = Path(sys.argv[1])
install_crash_handlers(directory)
done = Event()
started = Event()
def running_other_thread():
    started.set()
    done.wait()
def blocked_main_function():
    sleep(3.0)
worker = Thread(target=running_other_thread)
worker.start()
try:
    assert started.wait(1)
    watchdog = StallWatchdog(directory, threshold=2)
    watchdog.beat()
    blocked_main_function()
    assert any(path.stat().st_size > 0 for path in (directory / "crash").glob("stall-*.log"))
    watchdog.beat()
    watchdog.stop()
    watchdog.stop()
finally:
    done.set()
    worker.join()
""", app_data)
    assert result.returncode == 0, result.stderr
    dump, = (app_data / "crash").glob("stall-*.log")
    stacks = dump.read_text(encoding="ascii", errors="replace")
    assert "blocked_main_function" in stacks and "running_other_thread" in stacks and "Timeout" in stacks
    recovered, = [entry for entry in _app_records(app_data) if entry["event"] == "ui_stall"]
    assert recovered["data"]["duration_s"] >= 2.9 and recovered["data"]["stack_file"] == dump.name


def test_perf_sampler_records_and_stops(app_data, wait_until):
    setup_logging(app_data, verbose=True, app_version="sample")
    sampler = PerfSampler(interval=0.03)
    try:
        wait_until(lambda: any(row["event"] == "perf" for row in _app_records(app_data)))
    finally:
        sampler.stop()
    entries = _app_records(app_data)
    record = next(entry for entry in entries if entry["event"] == "perf")
    assert record["data"]["cpu_s"] >= 0 and record["data"]["threads"] >= 2
    assert record["data"]["memory_bytes"] > 0
    sampler.stop()
    sleep(0.08)
    assert _app_records(app_data) == entries
