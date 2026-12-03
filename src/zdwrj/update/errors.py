"""更新检查、安装包下载与启动的异常类型。"""

from __future__ import annotations


class UpdateCheckError(Exception):
    """更新检查、安装包下载或启动安装向导失败。

    异常消息是可直接显示给用户的中文原因，例如“服务器返回 HTTP 404（更新清单）”。
    """
