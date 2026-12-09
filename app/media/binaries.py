"""Locating the FFmpeg binary.

FFmpeg is not a Python dependency - it is an external executable - so every
place that starts it (capture, GPU egress, capability probing) has to agree on
*which* file to run. Two situations exist:

* **Bundled release** - `ffmpeg.exe` sits next to the executable (the GitHub
  workflow puts it there). PyInstaller's one-folder build keeps the exe in the
  application directory and a onefile build extracts next to itself, so the
  directory of ``sys.executable`` is where to look in both cases.
* **Source checkout** - whatever ``ffmpeg`` resolves to on ``PATH``.

Resolution order, first hit wins:

1. ``FFMPEG_BINARY`` environment variable (an explicit override, useful when
   you keep a specific NVENC build somewhere else),
2. ``ffmpeg[.exe]`` beside the running executable,
3. ``PATH``.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from app.settings import BASE_DIR

EXE_SUFFIX = ".exe" if os.name == "nt" else ""
FILENAME = f"ffmpeg{EXE_SUFFIX}"


def bundled_dir() -> Path:
    """Directory whose side-car binaries belong to this process.

    Frozen builds must not use ``__file__``: onefile extracts the code to a
    temporary directory that is deleted on exit, while the operator's own
    files (``.env``, ``config\\config.yaml``, ``ffmpeg.exe``) live beside the
    executable.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return BASE_DIR


def resolve_ffmpeg() -> str | None:
    """Absolute path (or PATH name) of the ffmpeg to run, ``None`` if missing."""
    override = os.environ.get("FFMPEG_BINARY", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return str(candidate)

    beside_exe = bundled_dir() / FILENAME
    if beside_exe.is_file() and os.access(beside_exe, os.X_OK):
        return str(beside_exe)

    return shutil.which("ffmpeg")
