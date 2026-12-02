"""Entry point: wires config → screenshot watcher → state machine → WCL fetcher → overlay."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import ctypes
from dataclasses import dataclass, field as dataclass_field, replace
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import shutil
import subprocess
import sys
import threading
import tempfile
import time
from pathlib import Path
from typing import Any, Literal, Protocol

from PySide6.QtCore import QObject, QThread, QTimer, Qt, QEventLoop, Signal, QCoreApplication
from PySide6.QtGui import QAction, QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QMessageBox, QSystemTrayIcon

from . import __version__
from . import app_bootstrap as _app_bootstrap
from . import runtime_control as _runtime_control
from . import snapshot_pipeline as _snapshot_pipeline
from .usage import UsageClient
from .usage_events import UsageActivity
from .atomic_io import (
    apply_private_directory_mode,
    apply_private_file_mode,
    deferred_privatization_pending_count,
    atomic_write_bytes,
    flush_deferred_privatization,
    set_startup_privatization_deferred,
)
from .config import (
    CONFIG_WRITE_LOCK,
    Config,
    ConfigError,
    _parse_bool_setting,
    _parse_cache_ttl_seconds,
    _record_config_write,
    config_write_generation,
    is_config_ready,
    load_config,
    normalize_wcl_region,
    read_user_config_values,
    resolve_screenshots_path,
    save_config_values,
    save_discovered_screenshots_path,
    saved_config_source,
    screenshots_path_candidate,
    user_cache_dir,
    user_config_path,
    user_log_dir,
    user_log_dir_candidates,
    validate_metric_preferences,
)
from .constants import CLASS_ID_TO_NAME, REGION_ID_TO_WCL, ROLE_BYTE_TO_NAME
from .live_snapshot_cache import (
    LIVE_SNAPSHOT_RESTORE_GRACE_SECONDS,
    LiveSnapshotCacheWriter,
    clear_live_snapshot_if_saved_at,
    live_snapshot_source_identity,
    load_live_snapshot,
)
from .metric_preferences import DEFAULT_METRIC_PREFERENCES, MetricPreferences
from .overlay import OverlayWindow
from .producer_identity import is_placeholder_transport_identity, resolve_transport_player
from .raiderio_local import (
    LOOKUP_PAYLOAD_CACHE_DIR_NAME,
    RaiderIOLocalReader,
    clear_lookup_payload_cache,
    wow_client_root_from_screenshots_path,
)
from .screenshot import (
    DecodedRosterMember,
    RioSummaryContext,
    ScreenshotWatcher,
    Snapshot,
    SnapshotSource,
    clear_screenshot_manual_indexes,
    cleanup_appscout_screenshots,
    format_screenshot_cleanup_summary,
    positive_int_arg,
    snapshot_ordering_source,
    snapshot_source_order_key,
    same_snapshot_source_generation,
    snapshot_rio_context,
    screenshot_cleanup_exit_code,
    system_exit_code,
)
from .screenshots_path_probe import WOW_CLIENT_ROOT_NAMES
from .settings_dialog import (
    ReleaseNotesDialog,
    SCREENSHOTS_PATH_PROBE_ARG,
    SETTINGS_QUIT_BLOCKED_MESSAGE as SETTINGS_QUIT_BLOCKED_MESSAGE,
    SettingsDialog,
    SettingsUpdateResult,
    open_folder,
    run_bounded_screenshots_path_probe,
    run_screenshots_path_probe_command,
)
from .state import Applicant, AppState, LeaderKey, Listing, RosterMember, WoWPlayer
from .updater import (
    UPDATE_DOWNLOADS_DIR_NAME,
    InstallProgressEstimator,
    check_for_update,
    download_update_installer,
    expected_install_total_bytes,
    in_app_exe_update_blocked_reason,
    install_progress_basis,
    launch_update_installer,
    measure_directory_bytes,
    verify_launched_install_promotion,
    UpdateResult,
    UpdateDownloadControl,
    UpdateCancelled,
    UpdateProgress,
    update_result_has_installable_asset,
)
from .wcl import (
    CharacterCache,
    WCLAuth,
    WCLClient,
    applicant_has_explicit_realm,
    default_realm_from_player,
    derive_server_slug,
    split_name_realm,
    wcl_metric_role,
)
from .wow_lifecycle import (
    WATCH_WOW_ARG,
    configure_wow_sync_startup,
    enable_wow_sync_startup_approval,
    foreground_state,
    is_wow_foreground,
    is_wow_running,
    start_wow_sync_watcher,
    stop_current_session_watcher,
    wow_sync_startup_state,
)
from .wow_install_discovery import (
    DISCOVER_WOW_ARG,
    run_bounded_discovery,
    run_discovery_command,
)


log = logging.getLogger("applicant_scout")
_RIO_LOOKUP_FAILED = object()
RIO_PRELOAD_REFRESH_INTERVAL_SECONDS = 30.0
APP_ICON_PATH = Path(__file__).with_name("assets") / "app_icon.ico"
APP_USER_MODEL_ID = "Antrakt.ApplicantScout.Companion"
CONTROL_SERVER_NAME = _runtime_control.CONTROL_SERVER_NAME
LEGACY_CONTROL_SERVER_NAME = _runtime_control.LEGACY_CONTROL_SERVER_NAME
CONTROL_OWNER_NAME = _runtime_control.CONTROL_OWNER_NAME
CONTROL_SHUTDOWN_ARG = "--shutdown-running-instance"
SHOW_SETTINGS_ARG = "--show-settings"
CONTROL_QUIT_COMMAND = _runtime_control.CONTROL_QUIT_COMMAND
CONTROL_SHOW_SETTINGS_COMMAND = _runtime_control.CONTROL_SHOW_SETTINGS_COMMAND
UPDATE_QUIT_BLOCKED_MESSAGE = (
    "Update is installing. Wait for it to finish before quitting."
)
WOW_EXIT_POLL_MS = 5000
WOW_EXIT_MISSES_BEFORE_QUIT = 3
# H2: pre-QApplication duplicate probe budget. One scoped connect only; the
# legacy endpoint stays covered by _create_control_server after startup.
_DUPLICATE_PROBE_TIMEOUT_MS = 75
UPDATE_CHECK_INITIAL_MS = 1_000
UPDATE_CHECK_INTERVAL_MS = 60 * 60 * 1000
# One prompt re-check after a handoff recovery (or a promotion mismatch)
# instead of waiting for the next hourly check.
UPDATE_CHECK_PROMPT_RECHECK_MS = 5_000
UPDATE_HANDOFF_POLL_INTERVAL_MS = 1_000
UPDATE_HANDOFF_INSTALL_PROGRESS_MS = 300
UPDATE_HANDOFF_RECOVERY_MS = 180_000
UPDATE_HANDOFF_INSTALLER_EXITED_MESSAGE = (
    "Update installer exited before closing ApplicantScout. "
    "You can retry the update or quit and install manually."
)
UPDATE_HANDOFF_PROMOTION_MISMATCH_MESSAGE = (
    "Update installer exited, but the installed version did not change. "
    "You can retry the update or quit and install manually."
)
UPDATE_HANDOFF_TIMEOUT_MESSAGE = (
    "Update installer did not close ApplicantScout in time. "
    "Finish or cancel any Windows installer prompt, then quit and install manually."
)
_RETIRED_WATCHER_TRACKER_ATTR = "_applicant_scout_retired_watcher_tracker"
_UPDATE_INSTALL_LOCK = threading.Lock()
_QT_APPLICATION_CLASS = QApplication
# Bound for joining the non-daemon WoW startup shortcut worker during quit:
# an unbounded join() hangs the quit path when the worker never returns.
_WOW_SYNC_CLOSE_JOIN_TIMEOUT_S = 5.0
# Shared budget for stopping retired screenshot watchers during quit:
# watchdog Observer.stop()+join can block for seconds per watcher on Windows
# storage paths, so stragglers are logged and shutdown continues.
_RETIRED_WATCHERS_STOP_BUDGET_S = 10.0


_ControlCommandResult = _runtime_control.ControlCommandResult
_DuplicateInstanceFound = _runtime_control.DuplicateInstanceFound
_ControlServerUnavailable = _runtime_control.ControlServerUnavailable
_RuntimeOwner = _runtime_control.RuntimeOwner


def _acquire_runtime_owner(
    owner_name: str = CONTROL_OWNER_NAME,
) -> _RuntimeOwner | None:
    return _runtime_control.acquire_runtime_owner(owner_name)


class _DeferredGuiAction:
    def __init__(self) -> None:
        self._callback: Callable[[], None] | None = None
        self._pending = False

    def request(self) -> None:
        if self._callback is None:
            self._pending = True
            return
        QTimer.singleShot(0, self._callback)

    def set_callback(self, callback: Callable[[], None]) -> None:
        self._callback = callback
        if not self._pending:
            return
        self._pending = False
        QTimer.singleShot(0, callback)


class _WCLRegionRuntime:
    def __init__(self, fallback_region: str):
        self._fallback_region = (fallback_region or "EU").upper()
        self._live_region: str | None = None

    @property
    def effective_region(self) -> str:
        return self._live_region or self._fallback_region

    def set_fallback(self, region: str) -> bool:
        before = self.effective_region
        self._fallback_region = (region or "EU").upper()
        return self.effective_region != before

    def set_live_region_id(self, region_id: int) -> bool:
        region = REGION_ID_TO_WCL.get(region_id)
        if region is None:
            return False
        before = self.effective_region
        self._live_region = region
        return self.effective_region != before


class _WowLifecycleSignals(QObject):
    checked = Signal(bool)
    checkFailed = Signal()


class _StartupVerificationSignals(QObject):
    verified = Signal(object)


class _WowLifecycleCheckExecutor:
    """Single long-lived thread for periodic WoW lifecycle checks (M6).

    Previously every 5s timer tick spawned (and reaped) a throwaway thread.
    One daemon worker draining a queue performs the same checks in order
    without per-tick thread churn. Checks never overlap: the timer-side
    ``checking`` flag still suppresses a new submission while one is queued.
    """

    def __init__(self) -> None:
        self._pending: queue.Queue[Callable[[], None]] = queue.Queue()
        self._thread = threading.Thread(
            target=self._drain,
            name="ApplicantScoutWoWLifecycleCheck",
            daemon=True,
        )
        self._thread.start()

    def _drain(self) -> None:
        while True:
            worker = self._pending.get()
            try:
                worker()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log.warning("WoW lifecycle check failed: %s", exc)
            finally:
                self._pending.task_done()

    def submit(self, worker: Callable[[], None]) -> None:
        self._pending.put(worker)


_WOW_LIFECYCLE_CHECK_EXECUTOR: _WowLifecycleCheckExecutor | None = None
_WOW_LIFECYCLE_CHECK_EXECUTOR_LOCK = threading.Lock()


def _run_wow_lifecycle_check(worker: Callable[[], None]) -> None:
    global _WOW_LIFECYCLE_CHECK_EXECUTOR
    executor = _WOW_LIFECYCLE_CHECK_EXECUTOR
    if executor is None:
        with _WOW_LIFECYCLE_CHECK_EXECUTOR_LOCK:
            executor = _WOW_LIFECYCLE_CHECK_EXECUTOR
            if executor is None:
                executor = _WowLifecycleCheckExecutor()
                _WOW_LIFECYCLE_CHECK_EXECUTOR = executor
    executor.submit(worker)


@dataclass(frozen=True)
class _SettingsApplyResult:
    cfg: Config
    auth: Any
    watcher: Any
    current_screenshots_dir: Path
    wow_exit_timer: Any
    overrides: list[str]


@dataclass(frozen=True)
class _PersistedConfigSnapshot:
    path: Path
    contents: bytes | None


class TrayController:
    def __init__(
        self,
        *,
        app: QApplication,
        icon: QIcon,
        window: OverlayWindow,
        show_settings: Callable[[], None],
        open_logs: Callable[[], str],
        run_update: Callable[[], None],
        quit_app: Callable[[], None],
    ) -> None:
        self.tray = QSystemTrayIcon(icon, app)
        self.tray.setToolTip("ApplicantScout Companion is running")
        self.menu = QMenu()

        self.settings_action = _add_menu_action(self.menu, "Open settings")
        self.settings_action.triggered.connect(lambda *_args: show_settings())

        self.show_overlay_action = _add_menu_action(self.menu, "Show overlay")
        self.show_overlay_action.triggered.connect(
            lambda *_args: self._show_overlay(window)
        )

        self.hide_overlay_action = _add_menu_action(self.menu, "Hide overlay")
        self.hide_overlay_action.triggered.connect(
            lambda *_args: window.collapse_to_launcher()
        )

        self.update_action = _add_menu_action(self.menu, "Update")
        self.update_action.setEnabled(False)
        self.update_action.triggered.connect(lambda *_args: run_update())
        self._latest_update_version: str | None = None
        self._update_in_progress = False
        self._install_percent: int | None = None

        self.open_logs_action = _add_menu_action(self.menu, "Open logs")
        self.open_logs_action.triggered.connect(
            lambda *_args: self._open_logs(open_logs)
        )

        self.menu.addSeparator()
        self.quit_action = _add_menu_action(self.menu, "Quit ApplicantScout")
        self.quit_action.triggered.connect(lambda *_args: self._request_quit(quit_app))

        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(
            lambda reason: self._handle_activation(reason, show_settings)
        )

    def show(self) -> None:
        self.tray.show()
        self.tray.showMessage(
            "ApplicantScout Companion",
            "Running in the system tray. Right-click for settings.",
            QSystemTrayIcon.MessageIcon.Information,
            5000,
        )

    def set_update_available(self, latest_version: str | None) -> None:
        self._latest_update_version = latest_version
        self._render_update_state()

    def set_update_in_progress(self, in_progress: bool) -> None:
        self._update_in_progress = in_progress
        if not in_progress:
            self._install_percent = None
        self._render_update_state()

    def set_update_progress(self, progress: UpdateProgress) -> None:
        """Mirror installer-handoff percent into the tray action/tooltip."""
        if progress.phase == "installing" and progress.total_bytes:
            self._install_percent = min(
                100, progress.downloaded_bytes * 100 // progress.total_bytes
            )
        else:
            self._install_percent = None
        if self._update_in_progress:
            self._render_update_state()

    def _render_update_state(self) -> None:
        if self._update_in_progress:
            if self._install_percent is not None:
                self.update_action.setText(
                    f"Installing update... {self._install_percent}%"
                )
                tooltip = (
                    "ApplicantScout Companion update is installing "
                    f"({self._install_percent}%)."
                )
            else:
                self.update_action.setText("Installing update...")
                tooltip = "ApplicantScout Companion update is installing"
            self.update_action.setEnabled(False)
            self.quit_action.setEnabled(False)
            self.tray.setToolTip(tooltip)
            return
        self.quit_action.setEnabled(True)
        if self._latest_update_version:
            self.update_action.setText(f"Update to {self._latest_update_version}")
            self.update_action.setEnabled(True)
            self.tray.setToolTip(
                "ApplicantScout Companion is running - update "
                f"{self._latest_update_version} is available"
            )
            return
        self.update_action.setText("Update")
        self.update_action.setEnabled(False)
        self.tray.setToolTip("ApplicantScout Companion is running")

    def _request_quit(self, quit_app: Callable[[], None]) -> None:
        if self._update_in_progress:
            self.show_update_quit_blocked()
            return
        quit_app()

    def show_update_quit_blocked(self) -> None:
        self.tray.showMessage(
            "ApplicantScout update",
            UPDATE_QUIT_BLOCKED_MESSAGE,
            QSystemTrayIcon.MessageIcon.Warning,
            7000,
        )

    def _show_overlay(self, window: OverlayWindow) -> None:
        window.restore_from_tray()

    def _open_logs(self, open_logs: Callable[[], str]) -> None:
        try:
            open_logs()
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not open logs from tray: %s", exc)
            self.tray.showMessage(
                "ApplicantScout logs",
                f"Could not open logs: {exc}",
                QSystemTrayIcon.MessageIcon.Warning,
                7000,
            )

    def _handle_activation(
        self,
        reason: QSystemTrayIcon.ActivationReason,
        show_settings: Callable[[], None],
    ) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            show_settings()


def _add_menu_action(menu: QMenu, text: str) -> QAction:
    action = menu.addAction(text)
    if action is None:
        raise RuntimeError(f"Could not create tray menu action: {text}")
    return action


def _app_icon() -> QIcon:
    icon = QIcon(str(APP_ICON_PATH))
    return icon if not icon.isNull() else QIcon()


def _set_windows_app_user_model_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except (AttributeError, OSError, ValueError):
        log.debug("Could not set Windows AppUserModelID", exc_info=True)


def _send_control_command(
    command: bytes,
    *,
    timeout_ms: int = 2000,
    server_names: tuple[str, ...] | None = None,
) -> _ControlCommandResult:
    return _runtime_control.send_control_command(
        command,
        timeout_ms=timeout_ms,
        socket_factory=QLocalSocket,
        server_names=(
            (CONTROL_SERVER_NAME, LEGACY_CONTROL_SERVER_NAME)
            if server_names is None
            else server_names
        ),
    )


def _shutdown_running_instance(timeout_ms: int = 2000) -> int:
    return _runtime_control.shutdown_running_instance(
        timeout_ms=timeout_ms,
        send_command=_send_control_command,
    )


def _control_command_acknowledged(result: _ControlCommandResult) -> bool:
    return _runtime_control.control_command_acknowledged(result)


def _has_running_instance(timeout_ms: int = 100) -> bool:
    return _runtime_control.has_running_instance(
        timeout_ms=timeout_ms,
        socket_factory=QLocalSocket,
        server_names=(CONTROL_SERVER_NAME, LEGACY_CONTROL_SERVER_NAME),
    )


def _create_control_server(
    app: QApplication,
    *,
    quit_app: Callable[[], None],
    show_settings: Callable[[], None],
    can_quit: Callable[[], bool] | None = None,
    prepare_quit: Callable[[], bool] | None = None,
    quit_blocked: Callable[[], None] | None = None,
) -> QLocalServer:
    return _runtime_control.create_control_server(
        app,
        quit_app=quit_app,
        show_settings=show_settings,
        can_quit=can_quit,
        prepare_quit=prepare_quit,
        quit_blocked=quit_blocked,
        acquire_owner=_acquire_runtime_owner,
        send_command=_send_control_command,
        local_server_type=QLocalServer,
        server_name=CONTROL_SERVER_NAME,
        show_settings_command=CONTROL_SHOW_SETTINGS_COMMAND,
        drain_connections=_drain_control_connections,
    )


def _drain_control_connections(
    server: QLocalServer,
    quit_app: Callable[[], None],
    show_settings: Callable[[], None],
    *,
    can_quit: Callable[[], bool] | None = None,
    prepare_quit: Callable[[], bool] | None = None,
    quit_blocked: Callable[[], None] | None = None,
) -> None:
    _runtime_control.drain_control_connections(
        server,
        quit_app,
        show_settings,
        can_quit=can_quit,
        prepare_quit=prepare_quit,
        quit_blocked=quit_blocked,
        handle_command=_handle_control_command,
    )


def _handle_control_command(
    socket: QLocalSocket,
    quit_app: Callable[[], None],
    show_settings: Callable[[], None] | None = None,
    *,
    can_quit: Callable[[], bool] | None = None,
    prepare_quit: Callable[[], bool] | None = None,
    quit_blocked: Callable[[], None] | None = None,
    command: bytes | None = None,
) -> None:
    _runtime_control.handle_control_command(
        socket,
        quit_app,
        show_settings,
        can_quit=can_quit,
        prepare_quit=prepare_quit,
        quit_blocked=quit_blocked,
        schedule=lambda callback: QTimer.singleShot(0, callback),
        command=command,
    )


def _create_tray_controller(
    app: QApplication,
    *,
    icon: QIcon,
    window: OverlayWindow,
    show_settings: Callable[[], None],
    open_logs: Callable[[], str],
    run_update: Callable[[], None],
    quit_app: Callable[[], None],
) -> TrayController | None:
    if not QSystemTrayIcon.isSystemTrayAvailable():
        log.warning(
            "System tray is unavailable; settings are only available in overlay."
        )
        return None
    app.setQuitOnLastWindowClosed(False)
    controller = TrayController(
        app=app,
        icon=icon,
        window=window,
        show_settings=show_settings,
        open_logs=open_logs,
        run_update=run_update,
        quit_app=quit_app,
    )
    controller.show()
    return controller


def _start_daemon_thread(
    target: Callable[[], None],
    *,
    name: str,
    on_start_error: Callable[[Exception], None] | None = None,
) -> threading.Thread | None:
    """Launch optional background work without stranding caller-owned state."""
    try:
        worker = threading.Thread(target=target, name=name, daemon=True)
        worker.start()
    except Exception as exc:  # noqa: BLE001 - local worker launch boundary
        log.warning("Could not start %s thread: %s", name, exc)
        if on_start_error is not None:
            try:
                on_start_error(exc)
            except Exception as callback_exc:  # noqa: BLE001 - preserve GUI loop
                log.warning(
                    "Could not recover after %s thread start failure: %s",
                    name,
                    callback_exc,
                )
        return None
    return worker


def _start_startup_background_thread(
    target: Callable[[], None],
    *,
    name: str,
    on_start_error: Callable[[Exception], None] | None = None,
) -> threading.Thread | None:
    """Launch startup-path background work on its own seam (H1/H3).

    Update flows intercept the generic _start_daemon_thread launcher in
    tests; startup verification and ACL privatization must not appear in
    their worker queues, so they start here instead. Same fire-and-forget
    error handling.
    """
    try:
        worker = threading.Thread(target=target, name=name, daemon=True)
        worker.start()
    except Exception as exc:  # noqa: BLE001 - local worker launch boundary
        log.warning("Could not start %s thread: %s", name, exc)
        if on_start_error is not None:
            try:
                on_start_error(exc)
            except Exception as callback_exc:  # noqa: BLE001 - preserve GUI loop
                log.warning(
                    "Could not recover after %s thread start failure: %s",
                    name,
                    callback_exc,
                )
        return None
    return worker


def _validate_oauth_async(client: WCLClient) -> threading.Thread | None:
    """Start a fresh, generation-safe OAuth probe off the GUI thread."""
    validation = client.begin_auth_validation()
    if validation is None:
        return None
    return _start_daemon_thread(
        lambda: client.run_auth_validation(validation),
        name="WCLAuthValidator",
        on_start_error=lambda _exc: client.cancel_auth_validation(validation),
    )


@dataclass(frozen=True)
class VersionDelta:
    """Outcome of the version/player-identity block of ``apply_snapshot``."""

    region_identity_changed: bool = False
    default_realm_changed: bool = False
    version_applied: bool = False
    version_signal_region_id: int | None = None


@dataclass(frozen=True)
class IdentityDelta:
    """Incoming producer identity vs the currently tracked producer."""

    incoming_player_name: str = ""
    incoming_player_realm: str = ""
    incoming_region: str | None = None
    player_identity_changed: bool = False


@dataclass(frozen=True)
class RosterDiff:
    """Pure roster diff: decoded snapshot rows vs current party members."""

    new_by_id: dict[str, DecodedRosterMember] = dataclass_field(default_factory=dict)
    old_ids: frozenset[str] = frozenset()
    new_ids: frozenset[str] = frozenset()
    removed_ids: frozenset[str] = frozenset()
    added_ids: frozenset[str] = frozenset()
    structurally_changed: bool = False


@dataclass(frozen=True)
class ListingOutcome:
    """Carry from the listing block to the applicant-diff tail of ``apply_snapshot``."""

    consumed: bool = False
    new_listing: Listing | None = None
    old_listing: Listing | None = None
    new_leader_key: LeaderKey | None = None
    leader_key_changed: bool = False
    rio_summary_target_key: int = 0


class StateMachine(QObject):
    """Applies decoded Snapshot to AppState via diff; emits per-applicant signals.

    Snapshot is idempotent (full state per shot) — companion holds 'previous'
    state, computes added/updated/removed sets, emits matching signals so
    OverlayWindow's existing slots fire identically to the old chatlog flow.
    Preserves WCL percentile cache when an applicant's spec_id is unchanged."""

    applicantAdded = Signal(Applicant)
    applicantUpdated = Signal(Applicant)
    applicantRemoved = Signal(str)
    listingChanged = Signal()
    cleared = Signal()
    rosterChanged = Signal()
    # Region change → main wires to wcl_client.region so non-EU users don't
    # silently get "Server not found" with default config.
    versionUpdated = Signal(int)
    _rioPreloadCompleted = Signal(str, int, int)

    def __init__(
        self,
        state: AppState,
        parent=None,
        rio_reader: Any | None = None,
        *,
        rio_preload_monotonic: Callable[[], float] = time.monotonic,
    ):
        super().__init__(parent)
        self._state = state
        self._rio_reader = rio_reader
        self._rio_reader_generation = 0
        self._rio_reader_binding_depth = 0
        self._rio_preload_monotonic = rio_preload_monotonic
        self._rio_preload_serial = 0
        self._rio_preload_current_key: tuple[int, str] | None = None
        self._rio_preload_active: tuple[int, str, int] | None = None
        self._rio_preload_completed_key: tuple[int, str] | None = None
        self._rio_preload_refresh_after = 0.0
        initial_identity = state.player.full_name.strip().casefold()
        self._producer_player_name, separator, initial_realm = (
            initial_identity.partition("-")
        )
        self._producer_player_realm = initial_realm if separator else ""
        self._producer_region = REGION_ID_TO_WCL.get(state.player.region_id)
        self._rioPreloadCompleted.connect(self._on_rio_preload_completed)

    def set_rio_reader(self, rio_reader: Any | None) -> None:
        self._rio_reader = rio_reader
        self._rio_reader_generation += 1

    def _apply_snapshot_with_rio_reader(
        self,
        snap: Snapshot,
        rio_reader: Any | None,
    ) -> None:
        previous_reader = self._rio_reader
        self._rio_reader = rio_reader
        self._rio_reader_binding_depth += 1
        try:
            self.apply_snapshot(snap)
        finally:
            self._rio_reader_binding_depth -= 1
            self._rio_reader = previous_reader

    def _preload_local_rio_region(self, region_token: str | None) -> None:
        if (
            self._rio_reader_binding_depth > 0
            or self._rio_reader is None
            or region_token is None
        ):
            return
        preload = getattr(self._rio_reader, "preload_region_async", None)
        if not callable(preload):
            return
        generation = self._rio_reader_generation
        request_key = (generation, region_token)
        key_changed = request_key != self._rio_preload_current_key
        active = self._rio_preload_active
        if not key_changed and active is not None and active[:2] == request_key:
            return
        now = self._rio_preload_monotonic()
        if (
            not key_changed
            and self._rio_preload_completed_key == request_key
            and now < self._rio_preload_refresh_after
        ):
            return
        self._rio_preload_current_key = request_key
        self._rio_preload_serial += 1
        serial = self._rio_preload_serial
        request = (generation, region_token, serial)
        self._rio_preload_active = request

        def _on_loaded() -> None:
            self._rioPreloadCompleted.emit(region_token, generation, serial)

        try:
            preload(region_token, on_loaded=_on_loaded)
        except TypeError:
            try:
                preload(region_token)
            except Exception:
                if self._rio_preload_active == request:
                    self._rio_preload_active = None
                raise
            if self._rio_preload_active == request:
                self._rio_preload_active = None
                self._rio_preload_completed_key = request_key
                self._rio_preload_refresh_after = (
                    self._rio_preload_monotonic() + RIO_PRELOAD_REFRESH_INTERVAL_SECONDS
                )
        except Exception:
            if self._rio_preload_active == request:
                self._rio_preload_active = None
            raise

    def _on_rio_preload_completed(
        self, region_token: str, generation: int, serial: int
    ) -> None:
        request = (generation, region_token, serial)
        if request != self._rio_preload_active:
            return
        self._rio_preload_active = None
        self._rio_preload_completed_key = (generation, region_token)
        self._rio_preload_refresh_after = (
            self._rio_preload_monotonic() + RIO_PRELOAD_REFRESH_INTERVAL_SECONDS
        )
        if generation != self._rio_reader_generation:
            return
        current_region = REGION_ID_TO_WCL.get(self._state.player.region_id)
        if region_token != current_region:
            return
        self._reenrich_local_rio_rows()

    def _reenrich_local_rio_rows(self) -> None:
        if self._rio_reader is None:
            return
        for applicant in list(self._state.applicants.values()):
            if self._apply_current_local_rio_context(
                applicant, preserve_on_failure=True
            ):
                self.applicantUpdated.emit(applicant)
        roster_changed = False
        for member in list(self._state.party_members.values()):
            roster_changed = (
                self._apply_current_local_rio_context(member, preserve_on_failure=True)
                or roster_changed
            )
        if roster_changed:
            self.rosterChanged.emit()

    def _rio_profile_for(self, decoded_name: str):
        if self._rio_reader is None:
            return None
        default_realm = default_realm_from_player(self._state.player.full_name)
        name, realm = split_name_realm(decoded_name, default_realm)
        region = REGION_ID_TO_WCL.get(self._state.player.region_id)
        try:
            profile = self._rio_reader.lookup_profile(
                name,
                realm,
                region,
                allow_load=False,
            )
        except Exception as exc:  # noqa: BLE001 - local DB is an enrichment boundary
            log.debug("Local RaiderIO lookup failed: %s", exc)
            return _RIO_LOOKUP_FAILED
        return profile

    @staticmethod
    def _rio_dungeon_rows_from_profile(profile, decoded_rows: list[dict]) -> list[dict]:
        rows = [dict(row) for row in decoded_rows]
        if profile is None or profile is _RIO_LOOKUP_FAILED:
            return rows
        if not getattr(profile, "has_mplus_profile", True):
            return rows
        return [dict(row) for row in profile.dungeons]

    @staticmethod
    def _rio_raid_progress_from_profile(profile) -> dict[str, dict]:
        if profile is None or profile is _RIO_LOOKUP_FAILED:
            return {}
        progress = getattr(profile, "raid_progress", None)
        if not isinstance(progress, dict):
            return {}
        return {
            str(difficulty): dict(data)
            for difficulty, data in progress.items()
            if isinstance(data, dict)
        }

    @staticmethod
    def _rio_score_from_profile(profile, decoded_score: int) -> int:
        score = decoded_score if isinstance(decoded_score, int) else 0
        if profile is None or profile is _RIO_LOOKUP_FAILED:
            return score
        profile_score = getattr(profile, "current_score", 0)
        if isinstance(profile_score, bool) or not isinstance(profile_score, int):
            return score
        return max(score, profile_score)

    @staticmethod
    def _rio_previous_from_profile(
        profile, *, source: str = "character"
    ) -> tuple[int, int | None]:
        if profile is None or profile is _RIO_LOOKUP_FAILED:
            return 0, None
        if not getattr(profile, "has_mplus_profile", True):
            return 0, None
        prefix = {"character": "previous", "main": "main_previous",
                  "warband": "warband_previous"}[source]
        score = getattr(profile, f"{prefix}_score", 0)
        season = getattr(profile, f"{prefix}_score_season", None)
        if (
            isinstance(score, bool)
            or not isinstance(score, int)
            or score <= 0
            or isinstance(season, bool)
            or not isinstance(season, int)
            or not 0 <= season <= 3
        ):
            return 0, None
        return score, season

    @staticmethod
    def _rio_profile_flag_from_profile(profile, decoded_flag: bool) -> bool:
        if decoded_flag:
            return True
        if profile is None or profile is _RIO_LOOKUP_FAILED:
            return False
        return bool(getattr(profile, "has_mplus_profile", True))

    @staticmethod
    def _record_rio_transport_fields(
        target: Applicant,
        *,
        score: int,
        rio_profile: bool,
        rio_dungeons: list[dict],
    ) -> None:
        target.rio_transport_score = score
        target.rio_transport_profile = rio_profile
        target.rio_transport_dungeons = [dict(row) for row in rio_dungeons]

    @staticmethod
    def _rio_transport_fields(
        source: Applicant,
    ) -> tuple[int, bool, list[dict]]:
        score = source.rio_transport_score
        if score is None:
            score = source.score if isinstance(source.score, int) else 0
        rio_profile = source.rio_transport_profile
        if rio_profile is None:
            rio_profile = bool(source.rio_profile)
        rio_dungeons = source.rio_transport_dungeons
        if rio_dungeons is None:
            rio_dungeons = source.rio_dungeons
        return score, rio_profile, [dict(row) for row in rio_dungeons]

    def _apply_current_local_rio_context(
        self,
        target: Applicant,
        *,
        preserve_on_failure: bool,
    ) -> bool:
        profile = self._rio_profile_for(target.name)
        if profile is _RIO_LOOKUP_FAILED:
            if preserve_on_failure:
                return False
            # The previous local profile belongs to a different identity
            # context. Fall back to transport evidence even when the replacement
            # database lookup fails; stale region/realm evidence is not valid.
            profile = None
        transport_score, transport_profile, transport_rows = self._rio_transport_fields(
            target
        )
        rows = self._rio_dungeon_rows_from_profile(profile, transport_rows)
        raid_progress = self._rio_raid_progress_from_profile(profile)
        score = self._rio_score_from_profile(profile, transport_score)
        previous_score, previous_season = self._rio_previous_from_profile(profile)
        main_previous_score, main_previous_season = self._rio_previous_from_profile(
            profile, source="main"
        )
        warband_previous_score, warband_previous_season = self._rio_previous_from_profile(
            profile, source="warband"
        )
        rio_profile = self._rio_profile_flag_from_profile(profile, transport_profile)
        if (
            rows == target.rio_dungeons
            and raid_progress == target.rio_raid_progress
            and score == target.score
            and previous_score == target.rio_previous_score
            and previous_season == target.rio_previous_season
            and main_previous_score == target.rio_main_previous_score
            and main_previous_season == target.rio_main_previous_season
            and warband_previous_score == target.rio_warband_previous_score
            and warband_previous_season == target.rio_warband_previous_season
            and rio_profile == target.rio_profile
        ):
            return False
        target.rio_dungeons = rows
        target.rio_raid_progress = raid_progress
        target.score = score
        target.rio_previous_score = previous_score
        target.rio_previous_season = previous_season
        target.rio_main_previous_score = main_previous_score
        target.rio_main_previous_season = main_previous_season
        target.rio_warband_previous_score = warband_previous_score
        target.rio_warband_previous_season = warband_previous_season
        target.rio_profile = rio_profile
        return True

    @staticmethod
    def _roster_key(name: str) -> str:
        return name.strip().lower()

    def _applicant_character_identity(self, name: str) -> tuple[str, str, str | None]:
        default_realm = default_realm_from_player(self._state.player.full_name)
        character_name, realm = split_name_realm(name, default_realm)
        return (
            character_name.strip().casefold(),
            derive_server_slug(realm),
            REGION_ID_TO_WCL.get(self._state.player.region_id),
        )

    @staticmethod
    def _copy_wcl_data(source: Applicant, target: Applicant) -> None:
        target.fetch_status = source.fetch_status
        target.error_message = source.error_message
        target.wcl_error_kind = source.wcl_error_kind
        target.raid_normal = source.raid_normal
        target.raid_heroic = source.raid_heroic
        target.raid_mythic = source.raid_mythic
        target.raid_normal_median = source.raid_normal_median
        target.raid_heroic_median = source.raid_heroic_median
        target.raid_mythic_median = source.raid_mythic_median
        target.raid_evidence = {key: dict(value) for key, value in source.raid_evidence.items()}
        target.mplus_dps = source.mplus_dps
        target.mplus_hps = source.mplus_hps
        target.mplus_dps_median = source.mplus_dps_median
        target.mplus_hps_median = source.mplus_hps_median
        target.mplus_dps_breakdown = list(source.mplus_dps_breakdown)
        target.mplus_hps_breakdown = list(source.mplus_hps_breakdown)
        target.raid_boss_parses = {
            difficulty: [dict(row) for row in rows]
            for difficulty, rows in source.raid_boss_parses.items()
        }
        target.wcl_metric_preferences = source.wcl_metric_preferences
        target.wcl_availability = dict(source.wcl_availability)
        target.raid_boss_availability = dict(source.raid_boss_availability)
        target.raid_boss_publication_epochs = dict(source.raid_boss_publication_epochs)

    @staticmethod
    def _transport_class_known(class_name: str) -> bool:
        return any(class_id > 0 and name == class_name for class_id, name in CLASS_ID_TO_NAME.items())

    @staticmethod
    def _transport_class_changed(source: Applicant, target_class: str) -> bool:
        return (StateMachine._transport_class_known(source.cls)
                and StateMachine._transport_class_known(target_class)
                and source.cls != target_class)

    @staticmethod
    def _preserve_known_transport_fields(source: Applicant, target: Applicant) -> None:
        if target.name == source.name:
            if (not StateMachine._transport_class_known(target.cls)
                    and StateMachine._transport_class_known(source.cls)):
                target.cls = source.cls
        if target.name == source.name and not StateMachine._transport_class_changed(source, target.cls):
            if target.spec_id <= 0 < source.spec_id:
                target.spec_id = source.spec_id
            if target.ilvl <= 0 < source.ilvl:
                target.ilvl = source.ilvl

    @staticmethod
    def _capture_local_rio_fields(
        source: Applicant,
    ) -> tuple[int, bool, list[dict], dict[str, dict], int, int | None, int, int | None, int, int | None]:
        score = source.score if isinstance(source.score, int) else 0
        return (
            score,
            bool(source.rio_profile),
            [dict(row) for row in source.rio_dungeons],
            {
                str(difficulty): dict(data)
                for difficulty, data in source.rio_raid_progress.items()
                if isinstance(data, dict)
            },
            source.rio_previous_score,
            source.rio_previous_season,
            source.rio_main_previous_score,
            source.rio_main_previous_season,
            source.rio_warband_previous_score,
            source.rio_warband_previous_season,
        )

    @staticmethod
    def _preserve_local_rio_fields(
        fields: tuple[int, bool, list[dict], dict[str, dict], int, int | None, int, int | None, int, int | None],
        target: Applicant,
    ) -> None:
        (
            score,
            rio_profile,
            rio_dungeons,
            rio_raid_progress,
            previous_score,
            previous_season,
            main_previous_score,
            main_previous_season,
            warband_previous_score,
            warband_previous_season,
        ) = fields
        target_score = target.score if isinstance(target.score, int) else 0
        if score > target_score:
            target.score = score
        if rio_profile:
            target.rio_profile = True
        if rio_dungeons:
            target.rio_dungeons = [dict(row) for row in rio_dungeons]
        if rio_raid_progress:
            target.rio_raid_progress = {
                str(difficulty): dict(data)
                for difficulty, data in rio_raid_progress.items()
            }
        target.rio_previous_score = previous_score
        target.rio_previous_season = previous_season
        target.rio_main_previous_score = main_previous_score
        target.rio_main_previous_season = main_previous_season
        target.rio_warband_previous_score = warband_previous_score
        target.rio_warband_previous_season = warband_previous_season

    def _local_rio_identity_stable(
        self,
        source_name: str,
        target_name: str,
        *,
        region_identity_changed: bool,
        default_realm_changed: bool,
    ) -> bool:
        if self._applicant_character_identity(
            source_name
        ) != self._applicant_character_identity(target_name):
            return False
        return not StateMachine._identity_context_changed(
            target_name,
            region_identity_changed=region_identity_changed,
            default_realm_changed=default_realm_changed,
        )

    @staticmethod
    def _identity_context_changed(
        name: str,
        *,
        region_identity_changed: bool,
        default_realm_changed: bool,
    ) -> bool:
        return region_identity_changed or (
            default_realm_changed and not applicant_has_explicit_realm(name)
        )

    def _refresh_preserved_identity_rows(
        self,
        *,
        applicants: bool,
        roster: bool,
        region_identity_changed: bool,
        default_realm_changed: bool,
    ) -> None:
        if not region_identity_changed and not default_realm_changed:
            return
        if applicants:
            for applicant in list(self._state.applicants.values()):
                if not self._identity_context_changed(
                    applicant.name,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                ):
                    continue
                applicant.clear_wcl_data()
                self._apply_current_local_rio_context(
                    applicant, preserve_on_failure=False
                )
                self.applicantUpdated.emit(applicant)
        if roster:
            roster_changed = False
            for member in list(self._state.party_members.values()):
                if not self._identity_context_changed(
                    member.name,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                ):
                    continue
                member.clear_wcl_data()
                self._apply_current_local_rio_context(member, preserve_on_failure=False)
                roster_changed = True
            if roster_changed:
                self.rosterChanged.emit()

    def _roster_member_from_decoded(
        self,
        decoded: DecodedRosterMember,
        *,
        rio_summary_target_key: int = 0,
        rio_summary_context: RioSummaryContext | None = None,
        rio_profile=None,
    ) -> RosterMember:
        cls_name = CLASS_ID_TO_NAME.get(decoded.class_id, "?")
        role_name = ROLE_BYTE_TO_NAME.get(decoded.role, "DAMAGER")
        previous_score, previous_season = self._rio_previous_from_profile(rio_profile)
        main_previous_score, main_previous_season = self._rio_previous_from_profile(
            rio_profile, source="main"
        )
        warband_previous_score, warband_previous_season = self._rio_previous_from_profile(
            rio_profile, source="warband"
        )
        member = RosterMember(
            applicant_id=self._roster_key(decoded.name),
            name=decoded.name,
            cls=cls_name,
            spec_id=decoded.spec_id,
            ilvl=decoded.ilvl,
            score=self._rio_score_from_profile(rio_profile, decoded.score),
            role=role_name,
            main_score=decoded.main_score,
            rio_previous_score=previous_score,
            rio_previous_season=previous_season,
            rio_main_previous_score=main_previous_score,
            rio_main_previous_season=main_previous_season,
            rio_warband_previous_score=warband_previous_score,
            rio_warband_previous_season=warband_previous_season,
            rio_profile=self._rio_profile_flag_from_profile(
                rio_profile, decoded.rio_profile
            ),
            rio_best_key=decoded.rio_best_key,
            rio_best_dungeon_key=decoded.rio_best_dungeon_key,
            rio_timed_at_or_above=decoded.rio_timed_at_or_above,
            rio_timed_at_or_above_minus1=decoded.rio_timed_at_or_above_minus1,
            rio_timed_at_or_above_minus2=decoded.rio_timed_at_or_above_minus2,
            rio_completed_at_or_above_minus1=decoded.rio_completed_at_or_above_minus1,
            rio_dungeon_count=decoded.rio_dungeon_count,
            rio_summary_target_key=(
                rio_summary_context.key_level if rio_summary_context is not None
                else rio_summary_target_key
            ),
            rio_summary_activity_id=(
                rio_summary_context.activity_id if rio_summary_context is not None else 0
            ),
            rio_summary_dungeon_name=(
                rio_summary_context.dungeon_name if rio_summary_context is not None else ""
            ),
            rio_dungeons=self._rio_dungeon_rows_from_profile(
                rio_profile, decoded.rio_dungeons
            ),
            rio_raid_progress=self._rio_raid_progress_from_profile(rio_profile),
            unit_index=decoded.unit_index,
            subgroup=decoded.subgroup,
            is_self=decoded.is_self,
            is_raid_member=decoded.is_raid_member,
            raid_difficulty_id=decoded.raid_difficulty_id,
        )
        self._record_rio_transport_fields(
            member,
            score=decoded.score,
            rio_profile=decoded.rio_profile,
            rio_dungeons=decoded.rio_dungeons,
        )
        return member

    def _diff_roster(
        self,
        roster: list[DecodedRosterMember],
    ) -> RosterDiff:
        """Pure diff of decoded roster rows vs current party members (no mutation)."""
        new_by_id = {
            self._roster_key(decoded.name): decoded
            for decoded in roster
            if decoded.name.strip()
        }
        old_ids = frozenset(self._state.party_members)
        new_ids = frozenset(new_by_id)
        return RosterDiff(
            new_by_id=new_by_id,
            old_ids=old_ids,
            new_ids=new_ids,
            removed_ids=old_ids - new_ids,
            added_ids=new_ids - old_ids,
            structurally_changed=bool(old_ids ^ new_ids),
        )

    def _apply_roster_snapshot(
        self,
        roster: list[DecodedRosterMember],
        *,
        region_identity_changed: bool = False,
        default_realm_changed: bool = False,
        rio_summary_target_key: int = 0,
        rio_summary_context: RioSummaryContext | None = None,
        emit_signal: bool = True,
    ) -> bool:
        diff = self._diff_roster(roster)
        new_by_id = diff.new_by_id
        old_ids = set(diff.old_ids)
        new_ids = set(diff.new_ids)
        changed = diff.structurally_changed

        for member_id in old_ids - new_ids:
            self._state.remove_party_member(member_id)

        for member_id, decoded in new_by_id.items():
            existing = self._state.party_members.get(member_id)
            rio_profile = self._rio_profile_for(decoded.name)
            member = self._roster_member_from_decoded(
                decoded,
                rio_summary_target_key=rio_summary_target_key,
                rio_summary_context=rio_summary_context,
                rio_profile=rio_profile,
            )
            if existing is not None:
                previous_local_rio = self._capture_local_rio_fields(existing)
                local_rio_identity_stable = self._local_rio_identity_stable(
                    existing.name,
                    member.name,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                )
                if local_rio_identity_stable:
                    self._preserve_known_transport_fields(existing, member)
                needs_refetch = (
                    existing.spec_id != member.spec_id
                    or self._transport_class_changed(existing, member.cls)
                    or existing.name != member.name
                    or wcl_metric_role(existing.role) != wcl_metric_role(member.role)
                    or self._identity_context_changed(
                        member.name,
                        region_identity_changed=region_identity_changed,
                        default_realm_changed=default_realm_changed,
                    )
                )
                if not needs_refetch:
                    self._copy_wcl_data(existing, member)
                if rio_profile is _RIO_LOOKUP_FAILED and local_rio_identity_stable:
                    self._preserve_local_rio_fields(previous_local_rio, member)
                changed = changed or member != existing
            else:
                changed = True
            self._state.add_or_update_party_member(member)

        if changed and emit_signal:
            self.rosterChanged.emit()
        return changed

    def expire_restored_snapshot_surfaces(
        self,
        *,
        applicants: bool,
        roster: bool,
        listing: bool | None = None,
    ) -> None:
        """Discard restored domains that never received fresh transport proof."""
        if listing is None:
            listing = applicants
        if listing:
            applicants = True
        if applicants or listing:
            old_listing = self._state.listing
            old_leader_key = self._state.leader_key
            had_applicants = bool(self._state.applicants)
            if listing:
                self._state.listing = None
                self._state.leader_key = None
            self._state.clear_all()
            if listing and (old_listing is not None or old_leader_key is not None):
                self.listingChanged.emit()
            if (listing and old_listing is not None) or had_applicants:
                self.cleared.emit()

        if roster and self._apply_roster_snapshot([], emit_signal=False):
            self.rosterChanged.emit()

    def retire_screenshot_source(self) -> None:
        """Retire every transport-derived domain before a new source is live."""
        old_listing = self._state.listing
        old_leader_key = self._state.leader_key
        had_applicants = bool(self._state.applicants)
        self._state.listing = None
        self._state.leader_key = None
        self._state.player = WoWPlayer()
        self._producer_player_name = ""
        self._producer_player_realm = ""
        self._producer_region = None
        self._state.clear_all()
        roster_changed = self._apply_roster_snapshot([], emit_signal=False)
        if old_listing is not None or old_leader_key is not None:
            self.listingChanged.emit()
        if old_listing is not None or had_applicants:
            self.cleared.emit()
        if roster_changed:
            self.rosterChanged.emit()

    def recover_snapshot_apply_failure(self) -> None:
        """Fail closed after an unknown exception may have partially mutated state."""
        self._state.listing = None
        self._state.leader_key = None
        self._state.player = WoWPlayer()
        self._producer_player_name = ""
        self._producer_player_realm = ""
        self._producer_region = None
        self._state.clear_all()
        self._state.party_members.clear()
        # Emit all transport-domain resets unconditionally: the failed apply
        # may already have changed the model without reaching its normal signal.
        self.listingChanged.emit()
        self.cleared.emit()
        self.rosterChanged.emit()

    def _resolve_snapshot_identity(
        self, snap: Snapshot
    ) -> tuple[WoWPlayer | None, IdentityDelta]:
        if snap.version is None:
            return None, self._compute_identity_delta(None)
        player = self._state.player
        # Producer barriers retire old rows, but omitted region/realm fields
        # still resolve in chronological order without applying old row data.
        prior_identity_changed = False
        for version in snap.producer_version_history:
            player = resolve_transport_player(player, version)
            prior_identity_changed |= self._compute_identity_delta(
                player
            ).player_identity_changed
        player = resolve_transport_player(player, snap.version)
        identity = self._compute_identity_delta(player)
        # A terminal clear may fold a switch away from the current character
        # and back to its bare name. The intervening switch retires its realm.
        if prior_identity_changed:
            identity = replace(identity, player_identity_changed=True)
        return player, identity

    def _compute_identity_delta(
        self, resolved_player: WoWPlayer | None
    ) -> IdentityDelta:
        """Pure identity comparison: incoming producer vs tracked producer."""
        incoming_player_identity = (
            resolved_player.full_name.strip().casefold()
            if resolved_player is not None
            else ""
        )
        incoming_player_name, _, incoming_player_realm = (
            incoming_player_identity.partition("-")
        )
        current_player_name = self._producer_player_name
        current_player_realm = self._producer_player_realm
        incoming_region = (
            REGION_ID_TO_WCL.get(resolved_player.region_id)
            if resolved_player is not None
            else None
        )
        current_region = self._producer_region
        player_identity_changed = bool(
            incoming_player_name
            and current_player_name
            and (
                incoming_player_name != current_player_name
                or (
                    incoming_player_realm
                    and current_player_realm
                    and incoming_player_realm != current_player_realm
                )
                or (incoming_region is not None and incoming_region != current_region)
            )
        )
        return IdentityDelta(
            incoming_player_name=incoming_player_name,
            incoming_player_realm=incoming_player_realm,
            incoming_region=incoming_region,
            player_identity_changed=player_identity_changed,
        )

    def _apply_player_identity(
        self, new_player: WoWPlayer, identity: IdentityDelta
    ) -> None:
        """Retire stale transport domains + track the authoritative producer."""
        if identity.player_identity_changed:
            # A shared WoW Screenshots folder can outlive an account or
            # character switch. Retire stale transport domains after the
            # region consumer moves, then restore the authoritative player.
            self.retire_screenshot_source()
            self._state.player = new_player
        incoming_player_name = identity.incoming_player_name
        incoming_player_realm = identity.incoming_player_realm
        incoming_region = identity.incoming_region
        current_player_name = self._producer_player_name
        if incoming_player_name:
            if (
                identity.player_identity_changed
                or incoming_player_name != current_player_name
            ):
                self._producer_player_name = incoming_player_name
                self._producer_player_realm = incoming_player_realm
                self._producer_region = incoming_region
            else:
                self._producer_player_name = incoming_player_name
                if incoming_player_realm:
                    self._producer_player_realm = incoming_player_realm
                if incoming_region is not None:
                    self._producer_region = incoming_region

    def _apply_version_block(
        self,
        snap: Snapshot,
        resolved_player: WoWPlayer | None,
        identity: IdentityDelta,
    ) -> VersionDelta:
        """Apply the VERSION block: player, region signals, preload, logging."""
        if snap.version is None or resolved_player is None:
            return VersionDelta()
        old_player = self._state.player
        new_player = resolved_player
        old_region_token = REGION_ID_TO_WCL.get(old_player.region_id)
        new_region_token = REGION_ID_TO_WCL.get(new_player.region_id)
        region_identity_changed = (
            new_region_token is not None and new_region_token != old_region_token
        )
        old_realm_slug = derive_server_slug(
            default_realm_from_player(old_player.full_name)
        )
        new_realm_slug = derive_server_slug(
            default_realm_from_player(new_player.full_name)
        )
        default_realm_changed = bool(new_realm_slug) and (
            new_realm_slug != old_realm_slug
        )
        self._state.player = new_player
        version_signal_region_id: int | None = None
        if new_player.region_id != old_player.region_id:
            # Direct Qt slots update the WCL client synchronously. Do this
            # before local-RIO preload because supported readers may invoke
            # their completion callback before preload_region_async returns.
            version_signal_region_id = new_player.region_id
            self.versionUpdated.emit(new_player.region_id)
        self._apply_player_identity(new_player, identity)
        try:
            self._preload_local_rio_region(new_region_token)
        except Exception as exc:  # noqa: BLE001 - snapshot remains authoritative
            log.warning(
                "Could not preload local RaiderIO data for snapshot region %s: %s",
                new_region_token,
                exc,
            )
        log.info(
            "Player: %s (region=%d)",
            new_player.full_name,
            new_player.region_id,
        )
        return VersionDelta(
            region_identity_changed=region_identity_changed,
            default_realm_changed=default_realm_changed,
            version_applied=True,
            version_signal_region_id=version_signal_region_id,
        )

    def _apply_listing_block(
        self,
        snap: Snapshot,
        *,
        region_identity_changed: bool,
        default_realm_changed: bool,
    ) -> ListingOutcome:
        """Apply leader-key + listing branches; consumed=True ends the snapshot."""
        roster_rio_context = snapshot_rio_context(snap, roster=True)
        # ─── Leader keystone ───
        old_leader_key = self._state.leader_key
        new_leader_key: LeaderKey | None = None
        if snap.terminal_clear:
            new_leader_key = None
        elif snap.leader_key is not None and snap.leader_key.key_level > 0:
            new_leader_key = LeaderKey(
                key_level=snap.leader_key.key_level,
                challenge_map_id=snap.leader_key.challenge_map_id,
                player_name=snap.leader_key.player_name,
            )
        elif snap.lfg_unavailable and not snap.terminal_clear:
            new_leader_key = old_leader_key
        leader_key_changed = new_leader_key != old_leader_key
        self._state.leader_key = new_leader_key

        # ─── Listing ───
        new_listing: Listing | None = None
        if snap.listing is not None:
            new_listing = Listing(
                activity_id=snap.listing.activity_id,
                dungeon_name=snap.listing.dungeon_name or "?",
                listing_name=snap.listing.listing_name,
                comment=snap.listing.comment,
                key_level=snap.listing.key_level,
                category_id=snap.listing.category_id,
                difficulty_id=snap.listing.difficulty_id,
            )

        old_listing = self._state.listing
        had_applicants = bool(self._state.applicants)

        # Explicit terminal clear is authoritative even if a malformed or
        # future producer accidentally includes listing/applicant/roster blocks.
        if snap.terminal_clear:
            self._state.listing = None
            self._state.clear_all()
            roster_changed = self._apply_roster_snapshot(
                [],
                region_identity_changed=region_identity_changed,
                default_realm_changed=default_realm_changed,
                rio_summary_target_key=0,
                emit_signal=False,
            )
            if old_listing is not None or leader_key_changed:
                self.listingChanged.emit()
            if old_listing is not None or had_applicants:
                self.cleared.emit()
            if roster_changed:
                self.rosterChanged.emit()
            return ListingOutcome(
                consumed=True,
                new_listing=None,
                old_listing=old_listing,
                new_leader_key=new_leader_key,
                leader_key_changed=leader_key_changed,
            )

        # Partial LFG snapshot: chat/LFG lockdown kept roster transport alive, but
        # listing and applicant reads were not authoritative. Preserve LFG state
        # and apply only version/leader/roster data from this snapshot.
        if snap.lfg_unavailable and not snap.terminal_clear:
            listing_changed = False
            effective_listing = old_listing
            if effective_listing is None and new_listing is not None:
                self._state.listing = new_listing
                effective_listing = new_listing
                listing_changed = True

            rio_summary_target_key = snapshot_rio_context(snap).key_level

            if not snap.roster_unavailable:
                self._apply_roster_snapshot(
                    snap.roster,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                    rio_summary_target_key=rio_summary_target_key,
                    rio_summary_context=roster_rio_context,
                )
            self._refresh_preserved_identity_rows(
                applicants=True,
                roster=snap.roster_unavailable,
                region_identity_changed=region_identity_changed,
                default_realm_changed=default_realm_changed,
            )
            if listing_changed or leader_key_changed:
                self.listingChanged.emit()
            return ListingOutcome(
                consumed=True,
                new_listing=new_listing,
                old_listing=old_listing,
                new_leader_key=new_leader_key,
                leader_key_changed=leader_key_changed,
                rio_summary_target_key=rio_summary_target_key,
            )

        # NOLISTING-equivalent: snap arrived with has_listing=0 AND we had one.
        # Clear all applicants + emit cleared signal so overlay hides.
        if new_listing is None and old_listing is not None:
            self._state.listing = None
            self._state.clear_all()
            roster_changed = False
            if not snap.roster_unavailable:
                roster_changed = self._apply_roster_snapshot(
                    snap.roster,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                    rio_summary_target_key=(
                        new_leader_key.key_level if new_leader_key is not None else 0
                    ),
                    rio_summary_context=roster_rio_context,
                    emit_signal=False,
                )
            self.listingChanged.emit()
            self.cleared.emit()
            if roster_changed:
                self.rosterChanged.emit()
            return ListingOutcome(
                consumed=True,
                new_listing=new_listing,
                old_listing=old_listing,
                new_leader_key=new_leader_key,
                leader_key_changed=leader_key_changed,
            )

        # No listing in snap AND no prior listing → roster/version can still update.
        if new_listing is None:
            if not snap.roster_unavailable:
                self._apply_roster_snapshot(
                    snap.roster,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                    rio_summary_target_key=(
                        new_leader_key.key_level if new_leader_key is not None else 0
                    ),
                    rio_summary_context=roster_rio_context,
                )
            if leader_key_changed:
                self.listingChanged.emit()
            return ListingOutcome(
                consumed=True,
                new_listing=new_listing,
                old_listing=old_listing,
                new_leader_key=new_leader_key,
                leader_key_changed=leader_key_changed,
            )

        rio_summary_target_key = snapshot_rio_context(snap).key_level

        # The producer discards the entire applicant block when any declared
        # member is missing. Preserve prior rows only for the exact same listing;
        # a changed listing must not inherit applicants from another context.
        if snap.applicants_unavailable and new_listing == old_listing:
            if not snap.roster_unavailable:
                self._apply_roster_snapshot(
                    snap.roster,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                    rio_summary_target_key=rio_summary_target_key,
                    rio_summary_context=roster_rio_context,
                )
            self._refresh_preserved_identity_rows(
                applicants=True,
                roster=snap.roster_unavailable,
                region_identity_changed=region_identity_changed,
                default_realm_changed=default_realm_changed,
            )
            if leader_key_changed:
                self.listingChanged.emit()
            return ListingOutcome(
                consumed=True,
                new_listing=new_listing,
                old_listing=old_listing,
                new_leader_key=new_leader_key,
                leader_key_changed=leader_key_changed,
                rio_summary_target_key=rio_summary_target_key,
            )

        # Listing changed (dungeon/key/comment) — fire signal so overlay re-titles
        if new_listing != old_listing:
            self._state.listing = new_listing
            log.info(
                "Listing: %s +%d cat=%d diff=%d (%d applicant rows in snapshot)",
                new_listing.dungeon_name,
                new_listing.key_level,
                new_listing.category_id,
                new_listing.difficulty_id,
                len(snap.applicants),
            )
            self.listingChanged.emit()
        elif leader_key_changed:
            self.listingChanged.emit()
        return ListingOutcome(
            consumed=False,
            new_listing=new_listing,
            old_listing=old_listing,
            new_leader_key=new_leader_key,
            leader_key_changed=leader_key_changed,
            rio_summary_target_key=rio_summary_target_key,
        )

    def apply_snapshot(self, snap: Snapshot) -> None:
        if snap.reset_producer_identity:
            # Retain the player as the history's fallback seed, but prevent a
            # returning bare name from inheriting the retired tracker's realm.
            self._producer_player_name = ""
            self._producer_player_realm = ""
            self._producer_region = None
        resolved_player, identity = self._resolve_snapshot_identity(snap)
        version = self._apply_version_block(snap, resolved_player, identity)
        region_identity_changed = version.region_identity_changed
        default_realm_changed = version.default_realm_changed

        if not snap.terminal_clear and not snap.lfg_unavailable:
            self._refresh_preserved_identity_rows(
                applicants=False,
                roster=snap.roster_unavailable,
                region_identity_changed=region_identity_changed,
                default_realm_changed=default_realm_changed,
            )

        outcome = self._apply_listing_block(
            snap,
            region_identity_changed=region_identity_changed,
            default_realm_changed=default_realm_changed,
        )
        if outcome.consumed:
            return
        rio_summary_target_key = outcome.rio_summary_target_key
        rio_context = snapshot_rio_context(snap)

        # ─── Applicants diff ───
        # Composite key f"{applicant_id}:{member_idx}" — required for multi-
        # member group apps (one LFG application can have up to 5 members,
        # all sharing applicant_id but with distinct member_idx 1..N). Solo
        # apps + legacy v0x01 payloads decode with member_idx=1, producing
        # keys like "42:1" — same shape, no special-casing needed.
        applicant_rows = [] if snap.applicants_unavailable else snap.applicants
        valid_applicants = [
            a
            for a in applicant_rows
            if (name := a.name.strip()) and not is_placeholder_transport_identity(name)
        ]
        new_by_id = {f"{a.applicant_id}:{a.member_idx}": a for a in valid_applicants}
        # Diagnostic: per-applicant_id member-count distribution. Helps verify
        # multi-member group emit is reaching the companion (expect aid_groups
        # like {42: 2, 99: 1} when a 2-person group + a solo apply together).
        if valid_applicants:
            aid_groups: dict[int, int] = {}
            for a in valid_applicants:
                aid_groups[a.applicant_id] = aid_groups.get(a.applicant_id, 0) + 1
            multi_member = {aid: c for aid, c in aid_groups.items() if c > 1}
            if multi_member:
                log.info(
                    "Snapshot: %d applicant rows across %d apps; multi-member groups: %s",
                    len(snap.applicants),
                    len(aid_groups),
                    multi_member,
                )
        old_ids = set(self._state.applicants.keys())
        new_ids = set(new_by_id.keys())
        replaced_ids = {
            aid
            for aid in old_ids & new_ids
            if self._applicant_character_identity(self._state.applicants[aid].name)
            != self._applicant_character_identity(new_by_id[aid].name)
        }

        # A group-compaction slot can keep the same composite transport key while
        # changing character. Treat that as a remove/add lifecycle so every
        # consumer can retire interaction state and in-flight enrichment owned by
        # the previous person instead of silently transferring it to the new row.
        for aid in (old_ids - new_ids) | replaced_ids:
            self._state.remove(aid)
            self.applicantRemoved.emit(aid)

        # Added or updated
        for aid, da in new_by_id.items():
            cls_name = CLASS_ID_TO_NAME.get(da.class_id, "?")
            role_name = ROLE_BYTE_TO_NAME.get(da.role, "DAMAGER")
            existing = self._state.applicants.get(aid)
            rio_profile = self._rio_profile_for(da.name)
            if existing is None:
                previous_score, previous_season = self._rio_previous_from_profile(
                    rio_profile
                )
                main_previous_score, main_previous_season = self._rio_previous_from_profile(
                    rio_profile, source="main"
                )
                warband_previous_score, warband_previous_season = self._rio_previous_from_profile(
                    rio_profile, source="warband"
                )
                applicant = Applicant(
                    applicant_id=aid,
                    name=da.name,
                    cls=cls_name,
                    spec_id=da.spec_id,
                    ilvl=da.ilvl,
                    score=self._rio_score_from_profile(rio_profile, da.score),
                    role=role_name,
                    main_score=da.main_score,
                    rio_previous_score=previous_score,
                    rio_previous_season=previous_season,
                    rio_main_previous_score=main_previous_score,
                    rio_main_previous_season=main_previous_season,
                    rio_warband_previous_score=warband_previous_score,
                    rio_warband_previous_season=warband_previous_season,
                    rio_profile=self._rio_profile_flag_from_profile(
                        rio_profile, da.rio_profile
                    ),
                    rio_best_key=da.rio_best_key,
                    rio_best_dungeon_key=da.rio_best_dungeon_key,
                    rio_timed_at_or_above=da.rio_timed_at_or_above,
                    rio_timed_at_or_above_minus1=da.rio_timed_at_or_above_minus1,
                    rio_timed_at_or_above_minus2=da.rio_timed_at_or_above_minus2,
                    rio_completed_at_or_above_minus1=(
                        da.rio_completed_at_or_above_minus1
                    ),
                    rio_dungeon_count=da.rio_dungeon_count,
                    rio_summary_target_key=rio_summary_target_key,
                    rio_summary_activity_id=rio_context.activity_id,
                    rio_summary_dungeon_name=rio_context.dungeon_name,
                    rio_dungeons=self._rio_dungeon_rows_from_profile(
                        rio_profile, da.rio_dungeons
                    ),
                    rio_raid_progress=self._rio_raid_progress_from_profile(rio_profile),
                )
                self._record_rio_transport_fields(
                    applicant,
                    score=da.score,
                    rio_profile=da.rio_profile,
                    rio_dungeons=da.rio_dungeons,
                )
                self._state.add_or_update(applicant)
                log.info(
                    "Applicant added: %s (%s, ilvl %d, score %d, main %d) "
                    "[key=%s aid=%d m=%d]",
                    da.name,
                    cls_name,
                    da.ilvl,
                    da.score,
                    da.main_score,
                    aid,
                    da.applicant_id,
                    da.member_idx,
                )
                self.applicantAdded.emit(applicant)
            else:
                previous_state = replace(existing)
                previous_local_rio = self._capture_local_rio_fields(existing)
                local_rio_identity_stable = self._local_rio_identity_stable(
                    existing.name,
                    da.name,
                    region_identity_changed=region_identity_changed,
                    default_realm_changed=default_realm_changed,
                )
                # Preserve WCL percentiles only while the WCL result shape stays
                # valid for this row. Gear/score changes are safe; character,
                # spec, and DPS-vs-HEALER metric-role changes are not.
                if (local_rio_identity_stable and not self._transport_class_known(cls_name)
                        and self._transport_class_known(existing.cls)):
                    cls_name = existing.cls
                class_changed = self._transport_class_changed(existing, cls_name)
                incoming_spec_id = (da.spec_id if da.spec_id > 0 or class_changed or not local_rio_identity_stable
                                    else existing.spec_id)
                incoming_ilvl = (da.ilvl if da.ilvl > 0 or class_changed or not local_rio_identity_stable
                                 else existing.ilvl)
                needs_refetch = (
                    existing.spec_id != incoming_spec_id
                    or class_changed
                    or not local_rio_identity_stable
                    or wcl_metric_role(existing.role) != wcl_metric_role(role_name)
                )
                existing.name = da.name
                existing.cls = cls_name
                existing.spec_id = incoming_spec_id
                existing.ilvl = incoming_ilvl
                existing.score = self._rio_score_from_profile(rio_profile, da.score)
                existing.role = role_name
                existing.main_score = da.main_score
                (
                    existing.rio_previous_score,
                    existing.rio_previous_season,
                ) = self._rio_previous_from_profile(rio_profile)
                (
                    existing.rio_main_previous_score,
                    existing.rio_main_previous_season,
                ) = self._rio_previous_from_profile(rio_profile, source="main")
                (
                    existing.rio_warband_previous_score,
                    existing.rio_warband_previous_season,
                ) = self._rio_previous_from_profile(rio_profile, source="warband")
                existing.rio_profile = self._rio_profile_flag_from_profile(
                    rio_profile, da.rio_profile
                )
                existing.rio_best_key = da.rio_best_key
                existing.rio_best_dungeon_key = da.rio_best_dungeon_key
                existing.rio_timed_at_or_above = da.rio_timed_at_or_above
                existing.rio_timed_at_or_above_minus1 = da.rio_timed_at_or_above_minus1
                existing.rio_timed_at_or_above_minus2 = da.rio_timed_at_or_above_minus2
                existing.rio_completed_at_or_above_minus1 = (
                    da.rio_completed_at_or_above_minus1
                )
                existing.rio_dungeon_count = da.rio_dungeon_count
                existing.rio_summary_target_key = rio_summary_target_key
                existing.rio_summary_activity_id = rio_context.activity_id
                existing.rio_summary_dungeon_name = rio_context.dungeon_name
                existing.rio_dungeons = self._rio_dungeon_rows_from_profile(
                    rio_profile, da.rio_dungeons
                )
                existing.rio_raid_progress = self._rio_raid_progress_from_profile(
                    rio_profile
                )
                self._record_rio_transport_fields(
                    existing,
                    score=da.score,
                    rio_profile=da.rio_profile,
                    rio_dungeons=da.rio_dungeons,
                )
                if rio_profile is _RIO_LOOKUP_FAILED and local_rio_identity_stable:
                    self._preserve_local_rio_fields(previous_local_rio, existing)
                if needs_refetch:
                    existing.clear_wcl_data()
                # The transport intentionally sends one redundant settled
                # snapshot instead of an ACK. Keep that resend idempotent so it
                # does not enqueue a duplicate overlay refresh for every row.
                # Identity changes still need a signal even when the row was
                # already pending: the overlay owns starting the replacement
                # WCL request against the new region/spec/metric-role context.
                if existing != previous_state or needs_refetch:
                    self.applicantUpdated.emit(existing)

        if not snap.roster_unavailable:
            self._apply_roster_snapshot(
                snap.roster,
                region_identity_changed=region_identity_changed,
                default_realm_changed=default_realm_changed,
                rio_summary_target_key=rio_summary_target_key,
                rio_summary_context=snapshot_rio_context(snap, roster=True),
            )


class UpdateSignals(QObject):
    checked = Signal(int, object)
    completed = Signal(object)
    progressed = Signal(object, object)


@dataclass(frozen=True)
class _UpdateCompletion:
    message: str
    error: bool = False
    installer_handoff: bool = False
    installer_launch: object | None = None
    cancelled: bool = False
    # Attempt generation of the starter that produced this completion
    # (fix 6). 0 = unknown/legacy source: clears unconditionally.
    generation: int = 0


def _update_completion_from_result(
    result: SettingsUpdateResult | str,
) -> _UpdateCompletion:
    if isinstance(result, SettingsUpdateResult):
        return _UpdateCompletion(
            message=result.message,
            installer_handoff=result.installer_handoff,
            installer_launch=result.installer_launch,
            cancelled=result.cancelled,
        )
    return _UpdateCompletion(message=result)


class _UpdateQuitGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._update_in_progress = False
        self._installer_handoff_started = False
        self._attempt_generation = 0

    @property
    def update_in_progress(self) -> bool:
        with self._lock:
            return self._update_in_progress

    def set_update_in_progress(self, in_progress: bool) -> None:
        with self._lock:
            self._update_in_progress = in_progress
            if not in_progress:
                self._installer_handoff_started = False

    def begin_update_attempt(self) -> int:
        """Starter side of the attempt generation (fix 6): mark busy, get id."""
        with self._lock:
            self._update_in_progress = True
            self._attempt_generation += 1
            return self._attempt_generation

    def finish_update_attempt(self, generation: int) -> bool:
        """Finisher clears only its own attempt; stale ids keep the lock."""
        with self._lock:
            if generation != self._attempt_generation:
                return False
            self._update_in_progress = False
            self._installer_handoff_started = False
            return True

    def mark_installer_handoff_started(self) -> bool:
        with self._lock:
            if not self._update_in_progress:
                return False
            self._installer_handoff_started = True
            return True

    def rollback_installer_handoff(self) -> None:
        with self._lock:
            if self._update_in_progress:
                self._installer_handoff_started = False

    def can_user_quit(self) -> bool:
        with self._lock:
            return not self._update_in_progress

    def can_control_quit(self) -> bool:
        with self._lock:
            return not self._update_in_progress or self._installer_handoff_started

    def prepare_control_quit(self, normal_prepare: Callable[[], bool]) -> bool:
        with self._lock:
            handoff = self._update_in_progress and self._installer_handoff_started
        if handoff:
            # The installer waits for this process to exit before promotion.
            # Acknowledge now; the quit pipeline still flushes owned state.
            # The installer validates the staged payload before promotion.
            return True
        return normal_prepare()


def _should_schedule_prompt_recheck(message: str, retry_available: bool) -> bool:
    """One prompt re-check after retry-available recoveries and mismatches.

    A promotion mismatch clears retry (install-impossible until re-verified)
    but still deserves a single prompt re-check instead of an hourly wait;
    a timeout without retry stays quiet until the next hourly check.
    """
    return bool(retry_available) or message == UPDATE_HANDOFF_PROMOTION_MISMATCH_MESSAGE


class _UpdateHandoffRecoveryController:
    @dataclass
    class _ProgressSample:
        generation: int
        done: threading.Event
        value: int | None = None
        error: Exception | None = None

    def __init__(
        self,
        parent: QObject | None,
        *,
        on_recover: Callable[[str, bool], None],
        timer_factory: Callable[[QObject | None], Any] = QTimer,
        monotonic: Callable[[], float] = time.monotonic,
        timeout_ms: int = UPDATE_HANDOFF_RECOVERY_MS,
        poll_interval_ms: int = UPDATE_HANDOFF_POLL_INTERVAL_MS,
        progress_interval_ms: int = UPDATE_HANDOFF_INSTALL_PROGRESS_MS,
    ) -> None:
        self._parent = parent
        self._on_recover = on_recover
        self._timer_factory = timer_factory
        self._monotonic = monotonic
        self._timeout_s = timeout_ms / 1000
        self._poll_interval_ms = poll_interval_ms
        self._progress_interval_ms = progress_interval_ms
        self._timer: Any | None = None
        self._installer_launch: object | None = None
        self._started_at: float | None = None
        self._progress_timer: Any | None = None
        self._on_install_progress: Callable[[UpdateProgress], None] | None = None
        self._install_estimator: InstallProgressEstimator | None = None
        self._install_staging_dir: Path | None = None
        self._promotion_verifier: Callable[[], bool | None] | None = None
        self._progress_generation = 0
        # Retain ownership until even a retired native traversal finishes.
        self._progress_sample: _UpdateHandoffRecoveryController._ProgressSample | None = None

    def arm(
        self,
        installer_launch: object | None,
        *,
        on_install_progress: Callable[[UpdateProgress], None] | None = None,
        install_estimator: InstallProgressEstimator | None = None,
        install_staging_dir: Path | None = None,
        promotion_verifier: Callable[[], bool | None] | None = None,
    ) -> None:
        self.disarm()
        self._installer_launch = installer_launch
        self._promotion_verifier = promotion_verifier
        self._started_at = self._monotonic()
        timer = self._timer_factory(self._parent)
        timer.setInterval(self._poll_interval_ms)
        timer.timeout.connect(self._tick)
        timer.start()
        self._timer = timer
        if (
            on_install_progress is not None
            and install_estimator is not None
            and install_staging_dir is not None
        ):
            self._on_install_progress = on_install_progress
            self._install_estimator = install_estimator
            self._install_staging_dir = install_staging_dir
            progress_timer = self._timer_factory(self._parent)
            progress_timer.setInterval(self._progress_interval_ms)
            progress_timer.timeout.connect(self._tick_install_progress)
            progress_timer.start()
            self._progress_timer = progress_timer

    def disarm(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._delete_timer(self._timer)
        self._timer = None
        self._installer_launch = None
        self._started_at = None
        self._promotion_verifier = None
        self._stop_install_progress()

    @staticmethod
    def _delete_timer(timer: Any) -> None:
        """Queue Qt deletion after stop (fix 2); test fakes lack deleteLater."""
        delete = getattr(timer, "deleteLater", None)
        if not callable(delete):
            return
        try:
            delete()
        except RuntimeError:
            pass  # Qt wrapper already destroyed.

    def _tick(self) -> None:
        if self._started_at is None:
            return
        poll = getattr(self._installer_launch, "poll", None)
        if callable(poll):
            try:
                exit_code = poll()
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not poll update installer process: %s", exc)
                self._recover(UPDATE_HANDOFF_INSTALLER_EXITED_MESSAGE, True)
                return
            if exit_code is not None:
                if exit_code == 0:
                    if self._promotion_mismatch():
                        self._recover(
                            UPDATE_HANDOFF_PROMOTION_MISMATCH_MESSAGE, False
                        )
                    else:
                        self._recover(UPDATE_HANDOFF_INSTALLER_EXITED_MESSAGE, True)
                else:
                    self._recover(
                        f"Update installer failed (code {exit_code}). "
                        "You can retry the update or quit and install manually.",
                        True,
                    )
                return
        if self._monotonic() - self._started_at >= self._timeout_s:
            self._recover(UPDATE_HANDOFF_TIMEOUT_MESSAGE, False)

    def _promotion_mismatch(self) -> bool:
        """True only when promotion was verifiably not promoted.

        An unverifiable layout (None) keeps the legacy exit-code path so the
        success message stays byte-identical whenever promotion is confirmed
        or cannot be checked; only a proven mismatch becomes an error.
        """
        verifier = self._promotion_verifier
        try:
            verdict = (
                verifier() if verifier is not None
                else verify_launched_install_promotion(self._installer_launch)
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not verify update promotion: %s", exc)
            return False
        return verdict is False

    def _tick_install_progress(self) -> None:
        """Report staging-dir progress; 100% only on clean (code 0) exit."""
        estimator = self._install_estimator
        staging_dir = self._install_staging_dir
        on_progress = self._on_install_progress
        generation = self._progress_generation
        if estimator is None or staging_dir is None or on_progress is None:
            self._stop_install_progress()
            return
        try:
            poll = getattr(self._installer_launch, "poll", None)
            if callable(poll):
                exit_code = poll()
                if generation != self._progress_generation:
                    return
                if exit_code is not None:
                    self._stop_install_progress()
                    if exit_code == 0:
                        on_progress(estimator.complete())
                    # Nonzero/killed: stop silently without 100%; the
                    # recovery tick owns the exit verdict and surfaces it.
                    return
            sample = self._progress_sample
            if sample is not None:
                if not sample.done.is_set():
                    return
                self._progress_sample = None
                if sample.generation == generation:
                    if sample.error is not None:
                        raise sample.error
                    if sample.value is not None:
                        on_progress(estimator.observe(sample.value))
                    return
            sample = self._ProgressSample(generation, threading.Event())
            self._progress_sample = sample

            def _sample_directory() -> None:
                try:
                    sample.value = measure_directory_bytes(staging_dir)
                except Exception as exc:  # noqa: BLE001 - consumed by the GUI timer
                    sample.error = exc
                finally:
                    sample.done.set()

            try:
                worker = threading.Thread(
                    target=_sample_directory, name="ApplicantScoutInstallProgress", daemon=True,
                )
                worker.start()
            except Exception:
                self._progress_sample = None
                raise
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not report update install progress: %s", exc)
            if generation == self._progress_generation:
                self._stop_install_progress()

    def _stop_install_progress(self) -> None:
        self._progress_generation += 1
        if self._progress_timer is not None:
            self._progress_timer.stop()
            self._delete_timer(self._progress_timer)
        self._progress_timer = None
        self._on_install_progress = None
        self._install_estimator = None
        self._install_staging_dir = None

    def wait_for_installer_exit(self, timeout_s: float) -> bool:
        """Block (bounded) until the handoff installer exits; True on exit."""
        poll = getattr(self._installer_launch, "poll", None)
        if not callable(poll):
            return True
        deadline = self._monotonic() + max(0.0, timeout_s)
        while True:
            try:
                if poll() is not None:
                    return True
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not poll update installer process: %s", exc)
                return False
            if self._monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _recover(self, message: str, retry_available: bool) -> None:
        self.disarm()
        self._on_recover(message, retry_available)


class _UpdateCheckCoordinator:
    def __init__(self) -> None:
        self._latest_generation = 0

    def next_generation(self) -> int:
        self._latest_generation += 1
        return self._latest_generation

    def is_current(self, generation: int) -> bool:
        return generation == self._latest_generation


@dataclass(frozen=True)
class _UpdateCheckDecision:
    is_current: bool
    pending_update_version: str | None


_TRANSIENT_UPDATE_UNAVAILABLE_REASONS = frozenset(
    {
        "client_error",
        "http_error",
        "network_error",
        "malformed_json",
        "unexpected_response",
        "unexpected_exception",
    }
)


class _PrivateRotatingFileHandler(RotatingFileHandler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._private_logging_disabled = False
        self._private_logging_failure_reported = False
        super().__init__(*args, **kwargs)
        if not self._apply_private_modes():
            base_path = Path(self.baseFilename)
            self.close()
            raise PermissionError(
                f"Could not secure ApplicantScout log file: {base_path}"
            )

    def _apply_private_modes(self) -> bool:
        secured = True
        base_path = Path(self.baseFilename)
        if base_path.exists():
            secured = bool(apply_private_file_mode(base_path)) and secured
        for index in range(1, self.backupCount + 1):
            backup_path = Path(f"{self.baseFilename}.{index}")
            if backup_path.exists():
                secured = bool(apply_private_file_mode(backup_path)) and secured
        return secured

    def doRollover(self) -> None:  # noqa: N802 - stdlib logging API name.
        try:
            super().doRollover()
        except PermissionError:
            # WHY: Windows can reject rollover when another companion process holds
            # the log or a backup; keep logging without noisy handler tracebacks.
            if self.stream is None and not self.delay:
                self.stream = self._open()
            return
        if not self._apply_private_modes():
            self._private_logging_disabled = True
            self.close()
            raise PermissionError("Could not secure rotated ApplicantScout log files")

    def emit(self, record: logging.LogRecord) -> None:
        if self._private_logging_disabled:
            return
        super().emit(record)

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        if not self._private_logging_disabled:
            super().handleError(record)
            return
        if self._private_logging_failure_reported:
            return
        self._private_logging_failure_reported = True
        try:
            sys.stderr.write(
                "ApplicantScout disabled private file logging because a rotated "
                "log file could not be secured.\n"
            )
        except OSError:
            pass


def _resolve_update_check_result(
    coordinator: _UpdateCheckCoordinator,
    generation: int,
    result: object,
    *,
    previous_pending_update_version: str | None = None,
) -> _UpdateCheckDecision:
    if not coordinator.is_current(generation):
        return _UpdateCheckDecision(
            is_current=False,
            pending_update_version=previous_pending_update_version,
        )

    latest_version = getattr(result, "latest_version", None)
    if getattr(
        result, "status", None
    ) == "available" and update_result_has_installable_asset(result):
        return _UpdateCheckDecision(
            is_current=True,
            pending_update_version=str(latest_version or "available"),
        )
    if (
        getattr(result, "status", None) == "unavailable"
        and getattr(result, "reason", None) in _TRANSIENT_UPDATE_UNAVAILABLE_REASONS
        and previous_pending_update_version is not None
    ):
        return _UpdateCheckDecision(
            is_current=True,
            pending_update_version=previous_pending_update_version,
        )
    return _UpdateCheckDecision(
        is_current=True,
        pending_update_version=None,
    )


def _setup_logging(
    log_dir: Path | None = None, *, verbose: bool = False
) -> str | None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for noisy_name in ("httpx", "httpcore", "watchdog"):
        logging.getLogger(noisy_name).setLevel(
            logging.INFO if verbose else logging.WARNING
        )
    formatter = logging.Formatter(
        "%(asctime)s %(name)s %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)
    target_log_dirs = (log_dir,) if log_dir is not None else user_log_dir_candidates()
    failed_log_dirs: list[Path] = []
    for target_log_dir in target_log_dirs:
        try:
            target_log_dir.mkdir(parents=True, exist_ok=True)
            if not apply_private_directory_mode(target_log_dir):
                raise PermissionError(
                    f"Could not secure ApplicantScout log directory: {target_log_dir}"
                )
            file_handler = _PrivateRotatingFileHandler(
                target_log_dir / "applicant-scout.log",
                maxBytes=1_000_000,
                backupCount=3,
                encoding="utf-8",
            )
        except OSError:
            failed_log_dirs.append(target_log_dir)
            continue
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
        return None
    attempted = ", ".join(str(path) for path in failed_log_dirs)
    if failed_log_dirs:
        root.warning(
            "Could not initialize private file logging in any candidate directory: %s",
            attempted,
        )
        return (
            "ApplicantScout setup could not start its private file log. "
            f"Check access permissions for {attempted}. "
            "Fix folder permissions or choose another log folder in Settings, "
            "then restart. Errors will only be available in the current "
            "console until this is fixed."
        )
    return None


def _show_config_error(message: str) -> None:
    QMessageBox.critical(None, "ApplicantScout setup", message)


# --- Startup error paths region: corrupt config.env recovery. ---
def _quarantine_corrupt_config_file(path: Path) -> Path | None:
    """Rename an unreadable config.env aside, preserving evidence.

    Uses the workspace `*.corrupt-<stamp>-pid<pid>` convention (never deletes
    user data). Returns the backup path, or None when nothing could be moved.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    pid = os.getpid()
    for counter in range(100):
        suffix = f"{stamp}-pid{pid}" if counter == 0 else f"{stamp}-pid{pid}-{counter}"
        backup = path.with_name(f"{path.name}.corrupt-{suffix}")
        if backup.exists():
            continue
        try:
            path.rename(backup)
        except FileExistsError:
            continue
        except OSError as exc:
            log.warning("Could not quarantine corrupt config file %s: %s", path, exc)
            return None
        return backup
    log.warning("Could not quarantine corrupt config file %s: no free backup name", path)
    return None


def _show_corrupt_config_recovery(config_path: Path, detail: str) -> bool:
    """Show a corrupt-config error with the file path and recovery actions.

    Returns True when the broken file was quarantined aside and the caller
    should retry loading (fresh defaults); False to abort startup.
    """
    text = (
        "ApplicantScout could not load its settings file:\n"
        f"{config_path}\n\n"
        f"{detail}\n\n"
        "Open the folder to fix the file by hand, or reset to defaults "
        "(the broken file is kept aside as a backup)."
    )
    choice = QMessageBox.warning(
        None,
        "ApplicantScout setup",
        text,
        QMessageBox.StandardButton.Open
        | QMessageBox.StandardButton.Reset
        | QMessageBox.StandardButton.Close,
        QMessageBox.StandardButton.Close,
    )
    if choice == QMessageBox.StandardButton.Open:
        if not open_folder(config_path.parent):
            _show_config_error(
                f"Could not open the settings folder {config_path.parent}."
            )
        return False
    if choice != QMessageBox.StandardButton.Reset:
        return False
    if _quarantine_corrupt_config_file(config_path) is None:
        _show_config_error(
            f"Could not reset settings: unable to back up {config_path}."
        )
        return False
    return True
# --- End startup error paths region. ---


def _clear_cache_dir(
    cache_dir: Path,
    character_cache: CharacterCache | None = None,
    auth: WCLAuth | None = None,
    *,
    live_snapshot_writer: LiveSnapshotCacheWriter | None = None,
) -> str:
    try:
        if live_snapshot_writer is not None:
            live_snapshot_writer.invalidate()
        if character_cache is not None:
            character_cache.clear()
        cache_dir.mkdir(parents=True, exist_ok=True)
        for child in cache_dir.iterdir():
            if child.name in {
                UPDATE_DOWNLOADS_DIR_NAME,
                LOOKUP_PAYLOAD_CACHE_DIR_NAME,
            }:
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        clear_screenshot_manual_indexes(cache_dir)
        clear_lookup_payload_cache(cache_dir)
    finally:
        if auth is not None:
            auth.invalidate()
    return "Cache cleared."


def _open_log_dir(log_dir: Path) -> str:
    if not open_folder(log_dir):
        raise RuntimeError(
            f"Could not open log folder {log_dir}. "
            f"Open it manually in File Explorer: {log_dir}"
        )
    return f"Opened log folder: {log_dir}"


def _release_notes_candidate_paths() -> tuple[Path, ...]:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        executable = getattr(sys, "executable", "")
        if executable:
            candidates.append(Path(executable).resolve().parent / "RELEASE_NOTES.md")
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root).resolve() / "RELEASE_NOTES.md")
    candidates.append(Path(__file__).resolve().parents[2] / "RELEASE_NOTES.md")

    unique: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path).casefold() if sys.platform == "win32" else str(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return tuple(unique)


def _load_release_notes_text() -> str:
    last_error: OSError | UnicodeError | None = None
    candidates = _release_notes_candidate_paths()
    for path in candidates:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as exc:
            last_error = exc
    searched = ", ".join(str(path) for path in candidates)
    if last_error is not None:
        raise RuntimeError(
            f"Could not read RELEASE_NOTES.md from {searched}: {last_error}"
        ) from last_error
    raise FileNotFoundError(f"Could not find RELEASE_NOTES.md in {searched}")


_RELEASE_NOTES_TEXT_CACHE: str | None = None
_open_release_notes_dialogs: set = set()


def _update_handoff_rollback_message(message: str) -> str:
    """Append the manual rollback path (M4: message text only).

    The updater keeps the newest inactive installer as a rollback candidate
    but nothing references it automatically; tell the user where to roll
    back by hand if the new version does not start.
    """
    rollback_dir = user_cache_dir() / UPDATE_DOWNLOADS_DIR_NAME
    return (
        f"{message} If the new version does not start, reinstall the "
        f"previous version manually from the installer kept in {rollback_dir}."
    )


def _show_release_notes_dialog(parent: Any | None = None) -> None:
    # M2: modeless show() so the overlay stays interactive; the file is small
    # so the read stays synchronous, but the text is cached and markdown
    # rendering is deferred until first paint. Callers always run with a
    # QApplication (changelog actions).
    global _RELEASE_NOTES_TEXT_CACHE
    try:
        if _RELEASE_NOTES_TEXT_CACHE is None:
            _RELEASE_NOTES_TEXT_CACHE = _load_release_notes_text()
        release_notes = _RELEASE_NOTES_TEXT_CACHE
    except (OSError, RuntimeError, UnicodeError) as exc:
        log.warning("Could not open ApplicantScout changelog: %s", exc)
        QMessageBox.warning(
            parent,
            "ApplicantScout changelog",
            f"Could not open changelog: {exc}",
        )
        return
    dialog = ReleaseNotesDialog(release_notes, parent=parent, defer_markdown=True)
    # Parentless dialogs would be garbage-collected right after show().
    _open_release_notes_dialogs.add(dialog)
    try:
        dialog.destroyed.connect(
            lambda *_args, _dialog=dialog: _open_release_notes_dialogs.discard(_dialog)
        )
    except AttributeError:
        pass  # test doubles without Qt signals
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()


def _connect_release_notes_dialog_action(dialog: Any) -> None:
    changelog_requested = getattr(dialog, "changelogRequested", None)
    if changelog_requested is None:
        return
    changelog_requested.connect(lambda: _show_release_notes_dialog(dialog))


def _test_wcl_credentials(
    cache_dir: Path, client_id: str, client_secret: str, _region: str
) -> str:
    with tempfile.TemporaryDirectory(dir=cache_dir.parent) as temp_dir:
        auth = WCLAuth(client_id, client_secret, Path(temp_dir))
        auth.get_token()
    return "WCL credentials are valid."


def _safe_check_for_update(current_version: str) -> UpdateResult:
    try:
        return check_for_update(current_version)
    except Exception as exc:  # noqa: BLE001
        log.warning("GitHub update check failed unexpectedly: %s", exc)
        return UpdateResult(
            status="unavailable",
            message=f"GitHub update check failed: {exc}",
            reason="unexpected_exception",
        )


def _check_updates(
    *, update_quit_gate: _UpdateQuitGate, control: UpdateDownloadControl | None = None,
) -> SettingsUpdateResult | str:
    if not _UPDATE_INSTALL_LOCK.acquire(blocking=False):
        raise RuntimeError("Update is already in progress.")
    try:
        if control is not None:
            control.checkpoint()
            control.report(UpdateProgress("checking"))
        result = _safe_check_for_update(__version__)
        if control is not None:
            control.checkpoint()
        status = getattr(result, "status", None)
        message = getattr(result, "message", "Update check failed.")
        if status == "unavailable" or status == "blocked":
            raise RuntimeError(str(message))
        if status != "available":
            return str(message)
        blocked_layout_reason = in_app_exe_update_blocked_reason()
        if blocked_layout_reason is not None:
            raise RuntimeError(blocked_layout_reason)
        if not update_result_has_installable_asset(result):
            raise RuntimeError(str(message))
        installer = (
            download_update_installer(result, control=control)
            if control is not None else download_update_installer(result)
        )
        if control is not None:
            try:
                installer_size = installer.stat().st_size
            except OSError:
                installer_size = 0
            control.begin_installation(
                total_bytes=expected_install_total_bytes(
                    installer_size_bytes=installer_size
                )
            )
        if not update_quit_gate.mark_installer_handoff_started():
            raise RuntimeError("Update installer handoff is not active.")
        # WHY: current broad releases are unsigned by policy; the installer and
        # matching .sha256 sidecar are the in-app update gate, not publisher ID.
        try:
            installer_launch = launch_update_installer(
                installer,
                require_trusted_signature=False,
            )
        except BaseException:
            update_quit_gate.rollback_installer_handoff()
            raise
        return SettingsUpdateResult(
            message=(
                f"Installing ApplicantScout Companion {getattr(result, 'latest_version', 'update')}. "
                "The companion may close and reopen during the update."
            ),
            installer_handoff=True,
            installer_launch=installer_launch,
        )
    except UpdateCancelled:
        return SettingsUpdateResult("Update cancelled.", cancelled=True)
    finally:
        _UPDATE_INSTALL_LOCK.release()


def _should_show_settings_on_start(
    args: list[str], *, startup_settings_shown: bool, wow_watch_mode: bool
) -> bool:
    if startup_settings_shown:
        return False
    return SHOW_SETTINGS_ARG in args or not wow_watch_mode


def _duplicate_launch_command(
    _args: list[str], *, wow_watch_mode: bool
) -> bytes | None:
    if wow_watch_mode:
        return None
    return CONTROL_SHOW_SETTINGS_COMMAND


def _should_show_wow_start_update_prompt(
    *,
    wow_watch_mode: bool,
    startup_update_prompt_pending: bool,
    pending_update_version: str | None,
) -> bool:
    return bool(
        wow_watch_mode and startup_update_prompt_pending and pending_update_version
    )


def _wow_start_update_prompt_message(latest_version: str) -> str:
    return (
        f"Update {latest_version} is available. Click the blue download icon in the "
        "title bar to install it."
    )


def _notify_background_update_available(
    *,
    tray_controller: object | None,
    settings_dialog: object | None,
    latest_version: str,
) -> None:
    """Surface a background-found update via tray balloon + overlay chip only."""
    message = _wow_start_update_prompt_message(latest_version)
    set_status = getattr(settings_dialog, "set_status", None)
    if callable(set_status):
        set_status(message)
    tray = getattr(tray_controller, "tray", None)
    show_message = getattr(tray, "showMessage", None)
    if callable(show_message):
        show_message(
            "ApplicantScout update",
            message,
            QSystemTrayIcon.MessageIcon.Information,
            7000,
        )


def _notify_update_failure(
    *,
    window: Any,
    tray_controller: object | None,
    settings_dialog: object | None,
    message: str,
) -> None:
    """Surface an update failure without stealing focus."""
    log.warning("ApplicantScout update failed: %s", message)
    set_status = getattr(settings_dialog, "set_status", None)
    if callable(set_status):
        set_status(message, error=True)
    tray = getattr(tray_controller, "tray", None)
    show_message = getattr(tray, "showMessage", None)
    if callable(show_message):
        show_message(
            "ApplicantScout update",
            message,
            QSystemTrayIcon.MessageIcon.Warning,
            7000,
        )
    if settings_dialog is not None:
        QMessageBox.warning(window, "ApplicantScout update", message)


def _flush_settings_before_update(settings_dialog: object | None) -> bool:
    if settings_dialog is None:
        return True
    flush = getattr(settings_dialog, "flush_pending_values", None)
    if not callable(flush):
        return True
    return bool(flush())


def _prepare_settings_before_quit(settings_dialog: object | None) -> bool:
    if settings_dialog is None:
        return True
    prepare = getattr(settings_dialog, "prepare_quit", None)
    if callable(prepare):
        return bool(prepare())
    flush = getattr(settings_dialog, "flush_pending_values", None)
    if not callable(flush):
        return True
    return bool(flush())


def _remove_wow_sync_startup_best_effort() -> None:
    try:
        configure_wow_sync_startup(False)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log.warning("Could not remove stale WoW lifecycle startup shortcut: %s", exc)


def _prepare_wow_watch_mode(args: list[str]) -> tuple[list[str], bool, int | None]:
    if WATCH_WOW_ARG not in args:
        return args, False, None
    clean_args = [arg for arg in args if arg != WATCH_WOW_ARG]
    try:
        cfg = load_config()
    except ConfigError as exc:
        log.error("Could not load config for WoW lifecycle mode: %s", exc)
        return clean_args, False, 1
    if not cfg.sync_with_wow:
        log.info("WoW lifecycle mode is disabled; exiting startup shortcut run.")
        _remove_wow_sync_startup_best_effort()
        return clean_args, False, 0
    log.info("WoW lifecycle mode waiting for WoW to start.")
    while not is_wow_running():
        try:
            cfg = load_config()
        except ConfigError as exc:
            log.error("Could not reload config for WoW lifecycle mode: %s", exc)
            return clean_args, False, 1
        if not cfg.sync_with_wow:
            log.info("WoW lifecycle mode was disabled while waiting; exiting.")
            _remove_wow_sync_startup_best_effort()
            return clean_args, False, 0
        time.sleep(WOW_EXIT_POLL_MS / 1000)
    if _has_running_instance():
        log.info("Companion is already running; exiting WoW lifecycle shortcut run.")
        return clean_args, False, 0
    log.info("WoW detected; starting companion.")
    return clean_args, True, None


def _start_wow_lifecycle_timer(
    app: QApplication,
    *,
    has_seen_wow: bool,
    quit_app: Callable[[], None] | None = None,
    can_quit: Callable[[], bool] | None = None,
    prepare_quit: Callable[[], bool] | None = None,
    running_checker: Callable[[], bool | None] | None = None,
    async_runner: Callable[[Callable[[], None]], None] | None = None,
) -> QTimer:
    timer = QTimer(app)
    timer.setInterval(WOW_EXIT_POLL_MS)
    observed_wow = has_seen_wow
    missing_wow_scans = 0
    quit_callback = quit_app or app.quit
    can_quit_callback = can_quit or (lambda: True)
    prepare_quit_callback = prepare_quit or (lambda: True)

    def _default_wow_running_checker() -> bool | None:
        return is_wow_running(unknown_on_error=True)

    check_wow_running = running_checker or _default_wow_running_checker
    signals = _WowLifecycleSignals()
    state = {"checking": False, "active": True, "rearm_failed": False}
    # M6: one long-lived checker thread (queue-backed) instead of spawning a
    # thread per timer tick. Injected runners (tests) keep working unchanged.
    run_async = async_runner or _run_wow_lifecycle_check

    def _handle_wow_running(running: bool) -> None:
        nonlocal observed_wow, missing_wow_scans
        state["checking"] = False
        if not state["active"]:
            return
        if running:
            observed_wow = True
            missing_wow_scans = 0
            state["rearm_failed"] = False
            return
        if observed_wow:
            missing_wow_scans += 1
            if missing_wow_scans < WOW_EXIT_MISSES_BEFORE_QUIT:
                log.info(
                    "WoW process not visible (%d/%d); waiting before quitting.",
                    missing_wow_scans,
                    WOW_EXIT_MISSES_BEFORE_QUIT,
                )
                return
            if not can_quit_callback():
                return
            if not prepare_quit_callback():
                return
            if not state["active"]:
                return
            try:
                start_wow_sync_watcher(check_existing=True)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                if not state["rearm_failed"]:
                    log.warning("Could not re-arm WoW lifecycle watcher: %s", exc)
                state["rearm_failed"] = True
                return
            state["rearm_failed"] = False
            log.info("WoW is no longer running; quitting companion.")
            quit_callback()

    def _handle_wow_check_failed() -> None:
        nonlocal missing_wow_scans
        state["checking"] = False
        # WHY: an unknown scan breaks the consecutive evidence that WoW exited.
        missing_wow_scans = 0

    signals.checked.connect(_handle_wow_running)
    signals.checkFailed.connect(_handle_wow_check_failed)

    def _quit_after_wow_cycle() -> None:
        if state["checking"]:
            return
        state["checking"] = True

        def _worker() -> None:
            try:
                running = check_wow_running()
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not check WoW lifecycle state: %s", exc)
                signals.checkFailed.emit()
                return
            if running is None:
                signals.checkFailed.emit()
                return
            signals.checked.emit(running)

        try:
            run_async(_worker)
        except Exception as exc:  # noqa: BLE001 - retry on the next timer tick
            state["checking"] = False
            log.warning("Could not start WoW lifecycle check: %s", exc)

    setattr(timer, "_applicant_scout_wow_lifecycle_signals", signals)
    setattr(timer, "_applicant_scout_wow_lifecycle_state", state)
    timer.timeout.connect(_quit_after_wow_cycle)
    timer.start()
    return timer


def _apply_wow_sync_runtime(
    app: QApplication,
    enabled: bool,
    current_timer: QTimer | None,
    *,
    quit_app: Callable[[], None] | None = None,
    can_quit: Callable[[], bool] | None = None,
    prepare_quit: Callable[[], bool] | None = None,
    configure_startup: bool = True,
) -> QTimer | None:
    if configure_startup:
        configure_wow_sync_startup(enabled)
    if enabled:
        try:
            start_wow_sync_watcher(check_existing=False)
            if current_timer is None:
                return _start_wow_lifecycle_timer(
                    app,
                    has_seen_wow=False,
                    quit_app=quit_app,
                    can_quit=can_quit,
                    prepare_quit=prepare_quit,
                )
            return current_timer
        except Exception:
            if configure_startup:
                configure_wow_sync_startup(False)
            raise
    _stop_current_session_watcher_best_effort()
    if current_timer is not None:
        state = getattr(current_timer, "_applicant_scout_wow_lifecycle_state", None)
        if isinstance(state, dict):
            state["active"] = False
        current_timer.stop()
        current_timer.deleteLater()
    return None


def _stop_current_session_watcher_best_effort() -> None:
    try:
        stopped = stop_current_session_watcher()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log.warning("Could not stop current-session WoW lifecycle watcher: %s", exc)
        return
    if not stopped:
        log.warning("Could not stop current-session WoW lifecycle watcher.")


class _WatcherSignalGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._pending_generation: int | None = None
        self._last_issued_generation = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def prepare_next(self) -> int:
        with self._lock:
            # A failed replacement may already have queued GUI work. Restoring
            # the old active generation must never make the failed ID reusable.
            self._last_issued_generation += 1
            self._pending_generation = self._last_issued_generation
            return self._pending_generation

    def _replace_generation(self, generation: int) -> None:
        with self._lock:
            self._generation = generation
            self._pending_generation = None

    def commit(self, generation: int) -> None:
        self._replace_generation(generation)

    def restore(self, generation: int) -> None:
        self._replace_generation(generation)

    def invalidate(self) -> None:
        with self._lock:
            self._last_issued_generation += 1
            self._generation = self._last_issued_generation
            self._pending_generation = None

    def is_current(self, generation: int) -> bool:
        with self._lock:
            return generation == self._generation or generation == self._pending_generation


class _PreparedWatcherSignalScheduler:
    """Buffer a prepared watcher's GUI work until its source commit succeeds."""

    def __init__(
        self,
        scheduler: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        self._scheduler = scheduler or _schedule_snapshot_apply
        self._lock = threading.Lock()
        self._pending: list[Callable[[], None]] = []
        self._state: Literal["prepared", "committed", "cancelled"] = "prepared"

    def _dispatch(self, callback: Callable[[], None]) -> None:
        # Never execute this callback as a fallback here. Watcher signals may
        # arrive on watchdog's worker thread, while the callback mutates Qt and
        # the GUI-owned state machine. A scheduling failure must abort the
        # source transition instead of turning into a cross-thread GUI call.
        self._scheduler(callback)

    def schedule(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if self._state == "cancelled":
                return
            if self._state == "prepared":
                self._pending.append(callback)
                return
        self._dispatch(callback)

    def commit(self) -> None:
        with self._lock:
            if self._state != "prepared":
                return
            self._state = "committed"
            callbacks, self._pending = self._pending, []
        for callback in callbacks:
            self._dispatch(callback)

    def cancel(self) -> None:
        with self._lock:
            self._state = "cancelled"
            self._pending = []


class _SnapshotSourceGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest_source_key: tuple[int, str, int, int] | None = None
        self._latest_source: object | None = None
        self._fragment_order: tuple[int, int, int] | None = None

    def accept(
        self,
        source: object | None,
        *,
        advance: bool = True,
        fragment_order: tuple[int, int, int] | None = None,
    ) -> bool:
        with self._lock:
            return self._accept_locked(source, advance=advance, fragment_order=fragment_order)

    def _accept_locked(
        self,
        source: object | None,
        *,
        advance: bool,
        fragment_order: tuple[int, int, int] | None,
    ) -> bool:
        source_key = snapshot_source_order_key(source)
        if source_key is None:
            if advance:
                self._fragment_order = None
            return True
        newer_file = self._latest_source_key is None or source_key > self._latest_source_key
        same_file = same_snapshot_source_generation(source, self._latest_source)
        if not advance:
            return newer_file and not same_file
        previous = self._fragment_order
        # The assembler verified the generation within this watcher and stream.
        # Keep the physical high-water for whole frames, other streams and errors.
        if previous is not None and fragment_order is not None and fragment_order[:2] == previous[:2]:
            if fragment_order[2] <= previous[2]:
                return False
        elif not newer_file or same_file:
            return False
        self._fragment_order = fragment_order
        if newer_file:
            self._latest_source_key = source_key
            self._latest_source = source
        return True


class _SnapshotApplier(Protocol):
    def apply_snapshot(self, snap: Snapshot) -> None: ...


class _SnapshotApplyDispatcher(QObject):
    _callbackReady = Signal(object)

    def __init__(self, parent: QObject | None) -> None:
        super().__init__(parent)
        # Always queue, including emissions from the GUI thread during watcher
        # commit. This lets the source transition finish before state is applied.
        self._callbackReady.connect(
            self._run,
            Qt.ConnectionType.QueuedConnection,  # pyright: ignore[reportCallIssue]
        )

    @staticmethod
    def _run(callback: object) -> None:
        if callable(callback):
            callback()

    def schedule(self, callback: Callable[[], None]) -> None:
        self._callbackReady.emit(callback)


_snapshot_apply_dispatcher: _SnapshotApplyDispatcher | None = None
_snapshot_apply_dispatcher_lock = threading.Lock()


def _initialize_snapshot_apply_dispatcher(parent: QObject) -> None:
    global _snapshot_apply_dispatcher
    with _snapshot_apply_dispatcher_lock:
        if _snapshot_apply_dispatcher is not None:
            return
        _snapshot_apply_dispatcher = _SnapshotApplyDispatcher(parent)


def _initialize_snapshot_apply_dispatcher_off_thread(
    app: QCoreApplication,
) -> _SnapshotApplyDispatcher | None:
    """Create the dispatcher from a worker thread without breaking affinity.

    The dispatcher must live in the GUI thread (its slots touch Qt), but it
    may be first needed there by a watchdog worker when no GUI-thread flush
    has ever run. Creating it parentless off-thread and moving it over is
    legal Qt; the global + lock make it exactly-once. Returns None only if
    Qt itself refuses (then the caller keeps the old fail-closed raise).
    """
    global _snapshot_apply_dispatcher
    with _snapshot_apply_dispatcher_lock:
        if _snapshot_apply_dispatcher is not None:
            return _snapshot_apply_dispatcher
        try:
            dispatcher = _SnapshotApplyDispatcher(None)
            dispatcher.moveToThread(app.thread())
        except RuntimeError:
            return None
        _snapshot_apply_dispatcher = dispatcher
        return dispatcher


def _schedule_snapshot_apply(callback: Callable[[], None]) -> None:
    app = QApplication.instance()
    if app is None:
        callback()
        return
    dispatcher = _snapshot_apply_dispatcher
    if dispatcher is None:
        if QThread.currentThread() is app.thread():
            _initialize_snapshot_apply_dispatcher(app)
            dispatcher = _snapshot_apply_dispatcher
        else:
            dispatcher = _initialize_snapshot_apply_dispatcher_off_thread(app)
    if dispatcher is None:
        raise RuntimeError(
            "snapshot apply dispatcher is not initialized; take a fresh "
            "screenshot or restart the companion and retry"
        )
    dispatcher.schedule(callback)


class _WowSyncStartupConfigurator(QObject):
    _notificationReady = Signal(object)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        configure: Callable[[bool], object] | None = None,
        enable_approval: Callable[[], None] | None = None,
        runner: Callable[[Callable[[], None]], None] | None = None,
        notify: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._configure = configure or configure_wow_sync_startup
        self._enable_approval = enable_approval or enable_wow_sync_startup_approval
        self._runner = runner
        self._state_lock = threading.Lock()
        self._work_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._shutdown_requested = threading.Event()
        self._generation = 0
        self._desired_enabled: bool | None = None
        self._desired_restore_windows_approval = False
        self._applied_enabled: bool | None = None
        self._closed = False
        self._close_error: Exception | None = None
        self._threads: set[threading.Thread] = set()
        self._notificationReady.connect(self._run_notification)
        self._notify = notify or self._notificationReady.emit

    @staticmethod
    def _run_notification(callback: Callable[[], None]) -> None:
        callback()

    def request(
        self,
        enabled: bool,
        *,
        restore_windows_approval: bool = False,
        on_success: Callable[[], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> int:
        if self._shutdown_requested.is_set():
            raise RuntimeError("WoW startup shortcut configurator is closed")
        with self._close_lock:
            return self._request_locked(
                enabled,
                restore_windows_approval=enabled and restore_windows_approval,
                on_success=on_success,
                on_error=on_error,
            )

    def _request_locked(
        self,
        enabled: bool,
        *,
        restore_windows_approval: bool,
        on_success: Callable[[], None] | None,
        on_error: Callable[[Exception], None] | None,
    ) -> int:
        if self._shutdown_requested.is_set():
            raise RuntimeError("WoW startup shortcut configurator is closed")
        with self._state_lock:
            if self._closed or self._shutdown_requested.is_set():
                raise RuntimeError("WoW startup shortcut configurator is closed")
            self._generation += 1
            generation = self._generation
            self._desired_enabled = enabled
            self._desired_restore_windows_approval = restore_windows_approval

        def _worker() -> None:
            self._apply_generation(
                generation, enabled, restore_windows_approval, on_success, on_error
            )

        if self._runner is not None:
            self._runner(_worker)
            return generation

        def _tracked_worker() -> None:
            try:
                _worker()
            finally:
                with self._state_lock:
                    self._threads.discard(thread)

        thread = threading.Thread(
            target=_tracked_worker,
            name="ApplicantScoutStartupShortcut",
            daemon=True,
        )
        with self._state_lock:
            self._threads.add(thread)
        try:
            thread.start()
        except Exception:
            with self._state_lock:
                self._threads.discard(thread)
            raise
        return generation

    def _is_current(self, generation: int) -> bool:
        if self._shutdown_requested.is_set():
            return False
        with self._state_lock:
            return (
                not self._closed
                and not self._shutdown_requested.is_set()
                and self._generation == generation
            )

    def _apply_generation(
        self,
        generation: int,
        enabled: bool,
        restore_windows_approval: bool,
        on_success: Callable[[], None] | None,
        on_error: Callable[[Exception], None] | None,
    ) -> None:
        with self._work_lock:
            if not self._is_current(generation):
                return
            with self._state_lock:
                needs_configure = (
                    self._applied_enabled != enabled or restore_windows_approval
                )
            try:
                if needs_configure:
                    self._configure(enabled)
                with self._state_lock:
                    self._applied_enabled = enabled
                    if (
                        self._closed
                        or self._shutdown_requested.is_set()
                        or self._generation != generation
                    ):
                        return
                    # A newer disable cannot interleave between this generation
                    # check and the explicit Windows approval change.
                    if restore_windows_approval:
                        self._enable_approval()
                        self._desired_restore_windows_approval = False
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                if not self._is_current(generation):
                    return
                log.warning(
                    "Could not configure WoW lifecycle startup shortcut: %s", exc
                )
                if on_error is not None:
                    callback = on_error
                    error = exc

                    def _deliver_current_error() -> None:
                        if self._is_current(generation):
                            callback(error)

                    self._notify(_deliver_current_error)
                return
            if on_success is not None:
                def _deliver_current_success() -> None:
                    if self._is_current(generation):
                        on_success()

                self._notify(_deliver_current_success)

    def _reconcile_shutdown(self, deadline: float, desired_enabled: bool) -> None:
        if not self._work_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return
        try:
            with self._state_lock:
                applied_enabled = self._applied_enabled
                restore_windows_approval = self._desired_restore_windows_approval
            if applied_enabled == desired_enabled and not restore_windows_approval:
                return
            if time.monotonic() >= deadline:
                return
            try:
                # WHY: OS shortcut calls cannot be cancelled. Run them on a daemon
                # so an in-flight call cannot retain process lifetime after quit.
                self._configure(desired_enabled)
                with self._state_lock:
                    self._applied_enabled = desired_enabled
                if desired_enabled and restore_windows_approval:
                    if time.monotonic() >= deadline:
                        return
                    self._enable_approval()
                with self._state_lock:
                    self._desired_restore_windows_approval = False
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                with self._state_lock:
                    if self._close_error is None:
                        self._close_error = exc
                log.warning(
                    "Could not reconcile WoW lifecycle startup shortcut during shutdown: %s",
                    exc,
                )
        finally:
            self._work_lock.release()

    def close(self) -> Exception | None:
        deadline = time.monotonic() + max(0.0, _WOW_SYNC_CLOSE_JOIN_TIMEOUT_S)
        self._shutdown_requested.set()
        if not self._close_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return TimeoutError("WoW startup configurator shutdown is still in progress")
        try:
            if self._close_error is not None:
                return self._close_error
            if not self._state_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                self._close_error = TimeoutError(
                    "WoW startup configurator state did not settle during shutdown"
                )
                return self._close_error
            try:
                if self._closed:
                    return self._close_error
                self._closed = True
                self._generation += 1
                desired_enabled = self._desired_enabled
                threads = tuple(self._threads)
                needs_reconciliation = desired_enabled is not None and (
                    bool(threads)
                    or self._applied_enabled != desired_enabled
                    or self._desired_restore_windows_approval
                )
            finally:
                self._state_lock.release()

            if needs_reconciliation and desired_enabled is not None:
                reconciliation = threading.Thread(
                    target=lambda: self._reconcile_shutdown(deadline, desired_enabled),
                    name="ApplicantScoutStartupShutdown",
                    daemon=True,
                )
                reconciliation.start()
                reconciliation.join(timeout=max(0.0, deadline - time.monotonic()))
                # A completed helper can also have exhausted the deadline while
                # waiting for work ownership; do not report successful cleanup.
                if not self._state_lock.acquire(
                    timeout=max(0.0, deadline - time.monotonic())
                ):
                    self._close_error = TimeoutError(
                        "WoW startup configurator state did not settle during shutdown"
                    )
                    return self._close_error
                try:
                    if self._close_error is None and (
                        reconciliation.is_alive()
                        or self._applied_enabled != desired_enabled
                        or self._desired_restore_windows_approval
                    ):
                        self._close_error = TimeoutError(
                            "WoW startup shortcut reconciliation exceeded shutdown deadline"
                        )
                        log.warning("%s; continuing quit.", self._close_error)
                finally:
                    self._state_lock.release()

            for thread in threads:
                # WHY: join each retained worker once against the same deadline.
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
                if thread.is_alive():
                    log.warning(
                        "WoW startup configurator thread %s did not finish "
                        "within %.1fs during shutdown; continuing quit.",
                        thread.name,
                        _WOW_SYNC_CLOSE_JOIN_TIMEOUT_S,
                    )
            return self._close_error
        finally:
            self._close_lock.release()


class _RetiredScreenshotWatchers:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._watchers: dict[int, ScreenshotWatcher] = {}
        self._shutdown_lock = threading.Lock()
        self._shutdown_deadline: float | None = None
        self._shutdown_worker: threading.Thread | None = None
        self._shutdown_complete = False

    def _stop_one(
        self,
        identity: int,
        watcher: ScreenshotWatcher,
        *,
        failure_message: str,
    ) -> None:
        # WHY: shutdown can overlap the deferred retirement worker. Watcher.stop()
        # mutates and joins the observer, so calls for retained watchers must not race.
        deadline = self._shutdown_deadline
        if deadline is None:
            self._stop_lock.acquire()
        elif not self._stop_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return
        try:
            with self._lock:
                if self._watchers.get(identity) is not watcher:
                    return
            # A retirement queued before shutdown may have waited behind a
            # blocked stop. It must not start another stop after the budget.
            deadline = self._shutdown_deadline
            if deadline is not None and time.monotonic() >= deadline:
                return
            try:
                watcher.stop()
            except Exception as exc:  # noqa: BLE001 - ownership remains for retry
                log.warning(failure_message, exc)
                return
            with self._lock:
                if self._watchers.get(identity) is watcher:
                    self._watchers.pop(identity, None)
        finally:
            self._stop_lock.release()

    def retire(
        self,
        watcher: ScreenshotWatcher,
        *,
        stop_runner: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        identity = id(watcher)
        with self._lock:
            self._watchers[identity] = watcher
            self._shutdown_complete = False
        request_stop = getattr(watcher, "request_stop", None)
        if callable(request_stop):
            try:
                request_stop()
            except Exception as exc:  # noqa: BLE001 - committed replacement is final
                log.warning(
                    "Could not request previous screenshot watcher stop: %s", exc
                )

        def _worker() -> None:
            self._stop_one(
                identity,
                watcher,
                failure_message="Could not stop previous screenshot watcher: %s",
            )

        try:
            if stop_runner is not None:
                stop_runner(_worker)
                return
            threading.Thread(
                target=_worker,
                name="ApplicantScoutWatcherStop",
                daemon=True,
            ).start()
        except Exception as exc:  # noqa: BLE001 - retained for shutdown retry
            log.warning("Could not schedule previous screenshot watcher stop: %s", exc)

    def stop_all(self) -> None:
        deadline = time.monotonic() + max(0.0, _RETIRED_WATCHERS_STOP_BUDGET_S)
        if not self._shutdown_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            log.warning("Retired screenshot watcher shutdown lock exceeded the shutdown budget")
            return
        try:
            if self._shutdown_deadline is None:
                self._shutdown_deadline = deadline
            deadline = self._shutdown_deadline
            worker = self._shutdown_worker
            retry_available = worker is None or (
                not worker.is_alive() and not self._shutdown_complete
            )
            if retry_available and time.monotonic() < deadline:
                worker = threading.Thread(
                    target=self._stop_all_until,
                    args=(deadline,),
                    name="ApplicantScoutRetiredWatchersShutdown",
                    daemon=True,
                )
                try:
                    worker.start()
                except RuntimeError as exc:
                    log.warning("Could not schedule retired screenshot watcher shutdown: %s", exc)
                    return
                self._shutdown_worker = worker
            worker = self._shutdown_worker
            if worker is not None:
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
            if not self._shutdown_complete:
                log.warning(
                    "Retired screenshot watcher cleanup incomplete within the %.1fs "
                    "shutdown budget; unfinished watchers remain owned; continuing.",
                    _RETIRED_WATCHERS_STOP_BUDGET_S,
                )
        finally:
            self._shutdown_lock.release()

    def _stop_all_until(self, deadline: float) -> None:
        # request_stop(), observer joins and ownership locks can all stall.
        # A single daemon owns this work; the caller waits only its budget.
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return
        try:
            watchers = tuple(self._watchers.items())
        finally:
            self._lock.release()
        # WHY: request_stop() is async — issue it to every watcher first so
        # their observers begin stopping in parallel instead of serializing
        # per-watcher blocking stops (up to ~4s each on Windows paths).
        for _identity, watcher in watchers:
            if time.monotonic() >= deadline:
                return
            request_stop = getattr(watcher, "request_stop", None)
            if callable(request_stop):
                try:
                    request_stop()
                except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
                    log.warning(
                        "Could not request retired screenshot watcher stop during shutdown: %s",
                        exc,
                    )
        for identity, watcher in watchers:
            if time.monotonic() >= deadline:
                return
            self._stop_one(
                identity,
                watcher,
                failure_message=(
                    "Could not stop retired screenshot watcher during shutdown: %s"
                ),
            )
        if self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            try:
                self._shutdown_complete = not self._watchers
            finally:
                self._lock.release()


def _quiesce_screenshot_ingestion(
    watcher: ScreenshotWatcher | None,
    signal_gate: _WatcherSignalGate,
) -> None:
    if watcher is not None:
        request_stop = getattr(watcher, "request_stop", None)
        if callable(request_stop):
            try:
                request_stop()
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not request screenshot watcher stop: %s", exc)
        apply_queue = getattr(watcher, "_applicant_scout_apply_queue", None)
        flush = getattr(apply_queue, "flush", None)
        if callable(flush):
            try:
                flush()
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not flush pending screenshot snapshot: %s", exc)
    signal_gate.invalidate()


def _make_one_shot_callback(action: Callable[[], None]) -> Callable[[], None]:
    lock = threading.Lock()
    started = False

    def run_once() -> None:
        nonlocal started
        with lock:
            if started:
                return
            started = True
        action()

    return run_once


def _drain_snapshot_apply_queue(watcher: ScreenshotWatcher | None) -> None:
    """Synchronously apply any queued snapshot before the writer closes. Never raises."""
    if watcher is None:
        return
    apply_queue = getattr(watcher, "_applicant_scout_apply_queue", None)
    flush = getattr(apply_queue, "flush", None)
    if not callable(flush):
        return
    try:
        flush()
    except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
        log.warning("Could not drain pending snapshot queue during shutdown: %s", exc)


def _shutdown_runtime(
    watcher: ScreenshotWatcher | None,
    window: OverlayWindow,
    cache: CharacterCache,
    live_snapshot_writer: LiveSnapshotCacheWriter | None,
    wcl_client: WCLClient,
) -> None:
    """Stop producers, drain WCL work, persist cache, then close shared clients."""
    if watcher is not None:
        try:
            watcher.stop()
        except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
            log.warning("Could not stop screenshot watcher during shutdown: %s", exc)
        retired_watchers = getattr(watcher, _RETIRED_WATCHER_TRACKER_ATTR, None)
        if isinstance(retired_watchers, _RetiredScreenshotWatchers):
            retired_watchers.stop_all()
    # WHY: the apply queue otherwise holds the last decoded snapshot past
    # writer close — drain it synchronously before persisting below.
    _drain_snapshot_apply_queue(watcher)
    fetches_drained = False
    try:
        fetches_drained = window.shutdown_fetches()
        if not fetches_drained:
            log.warning("WCL fetch pool did not fully drain during shutdown.")
    except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
        log.warning("Could not drain WCL fetch pool during shutdown: %s", exc)
    # WHY: CharacterCache.close is fast (~0.1s) and thread-safe under hammer
    # (put() is guarded by the _closing flag), so persist unconditionally —
    # a stuck fetch pool must not silently drop the whole cache write.
    try:
        if not cache.close():
            log.warning("Could not persist the final WCL character cache snapshot.")
    except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
        log.warning("Could not close WCL character cache: %s", exc)
    if live_snapshot_writer is not None:
        try:
            live_snapshot_writer.close()
        except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
            log.warning("Could not close live snapshot cache writer: %s", exc)
    # WHY: the WCL client owns the shared httpx connection pool — always
    # release it, even when the fetch drain above failed or raised.
    try:
        wcl_client.close()
    except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
        log.warning("Could not close WCL client: %s", exc)


def _run_application_event_loop(
    app: QApplication,
    *,
    wow_sync_startup_configurator: _WowSyncStartupConfigurator,
    sync_with_wow: bool,
    watcher_getter: Callable[[], ScreenshotWatcher | None],
    window: OverlayWindow,
    cache: CharacterCache,
    live_snapshot_writer: LiveSnapshotCacheWriter | None,
    wcl_client: WCLClient,
    runtime_owner: _RuntimeOwner | None = None,
) -> int:
    try:
        wow_sync_startup_configurator.request(sync_with_wow)
    except RuntimeError as exc:
        log.warning("Could not schedule WoW lifecycle startup reconciliation: %s", exc)
    try:
        return app.exec()
    finally:
        try:
            wow_sync_startup_configurator.close()
        except Exception as exc:  # noqa: BLE001 - terminal cleanup boundary
            log.warning("Could not close WoW startup configurator: %s", exc)
        try:
            watcher = watcher_getter()
        except Exception as exc:  # noqa: BLE001 - clean other shared resources
            watcher = None
            log.warning("Could not resolve screenshot watcher during shutdown: %s", exc)
        try:
            _shutdown_runtime(
                watcher,
                window,
                cache,
                live_snapshot_writer,
                wcl_client,
            )
        except Exception as exc:  # noqa: BLE001 - retain the primary failure
            log.warning("Could not complete runtime shutdown: %s", exc)
        if runtime_owner is not None:
            try:
                runtime_owner.close()
            except Exception as exc:  # noqa: BLE001 - retain the primary failure
                log.warning("Could not release runtime ownership: %s", exc)


_SnapshotApplyQueue = _snapshot_pipeline.SnapshotApplyQueue


def _connect_screenshot_watcher(
    watcher: ScreenshotWatcher,
    machine: _SnapshotApplier,
    window: OverlayWindow,
    decode_failed_callback: Callable[[str, str], None],
    *,
    signal_gate: _WatcherSignalGate,
    source_gate: _SnapshotSourceGate,
    generation: int,
    live_snapshot_cache_writer: LiveSnapshotCacheWriter | None = None,
    scheduler: Callable[[Callable[[], None]], None] | None = None,
) -> _SnapshotApplyQueue:
    apply_queue = _SnapshotApplyQueue(
        machine,
        window,
        decode_failed_callback,
        signal_gate=signal_gate,
        generation=generation,
        live_snapshot_cache_writer=live_snapshot_cache_writer,
        scheduler=scheduler or _schedule_snapshot_apply,
    )
    handoff_lock = threading.RLock()
    require_handoff = getattr(watcher, "require_snapshot_handoff", None)
    acknowledge = (
        require_handoff(lambda: signal_gate.is_current(generation))
        if callable(require_handoff) else None
    )

    def _snapshot_if_current(snap: object) -> None:
        # Direct signals can arrive from different decoder workers. Source
        # acceptance and enqueue must stay ordered across those workers.
        with handoff_lock:
            if not signal_gate.is_current(generation):
                return
            fragment = snap.fragment_identity if isinstance(snap, Snapshot) else None
            order = (generation, *fragment) if fragment is not None else None
            if source_gate.accept(snapshot_ordering_source(snap), fragment_order=order):
                apply_queue.enqueue_snapshot(snap)
            # A source-order rejection in the active watcher is obsolete work.
            # A retired watcher no longer owns cleanup, even if its signal fired.
            if callable(acknowledge) and signal_gate.is_current(generation):
                acknowledge(snap)

    def _decode_failed_if_current(
        path: str,
        reason: str,
        source: object | None = None,
    ) -> None:
        with handoff_lock:
            if not signal_gate.is_current(generation):
                return
            if isinstance(source, SnapshotSource) and source.fragment_timeout:
                # The assembler expiry token and watcher publication queue
                # already order this timeout against valid snapshots.
                apply_queue.enqueue_fragment_timeout(path, reason, source)
            elif source_gate.accept(source, advance=False):
                apply_queue.enqueue_decode_failed(path, reason, source)

    def _connect_direct(signal: object, callback: Callable[..., None]) -> None:
        connect = getattr(signal, "connect")
        try:
            connect(
                callback,
                Qt.ConnectionType.DirectConnection,
            )
        except TypeError:
            # Lightweight unit-test signals expose the one-argument contract.
            connect(callback)

    # The worker must synchronously hand decoded state to the thread-safe apply
    # queue before it may delete the source screenshot. Qt's default queued
    # cross-thread delivery left a shutdown window where neither memory nor disk
    # retained the snapshot.
    _connect_direct(watcher.snapshotReceived, _snapshot_if_current)
    _connect_direct(watcher.decodeFailed, _decode_failed_if_current)
    cleanup_signal = getattr(watcher, "cleanupStatus", None)
    if cleanup_signal is not None:
        def _cleanup_status_failed(exc: Exception) -> None:
            watcher.retry_cleanup_status()
            log.warning("Could not deliver screenshot cleanup status: %s", exc)

        def _cleanup_status_if_current(message: str) -> None:
            def apply_status() -> None:
                if signal_gate.is_current(generation):
                    try:
                        window.note_screenshot_cleanup_status(message)
                    except Exception as exc:  # noqa: BLE001 - retry the status, not Qt inline
                        _cleanup_status_failed(exc)
            if signal_gate.is_current(generation):
                try:
                    (scheduler or _schedule_snapshot_apply)(apply_status)
                except Exception as exc:  # noqa: BLE001 - retain the next background handoff
                    _cleanup_status_failed(exc)
        _connect_direct(cleanup_signal, _cleanup_status_if_current)
    return apply_queue


def _replace_screenshot_watcher(
    current_watcher: ScreenshotWatcher | None,
    screenshots_dir: Path,
    machine: _SnapshotApplier,
    window: OverlayWindow,
    decode_failed_callback: Callable[[str, str], None],
    *,
    cache_dir: Path | None = None,
    signal_gate: _WatcherSignalGate,
    live_snapshot_cache_writer: LiveSnapshotCacheWriter | None = None,
    stop_runner: Callable[[Callable[[], None]], None] | None = None,
    on_committed: Callable[[ScreenshotWatcher], None] | None = None,
) -> ScreenshotWatcher:
    previous_generation = signal_gate.generation
    retired_watchers = getattr(
        current_watcher,
        _RETIRED_WATCHER_TRACKER_ATTR,
        None,
    )
    if not isinstance(retired_watchers, _RetiredScreenshotWatchers):
        retired_watchers = _RetiredScreenshotWatchers()
    if cache_dir is None:
        new_watcher = ScreenshotWatcher(screenshots_dir)
    else:
        new_watcher = ScreenshotWatcher(screenshots_dir, cache_dir=cache_dir)
    setattr(new_watcher, _RETIRED_WATCHER_TRACKER_ATTR, retired_watchers)
    # Starting the native observer can fail. Keep precommit files on disk
    # for the backlog pass until the source and its GUI scheduler are owned.
    startup_ingestion_ready = threading.Event()
    new_watcher._startup_ingestion_ready = startup_ingestion_ready
    source_gate = _SnapshotSourceGate()
    prepared_scheduler = _PreparedWatcherSignalScheduler()
    generation = signal_gate.prepare_next()
    try:
        apply_queue = _connect_screenshot_watcher(
            new_watcher,
            machine,
            window,
            decode_failed_callback,
            signal_gate=signal_gate,
            source_gate=source_gate,
            generation=generation,
            live_snapshot_cache_writer=live_snapshot_cache_writer,
            scheduler=prepared_scheduler.schedule,
        )
        setattr(new_watcher, "_applicant_scout_apply_queue", apply_queue)
        setattr(
            new_watcher,
            "_applicant_scout_source_id",
            live_snapshot_source_identity(screenshots_dir),
        )
        new_watcher.start()
        prepared_scheduler.commit()
        signal_gate.commit(generation)
    except Exception:
        prepared_scheduler.cancel()
        signal_gate.restore(previous_generation)
        try:
            new_watcher.stop()
        except Exception as cleanup_exc:  # noqa: BLE001
            log.warning("Could not clean up failed screenshot watcher: %s", cleanup_exc)
        raise
    if on_committed is not None:
        try:
            on_committed(new_watcher)
        except Exception:  # noqa: BLE001 - watcher ownership already committed
            # The generation and prepared callbacks are already committed, so
            # surfacing this as a pre-commit failure makes the caller keep the
            # now-inert old watcher and leaks the live replacement. Preserve
            # ownership of the committed watcher and retire the old source;
            # later snapshots retain their reader-bound fallback path.
            log.warning(
                "Screenshot watcher committed, but its runtime source hook failed",
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
    startup_ingestion_ready.set()
    if current_watcher is not None:
        # WHY: watchdog Observer.stop()+join can block for seconds on Windows
        # storage paths. The generation gate above already ignores stale signals.
        retired_watchers.retire(current_watcher, stop_runner=stop_runner)
    return new_watcher


def _start_initial_screenshot_watcher(
    screenshots_dir: Path,
    machine: _SnapshotApplier,
    window: OverlayWindow,
    decode_failed_callback: Callable[[str, str], None],
    *,
    cache_dir: Path,
    signal_gate: _WatcherSignalGate,
    live_snapshot_cache_writer: LiveSnapshotCacheWriter | None,
    show_recovery: Callable[[str], None],
) -> ScreenshotWatcher | None:
    try:
        return _replace_screenshot_watcher(
            None,
            screenshots_dir,
            machine,
            window,
            decode_failed_callback,
            cache_dir=cache_dir,
            signal_gate=signal_gate,
            live_snapshot_cache_writer=live_snapshot_cache_writer,
        )
    except Exception as exc:  # noqa: BLE001 - recover through modeless Settings
        log.warning("Could not start screenshot watcher: %s", exc)
        show_recovery(
            "Could not start the Screenshots watcher. Re-select the current "
            f"folder or choose another one to retry: {exc}"
        )
        return None


def _replace_screenshots_runtime(
    current_watcher: ScreenshotWatcher | None,
    screenshots_dir: Path,
    machine: StateMachine,
    window: OverlayWindow,
    decode_failed_callback: Callable[[str, str], None],
    *,
    cache_dir: Path | None = None,
    signal_gate: _WatcherSignalGate,
    live_snapshot_cache_writer: LiveSnapshotCacheWriter | None = None,
    stop_runner: Callable[[Callable[[], None]], None] | None = None,
) -> ScreenshotWatcher:
    next_source_id = live_snapshot_source_identity(screenshots_dir)
    current_source_id = (
        live_snapshot_cache_writer.source_id
        if live_snapshot_cache_writer is not None
        else getattr(current_watcher, "_applicant_scout_source_id", None)
    )
    source_changed = (
        isinstance(current_source_id, str) and current_source_id != next_source_id
    )
    if cache_dir is None:
        next_reader = _raiderio_reader_for_screenshots_path(screenshots_dir)
    else:
        next_reader = _raiderio_reader_for_screenshots_path(
            screenshots_dir,
            cache_dir=cache_dir,
        )

    def _commit_runtime_source(_new_watcher: ScreenshotWatcher) -> None:
        nonlocal source_changed
        if live_snapshot_cache_writer is not None:
            source_changed = (
                live_snapshot_cache_writer.rebind_source(next_source_id)
                or source_changed
            )
        machine.set_rio_reader(next_reader)
        if source_changed:
            retire_source = getattr(machine, "retire_screenshot_source", None)
            if callable(retire_source):
                retire_source()
            getattr(
                window,
                "note_restored_snapshot_expired",
                lambda: None,
            )()

    watcher = _replace_screenshot_watcher(
        current_watcher,
        screenshots_dir,
        _ReaderBoundMachine(machine, next_reader),
        window,
        decode_failed_callback,
        cache_dir=cache_dir,
        signal_gate=signal_gate,
        live_snapshot_cache_writer=live_snapshot_cache_writer,
        stop_runner=stop_runner,
        on_committed=_commit_runtime_source,
    )
    try:
        _preload_machine_rio_region(machine)
    except Exception as exc:  # noqa: BLE001 - committed watcher keeps lazy retry path
        log.warning(
            "Could not preload local RaiderIO data after watcher replacement: %s", exc
        )
    return watcher


def _raiderio_reader_for_screenshots_path(
    path: Path,
    *,
    cache_dir: Path | None = None,
) -> RaiderIOLocalReader | None:
    client_root = wow_client_root_from_screenshots_path(path)
    if client_root is None:
        return None
    return RaiderIOLocalReader(client_root, cache_dir=cache_dir)


class _ReaderBoundMachine:
    def __init__(self, machine: StateMachine, rio_reader: Any | None):
        self._machine = machine
        self._rio_reader = rio_reader

    def recover_snapshot_apply_failure(self) -> None:
        self._machine.recover_snapshot_apply_failure()

    def apply_snapshot(self, snap: Snapshot) -> None:
        current_reader = getattr(self._machine, "_rio_reader", None)
        if current_reader is self._rio_reader:
            self._machine.apply_snapshot(snap)
            return
        bound_apply = getattr(
            self._machine,
            "_apply_snapshot_with_rio_reader",
            None,
        )
        if callable(bound_apply):
            bound_apply(snap, self._rio_reader)
            return
        self._machine.set_rio_reader(self._rio_reader)
        try:
            self._machine.apply_snapshot(snap)
        finally:
            self._machine.set_rio_reader(current_reader)


def _preload_machine_rio_region(machine: StateMachine) -> None:
    player = getattr(getattr(machine, "_state", None), "player", None)
    region_token = REGION_ID_TO_WCL.get(getattr(player, "region_id", 0))
    preload = getattr(machine, "_preload_local_rio_region", None)
    if callable(preload):
        preload(region_token)


def _restore_live_snapshot_cache(
    cache_dir: Path,
    machine: StateMachine,
    window: OverlayWindow,
    *,
    expected_source_id: str | None = None,
    grace_seconds: float = LIVE_SNAPSHOT_RESTORE_GRACE_SECONDS,
) -> bool:
    restored = load_live_snapshot(
        cache_dir,
        expected_source_id=expected_source_id,
    )
    if restored is None:
        return False
    getattr(window, "note_restored_snapshot", lambda *_args: None)(
        restored.snapshot,
        restored.saved_at,
        grace_seconds,
    )
    machine.apply_snapshot(restored.snapshot)

    def _expire_restored_snapshot() -> None:
        if not window.restored_snapshot_pending():
            return
        applicants_pending, roster_pending = window.restored_snapshot_pending_surfaces()
        machine.expire_restored_snapshot_surfaces(
            applicants=bool(applicants_pending),
            roster=bool(roster_pending),
            listing=bool(
                getattr(
                    window,
                    "restored_snapshot_listing_pending",
                    lambda: applicants_pending,
                )()
            ),
        )
        getattr(window, "note_restored_snapshot_expired", lambda: None)()
        clear_live_snapshot_if_saved_at(
            cache_dir,
            restored.saved_at,
            expected_source_id=restored.source_id,
        )

    QTimer.singleShot(max(0, int(grace_seconds * 1000)), _expire_restored_snapshot)
    return True


def _settings_env_override_keys() -> list[str]:
    keys = (
        "WCL_CLIENT_ID",
        "WCL_CLIENT_SECRET",
        "APSCOUT_DRAFT_WCL_CLIENT_ID",
        "APSCOUT_DRAFT_WCL_CLIENT_SECRET",
        "APSCOUT_REGION",
        "APSCOUT_SCREENSHOTS_PATH",
        "APSCOUT_FETCH_MPLUS",
        "APSCOUT_FETCH_RAID_NORMAL",
        "APSCOUT_FETCH_RAID_HEROIC",
        "APSCOUT_FETCH_RAID_MYTHIC",
        "APSCOUT_CACHE_TTL_SECONDS",
        "APSCOUT_SYNC_WITH_WOW",
    )
    return [key for key in keys if os.environ.get(key) is not None]


def _process_env_bool_override(key: str, current: bool) -> bool:
    return _parse_bool_setting(key, os.environ.get(key), default=current)


def _saved_config_value_for_process_override(
    saved_values: dict[str, str],
    key: str,
    current: str,
) -> str:
    if os.environ.get(key) is None:
        return current
    return saved_values.get(key, "").strip()


def _saved_config_bool_for_process_override(
    saved_values: dict[str, str],
    key: str,
    current: bool,
    *,
    default: bool,
) -> bool:
    if os.environ.get(key) is None:
        return current
    try:
        return _parse_bool_setting(key, saved_values.get(key), default=default)
    except ConfigError:
        return current


def _saved_config_cache_ttl_for_process_override(
    saved_values: dict[str, str],
    current: int | None,
) -> int | None:
    if os.environ.get("APSCOUT_CACHE_TTL_SECONDS") is None:
        return current
    try:
        return _parse_cache_ttl_seconds(saved_values.get("APSCOUT_CACHE_TTL_SECONDS"))
    except ConfigError:
        return None


def _apply_process_env_overrides_to_config(cfg: Config) -> Config:
    screenshots_override = os.environ.get("APSCOUT_SCREENSHOTS_PATH")
    region_override = os.environ.get("APSCOUT_REGION")
    screenshots_path = cfg.screenshots_path
    if screenshots_override is not None:
        clean_screenshots_path = screenshots_override.strip()
        screenshots_path = (
            Path(clean_screenshots_path) if clean_screenshots_path else None
        )
    metric_preferences = validate_metric_preferences(
        MetricPreferences(
            mplus=_process_env_bool_override(
                "APSCOUT_FETCH_MPLUS", cfg.metric_preferences.mplus
            ),
            raid_normal=_process_env_bool_override(
                "APSCOUT_FETCH_RAID_NORMAL", cfg.metric_preferences.raid_normal
            ),
            raid_heroic=_process_env_bool_override(
                "APSCOUT_FETCH_RAID_HEROIC", cfg.metric_preferences.raid_heroic
            ),
            raid_mythic=_process_env_bool_override(
                "APSCOUT_FETCH_RAID_MYTHIC", cfg.metric_preferences.raid_mythic
            ),
        )
    )
    return replace(
        cfg,
        wcl_client_id=os.environ.get("WCL_CLIENT_ID", cfg.wcl_client_id).strip(),
        wcl_client_secret=os.environ.get(
            "WCL_CLIENT_SECRET", cfg.wcl_client_secret
        ).strip(),
        draft_wcl_client_id=os.environ.get(
            "APSCOUT_DRAFT_WCL_CLIENT_ID", cfg.draft_wcl_client_id
        ).strip(),
        draft_wcl_client_secret=os.environ.get(
            "APSCOUT_DRAFT_WCL_CLIENT_SECRET", cfg.draft_wcl_client_secret
        ).strip(),
        region=normalize_wcl_region(
            region_override if region_override is not None else cfg.region
        ),
        screenshots_path=screenshots_path,
        metric_preferences=metric_preferences,
        sync_with_wow=_process_env_bool_override(
            "APSCOUT_SYNC_WITH_WOW", cfg.sync_with_wow
        ),
    )


def _settings_saved_status(
    override_keys: list[str],
    *,
    path_warning: str | None = None,
) -> tuple[str, bool]:
    if override_keys:
        message = (
            "Saved for this app session, but environment overrides are active: "
            + ", ".join(override_keys)
        )
        if path_warning:
            message = f"{message}. {path_warning}"
        return message, True
    if path_warning:
        return path_warning, True
    return "Saved.", False


def _has_pending_wcl_credentials(cfg: Config) -> bool:
    return bool(cfg.draft_wcl_client_id or cfg.draft_wcl_client_secret)


def _settings_autosave_status(
    override_keys: list[str],
    cfg: Config,
    *,
    path_warning: str | None = None,
) -> tuple[str, bool, bool]:
    saved_text, saved_error = _settings_saved_status(
        override_keys,
        path_warning=path_warning,
    )
    if not _has_pending_wcl_credentials(cfg):
        return saved_text, saved_error, False
    pending_text = (
        "WCL credential changes are pending validation; "
        "click Test WCL to activate them."
    )
    return f"{saved_text} {pending_text}", saved_error, not saved_error


def _settings_wcl_test_success_status(
    override_keys: list[str],
    *,
    path_warning: str | None = None,
) -> tuple[str, bool]:
    saved_text, saved_error = _settings_saved_status(
        override_keys,
        path_warning=path_warning,
    )
    if not saved_error:
        return "WCL credentials are valid.", False
    session_override_prefix = "Saved for this app session, but "
    if saved_text.startswith(session_override_prefix):
        return (
            "WCL credentials are valid, but "
            + saved_text.removeprefix(session_override_prefix),
            True,
        )
    return f"WCL credentials are valid. {saved_text}", True


def _persist_settings_values(
    cfg: Config,
    values,
    *,
    apply_credentials: bool = True,
) -> Path:
    saved_values = read_user_config_values(cfg.config_path) if cfg.config_path else {}
    wcl_env_blocks_active_credentials = (
        os.environ.get("WCL_CLIENT_ID") is not None
        or os.environ.get("WCL_CLIENT_SECRET") is not None
    )
    credentials_changed = (
        values.wcl_client_id != cfg.wcl_client_id
        or values.wcl_client_secret != cfg.wcl_client_secret
    )
    if apply_credentials and wcl_env_blocks_active_credentials:
        active_client_id = cfg.wcl_client_id
        active_client_secret = cfg.wcl_client_secret
        draft_client_id = values.wcl_client_id
        draft_client_secret = values.wcl_client_secret
    elif apply_credentials:
        active_client_id = values.wcl_client_id
        active_client_secret = values.wcl_client_secret
        draft_client_id = ""
        draft_client_secret = ""
    elif credentials_changed:
        active_client_id = cfg.wcl_client_id
        active_client_secret = cfg.wcl_client_secret
        draft_client_id = values.wcl_client_id
        draft_client_secret = values.wcl_client_secret
    else:
        active_client_id = cfg.wcl_client_id
        active_client_secret = cfg.wcl_client_secret
        draft_client_id = ""
        draft_client_secret = ""
    active_client_id = _saved_config_value_for_process_override(
        saved_values,
        "WCL_CLIENT_ID",
        active_client_id,
    )
    active_client_secret = _saved_config_value_for_process_override(
        saved_values,
        "WCL_CLIENT_SECRET",
        active_client_secret,
    )
    draft_client_id = _saved_config_value_for_process_override(
        saved_values,
        "APSCOUT_DRAFT_WCL_CLIENT_ID",
        draft_client_id,
    )
    draft_client_secret = _saved_config_value_for_process_override(
        saved_values,
        "APSCOUT_DRAFT_WCL_CLIENT_SECRET",
        draft_client_secret,
    )
    region = _saved_config_value_for_process_override(
        saved_values,
        "APSCOUT_REGION",
        values.region,
    )
    screenshots_path = _saved_config_value_for_process_override(
        saved_values,
        "APSCOUT_SCREENSHOTS_PATH",
        values.screenshots_path,
    )
    metric_preferences = MetricPreferences(
        mplus=_saved_config_bool_for_process_override(
            saved_values,
            "APSCOUT_FETCH_MPLUS",
            values.metric_preferences.mplus,
            default=DEFAULT_METRIC_PREFERENCES.mplus,
        ),
        raid_normal=_saved_config_bool_for_process_override(
            saved_values,
            "APSCOUT_FETCH_RAID_NORMAL",
            values.metric_preferences.raid_normal,
            default=DEFAULT_METRIC_PREFERENCES.raid_normal,
        ),
        raid_heroic=_saved_config_bool_for_process_override(
            saved_values,
            "APSCOUT_FETCH_RAID_HEROIC",
            values.metric_preferences.raid_heroic,
            default=DEFAULT_METRIC_PREFERENCES.raid_heroic,
        ),
        raid_mythic=_saved_config_bool_for_process_override(
            saved_values,
            "APSCOUT_FETCH_RAID_MYTHIC",
            values.metric_preferences.raid_mythic,
            default=DEFAULT_METRIC_PREFERENCES.raid_mythic,
        ),
    )
    sync_with_wow = _saved_config_bool_for_process_override(
        saved_values,
        "APSCOUT_SYNC_WITH_WOW",
        values.sync_with_wow,
        default=True,
    )
    cache_ttl_seconds = _saved_config_cache_ttl_for_process_override(
        saved_values,
        cfg.cache_ttl_seconds,
    )
    chatlog_path = (
        _saved_config_value_for_process_override(
            saved_values,
            "APSCOUT_CHATLOG_PATH",
            str(cfg.chatlog_path),
        )
        if not screenshots_path
        else ""
    )
    return save_config_values(
        wcl_client_id=active_client_id,
        wcl_client_secret=active_client_secret,
        draft_wcl_client_id=draft_client_id,
        draft_wcl_client_secret=draft_client_secret,
        region=region,
        screenshots_path=screenshots_path,
        cache_ttl_seconds=cache_ttl_seconds,
        metric_preferences=metric_preferences,
        sync_with_wow=sync_with_wow,
        chatlog_path=chatlog_path,
        config_path=cfg.config_path,
    )


def _capture_persisted_config_snapshot(cfg: Config) -> _PersistedConfigSnapshot:
    path = cfg.config_path or user_config_path()
    with CONFIG_WRITE_LOCK:
        try:
            contents = path.read_bytes()
        except FileNotFoundError:
            contents = None
    return _PersistedConfigSnapshot(path=path, contents=contents)


def _restore_persisted_config_snapshot(snapshot: _PersistedConfigSnapshot) -> None:
    with CONFIG_WRITE_LOCK:
        if snapshot.contents is None:
            try:
                snapshot.path.unlink()
            except FileNotFoundError:
                pass
            else:
                _record_config_write()
            return

        path = snapshot.path
        atomic_write_bytes(path, snapshot.contents, private=True)
        _record_config_write()


def _settings_values_to_config(
    cfg: Config,
    values,
    *,
    apply_credentials: bool = True,
) -> Config:
    credentials_changed = (
        values.wcl_client_id != cfg.wcl_client_id
        or values.wcl_client_secret != cfg.wcl_client_secret
    )
    if apply_credentials:
        active_client_id = values.wcl_client_id
        active_client_secret = values.wcl_client_secret
        draft_client_id = ""
        draft_client_secret = ""
    elif credentials_changed:
        active_client_id = cfg.wcl_client_id
        active_client_secret = cfg.wcl_client_secret
        draft_client_id = values.wcl_client_id
        draft_client_secret = values.wcl_client_secret
    else:
        active_client_id = cfg.wcl_client_id
        active_client_secret = cfg.wcl_client_secret
        draft_client_id = ""
        draft_client_secret = ""
    screenshots_text = str(values.screenshots_path or "").strip()
    return Config(
        wcl_client_id=active_client_id,
        wcl_client_secret=active_client_secret,
        chatlog_path=cfg.chatlog_path,
        region=normalize_wcl_region(values.region),
        cache_dir=cfg.cache_dir,
        config_dir=cfg.config_dir,
        screenshots_path=Path(screenshots_text) if screenshots_text else None,
        cache_ttl_seconds=cfg.cache_ttl_seconds,
        config_path=cfg.config_path,
        log_dir=cfg.log_dir,
        metric_preferences=values.metric_preferences,
        sync_with_wow=bool(values.sync_with_wow),
        draft_wcl_client_id=draft_client_id,
        draft_wcl_client_secret=draft_client_secret,
    )


@dataclass(frozen=True)
class _SettingsApplyOutcome:
    generation: int
    ok: bool
    prepared: _PreparedSettingsApply | None
    values: object
    apply_credentials: bool
    error: Exception | None
    rollback_snapshot: _PersistedConfigSnapshot | None = None


class _CoalescedSettingsApplier(QObject):
    """Snapshot-and-return settings pipeline (H3).

    submit() snapshots values and returns immediately so disk/AV stalls never
    freeze the GUI before an action worker starts. A worker thread runs the
    pure + disk prepare phase; the GUI thread runs the commit phase via the
    finished signal. When a newer submit supersedes an in-flight item, the
    stale commit is skipped (unless it carries a credential promotion a newer
    draft-only item would drop), so bursts collapse into a single
    watcher/overlay rebuild. drain() bounds the quit path with event pumping.
    """

    finished = Signal(object)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        current_cfg: Callable[[], Config],
        runner: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._current_cfg = current_cfg
        self._runner = runner
        self._lock = threading.Lock()
        self._generation = 0
        self._pending: tuple[int, object, bool] | None = None
        self._busy = False
        # Skipped prepares have already written disk bytes. Carry the last
        # committed bytes until a GUI commit actually promotes the runtime.
        self._rollback_snapshot: _PersistedConfigSnapshot | None = None
        self._on_busy: Callable[[], None] | None = None
        self._on_ready: Callable[[_SettingsApplyOutcome], None] | None = None
        self.finished.connect(self._on_finished)

    def configure(
        self,
        *,
        on_busy: Callable[[], None] | None = None,
        on_ready: Callable[[_SettingsApplyOutcome], None] | None = None,
    ) -> None:
        self._on_busy = on_busy
        self._on_ready = on_ready

    def submit(self, values: object, *, apply_credentials: bool) -> int:
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._pending = (generation, values, apply_credentials)
            busy = self._busy
        if self._on_busy is not None:
            self._on_busy()
        if not busy:
            self._pump()
        return generation

    def _pump(self) -> None:
        with self._lock:
            if self._busy or self._pending is None:
                return
            item = self._pending
            self._pending = None
            self._busy = True
        generation, values, apply_credentials = item
        old_cfg = self._current_cfg()
        rollback_snapshot = self._rollback_snapshot

        def _worker() -> None:
            snapshot = rollback_snapshot
            try:
                if snapshot is None:
                    snapshot = _capture_persisted_config_snapshot(old_cfg)
                prepared = _prepare_settings_apply(
                    cfg=old_cfg,
                    values=values,
                    apply_credentials=apply_credentials,
                    persisted_snapshot=snapshot,
                )
            except Exception as exc:  # noqa: BLE001 - delivered to the GUI slot
                self.finished.emit(
                    _SettingsApplyOutcome(
                        generation, False, None, values, apply_credentials, exc, snapshot
                    )
                )
            else:
                self.finished.emit(
                    _SettingsApplyOutcome(
                        generation, True, prepared, values, apply_credentials, None, snapshot
                    )
                )

        if self._runner is not None:
            self._runner(_worker)
            return
        try:
            thread = threading.Thread(
                target=_worker,
                name="ApplicantScoutSettingsApply",
                daemon=True,
            )
            thread.start()
        except Exception as exc:  # noqa: BLE001 - report without GUI-thread disk work
            error = RuntimeError(
                f"Could not start the settings background task: {exc}. "
                "Retry your change when it is available."
            )
            self.finished.emit(
                _SettingsApplyOutcome(
                    generation, False, None, values, apply_credentials,
                    error, rollback_snapshot,
                )
            )

    def _on_finished(self, raw: object) -> None:
        if not isinstance(raw, _SettingsApplyOutcome):
            return
        outcome = raw
        with self._lock:
            pending = self._pending
            latest = self._generation
        if outcome.rollback_snapshot is not None:
            self._rollback_snapshot = outcome.rollback_snapshot
        deliver = True
        if pending is not None and outcome.generation != latest:
            # Superseded: coalesce watcher/overlay rebuilds. Never drop a
            # credential promotion a newer draft-only item would not repeat.
            _pending_generation, _pending_values, pending_credentials = pending
            if not outcome.apply_credentials or pending_credentials:
                deliver = False
        try:
            if deliver and self._on_ready is not None:
                self._on_ready(outcome)
        finally:
            # UI reporting can raise after the runtime has already committed.
            # Keep that successful state as the baseline for the next worker.
            if (
                deliver
                and outcome.prepared is not None
                and self._current_cfg() is outcome.prepared.new_cfg
            ):
                self._rollback_snapshot = None
            with self._lock:
                self._busy = False
            self._pump()

    def drain(self, timeout_s: float = 5.0) -> bool:
        """Pump events until the pipeline is idle. GUI thread only."""
        deadline = time.monotonic() + timeout_s
        while True:
            with self._lock:
                idle = not self._busy and self._pending is None
            if idle:
                return True
            if QApplication.instance() is None:
                return False
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
            with self._lock:
                idle = not self._busy and self._pending is None
            if idle:
                return True
            if time.monotonic() >= deadline:
                return False


_FIRST_RUN_APPLY_STEP_TIMEOUT_S = 120.0


def _pump_until_first_run_step(done: threading.Event, timeout_s: float) -> bool:
    """Pump GUI events until a first-run worker step completes (H2).

    Plain threading.Event observation: never depends on cross-thread Qt
    signal delivery while the wizard waits. Returns False on timeout.
    """
    deadline = time.monotonic() + timeout_s
    while not done.is_set():
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
        if done.is_set():
            return True
        if time.monotonic() >= deadline:
            return False
    return True


@dataclass(frozen=True)
class _PreparedSettingsApply:
    """Disk + pure phase of a settings apply; safe to run in a worker (H3)."""

    old_cfg: Config
    new_cfg: Config
    new_screenshots_dir: Path
    persisted_snapshot: _PersistedConfigSnapshot
    apply_credentials: bool


def _prepare_settings_apply(
    *,
    cfg: Config,
    values,
    apply_credentials: bool,
    persisted_snapshot: _PersistedConfigSnapshot | None = None,
) -> _PreparedSettingsApply:
    """Build the new config and persist it. No Qt interaction (H3 worker)."""
    old_cfg = cfg
    restore_on_failure = persisted_snapshot is not None
    if persisted_snapshot is None:
        persisted_snapshot = _capture_persisted_config_snapshot(old_cfg)
    try:
        new_cfg = _settings_values_to_config(
            old_cfg,
            values,
            apply_credentials=apply_credentials,
        )
        new_cfg = _apply_process_env_overrides_to_config(new_cfg)
        new_screenshots_dir = screenshots_path_candidate(new_cfg)
        restore_on_failure = True
        _persist_settings_values(
            old_cfg,
            values,
            apply_credentials=apply_credentials,
        )
    except Exception:
        if restore_on_failure:
            try:
                _restore_persisted_config_snapshot(persisted_snapshot)
            except Exception:
                log.exception("Failed to restore settings after preparation failure")
        raise
    return _PreparedSettingsApply(
        old_cfg=old_cfg,
        new_cfg=new_cfg,
        new_screenshots_dir=new_screenshots_dir,
        persisted_snapshot=persisted_snapshot,
        apply_credentials=apply_credentials,
    )


@dataclass(frozen=True)
class SettingsApplyCtx:
    """Runtime + GUI handles for the settings-apply commit phase (H3)."""

    app: QApplication
    prepared: _PreparedSettingsApply
    values: Any
    auth: Any
    wcl_client: Any
    region_runtime: _WCLRegionRuntime
    window: Any
    watcher: Any
    current_screenshots_dir: Path
    machine: Any
    decode_failed_callback: Callable[[str, str], None]
    signal_gate: _WatcherSignalGate
    wow_exit_timer: Any
    quit_app: Callable[[], None]
    can_quit: Callable[[], bool]
    prepare_quit: Callable[[], bool] | None = None
    live_snapshot_cache_writer: LiveSnapshotCacheWriter | None = None


def _commit_settings_apply(ctx: SettingsApplyCtx) -> _SettingsApplyResult:
    """GUI-thread commit of a prepared apply: runtime, watcher, overlay (H3)."""
    old_cfg = ctx.prepared.old_cfg
    new_cfg = ctx.prepared.new_cfg
    new_screenshots_dir = ctx.prepared.new_screenshots_dir
    persisted_snapshot = ctx.prepared.persisted_snapshot
    apply_credentials = ctx.prepared.apply_credentials
    new_wow_exit_timer = ctx.wow_exit_timer
    enable_wow_sync = new_cfg.sync_with_wow and not old_cfg.sync_with_wow
    disable_wow_sync = old_cfg.sync_with_wow and not new_cfg.sync_with_wow
    new_watcher = ctx.watcher
    current_screenshots_dir = ctx.current_screenshots_dir
    try:
        if enable_wow_sync:
            new_wow_exit_timer = _apply_wow_sync_runtime(
                ctx.app,
                True,
                ctx.wow_exit_timer,
                quit_app=ctx.quit_app,
                can_quit=ctx.can_quit,
                prepare_quit=ctx.prepare_quit,
                configure_startup=False,
            )
        if ctx.watcher is None or (
            live_snapshot_source_identity(new_screenshots_dir)
            != live_snapshot_source_identity(current_screenshots_dir)
        ):
            new_watcher = _replace_screenshots_runtime(
                ctx.watcher,
                new_screenshots_dir,
                ctx.machine,
                ctx.window,
                ctx.decode_failed_callback,
                cache_dir=new_cfg.cache_dir,
                signal_gate=ctx.signal_gate,
                live_snapshot_cache_writer=ctx.live_snapshot_cache_writer,
            )
            current_screenshots_dir = new_screenshots_dir
        # Disabling sync retires the timer and its WoW observation state. Keep
        # them alive until the fallible screenshot watcher change commits.
        if disable_wow_sync:
            new_wow_exit_timer = _apply_wow_sync_runtime(
                ctx.app, False, new_wow_exit_timer, configure_startup=False,
            )
    except Exception:
        if enable_wow_sync:
            try:
                _apply_wow_sync_runtime(
                    ctx.app,
                    False,
                    new_wow_exit_timer,
                    quit_app=ctx.quit_app,
                    can_quit=ctx.can_quit,
                    prepare_quit=ctx.prepare_quit,
                    configure_startup=False,
                )
            except Exception as rollback_exc:  # noqa: BLE001
                log.warning("Could not roll back WoW sync runtime: %s", rollback_exc)
        try:
            _restore_persisted_config_snapshot(persisted_snapshot)
        except Exception as rollback_exc:  # noqa: BLE001
            log.warning("Could not roll back settings file: %s", rollback_exc)
        raise

    credentials_promoted = apply_credentials and (
        old_cfg.wcl_client_id != new_cfg.wcl_client_id
        or old_cfg.wcl_client_secret != new_cfg.wcl_client_secret
    )
    credentials_validated_for_active = apply_credentials and (
        ctx.values.wcl_client_id.strip() == new_cfg.wcl_client_id
        and ctx.values.wcl_client_secret.strip() == new_cfg.wcl_client_secret
    )
    region_effective_changed = ctx.region_runtime.set_fallback(new_cfg.region)
    wcl_runtime_changed = credentials_promoted or region_effective_changed
    new_auth = ctx.auth
    if new_cfg.wcl_client_id and new_cfg.wcl_client_secret and credentials_promoted:
        new_auth = WCLAuth(
            new_cfg.wcl_client_id,
            new_cfg.wcl_client_secret,
            new_cfg.cache_dir,
            defer_token_load=True,
        )
        ctx.wcl_client.reconfigure_auth(new_auth, validated=True)
    elif credentials_validated_for_active:
        ctx.wcl_client.mark_active_auth_validated()
    if wcl_runtime_changed:
        ctx.wcl_client.region = ctx.region_runtime.effective_region
        ctx.window.apply_metric_preferences(
            new_cfg.metric_preferences,
            refetch_missing=False,
        )
        ctx.window.bump_wcl_runtime_generation()
    else:
        ctx.window.apply_metric_preferences(new_cfg.metric_preferences)

    return _SettingsApplyResult(
        cfg=new_cfg,
        auth=new_auth,
        watcher=new_watcher,
        current_screenshots_dir=current_screenshots_dir,
        wow_exit_timer=new_wow_exit_timer,
        overrides=_settings_env_override_keys(),
    )


def _apply_settings_change(
    *,
    app: QApplication,
    cfg: Config,
    values,
    apply_credentials: bool,
    auth,
    wcl_client,
    region_runtime: _WCLRegionRuntime,
    window,
    watcher,
    current_screenshots_dir: Path,
    machine,
    decode_failed_callback: Callable[[str, str], None],
    signal_gate: _WatcherSignalGate,
    wow_exit_timer,
    quit_app: Callable[[], None],
    can_quit: Callable[[], bool],
    prepare_quit: Callable[[], bool] | None = None,
    live_snapshot_cache_writer: LiveSnapshotCacheWriter | None = None,
) -> _SettingsApplyResult:
    """Synchronous prepare + commit. Tests and simple callers use this; the
    live settings pipeline runs the same phases across worker/GUI (H3)."""
    prepared = _prepare_settings_apply(
        cfg=cfg,
        values=values,
        apply_credentials=apply_credentials,
    )
    return _commit_settings_apply(
        SettingsApplyCtx(
            app=app,
            prepared=prepared,
            values=values,
            auth=auth,
            wcl_client=wcl_client,
            region_runtime=region_runtime,
            window=window,
            watcher=watcher,
            current_screenshots_dir=current_screenshots_dir,
            machine=machine,
            decode_failed_callback=decode_failed_callback,
            signal_gate=signal_gate,
            wow_exit_timer=wow_exit_timer,
            quit_app=quit_app,
            can_quit=can_quit,
            prepare_quit=prepare_quit,
            live_snapshot_cache_writer=live_snapshot_cache_writer,
        )
    )


def _run_first_run_settings(
    cfg: Config,
    *,
    character_cache: CharacterCache | None = None,
    _work_runner: Callable[[Callable[[], None]], None] | None = None,
) -> bool:
    dialog = SettingsDialog(
        cfg,
        first_run=True,
        usage_client=getattr(QApplication.instance(), "_usage_client", None),
        credential_tester=lambda client_id, client_secret, region: (
            _test_wcl_credentials(
                cfg.cache_dir,
                client_id,
                client_secret,
                region,
            )
        ),
        open_logs=lambda: _open_log_dir(cfg.log_dir or user_log_dir()),
        clear_cache=lambda: _clear_cache_dir(cfg.cache_dir, character_cache),
    )
    dialog.setWindowIcon(_app_icon())
    _connect_release_notes_dialog_action(dialog)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    values = dialog.values()
    try:
        persisted_snapshot = _capture_persisted_config_snapshot(cfg)
    except (OSError, RuntimeError) as exc:
        log.warning("Could not snapshot first-run settings: %s", exc)
        QMessageBox.warning(
            None,
            "ApplicantScout settings",
            f"Settings were not changed because the previous config could not be read: {exc}",
        )
        return False

    def rollback_config() -> str:
        try:
            _restore_persisted_config_snapshot(persisted_snapshot)
        except Exception as exc:  # noqa: BLE001 - preserve the original failure too
            log.warning("Could not restore first-run config after failed apply: %s", exc)
            return f" The configuration rollback also failed: {exc}"
        return ""

    if QApplication.instance() is None:
        return _apply_first_run_post_accept_sync(
            cfg, values, rollback_config=rollback_config
        )
    return _apply_first_run_post_accept_responsive(
        dialog,
        cfg,
        values,
        rollback_config=rollback_config,
        _work_runner=_work_runner,
    )


def _apply_first_run_post_accept_sync(cfg: Config, values, *, rollback_config) -> bool:
    """Legacy fully-synchronous post-Accept apply (no event loop available)."""
    # WHY: a fresh checked default is not evidence that a startup shortcut existed.
    # Save before touching it; failed saves preserve its exact bytes or absence.
    try:
        _persist_settings_values(cfg, values)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not persist first-run settings: %s", exc)
        rollback_error = rollback_config()
        QMessageBox.warning(
            None,
            "ApplicantScout settings",
            f"Settings could not be saved: {exc}.{rollback_error}",
        )
        return False
    try:
        configure_wow_sync_startup(
            values.sync_with_wow,
            restore_windows_approval=values.sync_with_wow,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log.warning("Could not configure WoW lifecycle startup shortcut: %s", exc)
        if not values.sync_with_wow:
            QMessageBox.warning(
                None,
                "ApplicantScout settings",
                "Settings were saved, but the WoW startup shortcut could not be "
                f"updated: {exc}",
            )
            _stop_current_session_watcher_best_effort()
            return True
        rollback_error = rollback_config()
        outcome = rollback_error or " The previous configuration was restored."
        QMessageBox.warning(
            None,
            "ApplicantScout settings",
            "Settings could not be applied because the WoW startup shortcut could "
            f"not be updated: {exc}.{outcome}",
        )
        return False
    if values.sync_with_wow:
        try:
            start_wow_sync_watcher(check_existing=False)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            log.warning("Could not start WoW lifecycle watcher: %s", exc)
            QMessageBox.warning(
                None,
                "ApplicantScout settings",
                "Settings were saved, but the current-session WoW watcher "
                f"could not be started: {exc}",
            )
    else:
        _stop_current_session_watcher_best_effort()
    return True


def _apply_first_run_post_accept_responsive(
    dialog,
    cfg: Config,
    values,
    *,
    rollback_config,
    _work_runner: Callable[[Callable[[], None]], None] | None = None,
) -> bool:
    """Post-Accept apply with progress: persist async, privileged startup work
    through the existing _WowSyncStartupConfigurator worker (H2).

    The wizard stays modal; the GUI thread pumps events while workers run,
    so the dialog shows progress instead of freezing. Steps synchronize
    through threading events observed by event pumping (never through ad-hoc
    cross-thread signals while waiting); an injected runner (tests) may
    complete steps inline. A bounded wait keeps a stuck worker from hanging
    startup forever.
    """

    def _progress(text: str) -> None:
        setter = getattr(dialog, "set_status", None)
        if callable(setter):
            setter(text, busy=True)

    def _close_dialog() -> None:
        try:
            dialog.close()
        except Exception:  # noqa: BLE001 - best-effort teardown
            pass

    try:
        dialog.show()
    except Exception:  # noqa: BLE001 - exotic test doubles stay functional
        pass
    _progress("Saving settings…")

    step_done = threading.Event()
    save_errors: list[Exception] = []

    def _dispatch(worker: Callable[[], None]) -> None:
        if _work_runner is not None:
            _work_runner(worker)
            return
        try:
            thread = threading.Thread(
                target=worker,
                name="ApplicantScoutFirstRunApply",
                daemon=True,
            )
            thread.start()
        except Exception:  # noqa: BLE001 - thread launch failed; stay functional
            worker()

    def _fail_save(exc: Exception) -> bool:
        log.warning("Could not persist first-run settings: %s", exc)
        rollback_error = rollback_config()
        QMessageBox.warning(
            None,
            "ApplicantScout settings",
            f"Settings could not be saved: {exc}.{rollback_error}",
        )
        _close_dialog()
        return False

    def _configure_failed(exc: Exception) -> bool:
        log.warning("Could not configure WoW lifecycle startup shortcut: %s", exc)
        if not values.sync_with_wow:
            QMessageBox.warning(
                None,
                "ApplicantScout settings",
                "Settings were saved, but the WoW startup shortcut could not be "
                f"updated: {exc}",
            )
            _stop_current_session_watcher_best_effort()
            _close_dialog()
            return True
        rollback_error = rollback_config()
        resolution = rollback_error or " The previous configuration was restored."
        QMessageBox.warning(
            None,
            "ApplicantScout settings",
            "Settings could not be applied because the WoW startup shortcut could "
            f"not be updated: {exc}.{resolution}",
        )
        _close_dialog()
        return False

    def _watcher_failed(exc: Exception) -> bool:
        log.warning("Could not start WoW lifecycle watcher: %s", exc)
        QMessageBox.warning(
            None,
            "ApplicantScout settings",
            "Settings were saved, but the current-session WoW watcher "
            f"could not be started: {exc}",
        )
        _close_dialog()
        return True

    def _run_persist_step() -> None:
        # WHY: a fresh checked default is not evidence that a startup shortcut
        # existed. Save before touching it; failed saves preserve exact bytes.
        try:
            _persist_settings_values(cfg, values)
        except Exception as exc:  # noqa: BLE001 - GUI reports it
            save_errors.append(exc)
        finally:
            step_done.set()

    def _await_step() -> bool:
        if not _pump_until_first_run_step(
            step_done, _FIRST_RUN_APPLY_STEP_TIMEOUT_S
        ):
            log.error("First-run apply timed out waiting for background work.")
            _close_dialog()
            return False
        return True

    _dispatch(_run_persist_step)
    if not step_done.is_set() and not _await_step():
        return False
    if save_errors:
        return _fail_save(save_errors[0])

    _progress("Configuring WoW startup…")
    configure_done = threading.Event()
    configure_errors: list[Exception] = []

    def _first_run_configure(enabled: bool) -> None:
        # Preserve the legacy single-call semantics: approval restore is
        # part of configure_wow_sync_startup, not a separate step.
        try:
            configure_wow_sync_startup(
                enabled, restore_windows_approval=enabled
            )
        except (OSError, RuntimeError, subprocess.SubprocessError):
            raise
        except Exception as exc:  # noqa: BLE001 - worker boundary: report, never hang
            raise RuntimeError(str(exc)) from exc

    def _on_configure_ok() -> None:
        configure_done.set()

    def _on_configure_error(exc: Exception) -> None:
        configure_errors.append(exc)
        configure_done.set()

    try:
        configurator = _WowSyncStartupConfigurator(
            None,
            configure=_first_run_configure,
            enable_approval=lambda: None,
            runner=_work_runner,
        )
        configurator.request(
            values.sync_with_wow,
            on_success=_on_configure_ok,
            on_error=_on_configure_error,
        )
    except Exception as exc:  # noqa: BLE001 - GUI reports it, never hangs
        _close_dialog()
        return _configure_failed(exc)
    if not _pump_until_first_run_step(
        configure_done, _FIRST_RUN_APPLY_STEP_TIMEOUT_S
    ):
        log.error("First-run startup configuration timed out.")
        _close_dialog()
        return False
    if configure_errors:
        return _configure_failed(configure_errors[0])

    _progress("Starting WoW watcher…")
    watcher_done = threading.Event()
    watcher_errors: list[Exception] = []

    def _run_watcher_step() -> None:
        if not values.sync_with_wow:
            _stop_current_session_watcher_best_effort()
            watcher_done.set()
            return
        try:
            start_wow_sync_watcher(check_existing=False)
        except Exception as exc:  # noqa: BLE001 - GUI reports it
            watcher_errors.append(exc)
        finally:
            watcher_done.set()

    _dispatch(_run_watcher_step)
    if not _pump_until_first_run_step(
        watcher_done, _FIRST_RUN_APPLY_STEP_TIMEOUT_S
    ):
        log.error("First-run watcher start timed out.")
        _close_dialog()
        return False
    _close_dialog()
    if watcher_errors:
        return _watcher_failed(watcher_errors[0])
    return True


@dataclass(frozen=True)
class _StartupScreenshotsVerification:
    """Outcome of the (possibly background) screenshots-path probe (H1)."""

    kind: str  # "ok" | "repaired" | "warning" | "env_error"
    cfg: Config
    screenshots_dir: Path
    message: str | None = None
    config_generation: int | None = None


def _verify_startup_screenshots_dir(
    cfg: Config, screenshots_dir: Path,
    *, is_current: Callable[[], bool] | None = None,
) -> _StartupScreenshotsVerification:
    """Probe + moved-install discovery without any UI (H1 worker body).

    Same decision logic the synchronous startup path used to run inline;
    callers surface ``warning``/``env_error`` on the GUI thread.
    """
    with CONFIG_WRITE_LOCK:
        expected_source = cfg.config_source_path or saved_config_source(cfg.config_path)
        expected_generation = cfg.config_generation
        if expected_generation is None:
            expected_generation = config_write_generation()
    warning = run_bounded_screenshots_path_probe(screenshots_dir)
    if warning is None:
        return _StartupScreenshotsVerification("ok", cfg, screenshots_dir)
    if (
        cfg.screenshots_path is not None
        and screenshots_dir.name.casefold() == "screenshots"
        and screenshots_dir.parent.name.casefold() in WOW_CLIENT_ROOT_NAMES
        and not str(screenshots_dir).startswith("\\\\")
        and (
            "folder does not exist" in warning
            or "folder has no WoW install markers" in warning
        )
        and os.environ.get("APSCOUT_SCREENSHOTS_PATH") is None
    ):
        discovered = run_bounded_discovery(screenshots_dir)
        if (
            discovered is not None
            and discovered != screenshots_dir
            and run_bounded_screenshots_path_probe(discovered) is None
        ):
            with CONFIG_WRITE_LOCK:
                if is_current is not None and not is_current():
                    return _StartupScreenshotsVerification("ok", cfg, screenshots_dir)
                if not save_discovered_screenshots_path(
                    discovered, config_path=cfg.config_path, expected_path=cfg.screenshots_path,
                    expected_source=expected_source, expected_generation=expected_generation,
                ):
                    # A newer choice owns the path. Do not surface an obsolete
                    # repair or warning for the startup snapshot.
                    return _StartupScreenshotsVerification("ok", cfg, screenshots_dir)
                repair_generation = config_write_generation()
            log.info("Found moved WoW Screenshots folder: %s", discovered)
            return _StartupScreenshotsVerification(
                "repaired",
                replace(cfg, screenshots_path=discovered),
                discovered,
                config_generation=repair_generation,
            )
    if os.environ.get("APSCOUT_SCREENSHOTS_PATH") is not None:
        return _StartupScreenshotsVerification(
            "env_error", cfg, screenshots_dir, warning
        )
    return _StartupScreenshotsVerification(
        "warning", cfg, screenshots_dir, warning
    )


def _startup_env_override_message(warning: str) -> str:
    return (
        f"{warning}\n\n"
        "APSCOUT_SCREENSHOTS_PATH is set in the process environment. "
        "Correct or remove that environment override before saved "
        "settings can take effect."
    )


def _surface_startup_verification(
    outcome: _StartupScreenshotsVerification,
) -> None:
    """Show a background probe outcome on the GUI thread (H1 callback).

    The watcher keeps running on the trusted saved path for this session; a
    repaired moved install is already persisted and takes effect on restart.
    """
    if (
        outcome.config_generation is not None
        and (
            config_write_generation() != outcome.config_generation
            or os.environ.get("APSCOUT_SCREENSHOTS_PATH") is not None
        )
    ):
        return
    if outcome.kind == "ok":
        return
    if outcome.kind == "repaired":
        log.warning(
            "WoW Screenshots folder moved to %s; saved for the next start. "
            "This session keeps watching %s.",
            outcome.screenshots_dir,
            outcome.screenshots_dir,
        )
        QMessageBox.information(
            None,
            "ApplicantScout setup",
            f"Found moved WoW Screenshots folder:\n{outcome.screenshots_dir}\n\n"
            "It was saved and will be used after a restart.",
        )
        return
    message = outcome.message or ""
    if outcome.kind == "env_error":
        _show_config_error(_startup_env_override_message(message))
        return
    QMessageBox.warning(None, "ApplicantScout setup", message)


class _StartupScreenshotsVerificationRun:
    """One background probe run; its outcome surfaces exactly once (H1)."""

    def __init__(
        self,
        cfg: Config,
        screenshots_dir: Path,
    ) -> None:
        self._cfg = cfg
        self._screenshots_dir = screenshots_dir
        self._lock = threading.Lock()
        self._outcome: _StartupScreenshotsVerification | None = None
        self._surfaced = False
        self._cancelled = threading.Event()
        self._signals: _StartupVerificationSignals | None = None

    def start(self, signals: _StartupVerificationSignals) -> None:
        self._signals = signals
        signals.verified.connect(self._on_verified)
        _start_startup_background_thread(
            self._run,
            name="ApplicantScoutStartupPathVerify",
            on_start_error=lambda _exc: self._run_sync_fallback(),
        )

    def _run(self) -> None:
        if self._cancelled.is_set():
            return
        try:
            outcome = _verify_startup_screenshots_dir(
                self._cfg, self._screenshots_dir,
                is_current=lambda: not self._cancelled.is_set(),
            )
        except Exception as exc:  # noqa: BLE001 - surfacing boundary
            log.warning("Background screenshots path check failed: %s", exc)
            outcome = _StartupScreenshotsVerification(
                "warning",
                self._cfg,
                self._screenshots_dir,
                f"Screenshots folder warning: could not check path: {exc}",
            )
        with self._lock:
            if self._cancelled.is_set():
                return
            self._outcome = outcome
        signals = self._signals
        if signals is not None and not self._cancelled.is_set():
            try:
                signals.verified.emit(outcome)
            except RuntimeError:
                # Qt may destroy the signal owner after cancellation and
                # between the check above and emit. Live-owner errors remain.
                if not self._cancelled.is_set():
                    raise

    def _run_sync_fallback(self) -> None:
        # Thread launch failed: keep today's gating, on the GUI thread.
        self._run()
        self.surface()

    def _on_verified(self, _outcome: object) -> None:
        self.surface()

    def cancel(self) -> None:
        """Retire queued/background outcomes before application cleanup."""
        self._cancelled.set()
        with self._lock:
            self._surfaced = True

    def surface(self) -> bool:
        """Surface a ready outcome; safe from any thread, effective on GUI."""
        with self._lock:
            if self._surfaced or self._outcome is None:
                return False
            self._surfaced = True
            outcome = self._outcome
        _surface_startup_verification(outcome)
        return True


def _start_startup_screenshots_verification(
    cfg: Config,
    screenshots_dir: Path,
    signals: _StartupVerificationSignals,
) -> _StartupScreenshotsVerificationRun:
    run = _StartupScreenshotsVerificationRun(cfg, screenshots_dir)
    run.start(signals)
    return run


def _flush_startup_file_privatization() -> None:
    """Apply startup-deferred ACL mutations off the GUI thread (H3)."""
    set_startup_privatization_deferred(False)
    flushed = 0
    try:
        flushed = flush_deferred_privatization()
    except Exception:  # noqa: BLE001 - best-effort hardening boundary
        log.exception("Background file privatization failed.")
    pending = deferred_privatization_pending_count()
    if pending:
        log.warning(
            "Private-file protection remains unverified for %d path(s); retained for retry.",
            pending,
        )
    if flushed:
        log.info(
            "Applied deferred file privatization for %d path(s).",
            flushed,
        )


# --- Early-exit cleanup region: single pre-exec shutdown helper. ---
def _early_shutdown(
    *,
    control_server: Any | None = None,
    configurator: _WowSyncStartupConfigurator | None = None,
    runtime_owner: _RuntimeOwner | None = None,
    usage_client: UsageClient | None = None,
    flush_privatization: bool = True,
) -> None:
    """Release startup resources on pre-event-loop exits (duplicate/config).

    Closes control_server/configurator symmetrically on every early path.
    Best-effort and non-blocking: never joins daemon threads, never raises.
    """
    if usage_client is not None:
        try:
            usage_client.close()
        except Exception:  # noqa: BLE001 - early-exit hardening boundary
            log.exception("Could not close usage client during early shutdown.")
    # H3: same end state on early exit — harden anything recorded so far.
    set_startup_privatization_deferred(False)
    if flush_privatization:
        try:
            flush_deferred_privatization()
        except Exception:  # noqa: BLE001 - early-exit hardening boundary
            log.exception("Could not flush deferred file privatization.")
    if control_server is not None:
        try:
            close = getattr(control_server, "close", None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001 - early-exit hardening boundary
            log.exception("Could not release control server during early shutdown.")
    if runtime_owner is not None:
        try:
            runtime_owner.close()
        except Exception:  # noqa: BLE001 - early-exit hardening boundary
            log.exception("Could not release runtime ownership during early shutdown.")
    if configurator is not None:
        try:
            configurator.close()
        except Exception:  # noqa: BLE001 - early-exit hardening boundary
            log.exception("Could not close WoW startup configurator during early shutdown.")
# --- End early-exit cleanup region. ---


def _load_startup_config(
    *, verify_screenshots_path: bool = True
) -> tuple[Config, Path, bool] | None:
    startup_settings_shown = False
    try:
        cfg = load_config()
    except ConfigError as exc:
        # Startup error path: a corrupt config.env names its file and offers
        # recovery (Open folder / Reset to defaults) instead of a bare error.
        if not _show_corrupt_config_recovery(user_config_path(), str(exc)):
            return None
        try:
            cfg = load_config()
        except ConfigError as retry_exc:
            _show_config_error(str(retry_exc))
            return None
    while True:
        if not is_config_ready(cfg):
            if not _run_first_run_settings(cfg):
                return None
            startup_settings_shown = True
            try:
                cfg = load_config()
            except ConfigError as exc:
                _show_config_error(str(exc))
                return None
            continue
        screenshots_dir = screenshots_path_candidate(cfg)
        if not verify_screenshots_path:
            # H1 fast path: trust the saved path so the GUI thread never
            # blocks on probe/discovery subprocesses. Verification runs in a
            # background worker after the window/tray exist (see
            # _start_startup_screenshots_verification).
            return cfg, screenshots_dir, startup_settings_shown
        verification = _verify_startup_screenshots_dir(cfg, screenshots_dir)
        if verification.kind in ("ok", "repaired"):
            return (
                verification.cfg,
                verification.screenshots_dir,
                startup_settings_shown,
            )
        try:
            raise ConfigError(verification.message or "")
        except ConfigError as exc:
            if verification.kind == "env_error":
                _show_config_error(_startup_env_override_message(str(exc)))
                return None
            QMessageBox.warning(None, "ApplicantScout setup", str(exc))
            if not _run_first_run_settings(cfg):
                return None
            startup_settings_shown = True
            try:
                cfg = load_config()
            except ConfigError as load_exc:
                _show_config_error(str(load_exc))
                return None


def _run_cleanup_screenshots_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="applicant-scout cleanup-screenshots")
    parser.add_argument("screenshots_dir", nargs="?")
    parser.add_argument("--delete", action="store_true")
    parser.add_argument("--limit", type=positive_int_arg)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return system_exit_code(exc.code)

    if args.screenshots_dir:
        screenshots_dir = Path(args.screenshots_dir)
    else:
        try:
            screenshots_dir = resolve_screenshots_path(load_config())
        except ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 1

    try:
        summary = cleanup_appscout_screenshots(
            screenshots_dir,
            delete=args.delete,
            limit=args.limit,
        )
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(format_screenshot_cleanup_summary(summary, delete=args.delete))
    return screenshot_cleanup_exit_code(summary)


def _parse_main_verbose(args: list[str]) -> tuple[list[str], bool]:
    """Split the main-command ``--verbose`` flag without touching subcommands.

    Subcommand parsers (cleanup-screenshots, screenshot module) are untouched:
    this consumes only the top-level flag via a dedicated parser and returns
    the remaining args verbatim.
    """
    parser = argparse.ArgumentParser(prog="applicant-scout", add_help=False)
    parser.add_argument("--verbose", action="store_true")
    try:
        known, _unknown = parser.parse_known_args(args)
    except SystemExit:
        return list(args), False
    verbose = bool(getattr(known, "verbose", False))
    remaining = [arg for arg in args if arg != "--verbose"]
    return remaining, verbose


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == DISCOVER_WOW_ARG:
        return run_discovery_command(args[1]) if len(args) == 2 else 2
    if args and args[0] == SCREENSHOTS_PATH_PROBE_ARG:
        if len(args) != 3:
            return 2
        return run_screenshots_path_probe_command(args[1], args[2])
    args, verbose = _parse_main_verbose(list(args))
    logging_setup_warning = _setup_logging()
    if verbose:
        # Verbose keeps the default-quiet third-party loggers at INFO while
        # enabling DEBUG for first-party diagnostics (retained-state
        # tracebacks honour this via isEnabledFor(DEBUG)).
        logging.getLogger("applicant_scout").setLevel(logging.DEBUG)
        for _noisy_name in ("httpx", "httpcore", "watchdog"):
            logging.getLogger(_noisy_name).setLevel(logging.INFO)
    if args and args[0] == "cleanup-screenshots":
        if logging_setup_warning is not None:
            print(logging_setup_warning, file=sys.stderr)
        return _run_cleanup_screenshots_command(args[1:])
    if CONTROL_SHUTDOWN_ARG in args:
        return _shutdown_running_instance()
    args, wow_watch_mode, early_exit = _prepare_wow_watch_mode(args)
    if early_exit is not None:
        return early_exit
    duplicate_command = _duplicate_launch_command(args, wow_watch_mode=wow_watch_mode)
    duplicate_exit = _app_bootstrap.run_duplicate_probe(duplicate_command)
    if duplicate_exit is not None:
        return duplicate_exit
    app = _app_bootstrap.build_qapplication(args)
    if logging_setup_warning is not None:
        QMessageBox.warning(
            None,
            "ApplicantScout logging",
            logging_setup_warning,
        )
    settings_dialog: SettingsDialog | None = None
    window_ref: dict[str, OverlayWindow] = {}
    pending_update_version: str | None = None
    startup_update_prompt_pending = wow_watch_mode
    tray_controller: TrayController | None = None
    update_handoff_recovery: _UpdateHandoffRecoveryController | None = None
    watcher: ScreenshotWatcher | None = None
    startup_verification: _StartupScreenshotsVerificationRun | None = None
    live_snapshot_writer: LiveSnapshotCacheWriter | None = None
    active_update_control: UpdateDownloadControl | None = None
    # Latest progress of the live attempt (fix 5): forwarded to freshly
    # created dialogs so handoff-phase cancel state applies at setup.
    last_update_progress: UpdateProgress | None = None
    # H3: bounded quit-time wait for the async settings pipeline (assigned in
    # _show_settings once the dialog exists; also registered into the pipeline).
    settings_apply_drain: Callable[[], bool] | None = None

    # P1 bootstrap (pure moves, same order): runtime controllers first, then
    # the quit pipeline bound to main's mutable locals via getters.
    control_server: Any = None
    runtime_owner: _RuntimeOwner | None = None
    usage_client: UsageClient | None = None
    wow_sync_startup_configurator: _WowSyncStartupConfigurator | None = None
    # --- Startup try/finally region: control_server creation through dialog
    # setup. The finally releases usage_client, runtime_owner/control_server
    # and resets the privatization flag. It never blocks: no daemon joins,
    # no synchronous ACL flush (owned by the background thread); pre-exec
    # exits flush synchronously through _early_shutdown instead. ---
    try:
        _runtime = _app_bootstrap.build_runtime_controllers(app)
        wow_sync_startup_configurator = _runtime.wow_sync_startup_configurator
        show_settings_action = _runtime.show_settings_action
        update_quit_gate = _runtime.update_quit_gate
        watcher_signal_gate = _runtime.watcher_signal_gate
        update_signals = _runtime.update_signals

        _quit_pipeline = _app_bootstrap.make_quit_pipeline(
            app=app,
            update_quit_gate=update_quit_gate,
            watcher_signal_gate=watcher_signal_gate,
            get_settings_dialog=lambda: settings_dialog,
            get_window=lambda: window_ref.get("window"),
            get_watcher=lambda: watcher,
            get_active_update_control=lambda: active_update_control,
            get_tray_controller=lambda: tray_controller,
            get_update_handoff_recovery=lambda: update_handoff_recovery,
        )
        _check_updates_with_handoff = _quit_pipeline.__dict__[  # type: ignore[attr-defined]
            "check_updates_with_handoff"
        ]
        _flush_before_quit = _quit_pipeline.flush
        _quit_application = _quit_pipeline.quit_app
        _can_quit_application = _quit_pipeline.can_quit
        _can_control_quit_application = _quit_pipeline.can_control_quit
        _prepare_quit_application = _quit_pipeline.prepare_quit
        _prepare_control_quit_application = _quit_pipeline.prepare_control_quit
        _request_quit_application = _quit_pipeline.request_quit
        _show_update_quit_blocked = _quit_pipeline.__dict__[  # type: ignore[attr-defined]
            "show_update_quit_blocked"
        ]

        def _sync_settings_drain_into_pipeline() -> None:
            holder = _quit_pipeline.__dict__.get("settings_drain_holder")
            if isinstance(holder, dict):
                holder["drain"] = settings_apply_drain

        def _set_settings_apply_drain(drain: Callable[[], bool] | None) -> None:
            # Single setter for the quit-time settings drain: assign and sync
            # into the pipeline together so future rebinds cannot go stale.
            nonlocal settings_apply_drain
            settings_apply_drain = drain
            _sync_settings_drain_into_pipeline()

        def _cancel_update_download() -> bool:
            return active_update_control.cancel() if active_update_control is not None else False

        try:
            control_server = _create_control_server(
                app,
                quit_app=_quit_application,
                show_settings=show_settings_action.request,
                can_quit=_can_control_quit_application,
                prepare_quit=_prepare_control_quit_application,
                quit_blocked=_show_update_quit_blocked,
            )
        except _DuplicateInstanceFound:
            log.info(
                "ApplicantScout Companion is already running; exiting duplicate launch."
            )
            # Early-exit cleanup region: symmetric pre-exec release.
            _early_shutdown(configurator=wow_sync_startup_configurator)
            return 0
        except _ControlServerUnavailable as exc:
            log.error(
                "Could not establish single-instance ownership; refusing startup: %s",
                exc,
            )
            _early_shutdown(configurator=wow_sync_startup_configurator)
            return 1
        setattr(app, "_applicant_scout_control_server", control_server)
        log.info(
            "ApplicantScout Companion %s starting (pid=%d, packaged=%s, watch_wow=%s)",
            __version__,
            os.getpid(),
            bool(getattr(sys, "frozen", False)),
            wow_watch_mode,
        )
        runtime_owner = getattr(
            control_server,
            "_applicant_scout_runtime_owner",
            None,
        )

        # H3: from here on, Windows ACL mutations are recorded (chmod still
        # applies) and flushed from a background thread after the tray exists.
        # Same end state, ordered later. Earlier exits keep synchronous behavior.
        set_startup_privatization_deferred(True)
        usage_client = UsageClient(
            user_config_path().parent,
            __version__,
            test_installation=os.environ.get("APSCOUT_USAGE_TEST_INSTALLATION") == "1",
        )
        setattr(app, "_usage_client", usage_client)
        usage_about_to_quit = getattr(app, "aboutToQuit", None)
        if usage_about_to_quit is not None:
            usage_about_to_quit.connect(usage_client.close)
        # H1: trust the saved path so probe/discovery subprocesses never block the
        # GUI thread; verification runs in the background after first paint.
        loaded = _load_startup_config(verify_screenshots_path=False)
        if loaded is None:
            # Early-exit cleanup region: single helper, same end state.
            # Detach the usage client so the widened finally keeps single-close.
            _early_shutdown(
                control_server=control_server,
                configurator=wow_sync_startup_configurator,
                runtime_owner=(
                    runtime_owner if isinstance(runtime_owner, _RuntimeOwner) else None
                ),
                usage_client=usage_client,
            )
            usage_client = None
            return 1

        cfg, screenshots_dir, startup_settings_shown = loaded
        startup_verification_signals = _StartupVerificationSignals()
        startup_verification = _start_startup_screenshots_verification(
            cfg,
            screenshots_dir,
            startup_verification_signals,
        )
        setattr(
            app,
            "_applicant_scout_startup_verification",
            (startup_verification, startup_verification_signals),
        )
        usage_client.record("setup_completed")
        region = cfg.region or REGION_ID_TO_WCL.get(3, "EU")  # default EU
        region_runtime = _WCLRegionRuntime(region)
        log.info("Screenshots: %s", screenshots_dir)
        log.info("Region: %s (overridden by addon's VERSION snapshot if different)", region)
        log.info("Logs: %s", cfg.log_dir or user_log_dir())
        log.info("WCL metric preferences: %s", cfg.metric_preferences.cache_key())

        auth = WCLAuth(cfg.wcl_client_id, cfg.wcl_client_secret, cfg.cache_dir)
        cache = CharacterCache(
            cfg.cache_dir,
            ttl_seconds=cfg.cache_ttl_seconds,
            defer_saves=True,
        )
        live_snapshot_source_id = live_snapshot_source_identity(screenshots_dir)
        live_snapshot_writer = LiveSnapshotCacheWriter(
            cfg.cache_dir,
            source_id=live_snapshot_source_id,
            defer_saves=True,
        )
        wcl_client = WCLClient(
            auth,
            region=region_runtime.effective_region,
            metric_preferences=cfg.metric_preferences,
        )

        # Ctrl+C → graceful quit (Qt's C event loop swallows SIGINT by default;
        # the no-op timer wakes Python every 500 ms so signal handlers actually run)
        import signal as _signal

        _signal.signal(_signal.SIGINT, lambda *_: _request_quit_application())
        _ctrlc_timer = QTimer()
        _ctrlc_timer.start(500)
        _ctrlc_timer.timeout.connect(lambda: None)

        state = AppState()
        machine = StateMachine(
            state,
            rio_reader=_raiderio_reader_for_screenshots_path(
                screenshots_dir,
                cache_dir=cfg.cache_dir,
            ),
        )
        current_screenshots_dir = screenshots_dir
        wow_exit_timer: QTimer | None = None

        def _set_update_in_progress(
            in_progress: bool, *, generation: int | None = None
        ) -> int:
            """Gate + control/UI sync for one update attempt (fix 6: generations).

            Starters (in_progress=True) register a new attempt id and return it;
            finishers clear only when `generation` matches the latest starter, so
            a stale completion cannot drop a live attempt's lock and controls.
            `generation=None` on the finish path forces the clear (handoff
            recovery owns the attempt it armed; legacy/test completions use 0).
            Button/lock behavior is otherwise identical.
            """
            nonlocal active_update_control, last_update_progress
            if in_progress:
                already = update_quit_gate.update_in_progress
                attempt = update_quit_gate.begin_update_attempt()
                last_update_progress = None
                if not already:
                    control = UpdateDownloadControl(
                        lambda progress: update_signals.progressed.emit(control, progress)
                    )
                    active_update_control = control
            else:
                if generation:
                    if not update_quit_gate.finish_update_attempt(generation):
                        return generation
                else:
                    update_quit_gate.set_update_in_progress(False)
                active_update_control = None
                last_update_progress = None
                attempt = generation or 0
                if window is not None:
                    window.set_update_progress(None)
            if tray_controller is not None:
                tray_controller.set_update_available(pending_update_version)
                tray_controller.set_update_in_progress(in_progress)
            if settings_dialog is not None:
                settings_dialog.set_update_in_progress(in_progress)
            return attempt

        def _handle_update_progress(control: object, progress: object) -> None:
            nonlocal last_update_progress
            if control is not active_update_control or not update_quit_gate.update_in_progress:
                return
            if not isinstance(progress, UpdateProgress):
                return
            last_update_progress = progress
            if settings_dialog is not None:
                settings_dialog.set_update_progress(progress)
            if tray_controller is not None:
                tray_controller.set_update_progress(progress)
            if window is not None:
                window.set_update_progress(progress)

        update_signals.progressed.connect(_handle_update_progress)

        def _recover_update_handoff(message: str, retry_available: bool) -> None:
            nonlocal pending_update_version
            if not update_quit_gate.update_in_progress:
                return
            if not retry_available:
                pending_update_version = None
            # M4 (message text only, no behavior change): the updater keeps the
            # newest inactive installer as a rollback candidate but nothing
            # references it automatically. Tell the user where to roll back by
            # hand if the new version does not start.
            display_message = _update_handoff_rollback_message(message)
            _set_update_in_progress(False)
            if settings_dialog is not None:
                settings_dialog.set_update_available(pending_update_version)
                settings_dialog.set_status(display_message, error=True)
            if tray_controller is not None:
                tray_controller.set_update_available(pending_update_version)
                tray_controller.tray.showMessage(
                    "ApplicantScout update",
                    display_message,
                    QSystemTrayIcon.MessageIcon.Warning,
                    7000,
                )
            if window is not None:
                window.set_update_available(pending_update_version)
            if _should_schedule_prompt_recheck(message, retry_available):
                # One prompt re-check instead of waiting for the hourly timer.
                QTimer.singleShot(
                    UPDATE_CHECK_PROMPT_RECHECK_MS, _run_silent_update_check
                )

        def _handle_update_handoff_started(
            message: str, installer_launch: object | None
        ) -> None:
            if update_handoff_recovery is not None:
                total_bytes, staging_dir = install_progress_basis(installer_launch)
                control = active_update_control

                if (
                    control is not None
                    and total_bytes is not None
                    and staging_dir is not None
                ):
                    update_handoff_recovery.arm(
                        installer_launch,
                        on_install_progress=control.report,
                        install_estimator=InstallProgressEstimator(total_bytes),
                        install_staging_dir=staging_dir,
                    )
                else:
                    update_handoff_recovery.arm(installer_launch)
            if tray_controller is not None:
                tray_controller.tray.showMessage(
                    "ApplicantScout update",
                    message,
                    QSystemTrayIcon.MessageIcon.Information,
                    7000,
                )

        # One disk transaction owner survives dialog closure and reopening.
        settings_applier = _CoalescedSettingsApplier(
            app if isinstance(app, QObject) else None,
            current_cfg=lambda: cfg,
        )
        _set_settings_apply_drain(settings_applier.drain)

        def _show_settings() -> None:
            nonlocal auth
            nonlocal cfg
            nonlocal current_screenshots_dir
            nonlocal settings_dialog
            nonlocal watcher
            nonlocal wow_exit_timer
            if settings_dialog is not None:
                settings_dialog.show()
                settings_dialog.raise_()
                settings_dialog.activateWindow()
                return

            dialog = SettingsDialog(
                cfg,
                first_run=False,
                usage_client=usage_client,
                credential_tester=lambda client_id, client_secret, region: (
                    _test_wcl_credentials(
                        cfg.cache_dir,
                        client_id,
                        client_secret,
                        region,
                    )
                ),
                open_logs=lambda: _open_log_dir(cfg.log_dir or user_log_dir()),
                clear_cache=lambda: _clear_cache_dir(
                    cfg.cache_dir,
                    cache,
                    auth,
                    live_snapshot_writer=live_snapshot_writer,
                ),
                check_updates=_check_updates_with_handoff,
                cancel_update=_cancel_update_download,
                wow_startup_state=wow_sync_startup_state,
                hide_to_tray_on_close=tray_controller is not None,
                parent=window,
            )
            dialog.setWindowIcon(_app_icon())
            dialog.set_update_available(pending_update_version)
            _connect_release_notes_dialog_action(dialog)
            settings_dialog = dialog

            def _forget_dialog() -> None:
                nonlocal settings_dialog
                if settings_dialog is dialog:
                    settings_dialog = None

            def _request_startup_shortcut(enabled: bool) -> None:
                if settings_dialog is dialog:
                    dialog.set_wow_sync_repair_pending(True)
                # Narrowed for the type checker: closured main locals keep
                # their declared Optional type (set once before the dialog).
                assert wow_sync_startup_configurator is not None

                def _refresh_startup_status() -> None:
                    if settings_dialog is dialog:
                        dialog.set_wow_sync_repair_pending(False)
                        dialog.refresh_wow_sync_status()

                def _report_startup_shortcut_error(exc: Exception) -> None:
                    if settings_dialog is not dialog:
                        return
                    _refresh_startup_status()
                    dialog.set_status(
                        "Settings saved, but the WoW startup shortcut could "
                        f"not be updated: {exc}",
                        error=True,
                    )

                try:
                    wow_sync_startup_configurator.request(
                        enabled,
                        restore_windows_approval=enabled,
                        on_success=_refresh_startup_status,
                        on_error=_report_startup_shortcut_error,
                    )
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    _report_startup_shortcut_error(exc)

            def _repair_wow_startup() -> None:
                if cfg.sync_with_wow:
                    _request_startup_shortcut(True)

            def _apply_settings_values(values, *, apply_credentials: bool) -> None:
                # H3: snapshot values and return immediately; persist/apply runs in
                # the pipeline worker and commits coalesced on the GUI thread.
                settings_applier.submit(values, apply_credentials=apply_credentials)

            def _mark_apply_busy() -> None:
                if settings_dialog is dialog:
                    dialog.set_status("Saving...", busy=True)

            def _commit_apply_outcome(outcome: _SettingsApplyOutcome) -> None:
                nonlocal auth
                nonlocal cfg
                nonlocal current_screenshots_dir
                nonlocal watcher
                nonlocal wow_exit_timer
                values = outcome.values
                apply_credentials = outcome.apply_credentials
                dialog_active = settings_dialog is dialog
                if not outcome.ok or outcome.prepared is None:
                    exc = outcome.error
                    log.warning("Could not apply settings change: %s", exc)
                    if dialog_active:
                        dialog.report_values_apply_result(False)
                        dialog.set_status(f"Could not save/apply settings: {exc}", error=True)
                    return
                try:
                    result = _commit_settings_apply(
                        SettingsApplyCtx(
                            app=app,
                            prepared=outcome.prepared,
                            values=values,
                            auth=auth,
                            wcl_client=wcl_client,
                            region_runtime=region_runtime,
                            window=window,
                            watcher=watcher,
                            current_screenshots_dir=current_screenshots_dir,
                            machine=machine,
                            decode_failed_callback=_log_decode_failed,
                            signal_gate=watcher_signal_gate,
                            wow_exit_timer=wow_exit_timer,
                            quit_app=_request_quit_application,
                            can_quit=_can_quit_application,
                            prepare_quit=_prepare_quit_application,
                            live_snapshot_cache_writer=live_snapshot_writer,
                        )
                    )
                except (
                    ConfigError,
                    OSError,
                    RuntimeError,
                    subprocess.SubprocessError,
                ) as exc:
                    log.warning("Could not apply settings change: %s", exc)
                    if dialog_active:
                        dialog.report_values_apply_result(False)
                        dialog.set_status(f"Could not save/apply settings: {exc}", error=True)
                    return
                startup_shortcut_changed = cfg.sync_with_wow != result.cfg.sync_with_wow
                cfg = result.cfg
                auth = result.auth
                watcher = result.watcher
                current_screenshots_dir = result.current_screenshots_dir
                wow_exit_timer = result.wow_exit_timer
                if startup_shortcut_changed:
                    _request_startup_shortcut(cfg.sync_with_wow)
                if not dialog_active:
                    return
                dialog.report_values_apply_result(True)
                overrides = result.overrides
                path_warning = dialog.current_screenshots_warning()
                if apply_credentials:
                    status_text, status_error = _settings_wcl_test_success_status(
                        overrides,
                        path_warning=path_warning,
                    )
                    dialog.set_status(status_text, error=status_error)
                else:
                    status_text, status_error, status_warning = _settings_autosave_status(
                        overrides,
                        cfg,
                        path_warning=path_warning,
                    )
                    dialog.set_status(
                        status_text,
                        error=status_error,
                        warning=status_warning,
                    )
            settings_applier.configure(
                on_busy=_mark_apply_busy,
                on_ready=_commit_apply_outcome,
            )

            def _handle_values_changed(values) -> None:
                _apply_settings_values(values, apply_credentials=False)

            def _handle_credentials_validated(values) -> None:
                _apply_settings_values(values, apply_credentials=True)

            def _handle_dialog_update_completed() -> None:
                nonlocal pending_update_version
                pending_update_version = None
                if tray_controller is not None:
                    tray_controller.set_update_available(None)
                window.set_update_available(None)

            dialog.valuesChanged.connect(_handle_values_changed)
            dialog.wowSyncRepairRequested.connect(_repair_wow_startup)

            def _usage_consent_changed(enabled: bool) -> None:
                # Narrowed for the type checker: see _request_startup_shortcut.
                assert usage_client is not None
                if window.usage_activity is not None:
                    window.usage_activity.reset()
                if enabled:
                    usage_client.record("setup_completed")

            dialog.usageConsentChanged.connect(_usage_consent_changed)
            dialog.credentialsValidated.connect(_handle_credentials_validated)
            dialog.updateStarted.connect(window.flush_geometry)
            # Fix 6: the starter captures its attempt id; the finisher clears
            # only that same attempt, so a concurrent tray+dialog double-entry
            # cannot drop a live attempt's lock.
            dialog_attempt: dict[str, int] = {"generation": 0}

            def _dialog_update_started() -> None:
                dialog_attempt["generation"] = _set_update_in_progress(True)

            def _dialog_update_finished(_error: bool) -> None:
                _set_update_in_progress(False, generation=dialog_attempt["generation"])

            dialog.updateStarted.connect(_dialog_update_started)
            dialog.updateFinished.connect(_dialog_update_finished)
            dialog.updateCompleted.connect(_handle_dialog_update_completed)
            dialog.updateHandoffStarted.connect(_handle_update_handoff_started)
            dialog.quitRequested.connect(_request_quit_application)
            dialog.destroyed.connect(lambda *_args: _forget_dialog())
            # Fix 5: apply the live handoff phase synchronously at setup so a
            # dialog created during installing hides cancel (and shows status)
            # immediately instead of waiting for the next progress tick.
            dialog.set_update_in_progress(update_quit_gate.update_in_progress)
            if last_update_progress is not None:
                dialog.set_update_progress(last_update_progress)
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()

        window = OverlayWindow(
            state,
            wcl_client,
            cache,
            cfg.config_dir,
            metric_preferences=cfg.metric_preferences,
            show_settings=_show_settings,
            game_foreground_probe=is_wow_foreground,
            game_foreground_state_probe=foreground_state,
        )
        _validate_oauth_async(wcl_client)
        window.usage_activity = UsageActivity(usage_client)
        window_ref["window"] = window
        window.setWindowIcon(_app_icon())
        show_settings_action.set_callback(_show_settings)
        update_check_coordinator = _UpdateCheckCoordinator()
        update_handoff_recovery = _UpdateHandoffRecoveryController(
            app,
            on_recover=_recover_update_handoff,
        )
        def _run_update() -> None:
            if update_quit_gate.update_in_progress:
                return
            _show_settings()
            if not _flush_settings_before_update(settings_dialog):
                return
            window.flush_geometry()
            attempt = _set_update_in_progress(True)

            def _worker() -> None:
                try:
                    result = _check_updates_with_handoff()
                    completion = _update_completion_from_result(result)
                    update_signals.completed.emit(
                        replace(completion, generation=attempt)
                    )
                except Exception as exc:  # noqa: BLE001
                    update_signals.completed.emit(
                        _UpdateCompletion(
                            f"Update failed: {exc}", error=True, generation=attempt
                        )
                    )

            _start_daemon_thread(
                _worker,
                name="ApplicantScoutUpdater",
                on_start_error=lambda exc: update_signals.completed.emit(
                    _UpdateCompletion(
                        f"Update failed: {exc}", error=True, generation=attempt
                    )
                ),
            )

        def _handle_update_completed(completion: object) -> None:
            nonlocal pending_update_version
            if not isinstance(completion, _UpdateCompletion):
                log.warning("Ignored unexpected update completion payload: %r", completion)
                return
            if completion.cancelled:
                update_handoff_recovery.disarm()
                _set_update_in_progress(False, generation=completion.generation)
                if settings_dialog is not None:
                    settings_dialog.set_status(completion.message)
                return
            if completion.error:
                update_handoff_recovery.disarm()
                _set_update_in_progress(False, generation=completion.generation)
                _notify_update_failure(
                    window=window,
                    tray_controller=tray_controller,
                    settings_dialog=settings_dialog,
                    message=completion.message,
                )
                return
            if completion.installer_handoff:
                _handle_update_handoff_started(
                    completion.message,
                    completion.installer_launch,
                )
                return
            update_handoff_recovery.disarm()
            pending_update_version = None
            _set_update_in_progress(False, generation=completion.generation)
            if settings_dialog is not None:
                settings_dialog.set_update_available(None)
            if tray_controller is not None:
                tray_controller.set_update_available(None)
            if window is not None:
                window.set_update_available(None)
            if tray_controller is not None:
                tray_controller.tray.showMessage(
                    "ApplicantScout update",
                    completion.message,
                    QSystemTrayIcon.MessageIcon.Information,
                    7000,
                )

        def _run_silent_update_check() -> None:
            generation = update_check_coordinator.next_generation()

            def _worker() -> None:
                result = _safe_check_for_update(__version__)
                update_signals.checked.emit(generation, result)

            _start_daemon_thread(_worker, name="ApplicantScoutUpdateCheck")

        def _handle_update_checked(generation: int, result: object) -> None:
            nonlocal pending_update_version
            nonlocal startup_update_prompt_pending
            decision = _resolve_update_check_result(
                update_check_coordinator,
                generation,
                result,
                previous_pending_update_version=pending_update_version,
            )
            if not decision.is_current:
                return
            pending_update_version = decision.pending_update_version
            blocked_layout_reason = in_app_exe_update_blocked_reason()
            if blocked_layout_reason is not None and pending_update_version is not None:
                # Portable/dev: never advertise the installer handoff. Hide the
                # install affordance and explain the manual path instead of
                # letting the installer target DefaultDirName.
                pending_update_version = None
                if settings_dialog is not None:
                    set_status = getattr(settings_dialog, "set_status", None)
                    if callable(set_status):
                        set_status(blocked_layout_reason, error=True)
            if tray_controller is not None:
                tray_controller.set_update_available(pending_update_version)
            if window is not None:
                window.set_update_available(pending_update_version)
            if settings_dialog is not None:
                settings_dialog.set_update_available(pending_update_version)
                if update_quit_gate.update_in_progress:
                    settings_dialog.set_update_in_progress(True)
            if update_quit_gate.update_in_progress:
                startup_update_prompt_pending = False
                return
            if _should_show_wow_start_update_prompt(
                wow_watch_mode=wow_watch_mode,
                startup_update_prompt_pending=startup_update_prompt_pending,
                pending_update_version=pending_update_version,
            ):
                startup_update_prompt_pending = False
                if pending_update_version is not None:
                    _notify_background_update_available(
                        tray_controller=tray_controller,
                        settings_dialog=settings_dialog,
                        latest_version=pending_update_version,
                    )
                return
            startup_update_prompt_pending = False

        update_signals.checked.connect(_handle_update_checked)
        update_signals.completed.connect(_handle_update_completed)
        tray_controller = _create_tray_controller(
            app,
            icon=_app_icon(),
            window=window,
            show_settings=_show_settings,
            open_logs=lambda: _open_log_dir(cfg.log_dir or user_log_dir()),
            run_update=_run_update,
            quit_app=_request_quit_application,
        )
        if tray_controller is None:
            log.info("System tray indicator disabled.")
        # H3: window/tray exist — harden recorded paths off the GUI thread.
        _start_startup_background_thread(
            _flush_startup_file_privatization,
            name="ApplicantScoutACLPrivatize",
        )
        if cfg.sync_with_wow:
            wow_exit_timer = _start_wow_lifecycle_timer(
                app,
                has_seen_wow=wow_watch_mode,
                quit_app=_request_quit_application,
                can_quit=_can_quit_application,
                prepare_quit=_prepare_quit_application,
            )
            setattr(app, "_applicant_scout_wow_exit_timer", wow_exit_timer)
        update_timer = QTimer(app)
        update_timer.setInterval(UPDATE_CHECK_INTERVAL_MS)
        update_timer.timeout.connect(_run_silent_update_check)
        update_timer.start()
        setattr(app, "_applicant_scout_update_timer", update_timer)
        QTimer.singleShot(UPDATE_CHECK_INITIAL_MS, _run_silent_update_check)
        if _should_show_settings_on_start(
            args,
            startup_settings_shown=startup_settings_shown,
            wow_watch_mode=wow_watch_mode,
        ):
            QTimer.singleShot(0, _show_settings)

        # Wire state-machine signals → overlay slots (unchanged from chatlog pipeline —
        # OverlayWindow API is transport-agnostic)
        machine.applicantAdded.connect(window.on_applicant_added)
        machine.applicantUpdated.connect(window.on_applicant_updated)
        machine.applicantRemoved.connect(window.on_applicant_removed)
        machine.listingChanged.connect(window.on_listing_changed)
        machine.cleared.connect(window.on_cleared)
        machine.rosterChanged.connect(window.on_roster_changed)

        def _sync_region_to_wcl(region_id: int) -> None:
            old_region = wcl_client.region
            if region_runtime.set_live_region_id(region_id):
                log.info(
                    "Region updated from VERSION: %s -> %s",
                    old_region,
                    region_runtime.effective_region,
                )
                wcl_client.region = region_runtime.effective_region

        machine.versionUpdated.connect(_sync_region_to_wcl)

        def _log_decode_failed(path: str, reason: str) -> None:
            log.warning("decode failed for %s: %s", path, reason)

        if _restore_live_snapshot_cache(
            cfg.cache_dir,
            machine,
            window,
            expected_source_id=live_snapshot_source_id,
        ):
            log.info("Restored last live ApplicantScout snapshot; waiting for fresh QR.")

        # Start screenshot watcher: it scans recent backlog (last 60s of WoWScrnShot
        # files) on start and applies the most recent valid snapshot — handles the
        # "companion started mid-session" case. Then watches Screenshots/ folder
        # via watchdog Observer for new files.
        def _queue_screenshots_recovery(recovery_message: str) -> None:
            def _show_screenshots_recovery() -> None:
                _show_settings()
                if settings_dialog is not None:
                    settings_dialog.set_status(recovery_message, error=True)

            QTimer.singleShot(0, _show_screenshots_recovery)

        # H1: surface an already-finished background probe before the watcher
        # starts (non-blocking); later arrivals notify via the verified signal.
        startup_verification.surface()
        watcher = _start_initial_screenshot_watcher(
            screenshots_dir,
            machine,
            window,
            _log_decode_failed,
            cache_dir=cfg.cache_dir,
            signal_gate=watcher_signal_gate,
            live_snapshot_cache_writer=live_snapshot_writer,
            show_recovery=_queue_screenshots_recovery,
        )
        if watcher is not None:
            log.info("Ready. Overlay will appear when applicants are present.")

        # Narrowed for the type checker: assigned once from the runtime bundle.
        assert wow_sync_startup_configurator is not None
        try:
            return _run_application_event_loop(
                app,
                wow_sync_startup_configurator=wow_sync_startup_configurator,
                sync_with_wow=cfg.sync_with_wow,
                watcher_getter=lambda: watcher,
                window=window,
                cache=cache,
                live_snapshot_writer=live_snapshot_writer,
                wcl_client=wcl_client,
                runtime_owner=(
                    runtime_owner if isinstance(runtime_owner, _RuntimeOwner) else None
                ),
            )
        finally:
            # Detach after close: the widened finally must not close twice.
            if usage_client is not None:
                usage_client.close()
                usage_client = None
    finally:
        # Widened startup cleanup: usage_client close,
        # runtime_owner/control_server release, privatization flag reset.
        # Non-blocking by construction (_early_shutdown never raises).
        if startup_verification is not None:
            startup_verification.cancel()
        _early_shutdown(
            control_server=control_server,
            configurator=wow_sync_startup_configurator,
            runtime_owner=runtime_owner,
            usage_client=usage_client,
            flush_privatization=False,
        )


if __name__ == "__main__":
    sys.exit(main())
