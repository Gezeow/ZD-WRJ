"""验收：诊断软件的任何代码都不得导入模拟飞机。"""

from __future__ import annotations

import ast
from pathlib import Path

_SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "zdwrj"


def _imports_simulator(tree: ast.AST) -> bool:
    """判断语法树是否导入 zdwrj.sim（绝对或相对导入）。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "zdwrj.sim" or alias.name.startswith("zdwrj.sim."):
                    return True
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                if module == "zdwrj.sim" or module.startswith("zdwrj.sim."):
                    return True
            else:
                # 相对导入：from .sim ... / from ..sim ...
                if module == "sim" or module.startswith("sim."):
                    return True
                # from . import sim
                if module == "" and any(alias.name == "sim" for alias in node.names):
                    return True
    return False


def test_diagnostic_code_does_not_import_simulator() -> None:
    offenders: list[str] = []
    for path in sorted(_SOURCE_ROOT.rglob("*.py")):
        relative = path.relative_to(_SOURCE_ROOT)
        if relative.parts[0] == "sim":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _imports_simulator(tree):
            offenders.append(str(relative))
    assert offenders == [], f"诊断软件代码导入了模拟飞机：{offenders}"
