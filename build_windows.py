"""
build_windows.py
-----------------
Builds the standalone Windows executable with PyInstaller.

Prerequisites (place these before running):
  resources/ffmpeg.exe   - static ffmpeg build (e.g. from gyan.dev)
  resources/ffprobe.exe  - static ffprobe build, same source

  resources/logo.png and resources/icon.ico already ship in this repo.
  Note on redistribution: when distributing bundled FFmpeg binaries,
  include the corresponding FFmpeg license notice (LGPL/GPL matching the
  build configuration you selected).

Usage:
    pip install -r requirements-build.txt
    python build_windows.py

Output:
    dist/MSRT.exe
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESOURCES = ROOT / "resources"


def ensure_prereqs() -> bool:
    missing = []
    for name in ("ffmpeg.exe", "ffprobe.exe", "icon.ico"):
        if not (RESOURCES / name).exists():
            missing.append(name)

    if missing:
        print("Missing required files before building:")
        for m in missing:
            print(f"  - resources/{m}")
        print("\nSee the docstring at the top of build_windows.py for how to obtain them.")
        return False
    return True


def main() -> int:
    if not ensure_prereqs():
        return 1

    sep = ";" if sys.platform == "win32" else ":"
    add_data = [
        f"resources{sep}resources",
    ]

    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--onefile",
        "--windowed",
        "--name", "MSRT",
        "--icon", str(RESOURCES / "icon.ico"),
        # Ensure Windows Credential Manager backend for `keyring` is bundled.
        "--hidden-import", "keyring.backends.Windows",
    ]
    for entry in add_data:
        args += ["--add-data", entry]
    args.append(str(ROOT / "main.py"))

    print("Running:", " ".join(args))
    result = subprocess.run(args, cwd=str(ROOT))
    if result.returncode != 0:
        return result.returncode

    print("\nBuild complete: dist/MSRT.exe")
    print("Next: run Inno Setup on installer/setup.iss to produce the installer.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
