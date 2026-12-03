import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from zipfile import ZipFile

from zdwrj.version import __version__


def _cli(app_data, *args):
    cmd = Path(sysconfig.get_path("scripts")) / ("zdwrj.exe" if sys.platform == "win32" else "zdwrj")
    return subprocess.run(
        [str(cmd), *args], check=True, capture_output=True, encoding="utf-8", timeout=12,
        env={**os.environ, "ZDWRJ_DATA_DIR": str(app_data), "PYTHONDONTWRITEBYTECODE": "1"},
    ).stdout


def test_sessions_and_export_bundle_support_multiple_session_ids(tmp_path):
    root = tmp_path / "app"
    ids = ["20261204-100000-123abc", "20261204-110000-321cab"]
    for ident in ids:
        (root / "sessions" / ident).mkdir(parents=True)
    output = _cli(root, "sessions")
    assert [line.split("\t")[0] for line in output.splitlines()] == list(reversed(ids))
    path = Path(_cli(root, "export-bundle", "--session", *ids, "--out", str(tmp_path / "out"),
                     "--without-flightlogs").strip())
    assert path.is_file() and path.name.startswith("ZD-WRJ-诊断包-") and path.name.endswith("-noid.zip")
    with ZipFile(path) as archive:
        assert json.loads(archive.read("manifest.json"))["sessions"] == list(reversed(ids))
        assert "environment.json" in archive.namelist()


def test_cli_env_prints_json(tmp_path):
    configuration = json.loads(_cli(tmp_path / "app", "env"))
    assert configuration["app"]["version"] == __version__
    assert configuration["disk"]["path"] == str(tmp_path / "app")
