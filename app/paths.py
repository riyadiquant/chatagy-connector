"""Portable path resolution for both source runs and PyInstaller builds."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def app_base_dir() -> Path:
    """Folder holding the portable executable (or project root when running from source)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_dir() -> Path:
    """Read-only bundled assets folder (_MEIPASS when frozen, project root from source)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass).resolve()
    return Path(__file__).resolve().parent.parent


def ui_dir() -> Path:
    cand = resource_dir() / "app" / "ui"
    if cand.is_dir():
        return cand
    return Path(__file__).resolve().parent / "ui"


def data_dir() -> Path:
    """Portable writable folder right next to AGYatHome.exe."""
    override = os.environ.get("AGY_PORTABLE_DATA", "").strip()
    d = Path(override).expanduser().resolve() if override else app_base_dir() / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return data_dir() / "config.json"


def server_state_dir() -> Path:
    d = data_dir() / "server"
    d.mkdir(parents=True, exist_ok=True)
    return d


def browser_profile_dir() -> Path:
    d = data_dir() / "browser-profile"
    d.mkdir(parents=True, exist_ok=True)
    return d


def sessions_dir() -> Path:
    d = data_dir() / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def logs_dir() -> Path:
    d = data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def vendor_dir() -> Path:
    d = app_base_dir() / "vendor"
    if d.is_dir():
        return d
    res = resource_dir() / "vendor"
    if res.is_dir():
        return res
    d.mkdir(parents=True, exist_ok=True)
    return d


def cloudflared_path() -> Path | None:
    """Return bundled cloudflared.exe if present, else check vendor next to data_dir or PATH."""
    for cand in (
        app_base_dir() / "cloudflared.exe",
        app_base_dir() / "vendor" / "cloudflared.exe",
        resource_dir() / "vendor" / "cloudflared.exe",
        data_dir() / "bin" / "cloudflared.exe",
    ):
        if cand.is_file():
            return cand
    import shutil

    found = shutil.which("cloudflared")
    return Path(found) if found else None


def tailscale_path() -> Path | None:
    import shutil

    found = shutil.which("tailscale")
    if found:
        return Path(found)
    for cand in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Tailscale" / "tailscale.exe",
    ):
        if cand.is_file():
            return cand
    return None
