from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
import json
import logging
from pathlib import Path
import re
import shutil
import threading
import time
from types import SimpleNamespace

import pytest

import applicant_scout.__main__ as main_mod
from applicant_scout import atomic_io
import applicant_scout.config as config_mod
import applicant_scout.live_snapshot_cache as live_snapshot_cache_mod
import applicant_scout.runtime_control as runtime_control_mod
import applicant_scout.screenshot as screenshot_mod
import applicant_scout.updater as updater_mod
from applicant_scout.live_snapshot_cache import (
    LIVE_SNAPSHOT_CACHE_FILENAME,
    LiveSnapshotCacheWriter,
    live_snapshot_source_identity,
    load_live_snapshot,
    save_live_snapshot,
)
from applicant_scout.screenshot import (
    DecodedLeaderKey,
    DecodedVersion,
    Snapshot,
)
from applicant_scout.state import AppState
import applicant_scout.wow_lifecycle as wow_lifecycle_mod
from applicant_scout.config import (
    Config,
    ConfigError,
    is_config_ready,
    load_config,
    resolve_screenshots_path,
    save_config_values,
    screenshots_path_health_warning,
    user_config_path,
)
from applicant_scout.metric_preferences import MetricPreferences
from support.snapshot_builders import _live_roster_member, _live_snapshot


def _apply_settings_change(*, cfg, values, apply_credentials, **runtime):
    """Run the production prepare and commit phases synchronously in tests."""
    prepared = main_mod._prepare_settings_apply(
        cfg=cfg, values=values, apply_credentials=apply_credentials,
    )
    return main_mod._commit_settings_apply(
        main_mod.SettingsApplyCtx(prepared=prepared, values=values, **runtime)
    )


class FakeSignal:
    def __init__(self) -> None:
        self._callbacks: list[Callable[..., object]] = []

    def connect(self, callback: Callable[..., object]) -> None:
        self._callbacks.append(callback)

    def emit(self, *args: object) -> None:
        for callback in list(self._callbacks):
            callback(*args)


class FakeMachine:
    def __init__(self) -> None:
        self.snapshots: list[object] = []

    def apply_snapshot(self, snap: object) -> None:
        self.snapshots.append(snap)


@pytest.fixture
def immediate_snapshot_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    # These signal-gate tests use synchronous fakes; Qt's session application
    # may already exist when another test module runs first.
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", lambda callback: callback())


class _LifecycleTimer:
    def __init__(
        self,
        _parent: object,
        callbacks: list[Callable[[], None]],
    ) -> None:
        self.timeout = SimpleNamespace(connect=callbacks.append)

    def setInterval(self, _interval: int) -> None:
        pass

    def start(self) -> None:
        pass


def _lifecycle_timer_factory(
    callbacks: list[Callable[[], None]],
) -> Callable[[object], _LifecycleTimer]:
    return lambda parent: _LifecycleTimer(parent, callbacks)


def _cfg(
    tmp_path: Path,
    *,
    chatlog_path: Path | None = None,
    screenshots_path: Path | None = None,
) -> Config:
    return Config(
        wcl_client_id="client",
        wcl_client_secret="secret",
        chatlog_path=chatlog_path
        or tmp_path / "World of Warcraft" / "_retail_" / "Logs" / "WoWChatLog.txt",
        region="EU",
        cache_dir=tmp_path / "cache",
        config_dir=tmp_path / "config",
        screenshots_path=screenshots_path,
        config_path=tmp_path / "config" / "config.env",
    )


def _clean_load_config_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("WCL_CLIENT_ID", "client")
    monkeypatch.setenv("WCL_CLIENT_SECRET", "secret")
    monkeypatch.delenv("APSCOUT_CHATLOG_PATH", raising=False)
    monkeypatch.delenv("APSCOUT_SCREENSHOTS_PATH", raising=False)
    monkeypatch.delenv("APSCOUT_REGION", raising=False)
    monkeypatch.delenv("APSCOUT_CACHE_TTL_SECONDS", raising=False)
    monkeypatch.delenv("APSCOUT_FETCH_MPLUS", raising=False)
    monkeypatch.delenv("APSCOUT_FETCH_RAID_NORMAL", raising=False)
    monkeypatch.delenv("APSCOUT_FETCH_RAID_HEROIC", raising=False)
    monkeypatch.delenv("APSCOUT_FETCH_RAID_MYTHIC", raising=False)
    monkeypatch.delenv("APSCOUT_SYNC_WITH_WOW", raising=False)


def _fake_config_source_checkout(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    module_dir = root / "src" / "applicant_scout"
    module_dir.mkdir(parents=True, exist_ok=True)
    config_file = module_dir / "config.py"
    config_file.write_text("# source marker\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "applicant-scout-companion"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "__file__", str(config_file))
    return root


def test_validate_oauth_async_snapshots_before_daemon_worker_start(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[object] = []
    validation = object()
    client = SimpleNamespace(
        begin_auth_validation=lambda: calls.append("begin") or validation,
        run_auth_validation=lambda value: calls.append(("run", value)),
    )

    class _ImmediateThread:
        def __init__(self, *, target, name, daemon):
            self.target = target
            self.name = name
            self.daemon = daemon

        def start(self):
            calls.append("start")
            self.target()

    monkeypatch.setattr(main_mod.threading, "Thread", _ImmediateThread)

    worker = main_mod._validate_oauth_async(client)

    assert worker is not None
    assert worker.name == "WCLAuthValidator"
    assert worker.daemon is True
    assert calls == ["begin", "start", ("run", validation)]


def test_validate_oauth_async_does_not_launch_after_client_close(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        main_mod.threading,
        "Thread",
        lambda **_kwargs: pytest.fail("worker must not be constructed"),
    )

    assert (
        main_mod._validate_oauth_async(
            SimpleNamespace(begin_auth_validation=lambda: None)
        )
        is None
    )


def test_validate_oauth_async_cancels_validation_when_worker_start_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[object] = []
    validation = object()
    client = SimpleNamespace(
        begin_auth_validation=lambda: calls.append("begin") or validation,
        run_auth_validation=lambda value: calls.append(("run", value)),
        cancel_auth_validation=lambda value: calls.append(("cancel", value)),
    )

    class _StartFailThread:
        def __init__(self, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("thread start failed")

    monkeypatch.setattr(main_mod.threading, "Thread", _StartFailThread)

    assert main_mod._validate_oauth_async(client) is None
    assert calls == ["begin", ("cancel", validation)]


def _retail_root(tmp_path: Path) -> Path:
    return tmp_path / "World of Warcraft" / "_retail_"


def _valid_screenshots_dir(tmp_path: Path) -> Path:
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    screenshots = root / "Screenshots"
    screenshots.mkdir()
    return screenshots


@contextmanager
def _isolated_root_logging() -> Iterator[logging.Logger]:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_disabled = root.disabled
    original_filters = list(root.filters)
    original_handler_ids = {id(handler) for handler in original_handlers}
    for handler in original_handlers:
        root.removeHandler(handler)
    try:
        yield root
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            if id(handler) not in original_handler_ids:
                handler.close()
        for handler in original_handlers:
            root.addHandler(handler)
        root.setLevel(original_level)
        root.disabled = original_disabled
        root.filters[:] = original_filters


def _stub_setup_logging(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[str] | None = None,
) -> None:
    def fake_setup_logging() -> None:
        if calls is not None:
            calls.append("logging")

    monkeypatch.setattr(main_mod, "_setup_logging", fake_setup_logging)


def _stub_runtime_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        main_mod,
        "_acquire_runtime_owner",
        lambda: SimpleNamespace(close=lambda: None),
    )


def _log_record(message: str) -> logging.LogRecord:
    return logging.LogRecord("test", logging.INFO, __file__, 1, message, (), None)


def test_isolated_root_logging_restores_root_state() -> None:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_disabled = root.disabled
    original_filters = list(root.filters)
    sentinel_filter = logging.Filter("sentinel")

    root.setLevel(logging.ERROR)
    root.disabled = True
    root.addFilter(sentinel_filter)
    try:
        with _isolated_root_logging():
            root.setLevel(logging.INFO)
            root.disabled = False
            root.filters.clear()

        assert list(root.handlers) == original_handlers
        assert root.level == logging.ERROR
        assert root.disabled is True
        assert list(root.filters) == original_filters + [sentinel_filter]
    finally:
        root.handlers[:] = original_handlers
        root.setLevel(original_level)
        root.disabled = original_disabled
        root.filters[:] = original_filters


def _assert_emit_survives_locked_rollover(
    handler: logging.Handler,
    log_path: Path,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    handle_errors: list[logging.LogRecord] = []
    original_handle_error = handler.handleError

    def record_handle_error(record: logging.LogRecord) -> None:
        handle_errors.append(record)
        original_handle_error(record)

    monkeypatch.setattr(handler, "handleError", record_handle_error)

    handler.emit(_log_record(message))
    handler.flush()

    captured = capsys.readouterr()
    assert handle_errors == []
    assert "--- Logging error ---" not in captured.err
    assert message in log_path.read_text(encoding="utf-8")
    assert getattr(handler, "stream", None) is not None


def test_wcl_region_runtime_uses_fallback_until_live_region_known():
    runtime = main_mod._WCLRegionRuntime("EU")

    assert runtime.effective_region == "EU"
    assert runtime.set_fallback("US") is True
    assert runtime.effective_region == "US"


def test_wcl_region_runtime_live_region_overrides_fallback_changes():
    runtime = main_mod._WCLRegionRuntime("EU")

    assert runtime.set_live_region_id(1) is True
    assert runtime.effective_region == "US"
    assert runtime.set_fallback("KR") is False
    assert runtime.effective_region == "US"


def test_wcl_region_runtime_unknown_live_region_does_not_override():
    runtime = main_mod._WCLRegionRuntime("EU")

    assert runtime.set_live_region_id(99) is False
    assert runtime.effective_region == "EU"
    assert runtime.set_fallback("TW") is True
    assert runtime.effective_region == "TW"


def test_release_notes_loader_prefers_frozen_app_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    app_dir = tmp_path / "ApplicantScout"
    app_dir.mkdir()
    notes = app_dir / "RELEASE_NOTES.md"
    notes.write_text("# Packaged notes\n", encoding="utf-8")
    monkeypatch.setattr(main_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main_mod.sys, "executable", str(app_dir / "ApplicantScout.exe"))
    monkeypatch.delattr(main_mod.sys, "_MEIPASS", raising=False)

    assert main_mod._load_release_notes_text() == "# Packaged notes\n"


def test_release_notes_loader_falls_back_to_source_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = tmp_path / "repo"
    module_dir = root / "src" / "applicant_scout"
    module_dir.mkdir(parents=True)
    notes = root / "RELEASE_NOTES.md"
    notes.write_text("# Source notes\n", encoding="utf-8")
    monkeypatch.setattr(main_mod, "__file__", str(module_dir / "__main__.py"))
    monkeypatch.delattr(main_mod.sys, "frozen", raising=False)
    monkeypatch.delattr(main_mod.sys, "_MEIPASS", raising=False)

    assert main_mod._load_release_notes_text() == "# Source notes\n"


def test_release_notes_loader_skips_non_utf8_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    app_dir = tmp_path / "ApplicantScout"
    app_dir.mkdir()
    (app_dir / "RELEASE_NOTES.md").write_bytes(b"\xff\xfe\x00")
    root = tmp_path / "repo"
    module_dir = root / "src" / "applicant_scout"
    module_dir.mkdir(parents=True)
    (root / "RELEASE_NOTES.md").write_text("# Source notes\n", encoding="utf-8")
    monkeypatch.setattr(main_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main_mod.sys, "executable", str(app_dir / "ApplicantScout.exe"))
    monkeypatch.setattr(main_mod, "__file__", str(module_dir / "__main__.py"))
    monkeypatch.delattr(main_mod.sys, "_MEIPASS", raising=False)

    assert main_mod._load_release_notes_text() == "# Source notes\n"


def test_setup_logging_applies_private_mode_to_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    calls: list[Path] = []
    monkeypatch.setattr(
        main_mod,
        "apply_private_file_mode",
        lambda path: calls.append(Path(path)) or True,
    )
    with _isolated_root_logging():
        main_mod._setup_logging(tmp_path)

    assert tmp_path / "applicant-scout.log" in calls


def test_setup_logging_records_full_local_date_for_cross_day_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(main_mod, "apply_private_directory_mode", lambda _path: True)
    monkeypatch.setattr(main_mod, "apply_private_file_mode", lambda _path: True)

    with _isolated_root_logging() as root:
        main_mod._setup_logging(tmp_path)
        handler = next(
            item
            for item in root.handlers
            if isinstance(item, main_mod._PrivateRotatingFileHandler)
        )
        rendered = handler.format(_log_record("session marker"))

    assert re.match(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} test INFO: session marker$",
        rendered,
    )


def test_setup_logging_applies_private_mode_to_log_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    calls: list[Path] = []
    monkeypatch.setattr(
        main_mod,
        "apply_private_directory_mode",
        lambda path: calls.append(Path(path)) or True,
    )
    with _isolated_root_logging():
        main_mod._setup_logging(tmp_path)

    assert tmp_path in calls


def test_setup_logging_refuses_insecure_log_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(
        main_mod,
        "apply_private_directory_mode",
        lambda _path: False,
    )
    monkeypatch.setattr(
        main_mod,
        "_PrivateRotatingFileHandler",
        lambda *_args, **_kwargs: pytest.fail(
            "file handler must not open in an insecure directory"
        ),
    )

    with _isolated_root_logging():
        warning = main_mod._setup_logging(tmp_path)

    assert warning is not None
    assert "private file log" in warning
    assert "WCL_CLIENT_SECRET" not in warning


def test_setup_logging_uses_recovery_dir_when_default_log_acl_is_inaccessible(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    primary = tmp_path / "logs"
    recovery = tmp_path / "logs-recovered"
    monkeypatch.setattr(
        main_mod,
        "user_log_dir_candidates",
        lambda: (primary, recovery),
    )
    monkeypatch.setattr(
        main_mod,
        "apply_private_directory_mode",
        lambda path: Path(path) == recovery,
    )
    monkeypatch.setattr(main_mod, "apply_private_file_mode", lambda _path: True)

    with _isolated_root_logging() as root:
        warning = main_mod._setup_logging()
        file_handlers = [
            handler
            for handler in root.handlers
            if isinstance(handler, main_mod._PrivateRotatingFileHandler)
        ]

    assert warning is None
    assert len(file_handlers) == 1
    assert Path(file_handlers[0].baseFilename).parent == recovery


def test_setup_logging_closes_handler_when_log_file_acl_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(
        main_mod,
        "apply_private_directory_mode",
        lambda _path: True,
    )
    monkeypatch.setattr(
        main_mod,
        "apply_private_file_mode",
        lambda _path: False,
    )
    log_path = tmp_path / "applicant-scout.log"

    with _isolated_root_logging() as root:
        warning = main_mod._setup_logging(tmp_path)
        assert not any(
            isinstance(handler, main_mod._PrivateRotatingFileHandler)
            for handler in root.handlers
        )

    assert warning is not None
    log_path.unlink()


def test_private_rotating_file_handler_applies_private_mode_to_rollover_backups(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    calls: list[Path] = []
    monkeypatch.setattr(
        main_mod,
        "apply_private_file_mode",
        lambda path: calls.append(Path(path)) or True,
    )
    log_path = tmp_path / "applicant-scout.log"
    handler = main_mod._PrivateRotatingFileHandler(
        log_path,
        maxBytes=1,
        backupCount=1,
        encoding="utf-8",
    )
    try:
        record = logging.LogRecord("test", logging.INFO, __file__, 1, "abcd", (), None)
        handler.emit(record)
        handler.emit(record)
    finally:
        handler.close()

    assert log_path in calls
    assert tmp_path / "applicant-scout.log.1" in calls


def test_private_rotating_file_handler_disables_writes_after_rollover_acl_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    log_path = tmp_path / "applicant-scout.log"
    acl_results = iter((True, False, True))
    monkeypatch.setattr(
        main_mod,
        "apply_private_file_mode",
        lambda _path: next(acl_results),
    )
    handler = main_mod._PrivateRotatingFileHandler(
        log_path,
        maxBytes=1,
        backupCount=1,
        encoding="utf-8",
    )
    try:
        handler.emit(_log_record("must-not-be-written"))
        handler.emit(_log_record("must-not-reopen-log"))
    finally:
        handler.close()

    captured = capsys.readouterr()
    assert "disabled private file logging" in captured.err
    assert "must-not-be-written" not in captured.err
    assert "must-not-reopen-log" not in captured.err
    assert "must-not-be-written" not in log_path.read_text(encoding="utf-8")
    assert "must-not-reopen-log" not in log_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "case_name",
    [
        "base-rotate",
        "backup-shift",
        "backup-remove",
    ],
)
def test_private_rotating_file_handler_tolerates_locked_rollover_targets(
    case_name: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    log_path = tmp_path / "applicant-scout.log"
    log_path.write_text("seed\n", encoding="utf-8")
    backup_count = 2
    if case_name in {"backup-shift", "backup-remove"}:
        (tmp_path / "applicant-scout.log.1").write_text("old1\n", encoding="utf-8")
    if case_name == "backup-remove":
        (tmp_path / "applicant-scout.log.2").write_text("old2\n", encoding="utf-8")

    handler = main_mod._PrivateRotatingFileHandler(
        log_path,
        maxBytes=1,
        backupCount=backup_count,
        encoding="utf-8",
    )
    rollover_attempts: list[tuple[str, str]] = []
    remove_attempts: list[str] = []
    original_rename = main_mod.os.rename
    original_remove = main_mod.os.remove

    def locked_rename(source: str, dest: str) -> None:
        source_name = Path(source).name
        dest_name = Path(dest).name
        rollover_attempts.append((source_name, dest_name))
        if case_name == "base-rotate" and source_name == "applicant-scout.log":
            raise PermissionError("locked base log")
        if (
            case_name == "backup-shift"
            and source_name == "applicant-scout.log.1"
            and dest_name == "applicant-scout.log.2"
        ):
            raise PermissionError("locked backup shift")
        original_rename(source, dest)

    def locked_remove(path: str) -> None:
        path_name = Path(path).name
        remove_attempts.append(path_name)
        if case_name == "backup-remove" and path_name == "applicant-scout.log.2":
            raise PermissionError("locked backup target")
        original_remove(path)

    monkeypatch.setattr(main_mod.os, "rename", locked_rename)
    monkeypatch.setattr(main_mod.os, "remove", locked_remove)

    try:
        _assert_emit_survives_locked_rollover(
            handler,
            log_path,
            f"after-{case_name}",
            monkeypatch,
            capsys,
        )
    finally:
        handler.close()

    if case_name == "backup-remove":
        assert remove_attempts == ["applicant-scout.log.2"]
    else:
        assert rollover_attempts


def test_private_rotating_file_handler_retries_locked_rollover_without_losing_records(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    log_path = tmp_path / "applicant-scout.log"
    log_path.write_text("seed\n", encoding="utf-8")
    handler = main_mod._PrivateRotatingFileHandler(
        log_path,
        maxBytes=1,
        backupCount=1,
        encoding="utf-8",
    )
    rollover_attempts: list[tuple[str, str]] = []

    def locked_rename(source: str, dest: str) -> None:
        rollover_attempts.append((Path(source).name, Path(dest).name))
        raise PermissionError("locked base log")

    monkeypatch.setattr(main_mod.os, "rename", locked_rename)
    handle_errors: list[logging.LogRecord] = []
    original_handle_error = handler.handleError

    def record_handle_error(record: logging.LogRecord) -> None:
        handle_errors.append(record)
        original_handle_error(record)

    monkeypatch.setattr(handler, "handleError", record_handle_error)

    try:
        for message in ("one", "two", "three"):
            handler.emit(_log_record(message))
        handler.flush()
    finally:
        handler.close()

    captured = capsys.readouterr()
    assert handle_errors == []
    assert "--- Logging error ---" not in captured.err
    assert rollover_attempts == [
        ("applicant-scout.log", "applicant-scout.log.1"),
        ("applicant-scout.log", "applicant-scout.log.1"),
        ("applicant-scout.log", "applicant-scout.log.1"),
    ]
    text = log_path.read_text(encoding="utf-8")
    assert "one" in text
    assert "two" in text
    assert "three" in text


def test_private_rotating_file_handler_delay_mode_survives_locked_rollover(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    log_path = tmp_path / "applicant-scout.log"
    log_path.write_text("seed\n", encoding="utf-8")
    handler = main_mod._PrivateRotatingFileHandler(
        log_path,
        maxBytes=1,
        backupCount=1,
        encoding="utf-8",
        delay=True,
    )

    def locked_rename(_source: str, _dest: str) -> None:
        raise PermissionError("locked base log")

    monkeypatch.setattr(main_mod.os, "rename", locked_rename)

    try:
        _assert_emit_survives_locked_rollover(
            handler,
            log_path,
            "after-delay-lock",
            monkeypatch,
            capsys,
        )
    finally:
        handler.close()


def test_private_rotating_file_handler_reports_non_permission_rollover_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    log_path = tmp_path / "applicant-scout.log"
    log_path.write_text("seed\n", encoding="utf-8")
    handler = main_mod._PrivateRotatingFileHandler(
        log_path,
        maxBytes=1,
        backupCount=1,
        encoding="utf-8",
    )
    handle_errors: list[logging.LogRecord] = []

    def broken_rename(_source: str, _dest: str) -> None:
        raise OSError("disk full")

    def record_handle_error(record: logging.LogRecord) -> None:
        handle_errors.append(record)

    monkeypatch.setattr(main_mod.os, "rename", broken_rename)
    monkeypatch.setattr(handler, "handleError", record_handle_error)

    try:
        handler.emit(_log_record("not-written"))
    finally:
        handler.close()

    assert handle_errors
    assert "not-written" not in log_path.read_text(encoding="utf-8")


def test_setup_logging_closes_replaced_handlers(tmp_path: Path):
    class DummyHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.closed_by_setup = False

        def close(self) -> None:
            self.closed_by_setup = True
            super().close()

    with _isolated_root_logging() as root:
        dummy = DummyHandler()
        root.addHandler(dummy)
        main_mod._setup_logging(tmp_path)

    assert dummy.closed_by_setup is True


def test_show_release_notes_dialog_uses_loaded_notes(
    monkeypatch: pytest.MonkeyPatch,
):
    created: list[tuple[str, object]] = []
    shown: list[bool] = []

    class FakeDialog:
        def __init__(self, text: str, parent=None, **_kwargs) -> None:
            created.append((text, parent))

        def show(self) -> None:
            shown.append(True)

        def raise_(self) -> None:
            pass

        def activateWindow(self) -> None:
            pass

    parent = object()
    monkeypatch.setattr(main_mod, "_RELEASE_NOTES_TEXT_CACHE", None)
    monkeypatch.setattr(main_mod, "_load_release_notes_text", lambda: "# Notes")
    monkeypatch.setattr(main_mod, "ReleaseNotesDialog", FakeDialog)

    main_mod._show_release_notes_dialog(parent)

    assert created == [("# Notes", parent)]
    assert shown == [True]


def test_show_release_notes_dialog_warns_when_notes_are_not_utf8(
    monkeypatch: pytest.MonkeyPatch,
):
    warnings: list[tuple[object, str, str]] = []

    def fake_warning(parent, title: str, text: str) -> None:
        warnings.append((parent, title, text))

    parent = object()
    monkeypatch.setattr(main_mod, "_RELEASE_NOTES_TEXT_CACHE", None)
    monkeypatch.setattr(
        main_mod,
        "_load_release_notes_text",
        lambda: (_ for _ in ()).throw(
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        ),
    )
    monkeypatch.setattr(main_mod.QMessageBox, "warning", fake_warning)

    main_mod._show_release_notes_dialog(parent)

    assert warnings
    assert warnings[0][0] is parent
    assert warnings[0][1] == "ApplicantScout changelog"
    assert "Could not open changelog" in warnings[0][2]


def test_explicit_nonexistent_screenshots_override_returns_path(tmp_path: Path):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    explicit = root / "Screenshots"

    result = resolve_screenshots_path(_cfg(tmp_path, screenshots_path=explicit))

    assert result == explicit
    assert not explicit.exists()


@pytest.mark.parametrize("client_name", ["_ptr_", "_xptr_"])
def test_explicit_ptr_screenshots_uses_selected_client(
    tmp_path: Path, client_name: str,
):
    client_root = tmp_path / "World of Warcraft" / client_name
    (client_root / "Interface" / "AddOns").mkdir(parents=True)
    selected = client_root / "Screenshots"

    assert resolve_screenshots_path(_cfg(tmp_path, screenshots_path=selected)) == selected
    assert screenshots_path_health_warning(selected) is None
    assert not selected.exists()


@pytest.mark.parametrize("client_name", ["_ptr_", "_xptr_"])
def test_ptr_chatlog_infers_same_client_screenshots_from_wowt_marker(
    tmp_path: Path, client_name: str,
):
    client_root = tmp_path / "World of Warcraft" / client_name
    (client_root / "WowT.exe").parent.mkdir(parents=True)
    (client_root / "WowT.exe").touch()

    assert resolve_screenshots_path(
        _cfg(tmp_path, chatlog_path=client_root / "Logs" / "WoWChatLog.txt")
    ) == client_root / "Screenshots"


def test_explicit_suspicious_screenshots_override_raises_without_creating_path(
    tmp_path: Path,
):
    explicit = tmp_path / "not-wow" / "Shots"

    with pytest.raises(ConfigError, match="Screenshots folder warning"):
        resolve_screenshots_path(_cfg(tmp_path, screenshots_path=explicit))

    assert not explicit.exists()


def test_explicit_nested_screenshots_override_raises_without_creating_path(
    tmp_path: Path,
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    explicit = root / "Interface" / "AddOns" / "SomeAddon" / "Screenshots"

    with pytest.raises(ConfigError, match="Screenshots folder warning"):
        resolve_screenshots_path(_cfg(tmp_path, screenshots_path=explicit))

    assert not explicit.exists()


def test_explicit_existing_file_screenshots_override_raises(tmp_path: Path):
    explicit_file = tmp_path / "not-a-folder"
    explicit_file.write_text("x", encoding="utf-8")

    with pytest.raises(ConfigError, match="points to a file"):
        resolve_screenshots_path(_cfg(tmp_path, screenshots_path=explicit_file))


def test_screenshots_path_warning_accepts_valid_retail_screenshots(tmp_path: Path):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)

    warning = screenshots_path_health_warning(root / "Screenshots")

    assert warning is None


def test_screenshots_path_warning_flags_non_screenshots_folder(tmp_path: Path):
    warning = screenshots_path_health_warning(
        tmp_path / "World of Warcraft" / "_retail_" / "Shots"
    )

    assert warning is not None
    assert "Screenshots" in warning


def test_screenshots_path_warning_flags_nested_screenshots_under_retail_root(
    tmp_path: Path,
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    warning = screenshots_path_health_warning(
        root / "Interface" / "AddOns" / "SomeAddon" / "Screenshots"
    )

    assert warning is not None
    assert "_retail_" in warning


def test_screenshots_path_warning_flags_path_outside_retail_root(tmp_path: Path):
    warning = screenshots_path_health_warning(tmp_path / "Screenshots")

    assert warning is not None
    assert "_retail_" in warning


def test_screenshots_path_warning_flags_retail_root_without_wow_markers(tmp_path: Path):
    path = tmp_path / "World of Warcraft" / "_retail_" / "Screenshots"
    path.parent.mkdir(parents=True)

    warning = screenshots_path_health_warning(path)

    assert warning is not None
    assert "WoW install" in warning


def test_valid_legacy_chatlog_file_infers_screenshots(tmp_path: Path):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    chatlog = root / "Logs" / "WoWChatLog.txt"

    result = resolve_screenshots_path(_cfg(tmp_path, chatlog_path=chatlog))

    assert result == root / "Screenshots"
    assert not result.exists()


def test_valid_legacy_logs_dir_infers_screenshots(tmp_path: Path):
    root = _retail_root(tmp_path)
    (root / "WTF").mkdir(parents=True)
    logs_dir = root / "Logs"

    result = resolve_screenshots_path(_cfg(tmp_path, chatlog_path=logs_dir))

    assert result == root / "Screenshots"
    assert not result.exists()


def test_missing_inferred_root_raises_without_creating_directories(tmp_path: Path):
    root = _retail_root(tmp_path)
    chatlog = root / "Logs" / "WoWChatLog.txt"

    with pytest.raises(ConfigError, match="does not exist"):
        resolve_screenshots_path(_cfg(tmp_path, chatlog_path=chatlog))

    assert not root.exists()
    assert not (root / "Screenshots").exists()


@pytest.mark.parametrize("folder", ["Logs", "Screenshots"])
def test_weak_folder_only_retail_root_raises(tmp_path: Path, folder: str):
    root = _retail_root(tmp_path)
    (root / folder).mkdir(parents=True)
    chatlog = root / "Logs" / "WoWChatLog.txt"

    with pytest.raises(ConfigError, match="does not look like a WoW install"):
        resolve_screenshots_path(_cfg(tmp_path, chatlog_path=chatlog))


@pytest.mark.parametrize(
    "marker_parts",
    [
        ("Wow.exe",),
        ("Interface",),
        ("Interface", "AddOns"),
        ("WTF",),
    ],
)
def test_strong_wow_root_markers_are_accepted(
    tmp_path: Path, marker_parts: tuple[str, ...]
):
    root = _retail_root(tmp_path)
    marker = root.joinpath(*marker_parts)
    marker.parent.mkdir(parents=True, exist_ok=True)
    if marker.suffix:
        marker.write_text("", encoding="utf-8")
    else:
        marker.mkdir(parents=True, exist_ok=True)

    result = resolve_screenshots_path(
        _cfg(tmp_path, chatlog_path=root / "Logs" / "WoWChatLog.txt")
    )

    assert result == root / "Screenshots"


@pytest.mark.parametrize(
    ("marker_parts", "as_file"),
    [
        (("Wow.exe",), False),
        (("Interface",), True),
        (("WTF",), True),
    ],
)
def test_wrong_type_wow_root_markers_are_rejected(
    tmp_path: Path, marker_parts: tuple[str, ...], as_file: bool
):
    root = _retail_root(tmp_path)
    marker = root.joinpath(*marker_parts)
    marker.parent.mkdir(parents=True, exist_ok=True)
    if as_file:
        marker.write_text("", encoding="utf-8")
    else:
        marker.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ConfigError, match="does not look like a WoW install"):
        resolve_screenshots_path(
            _cfg(tmp_path, chatlog_path=root / "Logs" / "WoWChatLog.txt")
        )


def test_load_config_parses_cache_ttl_seconds_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APSCOUT_CACHE_TTL_SECONDS", "60")

    cfg = load_config()

    assert cfg.cache_ttl_seconds == 60
    assert cfg.cache_dir == tmp_path / "localappdata" / "applicant-scout" / "cache"
    assert (
        cfg.config_path
        == tmp_path / "localappdata" / "applicant-scout" / "config" / "config.env"
    )


def test_load_config_uses_default_for_blank_cache_ttl_seconds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APSCOUT_CACHE_TTL_SECONDS", "   ")

    cfg = load_config()

    assert cfg.cache_ttl_seconds is None


@pytest.mark.parametrize(
    "value",
    ["0", "-1", "abc", "1.5", "999999999"],
)
def test_load_config_rejects_invalid_cache_ttl_seconds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APSCOUT_CACHE_TTL_SECONDS", value)

    with pytest.raises(ConfigError, match="APSCOUT_CACHE_TTL_SECONDS"):
        load_config()


def test_load_config_reads_user_config_file_without_cwd_dependency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)
    config_path = user_config_path()
    save_config_values(
        wcl_client_id="stored-client",
        wcl_client_secret="stored-secret",
        region="US",
        screenshots_path=str(tmp_path / "Shots"),
        config_path=config_path,
    )

    cfg = load_config()

    assert cfg.wcl_client_id == "stored-client"
    assert cfg.wcl_client_secret == "stored-secret"
    assert cfg.region == "US"
    assert cfg.screenshots_path == tmp_path / "Shots"
    assert is_config_ready(cfg)


def test_load_config_applies_private_modes_to_app_data_dirs_and_existing_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    config_path = user_config_path()
    config_path.parent.mkdir(parents=True)
    config_path.write_text("WCL_CLIENT_ID=stored\n", encoding="utf-8")
    dir_calls: list[Path] = []
    file_calls: list[Path] = []
    monkeypatch.setattr(
        config_mod,
        "apply_private_directory_mode",
        lambda path: dir_calls.append(Path(path)) or True,
    )
    monkeypatch.setattr(
        config_mod,
        "apply_private_file_mode",
        lambda path: file_calls.append(Path(path)) or True,
    )

    cfg = load_config()

    app_data_dir = tmp_path / "localappdata" / "applicant-scout"
    assert {
        app_data_dir,
        app_data_dir / "config",
        app_data_dir / "cache",
        app_data_dir / "logs",
    } <= set(dir_calls)
    assert cfg.config_path == config_path
    assert config_path in file_calls


def test_load_config_uses_recovery_log_dir_when_primary_acl_is_inaccessible(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    primary, recovery = config_mod.user_log_dir_candidates()
    monkeypatch.setattr(
        config_mod,
        "apply_private_directory_mode",
        lambda path: Path(path) != primary,
    )

    cfg = load_config()

    assert cfg.log_dir == recovery
    assert recovery.is_dir()


def test_load_config_fails_before_reading_settings_when_config_acl_is_unsafe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    config_path = user_config_path()
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        'WCL_CLIENT_SECRET="must-not-appear"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        config_mod,
        "apply_private_directory_mode",
        lambda _path: True,
    )
    monkeypatch.setattr(
        config_mod,
        "apply_private_file_mode",
        lambda _path: False,
    )
    monkeypatch.setattr(
        config_mod,
        "_read_env_file",
        lambda _path: pytest.fail("unsafe settings file must not be read"),
    )

    with pytest.raises(ConfigError) as caught:
        load_config()

    assert "Could not secure the ApplicantScout settings file" in str(caught.value)
    assert "must-not-appear" not in str(caught.value)


def test_load_config_reports_unsafe_data_directory_without_reading_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        config_mod,
        "apply_private_directory_mode",
        lambda path: Path(path) != config_mod.user_config_dir(),
    )
    monkeypatch.setattr(
        config_mod,
        "read_user_config_values",
        lambda: pytest.fail("settings must not load before directory ACL validation"),
    )

    with pytest.raises(
        ConfigError, match="Could not secure an ApplicantScout data directory"
    ):
        load_config()


def test_load_config_rejects_unknown_region_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APSCOUT_REGION", "moon")

    with pytest.raises(ConfigError, match="APSCOUT_REGION"):
        load_config()


def test_save_config_values_rejects_unknown_region(tmp_path: Path):
    with pytest.raises(ConfigError, match="APSCOUT_REGION"):
        save_config_values(
            wcl_client_id="client",
            wcl_client_secret="secret",
            region="moon",
            config_path=tmp_path / "config.env",
        )


def test_save_config_values_quotes_comment_like_path_segments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    weird_path = tmp_path / "WoW #2" / "_retail_" / "Screenshots"

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        screenshots_path=str(weird_path),
    )
    cfg = load_config()

    assert cfg.screenshots_path == weird_path


def test_save_config_values_failed_replace_preserves_existing_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    target = tmp_path / "config.env"
    target.write_text('WCL_CLIENT_ID="old"\n', encoding="utf-8")

    def fail_replace(_src: object, _dst: object) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(atomic_io.os, "replace", fail_replace)

    with pytest.raises(PermissionError, match="locked"):
        save_config_values(
            wcl_client_id="new",
            wcl_client_secret="secret",
            region="EU",
            config_path=target,
        )

    assert target.read_text(encoding="utf-8") == 'WCL_CLIENT_ID="old"\n'
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_save_config_values_preserves_unknown_lines_verbatim(tmp_path: Path):
    target = tmp_path / "config.env"
    target.write_text(
        '# operator note\nWCL_CLIENT_ID="old"\n'
        'APSCOUT_FUTURE_FLAG="1"\n'
        'export APSCOUT_LEGACY_ALIAS="keep me"\n',
        encoding="utf-8",
    )

    save_config_values(
        wcl_client_id="new",
        wcl_client_secret="secret",
        region="EU",
        config_path=target,
    )

    contents = target.read_text(encoding="utf-8")
    assert 'WCL_CLIENT_ID="new"\n' in contents
    assert 'WCL_CLIENT_ID="old"\n' not in contents
    assert len(re.findall(r"(?m)^WCL_CLIENT_ID=", contents)) == 1
    assert "# operator note\n" in contents
    assert 'APSCOUT_FUTURE_FLAG="1"\n' in contents
    assert 'export APSCOUT_LEGACY_ALIAS="keep me"\n' in contents


def test_save_config_values_writes_schema_version(tmp_path: Path):
    target = tmp_path / "config.env"

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        config_path=target,
    )

    saved = config_mod._read_env_file(target)
    assert saved["APSCOUT_CONFIG_SCHEMA"] == str(config_mod.CONFIG_SCHEMA_VERSION)
    assert len(re.findall(r"(?m)^APSCOUT_CONFIG_SCHEMA=", target.read_text(encoding="utf-8"))) == 1


def test_save_config_values_rewrites_schema_as_managed_key_preserving_unknown_lines(
    tmp_path: Path,
):
    target = tmp_path / "config.env"
    target.write_text(
        '# operator note\nWCL_CLIENT_ID="old"\n'
        'APSCOUT_CONFIG_SCHEMA="1"\n'
        'APSCOUT_FUTURE_FLAG="1"\n',
        encoding="utf-8",
    )

    save_config_values(
        wcl_client_id="new",
        wcl_client_secret="secret",
        region="EU",
        config_path=target,
    )

    contents = target.read_text(encoding="utf-8")
    assert len(re.findall(r"(?m)^APSCOUT_CONFIG_SCHEMA=", contents)) == 1
    assert f'APSCOUT_CONFIG_SCHEMA="{config_mod.CONFIG_SCHEMA_VERSION}"\n' in contents
    assert 'APSCOUT_FUTURE_FLAG="1"\n' in contents
    assert "# operator note\n" in contents


def test_load_config_accepts_missing_schema_version_for_legacy_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.delenv("APSCOUT_CONFIG_SCHEMA", raising=False)
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('APSCOUT_REGION="US"\n', encoding="utf-8")

    cfg = load_config()

    assert cfg.region == "US"


def test_load_config_round_trips_current_schema_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("APSCOUT_CONFIG_SCHEMA", raising=False)

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
    )

    cfg = load_config()

    assert cfg.wcl_client_id == "client"


@pytest.mark.parametrize("discovery", [False, True])
@pytest.mark.parametrize("schema", ["invalid", str(config_mod.CONFIG_SCHEMA_VERSION + 1)])
def test_config_writers_recheck_schema_before_replacing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, discovery: bool, schema: str
):
    target = tmp_path / "config.env"
    monkeypatch.delenv("APSCOUT_SCREENSHOTS_PATH", raising=False)
    original = f"APSCOUT_CONFIG_SCHEMA={schema}\nAPSCOUT_SCREENSHOTS_PATH=old\n".encode()
    target.write_bytes(original)
    generation = config_mod.config_write_generation()
    with pytest.raises(ConfigError, match="APSCOUT_CONFIG_SCHEMA|downgrade"):
        if discovery:
            config_mod.save_discovered_screenshots_path(
                Path("new"), config_path=target, expected_path=Path("old")
            )
        else:
            save_config_values(
                wcl_client_id="", wcl_client_secret="", region="EU", config_path=target
            )
    assert target.read_bytes() == original
    assert config_mod.config_write_generation() == generation


def test_rollback_restores_config_after_truncated_utf8_write(tmp_path: Path):
    cfg = _cfg(tmp_path)
    assert cfg.config_path is not None
    cfg.config_path.parent.mkdir(parents=True)
    original = b"APSCOUT_REGION=EU\n"
    cfg.config_path.write_bytes(original)
    snapshot = main_mod._capture_persisted_config_snapshot(cfg)
    cfg.config_path.write_bytes(b"APSCOUT_CONFIG_SCHEMA=1\nNOTE=\xd0")
    main_mod._restore_persisted_config_snapshot(snapshot)
    assert cfg.config_path.read_bytes() == original


@pytest.mark.parametrize("existing", [False, True])
def test_rollback_leaves_replacement_from_newer_companion_untouched(
    tmp_path: Path, existing: bool
):
    cfg = _cfg(tmp_path)
    assert cfg.config_path is not None
    cfg.config_path.parent.mkdir(parents=True)
    if existing:
        cfg.config_path.write_bytes(b"APSCOUT_REGION=EU\n")
    snapshot = main_mod._capture_persisted_config_snapshot(cfg)
    replacement = f"APSCOUT_CONFIG_SCHEMA={config_mod.CONFIG_SCHEMA_VERSION + 1}\n".encode()
    cfg.config_path.write_bytes(replacement)
    with pytest.raises(ConfigError, match="downgrade"):
        main_mod._restore_persisted_config_snapshot(snapshot)
    assert cfg.config_path.read_bytes() == replacement


@pytest.mark.parametrize("override", [None, "1"])
def test_utf8_bom_does_not_hide_newer_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, override: str | None
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.delenv("APSCOUT_CONFIG_SCHEMA", raising=False)
    if override is not None:
        monkeypatch.setenv("APSCOUT_CONFIG_SCHEMA", override)
    target = user_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"APSCOUT_CONFIG_SCHEMA={config_mod.CONFIG_SCHEMA_VERSION + 1}\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(ConfigError, match="downgrade"):
        load_config()


def test_utf8_bom_first_setting_is_replaced_once(tmp_path: Path):
    target = tmp_path / "config.env"
    target.write_text('APSCOUT_REGION=US\nNOTE="Привет"\n', encoding="utf-8-sig")
    save_config_values(
        wcl_client_id="", wcl_client_secret="", region="EU", config_path=target
    )
    assert target.read_text(encoding="utf-8").count("APSCOUT_REGION=") == 1
    saved = config_mod.read_user_config_values(target)
    assert (saved["APSCOUT_REGION"], saved["NOTE"]) == ("EU", "Привет")


def test_utf8_bom_discovery_replaces_first_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.delenv("APSCOUT_SCREENSHOTS_PATH", raising=False)
    target = tmp_path / "config.env"
    target.write_text("APSCOUT_SCREENSHOTS_PATH=old\n", encoding="utf-8-sig")
    assert config_mod.save_discovered_screenshots_path(
        Path("new"), config_path=target, expected_path=Path("old")
    )
    assert target.read_text(encoding="utf-8").count("APSCOUT_SCREENSHOTS_PATH=") == 1
    assert config_mod.read_user_config_values(target)["APSCOUT_SCREENSHOTS_PATH"] == "new"


def test_load_config_rejects_newer_schema_version_with_ptr_downgrade_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.delenv("APSCOUT_CONFIG_SCHEMA", raising=False)
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    newer = config_mod.CONFIG_SCHEMA_VERSION + 1
    path.write_text(f'APSCOUT_CONFIG_SCHEMA="{newer}"\n', encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        load_config()

    message = str(caught.value)
    assert "PTR" in message
    assert "downgrade" in message.lower()
    assert "_retail_" in message


def test_load_config_rejects_malformed_schema_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.delenv("APSCOUT_CONFIG_SCHEMA", raising=False)
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('APSCOUT_CONFIG_SCHEMA="next"\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="APSCOUT_CONFIG_SCHEMA"):
        load_config()


def test_save_config_values_clears_managed_key_when_omitted(tmp_path: Path):
    target = tmp_path / "config.env"
    target.write_text(
        'WCL_CLIENT_ID="client"\nAPSCOUT_SCREENSHOTS_PATH="C:\\old"\n',
        encoding="utf-8",
    )

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        config_path=target,
    )

    contents = target.read_text(encoding="utf-8")
    assert "APSCOUT_SCREENSHOTS_PATH=" not in contents


def test_load_config_round_trips_metric_preferences(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=True,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )

    cfg = load_config()

    assert cfg.metric_preferences == MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=True,
    )


def test_load_config_defaults_to_all_scouting_options_for_first_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)

    cfg = load_config()

    assert cfg.metric_preferences == MetricPreferences(
        mplus=True,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )
    assert cfg.sync_with_wow is True


def test_config_dataclass_defaults_match_first_run_scouting_choices(tmp_path: Path):
    cfg = _cfg(tmp_path)
    assert cfg.metric_preferences == MetricPreferences(True, True, True, True)
    assert cfg.sync_with_wow is True


@pytest.mark.parametrize("source", ["config", "process"])
def test_missing_scouting_keys_enable_defaults_without_overriding_saved_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    explicit_off = {
        "APSCOUT_FETCH_MPLUS": "0",
        "APSCOUT_FETCH_RAID_HEROIC": "false",
        "APSCOUT_SYNC_WITH_WOW": "off",
    }
    if source == "config":
        path = user_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(f'{key}="{value}"' for key, value in explicit_off.items()),
            encoding="utf-8",
        )
    else:
        for key, value in explicit_off.items():
            monkeypatch.setenv(key, value)
    cfg = load_config()
    assert cfg.metric_preferences == MetricPreferences(False, True, False, True)
    assert cfg.sync_with_wow is False


def test_legacy_config_missing_scouting_keys_round_trips_new_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('APSCOUT_REGION="US"\n', encoding="utf-8")
    cfg = load_config()
    assert cfg.metric_preferences == MetricPreferences(True, True, True, True)
    assert cfg.sync_with_wow is True
    assert path.read_text(encoding="utf-8") == 'APSCOUT_REGION="US"\n'
    save_config_values(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    restored = load_config()
    assert restored.metric_preferences == cfg.metric_preferences
    assert restored.sync_with_wow is True


def test_load_config_rejects_all_wcl_metric_flags_disabled_from_user_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=False,
        ),
    )

    with pytest.raises(ConfigError, match="at least one WCL data type"):
        load_config()


def test_apply_process_env_overrides_rejects_all_wcl_metric_flags_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.metric_preferences = MetricPreferences(
        mplus=True,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )
    monkeypatch.setenv("APSCOUT_FETCH_MPLUS", "0")
    monkeypatch.setenv("APSCOUT_FETCH_RAID_NORMAL", "0")
    monkeypatch.setenv("APSCOUT_FETCH_RAID_HEROIC", "0")
    monkeypatch.setenv("APSCOUT_FETCH_RAID_MYTHIC", "0")

    with pytest.raises(ConfigError, match="at least one WCL data type"):
        main_mod._apply_process_env_overrides_to_config(cfg)


def test_load_config_rejects_invalid_metric_bool_from_process_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APSCOUT_FETCH_MPLUS", "definitely")

    with pytest.raises(ConfigError, match="APSCOUT_FETCH_MPLUS"):
        load_config()


def test_load_config_rejects_invalid_metric_bool_from_user_config_before_legacy_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        metric_preferences=MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=False,
        ),
    )
    config_path = user_config_path()
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'APSCOUT_FETCH_RAID_NORMAL="0"',
            'APSCOUT_FETCH_RAID_NORMAL="maybe"',
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        'APSCOUT_FETCH_RAID_NORMAL="1"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="APSCOUT_FETCH_RAID_NORMAL"):
        load_config()


def test_load_config_rejects_malformed_user_config_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    config_path = user_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('WCL_CLIENT_ID="unterminated\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="Could not parse ApplicantScout config"):
        load_config()


def test_malformed_config_error_reports_line_number_without_secret_values(
    tmp_path: Path,
):
    config_path = tmp_path / "config.env"
    config_path.write_text(
        'WCL_CLIENT_ID="abc"\nBROKEN LINE WITH SECRET=hunter2 oops\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        config_mod._read_env_file(config_path)

    message = str(excinfo.value)
    assert "line 2" in message
    assert "hunter2" not in message
    assert "BROKEN" not in message


def test_save_config_defaults_write_all_scouting_options_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))

    config_path = save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
    )

    saved = config_path.read_text(encoding="utf-8")
    assert 'APSCOUT_FETCH_MPLUS="1"' in saved
    assert 'APSCOUT_FETCH_RAID_NORMAL="1"' in saved
    assert 'APSCOUT_FETCH_RAID_HEROIC="1"' in saved
    assert 'APSCOUT_FETCH_RAID_MYTHIC="1"' in saved
    assert 'APSCOUT_SYNC_WITH_WOW="1"' in saved


def test_load_config_round_trips_sync_with_wow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        sync_with_wow=True,
    )

    cfg = load_config()

    assert cfg.sync_with_wow is True


def test_load_config_rejects_invalid_sync_with_wow_from_process_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APSCOUT_SYNC_WITH_WOW", "definitely")

    with pytest.raises(ConfigError, match="APSCOUT_SYNC_WITH_WOW"):
        load_config()


def test_load_config_rejects_invalid_sync_with_wow_from_user_config_before_legacy_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        sync_with_wow=True,
    )
    config_path = user_config_path()
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'APSCOUT_SYNC_WITH_WOW="1"',
            'APSCOUT_SYNC_WITH_WOW="maybe"',
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        'APSCOUT_SYNC_WITH_WOW="0"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="APSCOUT_SYNC_WITH_WOW"):
        load_config()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        ("true", True),
        ("yes", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("", True),
    ],
)
def test_load_config_accepts_sync_with_wow_bool_tokens(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    raw: str,
    expected: bool,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APSCOUT_SYNC_WITH_WOW", raw)

    cfg = load_config()

    assert cfg.sync_with_wow is expected


@pytest.mark.parametrize(
    ("saved", "override", "expected"),
    [
        (True, "0", False),
        (False, "1", True),
    ],
)
def test_load_config_process_env_sync_with_wow_overrides_saved_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    saved: bool,
    override: str,
    expected: bool,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        sync_with_wow=saved,
    )
    monkeypatch.setenv("APSCOUT_SYNC_WITH_WOW", override)

    cfg = load_config()

    assert cfg.sync_with_wow is expected


def test_load_config_round_trips_draft_wcl_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)
    config_path = user_config_path()

    save_config_values(
        wcl_client_id="active-client",
        wcl_client_secret="active-secret",
        draft_wcl_client_id="draft-client",
        draft_wcl_client_secret="draft-secret",
        region="EU",
        config_path=config_path,
    )

    cfg = load_config()

    assert cfg.wcl_client_id == "active-client"
    assert cfg.wcl_client_secret == "active-secret"
    assert cfg.draft_wcl_client_id == "draft-client"
    assert cfg.draft_wcl_client_secret == "draft-secret"


def test_persist_settings_values_stages_changed_wcl_credentials_as_draft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    values = SimpleNamespace(
        wcl_client_id="new-client",
        wcl_client_secret="new-secret",
        region="EU",
        screenshots_path=str(tmp_path / "Screenshots"),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=False,
    )
    saved: dict[str, object] = {}

    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **kwargs: saved.update(kwargs)
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)

    assert saved["wcl_client_id"] == "client"
    assert saved["wcl_client_secret"] == "secret"
    assert saved["draft_wcl_client_id"] == "new-client"
    assert saved["draft_wcl_client_secret"] == "new-secret"


def test_persist_settings_values_promotes_validated_wcl_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.draft_wcl_client_id = "new-client"
    cfg.draft_wcl_client_secret = "new-secret"
    values = SimpleNamespace(
        wcl_client_id="new-client",
        wcl_client_secret="new-secret",
        region="EU",
        screenshots_path=str(tmp_path / "Screenshots"),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=False,
    )
    saved: dict[str, object] = {}

    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **kwargs: saved.update(kwargs)
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=True)

    assert saved["wcl_client_id"] == "new-client"
    assert saved["wcl_client_secret"] == "new-secret"
    assert saved["draft_wcl_client_id"] == ""
    assert saved["draft_wcl_client_secret"] == ""


def test_persist_settings_values_keeps_validated_wcl_draft_when_env_blocks_promotion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    config_path = save_config_values(
        wcl_client_id="saved-client",
        wcl_client_secret="saved-secret",
        draft_wcl_client_id="draft-client",
        draft_wcl_client_secret="draft-secret",
        region="EU",
    )
    monkeypatch.setenv("WCL_CLIENT_ID", "env-client")
    monkeypatch.setenv("WCL_CLIENT_SECRET", "env-secret")
    cfg = load_config()
    values = SimpleNamespace(
        wcl_client_id="draft-client",
        wcl_client_secret="draft-secret",
        region=cfg.region,
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=True)
    saved = config_mod._read_env_file(config_path)

    assert saved["WCL_CLIENT_ID"] == "saved-client"
    assert saved["WCL_CLIENT_SECRET"] == "saved-secret"
    assert saved["APSCOUT_DRAFT_WCL_CLIENT_ID"] == "draft-client"
    assert saved["APSCOUT_DRAFT_WCL_CLIENT_SECRET"] == "draft-secret"


def test_persist_settings_values_repairs_invalid_saved_bool_masked_by_env_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    config_path = save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=True,
            raid_heroic=False,
            raid_mythic=False,
        ),
    )
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'APSCOUT_FETCH_MPLUS="0"',
            'APSCOUT_FETCH_MPLUS="definitely"',
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APSCOUT_FETCH_MPLUS", "1")
    cfg = load_config()
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region="US",
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)
    saved = config_mod._read_env_file(config_path)

    assert saved["APSCOUT_REGION"] == "US"
    assert saved["APSCOUT_FETCH_MPLUS"] == "1"


def test_has_pending_wcl_credentials_detects_partial_or_complete_drafts(
    tmp_path: Path,
):
    cfg = _cfg(tmp_path)

    assert not main_mod._has_pending_wcl_credentials(cfg)

    cfg.draft_wcl_client_id = "draft-client"
    assert main_mod._has_pending_wcl_credentials(cfg)

    cfg.draft_wcl_client_id = ""
    cfg.draft_wcl_client_secret = "draft-secret"
    assert main_mod._has_pending_wcl_credentials(cfg)

    cfg.draft_wcl_client_id = "draft-client"
    assert main_mod._has_pending_wcl_credentials(cfg)


def test_persist_settings_values_clearing_screenshots_override_preserves_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    chatlog = tmp_path / "World of Warcraft" / "_retail_" / "Logs" / "WoWChatLog.txt"
    cfg = _cfg(tmp_path, chatlog_path=chatlog, screenshots_path=tmp_path / "old")
    values = SimpleNamespace(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=False,
    )
    saved: dict[str, object] = {}

    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **kwargs: saved.update(kwargs)
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)

    assert saved["screenshots_path"] == ""
    assert saved["chatlog_path"] == str(chatlog)


def test_settings_change_rolls_back_config_when_screenshot_runtime_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    new_root = tmp_path / "Other World of Warcraft" / "_retail_"
    (new_root / "Interface" / "AddOns").mkdir(parents=True)
    cfg = _cfg(tmp_path, screenshots_path=root / "Screenshots")
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(new_root / "Screenshots"),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    calls: list[str] = []

    monkeypatch.setattr(
        main_mod,
        "_replace_screenshots_runtime",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("watch failed")),
    )
    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: calls.append("persist-new"),
    )
    monkeypatch.setattr(
        main_mod,
        "_restore_persisted_config_snapshot",
        lambda _snapshot: calls.append("rollback-old"),
    )

    with pytest.raises(RuntimeError, match="watch failed"):
        _apply_settings_change(
            app=object(),
            cfg=cfg,
            values=values,
            apply_credentials=False,
            auth=object(),
            wcl_client=SimpleNamespace(
                region=cfg.region, reconfigure_auth=lambda _auth: None
            ),
            region_runtime=main_mod._WCLRegionRuntime(cfg.region),
            window=SimpleNamespace(
                apply_metric_preferences=lambda *_args, **_kwargs: None,
                bump_wcl_runtime_generation=lambda: None,
            ),
            watcher=object(),
            current_screenshots_dir=cfg.screenshots_path,
            machine=object(),
            decode_failed_callback=lambda *_args: None,
            signal_gate=main_mod._WatcherSignalGate(),
            wow_exit_timer=None,
            quit_app=lambda: None,
            can_quit=lambda: True,
        )

    assert calls == ["persist-new", "rollback-old"]


def test_settings_change_keeps_committed_watcher_when_rio_preload_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    old_root = _retail_root(tmp_path)
    (old_root / "Interface" / "AddOns").mkdir(parents=True)
    old_screenshots = old_root / "Screenshots"
    old_screenshots.mkdir()
    new_root = tmp_path / "Other World of Warcraft" / "_retail_"
    (new_root / "Interface" / "AddOns").mkdir(parents=True)
    new_screenshots = new_root / "Screenshots"
    new_screenshots.mkdir()
    cfg = _cfg(tmp_path, screenshots_path=old_screenshots)
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(new_screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, path: Path, *, cache_dir: Path | None = None) -> None:
            self.path = path
            self.cache_dir = cache_dir
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def request_stop(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class FailingReader:
        def __init__(self) -> None:
            self.calls = 0

        def lookup_profile(self, *_args, **_kwargs):
            return None

        def preload_region_async(
            self,
            _region: str | None,
            _on_loaded=None,
        ) -> None:
            self.calls += 1
            raise RuntimeError("preload failed")

    created: list[FakeWatcher] = []

    def create_watcher(
        path: Path,
        *,
        cache_dir: Path | None = None,
    ) -> FakeWatcher:
        watcher = FakeWatcher(path, cache_dir=cache_dir)
        created.append(watcher)
        return watcher

    next_reader = FailingReader()
    state = AppState()
    state.player = main_mod.WoWPlayer("1", "12.0.0", 3, "Dmss-Ragnaros")
    machine = main_mod.StateMachine(state, rio_reader=object())
    old_watcher = FakeWatcher(old_screenshots, cache_dir=cfg.cache_dir)
    calls: list[str] = []
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda _path, **_kwargs: next_reader,
    )
    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: calls.append("persist-new"),
    )
    monkeypatch.setattr(
        main_mod,
        "_restore_persisted_config_snapshot",
        lambda _snapshot: calls.append("rollback-old"),
    )

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=False,
        auth=object(),
        wcl_client=SimpleNamespace(region=cfg.region),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: None,
        ),
        watcher=old_watcher,
        current_screenshots_dir=old_screenshots,
        machine=machine,
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert calls == ["persist-new"]
    assert len(created) == 1
    assert result.watcher is created[0]
    assert result.current_screenshots_dir == new_screenshots
    assert result.cfg.screenshots_path == new_screenshots
    assert machine._rio_reader is next_reader
    assert next_reader.calls == 1


@pytest.mark.parametrize("watcher_running", [True, False])
def test_settings_change_keeps_running_watcher_for_equivalent_screenshot_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, watcher_running: bool,
):
    root = _retail_root(tmp_path)
    addons = root / "Interface" / "AddOns"
    addons.mkdir(parents=True)
    screenshots = root / "Screenshots"
    screenshots.mkdir()
    equivalent = addons / ".." / ".." / "Screenshots"
    assert equivalent != screenshots
    assert equivalent.samefile(screenshots)
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(equivalent),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    current_watcher = object() if watcher_running else None
    replacement = object()
    replaced_paths: list[Path] = []

    def replace_watcher(_watcher, path: Path, *_args, **_kwargs):
        replaced_paths.append(path)
        return replacement

    monkeypatch.setattr(main_mod, "_replace_screenshots_runtime", replace_watcher)
    monkeypatch.setattr(main_mod, "_persist_settings_values", lambda *_args, **_kwargs: None)
    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=False,
        auth=object(),
        wcl_client=SimpleNamespace(region=cfg.region),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(apply_metric_preferences=lambda _prefs: None),
        watcher=current_watcher,
        current_screenshots_dir=screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert result.cfg.screenshots_path == equivalent
    if watcher_running:
        assert not replaced_paths
        assert result.watcher is current_watcher
        assert result.current_screenshots_dir == screenshots
    else:
        assert replaced_paths == [equivalent]
        assert result.watcher is replacement
        assert result.current_screenshots_dir == equivalent


def test_settings_change_rolls_back_config_when_wow_sync_runtime_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    cfg = _cfg(tmp_path, screenshots_path=root / "Screenshots")
    cfg.sync_with_wow = False
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(cfg.screenshots_path),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=True,
    )
    calls: list[str] = []

    monkeypatch.setattr(
        main_mod,
        "_apply_wow_sync_runtime",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("shortcut failed")
        ),
    )
    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: calls.append("persist-new"),
    )
    monkeypatch.setattr(
        main_mod,
        "_restore_persisted_config_snapshot",
        lambda _snapshot: calls.append("rollback-old"),
    )

    with pytest.raises(RuntimeError, match="shortcut failed"):
        _apply_settings_change(
            app=object(),
            cfg=cfg,
            values=values,
            apply_credentials=False,
            auth=object(),
            wcl_client=SimpleNamespace(
                region=cfg.region, reconfigure_auth=lambda _auth: None
            ),
            region_runtime=main_mod._WCLRegionRuntime(cfg.region),
            window=SimpleNamespace(
                apply_metric_preferences=lambda *_args, **_kwargs: None,
                bump_wcl_runtime_generation=lambda: None,
            ),
            watcher=object(),
            current_screenshots_dir=cfg.screenshots_path,
            machine=object(),
            decode_failed_callback=lambda *_args: None,
            signal_gate=main_mod._WatcherSignalGate(),
            wow_exit_timer=None,
            quit_app=lambda: None,
            can_quit=lambda: True,
        )

    assert calls == ["persist-new", "rollback-old"]


@pytest.mark.parametrize("failure_path", ["screenshots", "wow_sync"])
@pytest.mark.parametrize("path_override", ["screenshots", "chatlog"])
@pytest.mark.parametrize("config_exists", [False, True])
def test_settings_change_failure_restores_exact_persisted_config_without_env_leak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_path: str,
    path_override: str,
    config_exists: bool,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    config_path = user_config_path()
    original = (
        b"# Keep comments and unknown keys byte-for-byte.\r\n"
        b'WCL_CLIENT_ID="saved-client"\r\n'
        b'APSCOUT_REGION="US"\r\n'
        b'FUTURE_SETTING="keep-me"\r\n'
    )
    if config_exists:
        config_path.parent.mkdir(parents=True)
        config_path.write_bytes(original)

    screenshots = _valid_screenshots_dir(tmp_path)
    chatlog = screenshots.parent / "Logs" / "WoWChatLog.txt"
    env_overrides = {
        "WCL_CLIENT_ID": "env-client",
        "WCL_CLIENT_SECRET": "env-secret",
        "APSCOUT_DRAFT_WCL_CLIENT_ID": "env-draft-client",
        "APSCOUT_DRAFT_WCL_CLIENT_SECRET": "env-draft-secret",
        "APSCOUT_REGION": "KR",
        "APSCOUT_CHATLOG_PATH": str(chatlog),
        "APSCOUT_SCREENSHOTS_PATH": str(screenshots)
        if path_override == "screenshots"
        else "",
        "APSCOUT_FETCH_MPLUS": "0",
        "APSCOUT_FETCH_RAID_NORMAL": "0",
        "APSCOUT_FETCH_RAID_HEROIC": "1",
        "APSCOUT_FETCH_RAID_MYTHIC": "0",
        "APSCOUT_CACHE_TTL_SECONDS": "123",
        "APSCOUT_SYNC_WITH_WOW": "1",
    }
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)

    cfg = load_config()
    assert cfg.wcl_client_secret == "env-secret"
    assert cfg.draft_wcl_client_secret == "env-draft-secret"
    assert cfg.chatlog_path == chatlog
    assert cfg.screenshots_path == (
        screenshots if path_override == "screenshots" else None
    )
    assert cfg.cache_ttl_seconds == 123
    assert cfg.metric_preferences == MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    assert cfg.sync_with_wow is True

    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region="EU",
        screenshots_path=str(screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    watcher = object()
    if failure_path == "screenshots":
        watcher = None
        monkeypatch.setattr(
            main_mod,
            "_replace_screenshots_runtime",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("watch failed")
            ),
        )
        expected_error = "watch failed"
    else:
        monkeypatch.delenv("APSCOUT_SYNC_WITH_WOW")
        values.sync_with_wow = False
        monkeypatch.setattr(
            main_mod,
            "_apply_wow_sync_runtime",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("shortcut failed")
            ),
        )
        expected_error = "shortcut failed"

    with pytest.raises(RuntimeError, match=expected_error):
        _apply_settings_change(
            app=object(),
            cfg=cfg,
            values=values,
            apply_credentials=False,
            auth=object(),
            wcl_client=SimpleNamespace(
                region=cfg.region,
                reconfigure_auth=lambda _auth: None,
            ),
            region_runtime=main_mod._WCLRegionRuntime(cfg.region),
            window=SimpleNamespace(
                apply_metric_preferences=lambda *_args, **_kwargs: None,
                bump_wcl_runtime_generation=lambda: None,
            ),
            watcher=watcher,
            current_screenshots_dir=screenshots,
            machine=object(),
            decode_failed_callback=lambda *_args: None,
            signal_gate=main_mod._WatcherSignalGate(),
            wow_exit_timer=None,
            quit_app=lambda: None,
            can_quit=lambda: True,
        )

    if config_exists:
        assert config_path.read_bytes() == original
    else:
        assert not config_path.exists()
    restored = config_path.read_bytes() if config_path.exists() else b""
    assert b"env-secret" not in restored
    assert b"env-draft-secret" not in restored
    assert str(chatlog).encode() not in restored
    assert str(screenshots).encode() not in restored


def test_settings_change_derives_screenshots_before_wow_sync_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path, screenshots_path=None)
    cfg.sync_with_wow = False
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=True,
    )
    calls: list[str] = []

    monkeypatch.setattr(
        main_mod,
        "screenshots_path_candidate",
        lambda _cfg: (_ for _ in ()).throw(ConfigError("screenshots invalid")),
    )
    monkeypatch.setattr(
        main_mod,
        "_apply_wow_sync_runtime",
        lambda *_args, **_kwargs: calls.append("wow-sync"),
    )
    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: calls.append("persist"),
    )
    monkeypatch.setattr(
        main_mod,
        "_restore_persisted_config_snapshot",
        lambda _snapshot: calls.append("rollback"),
    )

    with pytest.raises(ConfigError, match="screenshots invalid"):
        _apply_settings_change(
            app=object(),
            cfg=cfg,
            values=values,
            apply_credentials=False,
            auth=object(),
            wcl_client=SimpleNamespace(
                region=cfg.region, reconfigure_auth=lambda _auth: None
            ),
            region_runtime=main_mod._WCLRegionRuntime(cfg.region),
            window=SimpleNamespace(
                apply_metric_preferences=lambda *_args, **_kwargs: None,
                bump_wcl_runtime_generation=lambda: None,
            ),
            watcher=object(),
            current_screenshots_dir=tmp_path / "old" / "Screenshots",
            machine=object(),
            decode_failed_callback=lambda *_args: None,
            signal_gate=main_mod._WatcherSignalGate(),
            wow_exit_timer=None,
            quit_app=lambda: None,
            can_quit=lambda: True,
        )

    assert calls == []


def test_validated_settings_promotion_marks_new_active_auth_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    screenshots = root / "Screenshots"
    screenshots.mkdir()
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    values = SimpleNamespace(
        wcl_client_id="new-client",
        wcl_client_secret="new-secret",
        region=cfg.region,
        screenshots_path=str(screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    new_auth = object()
    reconfigured: list[tuple[object, bool]] = []
    bumps: list[str] = []
    client = SimpleNamespace(
        region=cfg.region,
        reconfigure_auth=lambda auth, *, validated=False: reconfigured.append(
            (auth, validated)
        ),
    )
    monkeypatch.setattr(main_mod, "WCLAuth", lambda *_args, **_kwargs: new_auth)
    monkeypatch.setattr(main_mod, "_persist_settings_values", lambda *_a, **_k: None)

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=True,
        auth=object(),
        wcl_client=client,
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: bumps.append("bump"),
        ),
        watcher=object(),
        current_screenshots_dir=screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert result.auth is new_auth
    assert reconfigured == [(new_auth, True)]
    assert bumps == ["bump"]


def test_validated_same_active_credentials_repair_auth_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    screenshots = root / "Screenshots"
    screenshots.mkdir()
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    marked: list[str] = []
    monkeypatch.setattr(main_mod, "_persist_settings_values", lambda *_a, **_k: None)

    _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=True,
        auth=object(),
        wcl_client=SimpleNamespace(
            region=cfg.region,
            reconfigure_auth=lambda *_args, **_kwargs: pytest.fail(
                "unchanged auth must not be replaced"
            ),
            mark_active_auth_validated=lambda: marked.append("ready"),
        ),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: pytest.fail(
                "unchanged auth must not refetch rows"
            ),
        ),
        watcher=object(),
        current_screenshots_dir=screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert marked == ["ready"]


def test_env_overridden_validated_draft_does_not_replace_active_auth_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    screenshots = root / "Screenshots"
    screenshots.mkdir()
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    cfg.wcl_client_id = "env-client"
    cfg.wcl_client_secret = "env-secret"
    values = SimpleNamespace(
        wcl_client_id="tested-draft",
        wcl_client_secret="tested-draft-secret",
        region=cfg.region,
        screenshots_path=str(screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    active_auth = object()
    reconfigured: list[object] = []
    marked: list[str] = []
    monkeypatch.setenv("WCL_CLIENT_ID", cfg.wcl_client_id)
    monkeypatch.setenv("WCL_CLIENT_SECRET", cfg.wcl_client_secret)
    monkeypatch.setattr(main_mod, "_persist_settings_values", lambda *_a, **_k: None)

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=True,
        auth=active_auth,
        wcl_client=SimpleNamespace(
            region=cfg.region,
            reconfigure_auth=lambda auth, **_kwargs: reconfigured.append(auth),
            mark_active_auth_validated=lambda: marked.append("ready"),
        ),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: None,
        ),
        watcher=object(),
        current_screenshots_dir=screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert result.auth is active_auth
    assert result.cfg.wcl_client_id == "env-client"
    assert reconfigured == []
    assert marked == []


def test_settings_apply_respects_process_env_overrides_for_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    env_root = tmp_path / "env" / "World of Warcraft" / "_retail_"
    ui_root = tmp_path / "ui" / "World of Warcraft" / "_retail_"
    for root in (env_root, ui_root):
        (root / "Interface" / "AddOns").mkdir(parents=True)
        (root / "Screenshots").mkdir()
    env_screenshots = env_root / "Screenshots"
    ui_screenshots = ui_root / "Screenshots"
    env_prefs = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    cfg = _cfg(tmp_path, screenshots_path=env_screenshots)
    cfg.metric_preferences = env_prefs
    cfg.sync_with_wow = True
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(ui_screenshots),
        metric_preferences=MetricPreferences(),
        sync_with_wow=False,
    )
    applied_preferences: list[MetricPreferences] = []
    calls: list[str] = []

    monkeypatch.setenv("APSCOUT_SCREENSHOTS_PATH", str(env_screenshots))
    monkeypatch.setenv("APSCOUT_FETCH_MPLUS", "0")
    monkeypatch.setenv("APSCOUT_FETCH_RAID_NORMAL", "0")
    monkeypatch.setenv("APSCOUT_FETCH_RAID_HEROIC", "1")
    monkeypatch.setenv("APSCOUT_FETCH_RAID_MYTHIC", "0")
    monkeypatch.setenv("APSCOUT_SYNC_WITH_WOW", "1")
    monkeypatch.setattr(
        main_mod, "_persist_settings_values", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        main_mod,
        "_replace_screenshots_runtime",
        lambda *_args, **_kwargs: calls.append("replace-screenshots"),
    )
    monkeypatch.setattr(
        main_mod,
        "_apply_wow_sync_runtime",
        lambda *_args, **_kwargs: calls.append("wow-sync"),
    )

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=False,
        auth=object(),
        wcl_client=SimpleNamespace(
            region=cfg.region, reconfigure_auth=lambda _auth: None
        ),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda prefs, **_kwargs: (
                applied_preferences.append(prefs)
            ),
            bump_wcl_runtime_generation=lambda: None,
        ),
        watcher=object(),
        current_screenshots_dir=env_screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=object(),
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert result.cfg.screenshots_path == env_screenshots
    assert result.cfg.metric_preferences == env_prefs
    assert result.cfg.sync_with_wow is True
    assert result.current_screenshots_dir == env_screenshots
    assert applied_preferences == [env_prefs]
    assert calls == []


def test_settings_change_reuses_prevalidated_path_without_sync_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path, screenshots_path=tmp_path / "old" / "Screenshots")
    suspicious_path = tmp_path / "NotWow"
    suspicious_path.mkdir()
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(suspicious_path),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    calls: list[str] = []

    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: calls.append("persist"),
    )
    monkeypatch.setattr(
        main_mod,
        "_apply_wow_sync_runtime",
        lambda *_args, **_kwargs: calls.append("wow-sync"),
    )
    monkeypatch.setattr(
        main_mod,
        "_replace_screenshots_runtime",
        lambda *_args, **_kwargs: calls.append("replace") or object(),
    )
    monkeypatch.setattr(
        main_mod,
        "resolve_screenshots_path",
        lambda _cfg: (_ for _ in ()).throw(
            AssertionError("modeless apply must not synchronously re-probe storage")
        ),
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("Settings already owns the exact-path probe")
        ),
    )

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=False,
        auth=object(),
        wcl_client=SimpleNamespace(
            region=cfg.region, reconfigure_auth=lambda _auth: None
        ),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: None,
        ),
        watcher=object(),
        current_screenshots_dir=cfg.screenshots_path,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert result.current_screenshots_dir == suspicious_path
    assert calls == ["persist", "replace"]


def test_settings_change_retries_same_path_when_watcher_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "World of Warcraft" / "_retail_" / "Screenshots"
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )
    replacement = object()
    calls: list[Path] = []

    monkeypatch.setattr(
        main_mod, "_persist_settings_values", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        main_mod,
        "_replace_screenshots_runtime",
        lambda _watcher, path, *_args, **_kwargs: calls.append(path) or replacement,
    )

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=False,
        auth=object(),
        wcl_client=SimpleNamespace(
            region=cfg.region, reconfigure_auth=lambda _auth: None
        ),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: None,
        ),
        watcher=None,
        current_screenshots_dir=screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert calls == [screenshots]
    assert result.watcher is replacement


def test_load_config_uses_legacy_env_only_when_user_config_is_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    source_root = _fake_config_source_checkout(monkeypatch, tmp_path / "source")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)
    legacy_env = source_root / ".env"
    legacy_env.write_text(
        "WCL_CLIENT_ID=legacy-client\nWCL_CLIENT_SECRET=legacy-secret\n",
        encoding="utf-8",
    )

    cfg = load_config()

    assert cfg.wcl_client_id == "legacy-client"
    assert cfg.wcl_client_secret == "legacy-secret"
    assert not user_config_path().exists()


def test_load_config_ignores_malformed_cwd_env_without_source_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _fake_config_source_checkout(monkeypatch, tmp_path / "source")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)
    (cwd / ".env").write_text('WCL_CLIENT_ID="unterminated\n', encoding="utf-8")

    cfg = load_config()

    assert cfg.wcl_client_id == ""
    assert cfg.wcl_client_secret == ""


def test_read_user_config_values_ignores_cwd_legacy_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _fake_config_source_checkout(monkeypatch, tmp_path / "source")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    (cwd / ".env").write_text("WCL_CLIENT_ID=wrong\n", encoding="utf-8")

    values = config_mod.read_user_config_values()

    assert values == {}


def test_load_config_ignores_source_env_when_frozen(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    source_root = _fake_config_source_checkout(monkeypatch, tmp_path / "source")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(config_mod.sys, "frozen", True, raising=False)
    (source_root / ".env").write_text(
        "WCL_CLIENT_ID=legacy-client\nWCL_CLIENT_SECRET=legacy-secret\n",
        encoding="utf-8",
    )

    cfg = load_config()

    assert cfg.wcl_client_id == ""
    assert cfg.wcl_client_secret == ""


def test_load_config_ignores_parent_env_for_non_source_installed_layout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    install_root = tmp_path / "venv" / "Lib" / "site-packages"
    module_dir = install_root / "applicant_scout"
    module_dir.mkdir(parents=True)
    config_file = module_dir / "config.py"
    config_file.write_text("# installed marker\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "__file__", str(config_file))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)
    (tmp_path / "venv" / "Lib" / ".env").write_text(
        "WCL_CLIENT_ID=wrong\nWCL_CLIENT_SECRET=wrong\n",
        encoding="utf-8",
    )

    cfg = load_config()

    assert cfg.wcl_client_id == ""
    assert cfg.wcl_client_secret == ""


def test_load_config_wraps_unreadable_user_config_as_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    user_config_path().parent.mkdir(parents=True)
    user_config_path().write_text("WCL_CLIENT_ID=client\n", encoding="utf-8")
    monkeypatch.setattr(
        config_mod,
        "_read_env_file",
        lambda _path: (_ for _ in ()).throw(OSError("locked")),
    )

    with pytest.raises(ConfigError, match="Could not read ApplicantScout config"):
        load_config()


def test_load_config_wraps_non_utf8_user_config_as_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.delenv("WCL_CLIENT_ID")
    monkeypatch.delenv("WCL_CLIENT_SECRET")
    user_config_path().parent.mkdir(parents=True)
    user_config_path().write_bytes(b"\xff\xfe\xfa")

    with pytest.raises(ConfigError, match="Could not read ApplicantScout config"):
        load_config()


def test_load_config_wraps_unwritable_user_data_dir_as_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    cache_path = tmp_path / "localappdata" / "applicant-scout" / "cache"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text("not a directory", encoding="utf-8")

    with pytest.raises(
        ConfigError, match="Could not create ApplicantScout data directories"
    ):
        load_config()


def test_load_config_missing_credentials_returns_incomplete_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)

    cfg = load_config()

    assert cfg.wcl_client_id == ""
    assert cfg.wcl_client_secret == ""
    assert not is_config_ready(cfg)
    assert not (tmp_path / ".env").exists()


def test_malformed_legacy_path_outside_client_logs_raises(tmp_path: Path):
    chatlog = tmp_path / "Logs" / "WoWChatLog.txt"

    with pytest.raises(ConfigError, match="not under a supported WoW client folder"):
        resolve_screenshots_path(_cfg(tmp_path, chatlog_path=chatlog))


def test_screenshots_path_candidate_does_not_touch_configured_storage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = Path(r"\\offline-server\wow\_retail_\Screenshots")
    cfg = _cfg(tmp_path, screenshots_path=screenshots)

    monkeypatch.setattr(
        Path,
        "exists",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("candidate derivation must not touch storage")
        ),
    )
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("candidate derivation must not touch storage")
        ),
    )

    assert config_mod.screenshots_path_candidate(cfg) == screenshots


def test_main_defers_invalid_screenshots_path_verification_to_background(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    # H1: an invalid inferred path no longer blocks startup on the GUI
    # thread. Startup trusts the saved path; the probe/discovery runs in a
    # background worker and surfaces through the deferred verification run.
    _stub_setup_logging(monkeypatch)
    root = _retail_root(tmp_path)
    cfg = _cfg(tmp_path, chatlog_path=root / "Logs" / "WoWChatLog.txt")
    probe_calls: list[tuple[Path, int]] = []
    probe_done = threading.Event()
    main_thread_id = threading.get_ident()
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=False,
            written=False,
            response=None,
        ),
    )
    monkeypatch.setattr(
        main_mod, "_create_control_server", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda path: (
            probe_calls.append((path, threading.get_ident()))
            or probe_done.set()
            or "Screenshots folder warning: folder does not exist."
        ),
    )
    monkeypatch.setattr(main_mod, "run_bounded_discovery", lambda _path: None)
    monkeypatch.setattr(main_mod.QMessageBox, "warning", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main_mod, "_set_windows_app_user_model_id", lambda: None
    )

    from unittest.mock import MagicMock
    import signal as signal_mod

    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def quit(self) -> None:
            pass

    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    for name in (
        "QTimer", "_WowSyncStartupConfigurator", "WCLAuth",
        "CharacterCache", "LiveSnapshotCacheWriter", "WCLClient", "StateMachine",
        "_raiderio_reader_for_screenshots_path", "OverlayWindow",
        "_validate_oauth_async", "_app_icon", "UpdateSignals",
        "_UpdateHandoffRecoveryController",
    ):
        monkeypatch.setattr(main_mod, name, MagicMock())
    monkeypatch.setattr(signal_mod, "signal", MagicMock())
    monkeypatch.setattr(main_mod, "_create_tray_controller", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_mod, "_restore_live_snapshot_cache", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(main_mod, "_start_initial_screenshot_watcher", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main_mod,
        "_run_application_event_loop",
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(main_mod.UsageClient, "__init__", lambda *_a, **_k: None)
    monkeypatch.setattr(main_mod.UsageClient, "record", lambda *_a, **_k: False)
    monkeypatch.setattr(main_mod.UsageClient, "close", lambda *_a, **_k: None)

    assert main_mod.main([]) == 0
    assert probe_done.wait(timeout=10.0)
    assert probe_calls
    assert all(thread_id != main_thread_id for _, thread_id in probe_calls)
    assert not (root / "Screenshots").exists()


def test_main_returns_before_startup_when_cache_ttl_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
):
    _stub_setup_logging(monkeypatch)

    def raise_config_error():
        raise ConfigError("APSCOUT_CACHE_TTL_SECONDS must be a positive integer")

    monkeypatch.setattr(main_mod, "load_config", raise_config_error)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=False,
            written=False,
            response=None,
        ),
    )
    monkeypatch.setattr(
        main_mod, "_create_control_server", lambda *_args, **_kwargs: object()
    )

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("startup continued after ConfigError")

    class FakeApp:
        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod.QMessageBox, "critical", lambda *_args, **_kwargs: None
    )
    # Corrupt-config recovery offers Open/Reset/Close; aborting keeps the
    # pre-existing contract: return 1 with no further startup side effects.
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda *_args, **_kwargs: main_mod.QMessageBox.StandardButton.Close,
    )
    monkeypatch.setattr(main_mod, "WCLAuth", fail_if_called)
    monkeypatch.setattr(main_mod, "WCLClient", fail_if_called)
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", fail_if_called)

    assert main_mod.main() == 1


def test_main_shutdown_arg_exits_before_qapplication(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    _stub_setup_logging(monkeypatch, calls)
    monkeypatch.setattr(
        main_mod,
        "_shutdown_running_instance",
        lambda: calls.append("shutdown") or 0,
    )

    def fail_qapplication(*_args, **_kwargs):
        raise AssertionError("shutdown command should not start the GUI")

    monkeypatch.setattr(main_mod, "QApplication", fail_qapplication)

    assert main_mod.main(["--shutdown-running-instance"]) == 0
    assert calls == ["logging", "shutdown"]


def test_main_internal_screenshots_probe_exits_before_qapplication(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []
    _stub_setup_logging(monkeypatch, calls)
    monkeypatch.setattr(
        main_mod,
        "run_screenshots_path_probe_command",
        lambda path, token: calls.append(f"probe:{path}:{token}") or 0,
    )

    def fail_qapplication(*_args, **_kwargs):
        raise AssertionError("path probe helper should not start the GUI")

    monkeypatch.setattr(main_mod, "QApplication", fail_qapplication)

    token = "a" * 32
    assert main_mod.main([main_mod.SCREENSHOTS_PATH_PROBE_ARG, r"D:\Shots", token]) == 0
    assert calls == [rf"probe:D:\Shots:{token}"]


def test_main_cleanup_screenshots_uses_configured_path_before_qapplication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _stub_setup_logging(monkeypatch)
    screenshots = _valid_screenshots_dir(tmp_path)
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    calls: list[tuple[Path, bool, int | None]] = []
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "cleanup_appscout_screenshots",
        lambda path, *, delete=False, limit=None: (
            calls.append((path, delete, limit))
            or SimpleNamespace(
                scanned=3,
                markers_found=2,
                deleted=2,
                preserved=1,
                unstable=0,
                scan_errors=0,
                decode_errors=0,
                delete_failed=0,
                limited=False,
            )
        ),
    )

    def fail_qapplication(*_args, **_kwargs):
        raise AssertionError("cleanup command should not start the GUI")

    monkeypatch.setattr(main_mod, "QApplication", fail_qapplication)

    assert main_mod.main(["cleanup-screenshots", "--delete", "--limit", "7"]) == 0
    assert calls == [(screenshots, True, 7)]


def test_main_cleanup_screenshots_accepts_explicit_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _stub_setup_logging(monkeypatch)
    screenshots = tmp_path / "Screenshots"
    screenshots.mkdir()
    calls: list[tuple[Path, bool, int | None]] = []

    def fail_load_config():
        raise AssertionError("explicit cleanup path should not load saved config")

    monkeypatch.setattr(main_mod, "load_config", fail_load_config)
    monkeypatch.setattr(
        main_mod,
        "cleanup_appscout_screenshots",
        lambda path, *, delete=False, limit=None: (
            calls.append((path, delete, limit))
            or SimpleNamespace(
                scanned=1,
                markers_found=1,
                deleted=0,
                preserved=1,
                unstable=0,
                scan_errors=0,
                decode_errors=0,
                delete_failed=0,
                limited=False,
            )
        ),
    )

    def fail_qapplication(*_args, **_kwargs):
        raise AssertionError("cleanup command should not start the GUI")

    monkeypatch.setattr(main_mod, "QApplication", fail_qapplication)

    assert main_mod.main(["cleanup-screenshots", str(screenshots)]) == 0
    assert calls == [(screenshots, False, None)]


def test_main_cleanup_screenshots_reports_config_error_without_startup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(
        main_mod,
        "load_config",
        lambda: (_ for _ in ()).throw(ConfigError("Screenshots folder warning")),
    )

    def fail_qapplication(*_args, **_kwargs):
        raise AssertionError("cleanup command should not start the GUI")

    monkeypatch.setattr(main_mod, "QApplication", fail_qapplication)

    assert main_mod.main(["cleanup-screenshots"]) == 1
    assert "Screenshots folder warning" in capsys.readouterr().err


def test_control_quit_command_uses_quit_callback(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    class FakeSocket:
        def readAll(self):
            return SimpleNamespace(data=lambda: b"quit\n")

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def flush(self) -> None:
            calls.append("flush")

        def waitForBytesWritten(self, _timeout: int) -> None:
            calls.append("wait")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

    class FakeTimer:
        @staticmethod
        def singleShot(_interval: int, callback) -> None:
            calls.append("singleShot")
            callback()

    monkeypatch.setattr(main_mod, "QTimer", FakeTimer)

    main_mod._handle_control_command(FakeSocket(), lambda: calls.append("quit"))

    assert calls == ["write:ok", "flush", "wait", "disconnect", "singleShot", "quit"]


def test_control_quit_command_reports_blocked_without_quitting(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeSocket:
        def readAll(self):
            return SimpleNamespace(data=lambda: b"quit\n")

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def flush(self) -> None:
            calls.append("flush")

        def waitForBytesWritten(self, _timeout: int) -> None:
            calls.append("wait")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

    class FakeTimer:
        @staticmethod
        def singleShot(_interval: int, callback) -> None:
            calls.append("singleShot")
            callback()

    monkeypatch.setattr(main_mod, "QTimer", FakeTimer)

    main_mod._handle_control_command(
        FakeSocket(),
        lambda: calls.append("quit"),
        can_quit=lambda: False,
        quit_blocked=lambda: calls.append("blocked"),
    )

    assert calls == [
        "write:blocked",
        "flush",
        "wait",
        "disconnect",
        "singleShot",
        "blocked",
    ]


def test_control_quit_command_prepares_quit_before_ack(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeSocket:
        def readAll(self):
            return SimpleNamespace(data=lambda: b"quit\n")

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def flush(self) -> None:
            calls.append("flush")

        def waitForBytesWritten(self, _timeout: int) -> None:
            calls.append("wait")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

    class FakeTimer:
        @staticmethod
        def singleShot(_interval: int, callback) -> None:
            calls.append("singleShot")
            callback()

    monkeypatch.setattr(main_mod, "QTimer", FakeTimer)

    main_mod._handle_control_command(
        FakeSocket(),
        lambda: calls.append("quit"),
        can_quit=lambda: calls.append("can") or True,
        prepare_quit=lambda: calls.append("prepare") or True,
    )

    assert calls == [
        "can",
        "prepare",
        "write:ok",
        "flush",
        "wait",
        "disconnect",
        "singleShot",
        "quit",
    ]


def test_control_quit_command_reports_blocked_when_prepare_quit_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeSocket:
        def readAll(self):
            return SimpleNamespace(data=lambda: b"quit\n")

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def flush(self) -> None:
            calls.append("flush")

        def waitForBytesWritten(self, _timeout: int) -> None:
            calls.append("wait")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

    class FakeTimer:
        @staticmethod
        def singleShot(_interval: int, callback) -> None:
            calls.append("singleShot")
            callback()

    monkeypatch.setattr(main_mod, "QTimer", FakeTimer)

    main_mod._handle_control_command(
        FakeSocket(),
        lambda: calls.append("quit"),
        can_quit=lambda: calls.append("can") or True,
        prepare_quit=lambda: calls.append("prepare") or False,
        quit_blocked=lambda: calls.append("update-blocked"),
    )

    assert calls == [
        "can",
        "prepare",
        "write:blocked",
        "flush",
        "wait",
        "disconnect",
    ]


def test_control_quit_command_skips_prepare_when_can_quit_blocks(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeSocket:
        def readAll(self):
            return SimpleNamespace(data=lambda: b"quit\n")

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def flush(self) -> None:
            calls.append("flush")

        def waitForBytesWritten(self, _timeout: int) -> None:
            calls.append("wait")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

    class FakeTimer:
        @staticmethod
        def singleShot(_interval: int, callback) -> None:
            calls.append("singleShot")
            callback()

    monkeypatch.setattr(main_mod, "QTimer", FakeTimer)

    main_mod._handle_control_command(
        FakeSocket(),
        lambda: calls.append("quit"),
        can_quit=lambda: calls.append("can") or False,
        prepare_quit=lambda: calls.append("prepare") or True,
        quit_blocked=lambda: calls.append("blocked"),
    )

    assert calls == [
        "can",
        "write:blocked",
        "flush",
        "wait",
        "disconnect",
        "singleShot",
        "blocked",
    ]


def test_control_show_settings_command_uses_show_settings_callback(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeSocket:
        def readAll(self):
            return SimpleNamespace(data=lambda: b"show-settings\n")

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def flush(self) -> None:
            calls.append("flush")

        def waitForBytesWritten(self, _timeout: int) -> None:
            calls.append("wait")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

    class FakeTimer:
        @staticmethod
        def singleShot(_interval: int, callback) -> None:
            calls.append("singleShot")
            callback()

    monkeypatch.setattr(main_mod, "QTimer", FakeTimer)

    main_mod._handle_control_command(
        FakeSocket(),
        lambda: calls.append("quit"),
        lambda: calls.append("show"),
    )

    assert calls == ["write:ok", "flush", "wait", "disconnect", "singleShot", "show"]


def test_control_unknown_command_does_not_call_callbacks():
    calls: list[str] = []

    class FakeSocket:
        def readAll(self):
            return SimpleNamespace(data=lambda: b"bogus\n")

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def flush(self) -> None:
            calls.append("flush")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

    main_mod._handle_control_command(
        FakeSocket(),
        lambda: calls.append("quit"),
        lambda: calls.append("show"),
    )

    assert calls == ["write:unknown", "flush", "disconnect"]


def test_send_control_command_reports_ok_response(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    class FakeSocket:
        def connectToServer(self, server_name: str) -> None:
            calls.append(f"connect:{server_name}")

        def waitForConnected(self, timeout_ms: int) -> bool:
            calls.append(f"wait-connected:{timeout_ms}")
            return True

        def write(self, value: bytes) -> None:
            calls.append(f"write:{value.decode().strip()}")

        def waitForBytesWritten(self, timeout_ms: int) -> bool:
            calls.append(f"wait-written:{timeout_ms}")
            return True

        def waitForReadyRead(self, timeout_ms: int) -> bool:
            calls.append(f"wait-ready:{timeout_ms}")
            return True

        def readAll(self):
            calls.append("read")
            return SimpleNamespace(data=lambda: b"ok\n")

        def disconnectFromServer(self) -> None:
            calls.append("disconnect")

        def errorString(self) -> str:
            return "socket error"

    monkeypatch.setattr(main_mod, "QLocalSocket", FakeSocket)

    result = main_mod._send_control_command(main_mod.CONTROL_SHOW_SETTINGS_COMMAND)

    assert result.connected
    assert result.written
    assert result.response == b"ok"
    assert calls == [
        f"connect:{main_mod.CONTROL_SERVER_NAME}",
        "wait-connected:2000",
        "write:show-settings",
        "wait-written:2000",
        "wait-ready:500",
        "read",
        "disconnect",
    ]


def test_control_server_name_is_user_scoped_without_exposing_identity():
    alice = runtime_control_mod.scoped_control_server_name("DOMAIN\\Alice")
    bob = runtime_control_mod.scoped_control_server_name("DOMAIN\\Bob")

    assert alice.startswith(f"{runtime_control_mod.CONTROL_SERVER_BASENAME}.")
    assert bob.startswith(f"{runtime_control_mod.CONTROL_SERVER_BASENAME}.")
    assert alice != bob
    assert "alice" not in alice.casefold()
    assert "bob" not in bob.casefold()
    assert main_mod.CONTROL_OWNER_NAME == (
        f"Global\\{main_mod.CONTROL_SERVER_NAME}.Owner"
    )


def test_send_control_command_falls_back_to_legacy_endpoint(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeSocket:
        def __init__(self) -> None:
            self.server_name = ""

        def connectToServer(self, server_name: str) -> None:
            self.server_name = server_name
            calls.append(f"connect:{server_name}")

        def waitForConnected(self, _timeout_ms: int) -> bool:
            return self.server_name == main_mod.LEGACY_CONTROL_SERVER_NAME

        def write(self, _value: bytes) -> None:
            pass

        def waitForBytesWritten(self, _timeout_ms: int) -> bool:
            return True

        def waitForReadyRead(self, _timeout_ms: int) -> bool:
            return True

        def readAll(self):
            return SimpleNamespace(data=lambda: b"ok\n")

        def disconnectFromServer(self) -> None:
            pass

        def errorString(self) -> str:
            return "not connected"

    monkeypatch.setattr(main_mod, "QLocalSocket", FakeSocket)

    result = main_mod._send_control_command(main_mod.CONTROL_QUIT_COMMAND)

    assert result.response == b"ok"
    assert calls == [
        f"connect:{main_mod.CONTROL_SERVER_NAME}",
        f"connect:{main_mod.LEGACY_CONTROL_SERVER_NAME}",
    ]


@pytest.mark.skipif(main_mod.sys.platform != "win32", reason="Windows mutex contract")
def test_windows_runtime_owner_allows_exactly_one_concurrent_contender():
    owner_name = (
        f"Global\\{runtime_control_mod.CONTROL_SERVER_BASENAME}.Test.{time.time_ns()}"
    )
    start = threading.Barrier(3)
    release = threading.Barrier(3)

    def contend() -> bool:
        start.wait()
        owner = main_mod._acquire_runtime_owner(owner_name)
        release.wait()
        if owner is not None:
            owner.close()
            return True
        return False

    results: list[bool] = []
    threads = [
        threading.Thread(target=lambda: results.append(contend())) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    start.wait()
    release.wait()
    for thread in threads:
        thread.join()

    assert sorted(results) == [False, True]
    replacement = main_mod._acquire_runtime_owner(owner_name)
    assert replacement is not None
    replacement.close()


def test_control_server_sets_user_only_socket_option_before_listen(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeOwner:
        def close(self) -> None:
            calls.append("owner-close")

    class FakeServer:
        newConnection = FakeSignal()

        def __init__(self, _app) -> None:
            pass

        def setSocketOptions(self, option: object) -> None:
            calls.append(f"option:{option}")

        def listen(self, name: str) -> bool:
            calls.append(f"listen:{name}")
            return True

    class FakeLocalServer:
        SocketOption = SimpleNamespace(UserAccessOption="user-only")

        def __call__(self, app):
            return FakeServer(app)

    app = SimpleNamespace(aboutToQuit=FakeSignal())
    monkeypatch.setattr(main_mod, "QLocalServer", FakeLocalServer())
    monkeypatch.setattr(main_mod, "_acquire_runtime_owner", lambda: FakeOwner())

    server = main_mod._create_control_server(
        app,
        quit_app=lambda: None,
        show_settings=lambda: None,
    )

    assert calls[:2] == [
        "option:user-only",
        f"listen:{main_mod.CONTROL_SERVER_NAME}",
    ]
    assert getattr(server, "_applicant_scout_runtime_owner") is not None


def test_shutdown_running_instance_reports_blocked_quit(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: main_mod._ControlCommandResult(
            connected=True,
            written=True,
            response=b"blocked",
        ),
    )

    assert main_mod._shutdown_running_instance() == 1


@pytest.mark.parametrize("response", [None, b"unknown"])
def test_shutdown_running_instance_requires_ok_response(
    monkeypatch: pytest.MonkeyPatch,
    response: bytes | None,
):
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: main_mod._ControlCommandResult(
            connected=True,
            written=True,
            response=response,
        ),
    )

    assert main_mod._shutdown_running_instance() == 1


def test_deferred_gui_action_coalesces_requests_until_callback_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeTimer:
        @staticmethod
        def singleShot(_interval: int, callback) -> None:
            calls.append("singleShot")
            callback()

    monkeypatch.setattr(main_mod, "QTimer", FakeTimer)
    action = main_mod._DeferredGuiAction()

    action.request()
    action.request()

    assert calls == []

    action.set_callback(lambda: calls.append("show"))

    assert calls == ["singleShot", "show"]

    action.request()

    assert calls == ["singleShot", "show", "singleShot", "show"]


def test_create_control_server_detects_active_owner_before_stale_cleanup(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []
    _stub_runtime_owner(monkeypatch)

    class FakeServer:
        def __init__(self, _app) -> None:
            pass

        def listen(self, server_name: str) -> bool:
            calls.append(f"listen:{server_name}")
            return False

        def errorString(self) -> str:
            return "already listening"

    class FakeLocalServer:
        def __call__(self, app):
            return FakeServer(app)

        @staticmethod
        def removeServer(server_name: str) -> None:
            calls.append(f"remove:{server_name}")

    monkeypatch.setattr(main_mod, "QLocalServer", FakeLocalServer())
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda command, **_kwargs: (
            calls.append(command.decode())
            or SimpleNamespace(connected=True, written=True, response=b"ok")
        ),
    )

    with pytest.raises(main_mod._DuplicateInstanceFound):
        main_mod._create_control_server(
            object(),
            quit_app=lambda: None,
            show_settings=lambda: None,
        )

    assert calls == [f"listen:{main_mod.CONTROL_SERVER_NAME}", "show-settings"]


def test_main_duplicate_launch_exits_before_startup_when_instance_acknowledges(
    monkeypatch: pytest.MonkeyPatch,
):
    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("duplicate launch should exit before startup side effects")

    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=True,
            written=True,
            response=b"ok",
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", fail_if_called)
    monkeypatch.setattr(main_mod, "_load_startup_config", fail_if_called)
    monkeypatch.setattr(main_mod, "WCLAuth", fail_if_called)
    monkeypatch.setattr(main_mod, "WCLClient", fail_if_called)
    monkeypatch.setattr(main_mod, "OverlayWindow", fail_if_called)
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", fail_if_called)

    assert main_mod.main([]) == 0


def test_main_duplicate_manual_launch_without_response_fails_before_startup(
    monkeypatch: pytest.MonkeyPatch,
):
    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("unacknowledged duplicate response should stop startup")

    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=True,
            written=True,
            response=None,
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", fail_if_called)
    monkeypatch.setattr(main_mod, "_load_startup_config", fail_if_called)

    assert main_mod.main([]) == 1


def test_main_duplicate_manual_launch_unknown_response_fails_before_startup(
    monkeypatch: pytest.MonkeyPatch,
):
    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("unknown duplicate response should stop startup")

    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=True,
            written=True,
            response=b"unknown",
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", fail_if_called)
    monkeypatch.setattr(main_mod, "_load_startup_config", fail_if_called)

    assert main_mod.main([]) == 1


def test_main_wow_watcher_duplicate_defers_to_atomic_control_server(
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod,
        "_prepare_wow_watch_mode",
        lambda _args: ([], True, None),
    )
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("watch helpers must arbitrate through QLocalServer")
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod,
        "_create_control_server",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            main_mod._DuplicateInstanceFound
        ),
    )

    assert main_mod.main([main_mod.WATCH_WOW_ARG]) == 0


def test_main_duplicate_manual_launch_requests_settings_before_qapplication(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    _stub_setup_logging(monkeypatch, calls)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda command, **_kwargs: (
            calls.append(command.decode())
            or SimpleNamespace(connected=True, written=True, response=b"ok")
        ),
    )

    def fail_qapplication(*_args, **_kwargs):
        raise AssertionError("duplicate launch should not create QApplication")

    monkeypatch.setattr(main_mod, "QApplication", fail_qapplication)

    assert main_mod.main([]) == 0
    assert calls == ["logging", "show-settings"]


def test_main_duplicate_show_settings_arg_requests_settings_before_qapplication(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    _stub_setup_logging(monkeypatch, calls)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda command, **_kwargs: (
            calls.append(command.decode())
            or SimpleNamespace(connected=True, written=True, response=b"ok")
        ),
    )

    def fail_qapplication(*_args, **_kwargs):
        raise AssertionError("duplicate launch should not create QApplication")

    monkeypatch.setattr(main_mod, "QApplication", fail_qapplication)

    assert main_mod.main(["--show-settings"]) == 0
    assert calls == ["logging", "show-settings"]


def test_main_manual_launch_continues_when_no_control_server_exists(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            calls.append("app")

        def setApplicationName(self, _name: str) -> None:
            pass

        def quit(self) -> None:
            pass

    _stub_setup_logging(monkeypatch, calls)
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: (
            calls.append("control")
            or SimpleNamespace(connected=False, written=False, response=None)
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod,
        "_create_control_server",
        lambda *_args, **_kwargs: calls.append("server") or object(),
    )
    monkeypatch.setattr(
        main_mod,
        "_load_startup_config",
        lambda **_kwargs: calls.append("config") or None,
    )

    assert main_mod.main([]) == 1
    assert calls == ["logging", "control", "app", "server", "config"]


def test_main_surfaces_file_logging_setup_failure_after_qapplication_exists(
    monkeypatch: pytest.MonkeyPatch,
):
    warnings: list[tuple[str, str]] = []

    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

    monkeypatch.setattr(
        main_mod,
        "_setup_logging",
        lambda: "ApplicantScout could not start its private file log.",
    )
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=False,
            written=False,
            response=None,
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    monkeypatch.setattr(
        main_mod,
        "_create_control_server",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(main_mod, "_load_startup_config", lambda **_kwargs: None)

    assert main_mod.main([]) == 1
    assert warnings == [
        (
            "ApplicantScout logging",
            "ApplicantScout could not start its private file log.",
        )
    ]


def test_create_control_server_does_not_remove_server_after_no_response_probe(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []
    _stub_runtime_owner(monkeypatch)

    class FakeServer:
        def __init__(self, _app) -> None:
            pass

        def listen(self, server_name: str) -> bool:
            calls.append(f"listen:{server_name}")
            return False

        def errorString(self) -> str:
            return "already listening"

    class FakeLocalServer:
        def __call__(self, app):
            return FakeServer(app)

        @staticmethod
        def removeServer(server_name: str) -> None:
            calls.append(f"remove:{server_name}")

    monkeypatch.setattr(main_mod, "QLocalServer", FakeLocalServer())
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda command, **_kwargs: (
            calls.append(command.decode())
            or SimpleNamespace(connected=True, written=True, response=None)
        ),
    )

    with pytest.raises(main_mod._DuplicateInstanceFound):
        main_mod._create_control_server(
            object(),
            quit_app=lambda: None,
            show_settings=lambda: None,
        )

    assert calls == [
        f"listen:{main_mod.CONTROL_SERVER_NAME}",
        "show-settings",
    ]


def test_create_control_server_fails_closed_when_endpoint_cannot_be_reclaimed(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []
    _stub_runtime_owner(monkeypatch)

    class FakeServer:
        newConnection = SimpleNamespace(connect=lambda *_args: None)

        def __init__(self, _app) -> None:
            pass

        def listen(self, server_name: str) -> bool:
            calls.append(f"listen:{server_name}")
            return False

        def errorString(self) -> str:
            return "endpoint unavailable"

    class FakeLocalServer:
        def __call__(self, app):
            return FakeServer(app)

        @staticmethod
        def removeServer(server_name: str) -> None:
            calls.append(f"remove:{server_name}")

    monkeypatch.setattr(main_mod, "QLocalServer", FakeLocalServer())
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda command, **_kwargs: (
            calls.append(command.decode())
            or SimpleNamespace(connected=False, written=False, response=None)
        ),
    )

    with pytest.raises(
        main_mod._ControlServerUnavailable, match="endpoint unavailable"
    ):
        main_mod._create_control_server(
            object(),
            quit_app=lambda: None,
            show_settings=lambda: None,
        )

    assert calls == [
        f"listen:{main_mod.CONTROL_SERVER_NAME}",
        "show-settings",
        f"remove:{main_mod.CONTROL_SERVER_NAME}",
        f"listen:{main_mod.CONTROL_SERVER_NAME}",
    ]


def test_main_fails_closed_when_control_server_cannot_be_created(
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("startup config must not load without instance ownership")

    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=False,
            written=False,
            response=None,
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod,
        "_create_control_server",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            main_mod._ControlServerUnavailable("endpoint unavailable")
        ),
    )
    monkeypatch.setattr(main_mod, "_load_startup_config", fail_if_called)

    assert main_mod.main([]) == 1


def test_main_claims_control_server_before_loading_startup_config(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    calls: list[str] = []

    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

        def quit(self) -> None:
            pass

    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=False,
            written=False,
            response=None,
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod,
        "_create_control_server",
        lambda *_args, **_kwargs: calls.append("server") or object(),
    )
    monkeypatch.setattr(
        main_mod,
        "_load_startup_config",
        lambda **_kwargs: calls.append("config") or None,
    )
    caplog.set_level(logging.INFO, logger="applicant_scout")

    assert main_mod.main([]) == 1
    assert calls == ["server", "config"]
    assert (
        f"ApplicantScout Companion {main_mod.__version__} starting "
        in caplog.text
    )
    assert "packaged=False, watch_wow=False" in caplog.text


@pytest.fixture
def usage_main_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from unittest.mock import MagicMock
    import signal

    timeline: list[str] = []
    cfg = _cfg(tmp_path, screenshots_path=tmp_path / "Screenshots")
    usage_client = SimpleNamespace(
        record=lambda event: timeline.append(event),
        close=lambda: timeline.append("usage-close"),
    )

    def create_usage(state_dir, version, *, test_installation):
        assert state_dir == cfg.config_dir
        assert version == main_mod.__version__
        assert test_installation is False
        timeline.append("usage-init")
        return usage_client

    def load_startup(**_kwargs):
        timeline.append("config-ready")
        return cfg, cfg.screenshots_path, False

    _stub_setup_logging(monkeypatch)
    monkeypatch.delenv("APSCOUT_USAGE_TEST_INSTALLATION", raising=False)
    monkeypatch.setattr(main_mod, "UsageClient", create_usage)
    monkeypatch.setattr(main_mod, "user_config_path", lambda: cfg.config_dir / "config.env")
    monkeypatch.setattr(main_mod, "_load_startup_config", load_startup)
    # H1: the background verifier is real in this harness; keep its worker
    # hermetic (no subprocesses) while still proving it is scheduled.
    monkeypatch.setattr(
        main_mod, "run_bounded_screenshots_path_probe", lambda _path: None
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_discovery",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("a clean trusted path must not be rediscovered")
        ),
    )
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(main_mod, "_prepare_wow_watch_mode", lambda args: (args, False, None))
    monkeypatch.setattr(main_mod, "_send_control_command", lambda *_args, **_kwargs: SimpleNamespace(
        connected=False, written=False, response=None,
    ))
    monkeypatch.setattr(main_mod, "_create_control_server", lambda *_args, **_kwargs: (
        timeline.append("owned") or object()
    ))
    # Keep main's wiring and lifecycle real while replacing GUI/network/storage
    # dependencies. Timers do not execute callbacks in this harness.
    for name in (
        "QApplication", "QTimer", "_WowSyncStartupConfigurator", "WCLAuth",
        "CharacterCache", "LiveSnapshotCacheWriter", "WCLClient", "StateMachine",
        "_raiderio_reader_for_screenshots_path", "OverlayWindow", "_validate_oauth_async",
        "_app_icon", "UpdateSignals", "_UpdateHandoffRecoveryController",
    ):
        monkeypatch.setattr(main_mod, name, MagicMock())
    monkeypatch.setattr(signal, "signal", MagicMock())
    monkeypatch.setattr(main_mod, "_create_tray_controller", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_mod, "_restore_live_snapshot_cache", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(main_mod, "_start_initial_screenshot_watcher", lambda *_args, **_kwargs: None)
    run_loop = MagicMock(side_effect=lambda *_args, **_kwargs: timeline.append("event-loop") or 0)
    monkeypatch.setattr(main_mod, "_run_application_event_loop", run_loop)
    return SimpleNamespace(timeline=timeline, client=usage_client, run_loop=run_loop)


def test_diagnostics_follow_reader_replacement_without_initial_watcher(usage_main_harness):
    def run(*_args, **_kwargs):
        overlay = main_mod.OverlayWindow.return_value
        machine = main_mod.StateMachine.return_value
        overlay.set_diagnostic_sources.assert_called_once()
        watcher, reader = overlay.set_diagnostic_sources.call_args.args
        assert watcher() is None
        assert reader() is machine._rio_reader
        machine._rio_reader = object()
        assert reader() is machine._rio_reader
        return 0

    usage_main_harness.run_loop.side_effect = run
    assert main_mod.main([]) == 0


def test_main_usage_records_setup_only_after_config_ready_and_closes(usage_main_harness):
    assert main_mod.main([]) == 0
    assert usage_main_harness.timeline == [
        "owned", "usage-init", "config-ready", "setup_completed", "event-loop", "usage-close",
    ]


def test_main_usage_startup_cancel_closes_without_setup(
    usage_main_harness, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(main_mod, "_load_startup_config", lambda **_kwargs: None)
    assert main_mod.main([]) == 1
    assert usage_main_harness.timeline == ["owned", "usage-init", "usage-close"]
    usage_main_harness.run_loop.assert_not_called()


def test_main_usage_event_loop_error_still_closes(usage_main_harness):
    usage_main_harness.run_loop.side_effect = RuntimeError("event loop failed")
    with pytest.raises(RuntimeError, match="event loop failed"):
        main_mod.main([])
    assert usage_main_harness.timeline == [
        "owned", "usage-init", "config-ready", "setup_completed", "usage-close",
    ]


@pytest.mark.parametrize("mode", ["shutdown", "probe", "cleanup", "watch-exit", "duplicate"])
def test_main_usage_not_initialized_for_early_exit(
    usage_main_harness, monkeypatch: pytest.MonkeyPatch, mode: str,
):
    args: list[str] = []
    if mode == "shutdown":
        args = [main_mod.CONTROL_SHUTDOWN_ARG]
        monkeypatch.setattr(main_mod, "_shutdown_running_instance", lambda: 0)
    elif mode == "probe":
        args = [main_mod.SCREENSHOTS_PATH_PROBE_ARG, "path", "token"]
        monkeypatch.setattr(main_mod, "run_screenshots_path_probe_command", lambda *_args: 0)
    elif mode == "cleanup":
        args = ["cleanup-screenshots"]
        monkeypatch.setattr(main_mod, "_run_cleanup_screenshots_command", lambda *_args: 0)
    elif mode == "watch-exit":
        monkeypatch.setattr(main_mod, "_prepare_wow_watch_mode", lambda args: (args, True, 0))
    else:
        monkeypatch.setattr(main_mod, "_send_control_command", lambda *_args, **_kwargs: SimpleNamespace(
            connected=True, written=True, response=b"ok",
        ))
    assert main_mod.main(args) == 0
    assert usage_main_harness.timeline == []


def test_main_control_server_uses_guarded_quit_callback(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict[str, object] = {}

    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

        def quit(self) -> None:
            pass

    _stub_setup_logging(monkeypatch)
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=False,
            written=False,
            response=None,
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)

    def fake_create_control_server(*_args, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(main_mod, "_create_control_server", fake_create_control_server)
    monkeypatch.setattr(main_mod, "_load_startup_config", lambda **_kwargs: None)

    assert main_mod.main([]) == 1
    assert captured["quit_app"].__name__ == "_quit_application"
    assert captured["can_quit"].__name__ == "_can_control_quit_application"
    assert captured["prepare_quit"].__name__ == "_prepare_control_quit_application"
    assert captured["quit_blocked"].__name__ == "_show_update_quit_blocked"


def test_load_startup_config_marks_whether_first_run_setup_was_shown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    incomplete_cfg = _cfg(tmp_path)
    incomplete_cfg.wcl_client_id = ""
    ready_cfg = _cfg(tmp_path, screenshots_path=tmp_path / "Screenshots")
    calls: list[str] = []

    configs = iter([incomplete_cfg, ready_cfg])
    monkeypatch.setattr(main_mod, "load_config", lambda: next(configs))
    monkeypatch.setattr(
        main_mod,
        "_run_first_run_settings",
        lambda *_args, **_kwargs: calls.append("settings") or True,
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda path: calls.append(f"probe:{path}") or None,
    )

    loaded = main_mod._load_startup_config()

    assert loaded == (ready_cfg, tmp_path / "Screenshots", True)
    assert calls == ["settings", f"probe:{tmp_path / 'Screenshots'}"]


def test_load_startup_config_routes_disconnected_storage_through_bounded_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = Path(r"\\offline-server\wow\_retail_\Screenshots")
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    calls: list[str] = []

    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda path: (
            calls.append(f"probe:{path}")
            or "Screenshots folder warning: path check timed out."
        ),
    )
    monkeypatch.setattr(
        main_mod,
        "resolve_screenshots_path",
        lambda _cfg: (_ for _ in ()).throw(
            AssertionError("startup must not synchronously probe configured storage")
        ),
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda *_args: calls.append("warning"),
    )
    monkeypatch.setattr(
        main_mod,
        "_run_first_run_settings",
        lambda *_args, **_kwargs: calls.append("settings") or False,
    )

    loaded = main_mod._load_startup_config()

    assert loaded is None
    assert calls == [f"probe:{screenshots}", "warning", "settings"]


@pytest.mark.parametrize("client_name", ["_retail_", "_ptr_"])
def test_load_startup_config_repairs_moved_wow_without_rewriting_other_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, client_name: str,
):
    old = tmp_path / "old" / "World of Warcraft" / client_name / "Screenshots"
    new = tmp_path / "new" / "World of Warcraft" / client_name / "Screenshots"
    cfg = _cfg(tmp_path, screenshots_path=old)
    assert cfg.config_path is not None
    cfg.config_path.parent.mkdir()
    original = 'WCL_CLIENT_SECRET="example"\nCUSTOM_SETTING="keep me"\n'
    cfg.config_path.write_text(
        original + config_mod._env_line("APSCOUT_SCREENSHOTS_PATH", str(old)),
        encoding="utf-8",
    )
    monkeypatch.delenv("APSCOUT_SCREENSHOTS_PATH", raising=False)
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(main_mod, "run_bounded_discovery", lambda path: new if path == old else None)
    monkeypatch.setattr(
        main_mod, "run_bounded_screenshots_path_probe",
        lambda path: None if path == new else (
            f"Screenshots folder warning: {client_name} folder does not exist."
        ),
    )
    monkeypatch.setattr(
        main_mod.QMessageBox, "warning",
        lambda *_args: pytest.fail("A unique moved install should not require setup"),
    )

    loaded = main_mod._load_startup_config()

    assert loaded is not None
    assert loaded[0].screenshots_path == new
    assert loaded[1:] == (new, False)
    assert cfg.config_path.read_text(encoding="utf-8") == (
        original + f"APSCOUT_SCREENSHOTS_PATH={json.dumps(str(new))}\n"
    )


def test_load_startup_config_preserves_valid_selected_retail_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    retail = _retail_root(tmp_path) / "Screenshots"
    cfg = _cfg(tmp_path, screenshots_path=retail)
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod, "run_bounded_screenshots_path_probe", lambda _path: None,
    )
    monkeypatch.setattr(
        main_mod, "run_bounded_discovery",
        lambda _path: pytest.fail("A valid selected client must not be rediscovered"),
    )

    assert main_mod._load_startup_config() == (cfg, retail, False)


def test_load_startup_config_prompts_for_saved_suspicious_screenshots_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    bad_cfg = _cfg(tmp_path, screenshots_path=tmp_path / "not-wow" / "Shots")
    root = _retail_root(tmp_path)
    (root / "WTF").mkdir(parents=True)
    ready_cfg = _cfg(tmp_path, screenshots_path=root / "Screenshots")
    configs = iter([bad_cfg, ready_cfg])
    calls: list[str] = []

    monkeypatch.setattr(main_mod, "load_config", lambda: next(configs))
    monkeypatch.setattr(
        main_mod,
        "_run_first_run_settings",
        lambda *_args, **_kwargs: calls.append("settings") or True,
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda *_args, **_kwargs: calls.append("warning"),
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda path: (
            calls.append(f"probe:{path}")
            or (
                "Screenshots folder warning: invalid saved path."
                if path == bad_cfg.screenshots_path
                else None
            )
        ),
    )

    loaded = main_mod._load_startup_config()

    assert loaded == (ready_cfg, root / "Screenshots", True)
    assert calls == [
        f"probe:{bad_cfg.screenshots_path}",
        "warning",
        "settings",
        f"probe:{ready_cfg.screenshots_path}",
    ]


def test_load_startup_config_rejects_suspicious_process_env_override_without_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    bad_path = tmp_path / "not-wow" / "Shots"
    cfg = _cfg(tmp_path, screenshots_path=bad_path)
    calls: list[str] = []

    monkeypatch.setenv("APSCOUT_SCREENSHOTS_PATH", str(bad_path))
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "_run_first_run_settings",
        lambda *_args, **_kwargs: calls.append("settings") or True,
    )
    monkeypatch.setattr(
        main_mod,
        "_show_config_error",
        lambda message: calls.append(message),
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda _path: "Screenshots folder warning: invalid environment path.",
    )

    loaded = main_mod._load_startup_config()

    assert loaded is None
    assert calls
    assert "APSCOUT_SCREENSHOTS_PATH" in calls[0]
    assert calls == [calls[0]]


def test_load_startup_config_rejects_nested_process_env_override_without_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _retail_root(tmp_path)
    (root / "Interface" / "AddOns").mkdir(parents=True)
    bad_path = root / "Interface" / "AddOns" / "SomeAddon" / "Screenshots"
    cfg = _cfg(tmp_path, screenshots_path=bad_path)
    calls: list[str] = []

    monkeypatch.setenv("APSCOUT_SCREENSHOTS_PATH", str(bad_path))
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "_run_first_run_settings",
        lambda *_args, **_kwargs: calls.append("settings") or True,
    )
    monkeypatch.setattr(
        main_mod,
        "_show_config_error",
        lambda message: calls.append(message),
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda _path: "Screenshots folder warning: invalid environment path.",
    )

    loaded = main_mod._load_startup_config()

    assert loaded is None
    assert calls
    assert "APSCOUT_SCREENSHOTS_PATH" in calls[0]
    assert calls == [calls[0]]


def test_show_settings_on_start_opens_for_manual_launch_or_explicit_arg():
    assert main_mod._should_show_settings_on_start(
        ["--show-settings"], startup_settings_shown=False, wow_watch_mode=True
    )
    assert main_mod._should_show_settings_on_start(
        [], startup_settings_shown=False, wow_watch_mode=False
    )
    assert not main_mod._should_show_settings_on_start(
        [], startup_settings_shown=False, wow_watch_mode=True
    )
    assert not main_mod._should_show_settings_on_start(
        ["--show-settings"], startup_settings_shown=True, wow_watch_mode=False
    )


def test_duplicate_launch_command_only_notifies_manual_owner():
    assert main_mod._duplicate_launch_command([], wow_watch_mode=False) == (
        main_mod.CONTROL_SHOW_SETTINGS_COMMAND
    )
    assert (
        main_mod._duplicate_launch_command(
            [main_mod.SHOW_SETTINGS_ARG], wow_watch_mode=False
        )
        == main_mod.CONTROL_SHOW_SETTINGS_COMMAND
    )
    assert main_mod._duplicate_launch_command([], wow_watch_mode=True) is None
    assert (
        main_mod._duplicate_launch_command(
            [main_mod.SHOW_SETTINGS_ARG], wow_watch_mode=True
        )
        is None
    )


def test_wow_watch_mode_exits_if_sync_is_disabled_while_waiting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    enabled_cfg = _cfg(tmp_path)
    enabled_cfg.sync_with_wow = True
    disabled_cfg = _cfg(tmp_path)
    disabled_cfg.sync_with_wow = False
    configs = iter([enabled_cfg, disabled_cfg])
    checks: list[str] = []
    shortcut_calls: list[bool] = []

    monkeypatch.setattr(main_mod, "load_config", lambda: next(configs))
    monkeypatch.setattr(
        main_mod, "is_wow_running", lambda: checks.append("wow") or False
    )
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled: shortcut_calls.append(enabled),
    )

    args, watch_mode, early_exit = main_mod._prepare_wow_watch_mode(["--watch-wow"])

    assert args == []
    assert not watch_mode
    assert early_exit == 0
    assert checks == ["wow"]
    assert shortcut_calls == [False]


def test_wow_watch_mode_removes_stale_shortcut_when_sync_starts_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = False
    shortcut_calls: list[bool] = []
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled: shortcut_calls.append(enabled),
    )

    args, watch_mode, early_exit = main_mod._prepare_wow_watch_mode(["--watch-wow"])

    assert args == []
    assert not watch_mode
    assert early_exit == 0
    assert shortcut_calls == [False]


def test_wow_watch_mode_exits_if_companion_is_already_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = True
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(main_mod, "is_wow_running", lambda: True)
    monkeypatch.setattr(main_mod, "_has_running_instance", lambda: True)

    _args, watch_mode, early_exit = main_mod._prepare_wow_watch_mode(["--watch-wow"])

    assert not watch_mode
    assert early_exit == 0


def test_wow_watch_mode_keeps_waiting_when_companion_is_running_before_wow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = True
    wow_checks = iter([False, True])
    checks: list[str] = []

    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "is_wow_running",
        lambda: checks.append("wow") or next(wow_checks),
    )
    monkeypatch.setattr(main_mod, "_has_running_instance", lambda: True)
    monkeypatch.setattr(main_mod.time, "sleep", lambda _seconds: None)

    _args, watch_mode, early_exit = main_mod._prepare_wow_watch_mode(["--watch-wow"])

    assert checks == ["wow", "wow"]
    assert not watch_mode
    assert early_exit == 0


def test_first_run_settings_with_wow_sync_enabled_starts_current_session_watcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = True
    calls: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def exec(self):
            return main_mod.QDialog.DialogCode.Accepted

        def values(self):
            class Values:
                wcl_client_id = "client"
                wcl_client_secret = "secret"
                region = "EU"
                screenshots_path = str(tmp_path / "Screenshots")
                metric_preferences = cfg.metric_preferences
                sync_with_wow = True

            return Values()

    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: object())
    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **_kwargs: calls.append("save")
    )
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda _enabled, **_kwargs: calls.append("shortcut"),
    )
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
        raising=False,
    )

    assert main_mod._run_first_run_settings(
        cfg,
    )
    assert calls == ["save", "shortcut", "watcher:False"]


def test_first_run_wow_sync_disable_stops_current_session_watcher_after_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = True
    calls: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def exec(self):
            return main_mod.QDialog.DialogCode.Accepted

        def values(self):
            class Values:
                wcl_client_id = "client"
                wcl_client_secret = "secret"
                region = "EU"
                screenshots_path = str(tmp_path / "Screenshots")
                metric_preferences = cfg.metric_preferences
                sync_with_wow = False

            return Values()

    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: object())
    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **_kwargs: calls.append("save")
    )
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled, **_kwargs: calls.append(f"shortcut:{enabled}"),
    )
    monkeypatch.setattr(
        main_mod,
        "stop_current_session_watcher",
        lambda: calls.append("watcher-stop") or True,
        raising=False,
    )

    assert main_mod._run_first_run_settings(
        cfg,
    )
    assert calls == ["save", "shortcut:False", "watcher-stop"]


def test_persist_settings_values_preserves_process_env_overridden_saved_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    saved_shots = tmp_path / "saved" / "World of Warcraft" / "_retail_" / "Screenshots"
    env_shots = tmp_path / "env" / "World of Warcraft" / "_retail_" / "Screenshots"
    for path in (saved_shots, env_shots):
        (path.parent / "Interface" / "AddOns").mkdir(parents=True)
        path.mkdir(parents=True)
    config_path = save_config_values(
        wcl_client_id="saved-client",
        wcl_client_secret="saved-secret",
        region="EU",
        screenshots_path=str(saved_shots),
        metric_preferences=MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=False,
        ),
        sync_with_wow=False,
    )
    monkeypatch.setenv("WCL_CLIENT_ID", "env-client")
    monkeypatch.setenv("WCL_CLIENT_SECRET", "env-secret")
    monkeypatch.setenv("APSCOUT_SCREENSHOTS_PATH", str(env_shots))
    monkeypatch.setenv("APSCOUT_FETCH_MPLUS", "0")
    monkeypatch.setenv("APSCOUT_FETCH_RAID_NORMAL", "1")
    monkeypatch.setenv("APSCOUT_SYNC_WITH_WOW", "1")
    cfg = load_config()
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region="US",
        screenshots_path=str(cfg.screenshots_path),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)
    saved = config_mod._read_env_file(config_path)

    assert saved["WCL_CLIENT_ID"] == "saved-client"
    assert saved["WCL_CLIENT_SECRET"] == "saved-secret"
    assert saved["APSCOUT_SCREENSHOTS_PATH"] == str(saved_shots)
    assert saved["APSCOUT_FETCH_MPLUS"] == "1"
    assert saved["APSCOUT_FETCH_RAID_NORMAL"] == "0"
    assert saved["APSCOUT_SYNC_WITH_WOW"] == "0"
    assert saved["APSCOUT_REGION"] == "US"


def test_settings_env_override_keys_includes_cache_ttl_seconds(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("APSCOUT_CACHE_TTL_SECONDS", "60")

    assert "APSCOUT_CACHE_TTL_SECONDS" in main_mod._settings_env_override_keys()


def test_persist_settings_values_preserves_saved_cache_ttl_when_env_override_active(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    config_path = save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        cache_ttl_seconds=43200,
        metric_preferences=MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=False,
        ),
    )
    monkeypatch.setenv("APSCOUT_CACHE_TTL_SECONDS", "60")
    cfg = load_config()
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)
    saved = config_mod._read_env_file(config_path)

    assert saved["APSCOUT_CACHE_TTL_SECONDS"] == "43200"


def test_persist_settings_values_does_not_persist_env_only_cache_ttl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    config_path = save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        metric_preferences=MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=False,
        ),
    )
    monkeypatch.setenv("APSCOUT_CACHE_TTL_SECONDS", "60")
    cfg = load_config()
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)
    saved = config_mod._read_env_file(config_path)

    assert "APSCOUT_CACHE_TTL_SECONDS" not in saved


def test_persisted_config_snapshot_restores_exact_bytes(tmp_path: Path):
    cfg = _cfg(tmp_path)
    original = b'# comment\r\nAPSCOUT_CACHE_TTL_SECONDS="43200"\r\n'
    assert cfg.config_path is not None
    cfg.config_path.parent.mkdir(parents=True)
    cfg.config_path.write_bytes(original)
    snapshot = main_mod._capture_persisted_config_snapshot(cfg)
    cfg.config_path.write_bytes(b'APSCOUT_CACHE_TTL_SECONDS="60"\n')

    main_mod._restore_persisted_config_snapshot(snapshot)

    assert cfg.config_path.read_bytes() == original


def test_persist_settings_values_repairs_invalid_saved_cache_ttl_masked_by_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    config_path = save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        metric_preferences=MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=False,
        ),
    )
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "APSCOUT_CACHE_TTL_SECONDS=not-an-int\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("APSCOUT_CACHE_TTL_SECONDS", "60")
    cfg = load_config()
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)
    saved = config_mod._read_env_file(config_path)

    assert "APSCOUT_CACHE_TTL_SECONDS" not in saved


def test_persist_settings_values_writes_to_cfg_config_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.config_path = tmp_path / "custom.env"
    saved: dict[str, object] = {}
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path="",
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=cfg.sync_with_wow,
    )

    monkeypatch.setattr(main_mod, "read_user_config_values", lambda _path: {})
    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **kwargs: saved.update(kwargs)
    )

    main_mod._persist_settings_values(cfg, values, apply_credentials=False)

    assert saved["config_path"] == cfg.config_path


def test_first_run_wow_sync_enable_save_failure_does_not_touch_shortcut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = False
    calls: list[str] = []
    warnings: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def exec(self):
            return main_mod.QDialog.DialogCode.Accepted

        def values(self):
            class Values:
                wcl_client_id = "client"
                wcl_client_secret = "secret"
                region = "EU"
                screenshots_path = str(tmp_path / "Screenshots")
                metric_preferences = cfg.metric_preferences
                sync_with_wow = True

            return Values()

    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: object())
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled, **_kwargs: calls.append(f"shortcut:{enabled}"),
    )
    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: (
            calls.append("save") or (_ for _ in ()).throw(RuntimeError("save failed"))
        ),
    )
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
        raising=False,
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda _parent, _title, message: warnings.append(message),
    )

    assert not main_mod._run_first_run_settings(
        cfg,
    )
    assert calls == ["save"]
    assert len(warnings) == 1
    assert "save failed" in warnings[0]


def test_first_run_wow_sync_disable_save_failure_does_not_touch_shortcut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = True
    calls: list[str] = []
    warnings: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def exec(self):
            return main_mod.QDialog.DialogCode.Accepted

        def values(self):
            class Values:
                wcl_client_id = "client"
                wcl_client_secret = "secret"
                region = "EU"
                screenshots_path = str(tmp_path / "Screenshots")
                metric_preferences = cfg.metric_preferences
                sync_with_wow = False

            return Values()

    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: object())
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled, **_kwargs: calls.append(f"shortcut:{enabled}"),
    )
    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: (
            calls.append("save") or (_ for _ in ()).throw(RuntimeError("save failed"))
        ),
    )
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
        raising=False,
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda _parent, _title, message: warnings.append(message),
    )

    assert not main_mod._run_first_run_settings(
        cfg,
    )
    assert calls == ["save"]
    assert len(warnings) == 1
    assert "save failed" in warnings[0]


def test_first_run_wow_sync_save_failure_warns_when_rollback_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = False
    calls: list[str] = []
    warnings: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def exec(self):
            return main_mod.QDialog.DialogCode.Accepted

        def values(self):
            class Values:
                wcl_client_id = "client"
                wcl_client_secret = "secret"
                region = "EU"
                screenshots_path = str(tmp_path / "Screenshots")
                metric_preferences = cfg.metric_preferences
                sync_with_wow = True

            return Values()

    def restore(_snapshot) -> None:
        calls.append("restore-config")
        raise RuntimeError("rollback failed")

    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: object())
    monkeypatch.setattr(main_mod, "_restore_persisted_config_snapshot", restore)
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled, **_kwargs: calls.append(f"shortcut:{enabled}"),
    )
    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: (
            calls.append("save") or (_ for _ in ()).throw(RuntimeError("save failed"))
        ),
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda _parent, _title, message: warnings.append(message),
    )

    assert not main_mod._run_first_run_settings(
        cfg,
    )
    assert calls == ["save", "restore-config"]
    assert len(warnings) == 1
    assert "save failed" in warnings[0]
    assert "rollback failed" in warnings[0]


def test_first_run_wow_sync_failure_does_not_persist_enabled_sync(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    calls: list[str] = []
    warnings: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def exec(self):
            return main_mod.QDialog.DialogCode.Accepted

        def values(self):
            class Values:
                wcl_client_id = "client"
                wcl_client_secret = "secret"
                region = "EU"
                screenshots_path = str(tmp_path / "Screenshots")
                metric_preferences = cfg.metric_preferences
                sync_with_wow = True

            return Values()

    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: object())
    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **_kwargs: calls.append("save")
    )
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda _enabled, **_kwargs: (_ for _ in ()).throw(RuntimeError("shortcut failed")),
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda _parent, _title, message: warnings.append(message),
    )

    assert not main_mod._run_first_run_settings(
        cfg,
    )
    assert calls == ["save"]
    assert cfg.config_path is not None and not cfg.config_path.exists()
    assert len(warnings) == 1
    assert "shortcut failed" in warnings[0]


def test_first_run_wow_sync_disable_cleanup_failure_still_saves_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    calls: list[str] = []
    warnings: list[str] = []

    class FakeDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def setWindowIcon(self, _icon) -> None:
            pass

        def exec(self):
            return main_mod.QDialog.DialogCode.Accepted

        def values(self):
            class Values:
                wcl_client_id = "client"
                wcl_client_secret = "secret"
                region = "EU"
                screenshots_path = str(tmp_path / "Screenshots")
                metric_preferences = cfg.metric_preferences
                sync_with_wow = False

            return Values()

    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: object())
    monkeypatch.setattr(
        main_mod, "save_config_values", lambda **_kwargs: calls.append("save")
    )
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda _enabled, **_kwargs: (_ for _ in ()).throw(RuntimeError("shortcut cleanup failed")),
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda _parent, _title, message: warnings.append(message),
    )

    assert main_mod._run_first_run_settings(
        cfg,
    )
    assert calls == ["save"]
    assert len(warnings) == 1
    assert "Settings were saved" in warnings[0]
    assert "shortcut cleanup failed" in warnings[0]


def test_wow_sync_startup_config_async_defers_shortcut_mutation_off_caller():
    workers = []
    calls: list[bool] = []

    configurator = main_mod._WowSyncStartupConfigurator(
        runner=workers.append,
        configure=lambda enabled: calls.append(enabled),
    )
    configurator.request(True)

    assert calls == []
    assert len(workers) == 1

    workers[0]()

    assert calls == [True]


def test_wow_sync_startup_config_async_skips_stale_queued_shortcut_work():
    workers = []
    calls: list[bool] = []

    configurator = main_mod._WowSyncStartupConfigurator(
        runner=workers.append,
        configure=lambda enabled: calls.append(enabled),
    )
    configurator.request(True)
    configurator.request(False)

    workers[0]()
    workers[1]()

    assert calls == [False]


def test_wow_sync_startup_config_async_reports_current_worker_failure():
    workers = []
    notifications = []
    errors: list[Exception] = []

    def configure(_enabled: bool) -> None:
        raise RuntimeError("shortcut failed")

    configurator = main_mod._WowSyncStartupConfigurator(
        runner=workers.append,
        configure=configure,
        notify=notifications.append,
    )
    configurator.request(True, on_error=errors.append)

    workers[0]()

    assert errors == []
    assert len(notifications) == 1

    notifications[0]()

    assert len(errors) == 1
    assert "shortcut failed" in str(errors[0])


def test_wow_sync_startup_config_suppresses_error_stale_before_gui_delivery():
    workers = []
    notifications = []
    errors: list[Exception] = []

    def configure(enabled: bool) -> None:
        if enabled:
            raise RuntimeError("stale shortcut failure")

    configurator = main_mod._WowSyncStartupConfigurator(
        runner=workers.append,
        configure=configure,
        notify=notifications.append,
    )
    configurator.request(True, on_error=errors.append)
    workers[0]()
    assert len(notifications) == 1

    configurator.request(False, on_error=errors.append)
    workers[1]()
    notifications[0]()

    assert errors == []
    assert configurator.close() is None


def test_wow_sync_startup_config_close_reconciles_latest_queued_request():
    workers = []
    calls: list[bool] = []
    configurator = main_mod._WowSyncStartupConfigurator(
        runner=workers.append,
        configure=lambda enabled: calls.append(enabled),
    )
    configurator.request(True)

    assert configurator.close() is None
    workers[0]()

    assert calls == [True]


def test_wow_sync_startup_config_starts_tracked_thread_under_close_lock(
    monkeypatch: pytest.MonkeyPatch,
):
    starts_under_close_lock: list[bool] = []
    calls: list[bool] = []

    class InspectingThread:
        def __init__(self, *, target, name: str, daemon: bool) -> None:
            self._target = target
            self.name = name
            self.daemon = daemon

        def start(self) -> None:
            starts_under_close_lock.append(configurator._close_lock.locked())
            self._target()

        def join(self) -> None:
            raise AssertionError(
                "completed tracked thread must be removed before close"
            )

    monkeypatch.setattr(main_mod.threading, "Thread", InspectingThread)
    configurator = main_mod._WowSyncStartupConfigurator(
        configure=lambda enabled: calls.append(enabled),
    )

    configurator.request(True)

    assert starts_under_close_lock == [True]
    assert calls == [True]
    assert configurator.close() is None


def test_wow_sync_startup_config_skips_duplicate_latest_physical_state():
    workers = []
    calls: list[bool] = []
    configurator = main_mod._WowSyncStartupConfigurator(
        runner=workers.append,
        configure=lambda enabled: calls.append(enabled),
    )
    configurator.request(True)
    workers[0]()
    configurator.request(False)
    configurator.request(True)

    workers[1]()
    workers[2]()

    assert calls == [True]
    assert configurator.close() is None


def test_wow_sync_startup_config_close_retries_latest_failed_request():
    workers = []
    calls: list[bool] = []

    def configure(enabled: bool) -> None:
        calls.append(enabled)
        if len(calls) == 1:
            raise RuntimeError("transient shortcut failure")

    configurator = main_mod._WowSyncStartupConfigurator(
        runner=workers.append,
        configure=configure,
    )
    configurator.request(True)
    workers[0]()

    assert configurator.close() is None
    assert calls == [True, True]


def test_wow_sync_startup_config_close_corrects_inflight_stale_mutation():
    entered = threading.Event()
    release = threading.Event()
    close_started = threading.Event()
    calls: list[bool] = []

    def configure(enabled: bool) -> None:
        calls.append(enabled)
        if enabled:
            entered.set()
            assert release.wait(timeout=5.0)

    configurator = main_mod._WowSyncStartupConfigurator(configure=configure)
    configurator.request(True)
    assert entered.wait(timeout=5.0)
    configurator.request(False)

    def close() -> None:
        close_started.set()
        assert configurator.close() is None

    closer = threading.Thread(target=close)
    closer.start()
    assert close_started.wait(timeout=5.0)
    release.set()
    closer.join(timeout=5.0)

    assert not closer.is_alive()
    assert calls == [True, False]


def test_wow_sync_startup_config_delivers_real_worker_error_on_gui_thread():
    script = r"""
import os
import threading

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from applicant_scout.__main__ import _WowSyncStartupConfigurator

app = QApplication([])
deliveries = []

def configure(_enabled):
    raise RuntimeError("shortcut failed")

def on_error(exc):
    deliveries.append((str(exc), threading.current_thread() is threading.main_thread()))
    app.quit()

configurator = _WowSyncStartupConfigurator(app, configure=configure)
configurator.request(True, on_error=on_error)
QTimer.singleShot(5000, app.quit)
app.exec()
print(f"deliveries={deliveries!r}")
configurator.close()
raise SystemExit(0 if deliveries == [("shortcut failed", True)] else 2)
"""
    env = dict(main_mod.os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"

    completed = main_mod.subprocess.run(
        [main_mod.sys.executable, "-c", script],
        cwd=Path.cwd(),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "deliveries=[('shortcut failed', True)]" in completed.stdout


def test_settings_change_applies_wow_sync_runtime_without_startup_shortcut_on_caller_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    screenshots = _valid_screenshots_dir(tmp_path)
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    cfg.sync_with_wow = False
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=True,
    )
    calls: list[str] = []
    timer = object()

    monkeypatch.setattr(
        main_mod, "_persist_settings_values", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda _enabled: (_ for _ in ()).throw(
            AssertionError("startup shortcut mutation must be async")
        ),
    )
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
    )
    monkeypatch.setattr(
        main_mod,
        "_start_wow_lifecycle_timer",
        lambda *_args, **_kwargs: calls.append("timer-start") or timer,
    )

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=False,
        auth=object(),
        wcl_client=SimpleNamespace(
            region=cfg.region, reconfigure_auth=lambda _auth: None
        ),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: None,
        ),
        watcher=object(),
        current_screenshots_dir=screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=None,
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert result.cfg.sync_with_wow is True
    assert result.wow_exit_timer is timer
    assert calls == ["watcher:False", "timer-start"]


def test_settings_change_disable_wow_sync_keeps_saved_config_when_helper_stop_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    screenshots = _valid_screenshots_dir(tmp_path)
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    cfg.sync_with_wow = True
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(screenshots),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=False,
    )
    calls: list[str] = []

    class FakeTimer:
        def stop(self) -> None:
            calls.append("timer-stop")

        def deleteLater(self) -> None:
            calls.append("timer-delete")

    def fail_stop() -> bool:
        calls.append("watcher-stop")
        raise RuntimeError("stop failed")

    monkeypatch.setattr(
        main_mod,
        "_persist_settings_values",
        lambda *_args, **_kwargs: calls.append("persist-new"),
    )
    monkeypatch.setattr(
        main_mod,
        "_restore_persisted_config_snapshot",
        lambda _snapshot: calls.append("rollback-old"),
    )
    monkeypatch.setattr(
        main_mod,
        "stop_current_session_watcher",
        fail_stop,
        raising=False,
    )
    caplog.set_level(logging.WARNING, logger="applicant_scout")

    result = _apply_settings_change(
        app=object(),
        cfg=cfg,
        values=values,
        apply_credentials=False,
        auth=object(),
        wcl_client=SimpleNamespace(
            region=cfg.region, reconfigure_auth=lambda _auth: None
        ),
        region_runtime=main_mod._WCLRegionRuntime(cfg.region),
        window=SimpleNamespace(
            apply_metric_preferences=lambda *_args, **_kwargs: None,
            bump_wcl_runtime_generation=lambda: None,
        ),
        watcher=object(),
        current_screenshots_dir=screenshots,
        machine=object(),
        decode_failed_callback=lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        wow_exit_timer=FakeTimer(),
        quit_app=lambda: None,
        can_quit=lambda: True,
    )

    assert result.cfg.sync_with_wow is False
    assert result.wow_exit_timer is None
    assert calls == ["persist-new", "watcher-stop", "timer-stop", "timer-delete"]
    assert "rollback-old" not in calls
    assert "stop failed" in caplog.text


def test_settings_change_keeps_active_wow_timer_when_screenshot_replacement_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, qapp,
):
    screenshots = _valid_screenshots_dir(tmp_path)
    cfg = _cfg(tmp_path, screenshots_path=screenshots)
    cfg.sync_with_wow = True
    new_root = tmp_path / "Other World of Warcraft" / "_retail_"
    (new_root / "Interface" / "AddOns").mkdir(parents=True)
    values = SimpleNamespace(
        wcl_client_id=cfg.wcl_client_id,
        wcl_client_secret=cfg.wcl_client_secret,
        region=cfg.region,
        screenshots_path=str(new_root / "Screenshots"),
        metric_preferences=cfg.metric_preferences,
        sync_with_wow=False,
    )
    calls: list[str] = []
    timer = main_mod._start_wow_lifecycle_timer(qapp, has_seen_wow=True)
    lifecycle_state = timer._applicant_scout_wow_lifecycle_state
    timer.start(60_000)
    active_watcher = object()

    def fail_replacement(*_args, **_kwargs):
        raise RuntimeError("could not start replacement observer")

    monkeypatch.setattr(main_mod, "_replace_screenshots_runtime", fail_replacement)
    monkeypatch.setattr(main_mod, "_persist_settings_values", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_mod, "_restore_persisted_config_snapshot", lambda _snapshot: None)
    monkeypatch.setattr(main_mod, "stop_current_session_watcher", lambda: calls.append("stop") or True)
    monkeypatch.setattr(main_mod, "start_wow_sync_watcher", lambda **_kwargs: calls.append("start"))
    monkeypatch.setattr(main_mod, "_start_wow_lifecycle_timer", lambda *_args, **_kwargs: main_mod.QTimer())

    def apply():
        return _apply_settings_change(
            app=qapp,
            cfg=cfg,
            values=values,
            apply_credentials=False,
            auth=object(),
            wcl_client=SimpleNamespace(region=cfg.region),
            region_runtime=main_mod._WCLRegionRuntime(cfg.region),
            window=SimpleNamespace(apply_metric_preferences=lambda _prefs: None),
            watcher=active_watcher,
            current_screenshots_dir=screenshots,
            machine=object(),
            decode_failed_callback=lambda *_args: None,
            signal_gate=main_mod._WatcherSignalGate(),
            wow_exit_timer=timer,
            quit_app=lambda: None,
            can_quit=lambda: True,
        )

    try:
        with pytest.raises(RuntimeError, match="could not start replacement observer"):
            apply()
        assert timer.isActive()
        assert timer._applicant_scout_wow_lifecycle_state is lifecycle_state
        assert lifecycle_state["active"] is True
        assert calls == []

        values.screenshots_path = str(screenshots)
        result = apply()
        assert not result.cfg.sync_with_wow
        assert result.wow_exit_timer is None
        assert result.watcher is active_watcher
        assert not timer.isActive()
        assert lifecycle_state["active"] is False
        assert calls == ["stop"]
    finally:
        timer.stop()


def test_wow_sync_runtime_apply_starts_and_stops_lifecycle_timer(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class FakeTimer:
        def __init__(self) -> None:
            self.stopped = False
            self.deleted = False

        def stop(self) -> None:
            self.stopped = True
            calls.append("timer-stop")

        def deleteLater(self) -> None:
            self.deleted = True
            calls.append("timer-delete")

    timer = FakeTimer()
    app = object()
    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled: calls.append(f"shortcut:{enabled}"),
    )
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
    )
    monkeypatch.setattr(
        main_mod,
        "stop_current_session_watcher",
        lambda: calls.append("watcher-stop") or True,
        raising=False,
    )

    def fail_wow_scan() -> bool:
        raise AssertionError("WoW process scan must not block settings apply")

    monkeypatch.setattr(main_mod, "is_wow_running", fail_wow_scan)
    monkeypatch.setattr(
        main_mod,
        "_start_wow_lifecycle_timer",
        lambda _app, *, has_seen_wow, quit_app=None, **_kwargs: (
            calls.append(f"timer-start:{has_seen_wow}:{quit_app is None}") or timer
        ),
    )

    started = main_mod._apply_wow_sync_runtime(app, True, None)
    stopped = main_mod._apply_wow_sync_runtime(app, False, started)

    assert started is timer
    assert stopped is None
    assert calls == [
        "shortcut:True",
        "watcher:False",
        "timer-start:False:True",
        "shortcut:False",
        "watcher-stop",
        "timer-stop",
        "timer-delete",
    ]


def test_wow_sync_runtime_apply_rolls_back_startup_when_watcher_start_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled: calls.append(f"shortcut:{enabled}"),
    )
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: (
            calls.append(f"watcher:{kwargs.get('check_existing')}")
            or (_ for _ in ()).throw(RuntimeError("watcher failed"))
        ),
    )

    with pytest.raises(RuntimeError, match="watcher failed"):
        main_mod._apply_wow_sync_runtime(object(), True, None)

    assert calls == ["shortcut:True", "watcher:False", "shortcut:False"]


@pytest.fixture
def _install_fake_wow_watcher(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[list[str]], None]]:
    popen_calls: list[object] = []

    def forbid_real_popen(*args, **_kwargs):
        popen_calls.append(args)
        raise AssertionError("unit test attempted to launch a real WoW watcher")

    def install(lifecycle_calls: list[str]) -> None:
        def start_watcher(*, check_existing: bool) -> None:
            lifecycle_calls.append(f"watcher:{check_existing}")

        monkeypatch.setattr(main_mod, "start_wow_sync_watcher", start_watcher)

    monkeypatch.setattr(wow_lifecycle_mod.subprocess, "Popen", forbid_real_popen)
    yield install
    assert popen_calls == []
    assert wow_lifecycle_mod._CURRENT_SESSION_WATCHER is None


def test_wow_lifecycle_timer_waits_until_wow_seen_before_quitting(
    monkeypatch: pytest.MonkeyPatch,
    _install_fake_wow_watcher: Callable[[list[str]], None],
):
    callbacks = []
    states = iter([False, True, False, False, False])
    lifecycle_calls: list[str] = []

    class FakeApp:
        def quit(self) -> None:
            lifecycle_calls.append("quit")

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    monkeypatch.setattr(main_mod, "is_wow_running", lambda **_kwargs: next(states))
    _install_fake_wow_watcher(lifecycle_calls)

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=False,
        async_runner=lambda worker: worker(),
    )

    callbacks[0]()
    callbacks[0]()
    callbacks[0]()
    callbacks[0]()

    assert lifecycle_calls == []

    callbacks[0]()

    assert lifecycle_calls == ["watcher:True", "quit"]


def test_wow_lifecycle_timer_does_not_run_process_scan_on_gui_tick(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks = []
    workers = []
    calls: list[str] = []

    class FakeApp:
        def quit(self) -> None:
            calls.append("quit")

    def running_checker() -> bool:
        calls.append("scan")
        return False

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        running_checker=running_checker,
        async_runner=workers.append,
    )

    callbacks[0]()

    assert calls == []
    assert len(workers) == 1

    workers[0]()

    assert calls == ["scan"]


def test_wow_lifecycle_timer_retries_after_async_runner_start_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    callbacks = []
    calls: list[str] = []
    launch_attempts = 0

    def run_async(worker: Callable[[], None]) -> None:
        nonlocal launch_attempts
        launch_attempts += 1
        if launch_attempts == 1:
            raise RuntimeError("thread start failed")
        worker()

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    caplog.set_level(logging.WARNING, logger="applicant_scout")

    main_mod._start_wow_lifecycle_timer(
        SimpleNamespace(quit=lambda: None),
        has_seen_wow=False,
        running_checker=lambda: calls.append("scan") or True,
        async_runner=run_async,
    )

    callbacks[0]()
    callbacks[0]()

    assert launch_attempts == 2
    assert calls == ["scan"]
    assert "Could not start WoW lifecycle check" in caplog.text


def test_wow_lifecycle_timer_waits_for_consecutive_missing_wow_scans(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks = []
    workers = []
    calls: list[str] = []
    states = iter([False, False, False])

    class FakeApp:
        def quit(self) -> None:
            calls.append("quit")

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    monkeypatch.setattr(main_mod, "start_wow_sync_watcher", lambda **_kwargs: None)

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        running_checker=lambda: next(states),
        async_runner=workers.append,
    )

    callbacks[0]()
    workers[0]()
    callbacks[0]()
    workers[1]()

    assert calls == []

    callbacks[0]()
    workers[2]()

    assert calls == ["quit"]


def test_wow_lifecycle_timer_resets_missing_streak_after_unknown_scan(
    monkeypatch: pytest.MonkeyPatch,
    _install_fake_wow_watcher: Callable[[list[str]], None],
):
    callbacks = []
    workers = []
    calls: list[str] = []
    states = iter([False, None, False, False, False])

    class FakeApp:
        def quit(self) -> None:
            calls.append("quit")

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    _install_fake_wow_watcher(calls)

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        running_checker=lambda: next(states),
        async_runner=workers.append,
    )

    for idx in range(4):
        callbacks[0]()
        workers[idx]()
    assert calls == []

    callbacks[0]()
    workers[4]()
    assert calls == ["watcher:True", "quit"]


def test_wow_lifecycle_timer_retries_after_process_scan_failure(
    monkeypatch: pytest.MonkeyPatch,
    _install_fake_wow_watcher: Callable[[list[str]], None],
):
    callbacks = []
    workers = []
    calls: list[str] = []
    states = iter([False, RuntimeError("tasklist failed"), False, False, False])

    class FakeApp:
        def quit(self) -> None:
            calls.append("quit")

    def running_checker() -> bool:
        state = next(states)
        if isinstance(state, Exception):
            raise state
        return state

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    _install_fake_wow_watcher(calls)

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        running_checker=running_checker,
        async_runner=workers.append,
    )

    callbacks[0]()
    workers[0]()

    assert calls == []

    callbacks[0]()
    workers[1]()

    for idx in range(2, 2 + main_mod.WOW_EXIT_MISSES_BEFORE_QUIT - 1):
        callbacks[0]()
        workers[idx]()
    assert calls == []

    callbacks[0]()
    workers[1 + main_mod.WOW_EXIT_MISSES_BEFORE_QUIT]()
    assert calls == ["watcher:True", "quit"]


def test_wow_lifecycle_timer_rearms_watcher_before_quitting(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks = []
    calls: list[str] = []

    class FakeApp:
        def quit(self) -> None:
            calls.append("quit")

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    monkeypatch.setattr(main_mod, "is_wow_running", lambda **_kwargs: False)
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
    )

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        async_runner=lambda worker: worker(),
    )

    for _ in range(main_mod.WOW_EXIT_MISSES_BEFORE_QUIT):
        callbacks[0]()

    assert calls == ["watcher:True", "quit"]


def test_wow_lifecycle_timer_retries_rearm_failure_before_quitting(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks = []
    calls: list[str] = []
    watcher_results = iter([RuntimeError("watcher failed"), None])

    class FakeApp:
        def quit(self) -> None:
            calls.append("quit")

    def start_watcher(**kwargs) -> None:
        calls.append(f"watcher:{kwargs.get('check_existing')}")
        result = next(watcher_results)
        if isinstance(result, Exception):
            raise result

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    monkeypatch.setattr(main_mod, "is_wow_running", lambda **_kwargs: False)
    monkeypatch.setattr(main_mod, "start_wow_sync_watcher", start_watcher)

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        async_runner=lambda worker: worker(),
    )

    for _ in range(main_mod.WOW_EXIT_MISSES_BEFORE_QUIT):
        callbacks[0]()
    assert calls == ["watcher:True"]

    callbacks[0]()
    assert calls == ["watcher:True", "watcher:True", "quit"]


def test_wow_lifecycle_timer_defers_rearm_and_quit_when_quit_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks = []
    calls: list[str] = []
    can_quit_values = iter([False, True])

    class FakeApp:
        def quit(self) -> None:
            calls.append("app-quit")

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    monkeypatch.setattr(main_mod, "is_wow_running", lambda **_kwargs: False)
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
    )

    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        quit_app=lambda: calls.append("quit"),
        can_quit=lambda: next(can_quit_values),
        async_runner=lambda worker: worker(),
    )

    for _ in range(main_mod.WOW_EXIT_MISSES_BEFORE_QUIT):
        callbacks[0]()
    assert calls == []

    callbacks[0]()
    assert calls == ["watcher:True", "quit"]


def test_wow_lifecycle_timer_defers_rearm_and_quit_when_prepare_quit_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks = []
    calls: list[str] = []
    prepare_values = iter([False, True])

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    monkeypatch.setattr(main_mod, "is_wow_running", lambda **_kwargs: False)
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
    )

    main_mod._start_wow_lifecycle_timer(
        object(),
        has_seen_wow=True,
        quit_app=lambda: calls.append("quit"),
        can_quit=lambda: calls.append("can") or True,
        prepare_quit=lambda: calls.append("prepare") or next(prepare_values),
        async_runner=lambda worker: worker(),
    )

    for _ in range(main_mod.WOW_EXIT_MISSES_BEFORE_QUIT - 1):
        callbacks[0]()
    assert calls == []

    callbacks[0]()
    assert calls == ["can", "prepare"]

    callbacks[0]()
    assert calls == ["can", "prepare", "can", "prepare", "watcher:True", "quit"]


def test_wow_lifecycle_timer_skips_rearm_when_prepare_quit_deactivates_timer(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks = []
    calls: list[str] = []
    timer_box: dict[str, object] = {}

    def prepare_quit() -> bool:
        calls.append("prepare")
        state = getattr(timer_box["timer"], "_applicant_scout_wow_lifecycle_state")
        state["active"] = False
        return True

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks))
    monkeypatch.setattr(main_mod, "is_wow_running", lambda **_kwargs: False)
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
    )

    timer_box["timer"] = main_mod._start_wow_lifecycle_timer(
        object(),
        has_seen_wow=True,
        quit_app=lambda: calls.append("quit"),
        prepare_quit=prepare_quit,
        async_runner=lambda worker: worker(),
    )

    for _ in range(main_mod.WOW_EXIT_MISSES_BEFORE_QUIT):
        callbacks[0]()

    assert calls == ["prepare"]


def test_wow_sync_runtime_apply_starts_lifecycle_timer_even_when_wow_is_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []
    timer = object()

    monkeypatch.setattr(
        main_mod,
        "configure_wow_sync_startup",
        lambda enabled: calls.append(f"shortcut:{enabled}"),
    )
    monkeypatch.setattr(
        main_mod,
        "start_wow_sync_watcher",
        lambda **kwargs: calls.append(f"watcher:{kwargs.get('check_existing')}"),
    )
    monkeypatch.setattr(main_mod, "is_wow_running", lambda **_kwargs: False)
    monkeypatch.setattr(
        main_mod,
        "_start_wow_lifecycle_timer",
        lambda _app, *, has_seen_wow, quit_app=None, **_kwargs: (
            calls.append(f"timer-start:{has_seen_wow}:{quit_app is None}") or timer
        ),
    )

    started = main_mod._apply_wow_sync_runtime(object(), True, None)

    assert started is timer
    assert calls == ["shortcut:True", "watcher:False", "timer-start:False:True"]


def test_start_wow_sync_watcher_reuses_live_current_session_helper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    calls: list[list[str]] = []
    executable = tmp_path / "ApplicantScout.exe"
    executable.write_text("", encoding="utf-8")

    class FakePopen:
        def __init__(self, args, **_kwargs) -> None:
            self.args = list(args)
            self.returncode: int | None = None
            calls.append(self.args)

        def poll(self) -> int | None:
            return self.returncode

    monkeypatch.setattr(
        wow_lifecycle_mod,
        "companion_launch_spec",
        lambda: wow_lifecycle_mod.LaunchSpec(executable, ("--minimized",)),
    )
    monkeypatch.setattr(wow_lifecycle_mod.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(
        wow_lifecycle_mod,
        "_CURRENT_SESSION_WATCHER",
        None,
        raising=False,
    )

    first = wow_lifecycle_mod.start_wow_sync_watcher(check_existing=False)
    second = wow_lifecycle_mod.start_wow_sync_watcher(check_existing=False)

    assert isinstance(first, FakePopen)
    assert second is None
    assert calls == [[str(executable), "--minimized", "--watch-wow"]]

    first.returncode = 0
    third = wow_lifecycle_mod.start_wow_sync_watcher(check_existing=False)

    assert isinstance(third, FakePopen)
    assert len(calls) == 2


def test_replace_screenshot_watcher_keeps_old_watcher_when_new_start_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    calls: list[str] = []

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = type(
                "Signal", (), {"connect": lambda *_args: None}
            )()
            self.decodeFailed = type("Signal", (), {"connect": lambda *_args: None})()

        def start(self) -> None:
            calls.append(f"start:{self.path.name}")
            if self.path.name == "new":
                raise RuntimeError("cannot watch")

        def stop(self) -> None:
            calls.append(f"stop:{self.path.name}")

    old = FakeWatcher(tmp_path / "old")
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)

    with pytest.raises(RuntimeError, match="cannot watch"):
        main_mod._replace_screenshot_watcher(
            old,
            tmp_path / "new",
            object(),
            object(),
            lambda *_args: None,
            signal_gate=main_mod._WatcherSignalGate(),
        )

    assert calls == ["start:new", "stop:new"]


def test_initial_screenshot_watcher_failure_opens_recovery_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    stop_calls: list[str] = []

    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, _path: Path, *, cache_dir: Path | None = None) -> None:
            self.cache_dir = cache_dir
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            raise OSError("storage disappeared")

        def stop(self) -> None:
            stop_calls.append("stop")

    recovery_messages: list[str] = []
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)

    watcher = main_mod._start_initial_screenshot_watcher(
        tmp_path / "_retail_" / "Screenshots",
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        lambda *_args: None,
        cache_dir=tmp_path / "cache",
        signal_gate=main_mod._WatcherSignalGate(),
        live_snapshot_cache_writer=None,
        show_recovery=recovery_messages.append,
    )

    assert watcher is None
    assert stop_calls == ["stop"]
    assert len(recovery_messages) == 1
    assert "Re-select the current folder" in recovery_messages[0]
    assert "storage disappeared" in recovery_messages[0]


def test_replace_screenshot_watcher_passes_cache_dir_to_persistent_backlog_index(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    seen: list[tuple[Path, Path | None]] = []

    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, path: Path, *, cache_dir: Path | None = None) -> None:
            seen.append((path, cache_dir))
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"

    main_mod._replace_screenshot_watcher(
        None,
        screenshots,
        object(),
        object(),
        lambda *_args: None,
        cache_dir=cache_dir,
        signal_gate=main_mod._WatcherSignalGate(),
    )

    assert seen == [(screenshots, cache_dir)]


def test_replace_screenshot_watcher_starts_new_before_stopping_old(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    calls: list[str] = []

    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            calls.append(f"start:{self.path.name}")

        def stop(self) -> None:
            calls.append(f"stop:{self.path.name}")

    old = FakeWatcher(tmp_path / "old")
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)

    new = main_mod._replace_screenshot_watcher(
        old,
        tmp_path / "new",
        object(),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        stop_runner=lambda worker: worker(),
    )

    assert new.path == tmp_path / "new"
    assert calls == ["start:new", "stop:old"]


def test_replace_screenshot_watcher_defers_old_stop_off_caller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    calls: list[str] = []
    workers = []

    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            calls.append(f"start:{self.path.name}")

        def stop(self) -> None:
            calls.append(f"stop:{self.path.name}")

    old = FakeWatcher(tmp_path / "old")
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)

    new = main_mod._replace_screenshot_watcher(
        old,
        tmp_path / "new",
        object(),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        stop_runner=workers.append,
    )

    assert new.path == tmp_path / "new"
    assert calls == ["start:new"]
    assert len(workers) == 1

    workers[0]()

    assert calls == ["start:new", "stop:old"]


def test_replace_screenshot_watcher_marks_old_stopped_before_deferred_stop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    calls: list[str] = []
    workers = []

    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.stopped_requested = False
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def request_stop(self) -> None:
            self.stopped_requested = True
            calls.append(f"request-stop:{self.path.name}")

        def start(self) -> None:
            calls.append(f"start:{self.path.name}")

        def stop(self) -> None:
            calls.append(f"stop:{self.path.name}")

        def simulate_file_event(self) -> None:
            if not self.stopped_requested:
                calls.append(f"decode:{self.path.name}")

    old = FakeWatcher(tmp_path / "old")
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)

    main_mod._replace_screenshot_watcher(
        old,
        tmp_path / "new",
        object(),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        stop_runner=workers.append,
    )

    old.simulate_file_event()

    assert calls == ["start:new", "request-stop:old"]
    assert len(workers) == 1

    workers[0]()

    assert calls == ["start:new", "request-stop:old", "stop:old"]


@pytest.mark.usefixtures("immediate_snapshot_apply")
def test_replace_screenshot_watcher_ignores_old_queued_signals_after_replacement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []
            self.failures: list[tuple[str, str]] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)

        def note_decode_failed(self, path: str, reason: str) -> None:
            self.failures.append((path, reason))

    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    machine = FakeMachine()
    window = FakeWindow()
    failures: list[tuple[str, str]] = []
    gate = main_mod._WatcherSignalGate()
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)

    old = main_mod._replace_screenshot_watcher(
        None,
        tmp_path / "old",
        machine,
        window,
        lambda path, reason: failures.append((path, reason)),
        signal_gate=gate,
    )
    new = main_mod._replace_screenshot_watcher(
        old,
        tmp_path / "new",
        machine,
        window,
        lambda path, reason: failures.append((path, reason)),
        signal_gate=gate,
    )

    old.snapshotReceived.emit("old-snap")
    old.decodeFailed.emit("old.jpg", "old failed")
    new.snapshotReceived.emit("new-snap")
    new.decodeFailed.emit("new.jpg", "new failed")

    assert created == [old, new]
    assert machine.snapshots == ["new-snap"]
    assert window.decoded == ["new-snap"]
    assert failures == [("new.jpg", "new failed")]
    assert window.failures == [("new.jpg", "new failed")]


def test_snapshot_source_gate_rejects_older_source():
    gate = main_mod._SnapshotSourceGate()
    newer = SimpleNamespace(mtime_ns=200, file_id="new.jpg", size=10)
    older = SimpleNamespace(mtime_ns=100, file_id="old.jpg", size=10)

    assert gate.accept(newer)
    assert not gate.accept(older)


def test_snapshot_source_gate_rejects_duplicate_same_file_source():
    gate = main_mod._SnapshotSourceGate()
    source = SimpleNamespace(mtime_ns=200, file_id="shot.jpg", size=10)

    assert gate.accept(source)
    assert not gate.accept(source)


def test_snapshot_source_gate_accepts_equal_mtime_distinct_file():
    gate = main_mod._SnapshotSourceGate()
    left = SimpleNamespace(mtime_ns=200, file_id="left.jpg", size=10)
    right = SimpleNamespace(mtime_ns=200, file_id="right.jpg", size=10)

    assert gate.accept(left)
    assert gate.accept(right)


def test_snapshot_source_gate_rejects_late_lower_tiebreak_source():
    gate = main_mod._SnapshotSourceGate()
    newer = SimpleNamespace(mtime_ns=200, file_id="right.jpg", size=10)
    older = SimpleNamespace(mtime_ns=200, file_id="left.jpg", size=10)

    assert gate.accept(newer)
    assert not gate.accept(older)


@pytest.mark.usefixtures("immediate_snapshot_apply")
def test_connect_screenshot_watcher_ignores_stale_snapshot_after_newer_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeWatcher:
        def __init__(self, _path: Path) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)

        def note_decode_failed(self, _path: str, _reason: str) -> None:
            raise AssertionError("unexpected decode failure")

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    machine = FakeMachine()
    window = FakeWindow()
    watcher = main_mod._replace_screenshot_watcher(
        None,
        tmp_path,
        machine,
        window,
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
    )
    newer = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=200, file_id="new.jpg", size=10)
    )
    older = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=100, file_id="old.jpg", size=10)
    )

    watcher.snapshotReceived.emit(newer)
    watcher.snapshotReceived.emit(older)

    assert machine.snapshots == [newer]
    assert window.decoded == [newer]


@pytest.mark.usefixtures("immediate_snapshot_apply")
def test_connect_screenshot_watcher_ignores_reverse_equal_mtime_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeWatcher:
        def __init__(self, _path: Path) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    machine = FakeMachine()
    watcher = main_mod._replace_screenshot_watcher(
        None,
        tmp_path,
        machine,
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
    )
    newer = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=200, file_id="right.jpg", size=10)
    )
    older = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=200, file_id="left.jpg", size=10)
    )

    watcher.snapshotReceived.emit(newer)
    watcher.snapshotReceived.emit(older)

    assert machine.snapshots == [newer]


@pytest.mark.usefixtures("immediate_snapshot_apply")
def test_connect_screenshot_watcher_ignores_stale_decode_failure_after_newer_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeWatcher:
        def __init__(self, _path: Path) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []
            self.failures: list[tuple[str, str]] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)

        def note_decode_failed(self, path: str, reason: str) -> None:
            self.failures.append((path, reason))

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    machine = FakeMachine()
    window = FakeWindow()
    failures: list[tuple[str, str]] = []
    watcher = main_mod._replace_screenshot_watcher(
        None,
        tmp_path,
        machine,
        window,
        lambda path, reason: failures.append((path, reason)),
        signal_gate=main_mod._WatcherSignalGate(),
    )
    newer = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=200, file_id="new.jpg", size=10)
    )
    older_source = SimpleNamespace(mtime_ns=100, file_id="old.jpg", size=10)

    watcher.snapshotReceived.emit(newer)
    watcher.decodeFailed.emit("old.jpg", "CRC mismatch", older_source)

    assert machine.snapshots == [newer]
    assert window.decoded == [newer]
    assert failures == []
    assert window.failures == []


def test_connect_screenshot_watcher_applies_older_snapshot_before_newer_decode_failure():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []
            self.failures: list[tuple[str, str]] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)

        def note_decode_failed(self, path: str, reason: str) -> None:
            self.failures.append((path, reason))

    callbacks = []
    failures: list[tuple[str, str]] = []
    watcher = FakeWatcher()
    machine = FakeMachine()
    window = FakeWindow()
    main_mod._connect_screenshot_watcher(
        watcher,
        machine,
        window,
        lambda path, reason: failures.append((path, reason)),
        signal_gate=main_mod._WatcherSignalGate(),
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    newer_failure_source = SimpleNamespace(mtime_ns=200, file_id="bad.jpg", size=10)
    older_snapshot = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=100, file_id="good.jpg", size=10)
    )

    watcher.decodeFailed.emit("bad.jpg", "CRC mismatch", newer_failure_source)
    watcher.snapshotReceived.emit(older_snapshot)

    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert machine.snapshots == [older_snapshot]
    assert window.decoded == [older_snapshot]
    assert failures == [("bad.jpg", "CRC mismatch")]
    assert window.failures == [("bad.jpg", "CRC mismatch")]


def test_connect_screenshot_watcher_coalesces_snapshot_burst_to_latest():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)

    callbacks = []
    watcher = FakeWatcher()
    machine = FakeMachine()
    window = FakeWindow()
    main_mod._connect_screenshot_watcher(
        watcher,
        machine,
        window,
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    first = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=100, file_id="first.jpg", size=10)
    )
    second = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=200, file_id="second.jpg", size=10)
    )
    third = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=300, file_id="third.jpg", size=10)
    )

    watcher.snapshotReceived.emit(first)
    watcher.snapshotReceived.emit(second)
    watcher.snapshotReceived.emit(third)

    assert machine.snapshots == []
    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert machine.snapshots == [third]
    assert window.decoded == [third]


def test_connect_screenshot_watcher_retains_newer_decode_failure_after_pending_snapshot():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []
            self.failures: list[tuple[str, str]] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)

        def note_decode_failed(self, path: str, reason: str) -> None:
            self.failures.append((path, reason))

    callbacks = []
    failures: list[tuple[str, str]] = []
    watcher = FakeWatcher()
    machine = FakeMachine()
    window = FakeWindow()
    main_mod._connect_screenshot_watcher(
        watcher,
        machine,
        window,
        lambda path, reason: failures.append((path, reason)),
        signal_gate=main_mod._WatcherSignalGate(),
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    snapshot = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=100, file_id="good.jpg", size=10)
    )
    failure_source = SimpleNamespace(mtime_ns=200, file_id="bad.jpg", size=10)

    watcher.snapshotReceived.emit(snapshot)
    watcher.decodeFailed.emit("bad.jpg", "CRC mismatch", failure_source)

    assert machine.snapshots == []
    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert machine.snapshots == [snapshot]
    assert window.decoded == [snapshot]
    assert failures == [("bad.jpg", "CRC mismatch")]
    assert window.failures == [("bad.jpg", "CRC mismatch")]


def test_connect_screenshot_watcher_drops_older_failure_before_newer_snapshot():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []
            self.failures: list[tuple[str, str]] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)
            self.failures.clear()

        def note_decode_failed(self, path: str, reason: str) -> None:
            self.failures.append((path, reason))

    callbacks = []
    failures: list[tuple[str, str]] = []
    watcher = FakeWatcher()
    machine = FakeMachine()
    window = FakeWindow()
    main_mod._connect_screenshot_watcher(
        watcher,
        machine,
        window,
        lambda path, reason: failures.append((path, reason)),
        signal_gate=main_mod._WatcherSignalGate(),
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    older_failure_source = SimpleNamespace(mtime_ns=100, file_id="bad.jpg", size=10)
    newer_snapshot = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=200, file_id="good.jpg", size=10)
    )

    watcher.decodeFailed.emit("bad.jpg", "CRC mismatch", older_failure_source)
    watcher.snapshotReceived.emit(newer_snapshot)

    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert machine.snapshots == [newer_snapshot]
    assert window.decoded == [newer_snapshot]
    assert failures == []
    assert window.failures == []


def test_snapshot_apply_queue_reemits_newer_failure_after_older_snapshot_flush():
    callbacks: list[object] = []
    events: list[str] = []

    class FakeMachine:
        def apply_snapshot(self, _snap: object) -> None:
            events.append("apply")

    class FakeWindow:
        failed = False

        def note_decode(self, _snap: object) -> None:
            events.append("decode")
            self.failed = False

        def note_decode_failed(self, _path: str, _reason: str) -> None:
            events.append("window-failure")
            self.failed = True

    window = FakeWindow()
    queue = main_mod._SnapshotApplyQueue(
        FakeMachine(),
        window,
        lambda *_args: events.append("callback-failure"),
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    failure_source = SimpleNamespace(mtime_ns=300, file_id="bad.jpg", size=10)

    queue.enqueue_decode_failed("bad.jpg", "CRC mismatch", failure_source)
    callbacks.pop(0)()
    assert events == ["callback-failure", "window-failure"]
    assert window.failed

    queue.enqueue_snapshot(
        SimpleNamespace(
            source=SimpleNamespace(mtime_ns=100, file_id="older.jpg", size=10)
        )
    )
    callbacks.pop(0)()
    assert events[-4:] == [
        "decode",
        "apply",
        "callback-failure",
        "window-failure",
    ]
    assert window.failed

    queue.enqueue_snapshot(
        SimpleNamespace(
            source=SimpleNamespace(mtime_ns=300, file_id="bad.jpg", size=10)
        )
    )
    callbacks.pop(0)()
    assert events[-2:] == ["decode", "apply"]
    assert not window.failed


def test_snapshot_apply_queue_retains_newest_failure_by_source_order():
    callbacks: list[object] = []
    failures: list[tuple[str, str]] = []
    queue = main_mod._SnapshotApplyQueue(
        object(),
        object(),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )

    queue.enqueue_decode_failed(
        "newest.jpg",
        "newest failure",
        SimpleNamespace(mtime_ns=300, file_id="newest.jpg", size=10),
    )
    queue.enqueue_decode_failed(
        "older.jpg",
        "older failure",
        SimpleNamespace(mtime_ns=200, file_id="older.jpg", size=10),
    )
    callbacks.pop(0)()

    assert failures == [("newest.jpg", "newest failure")]


def test_snapshot_apply_queue_does_not_reemit_failure_after_generation_invalidates():
    callbacks: list[object] = []
    failures: list[tuple[str, str]] = []
    window_failures: list[tuple[str, str]] = []
    gate = main_mod._WatcherSignalGate()

    class InvalidatingMachine:
        def apply_snapshot(self, _snap: object) -> None:
            gate.invalidate()

    class FakeWindow:
        def note_decode(self, _snap: object) -> None:
            pass

        def note_decode_failed(self, path: str, reason: str) -> None:
            window_failures.append((path, reason))

    queue = main_mod._SnapshotApplyQueue(
        InvalidatingMachine(),
        FakeWindow(),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=gate,
        generation=0,
        scheduler=callbacks.append,
    )

    queue.enqueue_decode_failed(
        "bad.jpg",
        "CRC mismatch",
        SimpleNamespace(mtime_ns=300, file_id="bad.jpg", size=10),
    )
    callbacks.pop(0)()
    assert failures == [("bad.jpg", "CRC mismatch")]
    assert window_failures == [("bad.jpg", "CRC mismatch")]

    queue.enqueue_snapshot(
        SimpleNamespace(
            source=SimpleNamespace(mtime_ns=100, file_id="older.jpg", size=10)
        )
    )
    callbacks.pop(0)()

    assert failures == [("bad.jpg", "CRC mismatch")]
    assert window_failures == [("bad.jpg", "CRC mismatch")]


def test_snapshot_apply_queue_retries_planning_once_without_new_snapshot(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks: list[Callable[[], None]] = []
    applied: list[object] = []
    plan_calls = 0
    real_plan = main_mod._snapshot_pipeline.snapshot_application_plan

    def flaky_plan(
        snapshots: tuple[object, ...],
        cache_snapshots: tuple[Snapshot, ...],
    ) -> tuple[tuple[object, tuple[object, ...]], ...]:
        nonlocal plan_calls
        plan_calls += 1
        if plan_calls == 1:
            raise RuntimeError("temporary planning failure")
        return real_plan(snapshots, cache_snapshots)

    class Machine:
        def apply_snapshot(self, snap: object) -> None:
            applied.append(snap)

    snap = SimpleNamespace(source=None)
    monkeypatch.setattr(
        main_mod._snapshot_pipeline,
        "snapshot_application_plan",
        flaky_plan,
    )
    queue = main_mod._SnapshotApplyQueue(
        Machine(),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(snap)

    callbacks.pop(0)()
    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert plan_calls == 2
    assert applied == [snap]
    assert callbacks == []


def test_snapshot_apply_queue_retries_failed_apply_once_after_reset(
    caplog: pytest.LogCaptureFixture,
):
    callbacks: list[Callable[[], None]] = []
    applied: list[object] = []
    recoveries: list[str] = []
    failures: list[tuple[str, str]] = []

    class FlakyMachine:
        def __init__(self) -> None:
            self.calls = 0

        def apply_snapshot(self, snap: object) -> None:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary apply failure")
            applied.append(snap)

        def recover_snapshot_apply_failure(self) -> None:
            recoveries.append("reset")

    failed_snap = SimpleNamespace(
        source=SimpleNamespace(mtime_ns=100, file_id="failed.jpg", size=10)
    )
    queue = main_mod._SnapshotApplyQueue(
        FlakyMachine(),
        object(),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(failed_snap)

    callbacks.pop(0)()

    assert len(callbacks) == 1
    assert applied == []
    assert recoveries == ["reset"]
    assert failures == [
        (
            "failed.jpg",
            "Snapshot apply failed; state was reset. Retrying once.",
        )
    ]
    assert "snapshot apply failed" in caplog.text.lower()

    callbacks.pop(0)()

    assert applied == [failed_snap]
    assert callbacks == []


def test_snapshot_apply_failure_clears_persisted_live_cache_before_retry(
    tmp_path: Path,
):
    callbacks: list[Callable[[], None]] = []
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
    writer.submit(_live_snapshot(), now=100.0)

    class FailingMachine:
        def apply_snapshot(self, _snap: Snapshot) -> None:
            raise RuntimeError("partial apply")

        def recover_snapshot_apply_failure(self) -> None:
            pass

    queue = main_mod._SnapshotApplyQueue(
        FailingMachine(),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        live_snapshot_cache_writer=writer,
        scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(_live_snapshot())

    callbacks.pop(0)()

    assert len(callbacks) == 1
    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert writer.close()


def test_snapshot_apply_queue_replays_full_plan_after_reset_on_later_step_failure():
    callbacks: list[Callable[[], None]] = []
    attempted: list[Snapshot] = []
    logical_state: list[str] = []
    recoveries: list[str] = []
    terminal = Snapshot(listing=None, version=None, terminal_clear=True)
    current = _live_snapshot()
    failed_current_once = False

    class TailFlakyMachine:
        def apply_snapshot(self, snap: Snapshot) -> None:
            nonlocal failed_current_once
            attempted.append(snap)
            if snap.terminal_clear:
                logical_state.clear()
                return
            if not snap.terminal_clear and not failed_current_once:
                failed_current_once = True
                logical_state.append("partial-current")
                raise RuntimeError("temporary current-state failure")
            logical_state.append("current")

        def recover_snapshot_apply_failure(self) -> None:
            recoveries.append("reset")
            logical_state.clear()

    queue = main_mod._SnapshotApplyQueue(
        TailFlakyMachine(),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(terminal)
    queue.enqueue_snapshot(current)

    callbacks.pop(0)()
    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert [snap.terminal_clear for snap in attempted] == [True, False, True, False]
    assert attempted[-1].listing == current.listing
    assert logical_state == ["current"]
    assert recoveries == ["reset"]
    assert callbacks == []


def test_snapshot_apply_queue_bounds_persistent_failure_then_accepts_fresh_snapshot():
    callbacks: list[Callable[[], None]] = []
    should_fail = True
    applied: list[object] = []
    calls = 0

    class FailingMachine:
        def apply_snapshot(self, snap: object) -> None:
            nonlocal calls
            calls += 1
            if should_fail:
                raise RuntimeError("persistent apply failure")
            applied.append(snap)

    first = SimpleNamespace(source=None)
    second = SimpleNamespace(source=None)
    queue = main_mod._SnapshotApplyQueue(
        FailingMachine(),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(first)

    callbacks.pop(0)()

    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert calls == 2
    assert callbacks == []
    should_fail = False
    queue.enqueue_snapshot(second)
    callbacks.pop(0)()

    assert applied == [second]
    assert calls == 3
    assert callbacks == []


def test_snapshot_apply_queue_isolates_observer_and_cache_exceptions():
    callbacks: list[Callable[[], None]] = []
    applied: list[Snapshot] = []
    snap = _live_snapshot()

    class BrokenWindow:
        def note_decode(self, _snap: object) -> None:
            raise RuntimeError("decode observer failure")

        def note_snapshot_applied(self, _snap: object) -> None:
            raise RuntimeError("applied observer failure")

    class BrokenWriter:
        def submit(self, _snap: object) -> None:
            raise RuntimeError("cache submission failure")

    queue = main_mod._SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=applied.append),
        BrokenWindow(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        live_snapshot_cache_writer=BrokenWriter(),
        scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(snap)

    callbacks.pop(0)()

    assert applied == [snap]
    assert callbacks == []


def test_snapshot_apply_queue_retains_state_when_scheduler_temporarily_fails():
    callbacks: list[Callable[[], None]] = []
    schedule_calls = 0
    applied: list[object] = []

    def flaky_scheduler(callback: Callable[[], None]) -> None:
        nonlocal schedule_calls
        schedule_calls += 1
        if schedule_calls == 1:
            raise RuntimeError("temporary scheduler failure")
        callbacks.append(callback)

    first = SimpleNamespace(source=None)
    second = SimpleNamespace(source=None)
    queue = main_mod._SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=applied.append),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=flaky_scheduler,
    )

    queue.enqueue_snapshot(first)
    assert callbacks == []
    queue.enqueue_snapshot(second)
    callbacks.pop(0)()

    assert schedule_calls == 2
    assert applied == [second]


@pytest.mark.parametrize("failing_observer", ["callback", "window"])
def test_snapshot_apply_queue_isolates_decode_failure_observers(
    failing_observer: str,
):
    callbacks: list[Callable[[], None]] = []
    observed: list[str] = []

    def failure_callback(_path: str, _reason: str) -> None:
        observed.append("callback")
        if failing_observer == "callback":
            raise RuntimeError("callback observer failure")

    class FailureWindow:
        def note_decode_failed(self, _path: str, _reason: str) -> None:
            observed.append("window")
            if failing_observer == "window":
                raise RuntimeError("window observer failure")

    queue = main_mod._SnapshotApplyQueue(
        object(),
        FailureWindow(),
        failure_callback,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    queue.enqueue_decode_failed("bad.jpg", "CRC mismatch")

    callbacks.pop(0)()

    assert observed == ["callback", "window"]
    assert callbacks == []


def test_connect_screenshot_watcher_marks_decode_before_applying_snapshot():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    events: list[str] = []

    class FakeMachine:
        def apply_snapshot(self, _snap: object) -> None:
            events.append("apply")

    class FakeWindow:
        def note_decode(self, _snap: object) -> None:
            events.append("note_decode")

        def note_snapshot_applied(self, _snap: object) -> None:
            events.append("snapshot_applied")

    callbacks = []
    watcher = FakeWatcher()
    main_mod._connect_screenshot_watcher(
        watcher,
        FakeMachine(),
        FakeWindow(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=callbacks.append,
    )

    watcher.snapshotReceived.emit(
        SimpleNamespace(
            source=SimpleNamespace(mtime_ns=100, file_id="shot.jpg", size=10)
        )
    )
    callbacks.pop(0)()

    assert events == ["note_decode", "apply", "snapshot_applied"]


def test_connect_screenshot_watcher_submits_cache_after_applying_snapshot():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    events: list[str] = []

    class FakeMachine:
        def apply_snapshot(self, _snap: object) -> None:
            events.append("apply")

    class FakeWindow:
        def note_decode(self, _snap: object) -> None:
            events.append("note_decode")

        def note_snapshot_applied(self, _snap: object) -> None:
            events.append("snapshot_applied")

    class FakeWriter:
        def submit(self, _snap: object) -> None:
            events.append("cache_submit")

    callbacks = []
    watcher = FakeWatcher()
    snap = _live_snapshot()
    main_mod._connect_screenshot_watcher(
        watcher,
        FakeMachine(),
        FakeWindow(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        live_snapshot_cache_writer=FakeWriter(),
        scheduler=callbacks.append,
    )

    watcher.snapshotReceived.emit(snap)
    callbacks.pop(0)()

    assert events == ["note_decode", "apply", "cache_submit", "snapshot_applied"]


def test_connect_screenshot_watcher_invalidate_drops_queued_flush():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    class FakeWindow:
        def __init__(self) -> None:
            self.decoded: list[object] = []

        def note_decode(self, snap: object) -> None:
            self.decoded.append(snap)

    class FakeWriter:
        def __init__(self) -> None:
            self.snapshots: list[object] = []

        def submit(self, snap: object) -> None:
            self.snapshots.append(snap)

    callbacks = []
    gate = main_mod._WatcherSignalGate()
    watcher = FakeWatcher()
    machine = FakeMachine()
    window = FakeWindow()
    writer = FakeWriter()
    main_mod._connect_screenshot_watcher(
        watcher,
        machine,
        window,
        lambda *_args: None,
        signal_gate=gate,
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        live_snapshot_cache_writer=writer,
        scheduler=callbacks.append,
    )

    watcher.snapshotReceived.emit(_live_snapshot())
    gate.invalidate()
    callbacks.pop(0)()

    assert machine.snapshots == []
    assert window.decoded == []
    assert writer.snapshots == []


def test_connect_screenshot_watcher_preserves_terminal_clear_by_source_order():
    class FakeWatcher:
        def __init__(self) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

    class FakeWindow:
        def note_decode(self, _snap: object) -> None:
            pass

    callbacks = []
    watcher = FakeWatcher()
    machine = FakeMachine()
    main_mod._connect_screenshot_watcher(
        watcher,
        machine,
        FakeWindow(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    old_normal = SimpleNamespace(
        terminal_clear=False,
        source=SimpleNamespace(mtime_ns=100, file_id="normal-old.jpg", size=10),
    )
    terminal_clear = SimpleNamespace(
        terminal_clear=True,
        source=SimpleNamespace(mtime_ns=200, file_id="clear.jpg", size=10),
    )
    new_normal = SimpleNamespace(
        terminal_clear=False,
        source=SimpleNamespace(mtime_ns=300, file_id="normal-new.jpg", size=10),
    )

    watcher.snapshotReceived.emit(old_normal)
    watcher.snapshotReceived.emit(terminal_clear)
    watcher.snapshotReceived.emit(new_normal)
    callbacks.pop(0)()

    assert machine.snapshots == [terminal_clear, new_normal]

    callbacks.clear()
    machine.snapshots.clear()
    watcher.snapshotReceived.emit(
        SimpleNamespace(
            terminal_clear=False,
            source=SimpleNamespace(mtime_ns=400, file_id="normal-next.jpg", size=10),
        )
    )
    newest_clear = SimpleNamespace(
        terminal_clear=True,
        source=SimpleNamespace(mtime_ns=500, file_id="clear-newest.jpg", size=10),
    )
    watcher.snapshotReceived.emit(newest_clear)
    callbacks.pop(0)()

    assert machine.snapshots == [newest_clear]


@pytest.mark.parametrize(
    ("snapshots", "expected_applicant", "expected_roster"),
    [
        ("full_then_roster_partial", "Healer-Realm", "Roster-Partial-Realm"),
        ("full_then_lfg_partial", "LFG-Partial-Realm", "Roster-Full-Realm"),
        ("lfg_then_roster_partial", "LFG-Partial-Realm", "Roster-Partial-Realm"),
        ("roster_then_lfg_partial", "LFG-Partial-Realm", "Roster-Partial-Realm"),
    ],
)
def test_snapshot_apply_queue_preserves_complementary_authoritative_domains(
    snapshots: str,
    expected_applicant: str,
    expected_roster: str,
):
    state = AppState()
    machine = main_mod.StateMachine(state)
    callbacks: list[object] = []
    decoded: list[object] = []
    applied: list[object] = []
    cached: list[Snapshot] = []
    applicant_adds: list[str] = []
    roster_updates: list[bool] = []
    machine.applicantAdded.connect(lambda row: applicant_adds.append(row.name))
    machine.rosterChanged.connect(lambda: roster_updates.append(True))

    class FakeWindow:
        def note_decode(self, snap: object) -> None:
            decoded.append(snap)

        def note_snapshot_applied(self, snap: object) -> None:
            applied.append(snap)

    class FakeWriter:
        def submit(self, snap: Snapshot) -> None:
            cached.append(snap)

    full = _live_snapshot()
    full.roster = [_live_roster_member("Roster-Full-Realm")]
    lfg_partial = _live_snapshot()
    lfg_partial.applicants[0].name = "LFG-Partial-Realm"
    lfg_partial.roster_unavailable = True
    roster_partial = Snapshot(
        listing=None,
        version=full.version,
        applicants=[],
        roster=[_live_roster_member("Roster-Partial-Realm")],
        lfg_unavailable=True,
    )
    burst = {
        "full_then_roster_partial": (full, roster_partial),
        "full_then_lfg_partial": (full, lfg_partial),
        "lfg_then_roster_partial": (lfg_partial, roster_partial),
        "roster_then_lfg_partial": (roster_partial, lfg_partial),
    }[snapshots]
    queue = main_mod._SnapshotApplyQueue(
        machine,
        FakeWindow(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        live_snapshot_cache_writer=FakeWriter(),
        scheduler=callbacks.append,
    )

    for snap in burst:
        queue.enqueue_snapshot(snap)
    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert state.listing is not None
    assert {row.name for row in state.applicants.values()} == {expected_applicant}
    assert {row.name for row in state.party_members.values()} == {expected_roster}
    # Character/removal transitions must reach consumers before the new row.
    assert applicant_adds == (
        ["Healer-Realm", expected_applicant]
        if snapshots == "full_then_lfg_partial" else [expected_applicant]
    )
    assert roster_updates == (
        [True, True] if snapshots == "full_then_roster_partial" else [True]
    )
    assert decoded == [burst[-1]]
    # Different authoritative surfaces settle producer context separately before
    # later rows use fallback. They still share one GUI drain and newest decode.
    assert len(applied) == 2
    assert cached == list(burst)
    cached_full = [
        snap
        for snap in cached
        if not snap.lfg_unavailable and not snap.roster_unavailable
    ]
    assert len(cached_full) == (1 if snapshots.startswith("full_then") else 0)


@pytest.mark.parametrize("partial_kind", ["lfg", "roster", "complementary"])
def test_snapshot_apply_queue_persists_real_full_before_partial(
    partial_kind: str,
    tmp_path: Path,
):
    full = _live_snapshot()
    full.roster = [_live_roster_member("Full-Roster-Realm")]
    lfg_partial = _live_snapshot()
    lfg_partial.applicants[0].name = "Partial-Applicant-Realm"
    lfg_partial.roster_unavailable = True
    roster_partial = Snapshot(
        listing=None,
        version=full.version,
        roster=[_live_roster_member("Partial-Roster-Realm")],
        lfg_unavailable=True,
    )
    tail = {
        "lfg": (lfg_partial,),
        "roster": (roster_partial,),
        "complementary": (lfg_partial, roster_partial),
    }[partial_kind]
    callbacks: list[object] = []
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
    queue = main_mod._SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=lambda _snap: None),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        live_snapshot_cache_writer=writer,
        scheduler=callbacks.append,
    )

    queue.enqueue_snapshot(full)
    for partial in tail:
        queue.enqueue_snapshot(partial)
    callbacks.pop(0)()

    assert writer.close()
    restored = load_live_snapshot(tmp_path)
    assert restored is not None
    assert restored.snapshot == full


@pytest.mark.parametrize("same_context", [True, False])
def test_snapshot_apply_queue_scopes_applicant_authority_to_listing(
    same_context: bool,
    tmp_path: Path,
):
    state = AppState()
    machine = main_mod.StateMachine(state)
    callbacks: list[object] = []
    full = _live_snapshot()
    partial = replace(
        _live_snapshot(),
        listing=(
            full.listing
            if same_context
            else replace(full.listing, key_level=full.listing.key_level + 1)
        ),
        applicants=[],
        applicants_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
    queue = main_mod._SnapshotApplyQueue(
        machine,
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        live_snapshot_cache_writer=writer,
        scheduler=callbacks.append,
    )

    queue.enqueue_snapshot(full)
    queue.enqueue_snapshot(partial)
    callbacks.pop(0)()

    assert state.listing is not None
    assert state.listing.key_level == partial.listing.key_level
    if same_context:
        assert {row.name for row in state.applicants.values()} == {"Healer-Realm"}
    else:
        assert state.applicants == {}
    assert writer.close()
    restored = load_live_snapshot(tmp_path)
    if same_context:
        assert restored is not None
        assert restored.snapshot == full
    else:
        assert restored is None


def test_snapshot_apply_queue_does_not_merge_authority_across_producers(tmp_path: Path):
    state = AppState()
    machine = main_mod.StateMachine(state)
    callbacks: list[object] = []
    version_updates: list[int] = []
    applicant_adds: list[str] = []
    machine.versionUpdated.connect(version_updates.append)
    machine.applicantAdded.connect(lambda row: applicant_adds.append(row.name))
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    older_full = _live_snapshot()
    older_full.version = DecodedVersion(
        addon_version="0.4.3",
        game_version="12.0.5",
        region_id=3,
        player_name="Host-OldRealm",
    )
    older_full.leader_key = DecodedLeaderKey(
        key_level=14,
        challenge_map_id=401,
        player_name="Host-OldRealm",
    )
    newer_roster = Snapshot(
        listing=None,
        version=DecodedVersion(
            addon_version="0.4.3",
            game_version="12.0.5",
            region_id=1,
            player_name="Host-NewRealm",
        ),
        leader_key=DecodedLeaderKey(
            key_level=20,
            challenge_map_id=503,
            player_name="Host-NewRealm",
        ),
        roster=[_live_roster_member("Host-NewRealm")],
        lfg_unavailable=True,
    )
    queue = main_mod._SnapshotApplyQueue(
        machine,
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        live_snapshot_cache_writer=writer,
        scheduler=callbacks.append,
    )

    queue.enqueue_snapshot(older_full)
    queue.enqueue_snapshot(newer_roster)
    callbacks.pop(0)()

    assert version_updates == [1]
    assert state.player.full_name == "Host-NewRealm"
    assert state.listing is None
    assert applicant_adds == []
    assert state.applicants == {}
    assert {row.name for row in state.party_members.values()} == {"Host-NewRealm"}
    assert state.leader_key is not None
    assert state.leader_key.key_level == 20
    assert writer.close()
    assert load_live_snapshot(tmp_path) is None


@pytest.mark.parametrize("placeholder_name", ["?", "unknown", "UnknownObject-Realm"])
def test_snapshot_apply_queue_preserves_authority_before_placeholder_version(
    placeholder_name: str,
):
    callbacks: list[object] = []
    applied: list[Snapshot] = []
    state = AppState()
    machine = main_mod.StateMachine(state)

    def apply(snap: Snapshot) -> None:
        applied.append(snap)
        machine.apply_snapshot(snap)

    full = _live_snapshot()
    assert full.version is not None
    restricted = Snapshot(
        listing=None,
        version=replace(
            full.version,
            addon_version="0.4.4",
            player_name=placeholder_name,
        ),
        lfg_unavailable=True,
        roster_unavailable=True,
        applicants_unavailable=True,
    )
    queue = main_mod._SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=apply),
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )

    queue.enqueue_snapshot(full)
    queue.enqueue_snapshot(restricted)
    callbacks.pop(0)()

    assert len(applied) == 2
    assert applied[0].listing == full.listing
    assert applied[0].applicants == full.applicants
    assert applied[1].version == restricted.version
    assert state.player.full_name == full.version.player_name
    assert state.player.region_id == full.version.region_id
    assert state.player.addon_version == restricted.version.addon_version
    assert {row.name for row in state.applicants.values()} == {"Healer-Realm"}


def test_snapshot_apply_queue_preserves_positive_leader_before_zero_partial():
    state = AppState()
    machine = main_mod.StateMachine(state)
    callbacks: list[object] = []
    full = _live_snapshot()
    full.leader_key = DecodedLeaderKey(
        key_level=14,
        challenge_map_id=401,
        player_name="Host-Realm",
    )
    roster_partial = Snapshot(
        listing=None,
        version=full.version,
        leader_key=DecodedLeaderKey(
            key_level=0,
            challenge_map_id=0,
            player_name="",
        ),
        roster=[_live_roster_member("Host-Realm")],
        lfg_unavailable=True,
    )
    queue = main_mod._SnapshotApplyQueue(
        machine,
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )

    queue.enqueue_snapshot(full)
    queue.enqueue_snapshot(roster_partial)
    callbacks.pop(0)()

    assert state.leader_key is not None
    assert state.leader_key.key_level == 14


def test_snapshot_apply_queue_suppresses_terminal_version_superseded_after_clear():
    state = AppState()
    machine = main_mod.StateMachine(state)
    callbacks: list[object] = []
    version_updates: list[int] = []
    machine.versionUpdated.connect(version_updates.append)
    terminal = Snapshot(
        listing=None,
        version=DecodedVersion(
            addon_version="0.4.3",
            game_version="12.0.5",
            region_id=3,
            player_name="Host-OldRealm",
        ),
        terminal_clear=True,
    )
    current = _live_snapshot()
    current.version = DecodedVersion(
        addon_version="0.4.3",
        game_version="12.0.5",
        region_id=1,
        player_name="Host-NewRealm",
    )
    queue = main_mod._SnapshotApplyQueue(
        machine,
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        scheduler=callbacks.append,
    )

    queue.enqueue_snapshot(terminal)
    queue.enqueue_snapshot(current)
    callbacks.pop(0)()

    assert version_updates == [1]
    assert state.player.full_name == "Host-NewRealm"


@pytest.mark.parametrize("post_clear_kind", ["full", "lfg_partial"])
def test_snapshot_apply_queue_keeps_terminal_clear_before_new_state(
    post_clear_kind: str,
    tmp_path: Path,
):
    state = AppState()
    machine = main_mod.StateMachine(state)
    callbacks: list[object] = []
    clear_events: list[bool] = []
    machine.cleared.connect(lambda: clear_events.append(True))
    previous = _live_snapshot()
    previous.roster = [_live_roster_member("Previous-Realm")]
    machine.apply_snapshot(previous)
    assert save_live_snapshot(tmp_path, previous)
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)

    terminal = Snapshot(listing=None, version=None, terminal_clear=True)
    current = _live_snapshot()
    current.applicants[0].name = "Current-Applicant-Realm"
    if post_clear_kind == "lfg_partial":
        current.roster = []
        current.roster_unavailable = True
    else:
        current.roster = [_live_roster_member("Current-Roster-Realm")]

    queue = main_mod._SnapshotApplyQueue(
        machine,
        object(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
        generation=0,
        live_snapshot_cache_writer=writer,
        scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(terminal)
    queue.enqueue_snapshot(current)
    callbacks.pop(0)()

    assert clear_events == [True]
    assert {row.name for row in state.applicants.values()} == {
        "Current-Applicant-Realm"
    }
    if post_clear_kind == "full":
        assert {row.name for row in state.party_members.values()} == {
            "Current-Roster-Realm"
        }
    else:
        assert state.party_members == {}
    assert writer.close()
    restored = load_live_snapshot(tmp_path)
    if post_clear_kind == "full":
        assert restored is not None
        assert restored.snapshot.applicants[0].name == "Current-Applicant-Realm"
    else:
        assert restored is None


@pytest.mark.usefixtures("immediate_snapshot_apply")
def test_replace_screenshot_watcher_restores_old_generation_when_new_start_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            if self.path.name == "new":
                raise RuntimeError("cannot watch")

        def stop(self) -> None:
            pass

    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)

    old = main_mod._replace_screenshot_watcher(
        None,
        tmp_path / "old",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
    )
    with pytest.raises(RuntimeError, match="cannot watch"):
        main_mod._replace_screenshot_watcher(
            old,
            tmp_path / "new",
            machine,
            object(),
            lambda *_args: None,
            signal_gate=gate,
        )

    old.snapshotReceived.emit("old-after-failed-replace")

    assert machine.snapshots == ["old-after-failed-replace"]


@pytest.mark.usefixtures("immediate_snapshot_apply")
def test_replace_screenshot_watcher_keeps_new_generation_when_old_stop_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            calls.append(f"start:{self.path.name}")

        def stop(self) -> None:
            calls.append(f"stop:{self.path.name}")
            if self.path.name == "old":
                raise RuntimeError("old stop failed")

    calls: list[str] = []
    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)

    old = main_mod._replace_screenshot_watcher(
        None,
        tmp_path / "old",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
    )

    main_mod._replace_screenshot_watcher(
        old,
        tmp_path / "new",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
        stop_runner=lambda worker: worker(),
    )

    new = created[-1]
    old.snapshotReceived.emit("old-after-replace")
    new.snapshotReceived.emit("new-after-replace")

    assert calls == ["start:old", "start:new", "stop:old"]
    assert machine.snapshots == ["new-after-replace"]


@pytest.mark.usefixtures("immediate_snapshot_apply")
def test_replace_screenshot_watcher_keeps_committed_replacement_owned_when_hook_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()
            self.stop_calls = 0

        def start(self) -> None:
            pass

        def stop(self) -> None:
            self.stop_calls += 1

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    old = main_mod._replace_screenshot_watcher(
        None,
        tmp_path / "old",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
    )
    caplog.set_level(logging.WARNING, logger="applicant_scout")

    new = main_mod._replace_screenshot_watcher(
        old,
        tmp_path / "new",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
        stop_runner=lambda worker: worker(),
        on_committed=lambda _watcher: (_ for _ in ()).throw(
            RuntimeError("source hook failed")
        ),
    )

    old.snapshotReceived.emit("old-after-commit")
    new.snapshotReceived.emit("new-after-commit")

    assert old.stop_calls == 1
    assert new.stop_calls == 0
    assert gate.generation == 2
    assert machine.snapshots == ["new-after-commit"]
    assert "runtime source hook failed" in caplog.text


def test_quiesce_screenshot_ingestion_flushes_before_invalidate():
    gate = main_mod._WatcherSignalGate()
    events: list[str] = []

    class FakeQueue:
        def flush(self) -> None:
            assert gate.is_current(0)
            events.append("queue_flush")

    class FakeWatcher:
        _applicant_scout_apply_queue = FakeQueue()

        def request_stop(self) -> None:
            events.append("request_stop")

    main_mod._quiesce_screenshot_ingestion(FakeWatcher(), gate)

    assert events == ["request_stop", "queue_flush"]


def test_worker_snapshot_is_retained_before_source_file_can_be_deleted(
    qapp,
    tmp_path: Path,
):
    del qapp
    image_path = tmp_path / "WoWScrnShot_queued.jpg"
    image_path.write_bytes(b"owned transport")
    stat_result = image_path.stat()
    source = screenshot_mod.SnapshotSource(
        mtime_ns=stat_result.st_mtime_ns,
        file_id=str(image_path),
        size=stat_result.st_size,
        file_identity=(stat_result.st_dev, stat_result.st_ino),
    )
    snap = Snapshot(listing=None, version=None, source=source)
    watcher = screenshot_mod.ScreenshotWatcher(tmp_path)
    gate = main_mod._WatcherSignalGate()
    applied: list[object] = []
    callbacks: list[object] = []

    class Machine:
        def apply_snapshot(self, incoming: object) -> None:
            applied.append(incoming)

    queue = main_mod._connect_screenshot_watcher(
        watcher,
        Machine(),
        object(),
        lambda *_args: None,
        signal_gate=gate,
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    setattr(watcher, "_applicant_scout_apply_queue", queue)
    emitted: list[bool] = []

    def emit_then_retire() -> None:
        accepted = watcher._emit_snapshot(snap)
        emitted.append(accepted)
        if accepted:
            screenshot_mod._unlink_if_source_matches(image_path, source)

    worker = threading.Thread(target=emit_then_retire)
    worker.start()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert emitted == [True]
    assert not image_path.exists()
    assert applied == []
    assert len(callbacks) == 1

    main_mod._quiesce_screenshot_ingestion(watcher, gate)

    assert applied == [snap]
    assert not gate.is_current(0)


def test_one_shot_callback_runs_terminal_cleanup_once():
    calls: list[str] = []
    callback = main_mod._make_one_shot_callback(lambda: calls.append("cleanup"))

    callback()
    callback()

    assert calls == ["cleanup"]


def test_application_event_loop_reconciles_wow_startup_before_runtime_shutdown(
    monkeypatch: pytest.MonkeyPatch,
):
    events: list[str] = []

    class FakeApp:
        def exec(self) -> int:
            events.append("exec")
            return 17

    class FakeConfigurator:
        def request(self, enabled: bool) -> None:
            events.append(f"request:{enabled}")

        def close(self) -> None:
            events.append("close")

    class FakeOwner:
        def close(self) -> None:
            events.append("owner-close")

    monkeypatch.setattr(
        main_mod,
        "_shutdown_runtime",
        lambda *_args: events.append("shutdown"),
    )

    result = main_mod._run_application_event_loop(
        FakeApp(),  # type: ignore[arg-type]
        wow_sync_startup_configurator=FakeConfigurator(),  # type: ignore[arg-type]
        sync_with_wow=True,
        watcher_getter=lambda: object(),  # type: ignore[return-value]
        window=object(),  # type: ignore[arg-type]
        cache=object(),  # type: ignore[arg-type]
        live_snapshot_writer=object(),  # type: ignore[arg-type]
        wcl_client=object(),  # type: ignore[arg-type]
        runtime_owner=FakeOwner(),  # type: ignore[arg-type]
    )

    assert result == 17
    assert events == ["request:True", "exec", "close", "shutdown", "owner-close"]


def test_application_event_loop_attempts_full_cleanup_without_masking_exec_failure(
    monkeypatch: pytest.MonkeyPatch,
):
    events: list[str] = []

    class FakeApp:
        def exec(self) -> int:
            events.append("exec")
            raise RuntimeError("event loop failed")

    class FakeConfigurator:
        def request(self, enabled: bool) -> None:
            events.append(f"request:{enabled}")

        def close(self) -> None:
            events.append("close")
            raise RuntimeError("configurator close failed")

    class FakeOwner:
        def close(self) -> None:
            events.append("owner-close")
            raise RuntimeError("owner close failed")

    def watcher_getter():
        events.append("watcher-getter")
        raise RuntimeError("watcher getter failed")

    def fail_shutdown(watcher, *_args) -> None:
        events.append(f"shutdown:{watcher}")
        raise RuntimeError("shutdown failed")

    monkeypatch.setattr(main_mod, "_shutdown_runtime", fail_shutdown)

    with pytest.raises(RuntimeError, match="event loop failed"):
        main_mod._run_application_event_loop(
            FakeApp(),  # type: ignore[arg-type]
            wow_sync_startup_configurator=FakeConfigurator(),  # type: ignore[arg-type]
            sync_with_wow=False,
            watcher_getter=watcher_getter,
            window=object(),  # type: ignore[arg-type]
            cache=object(),  # type: ignore[arg-type]
            live_snapshot_writer=object(),  # type: ignore[arg-type]
            wcl_client=object(),  # type: ignore[arg-type]
            runtime_owner=FakeOwner(),  # type: ignore[arg-type]
        )

    assert events == [
        "request:False",
        "exec",
        "close",
        "watcher-getter",
        "shutdown:None",
        "owner-close",
    ]


@pytest.mark.skipif(main_mod.sys.platform != "win32", reason="Windows mutex contract")
def test_application_event_loop_holds_runtime_owner_through_shutdown(
    monkeypatch: pytest.MonkeyPatch,
):
    owner_name = f"Global\\{runtime_control_mod.CONTROL_SERVER_BASENAME}.Shutdown.{time.time_ns()}"
    owner = main_mod._acquire_runtime_owner(owner_name)
    assert owner is not None

    class FakeApp:
        def exec(self) -> int:
            return 0

    class FakeConfigurator:
        def request(self, _enabled: bool) -> None:
            pass

        def close(self) -> None:
            pass

    def assert_owner_still_held(*_args) -> None:
        assert main_mod._acquire_runtime_owner(owner_name) is None

    monkeypatch.setattr(main_mod, "_shutdown_runtime", assert_owner_still_held)

    main_mod._run_application_event_loop(
        FakeApp(),  # type: ignore[arg-type]
        wow_sync_startup_configurator=FakeConfigurator(),  # type: ignore[arg-type]
        sync_with_wow=False,
        watcher_getter=lambda: None,
        window=object(),  # type: ignore[arg-type]
        cache=object(),  # type: ignore[arg-type]
        live_snapshot_writer=None,
        wcl_client=object(),  # type: ignore[arg-type]
        runtime_owner=owner,
    )

    replacement = main_mod._acquire_runtime_owner(owner_name)
    assert replacement is not None
    replacement.close()


def test_run_application_event_loop_resolves_current_watcher_at_shutdown():
    pending_retirement: list[Callable[[], None]] = []

    class RetiredWatcher:
        request_stop_calls = 0
        stop_calls = 0

        def request_stop(self) -> None:
            self.request_stop_calls += 1

        def stop(self) -> None:
            self.stop_calls += 1

    class CurrentWatcher:
        stop_calls = 0
        index_flush_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1
            self.index_flush_calls += 1

    initial_watcher = RetiredWatcher()
    replacement_watcher = CurrentWatcher()
    retired_watchers = main_mod._RetiredScreenshotWatchers()
    retired_watchers.retire(
        initial_watcher,  # type: ignore[arg-type]
        stop_runner=pending_retirement.append,
    )
    setattr(
        replacement_watcher,
        main_mod._RETIRED_WATCHER_TRACKER_ATTR,
        retired_watchers,
    )
    current = {"watcher": initial_watcher}

    class FakeApp:
        def exec(self) -> int:
            current["watcher"] = replacement_watcher
            return 0

    class FakeConfigurator:
        def request(self, _enabled: bool) -> None:
            pass

        def close(self) -> None:
            pass

    class FakeWindow:
        def shutdown_fetches(self) -> bool:
            return True

    class FakeCache:
        def close(self) -> bool:
            return True

    class FakeClient:
        def close(self) -> None:
            pass

    main_mod._run_application_event_loop(
        FakeApp(),  # type: ignore[arg-type]
        wow_sync_startup_configurator=FakeConfigurator(),  # type: ignore[arg-type]
        sync_with_wow=False,
        watcher_getter=lambda: current["watcher"],  # type: ignore[return-value]
        window=FakeWindow(),  # type: ignore[arg-type]
        cache=FakeCache(),  # type: ignore[arg-type]
        live_snapshot_writer=None,
        wcl_client=FakeClient(),  # type: ignore[arg-type]
    )

    assert replacement_watcher.stop_calls == 1
    assert replacement_watcher.index_flush_calls == 1
    assert initial_watcher.request_stop_calls == 2
    assert initial_watcher.stop_calls == 1

    pending_retirement[0]()
    assert initial_watcher.stop_calls == 1


def test_shutdown_runtime_orders_fetch_drain_before_cache_and_client_close():
    events: list[str] = []

    class FakeWatcher:
        def stop(self) -> None:
            events.append("watcher_stop")

    class FakeWindow:
        def shutdown_fetches(self) -> bool:
            events.append("fetches_shutdown")
            return True

    class FakeCache:
        def close(self) -> bool:
            events.append("cache_close")
            return True

    class FakeWriter:
        def close(self) -> None:
            events.append("snapshot_writer_close")

    class FakeClient:
        def close(self) -> None:
            events.append("client_close")

    main_mod._shutdown_runtime(  # type: ignore[arg-type]
        FakeWatcher(),
        FakeWindow(),
        FakeCache(),
        FakeWriter(),
        FakeClient(),
    )

    assert events == [
        "watcher_stop",
        "fetches_shutdown",
        "cache_close",
        "snapshot_writer_close",
        "client_close",
    ]


def test_shutdown_runtime_persists_cache_and_closes_client_when_drain_fails(caplog):
    """P0-2: a stuck fetch pool must not silently drop the cache write."""
    events: list[str] = []

    class FakeWindow:
        def shutdown_fetches(self) -> bool:
            events.append("fetches_shutdown")
            return False

    class FakeCache:
        def close(self) -> bool:
            events.append("cache_close")
            return True

    class FakeWriter:
        def close(self) -> None:
            events.append("snapshot_writer_close")

    class FakeClient:
        def close(self) -> None:
            events.append("client_close")

    main_mod._shutdown_runtime(  # type: ignore[arg-type]
        None,
        FakeWindow(),
        FakeCache(),
        FakeWriter(),
        FakeClient(),
    )

    assert events == [
        "fetches_shutdown",
        "cache_close",
        "snapshot_writer_close",
        "client_close",
    ]
    assert "did not fully drain" in caplog.text


def test_shutdown_runtime_drains_snapshot_apply_queue_before_writer_close():
    """P1-b: the last queued snapshot must reach the overlay before close."""
    events: list[str] = []

    class FakeApplyQueue:
        def flush(self) -> None:
            events.append("apply_queue_flush")

    class FakeWatcher:
        _applicant_scout_apply_queue = FakeApplyQueue()

        def stop(self) -> None:
            events.append("watcher_stop")

    class FakeWindow:
        def shutdown_fetches(self) -> bool:
            events.append("fetches_shutdown")
            return True

    class FakeCache:
        def close(self) -> bool:
            events.append("cache_close")
            return True

    class FakeWriter:
        def close(self) -> None:
            events.append("snapshot_writer_close")

    class FakeClient:
        def close(self) -> None:
            events.append("client_close")

    main_mod._shutdown_runtime(  # type: ignore[arg-type]
        FakeWatcher(),
        FakeWindow(),
        FakeCache(),
        FakeWriter(),
        FakeClient(),
    )

    assert events == [
        "watcher_stop",
        "apply_queue_flush",
        "fetches_shutdown",
        "cache_close",
        "snapshot_writer_close",
        "client_close",
    ]


def test_shutdown_runtime_survives_failing_apply_queue_flush(caplog):
    """P1-b: a broken apply queue must not block the quit path."""
    events: list[str] = []

    class BrokenApplyQueue:
        def flush(self) -> None:
            raise RuntimeError("flush unavailable")

    class FakeWatcher:
        _applicant_scout_apply_queue = BrokenApplyQueue()

        def stop(self) -> None:
            events.append("watcher_stop")

    class FakeWindow:
        def shutdown_fetches(self) -> bool:
            return True

    class FakeCache:
        def close(self) -> bool:
            events.append("cache_close")
            return True

    class FakeWriter:
        def close(self) -> None:
            events.append("snapshot_writer_close")

    class FakeClient:
        def close(self) -> None:
            events.append("client_close")

    main_mod._shutdown_runtime(  # type: ignore[arg-type]
        FakeWatcher(),
        FakeWindow(),
        FakeCache(),
        FakeWriter(),
        FakeClient(),
    )

    assert events == [
        "watcher_stop",
        "cache_close",
        "snapshot_writer_close",
        "client_close",
    ]
    assert "Could not drain pending snapshot queue" in caplog.text


def test_wow_sync_configurator_close_bounds_slow_worker(caplog):
    """P1-a: an unbounded join() must not hang quit on a stuck worker."""
    configurator = main_mod._WowSyncStartupConfigurator(
        configure=lambda _enabled: None
    )
    join_timeouts: list[float | None] = []

    class _StuckThread:
        name = "stuck-startup-worker"

        def join(self, timeout: float | None = None) -> None:
            join_timeouts.append(timeout)
            configurator._threads.discard(self)

        def is_alive(self) -> bool:
            return True

    configurator._threads.add(_StuckThread())  # type: ignore[arg-type]
    with caplog.at_level("WARNING"):
        assert configurator.close() is None

    assert len(join_timeouts) == 1
    assert 0 <= join_timeouts[0] <= main_mod._WOW_SYNC_CLOSE_JOIN_TIMEOUT_S
    assert "did not finish" in caplog.text


@pytest.mark.parametrize("budget", [0.0, 1.0])
def test_retired_watchers_stop_all_requests_first_within_budget(
    monkeypatch: pytest.MonkeyPatch, caplog, budget
):
    """P1-a: stops share one budget; slow stragglers log and quit continues."""
    events: list[tuple[str, str]] = []

    class FakeWatcher:
        def __init__(self, name: str) -> None:
            self._name = name

        def request_stop(self) -> None:
            events.append((self._name, "request"))

        def stop(self) -> None:
            events.append((self._name, "stop"))

    tracker = main_mod._RetiredScreenshotWatchers()
    tracker._watchers[1] = FakeWatcher("a")  # type: ignore[assignment]
    tracker._watchers[2] = FakeWatcher("b")  # type: ignore[assignment]
    monkeypatch.setattr(main_mod, "_RETIRED_WATCHERS_STOP_BUDGET_S", budget)

    with caplog.at_level("WARNING"):
        tracker.stop_all()

    expected = [
        ("a", "request"),
        ("b", "request"),
        ("a", "stop"),
        ("b", "stop"),
    ]
    if budget == 0.0:
        assert events == []
        assert set(tracker._watchers) == {1, 2}
        assert "budget" in caplog.text
    else:
        assert events == expected
        assert tracker._watchers == {}


def test_shutdown_runtime_closes_remaining_resources_after_cache_failure(caplog):
    events: list[str] = []

    class FakeWindow:
        def shutdown_fetches(self) -> bool:
            events.append("fetches_shutdown")
            return True

    class FakeCache:
        def close(self) -> bool:
            events.append("cache_close")
            raise OSError("cache unavailable")

    class FakeWriter:
        def close(self) -> None:
            events.append("snapshot_writer_close")

    class FakeClient:
        def close(self) -> None:
            events.append("client_close")

    main_mod._shutdown_runtime(  # type: ignore[arg-type]
        None,
        FakeWindow(),
        FakeCache(),
        FakeWriter(),
        FakeClient(),
    )

    assert events == [
        "fetches_shutdown",
        "cache_close",
        "snapshot_writer_close",
        "client_close",
    ]
    assert "Could not close WCL character cache" in caplog.text


def test_replace_watcher_aborts_without_inline_gui_work_when_scheduler_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    created: list[object] = []

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()
            self.stopped = False
            created.append(self)

        def start(self) -> None:
            self.snapshotReceived.emit("precommit")

        def stop(self) -> None:
            self.stopped = True

    def fail_schedule(_callback: Callable[[], None]) -> None:
        raise RuntimeError("GUI scheduler unavailable")

    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", fail_schedule)

    with pytest.raises(RuntimeError, match="GUI scheduler unavailable"):
        main_mod._replace_screenshot_watcher(
            None,
            tmp_path / "new",
            machine,
            object(),
            lambda *_args: None,
            signal_gate=gate,
        )

    assert machine.snapshots == []
    assert gate.generation == 0
    assert len(created) == 1
    assert created[0].stopped is True


def test_rolled_back_watcher_callback_cannot_apply_after_successful_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    callbacks: list[Callable[[], None]] = []

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()
            self.cleanupStatus = FakeSignal()

        def start(self) -> None:
            self.snapshotReceived.emit(self.path.name)
            if self.path.name == "failed":
                self.cleanupStatus.emit("old cleanup status")

        def stop(self) -> None:
            pass

    def partially_schedule(callback: Callable[[], None]) -> None:
        if callbacks:
            raise RuntimeError("GUI scheduler unavailable")
        callbacks.append(callback)

    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", partially_schedule)

    with pytest.raises(RuntimeError, match="GUI scheduler unavailable"):
        main_mod._replace_screenshot_watcher(
            None, tmp_path / "failed", machine, object(), lambda *_args: None,
            signal_gate=gate,
        )
    assert not machine.snapshots

    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", callbacks.append)
    main_mod._replace_screenshot_watcher(
        None, tmp_path / "retry", machine, object(), lambda *_args: None,
        signal_gate=gate,
    )

    for callback in callbacks:
        callback()
    assert machine.snapshots == ["retry"]


def test_failed_watcher_signal_connection_retires_prepared_generation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    gate = main_mod._WatcherSignalGate()
    stopped = []

    class BrokenSignal:
        def connect(self, *_args: object) -> None:
            raise RuntimeError("cannot connect watcher signal")

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = BrokenSignal()

        def start(self) -> None:
            pytest.fail("watcher started without complete signal connections")

        def stop(self) -> None:
            stopped.append(self.path)

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    path = tmp_path / "new"
    with pytest.raises(RuntimeError, match="cannot connect watcher signal"):
        main_mod._replace_screenshot_watcher(
            None, path, FakeMachine(), object(), lambda *_args: None,
            signal_gate=gate,
        )

    assert gate.is_current(0)
    assert not gate.is_current(1)
    assert stopped == [path]


@pytest.mark.parametrize("rollback", [False, True])
def test_watcher_leaves_screenshots_untouched_until_source_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    qtbot,
    rollback: bool,
):
    first = tmp_path / "WoWScrnShot_pending.jpg"
    first.write_bytes(b"fixture")
    second = tmp_path / "WoWScrnShot_live.jpg"
    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    callbacks: list[Callable[[], None]] = []
    precommit_source_preserved: list[bool] = []
    backlog_workers: list[threading.Thread] = []

    class StartingWatcher(screenshot_mod.ScreenshotWatcher):
        def start(self) -> None:
            self._on_new_file(first)
            precommit_source_preserved.append(first.exists())
            super().start()
            assert self._backlog_thread is not None
            backlog_workers.append(self._backlog_thread)

    def fail_scheduler_commit(_scheduler) -> None:
        raise RuntimeError("cannot commit screenshot scheduler")

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", StartingWatcher)
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", callbacks.append)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod, "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(Snapshot(None, None), True),
    )

    def replace_watcher():
        return main_mod._replace_screenshot_watcher(
            None, tmp_path, machine,
            SimpleNamespace(note_screenshot_cleanup_status=lambda _message: None),
            lambda *_args: None, signal_gate=gate,
        )

    if rollback:
        monkeypatch.setattr(
            main_mod._PreparedWatcherSignalScheduler, "commit", fail_scheduler_commit,
        )
        with pytest.raises(RuntimeError, match="cannot commit screenshot scheduler"):
            replace_watcher()
        backlog_workers[0].join(timeout=2.0)
        assert not backlog_workers[0].is_alive()
        assert first.exists()
        assert not callbacks
        assert gate.generation == 0
        return

    watcher = replace_watcher()
    try:
        assert precommit_source_preserved == [True]
        qtbot.waitUntil(lambda: not first.exists(), timeout=3000)
        while callbacks:
            callbacks.pop(0)()
        assert len(machine.snapshots) == 1
        second.write_bytes(b"next fixture")
        qtbot.waitUntil(lambda: not second.exists(), timeout=3000)
        while callbacks:
            callbacks.pop(0)()
        assert len(machine.snapshots) == 2
    finally:
        watcher.stop()


def test_snapshot_apply_dispatcher_runs_worker_submission_on_gui_thread():
    script = r"""
import os
import threading

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from applicant_scout.__main__ import (
    _initialize_snapshot_apply_dispatcher,
    _schedule_snapshot_apply,
)

app = QApplication([])
_initialize_snapshot_apply_dispatcher(app)
gui_thread_id = threading.get_ident()
deliveries = []

def deliver():
    deliveries.append(threading.get_ident())
    app.quit()

worker = threading.Thread(target=lambda: _schedule_snapshot_apply(deliver))
worker.start()
worker.join(timeout=2.0)
before_event_loop = list(deliveries)
QTimer.singleShot(5000, app.quit)
app.exec()
print(f"before={before_event_loop!r} deliveries={deliveries!r}")
raise SystemExit(
    0
    if not worker.is_alive()
    and before_event_loop == []
    and deliveries == [gui_thread_id]
    else 2
)
"""
    env = dict(main_mod.os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"

    completed = main_mod.subprocess.run(
        [main_mod.sys.executable, "-c", script],
        cwd=Path.cwd(),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "before=[] deliveries=[" in completed.stdout


def test_snapshot_apply_dispatcher_initializes_from_worker_thread():
    script = r"""
import os
import threading

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication
import applicant_scout.__main__ as main_mod

app = QApplication([])
assert main_mod._snapshot_apply_dispatcher is None
gui_thread_id = threading.get_ident()
deliveries = []

def deliver():
    deliveries.append(threading.get_ident())
    app.quit()

worker = threading.Thread(
    target=lambda: main_mod._schedule_snapshot_apply(deliver)
)
worker.start()
worker.join(timeout=2.0)
before_event_loop = list(deliveries)
from PySide6.QtCore import QTimer
QTimer.singleShot(5000, app.quit)
app.exec()
print(f"before={before_event_loop!r} deliveries={deliveries!r}")
raise SystemExit(
    0
    if not worker.is_alive()
    and before_event_loop == []
    and deliveries == [gui_thread_id]
    and main_mod._snapshot_apply_dispatcher is not None
    else 2
)
"""
    env = dict(main_mod.os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"

    completed = main_mod.subprocess.run(
        [main_mod.sys.executable, "-c", script],
        cwd=Path.cwd(),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "before=[] deliveries=[" in completed.stdout


def test_replace_screenshot_watcher_ignores_old_signal_emitted_during_old_stop_after_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", lambda callback: callback())

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            if self.path.name == "old":
                self.snapshotReceived.emit("old-during-stop")

    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)

    old = main_mod._replace_screenshot_watcher(
        None,
        tmp_path / "old",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
    )
    new = main_mod._replace_screenshot_watcher(
        old,
        tmp_path / "new",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
    )
    new.snapshotReceived.emit("new-after-replace")

    assert created == [old, new]
    assert machine.snapshots == ["new-after-replace"]


def test_replace_screenshot_watcher_keeps_old_signals_current_until_new_start_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", lambda callback: callback())

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            if self.path.name == "new":
                old.snapshotReceived.emit("old-during-new-start")
                raise RuntimeError("cannot watch")

        def stop(self) -> None:
            pass

    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)

    old = main_mod._replace_screenshot_watcher(
        None,
        tmp_path / "old",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
    )
    with pytest.raises(RuntimeError, match="cannot watch"):
        main_mod._replace_screenshot_watcher(
            old,
            tmp_path / "new",
            machine,
            object(),
            lambda *_args: None,
            signal_gate=gate,
        )

    assert machine.snapshots == ["old-during-new-start"]


class _SourceTransitionSignal:
    def __init__(self) -> None:
        self._callbacks: list[Callable[..., None]] = []

    def connect(self, callback: Callable[..., None]) -> None:
        self._callbacks.append(callback)

    def emit(self, *args: object) -> None:
        for callback in list(self._callbacks):
            callback(*args)


class _SourceTransitionReader:
    def lookup_profile(self, *_args: object, **_kwargs: object) -> None:
        return None

    def preload_region_async(
        self,
        _region: str | None,
        on_loaded: Callable[[], None] | None = None,
    ) -> None:
        if on_loaded is not None:
            on_loaded()


class _SourceTransitionWindow:
    def __init__(self) -> None:
        self.decoded: list[object] = []
        self.applied: list[object] = []
        self.restore_pending = False
        self.restore_expired_calls = 0

    def note_decode(self, snap: object) -> None:
        self.decoded.append(snap)

    def note_decode_failed(self, _path: str, _reason: str) -> None:
        pass

    def note_snapshot_applied(self, snap: object) -> None:
        self.applied.append(snap)

    def note_restored_snapshot(self, *_args: object) -> None:
        self.restore_pending = True

    def restored_snapshot_pending(self) -> bool:
        return self.restore_pending

    def restored_snapshot_pending_surfaces(self) -> tuple[bool, bool]:
        return True, True

    def restored_snapshot_listing_pending(self) -> bool:
        return True

    def note_screenshot_source_changed(self) -> None:
        self.restore_pending = False
        self.restore_expired_calls += 1


def test_screenshot_runtime_source_switch_without_frame_retires_old_authority(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    source_a_path = tmp_path / "A" / "Screenshots"
    source_b_path = tmp_path / "B" / "Screenshots"
    source_a = live_snapshot_source_identity(source_a_path)
    source_b = live_snapshot_source_identity(source_b_path)
    snapshot_a = replace(
        _live_snapshot(),
        roster=[_live_roster_member("Host-Realm")],
    )
    state = AppState()
    old_reader = _SourceTransitionReader()
    next_reader = _SourceTransitionReader()
    machine = main_mod.StateMachine(state, rio_reader=old_reader)
    machine.apply_snapshot(snapshot_a)
    writer = LiveSnapshotCacheWriter(
        tmp_path / "cache",
        source_id=source_a,
        defer_saves=False,
    )
    writer.submit(snapshot_a, now=100.0)
    window = _SourceTransitionWindow()

    class FakeWatcher:
        def __init__(self, path: Path, **_kwargs: object) -> None:
            self.path = path
            self.snapshotReceived = _SourceTransitionSignal()
            self.decodeFailed = _SourceTransitionSignal()
            self.stop_calls = 0

        def start(self) -> None:
            pass

        def request_stop(self) -> None:
            pass

        def stop(self) -> None:
            self.stop_calls += 1

    old_watcher = FakeWatcher(source_a_path)
    setattr(old_watcher, "_applicant_scout_source_id", source_a)
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda *_args, **_kwargs: next_reader,
    )

    new_watcher = main_mod._replace_screenshots_runtime(
        old_watcher,  # type: ignore[arg-type]
        source_b_path,
        machine,
        window,  # type: ignore[arg-type]
        lambda *_args: None,
        cache_dir=tmp_path / "cache",
        signal_gate=main_mod._WatcherSignalGate(),
        live_snapshot_cache_writer=writer,
        stop_runner=lambda worker: worker(),
    )

    assert new_watcher.path == source_b_path  # type: ignore[attr-defined]
    assert machine._rio_reader is next_reader
    assert writer.source_id == source_b
    assert state.player.full_name == ""
    assert state.listing is None
    assert state.leader_key is None
    assert state.applicants == {}
    assert state.party_members == {}
    assert window.restore_expired_calls == 1
    assert (
        load_live_snapshot(
            tmp_path / "cache",
            expected_source_id=source_b,
            now=101.0,
        )
        is None
    )


def test_screenshot_runtime_failed_source_start_discards_precommit_frame(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    source_a_path = tmp_path / "A" / "Screenshots"
    source_b_path = tmp_path / "B" / "Screenshots"
    source_a = live_snapshot_source_identity(source_a_path)
    snapshot_a = replace(
        _live_snapshot(),
        roster=[_live_roster_member("Host-Realm")],
    )
    snapshot_b = replace(
        snapshot_a,
        listing=replace(snapshot_a.listing, key_level=20),
        version=replace(snapshot_a.version, player_name="Alt-Realm"),
        applicants=[replace(snapshot_a.applicants[0], name="AltApplicant-Realm")],
    )
    state = AppState()
    old_reader = _SourceTransitionReader()
    next_reader = _SourceTransitionReader()
    machine = main_mod.StateMachine(state, rio_reader=old_reader)
    machine.apply_snapshot(snapshot_a)
    cache_dir = tmp_path / "cache"
    writer = LiveSnapshotCacheWriter(
        cache_dir,
        source_id=source_a,
        defer_saves=False,
    )
    writer.submit(snapshot_a, now=100.0)
    window = _SourceTransitionWindow()

    class FakeWatcher:
        def __init__(self, path: Path, **_kwargs: object) -> None:
            self.path = path
            self.snapshotReceived = _SourceTransitionSignal()
            self.decodeFailed = _SourceTransitionSignal()
            self.stop_calls = 0

        def start(self) -> None:
            self.snapshotReceived.emit(snapshot_b)
            raise RuntimeError("cannot watch B")

        def request_stop(self) -> None:
            pass

        def stop(self) -> None:
            self.stop_calls += 1

    old_watcher = FakeWatcher(source_a_path)
    setattr(old_watcher, "_applicant_scout_source_id", source_a)
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda *_args, **_kwargs: next_reader,
    )

    with pytest.raises(RuntimeError, match="cannot watch B"):
        main_mod._replace_screenshots_runtime(
            old_watcher,  # type: ignore[arg-type]
            source_b_path,
            machine,
            window,  # type: ignore[arg-type]
            lambda *_args: None,
            cache_dir=cache_dir,
            signal_gate=main_mod._WatcherSignalGate(),
            live_snapshot_cache_writer=writer,
        )

    assert machine._rio_reader is old_reader
    assert writer.source_id == source_a
    assert state.player.full_name == "Host-Realm"
    assert state.listing is not None and state.listing.key_level == 14
    assert set(state.applicants) == {"42:1"}
    assert set(state.party_members) == {"host-realm"}
    assert window.decoded == []
    restored = load_live_snapshot(
        cache_dir,
        expected_source_id=source_a,
        now=101.0,
    )
    assert restored is not None
    assert restored.snapshot.version == snapshot_a.version


def test_screenshot_runtime_commits_source_before_draining_fresh_backlog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    source_a_path = tmp_path / "A" / "Screenshots"
    source_b_path = tmp_path / "B" / "Screenshots"
    source_a = live_snapshot_source_identity(source_a_path)
    source_b = live_snapshot_source_identity(source_b_path)
    snapshot_a = replace(
        _live_snapshot(),
        roster=[_live_roster_member("Host-Realm")],
    )
    snapshot_b = replace(
        snapshot_a,
        listing=replace(snapshot_a.listing, key_level=20),
        version=replace(snapshot_a.version, player_name="Alt-Realm"),
        applicants=[replace(snapshot_a.applicants[0], name="AltApplicant-Realm")],
        roster=[_live_roster_member("Alt-Realm")],
    )
    cache_dir = tmp_path / "cache"
    assert save_live_snapshot(
        cache_dir,
        snapshot_a,
        source_id=source_a,
        now=time.time(),
    )
    state = AppState()
    machine = main_mod.StateMachine(state, rio_reader=_SourceTransitionReader())
    window = _SourceTransitionWindow()
    restore_callbacks: list[Callable[[], None]] = []
    monkeypatch.setattr(
        main_mod.QTimer,
        "singleShot",
        lambda _milliseconds, callback: restore_callbacks.append(callback),
    )
    assert main_mod._restore_live_snapshot_cache(
        cache_dir,
        machine,
        window,  # type: ignore[arg-type]
        expected_source_id=source_a,
    )
    writer = LiveSnapshotCacheWriter(
        cache_dir,
        source_id=source_a,
        defer_saves=False,
    )
    next_reader = _SourceTransitionReader()
    apply_callbacks: list[Callable[[], None]] = []
    monkeypatch.setattr(
        main_mod,
        "_schedule_snapshot_apply",
        apply_callbacks.append,
    )

    class FakeWatcher:
        def __init__(self, path: Path, **_kwargs: object) -> None:
            self.path = path
            self.snapshotReceived = _SourceTransitionSignal()
            self.decodeFailed = _SourceTransitionSignal()

        def start(self) -> None:
            self.snapshotReceived.emit(snapshot_b)

        def request_stop(self) -> None:
            pass

        def stop(self) -> None:
            pass

    old_watcher = FakeWatcher(source_a_path)
    setattr(old_watcher, "_applicant_scout_source_id", source_a)
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda *_args, **_kwargs: next_reader,
    )

    main_mod._replace_screenshots_runtime(
        old_watcher,  # type: ignore[arg-type]
        source_b_path,
        machine,
        window,  # type: ignore[arg-type]
        lambda *_args: None,
        cache_dir=cache_dir,
        signal_gate=main_mod._WatcherSignalGate(),
        live_snapshot_cache_writer=writer,
        stop_runner=lambda worker: worker(),
    )

    assert machine._rio_reader is next_reader
    assert writer.source_id == source_b
    assert state.player.full_name == ""
    assert len(apply_callbacks) == 1
    apply_callbacks.pop(0)()
    assert state.player.full_name == "Alt-Realm"
    assert state.listing is not None and state.listing.key_level == 20
    assert {row.name for row in state.applicants.values()} == {"AltApplicant-Realm"}
    assert set(state.party_members) == {"alt-realm"}
    assert window.decoded == [snapshot_b]
    assert window.applied == [snapshot_b]
    restored = load_live_snapshot(
        cache_dir,
        expected_source_id=source_b,
    )
    assert restored is not None
    assert restored.snapshot == replace(snapshot_b, source=None)

    restore_callbacks[0]()
    assert state.player.full_name == "Alt-Realm"
    assert state.listing is not None and state.listing.key_level == 20
    assert (
        load_live_snapshot(
            cache_dir,
            expected_source_id=source_b,
        )
        is not None
    )


def test_restore_rejects_config_cache_when_process_env_selects_another_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    _clean_load_config_env(monkeypatch, tmp_path)
    configured_source = tmp_path / "configured" / "_retail_" / "Screenshots"
    environment_source = tmp_path / "environment" / "_retail_" / "Screenshots"
    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        screenshots_path=str(configured_source),
    )
    configured_source_id = live_snapshot_source_identity(configured_source)
    cache_dir = main_mod.load_config().cache_dir
    assert save_live_snapshot(
        cache_dir,
        _live_snapshot(),
        source_id=configured_source_id,
        now=time.time(),
    )
    monkeypatch.setenv("APSCOUT_SCREENSHOTS_PATH", str(environment_source))
    effective_cfg = main_mod.load_config()
    effective_source_id = live_snapshot_source_identity(
        main_mod.screenshots_path_candidate(effective_cfg)
    )

    class RejectApplyMachine:
        def apply_snapshot(self, _snap: Snapshot) -> None:
            pytest.fail("mismatched cache must not be applied")

    assert not main_mod._restore_live_snapshot_cache(
        effective_cfg.cache_dir,
        RejectApplyMachine(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        expected_source_id=effective_source_id,
    )
    assert not (effective_cfg.cache_dir / LIVE_SNAPSHOT_CACHE_FILENAME).exists()


def test_screenshot_runtime_sets_rio_reader_before_watcher_backlog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", lambda callback: callback())

    class FakeWatcher:
        def __init__(self, _path: Path) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            self.snapshotReceived.emit("backlog-snapshot")

        def stop(self) -> None:
            pass

    class FakeMachine:
        def __init__(self) -> None:
            self.reader = "old-reader"
            self.reader_seen_by_snapshots: list[object] = []

        def set_rio_reader(self, reader: object) -> None:
            self.reader = reader

        def apply_snapshot(self, _snap: object) -> None:
            self.reader_seen_by_snapshots.append(self.reader)

    class FakeWindow:
        def note_decode(self, _snap: object) -> None:
            pass

        def note_decode_failed(self, _path: str, _reason: str) -> None:
            pass

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda _path: "new-reader",
    )
    machine = FakeMachine()

    main_mod._replace_screenshots_runtime(
        None,
        tmp_path / "new" / "Screenshots",
        machine,
        FakeWindow(),
        lambda *_args: None,
        signal_gate=main_mod._WatcherSignalGate(),
    )

    assert machine.reader_seen_by_snapshots == ["new-reader"]


def test_screenshot_runtime_keeps_old_reader_for_old_pending_signals(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(main_mod, "_schedule_snapshot_apply", lambda callback: callback())

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            if self.path.parent.name == "new":
                old_watcher.snapshotReceived.emit("old-during-new-start")
                self.snapshotReceived.emit("new-during-new-start")

        def stop(self) -> None:
            pass

    class FakeMachine:
        def __init__(self) -> None:
            self._rio_reader = "initial-reader"
            self.reader_seen_by_snapshots: list[tuple[object, object]] = []

        def set_rio_reader(self, reader: object) -> None:
            self._rio_reader = reader

        def apply_snapshot(self, snap: object) -> None:
            self.reader_seen_by_snapshots.append((snap, self._rio_reader))

    class FakeWindow:
        def note_decode(self, _snap: object) -> None:
            pass

        def note_decode_failed(self, _path: str, _reason: str) -> None:
            pass

    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    def reader_for_path(path: Path) -> str:
        return f"{path.parent.name}-reader"

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)
    monkeypatch.setattr(
        main_mod, "_raiderio_reader_for_screenshots_path", reader_for_path
    )
    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()
    old_watcher = main_mod._replace_screenshots_runtime(
        None,
        tmp_path / "old" / "Screenshots",
        machine,
        FakeWindow(),
        lambda *_args: None,
        signal_gate=gate,
    )

    main_mod._replace_screenshots_runtime(
        old_watcher,
        tmp_path / "new" / "Screenshots",
        machine,
        FakeWindow(),
        lambda *_args: None,
        signal_gate=gate,
    )

    assert machine.reader_seen_by_snapshots == [
        ("old-during-new-start", "old-reader"),
        ("new-during-new-start", "new-reader"),
    ]
    assert machine._rio_reader == "new-reader"


def test_screenshot_runtime_restores_rio_reader_when_watcher_start_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, _path: Path) -> None:
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            raise RuntimeError("cannot watch")

    class FakeMachine:
        def __init__(self) -> None:
            self._rio_reader = "old-reader"
            self.reader = "old-reader"

        def set_rio_reader(self, reader: object) -> None:
            self._rio_reader = reader
            self.reader = reader

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda _path: "new-reader",
    )
    machine = FakeMachine()

    with pytest.raises(RuntimeError, match="cannot watch"):
        main_mod._replace_screenshots_runtime(
            None,
            tmp_path / "new" / "Screenshots",
            machine,
            object(),
            lambda *_args: None,
            signal_gate=main_mod._WatcherSignalGate(),
        )

    assert machine.reader == "old-reader"


def test_screenshot_runtime_start_failure_preserves_old_reader_preload_ownership(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()
            self.request_stop_calls = 0
            self.stop_calls = 0

        def start(self) -> None:
            self.snapshotReceived.emit(
                Snapshot(
                    listing=None,
                    version=DecodedVersion("1", "12.0.0", 3, "Dmss-Ragnaros"),
                )
            )
            raise RuntimeError("cannot watch")

        def request_stop(self) -> None:
            self.request_stop_calls += 1

        def stop(self) -> None:
            self.stop_calls += 1

    class ControlledReader:
        def __init__(self) -> None:
            self.preload_calls: list[str | None] = []
            self.callbacks: list[Callable[[], None]] = []

        def lookup_profile(self, *_args, **_kwargs):
            return None

        def preload_region_async(
            self,
            region: str | None,
            on_loaded: Callable[[], None] | None = None,
        ) -> None:
            self.preload_calls.append(region)
            if on_loaded is not None:
                self.callbacks.append(on_loaded)

        def finish(self) -> None:
            callbacks, self.callbacks = self.callbacks, []
            for callback in callbacks:
                callback()

    old_reader = ControlledReader()
    next_reader = ControlledReader()
    state = AppState()
    state.player = main_mod.WoWPlayer("1", "12.0.0", 3, "Dmss-Ragnaros")
    machine = main_mod.StateMachine(state, rio_reader=old_reader)
    reenrichments: list[bool] = []
    monkeypatch.setattr(
        machine,
        "_reenrich_local_rio_rows",
        lambda: reenrichments.append(True),
    )
    machine._preload_local_rio_region("EU")
    active_before = machine._rio_preload_active
    generation_before = machine._rio_reader_generation
    gate = main_mod._WatcherSignalGate()
    old_watcher = FakeWatcher(tmp_path / "old" / "Screenshots")
    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda _path: next_reader,
    )

    with pytest.raises(RuntimeError, match="cannot watch"):
        main_mod._replace_screenshots_runtime(
            old_watcher,
            tmp_path / "new" / "Screenshots",
            machine,
            object(),
            lambda *_args: None,
            signal_gate=gate,
        )

    assert machine._rio_reader is old_reader
    assert machine._rio_reader_generation == generation_before
    assert machine._rio_preload_active == active_before
    assert machine._rio_reader_binding_depth == 0
    assert old_reader.preload_calls == ["EU"]
    assert next_reader.preload_calls == []
    assert gate.generation == 0
    assert old_watcher.request_stop_calls == 0
    assert old_watcher.stop_calls == 0
    assert len(created) == 1
    assert created[0].stop_calls == 1

    old_reader.finish()

    assert machine._rio_preload_active is None
    assert reenrichments == [True]


def test_screenshot_runtime_committed_failures_keep_new_watcher_owned_until_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()
            self.request_stop_calls = 0
            self.stop_calls = 0

        def start(self) -> None:
            pass

        def request_stop(self) -> None:
            self.request_stop_calls += 1
            if self.request_stop_calls == 1:
                raise RuntimeError("request stop failed")

        def stop(self) -> None:
            self.stop_calls += 1

    class RetryReader:
        def __init__(self) -> None:
            self.calls = 0

        def lookup_profile(self, *_args, **_kwargs):
            return None

        def preload_region_async(self, region: str | None, on_loaded=None) -> None:
            assert region == "EU"
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("preload failed")
            assert on_loaded is not None
            on_loaded()

    old_reader = object()
    next_reader = RetryReader()
    state = AppState()
    state.player = main_mod.WoWPlayer("1", "12.0.0", 3, "Dmss-Ragnaros")
    machine = main_mod.StateMachine(state, rio_reader=old_reader)
    reenrichments: list[bool] = []
    monkeypatch.setattr(
        machine,
        "_reenrich_local_rio_rows",
        lambda: reenrichments.append(True),
    )
    created: list[FakeWatcher] = []

    def create_watcher(path: Path) -> FakeWatcher:
        watcher = FakeWatcher(path)
        created.append(watcher)
        return watcher

    def fail_stop_schedule(_worker) -> None:
        raise RuntimeError("stop runner failed")

    monkeypatch.setattr(main_mod, "ScreenshotWatcher", create_watcher)
    monkeypatch.setattr(
        main_mod,
        "_raiderio_reader_for_screenshots_path",
        lambda _path: next_reader,
    )
    old_watcher = FakeWatcher(tmp_path / "old" / "Screenshots")
    gate = main_mod._WatcherSignalGate()
    caplog.set_level(logging.WARNING, logger="applicant_scout")

    new_watcher = main_mod._replace_screenshots_runtime(
        old_watcher,
        tmp_path / "new" / "Screenshots",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
        stop_runner=fail_stop_schedule,
    )

    created_watcher = created[0]
    assert new_watcher is created_watcher
    assert machine._rio_reader is next_reader
    assert gate.generation == 1
    assert next_reader.calls == 1
    assert old_watcher.request_stop_calls == 1
    assert old_watcher.stop_calls == 0
    assert "request stop failed" in caplog.text
    assert "stop runner failed" in caplog.text
    assert "preload failed" in caplog.text

    created_watcher.snapshotReceived.emit(
        Snapshot(
            listing=None,
            version=DecodedVersion("1", "12.0.0", 3, "Dmss-Ragnaros"),
        )
    )
    getattr(created_watcher, "_applicant_scout_apply_queue").flush()

    assert next_reader.calls == 2
    assert reenrichments == [True]
    assert machine._rio_reader_binding_depth == 0

    class FakeWindow:
        def shutdown_fetches(self) -> bool:
            return True

    class FakeCache:
        def close(self) -> bool:
            return True

    class FakeClient:
        def close(self) -> None:
            pass

    main_mod._shutdown_runtime(
        new_watcher,
        FakeWindow(),  # type: ignore[arg-type]
        FakeCache(),  # type: ignore[arg-type]
        None,
        FakeClient(),  # type: ignore[arg-type]
    )

    assert created_watcher.stop_calls == 1
    assert old_watcher.request_stop_calls == 2
    assert old_watcher.stop_calls == 1


def test_retired_watcher_shutdown_serializes_with_failed_async_stop():
    first_stop_started = threading.Event()
    release_first_stop = threading.Event()
    second_stop_started = threading.Event()
    shutdown_stop_requested = threading.Event()
    calls_lock = threading.Lock()
    request_stop_calls = 0
    stop_calls = 0
    active_stops = 0
    max_active_stops = 0

    class BlockingWatcher:
        def request_stop(self) -> None:
            nonlocal request_stop_calls
            request_stop_calls += 1
            if request_stop_calls == 2:
                shutdown_stop_requested.set()

        def stop(self) -> None:
            nonlocal stop_calls, active_stops, max_active_stops
            with calls_lock:
                stop_calls += 1
                call_number = stop_calls
                active_stops += 1
                max_active_stops = max(max_active_stops, active_stops)
            if call_number == 1:
                first_stop_started.set()
                assert release_first_stop.wait(timeout=5.0)
            else:
                second_stop_started.set()
            with calls_lock:
                active_stops -= 1
            if call_number == 1:
                raise RuntimeError("first stop failed")

    workers: list[threading.Thread] = []

    def start_worker(worker) -> None:
        thread = threading.Thread(target=worker)
        workers.append(thread)
        thread.start()

    tracker = main_mod._RetiredScreenshotWatchers()
    tracker.retire(BlockingWatcher(), stop_runner=start_worker)  # type: ignore[arg-type]
    assert first_stop_started.wait(timeout=5.0)

    shutdown_thread = threading.Thread(target=tracker.stop_all)
    shutdown_thread.start()

    assert shutdown_stop_requested.wait(timeout=5.0)
    assert not second_stop_started.wait(timeout=0.25)
    assert stop_calls == 1
    release_first_stop.set()
    shutdown_thread.join(timeout=5.0)
    workers[0].join(timeout=5.0)

    assert not shutdown_thread.is_alive()
    assert not workers[0].is_alive()
    assert stop_calls == 2
    assert max_active_stops == 1


def test_screenshot_runtime_keeps_new_reader_when_old_watcher_stop_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeSignal:
        def connect(self, _callback) -> None:
            pass

    class FakeWatcher:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.snapshotReceived = FakeSignal()
            self.decodeFailed = FakeSignal()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            stops.append(self.path.parent.name)
            if self.path.parent.name == "old":
                raise RuntimeError("old stop failed")

    class FakeMachine:
        def __init__(self) -> None:
            self._rio_reader = "old-reader"
            self.reader = "old-reader"

        def set_rio_reader(self, reader: object) -> None:
            self._rio_reader = reader
            self.reader = reader

    def reader_for_path(path: Path) -> str:
        return f"{path.parent.name}-reader"

    stops: list[str] = []
    monkeypatch.setattr(main_mod, "ScreenshotWatcher", FakeWatcher)
    monkeypatch.setattr(
        main_mod, "_raiderio_reader_for_screenshots_path", reader_for_path
    )
    machine = FakeMachine()
    gate = main_mod._WatcherSignalGate()

    old_watcher = main_mod._replace_screenshots_runtime(
        None,
        tmp_path / "old" / "Screenshots",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
    )
    assert machine.reader == "old-reader"

    main_mod._replace_screenshots_runtime(
        old_watcher,
        tmp_path / "new" / "Screenshots",
        machine,
        object(),
        lambda *_args: None,
        signal_gate=gate,
        stop_runner=lambda worker: worker(),
    )

    assert machine.reader == "new-reader"
    assert stops == ["old"]


@pytest.mark.parametrize("client_name", ["_retail_", "_ptr_", "_xptr_"])
def test_raiderio_reader_for_screenshots_path_passes_selected_client_root_and_cache_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    client_name: str,
):
    client_root = tmp_path / "World of Warcraft" / client_name
    screenshots_dir = client_root / "Screenshots"
    screenshots_dir.mkdir(parents=True)
    cache_dir = tmp_path / "cache"
    seen: list[tuple[Path, Path | None]] = []

    class FakeReader:
        def __init__(self, root: Path, *, cache_dir: Path | None = None):
            seen.append((root, cache_dir))

    monkeypatch.setattr(main_mod, "RaiderIOLocalReader", FakeReader)

    reader = main_mod._raiderio_reader_for_screenshots_path(
        screenshots_dir,
        cache_dir=cache_dir,
    )

    assert isinstance(reader, FakeReader)
    assert seen == [(client_root, cache_dir)]


def test_raiderio_reader_rejects_nested_screenshots_path(tmp_path: Path):
    nested = _retail_root(tmp_path) / "Interface" / "AddOns" / "Screenshots"

    assert main_mod._raiderio_reader_for_screenshots_path(nested) is None


def test_settings_saved_status_preserves_screenshots_path_warning():
    text, is_error = main_mod._settings_saved_status(
        [],
        path_warning="Screenshots folder warning: cached invalid path.",
    )

    assert is_error
    assert "Screenshots folder warning" in text


def test_settings_autosave_status_reports_pending_wcl_validation(tmp_path: Path):
    cfg = _cfg(tmp_path)
    cfg.draft_wcl_client_id = "draft-client"
    cfg.draft_wcl_client_secret = "draft-secret"

    text, is_error, is_warning = main_mod._settings_autosave_status(
        [],
        cfg,
    )

    assert not is_error
    assert is_warning
    assert text.startswith("Saved.")
    assert "pending validation" in text
    assert "Test WCL" in text


def test_settings_autosave_status_keeps_plain_saved_without_pending_draft(
    tmp_path: Path,
):
    cfg = _cfg(tmp_path)

    text, is_error, is_warning = main_mod._settings_autosave_status([], cfg)

    assert (text, is_error, is_warning) == ("Saved.", False, False)


def test_settings_autosave_status_combines_pending_validation_with_env_override(
    tmp_path: Path,
):
    cfg = _cfg(tmp_path)
    cfg.draft_wcl_client_id = "draft-client"

    text, is_error, is_warning = main_mod._settings_autosave_status(
        ["APSCOUT_DRAFT_WCL_CLIENT_ID"],
        cfg,
    )

    assert is_error
    assert not is_warning
    assert "environment overrides" in text
    assert "APSCOUT_DRAFT_WCL_CLIENT_ID" in text
    assert "pending validation" in text


def test_settings_autosave_status_combines_pending_validation_with_screenshots_warning(
    tmp_path: Path,
):
    cfg = _cfg(tmp_path)
    cfg.draft_wcl_client_secret = "draft-secret"

    text, is_error, is_warning = main_mod._settings_autosave_status(
        [],
        cfg,
        path_warning="Screenshots folder warning: cached invalid path.",
    )

    assert is_error
    assert not is_warning
    assert "Screenshots folder warning" in text
    assert "pending validation" in text


def test_settings_autosave_status_accepts_cached_screenshots_warning_without_recheck(
    tmp_path: Path,
):
    cfg = _cfg(tmp_path)

    text, is_error, is_warning = main_mod._settings_autosave_status(
        [],
        cfg,
        path_warning="Screenshots folder warning: cached slow path.",
    )

    assert is_error
    assert not is_warning
    assert text == "Screenshots folder warning: cached slow path."


def test_settings_wcl_test_success_status_does_not_look_like_plain_autosave():
    text, is_error = main_mod._settings_wcl_test_success_status([])

    assert not is_error
    assert text == "WCL credentials are valid."


def test_settings_wcl_test_success_status_keeps_override_warning():
    text, is_error = main_mod._settings_wcl_test_success_status(
        ["APSCOUT_WCL_CLIENT_ID"],
    )

    assert is_error
    assert text.startswith("WCL credentials are valid, but ")
    assert "environment overrides" in text
    assert "APSCOUT_WCL_CLIENT_ID" in text


def test_settings_wcl_test_success_status_keeps_screenshots_warning():
    text, is_error = main_mod._settings_wcl_test_success_status(
        [],
        path_warning="Screenshots folder warning: cached invalid path.",
    )

    assert is_error
    assert text.startswith("WCL credentials are valid.")
    assert "Screenshots folder warning" in text


def test_update_result_has_installable_asset_accepts_case_insensitive_setup_name():
    class Result:
        asset_name = "applicantscoutcompanionsetup-0.2.0.EXE"
        asset_url = "https://example.test/setup.exe"
        checksum_name = "applicantscoutcompanionsetup-0.2.0.EXE.sha256"
        checksum_url = "https://example.test/setup.exe.sha256"

    assert main_mod.update_result_has_installable_asset(Result())


def test_update_result_has_installable_asset_rejects_missing_checksum():
    class Result:
        asset_name = "ApplicantScoutCompanionSetup-0.2.0.exe"
        asset_url = "https://example.test/setup.exe"
        checksum_name = None
        checksum_url = None

    assert not main_mod.update_result_has_installable_asset(Result())


def test_update_result_has_installable_asset_rejects_blank_metadata():
    class Result:
        asset_name = "ApplicantScoutCompanionSetup-0.2.0.exe"
        asset_url = ""
        checksum_name = "ApplicantScoutCompanionSetup-0.2.0.exe.sha256"
        checksum_url = "   "

    assert not main_mod.update_result_has_installable_asset(Result())


def test_update_result_has_installable_asset_rejects_portable_zip():
    class Result:
        asset_name = "ApplicantScoutCompanion-0.2.0-portable.zip"
        asset_url = "https://example.test/portable.zip"
        checksum_name = "ApplicantScoutCompanion-0.2.0-portable.zip.sha256"
        checksum_url = "https://example.test/portable.zip.sha256"

    assert not main_mod.update_result_has_installable_asset(Result())


def test_update_result_has_installable_asset_rejects_path_separator():
    class Result:
        asset_name = r"ApplicantScoutCompanionSetup-0.2.0.exe\evil.exe"
        asset_url = "https://example.test/setup.exe"
        checksum_name = "ApplicantScoutCompanionSetup-0.2.0.exe.sha256"
        checksum_url = "https://example.test/setup.exe.sha256"

    assert not main_mod.update_result_has_installable_asset(Result())


def test_update_completion_accepts_plain_up_to_date_message():
    completion = main_mod._update_completion_from_result(
        "ApplicantScout Companion is up to date."
    )

    assert completion == main_mod._UpdateCompletion(
        "ApplicantScout Companion is up to date."
    )


def test_update_checks_run_hourly_after_initial_startup():
    assert main_mod.UPDATE_CHECK_INITIAL_MS == 1_000
    assert main_mod.UPDATE_CHECK_INTERVAL_MS == 60 * 60 * 1000


class _FakeSignal:
    def __init__(self) -> None:
        self._callbacks = []

    def connect(self, callback) -> None:
        self._callbacks.append(callback)

    def emit(self) -> None:
        for callback in list(self._callbacks):
            callback()


class _FakeTimer:
    instances: list["_FakeTimer"] = []

    def __init__(self, _parent=None) -> None:
        self.timeout = _FakeSignal()
        self.interval = 0
        self.started = False
        self.stopped = False
        self.__class__.instances.append(self)

    def setInterval(self, interval: int) -> None:
        self.interval = interval

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


def _handoff_controller(
    monotonic_values: list[float], callbacks: list[tuple[str, bool]]
):
    values = iter(monotonic_values)
    return main_mod._UpdateHandoffRecoveryController(
        None,
        on_recover=lambda message, retry_available: callbacks.append(
            (message, retry_available)
        ),
        timer_factory=_FakeTimer,
        monotonic=lambda: next(values),
        timeout_ms=1000,
        poll_interval_ms=50,
    )


def test_update_quit_gate_blocks_user_and_control_quit_during_update():
    gate = main_mod._UpdateQuitGate()

    gate.set_update_in_progress(True)

    assert not gate.can_user_quit()
    assert not gate.can_control_quit()


def test_update_quit_gate_allows_only_control_quit_after_installer_handoff():
    gate = main_mod._UpdateQuitGate()
    prepare_calls: list[str] = []

    gate.set_update_in_progress(True)
    gate.mark_installer_handoff_started()

    assert not gate.can_user_quit()
    assert gate.can_control_quit()
    assert gate.prepare_control_quit(lambda: prepare_calls.append("normal") or False)
    assert prepare_calls == []


def test_update_quit_gate_clears_handoff_when_update_finishes_or_recovers():
    gate = main_mod._UpdateQuitGate()
    prepare_calls: list[str] = []

    gate.set_update_in_progress(True)
    gate.mark_installer_handoff_started()
    gate.set_update_in_progress(False)
    gate.set_update_in_progress(True)

    assert not gate.can_control_quit()

    gate.set_update_in_progress(False)

    assert gate.can_user_quit()
    assert gate.can_control_quit()
    assert gate.prepare_control_quit(lambda: prepare_calls.append("normal") or True)
    assert prepare_calls == ["normal"]


def test_update_handoff_recovery_waits_while_installer_is_running():
    _FakeTimer.instances.clear()
    callbacks: list[tuple[str, bool]] = []
    controller = _handoff_controller([0.0, 0.5], callbacks)
    launch = SimpleNamespace(poll=lambda: None)

    controller.arm(launch)
    _FakeTimer.instances[-1].timeout.emit()

    assert callbacks == []
    assert _FakeTimer.instances[-1].started
    assert _FakeTimer.instances[-1].interval == 50


def test_update_handoff_recovery_recovers_when_installer_exits():
    _FakeTimer.instances.clear()
    callbacks: list[tuple[str, bool]] = []
    controller = _handoff_controller([0.0, 0.2], callbacks)
    launch = SimpleNamespace(poll=lambda: 7)

    controller.arm(launch)
    _FakeTimer.instances[-1].timeout.emit()

    assert callbacks == [
        (
            "Update installer failed (code 7). "
            "You can retry the update or quit and install manually.",
            True,
        )
    ]
    assert _FakeTimer.instances[-1].stopped


def test_update_handoff_keeps_waiting_after_transient_installer_poll_error():
    _FakeTimer.instances.clear()
    callbacks: list[tuple[str, bool]] = []
    controller = _handoff_controller([0.0, 0.2], callbacks)
    polls = iter([OSError("temporarily unable to poll installer"), 7])

    def poll():
        result = next(polls)
        if isinstance(result, OSError):
            raise result
        return result

    controller.arm(SimpleNamespace(poll=poll))
    timer = _FakeTimer.instances[-1]
    timer.timeout.emit()

    assert callbacks == []
    assert not timer.stopped

    timer.timeout.emit()

    assert len(callbacks) == 1
    assert "failed (code 7)" in callbacks[0][0]
    assert callbacks[0][1]
    assert timer.stopped


def test_update_handoff_times_out_without_retry_when_installer_status_is_unknown(caplog):
    _FakeTimer.instances.clear()
    callbacks: list[tuple[str, bool]] = []
    controller = _handoff_controller([0.0, 0.5, 1.1], callbacks)

    def poll():
        raise OSError("temporarily unable to poll installer")

    controller.arm(SimpleNamespace(poll=poll))
    timer = _FakeTimer.instances[-1]
    timer.timeout.emit()
    timer.timeout.emit()

    assert callbacks == [(main_mod.UPDATE_HANDOFF_TIMEOUT_MESSAGE, False)]
    assert caplog.text.count("Could not poll update installer process") == 1
    assert timer.stopped


def test_update_handoff_recovery_times_out_running_installer_without_retry():
    _FakeTimer.instances.clear()
    callbacks: list[tuple[str, bool]] = []
    controller = _handoff_controller([0.0, 1.1], callbacks)
    launch = SimpleNamespace(poll=lambda: None)

    controller.arm(launch)
    _FakeTimer.instances[-1].timeout.emit()

    assert callbacks == [
        (
            main_mod.UPDATE_HANDOFF_TIMEOUT_MESSAGE,
            False,
        )
    ]
    assert _FakeTimer.instances[-1].stopped


def test_update_handoff_recovery_rearms_single_timer():
    _FakeTimer.instances.clear()
    callbacks: list[tuple[str, bool]] = []
    controller = _handoff_controller([0.0, 0.1, 0.2], callbacks)
    first_launch = SimpleNamespace(poll=lambda: None)
    second_launch = SimpleNamespace(poll=lambda: 0)

    controller.arm(first_launch)
    first_timer = _FakeTimer.instances[-1]
    controller.arm(second_launch)
    second_timer = _FakeTimer.instances[-1]
    second_timer.timeout.emit()

    assert first_timer.stopped
    assert callbacks == [
        (
            main_mod.UPDATE_HANDOFF_INSTALLER_EXITED_MESSAGE,
            True,
        )
    ]


def test_update_check_coordinator_rejects_stale_out_of_order_results():
    coordinator = main_mod._UpdateCheckCoordinator()

    slow_old_generation = coordinator.next_generation()
    fast_new_generation = coordinator.next_generation()

    assert not coordinator.is_current(slow_old_generation)
    assert coordinator.is_current(fast_new_generation)


def test_update_check_result_resolver_ignores_stale_available_result():
    coordinator = main_mod._UpdateCheckCoordinator()

    slow_old_generation = coordinator.next_generation()
    fast_new_generation = coordinator.next_generation()
    stale_available = SimpleNamespace(
        status="available",
        latest_version="0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )

    stale_decision = main_mod._resolve_update_check_result(
        coordinator,
        slow_old_generation,
        stale_available,
        previous_pending_update_version="0.1.0",
    )
    current_decision = main_mod._resolve_update_check_result(
        coordinator,
        fast_new_generation,
        stale_available,
        previous_pending_update_version="0.1.0",
    )

    assert not stale_decision.is_current
    assert stale_decision.pending_update_version == "0.1.0"
    assert current_decision.is_current
    assert current_decision.pending_update_version == "0.2.0"


def test_update_check_result_resolver_preserves_pending_on_current_transient_unavailable():
    coordinator = main_mod._UpdateCheckCoordinator()
    generation = coordinator.next_generation()
    unavailable = SimpleNamespace(
        status="unavailable",
        reason="network_error",
        message="GitHub update check failed: offline",
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        generation,
        unavailable,
        previous_pending_update_version="0.2.0",
    )

    assert decision.is_current
    assert decision.pending_update_version == "0.2.0"


def test_update_check_result_resolver_clears_empty_pending_on_transient_unavailable():
    coordinator = main_mod._UpdateCheckCoordinator()
    generation = coordinator.next_generation()
    unavailable = SimpleNamespace(
        status="unavailable",
        reason="network_error",
        message="GitHub update check failed: offline",
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        generation,
        unavailable,
        previous_pending_update_version=None,
    )

    assert decision.is_current
    assert decision.pending_update_version is None


def test_update_check_result_resolver_clears_pending_on_current_up_to_date():
    coordinator = main_mod._UpdateCheckCoordinator()
    generation = coordinator.next_generation()
    up_to_date = SimpleNamespace(
        status="up_to_date",
        latest_version="0.2.0",
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        generation,
        up_to_date,
        previous_pending_update_version="0.2.0",
    )

    assert decision.is_current
    assert decision.pending_update_version is None


def test_update_check_result_resolver_clears_pending_on_available_without_installable_asset():
    coordinator = main_mod._UpdateCheckCoordinator()
    generation = coordinator.next_generation()
    available_without_installer = SimpleNamespace(
        status="available",
        latest_version="0.3.0",
        asset_name=None,
        asset_url=None,
        checksum_name=None,
        checksum_url=None,
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        generation,
        available_without_installer,
        previous_pending_update_version="0.2.0",
    )

    assert decision.is_current
    assert decision.pending_update_version is None


def test_update_check_result_resolver_does_not_preserve_pending_on_confirmed_no_release_state():
    coordinator = main_mod._UpdateCheckCoordinator()
    generation = coordinator.next_generation()
    no_releases = SimpleNamespace(
        status="unavailable",
        reason="no_stable_releases",
        message="No stable semantic GitHub Releases are published yet.",
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        generation,
        no_releases,
        previous_pending_update_version="0.2.0",
    )

    assert decision.is_current
    assert decision.pending_update_version is None


def test_update_check_result_resolver_ignores_stale_unavailable_without_clearing_current_pending():
    coordinator = main_mod._UpdateCheckCoordinator()
    stale_generation = coordinator.next_generation()
    coordinator.next_generation()
    unavailable = SimpleNamespace(
        status="unavailable",
        reason="network_error",
        message="GitHub update check failed: offline",
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        stale_generation,
        unavailable,
        previous_pending_update_version="0.2.0",
    )

    assert not decision.is_current
    assert decision.pending_update_version == "0.2.0"


def test_update_check_result_resolver_sets_new_installable_update_over_previous_pending():
    coordinator = main_mod._UpdateCheckCoordinator()
    generation = coordinator.next_generation()
    available = SimpleNamespace(
        status="available",
        latest_version="0.3.0",
        asset_name="ApplicantScoutCompanionSetup-0.3.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.3.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        generation,
        available,
        previous_pending_update_version="0.2.0",
    )

    assert decision.is_current
    assert decision.pending_update_version == "0.3.0"


def test_update_check_result_resolver_clears_pending_on_blocked():
    coordinator = main_mod._UpdateCheckCoordinator()
    generation = coordinator.next_generation()
    blocked = SimpleNamespace(
        status="blocked",
        reason="missing_checksum",
        message="Version 0.2.0 is available, but the installer checksum asset was not published.",
        latest_version="0.2.0",
    )

    decision = main_mod._resolve_update_check_result(
        coordinator,
        generation,
        blocked,
        previous_pending_update_version="0.2.0",
    )

    assert decision.is_current
    assert decision.pending_update_version is None


def test_wow_start_update_prompt_only_shows_for_initial_wow_launch_update():
    assert main_mod._should_show_wow_start_update_prompt(
        wow_watch_mode=True,
        startup_update_prompt_pending=True,
        pending_update_version="v0.2.2",
    )
    assert not main_mod._should_show_wow_start_update_prompt(
        wow_watch_mode=False,
        startup_update_prompt_pending=True,
        pending_update_version="v0.2.2",
    )
    assert not main_mod._should_show_wow_start_update_prompt(
        wow_watch_mode=True,
        startup_update_prompt_pending=False,
        pending_update_version="v0.2.2",
    )
    assert not main_mod._should_show_wow_start_update_prompt(
        wow_watch_mode=True,
        startup_update_prompt_pending=True,
        pending_update_version=None,
    )


def test_wow_start_update_prompt_message_points_at_titlebar_icon():
    assert main_mod._wow_start_update_prompt_message("v0.2.2") == (
        "Update v0.2.2 is available. Click the blue download icon in the "
        "title bar to install it."
    )


class _BackgroundUpdateDialog:
    def __init__(self) -> None:
        self.activations: list[str] = []
        self.statuses: list[tuple[str, bool]] = []

    def show(self) -> None:
        self.activations.append("show")

    def raise_(self) -> None:
        self.activations.append("raise")

    def activateWindow(self) -> None:
        self.activations.append("activate")

    def set_status(self, text: str, *, error: bool = False) -> None:
        self.statuses.append((text, error))

    def set_update_available(self, _version) -> None:
        pass


class _BackgroundUpdateTray:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str, object, int]] = []

    def showMessage(self, title: str, body: str, icon, timeout_ms: int) -> None:
        self.messages.append((title, body, icon, timeout_ms))


class _BackgroundUpdateTrayController:
    def __init__(self, tray) -> None:
        self.tray = tray


def test_background_update_available_never_activates_settings():
    dialog = _BackgroundUpdateDialog()
    tray = _BackgroundUpdateTray()

    main_mod._notify_background_update_available(
        tray_controller=_BackgroundUpdateTrayController(tray),
        settings_dialog=dialog,
        latest_version="v0.2.2",
    )

    assert dialog.activations == []
    assert dialog.statuses == [
        (main_mod._wow_start_update_prompt_message("v0.2.2"), False)
    ]
    assert tray.messages == [
        (
            "ApplicantScout update",
            main_mod._wow_start_update_prompt_message("v0.2.2"),
            main_mod.QSystemTrayIcon.MessageIcon.Information,
            7000,
        )
    ]


def test_background_update_available_without_dialog_still_notifies_tray():
    tray = _BackgroundUpdateTray()

    main_mod._notify_background_update_available(
        tray_controller=_BackgroundUpdateTrayController(tray),
        settings_dialog=None,
        latest_version="v0.2.2",
    )

    assert len(tray.messages) == 1


def test_update_failure_without_open_settings_shows_no_modal(
    monkeypatch: pytest.MonkeyPatch,
):
    warnings: list[str] = []
    monkeypatch.setattr(
        main_mod.QMessageBox, "warning", lambda _p, _t, text: warnings.append(text)
    )
    tray = _BackgroundUpdateTray()

    main_mod._notify_update_failure(
        window=object(),
        tray_controller=_BackgroundUpdateTrayController(tray),
        settings_dialog=None,
        message="Update failed: boom",
    )

    assert warnings == []
    assert [body for _, body, _, _ in tray.messages] == ["Update failed: boom"]


def test_update_failure_with_open_settings_shows_status_and_modal(
    monkeypatch: pytest.MonkeyPatch,
):
    warnings: list[str] = []
    monkeypatch.setattr(
        main_mod.QMessageBox, "warning", lambda _p, _t, text: warnings.append(text)
    )
    dialog = _BackgroundUpdateDialog()
    tray = _BackgroundUpdateTray()

    main_mod._notify_update_failure(
        window=object(),
        tray_controller=_BackgroundUpdateTrayController(tray),
        settings_dialog=dialog,
        message="Update failed: boom",
    )

    assert dialog.activations == []
    assert dialog.statuses == [("Update failed: boom", True)]
    assert warnings == ["Update failed: boom"]
    assert len(tray.messages) == 1


def _active_update_quit_gate() -> main_mod._UpdateQuitGate:
    gate = main_mod._UpdateQuitGate()
    gate.set_update_in_progress(True)
    return gate


def _allow_in_app_exe_update(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run _check_updates as a registered install (not portable/dev)."""
    monkeypatch.setattr(
        main_mod, "in_app_exe_update_blocked_reason", lambda: None
    )


def test_check_updates_treats_unavailable_update_check_as_error(
    monkeypatch: pytest.MonkeyPatch,
):
    result = SimpleNamespace(
        status="unavailable",
        message="GitHub update check failed: offline",
        asset_name=None,
    )
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        "applicant_scout.updater.check_for_update",
        lambda _version: result,
    )

    with pytest.raises(RuntimeError, match="offline"):
        main_mod._check_updates(update_quit_gate=_active_update_quit_gate())


def test_safe_update_check_reports_unavailable_on_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        main_mod,
        "check_for_update",
        lambda _version: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    result = main_mod._safe_check_for_update("0.1.0")

    assert result.status == "unavailable"
    assert "boom" in result.message


def test_check_updates_treats_uninstallable_available_release_as_error(
    monkeypatch: pytest.MonkeyPatch,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available, but no installer asset was published.",
        latest_version="v0.2.0",
        asset_name=None,
    )
    _allow_in_app_exe_update(monkeypatch)
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        "applicant_scout.updater.check_for_update",
        lambda _version: result,
    )

    with pytest.raises(RuntimeError, match="no installer asset"):
        main_mod._check_updates(update_quit_gate=_active_update_quit_gate())


def test_check_updates_treats_blocked_update_check_as_error(
    monkeypatch: pytest.MonkeyPatch,
):
    result = SimpleNamespace(
        status="blocked",
        reason="missing_checksum",
        message=(
            "Version v0.2.0 is available, but the installer checksum asset was "
            "not published, so automatic update is blocked."
        ),
        latest_version="v0.2.0",
    )
    _allow_in_app_exe_update(monkeypatch)
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        "applicant_scout.updater.check_for_update",
        lambda _version: result,
    )

    with pytest.raises(RuntimeError, match="blocked"):
        main_mod._check_updates(update_quit_gate=_active_update_quit_gate())


def test_check_updates_blocks_portable_layout_before_download(
    monkeypatch: pytest.MonkeyPatch,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available.",
        latest_version="v0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        main_mod,
        "in_app_exe_update_blocked_reason",
        lambda: updater_mod._PORTABLE_UPDATE_BLOCKED_MESSAGE,
    )

    def _fail_download(_result, **_kwargs):
        raise AssertionError("blocked layout must not download")

    monkeypatch.setattr(main_mod, "download_update_installer", _fail_download)

    with pytest.raises(RuntimeError, match="portable ZIP manually"):
        main_mod._check_updates(update_quit_gate=_active_update_quit_gate())


def test_check_updates_blocks_dev_run_before_download(
    monkeypatch: pytest.MonkeyPatch,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available.",
        latest_version="v0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        main_mod,
        "in_app_exe_update_blocked_reason",
        lambda: updater_mod._DEV_UPDATE_BLOCKED_MESSAGE,
    )

    def _fail_download(_result, **_kwargs):
        raise AssertionError("blocked layout must not download")

    monkeypatch.setattr(main_mod, "download_update_installer", _fail_download)

    with pytest.raises(RuntimeError, match="running from source"):
        main_mod._check_updates(update_quit_gate=_active_update_quit_gate())


def test_check_updates_rejects_parallel_installer_runs():
    assert main_mod._UPDATE_INSTALL_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="already in progress"):
            main_mod._check_updates(update_quit_gate=_active_update_quit_gate())
    finally:
        main_mod._UPDATE_INSTALL_LOCK.release()


def test_check_updates_downloads_and_launches_installable_release(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available.",
        latest_version="v0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    launch = object()
    calls: list[object] = []
    _allow_in_app_exe_update(monkeypatch)
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        main_mod,
        "download_update_installer",
        lambda update_result: calls.append(update_result) or installer,
    )
    monkeypatch.setattr(
        main_mod,
        "launch_update_installer",
        lambda path, *, require_trusted_signature=True: (
            calls.append((path, require_trusted_signature)) or launch
        ),
    )

    update_result = main_mod._check_updates(update_quit_gate=_active_update_quit_gate())

    assert calls == [result, (installer, False)]
    assert isinstance(update_result, main_mod.SettingsUpdateResult)
    assert update_result.installer_handoff is True
    assert update_result.installer_launch is launch
    assert "Installing ApplicantScout Companion v0.2.0" in update_result.message


def test_check_updates_arms_control_quit_before_launching_installer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available.",
        latest_version="v0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    launch = object()
    gate = main_mod._UpdateQuitGate()
    gate.set_update_in_progress(True)
    launch_gate_states: list[bool] = []
    control_quit_results: list[bool] = []
    normal_prepare_calls: list[None] = []
    _allow_in_app_exe_update(monkeypatch)
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        main_mod,
        "download_update_installer",
        lambda _result: installer,
    )

    def launch_installer(
        _path: Path, *, require_trusted_signature: bool = True
    ) -> object:
        assert require_trusted_signature is False
        launch_gate_states.append(gate.can_control_quit())
        control_quit_results.append(
            gate.prepare_control_quit(
                lambda: normal_prepare_calls.append(None) or False
            )
        )
        return launch

    monkeypatch.setattr(main_mod, "launch_update_installer", launch_installer)

    update_result = main_mod._check_updates(
        update_quit_gate=gate,
    )

    assert launch_gate_states == [True]
    assert control_quit_results == [True]
    assert normal_prepare_calls == []
    assert isinstance(update_result, main_mod.SettingsUpdateResult)
    assert update_result.installer_launch is launch


def test_check_updates_rolls_back_handoff_when_installer_launch_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available.",
        latest_version="v0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    gate = main_mod._UpdateQuitGate()
    gate.set_update_in_progress(True)
    launch_gate_states: list[bool] = []
    _allow_in_app_exe_update(monkeypatch)
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        main_mod,
        "download_update_installer",
        lambda _result: installer,
    )

    def reject_launch(_path: Path, *, require_trusted_signature: bool = True) -> object:
        assert require_trusted_signature is False
        launch_gate_states.append(gate.can_control_quit())
        raise RuntimeError("Popen failed")

    monkeypatch.setattr(main_mod, "launch_update_installer", reject_launch)

    with pytest.raises(RuntimeError, match="Popen failed"):
        main_mod._check_updates(update_quit_gate=gate)

    assert launch_gate_states == [True]
    assert gate.update_in_progress
    assert not gate.can_control_quit()


def test_check_updates_launches_checksum_verified_installer_without_pinned_signer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available.",
        latest_version="v0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    launch = object()
    calls: list[object] = []
    _allow_in_app_exe_update(monkeypatch)
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        main_mod,
        "download_update_installer",
        lambda update_result: calls.append(update_result) or installer,
    )
    monkeypatch.setattr(
        main_mod,
        "launch_update_installer",
        lambda path, *, require_trusted_signature=True: (
            calls.append((path, require_trusted_signature)) or launch
        ),
    )

    update_result = main_mod._check_updates(update_quit_gate=_active_update_quit_gate())

    assert calls == [result, (installer, False)]
    assert isinstance(update_result, main_mod.SettingsUpdateResult)
    assert update_result.installer_handoff is True
    assert update_result.installer_launch is launch
    assert "Installing ApplicantScout Companion v0.2.0" in update_result.message


def test_check_updates_reports_untrusted_installer_without_handoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    result = SimpleNamespace(
        status="available",
        message="Version v0.2.0 is available.",
        latest_version="v0.2.0",
        asset_name="ApplicantScoutCompanionSetup-0.2.0.exe",
        asset_url="https://example.test/setup.exe",
        checksum_name="ApplicantScoutCompanionSetup-0.2.0.exe.sha256",
        checksum_url="https://example.test/setup.exe.sha256",
    )
    installer = tmp_path / "ApplicantScoutCompanionSetup-0.2.0.exe"
    calls: list[object] = []
    _allow_in_app_exe_update(monkeypatch)
    monkeypatch.setattr(main_mod, "check_for_update", lambda _version: result)
    monkeypatch.setattr(
        main_mod,
        "download_update_installer",
        lambda update_result: calls.append(update_result) or installer,
    )

    def reject_launch(path: Path, *, require_trusted_signature: bool = True) -> object:
        calls.append((path, require_trusted_signature))
        raise RuntimeError("Update installer is not trusted")

    monkeypatch.setattr(main_mod, "launch_update_installer", reject_launch)

    with pytest.raises(RuntimeError, match="not trusted"):
        main_mod._check_updates(update_quit_gate=_active_update_quit_gate())

    assert calls == [result, (installer, False)]


def test_restore_live_snapshot_expiry_clears_matching_disk_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    save_live_snapshot(cache_dir, _live_snapshot(), now=time.time())
    callbacks = []
    monkeypatch.setattr(
        main_mod.QTimer,
        "singleShot",
        lambda milliseconds, callback: callbacks.append((milliseconds, callback)),
    )

    class FakeMachine:
        def __init__(self) -> None:
            self.snapshots: list[Snapshot] = []
            self.expired_surfaces: list[tuple[bool, bool, bool]] = []

        def apply_snapshot(self, snap: Snapshot) -> None:
            self.snapshots.append(snap)

        def expire_restored_snapshot_surfaces(
            self, *, applicants: bool, roster: bool, listing: bool
        ) -> None:
            self.expired_surfaces.append((applicants, roster, listing))

    class FakeWindow:
        def __init__(self) -> None:
            self.expired = False

        def note_restored_snapshot(self, *_args) -> None:
            pass

        def restored_snapshot_pending(self) -> bool:
            return True

        def restored_snapshot_pending_surfaces(self) -> tuple[bool, bool]:
            return True, True

        def note_restored_snapshot_expired(self) -> None:
            self.expired = True

    machine = FakeMachine()
    window = FakeWindow()

    assert main_mod._restore_live_snapshot_cache(
        cache_dir,
        machine,
        window,
        grace_seconds=0.25,
    )
    callbacks[0][1]()

    assert window.expired
    assert machine.expired_surfaces == [(True, True, True)]
    assert not (cache_dir / LIVE_SNAPSHOT_CACHE_FILENAME).exists()


def test_restore_live_snapshot_expiry_preserves_newer_disk_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    saved_at = time.time()
    save_live_snapshot(cache_dir, _live_snapshot(), now=saved_at)
    callbacks = []
    monkeypatch.setattr(
        main_mod.QTimer,
        "singleShot",
        lambda _milliseconds, callback: callbacks.append(callback),
    )

    class FakeMachine:
        def apply_snapshot(self, _snap: Snapshot) -> None:
            pass

        def expire_restored_snapshot_surfaces(
            self, *, applicants: bool, roster: bool, listing: bool
        ) -> None:
            pass

    class FakeWindow:
        def note_restored_snapshot(self, *_args) -> None:
            pass

        def restored_snapshot_pending(self) -> bool:
            return True

        def restored_snapshot_pending_surfaces(self) -> tuple[bool, bool]:
            return True, True

        def note_restored_snapshot_expired(self) -> None:
            pass

    assert main_mod._restore_live_snapshot_cache(cache_dir, FakeMachine(), FakeWindow())
    newer_saved_at = saved_at + 0.5
    save_live_snapshot(cache_dir, _live_snapshot(), now=newer_saved_at)
    callbacks[0]()

    restored = load_live_snapshot(cache_dir, now=newer_saved_at + 0.1)
    assert restored is not None
    assert restored.saved_at == newer_saved_at


@pytest.mark.parametrize("pending_surfaces", [(True, False), (False, True)])
def test_restore_live_snapshot_expiry_clears_only_provisional_surface(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pending_surfaces: tuple[bool, bool],
):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    save_live_snapshot(cache_dir, _live_snapshot(), now=time.time())
    callbacks = []
    monkeypatch.setattr(
        main_mod.QTimer,
        "singleShot",
        lambda _milliseconds, callback: callbacks.append(callback),
    )

    class FakeMachine:
        def __init__(self) -> None:
            self.snapshots: list[Snapshot] = []
            self.expired_surfaces: list[tuple[bool, bool, bool]] = []

        def apply_snapshot(self, snap: Snapshot) -> None:
            self.snapshots.append(snap)

        def expire_restored_snapshot_surfaces(
            self, *, applicants: bool, roster: bool, listing: bool
        ) -> None:
            self.expired_surfaces.append((applicants, roster, listing))

    class FakeWindow:
        def note_restored_snapshot(self, *_args) -> None:
            pass

        def restored_snapshot_pending(self) -> bool:
            return True

        def restored_snapshot_pending_surfaces(self) -> tuple[bool, bool]:
            return pending_surfaces

        def note_restored_snapshot_expired(self) -> None:
            pass

    machine = FakeMachine()
    assert main_mod._restore_live_snapshot_cache(cache_dir, machine, FakeWindow())

    callbacks[0]()

    assert machine.expired_surfaces == [
        (pending_surfaces[0], pending_surfaces[1], pending_surfaces[0])
    ]


def test_clear_cache_dir_preserves_update_downloads_and_clears_character_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    cache_dir = tmp_path / "cache"
    updates_dir = cache_dir / "updates"
    updates_dir.mkdir(parents=True)
    installer = updates_dir / "ApplicantScoutCompanionSetup-0.2.0.exe"
    installer.write_bytes(b"installer")
    (cache_dir / "token.json").write_text("old-token", encoding="utf-8")
    stale_dir = cache_dir / "stale"
    stale_dir.mkdir()
    (stale_dir / "old.txt").write_text("old", encoding="utf-8")
    rio_cache_dir = cache_dir / "raiderio-local"
    rio_cache_dir.mkdir()
    (rio_cache_dir / "decoded.payload.bin").write_bytes(b"rio")
    character_cache = main_mod.CharacterCache(cache_dir)
    (cache_dir / "character-cache.json").write_text("{}", encoding="utf-8")
    generation = character_cache.generation
    invalidated: list[str] = []
    rio_clears: list[Path] = []

    def clear_rio_cache(path: Path) -> None:
        rio_clears.append(path)
        assert rio_cache_dir.exists()
        shutil.rmtree(rio_cache_dir)

    monkeypatch.setattr(main_mod, "clear_lookup_payload_cache", clear_rio_cache)

    class FakeAuth:
        def invalidate(self) -> None:
            invalidated.append("auth")

    assert (
        main_mod._clear_cache_dir(cache_dir, character_cache, FakeAuth())
        == "Cache cleared."
    )

    assert installer.read_bytes() == b"installer"
    assert not (cache_dir / "token.json").exists()
    assert not (cache_dir / "character-cache.json").exists()
    assert not stale_dir.exists()
    assert not rio_cache_dir.exists()
    assert character_cache.generation > generation
    assert rio_clears == [cache_dir]
    assert invalidated == ["auth"]


def test_clear_cache_dir_invalidates_live_screenshot_manual_index(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    cache_dir = tmp_path / "cache"
    screenshots = tmp_path / "Screenshots"
    cache_dir.mkdir()
    screenshots.mkdir()
    image_path = screenshots / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"manual")
    image_path.touch()
    decoded: list[Path] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        decoded.append(path)
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)
    first = screenshot_mod.ScreenshotWatcher(screenshots, cache_dir=cache_dir)
    first._scan_recent_backlog()
    assert decoded == [image_path]

    main_mod._clear_cache_dir(cache_dir)
    second = screenshot_mod.ScreenshotWatcher(screenshots, cache_dir=cache_dir)
    second._scan_recent_backlog()

    assert decoded == [image_path, image_path]


def test_clear_cache_dir_invalidates_live_snapshot_writer_before_deleting_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    live_path = cache_dir / LIVE_SNAPSHOT_CACHE_FILENAME
    live_path.write_text("old snapshot", encoding="utf-8")
    calls: list[str] = []

    class FakeWriter:
        def invalidate(self) -> None:
            assert live_path.exists()
            calls.append("invalidate")

    monkeypatch.setattr(main_mod, "clear_lookup_payload_cache", lambda _path: None)

    assert (
        main_mod._clear_cache_dir(
            cache_dir,
            live_snapshot_writer=FakeWriter(),
        )
        == "Cache cleared."
    )

    assert calls == ["invalidate"]
    assert not live_path.exists()


def test_clear_cache_dir_waits_for_in_flight_live_snapshot_writer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    started = threading.Event()
    release = threading.Event()
    clear_returned = threading.Event()
    original_save = live_snapshot_cache_mod._save_live_snapshot_content

    def slow_save(cache_path, content, *, saved_at):
        started.set()
        assert release.wait(timeout=2.0)
        return original_save(cache_path, content, saved_at=saved_at)

    monkeypatch.setattr(
        live_snapshot_cache_mod,
        "_save_live_snapshot_content",
        slow_save,
    )
    monkeypatch.setattr(main_mod, "clear_lookup_payload_cache", lambda _path: None)
    writer = LiveSnapshotCacheWriter(
        cache_dir,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)

    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    clear_thread = threading.Thread(
        target=lambda: (
            main_mod._clear_cache_dir(cache_dir, live_snapshot_writer=writer),
            clear_returned.set(),
        )
    )
    clear_thread.start()
    assert not clear_returned.wait(timeout=0.05)

    release.set()
    flush_thread.join(timeout=2.0)
    clear_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert not clear_thread.is_alive()
    assert clear_returned.is_set()
    assert not (cache_dir / LIVE_SNAPSHOT_CACHE_FILENAME).exists()

    monkeypatch.setattr(
        live_snapshot_cache_mod,
        "_save_live_snapshot_content",
        original_save,
    )
    writer.submit(_live_snapshot(), now=120.0)
    assert writer.flush()
    restored = load_live_snapshot(cache_dir, now=121.0)
    assert restored is not None
    assert restored.saved_at == 120.0


def test_settings_dialog_gets_explicit_app_icon_before_exec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    icon = object()
    seen_dialogs: list[FakeDialog] = []

    captured_kwargs: dict[str, object] = {}

    class FakeDialog:
        def __init__(self, *_args, **kwargs):
            self.icon = None
            captured_kwargs.update(kwargs)
            seen_dialogs.append(self)

        def setWindowIcon(self, value) -> None:
            self.icon = value

        def exec(self):
            return main_mod.QDialog.DialogCode.Rejected

    monkeypatch.setattr(main_mod, "_app_icon", lambda: icon)
    monkeypatch.setattr(main_mod, "SettingsDialog", FakeDialog)

    assert not main_mod._run_first_run_settings(cfg)
    assert seen_dialogs
    assert seen_dialogs[0].icon is icon
    assert "check_updates" not in captured_kwargs


def test_tray_controller_exposes_running_status_and_controls(
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeSignal:
        def __init__(self) -> None:
            self._callbacks = []

        def connect(self, callback) -> None:
            self._callbacks.append(callback)

        def emit(self, *args) -> None:
            for callback in self._callbacks:
                callback(*args)

    class FakeAction:
        def __init__(self, text: str) -> None:
            self.text = text
            self.enabled = True
            self.triggered = FakeSignal()

        def trigger(self) -> None:
            self.triggered.emit()

        def setEnabled(self, value: bool) -> None:
            self.enabled = value

        def setText(self, value: str) -> None:
            self.text = value

    class FakeMenu:
        def __init__(self) -> None:
            self.actions: list[FakeAction | None] = []

        def addAction(self, text: str) -> FakeAction:
            action = FakeAction(text)
            self.actions.append(action)
            return action

        def addSeparator(self) -> None:
            self.actions.append(None)

    class FakeTray:
        class ActivationReason:
            DoubleClick = "double-click"

        MessageIcon = main_mod.QSystemTrayIcon.MessageIcon

        def __init__(self, icon, parent) -> None:
            self.icon = icon
            self.parent = parent
            self.activated = FakeSignal()
            self.tooltip = ""
            self.menu = None
            self.shown = False
            self.messages: list[tuple[str, str, object, int]] = []

        @staticmethod
        def isSystemTrayAvailable() -> bool:
            return True

        def setToolTip(self, value: str) -> None:
            self.tooltip = value

        def setContextMenu(self, menu) -> None:
            self.menu = menu

        def show(self) -> None:
            self.shown = True

        def showMessage(self, title: str, body: str, icon, timeout_ms: int) -> None:
            self.messages.append((title, body, icon, timeout_ms))

    class FakeApp:
        def __init__(self) -> None:
            self.quit_on_last_window_closed = True
            self.quit_called = False

        def setQuitOnLastWindowClosed(self, value: bool) -> None:
            self.quit_on_last_window_closed = value

        def quit(self) -> None:
            self.quit_called = True

    class FakeWindow:
        def __init__(self) -> None:
            self.show_called = False
            self.hide_called = False
            self.raise_called = False
            self.activate_called = False

        def show(self) -> None:
            self.show_called = True

        def hide(self) -> None:
            self.hide_called = True

        def collapse_to_launcher(self) -> None:
            self.hide_called = True

        def restore_from_launcher(self) -> None:
            self.show_called = True
            self.raise_called = True

        def restore_from_tray(self) -> None:
            self.show_called = True
            self.raise_called = True
            self.activate_called = True

        def show_party(self) -> None:
            calls.append("party")

        def show_diagnostics(self) -> None:
            calls.append("diagnostics")

        def raise_(self) -> None:
            self.raise_called = True

        def activateWindow(self) -> None:
            self.activate_called = True

    monkeypatch.setattr(main_mod, "QMenu", FakeMenu)
    monkeypatch.setattr(main_mod, "QSystemTrayIcon", FakeTray)
    app = FakeApp()
    window = FakeWindow()
    calls: list[str] = []

    controller = main_mod._create_tray_controller(
        app,
        icon=object(),
        window=window,
        show_settings=lambda: calls.append("settings"),
        open_logs=lambda: calls.append("logs") or "logs opened",
        run_update=lambda: calls.append("update"),
        quit_app=lambda: calls.append("quit"),
    )

    assert controller is not None
    assert not app.quit_on_last_window_closed
    assert controller.tray.tooltip == "ApplicantScout Companion is running"
    assert controller.tray.shown
    assert controller.tray.messages == [
        (
            "ApplicantScout Companion",
            "Running in the system tray. Right-click for settings.",
            FakeTray.MessageIcon.Information,
            5000,
        )
    ]
    assert [action.text if action else None for action in controller.menu.actions] == [
        "Open settings",
        "Show overlay",
        "Show party",
        "Diagnostics",
        "Hide overlay",
        "Update",
        "Open logs",
        None,
        "Quit ApplicantScout",
    ]

    controller.settings_action.trigger()
    controller.show_overlay_action.trigger()
    controller.show_party_action.trigger()
    controller.diagnostics_action.trigger()
    controller.hide_overlay_action.trigger()
    controller.update_action.trigger()
    controller.open_logs_action.trigger()
    controller.tray.activated.emit(FakeTray.ActivationReason.DoubleClick)
    controller.quit_action.trigger()

    assert calls == ["settings", "party", "diagnostics", "update", "logs", "settings", "quit"]
    assert window.show_called
    assert window.hide_called
    assert window.raise_called
    assert window.activate_called
    assert not app.quit_called


def test_tray_controller_disables_update_action_while_installing(
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeSignal:
        def __init__(self) -> None:
            self._callbacks = []

        def connect(self, callback) -> None:
            self._callbacks.append(callback)

        def emit(self) -> None:
            for callback in self._callbacks:
                callback()

    class FakeAction:
        def __init__(self, text: str) -> None:
            self.text = text
            self.enabled = True
            self.triggered = FakeSignal()

        def trigger(self) -> None:
            self.triggered.emit()

        def setEnabled(self, value: bool) -> None:
            self.enabled = value

        def setText(self, value: str) -> None:
            self.text = value

    class FakeMenu:
        def addAction(self, text: str) -> FakeAction:
            return FakeAction(text)

        def addSeparator(self) -> None:
            pass

    class FakeTray:
        class ActivationReason:
            DoubleClick = "double-click"

        MessageIcon = main_mod.QSystemTrayIcon.MessageIcon

        def __init__(self, *_args) -> None:
            self.activated = FakeSignal()
            self.tooltip = ""
            self.messages: list[tuple[object, ...]] = []

        @staticmethod
        def isSystemTrayAvailable() -> bool:
            return True

        def setToolTip(self, value: str) -> None:
            self.tooltip = value

        def setContextMenu(self, _menu) -> None:
            pass

        def show(self) -> None:
            pass

        def showMessage(self, *args) -> None:
            self.messages.append(args)

    class FakeApp:
        def setQuitOnLastWindowClosed(self, _value: bool) -> None:
            pass

    monkeypatch.setattr(main_mod, "QMenu", FakeMenu)
    monkeypatch.setattr(main_mod, "QSystemTrayIcon", FakeTray)
    quit_calls: list[str] = []
    controller = main_mod._create_tray_controller(
        FakeApp(),
        icon=object(),
        window=object(),
        show_settings=lambda: None,
        open_logs=lambda: "",
        run_update=lambda: None,
        quit_app=lambda: quit_calls.append("quit"),
    )

    assert controller is not None
    controller.set_update_available("v0.2.0")
    controller.set_update_in_progress(True)

    assert controller.update_action.text == "Installing update..."
    assert not controller.update_action.enabled
    assert not controller.quit_action.enabled
    assert "update is installing" in controller.tray.tooltip
    controller._request_quit(lambda: quit_calls.append("quit"))
    assert quit_calls == []
    assert controller.tray.messages
    assert main_mod.UPDATE_QUIT_BLOCKED_MESSAGE in controller.tray.messages[-1]

    controller.set_update_available("v0.2.1")

    assert controller.update_action.text == "Installing update..."
    assert not controller.update_action.enabled
    assert not controller.quit_action.enabled
    assert "update is installing" in controller.tray.tooltip

    controller.set_update_in_progress(False)

    assert controller.update_action.text == "Update to v0.2.1"
    assert controller.update_action.enabled
    assert controller.quit_action.enabled
    controller.quit_action.trigger()
    assert quit_calls == ["quit"]


def test_tray_controller_skips_unavailable_system_tray(
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeTray:
        @staticmethod
        def isSystemTrayAvailable() -> bool:
            return False

    class FakeApp:
        def __init__(self) -> None:
            self.quit_on_last_window_closed = True

        def setQuitOnLastWindowClosed(self, value: bool) -> None:
            self.quit_on_last_window_closed = value

    monkeypatch.setattr(main_mod, "QSystemTrayIcon", FakeTray)
    app = FakeApp()

    assert (
        main_mod._create_tray_controller(
            app,
            icon=object(),
            window=object(),
            show_settings=lambda: None,
            open_logs=lambda: "",
            run_update=lambda: None,
            quit_app=lambda: None,
        )
        is None
    )
    assert app.quit_on_last_window_closed


def test_tray_open_logs_failure_surfaces_notification_without_raising(
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeSignal:
        def __init__(self) -> None:
            self._callbacks = []

        def connect(self, callback) -> None:
            self._callbacks.append(callback)

        def emit(self, *args) -> None:
            for callback in self._callbacks:
                callback(*args)

    class FakeAction:
        def __init__(self, text: str) -> None:
            self.text = text
            self.triggered = FakeSignal()
            self.enabled = True

        def trigger(self) -> None:
            self.triggered.emit()

        def setEnabled(self, value: bool) -> None:
            self.enabled = value

        def setText(self, value: str) -> None:
            self.text = value

    class FakeMenu:
        def addAction(self, text: str) -> FakeAction:
            return FakeAction(text)

        def addSeparator(self) -> None:
            pass

    class FakeTray:
        class ActivationReason:
            DoubleClick = "double-click"

        MessageIcon = main_mod.QSystemTrayIcon.MessageIcon

        def __init__(self, *_args) -> None:
            self.activated = FakeSignal()
            self.messages: list[tuple[str, str, object, int]] = []

        @staticmethod
        def isSystemTrayAvailable() -> bool:
            return True

        def setToolTip(self, _value: str) -> None:
            pass

        def setContextMenu(self, _menu) -> None:
            pass

        def show(self) -> None:
            pass

        def showMessage(self, title: str, body: str, icon, timeout_ms: int) -> None:
            self.messages.append((title, body, icon, timeout_ms))

    class FakeApp:
        def setQuitOnLastWindowClosed(self, _value: bool) -> None:
            pass

    monkeypatch.setattr(main_mod, "QMenu", FakeMenu)
    monkeypatch.setattr(main_mod, "QSystemTrayIcon", FakeTray)

    controller = main_mod._create_tray_controller(
        FakeApp(),
        icon=object(),
        window=object(),
        show_settings=lambda: None,
        open_logs=lambda: (_ for _ in ()).throw(RuntimeError("folder missing")),
        run_update=lambda: None,
        quit_app=lambda: None,
    )

    assert controller is not None
    controller.tray.messages.clear()

    controller.open_logs_action.trigger()

    assert controller.tray.messages == [
        (
            "ApplicantScout logs",
            "Could not open logs: folder missing",
            FakeTray.MessageIcon.Warning,
            7000,
        )
    ]


def test_main_update_flushes_pending_settings_before_starting_worker():
    calls: list[str] = []

    class FakeSettingsDialog:
        def flush_pending_values(self) -> bool:
            calls.append("flush")
            return True

    assert main_mod._flush_settings_before_update(FakeSettingsDialog()) is True
    assert calls == ["flush"]


def test_main_update_flush_failure_blocks_worker_start():
    calls: list[str] = []

    class FakeSettingsDialog:
        def flush_pending_values(self) -> bool:
            calls.append("flush")
            return False

    assert main_mod._flush_settings_before_update(FakeSettingsDialog()) is False
    assert calls == ["flush"]


def test_wcl_credential_test_ignores_shared_cached_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "token.json").write_text("old-token", encoding="utf-8")
    seen_cache_dirs: list[Path] = []

    class FakeAuth:
        def __init__(self, _client_id: str, _client_secret: str, cache_path: Path):
            seen_cache_dirs.append(cache_path)
            assert cache_path != cache_dir
            assert not (cache_path / "token.json").exists()

        def get_token(self) -> str:
            return "fresh-token"

    monkeypatch.setattr(main_mod, "WCLAuth", FakeAuth)

    assert (
        main_mod._test_wcl_credentials(cache_dir, "new-client", "new-secret", "EU")
        == "WCL credentials are valid."
    )
    assert seen_cache_dirs
    assert (cache_dir / "token.json").read_text(encoding="utf-8") == "old-token"

def test_load_startup_config_fast_path_trusts_saved_path_without_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = _cfg(tmp_path, screenshots_path=tmp_path / "Screenshots")

    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda _path: pytest.fail("fast path must not spawn the probe"),
    )
    monkeypatch.setattr(
        main_mod,
        "run_bounded_discovery",
        lambda _path: pytest.fail("fast path must not run discovery"),
    )

    assert main_mod._load_startup_config(verify_screenshots_path=False) == (
        cfg,
        tmp_path / "Screenshots",
        False,
    )


def test_verify_startup_screenshots_dir_repairs_moved_wow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, client_name: str = "_retail_"
):
    old = tmp_path / "old" / "World of Warcraft" / client_name / "Screenshots"
    new = tmp_path / "new" / "World of Warcraft" / client_name / "Screenshots"
    cfg = _cfg(tmp_path, screenshots_path=old)
    assert cfg.config_path is not None
    cfg.config_path.parent.mkdir()
    original = "WCL_CLIENT_SECRET=\"example\"\nCUSTOM_SETTING=\"keep me\"\n"
    cfg.config_path.write_text(
        original + config_mod._env_line("APSCOUT_SCREENSHOTS_PATH", str(old)),
        encoding="utf-8",
    )
    monkeypatch.delenv("APSCOUT_SCREENSHOTS_PATH", raising=False)
    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(main_mod, "run_bounded_discovery", lambda path: new if path == old else None)
    monkeypatch.setattr(
        main_mod,
        "run_bounded_screenshots_path_probe",
        lambda path: None if path == new else (
            f"Screenshots folder warning: {client_name} folder does not exist."
        ),
    )

    outcome = main_mod._verify_startup_screenshots_dir(cfg, old)

    assert outcome.kind == "repaired"
    assert outcome.cfg.screenshots_path == new
    assert outcome.screenshots_dir == new


def test_send_control_command_defaults_to_both_endpoints_with_scoped_override(
    monkeypatch: pytest.MonkeyPatch,
):
    seen: list[tuple[str, int]] = []

    class FakeSocket:
        def __init__(self) -> None:
            self.server_name = ""

        def connectToServer(self, server_name: str) -> None:
            self.server_name = server_name

        def waitForConnected(self, timeout_ms: int) -> bool:
            seen.append((self.server_name, timeout_ms))
            return False

        def errorString(self) -> str:
            return "no server"

    monkeypatch.setattr(main_mod, "QLocalSocket", FakeSocket)

    main_mod._send_control_command(
        main_mod.CONTROL_SHOW_SETTINGS_COMMAND,
        timeout_ms=main_mod._DUPLICATE_PROBE_TIMEOUT_MS,
        server_names=(main_mod.CONTROL_SERVER_NAME,),
    )

    assert seen == [(main_mod.CONTROL_SERVER_NAME, main_mod._DUPLICATE_PROBE_TIMEOUT_MS)]
    assert main_mod._DUPLICATE_PROBE_TIMEOUT_MS <= 100


def test_wow_lifecycle_timer_reuses_single_long_lived_check_thread(
    monkeypatch: pytest.MonkeyPatch,
):
    callbacks_a: list = []
    callbacks_b: list = []
    scans: list[str] = []

    class FakeApp:
        def quit(self) -> None:
            pass

    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks_a))
    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        running_checker=lambda: scans.append("scan") or True,
    )
    monkeypatch.setattr(main_mod, "QTimer", _lifecycle_timer_factory(callbacks_b))
    main_mod._start_wow_lifecycle_timer(
        FakeApp(),
        has_seen_wow=True,
        running_checker=lambda: scans.append("scan") or True,
    )

    callbacks_a[0]()
    callbacks_b[0]()
    executor = main_mod._WOW_LIFECYCLE_CHECK_EXECUTOR
    assert executor is not None
    executor._pending.join()

    assert scans == ["scan", "scan"]
    workers = [
        thread
        for thread in threading.enumerate()
        if thread.name == "ApplicantScoutWoWLifecycleCheck"
    ]
    assert len(workers) == 1

    monkeypatch.setattr(main_mod, "_WOW_LIFECYCLE_CHECK_EXECUTOR", None)


def test_parse_cache_ttl_seconds_rejects_overlong_and_non_ascii_digits():
    # F7/F12: over-long runs exceed int()'s digit limit and Unicode decimals
    # pass isdecimal() but are not ASCII; both must raise ConfigError, never
    # crash or misparse.
    with pytest.raises(ConfigError, match="APSCOUT_CACHE_TTL_SECONDS"):
        config_mod._parse_cache_ttl_seconds("9" * 5000)
    with pytest.raises(ConfigError, match="APSCOUT_CACHE_TTL_SECONDS"):
        config_mod._parse_cache_ttl_seconds("٣٦٠٠")
    assert config_mod._parse_cache_ttl_seconds("3600") == 3600


def test_read_env_file_rejects_bare_key_without_value(tmp_path: Path):
    # F10: a line without `=` parses as a key with value None; it must fail
    # closed with the line number and never echo the raw content.
    path = tmp_path / "config.env"
    path.write_text(
        "WCL_CLIENT_ID=abc\nBARE_KEY_WITHOUT_EQUALS\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError) as excinfo:
        config_mod._read_env_file(path)
    assert "invalid line 2" in str(excinfo.value)
    assert "BARE_KEY" not in str(excinfo.value)


@pytest.mark.parametrize("version", ["0", "-3", "00"])
def test_parse_config_schema_version_rejects_non_positive(version: str):
    # F11: schema versions <= 0 are never valid; reject with the same ConfigError.
    with pytest.raises(ConfigError, match="positive integer"):
        config_mod._parse_config_schema_version(version)


# --- Onboarding/startup gap regressions: explicit-empty persistence, corrupt
# config.env recovery, and early-shutdown symmetry. Temp profiles only
# (LOCALAPPDATA); the real user profile is never touched. ---


def test_save_config_values_persists_explicit_empty_screenshots_path(tmp_path: Path):
    target = tmp_path / "config.env"

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        screenshots_path="",
        config_path=target,
    )

    contents = target.read_text(encoding="utf-8")
    assert 'APSCOUT_SCREENSHOTS_PATH=""' in contents
    assert config_mod._read_env_file(target)["APSCOUT_SCREENSHOTS_PATH"] == ""


def test_save_config_values_struct_explicit_empty_round_trips(tmp_path: Path):
    target = tmp_path / "config.env"

    save_config_values(
        config_mod.ConfigValues(
            wcl_client_id="client",
            wcl_client_secret="secret",
            region="EU",
            screenshots_path="",
            config_path=target,
        )
    )

    assert config_mod._read_env_file(target)["APSCOUT_SCREENSHOTS_PATH"] == ""


def test_load_config_marks_explicit_empty_screenshots_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'WCL_CLIENT_ID="client"\n'
        'WCL_CLIENT_SECRET="secret"\n'
        'APSCOUT_SCREENSHOTS_PATH=""\n',
        encoding="utf-8",
    )

    cfg = load_config()

    assert cfg.screenshots_path is None
    assert cfg.screenshots_path_explicit_empty is True


def test_load_config_leaves_explicit_empty_clear_without_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'WCL_CLIENT_ID="client"\nWCL_CLIENT_SECRET="secret"\n',
        encoding="utf-8",
    )

    cfg = load_config()

    assert cfg.screenshots_path is None
    assert cfg.screenshots_path_explicit_empty is False


def test_save_then_load_roundtrip_keeps_explicit_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _clean_load_config_env(monkeypatch, tmp_path)

    save_config_values(
        wcl_client_id="client",
        wcl_client_secret="secret",
        region="EU",
        screenshots_path="",
    )
    cfg = load_config()

    assert cfg.screenshots_path is None
    assert cfg.screenshots_path_explicit_empty is True


def _write_corrupt_user_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    _clean_load_config_env(monkeypatch, tmp_path)
    monkeypatch.delenv("WCL_CLIENT_ID", raising=False)
    monkeypatch.delenv("WCL_CLIENT_SECRET", raising=False)
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'WCL_CLIENT_ID="client"\nBARE_KEY_WITHOUT_EQUALS\n', encoding="utf-8"
    )
    return path


def test_corrupt_config_recovery_reset_quarantines_and_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    corrupt = _write_corrupt_user_config(monkeypatch, tmp_path)
    shown: list[tuple] = []
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda *args: shown.append(args)
        or main_mod.QMessageBox.StandardButton.Reset,
    )
    monkeypatch.setattr(
        main_mod, "_run_first_run_settings", lambda *_args, **_kwargs: False
    )

    assert main_mod._load_startup_config() is None

    assert not corrupt.exists()
    backups = list(corrupt.parent.glob("config.env.corrupt-*"))
    assert len(backups) == 1
    assert "BARE_KEY_WITHOUT_EQUALS" in backups[0].read_text(encoding="utf-8")
    assert shown
    assert str(corrupt) in shown[0][2]
    assert "invalid line 2" in shown[0][2]


def test_corrupt_config_recovery_open_folder_aborts_without_touching_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    corrupt = _write_corrupt_user_config(monkeypatch, tmp_path)
    before = corrupt.read_bytes()
    opened: list[Path] = []
    monkeypatch.setattr(
        main_mod, "open_folder", lambda path: opened.append(path) or True
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda *_args: main_mod.QMessageBox.StandardButton.Open,
    )

    assert main_mod._load_startup_config() is None

    assert corrupt.read_bytes() == before
    assert list(corrupt.parent.glob("config.env.corrupt-*")) == []
    assert opened == [corrupt.parent]


def test_corrupt_config_recovery_close_aborts_without_touching_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    corrupt = _write_corrupt_user_config(monkeypatch, tmp_path)
    before = corrupt.read_bytes()
    monkeypatch.setattr(
        main_mod,
        "open_folder",
        lambda _path: pytest.fail("Close must not open anything"),
    )
    monkeypatch.setattr(
        main_mod.QMessageBox,
        "warning",
        lambda *_args: main_mod.QMessageBox.StandardButton.Close,
    )

    assert main_mod._load_startup_config() is None

    assert corrupt.read_bytes() == before
    assert list(corrupt.parent.glob("config.env.corrupt-*")) == []


class _CloseRecorder:
    def __init__(self, calls: list[str], name: str, *, fail: bool = False) -> None:
        self._calls = calls
        self._name = name
        self._fail = fail

    def close(self) -> None:
        self._calls.append(self._name)
        if self._fail:
            raise RuntimeError(f"{self._name} close failed")


def _patch_early_shutdown_probes(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(
        main_mod,
        "flush_deferred_privatization",
        lambda: calls.append("flush") or 0,
    )
    monkeypatch.setattr(
        main_mod,
        "set_startup_privatization_deferred",
        calls.append,
    )
    return calls


def test_early_shutdown_releases_all_resources_symmetrically(
    monkeypatch: pytest.MonkeyPatch,
):
    probe_calls = _patch_early_shutdown_probes(monkeypatch)
    closed: list[str] = []
    server = SimpleNamespace(close=lambda: closed.append("server"))
    owner = _CloseRecorder(closed, "owner")
    configurator = _CloseRecorder(closed, "configurator")
    usage = _CloseRecorder(closed, "usage")

    main_mod._early_shutdown(
        control_server=server,
        configurator=configurator,  # type: ignore[arg-type]
        runtime_owner=owner,  # type: ignore[arg-type]
        usage_client=usage,  # type: ignore[arg-type]
    )

    assert closed == ["usage", "server", "owner", "configurator"]
    assert probe_calls == [False, "flush"]


def test_early_shutdown_tolerates_missing_and_failing_resources(
    monkeypatch: pytest.MonkeyPatch,
):
    probe_calls = _patch_early_shutdown_probes(monkeypatch)
    closed: list[str] = []

    main_mod._early_shutdown()

    usage = _CloseRecorder(closed, "usage", fail=True)
    owner = _CloseRecorder(closed, "owner", fail=True)
    configurator = _CloseRecorder(closed, "configurator", fail=True)
    main_mod._early_shutdown(
        control_server=object(),
        configurator=configurator,  # type: ignore[arg-type]
        runtime_owner=owner,  # type: ignore[arg-type]
        usage_client=usage,  # type: ignore[arg-type]
    )

    assert closed == ["usage", "owner", "configurator"]
    assert probe_calls == [False, "flush", False, "flush"]


def test_main_loaded_none_releases_startup_resources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    shutdowns: list[dict] = []
    monkeypatch.setattr(
        main_mod, "_early_shutdown", lambda **kwargs: shutdowns.append(kwargs)
    )

    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

        def quit(self) -> None:
            pass

    _stub_setup_logging(monkeypatch)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: SimpleNamespace(
            connected=False, written=False, response=None
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod, "_create_control_server", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setattr(main_mod, "_load_startup_config", lambda **_kwargs: None)

    assert main_mod.main([]) == 1
    assert len(shutdowns) == 2
    # Pre-exec exit releases explicitly (default synchronous flush), then the
    # widened finally releases again without flushing (idempotent, no ACL stall).
    assert shutdowns[0].get("flush_privatization", True) is True
    assert shutdowns[0]["usage_client"] is not None
    assert shutdowns[0]["control_server"] is not None
    assert shutdowns[1]["flush_privatization"] is False
    # The released usage client is detached, so the widened finally keeps
    # single-close while still releasing server/configurator symmetrically.
    assert shutdowns[1]["usage_client"] is None
    assert shutdowns[1]["control_server"] is not None
    assert shutdowns[1]["configurator"] is not None


def test_main_duplicate_found_releases_configurator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    shutdowns: list[dict] = []
    monkeypatch.setattr(
        main_mod, "_early_shutdown", lambda **kwargs: shutdowns.append(kwargs)
    )

    class FakeApp:
        aboutToQuit = None

        def __init__(self, *_args, **_kwargs):
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

    _stub_setup_logging(monkeypatch)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(main_mod, "_set_windows_app_user_model_id", lambda: None)
    monkeypatch.setattr(
        main_mod, "_prepare_wow_watch_mode", lambda _args: ([], True, None)
    )
    monkeypatch.setattr(
        main_mod,
        "_send_control_command",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("watch helpers must arbitrate through QLocalServer")
        ),
    )
    monkeypatch.setattr(main_mod, "QApplication", FakeApp)
    monkeypatch.setattr(
        main_mod,
        "_create_control_server",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            main_mod._DuplicateInstanceFound
        ),
    )

    assert main_mod.main([main_mod.WATCH_WOW_ARG]) == 0
    assert len(shutdowns) == 2
    assert shutdowns[0]["configurator"] is not None
    assert shutdowns[0].get("control_server") is None
    assert shutdowns[0].get("usage_client") is None
    assert shutdowns[1]["flush_privatization"] is False
    assert shutdowns[1]["configurator"] is not None
