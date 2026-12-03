"""更新模块测试的公共夹具。"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from _httpserver import LocalHttpServer


@pytest.fixture
def http_server() -> Iterator[LocalHttpServer]:
    """在本机随机端口启动测试 HTTP 服务器，测试结束后停止。"""
    server = LocalHttpServer()
    yield server
    server.stop()


@pytest.fixture
def make_payload(http_server: LocalHttpServer) -> Callable[..., dict[str, object]]:
    """返回 latest.json 载荷构造器，默认内容为可用的新版本。"""
    def make(**overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "version": "0.2.0",
            "notes": "修复若干问题",
            "installer": "ZD-WRJ-Setup-0.2.0.exe",
            "installer_url": http_server.url("/ZD-WRJ-Setup-0.2.0.exe"),
            "sha256": "a" * 64,
            "size": 12,
            "min_direct_upgrade": "0.1.0",
        }
        payload.update(overrides)
        return payload

    return make
