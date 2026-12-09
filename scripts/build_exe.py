#!/usr/bin/env python3
"""Package DesktopStream as a single executable.

    python scripts/build_exe.py            # PyInstaller one-folder build
    python scripts/build_exe.py --onefile  # single file (slower startup)

    # Nuitka alternative (smaller, faster, longer build):
    python -m nuitka --standalone --enable-plugin=no-qt \\
        --include-data-dir=web=web --include-data-dir=config=config \\
        --output-dir=dist/nuitka app/main.py

Notes
-----
* ffmpeg is **not** bundled by this script: the NVENC build depends on the
  machine's driver, and the binary is 100 MB+. Put `ffmpeg.exe` beside the
  executable (`app/media/binaries.py` looks there first), install it on PATH, or
  set `FFMPEG_BINARY`. The GitHub workflow (.github/workflows/build-exe.yml)
  downloads and bundles it for you.
* aiortc/PyAV pull native libraries (libsrtp, libopus, libvpx, ffmpeg). Always
  build on the oldest OS you intend to support and test the artefact on a clean
  machine - missing .so files surface only at runtime.
* `web/` and `config/` are data files and must be included explicitly.
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def build(onefile: bool, name: str = "desktopstream") -> int:
    # Invoke PyInstaller through the *running* interpreter (``python -m
    # PyInstaller``) rather than the ``pyinstaller`` script on PATH: that keeps
    # the build in the same virtualenv this script was started from, which is
    # what people get wrong when several Pythons are installed.
    if importlib.util.find_spec("PyInstaller") is None:
        print("pyinstaller is not installed: pip install -r requirements-dev.txt", file=sys.stderr)
        return 2

    sep = ";" if sys.platform == "win32" else ":"
    datas = [
        f"{ROOT / 'web'}{sep}web",
        f"{ROOT / 'config'}{sep}config",
    ]

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        name,
        "--distpath",
        str(DIST),
        "--workpath",
        str(BUILD),
        "--specpath",
        str(BUILD),
        # The entry point is app/main.py, but every import is absolute (``app.*``),
        # so the project root must be on the analysis path or the bundle is empty.
        "--paths",
        str(ROOT),
        # aiortc/av ship shared libraries; collect them and their metadata.
        "--collect-all",
        "aiortc",
        "--collect-all",
        "av",
        "--collect-all",
        "pylibsrtp",
        "--collect-all",
        "aioice",
        "--collect-all",
        "cryptography",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan.on",
    ]
    if onefile:
        cmd.append("--onefile")
    for data in datas:
        cmd += ["--add-data", data]
    cmd.append(str(ROOT / "app" / "main.py"))

    print("==>", " ".join(cmd))
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode == 0:
        print(f"\nBuilt into {DIST}/{name}")
        print("Run it with a .env next to the executable and ffmpeg.exe beside it (or on PATH).")
    return result.returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--onefile", action="store_true", help="bundle into a single binary")
    parser.add_argument("--name", default="desktopstream", help="executable name")
    args = parser.parse_args()
    raise SystemExit(build(args.onefile, args.name))
