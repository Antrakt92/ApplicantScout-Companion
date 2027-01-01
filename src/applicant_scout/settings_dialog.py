"""Qt settings and first-run dialog."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import uuid
import weakref

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QProcess,
    QRect,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QIcon,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QAbstractButton,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .config import (
    COMMON_WOW_RETAIL_ROOTS,
    Config,
    ConfigError,
    screenshots_path_candidate,
)
from .metric_preferences import MetricPreferences
from .screenshots_path_probe import (
    SCREENSHOTS_PATH_PROBE_ARG,
    run_screenshots_path_probe_command as run_screenshots_path_probe_command,
    screenshots_path_probe_result_path as _screenshots_path_probe_result_path,
)
from .settings_sections import (
    _settings_section,
    _set_tooltip_and_accessibility,
    build_paths_section,
    build_updates_section,
    build_usage_section,
    build_wcl_section,
)
from .window_geometry import clamp_geometry_to_screens, clamp_rect_to_bounds
from .usage import UsageClient
from .updater import UpdateProgress


log = logging.getLogger(__name__)


CredentialTester = Callable[[str, str, str], str]
SimpleAction = Callable[[], str]


class _UsageConsentWorkerUnavailable(RuntimeError):
    """Consent persistence could not be scheduled in the background."""


WCL_CREATE_CLIENT_EXAMPLE_PATH = (
    Path(__file__).with_name("assets") / "wcl_create_client_example.jpg"
)
WCL_CREATE_CLIENT_APP_NAME = "ApplicantScout"
WCL_CREATE_CLIENT_REDIRECT_URL = "http://localhost"
WCL_CLIENTS_URL = "https://www.warcraftlogs.com/api/clients/"
SUPPORT_URL = "https://ko-fi.com/antrakt92"
APP_ICON_PATH = Path(__file__).with_name("assets") / "app_icon.ico"


_WCL_EXAMPLE_PIXMAP_CACHE: tuple[str, QPixmap] | None = None


def _wcl_example_pixmap() -> QPixmap:
    """Return the cached WCL setup example image, loading it once (M2).

    The dialog is built on click (lazy); the cache keeps repeat opens off
    the disk and is keyed by path so asset overrides reload correctly.
    Callers run on the GUI thread.
    """
    global _WCL_EXAMPLE_PIXMAP_CACHE
    wanted = str(WCL_CREATE_CLIENT_EXAMPLE_PATH)
    cached = _WCL_EXAMPLE_PIXMAP_CACHE
    if cached is None or cached[0] != wanted or cached[1].isNull():
        cached = (wanted, QPixmap(wanted))
        _WCL_EXAMPLE_PIXMAP_CACHE = cached
    return cached[1]


class _DeferredUrlOpener(QObject):
    """Marshal a folder open back to the GUI thread (M4-tray)."""

    _openRequested = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._openRequested.connect(self._open)

    def request(self, path: str) -> None:
        self._openRequested.emit(path)

    @staticmethod
    def _open(path: str) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))


_DEFERRED_URL_OPENER: _DeferredUrlOpener | None = None


def _deferred_url_opener() -> _DeferredUrlOpener | None:
    """Lazily create the GUI-affine opener; None without an event loop."""
    global _DEFERRED_URL_OPENER
    app = QApplication.instance()
    if app is None:
        return None
    opener = _DEFERRED_URL_OPENER
    if opener is None:
        opener = _DeferredUrlOpener()
        opener.moveToThread(app.thread())
        _DEFERRED_URL_OPENER = opener
    return opener
SUPPORT_TOOLTIP = "Support ApplicantScout on Ko-fi."
UPDATE_ACCESSIBLE_NAME = "Install ApplicantScout update"
UPDATE_DEFAULT_TOOLTIP = "Install available ApplicantScout update."
UPDATE_INSTALLING_TOOLTIP = "Installing ApplicantScout update..."
CLOSE_SETUP_TOOLTIP = "Close ApplicantScout setup."
CLOSE_TRAY_TOOLTIP = "Hide ApplicantScout settings to tray."
CLOSE_QUIT_TOOLTIP = "Quit ApplicantScout."
SETTINGS_QUIT_BLOCKED_MESSAGE = (
    "Settings were not saved. Fix or revert the pending settings change before quitting."
)
SETTINGS_SAVE_PENDING_MESSAGE = "Saving changes. Try again when saving finishes."
UPDATE_BUSY_CLOSE_MESSAGE = "Update is installing. Wait for it to finish before closing."
CACHE_RESET_BUSY_MESSAGE = (
    "Cache reset is running. Wait for it to finish before closing."
)
CACHE_RESET_ACTION_BLOCKED_MESSAGE = (
    "Another settings action is still running. Wait for it to finish before resetting cache."
)
WCL_CREDENTIAL_TEST_BUSY_MESSAGE = (
    "WCL credential test is running. Wait for it to finish before continuing."
)
SCREENSHOTS_WARNING_DEBOUNCE_MS = 250
SCREENSHOTS_VALIDATION_PENDING_MESSAGE = "Checking Screenshots folder..."
SCREENSHOTS_PATH_PROBE_TIMEOUT_MS = 5000
SCREENSHOTS_PATH_PROBE_TIMEOUT_WARNING = (
    "Screenshots folder warning: path check timed out."
)
SCREENSHOTS_PATH_PROBE_FAILURE_WARNING = (
    "Screenshots folder warning: could not run the isolated path check."
)
# WCL credential save semantics, shared by the first-run and second-run flows:
# Start persists credentials; later edits apply only after Test WCL validates.
WCL_SAVE_HINT_TEXT = (
    "Credentials save when you start the companion; "
    "edited credentials apply after Test WCL succeeds."
)


_SETTINGS_STYLESHEET = """
QDialog#applicantScoutSettings,
QDialog#releaseNotesDialog,
QDialog#wclSetupExampleDialog {
    background-color: #090a0f;
    color: #eee8dd;
    font-family: 'Segoe UI', 'Cantarell', 'Helvetica Neue', sans-serif;
}
#settingsTitleBar {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(40, 38, 36, 255),
        stop: 0.48 rgba(27, 27, 31, 255),
        stop: 1 rgba(16, 18, 24, 255)
    );
    border-top: 1px solid #8b7049;
    border-left: 1px solid #6d583d;
    border-right: 1px solid #6d583d;
    border-bottom: 1px solid #785d3c;
}
#settingsTitle {
    color: #f0e8d7;
    font-weight: 600;
}
#settingsBody {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(16, 18, 25, 255),
        stop: 0.58 rgba(10, 12, 17, 255),
        stop: 1 rgba(6, 7, 11, 255)
    );
    border-left: 1px solid #6d583d;
    border-right: 1px solid #6d583d;
    border-bottom: 1px solid #6d583d;
}
#settingsScroll,
#settingsScroll > QWidget > QWidget {
    background: transparent;
    border: none;
}
#settingsHero {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0 rgba(88, 49, 34, 238),
        stop: 0.62 rgba(44, 32, 28, 232),
        stop: 1 rgba(23, 25, 31, 224)
    );
    border: 1px solid rgba(205, 128, 82, 220);
    border-radius: 6px;
}
#settingsHeroTitle {
    color: #fff5e8;
    font-size: 18px;
    font-weight: 700;
}
#settingsHeroText {
    color: #c8c0b5;
}
#warcraftLogsSection,
#usageStatisticsSection,
#scoutingSection {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 1,
        stop: 0 rgba(25, 27, 35, 244),
        stop: 1 rgba(14, 16, 22, 244)
    );
    border: 1px solid rgba(102, 84, 61, 215);
    border-radius: 6px;
}
#settingsSectionTitle {
    color: #f0c77c;
    font-size: 11px;
    font-weight: 700;
}
#settingsSectionHint,
#usageUnavailableStatus,
#settingsAutosaveHint,
#releaseNotesSubtitle {
    color: #aaa59d;
}
#wclClientsToExampleArrow {
    color: #9b8765;
}
QLabel {
    color: #e8e1d5;
}
QLineEdit,
QComboBox,
QTextBrowser {
    color: #f2eadc;
    background-color: rgba(31, 34, 42, 238);
    border: 1px solid rgba(92, 85, 75, 220);
    border-radius: 4px;
    selection-background-color: #805038;
    selection-color: #ffffff;
    padding: 5px 7px;
}
QLineEdit:hover,
QComboBox:hover,
QTextBrowser:hover {
    border-color: rgba(156, 126, 84, 225);
}
QLineEdit:focus,
QComboBox:focus,
QTextBrowser:focus {
    border: 2px solid #e5cc80;
    padding: 4px 6px;
}
QLineEdit:disabled,
QComboBox:disabled,
QTextBrowser:disabled {
    color: #77746f;
    background-color: rgba(28, 30, 35, 210);
    border-color: rgba(67, 64, 59, 180);
}
QPushButton,
QToolButton {
    color: #e8ded0;
    background-color: rgba(43, 45, 53, 238);
    border: 1px solid rgba(103, 91, 74, 220);
    border-radius: 4px;
    padding: 4px 10px;
}
QPushButton:hover,
QToolButton:hover {
    color: #fff6e6;
    background-color: rgba(72, 63, 51, 244);
    border-color: rgba(185, 145, 83, 230);
}
QPushButton:pressed,
QToolButton:pressed {
    background-color: rgba(112, 69, 46, 250);
    border-color: #d7ad68;
}
QPushButton:focus,
QToolButton:focus,
QCheckBox:focus {
    border: 2px solid #e5cc80;
}
QPushButton:disabled,
QToolButton:disabled {
    color: #77746f;
    background-color: rgba(35, 37, 42, 210);
    border-color: rgba(68, 65, 60, 175);
}
#wclClientsLink {
    color: #d9bb78;
    background: transparent;
    border: 1px solid transparent;
    padding: 1px 2px;
    text-decoration: underline;
}
#wclClientsLink:hover {
    color: #fff2c8;
    background-color: rgba(73, 62, 48, 180);
    border-color: rgba(145, 122, 85, 180);
}
#wclClientsLink:focus {
    color: #fff2c8;
    background-color: rgba(73, 62, 48, 210);
    border: 2px solid #e5cc80;
    padding: 0 1px;
}
#supportApplicantScout {
    color: #ff7b88;
    background: transparent;
    border: 1px solid transparent;
    font-size: 17px;
    font-weight: 600;
    padding: 0 0 1px 0;
}
#supportApplicantScout:hover {
    color: #ff9aa4;
    background-color: #2b171d;
    border-color: #7a3d49;
}
#installUpdate {
    background: transparent;
    border: 1px solid transparent;
    padding: 3px;
}
#installUpdate:hover {
    background-color: #17283c;
    border-color: #4d7198;
}
#settingsClose {
    color: #c8c1b6;
    background: transparent;
    border: 1px solid transparent;
    font-size: 18px;
    padding: 0 0 2px 0;
}
#settingsClose:hover {
    color: #ffffff;
    background-color: #46282a;
    border-color: #8b4a4f;
}
#supportApplicantScout:focus,
#installUpdate:focus,
#settingsClose:focus {
    border: 2px solid #e5cc80;
}
#wclClientsLink:disabled,
#supportApplicantScout:disabled,
#settingsClose:disabled {
    color: #686661;
    background: transparent;
    border-color: transparent;
}
#startCompanion {
    color: #fff7ed;
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(151, 83, 56, 255),
        stop: 1 rgba(91, 49, 37, 255)
    );
    border-color: #de8b60;
    font-weight: 700;
    padding: 6px 14px;
}
#startCompanion:hover {
    background-color: #a85b3d;
    border-color: #edb47d;
}
QCheckBox {
    color: #dfd8cc;
    spacing: 6px;
    padding: 2px;
}
QCheckBox:disabled {
    color: #77746f;
}
#settingsFooter {
    border-top: 1px solid rgba(91, 74, 54, 175);
}
#settingsStatus {
    border-radius: 4px;
    padding: 4px 7px;
}
#settingsStatus[statusState="success"] {
    background-color: rgba(39, 91, 58, 150);
    border: 1px solid rgba(84, 185, 121, 170);
}
#settingsStatus[statusState="warning"] {
    background-color: rgba(78, 60, 29, 180);
    border: 1px solid rgba(170, 132, 61, 190);
}
#settingsStatus[statusState="busy"] {
    background-color: rgba(31, 57, 77, 180);
    border: 1px solid rgba(76, 124, 157, 195);
}
#settingsStatus[statusState="error"] {
    background-color: rgba(82, 35, 39, 185);
    border: 1px solid rgba(171, 72, 79, 195);
}
QMenu {
    color: #eee8dd;
    background-color: #15171d;
    border: 1px solid #8b7049;
    padding: 4px;
}
QMenu::item {
    padding: 5px 22px 5px 9px;
    border-radius: 3px;
}
QMenu::item:selected {
    color: #fff5e8;
    background-color: #684431;
}
QMenu::item:disabled {
    color: #77746f;
}
QScrollBar:vertical {
    background-color: #090b10;
    width: 10px;
    margin: 1px 0;
    border-left: 1px solid rgba(74, 64, 51, 150);
}
QScrollBar::handle:vertical {
    background-color: rgba(105, 91, 72, 230);
    min-height: 28px;
    border: 1px solid rgba(153, 123, 78, 200);
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background-color: rgba(142, 116, 79, 240);
    border-color: rgba(202, 158, 92, 225);
}
QScrollBar::add-line,
QScrollBar::sub-line {
    width: 0;
    height: 0;
    background: none;
    border: none;
}
QScrollBar::add-page,
QScrollBar::sub-page {
    background: none;
}
QToolTip {
    color: #eee8dd;
    background-color: #15171d;
    border: 1px solid #8b7049;
    padding: 6px;
    opacity: 255;
}
"""


def _screenshots_path_probe_program_args(
    path: str,
    token: str,
) -> tuple[str, list[str]]:
    if getattr(sys, "frozen", False):
        return sys.executable, [SCREENSHOTS_PATH_PROBE_ARG, path, token]
    return sys.executable, [
        "-m",
        "applicant_scout.screenshots_path_probe",
        SCREENSHOTS_PATH_PROBE_ARG,
        path,
        token,
    ]


def _decode_screenshots_path_probe_output(raw: bytes) -> str | None:
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or set(payload) != {"warning"}:
        raise ValueError("unexpected path probe payload")
    warning = payload["warning"]
    if warning is not None and not isinstance(warning, str):
        raise ValueError("unexpected path probe warning")
    return warning


def run_bounded_screenshots_path_probe(
    path: Path,
    *,
    timeout_ms: int = SCREENSHOTS_PATH_PROBE_TIMEOUT_MS,
) -> str | None:
    """Validate a path in a killable child process and return its warning."""
    token = uuid.uuid4().hex
    result_path = _screenshots_path_probe_result_path(token)
    program, arguments = _screenshots_path_probe_program_args(str(path), token)
    try:
        completed = subprocess.run(
            [program, *arguments],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(timeout_ms, 1) / 1000,
        )
        if completed.returncode != 0:
            return SCREENSHOTS_PATH_PROBE_FAILURE_WARNING
        return _decode_screenshots_path_probe_output(result_path.read_bytes())
    except subprocess.TimeoutExpired:
        return SCREENSHOTS_PATH_PROBE_TIMEOUT_WARNING
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError, ValueError):
        return SCREENSHOTS_PATH_PROBE_FAILURE_WARNING
    finally:
        try:
            result_path.unlink(missing_ok=True)
        except OSError:
            pass


def _settings_window_title(*, first_run: bool) -> str:
    if first_run:
        return f"ApplicantScout Companion · First-run setup · v{__version__}"
    return f"ApplicantScout Companion · v{__version__}"


def _download_icon(color: str = "#4da3ff") -> QIcon:
    pixmap = QPixmap(20, 20)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color))
    pen.setWidth(2)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawLine(10, 3, 10, 12)
    painter.drawLine(6, 8, 10, 12)
    painter.drawLine(14, 8, 10, 12)
    painter.drawLine(5, 16, 15, 16)
    painter.drawLine(5, 13, 5, 16)
    painter.drawLine(15, 13, 15, 16)
    painter.end()
    return QIcon(pixmap)


def _set_action_help(
    action: QAction,
    *,
    tooltip: str,
    status_tip: str | None = None,
    whats_this: str | None = None,
) -> None:
    action.setToolTip(tooltip)
    action.setStatusTip(status_tip or tooltip)
    action.setWhatsThis(whats_this or status_tip or tooltip)


def _close_button_copy(*, first_run: bool, hide_to_tray: bool) -> tuple[str, str]:
    if first_run:
        return CLOSE_SETUP_TOOLTIP, "Close setup"
    if hide_to_tray:
        return CLOSE_TRAY_TOOLTIP, "Hide settings to tray"
    return CLOSE_QUIT_TOOLTIP, "Quit ApplicantScout"


@dataclass(frozen=True)
class SettingsValues:
    wcl_client_id: str
    wcl_client_secret: str
    region: str
    screenshots_path: str
    metric_preferences: MetricPreferences
    sync_with_wow: bool


@dataclass(frozen=True)
class SettingsUpdateResult:
    message: str
    installer_handoff: bool = False
    installer_launch: object | None = None
    cancelled: bool = False


ActionReturn = str | SettingsUpdateResult
UpdateAction = Callable[[], ActionReturn]


@dataclass(frozen=True)
class _AsyncActionResult:
    button: QAbstractButton | QAction
    message: str
    error: bool = False
    success_payload: object | None = None
    keep_disabled: bool = False
    installer_launch: object | None = None
    cancelled: bool = False


@dataclass(frozen=True)
class _AsyncActionOutcome:
    message: str
    error: bool = False
    success_payload: object | None = None
    keep_disabled: bool = False
    installer_launch: object | None = None
    cancelled: bool = False


class _DialogWorkerDispatcher(QObject):
    usageFinished = Signal(object, int, bool, object)
    actionFinished = Signal(object, str, object)

    @Slot(object, int, bool, object)
    def deliver_usage(
        self, owner_ref: weakref.ReferenceType[SettingsDialog],
        generation: int, success: bool, error: object,
    ) -> None:
        owner = owner_ref()
        if owner is not None:
            try:
                owner.usageConsentSaveFinished.emit(generation, success, error)
            except RuntimeError:
                # An explicit Qt delete can invalidate a still-referenced wrapper.
                pass

    @Slot(object, str, object)
    def deliver_action(
        self, owner_ref: weakref.ReferenceType[SettingsDialog],
        button_name: str, outcome: object,
    ) -> None:
        owner = owner_ref()
        if owner is None or not isinstance(outcome, _AsyncActionOutcome):
            return
        try:
            owner.objectName()  # Reject a wrapper whose C++ dialog was deleted.
            button = getattr(owner, button_name)
            owner._finish_async_action(_AsyncActionResult(
                button, outcome.message, error=outcome.error,
                success_payload=outcome.success_payload,
                keep_disabled=outcome.keep_disabled,
                installer_launch=outcome.installer_launch,
                cancelled=outcome.cancelled,
            ))
        except RuntimeError:
            pass


_DIALOG_WORKER_DISPATCHER: _DialogWorkerDispatcher | None = None


def _dialog_worker_dispatcher(app: QApplication) -> _DialogWorkerDispatcher:
    global _DIALOG_WORKER_DISPATCHER
    dispatcher = _DIALOG_WORKER_DISPATCHER
    if dispatcher is not None:
        try:
            if dispatcher.parent() is app:
                return dispatcher
        except RuntimeError:
            pass  # The previous QApplication has already been destroyed.
    dispatcher = _DialogWorkerDispatcher(app)
    dispatcher.usageFinished.connect(dispatcher.deliver_usage)
    dispatcher.actionFinished.connect(dispatcher.deliver_action)
    _DIALOG_WORKER_DISPATCHER = dispatcher
    return dispatcher


class _SettingsScrollArea(QScrollArea):
    """Expose the full form as the preferred size while allowing runtime shrink."""

    def sizeHint(self) -> QSize:  # type: ignore[override]
        content = self.widget()
        if content is None:
            return super().sizeHint()
        hint = content.sizeHint()
        frame = self.frameWidth() * 2
        viewport = self.viewport()
        parent = self.parentWidget()
        outer = parent.layout() if parent is not None else None
        margins = outer.contentsMargins() if outer is not None else None
        minimum_viewport_width = parent.minimumWidth() if parent is not None else 0
        if margins is not None:
            minimum_viewport_width -= margins.left() + margins.right() + frame
        # Before the first layout the viewport is only ~100px wide. Measure at
        # least the dialog's supported width, without querying its own sizeHint.
        width = max(
            content.minimumSizeHint().width(), minimum_viewport_width,
            viewport.width() if viewport is not None else hint.width(),
        )
        wrapped_height = content.heightForWidth(width)
        return QSize(hint.width() + frame, (wrapped_height if wrapped_height >= 0 else hint.height()) + frame)


class _FittedExampleImage(QLabel):
    """Fit the original screenshot without giving its pixel size to the layout."""

    def __init__(self, pixmap: QPixmap) -> None:
        super().__init__()
        self._source_pixmap = pixmap
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setMinimumSize(1, 1)
        self._fit_pixmap()

    def _fit_pixmap(self) -> None:
        if not self._source_pixmap.isNull():
            self.setPixmap(self._source_pixmap.scaled(
                self.contentsRect().size().boundedTo(self._source_pixmap.size()),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_pixmap()


@dataclass(frozen=True)
class _ScreenshotsValidationResult:
    generation: int
    path: str
    warning: str | None


class ReleaseNotesDialog(QDialog):
    def __init__(
        self,
        release_notes: str,
        parent: QWidget | None = None,
        *,
        defer_markdown: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("releaseNotesDialog")
        # WHY: the dialog is modeless and tracked in a module-level set —
        # without DeleteOnClose every open leaks its widget subtree forever.
        # The destroyed-signal discard in _show_release_notes_dialog drops the
        # strong ref once Qt frees the C++ object.
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setStyleSheet(_SETTINGS_STYLESHEET)
        self.setWindowTitle("ApplicantScout Changelog")
        self.setModal(False)
        self.setMinimumSize(720, 560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        title = QLabel("ApplicantScout Changelog")
        title.setObjectName("releaseNotesTitle")
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(title)

        subtitle = QLabel("Latest companion release notes and earlier changes.")
        subtitle.setObjectName("releaseNotesSubtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        self.notes_browser = QTextBrowser(self)
        self.notes_browser.setObjectName("releaseNotesText")
        self.notes_browser.setReadOnly(True)
        self.notes_browser.setOpenExternalLinks(True)
        # M2: deferred markdown lets the modeless dialog paint first; the
        # default synchronous path preserves long-standing constructor behavior.
        self._pending_markdown: str | None = release_notes if defer_markdown else None
        if defer_markdown:
            self.notes_browser.setMarkdown("Loading…")
        else:
            self.set_notes(release_notes)
        layout.addWidget(self.notes_browser, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def set_notes(self, release_notes: str) -> None:
        """Replace the rendered changelog, cancelling any deferred render."""
        self._pending_markdown = None
        self.notes_browser.setMarkdown(release_notes)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if self._pending_markdown is not None:
            text, self._pending_markdown = self._pending_markdown, None
            self.notes_browser.setMarkdown(text)


def _initial_screenshots_path(cfg: Config) -> str:
    if cfg.screenshots_path_explicit_empty:
        # A saved explicit empty choice reloads as an empty field, not the
        # derived default. Validation for empty is unchanged (it passes).
        return ""
    if cfg.screenshots_path is not None:
        return str(cfg.screenshots_path)
    try:
        return str(screenshots_path_candidate(cfg))
    except ConfigError:
        return str(COMMON_WOW_RETAIL_ROOTS[0] / "Screenshots")


def _cancel_dialog_probe(owner_ref: weakref.ReferenceType[SettingsDialog], *_args: object) -> None:
    owner = owner_ref()
    if owner is not None:
        owner._cancel_screenshots_validation_process()


def _finish_orphaned_probe(process: QProcess, result_path: Path) -> None:
    """Stop a running child before its parent dialog is garbage-collected."""
    try:
        process.finished.disconnect()
        process.errorOccurred.disconnect()
        if process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            process.waitForFinished(1000)
    except RuntimeError:
        pass  # Qt may already have destroyed the child during explicit teardown.
    SettingsDialog._remove_screenshots_validation_result(result_path)


class SettingsDialog(QDialog):
    usageConsentChanged = Signal(bool)
    usageConsentSaveFinished = Signal(int, bool, object)
    valuesChanged = Signal(object)
    credentialsValidated = Signal(object)
    quitRequested = Signal()
    updateStarted = Signal()
    updateFinished = Signal(bool)
    updateCompleted = Signal()
    updateHandoffStarted = Signal(str, object)
    changelogRequested = Signal()
    wowSyncRepairRequested = Signal()
    def __init__(
        self,
        cfg: Config,
        *,
        first_run: bool = False,
        credential_tester: CredentialTester | None = None,
        open_logs: SimpleAction | None = None,
        clear_cache: SimpleAction | None = None,
        check_updates: UpdateAction | None = None,
        cancel_update: Callable[[], bool] | None = None,
        settings_apply_idle: Callable[[], bool] | None = None,
        hide_to_tray_on_close: bool = True,
        usage_client: UsageClient | None = None,
        wow_startup_state: Callable[[], str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("applicantScoutSettings")
        self.setStyleSheet(_SETTINGS_STYLESHEET)
        self._first_run = first_run
        self._usage_client = usage_client
        self._wow_startup_state = wow_startup_state
        self._wow_sync_repair_pending = False
        self._hide_to_tray_on_close = hide_to_tray_on_close
        self._update_in_progress = False
        self._cache_action_in_progress = False
        self._credential_test_in_progress = False
        self._credential_success_waiting_for_path: str | None = None
        self.start_button: QPushButton | None = None
        self.setup_quit_button: QPushButton | None = None
        self._credential_tester = credential_tester
        self._open_logs = open_logs
        self._clear_cache = clear_cache
        self._check_updates = check_updates
        self._cancel_update = cancel_update
        self._settings_apply_idle = settings_apply_idle
        self._update_cancel_requested = False
        self._last_values_apply_succeeded = True
        self._last_emitted_values: SettingsValues | None = None
        self._initial_values: SettingsValues | None = None
        # M3: last screenshots path the probe completed for. The saved path is
        # trusted until edited, so unrelated saves are never gated on a probe
        # for a path the user already reverted or never changed.
        self._last_ready_screenshots_path: str | None = None
        # First-run region: whether the user explicitly browsed/typed the
        # Screenshots field. An untouched default counts as "not set" (soft)
        # on Start; explicit edits keep hard validation.
        self._screenshots_path_touched = False
        self._usage_consent_generation = 0
        self._wcl_example_dialog: QDialog | None = None
        self._latest_update_version: str | None = None
        self._last_update_progress: UpdateProgress | None = None
        self.usageConsentSaveFinished.connect(self._finish_usage_consent_save)
        self._title_drag_offset: QPoint | None = None
        gui_app = QApplication.instance()
        if isinstance(gui_app, QApplication):
            gui_app.screenRemoved.connect(self._on_screen_topology_changed)
            gui_app.primaryScreenChanged.connect(self._on_screen_topology_changed)
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(700)
        self._autosave_timer.timeout.connect(self._emit_values_changed_if_valid)
        self._pending_screenshots_warning_path = ""
        self._screenshots_warning_path = ""
        self._screenshots_warning_text: str | None = None
        self._screenshots_validation_generation = 0
        self._screenshots_validation_started_generation: int | None = None
        self._screenshots_validation_ready_generation: int | None = None
        self._screenshots_validation_required_generation: int | None = None
        self._screenshots_validation_waiting_autosave = False
        self._screenshots_validation_process: QProcess | None = None
        self._screenshots_validation_process_generation: int | None = None
        self._screenshots_validation_process_path = ""
        self._screenshots_validation_process_result_path: Path | None = None
        self._screenshots_validation_gc_finalizer: weakref.finalize | None = None
        self._screenshots_validation_process_timeout = QTimer(self)
        self._screenshots_validation_process_timeout.setSingleShot(True)
        self._screenshots_validation_process_timeout.setInterval(
            SCREENSHOTS_PATH_PROBE_TIMEOUT_MS
        )
        self._screenshots_validation_process_timeout.timeout.connect(
            self._handle_screenshots_validation_timeout
        )
        cancel_probe = partial(_cancel_dialog_probe, weakref.ref(self))
        self.destroyed.connect(cancel_probe)
        self._screenshots_warning_timer = QTimer(self)
        self._screenshots_warning_timer.setSingleShot(True)
        self._screenshots_warning_timer.setInterval(SCREENSHOTS_WARNING_DEBOUNCE_MS)
        self._screenshots_warning_timer.timeout.connect(
            self._flush_screenshots_warning
        )

        window_title = _settings_window_title(first_run=first_run)
        self.setWindowTitle(window_title)
        self.setModal(first_run)
        self.setMinimumWidth(560)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)
        outer.addWidget(self._build_title_bar(window_title))

        body = QWidget(self)
        body.setObjectName("settingsBody")
        root = QVBoxLayout(body)
        root.setContentsMargins(14, 13, 14, 14)
        root.setSpacing(9)
        root.setAlignment(Qt.AlignmentFlag.AlignTop)

        if first_run:
            hero = QWidget(body)
            hero.setObjectName("settingsHero")
            hero_layout = QVBoxLayout(hero)
            hero_layout.setContentsMargins(14, 11, 14, 12)
            hero_layout.setSpacing(3)
            hero_title = QLabel("Connect ApplicantScout", hero)
            hero_title.setObjectName("settingsHeroTitle")
            hero_layout.addWidget(hero_title)
            intro = QLabel(
                "Add Warcraft Logs credentials and your WoW Screenshots folder."
            )
            intro.setObjectName("settingsHeroText")
            intro.setWordWrap(True)
            hero_layout.addWidget(intro)
            root.addWidget(hero)

        usage_built = build_usage_section(
            body,
            consent_checked=bool(usage_client and usage_client.consent_enabled),
            consent_enabled=usage_client is not None,
            show_unavailable=usage_client is not None
            and not usage_client.collection_available,
        )
        usage_section = usage_built.section
        self.usage_check = usage_built.consent_check
        self.usage_check.toggled.connect(self._change_usage_consent)
        usage_privacy = usage_built.privacy_link

        display_client_id = getattr(cfg, "draft_wcl_client_id", "") or cfg.wcl_client_id
        display_client_secret = (
            getattr(cfg, "draft_wcl_client_secret", "") or cfg.wcl_client_secret
        )

        wcl_built = build_wcl_section(
            body,
            client_id=display_client_id,
            client_secret=display_client_secret,
            region=cfg.region,
            create_client_redirect_url=WCL_CREATE_CLIENT_REDIRECT_URL,
        )
        wcl_section = wcl_built.section
        root.addWidget(wcl_section)

        self.wcl_clients_link = wcl_built.clients_link
        self.wcl_clients_link.clicked.connect(self._open_wcl_clients)
        self.wcl_example_arrow = wcl_built.example_arrow
        self.wcl_example_button = wcl_built.example_button
        self.wcl_example_button.clicked.connect(self._show_wcl_setup_example)

        self.client_id_edit = wcl_built.client_id_edit

        self.client_secret_edit = wcl_built.client_secret_edit
        self.reveal_secret_button = wcl_built.reveal_secret_button
        self.reveal_secret_button.toggled.connect(self._set_client_secret_visible)
        self._set_client_secret_visible(False)
        QWidget.setTabOrder(self.client_secret_edit, self.reveal_secret_button)
        # The section builder parents the reveal button to the secret row but
        # does not insert it into the row layout; attach it here so the
        # "Show" toggle is actually displayed next to the secret field.
        _secret_row = self.client_secret_edit.parentWidget()
        _secret_layout = _secret_row.layout() if _secret_row is not None else None
        if (
            _secret_layout is not None
            and _secret_layout.indexOf(self.reveal_secret_button) == -1
        ):
            _secret_layout.addWidget(self.reveal_secret_button)

        self.region_combo = wcl_built.region_combo
        # WCL hint region: one save-semantics line in both first-run and
        # second-run flows (Start persists; edits apply after Test WCL).
        self.wcl_save_hint = QLabel(WCL_SAVE_HINT_TEXT, wcl_section)
        self.wcl_save_hint.setObjectName("wclSaveHint")
        self.wcl_save_hint.setWordWrap(True)
        self.wcl_save_hint.setToolTip(WCL_SAVE_HINT_TEXT)
        self.wcl_save_hint.setAccessibleName("Warcraft Logs credential save policy")
        self.wcl_save_hint.setAccessibleDescription(WCL_SAVE_HINT_TEXT)
        wcl_layout = wcl_section.layout()
        assert wcl_layout is not None
        wcl_layout.addWidget(self.wcl_save_hint)

        scouting_section, scouting_root = _settings_section(
            body,
            object_name="scoutingSection",
            title="SCOUTING",
            hint="",
        )
        root.addWidget(scouting_section)
        scouting_form = QFormLayout()
        scouting_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        scouting_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
        )
        scouting_form.setHorizontalSpacing(12)
        scouting_form.setVerticalSpacing(8)
        scouting_root.addLayout(scouting_form)

        paths_built = build_paths_section(
            scouting_section, initial_path=_initial_screenshots_path(cfg)
        )
        self.screenshots_edit = paths_built.screenshots_edit
        self._last_ready_screenshots_path = self.screenshots_edit.text().strip()
        self.screenshots_edit.textChanged.connect(self._handle_screenshots_text_changed)
        self.browse_button = paths_built.browse_button
        self.browse_button.clicked.connect(self._browse_screenshots)
        scouting_form.addRow("Screenshots", paths_built.row)

        metrics_row = QWidget(scouting_section)
        metrics_layout = QHBoxLayout(metrics_row)
        metrics_layout.setContentsMargins(0, 0, 0, 0)
        metrics_layout.setSpacing(8)
        prefs = cfg.metric_preferences
        self.mplus_check = QCheckBox("M+")
        self.mplus_check.setObjectName("fetchMplus")
        self.mplus_check.setToolTip("Fetch and show Mythic+ dungeon parses.")
        self.mplus_check.setAccessibleName("Fetch Mythic Plus data")
        self.mplus_check.setAccessibleDescription(
            "Fetch and show Mythic+ dungeon parses."
        )
        self.mplus_check.setChecked(prefs.mplus)
        self.raid_normal_check = QCheckBox("Normal")
        self.raid_normal_check.setObjectName("fetchRaidNormal")
        self.raid_normal_check.setToolTip("Fetch and show Normal raid parses.")
        self.raid_normal_check.setAccessibleName("Fetch Normal raid data")
        self.raid_normal_check.setAccessibleDescription(
            "Fetch and show Normal raid parses."
        )
        self.raid_normal_check.setChecked(prefs.raid_normal)
        self.raid_heroic_check = QCheckBox("Heroic")
        self.raid_heroic_check.setObjectName("fetchRaidHeroic")
        self.raid_heroic_check.setToolTip("Fetch and show Heroic raid parses.")
        self.raid_heroic_check.setAccessibleName("Fetch Heroic raid data")
        self.raid_heroic_check.setAccessibleDescription(
            "Fetch and show Heroic raid parses."
        )
        self.raid_heroic_check.setChecked(prefs.raid_heroic)
        self.raid_mythic_check = QCheckBox("Mythic")
        self.raid_mythic_check.setObjectName("fetchRaidMythic")
        self.raid_mythic_check.setToolTip("Fetch and show Mythic raid parses.")
        self.raid_mythic_check.setAccessibleName("Fetch Mythic raid data")
        self.raid_mythic_check.setAccessibleDescription(
            "Fetch and show Mythic raid parses."
        )
        self.raid_mythic_check.setChecked(prefs.raid_mythic)
        for checkbox in (
            self.raid_normal_check,
            self.raid_heroic_check,
            self.raid_mythic_check,
            self.mplus_check,
        ):
            metrics_layout.addWidget(checkbox)
        metrics_layout.addStretch(1)
        scouting_form.addRow("Parses", metrics_row)

        self.sync_with_wow_check = QCheckBox("Start and stop with WoW")
        self.sync_with_wow_check.setObjectName("syncWithWow")
        self.sync_with_wow_check.setToolTip(
            "Open Companion when WoW starts and close it when WoW exits. "
            "At Windows sign-in, only a hidden watcher starts; the Companion "
            "window stays closed until WoW runs."
        )
        self.sync_with_wow_check.setAccessibleName("Synchronize with WoW")
        self.sync_with_wow_check.setAccessibleDescription(
            self.sync_with_wow_check.toolTip()
        )
        self.sync_with_wow_check.setChecked(cfg.sync_with_wow)
        scouting_form.addRow("", self.sync_with_wow_check)

        self._wow_startup_warning_row = QWidget(self)
        startup_layout = QHBoxLayout(self._wow_startup_warning_row)
        startup_layout.setContentsMargins(0, 0, 0, 0)
        self.wow_startup_status_label = QLabel(self._wow_startup_warning_row)
        self.wow_startup_status_label.setWordWrap(True)
        self.wow_startup_status_label.setAccessibleName("WoW launch watcher status")
        startup_layout.addWidget(self.wow_startup_status_label, 1)
        self.wow_startup_repair_button = QPushButton(
            "Enable watcher", self._wow_startup_warning_row
        )
        self.wow_startup_repair_button.setToolTip(
            "Allow Windows to start the hidden WoW watcher at sign-in. "
            "This does not open Companion until WoW starts."
        )
        self.wow_startup_repair_button.clicked.connect(self._request_wow_sync_repair)
        startup_layout.addWidget(self.wow_startup_repair_button)
        scouting_form.addRow(self._wow_startup_warning_row)
        self.sync_with_wow_check.toggled.connect(self.refresh_wow_sync_status)
        self._wow_startup_status_timer = QTimer(self)
        self._wow_startup_status_timer.setInterval(3000)
        self._wow_startup_status_timer.timeout.connect(self._poll_wow_startup_status)
        self.refresh_wow_sync_status()

        root.addWidget(usage_section)

        footer = QWidget(self)
        footer.setObjectName("settingsFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(0, 9, 0, 0)
        footer_layout.setSpacing(8)
        updates_built = build_updates_section(footer)
        self.status_label = updates_built.status_label
        self.cancel_update_button = updates_built.cancel_button
        self.support_button = QToolButton(footer)
        self.support_button.setObjectName("supportApplicantScout")
        self.support_button.setText("♡")
        _set_tooltip_and_accessibility(
            self.support_button,
            tooltip=SUPPORT_TOOLTIP,
            accessible_name="Support ApplicantScout",
            accessible_description="Open Ko-fi support for ApplicantScout.",
        )
        self.support_button.setFixedSize(26, 24)
        self.support_button.clicked.connect(self._open_support)
        footer_layout.addWidget(self.support_button)
        self.autosave_hint = QLabel(
            "Saved when you start" if first_run else "Valid changes save automatically", footer
        )
        self.autosave_hint.setObjectName("settingsAutosaveHint")
        self.autosave_hint.setAccessibleName("Settings save status")
        self.autosave_hint.setAccessibleDescription(
            "Settings are saved when you start the companion. The usage statistics choice saves immediately."
            if first_run else "Valid settings changes save automatically."
        )
        footer_layout.addWidget(self.autosave_hint, stretch=1)
        footer_layout.addWidget(self.status_label, stretch=1)
        self.cancel_update_button.clicked.connect(self._cancel_update_download)
        footer_layout.addWidget(self.cancel_update_button)
        self.test_button = QPushButton("Test WCL", footer)
        self.test_button.setObjectName("testWcl")
        _set_tooltip_and_accessibility(
            self.test_button,
            tooltip="Validate the current Warcraft Logs credentials.",
            accessible_name="Test Warcraft Logs credentials",
        )
        self.test_button.clicked.connect(self._test_credentials)
        footer_layout.addWidget(self.test_button)
        footer_layout.addWidget(self._build_more_actions_button(footer))
        actions = QWidget(self)
        actions.setObjectName("settingsActions")
        actions_root = QVBoxLayout(actions)
        actions_root.setContentsMargins(14, 0, 14, 14)
        actions_root.setSpacing(8)
        actions_root.addWidget(footer)

        if first_run:
            buttons = QHBoxLayout()
            buttons.setSpacing(8)
            buttons.addStretch(1)
            self.setup_quit_button = QPushButton("Quit setup")
            self.setup_quit_button.setObjectName("quitApplicantScout")
            _set_tooltip_and_accessibility(
                self.setup_quit_button,
                tooltip="Quit ApplicantScout without completing setup.",
                accessible_name="Quit ApplicantScout setup",
            )
            self.setup_quit_button.clicked.connect(self.reject)
            buttons.addWidget(self.setup_quit_button)
            self.start_button = QPushButton("Start companion")
            self.start_button.setObjectName("startCompanion")
            _set_tooltip_and_accessibility(
                self.start_button,
                tooltip="Validate these settings and start ApplicantScout.",
                accessible_name="Start ApplicantScout companion",
            )
            self.start_button.setDefault(True)
            self.start_button.clicked.connect(self.accept)
            buttons.addWidget(self.start_button)
            actions_root.addLayout(buttons)
        self.body_scroll = _SettingsScrollArea(self)
        self.body_scroll.setObjectName("settingsScroll")
        self.body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.body_scroll.setWidgetResizable(True)
        self.body_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.body_scroll.setWidget(body)
        outer.addWidget(self.body_scroll, stretch=1)
        outer.addWidget(actions)
        focus_order = (
            self.client_id_edit, self.client_secret_edit, self.reveal_secret_button,
            self.region_combo, self.wcl_clients_link, self.wcl_example_button,
            self.screenshots_edit, self.browse_button, self.raid_normal_check,
            self.raid_heroic_check, self.raid_mythic_check, self.mplus_check,
            self.sync_with_wow_check, self.usage_check, usage_privacy,
            self.support_button, self.cancel_update_button, self.test_button,
            self.more_actions_button,
        )
        for current, following in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(current, following)
        self._connect_value_change_signals()
        # M3 baseline: unrelated-save detection compares against the latest
        # emit, falling back to the opening snapshot on a fresh dialog.
        self._initial_values = self.values()
        self._schedule_screenshots_warning(self.screenshots_edit.text())
        self.client_id_edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.installEventFilter(self)

    def _build_title_bar(self, title: str) -> QWidget:
        title_bar = QWidget(self)
        self.title_bar = title_bar
        title_bar.setObjectName("settingsTitleBar")
        title_layout = QHBoxLayout(title_bar)
        title_layout.setContentsMargins(8, 4, 6, 4)
        title_layout.setSpacing(8)

        self.title_icon = QLabel(title_bar)
        self.title_icon.setObjectName("settingsTitleIcon")
        icon = QIcon(str(APP_ICON_PATH))
        if not icon.isNull():
            self.title_icon.setPixmap(icon.pixmap(16, 16))
        title_layout.addWidget(self.title_icon)

        self.title_label = QLabel(title, title_bar)
        self.title_label.setObjectName("settingsTitle")
        title_layout.addWidget(self.title_label, stretch=1)

        self.update_button = QToolButton(title_bar)
        self.update_button.setObjectName("installUpdate")
        self.update_button.setText("")
        self.update_button.setIcon(_download_icon())
        _set_tooltip_and_accessibility(
            self.update_button,
            tooltip=UPDATE_DEFAULT_TOOLTIP,
            accessible_name=UPDATE_ACCESSIBLE_NAME,
        )
        self.update_button.setFixedSize(30, 26)
        self.update_button.hide()
        self.update_button.clicked.connect(self._check_for_updates)
        title_layout.addWidget(self.update_button)

        self.close_button = QToolButton(title_bar)
        self.close_button.setObjectName("settingsClose")
        self.close_button.setText("×")
        close_tooltip, close_accessible_name = _close_button_copy(
            first_run=self._first_run,
            hide_to_tray=self._hide_to_tray_on_close,
        )
        _set_tooltip_and_accessibility(
            self.close_button,
            tooltip=close_tooltip,
            accessible_name=close_accessible_name,
        )
        self.close_button.setFixedSize(30, 26)
        self.close_button.clicked.connect(self.close)
        title_layout.addWidget(self.close_button)

        for widget in (title_bar, self.title_icon, self.title_label):
            widget.installEventFilter(self)
        return title_bar

    def _build_more_actions_button(self, parent: QWidget) -> QToolButton:
        self.more_actions_button = QToolButton(parent)
        self.more_actions_button.setObjectName("settingsMoreActions")
        self.more_actions_button.setText("More")
        _set_tooltip_and_accessibility(
            self.more_actions_button,
            tooltip=(
                "Open logs, view the changelog, reset cached data, or quit ApplicantScout."
            ),
            accessible_name="More settings actions",
        )
        self.more_actions_button.setPopupMode(
            QToolButton.ToolButtonPopupMode.InstantPopup
        )
        actions_menu = QMenu(self.more_actions_button)
        self.logs_action = QAction("Open logs", self.more_actions_button)
        self.logs_action.setObjectName("openLogs")
        _set_action_help(
            self.logs_action,
            tooltip="Open ApplicantScout logs.",
            status_tip="Open the ApplicantScout log folder.",
            whats_this="Open the folder containing companion logs.",
        )
        self.logs_action.triggered.connect(self._open_log_folder)
        actions_menu.addAction(self.logs_action)
        self.changelog_action = QAction("View changelog", self.more_actions_button)
        self.changelog_action.setObjectName("viewChangelog")
        _set_action_help(
            self.changelog_action,
            tooltip="View the ApplicantScout changelog.",
            status_tip="Open the ApplicantScout changelog.",
            whats_this="Open recent companion release notes and changelog entries.",
        )
        self.changelog_action.triggered.connect(self._request_changelog)
        actions_menu.addAction(self.changelog_action)
        self.cache_action = QAction("Reset cached data", self.more_actions_button)
        self.cache_action.setObjectName("clearCache")
        _set_action_help(
            self.cache_action,
            tooltip="Reset cached Warcraft Logs and RaiderIO data.",
            status_tip="Reset cached companion data.",
            whats_this="Clear cached Warcraft Logs, OAuth, and RaiderIO local data.",
        )
        self.cache_action.triggered.connect(self._clear_cache_dir)
        actions_menu.addAction(self.cache_action)
        actions_menu.addSeparator()
        self.quit_action = QAction("Quit ApplicantScout", self.more_actions_button)
        self.quit_action.setObjectName("quitApplicantScout")
        _set_action_help(
            self.quit_action,
            tooltip="Quit ApplicantScout.",
            status_tip="Quit ApplicantScout.",
            whats_this="Quit the companion instead of hiding settings to the tray.",
        )
        self.quit_action.triggered.connect(self._request_full_quit)
        actions_menu.addAction(self.quit_action)
        self.more_actions_button.setMenu(actions_menu)
        return self.more_actions_button

    def _request_changelog(self) -> None:
        self.changelogRequested.emit()

    # P7: kept inline — the secret-masking branch and the title-bar drag
    # state both read and write live dialog widgets and geometry, so a
    # helper would need the whole dialog as mutable env for no real gain.
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # type: ignore[override]
        if watched is self and event.type() in (
            QEvent.Type.Hide,
            QEvent.Type.WindowDeactivate,
        ):
            self.reveal_secret_button.setChecked(False)
        title_widgets = (
            getattr(self, "title_bar", None),
            getattr(self, "title_icon", None),
            getattr(self, "title_label", None),
        )
        if watched in title_widgets and isinstance(event, QMouseEvent):
            if (
                event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
            ):
                self._title_drag_offset = (
                    event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                )
                event.accept()
                return True
            if (
                event.type() == QEvent.Type.MouseMove
                and self._title_drag_offset is not None
                and event.buttons() & Qt.MouseButton.LeftButton
            ):
                self.move(event.globalPosition().toPoint() - self._title_drag_offset)
                event.accept()
                return True
            if event.type() == QEvent.Type.MouseButtonRelease:
                was_dragging = self._title_drag_offset is not None
                self._title_drag_offset = None
                if was_dragging:
                    self._clamp_runtime_geometry()
        return super().eventFilter(watched, event)

    def _clamp_runtime_geometry(self) -> None:
        geometry = self.geometry()
        screens = tuple(QApplication.screens())
        clamped = clamp_geometry_to_screens(
            geometry.x(),
            geometry.y(),
            geometry.width(),
            geometry.height(),
            screens=screens,
            primary_screen=QApplication.primaryScreen(),
            preserve_grabbable_geometry=True,
            grabbable_height_px=self.title_bar.height(),
        )
        title_height = max(1, self.title_bar.height())
        best_title_overlap = 0
        best_bounds = None
        for screen in screens:
            bounds = screen.availableGeometry()
            overlap_x = max(
                0,
                min(geometry.right() + 1, bounds.right() + 1)
                - max(geometry.x(), bounds.x()),
            )
            overlap_y = max(
                0,
                min(geometry.y() + title_height, bounds.bottom() + 1)
                - max(geometry.y(), bounds.y()),
            )
            title_overlap = overlap_x * overlap_y
            if title_overlap > best_title_overlap:
                best_title_overlap = title_overlap
                best_bounds = bounds
        if best_bounds is None:
            primary = QApplication.primaryScreen()
            best_bounds = primary.availableGeometry() if primary is not None else None
        if best_bounds is not None and best_bounds.width() > 0:
            narrow = best_bounds.width() < 560
            self.setMinimumWidth(min(560, best_bounds.width()))
            self.body_scroll.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAsNeeded
                if narrow else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            )
        if best_bounds is not None and (
            geometry.width() > best_bounds.width()
            or geometry.height() > best_bounds.height()
        ):
            clamped = clamp_rect_to_bounds(
                geometry.x(),
                geometry.y(),
                geometry.width(),
                geometry.height(),
                best_bounds,
            )
        if clamped != (
            geometry.x(),
            geometry.y(),
            geometry.width(),
            geometry.height(),
        ):
            self.setGeometry(*clamped)

    def _on_screen_topology_changed(self, _screen: object | None = None) -> None:
        # Defer until Qt has published the replacement screens/primary screen.
        QTimer.singleShot(0, self, self._clamp_runtime_geometry)

    def showEvent(self, event):  # type: ignore[override]
        self._clamp_runtime_geometry()
        super().showEvent(event)
        self.refresh_wow_sync_status()
        if self._wow_startup_state is not None and not self._first_run:
            self._wow_startup_status_timer.start()
        if (
            self._screenshots_validation_ready_generation
            != self._screenshots_validation_generation
        ):
            self._start_screenshots_validation(self.screenshots_edit.text().strip())

    def _poll_wow_startup_status(self) -> None:
        if self.isVisible():
            self.refresh_wow_sync_status()
        else:
            self._wow_startup_status_timer.stop()

    def refresh_wow_sync_status(self) -> None:
        if (
            self._first_run
            or self._wow_startup_state is None
            or not self.sync_with_wow_check.isChecked()
        ):
            self._wow_startup_warning_row.hide()
            return
        if self._wow_sync_repair_pending:
            message = "Enabling background WoW detection…"
            state = "pending"
        else:
            try:
                state = self._wow_startup_state()
            except OSError:
                state = "unknown"
            message = {
                "enabled": "",
                "disabled": "Windows has blocked the WoW launch watcher.",
                "missing": "The WoW launch watcher is not set up.",
                "unsupported": "Automatic WoW detection requires Windows.",
            }.get(state, "Could not check the WoW launch watcher.")
        self.wow_startup_status_label.setText(message)
        self._wow_startup_warning_row.setVisible(bool(message))
        self.wow_startup_repair_button.setText(
            "Enable watcher" if state == "disabled" else "Repair watcher"
        )
        self.wow_startup_repair_button.setVisible(state != "unsupported")
        self.wow_startup_repair_button.setEnabled(
            not self._wow_sync_repair_pending and self._settings_interactions_enabled()
        )

    def set_wow_sync_repair_pending(self, pending: bool) -> None:
        self._wow_sync_repair_pending = pending
        self.refresh_wow_sync_status()

    def _request_wow_sync_repair(self) -> None:
        if (
            self.sync_with_wow_check.isChecked()
            and not self._wow_sync_repair_pending
            and self._settings_interactions_enabled()
        ):
            self.wowSyncRepairRequested.emit()

    def _change_usage_consent(self, enabled: bool) -> None:
        # L1: the checkbox already reflects the choice (optimistic UI); the
        # disk write runs off the GUI thread and the result is marshalled back
        # via usageConsentSaveFinished. Rapid toggles are generation-guarded so
        # only the latest outcome touches the UI.
        client = self._usage_client
        if client is None:
            return
        self._usage_consent_generation += 1
        generation = self._usage_consent_generation
        # Intent belongs to the client and is registered before thread scheduling;
        # an older worker must never re-enable a later revoked choice.
        request = client.request_consent(enabled) if isinstance(client, UsageClient) else None
        owner_ref = weakref.ref(self)
        app = QApplication.instance()
        dispatcher = _dialog_worker_dispatcher(app) if isinstance(app, QApplication) else None

        def _complete(success: bool, error: Exception | None) -> None:
            if dispatcher is None:
                owner = owner_ref()
                if owner is not None:
                    owner.usageConsentSaveFinished.emit(generation, success, error)
            else:
                try:
                    dispatcher.usageFinished.emit(owner_ref, generation, success, error)
                except RuntimeError:
                    pass  # QApplication may have closed while the worker ran.

        def _launch_failed() -> None:
            if request is not None and not client.fail_consent_request(request):
                return  # Newer intent or a closed client already owns the state.
            _complete(False, _UsageConsentWorkerUnavailable())

        def _worker() -> None:
            try:
                if request is None:
                    client.set_consent(enabled)
                elif not client.apply_consent(request):
                    return  # Retired client-owned intent, including dialog reopen.
            except Exception as exc:  # noqa: BLE001 - report, never break the GUI
                success, error = False, exc
            else:
                success, error = True, None
            _complete(success, error)

        if request is not None and not request.needs_write:
            if client.complete_consent_noop(request):
                _complete(True, None)
            return
        if dispatcher is None:
            _launch_failed()
            return
        try:
            worker = threading.Thread(
                target=_worker,
                name="ApplicantScoutUsageConsent",
                daemon=True,
            )
            worker.start()
        except Exception:  # noqa: BLE001 - never move disk work onto the GUI thread
            _launch_failed()

    @Slot(int, bool, object)
    def _finish_usage_consent_save(
        self, generation: int, success: bool, error: object
    ) -> None:
        if generation != self._usage_consent_generation:
            return
        if success:
            self.usageConsentChanged.emit(self.usage_check.isChecked())
            return
        client = self._usage_client
        if client is not None and self.usage_check.isChecked() != client.consent_enabled:
            with QSignalBlocker(self.usage_check):
                self.usage_check.setChecked(client.consent_enabled)
        message = (
            "Usage reporting is off for this session, but the preference could not be saved. "
            "The previous choice may return after restart. "
        )
        if isinstance(error, _UsageConsentWorkerUnavailable):
            message += "The background task is unavailable. Retry your choice when it is available."
        else:
            message += "Check that your Windows settings folder is writable."
        self.set_status(message, error=True)
        self.usageConsentChanged.emit(False)

    def values(self) -> SettingsValues:
        return SettingsValues(
            wcl_client_id=self.client_id_edit.text().strip(),
            wcl_client_secret=self.client_secret_edit.text().strip(),
            region=self.region_combo.currentText().strip().upper() or "EU",
            screenshots_path=self.screenshots_edit.text().strip(),
            metric_preferences=MetricPreferences(
                mplus=self.mplus_check.isChecked(),
                raid_normal=self.raid_normal_check.isChecked(),
                raid_heroic=self.raid_heroic_check.isChecked(),
                raid_mythic=self.raid_mythic_check.isChecked(),
            ),
            sync_with_wow=self.sync_with_wow_check.isChecked(),
        )

    def set_update_available(self, latest_version: str | None) -> None:
        self._latest_update_version = latest_version
        if latest_version:
            _set_tooltip_and_accessibility(
                self.update_button,
                tooltip=f"Install ApplicantScout Companion {latest_version}.",
                accessible_name=UPDATE_ACCESSIBLE_NAME,
            )
            self.update_button.show()
            return
        self.update_button.hide()
        _set_tooltip_and_accessibility(
            self.update_button,
            tooltip=UPDATE_DEFAULT_TOOLTIP,
            accessible_name=UPDATE_ACCESSIBLE_NAME,
        )

    def set_update_in_progress(self, in_progress: bool) -> None:
        if in_progress == self._update_in_progress:
            self._refresh_settings_interaction_state()
            return
        self._update_in_progress = in_progress
        self._update_cancel_requested = False
        if not in_progress:
            self._last_update_progress = None
        self.cancel_update_button.setVisible(in_progress and self._cancel_update is not None)
        self.cancel_update_button.setEnabled(in_progress)
        if in_progress and self._is_install_phase(self._last_update_progress):
            # Handoff is already installing: hide cancel at setup instead of
            # showing it until the first progress tick (display-only; the
            # click path stays safe via cancel()->False).
            self.cancel_update_button.setVisible(False)
            self.cancel_update_button.setEnabled(False)
            assert self._last_update_progress is not None
            self._render_installing_button(self._last_update_progress)
        if in_progress:
            self._credential_success_waiting_for_path = None
            self._autosave_timer.stop()
        self._refresh_settings_interaction_state()
        if in_progress:
            self.update_button.show()
            if not self._is_install_phase(self._last_update_progress):
                _set_tooltip_and_accessibility(
                    self.update_button,
                    tooltip=UPDATE_INSTALLING_TOOLTIP,
                    accessible_name=UPDATE_ACCESSIBLE_NAME,
                )
        elif self.update_button.isHidden():
            _set_tooltip_and_accessibility(
                self.update_button,
                tooltip=UPDATE_DEFAULT_TOOLTIP,
                accessible_name=UPDATE_ACCESSIBLE_NAME,
            )
        else:
            self.set_update_available(self._latest_update_version)
            self._refresh_settings_interaction_state()

    @staticmethod
    def _is_install_phase(progress: UpdateProgress | None) -> bool:
        return progress is not None and progress.phase == "installing"

    @staticmethod
    def _install_percent(progress: UpdateProgress) -> int | None:
        # Same integer math as ui_text.format_update_install backing
        # UpdateProgress.message, so the button percent always matches the
        # visible status text.
        if not progress.total_bytes:
            return None
        return min(100, progress.downloaded_bytes * 100 // progress.total_bytes)

    def _render_installing_button(self, progress: UpdateProgress) -> None:
        """Installing tooltip + accessible text with percent parity."""
        percent = self._install_percent(progress)
        installing_tip = (
            f"Installing ApplicantScout update… {percent}%"
            if percent is not None
            else UPDATE_INSTALLING_TOOLTIP
        )
        _set_tooltip_and_accessibility(
            self.update_button,
            tooltip=installing_tip,
            accessible_name=UPDATE_ACCESSIBLE_NAME,
        )

    def set_update_progress(self, progress: UpdateProgress) -> None:
        self._last_update_progress = progress
        if not self._update_in_progress:
            return
        cancellable = progress.phase != "installing" and self._cancel_update is not None
        self.cancel_update_button.setVisible(cancellable)
        self.cancel_update_button.setEnabled(cancellable and not self._update_cancel_requested)
        if progress.phase == "installing":
            self._render_installing_button(progress)
        if not self._update_cancel_requested:
            self._set_status(progress.message, busy=True)

    def _cancel_update_download(self) -> None:
        if self._cancel_update is None or not self._update_in_progress:
            return
        if self._cancel_update():
            self._update_cancel_requested = True
            self.cancel_update_button.setEnabled(False)
            self._set_status("Cancelling download…", busy=True)
        else:
            self.cancel_update_button.hide()

    def _settings_interactions_enabled(self) -> bool:
        return not self._update_in_progress and not self._cache_action_in_progress

    def _refresh_settings_interaction_state(self) -> None:
        enabled = self._settings_interactions_enabled()
        self.update_button.setEnabled(enabled)
        self._set_settings_controls_enabled(enabled)
        if (
            enabled
            and self._screenshots_validation_waiting_autosave
            and self._screenshots_validation_ready_generation
            == self._screenshots_validation_generation
        ):
            self._screenshots_validation_waiting_autosave = False
            self._autosave_timer.start()

    def _set_settings_controls_enabled(self, enabled: bool) -> None:
        if not enabled:
            self.reveal_secret_button.setChecked(False)
        for widget in (
            self.wcl_clients_link,
            self.wcl_example_button,
            self.client_id_edit,
            self.client_secret_edit,
            self.reveal_secret_button,
            self.region_combo,
            self.screenshots_edit,
            self.browse_button,
            self.mplus_check,
            self.raid_normal_check,
            self.raid_heroic_check,
            self.raid_mythic_check,
            self.sync_with_wow_check,
            self.support_button,
            self.more_actions_button,
            self.close_button,
        ):
            widget.setEnabled(enabled)
        self.test_button.setEnabled(enabled and not self._credential_test_in_progress)
        for widget in (self.start_button, self.setup_quit_button):
            if widget is not None:
                widget.setEnabled(enabled)
        self.logs_action.setEnabled(enabled)
        self.changelog_action.setEnabled(enabled)
        self.cache_action.setEnabled(enabled and not self._cache_action_in_progress)
        self.wow_startup_repair_button.setEnabled(
            enabled and not self._wow_sync_repair_pending
        )

    def accept(self) -> None:  # type: ignore[override]
        if self._cache_action_in_progress:
            self._set_status(CACHE_RESET_BUSY_MESSAGE, error=True)
            return
        if self._update_in_progress:
            self._set_status(UPDATE_BUSY_CLOSE_MESSAGE, error=True)
            return
        if self._block_credential_test_in_progress():
            return
        values = self.values()
        error = self._hard_validation_error(
            values,
            require_screenshots_ready=True,
            # First-run region: an untouched default counts as "not set".
            skip_screenshots=not self._screenshots_path_touched and self._first_run,
        )
        if error is not None:
            self._set_status(error, error=True)
            self._focus_invalid_field(values)
            return
        super().accept()

    def reject(self) -> None:  # type: ignore[override]
        if self._cache_action_in_progress:
            self._set_status(CACHE_RESET_BUSY_MESSAGE, error=True)
            return
        if self._update_in_progress:
            self._set_status(UPDATE_BUSY_CLOSE_MESSAGE, error=True)
            return
        if self._block_credential_test_in_progress():
            return
        super().reject()

    def keyPressEvent(self, event) -> None:  # type: ignore[override]
        if (
            not self._first_run
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and isinstance(self.focusWidget(), QLineEdit)
        ):
            # Qt otherwise promotes the first button (the WCL link) to default.
            self.flush_pending_values()
            event.accept()
            return
        if not self._first_run and event.key() == Qt.Key.Key_Escape:
            # Match the close button's save/quit policy when no tray is available.
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def done(self, result: int) -> None:  # type: ignore[override]
        self._cancel_screenshots_validation_process()
        super().done(result)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._cache_action_in_progress:
            event.ignore()
            self._set_status(CACHE_RESET_BUSY_MESSAGE, error=True)
            return
        if self._update_in_progress:
            event.ignore()
            self._set_status(UPDATE_BUSY_CLOSE_MESSAGE, error=True)
            return
        if self._first_run:
            if self._block_credential_test_in_progress():
                event.ignore()
                return
            super().closeEvent(event)
            return
        if not self._hide_to_tray_on_close:
            if not self.prepare_quit():
                event.ignore()
                return
            super().closeEvent(event)
            self.quitRequested.emit()
            return
        event.ignore()
        self._hide_to_tray()

    def _request_full_quit(self) -> None:
        if self._cache_action_in_progress:
            self._set_status(CACHE_RESET_BUSY_MESSAGE, error=True)
            return
        if self._update_in_progress:
            self._set_status(UPDATE_BUSY_CLOSE_MESSAGE, error=True)
            return
        if self._block_credential_test_in_progress():
            return
        if self._first_run:
            self.reject()
            return
        if not self.prepare_quit():
            return
        self.quitRequested.emit()

    def set_status(
        self,
        text: str,
        *,
        error: bool = False,
        warning: bool = False,
        busy: bool = False,
    ) -> None:
        self._set_status(text, error=error, warning=warning, busy=busy)

    def current_screenshots_warning(self) -> str | None:
        current_path = self.screenshots_edit.text().strip()
        if (
            current_path != self._screenshots_warning_path
            or self._screenshots_validation_ready_generation
            != self._screenshots_validation_generation
        ):
            return None
        return self._screenshots_warning_text

    def flush_pending_values(self, *, require_screenshots_ready: bool = False) -> bool:
        if self._update_in_progress:
            self._autosave_timer.stop()
            return False
        if self._cache_action_in_progress:
            self._autosave_timer.stop()
            self._set_status(CACHE_RESET_BUSY_MESSAGE, error=True)
            return False
        if self._credential_test_in_progress:
            # Editing stays enabled during the test. A blocked update or quit
            # must leave new edits pending if the test result becomes stale.
            self._set_status(WCL_CREDENTIAL_TEST_BUSY_MESSAGE, error=True)
            return False
        if self._credential_success_waiting_for_path is not None:
            # A cache reset or update would disable the validation callback.
            self._set_status(SCREENSHOTS_VALIDATION_PENDING_MESSAGE, warning=True)
            return False
        if not self._autosave_timer.isActive():
            if require_screenshots_ready:
                # An unrelated autosave can succeed with the previous path
                # while the current path still needs its own validation.
                error = self._hard_validation_error(
                    self.values(), require_screenshots_ready=True
                )
                if error is not None:
                    pending = error == SCREENSHOTS_VALIDATION_PENDING_MESSAGE
                    self._set_status(error, warning=pending, error=not pending)
                    return False
            return self._last_values_apply_succeeded
        self._autosave_timer.stop()
        return self._emit_values_changed_if_valid(
            require_screenshots_ready=require_screenshots_ready
        )

    def flush_before_exit(self) -> bool:
        # A successful updater handoff can exit without another save. Wait for
        # an edited folder just as on quit, but never block on a startup probe.
        needs_screenshots_gate = (
            self._screenshots_validation_required_generation
            == self._screenshots_validation_generation
        )
        if not self.flush_pending_values(require_screenshots_ready=needs_screenshots_gate):
            return False
        # The flush itself may have just queued a disk write. Its result is
        # delivered on the GUI thread, so wait for a retry without blocking Qt.
        if self._settings_apply_idle is not None and not self._settings_apply_idle():
            self._set_status(SETTINGS_SAVE_PENDING_MESSAGE, busy=True)
            return False
        return True

    def prepare_quit(self) -> bool:
        status_before = self.status_label.text()
        if self.flush_before_exit():
            return True
        status_after = self.status_label.text()
        if not status_after or (
            status_after == status_before
            and status_after not in (
                SCREENSHOTS_VALIDATION_PENDING_MESSAGE, SETTINGS_SAVE_PENDING_MESSAGE,
            )
        ):
            self._set_status(SETTINGS_QUIT_BLOCKED_MESSAGE, error=True)
        return False

    def report_values_apply_result(self, success: bool) -> None:
        self._last_values_apply_succeeded = success

    def _block_credential_test_in_progress(self) -> bool:
        if not self._credential_test_in_progress:
            return False
        self._set_status(WCL_CREDENTIAL_TEST_BUSY_MESSAGE, error=True)
        return True

    def _hard_validation_error(
        self,
        values: SettingsValues,
        *,
        require_screenshots_ready: bool = False,
        skip_screenshots: bool = False,
    ) -> str | None:
        """Blocking validation errors, or None when the values may be saved.

        Validation region: skip_screenshots treats the path as not set (first-
        run untouched default). Second-run validation never skips: an explicit
        non-empty path is always probe-gated, empty always passes.
        """
        if not values.wcl_client_id or not values.wcl_client_secret:
            return "WCL Client ID and Secret are required."
        screenshots_path = values.screenshots_path
        if not values.metric_preferences.any_enabled:
            return "Select at least one WCL data type."
        if screenshots_path and not skip_screenshots:
            ready, warning = self._current_screenshots_validation(
                screenshots_path,
                require_ready=require_screenshots_ready,
            )
            if not ready:
                return SCREENSHOTS_VALIDATION_PENDING_MESSAGE
            if warning is not None:
                return warning
        return None

    def _focus_invalid_field(self, values: SettingsValues) -> None:
        # Explicit submit may come from below the fold; autosave must never steal focus.
        if not values.wcl_client_id:
            field = self.client_id_edit
        elif not values.wcl_client_secret:
            field = self.client_secret_edit
        elif not values.metric_preferences.any_enabled:
            field = self.mplus_check
        else:
            field = self.screenshots_edit
        field.setFocus(Qt.FocusReason.OtherFocusReason)
        self.body_scroll.ensureWidgetVisible(field)

    def _set_client_secret_visible(self, visible: bool) -> None:
        self.client_secret_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        )
        action = "Hide" if visible else "Show"
        self.reveal_secret_button.setText(action)
        _set_tooltip_and_accessibility(
            self.reveal_secret_button,
            tooltip=f"{action} the Client Secret to check the pasted value.",
            accessible_name=f"{action} Warcraft Logs Client Secret",
        )
        self.client_secret_edit.setAccessibleDescription(
            "Secret generated by the private Warcraft Logs API client; "
            + ("the value is visible." if visible else "the value is masked.")
        )

    def _current_screenshots_validation(
        self,
        raw_path: str,
        *,
        require_ready: bool,
    ) -> tuple[bool, str | None]:
        path = raw_path.strip()
        if (
            self._screenshots_validation_ready_generation
            == self._screenshots_validation_generation
            and self._screenshots_warning_path == path
        ):
            return True, self._screenshots_warning_text
        if (
            not require_ready
            and self._screenshots_validation_required_generation
            != self._screenshots_validation_generation
        ):
            return True, None
        self._start_screenshots_validation(path)
        return False, None

    def _connect_value_change_signals(self) -> None:
        # M1: every control coalesces through the same 700 ms autosave timer.
        # Bursts of region/metric/sync toggles collapse into a single emit so
        # each toggle no longer triggers an instant full apply.
        for edit in (
            self.client_id_edit,
            self.client_secret_edit,
        ):
            edit.textChanged.connect(self._credentials_changed)
        self.region_combo.currentTextChanged.connect(self._credentials_changed)
        self.sync_with_wow_check.toggled.connect(self._schedule_values_changed)
        for checkbox in (
            self.raid_normal_check,
            self.raid_heroic_check,
            self.raid_mythic_check,
            self.mplus_check,
        ):
            checkbox.toggled.connect(self._handle_metric_checkbox_toggled)

    def _credentials_changed(self) -> None:
        self._credential_success_waiting_for_path = None
        self._schedule_values_changed()

    def _schedule_values_changed(self) -> None:
        self._autosave_timer.start()

    def _emit_values_changed_if_valid(
        self, *, require_screenshots_ready: bool = False
    ) -> bool:
        if self._update_in_progress:
            return False
        values = self.values()
        error = self._hard_validation_error(
            values, require_screenshots_ready=require_screenshots_ready
        )
        if error is None:
            self._last_values_apply_succeeded = True
            self._last_emitted_values = values
            self.valuesChanged.emit(values)
            return self._last_values_apply_succeeded
        if error != SCREENSHOTS_VALIDATION_PENDING_MESSAGE:
            self._set_status(error, error=True)
            self._last_values_apply_succeeded = False
            return False
        # M3: a pending screenshots probe must not hold unrelated saves
        # (credentials/region/metrics) hostage. Emit now with the screenshots
        # path pinned to the last validated one; the pending status stays
        # visible and the full values are re-emitted when the probe finishes.
        # Quit and installation still require the new path, even if a partial
        # save can already go ahead.
        if self._screenshots_save_may_proceed(values):
            ready_path = self._last_ready_screenshots_path
            if ready_path is not None and values.screenshots_path.strip() != ready_path:
                values = replace(values, screenshots_path=ready_path)
            self._screenshots_validation_waiting_autosave = True
            self._last_values_apply_succeeded = True
            self._last_emitted_values = values
            self.valuesChanged.emit(values)
            # The save handler can synchronously display "Saving...". This
            # partial save still leaves the new folder waiting for validation.
            if self._last_values_apply_succeeded:
                self._set_status(error, warning=True)
            return self._last_values_apply_succeeded and not require_screenshots_ready
        self._screenshots_validation_waiting_autosave = True
        self._set_status(error, warning=True)
        self._last_values_apply_succeeded = False
        return False

    def _screenshots_save_may_proceed(self, values: SettingsValues) -> bool:
        """Whether an emit may bypass a pending screenshots probe (M3).

        Only unrelated saves (credentials/region/metrics/sync) bypass; a
        dirty screenshots path itself keeps the legacy gate so a bad path is
        never persisted or handed to the watcher before validation.
        """
        baseline = self._last_emitted_values or self._initial_values
        if baseline is None:
            return False
        if values.screenshots_path.strip() != baseline.screenshots_path.strip():
            others_changed = (
                values.wcl_client_id != baseline.wcl_client_id
                or values.wcl_client_secret != baseline.wcl_client_secret
                or values.region != baseline.region
                or values.metric_preferences != baseline.metric_preferences
                or values.sync_with_wow != baseline.sync_with_wow
            )
            return others_changed
        if (
            self._screenshots_validation_required_generation
            == self._screenshots_validation_generation
        ):
            # Same text, but an explicit save-gate was requested for it
            # (reselect/retry): wait for the probe.
            return False
        # The screenshots field matches the baseline: either pristine or
        # reverted. Reverted-to-validated is covered by the ready-path fast
        # path below; anything else has nothing new to save yet.
        ready_path = self._last_ready_screenshots_path
        return (
            ready_path is not None
            and values.screenshots_path.strip() == ready_path
        )

    def _handle_metric_checkbox_toggled(self, _checked: bool) -> None:
        if _checked or self.values().metric_preferences.any_enabled:
            # M1: coalesce metric bursts through the autosave timer.
            self._schedule_values_changed()
            return
        checkbox = self.sender()
        if isinstance(checkbox, QCheckBox):
            with QSignalBlocker(checkbox):
                checkbox.setChecked(True)
        self._set_status("Select at least one WCL data type.", error=True)

    def _handle_screenshots_text_changed(self, raw_path: str) -> None:
        # Any post-construction edit (typed, pasted, or Browse-applied) marks
        # the path explicit: first-run soft treatment no longer applies.
        self._screenshots_path_touched = True
        self._schedule_screenshots_warning(raw_path, require_before_save=True)
        self._schedule_values_changed()

    def _schedule_screenshots_warning(
        self,
        raw_path: str,
        *,
        require_before_save: bool = False,
    ) -> None:
        self._pending_screenshots_warning_path = raw_path
        self._credential_success_waiting_for_path = None
        self._screenshots_validation_generation += 1
        self._screenshots_validation_started_generation = None
        self._screenshots_validation_ready_generation = None
        self._screenshots_validation_required_generation = (
            self._screenshots_validation_generation if require_before_save else None
        )
        path = raw_path.strip()
        if path:
            self._screenshots_warning_timer.start()
        else:
            self._screenshots_warning_timer.stop()
            self._screenshots_validation_waiting_autosave = False
            self._screenshots_warning_path = ""
            self._screenshots_warning_text = None
            # An explicit clear is valid without a probe. A subsequent pending
            # selection must not resurrect the previous folder on another save.
            self._last_ready_screenshots_path = ""
            self._screenshots_validation_ready_generation = (
                self._screenshots_validation_generation
            )
            if self.status_label.text().startswith("Screenshots folder warning:"):
                self._set_status("")

    def _flush_screenshots_warning(self) -> None:
        self._start_screenshots_validation(
            self._pending_screenshots_warning_path.strip()
        )

    def _hide_to_tray(self) -> None:
        self.hide()

    def _start_screenshots_validation(self, path: str) -> None:
        generation = self._screenshots_validation_generation
        if not path or self.screenshots_edit.text().strip() != path:
            return
        if self._screenshots_validation_started_generation == generation:
            return
        self._screenshots_warning_timer.stop()
        self._start_screenshots_validation_process(generation, path)

    def _start_screenshots_validation_process(
        self,
        generation: int,
        path: str,
    ) -> None:
        self._cancel_screenshots_validation_process()
        process = QProcess(self)
        self._screenshots_validation_process = process
        self._screenshots_validation_process_generation = generation
        self._screenshots_validation_process_path = path
        token = uuid.uuid4().hex
        result_path = _screenshots_path_probe_result_path(token)
        self._screenshots_validation_process_result_path = result_path
        self._screenshots_validation_gc_finalizer = weakref.finalize(
            self, _finish_orphaned_probe, process, result_path,
        )
        self._screenshots_validation_gc_finalizer.atexit = False
        self._screenshots_validation_started_generation = generation
        process.setProperty("screenshotsProbeResultPath", str(result_path))
        # QObject slots disconnect when the dialog dies. Closures retaining the
        # dialog/process can instead run during cyclic GC with cleared cells.
        process.finished.connect(self._screenshots_validation_process_finished)
        process.errorOccurred.connect(self._screenshots_validation_process_error)
        cleanup_result = partial(SettingsDialog._remove_screenshots_validation_result, result_path)
        process.destroyed.connect(cleanup_result)
        # The finalizer covers Python GC; destroyed also cleans after QProcess
        # has stopped its child, including an output written during teardown.
        weakref.finalize(process, cleanup_result).atexit = False
        program, arguments = _screenshots_path_probe_program_args(path, token)
        process.start(program, arguments)
        self._screenshots_validation_process_timeout.start()

    @Slot(int, QProcess.ExitStatus)
    def _screenshots_validation_process_finished(
        self, exit_code: int, exit_status: QProcess.ExitStatus,
    ) -> None:
        process = self.sender()
        if isinstance(process, QProcess):
            result_path = process.property("screenshotsProbeResultPath")
            if isinstance(result_path, str):
                self._finish_screenshots_validation_process(
                    process, Path(result_path), exit_code, exit_status,
                )

    @Slot(QProcess.ProcessError)
    def _screenshots_validation_process_error(self, error: QProcess.ProcessError) -> None:
        process = self.sender()
        if isinstance(process, QProcess):
            result_path = process.property("screenshotsProbeResultPath")
            if isinstance(result_path, str):
                self._handle_screenshots_validation_process_error(
                    process, Path(result_path), error,
                )

    def _cancel_screenshots_validation_process(self) -> None:
        process = self._screenshots_validation_process
        if process is None:
            return
        finalizer = self._screenshots_validation_gc_finalizer
        self._screenshots_validation_gc_finalizer = None
        if finalizer is not None:
            finalizer.detach()
        self._screenshots_validation_process = None
        # A dismissed dialog can be reopened with the same pending path.
        self._screenshots_validation_started_generation = None
        self._screenshots_validation_process_generation = None
        self._screenshots_validation_process_path = ""
        result_path = self._screenshots_validation_process_result_path
        self._screenshots_validation_process_result_path = None
        self._stop_screenshots_validation_timeout()
        try:
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
                process.waitForFinished(1000)
            process.deleteLater()
        except RuntimeError:
            # The dialog's QObject teardown can delete child wrappers before a
            # queued QProcess callback reaches Python. State was cleared above.
            pass
        self._remove_screenshots_validation_result(result_path)

    def _stop_screenshots_validation_timeout(self) -> None:
        try:
            self._screenshots_validation_process_timeout.stop()
        except RuntimeError:
            # The timeout is a QObject child and may already be gone while the
            # process emits its final queued signal during dialog destruction.
            pass

    @staticmethod
    def _delete_screenshots_validation_process_later(process: QProcess) -> None:
        try:
            process.deleteLater()
        except RuntimeError:
            pass

    def _take_screenshots_validation_process(
        self,
        process: QProcess,
    ) -> tuple[int, str] | None:
        if process is not self._screenshots_validation_process:
            return None
        generation = self._screenshots_validation_process_generation
        path = self._screenshots_validation_process_path
        if generation is None:
            return None
        finalizer = self._screenshots_validation_gc_finalizer
        self._screenshots_validation_gc_finalizer = None
        if finalizer is not None:
            finalizer.detach()
        self._screenshots_validation_process = None
        self._screenshots_validation_process_generation = None
        self._screenshots_validation_process_path = ""
        self._screenshots_validation_process_result_path = None
        self._stop_screenshots_validation_timeout()
        self._delete_screenshots_validation_process_later(process)
        return generation, path

    @staticmethod
    def _remove_screenshots_validation_result(path: Path | None, *_args: object) -> None:
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _finish_screenshots_validation_process(
        self,
        process: QProcess,
        result_path: Path,
        exit_code: int,
        exit_status: QProcess.ExitStatus,
    ) -> None:
        request = self._take_screenshots_validation_process(process)
        if request is None:
            self._delete_screenshots_validation_process_later(process)
            self._remove_screenshots_validation_result(result_path)
            return
        generation, path = request
        warning = SCREENSHOTS_PATH_PROBE_FAILURE_WARNING
        if exit_code == 0 and exit_status == QProcess.ExitStatus.NormalExit:
            try:
                warning = _decode_screenshots_path_probe_output(
                    result_path.read_bytes()
                )
            except (OSError, UnicodeDecodeError, ValueError):
                warning = SCREENSHOTS_PATH_PROBE_FAILURE_WARNING
        self._remove_screenshots_validation_result(result_path)
        self._finish_screenshots_validation(
            _ScreenshotsValidationResult(
                generation,
                path,
                warning,
            )
        )

    def _handle_screenshots_validation_process_error(
        self,
        process: QProcess,
        result_path: Path,
        error: QProcess.ProcessError,
    ) -> None:
        if error != QProcess.ProcessError.FailedToStart:
            return
        request = self._take_screenshots_validation_process(process)
        if request is None:
            self._delete_screenshots_validation_process_later(process)
            self._remove_screenshots_validation_result(result_path)
            return
        generation, path = request
        self._remove_screenshots_validation_result(result_path)
        self._finish_screenshots_validation(
            _ScreenshotsValidationResult(
                generation,
                path,
                SCREENSHOTS_PATH_PROBE_FAILURE_WARNING,
            )
        )

    def _handle_screenshots_validation_timeout(self) -> None:
        process = self._screenshots_validation_process
        generation = self._screenshots_validation_process_generation
        path = self._screenshots_validation_process_path
        if process is None or generation is None:
            return
        self._cancel_screenshots_validation_process()
        self._finish_screenshots_validation(
            _ScreenshotsValidationResult(
                generation,
                path,
                SCREENSHOTS_PATH_PROBE_TIMEOUT_WARNING,
            )
        )

    def _finish_screenshots_validation(self, raw: object) -> None:
        if not isinstance(raw, _ScreenshotsValidationResult):
            return
        if (
            raw.generation != self._screenshots_validation_generation
            or raw.path != self.screenshots_edit.text().strip()
        ):
            self._start_screenshots_validation(
                self.screenshots_edit.text().strip()
            )
            return
        self._screenshots_warning_path = raw.path
        self._screenshots_warning_text = raw.warning
        self._screenshots_validation_ready_generation = raw.generation
        success = self._credential_success_waiting_for_path
        self._credential_success_waiting_for_path = None
        if raw.warning is None:
            # M3: only a clean probe result is safe to pin unrelated saves to.
            self._last_ready_screenshots_path = raw.path
        # Keep the result for the next save without replacing an active action's status.
        if not self._settings_interactions_enabled():
            return
        if success is not None and raw.warning is None:
            self._set_status(success)
            self._apply_tested_credentials(self.values(), success)
            return
        current = self.status_label.text()
        if raw.warning:
            self._set_status(raw.warning, error=True)
        elif current.startswith("Screenshots folder warning:") or (
            current == SCREENSHOTS_VALIDATION_PENDING_MESSAGE
        ):
            self._set_status("")
        if self._screenshots_validation_waiting_autosave:
            self._screenshots_validation_waiting_autosave = False
            self._autosave_timer.stop()
            self._emit_values_changed_if_valid()

    def _set_status(
        self,
        text: str,
        *,
        error: bool = False,
        warning: bool = False,
        busy: bool = False,
    ) -> None:
        self.status_label.setText(text)
        if error:
            colour = "#ff6666"
            state = "error"
        elif warning:
            colour = "#e5cc80"
            state = "warning"
        elif busy:
            colour = "#c4ddf1"
            state = "busy"
        else:
            colour = "#9edc8a"
            state = "success" if text else "idle"
        self.status_label.setProperty("statusState", state)
        self.status_label.setAccessibleDescription(text)
        self.status_label.setStyleSheet(f"color: {colour};")
        self.status_label.setVisible(bool(text))
        self.autosave_hint.setVisible(not bool(text))
        style = self.status_label.style()
        if style is not None:
            style.unpolish(self.status_label)
            style.polish(self.status_label)
        self.status_label.update()

    def _start_async_action(
        self,
        *,
        button: QAbstractButton | QAction,
        busy_text: str,
        error_prefix: str,
        action: Callable[[], ActionReturn],
        success_payload: object | None = None,
    ) -> None:
        button.setEnabled(False)
        self._set_status(busy_text, busy=True)
        button_name = (
            "test_button" if button is self.test_button else
            "cache_action" if button is self.cache_action else
            "update_button" if button is self.update_button else ""
        )
        if not button_name:
            raise ValueError("unknown settings action button")
        owner_ref = weakref.ref(self)
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            raise RuntimeError("settings actions require QApplication")
        dispatcher = _dialog_worker_dispatcher(app)

        def _worker() -> None:
            try:
                result = action()
                keep_disabled = False
                if isinstance(result, SettingsUpdateResult):
                    message = result.message
                    keep_disabled = result.installer_handoff
                    installer_launch = result.installer_launch
                    cancelled = result.cancelled
                else:
                    message = result
                    installer_launch = None
                    cancelled = False
                outcome = _AsyncActionOutcome(
                    message,
                    success_payload=success_payload,
                    keep_disabled=keep_disabled,
                    installer_launch=installer_launch,
                    cancelled=cancelled,
                )
            except Exception as exc:  # noqa: BLE001
                outcome = _AsyncActionOutcome(
                    f"{error_prefix}: {exc}",
                    error=True,
                    success_payload=success_payload,
                )
            try:
                dispatcher.actionFinished.emit(owner_ref, button_name, outcome)
            except RuntimeError:
                pass  # QApplication may have closed while the worker ran.

        try:
            worker = threading.Thread(
                target=_worker,
                name="SettingsAction",
                daemon=True,
            )
            worker.start()
        except Exception as exc:  # noqa: BLE001 - restore the GUI action inline
            self._finish_async_action(
                _AsyncActionResult(
                    button,
                    f"{error_prefix}: {exc}",
                    error=True,
                    success_payload=success_payload,
                )
            )

    # P7: kept inline — every branch interleaves in-progress flags, live
    # values(), and button identity, so extraction would only relocate
    # dialog-state dispatch without reducing nesting.
    def _finish_async_action(self, raw: object) -> None:
        if not isinstance(raw, _AsyncActionResult):
            return
        if raw.button is self.test_button:
            self._credential_test_in_progress = False
        if raw.button is self.cache_action:
            self._cache_action_in_progress = False
            self._refresh_settings_interaction_state()
            if self._update_in_progress:
                return
            self._set_status(raw.message, error=raw.error)
            return
        if self._update_in_progress and raw.button is not self.update_button:
            return
        if isinstance(raw.success_payload, SettingsValues):
            current = self.values()
            if (
                current.wcl_client_id != raw.success_payload.wcl_client_id
                or current.wcl_client_secret != raw.success_payload.wcl_client_secret
                or current.region != raw.success_payload.region
            ):
                raw.button.setEnabled(True)
                self._set_status("Credentials changed during test; test WCL again.", error=True)
                return
        self._set_status(raw.message, error=raw.error)
        if raw.button is self.update_button:
            if raw.cancelled:
                raw.button.setEnabled(True)
                self.updateFinished.emit(False)
            elif raw.error:
                raw.button.setEnabled(True)
                self.updateFinished.emit(True)
            elif raw.keep_disabled:
                raw.button.setEnabled(False)
                self.update_button.show()
                _set_tooltip_and_accessibility(
                    self.update_button,
                    tooltip=UPDATE_INSTALLING_TOOLTIP,
                    accessible_name=UPDATE_ACCESSIBLE_NAME,
                )
                self.updateHandoffStarted.emit(raw.message, raw.installer_launch)
            else:
                raw.button.setEnabled(True)
                self.updateFinished.emit(False)
                self.set_update_available(None)
                self.updateCompleted.emit()
            return
        raw.button.setEnabled(True)
        if not raw.error and isinstance(raw.success_payload, SettingsValues):
            self._apply_tested_credentials(self.values(), raw.message)

    def _apply_tested_credentials(self, current: SettingsValues, message: str) -> None:
        error = self._hard_validation_error(current)
        if error == SCREENSHOTS_VALIDATION_PENDING_MESSAGE:
            # Only credentialsValidated promotes a draft. Resume after this
            # probe unless the user changes credentials, region or folder.
            self._credential_success_waiting_for_path = message
            self._set_status(error, warning=True)
            return
        if error is not None:
            self._set_status(error, error=True)
            return
        self._autosave_timer.stop()
        self._screenshots_validation_waiting_autosave = False
        self._last_values_apply_succeeded = True
        self._last_emitted_values = current
        self.credentialsValidated.emit(current)

    def _show_wcl_setup_example(self) -> None:
        # M2: modeless show() so the overlay stays interactive; the pixmap is
        # cached after the first load. QFileDialog stays modal by design.
        existing = self._wcl_example_dialog
        if existing is not None:
            try:
                existing.show()
                existing.raise_()
                existing.activateWindow()
                return
            except RuntimeError:
                self._wcl_example_dialog = None
        popup = self._build_wcl_setup_example_dialog()
        self._wcl_example_dialog = popup
        popup.destroyed.connect(self._forget_wcl_setup_example_dialog)
        popup.show()
        popup.raise_()
        popup.activateWindow()

    def _forget_wcl_setup_example_dialog(self, *_args: object) -> None:
        self._wcl_example_dialog = None

    def _build_wcl_setup_example_dialog(self) -> QDialog:
        popup = QDialog(self)
        popup.setObjectName("wclSetupExampleDialog")
        popup.setStyleSheet(_SETTINGS_STYLESHEET)
        popup.setWindowTitle("Warcraft Logs API client example")
        popup.setModal(False)
        screen = self.screen()
        available = screen.availableGeometry() if screen is not None else QRect(0, 0, 1024, 768)
        width_limit = max(1, available.width() - 24)
        height_limit = max(1, available.height() - 40)
        popup.setMaximumSize(width_limit, height_limit)

        outer = QVBoxLayout(popup)
        outer.setContentsMargins(8, 8, 8, 8)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        text = QLabel(
            "On the Warcraft Logs Create Client page, use Redirect URL "
            f"{WCL_CREATE_CLIENT_REDIRECT_URL} and leave Public Client unchecked. Then click "
            "Create and copy the generated Client ID and Client Secret back here."
        )
        text.setWordWrap(True)
        layout.addWidget(text)

        copy_status = QLabel("")
        copy_status.setObjectName("wclExampleCopyStatus")

        values_form = QFormLayout()
        values_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        values_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        values_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        layout.addLayout(values_form)

        app_name_edit = QLineEdit(WCL_CREATE_CLIENT_APP_NAME)
        app_name_edit.setObjectName("wclExampleApplicationName")
        app_name_edit.setReadOnly(True)
        app_name_edit.setToolTip("Copy this into the Warcraft Logs application name field.")
        app_name_edit.setAccessibleName("WCL application name")
        app_name_edit.setAccessibleDescription(
            "Application name to enter on the Warcraft Logs Create Client form."
        )
        values_form.addRow(
            "Application name",
            self._copyable_value_row(
                app_name_edit,
                WCL_CREATE_CLIENT_APP_NAME,
                "Application name",
                "copyWclExampleApplicationName",
                copy_status,
            ),
        )

        redirect_url_edit = QLineEdit(WCL_CREATE_CLIENT_REDIRECT_URL)
        redirect_url_edit.setObjectName("wclExampleRedirectUrl")
        redirect_url_edit.setReadOnly(True)
        redirect_url_edit.setToolTip("Copy this into the Warcraft Logs redirect URL field.")
        redirect_url_edit.setAccessibleName("WCL redirect URL")
        redirect_url_edit.setAccessibleDescription(
            "Redirect URL to enter on the Warcraft Logs Create Client form."
        )
        values_form.addRow(
            "Redirect URL",
            self._copyable_value_row(
                redirect_url_edit,
                WCL_CREATE_CLIENT_REDIRECT_URL,
                "Redirect URL",
                "copyWclExampleRedirectUrl",
                copy_status,
            ),
        )

        public_client = QCheckBox("Public Client unchecked")
        public_client.setObjectName("wclExamplePublicClientUnchecked")
        public_client.setChecked(False)
        public_client.setEnabled(False)
        public_client.setToolTip("Leave Public Client unchecked on Warcraft Logs.")
        public_client.setAccessibleName("WCL Public Client checkbox")
        public_client.setAccessibleDescription(
            "Leave Public Client unchecked on the Warcraft Logs Create Client form."
        )
        values_form.addRow("Public Client", public_client)
        layout.addWidget(copy_status)

        pixmap = _wcl_example_pixmap()
        image = _FittedExampleImage(pixmap)
        image.setObjectName("wclSetupExampleImage")
        if pixmap.isNull():
            image.setText(
                "Example screenshot is unavailable. Use Redirect URL "
                f"{WCL_CREATE_CLIENT_REDIRECT_URL} and leave Public Client unchecked."
            )
            image.setWordWrap(True)
            image.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        outer.addWidget(content)
        outer.addWidget(image, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(popup.reject)
        outer.addWidget(buttons)
        popup.resize(min(600, width_limit), min(500, height_limit))
        return popup

    def _copyable_value_row(
        self,
        value_edit: QLineEdit,
        value: str,
        label: str,
        button_name: str,
        status: QLabel,
    ) -> QWidget:
        row = QWidget(self)
        row.setMinimumWidth(220)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(6)
        row_layout.addWidget(value_edit, stretch=1)
        copy_button = QPushButton("Copy")
        copy_button.setObjectName(button_name)
        accessible_label = "redirect URL" if label == "Redirect URL" else label.lower()
        _set_tooltip_and_accessibility(
            copy_button,
            tooltip=f"Copy {label}.",
            accessible_name=f"Copy WCL {accessible_label}",
        )
        copy_button.clicked.connect(
            lambda: self._copy_wcl_example_value(value, label, status)
        )
        row_layout.addWidget(copy_button)
        return row

    def _copy_wcl_example_value(self, value: str, label: str, status: QLabel) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is None:
            status.setText("Clipboard is unavailable.")
            return
        clipboard.setText(value)
        status.setText(f"Copied {label}.")

    def _browse_screenshots(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self,
            "Select WoW Screenshots folder",
            self.screenshots_edit.text().strip(),
        )
        if selected:
            # Browse is always an explicit choice, even when re-selecting the
            # currently shown path (no textChanged signal fires then).
            self._screenshots_path_touched = True
            if selected == self.screenshots_edit.text().strip():
                self._schedule_screenshots_warning(
                    selected,
                    require_before_save=True,
                )
                self._schedule_values_changed()
            else:
                self.screenshots_edit.setText(selected)

    def _test_credentials(self) -> None:
        if self._credential_test_in_progress:
            return
        self._credential_success_waiting_for_path = None
        if self._credential_tester is None:
            self._set_status(
                "Credential test is unavailable (no tester configured).", error=True
            )
            return
        credential_tester = self._credential_tester
        values = self.values()
        if not values.wcl_client_id or not values.wcl_client_secret:
            self._set_status("Enter WCL Client ID and Secret first.", error=True)
            self._focus_invalid_field(values)
            return
        self._credential_test_in_progress = True
        self._start_async_action(
            button=self.test_button,
            busy_text="Testing WCL credentials...",
            error_prefix="WCL test failed",
            action=lambda: credential_tester(
                values.wcl_client_id,
                values.wcl_client_secret,
                values.region,
            ),
            success_payload=values,
        )

    def _open_log_folder(self) -> None:
        if self._open_logs is None:
            self._set_status(
                "Log folder is unavailable (no opener configured).", error=True
            )
            return
        try:
            self._set_status(self._open_logs())
        except Exception as exc:  # noqa: BLE001
            self._set_status(
                f"Could not open logs: {exc}. Open the log folder manually "
                "in File Explorer.",
                error=True,
            )

    def _clear_cache_dir(self) -> None:
        if self._clear_cache is None:
            self._set_status(
                "Cache action is unavailable (no cache reset configured).", error=True
            )
            return
        if self._cache_action_in_progress:
            return
        if self._update_in_progress:
            self._set_status(
                "Update is installing. Wait for it to finish before resetting cache.",
                error=True,
            )
            return
        if not self.test_button.isEnabled():
            self._set_status(CACHE_RESET_ACTION_BLOCKED_MESSAGE, error=True)
            return
        if not self.flush_pending_values():
            return
        self._cache_action_in_progress = True
        self._refresh_settings_interaction_state()
        self._start_async_action(
            button=self.cache_action,
            busy_text="Resetting cached data...",
            error_prefix="Could not clear cache",
            action=self._clear_cache,
        )

    def _check_for_updates(self) -> None:
        if self._check_updates is None:
            self._set_status("Update check is unavailable.", error=True)
            return
        if not self.update_button.isEnabled():
            return
        if not self.flush_before_exit():
            return
        check_updates = self._check_updates
        self.updateStarted.emit()
        self._start_async_action(
            button=self.update_button,
            busy_text="Checking update…",
            error_prefix="Update failed",
            action=check_updates,
        )

    def _open_support(self) -> None:
        if not QDesktopServices.openUrl(QUrl(SUPPORT_URL)):
            self._set_status("Could not open support link.", error=True)

    def _open_wcl_clients(self) -> None:
        if not QDesktopServices.openUrl(QUrl(WCL_CLIENTS_URL)):
            self._set_status("Could not open Warcraft Logs API clients.", error=True)


def open_folder(path: Path) -> bool:
    """Open a folder in the file manager without stalling the GUI (M4-tray).

    The log directory is pre-created at startup, so the common case is a
    cheap directory check plus openUrl on the GUI thread. A missing directory
    is created in a worker and the open is marshalled back to the GUI thread.
    """
    try:
        if path.is_dir():
            return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        if path.exists():
            return False
    except OSError:
        pass
    opener = _deferred_url_opener()

    def _create_folder() -> bool:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("Could not create folder %s: %s", path, exc)
            return False
        return True

    def _create_then_open() -> None:
        if opener is not None and _create_folder():
            opener.request(str(path))

    if opener is not None:
        try:
            worker = threading.Thread(
                target=_create_then_open,
                name="ApplicantScoutOpenFolder",
                daemon=True,
            )
            worker.start()
        except Exception:  # noqa: BLE001 - thread launch failed; stay functional
            pass
        else:
            return True
    return _create_folder() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
