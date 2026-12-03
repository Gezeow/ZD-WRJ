"""应用入口：版本参数、参数校验与打包启动自检。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys

import pytest

from zdwrj.app.main import main, run
from zdwrj.version import __version__


def test_run_version_prints_version(capsys) -> None:
    assert run(["--version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_main_raises_system_exit_with_zero(capsys) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == __version__


def test_unknown_argument_exits_with_two() -> None:
    with pytest.raises(SystemExit) as caught:
        run(["--not-an-option"])
    assert caught.value.code == 2


@pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None,
    reason="未安装 PySide6，跳过界面自检（CI 测试环境只安装 dev 依赖）",
)
def test_startup_check_passes_in_subprocess(tmp_path) -> None:
    environment = dict(
        os.environ,
        ZDWRJ_DATA_DIR=str(tmp_path / "data"),
        QT_QPA_PLATFORM="offscreen",
        PYTHONIOENCODING="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-c", "from zdwrj.app.main import main; main(['--startup-check'])"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, env=environment,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert list((tmp_path / "data" / "logs").glob("app-*.jsonl"))
