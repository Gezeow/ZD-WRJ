"""更新检查：有更新、无更新、错误处理与取消。"""

from __future__ import annotations

import json
import logging
import re
from time import monotonic

import pytest

from _httpserver import respond_json
from zdwrj.core.link.cancel import CancelToken, Cancelled
from zdwrj.update import LATEST_URL, UpdateCheckError, UpdateInfo, check_for_update
from zdwrj.version import __version__

_CHINESE = re.compile(r"[\u4e00-\u9fff]")


def _serve_latest(http_server, payload: object) -> str:
    http_server.serve_json("/latest.json", payload)
    return http_server.url("/latest.json")


def test_latest_url_uses_release_download_address() -> None:
    assert LATEST_URL == "https://github.com/Gezeow/ZD-WRJ/releases/latest/download/latest.json"


def test_finds_newer_version(http_server, make_payload, caplog) -> None:
    caplog.set_level(logging.INFO, logger="zdwrj.update.checker")
    payload = make_payload()
    url = _serve_latest(http_server, payload)
    info = check_for_update("0.1.0", url=url)
    assert isinstance(info, UpdateInfo)
    assert info.version == "0.2.0"
    assert info.notes == "修复若干问题"
    assert info.installer == "ZD-WRJ-Setup-0.2.0.exe"
    assert info.installer_url == http_server.url("/ZD-WRJ-Setup-0.2.0.exe")
    assert info.sha256 == "a" * 64
    assert info.size == 12
    assert info.min_direct_upgrade == "0.1.0"
    records = [record for record in caplog.records if record.message.startswith("update_check")]
    assert records
    data = records[-1].data
    assert data["result"] == "update_available"
    assert data["http_status"] == 200
    assert data["remote_version"] == "0.2.0"
    assert data["elapsed_s"] >= 0


def test_sends_user_agent_with_version(http_server, make_payload) -> None:
    captured: dict[str, str | None] = {}

    def route(handler) -> None:
        captured["user_agent"] = handler.headers.get("User-Agent")
        respond_json(make_payload())(handler)

    http_server.serve_route("/latest.json", route)
    check_for_update("0.1.0", url=http_server.url("/latest.json"))
    assert captured["user_agent"] == f"ZD-WRJ/{__version__}"


def test_no_update_returns_none(http_server, make_payload, caplog) -> None:
    caplog.set_level(logging.INFO, logger="zdwrj.update.checker")
    url = _serve_latest(http_server, make_payload(version="0.1.0"))
    assert check_for_update("0.1.0", url=url) is None
    records = [record for record in caplog.records if record.message.startswith("update_check")]
    assert records[-1].data["result"] == "up_to_date"

    url = _serve_latest(http_server, make_payload(version="0.0.9"))
    assert check_for_update("0.1.0", url=url) is None


def test_development_version_sees_same_number_release(http_server, make_payload) -> None:
    url = _serve_latest(http_server, make_payload(version="0.1.0"))
    info = check_for_update("0.1.0.dev0", url=url)
    assert info is not None and info.version == "0.1.0"


def test_http_404_reports_chinese_reason(http_server, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="zdwrj.update.checker")
    url = http_server.url("/missing.json")
    with pytest.raises(UpdateCheckError) as caught:
        check_for_update("0.1.0", url=url)
    message = str(caught.value)
    assert "404" in message
    assert _CHINESE.search(message)
    records = [record for record in caplog.records if record.message.startswith("update_check")]
    assert records[-1].data["result"] == "failed"
    assert "404" in records[-1].data["error"]


def test_timeout_raises_chinese_error(http_server) -> None:
    http_server.serve_slowly("/latest.json", 1.0, b"{}")
    started = monotonic()
    with pytest.raises(UpdateCheckError) as caught:
        check_for_update("0.1.0", url=http_server.url("/latest.json"), timeout=0.15)
    assert monotonic() - started < 0.9
    assert _CHINESE.search(str(caught.value))


def test_rejects_invalid_timeout() -> None:
    with pytest.raises(ValueError):
        check_for_update("0.1.0", timeout=0)
    with pytest.raises(ValueError):
        check_for_update("0.1.0", timeout=float("nan"))


@pytest.mark.parametrize("body", [b"not json", b"", b"{\"version\": }"])
def test_invalid_json_reports_error(http_server, body: bytes) -> None:
    http_server.serve_bytes("/latest.json", body)
    with pytest.raises(UpdateCheckError) as caught:
        check_for_update("0.1.0", url=http_server.url("/latest.json"))
    message = str(caught.value)
    assert "JSON" in message
    assert _CHINESE.search(message)


def test_manifest_must_be_object(http_server) -> None:
    http_server.serve_bytes("/latest.json", json.dumps([1, 2, 3]).encode())
    with pytest.raises(UpdateCheckError) as caught:
        check_for_update("0.1.0", url=http_server.url("/latest.json"))
    assert "JSON 对象" in str(caught.value)


@pytest.mark.parametrize("field", ["version", "installer", "installer_url", "sha256", "size"])
def test_missing_field_reports_field_name(http_server, make_payload, field: str) -> None:
    payload = make_payload()
    del payload[field]
    url = _serve_latest(http_server, payload)
    with pytest.raises(UpdateCheckError) as caught:
        check_for_update("0.1.0", url=url)
    assert field in str(caught.value)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"version": "abc"}, "版本号"),
        ({"sha256": "xyz"}, "sha256"),
        ({"size": "12"}, "size"),
        ({"size": 0}, "size"),
        ({"installer_url": "ftp://example.com/a.exe"}, "installer_url"),
        ({"installer": ""}, "installer"),
        ({"min_direct_upgrade": "bad"}, "min_direct_upgrade"),
    ],
)
def test_invalid_field_value_reports_error(http_server, make_payload, overrides, expected) -> None:
    url = _serve_latest(http_server, make_payload(**overrides))
    with pytest.raises(UpdateCheckError) as caught:
        check_for_update("0.1.0", url=url)
    assert expected in str(caught.value)
    assert _CHINESE.search(str(caught.value))


def test_cancel_before_request_raises_cancelled(http_server, make_payload) -> None:
    url = _serve_latest(http_server, make_payload())
    cancel = CancelToken()
    cancel.cancel("用户取消")
    with pytest.raises(Cancelled) as caught:
        check_for_update("0.1.0", url=url, cancel=cancel)
    assert "用户取消" in str(caught.value)
