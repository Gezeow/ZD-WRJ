import json
import os
import subprocess
import sys
from pathlib import Path


def test_cli_collect_shows_steps_and_writes_summary_without_aircraft(tmp_path):
    script = """
import sys
from zdwrj.cli.main import main
from zdwrj.core.collect import pipeline
from zdwrj.core.session import environment
pipeline.list_serial_ports = lambda: []
def endpoints(ports, scan_unknown_ports):
    assert scan_unknown_ports is True
    return []
pipeline.plan_endpoints = endpoints
environment._collect_environment = lambda *args: {}
sys.argv = ['zdwrj', 'collect', '--scan-unknown-ports']
main()
"""
    data = tmp_path / "data"
    result = subprocess.run(
        [sys.executable, "-B", "-c", script], check=True, capture_output=True, encoding="utf-8", timeout=10,
        env={**os.environ, "ZDWRJ_DATA_DIR": str(data), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert "discover failed" in result.stdout and "close skipped" in result.stdout
    last = result.stdout.splitlines()[-1]
    assert last.startswith("会话目录 ")
    session_dir = Path(last.split(" ", 1)[1])
    assert session_dir.parent == data / "sessions"
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["connected"] is False
