"""Platform specific application directories."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "DJManager"
IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"


INSTALLED_MARKER = "installed.marker"  # written next to the exe by the Windows installer
PORTABLE_DATA = "DJManager-data"


def executable() -> Path:
    return Path(sys.executable).resolve()


def install_mode() -> str:
    """'source', 'installed' (Windows installer), 'portable' (Windows exe), 'macapp' (macOS
    app bundle) or 'binary' (Linux)."""
    if not getattr(sys, "frozen", False):
        return "source"
    if IS_WINDOWS:
        return "installed" if (executable().parent / INSTALLED_MARKER).exists() else "portable"
    if IS_MAC:
        return "macapp" if app_bundle() else "binary"
    return "binary"


def app_bundle() -> Path | None:
    """The .app the program runs from (macOS): <name>.app/Contents/MacOS/<executable>."""
    exe = executable()
    if IS_MAC and len(exe.parents) > 2 and exe.parents[2].suffix == ".app" and exe.parent.name == "MacOS":
        return exe.parents[2]
    return None


def _override() -> Path | None:
    # Tests and portable setups keep everything in one place.
    value = os.environ.get("DJMANAGER_HOME")
    if value:
        return Path(value)
    if install_mode() == "portable":
        return executable().parent / PORTABLE_DATA
    return None


def config_dir() -> Path:
    base = _override()
    if base:
        path = base / "config"
    elif IS_WINDOWS:
        path = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / APP_NAME
    elif IS_MAC:
        path = Path.home() / "Library" / "Application Support" / APP_NAME / "config"
    else:
        path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dj-manager"
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_dir() -> Path:
    base = _override()
    if base:
        path = base / "data"
    elif IS_WINDOWS:
        path = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / APP_NAME
    elif IS_MAC:
        path = Path.home() / "Library" / "Application Support" / APP_NAME
    else:
        path = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "dj-manager"
    path.mkdir(parents=True, exist_ok=True)
    return path


def backups_dir() -> Path:
    path = data_dir() / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def deps_dir() -> Path:
    path = data_dir() / "deps"
    path.mkdir(parents=True, exist_ok=True)
    return path


def work_dir() -> Path:
    """Scratch space for spotdl save files and download staging."""
    path = data_dir() / "work"
    path.mkdir(parents=True, exist_ok=True)
    return path
