# -*- mode: python ; coding: utf-8 -*-
"""ZD-WRJ 的 PyInstaller 打包脚本。

用法（在仓库根目录）：

    python -m PyInstaller --noconfirm --clean installer/zdwrj.spec

生成 `dist/ZD-WRJ/ZD-WRJ.exe`（--onedir 窗口程序）。实际入口函数是
`zdwrj.app.main:main`，由同目录的 `entrypoint.py` 转发。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()
PROJECT_ROOT = SPEC_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"

# 内置规则与参数映射随程序分发（PyInstaller 的 _internal 目录内）。
# 只收集 .yaml，避免把 __init__.py 与 __pycache__ 当作数据重复打包。
datas = []
for package in ("profiles", "rules"):
    package_dir = SRC_DIR / "zdwrj" / package
    for item in sorted(package_dir.glob("*.yaml")):
        datas.append((str(item), f"zdwrj/{package}"))

# 界面与更新模块是延迟导入的；truststore 按平台运行时选择实现，一并收集。
hiddenimports = [
    "zdwrj.app.window",
    "PySide6.QtCore",
    "PySide6.QtWidgets",
    *collect_submodules("truststore"),
]

a = Analysis(
    [str(SPEC_DIR / "entrypoint.py")],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["zdwrj.sim", "tests", "pytest", "_pytest"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ZD-WRJ",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(SPEC_DIR / "zdwrj.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ZD-WRJ",
)
