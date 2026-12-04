"""
Build the desktop app as one Windows program: dist/SPAN Margin Checker.exe (no Python needed to run it).

    pip install pyinstaller openpyxl
    python tools/build_exe.py

Bundles margin_gui.py, the engine (span/, build.py helpers), config.json and data/mcx_lot_sizes.csv.
A config.json placed next to the .exe overrides the bundled settings (span/config.py).
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEP = os.pathsep  # PyInstaller --add-data "source;dest" on Windows


def main() -> int:
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
           "--name", "SPAN Margin Checker",
           "--distpath", str(ROOT / "dist"), "--workpath", str(ROOT / "dist" / ".work"), "--specpath", str(ROOT / "dist" / ".work"),
           "--paths", str(ROOT),
           "--add-data", f"{ROOT / 'config.json'}{SEP}.",
           "--add-data", f"{ROOT / 'data' / 'mcx_lot_sizes.csv'}{SEP}data",
           "--hidden-import", "build", "--hidden-import", "openpyxl",
           *(a for m in ("pandas", "numpy", "matplotlib", "scipy", "IPython", "pytest", "PyQt5", "PySide6")
             for a in ("--exclude-module", m)),
           str(ROOT / "margin_gui.py")]
    print(" ".join(f'"{c}"' if " " in c else c for c in cmd))
    r = subprocess.run(cmd, cwd=ROOT)
    exe = ROOT / "dist" / "SPAN Margin Checker.exe"
    if r.returncode == 0 and exe.exists():
        print(f"\nBuilt {exe} ({exe.stat().st_size / 1e6:.1f} MB)")
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
