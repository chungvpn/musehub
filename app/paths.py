"""Filesystem layout for MuseHub — identical from source and from ``MuseHub.exe``.

PyInstaller's one-file mode unpacks the bundled files into a temporary folder
(``sys._MEIPASS``) and sets ``__file__`` of every module to a path inside it.
Two different directories therefore matter:

* ``bundle_root()``  — read-only packaged files (``app/static``, icons, …);
* ``executable_dir()`` — the folder the user actually sees, where ``data/``
  (SQLite database, uploads) and ``.env`` have to live so they survive a
  restart and can be backed up by copying a folder.

Everything is overridable with environment variables, which is also how the
GitHub Actions smoke test keeps its temporary state out of ``dist/``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "MuseHub"


def is_frozen() -> bool:
    """True inside a PyInstaller build (``sys.frozen`` is set by the bootloader)."""
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    """Directory holding the packaged data files (``app/static``, …)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def static_dir() -> Path:
    """Front-end files (``index.html``, ``app.js``, PWA icons)."""
    return bundle_root() / "app" / "static"


def executable_dir() -> Path:
    """Folder the .exe (or the project checkout) lives in."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def data_dir() -> Path:
    """Writable state directory: database, uploads, backups.

    ``HUB_DATA_DIR`` wins; otherwise ``<exe folder>/data`` in a frozen build
    and ``<project>/data`` from source, so a double-clicked exe keeps its
    database next to itself instead of somewhere under ``%TEMP%``.
    """
    override = (os.getenv("HUB_DATA_DIR") or "").strip()
    base = Path(override).expanduser() if override else executable_dir() / "data"
    return base


def default_db_path() -> Path:
    return data_dir() / "musehub.db"


def env_file() -> Path:
    """``.env`` that the desktop entry creates and reads.

    ``HUB_ENV_FILE`` wins so a script (or the CI smoke test) can point the exe
    at a throwaway file instead of writing next to the binary.
    """
    override = (os.getenv("HUB_ENV_FILE") or "").strip()
    if override:
        return Path(override).expanduser()
    return executable_dir() / ".env"
