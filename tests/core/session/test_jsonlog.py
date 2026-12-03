import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path

from zdwrj.core.session import jsonlog
from zdwrj.core.session.jsonlog import setup_logging
from zdwrj.core.session.session import Session

_logger = logging.getLogger("zdwrj.test.jsonlog")


def _records(path):
    return [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()]


def test_log_fields_readable_values_and_exception(app_data):
    setup_logging(app_data, verbose=True, app_version="v-test")

    class Mode(Enum):
        enabled = "enabled"

    cyclic = []
    cyclic.append(cyclic)
    extra = {"data": {(1, 2): {"bytes": b"\x00\xfe", "mode": Mode.enabled, "file": Path("foo"), "cycle": cyclic}}}
    try:
        raise RuntimeError("示例失败")
    except RuntimeError:
        _logger.exception("sample_event 收集失败", extra=extra)
    _logger.info("没有事件名")
    failure, regular = _records(next((app_data / "logs").glob("app-*.jsonl")))
    assert set(failure) == {"ts", "level", "logger", "event", "msg", "data", "session", "version", "thread", "exc"}
    timestamp = datetime.fromisoformat(failure["ts"])
    assert timestamp.utcoffset() is not None and timestamp.microsecond % 1000 == 0 and "." in failure["ts"]
    assert failure["level"] == "ERROR" and failure["logger"] == _logger.name
    assert failure["event"] == "sample_event" and "收集失败" in failure["msg"]
    assert failure["data"]["(1, 2)"] == {"bytes": "00fe", "mode": "enabled", "file": "foo", "cycle": ["<循环引用>"]}
    assert failure["version"] == "v-test" and failure["session"] is None and failure["thread"]
    assert "Traceback" in failure["exc"] and "RuntimeError: 示例失败" in failure["exc"]
    assert regular["event"] is None and regular["exc"] is None


def test_concurrent_writes_and_setup_reuse(app_data):
    setup_logging(app_data, verbose=True, app_version="v-test")
    setup_logging(app_data, verbose=False, app_version="v-test")
    _logger.debug("hidden_debug 已降低详细级别")

    def emit(worker):
        for index in range(125):
            _logger.info("concurrent_event 并发日志", extra={"data": {"worker": worker, "index": index}})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(emit, range(8)))
    path, = (app_data / "logs").glob("app-*.jsonl")
    records = _records(path)
    assert len(records) == 1000
    assert {(item["data"]["worker"], item["data"]["index"]) for item in records} == {
        (worker, index) for worker in range(8) for index in range(125)
    }


def test_local_date_rolls_and_prunes_only_logs_older_than_30_days(app_data, monkeypatch):
    today = datetime(2026, 12, 4, 23, 59, 59).astimezone()
    monkeypatch.setattr(jsonlog, "now_local", lambda: today)
    log_dir = app_data / "logs"
    old = log_dir / f"app-{today - timedelta(days=31):%Y%m%d}.jsonl"
    retain = log_dir / f"app-{today - timedelta(days=30):%Y%m%d}.jsonl"
    unrelated = log_dir / "notes.jsonl"
    for path in (old, retain, unrelated):
        path.write_text("existing", encoding="utf-8")
    setup_logging(app_data, verbose=False, app_version="v-test")
    assert not old.exists() and retain.exists() and unrelated.exists()

    for at, message in ((today, "day_before 午夜前"), (today + timedelta(seconds=2), "day_after 午夜后")):
        record = logging.LogRecord(_logger.name, logging.INFO, __file__, 0, message, (), None)
        record.created = at.timestamp()
        _logger.handle(record)
    assert _records(log_dir / "app-20261204.jsonl")[0]["event"] == "day_before"
    assert _records(log_dir / "app-20261205.jsonl")[0]["event"] == "day_after"


def test_app_write_failure_still_records_session(app_data, quick_environment, monkeypatch):
    target = Session.create(app_data)
    original = Path.open

    def open_path(path, *args, **kwargs):
        if path.parent == app_data / "logs" and args and args[0] == "a":
            raise PermissionError("模拟日志被占用")
        return original(path, *args, **kwargs)

    # 跨到次日，强制应用日志处理器打开新的日文件。
    monkeypatch.setattr(Path, "open", open_path)
    record = logging.LogRecord(_logger.name, logging.INFO, __file__, 0, "session_survives", (), None)
    record.created += 2 * 86400
    try:
        _logger.handle(record)
        assert _records(target.dir / "session.jsonl")[-1]["event"] == "session_survives"
    finally:
        target.close()
