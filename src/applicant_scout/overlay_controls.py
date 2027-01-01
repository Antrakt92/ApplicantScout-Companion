"""Keyboard-accessible source, target key and role controls."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QIcon, QKeyEvent, QValidator
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QWidget,
)

from .constants import (
    ALL_ROLES,
    MPLUS_TARGET_KEY_MAX,
    MPLUS_TARGET_KEY_MIN,
    ROLE_GLYPHS,
    ROLE_LABELS,
    is_mplus_target_key,
)
from .overlay_presenters import count_phrase as _count_phrase

ROLE_ICON_SIZE = QSize(16, 16)
ROLE_ICON_FILES = {
    "TANK": "role_tank.png",
    "HEALER": "role_healer.png",
    "DAMAGER": "role_dps.png",
}
_ROLE_ICON_CACHE: dict[str, QIcon | None] = {}


def _role_icon(role: str) -> QIcon | None:
    if role not in _ROLE_ICON_CACHE:
        icon_name = ROLE_ICON_FILES.get(role)
        icon_path = (
            Path(__file__).with_name("assets") / "role_icons" / icon_name
            if icon_name
            else None
        )
        icon = QIcon(str(icon_path)) if icon_path and icon_path.is_file() else QIcon()
        _ROLE_ICON_CACHE[role] = icon if not icon.isNull() else None
    return _ROLE_ICON_CACHE[role]


class _KeyboardButton(QPushButton):
    """QPushButton with consistent Enter/Return activation outside dialogs."""

    def keyPressEvent(self, event: QKeyEvent) -> None:  # type: ignore[override]
        if event.key() in (
            Qt.Key.Key_Enter,
            Qt.Key.Key_Return,
        ):
            self.click()
            event.accept()
            return
        super().keyPressEvent(event)


def _widget_has_focus(widget: QWidget) -> bool:
    focus = QApplication.focusWidget()
    return focus is not None and (focus is widget or widget.isAncestorOf(focus))


class _TargetKeySpinBox(QSpinBox):
    """Zero follows the group. Only playable levels can override it."""

    def validate(self, text: str, pos: int, /) -> tuple[QValidator.State, str, int]:
        # Qt keeps its own prefix when a user types or pastes "+12".
        if text.startswith("++"):
            text, pos = text[1:], max(0, pos - 1)
        digits = text.removeprefix(self.prefix()).strip()
        # Allow the first digit of +12. Treat an unsupported level as an
        # unfinished edit so typing +51 cannot silently commit +5 instead.
        if digits.isdecimal():
            level = int(digits) if len(digits) <= 2 else -1
            if level and not is_mplus_target_key(level):
                return QValidator.State.Intermediate, text, pos
        return super().validate(text, pos)

    def stepBy(self, steps: int, /) -> None:
        self.interpretText()
        if steps > 0 and self.value() == 0:
            steps += MPLUS_TARGET_KEY_MIN - 1
        elif steps < 0 and self.value() + steps < MPLUS_TARGET_KEY_MIN:
            steps -= MPLUS_TARGET_KEY_MIN - 1
        super().stepBy(steps)


class SourceTabBar(QWidget):
    tabChanged = Signal(str)
    keyChanged = Signal(int)

    def __init__(
        self, parent=None, *, has_focus: Callable[[QWidget], bool] = _widget_has_focus
    ) -> None:
        super().__init__(parent)
        self._has_focus = has_focus
        self.setObjectName("sourceTabBar")
        self.setFixedHeight(30)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 3, 8, 3)
        layout.setSpacing(5)

        self._buttons: dict[str, QPushButton] = {}
        for key, label in (("applicants", "Applicants"), ("party", "Party")):
            button = _KeyboardButton(label)
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setAccessibleName(
                "Applicants view" if key == "applicants" else "Party view"
            )
            button.clicked.connect(lambda _checked=False, k=key: self.set_active(k))
            self._buttons[key] = button
            layout.addWidget(button)
        self._key_label = QLabel("Key")
        self._key_label.setObjectName("targetKeyLabel")
        self._key_label.setAccessibleName("Manual Mythic Plus target key label")
        key_label_font = self._key_label.font()
        key_label_font.setBold(True)
        self._key_label.setFont(key_label_font)
        layout.addWidget(self._key_label)
        self._key_control = QWidget(self)
        self._key_control.setObjectName("targetKeyControl")
        self._key_control.setFixedWidth(112)
        key_layout = QHBoxLayout(self._key_control)
        key_layout.setContentsMargins(0, 0, 0, 0)
        key_layout.setSpacing(0)
        self._key_spin = _TargetKeySpinBox()
        self._key_spin.setObjectName("targetKeySpin")
        self._key_spin.setRange(0, MPLUS_TARGET_KEY_MAX)
        self._key_spin.setKeyboardTracking(False)
        self._key_spin.setSpecialValueText("—")
        self._key_spin.setPrefix("+")
        self._key_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        # Qt's stylesheet box geometry collapses NoButtons editors in 6.12.
        # Keep spacing native and draw keyboard focus on the surrounding control.
        self._key_spin.setFrame(False)
        key_editor = self._key_spin.lineEdit()
        if key_editor is not None:
            key_editor.setTextMargins(6, 0, 0, 0)
        self._key_spin.installEventFilter(self)
        self._key_spin.setFixedWidth(64)
        self._key_spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._key_spin.setAccessibleName("Manual Mythic Plus target key")
        key_help = (
            f"Target Mythic+ key for Fit. Use Up or Down, or enter "
            f"{MPLUS_TARGET_KEY_MIN}–{MPLUS_TARGET_KEY_MAX}. Enter 0 to follow the group."
        )
        self._key_spin.setAccessibleDescription(key_help)
        self._key_spin.setToolTip(key_help)
        key_spin_font = self._key_spin.font()
        key_spin_font.setBold(True)
        self._key_spin.setFont(key_spin_font)
        self._key_spin.valueChanged.connect(self.keyChanged.emit)
        self._key_label.setBuddy(self._key_spin)
        key_layout.addWidget(self._key_spin)
        self._key_up_button = _KeyboardButton("+")
        self._key_up_button.setObjectName("targetKeyStepUp")
        self._key_up_button.setFixedSize(24, 22)
        self._key_up_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._key_up_button.setToolTip("Increase key level")
        self._key_up_button.setAccessibleName("Increase manual Mythic Plus target key")
        self._key_up_button.clicked.connect(self._key_spin.stepUp)
        key_layout.addWidget(self._key_up_button)
        self._key_down_button = _KeyboardButton("−")
        self._key_down_button.setObjectName("targetKeyStepDown")
        self._key_down_button.setFixedSize(24, 22)
        self._key_down_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._key_down_button.setToolTip("Decrease key level")
        self._key_down_button.setAccessibleName(
            "Decrease manual Mythic Plus target key"
        )
        self._key_down_button.clicked.connect(self._key_spin.stepDown)
        key_layout.addWidget(self._key_down_button)
        layout.addWidget(self._key_control)
        layout.addStretch(1)
        self._applicant_count = 0
        self._party_count = 0
        self._applicant_count_stale = False
        self._party_count_stale = False
        self._active_key = "applicants"
        self._target_key_visible = True
        self._layout_ready = False
        self.set_counts(applicants=0, party=0)
        self.set_active("applicants", emit=False)

    def set_counts(self, *, applicants: int, party: int) -> None:
        self._applicant_count = applicants
        self._party_count = party
        self._refresh_count_labels()

    def set_party_count_stale(self, stale: bool) -> None:
        self._party_count_stale = bool(stale)
        self._refresh_count_labels()

    def set_applicant_count_stale(self, stale: bool) -> None:
        self._applicant_count_stale = bool(stale)
        self._refresh_count_labels()

    def _refresh_count_labels(self) -> None:
        applicants_button = self._buttons["applicants"]
        applicant_stale_marker = "?" if self._applicant_count_stale else ""
        applicants_button.setText(
            f"Applicants ({self._applicant_count}{applicant_stale_marker})"
        )
        if self._applicant_count_stale:
            applicants_button.setToolTip(
                "Applicant list unavailable. Showing the last known count."
            )
            applicants_button.setAccessibleDescription(
                f"Show the last known {_count_phrase(self._applicant_count, 'application')}; "
                "the latest snapshot did not contain a complete applicant list."
            )
        else:
            applicants_button.setToolTip("")
            applicants_button.setAccessibleDescription(
                f"Show {_count_phrase(self._applicant_count, 'application')} "
                "in the applicant table."
            )
        stale_marker = "?" if self._party_count_stale else ""
        party_button = self._buttons["party"]
        party_button.setText(f"Party ({self._party_count}{stale_marker})")
        if self._party_count_stale:
            party_button.setToolTip(
                "Party list unavailable. Showing the last known count."
            )
            party_button.setAccessibleDescription(
                f"Show the last known {_count_phrase(self._party_count, 'party member')}; "
                "the latest snapshot omitted the roster."
            )
        else:
            party_button.setToolTip("")
            party_button.setAccessibleDescription(
                f"Show {_count_phrase(self._party_count, 'party member')} in the party table."
            )
        self._sync_compact_layout()

    def _sync_compact_layout(self) -> None:
        applicants_button = self._buttons["applicants"]
        marker = "?" if self._applicant_count_stale else ""
        full_label = f"Applicants ({self._applicant_count}{marker})"
        applicants_button.setText(full_label)
        self._key_label.setVisible(self._target_key_visible)
        spin_width = 64
        if self._target_key_visible and self._layout_ready:
            layout = self.layout()
            if layout is None:
                return
            margins = layout.contentsMargins()
            tabs_width = sum(
                button.sizeHint().width() for button in self._buttons.values()
            )
            available = self.width() - margins.left() - margins.right()
            required = (
                tabs_width
                + self._key_label.sizeHint().width()
                + 112
                + 3 * layout.spacing()
            )
            if required > available:
                self._key_label.hide()
                required = tabs_width + 112 + 2 * layout.spacing()
            if required > available:
                # WHY: Qt measures the full maximum key, including prefix and frame.
                minimum_spin_width = self._key_spin.minimumSizeHint().width()
                spin_width = max(minimum_spin_width, 64 - (required - available))
                required -= 64 - spin_width
            if required > available:
                applicants_button.setText(f"Apps ({self._applicant_count}{marker})")
        self._key_spin.setFixedWidth(spin_width)
        self._key_control.setFixedWidth(spin_width + 48)
        if not self._applicant_count_stale:
            applicants_button.setToolTip(
                full_label if applicants_button.text() != full_label else ""
            )

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # WHY: A newly constructed hidden child still has placeholder geometry.
        self._layout_ready = True
        self._sync_compact_layout()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self._key_spin and event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
        ):
            self._key_control.setProperty(
                "keyFocused", event.type() == QEvent.Type.FocusIn
            )
            self._key_control.style().unpolish(self._key_control)
            self._key_control.style().polish(self._key_control)
            self._key_control.update()
        return super().eventFilter(watched, event)

    def set_active(self, key: str, *, emit: bool = True) -> None:
        if key not in self._buttons:
            return
        for button_key, button in self._buttons.items():
            was_blocked = button.blockSignals(True)
            button.setChecked(button_key == key)
            button.blockSignals(was_blocked)
        self._active_key = key
        if emit:
            self.tabChanged.emit(key)

    def set_target_key(self, key_level: int, *, reset_edit: bool = False) -> None:
        key_level = key_level if is_mplus_target_key(key_level) else 0
        if not reset_edit and self._key_spin.value() == key_level:
            return
        was_blocked = self._key_spin.blockSignals(True)
        self._key_spin.setValue(key_level)
        self._key_spin.blockSignals(was_blocked)

    def set_target_key_visible(self, visible: bool) -> None:
        if not visible and self._has_focus(self._key_control):
            self._buttons[self._active_key].setFocus(Qt.FocusReason.OtherFocusReason)
        self._target_key_visible = visible
        self._key_control.setVisible(visible)
        self._sync_compact_layout()


# ───────────────────────────────────────────────────────────────────
# Role filter bar (above the info panel, below the title bar)


ROLE_FILTER_RESET_TEXT = "All"
ROLE_FILTER_RESET_TOOLTIP = "Show all roles"
ROLE_FILTER_RESET_SIZE = QSize(34, 20)


class RoleFilterBar(QWidget):
    """Top toolbar with 3 toggle buttons (TANK / HEAL / DPS) + reset/status.

    Empty filter set = show all (default). All-3-selected is semantically
    equivalent to empty for count-display purposes — `set_status()` checks
    against `ALL_ROLES`; OverlayWindow uses `_is_filter_active()` for the
    same check before deciding row visibility math.

    Each role toggle adds/removes its role from the active filter set. The reset
    button clears all toggles and emits a single empty filter set. Buttons join
    the focus chain only after the top-level overlay has been explicitly
    activated; passive in-game show paths still do not take focus."""

    filterChanged = Signal(set)

    def __init__(
        self, parent=None, *, has_focus: Callable[[QWidget], bool] = _widget_has_focus
    ) -> None:
        super().__init__(parent)
        self._has_focus = has_focus
        self.setObjectName("roleFilterBar")
        self.setFixedHeight(30)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 3, 8, 3)
        layout.setSpacing(5)

        self._buttons: dict[str, QPushButton] = {}
        self._active: set[str] = set()
        self._role_button_text: dict[str, str] = {}
        # Order: TANK | HEAL | DPS — matches Blizzard role-checkbox UI in
        # Group Finder for muscle-memory consistency.
        for role in ("TANK", "HEALER", "DAMAGER"):
            btn = _KeyboardButton(ROLE_LABELS[role])
            btn.setCheckable(True)
            btn.setObjectName(f"roleBtn_{role}")
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            accessible_role = {
                "TANK": "Tank",
                "HEALER": "Healer",
                "DAMAGER": "Damage dealer",
            }[role]
            btn.setAccessibleName(f"{accessible_role} role filter")
            btn.setAccessibleDescription(
                f"Toggle entries containing a {accessible_role.lower()}."
            )
            icon = _role_icon(role)
            if icon is not None:
                btn.setIcon(icon)
                btn.setIconSize(ROLE_ICON_SIZE)
            else:
                btn.setText(f"{ROLE_GLYPHS[role]} {ROLE_LABELS[role]}")
            btn.toggled.connect(lambda on, r=role: self._on_toggled(r, on))
            self._buttons[role] = btn
            self._role_button_text[role] = btn.text()
            layout.addWidget(btn)

        layout.addStretch(1)
        self._reset_btn = _KeyboardButton(ROLE_FILTER_RESET_TEXT)
        self._reset_btn.setObjectName("roleFilterReset")
        self._reset_btn.setFixedSize(ROLE_FILTER_RESET_SIZE)
        self._reset_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._reset_btn.setToolTip(ROLE_FILTER_RESET_TOOLTIP)
        self._reset_btn.setAccessibleName("Clear role filters")
        self._reset_btn.setAccessibleDescription("Show entries for every role.")
        self._reset_btn.clicked.connect(lambda _checked=False: self._reset())
        self._reset_btn.hide()
        layout.addWidget(self._reset_btn)

        self._status = QLabel("")
        self._status.setObjectName("roleFilterStatus")
        self._status.setAccessibleName("Role filter result count")
        layout.addWidget(self._status)

    def _on_toggled(self, role: str, on: bool) -> None:
        if on:
            self._active.add(role)
        else:
            self._active.discard(role)
        self._sync_reset_button()
        self.filterChanged.emit(set(self._active))

    def _reset(self) -> None:
        if not self._active:
            return
        for btn in self._buttons.values():
            was_blocked = btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(was_blocked)
        self._active.clear()
        self._status.setText("")
        self._sync_reset_button()
        self.filterChanged.emit(set())

    def _sync_reset_button(self) -> None:
        if not self._active and self._has_focus(self._reset_btn):
            self._buttons["TANK"].setFocus(Qt.FocusReason.OtherFocusReason)
        self._reset_btn.setVisible(bool(self._active))

    def tooltip_widgets(self) -> tuple[QWidget, ...]:
        return (
            self._buttons["TANK"],
            self._buttons["HEALER"],
            self._buttons["DAMAGER"],
            self._reset_btn,
        )

    def set_status(self, visible: int, total: int) -> None:
        """Show 'showing N / total' only when filter is active AND some rows
        are hidden. All-3-selected (== ALL_ROLES) treated as inactive for
        display purposes — empty status."""
        is_active = bool(self._active) and self._active != ALL_ROLES
        if not is_active or visible == total:
            self._status.setText("")
        else:
            self._status.setText(f"showing {visible} / {total} entries")
        self._sync_compact_layout()

    def _sync_compact_layout(self) -> None:
        layout = self.layout()
        if layout is None:
            return
        for role, button in self._buttons.items():
            text = self._role_button_text[role]
            if button.text() != text:
                button.setText(text)
        buttons: list[QPushButton] = []
        for index in range(layout.count()):
            item = layout.itemAt(index)
            button = item.widget() if item is not None else None
            if isinstance(button, QPushButton) and not button.isHidden():
                buttons.append(button)
        button_width = sum(
            max(button.minimumSizeHint().width(), button.minimumWidth())
            for button in buttons
        )
        has_status = bool(self._status.text())
        required = button_width + 16 + 5 * (len(buttons) - 1)
        if has_status:
            required += self._status.minimumSizeHint().width() + 5
        compact = required > self.width()
        icons_only = (
            compact and button_width + 8 + 3 * (len(buttons) - 1) > self.width()
        )
        for role, button in self._buttons.items():
            if icons_only:
                text = "" if not button.icon().isNull() else ROLE_GLYPHS[role]
                if button.text() != text:
                    button.setText(text)
            tooltip = button.accessibleName() if icons_only else ""
            if button.toolTip() != tooltip:
                button.setToolTip(tooltip)
        layout.setContentsMargins(4 if compact else 8, 3, 4 if compact else 8, 3)
        layout.setSpacing(3 if compact else 5)
        self._status.setVisible(has_status and not compact)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_compact_layout()
