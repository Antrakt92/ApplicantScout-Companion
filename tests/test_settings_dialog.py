from __future__ import annotations

import json
import gc
from pathlib import Path
import sys
import threading
import weakref

import pytest
import shiboken6
from PySide6.QtCore import QEvent, QProcess, QRect, Qt, SIGNAL
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextBrowser,
    QToolButton,
    QWidget,
)

from applicant_scout import __version__
from applicant_scout.config import Config
from applicant_scout.metric_preferences import DEFAULT_METRIC_PREFERENCES, MetricPreferences
import applicant_scout.screenshots_path_probe as path_probe_mod
import applicant_scout.settings_dialog as settings_mod
from applicant_scout.settings_dialog import (
    ReleaseNotesDialog,
    SettingsDialog,
    SettingsUpdateResult,
)
from applicant_scout.settings_sections import (
    build_paths_section,
    build_updates_section,
    build_usage_section,
    build_wcl_section,
)


ASYNC_TEST_BLOCK_TIMEOUT = 10.0
ASYNC_TEST_FALLBACK_RELEASE_DELAY = 5.0


def _cfg(tmp_path: Path, *, client_id: str = "client", secret: str = "secret") -> Config:
    retail_root = tmp_path / "World of Warcraft" / "_retail_"
    (retail_root / "Interface" / "AddOns").mkdir(parents=True, exist_ok=True)
    return Config(
        wcl_client_id=client_id,
        wcl_client_secret=secret,
        chatlog_path=retail_root / "Logs" / "WoWChatLog.txt",
        region="EU",
        cache_dir=tmp_path / "cache",
        config_dir=tmp_path / "config",
        screenshots_path=retail_root / "Screenshots",
        log_dir=tmp_path / "logs",
    )


def _wait_for_screenshots_warning(qtbot, dialog: SettingsDialog) -> None:
    qtbot.waitUntil(
        lambda: "Screenshots folder warning" in dialog.status_label.text(),
        timeout=3000,
    )


def _fallback_release(
    event: threading.Event,
    *,
    delay: float = ASYNC_TEST_FALLBACK_RELEASE_DELAY,
) -> threading.Timer:
    timer = threading.Timer(delay, event.set)
    timer.start()
    return timer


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
    process-startup timing. Completion is driven explicitly by the test
    through the dialog's finish handlers.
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


def test_settings_dialog_exposes_config_values(qtbot, tmp_path: Path):
    cfg = _cfg(tmp_path)
    cfg.sync_with_wow = True
    cfg.metric_preferences = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=True,
    )
    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    values = dialog.values()

    assert values.wcl_client_id == "client"
    assert values.wcl_client_secret == "secret"
    assert values.region == "EU"
    assert values.screenshots_path.endswith(r"_retail_\Screenshots") or values.screenshots_path.endswith("_retail_/Screenshots")
    assert values.metric_preferences == MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=True,
    )
    assert values.sync_with_wow is True


def test_settings_dialog_shows_selected_ptr_screenshots_folder(qtbot, tmp_path: Path):
    cfg = _cfg(tmp_path)
    ptr_root = tmp_path / "World of Warcraft" / "_ptr_"
    (ptr_root / "Interface" / "AddOns").mkdir(parents=True)
    cfg.screenshots_path = ptr_root / "Screenshots"

    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    assert dialog.values().screenshots_path == str(ptr_root / "Screenshots")
    assert "_ptr_" in dialog.screenshots_edit.toolTip()


def test_settings_dialog_title_shows_companion_version(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    assert dialog.windowTitle() == f"ApplicantScout Companion · v{__version__}"


def test_first_run_dialog_title_keeps_setup_context_and_version(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    assert dialog.windowTitle() == f"ApplicantScout Companion · First-run setup · v{__version__}"


def test_settings_dialog_first_run_defaults_to_all_metrics(qtbot, tmp_path: Path):
    cfg = _cfg(tmp_path)
    dialog = SettingsDialog(cfg, first_run=True)
    qtbot.addWidget(dialog)

    values = dialog.values()

    assert cfg.metric_preferences == DEFAULT_METRIC_PREFERENCES
    assert values.metric_preferences == MetricPreferences(
        mplus=True,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )


def test_settings_dialog_prefers_draft_wcl_credentials(qtbot, tmp_path: Path):
    cfg = _cfg(tmp_path)
    cfg.draft_wcl_client_id = "draft-client"
    cfg.draft_wcl_client_secret = "draft-secret"

    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    values = dialog.values()

    assert values.wcl_client_id == "draft-client"
    assert values.wcl_client_secret == "draft-secret"


@pytest.mark.parametrize("client_id, secret, field", [
    ("", "", "client_id_edit"),
    ("client", "   ", "client_secret_edit"),
])
def test_first_run_invalid_submit_focuses_missing_credential(
    qtbot, tmp_path: Path, client_id: str, secret: str, field: str
):
    dialog = SettingsDialog(_cfg(tmp_path, client_id=client_id, secret=secret), first_run=True)
    qtbot.addWidget(dialog)
    dialog.resize(560, 320)
    dialog.show()
    assert dialog.start_button is not None
    dialog.start_button.setFocus()
    scrollbar = dialog.body_scroll.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum())

    dialog.accept()

    target = getattr(dialog, field)
    assert dialog.focusWidget() is target
    assert scrollbar.value() < scrollbar.maximum()
    assert dialog.isVisible()


def test_settings_secret_reveal_preserves_values_and_does_not_save(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)
    before = dialog.values()
    changed = []
    dialog.valuesChanged.connect(changed.append)

    dialog.reveal_secret_button.click()

    assert dialog.client_secret_edit.echoMode() == QLineEdit.EchoMode.Normal
    assert dialog.reveal_secret_button.text() == "Hide"
    assert dialog.reveal_secret_button.accessibleName() == "Hide Warcraft Logs Client Secret"
    assert not dialog.reveal_secret_button.autoDefault()
    assert dialog.start_button is not None and dialog.start_button.isDefault()
    assert dialog.values() == before
    assert not dialog._autosave_timer.isActive()
    assert not changed

    dialog.reveal_secret_button.click()
    assert dialog.client_secret_edit.echoMode() == QLineEdit.EchoMode.Password
    assert dialog.reveal_secret_button.text() == "Show"


def test_settings_secret_reveal_button_is_laid_out_in_secret_row(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    secret_row = dialog.client_secret_edit.parentWidget()
    assert secret_row is not None
    assert dialog.reveal_secret_button.parentWidget() is secret_row
    secret_layout = secret_row.layout()
    assert secret_layout is not None
    assert secret_layout.indexOf(dialog.reveal_secret_button) != -1
    assert secret_layout.itemAt(0).widget() is dialog.client_secret_edit
    assert not dialog.reveal_secret_button.isHidden()


def test_settings_secret_is_masked_after_hide_and_reopen(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.reveal_secret_button.click()
    dialog.hide()
    dialog.show()

    assert not dialog.reveal_secret_button.isChecked()
    assert dialog.client_secret_edit.echoMode() == QLineEdit.EchoMode.Password


def test_settings_secret_is_masked_and_disabled_during_update(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog.reveal_secret_button.click()
    dialog.set_update_in_progress(True)

    assert not dialog.reveal_secret_button.isEnabled()
    assert dialog.client_secret_edit.echoMode() == QLineEdit.EchoMode.Password

    dialog.set_update_in_progress(False)
    assert dialog.reveal_secret_button.isEnabled()
    assert not dialog.reveal_secret_button.isChecked()


def test_settings_secret_is_masked_when_window_deactivates(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog.reveal_secret_button.click()

    QApplication.sendEvent(dialog, QEvent(QEvent.Type.WindowDeactivate))

    assert not dialog.reveal_secret_button.isChecked()
    assert dialog.client_secret_edit.echoMode() == QLineEdit.EchoMode.Password
    assert "masked" in dialog.client_secret_edit.accessibleDescription()


def test_settings_invalid_autosave_does_not_steal_focus(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""))
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.screenshots_edit.setFocus()

    assert not dialog._emit_values_changed_if_valid()

    assert dialog.focusWidget() is dialog.screenshots_edit


def test_settings_test_wcl_focuses_missing_secret(qtbot, tmp_path: Path):
    dialog = SettingsDialog(
        _cfg(tmp_path, secret=""), credential_tester=lambda *_args: "OK"
    )
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.test_button.setFocus()

    dialog.test_button.click()

    assert dialog.focusWidget() is dialog.client_secret_edit
    assert not dialog._credential_test_in_progress


def test_settings_dialog_has_wow_lifecycle_checkbox_near_bottom(qtbot, tmp_path: Path):
    cfg = _cfg(tmp_path)
    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    checkbox = dialog.findChild(QCheckBox, "syncWithWow")

    assert checkbox is not None
    assert checkbox.text() == "Start and stop with WoW"
    assert checkbox.isChecked()
    checkbox.setChecked(True)
    assert dialog.values().sync_with_wow is True


def test_settings_dialog_orders_wcl_data_with_mplus_last(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    assert [
        dialog.raid_normal_check,
        dialog.raid_heroic_check,
        dialog.raid_mythic_check,
        dialog.mplus_check,
    ] == [
        dialog.raid_normal_check.parent().layout().itemAt(i).widget()
        for i in range(4)
    ]


def test_settings_dialog_rejects_all_wcl_data_disabled(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    for checkbox in (
        dialog.mplus_check,
        dialog.raid_normal_check,
        dialog.raid_heroic_check,
        dialog.raid_mythic_check,
    ):
        checkbox.blockSignals(True)
        checkbox.setChecked(False)
        checkbox.blockSignals(False)
    dialog.accept()

    assert not dialog.result()
    assert "at least one" in dialog.status_label.text()


def test_settings_dialog_rejects_missing_credentials(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""))
    qtbot.addWidget(dialog)

    dialog.accept()

    assert not dialog.result()
    assert "required" in dialog.status_label.text()


def test_first_run_dialog_explains_wcl_client_creation(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""), first_run=True)
    qtbot.addWidget(dialog)

    visible_text = "\n".join(
        label.text() for label in dialog.findChildren(type(dialog.status_label))
    )

    setup_help = dialog.wcl_example_button.parentWidget().toolTip()
    assert "http://localhost" in setup_help
    assert "Public Client" in setup_help
    assert "unchecked" in setup_help
    assert "Client ID" in visible_text
    assert "Client Secret" in visible_text


def test_wcl_setup_example_button_opens_local_screenshot_popup(
    qtbot, tmp_path: Path
):
    # M2: the example opens modeless (show, not exec) so the overlay stays
    # interactive; the pixmap is cached after the first load.
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""), first_run=True)
    qtbot.addWidget(dialog)

    dialog.wcl_example_button.click()

    popup = dialog._wcl_example_dialog
    assert popup is not None
    assert popup.isVisible()
    assert not popup.isModal()
    visible_text = "\n".join(
        label.text() for label in popup.findChildren(type(dialog.status_label))
    )
    image_labels = [
        label
        for label in popup.findChildren(type(dialog.status_label))
        if label.pixmap() is not None and not label.pixmap().isNull()
    ]

    assert popup.windowTitle() == "Warcraft Logs API client example"
    assert "http://localhost" in visible_text
    assert "Public Client" in visible_text
    assert "unchecked" in visible_text
    assert image_labels

    # Repeat opens reuse the dialog and the cached pixmap.
    dialog.wcl_example_button.click()
    assert dialog._wcl_example_dialog is popup
    assert popup.isVisible()
    popup.close()


def test_wcl_setup_example_button_sits_next_to_clients_link(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""), first_run=True)
    qtbot.addWidget(dialog)

    assert dialog.wcl_example_button.text() == "Show example"
    assert dialog.wcl_example_button.parent() is dialog.wcl_clients_link.parent()


def test_wcl_clients_link_visually_points_to_setup_example_button(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""), first_run=True)
    qtbot.addWidget(dialog)
    row = dialog.wcl_clients_link.parent()
    layout = row.layout()

    assert dialog.wcl_example_arrow.text() == "→"
    assert dialog.wcl_example_arrow.parent() is row
    assert [
        layout.itemAt(i).widget()
        for i in range(3)
    ] == [
        dialog.wcl_clients_link,
        dialog.wcl_example_arrow,
        dialog.wcl_example_button,
    ]


def test_wcl_clients_link_is_keyboard_focusable_and_activatable(
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
    tmp_path: Path,
):
    opened: list[str] = []
    monkeypatch.setattr(
        settings_mod.QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""), first_run=True)
    qtbot.addWidget(dialog)
    link = dialog.wcl_clients_link
    dialog.show()
    dialog._screenshots_warning_timer.stop()
    dialog._cancel_screenshots_validation_process()

    assert link.focusPolicy() == Qt.FocusPolicy.StrongFocus
    assert link.accessibleName() == "Open Warcraft Logs API clients"
    assert "Create Client" in link.accessibleDescription()

    dialog.client_id_edit.setFocus()
    qtbot.waitUntil(lambda: dialog.client_id_edit.hasFocus())
    unfocused_image = link.grab().toImage()
    link.setFocus()
    qtbot.waitUntil(link.hasFocus)
    focused_image = link.grab().toImage()

    assert focused_image != unfocused_image
    qtbot.keyClick(link, Qt.Key.Key_Return)

    assert opened == ["https://www.warcraftlogs.com/api/clients/"]
    dialog.close()


def test_wcl_setup_example_exposes_copyable_create_client_values(
    qtbot, tmp_path: Path, monkeypatch
):
    clipboard_text = ""

    class FakeClipboard:
        def setText(self, value: str) -> None:
            nonlocal clipboard_text
            clipboard_text = value

    monkeypatch.setattr(settings_mod.QApplication, "clipboard", lambda: FakeClipboard())
    dialog = SettingsDialog(_cfg(tmp_path, client_id="", secret=""), first_run=True)
    qtbot.addWidget(dialog)
    popup = dialog._build_wcl_setup_example_dialog()
    qtbot.addWidget(popup)

    app_name = popup.findChild(QLineEdit, "wclExampleApplicationName")
    redirect_url = popup.findChild(QLineEdit, "wclExampleRedirectUrl")
    public_client = popup.findChild(QCheckBox, "wclExamplePublicClientUnchecked")
    copy_app_name = popup.findChild(QPushButton, "copyWclExampleApplicationName")
    copy_redirect = popup.findChild(QPushButton, "copyWclExampleRedirectUrl")

    assert app_name is not None
    assert app_name.text() == "ApplicantScout"
    assert app_name.isReadOnly()
    assert redirect_url is not None
    assert redirect_url.text() == "http://localhost"
    assert redirect_url.isReadOnly()
    assert public_client is not None
    assert not public_client.isChecked()
    assert not public_client.isEnabled()
    assert copy_app_name is not None
    assert copy_redirect is not None
    assert app_name.accessibleName() == "WCL application name"
    assert "Application name" in app_name.accessibleDescription()
    assert redirect_url.accessibleName() == "WCL redirect URL"
    assert "Redirect URL" in redirect_url.accessibleDescription()
    assert public_client.accessibleName() == "WCL Public Client checkbox"
    assert "unchecked" in public_client.accessibleDescription().lower()
    assert copy_app_name.accessibleName() == "Copy WCL application name"
    assert "Application name" in copy_app_name.accessibleDescription()
    assert copy_redirect.accessibleName() == "Copy WCL redirect URL"
    assert "Redirect URL" in copy_redirect.accessibleDescription()

    copy_app_name.click()
    assert clipboard_text == "ApplicantScout"
    copy_redirect.click()
    assert clipboard_text == "http://localhost"


def test_settings_dialog_rejects_suspicious_screenshots_path(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    dialog.screenshots_edit.setText(str(tmp_path / "not-wow" / "Shots"))

    _wait_for_screenshots_warning(qtbot, dialog)
    assert "Screenshots folder warning" in dialog.status_label.text()
    assert "#ff6666" in dialog.status_label.styleSheet()

    dialog.accept()

    assert not dialog.result()
    assert "Screenshots folder warning" in dialog.status_label.text()


def test_settings_dialog_rejects_nested_screenshots_path(qtbot, tmp_path: Path):
    cfg = _cfg(tmp_path)
    nested = (
        cfg.screenshots_path.parent
        / "Interface"
        / "AddOns"
        / "SomeAddon"
        / "Screenshots"
    )
    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    dialog.screenshots_edit.setText(str(nested))

    _wait_for_screenshots_warning(qtbot, dialog)
    assert "Screenshots folder warning" in dialog.status_label.text()
    assert "#ff6666" in dialog.status_label.styleSheet()

    dialog.accept()

    assert not dialog.result()
    assert "Screenshots folder warning" in dialog.status_label.text()


def test_settings_dialog_defers_screenshots_health_check_on_text_change(
    qtbot, tmp_path: Path, monkeypatch
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=2000,
    )
    helper = tmp_path / "warning_probe.py"
    marker = tmp_path / "probe-path.txt"
    helper.write_text(
        "\n".join(
            (
                "import json",
                "from pathlib import Path",
                "import sys",
                "import tempfile",
                "path = sys.argv[1]",
                "marker = Path(sys.argv[2])",
                "token = sys.argv[3]",
                "marker.write_text(path, encoding='utf-8')",
                "result = Path(tempfile.gettempdir()) / f'applicant-scout-path-probe-{token}.json'",
                "result.write_text(json.dumps({'warning': 'Screenshots folder warning: slow path.'}), encoding='utf-8')",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_mod,
        "_screenshots_path_probe_program_args",
        lambda path, token: (sys.executable, [str(helper), path, str(marker), token]),
    )
    path = tmp_path / "sleeping-drive" / "Screenshots"

    dialog.screenshots_edit.setText(str(path))

    assert not marker.exists()
    qtbot.waitUntil(
        lambda: dialog.status_label.text()
        == "Screenshots folder warning: slow path.",
        timeout=2000,
    )
    assert marker.read_text(encoding="utf-8") == str(path)


def test_settings_dialog_defers_initial_screenshots_health_check(
    qtbot, tmp_path: Path, monkeypatch
):
    cfg = _cfg(tmp_path)
    cfg.screenshots_path = tmp_path / "sleeping-drive" / "Screenshots"
    helper = tmp_path / "initial_warning_probe.py"
    marker = tmp_path / "initial-probe-path.txt"
    helper.write_text(
        "\n".join(
            (
                "import json",
                "from pathlib import Path",
                "import sys",
                "import tempfile",
                "path = sys.argv[1]",
                "marker = Path(sys.argv[2])",
                "token = sys.argv[3]",
                "marker.write_text(path, encoding='utf-8')",
                "result = Path(tempfile.gettempdir()) / f'applicant-scout-path-probe-{token}.json'",
                "result.write_text(json.dumps({'warning': 'Screenshots folder warning: slow path.'}), encoding='utf-8')",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_mod,
        "_screenshots_path_probe_program_args",
        lambda path, token: (sys.executable, [str(helper), path, str(marker), token]),
    )

    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    assert not marker.exists()
    qtbot.waitUntil(
        lambda: dialog.status_label.text()
        == "Screenshots folder warning: slow path.",
        timeout=2000,
    )
    assert marker.read_text(encoding="utf-8") == str(cfg.screenshots_path)


def test_settings_dialog_reuses_one_path_probe_for_warning_and_autosave(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=1000,
    )
    path = tmp_path / "other" / "_retail_" / "Screenshots"
    helper = tmp_path / "successful_probe.py"
    calls_path = tmp_path / "successful-probe-calls.txt"
    helper.write_text(
        "\n".join(
            (
                "import json",
                "from pathlib import Path",
                "import sys",
                "import tempfile",
                "path = sys.argv[1]",
                "calls = Path(sys.argv[2])",
                "token = sys.argv[3]",
                "with calls.open('a', encoding='utf-8') as stream: stream.write(path + '\\n')",
                "result = Path(tempfile.gettempdir()) / f'applicant-scout-path-probe-{token}.json'",
                "result.write_text(json.dumps({'warning': None}), encoding='utf-8')",
            )
        ),
        encoding="utf-8",
    )
    saved: list[str] = []
    monkeypatch.setattr(
        settings_mod,
        "_screenshots_path_probe_program_args",
        lambda raw_path, token: (
            sys.executable,
            [str(helper), raw_path, str(calls_path), token],
        ),
    )
    dialog.valuesChanged.connect(lambda values: saved.append(values.screenshots_path))

    dialog.screenshots_edit.setText(str(path))
    assert not dialog.flush_pending_values()
    qtbot.waitUntil(lambda: bool(saved), timeout=2000)

    assert calls_path.read_text(encoding="utf-8").splitlines() == [str(path)]
    assert saved == [str(path)]


def test_settings_dialog_reselecting_same_path_triggers_retry(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=2000,
    )
    current_path = dialog.screenshots_edit.text().strip()
    helper = tmp_path / "same_path_probe.py"
    helper.write_text(
        "\n".join(
            (
                "import json",
                "from pathlib import Path",
                "import sys",
                "import tempfile",
                "token = sys.argv[2]",
                "result = Path(tempfile.gettempdir()) / f'applicant-scout-path-probe-{token}.json'",
                "result.write_text(json.dumps({'warning': None}), encoding='utf-8')",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_mod,
        "_screenshots_path_probe_program_args",
        lambda raw_path, token: (sys.executable, [str(helper), raw_path, token]),
    )
    monkeypatch.setattr(
        settings_mod.QFileDialog,
        "getExistingDirectory",
        lambda *_args, **_kwargs: current_path,
    )
    saved: list[str] = []
    dialog.valuesChanged.connect(lambda values: saved.append(values.screenshots_path))

    dialog._browse_screenshots()
    assert not dialog.flush_pending_values()
    qtbot.waitUntil(lambda: saved == [current_path], timeout=2000)


def test_settings_dialog_path_probes_supersede_stuck_same_volume_paths(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=10000,
    )
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    saved: list[str] = []

    def apply(values) -> None:
        saved.append(values.screenshots_path)
        dialog.report_values_apply_result(True)

    dialog.valuesChanged.connect(apply)
    first = tmp_path / "stuck-a" / "_retail_" / "Screenshots"
    second = tmp_path / "stuck-b" / "_retail_" / "Screenshots"
    valid = tmp_path / "valid" / "_retail_" / "Screenshots"

    try:
        dialog.screenshots_edit.setText(str(first))
        assert not dialog.flush_pending_values()
        qtbot.waitUntil(
            lambda: dialog._screenshots_validation_process is not None,
            timeout=10000,
        )
        first_process = dialog._screenshots_validation_process
        assert isinstance(first_process, FakeProbeProcess)

        dialog.screenshots_edit.setText(str(second))
        assert not dialog.flush_pending_values()
        qtbot.waitUntil(
            lambda: dialog._screenshots_validation_process is not None
            and dialog._screenshots_validation_process is not first_process,
            timeout=10000,
        )
        second_process = dialog._screenshots_validation_process
        assert isinstance(second_process, FakeProbeProcess)
        assert first_process.kill_calls == 1
        assert first_process.wait_for_finished_calls == [1000]

        assert saved == []
        assert not dialog.prepare_quit()

        dialog.screenshots_edit.setText(str(valid))
        assert not dialog.flush_pending_values()
        qtbot.waitUntil(
            lambda: dialog._screenshots_validation_process is not None
            and dialog._screenshots_validation_process is not second_process,
            timeout=10000,
        )
        third_process = dialog._screenshots_validation_process
        assert isinstance(third_process, FakeProbeProcess)
        assert second_process.kill_calls == 1
        assert second_process.wait_for_finished_calls == [1000]

        result_path = dialog._screenshots_validation_process_result_path
        assert result_path is not None
        result_path.write_text(json.dumps({"warning": None}), encoding="utf-8")
        dialog._finish_screenshots_validation_process(
            third_process,
            result_path,
            0,
            FakeProbeProcess.ExitStatus.NormalExit,
        )

        assert saved == [str(valid)]
        assert dialog._screenshots_validation_process is None
        assert dialog.current_screenshots_warning() is None
        assert dialog.prepare_quit()
        qtbot.wait(100)
        assert saved == [str(valid)]
    finally:
        dialog._cancel_screenshots_validation_process()


def test_unrelated_save_during_probe_does_not_restore_cleared_path(
    qtbot, tmp_path, monkeypatch
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    saved = []
    dialog.valuesChanged.connect(saved.append)
    dialog.screenshots_edit.clear()
    assert dialog.flush_pending_values()
    assert saved[-1].screenshots_path == ""

    pending_path = str(tmp_path / "new" / "_retail_" / "Screenshots")
    try:
        dialog.screenshots_edit.setText(pending_path)
        dialog.region_combo.setCurrentText("US")
        assert dialog.flush_pending_values()
        assert (saved[-1].region, saved[-1].screenshots_path) == ("US", "")
        assert not dialog.prepare_quit()
        dialog._finish_screenshots_validation(settings_mod._ScreenshotsValidationResult(
            dialog._screenshots_validation_generation, pending_path, None,
        ))
        assert saved[-1].screenshots_path == pending_path
        assert dialog.prepare_quit()
    finally:
        dialog._cancel_screenshots_validation_process()


def test_prepare_quit_waits_for_path_after_unrelated_autosave(qtbot, tmp_path, monkeypatch):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog._screenshots_warning_timer.stop()
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    recorded = []
    dialog.valuesChanged.connect(recorded.append)
    previous_path = dialog.screenshots_edit.text()
    pending_path = str(tmp_path / "new" / "_retail_" / "Screenshots")

    try:
        dialog.screenshots_edit.setText(pending_path)
        dialog.region_combo.setCurrentText("US")
        assert dialog.flush_pending_values()
        assert [(values.region, values.screenshots_path) for values in recorded] == [
            ("US", previous_path)
        ]
        assert dialog._screenshots_validation_process is not None

        assert not dialog.prepare_quit()
        assert dialog.status_label.text() == settings_mod.SCREENSHOTS_VALIDATION_PENDING_MESSAGE
        assert len(recorded) == 1

        dialog._finish_screenshots_validation(settings_mod._ScreenshotsValidationResult(
            dialog._screenshots_validation_generation, pending_path, None,
        ))
        assert recorded[-1].screenshots_path == pending_path
        assert dialog.prepare_quit()
        assert len(recorded) == 2
    finally:
        dialog._cancel_screenshots_validation_process()


@pytest.mark.parametrize("source", ["dialog", "tray"])
@pytest.mark.parametrize("autosaved", [False, True])
def test_update_waits_for_current_folder_then_retries(
    qtbot, tmp_path, monkeypatch, source, autosaved,
):
    from applicant_scout.__main__ import _flush_settings_before_update

    dialog = SettingsDialog(_cfg(tmp_path), check_updates=lambda: "offline fixture")
    qtbot.addWidget(dialog)
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    monkeypatch.setattr(dialog, "_start_async_action", lambda **_kwargs: None)
    dialog.set_update_available("v0.2.0")
    saved = []
    started = []
    dialog.valuesChanged.connect(lambda values: saved.append(values.screenshots_path))
    dialog.updateStarted.connect(lambda: started.append(True))

    def attempt():
        if source == "tray":
            return _flush_settings_before_update(dialog)
        dialog.update_button.click()
        return bool(started)

    try:
        old_path = dialog.screenshots_edit.text()
        old_generation = dialog._screenshots_validation_generation
        pending_path = str(tmp_path / "new" / "_retail_" / "Screenshots")
        dialog.screenshots_edit.setText(pending_path)
        dialog.sync_with_wow_check.toggle()
        if autosaved:
            assert dialog.flush_pending_values()
            assert saved == [old_path]
        assert not attempt()
        assert dialog.status_label.text() == settings_mod.SCREENSHOTS_VALIDATION_PENDING_MESSAGE
        dialog._finish_screenshots_validation(settings_mod._ScreenshotsValidationResult(
            old_generation, old_path, None,
        ))
        assert not attempt()
        dialog._finish_screenshots_validation(settings_mod._ScreenshotsValidationResult(
            dialog._screenshots_validation_generation, pending_path, None,
        ))
        assert saved == [old_path, pending_path]
        assert attempt()
    finally:
        dialog._cancel_screenshots_validation_process()


def test_settings_dialog_path_probe_timeout_is_determinate(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=10000,
    )
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    dialog._screenshots_validation_process_timeout.setInterval(50)
    seen: list[str] = []
    dialog.valuesChanged.connect(lambda values: seen.append(values.screenshots_path))

    try:
        pending = tmp_path / "offline" / "_retail_" / "Screenshots"
        dialog.screenshots_edit.setText(str(pending))
        assert not dialog.flush_pending_values()
        qtbot.waitUntil(
            lambda: dialog._screenshots_validation_process is not None,
            timeout=10000,
        )
        stuck = dialog._screenshots_validation_process
        assert isinstance(stuck, FakeProbeProcess)

        qtbot.waitUntil(
            lambda: dialog.status_label.text()
            == settings_mod.SCREENSHOTS_PATH_PROBE_TIMEOUT_WARNING,
            timeout=10000,
        )
        assert stuck.kill_calls == 1
        assert stuck.wait_for_finished_calls == [1000]
        assert dialog._screenshots_validation_process is None
        assert seen == []
        assert not dialog.prepare_quit()
    finally:
        dialog._cancel_screenshots_validation_process()


def test_settings_dialog_reject_kills_path_probe_and_removes_result(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=10000,
    )
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)

    dialog.screenshots_edit.setText(
        str(tmp_path / "offline" / "_retail_" / "Screenshots")
    )
    assert not dialog.flush_pending_values()
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_process is not None,
        timeout=10000,
    )
    stuck = dialog._screenshots_validation_process
    assert isinstance(stuck, FakeProbeProcess)
    result_path = dialog._screenshots_validation_process_result_path
    assert result_path is not None
    result_path.write_text("partial", encoding="utf-8")
    assert stuck.kill_calls == 0

    dialog.reject()

    assert stuck.kill_calls == 1
    assert stuck.wait_for_finished_calls == [1000]
    assert dialog._screenshots_validation_process is None
    assert not dialog._screenshots_validation_process_timeout.isActive()
    assert not result_path.exists()


def test_settings_dialog_reopen_resumes_cancelled_path_validation(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=10000,
    )
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    pending = tmp_path / "second" / "_retail_" / "Screenshots"
    (pending.parent / "Interface" / "AddOns").mkdir(parents=True)
    saved = []
    dialog.valuesChanged.connect(saved.append)
    dialog.show()
    dialog.screenshots_edit.setText(str(pending))
    assert not dialog.flush_pending_values()
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_process is not None,
        timeout=10000,
    )
    stuck = dialog._screenshots_validation_process
    assert isinstance(stuck, FakeProbeProcess)

    dialog.reject()
    assert dialog._screenshots_validation_process is None
    assert stuck.kill_calls == 1
    assert stuck.wait_for_finished_calls == [1000]
    dialog.show()

    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_process is not None,
        timeout=10000,
    )
    resumed = dialog._screenshots_validation_process
    assert isinstance(resumed, FakeProbeProcess)
    assert resumed is not stuck
    result_path = dialog._screenshots_validation_process_result_path
    assert result_path is not None
    result_path.write_text(json.dumps({"warning": None}), encoding="utf-8")
    dialog._finish_screenshots_validation_process(
        resumed,
        result_path,
        0,
        FakeProbeProcess.ExitStatus.NormalExit,
    )

    assert bool(saved)
    assert saved[-1].screenshots_path == str(pending)
    assert dialog.prepare_quit()


def test_destroyed_settings_dialog_does_not_run_queued_screen_update(qtbot, tmp_path):
    dialog = SettingsDialog(_cfg(tmp_path))

    with qtbot.captureExceptions() as errors:
        dialog._on_screen_topology_changed()
        shiboken6.delete(dialog)
        QApplication.processEvents()

    assert errors == []


def test_settings_dialog_destroy_cancels_active_path_probe(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=10000,
    )
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)

    dialog.screenshots_edit.setText(
        str(tmp_path / "offline" / "_retail_" / "Screenshots")
    )
    assert not dialog.flush_pending_values()
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_process is not None,
        timeout=10000,
    )
    stuck = dialog._screenshots_validation_process
    assert isinstance(stuck, FakeProbeProcess)

    dialog.deleteLater()
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_process is None,
        timeout=10000,
    )
    assert stuck.kill_calls == 1
    assert stuck.wait_for_finished_calls == [1000]


def test_settings_active_probe_dialog_garbage_collection_has_no_callbacks(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    dialog = SettingsDialog(_cfg(tmp_path))
    dialog._screenshots_warning_timer.stop()
    dialog._start_screenshots_validation_process(
        dialog._screenshots_validation_generation, dialog.screenshots_edit.text(),
    )
    process = dialog._screenshots_validation_process
    assert process is not None
    assert isinstance(process, FakeProbeProcess)
    assert process.waitForStarted(2000)
    assert process.wait_for_started_calls == [2000]
    result_path = dialog._screenshots_validation_process_result_path
    assert result_path is not None
    result_path.write_text("partial result", encoding="utf-8")
    dialog_ref = weakref.ref(dialog)
    process_ref = weakref.ref(process)
    del process, dialog
    with qtbot.captureExceptions() as errors:
        gc.collect()
        QApplication.processEvents()
        gc.collect()
    assert not errors
    assert dialog_ref() is None
    assert process_ref() is None
    assert not result_path.exists()


def test_async_action_result_ignores_deleted_dialog(qtbot, tmp_path: Path):
    started = threading.Event()
    release = threading.Event()

    def action() -> str:
        started.set()
        assert release.wait(5)
        return "Done"

    dialog = SettingsDialog(_cfg(tmp_path))
    completed: list[bool] = []
    dialog.updateCompleted.connect(lambda: completed.append(True))
    dialog._start_async_action(
        button=dialog.update_button,
        busy_text="Checking",
        error_prefix="Update failed",
        action=action,
    )
    try:
        assert started.wait(2)
        dialog.deleteLater()
        qtbot.waitUntil(lambda: not shiboken6.isValid(dialog), timeout=2000)
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        dispatcher = settings_mod._dialog_worker_dispatcher(app)
        with qtbot.waitSignal(dispatcher.actionFinished, timeout=2000):
            release.set()
        QApplication.processEvents()
        assert not completed
    finally:
        release.set()


def test_bounded_screenshots_path_probe_times_out_and_removes_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    seen_tokens: list[str] = []
    real_program_args = settings_mod._screenshots_path_probe_program_args

    def _capture_args(path: str, token: str):
        seen_tokens.append(token)
        return real_program_args(path, token)

    monkeypatch.setattr(
        settings_mod, "_screenshots_path_probe_program_args", _capture_args,
    )

    def _timeout_expired(program_args: list, **kwargs: object):
        token = seen_tokens[-1]
        settings_mod._screenshots_path_probe_result_path(token).write_text(
            "partial", encoding="utf-8"
        )
        raise settings_mod.subprocess.TimeoutExpired(
            cmd=program_args, timeout=kwargs.get("timeout", 0)
        )

    monkeypatch.setattr(settings_mod.subprocess, "run", _timeout_expired)

    warning = settings_mod.run_bounded_screenshots_path_probe(
        tmp_path / "offline" / "_retail_" / "Screenshots",
        timeout_ms=1000,
    )

    assert warning == settings_mod.SCREENSHOTS_PATH_PROBE_TIMEOUT_WARNING
    assert seen_tokens != []
    assert not settings_mod._screenshots_path_probe_result_path(
        seen_tokens[-1]
    ).exists()


def test_screenshots_path_probe_command_emits_strict_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    warning = "Screenshots folder warning: test."
    monkeypatch.setattr(
        path_probe_mod,
        "screenshots_path_health_warning",
        lambda _path: warning,
    )
    token = "a" * 32
    result_path = settings_mod._screenshots_path_probe_result_path(token)

    try:
        assert (
            settings_mod.run_screenshots_path_probe_command(str(tmp_path), token) == 0
        )

        assert json.loads(result_path.read_text(encoding="utf-8")) == {
            "warning": warning
        }
        assert capsys.readouterr().out == ""
    finally:
        result_path.unlink(missing_ok=True)


def test_screenshots_path_probe_command_rejects_invalid_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        path_probe_mod,
        "screenshots_path_health_warning",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("invalid token must fail before filesystem access")
        ),
    )

    assert settings_mod.run_screenshots_path_probe_command(str(tmp_path), "../x") == 2


def test_screenshots_path_probe_program_args_cover_source_and_frozen(
    monkeypatch: pytest.MonkeyPatch,
):
    executable = r"C:\ApplicantScout\ApplicantScout.exe"
    monkeypatch.setattr(settings_mod.sys, "executable", executable)
    monkeypatch.delattr(settings_mod.sys, "frozen", raising=False)

    assert settings_mod._screenshots_path_probe_program_args("D:\\Shots", "a" * 32) == (
        executable,
        [
            "-m",
            "applicant_scout.screenshots_path_probe",
            settings_mod.SCREENSHOTS_PATH_PROBE_ARG,
            "D:\\Shots",
            "a" * 32,
        ],
    )

    monkeypatch.setattr(settings_mod.sys, "frozen", True, raising=False)
    assert settings_mod._screenshots_path_probe_program_args("D:\\Shots", "b" * 32) == (
        executable,
        [settings_mod.SCREENSHOTS_PATH_PROBE_ARG, "D:\\Shots", "b" * 32],
    )


def test_settings_dialog_slow_path_probe_keeps_gui_responsive_real_process(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # Real-process integration: covers the actual QProcess spawn/kill path
    # while the fake-based siblings above assert kill/timeout semantics
    # deterministically.
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog._screenshots_validation_ready_generation
        == dialog._screenshots_validation_generation,
        timeout=10000,
    )
    path = tmp_path / "sleeping-drive" / "_retail_" / "Screenshots"
    helper = tmp_path / "responsive_probe.py"
    marker = tmp_path / "responsive-probe.started"
    helper.write_text(
        "\n".join(
            (
                "from pathlib import Path",
                "import sys",
                "import time",
                "Path(sys.argv[2]).write_text('started', encoding='utf-8')",
                "time.sleep(30)",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_mod,
        "_screenshots_path_probe_program_args",
        lambda raw_path, token: (
            sys.executable,
            [str(helper), raw_path, str(marker), token],
        ),
    )
    gui_ticks: list[bool] = []
    try:
        dialog.screenshots_edit.setText(str(path))
        assert not dialog.flush_pending_values()
        qtbot.waitUntil(marker.exists, timeout=10000)

        settings_mod.QTimer.singleShot(0, lambda: gui_ticks.append(True))
        qtbot.waitUntil(lambda: gui_ticks == [True], timeout=10000)
    finally:
        dialog._cancel_screenshots_validation_process()


def test_settings_dialog_does_not_emit_values_changed_for_suspicious_screenshots_path(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(seen.append)

    dialog.screenshots_edit.setText(str(tmp_path / "not-wow" / "Shots"))

    assert not dialog.flush_pending_values()
    assert seen == []
    _wait_for_screenshots_warning(qtbot, dialog)
    assert "Screenshots folder warning" in dialog.status_label.text()


def test_settings_dialog_does_not_emit_values_changed_for_nested_screenshots_path(
    qtbot, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    nested = (
        cfg.screenshots_path.parent
        / "Interface"
        / "AddOns"
        / "SomeAddon"
        / "Screenshots"
    )
    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(seen.append)

    dialog.screenshots_edit.setText(str(nested))

    assert not dialog.flush_pending_values()
    assert seen == []
    _wait_for_screenshots_warning(qtbot, dialog)
    assert "Screenshots folder warning" in dialog.status_label.text()


def test_settings_dialog_suggests_wow_screenshots_folder_from_chatlog_path(
    qtbot, tmp_path: Path
):
    root = tmp_path / "World of Warcraft" / "_retail_"
    (root / "Interface" / "AddOns").mkdir(parents=True)
    cfg = _cfg(tmp_path)
    cfg.screenshots_path = None
    cfg.chatlog_path = root / "Logs" / "WoWChatLog.txt"

    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    assert dialog.values().screenshots_path == str(root / "Screenshots")
    assert dialog.screenshots_edit.placeholderText().startswith("Example:")
    assert dialog.screenshots_edit.toolTip()
    assert any(
        label.text() == "Screenshots"
        for label in dialog.findChildren(type(dialog.status_label))
    )


def test_settings_dialog_finds_common_wow_screenshots_folder(
    qtbot, tmp_path: Path, monkeypatch
):
    root = tmp_path / "Common" / "World of Warcraft" / "_retail_"
    (root / "WTF").mkdir(parents=True)
    cfg = _cfg(tmp_path)
    cfg.screenshots_path = None
    cfg.chatlog_path = tmp_path / "missing" / "Logs" / "WoWChatLog.txt"
    monkeypatch.setattr(settings_mod, "COMMON_WOW_RETAIL_ROOTS", (root,))

    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    assert dialog.values().screenshots_path == str(root / "Screenshots")


def test_settings_dialog_runs_action_callbacks(qtbot, tmp_path: Path):
    calls: list[str] = []
    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=lambda *_args: calls.append("test") or "credentials ok",
        open_logs=lambda: calls.append("logs") or "logs opened",
        clear_cache=lambda: calls.append("cache") or "cache cleared",
        check_updates=lambda: calls.append("updates") or "up to date",
    )
    qtbot.addWidget(dialog)

    dialog.test_button.click()
    qtbot.waitUntil(lambda: dialog.status_label.text() == "credentials ok")
    assert dialog.status_label.text() == "credentials ok"
    dialog.logs_action.trigger()
    dialog.cache_action.trigger()
    qtbot.waitUntil(lambda: dialog.status_label.text() == "cache cleared")
    dialog.set_update_available("v0.2.0")
    dialog.update_button.click()
    qtbot.waitUntil(lambda: dialog.status_label.text() == "up to date")

    assert dialog.update_button.text() == ""
    assert calls == ["test", "logs", "cache", "updates"]
    assert dialog.status_label.text() == "up to date"


def test_normal_settings_uses_actions_menu_and_tray_close(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    title_bar = dialog.findChild(QWidget, "settingsTitleBar")
    title_label = dialog.findChild(QLabel, "settingsTitle")
    close_button = dialog.findChild(QToolButton, "settingsClose")
    footer = dialog.findChild(QWidget, "settingsFooter")
    test_button = dialog.findChild(QPushButton, "testWcl")
    update_button = dialog.findChild(QToolButton, "installUpdate")
    support_button = dialog.findChild(QToolButton, "supportApplicantScout")
    more_button = dialog.findChild(QToolButton, "settingsMoreActions")
    assert title_bar is not None
    assert title_label is not None
    assert close_button is not None
    assert footer is not None
    assert test_button is not None
    assert update_button is not None
    assert support_button is not None
    assert more_button is not None
    assert title_label.text() == dialog.windowTitle()
    assert close_button.text() == "×"
    assert close_button.accessibleName() == "Hide settings to tray"
    assert close_button.accessibleDescription() == (
        "Hide ApplicantScout settings to tray."
    )
    assert test_button.text() == "Test WCL"
    assert update_button.text() == ""
    assert not update_button.icon().isNull()
    assert update_button.accessibleName() == "Install ApplicantScout update"
    assert update_button.accessibleDescription() == (
        "Install available ApplicantScout update."
    )
    assert update_button.isHidden()
    assert update_button.width() == 30
    assert update_button.height() == 26
    assert "#installUpdate" in dialog.styleSheet()
    assert support_button.text() == "♡"
    assert support_button.accessibleName() == "Support ApplicantScout"
    assert "Ko-fi" in support_button.accessibleDescription()
    assert "ko-fi" in support_button.toolTip().lower()
    assert support_button.width() == 26
    assert support_button.height() == 24
    assert "#supportApplicantScout" in dialog.styleSheet()
    assert "#ff7b88" in dialog.styleSheet()
    assert more_button.text() == "More"
    assert more_button.accessibleName() == "More settings actions"
    assert "Open logs" in more_button.accessibleDescription()
    assert update_button.parent() is title_bar
    assert footer.layout().itemAt(0).widget() is support_button
    assert test_button.parent() is footer
    assert support_button.parent() is footer
    assert more_button.parent() is footer
    assert dialog.status_label.parent() is footer
    assert more_button.menu() is not None
    assert [
        action.objectName()
        for action in more_button.menu().actions()
        if isinstance(action, QAction) and not action.isSeparator()
    ] == ["openLogs", "viewChangelog", "clearCache", "quitApplicantScout"]
    assert [
        action.text()
        for action in more_button.menu().actions()
        if isinstance(action, QAction) and not action.isSeparator()
    ] == ["Open logs", "View changelog", "Reset cached data", "Quit ApplicantScout"]
    action_help = {
        action.objectName(): (action.toolTip(), action.statusTip(), action.whatsThis())
        for action in more_button.menu().actions()
        if isinstance(action, QAction) and not action.isSeparator()
    }
    assert "log" in action_help["openLogs"][0].lower()
    assert "changelog" in action_help["viewChangelog"][1].lower()
    assert "cache" in action_help["clearCache"][2].lower()
    assert "quit" in action_help["quitApplicantScout"][0].lower()
    assert any(action.isSeparator() for action in more_button.menu().actions())
    assert dialog.findChild(QPushButton, "hideToTray") is None
    assert dialog.findChild(QPushButton, "quitApplicantScout") is None
    assert dialog.findChild(QDialogButtonBox) is None


def test_settings_dialog_form_controls_have_accessibility_metadata(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    assert dialog.client_id_edit.accessibleName() == "Warcraft Logs Client ID"
    assert "API client" in dialog.client_id_edit.accessibleDescription()
    assert dialog.client_secret_edit.accessibleName() == "Warcraft Logs Client Secret"
    assert "secret" in dialog.client_secret_edit.accessibleDescription().lower()
    assert dialog.region_combo.accessibleName() == "Warcraft Logs fallback region"
    assert "character realm" in dialog.region_combo.accessibleDescription()
    assert dialog.screenshots_edit.accessibleName() == "WoW Screenshots folder"
    assert "_retail_" in dialog.screenshots_edit.accessibleDescription()
    assert dialog.browse_button.accessibleName() == "Browse WoW Screenshots folder"
    assert "Screenshots" in dialog.browse_button.accessibleDescription()
    assert dialog.raid_normal_check.accessibleName() == "Fetch Normal raid data"
    assert "Normal raid parses" in dialog.raid_normal_check.accessibleDescription()
    assert dialog.raid_heroic_check.accessibleName() == "Fetch Heroic raid data"
    assert dialog.raid_mythic_check.accessibleName() == "Fetch Mythic raid data"
    assert dialog.mplus_check.accessibleName() == "Fetch Mythic Plus data"
    assert "Mythic+" in dialog.mplus_check.accessibleDescription()
    assert dialog.sync_with_wow_check.accessibleName() == "Synchronize with WoW"
    assert "WoW starts" in dialog.sync_with_wow_check.accessibleDescription()
    assert dialog.test_button.accessibleName() == "Test Warcraft Logs credentials"
    assert "Validate" in dialog.test_button.accessibleDescription()
    assert dialog.more_actions_button.accessibleName() == "More settings actions"
    assert "reset cached data" in dialog.more_actions_button.accessibleDescription().lower()
    assert dialog.wcl_example_button.accessibleName() == "Show WCL setup example"
    assert "Create Client" in dialog.wcl_example_button.accessibleDescription()
    assert dialog.start_button is not None
    assert dialog.start_button.accessibleName() == "Start ApplicantScout companion"
    assert dialog.start_button.isDefault()
    assert dialog.setup_quit_button is not None
    assert dialog.setup_quit_button.accessibleName() == "Quit ApplicantScout setup"


def test_settings_dialog_uses_wow_native_sections_and_focus_treatment(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    assert dialog.objectName() == "applicantScoutSettings"
    assert dialog.findChild(QWidget, "settingsHero") is not None
    assert dialog.findChild(QWidget, "warcraftLogsSection") is not None
    assert dialog.findChild(QWidget, "scoutingSection") is not None
    section_titles = {
        label.text()
        for label in dialog.findChildren(QLabel, "settingsSectionTitle")
    }
    assert section_titles == {"WARCRAFT LOGS", "SCOUTING"}
    stylesheet = dialog.styleSheet()
    assert "#warcraftLogsSection" in stylesheet
    assert "#scoutingSection" in stylesheet
    assert "#startCompanion" in stylesheet
    assert "#e5cc80" in stylesheet
    assert ":focus" in stylesheet


@pytest.mark.real_display
def test_first_run_settings_scroll_when_available_height_is_small(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)
    dialog.resize(560, 500)
    dialog.show()

    qtbot.waitUntil(lambda: dialog.body_scroll.verticalScrollBar().maximum() > 0)

    assert dialog.size().width() == 560
    assert dialog.height() == 500
    assert dialog.body_scroll.horizontalScrollBar().maximum() == 0
    assert dialog.start_button is not None
    assert dialog.start_button.parent() is not None


def test_settings_runtime_clamp_bounds_oversized_dialog_to_available_screen(
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
    tmp_path: Path,
):
    class _Screen:
        @staticmethod
        def availableGeometry() -> QRect:
            return QRect(100, 50, 800, 600)

        @staticmethod
        def geometry() -> QRect:
            return QRect(100, 50, 800, 600)

    screen = _Screen()
    monkeypatch.setattr(settings_mod.QApplication, "screens", lambda: [screen])
    monkeypatch.setattr(settings_mod.QApplication, "primaryScreen", lambda: screen)
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)
    dialog.setGeometry(0, 0, 700, 900)

    dialog._clamp_runtime_geometry()

    assert dialog.geometry() == QRect(100, 50, 700, 600)


def test_settings_status_exposes_semantic_state_and_message(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    assert dialog.status_label.accessibleName() == "Settings status"
    assert dialog.status_label.property("statusState") == "idle"
    assert dialog.status_label.isHidden()

    dialog.set_status("Saved.")

    assert dialog.status_label.property("statusState") == "success"
    assert dialog.status_label.accessibleDescription() == "Saved."
    assert not dialog.status_label.isHidden()

    dialog.set_status("Fix the invalid value.", error=True)

    assert dialog.status_label.property("statusState") == "error"
    assert dialog.status_label.accessibleDescription() == "Fix the invalid value."

    dialog.set_status("Checking Screenshots folder...", warning=True)

    assert dialog.status_label.property("statusState") == "warning"

    dialog.set_status("Saving...", busy=True)

    assert dialog.status_label.property("statusState") == "busy"
    assert dialog.status_label.accessibleDescription() == "Saving..."


def test_settings_dialog_changelog_action_emits_request(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    received: list[bool] = []
    dialog.changelogRequested.connect(lambda: received.append(True))

    dialog.changelog_action.trigger()

    assert received == [True]


def test_settings_dialog_more_quit_action_requests_full_quit(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))

    dialog.quit_action.trigger()

    assert quit_requested == [True]


def test_settings_dialog_more_quit_action_flushes_pending_values_before_quit(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    seen: list[tuple[str, str]] = []
    dialog.valuesChanged.connect(lambda values: seen.append(("saved", values.wcl_client_id)))
    dialog.quitRequested.connect(lambda: seen.append(("quit", "")))

    dialog.client_id_edit.setText("new-client")
    assert dialog._autosave_timer.isActive()
    dialog.quit_action.trigger()

    assert seen == [("saved", "new-client"), ("quit", "")]


def test_settings_dialog_more_quit_action_blocks_when_pending_values_are_invalid(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))

    dialog.client_id_edit.setText("")
    assert dialog._autosave_timer.isActive()
    dialog.quit_action.trigger()

    assert quit_requested == []
    assert "client id" in dialog.status_label.text().lower()
    assert "#ff6666" in dialog.status_label.styleSheet()


def test_settings_dialog_more_quit_action_blocks_during_update(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.set_update_in_progress(True)

    dialog.quit_action.trigger()

    assert quit_requested == []
    assert "update is installing" in dialog.status_label.text().lower()
    assert "#ff6666" in dialog.status_label.styleSheet()


def test_settings_dialog_more_quit_action_blocks_during_wcl_test(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()

    def tester(*_args) -> str:
        tester_entered.set()
        if not release_tester.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("credential test timed out")
        return "credentials ok"

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    fallback = _fallback_release(release_tester)

    try:
        dialog.test_button.click()
        assert tester_entered.wait(1)

        dialog.quit_action.trigger()

        assert quit_requested == []
        assert "credential test" in dialog.status_label.text().lower()
        assert "#ff6666" in dialog.status_label.styleSheet()

        release_tester.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "credentials ok")
    finally:
        release_tester.set()
        fallback.cancel()


def test_settings_dialog_status_supports_warning_style(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    dialog.set_status("Pending validation.", warning=True)

    assert "#e5cc80" in dialog.status_label.styleSheet()

    dialog.set_status("Hard failure.", error=True, warning=True)

    assert "#ff6666" in dialog.status_label.styleSheet()


def test_release_notes_dialog_renders_markdown_changelog(qtbot):
    dialog = ReleaseNotesDialog(
        "# ApplicantScout Companion 0.5.0\n\n- Fixed updater shutdown guard."
    )
    qtbot.addWidget(dialog)

    browser = dialog.findChild(QTextBrowser, "releaseNotesText")

    assert dialog.windowTitle() == "ApplicantScout Changelog"
    assert browser is not None
    assert "Fixed updater shutdown guard." in browser.toPlainText()


def test_settings_dialog_support_button_opens_kofi_link(
    monkeypatch: pytest.MonkeyPatch, qtbot, tmp_path: Path
):
    opened: list[str] = []
    monkeypatch.setattr(
        settings_mod.QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    dialog.support_button.click()

    assert opened == ["https://ko-fi.com/antrakt92"]


def test_settings_dialog_support_button_surfaces_open_failure(
    monkeypatch: pytest.MonkeyPatch, qtbot, tmp_path: Path
):
    monkeypatch.setattr(
        settings_mod.QDesktopServices,
        "openUrl",
        lambda _url: False,
    )
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    dialog.support_button.click()

    assert "support link" in dialog.status_label.text()
    assert "#ff6666" in dialog.status_label.styleSheet()


def test_settings_dialog_shows_blue_update_icon_only_when_update_available(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    update_button = dialog.findChild(QToolButton, "installUpdate")

    assert update_button is not None
    assert update_button.isHidden()

    dialog.set_update_available("v0.2.0")

    assert not update_button.isHidden()
    assert "v0.2.0" in update_button.toolTip()
    assert "v0.2.0" in update_button.accessibleDescription()
    assert not update_button.icon().isNull()

    dialog.set_update_available(None)

    assert update_button.isHidden()
    assert update_button.accessibleDescription() == (
        "Install available ApplicantScout update."
    )


def test_settings_dialog_keeps_update_icon_visible_after_update_failure(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    qtbot.addWidget(dialog)
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    qtbot.waitUntil(lambda: "offline" in dialog.status_label.text(), timeout=1000)
    assert not dialog.update_button.isHidden()
    assert "v0.2.0" in dialog.update_button.toolTip()
    assert "#ff6666" in dialog.status_label.styleSheet()


def test_settings_dialog_disables_editable_settings_during_update(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)

    dialog.set_update_in_progress(True)

    assert not dialog.client_id_edit.isEnabled()
    assert not dialog.client_secret_edit.isEnabled()
    assert not dialog.region_combo.isEnabled()
    assert not dialog.screenshots_edit.isEnabled()
    assert not dialog.test_button.isEnabled()
    assert not dialog.more_actions_button.isEnabled()
    assert not dialog.wcl_clients_link.isEnabled()
    assert not dialog.support_button.isEnabled()
    assert not dialog.close_button.isEnabled()
    assert not dialog.cache_action.isEnabled()
    assert dialog.update_button.accessibleDescription() == (
        "Installing ApplicantScout update..."
    )


def test_settings_dialog_cache_reset_flushes_pending_values_before_starting(
    qtbot, tmp_path: Path
):
    calls: list[str] = []
    dialog = SettingsDialog(
        _cfg(tmp_path),
        clear_cache=lambda: calls.append("cache") or "Cache cleared.",
    )
    qtbot.addWidget(dialog)

    dialog.client_id_edit.setText("")
    assert dialog._autosave_timer.isActive()
    dialog.cache_action.trigger()

    assert calls == []
    assert "client id" in dialog.status_label.text().lower()
    assert dialog.cache_action.isEnabled()


def test_settings_dialog_cache_reset_waits_for_wcl_test_to_finish(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()
    cache_calls: list[str] = []

    def tester(*_args) -> str:
        tester_entered.set()
        if not release_tester.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("credential test timed out")
        return "credentials ok"

    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=tester,
        clear_cache=lambda: cache_calls.append("cache") or "Cache cleared.",
    )
    qtbot.addWidget(dialog)
    fallback = _fallback_release(release_tester)

    try:
        dialog.test_button.click()
        assert tester_entered.wait(1)

        dialog.cache_action.trigger()

        assert cache_calls == []
        assert "settings action" in dialog.status_label.text().lower()

        release_tester.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "credentials ok")
    finally:
        release_tester.set()
        fallback.cancel()


def test_settings_dialog_update_waits_for_wcl_test_to_finish(qtbot, tmp_path: Path):
    tester_entered = threading.Event()
    release_tester = threading.Event()
    update_calls: list[str] = []
    started: list[bool] = []

    def tester(*_args) -> str:
        tester_entered.set()
        if not release_tester.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("credential test timed out")
        return "credentials ok"

    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=tester,
        check_updates=lambda: update_calls.append("update") or "up to date",
    )
    qtbot.addWidget(dialog)
    dialog.updateStarted.connect(lambda: started.append(True))
    dialog.set_update_available("v0.2.0")
    fallback = _fallback_release(release_tester)

    try:
        dialog.test_button.click()
        assert tester_entered.wait(1)

        dialog.update_button.click()

        assert update_calls == []
        assert started == []
        assert "credential test" in dialog.status_label.text().lower()

        release_tester.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "credentials ok")
    finally:
        release_tester.set()
        fallback.cancel()


def test_settings_dialog_cache_reset_runs_async_and_blocks_settings_until_finished(
    qtbot, tmp_path: Path
):
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def clear_cache() -> str:
        calls.append("cache")
        entered.set()
        if not release.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("cache test timed out")
        return "Cache cleared."

    dialog = SettingsDialog(_cfg(tmp_path), clear_cache=clear_cache)
    qtbot.addWidget(dialog)
    fallback = _fallback_release(release)

    try:
        dialog.cache_action.trigger()
        assert entered.wait(1)
        assert calls == ["cache"]
        assert dialog.status_label.text() == "Resetting cached data..."
        assert not dialog.cache_action.isEnabled()
        assert not dialog.client_id_edit.isEnabled()
        assert not dialog.more_actions_button.isEnabled()
        assert not dialog.update_button.isEnabled()

        dialog.cache_action.trigger()
        qtbot.wait(50)
        assert calls == ["cache"]

        release.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "Cache cleared.")
        assert dialog.cache_action.isEnabled()
        assert dialog.client_id_edit.isEnabled()
        assert dialog.more_actions_button.isEnabled()
        assert dialog.update_button.isEnabled()
    finally:
        release.set()
        fallback.cancel()


def test_settings_dialog_cache_reset_surfaces_async_error_and_restores_controls(
    qtbot, tmp_path: Path
):
    entered = threading.Event()
    release = threading.Event()

    def clear_cache() -> str:
        entered.set()
        if not release.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("cache test timed out")
        raise RuntimeError("locked")

    dialog = SettingsDialog(_cfg(tmp_path), clear_cache=clear_cache)
    qtbot.addWidget(dialog)
    fallback = _fallback_release(release)

    try:
        dialog.cache_action.trigger()
        assert entered.wait(1)
        assert dialog.status_label.text() == "Resetting cached data..."
        assert not dialog.cache_action.isEnabled()

        release.set()
        qtbot.waitUntil(lambda: "locked" in dialog.status_label.text())
        assert dialog.status_label.text() == "Could not clear cache: locked"
        assert "#ff6666" in dialog.status_label.styleSheet()
        assert dialog.cache_action.isEnabled()
        assert dialog.client_id_edit.isEnabled()
    finally:
        release.set()
        fallback.cancel()


def test_settings_dialog_cache_reset_update_overlap_keeps_action_state_consistent(
    qtbot, tmp_path: Path
):
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def clear_cache() -> str:
        entered.set()
        if not release.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("cache test timed out")
        returned.set()
        return "Cache cleared."

    dialog = SettingsDialog(_cfg(tmp_path), clear_cache=clear_cache)
    qtbot.addWidget(dialog)
    fallback = _fallback_release(release)

    try:
        dialog.cache_action.trigger()
        assert entered.wait(1)
        dialog.set_update_in_progress(True)
        assert not dialog.cache_action.isEnabled()
        assert not dialog.more_actions_button.isEnabled()

        release.set()
        assert returned.wait(1)
        qtbot.wait(100)
        assert not dialog.cache_action.isEnabled()
        assert "Cache cleared" not in dialog.status_label.text()

        dialog.set_update_in_progress(False)
        qtbot.waitUntil(lambda: dialog.cache_action.isEnabled())
        assert dialog.more_actions_button.isEnabled()
    finally:
        release.set()
        fallback.cancel()


def test_settings_dialog_suppresses_pending_values_while_update_in_progress(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog._autosave_timer.setInterval(5000)
    seen: list[str] = []
    dialog.valuesChanged.connect(lambda values: seen.append(values.wcl_client_id))

    dialog.client_id_edit.setText("new-client")
    assert dialog._autosave_timer.isActive()
    dialog.set_update_in_progress(True)

    assert not dialog.flush_pending_values()
    assert seen == []


def test_settings_dialog_emits_update_lifecycle_for_failure(qtbot, tmp_path: Path):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    qtbot.addWidget(dialog)
    seen: list[tuple[str, bool | None]] = []
    dialog.updateStarted.connect(lambda: seen.append(("started", None)))
    dialog.updateFinished.connect(lambda error: seen.append(("finished", error)))
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    qtbot.waitUntil(lambda: len(seen) == 2, timeout=1000)
    assert seen == [("started", None), ("finished", True)]


def test_settings_dialog_restores_wcl_action_when_worker_cannot_start(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    class _StartFailThread:
        def __init__(self, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("thread start failed")

    monkeypatch.setattr(settings_mod.threading, "Thread", _StartFailThread)
    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=lambda *_args: "credentials ok",
    )
    qtbot.addWidget(dialog)

    dialog.test_button.click()

    assert dialog.test_button.isEnabled()
    assert not dialog._credential_test_in_progress
    assert dialog.status_label.text() == "WCL test failed: thread start failed"


def test_settings_dialog_restores_cache_action_when_worker_cannot_start(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    class _StartFailThread:
        def __init__(self, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("thread start failed")

    monkeypatch.setattr(settings_mod.threading, "Thread", _StartFailThread)
    dialog = SettingsDialog(
        _cfg(tmp_path),
        clear_cache=lambda: "Cache cleared.",
    )
    qtbot.addWidget(dialog)

    dialog.cache_action.trigger()

    assert dialog.cache_action.isEnabled()
    assert dialog.client_id_edit.isEnabled()
    assert not dialog._cache_action_in_progress
    assert dialog.status_label.text() == "Could not clear cache: thread start failed"


def test_settings_dialog_finishes_update_when_worker_cannot_start(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    class _StartFailThread:
        def __init__(self, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("thread start failed")

    monkeypatch.setattr(settings_mod.threading, "Thread", _StartFailThread)
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: "up to date",
    )
    qtbot.addWidget(dialog)
    finished: list[bool] = []
    dialog.updateFinished.connect(finished.append)
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    assert finished == [True]
    assert dialog.update_button.isEnabled()
    assert dialog.status_label.text() == "Update failed: thread start failed"


def test_settings_update_flushes_pending_values_before_update_start(
    qtbot,
    tmp_path: Path,
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: SettingsUpdateResult(
            "Installing update.",
            installer_handoff=True,
        ),
    )
    qtbot.addWidget(dialog)
    dialog._autosave_timer.setInterval(5000)
    seen: list[tuple[str, str]] = []
    dialog.valuesChanged.connect(
        lambda values: seen.append(("saved", values.wcl_client_id))
    )
    dialog.updateStarted.connect(lambda: seen.append(("started", "")))
    dialog.set_update_available("v0.2.0")

    dialog.client_id_edit.setText("new-client")
    assert dialog._autosave_timer.isActive()
    dialog.update_button.click()

    qtbot.waitUntil(
        lambda: any(kind == "started" for kind, _value in seen),
        timeout=1000,
    )
    assert seen[:2] == [("saved", "new-client"), ("started", "")]
    assert not dialog._autosave_timer.isActive()


def test_settings_update_started_signal_fires_before_update_action(qtbot, tmp_path: Path):
    seen: list[str] = []
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: seen.append("action") or "Installing update.",
    )
    qtbot.addWidget(dialog)
    dialog.updateStarted.connect(lambda: seen.append("started"))
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    qtbot.waitUntil(lambda: "action" in seen, timeout=1000)
    assert seen[:2] == ["started", "action"]


def test_settings_update_aborts_when_pending_values_apply_fails(
    qtbot,
    tmp_path: Path,
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: SettingsUpdateResult(
            "Installing update.",
            installer_handoff=True,
        ),
    )
    qtbot.addWidget(dialog)
    dialog._autosave_timer.setInterval(5000)
    seen: list[str] = []

    def reject_apply(_values) -> None:
        seen.append("saved")
        dialog.report_values_apply_result(False)

    dialog.valuesChanged.connect(reject_apply)
    dialog.updateStarted.connect(lambda: seen.append("started"))
    dialog.set_update_available("v0.2.0")

    dialog.client_id_edit.setText("new-client")
    assert dialog._autosave_timer.isActive()
    dialog.update_button.click()

    assert seen == ["saved"]
    assert not dialog._autosave_timer.isActive()


def test_settings_update_aborts_after_immediate_values_apply_failure(
    qtbot,
    tmp_path: Path,
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: "Installing update.",
    )
    qtbot.addWidget(dialog)
    seen: list[str] = []
    dialog.updateStarted.connect(lambda: seen.append("started"))
    dialog.set_update_available("v0.2.0")
    dialog.report_values_apply_result(False)

    dialog.update_button.click()

    assert seen == []


def test_settings_update_aborts_when_pending_values_are_invalid(qtbot, tmp_path: Path):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: "Installing update.",
    )
    qtbot.addWidget(dialog)
    dialog._autosave_timer.setInterval(5000)
    seen: list[str] = []
    dialog.valuesChanged.connect(lambda _values: seen.append("saved"))
    dialog.updateStarted.connect(lambda: seen.append("started"))
    dialog.set_update_available("v0.2.0")

    dialog.client_id_edit.setText("")
    assert dialog._autosave_timer.isActive()
    dialog.update_button.click()

    assert seen == []
    assert dialog._autosave_timer.isActive() is False
    assert "required" in dialog.status_label.text()


def test_settings_dialog_keeps_update_blocked_after_installer_handoff(
    qtbot, tmp_path: Path
):
    launch = object()
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: SettingsUpdateResult(
            "Installing update.",
            installer_handoff=True,
            installer_launch=launch,
        ),
    )
    qtbot.addWidget(dialog)
    finished: list[bool] = []
    completed: list[None] = []
    handoffs: list[tuple[str, object]] = []
    dialog.updateFinished.connect(lambda error: finished.append(error))
    dialog.updateCompleted.connect(lambda: completed.append(None))
    dialog.updateHandoffStarted.connect(
        lambda message, installer_launch: handoffs.append((message, installer_launch))
    )
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    qtbot.waitUntil(
        lambda: dialog.status_label.text() == "Installing update.",
        timeout=1000,
    )
    assert finished == []
    assert completed == []
    assert handoffs == [("Installing update.", launch)]
    assert not dialog.update_button.isHidden()
    assert not dialog.update_button.isEnabled()
    assert dialog.update_button.accessibleDescription() == (
        "Installing ApplicantScout update..."
    )


def test_settings_dialog_does_not_emit_handoff_signal_without_installer_handoff(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: "ApplicantScout Companion is up to date.",
    )
    qtbot.addWidget(dialog)
    handoffs: list[tuple[str, object]] = []
    completed: list[None] = []
    dialog.updateHandoffStarted.connect(
        lambda message, installer_launch: handoffs.append((message, installer_launch))
    )
    dialog.updateCompleted.connect(lambda: completed.append(None))
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    qtbot.waitUntil(lambda: bool(completed), timeout=1000)
    assert handoffs == []


def test_settings_dialog_treats_untrusted_installer_as_update_failure(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: (_ for _ in ()).throw(
            RuntimeError("Update installer is not trusted")
        ),
    )
    qtbot.addWidget(dialog)
    finished: list[bool] = []
    handoffs: list[tuple[str, object]] = []
    dialog.updateFinished.connect(lambda error: finished.append(error))
    dialog.updateHandoffStarted.connect(
        lambda message, installer_launch: handoffs.append((message, installer_launch))
    )
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    qtbot.waitUntil(lambda: bool(finished), timeout=1000)
    assert finished == [True]
    assert handoffs == []
    assert dialog.update_button.isEnabled()


def test_settings_dialog_finishes_update_when_no_installer_handoff(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        check_updates=lambda: "ApplicantScout Companion is up to date.",
    )
    qtbot.addWidget(dialog)
    finished: list[bool] = []
    completed: list[None] = []
    dialog.updateFinished.connect(lambda error: finished.append(error))
    dialog.updateCompleted.connect(lambda: completed.append(None))
    dialog.set_update_available("v0.2.0")

    dialog.update_button.click()

    qtbot.waitUntil(lambda: bool(completed), timeout=1000)
    assert finished == [False]
    assert completed == [None]
    assert dialog.update_button.isHidden()


def test_normal_settings_close_button_hides_to_tray(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()

    closed = dialog.close()

    assert not closed
    assert not dialog.isVisible()
    assert quit_requested == []


def test_custom_titlebar_close_button_matches_dialog_close_behavior(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.close_button.click()

    assert not dialog.isVisible()


def test_normal_settings_close_requests_quit_when_tray_hide_disabled(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()

    closed = dialog.close()

    assert closed
    assert not dialog.isVisible()
    assert quit_requested == [True]


@pytest.mark.parametrize("attempt", ["close", "update"])
def test_blocked_action_during_wcl_test_keeps_new_edits_pending(qtbot, tmp_path, attempt):
    release = threading.Event()

    def tester(*_args):
        assert release.wait(ASYNC_TEST_BLOCK_TIMEOUT)
        return "ok"

    dialog = SettingsDialog(
        _cfg(tmp_path), credential_tester=tester, hide_to_tray_on_close=False,
        check_updates=lambda: pytest.fail("update must wait for WCL"),
    )
    qtbot.addWidget(dialog)
    saved = []
    dialog.valuesChanged.connect(saved.append)
    dialog.set_update_available("v0.2.0")
    dialog.show()
    try:
        dialog.test_button.click()
        dialog.client_id_edit.setText("replacement")
        if attempt == "close":
            assert not dialog.close()
        else:
            dialog.update_button.click()
        assert "credential test" in dialog.status_label.text().lower()
    finally:
        release.set()
    qtbot.waitUntil(dialog.test_button.isEnabled)
    assert dialog.prepare_quit()
    assert [values.wcl_client_id for values in saved] == ["replacement"]


def test_no_tray_close_blocks_quit_during_wcl_test(qtbot, tmp_path: Path):
    tester_entered = threading.Event()
    release_tester = threading.Event()

    def tester(*_args) -> str:
        tester_entered.set()
        if not release_tester.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("credential test timed out")
        return "credentials ok"

    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=tester,
        hide_to_tray_on_close=False,
    )
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()
    fallback = _fallback_release(release_tester)

    try:
        dialog.test_button.click()
        assert tester_entered.wait(1)

        closed = dialog.close()

        assert not closed
        assert dialog.isVisible()
        assert quit_requested == []
        assert "credential test" in dialog.status_label.text().lower()

        release_tester.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "credentials ok")
    finally:
        release_tester.set()
        fallback.cancel()


def test_custom_titlebar_close_respects_no_tray_quit_policy(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()

    dialog.close_button.click()

    assert not dialog.isVisible()
    assert quit_requested == [True]
    assert dialog.close_button.accessibleName() == "Quit ApplicantScout"
    assert dialog.close_button.accessibleDescription() == "Quit ApplicantScout."


def test_no_tray_escape_flushes_pending_values_and_quits(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(lambda values: seen.append(("saved", values.wcl_client_id)))
    dialog.quitRequested.connect(lambda: seen.append(("quit", "")))
    dialog.show()
    dialog.client_id_edit.setText("new-client")

    qtbot.keyClick(dialog, Qt.Key.Key_Escape)

    assert seen == [("saved", "new-client"), ("quit", "")]
    assert not dialog.isVisible()


def test_no_tray_escape_keeps_invalid_pending_values_visible(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    quit_requested = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()
    dialog.client_id_edit.clear()

    qtbot.keyClick(dialog, Qt.Key.Key_Escape)

    assert dialog.isVisible()
    assert quit_requested == []
    assert "client id" in dialog.status_label.text().lower()


def test_no_tray_close_flushes_pending_text_values_before_quit(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    seen: list[tuple[str, str]] = []
    dialog.valuesChanged.connect(lambda values: seen.append(("saved", values.wcl_client_id)))
    dialog.quitRequested.connect(lambda: seen.append(("quit", "")))
    dialog.show()

    dialog.client_id_edit.setText("new-client")
    assert dialog._autosave_timer.isActive()

    closed = dialog.close()

    assert closed
    assert seen == [("saved", "new-client"), ("quit", "")]


def test_no_tray_close_blocks_quit_when_pending_values_are_invalid(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()

    dialog.client_id_edit.setText("")
    assert dialog._autosave_timer.isActive()
    closed = dialog.close()

    assert not closed
    assert dialog.isVisible()
    assert quit_requested == []
    assert "client id" in dialog.status_label.text().lower()
    assert "#ff6666" in dialog.status_label.styleSheet()


def test_no_tray_close_blocks_quit_when_pending_apply_fails(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    seen: list[str] = []

    def reject_apply(_values) -> None:
        seen.append("saved")
        dialog.report_values_apply_result(False)
        dialog.set_status("Could not save/apply settings: boom", error=True)

    dialog.valuesChanged.connect(reject_apply)
    dialog.quitRequested.connect(lambda: seen.append("quit"))
    dialog.show()

    dialog.client_id_edit.setText("new-client")
    assert dialog._autosave_timer.isActive()
    closed = dialog.close()

    assert not closed
    assert dialog.isVisible()
    assert seen == ["saved"]
    assert "boom" in dialog.status_label.text()
    assert "#ff6666" in dialog.status_label.styleSheet()


def test_settings_close_ignored_while_update_in_progress(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), hide_to_tray_on_close=False)
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()
    dialog.set_update_in_progress(True)

    closed = dialog.close()

    assert not closed
    assert dialog.isVisible()
    assert quit_requested == []
    assert "update" in dialog.status_label.text().lower()


def test_settings_close_ignored_while_cache_reset_in_progress(qtbot, tmp_path: Path):
    entered = threading.Event()
    release = threading.Event()

    def clear_cache() -> str:
        entered.set()
        if not release.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("cache test timed out")
        return "Cache cleared."

    dialog = SettingsDialog(
        _cfg(tmp_path),
        clear_cache=clear_cache,
        hide_to_tray_on_close=False,
    )
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    dialog.show()
    fallback = _fallback_release(release)

    try:
        dialog.cache_action.trigger()
        assert entered.wait(1)

        closed = dialog.close()

        assert not closed
        assert dialog.isVisible()
        assert quit_requested == []
        assert "cache reset" in dialog.status_label.text().lower()

        release.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "Cache cleared.")
    finally:
        release.set()
        fallback.cancel()


def test_settings_dialog_more_quit_action_blocks_during_cache_reset(
    qtbot, tmp_path: Path
):
    entered = threading.Event()
    release = threading.Event()

    def clear_cache() -> str:
        entered.set()
        if not release.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("cache test timed out")
        return "Cache cleared."

    dialog = SettingsDialog(_cfg(tmp_path), clear_cache=clear_cache)
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))
    fallback = _fallback_release(release)

    try:
        dialog.cache_action.trigger()
        assert entered.wait(1)

        dialog.quit_action.trigger()

        assert quit_requested == []
        assert "cache reset" in dialog.status_label.text().lower()
        assert "#ff6666" in dialog.status_label.styleSheet()

        release.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "Cache cleared.")
    finally:
        release.set()
        fallback.cancel()


def test_first_run_setup_actions_blocked_while_cache_reset_in_progress(
    qtbot, tmp_path: Path
):
    entered = threading.Event()
    release = threading.Event()

    def clear_cache() -> str:
        entered.set()
        if not release.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("cache test timed out")
        return "Cache cleared."

    dialog = SettingsDialog(
        _cfg(tmp_path),
        first_run=True,
        clear_cache=clear_cache,
    )
    qtbot.addWidget(dialog)
    start_button = dialog.findChild(QPushButton, "startCompanion")
    setup_quit_button = dialog.findChild(QPushButton, "quitApplicantScout")
    assert start_button is not None
    assert setup_quit_button is not None
    dialog.show()
    fallback = _fallback_release(release)

    try:
        dialog.cache_action.trigger()
        assert entered.wait(1)

        assert not start_button.isEnabled()
        assert not setup_quit_button.isEnabled()

        dialog.accept()
        assert not dialog.result()
        assert dialog.isVisible()
        assert "cache reset" in dialog.status_label.text().lower()

        dialog.reject()
        assert not dialog.result()
        assert dialog.isVisible()
        assert "cache reset" in dialog.status_label.text().lower()

        release.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "Cache cleared.")
        assert start_button.isEnabled()
        assert setup_quit_button.isEnabled()
    finally:
        release.set()
        fallback.cancel()


def test_first_run_setup_actions_blocked_while_update_in_progress(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)
    start_button = dialog.findChild(QPushButton, "startCompanion")
    setup_quit_button = dialog.findChild(QPushButton, "quitApplicantScout")
    assert start_button is not None
    assert setup_quit_button is not None
    dialog.show()

    dialog.set_update_in_progress(True)

    assert not start_button.isEnabled()
    assert not setup_quit_button.isEnabled()

    dialog.accept()
    assert not dialog.result()
    assert dialog.isVisible()
    assert "update" in dialog.status_label.text().lower()

    dialog.reject()
    assert not dialog.result()
    assert dialog.isVisible()
    assert "update" in dialog.status_label.text().lower()

    closed = dialog.close()
    assert not closed
    assert dialog.isVisible()
    assert "update" in dialog.status_label.text().lower()


def test_first_run_setup_actions_blocked_while_wcl_test_in_progress(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()

    def tester(*_args) -> str:
        tester_entered.set()
        if not release_tester.wait(ASYNC_TEST_BLOCK_TIMEOUT):
            raise RuntimeError("credential test timed out")
        return "credentials ok"

    dialog = SettingsDialog(
        _cfg(tmp_path),
        first_run=True,
        credential_tester=tester,
    )
    qtbot.addWidget(dialog)
    dialog.show()
    fallback = _fallback_release(release_tester)

    try:
        dialog.test_button.click()
        assert tester_entered.wait(1)

        dialog.accept()
        assert not dialog.result()
        assert dialog.isVisible()
        assert "credential test" in dialog.status_label.text().lower()

        dialog.reject()
        assert not dialog.result()
        assert dialog.isVisible()
        assert "credential test" in dialog.status_label.text().lower()

        closed = dialog.close()
        assert not closed
        assert dialog.isVisible()
        assert "credential test" in dialog.status_label.text().lower()

        release_tester.set()
        qtbot.waitUntil(lambda: dialog.status_label.text() == "credentials ok")
    finally:
        release_tester.set()
        fallback.cancel()


def test_first_run_titlebar_close_button_uses_setup_copy(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    assert dialog.close_button.toolTip() == "Close ApplicantScout setup."
    assert dialog.close_button.accessibleName() == "Close setup"
    assert dialog.close_button.accessibleDescription() == "Close ApplicantScout setup."


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
@pytest.mark.parametrize("field", ["client_id_edit", "client_secret_edit", "screenshots_edit"])
def test_settings_enter_in_text_field_submits_without_opening_links(
    qtbot, tmp_path, monkeypatch, field, key
):
    opened = []
    monkeypatch.setattr(SettingsDialog, "_open_wcl_clients", lambda _self: opened.append(True))
    for first_run in (False, True):
        dialog = SettingsDialog(_cfg(tmp_path), first_run=first_run)
        qtbot.addWidget(dialog)
        saved = []
        dialog.valuesChanged.connect(saved.append)
        dialog.show()
        edit = getattr(dialog, field)
        edit.setFocus()
        dialog.client_id_edit.setText("replacement")
        qtbot.keyClick(edit, key)
        assert opened == []
        if first_run:
            assert dialog.result() == dialog.DialogCode.Accepted
        else:
            assert dialog.isVisible()
            assert [v.wcl_client_id for v in saved] == ["replacement"]
            dialog.reject()


def test_settings_dialog_emits_values_changed_after_text_debounce(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(seen.append)

    dialog.client_id_edit.setText("new-client")

    qtbot.waitUntil(lambda: bool(seen), timeout=1500)
    assert seen[-1].wcl_client_id == "new-client"


def test_settings_dialog_flush_pending_values_emits_debounced_text(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(seen.append)

    dialog.client_id_edit.setText("new-client")

    assert not seen
    assert dialog.flush_pending_values()

    assert seen[-1].wcl_client_id == "new-client"


def test_settings_dialog_debounces_immediate_controls_through_autosave_timer(
    qtbot, tmp_path: Path
):
    # M1: toggles no longer emit instantly; they coalesce through the same
    # 700 ms autosave timer as text fields.
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(seen.append)

    dialog.sync_with_wow_check.setChecked(False)

    assert seen == []
    assert dialog._autosave_timer.isActive()
    qtbot.waitUntil(lambda: bool(seen), timeout=2000)
    assert seen[-1].sync_with_wow is False


def test_settings_dialog_coalesces_control_bursts_into_one_emit(
    qtbot, tmp_path: Path
):
    # M1: a burst of region/metric/sync toggles collapses into one emit so a
    # burst no longer triggers a full apply per toggle.
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(seen.append)

    dialog.region_combo.setCurrentText("US")
    dialog.region_combo.setCurrentText("KR")
    dialog.mplus_check.toggle()
    dialog.mplus_check.toggle()
    dialog.sync_with_wow_check.toggle()

    assert seen == []
    qtbot.waitUntil(lambda: bool(seen), timeout=2000)
    qtbot.wait(900)
    assert len(seen) == 1
    assert seen[-1].region == "KR"
    assert seen[-1].sync_with_wow is False


def test_settings_dialog_emits_validated_credentials_after_successful_test(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=lambda *_args: "credentials ok",
    )
    qtbot.addWidget(dialog)
    seen = []
    dialog.credentialsValidated.connect(seen.append)

    dialog.client_id_edit.setText("new-client")
    dialog.client_secret_edit.setText("new-secret")
    dialog.test_button.click()

    qtbot.waitUntil(lambda: bool(seen), timeout=1500)
    assert seen[-1].wcl_client_id == "new-client"
    assert seen[-1].wcl_client_secret == "new-secret"


def test_settings_dialog_successful_wcl_test_stops_pending_autosave(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=lambda *_args: "credentials ok",
    )
    qtbot.addWidget(dialog)
    dialog._autosave_timer.setInterval(5000)
    validated = []
    autosaved = []
    dialog.credentialsValidated.connect(validated.append)
    dialog.valuesChanged.connect(autosaved.append)

    dialog.client_id_edit.setText("new-client")
    dialog.client_secret_edit.setText("new-secret")
    assert dialog._autosave_timer.isActive()
    dialog.test_button.click()

    qtbot.waitUntil(lambda: bool(validated), timeout=1500)
    assert not dialog._autosave_timer.isActive()
    assert autosaved == []


@pytest.mark.parametrize(
    "change", ["none", "sync", "region", "secret", "id", "path", "invalid", "cache", "retry"]
)
def test_wcl_success_during_pending_folder_probe(qtbot, tmp_path, monkeypatch, change):
    cache_calls = []
    dialog = SettingsDialog(
        _cfg(tmp_path),
        credential_tester=lambda *_args: "credentials ok",
        clear_cache=lambda: cache_calls.append(True) or "ok",
    )
    qtbot.addWidget(dialog)
    monkeypatch.setattr(settings_mod, "QProcess", FakeProbeProcess)
    validated = []
    saved = []
    dialog.credentialsValidated.connect(validated.append)
    dialog.valuesChanged.connect(saved.append)
    dialog._autosave_timer.setInterval(5000)
    dialog.show()
    dialog.client_id_edit.setText("replacement")
    dialog.screenshots_edit.setText(str(tmp_path / "new" / "_retail_" / "Screenshots"))
    try:
        qtbot.mouseClick(dialog.test_button, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: not dialog._credential_test_in_progress)
        assert validated == []
        assert dialog.status_label.text() == settings_mod.SCREENSHOTS_VALIDATION_PENDING_MESSAGE
        if change == "sync":
            dialog.sync_with_wow_check.toggle()
        elif change == "cache":
            dialog.cache_action.trigger()
            assert not dialog._cache_action_in_progress
            assert not cache_calls
        elif change == "retry":
            def reject(*_args):
                raise ValueError("failed")

            dialog._credential_tester = reject
            dialog.test_button.click()
            qtbot.waitUntil(lambda: not dialog._credential_test_in_progress)
        elif change == "id":
            dialog.client_id_edit.setText("different")
        elif change == "region":
            dialog.region_combo.setCurrentText("US")
        elif change == "secret":
            dialog.client_secret_edit.setText("untested")
        elif change == "path":
            dialog.screenshots_edit.setText(str(tmp_path / "other" / "_retail_" / "Screenshots"))
        warning = "Screenshots folder warning: invalid path." if change == "invalid" else None
        result = settings_mod._ScreenshotsValidationResult(
            dialog._screenshots_validation_generation, dialog.screenshots_edit.text(), warning
        )
        dialog._finish_screenshots_validation(result)
        dialog._finish_screenshots_validation(result)
        if change in ("none", "sync", "cache"):
            assert validated == [dialog.values()]
            assert dialog.prepare_quit()
            assert saved == []
        else:
            assert not validated
    finally:
        dialog._cancel_screenshots_validation_process()


def test_settings_refresh_cannot_restart_running_test(qtbot, tmp_path):
    release = threading.Event()
    calls = []

    def tester(*_args):
        calls.append(True)
        assert release.wait(ASYNC_TEST_BLOCK_TIMEOUT)
        return "ok"

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    dialog.show()
    try:
        dialog.test_button.click()
        qtbot.waitUntil(lambda: bool(calls))
        dialog.set_update_in_progress(False)
        assert not dialog.test_button.isEnabled()
        dialog.test_button.click()
    finally:
        release.set()
        qtbot.waitUntil(lambda: not dialog._credential_test_in_progress)
    assert calls == [True]
    assert dialog.test_button.isEnabled()


def test_settings_dialog_ignores_stale_credentials_test_result(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()

    def tester(*_args) -> str:
        tester_entered.set()
        assert release_tester.wait(2)
        return "credentials ok"

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    seen = []
    dialog.credentialsValidated.connect(seen.append)

    dialog.client_id_edit.setText("new-client")
    dialog.client_secret_edit.setText("new-secret")
    dialog.test_button.click()
    assert tester_entered.wait(2)
    dialog.client_secret_edit.setText("changed-during-test")
    release_tester.set()

    qtbot.waitUntil(
        lambda: "changed" in dialog.status_label.text().lower(),
        timeout=1500,
    )
    assert seen == []


@pytest.mark.parametrize("change_credentials", [False, True])
def test_settings_dialog_attributes_failed_wcl_test_to_tested_credentials(
    qtbot, tmp_path: Path, change_credentials: bool
):
    entered = threading.Event()
    release = threading.Event()

    def tester(*_args) -> str:
        entered.set()
        assert release.wait(ASYNC_TEST_BLOCK_TIMEOUT)
        raise RuntimeError("Tested credentials were rejected")

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    validated = []
    dialog.credentialsValidated.connect(validated.append)
    fallback = _fallback_release(release)
    try:
        dialog.test_button.click()
        assert entered.wait(1)
        if change_credentials:
            dialog.client_secret_edit.setText("replacement-secret")
        release.set()
        qtbot.waitUntil(lambda: not dialog._credential_test_in_progress)
        expected = (
            "Credentials changed during test; test WCL again."
            if change_credentials
            else "WCL test failed: Tested credentials were rejected"
        )
        assert dialog.status_label.text() == expected
        assert dialog.test_button.isEnabled()
        assert validated == []
    finally:
        release.set()
        fallback.cancel()


@pytest.mark.parametrize("busy_action", ["update", "cache"])
def test_settings_late_path_result_preserves_busy_status_and_validation(
    qtbot, tmp_path: Path, busy_action: str
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog._screenshots_warning_timer.stop()
    if busy_action == "update":
        dialog.set_update_in_progress(True)
    else:
        dialog._cache_action_in_progress = True
        dialog._refresh_settings_interaction_state()
    dialog.set_status("Action is running...", busy=True)
    warning = "Screenshots folder warning: path does not exist."

    dialog._finish_screenshots_validation(settings_mod._ScreenshotsValidationResult(
        dialog._screenshots_validation_generation,
        dialog.screenshots_edit.text().strip(),
        warning,
    ))

    assert dialog.status_label.text() == "Action is running..."
    assert dialog.status_label.property("statusState") == "busy"
    assert dialog.current_screenshots_warning() == warning
    if busy_action == "update":
        dialog.set_update_in_progress(False)
    else:
        dialog._cache_action_in_progress = False
        dialog._refresh_settings_interaction_state()
    assert not dialog._emit_values_changed_if_valid()
    assert dialog.status_label.text() == warning


@pytest.mark.parametrize("busy_action", ["update", "cache"])
def test_settings_deferred_path_autosave_resumes_after_busy_action(
    qtbot, tmp_path: Path, busy_action: str
):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    dialog._screenshots_warning_timer.stop()
    saved = []
    dialog.valuesChanged.connect(saved.append)
    dialog._screenshots_validation_waiting_autosave = True
    if busy_action == "update":
        dialog.set_update_in_progress(True)
    else:
        dialog._cache_action_in_progress = True
        dialog._refresh_settings_interaction_state()
    dialog._finish_screenshots_validation(settings_mod._ScreenshotsValidationResult(
        dialog._screenshots_validation_generation,
        dialog.screenshots_edit.text().strip(),
        None,
    ))
    assert saved == []
    assert dialog._screenshots_validation_waiting_autosave

    if busy_action == "update":
        dialog.set_update_in_progress(False)
    else:
        dialog._cache_action_in_progress = False
        dialog._refresh_settings_interaction_state()

    assert not dialog._screenshots_validation_waiting_autosave
    assert dialog._autosave_timer.isActive()
    qtbot.waitUntil(lambda: len(saved) == 1)


def test_settings_dialog_ignores_stale_region_test_result(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()

    def tester(*_args) -> str:
        tester_entered.set()
        assert release_tester.wait(2)
        return "credentials ok"

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    seen = []
    dialog.credentialsValidated.connect(seen.append)

    dialog.client_id_edit.setText("new-client")
    dialog.client_secret_edit.setText("new-secret")
    dialog.test_button.click()
    assert tester_entered.wait(2)
    dialog.region_combo.setCurrentText("US")
    release_tester.set()

    qtbot.waitUntil(
        lambda: bool(seen) or "changed" in dialog.status_label.text().lower(),
        timeout=1500,
    )
    assert seen == []
    assert "changed" in dialog.status_label.text().lower()


def test_settings_dialog_ignores_credential_result_during_update(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()
    tester_returned = threading.Event()

    def tester(*_args) -> str:
        tester_entered.set()
        assert release_tester.wait(2)
        tester_returned.set()
        return "credentials ok"

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    seen = []
    dialog.credentialsValidated.connect(seen.append)

    dialog.client_id_edit.setText("new-client")
    dialog.client_secret_edit.setText("new-secret")
    dialog.test_button.click()
    assert tester_entered.wait(2)
    dialog.set_update_in_progress(True)
    release_tester.set()

    assert tester_returned.wait(2)
    qtbot.wait(100)
    assert seen == []
    assert not dialog.test_button.isEnabled()
    assert "credentials ok" not in dialog.status_label.text().lower()


def test_settings_dialog_clears_wcl_test_busy_when_result_ignored_during_update(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()
    tester_returned = threading.Event()

    def tester(*_args) -> str:
        tester_entered.set()
        assert release_tester.wait(2)
        tester_returned.set()
        return "credentials ok"

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    quit_requested: list[bool] = []
    dialog.quitRequested.connect(lambda: quit_requested.append(True))

    dialog.test_button.click()
    assert tester_entered.wait(2)
    dialog.set_update_in_progress(True)
    release_tester.set()

    assert tester_returned.wait(2)
    qtbot.wait(100)
    assert not dialog.test_button.isEnabled()

    dialog.set_update_in_progress(False)
    qtbot.waitUntil(lambda: dialog.test_button.isEnabled())
    dialog.quit_action.trigger()

    assert quit_requested == [True]


def test_settings_dialog_rejects_validated_credentials_when_current_values_invalid(
    qtbot, tmp_path: Path
):
    tester_entered = threading.Event()
    release_tester = threading.Event()
    invalid_file = tmp_path / "not-a-folder"
    invalid_file.write_text("x", encoding="utf-8")

    def tester(*_args) -> str:
        tester_entered.set()
        assert release_tester.wait(2)
        return "credentials ok"

    dialog = SettingsDialog(_cfg(tmp_path), credential_tester=tester)
    qtbot.addWidget(dialog)
    seen = []
    dialog.credentialsValidated.connect(seen.append)

    dialog.test_button.click()
    assert tester_entered.wait(2)
    dialog.screenshots_edit.setText(str(invalid_file))
    release_tester.set()

    qtbot.waitUntil(
        lambda: "points to a file" in dialog.status_label.text(),
        timeout=1500,
    )
    assert seen == []


def test_settings_dialog_prevents_unchecking_last_wcl_data_type(qtbot, tmp_path: Path):
    cfg = _cfg(tmp_path)
    cfg.metric_preferences = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=False,
    )
    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)
    seen = []
    dialog.valuesChanged.connect(seen.append)

    dialog.raid_normal_check.setChecked(False)

    assert dialog.raid_normal_check.isChecked()
    assert dialog.values().metric_preferences.any_enabled
    assert "at least one" in dialog.status_label.text()
    assert seen == []


def test_first_run_dialog_uses_start_companion_button(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    start_button = dialog.findChild(QPushButton, "startCompanion")

    assert start_button is not None
    assert start_button.text() == "Start companion"
    assert dialog.findChild(QDialogButtonBox) is None


class _P7UsageStub:
    collection_available = True

    def __init__(self, *, consent: bool, available: bool) -> None:
        self.consent_enabled = consent
        self.collection_available = available


def test_settings_section_builders_match_dialog_defaults(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    parent = QWidget()
    qtbot.addWidget(parent)

    wcl = build_wcl_section(
        parent,
        client_id="client",
        client_secret="secret",
        region="EU",
        create_client_redirect_url="http://localhost",
    )
    assert wcl.section.objectName() == "warcraftLogsSection"
    assert wcl.client_id_edit.text() == dialog.client_id_edit.text() == "client"
    assert wcl.client_secret_edit.text() == dialog.client_secret_edit.text() == "secret"
    assert wcl.client_secret_edit.echoMode() == dialog.client_secret_edit.echoMode()
    assert wcl.client_secret_edit.echoMode() == QLineEdit.EchoMode.Password
    assert wcl.reveal_secret_button.text() == "Show"
    assert wcl.reveal_secret_button.isCheckable()
    assert not wcl.reveal_secret_button.isChecked()
    assert wcl.region_combo.currentText() == dialog.region_combo.currentText() == "EU"
    assert wcl.region_combo.count() == dialog.region_combo.count() == 5
    assert wcl.clients_link.text() == dialog.wcl_clients_link.text()
    assert wcl.example_button.text() == dialog.wcl_example_button.text()
    assert wcl.example_arrow.text() == dialog.wcl_example_arrow.text()

    usage = build_usage_section(
        parent,
        consent_checked=False,
        consent_enabled=False,
        show_unavailable=False,
    )
    assert usage.section.objectName() == "usageStatisticsSection"
    assert usage.consent_check.isChecked() == dialog.usage_check.isChecked() is False
    assert usage.consent_check.isEnabled() == dialog.usage_check.isEnabled() is False
    assert usage.privacy_link.objectName() == "usagePrivacyLink"
    assert usage.privacy_link.text() == dialog.findChild(QLabel, "usagePrivacyLink").text()
    assert usage.unavailable_label is None
    assert dialog.findChild(QLabel, "usageUnavailableStatus") is None

    paths = build_paths_section(parent, initial_path=dialog.screenshots_edit.text())
    assert paths.screenshots_edit.text() == dialog.screenshots_edit.text()
    assert paths.screenshots_edit.placeholderText() == dialog.screenshots_edit.placeholderText()
    assert paths.screenshots_edit.toolTip() == dialog.screenshots_edit.toolTip()
    assert paths.screenshots_edit.accessibleName() == dialog.screenshots_edit.accessibleName()
    assert paths.browse_button.text() == dialog.browse_button.text() == "Browse"

    updates = build_updates_section(parent)
    assert updates.status_label.objectName() == "settingsStatus"
    assert updates.status_label.text() == dialog.status_label.text() == ""
    assert updates.status_label.property("statusState") == "idle"
    assert updates.status_label.isHidden() and dialog.status_label.isHidden()
    assert updates.cancel_button.text() == dialog.cancel_update_button.text() == "Cancel"
    assert updates.cancel_button.isHidden() and dialog.cancel_update_button.isHidden()


def test_settings_section_builders_create_no_signal_connections(qtbot, tmp_path: Path):
    parent = QWidget()
    qtbot.addWidget(parent)

    usage = build_usage_section(
        parent, consent_checked=True, consent_enabled=True, show_unavailable=True
    )
    wcl = build_wcl_section(
        parent,
        client_id="client",
        client_secret="secret",
        region="US",
        create_client_redirect_url="http://localhost",
    )
    paths = build_paths_section(parent, initial_path="")
    updates = build_updates_section(parent)

    assert usage.consent_check.receivers(SIGNAL("toggled(bool)")) == 0
    assert wcl.clients_link.receivers(SIGNAL("clicked(bool)")) == 0
    assert wcl.example_button.receivers(SIGNAL("clicked(bool)")) == 0
    assert wcl.reveal_secret_button.receivers(SIGNAL("toggled(bool)")) == 0
    assert paths.screenshots_edit.receivers(SIGNAL("textChanged(QString)")) == 0
    assert paths.browse_button.receivers(SIGNAL("clicked(bool)")) == 0
    assert updates.cancel_button.receivers(SIGNAL("clicked(bool)")) == 0
    # Wiring lives in the dialog: the composed dialog does connect them.
    dialog = SettingsDialog(_cfg(tmp_path))
    qtbot.addWidget(dialog)
    assert dialog.usage_check.receivers(SIGNAL("toggled(bool)")) > 0
    assert dialog.wcl_clients_link.receivers(SIGNAL("clicked(bool)")) > 0
    assert dialog.cancel_update_button.receivers(SIGNAL("clicked(bool)")) > 0


def test_settings_section_usage_unavailable_parity(qtbot, tmp_path: Path):
    stub = _P7UsageStub(consent=True, available=False)
    dialog = SettingsDialog(_cfg(tmp_path), usage_client=stub)
    qtbot.addWidget(dialog)
    parent = QWidget()
    qtbot.addWidget(parent)

    usage = build_usage_section(
        parent, consent_checked=True, consent_enabled=True, show_unavailable=True
    )
    dialog_label = dialog.findChild(QLabel, "usageUnavailableStatus")

    assert usage.unavailable_label is not None
    assert dialog_label is not None
    assert usage.unavailable_label.text() == dialog_label.text()
    assert usage.unavailable_label.toolTip() == dialog_label.toolTip()
    assert usage.consent_check.isChecked() == dialog.usage_check.isChecked() is True
    assert usage.consent_check.isEnabled() == dialog.usage_check.isEnabled() is True


def test_settings_dialog_section_groups_keep_composition(qtbot, tmp_path: Path):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    wcl_section = dialog.findChild(QWidget, "warcraftLogsSection")
    usage_section = dialog.findChild(QWidget, "usageStatisticsSection")
    scouting_section = dialog.findChild(QWidget, "scoutingSection")

    assert wcl_section is not None
    assert usage_section is not None
    assert scouting_section is not None
    for control in (
        dialog.client_id_edit,
        dialog.client_secret_edit,
        dialog.reveal_secret_button,
        dialog.region_combo,
        dialog.wcl_clients_link,
        dialog.wcl_example_button,
    ):
        assert wcl_section.isAncestorOf(control)
    assert usage_section.isAncestorOf(dialog.usage_check)
    assert scouting_section.isAncestorOf(dialog.screenshots_edit)
    assert scouting_section.isAncestorOf(dialog.browse_button)
    assert dialog.findChild(QPushButton, "cancelUpdate") is dialog.cancel_update_button
    assert dialog.findChild(QLabel, "settingsStatus") is dialog.status_label


def test_settings_dialog_update_button_tooltip_reflects_install_percent(
    qtbot, tmp_path: Path
):
    from applicant_scout.updater import UpdateProgress

    dialog = SettingsDialog(_cfg(tmp_path), cancel_update=lambda: False)
    qtbot.addWidget(dialog)
    dialog.set_update_available("v0.2.0")
    dialog.set_update_in_progress(True)

    assert dialog.update_button.toolTip() == "Installing ApplicantScout update..."
    assert dialog.update_button.accessibleDescription() == (
        "Installing ApplicantScout update..."
    )

    dialog.set_update_progress(UpdateProgress("installing", 1500, 3000))

    assert dialog.update_button.toolTip() == "Installing ApplicantScout update… 50%"
    # Accessible parity: the visible status text carries the same percent.
    assert dialog.update_button.accessibleDescription() == (
        dialog.update_button.toolTip()
    )
    assert "50%" in dialog.status_label.text()

    dialog.set_update_progress(UpdateProgress("installing", 0, None))

    assert dialog.update_button.toolTip() == "Installing ApplicantScout update..."
    assert dialog.update_button.accessibleDescription() == (
        dialog.update_button.toolTip()
    )


def test_settings_dialog_hides_cancel_at_setup_when_already_installing(
    qtbot, tmp_path: Path
):
    from applicant_scout.updater import UpdateProgress

    dialog = SettingsDialog(_cfg(tmp_path), cancel_update=lambda: False)
    qtbot.addWidget(dialog)
    dialog.set_update_available("v0.2.0")

    # Fresh dialog during handoff: the installing phase is known at setup,
    # so cancel hides on the busy transition without waiting for a tick.
    dialog.set_update_progress(UpdateProgress("installing", 1500, 3000))
    assert dialog.cancel_update_button.isHidden()

    dialog.set_update_in_progress(True)

    assert dialog.cancel_update_button.isHidden()
    assert not dialog.cancel_update_button.isEnabled()
    assert "50%" in dialog.update_button.toolTip()

    dialog.set_update_in_progress(False)
    dialog.set_update_in_progress(True)

    assert not dialog.cancel_update_button.isHidden()


# --- Onboarding gap regressions: first-run untouched-default soft gate, WCL
# save hint in both flows, and explicit-empty display. Temp dirs only. ---


def _untouched_default_cfg(tmp_path: Path) -> Config:
    """First-run config whose derived default Screenshots path is not set.

    The legacy chatlog parent is not a WoW client folder, so the dialog falls
    back to the packaged default; nothing on disk is created for it.
    """
    return Config(
        wcl_client_id="client",
        wcl_client_secret="secret",
        chatlog_path=tmp_path / "ghost" / "Logs" / "WoWChatLog.txt",
        region="EU",
        cache_dir=tmp_path / "cache",
        config_dir=tmp_path / "config",
        screenshots_path=None,
        log_dir=tmp_path / "logs",
    )


def test_first_run_accept_proceeds_with_untouched_missing_default(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_untouched_default_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    assert not dialog._screenshots_path_touched

    dialog.accept()

    assert dialog.result()
    assert "Screenshots" not in dialog.status_label.text()
    assert dialog._screenshots_validation_started_generation is None


def test_second_run_accept_still_rejects_untouched_missing_default(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_untouched_default_cfg(tmp_path))
    qtbot.addWidget(dialog)

    dialog.accept()

    assert not dialog.result()
    assert dialog.status_label.text() in (
        settings_mod.SCREENSHOTS_VALIDATION_PENDING_MESSAGE,
    ) or "Screenshots folder warning" in dialog.status_label.text()


def test_first_run_accept_rejects_explicitly_typed_missing_path(
    qtbot, tmp_path: Path
):
    dialog = SettingsDialog(_untouched_default_cfg(tmp_path), first_run=True)
    qtbot.addWidget(dialog)

    dialog.screenshots_edit.setText(str(tmp_path / "ghost-shots"))

    assert dialog._screenshots_path_touched
    dialog.accept()

    assert not dialog.result()
    assert dialog.status_label.text() in (
        settings_mod.SCREENSHOTS_VALIDATION_PENDING_MESSAGE,
    ) or "Screenshots folder warning" in dialog.status_label.text()


@pytest.mark.parametrize("first_run", [True, False])
def test_wcl_save_hint_present_in_both_flows(qtbot, tmp_path: Path, first_run: bool):
    dialog = SettingsDialog(_cfg(tmp_path), first_run=first_run)
    qtbot.addWidget(dialog)

    hint = dialog.findChild(QLabel, "wclSaveHint")
    wcl_section = dialog.findChild(QWidget, "warcraftLogsSection")

    assert hint is not None
    assert hint.text() == settings_mod.WCL_SAVE_HINT_TEXT
    assert "start" in hint.text().lower() and "Test WCL" in hint.text()
    assert hint.wordWrap()
    assert wcl_section is not None
    assert hint.parentWidget() is wcl_section


def test_explicit_empty_screenshots_reloads_empty_and_passes_validation(
    qtbot, tmp_path: Path
):
    cfg = _cfg(tmp_path)
    cfg.screenshots_path = None
    cfg.screenshots_path_explicit_empty = True

    dialog = SettingsDialog(cfg)
    qtbot.addWidget(dialog)

    assert dialog.screenshots_edit.text() == ""
    assert not dialog._screenshots_path_touched

    dialog.accept()

    assert dialog.result()
