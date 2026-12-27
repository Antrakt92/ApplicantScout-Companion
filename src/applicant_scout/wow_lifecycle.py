"""Windows helpers for starting/stopping the companion with WoW."""

from __future__ import annotations

import csv
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import os
from os import replace as _replace_file
from pathlib import Path
import stat
import subprocess
import sys
import threading
from typing import Literal


STARTUP_SHORTCUT_NAME = "ApplicantScout Companion.lnk"
STARTUP_SHORTCUT_CONFIG_TIMEOUT_SECONDS = 15
STARTUP_SHORTCUT_STAGING_DIR_NAME = ".ApplicantScoutShortcutTmp"
_STARTUP_APPROVAL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder"
WATCH_WOW_ARG = "--watch-wow"
WOW_PROCESS_NAMES = ("Wow.exe", "WowT.exe")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_ERROR_NO_MORE_FILES = 18
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ARGUMENT_LIST_SEPARATOR = "\x1f"
_CURRENT_SESSION_WATCHER: subprocess.Popen | None = None
_CURRENT_SESSION_WATCHER_START: object | None = None
_RETIRED_SESSION_WATCHERS: list[subprocess.Popen] = []
_CURRENT_SESSION_WATCHER_LOCK = threading.Lock()


@dataclass(frozen=True)
class LaunchSpec:
    executable: Path
    arguments: tuple[str, ...] = ()


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = (
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    )


def _tasklist_image_names(stdout: str) -> list[str]:
    names: list[str] = []
    for row in csv.reader(io.StringIO(stdout)):
        if row:
            image_name = row[0].strip()
            if image_name:
                names.append(image_name)
    return names


def _windows_process_image_names() -> list[str] | None:
    snapshot = _windows_process_snapshot()
    return None if snapshot is None else [name for _, name in snapshot]


def _windows_process_snapshot() -> list[tuple[int, str]] | None:
    """Return one Tool Help process snapshot, or None when Win32 cannot provide it."""
    if sys.platform != "win32":
        return None

    snapshot = None
    close_handle = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_snapshot = kernel32.CreateToolhelp32Snapshot
        process_first = kernel32.Process32FirstW
        process_next = kernel32.Process32NextW
        close_handle = kernel32.CloseHandle

        create_snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        create_snapshot.restype = wintypes.HANDLE
        process_first.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESSENTRY32W),
        )
        process_first.restype = wintypes.BOOL
        process_next.argtypes = process_first.argtypes
        process_next.restype = wintypes.BOOL
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL

        snapshot = create_snapshot(_TH32CS_SNAPPROCESS, 0)
        if snapshot in (None, _INVALID_HANDLE_VALUE):
            return None

        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ctypes.set_last_error(0)
        if not process_first(snapshot, ctypes.byref(entry)):
            # A complete system snapshot includes at least our own process.
            return None

        processes: list[tuple[int, str]] = []
        while True:
            image_name = entry.szExeFile.strip()
            if image_name:
                processes.append((entry.th32ProcessID, image_name))
            ctypes.set_last_error(0)
            if not process_next(snapshot, ctypes.byref(entry)):
                if ctypes.get_last_error() == _ERROR_NO_MORE_FILES:
                    return processes or None
                return None
    except (AttributeError, OSError, ValueError):
        return None
    finally:
        if (
            close_handle is not None
            and snapshot not in (None, _INVALID_HANDLE_VALUE)
        ):
            close_handle(snapshot)


def _startup_folder() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return (
            Path(appdata)
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
        )
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def startup_shortcut_path() -> Path:
    return _startup_folder() / STARTUP_SHORTCUT_NAME


def _startup_approval_state(value: object, value_type: int, binary_type: int) -> Literal[
    "enabled", "disabled", "unknown"
]:
    if value_type != binary_type or not isinstance(value, bytes) or len(value) != 12:
        return "unknown"
    state = int.from_bytes(value[:4], "little")
    if state in {2, 6, 8}:
        return "enabled"
    if state in {1, 3, 7, 9}:
        return "disabled"
    return "unknown"


def wow_sync_startup_state(*, shortcut_path: Path | None = None) -> Literal[
    "enabled", "disabled", "missing", "unknown", "unsupported"
]:
    """Read this user's shortcut and Windows approval without changing either."""
    if sys.platform != "win32":
        return "unsupported"
    shortcut = shortcut_path or startup_shortcut_path()
    if shortcut.name.casefold() != STARTUP_SHORTCUT_NAME.casefold():
        return "unknown"
    try:
        shortcut_stat = shortcut.stat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unknown"
    if not stat.S_ISREG(shortcut_stat.st_mode):
        return "unknown"
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _STARTUP_APPROVAL_KEY, 0, winreg.KEY_QUERY_VALUE
        ) as key:
            value, value_type = winreg.QueryValueEx(key, STARTUP_SHORTCUT_NAME)
    except FileNotFoundError:
        return "enabled"
    except (ImportError, OSError, TypeError, ValueError):
        return "unknown"
    return _startup_approval_state(value, value_type, winreg.REG_BINARY)


def enable_wow_sync_startup_approval(*, shortcut_path: Path | None = None) -> None:
    """Restore this shortcut's Windows approval only after an explicit user action."""
    state = wow_sync_startup_state(shortcut_path=shortcut_path)
    if state == "enabled":
        return
    if state != "disabled":
        raise OSError(f"Cannot enable ApplicantScout Windows startup: state is {state}.")
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _STARTUP_APPROVAL_KEY, 0,
            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
        ) as key:
            # Re-read after opening for writes so a newly changed or malformed
            # Windows value is never deleted based only on an earlier snapshot.
            value, value_type = winreg.QueryValueEx(key, STARTUP_SHORTCUT_NAME)
            current = _startup_approval_state(value, value_type, winreg.REG_BINARY)
            if current == "unknown":
                raise OSError("The Windows startup approval value is not recognized.")
            if current == "disabled":
                winreg.DeleteValue(key, STARTUP_SHORTCUT_NAME)
    except FileNotFoundError:
        pass
    except (ImportError, OSError, TypeError, ValueError) as exc:
        raise OSError(
            "Could not enable ApplicantScout Windows startup. "
            "Enable ApplicantScout Companion in Windows Settings > Apps > Startup."
        ) from exc
    if wow_sync_startup_state(shortcut_path=shortcut_path) != "enabled":
        raise OSError("Windows startup approval did not become enabled for ApplicantScout.")


def companion_launch_spec() -> LaunchSpec:
    if getattr(sys, "frozen", False):
        return LaunchSpec(Path(sys.executable))
    return LaunchSpec(Path(sys.executable), ("-m", "applicant_scout"))


def is_wow_running(
    process_names: tuple[str, ...] = WOW_PROCESS_NAMES,
    *,
    unknown_on_error: bool = False,
) -> bool | None:
    """Return True when a Retail WoW process is visible to this user."""
    image_names = _windows_process_image_names()
    if not image_names:
        try:
            completed = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
                creationflags=_CREATE_NO_WINDOW,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            if unknown_on_error:
                return None
            return False
        image_names = _tasklist_image_names(completed.stdout) if completed.returncode == 0 else []
        if not image_names:
            return None if unknown_on_error else False
    expected = {name.casefold() for name in process_names}
    return any(name.casefold() in expected for name in image_names)


def foreground_window_handle() -> int | None:
    """Return the foreground window handle on Windows, or None.

    None covers every "no focused window" shape: non-Windows platforms,
    probe failures, and a NULL hwnd (loading screens, mode flips, task
    switcher transients report exactly this).
    """
    if sys.platform != "win32":
        return None
    try:
        get_foreground_window = ctypes.windll.user32.GetForegroundWindow
        get_foreground_window.argtypes = ()
        get_foreground_window.restype = wintypes.HWND
        hwnd = get_foreground_window()
    except (AttributeError, OSError):
        return None
    return int(hwnd) if hwnd else None


def foreground_process_id(hwnd: int) -> int | None:
    """Return the process ID for the captured foreground window on Windows."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        get_window_process = ctypes.windll.user32.GetWindowThreadProcessId
        get_window_process.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        get_window_process.restype = wintypes.DWORD
        pid = wintypes.DWORD()
        thread_id = get_window_process(hwnd, ctypes.byref(pid))
        return int(pid.value) if thread_id and pid.value else None
    except (AttributeError, OSError):
        return None


ForegroundState = Literal["game", "other", "unknown"]


def classify_foreground_state(
    hwnd: int | None,
    pid: int | None,
    process_name: str | None,
    process_names: tuple[str, ...] = WOW_PROCESS_NAMES,
) -> ForegroundState:
    """Classify a foreground-window snapshot without touching Win32.

    "game" needs positive WoW evidence (resolvable exe match). "other" needs
    positive non-WoW evidence (a focused window owned by another process).
    "unknown" is everything else — NULL hwnd or unresolvable pid/process
    name, i.e. raid-join loading screens, mode flips, and DWM transients
    where no app is actually focused. Callers must only auto-hide on
    "other"; "unknown" never hides a visible overlay.
    """
    if not hwnd:
        return "unknown"
    if pid is None or pid <= 0:
        return "unknown"
    if not process_name:
        return "unknown"
    lowered = process_name.casefold()
    if any(lowered == expected.casefold() for expected in process_names):
        return "game"
    return "other"


def foreground_state(
    process_names: tuple[str, ...] = WOW_PROCESS_NAMES,
) -> ForegroundState:
    """Return the tri-state foreground classification for the live window."""
    if sys.platform != "win32":
        return "game"
    hwnd = foreground_window_handle()
    if not hwnd:
        return "unknown"
    pid = foreground_process_id(hwnd)
    if pid is None:
        return "unknown"
    return classify_foreground_state(
        hwnd, pid, process_name_for_pid(pid), process_names
    )


def process_name_for_pid(pid: int) -> str | None:
    """Return the executable basename for a Windows process id."""
    image = _process_image_for_pid(pid)
    return image.name if image is not None else None


def _process_image_for_pid(pid: int) -> Path | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        query_image_name = kernel32.QueryFullProcessImageNameW
        query_image_name.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        )
        query_image_name.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        handle = open_process(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not query_image_name(handle, 0, buffer, ctypes.byref(size)):
                return None
            return Path(buffer.value)
        finally:
            close_handle(handle)
    except (AttributeError, OSError, ValueError):
        return None


def is_wow_foreground(process_names: tuple[str, ...] = WOW_PROCESS_NAMES) -> bool:
    """Return True when the active window belongs to WoW."""
    return foreground_state(process_names) == "game"


def is_wow_sync_watcher_running(
    *,
    executable_path: Path | None = None,
    arguments: tuple[str, ...] | None = None,
    current_pid: int | None = None,
) -> bool:
    """Return True when this executable already has a --watch-wow helper."""
    spec = companion_launch_spec()
    executable = executable_path or spec.executable
    expected_arguments = arguments if arguments is not None else spec.arguments
    pid = os.getpid() if current_pid is None else current_pid
    # Windows PowerShell joins trailing -Command arguments into the script.
    # Pass paths and argument text through the child environment as data.
    query_env = dict(
        os.environ,
        APSCOUT_WATCH_QUERY_EXE=str(executable),
        APSCOUT_WATCH_QUERY_PID=str(pid),
        APSCOUT_WATCH_QUERY_MODE=WATCH_WOW_ARG,
        APSCOUT_WATCH_QUERY_ARGS=_ARGUMENT_LIST_SEPARATOR.join(expected_arguments),
    )
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                (
                    "$targetFull = [System.IO.Path]::GetFullPath($env:APSCOUT_WATCH_QUERY_EXE); "
                    "$currentPid = [int]$env:APSCOUT_WATCH_QUERY_PID; "
                    "$watchArg = $env:APSCOUT_WATCH_QUERY_MODE; "
                    "$needleText = $env:APSCOUT_WATCH_QUERY_ARGS; "
                    "$needles = if ($needleText) { "
                    "$needleText -split [char]31 "
                    "} else { @() }; "
                    "$found = Get-CimInstance Win32_Process | Where-Object { "
                    "$cmd = [string]$_.CommandLine; "
                    "$exe = [string]$_.ExecutablePath; "
                    "$matchesTarget = $false; "
                    "if ($exe) { try { "
                    "$matchesTarget = "
                    "([System.IO.Path]::GetFullPath($exe) -ieq $targetFull) "
                    "} catch { $matchesTarget = $false } }; "
                    "$matchesArgs = $cmd -and ($cmd.IndexOf("
                    "$watchArg, [System.StringComparison]::OrdinalIgnoreCase"
                    ") -ge 0); "
                    "foreach ($needle in $needles) { "
                    "if ($needle -and "
                    "$cmd.IndexOf($needle, [System.StringComparison]::OrdinalIgnoreCase) "
                    "-lt 0) { "
                    "$matchesArgs = $false } }; "
                    "$_.ProcessId -ne $currentPid -and $matchesTarget -and $matchesArgs "
                    "}; "
                    "if ($found) { exit 0 } else { exit 1 }"
                ),
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            timeout=5,
            env=query_env,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _ps_single_quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _create_shortcut(
    *,
    executable_path: Path,
    arguments: tuple[str, ...],
    shortcut_path: Path,
) -> None:
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = shortcut_path.parent / STARTUP_SHORTCUT_STAGING_DIR_NAME
    staging_dir.mkdir(exist_ok=True)
    temporary_shortcut_path = staging_dir / (
        f"{shortcut_path.stem}.{os.getpid()}.{threading.get_ident()}.lnk"
    )
    try:
        temporary_shortcut_path.unlink()
    except FileNotFoundError:
        pass
    exe = str(executable_path)
    shortcut_arguments = subprocess.list2cmdline([*arguments, WATCH_WOW_ARG])
    temporary_shortcut = str(temporary_shortcut_path)
    working_dir = str(executable_path.parent)
    script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "$shell = New-Object -ComObject WScript.Shell",
            f"$shortcut = $shell.CreateShortcut({_ps_single_quoted(temporary_shortcut)})",
            f"$shortcut.TargetPath = {_ps_single_quoted(exe)}",
            f"$shortcut.Arguments = {_ps_single_quoted(shortcut_arguments)}",
            f"$shortcut.WorkingDirectory = {_ps_single_quoted(working_dir)}",
            f"$shortcut.IconLocation = {_ps_single_quoted(exe + ',0')}",
            "$shortcut.WindowStyle = 7",
            "$shortcut.Save()",
        ]
    )
    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            check=True,
            creationflags=_CREATE_NO_WINDOW,
            timeout=STARTUP_SHORTCUT_CONFIG_TIMEOUT_SECONDS,
        )
        _replace_file(temporary_shortcut_path, shortcut_path)
    finally:
        try:
            temporary_shortcut_path.unlink()
        except FileNotFoundError:
            pass
        try:
            staging_dir.rmdir()
        except OSError:
            pass


def configure_wow_sync_startup(
    enabled: bool,
    *,
    executable_path: Path | None = None,
    arguments: tuple[str, ...] | None = None,
    shortcut_path: Path | None = None,
    restore_windows_approval: bool = False,
) -> Path | None:
    """Create/remove a per-user Startup shortcut for WoW lifecycle mode."""
    shortcut = shortcut_path or startup_shortcut_path()
    if not enabled:
        try:
            shortcut.unlink()
        except FileNotFoundError:
            pass
        return None

    spec = companion_launch_spec()
    executable = executable_path or spec.executable
    launch_arguments = arguments if arguments is not None else spec.arguments
    _create_shortcut(
        executable_path=executable,
        arguments=launch_arguments,
        shortcut_path=shortcut,
    )
    if restore_windows_approval:
        enable_wow_sync_startup_approval(shortcut_path=shortcut)
    return shortcut


def start_wow_sync_watcher(
    *,
    executable_path: Path | None = None,
    arguments: tuple[str, ...] | None = None,
    check_existing: bool = True,
) -> subprocess.Popen | None:
    """Start the current-session watcher used by the Startup shortcut.

    The Startup folder only runs on Windows sign-in. When a user enables
    "Start and stop with WoW" from Settings mid-session, launch the same watcher
    immediately so the next WoW launch in this session is also covered.
    """
    spec = companion_launch_spec()
    executable = executable_path or spec.executable
    launch_arguments = arguments if arguments is not None else spec.arguments
    global _CURRENT_SESSION_WATCHER, _CURRENT_SESSION_WATCHER_START
    with _CURRENT_SESSION_WATCHER_LOCK:
        # A previous shutdown can fail even if the helper later exits normally.
        # Only a confirmed exit releases ownership for a replacement launch.
        still_retired = []
        for retired in _RETIRED_SESSION_WATCHERS:
            try:
                if retired.poll() is not None:
                    continue
            except (OSError, subprocess.SubprocessError):
                pass
            still_retired.append(retired)
        _RETIRED_SESSION_WATCHERS[:] = still_retired
        if _RETIRED_SESSION_WATCHERS:
            raise RuntimeError("A previous WoW lifecycle watcher still requires shutdown")
        current = _CURRENT_SESSION_WATCHER
        if _CURRENT_SESSION_WATCHER_START is not None or (
            current is not None and current.poll() is None
        ):
            return None
        _CURRENT_SESSION_WATCHER = None
        launch_owner = object()
        _CURRENT_SESSION_WATCHER_START = launch_owner
    try:
        if check_existing and is_wow_sync_watcher_running(
            executable_path=executable,
            arguments=launch_arguments,
        ):
            return None
        with _CURRENT_SESSION_WATCHER_LOCK:
            if _CURRENT_SESSION_WATCHER_START is not launch_owner:
                return None
        process = subprocess.Popen(
            [str(executable), *launch_arguments, WATCH_WOW_ARG],
            cwd=str(executable.parent),
            close_fds=True,
            creationflags=_CREATE_NO_WINDOW,
        )
        with _CURRENT_SESSION_WATCHER_LOCK:
            if _CURRENT_SESSION_WATCHER_START is launch_owner:
                _CURRENT_SESSION_WATCHER = process
                return process
        # A disable/shutdown can retire this launch while Popen is outside the
        # lock. Reap its own process without touching a newer launch's owner.
        if process is not None and not _stop_owned_session_watcher(process, timeout=2.0):
            raise RuntimeError("Could not stop a retired WoW lifecycle watcher")
        return None
    finally:
        with _CURRENT_SESSION_WATCHER_LOCK:
            if _CURRENT_SESSION_WATCHER_START is launch_owner:
                _CURRENT_SESSION_WATCHER_START = None


def stop_current_session_watcher(*, timeout: float = 2.0) -> bool:
    """Stop the helper launched for this settings session, if it is still live."""
    global _CURRENT_SESSION_WATCHER, _CURRENT_SESSION_WATCHER_START
    with _CURRENT_SESSION_WATCHER_LOCK:
        process = _CURRENT_SESSION_WATCHER
        _CURRENT_SESSION_WATCHER = None
        _CURRENT_SESSION_WATCHER_START = None
        if process is not None and not any(item is process for item in _RETIRED_SESSION_WATCHERS):
            _RETIRED_SESSION_WATCHERS.append(process)
        processes = tuple(_RETIRED_SESSION_WATCHERS)
    stopped = True
    for process in processes:
        if not _stop_owned_session_watcher(process, timeout=timeout):
            stopped = False
    return stopped


def _stop_owned_session_watcher(process: subprocess.Popen, *, timeout: float) -> bool:
    # Retain failed terminations so a later disable/shutdown can retry rather
    # than reporting success after losing the only handle to a live helper.
    with _CURRENT_SESSION_WATCHER_LOCK:
        if not any(item is process for item in _RETIRED_SESSION_WATCHERS):
            _RETIRED_SESSION_WATCHERS.append(process)
    stopped = _stop_session_watcher_process(process, timeout=timeout)
    if stopped:
        with _CURRENT_SESSION_WATCHER_LOCK:
            _RETIRED_SESSION_WATCHERS[:] = [
                item for item in _RETIRED_SESSION_WATCHERS if item is not process
            ]
    return stopped


def _stop_session_watcher_process(process: subprocess.Popen, *, timeout: float) -> bool:
    try:
        if process.poll() is not None:
            return True
        process.terminate()
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=timeout)
            return True
        except (OSError, subprocess.SubprocessError):
            return False
    except (OSError, subprocess.SubprocessError):
        return False
