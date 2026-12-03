"""更新模块测试使用的本地 HTTP 服务器。"""

from __future__ import annotations

import json
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import sleep

Route = Callable[[BaseHTTPRequestHandler], None]


class _Handler(BaseHTTPRequestHandler):
    server: ThreadingHTTPServer  # 由 ThreadingHTTPServer 注入

    def do_GET(self) -> None:
        route = self.server.routes.get(self.path)  # type: ignore[attr-defined]
        if route is None:
            self.send_error(404)
            return
        try:
            route(self)
        except (BrokenPipeError, ConnectionError):
            # 客户端因超时或取消提前断开，属于预期情况。
            pass

    def log_message(self, format: str, *args: object) -> None:
        pass


class LocalHttpServer:
    """绑定 127.0.0.1 随机端口的测试 HTTP 服务器，按路径注册响应。"""

    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.routes = self.routes  # type: ignore[attr-defined]
        self._thread = Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05},
            name="test-http", daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def url(self, path: str) -> str:
        """返回 path 对应的完整 http 地址。"""
        return f"http://127.0.0.1:{self.port}{path}"

    def serve_json(self, path: str, payload: object, status: int = 200) -> None:
        """让 path 返回 payload 的 JSON 内容。"""
        self.routes[path] = respond_json(payload, status)

    def serve_bytes(self, path: str, body: bytes, status: int = 200) -> None:
        """让 path 原样返回 body。"""
        self.routes[path] = respond_bytes(body, status=status)

    def serve_slowly(self, path: str, delay: float, body: bytes) -> None:
        """让 path 延迟 delay 秒后才返回 body，用于测试超时。"""
        self.routes[path] = respond_slowly(delay, body)

    def serve_route(self, path: str, route: Route) -> None:
        """注册自定义响应处理函数 route，用于检查请求头等。"""
        self.routes[path] = route

    def clear(self) -> None:
        """移除全部路径。"""
        self.routes.clear()

    def stop(self) -> None:
        """停止服务器并关闭端口。"""
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(2.0)


def respond_json(payload: object, status: int = 200) -> Route:
    """返回把 payload 序列化为 JSON 的响应处理函数。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def route(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return route


def respond_bytes(
    body: bytes,
    *,
    status: int = 200,
    content_type: str = "application/octet-stream",
) -> Route:
    """返回原样输出 body 的响应处理函数。"""

    def route(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return route


def respond_slowly(delay: float, body: bytes) -> Route:
    """返回延迟 delay 秒后才输出 body 的响应处理函数，用于测试超时。"""

    def route(handler: BaseHTTPRequestHandler) -> None:
        sleep(delay)
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return route
