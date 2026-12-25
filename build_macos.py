"""
build_macos.py
---------------
Builds the standalone macOS app bundle (MSRT.app) with PyInstaller,
then packages it into a distributable .dmg.

Prerequisites (place these before running):
  resources/ffmpeg    - STANDALONE static macOS ffmpeg binary (no extension)
  resources/ffprobe   - STANDALONE static macOS ffprobe binary, same source
                         IMPORTANT: copying binaries directly from Homebrew
                         (`$(brew --prefix ffmpeg)/bin/ffmpeg`) does NOT
                         produce a standalone binary because Homebrew FFmpeg
                         dynamically links against dylibs under /opt/homebrew
                         (or /usr/local/opt) that are absent on clean Macs.
                         Use static macOS builds (verified with `otool -L`)
                         or bundle/relocate all non-system dylibs inside the
                         app bundle. Include the matching FFmpeg license
                         notice when redistributing binaries.

  resources/icon.icns already ships in this repo (see scripts/make_icns.py).

Usage:
    pip install -r requirements-build.txt
    python build_macos.py

Output:
    dist/MSRT.app
    dist/MSRT.dmg
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parent
RESOURCES = ROOT / "resources"
DIST = ROOT / "dist"

_ALLOWED_DYLIB_PREFIXES = (
    "/usr/lib/",
    "/System/Library/",
    "@executable_path/",
    "@loader_path/",
    "@rpath/",
)


def inspect_non_system_dylibs(binary_path: Path) -> List[str]:
    """Use `otool -L` to detect non-system shared library dependencies on macOS."""
    proc = subprocess.run(
        ["otool", "-L", str(binary_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        return [f"<otool failed: {proc.stderr.strip()}>"]

    external: List[str] = []
    for line in proc.stdout.splitlines()[1:]:
        dep = line.strip().split(" (", 1)[0].strip()
        if not dep:
            continue
        if not dep.startswith(_ALLOWED_DYLIB_PREFIXES):
            external.append(dep)
    return external


def ensure_prereqs(*, allow_dynamic_ffmpeg: bool = False) -> bool:
    if sys.platform != "darwin":
        print(
            "build_macos.py must be run on macOS (PyInstaller cannot cross-build "
            "a macOS app from Linux/Windows). Use the GitHub Actions workflow "
            "'build-macos' instead if you don't have a Mac available."
        )
        return False

    missing = []
    for name in ("ffmpeg", "ffprobe"):
        path = RESOURCES / name
        if not path.exists():
            missing.append(name)
        elif not (path.stat().st_mode & 0o111):
            print(f"resources/{name} exists but isn't executable — run: chmod +x resources/{name}")
            return False

    if missing:
        print("Missing required files before building:")
        for m in missing:
            print(f"  - resources/{m}")
        print("\nSee the docstring at the top of build_macos.py for how to obtain them.")
        return False

    if not (RESOURCES / "icon.icns").exists():
        print("resources/icon.icns is missing. Generate it with: python scripts/make_icns.py")
        return False

    # Verify bundled ffmpeg/ffprobe do not depend on machine-local Homebrew dylibs.
    if shutil.which("otool"):
        for name in ("ffmpeg", "ffprobe"):
            deps = inspect_non_system_dylibs(RESOURCES / name)
            if deps:
                print(f"WARNING: resources/{name} links against non-system dynamic libraries:")
                for dep in deps[:10]:
                    print(f"  - {dep}")
                if len(deps) > 10:
                    print(f"  ... and {len(deps) - 10} more")
                if not allow_dynamic_ffmpeg:
                    print(
                        "\nRefusing to package a non-standalone binary that will fail on clean Macs.\n"
                        "Provide static ffmpeg/ffprobe binaries (or pass --allow-dynamic-ffmpeg for local/CI testing)."
                    )
                    return False

    return True


def build_app() -> int:
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--windowed",
        "--name", "MSRT",
        "--icon", str(RESOURCES / "icon.icns"),
        "--add-data", f"{RESOURCES}:resources",
        # Ensure macOS Keychain backend for `keyring` is bundled.
        "--hidden-import", "keyring.backends.macOS",
        "--codesign-identity", "-",
        "--osx-bundle-identifier", "com.msrt.app",
        str(ROOT / "main.py"),
    ]
    print("Running:", " ".join(args))
    result = subprocess.run(args, cwd=str(ROOT))
    return result.returncode


def build_dmg() -> int:
    app_path = DIST / "MSRT.app"
    dmg_path = DIST / "MSRT.dmg"
    if not app_path.exists():
        print(f"Expected {app_path} to exist after the PyInstaller build, but it's missing.")
        return 1
    if dmg_path.exists():
        dmg_path.unlink()

    if shutil.which("create-dmg"):
        result = subprocess.run([
            "create-dmg",
            "--volname", "MSRT",
            "--window-size", "600", "400",
            "--icon-size", "100",
            "--icon", "MSRT.app", "150", "180",
            "--app-drop-link", "450", "180",
            str(dmg_path), str(app_path),
        ])
        return result.returncode

    result = subprocess.run([
        "hdiutil", "create",
        "-volname", "MSRT",
        "-srcfolder", str(app_path),
        "-ov", "-format", "UDZO",
        str(dmg_path),
    ])
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build MSRT.app and MSRT.dmg for macOS.")
    parser.add_argument(
        "--allow-dynamic-ffmpeg",
        action="store_true",
        help="Allow non-standalone ffmpeg/ffprobe (e.g., Homebrew binaries) for local/CI testing only.",
    )
    args = parser.parse_args(argv)

    if not ensure_prereqs(allow_dynamic_ffmpeg=args.allow_dynamic_ffmpeg):
        return 1

    rc = build_app()
    if rc != 0:
        return rc

    rc = build_dmg()
    if rc != 0:
        return rc

    print("\nBuild complete: dist/MSRT.app and dist/MSRT.dmg")
    print(
        "Note: this build is only ad-hoc signed (--codesign-identity -), which is "
        "not notarized for Gatekeeper distribution. Sign and notarize with an "
        "Apple Developer ID for public releases."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
