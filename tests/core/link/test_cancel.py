from threading import Event, Thread

import pytest

from zdwrj.core.link.cancel import Cancelled, CancelToken


def test_parent_cancel_reaches_descendants_and_local_cancel_stays_local() -> None:
    parent = CancelToken()
    first = parent.child()
    second = parent.child()
    grandchild = second.child()
    assert first.reason is None
    assert first.wait(0.01) is False
    first.cancel("单条操作停止")
    assert first.cancelled
    assert first.wait(1.0) is True
    assert not parent.cancelled and not second.cancelled

    parent.cancel("停止诊断")
    parent.cancel("再次取消")
    assert second.reason == grandchild.reason == "停止诊断"
    assert first.reason == "单条操作停止"
    with pytest.raises(Cancelled, match="停止诊断"):
        grandchild.raise_if_cancelled()


def test_wait_returns_early_when_parent_cancels() -> None:
    parent = CancelToken()
    child = CancelToken(parent=parent)
    started = Event()
    results: list[bool] = []

    def wait() -> None:
        started.set()
        results.append(child.wait(5.0))

    thread = Thread(target=wait, daemon=True)
    thread.start()
    assert started.wait(1.0)
    parent.cancel("操作终止")
    thread.join(1.0)
    assert results == [True]
