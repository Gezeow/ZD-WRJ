import logging
from time import monotonic, sleep

import pytest

from zdwrj.core.session import environment
from zdwrj.core.session.jsonlog import _JsonLineHandler
from zdwrj.core.session.paths import data_dir


@pytest.fixture
def app_data(tmp_path, monkeypatch):
    monkeypatch.setenv("ZDWRJ_DATA_DIR", str(tmp_path / "data"))
    return data_dir()


@pytest.fixture(autouse=True)
def reset_session_logging():
    logger = logging.getLogger("zdwrj")
    level = logger.level
    yield
    for handler in logger.handlers[:]:
        if isinstance(handler, _JsonLineHandler):
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(level)


@pytest.fixture
def quick_environment(monkeypatch):
    def collect(root, timeout, cancel):
        return {"app": {"version": "test"}, "fresh": cancel is not None}

    monkeypatch.setattr(environment, "_collect_environment", collect)


@pytest.fixture
def wait_until():
    def wait(predicate, timeout=2.0):
        end = monotonic() + timeout
        while not predicate():
            assert monotonic() < end, "等待测试事件超时"
            sleep(0.01)

    return wait
