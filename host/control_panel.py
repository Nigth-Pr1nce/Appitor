"""Compatibility launcher for the Windows Monitor control panel.

The GUI is implemented with built-in WinForms so Python does not need Tkinter.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    project_root = Path(__file__).resolve().parents[1]
    launcher_exe = project_root / "Monitor.exe"
    if launcher_exe.is_file():
        subprocess.Popen([str(launcher_exe)], cwd=project_root)
        return 0

    panel_script = project_root / "Monitor.ps1"
    if not panel_script.is_file():
        print(f"Не найден интерфейс управления: {panel_script}", file=sys.stderr)
        return 1

    powershell = Path(
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    )
    if not powershell.is_file():
        powershell = Path("powershell.exe")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.call(
        [
            str(powershell),
            "-NoProfile",
            "-STA",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(panel_script),
        ],
        cwd=project_root,
        creationflags=creationflags,
    )


if __name__ == "__main__":
    raise SystemExit(main())
