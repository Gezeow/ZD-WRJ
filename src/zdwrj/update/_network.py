"""更新检查使用的 HTTP 访问：系统证书、系统代理与统一 User-Agent。"""

from __future__ import annotations

import http.client
import logging
import sys
import urllib.error
import urllib.request
from threading import Lock

from ..version import __version__
from .errors import UpdateCheckError

_logger = logging.getLogger(__name__)

USER_AGENT = f"ZD-WRJ/{__version__}"
_MIN_TIMEOUT_S = 0.1
_certificate_lock = Lock()
_system_certificates_ready = False


def ensure_system_certificates() -> None:
    """Windows 上启用 truststore，用系统证书库校验，兼容公司代理的证书。

    非 Windows 或启用失败时使用 Python 默认证书库；失败只记录日志，不中断更新检查。
    """
    global _system_certificates_ready
    if sys.platform != "win32" or _system_certificates_ready:
        return
    with _certificate_lock:
        if _system_certificates_ready:
            return
        try:
            import truststore

            truststore.inject_into_ssl()
        except Exception as error:
            _logger.warning(
                "update_truststore_failed 无法启用系统证书库，改用默认证书：%s", error,
                extra={"data": {"error": str(error)}},
            )
        else:
            _system_certificates_ready = True
            _logger.debug("update_truststore_ready 已启用系统证书库")


def http_open(url: str, timeout: float, *, description: str) -> http.client.HTTPResponse:
    """打开 url 并返回 HTTP 响应对象。

    参数 url 为 http/https 地址；timeout 为单次网络操作的超时秒数；description
    用于错误消息，例如“更新清单”。HTTP 错误、证书错误、DNS 失败、超时都会抛出
    UpdateCheckError（中文原因）。调用方负责关闭返回的响应对象。
    """
    ensure_system_certificates()
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        return urllib.request.urlopen(request, timeout=max(_MIN_TIMEOUT_S, timeout))
    except urllib.error.HTTPError as error:
        raise UpdateCheckError(f"服务器返回 HTTP {error.code}（{description}）") from error
    except urllib.error.URLError as error:
        raise UpdateCheckError(f"网络请求失败：{error.reason}（{description}）") from error
    except TimeoutError as error:
        raise UpdateCheckError(f"网络请求超时（{description}）") from error
    except OSError as error:
        raise UpdateCheckError(f"网络请求失败：{error}（{description}）") from error
