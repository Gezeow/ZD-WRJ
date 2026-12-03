"""版本号解析与比较。"""

from __future__ import annotations

import pytest

from zdwrj.update import is_newer, parse_version


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.1.0", (0, 1, 0, 4, 0)),
        ("v1.2.3", (1, 2, 3, 4, 0)),
        ("V1.2.3", (1, 2, 3, 4, 0)),
        ("1", (1, 0, 0, 4, 0)),
        ("1.2", (1, 2, 0, 4, 0)),
        (" 1.2.3 ", (1, 2, 3, 4, 0)),
        ("0.1.0.dev0", (0, 1, 0, 0, 0)),
        ("0.1.0.dev3", (0, 1, 0, 0, 3)),
        ("1.2.3-alpha.4", (1, 2, 3, 1, 4)),
        ("1.2.3-beta", (1, 2, 3, 2, 0)),
        ("1.2.3-rc.2", (1, 2, 3, 3, 2)),
        ("1.2.3rc1", (1, 2, 3, 3, 1)),
        ("1.2.3+build.7", (1, 2, 3, 4, 0)),
    ],
)
def test_parse_version(text: str, expected: tuple[int, int, int, int, int]) -> None:
    assert parse_version(text) == expected


@pytest.mark.parametrize("text", ["", "  ", "abc", "1.2.3.4", "1.2.x", "1.2.3-", "v", "1..2"])
def test_parse_version_rejects_invalid(text: str) -> None:
    with pytest.raises(ValueError):
        parse_version(text)


def test_parse_version_rejects_non_string() -> None:
    with pytest.raises(ValueError):
        parse_version(123)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("remote", "current", "expected"),
    [
        ("0.2.0", "0.1.9", True),
        ("0.1.10", "0.1.9", True),
        ("0.1.0", "0.1.0", False),
        ("0.1", "0.1.0", False),
        ("0.1.0", "0.1", False),
        ("0.1.0", "0.1.0.dev0", True),
        ("0.1.0.dev1", "0.1.0.dev0", True),
        ("0.1.0rc1", "0.1.0", False),
        ("v0.2.0", "0.1.0", True),
        ("1.0.0", "0.9.9", True),
    ],
)
def test_is_newer(remote: str, current: str, expected: bool) -> None:
    assert is_newer(remote, current) is expected


def test_development_version_is_lower_than_release() -> None:
    assert parse_version("0.1.0.dev0") < parse_version("0.1.0")
    assert parse_version("0.1.0.dev0") < parse_version("0.1.0a1")
    assert parse_version("0.1.0a1") < parse_version("0.1.0b1")
    assert parse_version("0.1.0b1") < parse_version("0.1.0rc1")
    assert parse_version("0.1.0rc1") < parse_version("0.1.0")
