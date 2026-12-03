import ast
import subprocess
import sys
import sysconfig
from pathlib import Path

from zdwrj.version import __version__


def test_installed_cli_reports_project_version() -> None:
    cli_name = "zdwrj.exe" if sys.platform == "win32" else "zdwrj"
    cli = Path(sysconfig.get_path("scripts")) / cli_name
    result = subprocess.run([cli, "--version"], check=True, capture_output=True, text=True, timeout=10)
    assert result.stdout.strip() == __version__ == "0.1.0.dev0"


def test_core_does_not_import_gui_libraries() -> None:
    core = Path(__file__).resolve().parents[1] / "src" / "zdwrj" / "core"
    gui = {"PySide6", "PySide2", "PyQt6", "PyQt5", "pyqtgraph", "tkinter", "wx", "gi"}
    for path in core.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imports = [node.module]
            else:
                continue
            assert gui.isdisjoint(name.split(".")[0] for name in imports), path
