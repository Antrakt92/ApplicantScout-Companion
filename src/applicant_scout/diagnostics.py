"""Live, local diagnostics for the overlay and its screenshot watcher."""

import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QHideEvent, QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

_REPAIR_HINT = "Repair restarts a stopped watcher. It does not change settings."
_REPAIR_FAILED = "Could not restore monitoring. Check the folder in Settings."

_STYLE = """
QDialog#diagnostics, QWidget#readings {
    background: #101219; color: #eee8dd; font-family: 'Segoe UI';
}
QLabel { color: #eee8dd; background: transparent; padding: 3px; }
QLabel#heading { font-size: 19px; font-weight: 600; color: #eed29f; }
QLabel#caption { color: #b6bfd1; }
QLabel#metric { color: #d7ba87; }
QScrollArea { border: 1px solid #494336; border-radius: 5px; background: #101219; }
QPushButton {
    background: #2b2d35; color: #eee8dd; padding: 6px 12px;
    border: 1px solid #675b4a; border-radius: 4px;
}
QPushButton#repair { background: #44392a; border-color: #b99153; }
QPushButton:hover, QPushButton#repair:hover { background: #58472f; }
QPushButton:focus, QPushButton#repair:focus { border-color: #f0da93; }
QPushButton#repair:disabled { background: #24262d; color: #a4a7b0; }
"""


def _probe(watcher: Any, repair: bool, result: Future[tuple[str, str, str]]) -> None:
    # Never touch Qt from here. A disconnected drive can block past dialog close.
    message = ""
    if repair:
        try:
            watcher.ensure_running()
        except Exception:  # noqa: BLE001 - never expose local paths via errors
            message = _REPAIR_FAILED
    try:
        with os.scandir(watcher._dir) as entries:
            next(entries, None)
        folder = "Readable"
    except (OSError, AttributeError, TypeError, ValueError):
        folder = "Unavailable"
    try:
        healthy = watcher._observer_is_healthy(watcher._observer)
    except Exception:  # noqa: BLE001 - observer may be retiring
        healthy = False
    if repair and not message:
        if not healthy or folder != "Readable":
            message = _REPAIR_FAILED
        else:
            message = "Screenshot monitoring verified."
    result.set_result((folder, "Watching" if healthy else "Stopped", message))


def _label(text: str, role: str = "") -> QLabel:
    label = QLabel()
    label.setObjectName(role)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText(text)
    return label


class DiagnosticsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        read_status: Callable[[], dict[str, str]],
        get_watcher: Callable[[], Any],
    ) -> None:
        super().__init__(parent)
        self._read_status = read_status
        self._get_watcher = get_watcher
        self._watcher: Any = None
        self._folder = self._observer = "Not connected"
        self._status: dict[str, str] = {}
        self._discard_on_finish = False
        self._probe_started = 0.0
        self._pending: Future[tuple[str, str, str]] | None = None
        self._rows: list[tuple[QLabel, QLabel]] = []
        self.setObjectName("diagnostics")
        self.setWindowTitle("ApplicantScout Diagnostics")
        self.setStyleSheet(_STYLE)
        self.resize(540, 520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addWidget(_label("Live diagnostics", "heading"))
        layout.addWidget(
            _label("Updates every second. No extra Warcraft Logs requests.", "caption")
        )
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("readings")
        self._grid = QGridLayout(body)
        self._grid.setColumnStretch(0, 2)
        self._grid.setColumnStretch(1, 3)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._grid.setVerticalSpacing(9)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self.message = _label("", "caption")
        layout.addWidget(self.message)
        buttons = QHBoxLayout()
        self.repair_button = QPushButton("Check and repair watcher")
        self.repair_button.setObjectName("repair")
        self.repair_button.clicked.connect(self._repair)
        buttons.addWidget(self.repair_button)
        buttons.addStretch()
        close = QPushButton("Close")
        close.setDefault(True)
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self._refresh = QTimer(self)
        self._refresh.setInterval(1000)
        self._refresh.timeout.connect(self._update_status)
        self._poll = QTimer(self)
        self._poll.setInterval(60)
        self._poll.timeout.connect(self._collect)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        # The same watcher can stop while this dialog is hidden. Invalidate
        # its displayed readings without duplicating an outstanding probe.
        if self._watcher is not None:
            self._folder = self._observer = "Checking…"
            self.message.setText(_REPAIR_HINT)
        self._update_status()
        if self._pending is not None:
            self._poll.start()
        self._refresh.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._refresh.stop()
        self._poll.stop()
        # A network path can block for minutes. Reopening must not spawn
        # more reads, or report a stale result collected while hidden.
        self._discard_on_finish = self._pending is not None
        super().hideEvent(event)

    def _render(self) -> None:
        fields = [
            ("Screenshots folder", self._folder),
            ("Screenshot watcher", self._observer),
            *self._status.items(),
        ]
        for index, (key, value) in enumerate(fields):
            if index == len(self._rows):
                row = (_label("", "metric"), _label(""))
                self._rows.append(row)
                for col, label in enumerate(row):
                    self._grid.addWidget(label, index, col)
            for label, text in zip(self._rows[index], (key, value)):
                if label.text() != text:
                    label.setText(text)
                    if index < 2 and label is self._rows[index][1]:
                        color = {
                            "Readable": "#93deb0",
                            "Watching": "#93deb0",
                            "Stopped": "#ff998e",
                            "Unavailable": "#ff998e",
                        }.get(text, "#b6bfd1")
                        label.setStyleSheet(f"color: {color};")
                label.show()
        for row in self._rows[len(fields) :]:
            for label in row:
                label.hide()

    def _update_status(self) -> None:
        watcher = self._get_watcher()
        if watcher is not self._watcher or watcher is None:
            self._pending = None
            self._poll.stop()
            self._watcher = watcher
            self._folder = self._observer = (
                "Checking…" if watcher is not None else "Not connected"
            )
            self.repair_button.setEnabled(watcher is not None)
            self.message.setText(
                _REPAIR_HINT
                if watcher is not None
                else "Check your Screenshots folder in Settings."
            )
        if self._pending is not None and time.monotonic() - self._probe_started > 2:
            self._folder = self._observer = "Checking…"
            self.message.setText("Monitoring check is taking longer than usual.")
        self._status = self._read_status()
        self._render()
        if watcher is not None and self._pending is None:
            self._start_probe(False)

    def _repair(self) -> None:
        if self._watcher is not self._get_watcher() or self._watcher is None:
            self._update_status()
            return
        self.repair_button.setEnabled(False)
        self.message.setText("Checking screenshot monitoring…")
        self._start_probe(True)

    def _start_probe(self, repair: bool) -> None:
        # A new Future detaches any previous read without sharing widget lifetime.
        self._discard_on_finish = False
        self._pending = Future()
        self._probe_started = time.monotonic()
        try:
            threading.Thread(
                target=_probe,
                args=(self._watcher, repair, self._pending),
                daemon=True,
                name="ApplicantScoutDiagnostics",
            ).start()
        except RuntimeError:
            self._pending.set_result(
                ("Unknown", "Unknown", "Could not start the check.")
            )
        self._poll.start()

    def _collect(self) -> None:
        if self._pending is None or not self._pending.done():
            return
        self._poll.stop()
        if self._watcher is not self._get_watcher():
            self._update_status()
            return
        if self._discard_on_finish:
            self.repair_button.setEnabled(True)
            self.message.setText(_REPAIR_HINT)
            self._start_probe(False)
            return
        previous = (self._folder, self._observer)
        self._folder, self._observer, message = self._pending.result()
        self._pending = None
        self.repair_button.setEnabled(True)
        if message or previous != (self._folder, self._observer):
            self.message.setText(message or _REPAIR_HINT)
        self._render()
