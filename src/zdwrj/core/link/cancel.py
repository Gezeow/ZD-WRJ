"""支持父子传递的操作取消信号。"""

from __future__ import annotations

from threading import Condition


class Cancelled(Exception):
    """操作已取消，异常消息说明取消原因。"""


class CancelToken:
    """创建取消令牌，可用 parent 传入父令牌。取消会传给后代令牌。"""

    def __init__(self, parent: CancelToken | None = None) -> None:
        self._parent = parent
        self._condition = parent._condition if parent is not None else Condition()
        self._local_reason: str | None = None

    def _reason_locked(self) -> str | None:
        token: CancelToken | None = self
        while token is not None:
            if token._local_reason is not None:
                return token._local_reason
            token = token._parent
        return None

    def cancel(self, reason: str) -> None:
        """以 reason 取消此令牌及其后代，保留已经生效的取消原因。"""
        with self._condition:
            if self._reason_locked() is None:
                self._local_reason = reason
                self._condition.notify_all()

    @property
    def cancelled(self) -> bool:
        """返回此令牌或任一祖先令牌是否已取消。"""
        return self.reason is not None

    @property
    def reason(self) -> str | None:
        """返回生效的取消原因，尚未取消时返回 None。"""
        with self._condition:
            return self._reason_locked()

    def raise_if_cancelled(self) -> None:
        """已取消时抛出含取消原因的 Cancelled，其余情况下直接返回。"""
        reason = self.reason
        if reason is not None:
            raise Cancelled(reason)

    def child(self) -> CancelToken:
        """返回以此令牌为父令牌的新令牌。"""
        return CancelToken(parent=self)

    def wait(self, seconds: float) -> bool:
        """等待至多 seconds 秒，取消时提前返回 True，等待结束时返回 False。"""
        with self._condition:
            return self._condition.wait_for(lambda: self._reason_locked() is not None, seconds)
