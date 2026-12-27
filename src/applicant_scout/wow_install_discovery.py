"""Find a moved WoW client installation without scanning whole drives."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import subprocess
import sys

from .screenshots_path_probe import (
    WOW_CLIENT_ROOT_NAMES,
    _looks_like_wow_client_root,
)
from .wow_lifecycle import WOW_PROCESS_NAMES, _process_image_for_pid, _windows_process_snapshot


DISCOVER_WOW_ARG = "--internal-discover-wow-screenshots"
_DRIVE_FIXED = 3
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _running_wow_roots() -> list[Path] | None:
    """An incomplete snapshot cannot establish a unique active installation."""
    snapshot = _windows_process_snapshot()
    if snapshot is None:
        return None
    names = {name.casefold() for name in WOW_PROCESS_NAMES}
    roots: list[Path] = []
    for pid, name in snapshot:
        if name.casefold() not in names:
            continue
        image = _process_image_for_pid(pid)
        if image is None or image.name.casefold() != name.casefold():
            return None
        if image.parent.name.casefold() in WOW_CLIENT_ROOT_NAMES:
            roots.append(image.parent)
    return roots


def _fixed_drive_roots() -> list[Path]:
    if sys.platform != "win32":
        return []
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetLogicalDriveStringsW.argtypes = (wintypes.DWORD, wintypes.LPWSTR)
    kernel32.GetLogicalDriveStringsW.restype = wintypes.DWORD
    kernel32.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
    kernel32.GetDriveTypeW.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(512)
    length = kernel32.GetLogicalDriveStringsW(len(buffer), buffer)
    if not length or length >= len(buffer):
        return []
    return [
        Path(drive)
        for drive in ctypes.wstring_at(buffer, length).split("\0")
        if drive and kernel32.GetDriveTypeW(drive) == _DRIVE_FIXED
    ]


def discover_wow_screenshots(previous: Path) -> Path | None:
    """Find the same client flavor on another drive, if unambiguous."""
    previous = Path(previous)
    client_name = previous.parent.name.casefold()
    if previous.name.casefold() != "screenshots" or client_name not in WOW_CLIENT_ROOT_NAMES:
        return None

    def valid(root: Path) -> bool:
        return (
            root.name.casefold() == client_name
            and _looks_like_wow_client_root(root)
            and (root / "Screenshots").is_dir()
        )

    roots = _running_wow_roots()
    if roots is None:
        return None
    # Count active installs before checking folder readiness. A new client
    # may not have taken its first screenshot yet. Never save a stale copy.
    running = {root for root in roots if root.name.casefold() == client_name}
    if running:
        if len(running) != 1:
            return None
        active = running.pop()
        return active / "Screenshots" if valid(active) else None

    # Preserve a custom folder layout after a drive-letter move, then try the
    # usual Battle.net install locations. No recursive walk or network drives.
    relative_locations = [
        Path("Games") / "World of Warcraft" / client_name,
        Path("World of Warcraft") / client_name,
        Path("Program Files (x86)") / "World of Warcraft" / client_name,
        Path("Program Files") / "World of Warcraft" / client_name,
    ]
    try:
        relative_locations.insert(0, previous.parent.relative_to(previous.anchor))
    except ValueError:
        pass
    found: list[Path] = []
    for drive in _fixed_drive_roots():
        for relative in dict.fromkeys(relative_locations):
            root = drive / relative
            if valid(root):
                candidate = root / "Screenshots"
                if candidate not in found:
                    found.append(candidate)
    return found[0] if len(found) == 1 else None


def run_discovery_command(previous: str) -> int:
    try:
        candidate = discover_wow_screenshots(Path(previous))
        print(json.dumps({"path": str(candidate) if candidate else None}))
    except (OSError, ValueError):
        print('{"path": null}')
    return 0


def run_bounded_discovery(previous: Path, *, timeout_seconds: float = 5) -> Path | None:
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        args += ["-m", "applicant_scout"]
    args += [DISCOVER_WOW_ARG, str(previous)]
    try:
        completed = subprocess.run(
            args, capture_output=True, check=False, timeout=timeout_seconds,
            creationflags=_CREATE_NO_WINDOW,
        )
        if completed.returncode != 0 or len(completed.stdout) > 4096:
            return None
        payload = json.loads(completed.stdout)
        if isinstance(payload, dict) and set(payload) == {"path"} and isinstance(payload["path"], str):
            return Path(payload["path"])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None
