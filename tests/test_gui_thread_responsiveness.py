"""GUI-thread responsiveness: async settings pipeline, first-run apply, dialogs.

Covers the H2/H3/M1/M2/M3/M4-tray/L1 behavior changes plus the M4 manual
rollback message. Fassuite runs headless (offscreen) unless noted.
"""

from __future__ import annotations

from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import weakref

import pytest
from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import QApplication

import applicant_scout.__main__ as main_mod
import applicant_scout.settings_dialog as settings_mod
from applicant_scout.config import Config
from applicant_scout.settings_dialog import SettingsDialog


def _cfg(tmp_path: Path, **overrides) -> Config:
    screenshots = tmp_path / "Screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)
    kwargs = {
        "wcl_client_id": "example-client",
        "wcl_client_secret": "example-secret",
        "chatlog_path": tmp_path / "Logs/WoWChatLog.txt",
        "region": "EU",
        "cache_dir": tmp_path / "cache",
        "config_dir": tmp_path / "config",
        "config_path": tmp_path / "config/config.env",
        "screenshots_path": screenshots,
        "sync_with_wow": True,
    }
    kwargs.update(overrides)
    return Config(**kwargs)


def _values(cfg: Config, **overrides):
    payload = {
        "wcl_client_id": cfg.wcl_client_id,
        "wcl_client_secret": cfg.wcl_client_secret,
        "region": cfg.region,
        "screenshots_path": str(cfg.screenshots_path or ""),
        "metric_preferences": cfg.metric_preferences,
        "sync_with_wow": cfg.sync_with_wow,
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def _applier(monkeypatch, cfg, runner):
    for key in main_mod._settings_env_override_keys():
        monkeypatch.delenv(key, raising=False)
    return main_mod._CoalescedSettingsApplier(
        None, current_cfg=lambda: cfg, runner=runner
    )


def test_apply_pipeline_coalesces_bursts_into_latest_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # H3: a burst collapses into a single watcher/overlay commit with the
    # latest values; the superseded worker result is skipped.
    cfg = _cfg(tmp_path)
    workers: list = []
    commits: list = []
    busy = []
    applier = _applier(monkeypatch, cfg, workers.append)
    applier.configure(on_busy=lambda: busy.append(True), on_ready=commits.append)

    applier.submit(_values(cfg, region="US"), apply_credentials=False)
    applier.submit(_values(cfg, region="KR"), apply_credentials=False)
    applier.submit(_values(cfg, region="TW"), apply_credentials=False)

    assert busy == [True, True, True]
    assert len(workers) == 1
    workers.pop(0)()  # first generation finishes superseded: no commit
    assert commits == []
    assert len(workers) == 1
    workers.pop(0)()  # latest generation commits
    assert [c.values.region for c in commits] == ["TW"]
    assert commits[0].ok is True
    assert commits[0].prepared is not None
    assert commits[0].prepared.new_cfg.region == "TW"


def test_apply_pipeline_never_drops_credential_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # H3: a superseded commit still runs when it promotes credentials that a
    # newer draft-only item would not repeat.
    cfg = _cfg(tmp_path)
    workers: list = []
    commits: list = []
    applier = _applier(monkeypatch, cfg, workers.append)
    applier.configure(on_ready=commits.append)

    applier.submit(_values(cfg, region="US"), apply_credentials=True)
    applier.submit(_values(cfg, region="KR"), apply_credentials=False)
    workers.pop(0)()
    assert [(c.values.region, c.apply_credentials) for c in commits] == [("US", True)]
    assert len(workers) == 1
    workers.pop(0)()
    assert [(c.values.region, c.apply_credentials) for c in commits] == [
        ("US", True),
        ("KR", False),
    ]


def test_apply_pipeline_reports_worker_failure_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = _cfg(tmp_path)
    workers: list = []
    commits: list = []
    applier = _applier(monkeypatch, cfg, workers.append)
    applier.configure(on_ready=commits.append)

    real_prepare = main_mod._prepare_settings_apply

    def fail_prepare(*_args, **_kwargs):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(main_mod, "_prepare_settings_apply", fail_prepare)
    applier.submit(_values(cfg), apply_credentials=False)
    workers.pop(0)()
    assert len(commits) == 1
    assert commits[0].ok is False
    assert "disk gone" in str(commits[0].error)

    monkeypatch.setattr(main_mod, "_prepare_settings_apply", real_prepare)
    applier.submit(_values(cfg, region="US"), apply_credentials=False)
    assert len(workers) == 1
    workers.pop(0)()
    assert len(commits) == 2
    assert commits[1].ok is True


@pytest.mark.parametrize("source", ["dialog", "tray", "quit"])
def test_exit_waits_for_async_save_and_survives_write_failure(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
):
    cfg = main_mod.replace(_dialog_cfg(tmp_path), config_path=tmp_path / "config/config.env")
    workers = []
    applier = _applier(monkeypatch, cfg, workers.append)
    dialog = SettingsDialog(
        cfg, check_updates=lambda: "offline fixture", settings_apply_idle=applier.is_idle,
    )
    qtbot.addWidget(dialog)
    dialog.set_update_available("v0.2.0")
    started = []
    monkeypatch.setattr(dialog, "_start_async_action", lambda **_kwargs: None)
    dialog.updateStarted.connect(lambda: started.append(True))
    dialog.valuesChanged.connect(lambda values: applier.submit(values, apply_credentials=False))
    applier.configure(on_ready=lambda outcome: dialog.report_values_apply_result(outcome.ok))

    def attempt():
        if source == "tray":
            return main_mod._flush_settings_before_update(dialog)
        if source == "quit":
            return dialog.prepare_quit()
        dialog.update_button.click()
        return bool(started)

    def fail_write(*_args, **_kwargs):
        raise OSError("synthetic write failure")

    try:
        dialog.region_combo.setCurrentText("US")
        assert not attempt()
        assert not attempt()
        assert dialog.status_label.text() == settings_mod.SETTINGS_SAVE_PENDING_MESSAGE
        assert len(workers) == 1
        with monkeypatch.context() as failing:
            failing.setattr(main_mod, "_persist_settings_values", fail_write)
            workers.pop()()
        assert applier.is_idle()
        assert not attempt()
        dialog.region_combo.setCurrentText("KR")
        assert not attempt()
        workers.pop()()
        assert attempt()
    finally:
        dialog._cancel_screenshots_validation_process()


def test_apply_pipeline_drain_waits_for_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = _cfg(tmp_path)
    workers: list = []
    commits: list = []
    applier = _applier(monkeypatch, cfg, workers.append)
    applier.configure(on_ready=commits.append)

    applier.submit(_values(cfg), apply_credentials=False)
    assert applier.drain(timeout_s=0.05) is False
    workers.pop(0)()
    assert len(commits) == 1
    assert applier.drain(timeout_s=2.0) is True


def test_apply_pipeline_commits_from_worker_thread(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # H3: end to end across a real worker thread — persist off the GUI thread,
    # commit marshalled back through the finished signal.
    cfg = _cfg(tmp_path)
    commits: list = []
    applier = _applier(monkeypatch, cfg, None)
    applier.configure(on_ready=commits.append)

    applier.submit(_values(cfg, region="US"), apply_credentials=False)
    qtbot.waitUntil(lambda: bool(commits), timeout=5000)

    assert len(commits) == 1
    assert commits[0].ok is True
    assert commits[0].prepared is not None
    assert commits[0].prepared.new_cfg.region == "US"


def test_apply_pipeline_inline_runner_is_fully_synchronous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = _cfg(tmp_path)
    commits: list = []
    applier = _applier(monkeypatch, cfg, lambda _worker: _worker())
    applier.configure(on_ready=commits.append)

    applier.submit(_values(cfg, region="US"), apply_credentials=False)

    assert len(commits) == 1
    assert commits[0].ok is True
    assert commits[0].prepared is not None
    assert commits[0].prepared.new_cfg.region == "US"


def _dialog_cfg(tmp_path: Path) -> Config:
    retail_root = tmp_path / "World of Warcraft" / "_retail_"
    (retail_root / "Interface" / "AddOns").mkdir(parents=True, exist_ok=True)
    return Config(
        wcl_client_id="client",
        wcl_client_secret="secret",
        chatlog_path=retail_root / "Logs" / "WoWChatLog.txt",
        region="EU",
        cache_dir=tmp_path / "cache",
        config_dir=tmp_path / "config",
        screenshots_path=retail_root / "Screenshots",
        log_dir=tmp_path / "logs",
    )


class _ProbeKillSignal:
    """Minimal Qt-signal stand-in for the fake probe process.

    The dialog only connects/disconnects its slots; nothing is emitted
    because stuck-probe tests drive completion and cancellation
    synchronously instead of racing a real child process. Bound methods
    are held weakly so the fake never keeps a deleted dialog wrapper
    alive (mirrors Qt connection lifetime).
    """

    def __init__(self) -> None:
        self._callbacks: list = []

    def connect(self, callback) -> None:
        try:
            callback = weakref.WeakMethod(callback)
        except TypeError:
            pass
        self._callbacks.append(callback)

    def disconnect(self, *callbacks) -> None:
        if not callbacks:
            self._callbacks.clear()
            return
        targets = set(callbacks)
        kept = []
        for stored in self._callbacks:
            live = stored() if isinstance(stored, weakref.WeakMethod) else stored
            if live is None or live not in targets:
                kept.append(stored)
        self._callbacks = kept


class FakeProbeProcess:
    """Deterministic stuck-probe double injected as settings_mod.QProcess.

    Follows the proven FakeProcess pattern: start() stays Running until
    kill(), waitForFinished()/waitForStarted() return immediately, and no
    real child is spawned, so kill/timeout assertions never depend on
    process-startup timing.
    """

    ProcessState = QProcess.ProcessState
    ExitStatus = QProcess.ExitStatus
    ProcessError = QProcess.ProcessError

    def __init__(self, _parent: object = None) -> None:
        self._running = False
        self._properties: dict = {}
        self.program: str | None = None
        self.arguments: list = []
        self.kill_calls = 0
        self.wait_for_finished_calls: list = []
        self.wait_for_started_calls: list = []
        self.delete_later_calls = 0
        self.finished = _ProbeKillSignal()
        self.errorOccurred = _ProbeKillSignal()
        self.destroyed = _ProbeKillSignal()

    def setProperty(self, name: str, value: object) -> bool:
        self._properties[name] = value
        return True

    def property(self, name: str) -> object:
        return self._properties.get(name)

    def start(self, program: str, arguments: list) -> None:
        self.program = program
        self.arguments = list(arguments)
        self._running = True

    def state(self) -> QProcess.ProcessState:
        if self._running:
            return QProcess.ProcessState.Running
        return QProcess.ProcessState.NotRunning

    def kill(self) -> None:
        self.kill_calls += 1
        self._running = False

    def waitForFinished(self, msecs: int) -> bool:
        self.wait_for_finished_calls.append(msecs)
        return True

    def waitForStarted(self, msecs: int) -> bool:
        self.wait_for_started_calls.append(msecs)
        return True

    def deleteLater(self) -> None:
        self.delete_later_calls += 1


def _controlled_probe_helper(tmp_path: Path) -> Path:
    helper = tmp_path / "controlled_probe.py"
    helper.write_text(
        "\n".join(
            (
                "import json",
                "from pathlib import Path",
                "import sys",
                "import tempfile",
                "import time",
                "token = sys.argv[2]",
                "deadline = time.monotonic() + 30",
                "while not Path(sys.argv[3]).exists() and time.monotonic() < deadline:",
                "    time.sleep(0.01)",
                "result = Path(tempfile.gettempdir()) / f'applicant-scout-path-probe-{token}.json'",
                "result.write_text(json.dumps({'warning': None}), encoding='utf-8')",
            )
        ),
        encoding="utf-8",
    )
    return helper


def test_settings_saves_unrelated_fields_while_screenshots_probe_pending(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    # M3: typing a screenshots path must not hold credentials/region/metrics
    # hostage on the pending probe. The save goes out promptly with the
    # screenshots path pinned to the last validated one; the pending status
    # stays visible until the probe lands.
    dialog = SettingsDialog(_dialog_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=10000,
    )
    initial_path = dialog.screenshots_edit.text().strip()
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    saved = []
    dialog.valuesChanged.connect(saved.append)
    try:
        dialog.screenshots_edit.setText(
            str(tmp_path / "fresh" / "_retail_" / "Screenshots")
        )
        assert not dialog.flush_pending_values()
        assert saved == []
        qtbot.waitUntil(
            lambda: dialog._screenshots_validation_process is not None,
            timeout=10000,
        )
        stuck = dialog._screenshots_validation_process
        assert isinstance(stuck, FakeProbeProcess)

        dialog.region_combo.setCurrentText("US")
        qtbot.waitUntil(lambda: bool(saved), timeout=10000)

        assert saved[-1].region == "US"
        assert saved[-1].screenshots_path == initial_path
        assert "Checking Screenshots" in dialog.status_label.text()
    finally:
        dialog._cancel_screenshots_validation_process()
    assert stuck.kill_calls == 1
    assert stuck.wait_for_finished_calls == [1000]


@pytest.mark.parametrize("edit_folder", [False, True], ids=["startup", "edited"])
def test_update_during_real_folder_probe(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit_folder: bool,
):
    # A startup probe must not delay an update. A changed folder must be
    # validated before the installer can close the app. Neither case blocks Qt.
    helper = _controlled_probe_helper(tmp_path)
    release = tmp_path / "release"
    monkeypatch.setattr(
        settings_mod,
        "_screenshots_path_probe_program_args",
        lambda raw_path, token: (sys.executable, [str(helper), raw_path, token, str(release)]),
    )
    entered = threading.Event()

    def check_updates():
        entered.set()
        return "up to date"

    dialog = SettingsDialog(_dialog_cfg(tmp_path), check_updates=check_updates)
    qtbot.addWidget(dialog)
    dialog.set_update_available("v0.2.0")
    saved = []
    started = []
    dialog.valuesChanged.connect(saved.append)
    dialog.updateStarted.connect(lambda: started.append(True))
    try:
        original = dialog.screenshots_edit.text()
        folder = str(tmp_path / "fresh" / "_retail_" / "Screenshots")
        if edit_folder:
            dialog.screenshots_edit.setText(folder)
        dialog._flush_screenshots_warning()
        process = dialog._screenshots_validation_process
        assert process is not None
        qtbot.waitUntil(lambda: process.state() == QProcess.ProcessState.Running)
        dialog.region_combo.setCurrentText("US")
        dialog.update_button.click()

        assert [(v.region, v.screenshots_path) for v in saved] == [("US", original)]
        if edit_folder:
            assert started == [] and not entered.is_set()
            assert dialog.status_label.text() == settings_mod.SCREENSHOTS_VALIDATION_PENDING_MESSAGE
            tick = []
            QTimer.singleShot(0, lambda: tick.append(True))
            qtbot.waitUntil(lambda: bool(tick))
            assert process.state() == QProcess.ProcessState.Running
            release.touch()
            qtbot.waitUntil(lambda: len(saved) == 2, timeout=10000)
            assert (saved[-1].region, saved[-1].screenshots_path) == ("US", folder)
            dialog.update_button.click()
        else:
            assert process.state() == QProcess.ProcessState.Running
        assert started == [True]
        assert entered.wait(10)
    finally:
        dialog._cancel_screenshots_validation_process()


def test_open_folder_opens_existing_dir_synchronously(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    # M4-tray: the pre-created log dir opens on the GUI thread, no mkdir.
    opened: list[str] = []
    monkeypatch.setattr(
        settings_mod.QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    target = tmp_path / "logs"
    target.mkdir()

    assert settings_mod.open_folder(target) is True
    assert len(opened) == 1
    assert opened[0].rstrip("/").endswith("logs")


def test_open_folder_creates_missing_dir_off_gui_thread(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    # M4-tray: a missing directory is created in a worker; openUrl still runs
    # on the GUI thread. Returns True optimistically.
    opened: list[tuple[str, int]] = []
    gui_thread = threading.get_ident()
    monkeypatch.setattr(
        settings_mod.QDesktopServices,
        "openUrl",
        lambda url: opened.append((url.toLocalFile(), threading.get_ident())) or True,
    )
    target = tmp_path / "missing" / "logs"

    assert settings_mod.open_folder(target) is True
    qtbot.waitUntil(lambda: target.is_dir(), timeout=2000)
    qtbot.waitUntil(lambda: bool(opened), timeout=2000)
    assert [(Path(path), thread_id) for path, thread_id in opened] == [(target, gui_thread)]


def test_open_folder_does_not_open_a_file_in_place_of_the_directory(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(settings_mod.QDesktopServices, "openUrl", opened.append)
    target = tmp_path / "logs"
    target.touch()

    assert settings_mod.open_folder(target) is False
    assert opened == []


@pytest.mark.parametrize("can_create", [False, True])
def test_open_folder_worker_start_failure_opens_created_dir_once(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, can_create: bool,
):
    class ThreadThatCannotStart:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    opened = []
    monkeypatch.setattr(settings_mod, "threading", SimpleNamespace(Thread=ThreadThatCannotStart))
    monkeypatch.setattr(
        settings_mod.QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toLocalFile()) or True,
    )
    parent = tmp_path / "parent"
    if not can_create:
        parent.touch()
    target = parent / "logs"

    assert settings_mod.open_folder(target) is can_create
    qapp.processEvents()
    assert target.is_dir() is can_create
    assert [Path(path) for path in opened] == ([target] if can_create else [])


def test_update_handoff_rollback_message_points_to_updates_dir():
    # M4: the kept (but never auto-referenced) rollback candidate installer
    # must be discoverable from the user message via the updates/ dir.
    text = main_mod._update_handoff_rollback_message("Update installer exited.")
    assert text.startswith("Update installer exited.")
    expected_dir = str(main_mod.user_cache_dir() / main_mod.UPDATE_DOWNLOADS_DIR_NAME)
    assert expected_dir in text
    assert "manually" in text.lower()


def _visible_release_notes_dialogs():
    return [
        widget
        for widget in QApplication.topLevelWidgets()
        if widget.objectName() == "releaseNotesDialog" and widget.isVisible()
    ]


def _live_release_notes_dialogs():
    return [
        widget
        for widget in QApplication.topLevelWidgets()
        if widget.objectName() == "releaseNotesDialog" and widget.isVisible()
    ]


def _release_notes_widgets():
    return [
        widget
        for widget in QApplication.allWidgets()
        if widget.objectName().startswith("releaseNotes")
    ]


def test_show_release_notes_dialog_does_not_accumulate_widgets(
    qtbot, monkeypatch: pytest.MonkeyPatch
):
    """P1-dialog-leak: 10 opens/closes must leave flat widget count + set."""
    monkeypatch.setattr(main_mod, "_RELEASE_NOTES_TEXT_CACHE", None)
    monkeypatch.setattr(
        main_mod, "_load_release_notes_text", lambda: "# Leak probe"
    )
    # NOTE: the module-level set may already hold a non-Qt test double from
    # another test module (no destroyed signal to discard it), so assert the
    # delta, not an absolute empty set.
    tracked_before = len(main_mod._open_release_notes_dialogs)
    try:
        for _ in range(10):
            main_mod._show_release_notes_dialog(None)
            for widget in _live_release_notes_dialogs():
                widget.close()
            qtbot.waitUntil(lambda: len(_live_release_notes_dialogs()) == 0, timeout=2000)
        QApplication.processEvents()
        assert len(main_mod._open_release_notes_dialogs) == tracked_before
        assert _live_release_notes_dialogs() == []

        before = len(_release_notes_widgets())
        main_mod._show_release_notes_dialog(None)
        for widget in _live_release_notes_dialogs():
            widget.close()
        qtbot.waitUntil(lambda: len(_live_release_notes_dialogs()) == 0, timeout=2000)
        QApplication.processEvents()
        assert len(_release_notes_widgets()) == before
        assert len(main_mod._open_release_notes_dialogs) == tracked_before
    finally:
        for widget in list(QApplication.topLevelWidgets()):
            if widget.objectName() == "releaseNotesDialog":
                widget.close()
        QApplication.processEvents()


def test_show_release_notes_dialog_is_modeless_cached_and_deferred(
    qtbot, monkeypatch: pytest.MonkeyPatch
):
    # M2: show() instead of exec(), text cached, markdown deferred to paint.
    loads: list[int] = []
    monkeypatch.setattr(main_mod, "_RELEASE_NOTES_TEXT_CACHE", None)
    monkeypatch.setattr(
        main_mod, "_load_release_notes_text", lambda: loads.append(1) or "# Cached notes"
    )
    try:
        main_mod._show_release_notes_dialog(None)
        dialogs = _visible_release_notes_dialogs()
        assert len(dialogs) == 1
        dialog = dialogs[0]
        assert not dialog.isModal()
        qtbot.waitUntil(
            lambda: "Cached notes" in dialog.notes_browser.toPlainText(), timeout=2000
        )
        assert loads == [1]
        dialog.close()

        main_mod._show_release_notes_dialog(None)
        assert loads == [1]
        assert len(_visible_release_notes_dialogs()) == 1
    finally:
        for widget in list(QApplication.topLevelWidgets()):
            if widget.objectName() == "releaseNotesDialog":
                widget.close()


class _ResponsiveFirstRunDialog:
    """Minimal first-run double with a progress surface."""

    def __init__(self, values, calls: list) -> None:
        self._values = values
        self.calls = calls

    def setWindowIcon(self, _icon) -> None:
        pass

    def exec(self):
        self.calls.append("exec")
        return main_mod.QDialog.DialogCode.Accepted

    def values(self):
        return self._values

    def set_status(self, text, **_kwargs) -> None:
        self.calls.append(("status", text))

    def show(self) -> None:
        self.calls.append("show")

    def close(self) -> None:
        self.calls.append("close")


@pytest.fixture
def responsive_first_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    cfg = _cfg(tmp_path)
    values = _values(cfg, screenshots_path=str(tmp_path / "Screenshots"))
    calls: list = []
    warnings: list[str] = []
    downstream: list[str] = []

    def configure(enabled, *, restore_windows_approval):
        assert restore_windows_approval is enabled
        downstream.append(f"shortcut:{enabled}")

    dialog_holder: dict = {}

    def make_dialog(*_args, **_kwargs):
        dialog = _ResponsiveFirstRunDialog(values, calls)
        dialog_holder["dialog"] = dialog
        return dialog

    monkeypatch.setattr(main_mod, "SettingsDialog", make_dialog)
    monkeypatch.setattr(main_mod, "_app_icon", lambda: None)
    monkeypatch.setattr(main_mod, "configure_wow_sync_startup", configure)
    monkeypatch.setattr(
        main_mod, "start_wow_sync_watcher", lambda **_kw: downstream.append("watcher")
    )
    monkeypatch.setattr(
        main_mod,
        "_stop_current_session_watcher_best_effort",
        lambda: downstream.append("stop"),
    )
    monkeypatch.setattr(
        main_mod.QMessageBox, "warning", lambda _p, _t, text: warnings.append(text)
    )
    for key in main_mod._settings_env_override_keys():
        monkeypatch.delenv(key, raising=False)
    return SimpleNamespace(
        cfg=cfg,
        values=values,
        calls=calls,
        warnings=warnings,
        downstream=downstream,
        inline=lambda worker: worker(),
    )


def test_first_run_responsive_apply_configures_and_starts(
    qtbot, responsive_first_run
):
    # H2: post-Accept work runs through the configurator worker with progress.
    state = responsive_first_run
    assert main_mod._run_first_run_settings(state.cfg, _work_runner=state.inline) is True
    qtbot.waitUntil(lambda: "close" in state.calls, timeout=2000)
    assert ("status", "Saving settings…") in state.calls
    assert "show" in state.calls
    assert "close" in state.calls
    assert state.downstream == ["shortcut:True", "watcher"]
    assert state.warnings == []


def test_first_run_responsive_disable_stops_watcher(
    qtbot, responsive_first_run
):
    state = responsive_first_run
    state.values.sync_with_wow = False
    assert main_mod._run_first_run_settings(state.cfg, _work_runner=state.inline) is True
    qtbot.waitUntil(lambda: "close" in state.calls, timeout=2000)
    assert state.downstream == ["shortcut:False", "stop"]


def test_first_run_responsive_save_failure_warns(
    qtbot, responsive_first_run, monkeypatch: pytest.MonkeyPatch
):
    state = responsive_first_run

    def fail_save(*_args, **_kwargs):
        raise OSError("config write denied")

    monkeypatch.setattr(main_mod, "_persist_settings_values", fail_save)
    assert (
        main_mod._run_first_run_settings(state.cfg, _work_runner=state.inline) is False
    )
    qtbot.waitUntil(lambda: bool(state.warnings), timeout=2000)
    assert state.downstream == []
    assert "config write denied" in state.warnings[0]


def test_first_run_responsive_shortcut_failure_rolls_back(
    qtbot, responsive_first_run, monkeypatch: pytest.MonkeyPatch
):
    state = responsive_first_run

    def fail_shortcut(_enabled, **_kwargs):
        raise RuntimeError("shortcut denied")

    monkeypatch.setattr(main_mod, "configure_wow_sync_startup", fail_shortcut)
    assert (
        main_mod._run_first_run_settings(state.cfg, _work_runner=state.inline) is False
    )
    qtbot.waitUntil(lambda: bool(state.warnings), timeout=2000)
    assert state.downstream == []
    assert "shortcut denied" in state.warnings[0]


def test_first_run_responsive_disable_shortcut_failure_still_succeeds(
    qtbot, responsive_first_run, monkeypatch: pytest.MonkeyPatch
):
    state = responsive_first_run
    state.values.sync_with_wow = False

    def fail_shortcut(_enabled, **_kwargs):
        raise RuntimeError("cleanup denied")

    monkeypatch.setattr(main_mod, "configure_wow_sync_startup", fail_shortcut)
    assert main_mod._run_first_run_settings(state.cfg, _work_runner=state.inline) is True
    qtbot.waitUntil(lambda: "close" in state.calls, timeout=2000)
    assert state.downstream == ["stop"]
    assert "Settings were saved" in state.warnings[0]


def test_first_run_responsive_watcher_failure_warns_but_succeeds(
    qtbot, responsive_first_run, monkeypatch: pytest.MonkeyPatch
):
    state = responsive_first_run

    def fail_watcher(**_kwargs):
        raise RuntimeError("watcher denied")

    monkeypatch.setattr(main_mod, "start_wow_sync_watcher", fail_watcher)
    assert main_mod._run_first_run_settings(state.cfg, _work_runner=state.inline) is True
    qtbot.waitUntil(lambda: bool(state.warnings), timeout=2000)
    assert state.downstream == ["shortcut:True"]
    assert "watcher" in state.warnings[0].lower()


def test_first_run_responsive_wait_is_bounded(
    qtbot, responsive_first_run, monkeypatch: pytest.MonkeyPatch
):
    # A worker that never reports must bound the wait instead of hanging.
    state = responsive_first_run
    monkeypatch.setattr(main_mod, "_FIRST_RUN_APPLY_STEP_TIMEOUT_S", 0.05)
    assert (
        main_mod._run_first_run_settings(state.cfg, _work_runner=lambda _worker: None)
        is False
    )
    qtbot.waitUntil(lambda: "close" in state.calls, timeout=2000)


def test_p6_identity_delta_starts_empty():
    # P6: fresh state has no tracked producer, so nothing can "change".
    machine = main_mod.StateMachine(main_mod.AppState())
    delta = machine._compute_identity_delta(None)
    assert isinstance(delta, main_mod.IdentityDelta)
    assert delta.player_identity_changed is False
    assert delta.incoming_player_name == ""


def test_p6_version_block_without_version_is_noop():
    # P6: a snapshot without VERSION leaves player/region flags untouched.
    machine = main_mod.StateMachine(main_mod.AppState())
    delta = machine._compute_identity_delta(None)
    snap = SimpleNamespace(version=None)
    version = machine._apply_version_block(snap, None, delta)
    assert isinstance(version, main_mod.VersionDelta)
    assert version.version_applied is False
    assert version.region_identity_changed is False
    assert version.default_realm_changed is False
    assert version.version_signal_region_id is None


def test_p6_empty_roster_diff_is_stable():
    # P6: diffing an empty roster against empty state reports no change.
    machine = main_mod.StateMachine(main_mod.AppState())
    diff = machine._diff_roster([])
    assert isinstance(diff, main_mod.RosterDiff)
    assert diff.structurally_changed is False
    assert diff.removed_ids == frozenset()
    assert diff.added_ids == frozenset()


def test_p1_quit_pipeline_flush_is_one_shot(qtbot, monkeypatch: pytest.MonkeyPatch):
    # P1: the quit pipeline flushes exactly once even when requested twice.
    from applicant_scout import app_bootstrap as bootstrap

    calls: list[str] = []
    real_quiesce = main_mod._quiesce_screenshot_ingestion
    monkeypatch.setattr(
        main_mod,
        "_quiesce_screenshot_ingestion",
        lambda watcher, gate: (calls.append("quiesce"), real_quiesce(watcher, gate)),
    )
    app = QApplication.instance()
    assert app is not None
    gate = main_mod._UpdateQuitGate()
    signal_gate = main_mod._WatcherSignalGate()
    pipeline = bootstrap.make_quit_pipeline(
        app=app,
        update_quit_gate=gate,
        watcher_signal_gate=signal_gate,
        get_settings_dialog=lambda: None,
        get_window=lambda: None,
        get_watcher=lambda: None,
        get_active_update_control=lambda: None,
        get_tray_controller=lambda: None,
    )
    pipeline.flush()
    pipeline.flush()
    qtbot.waitUntil(lambda: calls == ["quiesce"], timeout=1000)


def test_quit_quiesces_watcher_published_by_settings_drain():
    from applicant_scout import app_bootstrap as bootstrap

    calls: list[str] = []
    original = SimpleNamespace(request_stop=lambda: calls.append("stop original"))
    replacement = SimpleNamespace(request_stop=lambda: calls.append("stop replacement"))
    watcher = original
    signal_gate = main_mod._WatcherSignalGate()

    def drain() -> bool:
        nonlocal watcher
        calls.append("drain settings")
        signal_gate.commit(signal_gate.prepare_next())
        watcher = replacement
        return True

    pipeline = bootstrap.make_quit_pipeline(
        app=object(),
        update_quit_gate=main_mod._UpdateQuitGate(),
        watcher_signal_gate=signal_gate,
        get_settings_dialog=lambda: None,
        get_window=lambda: SimpleNamespace(flush_geometry=lambda: calls.append("flush geometry")),
        get_watcher=lambda: watcher,
        get_active_update_control=lambda: None,
        get_tray_controller=lambda: None,
    )
    pipeline.__dict__["settings_drain_holder"]["drain"] = drain
    pipeline.flush()

    assert calls == ["stop original", "drain settings", "stop replacement", "flush geometry"]
