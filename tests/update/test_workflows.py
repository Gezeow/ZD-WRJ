"""构建与发布工作流的基本检查（完整语法检查由 actionlint 完成）。

这些测试只验证关键约定，防止误改工作流后到标签推送时才发现问题。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_PINNED_ACTION = re.compile(r"^[^@\s]+@[0-9a-f]{40}(?:\s+#.*)?$")


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))


def _triggers(data: dict[str, Any]) -> dict[str, Any]:
    # YAML 1.1 会把 on 解析成布尔 True。
    return data.get("on") or data.get(True) or {}


def test_workflow_files_exist() -> None:
    for name in ("ci.yml", "build.yml", "release.yml"):
        assert (_WORKFLOWS / name).is_file(), name


def test_release_workflow_triggers_on_version_tags() -> None:
    data = _load("release.yml")
    triggers = _triggers(data)
    assert any(str(tag).startswith("v") for tag in triggers["push"]["tags"])
    assert data["permissions"]["contents"] == "write"


def test_build_workflow_is_manual_and_watches_packaging_paths() -> None:
    data = _load("build.yml")
    triggers = _triggers(data)
    assert "workflow_dispatch" in triggers
    paths = " ".join(triggers["push"]["paths"])
    for expected in ("installer/**", "src/zdwrj/app/**", "src/zdwrj/update/**"):
        assert expected in paths
    assert data["permissions"]["contents"] == "read"


def test_all_actions_are_pinned_to_release_commits() -> None:
    for name in ("ci.yml", "build.yml", "release.yml"):
        text = (_WORKFLOWS / name).read_text(encoding="utf-8")
        uses = re.findall(r"^\s*uses:\s*(\S.*)$", text, re.MULTILINE)
        assert uses, name
        for entry in uses:
            assert _PINNED_ACTION.match(entry.strip()), (name, entry)


def test_release_workflow_uploads_checksum_and_manifest() -> None:
    text = (_WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "latest.json" in text
    assert ".sha256" in text
    assert "--verify-tag" in text
    assert "gh release create" in text


def test_release_workflow_runs_install_smoke_test() -> None:
    text = (_WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "--startup-check" in text
    assert "unins000.exe" in text
    assert "/VERYSILENT" in text


def test_installer_assets_exist() -> None:
    installer = _ROOT / "installer"
    for name in ("zdwrj.iss", "zdwrj.spec", "zdwrj.ico", "ChineseSimplified.isl", "entrypoint.py"):
        assert (installer / name).is_file(), name


def test_application_icon_is_not_empty() -> None:
    icon = _ROOT / "installer" / "zdwrj.ico"
    assert icon.stat().st_size > 1024


def test_python_build_dependency_is_pinned() -> None:
    text = (_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^build\s*=\s*\["pyinstaller==\d+\.\d+\.\d+"\]', text, re.MULTILINE)
