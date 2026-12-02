"""PySide6 frameless always-on-top overlay window with applicant table."""

from __future__ import annotations


import html
import ctypes
import logging
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from math import ceil
from pathlib import Path

import httpx
from shiboken6 import isValid as _is_qobject_valid
from PySide6.QtCore import (
    QEvent,
    Qt,
    QSize,
    Signal,
    QTimer,
    QRunnable,
    QThreadPool,
    QObject,
    QPoint,
    QRect,
    QRectF,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPalette,
    QPainter,
    QPainterPath,
    QPixmap,
    QRegion,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QFrame,
    QGridLayout,
    QLayout,
    QLayoutItem,
    QScrollArea,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QSizeGrip,
    QSizePolicy,
    QSpinBox,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QHeaderView,
    QStyle,
    QStyleOptionViewItem,
)


from .constants import (
    ALL_ROLES,
    CLASS_COLOURS,
    CLASS_TEXT_COLOURS,
    CURRENT_RAID_ENCOUNTERS,
    MPLUS_CATEGORY_ID,
    ROLE_COLOURS,
    ROLE_GLYPHS,
    ROLE_LABELS,
    SPEC_ID_TO_WCL_NAME,
    SPEC_SHORT_NAMES,
    can_be_keystone_listing,
    mplus_dungeon_name_for_challenge_map_id,
    percentile_colour,
    rio_score_colour,
)
from .compatibility import addon_version_warning
from .fetch_operation import FetchOperation
from .wcl_availability import RaidBossDetails, UNUSABLE_AVAILABILITY_STATES
from .usage_events import UsageActivity
from . import overlay_presenters as _presenters
from . import overlay_rows as _overlay_rows
from . import overlay_fetch as _overlay_fetch
from . import overlay_health as _overlay_health
from . import overlay_row_renderer as _overlay_row_renderer
from . import overlay_table as _overlay_table
from .foreground_hook import ForegroundHook, ForegroundHookError
from .metric_preferences import (
    DEFAULT_METRIC_PREFERENCES,
    MetricPreferences,
    effective_wcl_preferences_for_spec,
)
from .scoring import (
    CONTEXT_MPLUS,
    CONTEXT_RAID,
    MPLUS_LIMIT_BELOW_TARGET,
    MPLUS_LIMIT_NO_RELEVANT_WCL,
    MPLUS_LIMIT_NO_SAME_DUNGEON,
    MPLUS_LIMIT_SPARSE_COVERAGE,
    CandidateFit,
    PackageFit,
    candidate_fit,
    detect_listing_context,
    effective_rio_score,
    fit_colour,
    listing_dungeon_keys,
    package_fit,
    positive_int,
    role_mplus_view,
    safe_percent,
    wcl_scope_usable,
)
from .screenshot import is_wire_version_reject_reason
from .updater import UpdateProgress
from .state import (
    Applicant,
    AppState,
    Listing,
    LauncherPosition,
    WindowGeometry,
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    WINDOW_GEOMETRY_LAYOUT_VERSION,
    save_geometry,
    load_geometry,
    load_launcher_position,
    save_launcher_position,
)
from .window_geometry import clamp_geometry_to_screens
from .wcl import (
    WCLClient,
    WCLApiError,
    WCLRequestCancelled,
    WCLAuthError,
    WCL_ERROR_AUTH,
    WCL_ERROR_GRAPHQL,
    WCL_ERROR_MALFORMED,
    WCL_ERROR_NETWORK,
    WCL_ERROR_RATE_LIMITED,
    WCL_ERROR_RESTRICTED,
    WCL_ERROR_SERVER,
    CharacterCache,
    CharacterRanks,
    derive_server_slug,
    default_realm_from_player,
    split_name_realm,
    wcl_metric_role,
)


_log = logging.getLogger("applicant_scout.overlay")


# Bound for the terminal WCL fetch drain: waitForDone(-1) hangs quit forever
# when a task never returns (clear() only discards queued work, in-flight
# network tasks keep running). The quit path persists caches unconditionally
# on the not-drained branch instead.
_FETCH_SHUTDOWN_TIMEOUT_MS = 8000


# Keep existing evidence column indices stable; Fit is moved visually after RIO.
# Cap Name growth so one long character name cannot force the overlay wide.
COLUMN_HEADERS = ["Spec", "Name", "iLvl", "RIO", "Normal", "Heroic", "Mythic", "M+ DPS", "Fit"]
_SortMenuContext = tuple[str, tuple[int, bool] | None, tuple[tuple[int, str], ...]]
COLUMN_WIDTHS = [74, 112, 44, 72, 64, 64, 64, 112, 90]
NAME_COLUMN_MAX_WIDTH = 126
DUNGEON_NAME_WIDTH = 148
DUNGEON_KEY_WIDTH = 72
DUNGEON_WCL_KEY_WIDTH = 72
DUNGEON_METRIC_WIDTH = 58
RAID_NAME_WIDTH = DUNGEON_NAME_WIDTH
RAID_KILL_WIDTH = 138
RAID_METRIC_WIDTH = 246
RAID_SINGLE_KILL_WIDTH = 42
RAID_SINGLE_METRIC_WIDTH = 72
# The 300 px window minimum leaves 260 px for four labels after frame,
# margins, and grid gaps. Keep a usable name lane; split the remaining
# multi-raid space close to the preferred 96:168 kill/metric ratio.
DETAIL_COMPACT_NAME_WIDTH = 56
RAID_COMPACT_KILL_WIDTH = 74
RAID_COMPACT_METRIC_WIDTH = 130
METRIC_COLUMN_TEXT_PADDING = 14
COL_SPEC, COL_NAME, COL_ILVL, COL_RIO, COL_N, COL_H, COL_M, COL_MPLUS, COL_FIT = range(9)
FIT_GROUP_BACKGROUND = "#343946"
RAID_COL_BY_TARGET = {"N": COL_N, "H": COL_H, "M": COL_M}
WINDOW_CHROME_WIDTH = 12
# Name and raid metric columns grow from rendered content after construction;
# a populated table can also need the native vertical scrollbar. Reserve both
# at the initial content-safe width so a fresh raid view does not immediately
# gain a horizontal scrollbar. Explicit user-resized geometries stay honored.
CONTENT_SAFE_WINDOW_BUFFER = 40
MIN_VISIBLE_WINDOW_WIDTH = 420
USER_MIN_WINDOW_WIDTH = 300
USER_MIN_WINDOW_HEIGHT = 220
STATUS_ROW_SINGLE_LINE_MIN_WIDTH = 460
# Three consecutive rejects rule out corrupt frames/transient resends.
# Reset on any successful decode so transient glitches never latch.
WIRE_VERSION_REJECT_THRESHOLD = 3
WIRE_VERSION_REJECT_MESSAGE = (
    "ApplicantScout addon uses a newer format — update the companion app."
)
APPLICANT_ROW_HEIGHT = 27
INFO_PANEL_MIN_HEIGHT = 80
INFO_PANEL_PREFERRED_HEIGHT = 238
# Preferred height is tuned for the original 9-row raid detail view; extra
# seasonal mini-raid bosses should expand target_height() instead of squeezing.
INFO_PANEL_DETAIL_BASE_ROWS = 9
INFO_PANEL_EXTRA_DETAIL_ROW_HEIGHT = 17
LAUNCHER_SIZE = 42
GAME_FOREGROUND_POLL_MS = 500
# Slow alt-tab watchdog: when both overlay and launcher are hidden there is
# still a surface whose visibility could change (game return must restore
# it), so polling drops to this cadence instead of stopping. Stopping here
# caused the alt-tab dead state: with no new snapshot/data arriving, nothing
# ever restarted the timer and neither surface came back.
GAME_FOREGROUND_POLL_SLOW_MS = 3000
# Event-driven quota refresh (fetch completions push the latest snapshot
# directly); this fallback only advances the reset countdown and the
# "shot Xs ago" chip when quota/decode state exists. Idle windows stop it.
QUOTA_FALLBACK_POLL_MS = 30000
LAUNCHER_DRAG_POLL_MS = 16
LAUNCHER_DRAG_RELEASE_GRACE_S = 1.0
LAUNCHER_FOREGROUND_GRACE_S = 3.0
# Short single-shot anti-flicker grace for confirmed game-focus loss. The
# WinEvent hook + fast poll deliver the loss promptly, so the open overlay
# only waits out one paint/focus transient before hiding. Never re-armed by
# repeated loss syncs (see _sync_game_foreground_visibility); only genuine
# interaction holds (active window / cursor over overlay) extend visibility.
OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S = 0.4
# Manual re-open latch: a user-initiated show while the game is not
# positively foreground (tray restore outside the game, badge click during
# a loading screen) stamps this grace. While fresh, the foreground sync
# never hides the overlay but keeps tracking _game_foreground so hide +
# recovery behave normally after expiry. In-game restores do NOT stamp it
# (alt-tabbing away from an open overlay still hides after the short loss
# grace above), and snapshot-driven auto-shows (_maybe_show, game-return
# restores) never stamp it either.
MANUAL_REOPEN_FOREGROUND_GRACE_S = 5.0
# Task-switcher settle: while Alt+Tab is held, foreground flaps game →
# switcher → game roughly every second (live trace: XamlExplorerHostIslandWindow
# "Task Switching", ForegroundStaging, NULL-hwnd transients between). Every
# game flap would otherwise show()+raise_() our topmost windows ABOVE the
# DWM-composited switcher. While switcher-class windows (matched by CLASS —
# titles vary) are sighted, surfaces hide immediately (no anti-flicker grace:
# the switcher is unambiguous, unlike focus flickers) and the last sighting
# timestamp blocks the show path until the game foreground is stable for
# this long. A bare NULL foreground hwnd is NOT a switcher sighting — raid
# joins / loading screens report no focused window exactly like this, so it
# falls under the UNKNOWN foreground state (never hides, never arms the
# loss grace) instead of the immediate-hide path.
TASK_SWITCHER_SETTLE_MS = 800
TASK_SWITCHER_SETTLE_S = TASK_SWITCHER_SETTLE_MS / 1000.0
_TASK_SWITCHER_WINDOW_CLASSES = frozenset(
    {"XamlExplorerHostIslandWindow", "ForegroundStaging"}
)
VK_LBUTTON = 0x01
MPLUS_GROUP_COLUMN_WIDTH = 112
MPLUS_PACKAGE_TEXT_ROLE = Qt.ItemDataRole.UserRole + 20
MPLUS_PACKAGE_BG_ROLE = Qt.ItemDataRole.UserRole + 21
MPLUS_INDIVIDUAL_TEXT_ROLE = Qt.ItemDataRole.UserRole + 22
MPLUS_INDIVIDUAL_FG_ROLE = Qt.ItemDataRole.UserRole + 23
MPLUS_INDIVIDUAL_BG_ROLE = Qt.ItemDataRole.UserRole + 24
ROW_BASE_ACCESSIBLE_DESCRIPTION_ROLE = Qt.ItemDataRole.UserRole + 30
# Stamped font signature for width-cache keys (H4). Storing the font string
# at render time keeps measurement signatures cheap: building them from
# live item.font().toString() per cell costs as much as the shaping itself.
CELL_FONT_SIG_ROLE = Qt.ItemDataRole.UserRole + 31
MPLUS_GROUP_LANE_MAX_WIDTH = 96
MPLUS_GROUP_LANE_MIN_WIDTH = 42
MPLUS_INDIVIDUAL_LANE_MIN_WIDTH = 40
MPLUS_TARGET_KEY_MAX = 99
_TABLE_DETAIL_ONLY_APPLICANT_FIELDS = {"raid_boss_parses"}

MAX_WCL_RETRY_BATCH = 3
WCL_RETRY_CUSHION_MS = 250
WCL_RETRY_BATCH_DELAY_MS = 1500
LEGACY_COMPACT_WINDOW_WIDTH = 526
_RETRYABLE_WCL_ERROR_KINDS = frozenset(
    {WCL_ERROR_RATE_LIMITED, WCL_ERROR_SERVER, WCL_ERROR_NETWORK}
)
_MANUAL_WCL_RETRY_ERROR_KINDS = frozenset({WCL_ERROR_GRAPHQL, WCL_ERROR_MALFORMED})
_RAID_DETAIL_SUPERSEDED = "superseded"
ROLE_ICON_SIZE = QSize(16, 16)
ROLE_ICON_FILES = {
    "TANK": "role_tank.png",
    "HEALER": "role_healer.png",
    "DAMAGER": "role_dps.png",
}
_ROLE_ICON_CACHE: dict[str, QIcon | None] = {}


# P11 pure width math: zero-behavior extraction from
# OverlayWindow._metric_column_required_width. The overlay measures
# QFontMetrics/icon sizes at the call site and passes plain ints in, so this
# section never touches Qt and is unit-testable without a QApplication.
@dataclass(frozen=True, slots=True)
class RowWidthInput:
    """Pre-measured plain cell data for one table row."""

    text: str
    line_widths: tuple[int, ...] = ()
    package_width: int | None = None
    individual_width: int | None = None
    has_icon: bool = False
    icon_width: int = 0
    rio_compact_cap: int | None = None


def _row_text_width(col: int, row: RowWidthInput) -> int | None:
    """Width contribution of one row, or None when the row is skipped."""
    if col == COL_FIT and row.package_width is not None:
        individual = row.individual_width if row.individual_width is not None else 0
        return (
            min(MPLUS_GROUP_LANE_MAX_WIDTH, max(MPLUS_GROUP_LANE_MIN_WIDTH, row.package_width + 12))
            + max(MPLUS_INDIVIDUAL_LANE_MIN_WIDTH, individual + 12)
            + 1
        )
    if not row.text or not row.line_widths:
        return None
    text_width = max(row.line_widths) + METRIC_COLUMN_TEXT_PADDING
    if col == COL_NAME:
        return min(NAME_COLUMN_MAX_WIDTH, text_width)
    if col == COL_SPEC and row.has_icon:
        return text_width + row.icon_width + 4
    if col == COL_RIO and "\n" not in row.text and row.rio_compact_cap is not None:
        return min(text_width, row.rio_compact_cap)
    return text_width


def measure_column_width(col: int, rows: Sequence[RowWidthInput]) -> int:
    """Max row-driven width for a column from plain pre-measured inputs."""
    width = 0
    for row in rows:
        row_width = _row_text_width(col, row)
        if row_width is not None and row_width > width:
            width = row_width
    return width


# P2: auth-chip state lives in overlay_health (single source of truth).
# Re-exported here so existing imports (tests, __main__) keep working;
# the table is not duplicated.
ChipState = _overlay_health.ChipState
_AUTH_CHIP_DEFAULT = _overlay_health._AUTH_CHIP_DEFAULT
AUTH_CHIP_STATES = _overlay_health.AUTH_CHIP_STATES


def auth_chip_for(state: str, error_kind: str | None) -> ChipState:
    """Pure auth-chip lookup keyed by connection state and error kind."""
    return _overlay_health.auth_chip_for(state, error_kind)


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


# Shared cell-font instances per (source font, bold). Callers must not mutate
# the returned QFont. Keyed by a cheap font signature (attribute reads, not
# toString()), so font/theme changes naturally miss and rebuild without
# explicit invalidation.
_CELL_FONT_CACHE: dict[tuple, QFont] = {}
_FONT_SIG_CACHE: dict[tuple, str] = {}


def _font_sig_of(font: QFont) -> str:
    """Stable font identity without building toString() per call."""
    key = (
        font.family(),
        font.pointSizeF(),
        font.pixelSize(),
        font.weight(),
        font.fixedPitch(),
    )
    sig = _FONT_SIG_CACHE.get(key)
    if sig is None:
        sig = font.toString()
        _FONT_SIG_CACHE[key] = sig
    return sig


def _font_cache_key(source: QFont, bold: bool) -> tuple:
    return (
        source.family(),
        source.pointSizeF(),
        source.pixelSize(),
        source.weight(),
        source.bold(),
        bold,
    )


def _bold_cell_font(base: QFont | None = None) -> QFont:
    # Shared instance per source font: callers must not mutate the result.
    # The table font is uniform, so steady-state renders hit the cache and
    # skip QFont construction entirely.
    source = base or QApplication.font()
    key = ("bold",) + _font_cache_key(source, True)
    cached = _CELL_FONT_CACHE.get(key)
    if cached is None:
        font = QFont(source)
        if font.pointSize() <= 0 and font.pixelSize() <= 0:
            font = QFont(QApplication.font())
        font.setBold(True)
        _CELL_FONT_CACHE[key] = font
        return font
    return cached


def _metric_cell_font(
    base: QFont | None = None,
    *,
    bold: bool | None = None,
) -> QFont:
    # Shared instance per (source font, bold): avoids the per-cell
    # QFontDatabase.systemFont query that dominated row rendering.
    source = QFont(base or QApplication.font())
    if source.pointSize() <= 0 and source.pixelSize() <= 0:
        source = QFont(QApplication.font())
    resolved_bold = source.bold() if bold is None else bold
    key = ("metric",) + _font_cache_key(source, resolved_bold)
    cached = _CELL_FONT_CACHE.get(key)
    if cached is None:
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        if source.pixelSize() > 0:
            font.setPixelSize(source.pixelSize())
        elif source.pointSizeF() > 0:
            font.setPointSizeF(source.pointSizeF())
        font.setBold(resolved_bold)
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        _CELL_FONT_CACHE[key] = font
        return font
    return cached


# Per-column legend shown when the user hovers a header cell. Keep this to
# quick definitions; durable scoring policy belongs in README/help copy and the
# row hover panel.
# Indexed by column INDEX (matches COLUMN_HEADERS positions) so refactors
# of header text don't desync the lookup.
_RAID_HEADER_TOOLTIP = (
    "WCL best / median averages across bosses, for this spec.\n"
    "Healers: HPS. Others: DPS."
)

HEADER_TOOLTIPS: list[str] = [
    # Spec
    "",
    # Name
    "",
    # iLvl
    "",
    # RIO
    "RaiderIO M+ score. Brackets show the main's score, when higher.",
    # WCL raid summaries are averages supplied by Warcraft Logs.
    _RAID_HEADER_TOOLTIP,
    _RAID_HEADER_TOOLTIP,
    _RAID_HEADER_TOOLTIP,
    "WCL best / median averages from the dungeon brackets shown in details, "
    "then their logged key range.\n"
    "Near the target key when available; highest logged keys when there is no target.\n"
    "DPS for every role, including healers. Nearby selected brackets feed M+ Fit.",
    "Target estimate (0–100); not a WCL percentile, overall skill, or success probability.\n"
    "G3 = 3 players. Group estimate on the left; individual on the right.\n"
    "Partial groups have no combined estimate.",
]


MPLUS_FIT_EXPLANATION = (
    "Fit combines applying-spec WCL damage around this key with verified in-time RaiderIO experience.\n"
    "Nearby logged performance is primary; timed experience provides bounded additional support.\n"
    "With one source available, the estimate identifies that source. Missing evidence is not a zero result.\n"
    "Only in-time RaiderIO keys establish successful completions; WCL logs do not establish timer success.\n"
    "It is not a WCL parse percentile or a success probability.\n"
    "M+ parses measure damage, not healing, survival, or utility."
)


# ───────────────────────────────────────────────────────────────────
# WCL fetch worker (off main thread)


class _FetchSignals(QObject):
    done = Signal(object, object)  # _FetchIdentity, CharacterRanks
    networkDone = Signal(object, object)  # excludes cache-only completions


class _RaidBossFetchSignals(QObject):
    done = Signal(object, object, object, object)  # identity, rows, error, kind
    networkDone = Signal(object, object, object, object)


@dataclass(frozen=True)
class _FetchIdentity:
    applicant_id: str
    charname_key: str
    server_slug: str
    region: str
    spec_id: int
    metric_role: str
    row_source: str = "applicants"
    runtime_generation: int = 0
    metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES
    listing_session_generation: int = 0
    # Target equality remains reusable; a worker lifetime has separate ownership.
    operation: FetchOperation | None = field(default=None, compare=False, repr=False)
    cache_publication_epoch: int | None = field(default=None, compare=False, repr=False)
    response_publication_epoch: int | None = field(default=None, compare=False, repr=False)

    @property
    def storage_key(self) -> str:
        if self.row_source == "applicants":
            return self.applicant_id
        return f"{self.row_source}:{self.applicant_id}"

    @property
    def network_key(self) -> str:
        return "|".join(
            (
                self.charname_key,
                self.server_slug,
                self.region,
                str(self.spec_id),
                self.metric_role,
                str(self.runtime_generation),
                str(self.listing_session_generation),
                self.metric_preferences.cache_key(),
            )
        )


@dataclass(frozen=True)
class _RaidBossFetchFailure:
    expires_at: float | None
    error_kind: str
    message: str = ""


_GroupMarker = _overlay_rows.GroupMarker


def _fetch_identity_for_applicant(
    applicant: Applicant,
    player_full_name: str,
    region: str,
    metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
    runtime_generation: int = 0,
    listing_session_generation: int = 0,
    row_source: str = "applicants",
) -> tuple[_FetchIdentity, str] | None:
    charname, realm = split_name_realm(
        applicant.name, default_realm_from_player(player_full_name)
    )
    server_slug = derive_server_slug(realm)
    if not charname or not server_slug:
        return None
    effective_preferences = effective_wcl_preferences_for_spec(
        applicant.spec_id,
        metric_preferences,
    )
    return (
        _FetchIdentity(
            applicant_id=applicant.applicant_id,
            charname_key=charname.lower(),
            server_slug=server_slug,
            region=region,
            spec_id=applicant.spec_id,
            metric_role=wcl_metric_role(applicant.role),
            row_source=row_source,
            runtime_generation=runtime_generation,
            metric_preferences=effective_preferences,
            listing_session_generation=listing_session_generation,
        ),
        charname,
    )


def _same_fetch_target_except_preferences(
    left: _FetchIdentity, right: _FetchIdentity
) -> bool:
    return (
        left.applicant_id == right.applicant_id
        and left.row_source == right.row_source
        and left.charname_key == right.charname_key
        and left.server_slug == right.server_slug
        and left.region == right.region
        and left.spec_id == right.spec_id
        and left.metric_role == right.metric_role
        and left.runtime_generation == right.runtime_generation
        and left.listing_session_generation == right.listing_session_generation
    )


def _discard_tracked_fetch(
    storage_key: str,
    in_flight: dict[str, _FetchIdentity],
    waiters_by_target: dict[str, dict[str, _FetchIdentity]],
) -> None:
    identity = in_flight.pop(storage_key, None)
    if identity is None:
        return
    for network_key, waiters in list(waiters_by_target.items()):
        waiter = waiters.get(storage_key)
        if waiter is None or waiter.operation is not identity.operation or waiter != identity:
            continue
        waiters.pop(storage_key)
        if not waiters:
            waiters_by_target.pop(network_key, None)
            if identity.operation is not None:
                identity.operation.retire()
        return


def _coalesce_tracked_fetch(
    identity: _FetchIdentity,
    in_flight: dict[str, _FetchIdentity],
    waiters_by_target: dict[str, dict[str, _FetchIdentity]],
) -> bool:
    for waiters in waiters_by_target.values():
        owner = next((
            waiter for waiter in waiters.values()
            if waiter.network_key == identity.network_key
            and in_flight.get(waiter.storage_key) == waiter
            and in_flight[waiter.storage_key].operation is waiter.operation
            and (waiter.operation is None or waiter.operation.is_active())
        ), None)
        if owner is None:
            continue
        previous = in_flight.get(identity.storage_key)
        if previous is not None and previous.operation is not owner.operation:
            _discard_tracked_fetch(identity.storage_key, in_flight, waiters_by_target)
        shared = replace(identity, operation=owner.operation,
                         cache_publication_epoch=owner.cache_publication_epoch)
        in_flight[shared.storage_key] = shared
        waiters[shared.storage_key] = shared
        return True
    return False


def _operation_owns_route(
    identity: _FetchIdentity,
    waiters_by_target: Mapping[str, Mapping[str, _FetchIdentity]],
) -> bool:
    operation = identity.operation
    if operation is None:
        return True  # direct cache result has no worker ownership
    waiters = waiters_by_target.get(identity.network_key)
    return (
        operation.is_active() and bool(waiters)
        and all(waiter.operation is operation for waiter in waiters.values())
    )


def _fetch_completion_route_key(
    identity: _FetchIdentity,
    waiters_by_target: Mapping[str, Mapping[str, _FetchIdentity]],
) -> str:
    # Workers complete on their original route; a cache hit uses current row
    # targets, including party waiters rebound after the listing was cleared.
    if identity.operation is not None or identity.network_key in waiters_by_target:
        return identity.network_key
    for network_key, waiters in waiters_by_target.items():
        if any(waiter.network_key == identity.network_key for waiter in waiters.values()):
            return network_key
    return identity.network_key


def _retire_unrepresented_operations(
    before: Mapping[str, Mapping[str, _FetchIdentity]],
    after: Mapping[str, Mapping[str, _FetchIdentity]],
) -> None:
    retained = {identity.operation for waiters in after.values() for identity in waiters.values()}
    for waiters in before.values():
        for identity in waiters.values():
            if identity.operation is not None and identity.operation not in retained:
                identity.operation.retire()


def _tracked_fetch_covers(
    identity: _FetchIdentity,
    in_flight: Mapping[str, _FetchIdentity],
) -> bool:
    current = in_flight.get(identity.storage_key)
    return (
        current is not None
        and (current.operation is None or current.operation.is_active())
        and _same_fetch_target_except_preferences(current, identity)
        and current.metric_preferences.covers(identity.metric_preferences)
    )


def _cache_response_may_be_delivered(
    cache: CharacterCache, identity: _FetchIdentity, *, raid_details: bool, not_found: bool,
) -> bool:
    checker = getattr(cache, "can_deliver_response", None)
    if callable(checker):
        return checker(
            identity.charname_key, identity.server_slug, identity.region,
            identity.spec_id, identity.metric_role, identity.metric_preferences,
            expected_publication_epoch=(identity.response_publication_epoch
                                        if identity.response_publication_epoch is not None
                                        else identity.cache_publication_epoch),
            raid_details=raid_details, not_found=not_found,
        ) is True
    return identity.cache_publication_epoch is None


def _unavailable_ranks(preferences: MetricPreferences) -> CharacterRanks:
    return replace(CharacterRanks.empty(), availability={
        scope: "unavailable" for scope in ("mplus", "raid_normal", "raid_heroic", "raid_mythic")
        if getattr(preferences, scope)
    })


def _negative_response_identity(cache: CharacterCache, identity: _FetchIdentity) -> _FetchIdentity:
    getter = getattr(cache, "current_not_found_publication_epoch", None)
    receipt = getter(identity.charname_key, identity.server_slug, identity.region) if callable(getter) else None
    if type(receipt) is int and receipt >= 0:
        return replace(identity, response_publication_epoch=receipt)
    return identity


def _read_cached_ranks(
    cache: CharacterCache, identity: _FetchIdentity, name: str | None = None,
) -> tuple[CharacterRanks | None, _FetchIdentity]:
    receipt: list[int] = []
    ranks = cache.get(
        name if name is not None else identity.charname_key,
        identity.server_slug, identity.region, identity.spec_id,
        identity.metric_role, identity.metric_preferences,
        **({"publication_receipt": receipt} if isinstance(cache, CharacterCache) else {}),
    )
    if receipt:
        identity = replace(identity, response_publication_epoch=receipt[-1])
    return ranks, identity


def _raid_rows_for_delivery(
    cache: CharacterCache, identity: _FetchIdentity, rows: dict[str, list[dict[str, object]]],
) -> RaidBossDetails | None:
    values: dict[str, list[dict[str, object]]] = {}
    availability: dict[str, str] = {}
    receipts: dict[str, int] = {}
    any_current = False
    for difficulty, scope in (("N", "raid_normal"), ("H", "raid_heroic"), ("M", "raid_mythic")):
        if not getattr(identity.metric_preferences, scope):
            continue
        receipt = rows.publication_epochs.get(difficulty) if isinstance(rows, RaidBossDetails) else None
        scoped = MetricPreferences(mplus=False, raid_normal=difficulty == "N",
                                   raid_heroic=difficulty == "H", raid_mythic=difficulty == "M")
        source = replace(identity, metric_preferences=scoped, response_publication_epoch=None,
                         cache_publication_epoch=receipt if receipt is not None else identity.cache_publication_epoch)
        if _cache_response_may_be_delivered(cache, source, raid_details=True, not_found=False):
            any_current = True
            availability[difficulty] = rows.availability.get(difficulty, "unavailable") if isinstance(rows, RaidBossDetails) else "available"
            if availability[difficulty] not in UNUSABLE_AVAILABILITY_STATES:
                values[difficulty] = [dict(row) for row in rows.get(difficulty, [])]
            if receipt is not None:
                receipts[difficulty] = receipt
        else:
            availability[difficulty] = "unavailable"
    return RaidBossDetails(values, availability=availability, publication_epochs=receipts) if any_current else None


class _FetchTask(QRunnable):
    def __init__(
        self,
        identity: _FetchIdentity,
        name: str,
        client: WCLClient,
        cache: CharacterCache,
    ):
        super().__init__()
        self.signals = _FetchSignals()
        self._identity = (
            identity if identity.operation is not None
            else replace(identity, operation=FetchOperation())
        )
        self._name = name
        self._client = client
        self._cache = cache
        self._cache_generation = cache.generation
        self._cache_publication_epoch = (identity.cache_publication_epoch
                                         if identity.cache_publication_epoch is not None
                                         else getattr(cache, "publication_epoch", None))
        self._identity = replace(self._identity, cache_publication_epoch=self._cache_publication_epoch)

    def run(self) -> None:
        identity = self._identity
        if identity.operation is not None and not identity.operation.is_active():
            return
        started_at = time.perf_counter()
        _log.debug(
            "WCL fetch started: %s-%s region=%s spec=%s role=%s prefs=%s",
            self._name,
            identity.server_slug,
            identity.region,
            identity.spec_id,
            identity.metric_role,
            identity.metric_preferences.cache_key(),
        )
        cached, cached_identity = _read_cached_ranks(self._cache, identity, self._name)
        if identity.operation is not None and not identity.operation.is_active():
            return
        if cached is not None and self._cache.generation == self._cache_generation:
            _log.debug(
                "WCL fetch cache hit: %s-%s in %.2fs",
                self._name,
                identity.server_slug,
                time.perf_counter() - started_at,
            )
            self.signals.done.emit(_negative_response_identity(self._cache, cached_identity) if cached.not_found else cached_identity, cached)
            return
        try:
            ranks = self._client.fetch_character_ranks(
                self._name,
                identity.server_slug,
                identity.spec_id,
                identity.metric_role,
                region=identity.region,
                metric_preferences=identity.metric_preferences,
                expected_operation=identity.operation,
            )
        except WCLRequestCancelled:
            return
        except WCLApiError as e:
            ranks = CharacterRanks.empty(error=str(e), error_kind=e.error_kind)
        except WCLAuthError as e:
            error_kind = getattr(e, "error_kind", "") or WCL_ERROR_AUTH
            ranks = CharacterRanks.empty(error=str(e), error_kind=error_kind)
        except (httpx.TimeoutException, httpx.RequestError) as e:
            ranks = CharacterRanks.empty(error=str(e), error_kind=WCL_ERROR_NETWORK)
        except Exception as e:  # noqa: BLE001 — pass error string to UI for surfacing
            # MUST use .empty() factory — raw `CharacterRanks(None, None, ...)`
            # silently TypeErrors (8 required positional args), kills QRunnable,
            # applicant row stays on 'loading' forever.
            ranks = CharacterRanks.empty(error=str(e))
        elapsed = time.perf_counter() - started_at
        if ranks.not_found:
            _log.debug(
                "WCL fetch finished not_found: %s-%s in %.2fs",
                self._name,
                identity.server_slug,
                elapsed,
            )
        elif ranks.error_kind == WCL_ERROR_RESTRICTED:
            _log.debug(
                "WCL fetch finished with private rankings: %s-%s in %.2fs",
                self._name,
                identity.server_slug,
                elapsed,
            )
        elif ranks.error:
            _log.debug(
                "WCL fetch finished with error: %s-%s kind=%s in %.2fs",
                self._name,
                identity.server_slug,
                ranks.error_kind or "unknown",
                elapsed,
            )
        else:
            _log.debug(
                "WCL fetch finished: %s-%s in %.2fs",
                self._name,
                identity.server_slug,
                elapsed,
            )
        network_ranks = ranks
        publication_receipt: list[int] = []
        if (
            ranks.not_found
            or not ranks.error
            or ranks.error_kind == WCL_ERROR_RESTRICTED
        ):
            published = self._cache.put(
                self._name,
                identity.server_slug,
                identity.region,
                identity.spec_id,
                ranks,
                identity.metric_role,
                identity.metric_preferences,
                expected_generation=self._cache_generation,
                expected_operation=identity.operation,
                expected_publication_epoch=self._cache_publication_epoch,
                **({"publication_receipt": publication_receipt} if isinstance(self._cache, CharacterCache) else {}),
            )
            if publication_receipt:
                identity = replace(identity, response_publication_epoch=publication_receipt[-1])
            if published is False:
                current_generation = self._cache.generation
                current, current_identity = _read_cached_ranks(self._cache, identity, self._name)
                if identity.operation is not None and not identity.operation.is_active():
                    return
                if self._cache.generation != current_generation:
                    current = None
                if current is not None:
                    ranks = current
                    identity = current_identity
                elif not _cache_response_may_be_delivered(
                    self._cache, identity, raid_details=False, not_found=ranks.not_found,
                ):
                    ranks = _unavailable_ranks(identity.metric_preferences)
        if ranks.not_found:
            identity = _negative_response_identity(self._cache, identity)
        self.signals.networkDone.emit(self._identity, network_ranks)
        self.signals.done.emit(identity, ranks)


class _RaidBossFetchTask(QRunnable):
    def __init__(
        self,
        identity: _FetchIdentity,
        name: str,
        client: WCLClient,
        cache: CharacterCache,
    ):
        super().__init__()
        self.signals = _RaidBossFetchSignals()
        self._identity = (
            identity if identity.operation is not None
            else replace(identity, operation=FetchOperation())
        )
        self._name = name
        self._client = client
        self._cache = cache
        self._cache_generation = cache.generation
        self._cache_publication_epoch = (identity.cache_publication_epoch
                                         if identity.cache_publication_epoch is not None
                                         else getattr(cache, "publication_epoch", None))
        self._identity = replace(self._identity, cache_publication_epoch=self._cache_publication_epoch)

    def run(self) -> None:
        operation = self._identity.operation
        if operation is not None and not operation.is_active():
            return
        def _emit_network_result(
            rows: dict[str, list[dict[str, object]]],
            error: str,
            error_kind: str,
        ) -> None:
            self.signals.networkDone.emit(self._identity, rows, error, error_kind)
            self.signals.done.emit(self._identity, rows, error, error_kind)

        cached = self._cache.get_raid_boss_details(
            self._name,
            self._identity.server_slug,
            self._identity.region,
            self._identity.spec_id,
            self._identity.metric_role,
            self._identity.metric_preferences,
        )
        if operation is not None and not operation.is_active():
            return
        if cached is not None and self._cache.generation == self._cache_generation:
            self.signals.done.emit(self._identity, cached, "", "")
            return
        scalar_getter = getattr(self._cache, "get", None)
        negative, negative_identity = (
            _read_cached_ranks(self._cache, self._identity, self._name)
            if callable(scalar_getter) else (None, self._identity)
        )
        if operation is not None and not operation.is_active():
            return
        if (isinstance(negative, CharacterRanks) and negative.not_found
                and self._cache.generation == self._cache_generation):
            self.signals.done.emit(_negative_response_identity(self._cache, negative_identity),
                                   RaidBossDetails({}, not_found=True),
                                   "Character not found on Warcraft Logs", "not_found")
            return
        try:
            rows = self._client.fetch_character_raid_boss_details(
                self._name,
                self._identity.server_slug,
                self._identity.spec_id,
                self._identity.metric_role,
                region=self._identity.region,
                metric_preferences=self._identity.metric_preferences,
                expected_operation=self._identity.operation,
            )
        except WCLRequestCancelled:
            return
        except WCLApiError as exc:
            _emit_network_result({}, str(exc), exc.error_kind)
            return
        except WCLAuthError as exc:
            error_kind = getattr(exc, "error_kind", "") or WCL_ERROR_AUTH
            _emit_network_result({}, str(exc), error_kind)
            return
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            _emit_network_result({}, str(exc), WCL_ERROR_NETWORK)
            return
        except Exception as exc:  # noqa: BLE001
            _emit_network_result({}, str(exc), "")
            return
        network_rows = rows
        publication_receipts: dict[str, int] = {}
        published = self._cache.put_raid_boss_details(
            self._name,
            self._identity.server_slug,
            self._identity.region,
            self._identity.spec_id,
            rows,
            self._identity.metric_role,
            self._identity.metric_preferences,
            expected_generation=self._cache_generation,
            expected_operation=self._identity.operation,
            expected_publication_epoch=self._cache_publication_epoch,
            **({"publication_receipts": publication_receipts} if isinstance(self._cache, CharacterCache) else {}),
        )
        if "not_found" in publication_receipts:
            self._identity = replace(self._identity, response_publication_epoch=publication_receipts["not_found"])
        elif publication_receipts:
            rows = RaidBossDetails(
                {scope: rows.get(scope, []) for scope in publication_receipts},
                availability={scope: rows.availability.get(scope, "unavailable") if isinstance(rows, RaidBossDetails) else "available"
                              for scope in publication_receipts},
                publication_epochs=publication_receipts,
            )
        network_error = "Character not found on Warcraft Logs" if isinstance(rows, RaidBossDetails) and rows.not_found else ""
        network_error_kind = "not_found" if network_error else ""
        if published is not False and network_error and _cache_response_may_be_delivered(
            self._cache, self._identity, raid_details=True, not_found=True,
        ):
            _emit_network_result(rows, network_error, network_error_kind)
            return
        current_generation = self._cache.generation
        current = self._cache.get_raid_boss_details(
            self._name, self._identity.server_slug, self._identity.region,
            self._identity.spec_id, self._identity.metric_role,
            self._identity.metric_preferences,
        )
        if operation is not None and not operation.is_active():
            return
        if self._cache.generation != current_generation:
            current = None
        if current is None:
            if isinstance(rows, RaidBossDetails) and rows.not_found:
                current = rows if _cache_response_may_be_delivered(
                    self._cache, self._identity, raid_details=True, not_found=True,
                ) else None
            else:
                current = _raid_rows_for_delivery(self._cache, self._identity, rows)
        if current is None:
            self.signals.networkDone.emit(self._identity, network_rows, network_error, network_error_kind)
            self.signals.done.emit(self._identity, {}, "Boss details changed; load them again.",
                                   _RAID_DETAIL_SUPERSEDED)
            return
        self.signals.networkDone.emit(self._identity, network_rows, network_error, network_error_kind)
        self.signals.done.emit(
            self._identity, current,
            network_error if isinstance(current, RaidBossDetails) and current.not_found else "",
            network_error_kind if isinstance(current, RaidBossDetails) and current.not_found else "",
        )


# ───────────────────────────────────────────────────────────────────
# Tooltip-rendering subclass (Qt-on-Windows translucent-overlay workaround)


# Tooltips render through QToolTip.showText() on a screen-parented widget that
# ignores the overlay layout width, so an unwrapped paragraph becomes one
# giant tooltip covering the table. Wrap to ~80 columns (paragraph breaks
# preserved) at render time; stored toolTip()/accessibleDescription text stays
# untouched for tests and screen readers.
_TOOLTIP_WRAP_WIDTH = 80


def _wrap_tooltip_text(tip: str, width: int = _TOOLTIP_WRAP_WIDTH) -> str:
    """Wraps tooltip paragraphs to `width` columns, keeping blank separators."""
    lines: list[str] = []
    for paragraph in str(tip).split("\n"):
        if not paragraph.strip():
            lines.append("")
            continue
        current = ""
        for word in paragraph.split():
            candidate = f"{current} {word}".strip()
            if len(candidate) > width and current:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
    return "\n".join(lines).strip()


def _render_tooltip(parent_widget, tip: str, global_pos) -> bool:
    """Renders or hides the tooltip via QToolTip.showText() bypass.

    Used by OverlayWindow.eventFilter for header-viewport (column legends)
    and title-label (listing tooltip) branches. Both bypasses are needed
    because Qt's default tooltip path silently fails on this overlay's
    flag combo (FramelessWindowHint + Tool + WA_TranslucentBackground +
    WindowStaysOnTopHint) — default QToolTip widget inherits the
    translucent attribute and paints invisible. showText routes through
    Qt's global tooltip widget (screen-parented) which paints reliably.

    Returns True so callers can `return _render_tooltip(...)` to consume."""
    from PySide6.QtWidgets import QToolTip

    if tip:
        QToolTip.showText(global_pos, _wrap_tooltip_text(tip), parent_widget)
    else:
        QToolTip.hideText()
    return True


# ───────────────────────────────────────────────────────────────────
# Row sort + group-marker support (pure data; no Qt). Group-aware sort lives
# here so the delegate (next class down) can stay focused on paint.


# Fetch states that count as terminal-bad (used as a sort tiebreak so
# unfetchable applicants sink within their RIO bucket). Module-level frozenset
# so the pure sort fn can see it without rebuilding per state change.
_SUNK_STATES = _overlay_rows._SUNK_STATES
_PROVISIONAL_STATES = _overlay_rows._PROVISIONAL_STATES


def _split_composite(composite_id: str) -> tuple[str, int]:
    return _overlay_rows.split_composite(composite_id)


def _application_count(applicant_ids: Iterable[str]) -> int:
    return _overlay_rows.application_count(applicant_ids)


def sort_roster_members(members: Iterable[Applicant]) -> list[Applicant]:
    return _overlay_rows.sort_roster_members(members)


def _freeze_render_value(value):
    return _overlay_rows.freeze_render_value(value)


def _listing_render_key(listing: Listing | None) -> object:
    return _overlay_rows.listing_render_key(listing)


def _build_group_markers(
    visible_id_by_row: Iterable[tuple[int, str]],
) -> dict[int, _GroupMarker]:
    return _overlay_rows.build_group_markers(visible_id_by_row)


def _minimum_window_width_for_metrics(
    metric_preferences: MetricPreferences,
    *,
    name_width: int = COLUMN_WIDTHS[COL_NAME],
) -> int:
    mplus_width = COLUMN_WIDTHS[COL_MPLUS]
    width = (
        COLUMN_WIDTHS[COL_SPEC]
        + max(COLUMN_WIDTHS[COL_NAME], name_width)
        + COLUMN_WIDTHS[COL_ILVL]
        + COLUMN_WIDTHS[COL_RIO]
        + (COLUMN_WIDTHS[COL_N] if metric_preferences.raid_normal else 0)
        + (COLUMN_WIDTHS[COL_H] if metric_preferences.raid_heroic else 0)
        + (COLUMN_WIDTHS[COL_M] if metric_preferences.raid_mythic else 0)
        + (mplus_width if metric_preferences.mplus else 0)
        + MPLUS_GROUP_COLUMN_WIDTH
        + WINDOW_CHROME_WIDTH
        + CONTENT_SAFE_WINDOW_BUFFER
    )
    return max(MIN_VISIBLE_WINDOW_WIDTH, width)


def _should_draw_group_package_text(group_marker: _GroupMarker | None) -> bool:
    if group_marker is None:
        return True
    return group_marker.position == (group_marker.size // 2) + 1


class _HoverHighlightDelegate(QStyledItemDelegate):
    """Paints hover/pin row stripes and stronger multi-member group markers.

    Group rows get a wide coloured bracket in the spec column. This stays
    visible beside saturated WCL cells and still works when the M+ package cell
    is absent or filtered.

    Stripe colours intentionally match the existing percentile-tier visual
    language: gold #e5cc80 (matches gold percentile cells, unambiguous "this
    is selected"), white #ffffff (high contrast on any background, neutral
    "this is just hovered")."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hover_row = -1
        self._pinned_row = -1
        self._keyboard_row = -1
        self._group_marker_by_row: dict[int, _GroupMarker] = {}
        # First non-hidden column owns the interaction tint. Repainting the
        # tint in every column costs one fillRect per cell per hover change;
        # the 3px edge bar stays in this column only as well so a single
        # column repaint carries the whole interaction state.
        self._first_visible_column = COL_SPEC
        # elidedText() shapes text on every group-cell paint; cache by
        # (text, available width) while the delegate font is unchanged.
        self._elide_cache: dict[tuple[str, int], str] = {}
        self._elide_cache_font_key = ""

    def set_first_visible_column(self, column: int) -> None:
        if column != self._first_visible_column:
            self._first_visible_column = column
            self._elide_cache.clear()

    def set_rows(
        self, hover_row: int, pinned_row: int, keyboard_row: int = -1
    ) -> set[int]:
        old_hover_row = self._hover_row
        old_pinned_row = self._pinned_row
        old_keyboard_row = self._keyboard_row
        changed = {
            row
            for row in (
                old_hover_row,
                old_pinned_row,
                old_keyboard_row,
                hover_row,
                pinned_row,
                keyboard_row,
            )
            if row >= 0
        }
        changed = {
            row
            for row in changed
            if (
                row == old_hover_row,
                row == old_pinned_row,
                row == old_keyboard_row,
            )
            != (
                row == hover_row,
                row == pinned_row,
                row == keyboard_row,
            )
        }
        self._hover_row = hover_row
        self._pinned_row = pinned_row
        self._keyboard_row = keyboard_row
        return changed

    def set_group_markers(self, markers: dict[int, _GroupMarker]) -> None:
        """row index → group paint metadata; solo rows are absent."""
        if markers != self._group_marker_by_row:
            self._group_marker_by_row = markers

    def paint(self, painter: QPainter, option, index):  # type: ignore[override]
        if painter is None:
            return
        # Item paints first (preserves QTableWidgetItem.setBackground colours
        # for raid/M+ percentile cells). Stripe overlays after — visible over
        # any background, never desaturates the text behind it.
        option = QStyleOptionViewItem(option)
        option.state &= ~QStyle.StateFlag.State_Selected
        group_marker = self._group_marker_by_row.get(index.row())
        if index.column() == COL_SPEC:
            role = index.data(Qt.ItemDataRole.UserRole)
            icon = _role_icon(role) if isinstance(role, str) else None
            if icon is not None or group_marker is not None:
                opt = QStyleOptionViewItem(option)
                self.initStyleOption(opt, index)
                text = opt.text
                opt.text = ""
                opt.icon = QIcon()
                widget = opt.widget
                style = widget.style() if widget is not None else QApplication.style()
                if style is None:
                    super().paint(painter, option, index)
                    return
                style.drawControl(
                    QStyle.ControlElement.CE_ItemViewItem,
                    opt,
                    painter,
                    widget,
                )

                if icon is not None:
                    icon_rect = QRect(
                        opt.rect.left() + 8,
                        opt.rect.top()
                        + max(0, (opt.rect.height() - ROLE_ICON_SIZE.height()) // 2),
                        ROLE_ICON_SIZE.width(),
                        ROLE_ICON_SIZE.height(),
                    )
                    text_rect = opt.rect.adjusted(28, 0, -3, 0)
                    icon.paint(painter, icon_rect)
                else:
                    text_rect = opt.rect.adjusted(8, 0, -3, 0)
                painter.save()
                painter.setFont(opt.font)
                painter.setPen(opt.palette.color(QPalette.ColorRole.Text))
                painter.drawText(
                    text_rect,
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    text,
                )
                painter.restore()
            else:
                super().paint(painter, option, index)
        elif (
            index.column() == COL_FIT
            and isinstance(index.data(MPLUS_PACKAGE_TEXT_ROLE), str)
        ):
            self._paint_group_mplus_cell(painter, option, index, group_marker)
        else:
            super().paint(painter, option, index)
        r = option.rect
        # Interaction stripe lives in the FIRST visible column only — one
        # tint + one edge bar per row instead of per cell. Pinned wins on
        # the same row. Other columns keep their percentile backgrounds
        # untouched so hover sweeps do not repaint the whole table width.
        if index.column() == self._first_visible_column:
            if index.row() == self._pinned_row:
                painter.fillRect(r, QColor(229, 204, 128, 18))
                painter.fillRect(QRect(r.left(), r.top(), 3, r.height()), QColor("#e5cc80"))
            elif index.row() == self._hover_row:
                painter.fillRect(r, QColor(255, 255, 255, 10))
                painter.fillRect(QRect(r.left(), r.top(), 3, r.height()), QColor("#ffffff"))
            elif index.row() == self._keyboard_row:
                painter.fillRect(r, QColor(102, 217, 239, 13))
                painter.fillRect(QRect(r.left(), r.top(), 3, r.height()), QColor("#66d9ef"))
        # Group bracket at x=3..9, COLUMN 0 ONLY. The wider rail + caps answer
        # "these adjacent rows are one application" without adding table text.
        if index.column() == COL_SPEC and group_marker is not None:
            colour = QColor(group_marker.colour)
            rail_x = r.left() + 3
            painter.fillRect(QRect(rail_x, r.top(), 7, r.height()), colour)
            cap_width = 42
            if group_marker.first_visible:
                painter.fillRect(QRect(rail_x, r.top(), cap_width, 3), colour)
            if group_marker.last_visible:
                painter.fillRect(QRect(rail_x, r.bottom() - 2, cap_width, 3), colour)

    def _paint_group_mplus_cell(self, painter, option, index, group_marker) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        rect = opt.rect
        width = max(1, rect.width())
        font_key = opt.font.toString()
        if font_key != self._elide_cache_font_key:
            self._elide_cache_font_key = font_key
            self._elide_cache.clear()
        elif len(self._elide_cache) > 512:
            self._elide_cache.clear()
        package_text = str(index.data(MPLUS_PACKAGE_TEXT_ROLE) or "")
        package_bg = str(index.data(MPLUS_PACKAGE_BG_ROLE) or "#2a2a33")
        individual_text = str(index.data(MPLUS_INDIVIDUAL_TEXT_ROLE) or "")
        individual_fg = index.data(MPLUS_INDIVIDUAL_FG_ROLE)
        individual_bg = index.data(MPLUS_INDIVIDUAL_BG_ROLE)
        package_text_width = opt.fontMetrics.horizontalAdvance(package_text) + 12
        if width <= MPLUS_GROUP_LANE_MIN_WIDTH + 1:
            package_width = max(1, width // 2)
        else:
            package_width = min(
                MPLUS_GROUP_LANE_MAX_WIDTH,
                max(MPLUS_GROUP_LANE_MIN_WIDTH, package_text_width),
            )
            if width - package_width < MPLUS_INDIVIDUAL_LANE_MIN_WIDTH:
                package_width = max(
                    MPLUS_GROUP_LANE_MIN_WIDTH,
                    width - MPLUS_INDIVIDUAL_LANE_MIN_WIDTH,
                )
            package_width = min(package_width, width - 1)

        package_rect = QRect(rect.left(), rect.top(), package_width, rect.height())
        separator_rect = QRect(
            rect.left() + package_width,
            rect.top(),
            1,
            rect.height(),
        )
        individual_left = separator_rect.right() + 1
        individual_rect = QRect(
            individual_left,
            rect.top(),
            max(1, rect.right() - individual_left + 1),
            rect.height(),
        )

        painter.save()
        painter.setFont(opt.font)
        painter.fillRect(package_rect, QColor(package_bg))
        painter.fillRect(separator_rect, QColor("#09090d"))
        if isinstance(individual_bg, str) and individual_bg:
            painter.fillRect(individual_rect, QColor(individual_bg))
            individual_text_colour = _text_colour_for_bg(individual_bg)
        else:
            painter.fillRect(individual_rect, QColor(28, 28, 38, 240))
            individual_text_colour = (
                individual_fg if isinstance(individual_fg, str) else "#e0e0e0"
            )

        if _should_draw_group_package_text(group_marker):
            text_rect = package_rect
            if group_marker is not None and group_marker.size % 2 == 0:
                text_rect = QRect(
                    package_rect.left(),
                    package_rect.top() - package_rect.height(),
                    package_rect.width(),
                    package_rect.height() * 2,
                )
            painter.setPen(QColor(_text_colour_for_bg(package_bg)))
            painter.drawText(
                text_rect.adjusted(4, 0, -4, 0),
                Qt.AlignmentFlag.AlignCenter,
                self._cached_elided_text(
                    opt, package_text, max(1, text_rect.width() - 8)
                ),
            )
        painter.setPen(QColor(individual_text_colour))
        painter.drawText(
            individual_rect.adjusted(4, 0, -4, 0),
            Qt.AlignmentFlag.AlignCenter,
            self._cached_elided_text(
                opt, individual_text, max(1, individual_rect.width() - 8)
            ),
        )
        painter.restore()

    def _cached_elided_text(
        self, opt: QStyleOptionViewItem, text: str, width: int
    ) -> str:
        """Cache shaped elided text by (text, width) for the current font."""
        key = (text, width)
        cached = self._elide_cache.get(key)
        if cached is None:
            cached = opt.fontMetrics.elidedText(
                text,
                Qt.TextElideMode.ElideRight,
                max(1, width),
            )
            self._elide_cache[key] = cached
        return cached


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


class _ApplicantTableWidget(QTableWidget):
    """Applicant table with explicit keyboard and focus traversal behavior."""

    keyboardNavigated = Signal(int)
    rowActivated = Signal(int)
    unpinRequested = Signal()
    focusTraversalRequested = Signal(bool)

    _NAVIGATION_KEYS = frozenset(
        {
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Home,
            Qt.Key.Key_End,
            Qt.Key.Key_PageUp,
            Qt.Key.Key_PageDown,
        }
    )

    def event(self, event: QEvent) -> bool:  # type: ignore[override]
        # QWidget consumes Tab for focus traversal before keyPressEvent. Route
        # it explicitly so QAbstractItemView cannot reinterpret it as a cell
        # move and trap focus inside the table.
        if (
            isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)
        ):
            forward = not (
                event.key() == Qt.Key.Key_Backtab
                or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            )
            self.focusTraversalRequested.emit(forward)
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # type: ignore[override]
        key = event.key()
        if key in (Qt.Key.Key_Enter, Qt.Key.Key_Return, Qt.Key.Key_Space):
            row = self.currentRow()
            if row >= 0 and not self.isRowHidden(row):
                item = self.currentItem()
                if item is not None:
                    self.scrollToItem(item)
                self.rowActivated.emit(row)
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.unpinRequested.emit()
            event.accept()
            return
        if key in self._NAVIGATION_KEYS:
            visible_rows = [
                row for row in range(self.rowCount()) if not self.isRowHidden(row)
            ]
            if visible_rows:
                current = self.currentRow()
                if key == Qt.Key.Key_Home:
                    target = visible_rows[0]
                elif key == Qt.Key.Key_End:
                    target = visible_rows[-1]
                elif current not in visible_rows:
                    target = (
                        visible_rows[-1]
                        if key in (Qt.Key.Key_Up, Qt.Key.Key_PageUp)
                        else visible_rows[0]
                    )
                else:
                    current_index = visible_rows.index(current)
                    if key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                        row_height = max(1, self.rowHeight(current))
                        viewport = self.viewport()
                        viewport_height = (
                            viewport.height() if viewport is not None else 0
                        )
                        step = max(1, viewport_height // row_height)
                    else:
                        step = 1
                    direction = -1 if key in (Qt.Key.Key_Up, Qt.Key.Key_PageUp) else 1
                    target = visible_rows[
                        max(
                            0,
                            min(
                                len(visible_rows) - 1,
                                current_index + direction * step,
                            ),
                        )
                    ]
                self.setCurrentCell(target, COL_NAME)
                item = self.item(target, COL_NAME)
                if item is not None:
                    self.scrollToItem(item)
                self.keyboardNavigated.emit(target)
            event.accept()
            return
        super().keyPressEvent(event)

def _count_phrase(count: int, singular: str, plural: str | None = None) -> str:
    return _presenters.count_phrase(count, singular, plural)


def _widget_has_focus(widget: QWidget) -> bool:
    focus = QApplication.focusWidget()
    return focus is not None and (focus is widget or widget.isAncestorOf(focus))


def _default_system_ui_foreground_kind() -> str:
    """Classify the foreground window as "switcher", "transient", or "none".

    "switcher" is an unambiguous task-switcher sighting matched by window
    CLASS (XamlExplorerHostIslandWindow — title varies, e.g. "Task
    Switching" — plus ForegroundStaging). "transient" is a NULL foreground
    hwnd: no window currently has keyboard focus. That happens between task
    switcher states, but ALSO during ordinary cross-process activation —
    e.g. the moment a click on this overlay moves activation away from the
    game — so it is not proof of a task switcher on its own. "none" is
    anything else (including probe failures, which fail open).
    """
    if sys.platform != "win32":
        return "none"
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
    except (AttributeError, OSError):
        return "none"
    if not hwnd:
        return "transient"
    try:
        buffer = ctypes.create_unicode_buffer(256)
        length = user32.GetClassNameW(hwnd, buffer, len(buffer))
    except (AttributeError, OSError):
        return "none"
    if not length or length <= 0:
        return "none"
    if buffer.value in _TASK_SWITCHER_WINDOW_CLASSES:
        return "switcher"
    return "none"


def _default_system_ui_foreground_probe() -> bool:
    """True when the foreground window is transient system UI or absent.

    Matches the task switcher by window CLASS (XamlExplorerHostIslandWindow —
    title varies, e.g. "Task Switching" — plus ForegroundStaging) or a NULL
    foreground hwnd. The exe-based game check already returns False for these;
    the overlay additionally timestamps the sighting so the show path waits
    for stable game foreground (TASK_SWITCHER_SETTLE_S).
    """
    return _default_system_ui_foreground_kind() != "none"


def _normalize_foreground_state(value: object) -> str:
    """Map a foreground probe result to "game" / "other" / "unknown".

    Tri-state probes return one of the literals directly; legacy boolean
    probes map True → "game" and False → "other" (positive non-game
    evidence, preserving the historical alt-tab-hide contract).
    """
    if isinstance(value, str) and value in ("game", "other", "unknown"):
        return value
    return "game" if value else "other"


# ───────────────────────────────────────────────────────────────────
# Custom title bar (frameless windows must implement their own drag)


def _settings_sliders_icon() -> QIcon:
    """Small single-colour settings glyph that stays crisp in the overlay chrome."""
    pixmap = QPixmap(16, 16)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        colour = QColor("#d9c8a7")
        painter.setPen(colour)
        painter.setBrush(colour)
        for y, knob_x in ((4, 6), (8, 11), (12, 4)):
            painter.drawLine(2, y, 14, y)
            painter.drawEllipse(QRect(knob_x - 1, y - 1, 3, 3))
    finally:
        painter.end()
    return QIcon(pixmap)


class TitleBar(QWidget):
    hideClicked = Signal()
    settingsClicked = Signal()
    dragFinished = Signal()

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setFixedHeight(30)
        self.setObjectName("titleBar")
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setAccessibleName("ApplicantScout window title bar")
        self.setAccessibleDescription("Drag to move the overlay window.")
        self._drag_offset = None  # type: ignore[assignment]

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 4, 0)
        layout.setSpacing(4)

        self.title_label = QLabel("M+ Applicants")
        self.title_label.setObjectName("titleLabel")
        self.title_label.setAccessibleName("Current listing")
        layout.addWidget(self.title_label, stretch=1)

        self.settings_button = _KeyboardButton()
        self.settings_button.setObjectName("settingsButton")
        self.settings_button.setFixedSize(22, 22)
        self.settings_button.setToolTip("Settings")
        self.settings_button.setAccessibleName("Open ApplicantScout settings")
        self.settings_button.setAccessibleDescription(
            "Open the ApplicantScout companion settings window."
        )
        self.settings_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.settings_button.setIcon(_settings_sliders_icon())
        self.settings_button.setIconSize(QSize(16, 16))
        self.settings_button.clicked.connect(self.settingsClicked.emit)
        layout.addWidget(self.settings_button)

        self.hide_button = _KeyboardButton("—")
        self.hide_button.setObjectName("hideButton")
        self.hide_button.setFixedSize(22, 22)
        self.hide_button.setToolTip("Hide overlay")
        self.hide_button.setAccessibleName("Hide ApplicantScout overlay to launcher")
        self.hide_button.setAccessibleDescription(
            "Hide the overlay and leave the compact launcher visible in game."
        )
        self.hide_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.hide_button.clicked.connect(self.hideClicked.emit)
        layout.addWidget(self.hide_button)

    def setTitleContext(self, text: str, tooltip: str) -> None:
        self.title_label.setText(text)
        self.title_label.setToolTip(tooltip)
        self.title_label.setAccessibleDescription(html.unescape(tooltip))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            window = self.window()
            if window is None:
                return
            self._drag_offset = (
                event.globalPosition().toPoint() - window.frameGeometry().topLeft()
            )
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            event.buttons() & Qt.MouseButton.LeftButton
            and self._drag_offset is not None
        ):
            window = self.window()
            if window is None:
                return
            window.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        was_dragging = self._drag_offset is not None
        self._drag_offset = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        if was_dragging:
            self.dragFinished.emit()
            event.accept()


class OverlayLauncher(_KeyboardButton):
    dragStarted = Signal()
    dragFinished = Signal()
    positionChanged = Signal()

    def __init__(self) -> None:
        super().__init__("AS", None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setObjectName("overlayLauncher")
        self.setFixedSize(LAUNCHER_SIZE, LAUNCHER_SIZE)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("Show ApplicantScout overlay")
        self.setAccessibleName("Show ApplicantScout overlay")
        self.setAccessibleDescription(
            "Restore the overlay in passive in-game mode. Use the system tray Show "
            "overlay action for keyboard access."
        )
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._press_global_pos: QPoint | None = None
        self._press_window_pos: QPoint | None = None
        self._drag_active = False
        self._dragged = False
        self._drag_button_up_since: float | None = None
        self._click_emit_active = False
        self._drag_timer = QTimer(self)
        self._drag_timer.setInterval(LAUNCHER_DRAG_POLL_MS)
        self._drag_timer.timeout.connect(self._poll_drag_cursor)
        # Match the stylesheet's rounded frame for both painting and native hit testing.
        outline = QPainterPath()
        outline.addRoundedRect(QRectF(self.rect()), 11, 11)
        self.setMask(QRegion(outline.toFillPolygon().toPolygon()))
        self._badge_cache: dict[float, QPixmap | None] = {}

    # Shield identity composited over the rounded badge background. The
    # small-size badge SVG stays on disk (no asset churn); the "AS" text
    # remains the fallback when the SVG is missing or unloadable.
    # Mask/hitButton/drag/a11y/size untouched.
    _BADGE_SVG_PATH = Path(__file__).with_name("assets") / "launcher-badge.svg"
    _BADGE_LOGICAL_PX = 28
    _BADGE_SUPERSAMPLE = 4

    def _badge_pixmap(self, dpr: float) -> QPixmap | None:
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QImage
        from PySide6.QtSvg import QSvgRenderer

        scale = max(1.0, float(dpr or 1.0))
        key = round(scale, 3)
        if key in self._badge_cache:
            return self._badge_cache[key]
        svg_path = self._BADGE_SVG_PATH
        renderer = QSvgRenderer(str(svg_path)) if svg_path.is_file() else QSvgRenderer()
        if not renderer.isValid():
            self._badge_cache[key] = None
            return None
        side = self._BADGE_LOGICAL_PX
        physical = max(1, int(round(side * scale)))
        render_side = max(1, physical * self._BADGE_SUPERSAMPLE)
        big = QImage(render_side, render_side, QImage.Format.Format_ARGB32_Premultiplied)
        big.fill(Qt.GlobalColor.transparent)
        painter = QPainter(big)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            renderer.render(painter, QRectF(0, 0, render_side, render_side))
        finally:
            painter.end()
        image = big.scaled(
            physical,
            physical,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(scale)
        self._badge_cache[key] = pixmap
        return pixmap

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        pixmap = self._badge_pixmap(self.devicePixelRatioF() or 1.0)
        if pixmap is None or pixmap.isNull():
            return  # "AS" text fallback already painted by the base class.
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            side = self._BADGE_LOGICAL_PX
            x = (self.width() - side) // 2
            y = (self.height() - side) // 2
            painter.drawPixmap(QRect(x, y, side, side), pixmap)
        finally:
            painter.end()

    def hitButton(self, pos: QPoint) -> bool:  # noqa: N802
        return self.mask().contains(pos)

    def show_at(self, pos: QPoint) -> None:
        if self._drag_active:
            return
        self.move(pos)
        self.show()
        self.raise_()

    def set_overlay_open(self, is_open: bool) -> None:
        """Reflect toggle state in tooltip/a11y (badge stays visible)."""
        name = (
            "Hide ApplicantScout overlay"
            if is_open
            else "Show ApplicantScout overlay"
        )
        self.setAccessibleName(name)
        self.setToolTip(name)

    def show_without_repositioning(self) -> None:
        if not self.isVisible():
            self.show()

    def is_dragging(self) -> bool:
        return self._drag_active

    def is_click_emitting(self) -> bool:
        return self._click_emit_active

    def _move_to_drag_position(self, pos: QPoint) -> None:
        x, y, _w, _h = _clamp_geometry_to_screen(
            pos.x(),
            pos.y(),
            LAUNCHER_SIZE,
            LAUNCHER_SIZE,
            use_available_geometry=False,
            min_visible_px=1,
        )
        self.move(QPoint(x, y))

    def _move_drag_to_global_pos(self, global_pos: QPoint) -> None:
        if self._press_global_pos is None or self._press_window_pos is None:
            return
        delta = global_pos - self._press_global_pos
        if delta.manhattanLength() > 3:
            self._dragged = True
        self._move_to_drag_position(self._press_window_pos + delta)

    def _left_mouse_button_down(self) -> bool:
        if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            return True
        return _native_left_mouse_button_down()

    def _poll_drag_cursor(self) -> None:
        if not self._drag_active:
            self._drag_timer.stop()
            return
        if self._left_mouse_button_down():
            self._drag_button_up_since = None
            cursor_pos = QCursor.pos()
            self._move_drag_to_global_pos(cursor_pos)
            return
        # WHY: Qt can miss MouseRelease for this always-on-top Tool window.
        # Pure clicks should restore immediately; only drag-like movement needs
        # the release-grace guard that protects launcher position saves.
        if not self._dragged and self._press_global_pos is not None:
            release_pos = QCursor.pos()
            if (release_pos - self._press_global_pos).manhattanLength() > 3:
                self._dragged = True
            else:
                self._finish_drag(emit_click=True)
                return
        if not self._dragged:
            self._finish_drag(emit_click=True)
            return
        if self._drag_button_up_since is None:
            self._drag_button_up_since = time.monotonic()
            # Lost-release fallback path only (reliable releases finish
            # synchronously in mouseReleaseEvent). Persist the settled
            # position NOW so a crash during the grace window cannot lose
            # it; the grace below only delays click/dragFinished delivery.
            if self._dragged:
                self.positionChanged.emit()
            return
        if (
            time.monotonic() - self._drag_button_up_since
            >= LAUNCHER_DRAG_RELEASE_GRACE_S
        ):
            self._finish_drag(emit_click=True)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.hitButton(event.position().toPoint()):
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global_pos = event.globalPosition().toPoint()
            self._press_window_pos = self.pos()
            self._drag_active = True
            self._dragged = False
            self._drag_button_up_since = None
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.grabMouse()
            self._drag_timer.start()
            self.dragStarted.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            event.buttons() & Qt.MouseButton.LeftButton
            and self._press_global_pos is not None
            and self._press_window_pos is not None
        ):
            self._move_drag_to_global_pos(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def _finish_drag(self, *, emit_click: bool) -> None:
        if (
            not self._drag_active
            and self._press_global_pos is None
            and self._press_window_pos is None
        ):
            return
        was_dragged = self._dragged
        should_click = emit_click and not was_dragged
        self._drag_timer.stop()
        self._press_global_pos = None
        self._press_window_pos = None
        self._drag_active = False
        self._dragged = False
        self._drag_button_up_since = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        if QWidget.mouseGrabber() is self:
            self.releaseMouse()
        if should_click:
            self._click_emit_active = True
            try:
                self.click()
            finally:
                self._click_emit_active = False
        elif was_dragged:
            self.positionChanged.emit()
        self.dragFinished.emit()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._finish_drag(emit_click=True)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.UngrabMouse and self._drag_active:
            return super().event(event)
        if event.type() in (QEvent.Type.Hide, QEvent.Type.Close):
            self._finish_drag(emit_click=False)
        return super().event(event)


# ───────────────────────────────────────────────────────────────────
# Source tab bar (Applicants / Party)


class SourceTabBar(QWidget):
    tabChanged = Signal(str)
    keyChanged = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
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
        self._key_spin = QSpinBox()
        self._key_spin.setObjectName("targetKeySpin")
        self._key_spin.setRange(0, MPLUS_TARGET_KEY_MAX)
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
        self._key_spin.setAccessibleDescription(
            "Use Up or Down to set the current Mythic Plus key level. Zero means unknown."
        )
        self._key_spin.setToolTip(
            "Target Mythic+ key for Fit."
        )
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
            QEvent.Type.FocusIn, QEvent.Type.FocusOut,
        ):
            self._key_control.setProperty("keyFocused", event.type() == QEvent.Type.FocusIn)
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

    def set_target_key(self, key_level: int) -> None:
        key_level = max(0, min(MPLUS_TARGET_KEY_MAX, int(key_level)))
        was_blocked = self._key_spin.blockSignals(True)
        self._key_spin.setValue(key_level)
        self._key_spin.blockSignals(was_blocked)

    def set_target_key_visible(self, visible: bool) -> None:
        if not visible and _widget_has_focus(self._key_control):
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

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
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
        if not self._active and _widget_has_focus(self._reset_btn):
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
        icons_only = compact and button_width + 8 + 3 * (len(buttons) - 1) > self.width()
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


# ───────────────────────────────────────────────────────────────────
# Applicant info hover/pin panel (above the table, below the title bar)


class _GuardedLabel(QLabel):
    """Text-only panel labels avoid unchanged native property updates."""

    def setText(self, text: str | None) -> None:  # noqa: N802
        text = "" if text is None else text
        if self.text() != text:
            super().setText(text)

    def setStyleSheet(self, style: str) -> None:  # noqa: N802
        if self.styleSheet() != style:
            super().setStyleSheet(style)

    def setToolTip(self, text: str) -> None:  # noqa: N802
        if self.toolTip() != text:
            super().setToolTip(text)

    def setAccessibleName(self, name: str) -> None:  # noqa: N802
        if self.accessibleName() != name:
            super().setAccessibleName(name)

    def setAccessibleDescription(self, description: str) -> None:  # noqa: N802
        if self.accessibleDescription() != description:
            super().setAccessibleDescription(description)


class _IdentityLabel(_GuardedLabel):
    """Keep full identity metadata while yielding header space to its actions."""

    def setText(self, text: str | None) -> None:  # noqa: N802
        super().setText(text or "")
        self.setToolTip(text or "")
        self.setAccessibleName(text or "")

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event) -> None:  # noqa: N802
        text = self.text()
        rendered = self.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, self.contentsRect().width()
        )
        style = self.style()
        if rendered == text or style is None:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        style.drawItemText(
            painter,
            self.contentsRect(),
            int(self.alignment()),
            self.palette(),
            self.isEnabled(),
            rendered,
            self.foregroundRole(),
        )
        painter.end()


class _BadgeFlowLayout(QLayout):
    """Wrap existing badges without allocating widgets during hover updates."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(4)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._flow(QRect(0, 0, width, 0), place=False)

    def minimumSize(self) -> QSize:
        return QSize(0, 0)

    def sizeHint(self) -> QSize:
        items = [item for item in self._items if not item.isEmpty()]
        return QSize(
            sum(item.sizeHint().width() for item in items) + max(0, len(items) - 1) * self.spacing(),
            max((item.sizeHint().height() for item in items), default=0),
        )

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._flow(rect, place=True)

    def _flow(self, rect: QRect, *, place: bool) -> int:
        x, y, row_height = rect.x(), rect.y(), 0
        for item in self._items:
            if item.isEmpty():
                continue
            size = item.sizeHint()
            natural_width = size.width()
            widget = item.widget()
            if isinstance(widget, QLabel) and widget.wordWrap():
                padding = max(widget.width() - widget.contentsRect().width(), 10)
                natural_width = widget.fontMetrics().horizontalAdvance(widget.text()) + padding
            width = min(natural_width, max(1, rect.width()))
            if x > rect.x() and x + width > rect.x() + rect.width():
                x, y, row_height = rect.x(), y + row_height + self.spacing(), 0
            height = size.height()
            if item.hasHeightForWidth():
                wrapped_height = item.heightForWidth(width)
                if wrapped_height > 0:
                    height = wrapped_height
            if place:
                item.setGeometry(QRect(x, y, width, height))
            x += width + self.spacing()
            row_height = max(row_height, height)
        return y - rect.y() + row_height


class ApplicantInfoPanel(QFrame):
    """Compact QWidget scout card shown above the applicant table.

    The panel is always present so hover/pin changes never resize the table
    below it. Child widgets are created once and updated in-place on each
    hover; this keeps fast mouse movement cheap and avoids layout churn."""

    pinCleared = Signal()
    detailChanged = Signal()
    wclRetryRequested = Signal()
    focusFallbackRequested = Signal()

    def __init__(
        self,
        parent: QWidget,
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
    ):
        super().__init__(parent)
        self._metric_preferences = metric_preferences
        self.setObjectName("infoPanel")
        self.setAccessibleName("Applicant details")
        self.setAccessibleDescription("No applicant is currently selected.")
        # Three-layer translucency mitigation: panel is a child of rootContainer
        # which sits on the WA_TranslucentBackground top-level overlay window.
        # Without these, panel inherits transparent painting and renders
        # invisible — same bug that motivated the QToolTip.showText bypass.
        # (Third layer is QSS background-color in _STYLESHEET.)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setAutoFillBackground(True)
        self.setMinimumHeight(INFO_PANEL_MIN_HEIGHT)
        self.setMaximumHeight(INFO_PANEL_MIN_HEIGHT)

        outer = QVBoxLayout(self)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._outer_layout = outer
        outer.setContentsMargins(10, 6, 10, 6)
        outer.setSpacing(4)

        header = QWidget(self)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(5)
        self._name_label = _IdentityLabel("")
        self._name_label.setObjectName("infoName")
        self._realm_label = _IdentityLabel("")
        self._realm_label.setObjectName("infoRealm")
        header_layout.addWidget(self._name_label)
        header_layout.addWidget(self._realm_label)
        header_layout.addStretch(1)
        # The WCL/boss-detail action button is created here but lives in the
        # inline status row below, where the status text is, not in the
        # far-right header slot (header keeps name/realm/stretch/unpin only).
        self._wcl_retry_button = _KeyboardButton("Retry WCL")
        self._wcl_retry_button.setObjectName("infoWclRetryButton")
        self._wcl_retry_button.setFixedHeight(22)
        # The inline "Load boss details" action must stay a compact chip at
        # the left of the status row: Fixed policy + left alignment keep it
        # from stretching across the panel when the status label hides. The
        # cap is refreshed in _show_status so the longer caption never
        # elides on wide fonts.
        self._wcl_retry_button.setMaximumWidth(200)
        self._wcl_retry_button.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self._wcl_retry_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._wcl_retry_button.setToolTip("Retry Warcraft Logs for this row")
        self._wcl_retry_button.clicked.connect(self.wclRetryRequested.emit)
        self._unpin_button = _KeyboardButton("×")
        self._unpin_button.setObjectName("infoUnpinButton")
        self._unpin_button.setFixedSize(22, 22)
        self._unpin_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._unpin_button.setToolTip("Clear pinned applicant")
        self._unpin_button.clicked.connect(self.pinCleared.emit)
        header_layout.addWidget(self._unpin_button)
        outer.addWidget(header)

        identity = QWidget(self)
        identity_layout = _BadgeFlowLayout(identity)
        identity_layout.setContentsMargins(0, 0, 0, 0)
        identity_layout.setSpacing(4)
        self._spec_label = _GuardedLabel("")
        self._spec_label.setObjectName("infoSpecBadge")
        self._role_label = _GuardedLabel("")
        self._role_label.setObjectName("infoRoleBadge")
        self._ilvl_label = _GuardedLabel("")
        self._ilvl_label.setObjectName("infoMeta")
        self._rio_label = _GuardedLabel("")
        self._rio_label.setObjectName("infoMeta")
        for label in (
            self._spec_label,
            self._role_label,
            self._ilvl_label,
            self._rio_label,
        ):
            identity_layout.addWidget(label)
        outer.addWidget(identity)

        # Single summary flow: Fit, past-season RIO chips, and the Normal /
        # Heroic / Mythic / M+ badges share one wrapping _BadgeFlowLayout so a
        # lone "Normal 72/71 + M+ DPS 31 +10" pair never costs a dedicated row
        # when width allows, while narrow panels still wrap instead of clip.
        # (Flow order preserves the old top-to-bottom reading order: Fit,
        # then history, then metric badges.)
        self._summary_row = QWidget(self)
        summary_layout = _BadgeFlowLayout(self._summary_row)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.setSpacing(4)
        self._metric_labels: dict[str, QLabel] = {
            key: _GuardedLabel("") for key in ("N", "H", "M", "M+", "Fit")
        }
        self._metric_labels["Fit"].setObjectName("infoMetricBadge")
        self._metric_labels["Fit"].setMinimumWidth(0)
        self._metric_labels["Fit"].setWordWrap(True)
        summary_layout.addWidget(self._metric_labels["Fit"])
        self._rio_history_label = _GuardedLabel("")
        self._rio_main_history_label = _GuardedLabel("")
        self._rio_warband_history_label = _GuardedLabel("")
        for label in (
            self._rio_history_label,
            self._rio_main_history_label,
            self._rio_warband_history_label,
        ):
            label.setObjectName("infoRioHistory")
            label.setStyleSheet(
                "color: #f2d08a; background-color: #29251b; "
                "border: 1px solid #57482d; border-radius: 3px; "
                "padding: 2px 5px; font-weight: bold;"
            )
            summary_layout.addWidget(label)
        for key in ("N", "H", "M", "M+"):
            label = self._metric_labels[key]
            label.setObjectName("infoMetricBadge")
            summary_layout.addWidget(label)
        self._summary_row.hide()
        outer.addWidget(self._summary_row)

        self._package_label = _GuardedLabel("")
        self._package_label.setObjectName("infoPackageBadge")
        self._package_label.setMinimumWidth(0)
        self._package_label.setWordWrap(True)
        outer.addWidget(self._package_label)

        self._current_applicant: Applicant | None = None
        self._current_listing: Listing | None = None
        self._current_fit: CandidateFit | None = None
        self._raid_detail_status = ""
        self._raid_detail_status_error = False
        self._raid_detail_retry_available = False
        self._wcl_retry_available = False
        self._current_detail_context_key = ""
        self._detail_mode = "mplus"
        self._detail_rows_enabled = False
        self._visible_detail_rows = 0
        self._detail_mode_by_context: dict[str, str] = {}

        self._detail_tabs = QWidget(self)
        self._detail_tabs.setObjectName("infoDetailTabs")
        detail_layout = QHBoxLayout(self._detail_tabs)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(4)
        self._detail_buttons: dict[str, QPushButton] = {}
        for mode, label in (("raid", "Raid"), ("mplus", "M+")):
            button = _KeyboardButton(label)
            button.setObjectName(f"infoDetailTab_{mode}")
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setAccessibleName(
                "Raid details view" if mode == "raid" else "Mythic Plus details view"
            )
            button.setAccessibleDescription(
                "Show boss-by-boss raid evidence."
                if mode == "raid"
                else "Show dungeon-by-dungeon Mythic Plus evidence."
            )
            button.clicked.connect(
                lambda _checked=False, m=mode: self._on_detail_mode_clicked(m)
            )
            self._detail_buttons[mode] = button
            detail_layout.addWidget(button)
        detail_layout.addStretch(1)
        outer.addWidget(self._detail_tabs)
        self._detail_legend = _GuardedLabel("")
        self._detail_legend.setWordWrap(True)
        self._detail_legend.setStyleSheet("color: #b8b8c8; font-size: 10px;")
        outer.addWidget(self._detail_legend)

        self._status_row = QWidget(self)
        self._status_row.setObjectName("infoPanelStatusRow")
        status_row_layout = QHBoxLayout(self._status_row)
        status_row_layout.setContentsMargins(0, 0, 0, 0)
        status_row_layout.setSpacing(6)
        # Inline action slot: the button sits where the status text is, so
        # the eye meets the action. The raid idle prompt hides the passive
        # label (its text is still set); error/loading texts stay visible
        # next to the button in this same row.
        status_row_layout.addWidget(
            self._wcl_retry_button,
            stretch=0,
            alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        self._status_label = _GuardedLabel("")
        self._status_label.setObjectName("infoPanelStatus")
        self._status_label.setWordWrap(True)
        status_row_layout.addWidget(self._status_label, stretch=1)
        outer.addWidget(self._status_row)

        self._state_stage = QWidget(self)
        state_stage_layout = QVBoxLayout(self._state_stage)
        state_stage_layout.setContentsMargins(22, 2, 22, 2)
        state_stage_layout.setSpacing(0)
        state_stage_layout.addStretch(1)
        self._state_card = QFrame(self._state_stage)
        self._state_card.setObjectName("infoPanelStateCard")
        self._state_card.setMinimumHeight(64)
        state_card_layout = QVBoxLayout(self._state_card)
        state_card_layout.setContentsMargins(12, 8, 12, 8)
        state_card_layout.setSpacing(2)
        self._state_icon_label = _GuardedLabel("")
        self._state_icon_label.setObjectName("infoPanelStateIcon")
        self._state_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        state_card_layout.addWidget(self._state_icon_label)
        self._state_text_label = _GuardedLabel("")
        self._state_text_label.setObjectName("infoPanelStateText")
        self._state_text_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._state_text_label.setWordWrap(True)
        state_card_layout.addWidget(self._state_text_label)
        state_stage_layout.addWidget(self._state_card)
        state_stage_layout.addStretch(1)
        outer.addWidget(self._state_stage, stretch=1)

        self._dungeon_widget = QWidget(self)
        self._dungeon_grid = QGridLayout(self._dungeon_widget)
        self._dungeon_grid.setContentsMargins(0, 2, 0, 0)
        self._dungeon_grid.setHorizontalSpacing(6)
        self._dungeon_grid.setVerticalSpacing(1)
        self._detail_headers: tuple[QLabel, QLabel, QLabel, QLabel] = (
            _GuardedLabel(""), _GuardedLabel(""), _GuardedLabel(""), _GuardedLabel("")
        )
        for column, label in enumerate(self._detail_headers):
            label.setStyleSheet("color: #b8b8c8; font-size: 10px;")
            self._dungeon_grid.addWidget(label, 0, column)
        self._dungeon_rows: list[tuple[QLabel, QLabel, QLabel, QLabel]] = []
        max_raid_detail_rows = len(CURRENT_RAID_ENCOUNTERS) * 3
        for row in range(max(INFO_PANEL_DETAIL_BASE_ROWS, max_raid_detail_rows)):
            name = _GuardedLabel("")
            name.setObjectName("infoDungeonName")
            rio_key = _GuardedLabel("")
            rio_key.setObjectName("infoDungeonKey")
            wcl_key = _GuardedLabel("")
            wcl_key.setObjectName("infoDungeonWclKey")
            value = _GuardedLabel("")
            value.setObjectName("infoDungeonMetric")
            name.setFixedWidth(DUNGEON_NAME_WIDTH)
            rio_key.setFixedWidth(DUNGEON_KEY_WIDTH)
            wcl_key.setFixedWidth(DUNGEON_WCL_KEY_WIDTH)
            value.setFixedWidth(DUNGEON_METRIC_WIDTH)
            rio_key.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            wcl_key.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            value.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._dungeon_grid.addWidget(name, row + 1, 0)
            self._dungeon_grid.addWidget(rio_key, row + 1, 1)
            self._dungeon_grid.addWidget(wcl_key, row + 1, 2)
            self._dungeon_grid.addWidget(value, row + 1, 3)
            self._dungeon_rows.append((name, rio_key, wcl_key, value))
        self._dungeon_grid.setColumnStretch(4, 1)
        outer.addWidget(self._dungeon_widget)
        self._bottom_filler = QWidget(self)
        outer.addWidget(self._bottom_filler, stretch=1)

        for label in self.findChildren(QLabel):
            label.setTextFormat(Qt.TextFormat.PlainText)

        self.setPlaceholder()

    def tooltip_widgets(self) -> tuple[QWidget, ...]:
        return (
            self._name_label,
            self._realm_label,
            self._wcl_retry_button,
            self._unpin_button,
            *self._metric_labels.values(),
            self._package_label,
            self._status_label,
            self._state_text_label,
            *self._detail_headers,
            *(labels[0] for labels in self._dungeon_rows),
            *(labels[1] for labels in self._dungeon_rows),
            *(labels[2] for labels in self._dungeon_rows),
            *(labels[3] for labels in self._dungeon_rows),
        )

    def set_metric_preferences(self, metric_preferences: MetricPreferences) -> None:
        if self._metric_preferences != metric_preferences:
            self._current_fit = None
        self._metric_preferences = metric_preferences
        self._refresh_current_data()

    def sizeHint(self) -> QSize:  # type: ignore[override]
        hint = super().sizeHint()
        return QSize(hint.width(), INFO_PANEL_PREFERRED_HEIGHT)

    def minimumSizeHint(self) -> QSize:  # type: ignore[override]
        return QSize(0, INFO_PANEL_MIN_HEIGHT)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        if hasattr(self, "_dungeon_rows"):
            self._reflow_detail_row_geometry()

    def target_height(self) -> int:
        extra_rows = max(0, self._visible_detail_rows - INFO_PANEL_DETAIL_BASE_ROWS)
        row_target = INFO_PANEL_PREFERRED_HEIGHT + (
            extra_rows * INFO_PANEL_EXTRA_DETAIL_ROW_HEIGHT
        )
        # Qt can retain a stale height-for-width result after a wrapped badge
        # changes and the native Windows backend widens the panel. Recompute the
        # layout contract before shrinking, otherwise detail rows can be clipped.
        self._outer_layout.invalidate()
        content_target = self.heightForWidth(max(self.width(), 1))
        if content_target < 0:
            return row_target
        return max(row_target, content_target + 2)

    def setPlaceholder(self) -> None:
        """Show the compact hint when nothing is hovered/pinned."""
        self._hide_data_widgets()
        self._current_applicant = None
        self._current_listing = None
        self._current_fit = None
        self._raid_detail_status = ""
        self._raid_detail_status_error = False
        self._raid_detail_retry_available = False
        self._wcl_retry_available = False
        self.setAccessibleDescription("No applicant is currently selected.")
        self._show_status(
            "Select or hover a row for applicant details.",
            centered=True,
            state_kind="placeholder",
        )

    def setApplicantData(
        self,
        applicant: Applicant,
        listing: Listing | None = None,
        package: PackageFit | None = None,
        *,
        fit: CandidateFit | None = None,
        pinned: bool = False,
        raid_detail_status: str = "",
        raid_detail_status_error: bool = False,
        raid_detail_retry_available: bool = False,
        wcl_retry_available: bool = False,
    ) -> None:
        """Show full applicant scout data in the fixed widget layout."""
        current_fit = fit or candidate_fit(applicant, listing)
        self._current_applicant = applicant
        self._current_listing = listing
        self._current_fit = current_fit
        self._raid_detail_status = raid_detail_status
        self._raid_detail_status_error = raid_detail_status_error
        self._raid_detail_retry_available = raid_detail_retry_available
        self._wcl_retry_available = wcl_retry_available
        self.setAccessibleDescription(f"Details for {applicant.name}.")
        self._unpin_button.setAccessibleName(f"Clear pinned applicant {applicant.name}")
        self._unpin_button.setAccessibleDescription(
            f"Return {applicant.name} to preview-only state."
        )
        self._set_action_visible(self._unpin_button, pinned)
        self._set_identity(applicant)
        self._set_package(package, applicant, listing, fit=current_fit)
        self._refresh_current_data()

    def _refresh_current_data(self) -> None:
        if self._current_applicant is not None:
            self._set_status_or_data(
                self._current_applicant,
                self._current_listing,
                fit=self._current_fit,
                raid_detail_status=self._raid_detail_status,
                raid_detail_status_error=self._raid_detail_status_error,
                raid_detail_retry_available=self._raid_detail_retry_available,
                wcl_retry_available=self._wcl_retry_available,
            )

    def _hide_data_widgets(self) -> None:
        for label in (
            self._name_label,
            self._realm_label,
            self._spec_label,
            self._role_label,
            self._ilvl_label,
            self._rio_label,
            self._rio_history_label,
            self._rio_main_history_label,
            self._rio_warband_history_label,
        ):
            label.setText("")
            label.setVisible(False)
        self._set_action_visible(self._unpin_button, False)
        self._set_action_visible(self._wcl_retry_button, False)
        self._summary_row.hide()
        for label in self._metric_labels.values():
            label.setText("")
            label.setToolTip("")
            label.setAccessibleDescription("")
            label.setVisible(False)
        self._package_label.setText("")
        self._package_label.setToolTip("")
        self._package_label.setAccessibleDescription("")
        self._package_label.setVisible(False)
        self._set_action_visible(self._detail_tabs, False)
        self._detail_legend.setVisible(False)
        self._status_label.setText("")
        self._status_label.setToolTip("")
        self._status_label.setAccessibleDescription("")
        self._status_label.setVisible(False)
        self._status_row.setVisible(False)
        self._state_text_label.setText("")
        self._state_text_label.setToolTip("")
        self._state_icon_label.setText("")
        self._state_stage.setVisible(False)
        self._bottom_filler.setVisible(True)
        self._visible_detail_rows = 0
        for row in self._dungeon_rows:
            for label in row:
                label.setText("")
                label.setToolTip("")
                label.setAccessibleDescription("")
                label.setProperty("raidFullText", None)
                label.setProperty("raidSegments", None)
                label.setVisible(False)
        self._dungeon_widget.setVisible(False)

    def _set_action_visible(self, widget: QWidget, visible: bool) -> None:
        if not visible and widget.isVisible() and _widget_has_focus(widget):
            self.focusFallbackRequested.emit()
        widget.setVisible(visible)

    def _sync_status_row(self) -> None:
        """Collapse the inline status row when neither text nor action shows."""
        self._status_row.setVisible(
            not self._status_label.isHidden() or not self._wcl_retry_button.isHidden()
        )

    def _set_identity(self, applicant: Applicant) -> None:
        raw_name, _, raw_realm = applicant.name.partition("-")
        class_hex = CLASS_COLOURS.get(applicant.cls, "#FFFFFF")
        self._name_label.setText(raw_name or "?")
        self._name_label.setStyleSheet(
            f"color: {CLASS_TEXT_COLOURS.get(applicant.cls, '#FFFFFF')};"
        )
        self._name_label.setVisible(True)
        self._realm_label.setText(raw_realm)
        self._realm_label.setVisible(bool(raw_realm))

        spec = SPEC_SHORT_NAMES.get(applicant.spec_id, f"#{applicant.spec_id}")
        self._set_badge(
            self._spec_label, spec, class_hex, _text_colour_for_bg(class_hex)
        )

        role_bg = ROLE_COLOURS.get(applicant.role, "#555555")
        role_text = ROLE_LABELS.get(applicant.role, applicant.role[:4] or "?")
        self._set_badge(self._role_label, role_text, role_bg, "#ffffff")

        self._ilvl_label.setText(f"ilvl {applicant.ilvl}" if applicant.ilvl else "")
        self._ilvl_label.setVisible(bool(applicant.ilvl))
        rio_score = effective_rio_score(applicant)
        current_text = _presenters.rio_panel_text(applicant)
        if current_text:
            self._rio_label.setText(current_text)
            self._rio_label.setStyleSheet(
                f"color: {rio_score_colour(rio_score)}; font-weight: bold;"
            )
            self._rio_label.setVisible(True)
        else:
            self._rio_label.setText("")
            self._rio_label.setVisible(False)
        has_rio_label = bool(current_text)
        for label, source in (
            (self._rio_history_label, "character"),
            (self._rio_main_history_label, "main"),
            (self._rio_warband_history_label, "warband"),
        ):
            history_text = _presenters.rio_history_text(applicant, source=source)
            if history_text:
                label.setText(history_text if has_rio_label else f"RIO {history_text}")
                label.setVisible(True)
                has_rio_label = True
            else:
                label.setText("")
                label.setVisible(False)
        # Metric badges refresh after this (via _set_metric_badges); the row
        # syncs again there, so any stale badge visibility here is transient.
        self._sync_summary_row()

    def _sync_summary_row(self) -> None:
        """Collapse the merged Fit/history/metric flow when all chips hide."""
        chips = (
            self._rio_history_label,
            self._rio_main_history_label,
            self._rio_warband_history_label,
            *self._metric_labels.values(),
        )
        self._summary_row.setVisible(
            any(not chip.isHidden() for chip in chips)
        )

    def _set_package(
        self,
        package: PackageFit | None,
        applicant: Applicant | None = None,
        listing: Listing | None = None,
        *,
        fit: CandidateFit | None = None,
    ) -> None:
        metric_disabled = bool(
            package is not None
            and (
                package.context == CONTEXT_MPLUS
                and not self._metric_preferences.mplus
                or package.context == CONTEXT_RAID
                and not self._metric_preferences.raid_enabled
            )
        )
        if (
            package is None
            or package.size < 2
            or not package.display
            or metric_disabled
        ):
            self._package_label.setText("")
            self._package_label.setToolTip("")
            self._package_label.setAccessibleDescription("")
            self._package_label.setVisible(False)
            return
        member_score = (
            (fit or candidate_fit(applicant, listing)).score
            if package.is_complete and applicant is not None and listing is not None
            else None
        )
        member_note = ""
        if (
            member_score is not None
            and package.spread >= 1.0
            and abs(member_score - package.low_score) < 0.5
        ):
            member_note = "this low"
        parts = [
            f"Group estimate ~{int(round(package.score))}"
            if package.is_complete else _presenters.package_fit_text(package),
            f"{package.available_count}/{package.size} members have target evidence",
        ]
        role_total = (
            package.tank_count
            + package.healer_count
            + package.dps_count
            + package.unknown_role_count
        )
        if role_total > 0:
            parts.append(
                f"{package.tank_count}T/{package.healer_count}H/{package.dps_count}DPS"
            )
            if package.unknown_role_count > 0:
                parts.append(f"unknown {package.unknown_role_count}")
        if package.loading_count > 0:
            parts.append(f"loading {package.loading_count}")
        if package.error_count > 0:
            parts.append(f"error {package.error_count}")
        if package.not_found_count > 0:
            parts.append(f"not found {package.not_found_count}")
        if package.restricted_count > 0:
            parts.append(f"private {package.restricted_count}")
        if package.is_complete and package.context == CONTEXT_MPLUS:
            parts.append(
                f"hi/avg/low {int(round(package.high_score))}/"
                f"{int(round(package.average_score))}/"
                f"{int(round(package.low_score))}"
            )
        elif package.is_complete:
            parts.extend(
                (
                    f"high {int(round(package.high_score))}",
                    f"avg {int(round(package.average_score))}",
                    f"low {int(round(package.low_score))}",
                )
            )
        if member_note:
            parts.append(member_note)
        text = " · ".join(parts)
        summary = [
            f"Group ({package.size})",
            f"Fit ~{int(round(package.score))}" if package.is_complete
            else "Partial target evidence" if package.available_count
            else "Target evidence unknown",
        ]
        summary.extend(
            f"{count} {state}"
            for count, state in (
                (package.loading_count, "loading"),
                (package.error_count, "error"),
                (package.not_found_count, "not found"),
                (package.restricted_count, "private"),
            )
            if count > 0
        )
        bg = _package_fit_colour(package)
        self._set_badge(self._package_label, " · ".join(summary), bg, _text_colour_for_bg(bg))

        description_parts = []
        if role_total > 0:
            roles = [
                _count_phrase(package.tank_count, "tank"),
                _count_phrase(package.healer_count, "healer"),
                _count_phrase(package.dps_count, "damage dealer"),
            ]
            if package.unknown_role_count > 0:
                roles.append(_count_phrase(package.unknown_role_count, "unknown role"))
            description_parts.append(f"Group composition: {', '.join(roles)}.")
        data_status = []
        if package.loading_count > 0:
            data_status.append(
                _count_phrase(
                    package.loading_count,
                    "member loading",
                    "members loading",
                )
            )
        if package.error_count > 0:
            data_status.append(_count_phrase(package.error_count, "WCL error"))
        if package.not_found_count > 0:
            data_status.append(
                _count_phrase(
                    package.not_found_count,
                    "member not found on WCL",
                    "members not found on WCL",
                )
            )
        if package.restricted_count > 0:
            data_status.append(
                _count_phrase(
                    package.restricted_count,
                    "member with private WCL rankings",
                    "members with private WCL rankings",
                )
            )
        if data_status:
            description_parts.append(f"Data status: {', '.join(data_status)}.")
        description_parts.append(
            "The group estimate uses every member's target evidence; it is not a success probability."
            if package.is_complete
            else "No combined estimate until every member has target evidence."
        )
        description = f"{text}\n\n{' '.join(description_parts)}"
        self._package_label.setAccessibleDescription(description)
        self._package_label.setToolTip(description)

    def _set_status_or_data(
        self,
        applicant: Applicant,
        listing: Listing | None = None,
        *,
        fit: CandidateFit | None = None,
        raid_detail_status: str = "",
        raid_detail_status_error: bool = False,
        raid_detail_retry_available: bool = False,
        wcl_retry_available: bool = False,
    ) -> None:
        status = applicant.fetch_status
        self._clear_metrics_and_dungeons()
        self._sync_detail_controls(listing)
        self._status_label.setText("")
        self._status_label.setToolTip("")
        self._status_label.setAccessibleDescription("")
        self._status_label.setVisible(False)
        # NOTE: the status row stays visible here on purpose. Every path
        # below either calls _show_status (which syncs the row) or hides the
        # button first via _set_action_visible (which must still see the
        # button on-screen to move focus away from it).
        self._state_stage.setVisible(False)
        self._bottom_filler.setVisible(True)
        if status in ("loading", "pending"):
            visible_metrics = self._set_metric_badges(applicant, listing, fit=fit)
            visible_rows = self._set_detail_rows(applicant, listing)
            self._show_status(
                "Fetching from Warcraft Logs…",
                centered=visible_metrics == 0 and visible_rows == 0 and not self._package_label.text(),
                state_kind="loading",
            )
            return
        if status == "error":
            msg = applicant.error_message or "unknown"
            current_fit = fit or candidate_fit(applicant, listing)
            source_note = (
                " · RaiderIO only"
                if current_fit.context == CONTEXT_MPLUS and current_fit.is_available
                else ""
            )
            visible_metrics = self._set_metric_badges(applicant, listing, fit=fit)
            visible_rows = self._set_detail_rows(applicant, listing)
            self._show_status(
                f"WCL error: {msg}{source_note}",
                error=True,
                retry_available=wcl_retry_available,
                centered=(
                    visible_metrics == 0
                    and visible_rows == 0
                    and not self._package_label.text()
                ),
                state_kind="error",
            )
            return
        if status == "not_found":
            current_fit = fit or candidate_fit(applicant, listing)
            source_note = (
                " · RaiderIO only"
                if current_fit.context == CONTEXT_MPLUS and current_fit.is_available
                else ""
            )
            visible_metrics = self._set_metric_badges(applicant, listing, fit=fit)
            visible_rows = self._set_detail_rows(applicant, listing)
            self._show_status(
                f"Not found on Warcraft Logs{source_note}",
                centered=(
                    visible_metrics == 0
                    and visible_rows == 0
                    and not self._package_label.text()
                ),
                state_kind="not_found",
            )
            return
        if status == "restricted":
            current_fit = fit or candidate_fit(applicant, listing)
            source_note = (
                " · RaiderIO only"
                if current_fit.context == CONTEXT_MPLUS and current_fit.is_available
                else ""
            )
            visible_metrics = self._set_metric_badges(applicant, listing, fit=fit)
            visible_rows = self._set_detail_rows(applicant, listing)
            self._show_status(
                f"Private Warcraft Logs rankings{source_note}",
                centered=(
                    visible_metrics == 0
                    and visible_rows == 0
                    and not self._package_label.text()
                ),
                state_kind="restricted",
            )
            return
        if status != "ready":
            self._show_status("")
            return

        visible_metrics = self._set_metric_badges(applicant, listing, fit=fit)
        visible_rows = self._set_detail_rows(applicant, listing)
        if self._active_detail_mode() == "raid" and raid_detail_status:
            self._show_status(
                raid_detail_status,
                error=raid_detail_status_error,
                retry_available=raid_detail_retry_available,
                action_text=(
                    "Retry WCL" if raid_detail_status_error else "Load boss details"
                ),
            )
        elif any(status in {"restricted", "partial"} for status in applicant.wcl_availability.values()):
            self._show_status("Some Warcraft Logs rankings are private")
        elif not visible_metrics and not visible_rows:
            self._show_status(
                "No Warcraft Logs data",
                centered=not self._package_label.text(),
                state_kind="empty",
            )
        else:
            self._set_action_visible(self._wcl_retry_button, False)
            self._status_row.setVisible(False)

    def _show_status(
        self,
        text: str,
        *,
        error: bool = False,
        retry_available: bool = False,
        action_text: str = "Retry WCL",
        centered: bool = False,
        state_kind: str = "neutral",
        accessible_description: str = "",
    ) -> None:
        display_text = text
        if not centered and state_kind == "error" and len(display_text) > 120:
            display_text = display_text[:119].rstrip() + "…"
        full_text_hidden = display_text != text
        self._status_label.setText(display_text)
        self._status_label.setToolTip(text if full_text_hidden else "")
        self._status_label.setAccessibleDescription(
            accessible_description or (text if full_text_hidden else "")
        )
        color = "#ff6666" if error else "#8d8d98"
        self._status_label.setStyleSheet(f"color: {color};")
        # Raid idle prompt ("Boss details not loaded") is replaced by the
        # inline action button itself; its text stays set. Every other state
        # keeps the passive label so loading/error text still renders here.
        inline_action = bool(
            text and retry_available and not error and action_text == "Load boss details"
        )
        self._status_label.setVisible(
            bool(display_text and not centered) and not inline_action
        )
        state_text = text
        if len(state_text) > 120:
            state_text = state_text[:119].rstrip() + "…"
        self._state_text_label.setText(state_text)
        self._state_text_label.setToolTip(text if state_text != text else "")
        self._state_text_label.setStyleSheet(f"color: {color};")
        state_icons = {
            "placeholder": "◇",
            "loading": "…",
            "error": "!",
            "not_found": "○",
            "empty": "—",
        }
        self._state_icon_label.setText(state_icons.get(state_kind, "—"))
        self._state_icon_label.setStyleSheet(f"color: {color};")
        self._state_stage.setVisible(bool(text and centered))
        self._bottom_filler.setVisible(not bool(text and centered))
        self._wcl_retry_button.setText(action_text)
        # Hug the action text: track the caption's size hint (floored at the
        # compact-chip width) so "Load boss details" never elides on wide
        # fonts, while Fixed policy + left alignment stop panel-wide stretch.
        self._wcl_retry_button.setMaximumWidth(
            max(200, self._wcl_retry_button.sizeHint().width())
        )
        self._wcl_retry_button.setToolTip(
            "Load boss-by-boss Warcraft Logs details for this row"
            if action_text == "Load boss details"
            else "Retry Warcraft Logs for this row"
        )
        applicant_name = (
            self._current_applicant.name
            if self._current_applicant is not None
            else "row"
        )
        self._wcl_retry_button.setAccessibleName(f"{action_text} for {applicant_name}")
        self._wcl_retry_button.setAccessibleDescription(
            self._wcl_retry_button.toolTip()
        )
        self._set_action_visible(self._wcl_retry_button, bool(text and retry_available))
        self._sync_status_row()

    def _clear_metrics_and_dungeons(self) -> None:
        for label in self._metric_labels.values():
            label.setText("")
            label.setToolTip("")
            label.setAccessibleDescription("")
            label.setVisible(False)
        for row in self._dungeon_rows:
            for label in row:
                label.setText("")
                label.setToolTip("")
                label.setAccessibleDescription("")
                label.setProperty("raidFullText", None)
                label.setProperty("raidSegments", None)
                label.setVisible(False)
        self._dungeon_widget.setVisible(False)
        self._visible_detail_rows = 0
        self._sync_summary_row()

    def _detail_context_key(self, listing: Listing | None) -> str:
        context = detect_listing_context(listing)
        if context == CONTEXT_RAID and listing is not None:
            return f"raid:{listing.difficulty_id}:{listing.activity_id}"
        if context == CONTEXT_MPLUS:
            return "mplus"
        return "unknown"

    def _sync_detail_controls(self, listing: Listing | None) -> None:
        self._current_detail_context_key = self._detail_context_key(listing)
        context = detect_listing_context(listing)
        modes: list[str] = []
        if self._metric_preferences.raid_enabled and context == CONTEXT_RAID:
            modes.append("raid")
        if self._metric_preferences.mplus:
            modes.append("mplus")
        if not modes:
            self._detail_rows_enabled = False
            self._detail_legend.setVisible(False)
            self._set_action_visible(self._detail_tabs, False)
            return
        self._detail_rows_enabled = True
        default_mode = (
            "raid"
            if context == CONTEXT_RAID and "raid" in modes
            else "mplus"
            if "mplus" in modes
            else modes[0]
        )
        mode = self._detail_mode_by_context.get(
            self._current_detail_context_key, default_mode
        )
        if mode not in modes:
            mode = default_mode
        self._set_detail_mode(mode)
        self._set_action_visible(self._detail_tabs, len(modes) > 1 or mode == "raid")

    def _set_detail_mode(self, mode: str) -> None:
        self._detail_mode = mode
        self._detail_legend.setText(
            "Kills: N Normal · H Heroic · M Mythic\nBoss parses: overall / item level · × = kills"
            if mode == "raid"
            else "RIO = completed key · WCL = logged key\nDPS best / median · 1 run = a single sample"
        )
        self._detail_legend.setVisible(False)
        for key, button in self._detail_buttons.items():
            enabled = (key == "raid" and self._metric_preferences.raid_enabled) or (
                key == "mplus" and self._metric_preferences.mplus
            )
            self._set_action_visible(button, enabled)
            button.setChecked(key == mode)

    def _active_detail_mode(self) -> str:
        if self._detail_mode == "raid" and self._metric_preferences.raid_enabled:
            return "raid"
        if self._detail_mode == "mplus" and self._metric_preferences.mplus:
            return "mplus"
        return "raid" if self._metric_preferences.raid_enabled else "mplus"

    def _on_detail_mode_clicked(self, mode: str) -> None:
        self._detail_mode_by_context[self._current_detail_context_key] = mode
        self._set_detail_mode(mode)
        self._refresh_current_data()
        self.detailChanged.emit()

    def _set_metric_badges(
        self,
        applicant: Applicant,
        listing: Listing | None = None,
        *,
        fit: CandidateFit | None = None,
    ) -> int:
        shown = 0
        target_raid = _raid_target_key_for_listing(listing)
        raid_sources = [
            (
                "N",
                self._metric_preferences.raid_normal,
            ),
            (
                "H",
                self._metric_preferences.raid_heroic,
            ),
            (
                "M",
                self._metric_preferences.raid_mythic,
            ),
        ]
        for key, enabled in raid_sources:
            if not enabled and key != target_raid:
                self._metric_labels[key].setVisible(False)
                continue
            best, median = _raid_values_for_key(applicant, key)
            scope = "raid_" + {"N": "normal", "H": "heroic", "M": "mythic"}[key]
            text, fg, bg = _raid_cell_visuals(
                best, median, _presenters.wcl_scope_status(applicant, scope),
            )
            if bg is None:
                self._metric_labels[key].setVisible(False)
                continue
            self._set_badge(
                self._metric_labels[key],
                f"{dict(N='Normal', H='Heroic', M='Mythic')[key]} {text}",
                bg,
                fg or _text_colour_for_bg(bg),
            )
            self._metric_labels[key].setToolTip("")
            shown += 1

        if self._metric_preferences.mplus:
            metric_label, _breakdown, _best, _median = role_mplus_view(applicant)
            text, _fg, bg = _mplus_cell_visuals(applicant, listing, fit=fit)
            if bg is not None:
                self._set_badge(
                    self._metric_labels["M+"],
                    f"M+ {metric_label} {text}",
                    bg,
                    _text_colour_for_bg(bg),
                )
                explanation = _mplus_display_tooltip(applicant, listing)
                self._metric_labels["M+"].setToolTip(explanation)
                self._metric_labels["M+"].setAccessibleDescription(explanation)
                shown += 1
            else:
                self._metric_labels["M+"].setVisible(False)
                self._metric_labels["M+"].setToolTip("")
                self._metric_labels["M+"].setAccessibleDescription("")
        else:
            self._metric_labels["M+"].setVisible(False)
            self._metric_labels["M+"].setToolTip("")
            self._metric_labels["M+"].setAccessibleDescription("")
        text, fg, bg = _fit_cell_visuals(applicant, listing, fit=fit)
        if bg is not None:
            target_name = dict(N="Normal", H="Heroic", M="Mythic").get(target_raid, "")
            current_fit = fit or candidate_fit(applicant, listing)
            if current_fit.context == CONTEXT_MPLUS:
                target_name = f"+{current_fit.target_key}" if current_fit.target_key > 0 else "M+"
            elif current_fit.source in {"raid_higher_fallback", "raid_lower_fallback"}:
                text = f"Estimate {text}"
            elif current_fit.source != "raid_exact":
                text = f"Support {text}"
            evidence_context = _presenters.fit_badge_context_text(current_fit)
            if evidence_context:
                text = f"{text} · {evidence_context}"
            self._set_badge(
                self._metric_labels["Fit"], f"Fit · {target_name}: {text}", bg,
                fg or _text_colour_for_bg(bg),
            )
            explanation = (
                MPLUS_FIT_EXPLANATION
                if current_fit.context == CONTEXT_MPLUS
                else HEADER_TOOLTIPS[COL_FIT]
            )
            if current_fit.context == CONTEXT_MPLUS:
                evidence = self._mplus_fit_status_text(applicant, listing, fit=current_fit)
                if evidence:
                    explanation = f"{evidence}\n\n{explanation}"
            if current_fit.context == CONTEXT_RAID:
                explanation += f"\n\n{_presenters.fit_evidence_text(current_fit)}"
                evidence = _presenters.raid_fit_evidence_text(
                    applicant, target_raid, current_fit.source,
                    selected_difficulty=current_fit.evidence_source,
                )
                if evidence:
                    explanation += f"\n\nTarget: {target_name}. Source evidence: {evidence}."
            self._metric_labels["Fit"].setToolTip(explanation)
            self._metric_labels["Fit"].setAccessibleDescription(explanation)
            shown += 1
        else:
            self._metric_labels["Fit"].setVisible(False)
            self._metric_labels["Fit"].setToolTip("")
            self._metric_labels["Fit"].setAccessibleDescription("")
        self._sync_summary_row()
        return shown

    def _mplus_fit_status_text(
        self,
        applicant: Applicant,
        listing: Listing | None = None,
        *,
        fit: CandidateFit | None = None,
    ) -> str:
        if not self._metric_preferences.mplus:
            return ""
        current_fit = fit or candidate_fit(applicant, listing)
        if (
            current_fit.context != CONTEXT_MPLUS
            or not current_fit.display
        ):
            return ""
        source = current_fit.evidence_source.replace("RIO in-time keys", "RaiderIO in-time keys")
        parts = [f"Target +{current_fit.target_key}"]
        if current_fit.best_nearby_key > 0:
            parts.append(f"best nearby timed +{current_fit.best_nearby_key}")
        elif current_fit.timed_experience_score is not None:
            parts.append("no nearby timed key evidence")

        same_dungeon = []
        if current_fit.same_dungeon_rio_key > 0:
            same_dungeon.append(f"RIO timed +{current_fit.same_dungeon_rio_key}")
        if current_fit.same_dungeon_wcl_key > 0:
            metric = _presenters.mplus_metric_display_text(
                current_fit.same_dungeon_wcl_best, current_fit.same_dungeon_wcl_median,
                current_fit.same_dungeon_wcl_run_count,
            )
            same_dungeon.append(f"WCL +{current_fit.same_dungeon_wcl_key} {metric}")
        if same_dungeon:
            parts.append(f"same dungeon {' / '.join(same_dungeon)}")
        elif (
            current_fit.has_same_dungeon_context
            and current_fit.limit_reason != MPLUS_LIMIT_NO_SAME_DUNGEON
        ):
            parts.append("no same-dungeon evidence")

        limit_text = {
            MPLUS_LIMIT_BELOW_TARGET: "best key below target",
            MPLUS_LIMIT_SPARSE_COVERAGE: "sparse coverage",
            MPLUS_LIMIT_NO_SAME_DUNGEON: "no same-dungeon evidence",
            MPLUS_LIMIT_NO_RELEVANT_WCL: "no nearby WCL logs",
            "no_timed_history": "timed history unknown",
        }.get(current_fit.limit_reason, "")
        if limit_text:
            parts.append(f"limit: {limit_text}")
        evidence_line = f"Source: {source}\n{_presenters.fit_evidence_text(current_fit)}"
        return f"{' · '.join(parts)}\n{evidence_line}"

    def _set_detail_row_widths(
        self,
        labels: tuple[QLabel, QLabel, QLabel, QLabel],
        *,
        raid: bool,
        raid_difficulty_count: int = 0,
    ) -> None:
        _name_label, rio_label, wcl_key_label, value_label = labels
        raid_single = raid and raid_difficulty_count <= 1
        preferred = (
            RAID_NAME_WIDTH if raid else DUNGEON_NAME_WIDTH,
            RAID_SINGLE_KILL_WIDTH
            if raid_single
            else RAID_KILL_WIDTH
            if raid
            else DUNGEON_KEY_WIDTH,
            0 if raid else DUNGEON_WCL_KEY_WIDTH,
            RAID_SINGLE_METRIC_WIDTH
            if raid_single
            else RAID_METRIC_WIDTH
            if raid
            else DUNGEON_METRIC_WIDTH,
        )
        minimum = (
            (
                DETAIL_COMPACT_NAME_WIDTH,
                RAID_SINGLE_KILL_WIDTH,
                0,
                RAID_SINGLE_METRIC_WIDTH,
            )
            if raid_single
            else (
                DETAIL_COMPACT_NAME_WIDTH,
                RAID_COMPACT_KILL_WIDTH,
                0,
                RAID_COMPACT_METRIC_WIDTH,
            )
            if raid
            else (
                DETAIL_COMPACT_NAME_WIDTH,
                DUNGEON_KEY_WIDTH,
                DUNGEON_WCL_KEY_WIDTH,
                DUNGEON_METRIC_WIDTH,
            )
        )
        widths = self._fit_detail_row_widths(preferred, minimum)
        for label, width in zip(labels, widths, strict=True):
            label.setFixedWidth(width)
        value_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if raid:
            rio_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        else:
            rio_label.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
        wcl_key_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

    def _fit_detail_row_widths(
        self,
        preferred: tuple[int, int, int, int],
        minimum: tuple[int, int, int, int],
    ) -> tuple[int, int, int, int]:
        outer_margins = self._outer_layout.contentsMargins()
        grid_margins = self._dungeon_grid.contentsMargins()
        available = max(
            0,
            self.contentsRect().width()
            - outer_margins.left()
            - outer_margins.right()
            - grid_margins.left()
            - grid_margins.right(),
        )
        spacing = max(0, self._dungeon_grid.horizontalSpacing())
        label_budget = max(0, available - (spacing * (len(preferred) - 1)))
        if label_budget >= sum(preferred):
            return preferred

        widths = list(minimum)
        minimum_total = sum(widths)
        if label_budget < minimum_total:
            if minimum_total <= 0:
                return (0, 0, 0, 0)
            scaled = [int(width * label_budget / minimum_total) for width in widths]
            remainder = label_budget - sum(scaled)
            for index in (0, 1, 3, 2):
                if remainder <= 0:
                    break
                if minimum[index] > 0:
                    scaled[index] += 1
                    remainder -= 1
            return scaled[0], scaled[1], scaled[2], scaled[3]

        remainder = label_budget - minimum_total
        for index, preferred_width in enumerate(preferred):
            growth = min(remainder, preferred_width - widths[index])
            widths[index] += growth
            remainder -= growth
            if remainder <= 0:
                break
        return widths[0], widths[1], widths[2], widths[3]

    @staticmethod
    def _set_detail_name(name_label: QLabel, full_name: str) -> None:
        name_label.setProperty("detailFullName", full_name)
        rendered = name_label.fontMetrics().elidedText(
            full_name,
            Qt.TextElideMode.ElideRight,
            max(0, name_label.contentsRect().width()),
        )
        name_label.setText(rendered)
        name_label.setToolTip(full_name if rendered != full_name else "")

    def _reflow_detail_row_geometry(self) -> None:
        raid = self._active_detail_mode() == "raid"
        raid_difficulty_count = (
            len(_enabled_raid_difficulty_keys(self._metric_preferences)) if raid else 0
        )
        self._set_detail_row_widths(
            self._detail_headers, raid=raid, raid_difficulty_count=raid_difficulty_count
        )
        for labels in self._dungeon_rows:
            self._set_detail_row_widths(
                labels,
                raid=raid,
                raid_difficulty_count=raid_difficulty_count,
            )
            if raid:
                self._reflow_raid_numeric_labels(labels)
            name_label = labels[0]
            full_name = name_label.property("detailFullName")
            if isinstance(full_name, str) and full_name and not name_label.isHidden():
                self._set_detail_name(name_label, full_name)

    def _set_dungeon_rows(
        self, applicant: Applicant, listing: Listing | None = None
    ) -> int:
        if not self._metric_preferences.mplus:
            self._dungeon_widget.setVisible(False)
            self._visible_detail_rows = 0
            return 0
        self._set_detail_headers(raid=False)
        rio_rows = _presenters.rio_dungeon_rows_by_name(applicant, listing)
        wcl_rows = _presenters.wcl_dungeon_rows_by_name(applicant, listing)
        listing_keys = listing_dungeon_keys(listing)
        row_keys = sorted(
            set(rio_rows) | set(wcl_rows),
            key=lambda key: (
                0 if key and key in listing_keys else 1,
                -max(
                    positive_int(rio_rows.get(key, {}).get("key_level")),
                    positive_int(wcl_rows.get(key, {}).get("key_level")),
                ),
                str(
                    wcl_rows.get(key, {}).get("name")
                    or rio_rows.get(key, {}).get("name")
                    or ""
                ),
            ),
        )[:8]
        for row_idx, labels in enumerate(self._dungeon_rows):
            self._set_detail_row_widths(labels, raid=False)
            name_label, rio_label, wcl_key_label, value_label = labels
            if row_idx >= len(row_keys):
                for label in labels:
                    label.setText("")
                    label.setVisible(False)
                    label.setToolTip("")
                    label.setAccessibleDescription("")
                name_label.setProperty("detailFullName", None)
                continue
            row_key = row_keys[row_idx]
            rio_row = rio_rows.get(row_key, {})
            wcl_row = wcl_rows.get(row_key, {})
            dungeon_name = str(wcl_row.get("name") or rio_row.get("name") or "?")
            self._set_detail_name(name_label, dungeon_name)
            rio_key = positive_int(rio_row.get("key_level"))
            if rio_key > 0:
                rio_label.setText(f"+{rio_key}")
                rio_label.setStyleSheet(
                    "background-color: #24242d; color: #e0e0e0; "
                    "border-radius: 2px; padding: 0 4px; font-weight: bold;"
                )
            else:
                rio_label.setText("")
                rio_label.setStyleSheet("")
            wcl_key = positive_int(wcl_row.get("key_level"))
            if wcl_key > 0:
                wcl_text = str(wcl_row.get("text") or "")
                wcl_key_label.setText(f"+{wcl_key}")
                wcl_key_label.setStyleSheet(
                    "background-color: #202028; color: #f1f1f4; "
                    "border-radius: 2px; padding: 0 4px; font-weight: bold;"
                )
                value_label.setTextFormat(Qt.TextFormat.PlainText)
                visible_text = wcl_text.removesuffix(" 1 run")
                value_label.setText(visible_text)
                sample_note = f"WCL DPS percentile {visible_text} at selected logged key +{wcl_key}."
                if detect_listing_context(listing) == CONTEXT_MPLUS and listing is not None:
                    sample_note += (
                        f" Target +{listing.key_level}: a bracket near the target is selected "
                        "when available, otherwise another logged bracket."
                    )
                else:
                    sample_note += " Highest logged bracket in this dungeon."
                if wcl_text.endswith(" 1 run"):
                    sample_note += " 1 logged run; no repeat-run median."
                wcl_key_label.setToolTip(sample_note)
                wcl_key_label.setAccessibleDescription(sample_note)
                value_label.setToolTip(sample_note)
                value_label.setAccessibleDescription(sample_note)
                bg = str(wcl_row.get("colour") or "#2a2a33")
                fg = _text_colour_for_bg(bg)
                value_label.setStyleSheet(
                    f"background-color: {bg}; color: {fg}; border-radius: 2px; "
                    "padding: 0 4px; font-weight: bold;"
                )
            else:
                wcl_key_label.setText("")
                wcl_key_label.setStyleSheet("")
                wcl_key_label.setToolTip("")
                wcl_key_label.setAccessibleDescription("")
                value_label.setText("")
                value_label.setStyleSheet("")
                value_label.setToolTip("")
                value_label.setAccessibleDescription("")
            for label in labels:
                label.setVisible(True)
        visible = len(row_keys)
        self._dungeon_widget.setVisible(visible > 0)
        self._visible_detail_rows = visible
        return visible

    def _set_detail_rows(
        self, applicant: Applicant, listing: Listing | None = None
    ) -> int:
        if not self._detail_rows_enabled:
            self._dungeon_widget.setVisible(False)
            self._visible_detail_rows = 0
            return 0
        if self._active_detail_mode() == "raid":
            return self._set_raid_rows(applicant)
        return self._set_dungeon_rows(applicant, listing)

    def _set_raid_rows(self, applicant: Applicant) -> int:
        if not self._metric_preferences.raid_enabled:
            self._dungeon_widget.setVisible(False)
            self._visible_detail_rows = 0
            return 0
        difficulties = _enabled_raid_difficulty_keys(self._metric_preferences)
        self._set_detail_headers(raid=True, raid_difficulty_count=len(difficulties))
        rows = _presenters.raid_boss_rows_for_display(applicant, difficulties)
        for row_idx, labels in enumerate(self._dungeon_rows):
            self._set_detail_row_widths(
                labels, raid=True, raid_difficulty_count=len(difficulties)
            )
            name_label, rio_label, wcl_key_label, value_label = labels
            if row_idx >= len(rows):
                for label in labels:
                    label.setText("")
                    label.setVisible(False)
                    label.setStyleSheet("")
                    label.setToolTip("")
                name_label.setProperty("detailFullName", None)
                continue
            row = rows[row_idx]
            raw_boss_name = row.get("name")
            boss_name = "?" if raw_boss_name is None else str(raw_boss_name)
            if boss_name:
                self._set_detail_name(name_label, boss_name)
            else:
                name_label.setText("")
                name_label.setToolTip("")
                name_label.setProperty("detailFullName", None)
            rio_text = str(row.get("rio_text") or "")
            rio_label.setProperty("raidFullText", rio_text)
            rio_label.setToolTip(rio_text)
            rio_label.setAccessibleDescription(rio_text)
            if rio_text:
                rio_label.setText(rio_text)
                rio_label.setStyleSheet(
                    "background-color: #30313a; color: #ffe36a; "
                    "border: 1px solid #555667; border-radius: 2px; "
                    "padding: 0 4px; font-weight: bold;"
                )
            else:
                rio_label.setText("")
                rio_label.setStyleSheet("")
            value_text = str(row.get("value") or "")
            value_label.setProperty("raidFullText", value_text)
            value_label.setProperty("raidSegments", row.get("segments"))
            value_label.setToolTip(value_text)
            value_label.setAccessibleDescription(value_text)
            if value_text:
                wcl_key_label.setText("")
                wcl_key_label.setStyleSheet("")
                segments = row.get("segments")
                # Single-segment values render exactly like multi-segment ones:
                # per-segment RichText spans hug the text, so a lone "N 95/97"
                # never paints a full-rect QLabel background across the column.
                # The PlainText + label-background branch below is only a
                # fallback for rows that carry a value without segment data.
                if isinstance(segments, list) and any(
                    isinstance(segment, dict)
                    and str(segment.get("text") or "").strip()
                    for segment in segments
                ):
                    value_label.setTextFormat(Qt.TextFormat.RichText)
                    value_label.setText(_presenters.raid_parse_segments_html(segments))
                    value_label.setStyleSheet("")
                else:
                    value_label.setTextFormat(Qt.TextFormat.PlainText)
                    value_label.setText(value_text)
                    bg = str(row.get("colour") or "#2a2a33")
                    value_label.setStyleSheet(
                        f"background-color: {bg}; color: {_text_colour_for_bg(bg)}; "
                        "border-radius: 2px; padding: 0 4px; font-weight: bold;"
                    )
            else:
                wcl_key_label.setText("")
                wcl_key_label.setStyleSheet("")
                value_label.setTextFormat(Qt.TextFormat.PlainText)
                value_label.setText("")
                value_label.setStyleSheet("")
            self._reflow_raid_numeric_labels(labels)
            for label in labels:
                label.setVisible(True)
        visible = len(rows)
        self._dungeon_widget.setVisible(visible > 0)
        self._visible_detail_rows = visible
        return visible

    @staticmethod
    def _reflow_raid_numeric_labels(labels: tuple[QLabel, QLabel, QLabel, QLabel]) -> None:
        kills, value = labels[1], labels[3]
        kill_text = kills.property("raidFullText")
        if isinstance(kill_text, str) and kill_text:
            rendered = kill_text
            if kills.fontMetrics().horizontalAdvance(kill_text) > max(0, kills.width() - 10):
                rendered = "\n".join(kill_text.split(" · "))
            if kills.text() != rendered:
                kills.setText(rendered)
        segments = value.property("raidSegments")
        if not isinstance(segments, list) or not segments:
            return
        font = QFont(value.font())
        font.setPixelSize(11)
        font.setBold(True)
        metrics = QFontMetrics(font)
        full_text = " ".join(str(segment.get("text", "")) for segment in segments)
        if metrics.horizontalAdvance(full_text) <= max(0, value.width() - 8):
            rendered = _presenters.raid_parse_segments_html(segments)
        else:
            compact_segments = [dict(segment, text=str(segment.get("text", "")).replace(" ", "")) for segment in segments]
            rendered = "<br>".join(_presenters.raid_parse_segments_html([segment]) for segment in compact_segments)
        # Segment spans (single or multi) always stay RichText so the
        # background hugs the text instead of filling the label rect.
        value.setTextFormat(Qt.TextFormat.RichText)
        if value.text() != rendered:
            value.setText(rendered)

    def _set_badge(self, label: QLabel, text: str, bg: str, fg: str) -> None:
        label.setText(text)
        label.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 2px; "
            "padding: 1px 5px; font-weight: bold;"
        )
        label.setVisible(True)

    def _set_detail_headers(self, *, raid: bool, raid_difficulty_count: int = 0) -> None:
        titles = (
            ("Boss", "Kills", "", "Parse")
            if raid else ("Dungeon", "Best key", "Logged key", "DPS parse")
        )
        descriptions = (
            ("Raid boss", "Kills by difficulty: Normal, Heroic, Mythic", "",
             "Warcraft Logs boss percentile: overall / item level")
            if raid else (
                "Mythic+ dungeon", "Highest completed key from RaiderIO",
                "Key of the selected Warcraft Logs bracket: near the target key "
                "when available, otherwise another logged bracket. "
                "With no target, the highest logged key is shown.",
                "WCL DPS percentile: best / median for the selected logged key.",
            )
        )
        self._set_detail_row_widths(
            self._detail_headers, raid=raid, raid_difficulty_count=raid_difficulty_count
        )
        for label, title, description in zip(self._detail_headers, titles, descriptions, strict=True):
            label.setText(title)
            label.setToolTip(description if label is not self._detail_headers[0] else "")
            label.setAccessibleDescription(description)
            label.setVisible(bool(title))


# ───────────────────────────────────────────────────────────────────
# Main window


class OverlayWindow(QMainWindow):
    # Fired from the WinEventHook thread (see foreground_hook.py); the slot
    # re-enters the existing poll sync path on the GUI thread, so hook
    # delivery stays thread-safe via Qt's queued connection.
    _foreground_hook_fired = Signal(bool)

    def __init__(
        self,
        state: AppState,
        wcl_client: WCLClient,
        cache: CharacterCache,
        config_dir,
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
        show_settings: Callable[[], None] | None = None,
        game_foreground_probe: Callable[[], bool] | None = None,
        game_foreground_state_probe: Callable[[], object] | None = None,
        system_ui_foreground_probe: Callable[[], bool] | None = None,
        system_ui_foreground_kind_probe: Callable[[], str] | None = None,
    ):
        super().__init__()

        self._state = state
        self._observed_listing_key = _listing_render_key(state.listing)
        self.usage_activity: UsageActivity | None = None
        self._wcl_client = wcl_client
        self._cache = cache
        self._config_dir = config_dir
        # WHY: when a raid listing closes after the group forms, Party still
        # needs the last raid difficulty for fit scoring until the roster ends.
        self._last_raid_listing: Listing | None = (
            state.listing
            if detect_listing_context(state.listing) == CONTEXT_RAID
            else None
        )
        self._last_authoritative_roster_is_raid: bool | None = (
            any(
                getattr(member, "is_raid_member", False)
                for member in state.party_members.values()
            )
            if state.party_members
            else None
        )
        self._metric_preferences = metric_preferences
        self._show_settings = show_settings
        self._game_foreground_probe = game_foreground_probe or (lambda: True)
        # Tri-state source for "game" / "other" / "unknown" (raid-join
        # loading screens report NULL/unresolvable foreground = "unknown",
        # never positive evidence of another app). When absent, the boolean
        # game probe is normalized (True → "game", False → "other").
        self._game_foreground_state_probe = game_foreground_state_probe
        self._system_ui_foreground_probe = (
            system_ui_foreground_probe or _default_system_ui_foreground_probe
        )
        if system_ui_foreground_kind_probe is not None:
            self._system_ui_foreground_kind_probe = system_ui_foreground_kind_probe
        elif system_ui_foreground_probe is not None:
            # Legacy bool injection (tests): True meant an unambiguous
            # switcher sighting, so keep the instant-hide semantics there.
            # Only the default live probe distinguishes the ambiguous NULL
            # transient (see _sync_game_foreground_visibility).
            bool_probe = self._system_ui_foreground_probe

            def _kind_from_legacy_bool_probe() -> str:
                return "switcher" if bool(bool_probe()) else "none"

            self._system_ui_foreground_kind_probe = _kind_from_legacy_bool_probe
        else:
            self._system_ui_foreground_kind_probe = (
                _default_system_ui_foreground_kind
            )
        self._last_system_ui_sighting_monotonic: float | None = None
        self._game_foreground = self._is_game_foreground()
        self._foreground_hook: ForegroundHook | None = None
        self._foreground_hook_fired.connect(self._on_foreground_hook)
        self._open_overlay_foreground_loss_grace_until = 0.0
        self._manual_reopen_grace_until = 0.0
        self._launcher_foreground_grace_until = 0.0
        self._launcher_visible_after_non_game_foreground = False
        self._collapsed_to_launcher = False
        self._party_roster_confirmed = len(self._state.party_members) > 1
        self._party_join_waiting_for_applicants = False
        self._party_join_pending = False
        self._party_load_pending = False
        self._source_tab_manually_selected = False
        self._closed = False
        self._fetch_shutdown_result: bool | None = None
        self._launcher = OverlayLauncher()
        self._launcher.clicked.connect(self._toggle_from_launcher)
        self._launcher.dragStarted.connect(
            self._pause_foreground_polling_for_launcher_drag
        )
        self._launcher.dragFinished.connect(
            self._resume_foreground_polling_after_launcher_drag
        )
        self._launcher.positionChanged.connect(self._persist_launcher_position)
        self._saved_launcher_position = load_launcher_position(self._config_dir)
        # Dedicated ownership lets shutdown clear queued WCL work without
        # touching unrelated Qt tasks and then fully drain active network calls.
        self._pool = QThreadPool(self)
        if self._pool is not None:
            self._pool.setMaxThreadCount(3)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("ApplicantScout overlay")
        self.setMinimumSize(QSize(USER_MIN_WINDOW_WIDTH, USER_MIN_WINDOW_HEIGHT))

        # Central container with QSS-stylable background
        container = QWidget()
        container.setObjectName("rootContainer")
        self.setCentralWidget(container)

        layout = QVBoxLayout(container)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._title_bar = TitleBar(container)
        self._title_bar.hideClicked.connect(self.collapse_to_launcher)
        self._title_bar.dragFinished.connect(self._clamp_runtime_geometry)
        if self._show_settings is not None:
            self._title_bar.settingsClicked.connect(self._show_settings)
        layout.addWidget(self._title_bar)

        self._active_tab = "applicants"
        self._source_tab_initialized = bool(self._state.count())
        self._sort_by_tab: dict[str, tuple[int, bool]] = {}
        self._hover_by_tab: dict[str, str | None] = {
            "applicants": None,
            "party": None,
        }
        self._pinned_by_tab: dict[str, str | None] = {
            "applicants": None,
            "party": None,
        }
        self._keyboard_by_tab: dict[str, str | None] = {
            "applicants": None,
            "party": None,
        }
        self._pending_removed_applicant_ids: set[str] = set()
        self._keyboard_id: str | None = None
        self._keyboard_preview_active = False
        self._manual_target_key: int | None = None
        self._tab_bar = SourceTabBar(container)
        self._tab_bar.tabChanged.connect(self._on_source_tab_changed)
        self._tab_bar.keyChanged.connect(self._on_target_key_changed)
        layout.addWidget(self._tab_bar)

        # Role filter bar — toggle TANK / HEAL / DPS to hide other-role rows.
        # Inserted between title bar and info panel. Filter state is session-
        # only (transient lens, not persisted setting). See RoleFilterBar
        # docstring + OverlayWindow._apply_role_filter.
        self._role_filter_bar = RoleFilterBar(container)
        self._role_filter_bar.filterChanged.connect(self._on_role_filter_changed)
        layout.addWidget(self._role_filter_bar)
        self._sort_button = _KeyboardButton("Sort", self._role_filter_bar)
        self._sort_button.setObjectName("groupedSortButton")
        self._sort_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._sort_button.setToolTip("Choose sort order; applicant groups stay together.")
        self._sort_button.clicked.connect(self._open_sort_menu)
        role_layout = self._role_filter_bar.layout()
        if role_layout is not None:
            role_layout.addWidget(self._sort_button)
        self._sort_menu = QMenu(self)
        self._sort_menu.setAccessibleName("Grouped sort order")
        self._sort_menu_context: _SortMenuContext | None = None
        self._action_tooltip_widgets = (
            *self._role_filter_bar.tooltip_widgets(),
            self._sort_button,
            self._title_bar.settings_button,
            self._title_bar.hide_button,
        )
        for action_widget in self._action_tooltip_widgets:
            action_widget.installEventFilter(self)

        # Applicant info panel — fixed-height QWidget scout card. It updates
        # existing labels on hover/pin so the table below never jolts.
        self._panel = ApplicantInfoPanel(container, metric_preferences)
        self._panel.pinCleared.connect(self._clear_pin)
        self._panel.detailChanged.connect(self._on_panel_detail_changed)
        self._panel.wclRetryRequested.connect(self._retry_visible_wcl_error)
        self._panel.focusFallbackRequested.connect(self._focus_table_or_source)
        panel_tooltip_widgets = self._panel.tooltip_widgets()
        self._action_tooltip_widgets = (
            *self._action_tooltip_widgets,
            *panel_tooltip_widgets,
        )
        for action_widget in panel_tooltip_widgets:
            action_widget.installEventFilter(self)
        self._panel_scroll = QScrollArea(container)
        self._panel_scroll.setObjectName("infoPanelScroll")
        self._panel_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._panel_scroll.setWidgetResizable(True)
        self._panel_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._panel_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._panel_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._panel_scroll.setWidget(self._panel)
        self._panel_scroll.setFixedHeight(INFO_PANEL_MIN_HEIGHT)
        layout.addWidget(self._panel_scroll)

        # Applicant rows use the side panel rather than per-cell tooltips. The
        # specialized table owns keyboard activation and focus traversal.
        self._metric_legend = QLabel(
            "WCL: best / median · Fit: target estimate · G: group"
        )
        self._metric_legend.setObjectName("metricLegend")
        self._metric_legend.setWordWrap(True)
        self._metric_legend.setContentsMargins(9, 4, 9, 4)
        self._metric_legend.setStyleSheet("color: #b8b8c8; font-size: 11px;")
        layout.addWidget(self._metric_legend)
        self._metric_legend.hide()
        self._table = _ApplicantTableWidget(0, len(COLUMN_HEADERS), container)
        self._table.setHorizontalHeaderLabels(COLUMN_HEADERS)
        # Per-column legend tooltips. setHorizontalHeaderLabels creates default
        # QTableWidgetItem objects we can fetch + decorate; the actual tooltip
        # rendering routes through the OverlayWindow eventFilter installed on
        # the header viewport below — same QToolTip.showText() bypass.
        for col, tip_text in enumerate(HEADER_TOOLTIPS):
            header_item = self._table.horizontalHeaderItem(col)
            if header_item is not None:
                header_item.setToolTip(tip_text)
        # The header is a separate QHeaderView child. Install an event filter on
        # its viewport so QHelpEvents route to OverlayWindow.eventFilter and its
        # reliable screen-parented QToolTip.showText path.
        header_widget = self._table.horizontalHeader()
        if header_widget is not None:
            # Sort the source rows ourselves so joint applications stay together
            # and hover/pin identities follow their rows through the rebuild.
            header_widget.setSectionsClickable(True)
            header_widget.sectionClicked.connect(self._on_sort_column_clicked)
            header_vp = header_widget.viewport()
            if header_vp is not None:
                header_vp.installEventFilter(self)
        # Title-label tooltip — same bypass machinery, independent branch in
        # eventFilter. setToolTip on title_label is updated from _update_title;
        # only rendering goes through eventFilter → _render_tooltip.
        self._title_bar.title_label.installEventFilter(self)
        # Mouse-tracking + viewport event filter feed the row-hover panel.
        # Filter catches Leave (cursor exits viewport) and MouseMove over the
        # empty area below the last row (rowAt(y)<0) — both clear hover. The
        # filter also catches WindowDeactivate on `self` so Alt-Tab clears the
        # stale hover that would otherwise stick when window regains focus.
        self._table.setMouseTracking(True)
        table_vp = self._table.viewport()
        if table_vp is not None:
            table_vp.setMouseTracking(True)
            table_vp.installEventFilter(self)
        self.installEventFilter(self)
        # Install the row-highlight delegate (3 px left-edge stripe). Caches
        # current hover/pinned row indices; OverlayWindow updates via
        # self._delegate.set_rows on every state change.
        self._delegate = _HoverHighlightDelegate(self._table)
        self._table.setItemDelegate(self._delegate)
        # Hover & click signals — Qt built-ins do row math for us. cellClicked
        # is left-button-only by Qt convention (right/middle clicks don't fire
        # it), so no manual button filter is needed.
        self._table.cellEntered.connect(self._on_cell_entered)
        self._table.cellClicked.connect(self._on_cell_clicked)
        self._table.keyboardNavigated.connect(self._on_table_keyboard_navigated)
        self._table.rowActivated.connect(self._on_table_row_activated)
        self._table.unpinRequested.connect(self._clear_pin)
        self._table.focusTraversalRequested.connect(self._move_focus_from_table)
        # Scroll changes the row under a stationary cursor without firing
        # cellEntered — re-resolve hover from cursor position on scroll.
        scrollbar = self._table.verticalScrollBar()
        if scrollbar is not None:
            scrollbar.valueChanged.connect(self._reresolve_hover_from_cursor)
        vertical_header = self._table.verticalHeader()
        if vertical_header is not None:
            vertical_header.setVisible(False)
            vertical_header.setMinimumSectionSize(APPLICANT_ROW_HEIGHT)
            vertical_header.setDefaultSectionSize(APPLICANT_ROW_HEIGHT)
            vertical_header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setAlternatingRowColors(True)
        self._table.setTabKeyNavigation(False)
        self._table.setShowGrid(False)
        self._table.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._table.setAccessibleName("Applicant applications table")
        self._table.setAccessibleDescription(
            "Use Up, Down, Home, End, or page keys to preview rows, Enter or Space "
            "to pin a row, "
            "and Escape to clear the pin."
        )
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._table.setTextElideMode(Qt.TextElideMode.ElideRight)
        for i, w in enumerate(COLUMN_WIDTHS):
            self._table.setColumnWidth(i, w)
        h = self._table.horizontalHeader()
        if h is None:
            raise RuntimeError("QTableWidget horizontal header is unavailable")
        # Keep evidence and Fit widths content-sized; M+ is the fill column.
        # Without a stretched final section, wider saved geometries leave a
        # transparent strip after M+ that looks like broken unused UI.
        for col in range(self._table.columnCount()):
            if col != COL_MPLUS:
                h.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        h.setSectionResizeMode(COL_MPLUS, QHeaderView.ResizeMode.Stretch)
        h.moveSection(h.visualIndex(COL_FIT), 4)
        h.setStretchLastSection(True)
        self._max_name_width_px = COLUMN_WIDTHS[COL_NAME]
        self._content_width_limit = MIN_VISIBLE_WINDOW_WIDTH
        self._metric_intrinsic_widths: dict[int, int] = {}
        self._metric_width_reserve = WINDOW_CHROME_WIDTH
        self._metric_minimum_geometry_ready = False
        self._metric_minimum_width_basis: tuple[int, int] | None = None
        self._width_layout_key: tuple | None = None
        self._column_measurement_key: tuple | None = None
        self._column_remeasure_pending = False
        self._metric_column_widths_dirty = True
        self._apply_metric_column_visibility()
        layout.addWidget(self._table, stretch=1)

        # Bottom row: compact, semantically separate quota/freshness chips and
        # the native resize affordance. The chips keep unrelated state readable
        # without turning ordinary idle time into an alarm.
        bottom = QWidget()
        bottom.setObjectName("statusRow")
        bottom_layout = QGridLayout(bottom)
        bottom_layout.setContentsMargins(7, 2, 3, 3)
        bottom_layout.setHorizontalSpacing(5)
        bottom_layout.setVerticalSpacing(2)
        self._status_row = bottom
        self._status_layout = bottom_layout
        self._status_row_compact: bool | None = None
        self._status_label = QLabel("")
        self._status_label.setObjectName("quotaChip")
        self._status_label.setTextFormat(Qt.TextFormat.PlainText)
        self._status_label.setAccessibleName("Warcraft Logs quota status")
        self._status_label.setProperty("statusState", "neutral")
        self._status_label.setMinimumWidth(0)
        self._auth_label = QLabel("Auth —")
        self._auth_label.setObjectName("authChip")
        self._auth_label.setTextFormat(Qt.TextFormat.PlainText)
        self._auth_label.setAccessibleName("Warcraft Logs credential and API status")
        self._auth_label.setProperty("statusState", "neutral")
        self._auth_label.setMinimumWidth(0)
        # Health indicator — "shot Xs ago" lit by snapshotReceived signal slot
        # note_decode. Stale-pipeline detection: if the watcher Observer thread
        # silently dies, the timestamp stops advancing and the user sees the
        # delta climb. Its visual state deliberately does not escalate with age;
        # idle listings are valid, so a future stale-time alarm needs separate
        # live-evidence validation.
        self._health_label = QLabel("Shot —")
        self._health_label.setObjectName("freshnessChip")
        self._health_label.setTextFormat(Qt.TextFormat.PlainText)
        self._health_label.setAccessibleName("Screenshot freshness status")
        self._health_label.setProperty("statusState", "neutral")
        self._health_label.setMinimumWidth(0)
        self._size_grip = QSizeGrip(bottom)
        self._size_grip.setObjectName("overlaySizeGrip")
        self._size_grip.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self._size_grip.setToolTip("Drag to resize overlay")
        self._size_grip.setAccessibleName("Resize ApplicantScout overlay")
        self._size_grip.setAccessibleDescription(
            "Drag the lower-right corner to resize the applicant table."
        )
        self._reflow_status_row(self.width())
        layout.addWidget(bottom)

        footer_tooltip_widgets = (
            self._status_label,
            self._auth_label,
            self._health_label,
        )
        self._action_tooltip_widgets = (
            *self._action_tooltip_widgets,
            *footer_tooltip_widgets,
        )
        for status_widget in footer_tooltip_widgets:
            status_widget.installEventFilter(self)

        self.setStyleSheet(_STYLESHEET)
        self._table.installEventFilter(self)
        h.installEventFilter(self)
        self._launcher.setStyleSheet(_STYLESHEET)
        self._set_accessibility_tab_order()

        # Constructor-time Qt geometry events can fire synchronously during
        # setGeometry(), so every field read by moveEvent/resizeEvent/hover
        # re-resolution must exist before geometry restore.
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(500)
        self._save_timer.timeout.connect(self._persist_geometry)
        self._suppress_geometry_persist = False
        self._width_limit_screen = None
        self._width_limit_handle = None
        self._syncing_width_limit = False
        self._geometry_clamp_pending = False
        gui_app = QGuiApplication.instance()
        if isinstance(gui_app, QGuiApplication):
            gui_app.screenRemoved.connect(self._on_screen_topology_changed)
            gui_app.primaryScreenChanged.connect(self._on_screen_topology_changed)
        self._panel_anchor_extra_height = 0
        self._panel_anchor_y_offset = 0
        self._panel_anchor_target_height = INFO_PANEL_MIN_HEIGHT
        self._panel_reserved_height = INFO_PANEL_PREFERRED_HEIGHT
        self._panel_render_key: tuple | None = None
        self._candidate_fits_for_sync: Mapping[str, CandidateFit] | None = None
        self._refresh_render_keys: _overlay_rows.RefreshRenderKeys | None = None

        # Map of applicant_id -> table row (kept in sync with _id_by_row).
        self._row_for_id: dict[str, int] = {}
        # Reverse lookup: row -> applicant_id. Rebuilt in _refresh_table.
        # Used by hover/click signal handlers to translate row index → id.
        self._id_by_row: list[str] = []
        self._row_render_key_by_id: dict[str, tuple] = {}
        # Hover/click coalescing (H1/M6): cellEntered fires per crossed cell
        # and click pins need instant stripe feedback. Identity assignment
        # stays synchronous; only the heavy delegate+panel+geometry sync is
        # deferred to the next event-loop tick so a hover sweep pays it once.
        self._hover_sync_pending = False
        self._pin_sync_pending = False
        # Cached cell fonts (H2): _metric_cell_font() memoizes per source
        # font at module level; the table font is uniform so steady-state
        # renders share three instances. Keyed by font string, so
        # FontChange/StyleChange naturally rebuilds without invalidation.
        # Column measurement caches (H4): QFontMetrics per font signature and
        # per-(column, row) text widths so steady-state refreshes reuse widths
        # for rows whose content did not change. Cleared on full rebuilds
        # (row indices move) and font/layout changes.
        self._column_metrics_cache: dict[str, QFontMetrics] = {}
        self._metric_cell_width_cache: dict[int, dict[str, tuple[str, int]]] = {}
        # H4 dirty-row tracking: _refresh_table records which applicant ids
        # were re-rendered (None = full rebuild). Measurement then takes Qt
        # reads only for those rows and reuses cached widths for the rest,
        # so a single fetch completion does not re-shape the whole table.
        self._metric_dirty_ids: set[str] | None = None
        # Status-row and title guards (L9/L10): labels and title recompute on
        # every flush; skip the Qt writes when nothing changed.
        self._status_chip_cache: dict[int, tuple[str, str, str]] = {}
        self._title_cache_key: tuple | None = None
        self._group_size_by_raw: dict[str, int] = {}
        self._group_position_by_id: dict[str, int] = {}
        self._package_fit_by_raw: dict[str, PackageFit] = {}
        self._package_fit_cache_by_raw: dict[str, tuple[object, PackageFit]] = {}
        # Hover & pin tracking. Display priority: hover > pin > hidden.
        # Pin survives applicant churn (preserved by id across re-sort);
        # hover is preserved by id when prev row's id still exists, falls
        # back to cursor re-resolution otherwise.
        self._hover_id: str | None = None
        self._pinned_id: str | None = None
        # Role filter — empty set = show all (default). All-3-selected
        # (== ALL_ROLES) is semantically equivalent for count-display via
        # _is_filter_active(). Session-only — not persisted across launches.
        self._role_filter: set[str] = set()
        # Dedup WCL fetches by the full identity we intend to fetch, not just
        # applicant_id. Old listing-session workers can complete after the same
        # id has been reused by a new listing.
        self._fetches_in_flight: dict[str, _FetchIdentity] = {}
        self._fetch_waiters_by_target: dict[str, dict[str, _FetchIdentity]] = {}
        self._raid_boss_fetches_in_flight: dict[str, _FetchIdentity] = {}
        self._raid_boss_fetch_waiters_by_target: dict[
            str, dict[str, _FetchIdentity]
        ] = {}
        self._raid_boss_fetch_failures: dict[
            tuple[str, str, str, str, int, str, str, int, int], _RaidBossFetchFailure
        ] = {}
        self._wcl_runtime_generation = 0
        self._listing_session_generation = 0
        self._refresh_flush_pending = False
        self._refresh_needs_title = False
        self._refresh_needs_show = False

        # Restore geometry, clamped to a visible screen so off-monitor positions
        # from a previous multi-monitor session don't render the window invisibly
        # off-screen. Picks first screen whose geometry intersects the saved
        # rect; falls back to centering on primary screen if none match.
        has_saved_geometry = (self._config_dir / "window.json").exists()
        self._auto_size_metric_columns()
        geo = _normalize_loaded_geometry(load_geometry(self._config_dir))
        x, y, w, h = _clamp_geometry_to_screen(
            geo.x, geo.y, min(geo.w, self.maximumWidth()), geo.h
        )
        min_width = self.minimumWidth()
        if not has_saved_geometry and geo.w == DEFAULT_WINDOW_WIDTH:
            w = _minimum_window_width_for_metrics(metric_preferences)
        else:
            w = max(w, min_width)
        if (x, y) != (geo.x, geo.y):
            _log.info(
                "Window geometry off-screen (%d,%d) → clamped to (%d,%d)",
                geo.x,
                geo.y,
                x,
                y,
            )
        self.setGeometry(x, y, w, h)
        self._metric_minimum_geometry_ready = True
        self._apply_metric_minimum_width()
        self._sync_metric_stretch_mode()
        self.show_launcher_only()
        # show_launcher_only ends any visible session (clearing the tab flag),
        # but construction is not a session end — restore the count-driven
        # latch so pre-existing applicants keep Applicants on first events.
        self._source_tab_initialized = bool(self._state.count())

        # Last-decode timestamp populated by note_decode slot connected to
        # ScreenshotWatcher.snapshotReceived. Read by _refresh_health_label.
        # GUI-thread only (signal queues across thread → slot runs on GUI),
        # no lock needed.
        self._last_decode_time: float | None = None
        self._last_decode_failed_time: float | None = None
        self._last_decode_failed_path = ""
        self._last_decode_failed_reason = ""
        # Consecutive wire-version rejects since the last successful decode.
        # At WIRE_VERSION_REJECT_THRESHOLD the health chip reports a newer
        # addon format (addon_version_warning stays silent on unparsable
        # versions, so the raw "Shot failed" reason alone gives no guidance).
        self._wire_version_rejects = 0
        self._last_decode_lfg_unavailable = False
        self._last_decode_applicants_unavailable = False
        self._last_decode_roster_unavailable = False
        self._addon_version_warning: str | None = None
        self._pending_app_update_version: str | None = None
        self._install_in_progress = False
        self._install_percent: int | None = None
        self._restored_listing_pending = False
        self._restored_applicants_pending = False
        self._restored_roster_pending = False
        self._restored_snapshot_saved_at: float | None = None
        self._restored_snapshot_deadline: float | None = None

        # Bottom status-row poller — event-driven quota/health refreshes plus
        # this fallback cadence. WCL fetch completions push the latest quota
        # snapshot immediately; the timer only advances the reset countdown
        # and the "shot Xs ago" counter, faster while fetches are in flight.
        # See _update_quota_polling: idle windows stop the timer entirely.
        self._wcl_retry_timer = QTimer(self)
        self._wcl_retry_timer.setSingleShot(True)
        self._wcl_retry_timer.timeout.connect(self._retry_failed_wcl_fetches)
        self._raid_boss_retry_timer = QTimer(self)
        self._raid_boss_retry_timer.setSingleShot(True)
        self._raid_boss_retry_timer.timeout.connect(self._retry_ready_raid_boss_fetches)
        self._quota_timer = QTimer(self)
        self._quota_timer.setInterval(QUOTA_FALLBACK_POLL_MS)
        self._quota_timer.timeout.connect(self._refresh_status_row)
        self._quota_timer.start()
        self._foreground_timer = QTimer(self)
        self._foreground_timer.setInterval(GAME_FOREGROUND_POLL_MS)
        self._foreground_timer.timeout.connect(self._sync_game_foreground_visibility)
        self._foreground_timer.start()
        self._start_foreground_hook()
        self._refresh_status_row()  # initial paint of neutral quota/shot chips
        for applicant in self._fetch_rows():
            applicant.project_wcl_data_to_preferences(
                effective_wcl_preferences_for_spec(
                    applicant.spec_id,
                    self._metric_preferences,
                )
            )
        self._schedule_wcl_retry()
        self._update_title()

    # ─── public slots called from main app ─────

    def _schedule_overlay_refresh(
        self,
        *,
        update_title: bool = True,
        maybe_show: bool = False,
    ) -> None:
        self._refresh_needs_title = self._refresh_needs_title or update_title
        self._refresh_needs_show = self._refresh_needs_show or maybe_show
        if self._refresh_flush_pending:
            return
        self._refresh_flush_pending = True
        QTimer.singleShot(0, self._flush_overlay_refresh)

    def _flush_overlay_refresh(self) -> None:
        if (
            not self._refresh_flush_pending
            and not self._refresh_needs_title
            and not self._refresh_needs_show
        ):
            return
        if not _is_qobject_valid(self) or not _is_qobject_valid(self._table):
            # Deferred single-shot firing during teardown: the window wrapper
            # outlives its C++ children. Drop the pending refresh instead of
            # touching deleted widgets.
            self._refresh_flush_pending = False
            self._refresh_needs_title = False
            self._refresh_needs_show = False
            return
        update_title = self._refresh_needs_title
        maybe_show = self._refresh_needs_show
        self._refresh_flush_pending = False
        self._refresh_needs_title = False
        self._refresh_needs_show = False
        self._apply_metric_column_visibility()
        self._refresh_table()
        self._pending_removed_applicant_ids.clear()
        if update_title:
            self._update_title()
        if maybe_show and (
            self._state.count() > 0 or len(self._state.party_members) > 0
        ):
            self._maybe_show()

    def collapse_to_launcher(self) -> None:
        self.show_launcher_only()

    def _set_accessibility_tab_order(self) -> None:
        """Keep a deterministic chain; Qt automatically skips hidden controls."""
        controls = self._accessibility_tab_controls()
        for current, following in zip(controls, controls[1:]):
            QWidget.setTabOrder(current, following)

    def _accessibility_tab_controls(self) -> tuple[QWidget, ...]:
        """Return the declarative focus order for regression inspection."""
        return (
            self._title_bar.settings_button,
            self._title_bar.hide_button,
            self._tab_bar._buttons["applicants"],
            self._tab_bar._buttons["party"],
            self._tab_bar._key_spin,
            self._tab_bar._key_up_button,
            self._tab_bar._key_down_button,
            self._role_filter_bar._buttons["TANK"],
            self._role_filter_bar._buttons["HEALER"],
            self._role_filter_bar._buttons["DAMAGER"],
            self._role_filter_bar._reset_btn,
            self._sort_button,
            self._panel._wcl_retry_button,
            self._panel._unpin_button,
            self._panel._detail_buttons["raid"],
            self._panel._detail_buttons["mplus"],
            self._table,
        )

    def _focus_accessibility_entry(self) -> None:
        """Enter keyboard mode only after the explicit tray activation path."""
        if self._closed or not self.isVisible():
            return
        for widget in (
            self._title_bar.settings_button,
            self._title_bar.hide_button,
            self._tab_bar._buttons["applicants"],
        ):
            if widget.isVisible() and widget.isEnabled():
                widget.setFocus(Qt.FocusReason.OtherFocusReason)
                return

    def _focus_table_or_source(self) -> None:
        """Move focus off a control that is about to disappear."""
        if self._table.isVisible() and self._table.isEnabled():
            self._table.setFocus(Qt.FocusReason.OtherFocusReason)
            self._sync_table_current_id()
            return
        self._tab_bar._buttons[self._active_tab].setFocus(
            Qt.FocusReason.OtherFocusReason
        )

    def _move_focus_from_table(self, forward: bool) -> None:
        controls = self._accessibility_tab_controls()[:-1]
        candidates = controls if forward else tuple(reversed(controls))
        reason = (
            Qt.FocusReason.TabFocusReason
            if forward
            else Qt.FocusReason.BacktabFocusReason
        )
        for widget in candidates:
            if (
                widget.isVisible()
                and widget.isEnabled()
                and widget.focusPolicy() != Qt.FocusPolicy.NoFocus
            ):
                widget.setFocus(reason)
                return

    def show_launcher_only(self) -> None:
        if self._closed:
            return
        self._collapsed_to_launcher = True
        self._cancel_party_reveal()
        self._source_tab_manually_selected = False
        self.hide()
        # Manual tab choice is per-visible-session: forget it on hide so the
        # next show/restore re-evaluates from current counts.
        self._source_tab_initialized = False
        self._launcher.set_overlay_open(False)
        if self._launcher.is_dragging():
            self._launcher.show_without_repositioning()
            return
        if self._game_foreground:
            self._launcher.show_at(self._default_launcher_position())
        else:
            self._launcher.hide()
        self._update_foreground_polling()

    def restore_from_launcher(self) -> None:
        self._restore_from_launcher(activate=False, require_game_foreground=True)

    def restore_from_tray(self) -> None:
        self._restore_from_launcher(activate=True, require_game_foreground=False)

    def _toggle_from_launcher(self) -> None:
        """Badge click toggles: hidden overlay opens, open overlay collapses.

        OPEN keeps the require_game_foreground semantics (in-game click path);
        CLOSE is always safe and never requires foreground.
        """
        if self._closed:
            return
        if self._is_overlay_effectively_hidden():
            self._restore_from_launcher(activate=False, require_game_foreground=True)
        else:
            self._collapse_from_launcher_toggle()

    def _collapse_from_launcher_toggle(self) -> None:
        """Badge-click close: collapse_to_launcher state, badge stays visible."""
        if self._closed:
            return
        self._collapsed_to_launcher = True
        self._cancel_party_reveal()
        self._source_tab_manually_selected = False
        self.hide()
        # See show_launcher_only: manual tab choice does not survive hide.
        self._source_tab_initialized = False
        self._launcher.set_overlay_open(False)
        if self._launcher.is_dragging():
            self._launcher.show_without_repositioning()
        elif self._game_foreground:
            if self._launcher.isVisible():
                # Never auto-move on toggle: the badge keeps its saved
                # position even if it now overlaps the closed window area.
                self._launcher.raise_()
            else:
                self._launcher.show_at(self._default_launcher_position())
        else:
            self._launcher.hide()
        self._update_foreground_polling()

    def _ensure_launcher_visible_for_open_overlay(self) -> None:
        """Keep the badge visible while the overlay is open (toggle UX).

        Never repositions a visible badge; a hidden badge reappears at its
        saved position. Outside game foreground the badge stays hidden per
        the existing foreground rules.
        """
        if self._launcher.is_dragging():
            self._launcher.show_without_repositioning()
            return
        if self._game_foreground:
            if self._launcher.isVisible():
                self._launcher.raise_()
            else:
                self._launcher.show_at(self._default_launcher_position())
        else:
            self._launcher.hide()

    def _hide_launcher_for_foreground_loss(self) -> None:
        """Hide the badge on confirmed foreground loss + reset toggle state."""
        self._launcher_visible_after_non_game_foreground = False
        self._launcher.hide()
        self._launcher.set_overlay_open(False)

    def _restore_from_launcher(
        self, *, activate: bool, require_game_foreground: bool
    ) -> None:
        if self._closed:
            return
        launcher_interaction_foreground = (
            self._is_overlay_effectively_hidden()
            and self._launcher.isVisible()
            and self._game_foreground
            and not self._launcher_visible_after_non_game_foreground
            and (self._launcher.isActiveWindow() or self._launcher.is_click_emitting())
        )
        if (
            require_game_foreground
            and not launcher_interaction_foreground
            and self._foreground_state() == "other"
        ):
            self._game_foreground = False
            self._collapsed_to_launcher = True
            self._hide_launcher_for_foreground_loss()
            return
        restore_while_game_away = not self._game_foreground
        self._game_foreground = True
        if restore_while_game_away:
            # Manual re-open latch: the user explicitly asked for the overlay
            # while the game was not positively foreground (tray restore
            # outside the game, badge click during a loading screen), so the
            # next foreground ticks must not hide it again. Read from the
            # cached flag (no probe call — the badge-click hot path skips the
            # probe, see test_launcher_click_restore_skips_foreground_probe).
            # In-game restores skip the latch so alt-tab keeps today's
            # short-grace hide timing.
            self._manual_reopen_grace_until = (
                time.monotonic() + MANUAL_REOPEN_FOREGROUND_GRACE_S
            )
        foreground_grace_until = (
            time.monotonic() + LAUNCHER_FOREGROUND_GRACE_S
            if launcher_interaction_foreground
            else 0.0
        )
        self._launcher_foreground_grace_until = foreground_grace_until
        # The open overlay never inherits the 3s launcher grace: on confirmed
        # focus loss it hides after the short single-shot anti-flicker grace
        # so it never covers other apps. The badge keeps its own grace above.
        self._open_overlay_foreground_loss_grace_until = (
            time.monotonic() + OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S
            if launcher_interaction_foreground
            else 0.0
        )
        self._launcher_visible_after_non_game_foreground = False
        self._collapsed_to_launcher = False
        self._cancel_party_reveal()
        self._reevaluate_source_tab_for_show()
        self.show()
        self.raise_()
        # Toggle UX: the badge stays visible while the overlay is open (kept
        # at its saved position, never auto-moved) so a second click closes.
        self._ensure_launcher_visible_for_open_overlay()
        self._launcher.set_overlay_open(True)
        if activate:
            self.activateWindow()
            QTimer.singleShot(0, self._focus_accessibility_entry)
        self._update_foreground_polling()

    def _foreground_state(self) -> str:
        """Return "game" / "other" / "unknown" for the live foreground.

        "unknown" (NULL hwnd or unresolvable pid/process — loading screens,
        mode flips, DWM transients) means no app is positively focused and
        must never hide a visible overlay. Probe failures fail open as
        "game", matching the historical boolean fail-open contract.
        """
        state_probe = getattr(self, "_game_foreground_state_probe", None)
        if state_probe is not None:
            try:
                return _normalize_foreground_state(state_probe())
            except Exception as exc:  # noqa: BLE001
                _log.warning("Game foreground state probe failed: %s", exc)
                return "game"
        try:
            return _normalize_foreground_state(self._game_foreground_probe())
        except Exception as exc:  # noqa: BLE001
            _log.warning("Game foreground probe failed: %s", exc)
            return "game"

    def _is_game_foreground(self) -> bool:
        return self._foreground_state() == "game"

    def _is_system_ui_foreground(self) -> bool:
        try:
            return bool(self._system_ui_foreground_probe())
        except Exception as exc:  # noqa: BLE001
            _log.warning("System-UI foreground probe failed: %s", exc)
            return False

    def _is_system_ui_foreground_kind(self) -> str:
        try:
            kind = self._system_ui_foreground_kind_probe()
        except Exception as exc:  # noqa: BLE001
            _log.warning("System-UI foreground kind probe failed: %s", exc)
            return "none"
        return kind if kind in ("switcher", "transient") else "none"

    def _start_foreground_hook(self) -> None:
        """Start event-driven foreground detection next to the poll timer.

        The hook only accelerates the existing sync path; the slow poll
        stays as fallback (hook events can drop under load). Any install
        failure keeps current poll behavior unchanged.
        """
        if getattr(self, "_closed", True):
            return
        try:
            hook = ForegroundHook()
            hook.start(self._on_foreground_hook_from_thread)
        except ForegroundHookError as exc:
            _log.warning(
                "Foreground hook unavailable, keeping poll fallback: %s", exc
            )
            return
        self._foreground_hook = hook

    def _on_foreground_hook_from_thread(self, game_foreground: bool) -> None:
        """Marshal the hook-thread callback into Qt (thread-safe)."""
        try:
            self._foreground_hook_fired.emit(game_foreground)
        except Exception:  # noqa: BLE001 — hook thread must never crash
            _log.warning("Could not forward foreground hook event.", exc_info=True)

    def _on_foreground_hook(self, _game_foreground: bool) -> None:
        """Route hook events into the existing timer-tick sync path."""
        self._sync_game_foreground_visibility()

    def _stop_foreground_hook(self) -> None:
        hook = self._foreground_hook
        self._foreground_hook = None
        if hook is not None:
            try:
                hook.stop()
            except Exception:  # noqa: BLE001 — terminal cleanup boundary
                _log.warning("Could not stop foreground hook.", exc_info=True)

    def _is_overlay_effectively_hidden(self) -> bool:
        """True when no open overlay window is on screen.

        The overlay counts as open only while its window is visible and not
        collapsed to the launcher badge. A plain hide() (foreground loss,
        empty state, tray hide) without the collapse flag still leaves no
        clickable in-game surface, so the launcher badge owns that state.
        """
        return not (self.isVisible() and not self._collapsed_to_launcher)

    def _cursor_over_open_overlay(self) -> bool:
        return self.isVisible() and self.frameGeometry().contains(QCursor.pos())

    def _pause_foreground_polling_for_launcher_drag(self) -> None:
        if self._foreground_timer.isActive():
            self._foreground_timer.stop()

    def _resume_foreground_polling_after_launcher_drag(self) -> None:
        if self._closed:
            return
        self._launcher_foreground_grace_until = (
            time.monotonic() + LAUNCHER_FOREGROUND_GRACE_S
        )
        self._update_foreground_polling()

    def _update_foreground_polling(self) -> None:
        """Keep the game-foreground poll alive at fast/slow cadence.

        Anything visible (overlay or launcher) polls at 500ms so
        foreground loss hides surfaces promptly. Both hidden means no
        surface to hide, but a later game return must still restore one —
        so polling drops to GAME_FOREGROUND_POLL_SLOW_MS instead of
        stopping. Restarted intervals also apply on snapshot arrival
        (note_decode/note_snapshot_applied) and whenever a surface shows
        again. Never touches the timer during a launcher drag (drag pause
        owns it there)."""
        if getattr(self, "_closed", True):
            return
        if not hasattr(self, "_foreground_timer"):
            # __init__ shows the launcher before timers exist; the
            # constructor starts them explicitly right after creating them.
            return
        if self._launcher.is_dragging():
            return
        overlay_visible = not self._is_overlay_effectively_hidden()
        wanted = (
            GAME_FOREGROUND_POLL_MS
            if (overlay_visible or self._launcher.isVisible())
            else GAME_FOREGROUND_POLL_SLOW_MS
        )
        if (
            not self._foreground_timer.isActive()
            or self._foreground_timer.interval() != wanted
        ):
            self._foreground_timer.setInterval(wanted)
            self._foreground_timer.start()

    def _update_quota_polling(self) -> None:
        """Keep the status-row timer event-driven with a slow fallback.

        Fetches in flight need a live "N active" chip (1s cadence); settled
        quota/decode state only needs the reset countdown and "shot Xs ago"
        advanced occasionally (30s fallback). Fully idle windows — no
        in-flight fetches, no quota snapshot, no decode yet — stop the timer
        until the next fetch or snapshot restarts it."""
        if getattr(self, "_closed", True):
            return
        if not hasattr(self, "_quota_timer"):
            return
        in_flight = bool(self._fetches_in_flight) or bool(
            self._raid_boss_fetches_in_flight
        )
        quota_data = getattr(self._wcl_client, "last_quota", None) is not None
        decode_data = self._last_decode_time is not None
        if in_flight:
            if (
                not self._quota_timer.isActive()
                or self._quota_timer.interval() != 1000
            ):
                self._quota_timer.setInterval(1000)
                self._quota_timer.start()
        elif quota_data or decode_data:
            if (
                not self._quota_timer.isActive()
                or self._quota_timer.interval() != QUOTA_FALLBACK_POLL_MS
            ):
                self._quota_timer.setInterval(QUOTA_FALLBACK_POLL_MS)
                self._quota_timer.start()
        elif self._quota_timer.isActive():
            self._quota_timer.stop()

    def _sync_game_foreground_visibility(self) -> None:
        if self._closed:
            return
        if self._launcher.is_dragging():
            return
        state = self._foreground_state()
        foreground = state == "game"
        now = time.monotonic()
        if (
            now < self._manual_reopen_grace_until
            and not self._is_overlay_effectively_hidden()
        ):
            # Manual re-open latch: the user explicitly showed the overlay
            # while the game was not positively foreground. Never hide on
            # these ticks, but keep tracking the real foreground state so
            # hide + recovery behave normally once the latch expires. A
            # switcher sighting is still timestamped so the settle window
            # applies after expiry.
            if self._is_system_ui_foreground_kind() == "switcher":
                self._last_system_ui_sighting_monotonic = now
            self._game_foreground = foreground
            self._update_foreground_polling()
            return
        if self._is_system_ui_foreground():
            # Only a positively-identified task switcher (matched by CLASS —
            # titles vary) hides immediately: it is unambiguous system UI,
            # not a focus flicker, so there is no anti-flicker grace and the
            # sighting is stamped so the show path below waits for stable
            # game foreground (TASK_SWITCHER_SETTLE_S). Interaction holds do
            # not apply there: while Alt+Tab is held the DWM switcher owns
            # the screen and our topmost windows must stay under it. The
            # active-window guard on hide() itself is kept.
            #
            # A bare NULL hwnd ("transient") is NOT positive evidence of
            # another app: raid joins / loading screens / mode flips report
            # no focused window exactly like this, as does ordinary
            # cross-process activation (e.g. the moment a click on this
            # overlay moves activation away from the game). Such samples fall
            # through to the tri-state path below, where UNKNOWN never hides
            # a visible overlay and never arms/confirms the loss grace; a
            # positively-identified other app ("other") still takes the
            # ordinary foreground-loss path (short grace + holds).
            kind = self._is_system_ui_foreground_kind()
            if kind == "switcher":
                self._last_system_ui_sighting_monotonic = now
                self._open_overlay_foreground_loss_grace_until = 0.0
                self._game_foreground = False
                self._hide_launcher_for_foreground_loss()
                if self.isVisible() and not self.isActiveWindow():
                    self.hide()
                self._update_foreground_polling()
                return
            # Transient without a switcher class: fall through to the
            # tri-state foreground handling below.
        if state == "unknown":
            # Loading screen / raid join / mode flip / DWM transient:
            # GetForegroundWindow reports NULL or an unresolvable window, so
            # no other app is positively focused. Never hide what is visible
            # and never arm/confirm the loss grace into a hide; the next
            # "game" sample restores normally through the show path below.
            self._update_foreground_polling()
            return
        open_overlay_visible = not self._is_overlay_effectively_hidden()
        open_overlay_interaction_foreground = (
            open_overlay_visible
            and not foreground
            and (
                self.isActiveWindow()
                or self._cursor_over_open_overlay()
                or self._sort_menu.isVisible()
            )
        )
        if open_overlay_interaction_foreground:
            self._open_overlay_foreground_loss_grace_until = (
                now + OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S
            )
            self._update_foreground_polling()
            return
        if open_overlay_visible and not foreground:
            if self._open_overlay_foreground_loss_grace_until <= 0.0:
                self._open_overlay_foreground_loss_grace_until = (
                    now + OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S
                )
                self._update_foreground_polling()
                return
            if now < self._open_overlay_foreground_loss_grace_until:
                self._update_foreground_polling()
                return
        else:
            self._open_overlay_foreground_loss_grace_until = 0.0
        launcher_interaction_foreground = (
            self._is_overlay_effectively_hidden()
            and self._launcher.isVisible()
            and (
                self._launcher.isActiveWindow()
                or now < self._launcher_foreground_grace_until
            )
        )
        if not foreground and launcher_interaction_foreground:
            self._launcher_visible_after_non_game_foreground = True
            return
        # No launcher-grace hold on the open overlay: once the short loss
        # grace above has expired, the full window hides even inside
        # LAUNCHER_FOREGROUND_GRACE_S so it never covers non-game apps.
        # The badge path above keeps its own grace.
        if foreground == self._game_foreground:
            if foreground and self._party_join_pending:
                self._maybe_show()
                return
            if (
                not foreground
                and self._is_overlay_effectively_hidden()
                and self._launcher.isVisible()
            ):
                self._hide_launcher_for_foreground_loss()
                self._update_foreground_polling()
                return
            if not foreground and self.isVisible() and not self.isActiveWindow():
                self.hide()
                # Badge follows a confirmed loss: with toggle UX the badge is
                # visible while the overlay is open, so it must hide together
                # with the window here (not linger alone outside the game).
                self._hide_launcher_for_foreground_loss()
                self._update_foreground_polling()
            return
        self._game_foreground = foreground
        if not foreground:
            self._hide_launcher_for_foreground_loss()
            if self.isVisible() and not self.isActiveWindow():
                self.hide()
            self._update_foreground_polling()
            return
        last_sighting = self._last_system_ui_sighting_monotonic
        if last_sighting is not None and now - last_sighting < TASK_SWITCHER_SETTLE_S:
            # Game flapped back while the switcher is still around — stay
            # hidden until the foreground is stable. _game_foreground stays
            # False so the next tick re-enters this branch instead of latching
            # a show above the switcher. Launcher-interaction restores keep
            # their own grace path (_restore_from_launcher, untouched).
            self._game_foreground = False
            self._update_foreground_polling()
            return
        self._launcher_visible_after_non_game_foreground = False
        if self._party_join_pending:
            self._maybe_show()
            return
        if self._is_overlay_effectively_hidden():
            self._launcher.show_at(self._default_launcher_position())
        else:
            self.show()
            self.raise_()
            # Game return restores the full toggle pair: an open overlay
            # comes back together with its badge (hidden by the loss above).
            self._ensure_launcher_visible_for_open_overlay()
            self._launcher.set_overlay_open(True)
        self._update_foreground_polling()

    def _on_source_tab_changed(self, key: str) -> None:
        self._source_tab_initialized = True
        self._source_tab_manually_selected = True
        self._cancel_party_reveal()
        if key == self._active_tab:
            return
        self._select_tab_state(key)
        self._refresh_table()
        self._update_title()

    def _on_sort_column_clicked(self, column: int) -> None:
        if not 0 <= column < len(COLUMN_HEADERS) or self._table.isColumnHidden(column):
            return
        previous = self._sort_by_tab.get(self._active_tab)
        default_descending = column not in {COL_SPEC, COL_NAME}
        if previous is None or previous[0] != column:
            self._set_manual_sort(column, default_descending)
        elif previous[1] == default_descending:
            self._set_manual_sort(column, not default_descending)
        else:
            # Third click on the same column clears the manual sort so the
            # table falls back to the default model order.
            self._set_manual_sort(None)

    def _set_manual_sort(self, column: int | None, descending: bool = True) -> None:
        if column is None:
            self._sort_by_tab.pop(self._active_tab, None)
        elif 0 <= column < len(COLUMN_HEADERS) and not self._table.isColumnHidden(column):
            self._sort_by_tab[self._active_tab] = (column, descending)
        else:
            return
        self._metric_column_widths_dirty = True
        self._refresh_table()

    def _open_sort_menu(self) -> None:
        self._sort_menu.clear()
        opened_context = self._sort_context()
        self._sort_menu_context = opened_context
        selected = self._active_manual_sort()
        default = self._sort_menu.addAction("Default grouped order")
        default.setCheckable(True)
        default.setChecked(selected is None)
        default.triggered.connect(
            lambda _checked=False: self._apply_sort_menu_choice(opened_context, None)
        )
        self._sort_menu.addSeparator()
        for column in range(self._table.columnCount()):
            if self._table.isColumnHidden(column):
                continue
            item = self._table.horizontalHeaderItem(column)
            title = item.text() if item is not None else COLUMN_HEADERS[column]
            submenu = self._sort_menu.addMenu(title)
            for descending, direction in ((False, "Ascending"), (True, "Descending")):
                action = submenu.addAction(direction)
                action.setCheckable(True)
                action.setChecked(selected == (column, descending))
                action.triggered.connect(
                    lambda _checked=False, col=column, desc=descending:
                    self._apply_sort_menu_choice(opened_context, col, desc)
                )
        self._sort_menu.popup(
            self._sort_button.mapToGlobal(QPoint(0, self._sort_button.height()))
        )

    def _sort_context(self) -> _SortMenuContext:
        columns = []
        for column in range(self._table.columnCount()):
            if self._table.isColumnHidden(column):
                continue
            item = self._table.horizontalHeaderItem(column)
            columns.append((column, item.text() if item is not None else COLUMN_HEADERS[column]))
        return self._active_tab, self._active_manual_sort(), tuple(columns)

    def _apply_sort_menu_choice(
        self, opened_context: _SortMenuContext, column: int | None,
        descending: bool = True,
    ) -> None:
        if not self._closed and opened_context == self._sort_context():
            self._set_manual_sort(column, descending)

    def _update_sort_accessibility(self) -> None:
        if self._sort_menu.isVisible() and self._sort_menu_context != self._sort_context():
            self._sort_menu.close()
        selected = self._active_manual_sort()
        order = "default grouped order"
        if selected is not None:
            column, descending = selected
            item = self._table.horizontalHeaderItem(column)
            title = item.text() if item is not None else COLUMN_HEADERS[column]
            order = f"{title}, {'descending' if descending else 'ascending'}"
        source = "party" if self._active_tab == "party" else "applicants"
        self._sort_button.setAccessibleName(f"Sort {source}")
        self._sort_button.setAccessibleDescription(
            f"Current order: {order}. Open the sort menu to choose a column and direction. "
            "Applicant groups stay together."
        )

    def _active_manual_sort(self) -> tuple[int, bool] | None:
        selected = self._sort_by_tab.get(self._active_tab)
        if selected is not None and not self._table.isColumnHidden(selected[0]):
            return selected
        return None

    def _sort_rows_by_selected_column(
        self,
        rows: list[Applicant],
        listing: Listing | None,
        package_fits: dict[str, PackageFit],
        candidate_fits: dict[str, CandidateFit],
    ) -> list[Applicant]:
        selected = self._active_manual_sort()
        if selected is None:
            return rows
        column, descending = selected
        if column == COL_FIT and self._active_tab != "party":
            # M8: compute each missing fit ONCE per refresh instead of once
            # per sort probe (plus once more per cell render). value_for
            # below becomes a pure lookup over this shared dict.
            for applicant in rows:
                if (
                    applicant.applicant_id not in candidate_fits
                    and applicant.fetch_status not in {"loading", "pending"}
                ):
                    candidate_fits[applicant.applicant_id] = candidate_fit(
                        applicant, listing
                    )

        def value_for(applicant: Applicant) -> float | str | None:
            if column == COL_SPEC:
                label = SPEC_SHORT_NAMES.get(applicant.spec_id, f"#{applicant.spec_id}")
                # Shared labels such as Frost or Prot still represent distinct specs.
                return f"{label}\0{applicant.cls}\0{applicant.spec_id:04d}"
            if column == COL_NAME:
                return applicant.name.split("-", 1)[0]
            if column == COL_ILVL:
                return applicant.ilvl or None
            if column == COL_RIO:
                return effective_rio_score(applicant) or None
            if column == COL_FIT:
                # Party rows have no package fit; order by the shared
                # per-refresh candidate dict (precomputed in _refresh_table
                # when FIT is visible or sorted). Lazy fallback keeps direct
                # callers correct when the dict was not prefilled.
                raw_aid, _ = _split_composite(applicant.applicant_id)
                package = package_fits.get(raw_aid)
                if package is not None and package.display:
                    return package.score if package.is_complete else None
                fit = candidate_fits.get(applicant.applicant_id)
                if fit is None:
                    fit = candidate_fit(applicant, listing)
                    candidate_fits[applicant.applicant_id] = fit
                return fit.score if fit.is_available else None
            if applicant.fetch_status != "ready":
                return None
            if column == COL_MPLUS:
                if _presenters.wcl_scope_status(applicant, "mplus") != "ready":
                    return None
                return _presenters.mplus_display_summary(applicant, listing).best
            scope = {COL_N: "raid_normal", COL_H: "raid_heroic", COL_M: "raid_mythic"}.get(column)
            if scope is not None and _presenters.wcl_scope_status(applicant, scope) != "ready":
                return None
            return safe_percent({
                COL_N: applicant.raid_normal,
                COL_H: applicant.raid_heroic,
                COL_M: applicant.raid_mythic,
            }.get(column))

        return _overlay_rows.sort_rows_by_value(
            rows,
            value_for=value_for,
            descending=descending,
            grouped=self._active_tab == "applicants",
        )

    def _select_tab_state(self, key: str) -> None:
        if key not in self._hover_by_tab:
            return
        if key != self._active_tab:
            self._sort_menu.close()
            self._reset_panel_height_reservation()
            self._hover_by_tab[self._active_tab] = self._hover_id
            self._pinned_by_tab[self._active_tab] = self._pinned_id
            self._keyboard_by_tab[self._active_tab] = self._keyboard_id
            self._active_tab = key
            self._hover_id = self._hover_by_tab.get(key)
            self._pinned_id = self._pinned_by_tab.get(key)
            self._keyboard_id = self._keyboard_by_tab.get(key)
            self._keyboard_preview_active = False
        self._tab_bar.set_active(key, emit=False)
        self._update_table_accessibility_context()

    def _on_target_key_changed(self, key_level: int) -> None:
        new_key = key_level if key_level > 0 else None
        if new_key is not None and not self._can_apply_manual_target_key():
            self._manual_target_key = None
            self._sync_target_key_control()
            return
        if self._manual_target_key == new_key:
            self._sync_target_key_control()
            return
        self._manual_target_key = new_key
        self._refresh_table()
        self._update_title()

    def _clear_manual_target_key(self) -> None:
        if self._manual_target_key is None:
            return
        self._manual_target_key = None
        self._sync_target_key_control()

    def _can_apply_manual_target_key(self) -> bool:
        if self._party_roster_is_raid():
            return False
        listing = self._state.listing
        if listing is None:
            return self._last_raid_listing is None
        return can_be_keystone_listing(listing.category_id, listing.difficulty_id)

    def _leader_target_key(self) -> int:
        leader_key = getattr(self._state, "leader_key", None)
        return positive_int(getattr(leader_key, "key_level", 0))

    def _leader_target_dungeon_name(self) -> str:
        leader_key = getattr(self._state, "leader_key", None)
        if leader_key is None:
            return ""
        return mplus_dungeon_name_for_challenge_map_id(
            getattr(leader_key, "challenge_map_id", 0)
        )

    def _synthetic_mplus_listing(self, key_level: int) -> Listing:
        return Listing(
            activity_id=0,
            dungeon_name=self._leader_target_dungeon_name() or "Mythic+",
            listing_name="",
            comment="",
            key_level=key_level,
            category_id=MPLUS_CATEGORY_ID,
        )

    def _party_roster_is_raid(self) -> bool:
        return any(
            getattr(member, "is_raid_member", False)
            for member in self._state.party_members.values()
        )

    def _party_raid_difficulty_id(self) -> int | None:
        difficulties = {
            getattr(member, "raid_difficulty_id", None)
            for member in self._state.party_members.values()
        }
        if not difficulties or difficulties == {None}:
            return None
        if len(difficulties) == 1:
            difficulty = next(iter(difficulties))
            if difficulty in (14, 15, 16):
                return difficulty
        # Mixed or explicitly unavailable context must not revive a previous
        # raid difficulty while a roster refresh is incomplete.
        return 0

    def _reevaluate_source_tab_for_show(self) -> None:
        # Show/restore entry points re-run the count-driven selection while
        # hidden when the user has not manually picked a tab in the current
        # visible session. Manual picks set _source_tab_initialized via
        # _on_source_tab_changed; hide-to-launcher clears it so the next
        # show re-evaluates instead of reusing a stale session choice.
        if self._source_tab_initialized:
            return
        previous = self._active_tab
        self._initialize_source_tab()
        if self._active_tab != previous:
            self._refresh_table()
            self._update_title()

    def _initialize_source_tab(self) -> None:
        # Choose a useful first view, then leave navigation to the user even
        # when a listing ends, the roster empties, or new applicants arrive.
        # Selection is count-driven only: an active listing with zero
        # applicants never forces Applicants (grouped with no applicants yet
        # still opens Party). Only the grouped case ever switches tabs —
        # every other state latches the current tab (fresh windows default
        # to Applicants), so live session resets never yank a visible Party
        # view back to Applicants. Live on_roster_changed/on_applicant_*
        # handlers additionally skip this while visible; show/restore paths
        # re-evaluate while hidden via _reevaluate_source_tab_for_show.
        if self._source_tab_initialized:
            return
        if self._state.count() > 0:
            self._source_tab_initialized = True
            self._select_tab_state("applicants")
        elif len(self._state.party_members) > 1:
            # Grouped with no applicants yet: start on Party. The roster is
            # the canonical group size — the addon includes the player row
            # when grouped and withholds the roster when solo, so solo (and
            # the solo-with-pet follower edge, where NPC rows are filtered)
            # leaves at most one row and stays on Applicants.
            self._source_tab_initialized = True
            self._select_tab_state("party")
            self._clear_role_filter()
        else:
            self._source_tab_initialized = True

    def on_applicant_added(self, applicant: Applicant) -> None:
        if applicant.applicant_id in self._pending_removed_applicant_ids:
            self._pending_removed_applicant_ids.discard(applicant.applicant_id)
            if (
                self._active_tab == "applicants"
                and self._keyboard_id == applicant.applicant_id
            ):
                self._keyboard_id = None
                self._keyboard_preview_active = False
        if not self.isVisible():
            self._initialize_source_tab()
        # Order matters: launch fetch FIRST so applicant.fetch_status flips to
        # "loading" before _refresh_table reads it. Otherwise the cell briefly
        # renders the default "pending" state (which displays as "no data") for
        # the fetch duration (50-500ms), then flips to "loading" then "ready".
        if not self._restored_applicants_pending:
            self._launch_fetch(applicant)
        self._schedule_overlay_refresh(maybe_show=True)

    def on_applicant_updated(self, applicant: Applicant) -> None:
        self._retire_inapplicable_fetches(applicant)
        if not self.isVisible():
            self._initialize_source_tab()
        # Re-fetch ONLY when fetch_status is "pending" — apply_snapshot resets
        # to pending on (a) newly seen applicant id and (b) spec_id change.
        # Other field updates (score, ilvl, role) don't invalidate WCL data, so
        # firing _launch_fetch on every update was wasted cache-hit + signal +
        # row-rebuild. Errors are NOT auto-retried here — they'd just re-error
        # under the same WCL state (rate limit, OAuth); manual `/apscout reset`
        # from addon side restarts the pipeline if user wants a retry cycle.
        if (
            applicant.fetch_status == "pending"
            and not self._restored_applicants_pending
        ):
            self._launch_fetch(applicant)
        # Edge case: if the very first event for an applicant arrives as APP=
        # (e.g., addon emits "=" because it cached state across /reload), the
        # state-machine emits applicantUpdated rather than applicantAdded.
        # Window must still pop up — check visibility here too.
        self._schedule_overlay_refresh(maybe_show=True)

    def on_applicant_removed(self, applicant_id: str) -> None:
        # A composite member slot may be removed and immediately re-added for a
        # different character. Clear every Applicants-tab interaction cache now;
        # preserving the slot id would transfer hover, pin, or keyboard preview
        # to the replacement person, including while the tab is inactive.
        if self._hover_by_tab["applicants"] == applicant_id:
            self._hover_by_tab["applicants"] = None
        if self._pinned_by_tab["applicants"] == applicant_id:
            self._pinned_by_tab["applicants"] = None
        if self._keyboard_by_tab["applicants"] == applicant_id:
            self._keyboard_by_tab["applicants"] = None
        self._pending_removed_applicant_ids.add(applicant_id)
        if self._active_tab == "applicants":
            if applicant_id == self._hover_id:
                self._hover_id = None
            if applicant_id == self._pinned_id:
                self._pinned_id = None
            # Keep an ordinary removal as the previous-row anchor until refresh;
            # _reconcile_keyboard_current moves it to the nearest survivor. A
            # synchronous remove/add of this same slot is cleared by
            # on_applicant_added before the queued refresh runs.
        self._discard_fetch_by_storage_key(applicant_id)
        self._discard_raid_boss_fetch_by_storage_key(applicant_id)
        self._schedule_overlay_refresh()
        if self._state.count() == 0:
            has_party = len(self._state.party_members) > 0
            # No applicants left. Two reasons: (a) addon delisted (handled by
            # on_cleared), (b) host invited everyone, listing still active.
            # Defensive: clear applicant hover/pin state so an empty search does
            # not keep showing panel content from a stale applicant id.
            if self._active_tab == "applicants":
                self._hover_id = None
                self._pinned_id = None
                self._keyboard_id = None
                self._keyboard_preview_active = False
            self._hover_by_tab["applicants"] = None
            self._pinned_by_tab["applicants"] = None
            self._keyboard_by_tab["applicants"] = None
            if self._state.listing is not None:
                self._schedule_overlay_refresh(update_title=True)
                return
            if has_party:
                if not self.isVisible():
                    self._initialize_source_tab()
                self._schedule_overlay_refresh(update_title=True, maybe_show=True)
                return
            self.show_launcher_only()

    def on_listing_changed(self) -> None:
        listing = self._state.listing
        listing_key = _listing_render_key(listing)
        listing_changed = listing_key != self._observed_listing_key
        self._observed_listing_key = listing_key
        if self._party_roster_is_raid() and self._party_raid_difficulty_id() == 0:
            self._last_raid_listing = None
        elif detect_listing_context(listing) == CONTEXT_RAID:
            if listing_changed:
                # The leader key also emits this signal. It cannot restore a
                # raid fallback invalidated by an authoritative roster change.
                self._last_raid_listing = listing
        elif listing is not None:
            self._last_raid_listing = None
        if not self.isVisible():
            self._initialize_source_tab()
        if (
            self._manual_target_key is not None
            and (
                not self._can_apply_manual_target_key()
                or (listing_changed and listing is not None and listing.key_level > 0)
            )
        ):
            self._clear_manual_target_key()
        self._schedule_overlay_refresh(
            update_title=True,
            maybe_show=self._state.count() > 0 or len(self._state.party_members) > 0,
        )
        # Pop the window when listing is created — but only if there's actual
        # work to look at (applicants present). After group fills (apps=[]),
        # listing comment edits would re-show the window otherwise.
        if self._state.listing is None:
            return
        if self._state.count() > 0:
            self._maybe_show()

    def _rebind_unchanged_party_fetch_state(
        self,
        in_flight: Mapping[str, _FetchIdentity],
        waiters_by_target: Mapping[str, Mapping[str, _FetchIdentity]],
        metric_preferences: MetricPreferences,
    ) -> tuple[
        dict[str, _FetchIdentity],
        dict[str, dict[str, _FetchIdentity]],
    ]:
        rebound_in_flight: dict[str, _FetchIdentity] = {}
        rebound_waiters: dict[str, dict[str, _FetchIdentity]] = {}
        for worker_network_key, waiters in waiters_by_target.items():
            rebound_for_worker: dict[str, _FetchIdentity] = {}
            for identity in waiters.values():
                if (
                    identity.row_source != "party"
                    or in_flight.get(identity.storage_key) != identity
                    or in_flight[identity.storage_key].operation is not identity.operation
                ):
                    continue
                member = self._state.party_members.get(identity.applicant_id)
                if member is None:
                    continue
                current = _fetch_identity_for_applicant(
                    member,
                    self._state.player.full_name,
                    self._wcl_client.region,
                    metric_preferences,
                    self._wcl_runtime_generation,
                    self._listing_session_generation,
                    row_source="party",
                )
                if current is None:
                    continue
                current_identity, _ = current
                rebound = replace(
                    identity,
                    listing_session_generation=self._listing_session_generation,
                )
                if rebound != current_identity:
                    continue
                rebound_in_flight[rebound.storage_key] = rebound
                rebound_for_worker[rebound.storage_key] = rebound
            if rebound_for_worker:
                # The running worker still emits its original identity. Keep its
                # old network key as the completion route while the waiter values
                # carry the current listing generation used for result validation.
                rebound_waiters[worker_network_key] = rebound_for_worker
        return rebound_in_flight, rebound_waiters

    def on_cleared(self) -> None:
        party_fetches_to_restore = {
            identity.applicant_id
            for identity in self._fetches_in_flight.values()
            if identity.row_source == "party"
        }
        self._listing_session_generation += 1
        old_fetch_waiters = self._fetch_waiters_by_target
        old_detail_waiters = self._raid_boss_fetch_waiters_by_target
        (
            self._fetches_in_flight,
            self._fetch_waiters_by_target,
        ) = self._rebind_unchanged_party_fetch_state(
            self._fetches_in_flight,
            self._fetch_waiters_by_target,
            self._metric_preferences,
        )
        (
            self._raid_boss_fetches_in_flight,
            self._raid_boss_fetch_waiters_by_target,
        ) = self._rebind_unchanged_party_fetch_state(
            self._raid_boss_fetches_in_flight,
            self._raid_boss_fetch_waiters_by_target,
            self._raid_detail_preferences(),
        )
        _retire_unrepresented_operations(old_fetch_waiters, self._fetch_waiters_by_target)
        _retire_unrepresented_operations(
            old_detail_waiters, self._raid_boss_fetch_waiters_by_target
        )
        self._raid_boss_fetch_failures.clear()
        self._clear_role_filter()
        self._refresh_flush_pending = False
        self._refresh_needs_title = False
        self._refresh_needs_show = False
        self._table.setRowCount(0)
        self._row_for_id.clear()
        self._id_by_row = []
        self._row_render_key_by_id.clear()
        self._package_fit_cache_by_raw.clear()
        self._metric_column_widths_dirty = True
        self._hover_by_tab["applicants"] = None
        self._pinned_by_tab["applicants"] = None
        self._keyboard_by_tab["applicants"] = None
        self._pending_removed_applicant_ids.clear()
        if self._active_tab == "applicants":
            self._hover_id = None
            self._pinned_id = None
            self._keyboard_id = None
            self._keyboard_preview_active = False
        self._sync_delegate_and_panel()
        self._update_title()
        if self._state.party_members:
            for applicant_id in party_fetches_to_restore:
                member = self._state.party_members.get(applicant_id)
                if member is not None and member.fetch_status in {"pending", "loading"}:
                    self._launch_fetch(member)
            self._initialize_source_tab()
            self._schedule_overlay_refresh(update_title=True, maybe_show=True)
            return
        # Only hide if there's also no active listing or Party roster. EMPTY
        # arrives transiently when applicants come and go between listing-active
        # periods; hiding on every EMPTY would flicker the window.
        if self._state.listing is None:
            self._last_raid_listing = None
            self._clear_manual_target_key()
            self.show_launcher_only()

    def on_roster_changed(self) -> None:
        for in_flight, discard in (
            (self._fetches_in_flight, self._discard_fetch_by_storage_key),
            (self._raid_boss_fetches_in_flight, self._discard_raid_boss_fetch_by_storage_key),
        ):
            for storage_key, identity in list(in_flight.items()):
                if identity.row_source == "party" and identity.applicant_id not in self._state.party_members:
                    discard(storage_key)
        if not self._last_decode_roster_unavailable:
            self._reconcile_party_raid_context()
        if len(self._state.party_members) <= 1:
            self._party_roster_confirmed = False
            self._cancel_party_reveal()
        elif not self._party_roster_confirmed and not self._state.count():
            # The batch's latest decode flags may describe a different QR
            # than this roster signal. Resolve reveal after the applied step.
            self._schedule_party_load()
        for member in self._state.party_members.values():
            self._retire_inapplicable_fetches(member)
            if (
                member.fetch_status == "pending"
                and not self._restored_roster_pending
                and not self._party_load_pending
            ):
                self._launch_fetch(member)
        if (
            self._manual_target_key is not None
            and not self._can_apply_manual_target_key()
        ):
            self._clear_manual_target_key()
        if len(self._state.party_members) == 0:
            self._last_raid_listing = None
            self._hover_by_tab["party"] = None
            self._pinned_by_tab["party"] = None
            self._keyboard_by_tab["party"] = None
            if self._active_tab == "party":
                self._hover_id = None
                self._pinned_id = None
                self._keyboard_id = None
                self._keyboard_preview_active = False
        if (
            len(self._state.party_members) == 0
            and self._state.count() == 0
            and self._state.listing is None
        ):
            self._clear_manual_target_key()
            self._schedule_overlay_refresh(update_title=True, maybe_show=False)
            self.show_launcher_only()
            return
        if not self.isVisible():
            self._initialize_source_tab()
        self._schedule_overlay_refresh(
            update_title=True,
            maybe_show=self._active_tab == "party" and bool(self._state.party_members),
        )

    def _reconcile_party_raid_context(self) -> bool:
        previous_listing = self._last_raid_listing
        current_roster_is_raid = (
            self._party_roster_is_raid() if self._state.party_members else None
        )
        # Explicit difficulty (including unknown) and a known raid-to-party
        # transition both supersede the remembered raid listing.
        if self._party_raid_difficulty_id() is not None or (
            self._last_authoritative_roster_is_raid is True
            and current_roster_is_raid is False
        ):
            self._last_raid_listing = None
        self._last_authoritative_roster_is_raid = current_roster_is_raid
        return previous_listing is not self._last_raid_listing

    def _cancel_party_reveal(self) -> None:
        self._party_join_pending = False
        self._party_join_waiting_for_applicants = False

    def _observe_live_party_roster(
        self, *, roster_authoritative: bool, applicants_authoritative: bool
    ) -> bool:
        if self._restored_roster_pending or len(self._state.party_members) <= 1:
            return False
        if not self._party_roster_confirmed:
            if not roster_authoritative:
                return False
            self._party_roster_confirmed = True
        elif not (self._party_join_waiting_for_applicants and applicants_authoritative):
            return False
        self._party_join_waiting_for_applicants = False
        if self._source_tab_manually_selected:
            return False
        if self._state.count():
            self._party_join_waiting_for_applicants = not applicants_authoritative
            return False
        self._source_tab_initialized = True
        self._select_tab_state("party")
        self._clear_role_filter()
        self._party_join_pending = True
        return True

    def _schedule_party_load(self) -> None:
        if self._party_load_pending:
            return
        self._party_load_pending = True
        QTimer.singleShot(0, self, self._load_party_after_render)

    def _load_party_after_render(self) -> None:
        self._party_load_pending = False
        if self._closed or self._restored_roster_pending:
            return
        self._flush_overlay_refresh()
        changed = False
        for member in self._state.party_members.values():
            if member.fetch_status == "pending":
                self._launch_fetch(member)
                changed = changed or member.fetch_status not in ("pending", "loading")
        if changed:
            self._schedule_overlay_refresh(update_title=False)

    def note_decode(self, snap: object) -> None:
        """Slot for ScreenshotWatcher.snapshotReceived. Bumps the local last-
        decode timestamp and repaints the freshness chip immediately.
        Arg typed `object` so overlay.py stays Snapshot-import-free; under
        score-prefixed to signal intentional unused.

        Runs on GUI thread (Qt queues cross-thread emits from the watchdog
        Observer thread onto the GUI thread automatically). Read by the timer
        slot also runs on GUI thread — no lock needed for the float field."""
        self._last_decode_time = time.time()
        self._last_decode_failed_time = None
        self._last_decode_failed_path = ""
        self._last_decode_failed_reason = ""
        self._wire_version_rejects = 0
        self._last_decode_lfg_unavailable = bool(
            getattr(snap, "lfg_unavailable", False)
        )
        self._last_decode_applicants_unavailable = (
            self._last_decode_lfg_unavailable
            or bool(getattr(snap, "applicants_unavailable", False))
        )
        self._last_decode_roster_unavailable = bool(
            getattr(snap, "roster_unavailable", False)
        )
        version = getattr(snap, "version", None)
        self._addon_version_warning = addon_version_warning(
            getattr(version, "addon_version", None)
        )
        self._tab_bar.set_applicant_count_stale(
            self._last_decode_applicants_unavailable
        )
        self._tab_bar.set_party_count_stale(self._last_decode_roster_unavailable)
        self._refresh_health_label()
        # A fresh snapshot is live evidence: refresh the foreground/quota
        # cadence so visibility and status chips track it.
        self._update_foreground_polling()
        self._update_quota_polling()

    def note_snapshot_applied(self, snap: object) -> None:
        """Reconcile Party context and provisional rows after a snapshot step.

        StateMachine intentionally emits no row signals for identical snapshots.
        This step's authority can differ from the latest decoded QR in a batch.
        """
        activity = getattr(self, "usage_activity", None)
        if isinstance(activity, UsageActivity):
            activity.snapshot_applied(snap)
            self._record_usage_rows()
        restored_pending = self.restored_snapshot_pending()
        terminal_clear = bool(getattr(snap, "terminal_clear", False))
        listing_authoritative = terminal_clear or not bool(
            getattr(snap, "lfg_unavailable", False)
        )
        applicants_authoritative = terminal_clear or not (
            bool(getattr(snap, "lfg_unavailable", False))
            or bool(getattr(snap, "applicants_unavailable", False))
        )
        roster_authoritative = terminal_clear or not bool(
            getattr(snap, "roster_unavailable", False)
        )
        reconcile_applicants = (
            self._restored_applicants_pending
            and applicants_authoritative
            and not terminal_clear
        )
        reconcile_roster = (
            self._restored_roster_pending
            and roster_authoritative
            and not terminal_clear
        )

        if listing_authoritative:
            self._restored_listing_pending = False
        if applicants_authoritative:
            self._restored_applicants_pending = False
        if roster_authoritative:
            self._restored_roster_pending = False

        raid_context_changed = roster_authoritative and self._reconcile_party_raid_context()
        if reconcile_applicants:
            for applicant in self._state.applicants.values():
                if applicant.fetch_status == "pending":
                    self._launch_fetch(applicant)
        reveal_party = not terminal_clear and self._observe_live_party_roster(
            roster_authoritative=roster_authoritative,
            applicants_authoritative=applicants_authoritative,
        )
        if reveal_party:
            self._schedule_party_load()
        elif reconcile_roster and not self._party_load_pending:
            for member in self._state.party_members.values():
                if member.fetch_status == "pending":
                    self._launch_fetch(member)

        if reconcile_applicants or reconcile_roster or reveal_party or raid_context_changed:
            self._schedule_overlay_refresh(update_title=raid_context_changed, maybe_show=True)
        if not restored_pending:
            return
        if not self.restored_snapshot_pending():
            self._restored_snapshot_saved_at = None
            self._restored_snapshot_deadline = None
        self._refresh_health_label()
        self._update_foreground_polling()
        self._update_quota_polling()

    def note_restored_snapshot(
        self,
        _snap: object,
        saved_at: float,
        grace_seconds: float,
    ) -> None:
        """Mark a persisted snapshot as provisional until a fresh QR arrives."""
        now = time.time()
        self._restored_listing_pending = True
        self._restored_applicants_pending = True
        self._restored_roster_pending = True
        self._restored_snapshot_saved_at = saved_at
        self._restored_snapshot_deadline = now + max(0.0, grace_seconds)
        self._last_decode_time = None
        self._last_decode_failed_time = None
        self._last_decode_failed_path = ""
        self._last_decode_failed_reason = ""
        self._last_decode_lfg_unavailable = False
        self._last_decode_applicants_unavailable = False
        self._last_decode_roster_unavailable = False
        self._tab_bar.set_applicant_count_stale(False)
        self._tab_bar.set_party_count_stale(False)
        self._refresh_health_label()

    def restored_snapshot_pending(self) -> bool:
        return (
            self._restored_listing_pending
            or self._restored_applicants_pending
            or self._restored_roster_pending
        )

    def restored_snapshot_pending_surfaces(self) -> tuple[bool, bool]:
        return self._restored_applicants_pending, self._restored_roster_pending

    def restored_snapshot_listing_pending(self) -> bool:
        return self._restored_listing_pending

    def note_restored_snapshot_expired(self) -> None:
        self._restored_listing_pending = False
        self._restored_applicants_pending = False
        self._restored_roster_pending = False
        self._restored_snapshot_saved_at = None
        self._restored_snapshot_deadline = None
        self._refresh_health_label()

    def note_decode_failed(self, path: str, reason: str) -> None:
        """Slot for ScreenshotWatcher.decodeFailed. Keeps marker-bearing QR
        parse failures visible in the status row until the next good decode."""
        self._last_decode_failed_time = time.time()
        self._last_decode_failed_path = path
        self._last_decode_failed_reason = reason
        if is_wire_version_reject_reason(reason):
            self._wire_version_rejects += 1
        self._refresh_health_label()

    def note_screenshot_cleanup_status(self, message: str) -> None:
        self._screenshot_cleanup_warning = message
        self._refresh_health_label()

    def set_update_available(self, latest_version: str | None) -> None:
        """Mirror the tray/settings update badge onto the health indicator."""
        self._pending_app_update_version = latest_version
        self._refresh_health_label()

    def set_update_progress(self, progress: UpdateProgress | None) -> None:
        """Track installer-handoff progress for the health chip.

        Installing phase shows "Installing… N%" (spinner text when the total
        is unknown); any other phase or None clears back to the update hint.
        """
        if progress is not None and progress.phase == "installing":
            self._install_in_progress = True
            total = progress.total_bytes
            self._install_percent = (
                min(100, progress.downloaded_bytes * 100 // total)
                if total
                else None
            )
        else:
            self._install_in_progress = False
            self._install_percent = None
        self._refresh_health_label()

    def _reflow_status_row(self, window_width: int) -> None:
        """Keep all three status chips readable at the supported 300px width."""
        compact = window_width < STATUS_ROW_SINGLE_LINE_MIN_WIDTH
        if self._status_row_compact is compact:
            return
        self._status_row_compact = compact
        widgets = (
            self._status_label,
            self._auth_label,
            self._health_label,
            self._size_grip,
        )
        for widget in widgets:
            self._status_layout.removeWidget(widget)
        for column in range(5):
            self._status_layout.setColumnStretch(column, 0)
        if compact:
            self._status_layout.addWidget(self._status_label, 0, 0)
            self._status_layout.addWidget(self._health_label, 0, 2)
            self._status_layout.addWidget(self._auth_label, 1, 0)
            self._status_layout.addWidget(
                self._size_grip,
                1,
                2,
                alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
            )
            self._status_layout.setColumnStretch(1, 1)
        else:
            self._status_layout.addWidget(self._status_label, 0, 0)
            self._status_layout.addWidget(self._auth_label, 0, 1)
            self._status_layout.addWidget(self._health_label, 0, 3)
            self._status_layout.addWidget(
                self._size_grip,
                0,
                4,
                alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
            )
            self._status_layout.setColumnStretch(2, 1)
        self._status_layout.invalidate()
        self._status_row.updateGeometry()

    def _refresh_status_row(self) -> None:
        """One-shot update of all bottom-row labels. Driven by _quota_timer
        at 1Hz. Quota refresh is idempotent (just reads last_quota snapshot);
        health refresh advances the "Xs ago" counter."""
        self._refresh_quota_label()
        self._refresh_auth_label()
        self._refresh_health_label()

    def _set_status_chip_text(
        self, label: QLabel, text: str, tooltip: str, accessible: str
    ) -> None:
        """Write a status chip only when (text, tooltip, accessible) changed.

        L9: the quota/health/auth chips refresh on every flush and timer
        tick; Qt relayouts and fires accessibility updates on each write,
        so steady-state identical writes are skipped."""
        key = id(label)
        value = (text, tooltip, accessible)
        if self._status_chip_cache.get(key) == value:
            return
        self._status_chip_cache[key] = value
        if label.text() != text:
            label.setText(text)
        if label.toolTip() != tooltip:
            label.setToolTip(tooltip)
        if label.accessibleDescription() != accessible:
            label.setAccessibleDescription(accessible)

    @staticmethod
    def _set_status_chip_state(label: QLabel, state: str) -> None:
        """Apply a semantic QSS state and force Qt to re-evaluate selectors."""
        if label.property("statusState") == state:
            return
        label.setProperty("statusState", state)
        style = label.style()
        if style is not None:
            style.unpolish(label)
            style.polish(label)
        label.update()

    def _refresh_health_label(self) -> None:
        """Thin controller: gather pipeline state, delegate the chip decision
        to overlay_health.health_chip_state, write the resulting chip."""
        chip = _overlay_health.health_chip_state(
            restored_pending=self.restored_snapshot_pending(),
            restored_saved_at=self._restored_snapshot_saved_at,
            restored_deadline=self._restored_snapshot_deadline,
            wire_rejects=self._wire_version_rejects,
            wire_reject_threshold=WIRE_VERSION_REJECT_THRESHOLD,
            wire_reject_message=WIRE_VERSION_REJECT_MESSAGE,
            wire_reject_active=is_wire_version_reject_reason(
                self._last_decode_failed_reason
            ),
            failed_at=self._last_decode_failed_time,
            last_decode_time=self._last_decode_time,
            failed_path=self._last_decode_failed_path,
            failed_reason=self._last_decode_failed_reason,
            addon_warning=self._addon_version_warning,
            app_update_version=self._pending_app_update_version,
            applicants_unavailable=self._last_decode_applicants_unavailable,
            roster_unavailable=self._last_decode_roster_unavailable,
            lfg_unavailable=self._last_decode_lfg_unavailable,
            now=time.time(),
            install_in_progress=self._install_in_progress,
            install_percent=self._install_percent,
        )
        cleanup_warning = getattr(self, "_screenshot_cleanup_warning", "")
        if cleanup_warning:
            chip = _overlay_health.HealthChipState(
                text="Cleanup" if chip.chip_state == "neutral" else chip.text,
                chip_state="warning" if chip.chip_state == "neutral" else chip.chip_state,
                tooltip=f"{chip.tooltip}\n\n{cleanup_warning}",
                accessible=f"{chip.accessible}. {cleanup_warning}",
            )
        self._set_status_chip_text(
            self._health_label, chip.text, chip.tooltip, chip.accessible
        )
        self._set_status_chip_state(self._health_label, chip.chip_state)

    def _refresh_auth_label(self) -> None:
        status = getattr(self._wcl_client, "connection_status", None)
        chip = _overlay_health.auth_chip_state(status)
        self._set_status_chip_text(self._auth_label, chip.text, chip.detail, chip.detail)
        self._set_status_chip_state(self._auth_label, chip.chip_state)

    def _refresh_quota_label(self) -> None:
        """Pull the latest quota snapshot into the compact quota chip.

        The visible chip shows utilization percentage so it remains readable at
        the supported 300px width and across larger paid-tier limits. Exact
        spent/limit/reset details stay in tooltip/accessibility text. Before the
        first quota-bearing response, queued/running fetches remain visible.

        Visual urgency: turns yellow at 70% spent, red at 90%."""
        q = getattr(self._wcl_client, "last_quota", None)
        if q is None:
            in_flight = len(self._fetches_in_flight) + len(
                self._raid_boss_fetches_in_flight
            )
            if in_flight > 0:
                suffix = "request" if in_flight == 1 else "requests"
                detail = (
                    f"{in_flight} Warcraft Logs {suffix} in progress; quota "
                    "will appear after the first response."
                )
                self._set_status_chip_text(
                    self._status_label, f"WCL {in_flight} active", detail, detail
                )
                self._set_status_chip_state(self._status_label, "active")
            else:
                detail = "No Warcraft Logs quota data yet; no requests are active."
                self._set_status_chip_text(
                    self._status_label, "WCL —/—", detail, detail
                )
                self._set_status_chip_state(self._status_label, "neutral")
            return
        spent = int(round(q.points_spent))
        limit = int(round(q.limit_per_hour))
        remaining = self._wcl_client.quota_reset_remaining_seconds()
        if remaining is None:
            remaining = q.reset_in_seconds
        reset_min = int(remaining / 60) if remaining > 0 else 0
        ratio = q.points_spent / q.limit_per_hour if q.limit_per_hour > 0 else 0
        # Floor the display so it cannot advertise the next urgency threshold
        # before the exact ratio has actually crossed it.
        percent = int(max(0.0, ratio) * 100) if q.limit_per_hour > 0 else None
        reset_detail = f"resets in {reset_min}m" if reset_min > 0 else "resetting now"
        detail = f"Warcraft Logs quota: {spent} of {limit} points used; {reset_detail}."
        self._set_status_chip_text(
            self._status_label,
            f"WCL {percent}%" if percent is not None else "WCL —%",
            detail,
            detail,
        )
        # Color escalation
        if ratio >= 0.9:
            self._set_status_chip_state(self._status_label, "critical")
        elif ratio >= 0.7:
            self._set_status_chip_state(self._status_label, "warning")
        else:
            self._set_status_chip_state(self._status_label, "neutral")

    def _retryable_wcl_error_rows(self) -> list[Applicant]:
        return [
            applicant
            for applicant in self._fetch_rows()
            if applicant.fetch_status == "error"
            and applicant.wcl_error_kind in _RETRYABLE_WCL_ERROR_KINDS
        ]

    def _schedule_wcl_retry(self, delay_ms: int | None = None) -> None:
        if self._closed:
            return
        if not self._metric_preferences.any_enabled:
            return
        if self._wcl_retry_timer.isActive():
            return
        if not self._retryable_wcl_error_rows():
            return
        if delay_ms is None:
            remaining = self._wcl_client.retry_block_remaining_seconds()
            delay_ms = max(
                WCL_RETRY_CUSHION_MS,
                int(remaining * 1000) + WCL_RETRY_CUSHION_MS,
            )
        self._wcl_retry_timer.start(delay_ms)

    def _retry_failed_wcl_fetches(self) -> int:
        if self._closed:
            return 0
        if not self._metric_preferences.any_enabled:
            return 0
        remaining = self._wcl_client.retry_block_remaining_seconds()
        if remaining > 0:
            self._schedule_wcl_retry(int(remaining * 1000) + WCL_RETRY_CUSHION_MS)
            return 0
        launched = 0
        for applicant in self._retryable_wcl_error_rows():
            if launched >= MAX_WCL_RETRY_BATCH:
                break
            current_identity = self._current_fetch_identity_for(applicant)
            if current_identity is not None and self._is_fetch_in_flight_for(
                current_identity
            ):
                continue
            applicant.clear_wcl_data()
            self._launch_fetch(applicant)
            launched += 1
        if launched:
            self._refresh_table()
            self._update_title()
        if any(
            not (
                (identity := self._current_fetch_identity_for(applicant)) is not None
                and self._is_fetch_in_flight_for(identity)
            )
            for applicant in self._retryable_wcl_error_rows()
        ):
            self._schedule_wcl_retry(WCL_RETRY_BATCH_DELAY_MS)
        return launched

    def _manual_wcl_retry_available(self, applicant: Applicant) -> bool:
        if not self._metric_preferences.any_enabled:
            return False
        if (
            applicant.fetch_status != "error"
            or applicant.wcl_error_kind not in _MANUAL_WCL_RETRY_ERROR_KINDS
        ):
            return False
        identity = self._current_fetch_identity_for(applicant)
        return identity is not None and not self._is_fetch_in_flight_for(identity)

    def _retry_visible_wcl_error(self) -> None:
        visible_id = self._resolve_visible_id()
        if visible_id is None:
            return
        applicant = self._active_row_map().get(visible_id)
        if applicant is None:
            return
        if self._manual_wcl_retry_available(applicant):
            applicant.clear_wcl_data()
            self._launch_fetch(applicant)
            self._schedule_overlay_refresh(update_title=False)
            return
        resolved = self._current_raid_boss_fetch_for(applicant)
        if resolved is None:
            return
        identity, _charname = resolved
        if self._is_fetch_in_flight_for_raid_details(identity):
            self._sync_delegate_and_panel()
            return
        if self._raid_boss_manual_retry_available(identity):
            self._raid_boss_fetch_failures.pop(
                _raid_boss_fetch_failure_key(identity), None
            )
        elif self._raid_boss_fetch_failure_state(identity) is not None:
            return
        self._launch_raid_boss_fetch_if_needed(applicant)
        self._sync_delegate_and_panel()

    # ─── hover/pin panel orchestration ─────

    def _active_row_map(self) -> Mapping[str, Applicant]:
        if self._active_tab == "party":
            return self._state.party_members
        return self._state.applicants

    def _effective_listing(self) -> Listing | None:
        if self._active_tab == "party" and self._party_roster_is_raid():
            difficulty = self._party_raid_difficulty_id()
            if difficulty is not None:
                return Listing(
                    activity_id=0,
                    dungeon_name="Raid",
                    listing_name="",
                    comment="",
                    category_id=3,
                    difficulty_id=difficulty,
                )
            # Older addons did not send the group's selected difficulty.
            if detect_listing_context(self._state.listing) == CONTEXT_RAID:
                return self._state.listing
            return self._last_raid_listing
        listing = self._state.listing
        if self._can_apply_manual_target_key():
            if listing is not None:
                if self._manual_target_key is not None:
                    return replace(listing, key_level=self._manual_target_key)
                # The addon resolves any compatible keystone fallback in the
                # listing itself. A separate leader key only targets a party.
                return listing
            target_key = self._manual_target_key or self._leader_target_key()
            if target_key > 0:
                return self._synthetic_mplus_listing(target_key)
        if listing is None and self._state.party_members:
            return self._last_raid_listing
        return listing

    def _sync_target_key_control(self) -> None:
        show_key_control = self._can_apply_manual_target_key()
        self._tab_bar.set_target_key_visible(show_key_control)
        if not show_key_control:
            self._tab_bar.set_target_key(0)
            return
        listing = self._effective_listing()
        self._tab_bar.set_target_key(listing.key_level if listing is not None else 0)

    def _resolve_visible_id(self) -> str | None:
        """Resolve which row should feed the info panel.

        Hover wins over active keyboard preview, which wins over pin. Every
        state is identity-keyed and must reference a currently visible row.
        Without an explicit interaction, preview the first visible row so the
        fixed-height info panel is never an empty spacer while rows exist.
        """
        rows = self._active_row_map()
        if (
            self._hover_id
            and self._hover_id in rows
            and self._is_row_visible_for_applicant(self._hover_id)
        ):
            return self._hover_id
        if (
            self._keyboard_preview_active
            and self._keyboard_id
            and self._keyboard_id in rows
            and self._is_row_visible_for_applicant(self._keyboard_id)
        ):
            return self._keyboard_id
        if (
            self._pinned_id
            and self._pinned_id in rows
            and self._is_row_visible_for_applicant(self._pinned_id)
        ):
            return self._pinned_id
        return self._first_visible_row_id(rows)

    def _first_visible_row_id(self, rows: Mapping[str, Applicant]) -> str | None:
        for applicant_id in self._id_by_row:
            if applicant_id in rows and self._is_row_visible_for_applicant(
                applicant_id
            ):
                return applicant_id
        return None

    def _is_row_visible_for_applicant(self, applicant_id: str) -> bool:
        row = self._row_for_id.get(applicant_id)
        return row is not None and not self._table.isRowHidden(row)

    def _refresh_panel(self) -> None:
        """Push current visible applicant into the panel, OR show the
        placeholder when nothing is hovered/pinned. Centralized — called from
        _sync_delegate_and_panel only, never independently, so delegate cache
        and panel content can never desync.

        Panel is always-visible (fixed-height layout, no oscillation/jolt on
        hover transitions). Visibility toggle removed; only content swaps
        between the dim placeholder and an applicant's scout card."""
        visible_id = self._resolve_visible_id()
        if visible_id is None:
            render_key = ("placeholder",)
            if self._panel_render_key == render_key:
                return
            self._panel.setPlaceholder()
            self._panel_render_key = render_key
            return
        applicant = self._active_row_map().get(visible_id)
        if applicant is None:
            render_key = ("placeholder",)
            if self._panel_render_key == render_key:
                return
            self._panel.setPlaceholder()
            self._panel_render_key = render_key
            return
        raw_aid, _ = _split_composite(applicant.applicant_id)
        listing = self._effective_listing()
        package = (
            self._package_fit_by_raw.get(raw_aid)
            if self._active_tab == "applicants"
            else None
        )
        raid_detail_status = self._raid_detail_status_for(applicant)
        wcl_retry_available = self._manual_wcl_retry_available(applicant)
        selection_source = (
            "hover"
            if visible_id == self._hover_id
            else "keyboard"
            if self._keyboard_preview_active and visible_id == self._keyboard_id
            else "pinned"
            if visible_id == self._pinned_id
            else "fallback"
        )
        render_key = (
            selection_source,
            self._active_tab,
            visible_id,
            self._refresh_render_keys.applicant(applicant)
            if self._refresh_render_keys is not None
            else _overlay_rows.rendered_applicant_key(applicant),
            self._refresh_render_keys.listing()
            if self._refresh_render_keys is not None
            else _listing_render_key(listing),
            self._refresh_render_keys.package(package)
            if self._refresh_render_keys is not None
            else _freeze_render_value(package),
            visible_id == self._pinned_id,
            _freeze_render_value(raid_detail_status),
            _freeze_render_value(applicant.raid_boss_parses),
            wcl_retry_available,
            self._metric_preferences.cache_key(),
        )
        if self._panel_render_key == render_key:
            return
        if getattr(self, "_panel_scroll_identity", None) != visible_id:
            self._panel_scroll_identity = visible_id
            scrollbar = self._panel_scroll.verticalScrollBar()
            if scrollbar is not None:
                scrollbar.setValue(0)
        self._panel.setApplicantData(
            applicant,
            listing,
            package,
            fit=(
                self._candidate_fits_for_sync.get(visible_id)
                if self._candidate_fits_for_sync is not None
                else None
            ),
            pinned=visible_id == self._pinned_id,
            raid_detail_status=raid_detail_status[0] if raid_detail_status else "",
            raid_detail_status_error=raid_detail_status[1]
            if raid_detail_status
            else False,
            raid_detail_retry_available=raid_detail_status[2]
            if raid_detail_status
            else False,
            wcl_retry_available=wcl_retry_available,
        )
        self._panel_render_key = render_key

    def _apply_panel_height_above_table(self, *, allow_window_resize: bool = True) -> None:
        if not self.isVisible() or getattr(self, "_adjusting_panel_geometry", False):
            return
        self._adjusting_panel_geometry = True
        updates_enabled = self.updatesEnabled()
        if updates_enabled:
            self.setUpdatesEnabled(False)
        try:
            requested_height = self._panel.target_height()
            target_height = max(requested_height, self._panel_reserved_height)
            self._panel_reserved_height = target_height
            if (
                allow_window_resize
                and target_height == self._panel_anchor_target_height
                and self._panel.height() == target_height
            ):
                # Steady-state hover: same card height as the current anchor
                # with the panel already sized. Skips the O(rows) rowHeight
                # scan, setFixedHeight, and root-layout activation — the
                # ~5ms hover cost. Reservation bookkeeping above already ran
                # so a later taller card still grows. Resize-driven calls
                # (allow_window_resize=False) always run: the viewport below
                # must follow the new window height.
                return
            natural_changed = self._panel.minimumHeight() != target_height
            if natural_changed:
                self._panel.setFixedHeight(target_height)
            if (
                not allow_window_resize
                and self._panel_anchor_target_height != INFO_PANEL_MIN_HEIGHT
            ):
                # After initial expansion, a manual width/height change accepts
                # the new wrapping height without growing the user's window.
                self._panel_anchor_target_height = target_height

            central = self.centralWidget()
            root_layout = central.layout() if central is not None else None
            if root_layout is None:
                return
            fixed_height = sum(
                widget.height()
                for index in range(root_layout.count())
                if (item := root_layout.itemAt(index)) is not None
                and (widget := item.widget()) is not None
                and widget not in (self._panel_scroll, self._table)
                and not widget.isHidden()
            )
            header = self._table.horizontalHeader()
            header_height = header.height() if header is not None else 28
            visible_heights = [
                self._table.rowHeight(row) for row in range(self._table.rowCount())
                if not self._table.isRowHidden(row)
            ]
            first_height = visible_heights[0] if visible_heights else APPLICANT_ROW_HEIGHT
            second_height = visible_heights[1] if len(visible_heights) > 1 else APPLICANT_ROW_HEIGHT
            one_row = header_height + first_height + 2
            self._table.setMinimumHeight(one_row)
            table_reserve = header_height + first_height + second_height + 2
            screen = self.screen()
            available = screen.availableGeometry() if screen is not None else self.geometry()

            # Preserve the table anchor when the card grows, within the screen.
            # A manual height resize only changes the scroll viewport below.
            if (
                target_height != self._panel_anchor_target_height
                and allow_window_resize
                and not getattr(self, "_handling_resize", False)
            ):
                geom = self.geometry()
                base_y = geom.y() + self._panel_anchor_y_offset
                base_height = max(self.minimumHeight(), geom.height() - self._panel_anchor_extra_height)
                screen_card_budget = max(0, available.height() - fixed_height - table_reserve)
                visible_target = min(target_height, screen_card_budget)
                new_extra = max(0, visible_target - INFO_PANEL_MIN_HEIGHT)
                new_y = max(available.top(), base_y - new_extra)
                new_height = min(base_height + new_extra, available.bottom() - new_y + 1)
                new_height = max(self.minimumHeight(), new_height)
                self._panel_anchor_extra_height = max(0, new_height - base_height)
                self._panel_anchor_y_offset = max(0, base_y - new_y)
                # Viewport-only resize callbacks must not consume a pending
                # card expansion before show/content layout applies it.
                self._panel_anchor_target_height = target_height
                if (new_y, new_height) != (geom.y(), geom.height()):
                    self._set_geometry_without_persist(geom.x(), new_y, geom.width(), new_height)

            # At the smallest supported height keep at least one actionable row.
            reserve = table_reserve if self.height() - fixed_height - table_reserve >= 48 else one_row
            card_budget = max(0, self.height() - fixed_height - reserve)
            viewport_height = min(target_height, card_budget)
            if self._panel_scroll.height() != viewport_height:
                self._panel_scroll.setFixedHeight(viewport_height)
            # Finish the deferred Qt layout while painting is still suspended.
            # Otherwise the resized card can briefly cover the old table bounds.
            root_layout.activate()
            self._sync_metric_stretch_mode()
        finally:
            self._adjusting_panel_geometry = False
            if updates_enabled:
                self.setUpdatesEnabled(True)
                self.update()

    def _update_table_interaction_rows(self, rows: set[int]) -> None:
        if not rows:
            return
        viewport = self._table.viewport()
        model = self._table.model()
        if viewport is None or model is None:
            return
        for row in rows:
            if row < 0 or row >= self._table.rowCount():
                continue
            top_rect = self._table.visualRect(model.index(row, 0))
            if not top_rect.isValid():
                continue
            viewport.update(
                QRect(0, top_rect.top(), viewport.width(), top_rect.height())
            )

    def _set_geometry_without_persist(self, x: int, y: int, w: int, h: int) -> None:
        self._suppress_geometry_persist = True
        try:
            self.setGeometry(x, y, w, h)
        finally:
            self._suppress_geometry_persist = False

    def _clamp_runtime_geometry(self) -> None:
        self._geometry_clamp_pending = False
        self._sync_window_width_limit()
        geometry = self.geometry()
        clamped = _clamp_geometry_to_screen(
            geometry.x(),
            geometry.y(),
            geometry.width(),
            geometry.height(),
            preserve_grabbable_geometry=True,
            grabbable_height_px=self._title_bar.height(),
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
        if self._geometry_clamp_pending:
            return
        self._geometry_clamp_pending = True
        QTimer.singleShot(0, self._clamp_runtime_geometry)

    def _sync_window_width_limit(self, *, follow_content: bool = False) -> None:
        """Bound native resizing as well as restored geometry, in Qt logical pixels."""
        if self._syncing_width_limit:
            return
        self._syncing_width_limit = True
        try:
            handle = self.windowHandle()
            if handle is not None and handle is not self._width_limit_handle:
                if self._width_limit_handle is not None:
                    try:
                        self._width_limit_handle.screenChanged.disconnect(self._on_screen_topology_changed)
                    except (TypeError, RuntimeError):
                        pass  # The previous native window may already be destroyed.
                handle.screenChanged.connect(self._on_screen_topology_changed)
                self._width_limit_handle = handle
            screen = self.screen()
            if screen is not self._width_limit_screen:
                if self._width_limit_screen is not None:
                    try:
                        self._width_limit_screen.availableGeometryChanged.disconnect(self._on_screen_topology_changed)
                    except (TypeError, RuntimeError):
                        pass  # A removed monitor's Qt object may already be destroyed.
                if screen is not None:
                    screen.availableGeometryChanged.connect(self._on_screen_topology_changed)
                self._width_limit_screen = screen
            available_width = screen.availableGeometry().width() if screen is not None else self._content_width_limit
            self._apply_metric_minimum_width()
            limit = min(self._content_width_limit, max(USER_MIN_WINDOW_WIDTH, available_width))
            if self.maximumWidth() != limit:
                was_at_limit = self.width() >= self.maximumWidth()
                suppressed = self._suppress_geometry_persist
                self._suppress_geometry_persist = True
                try:
                    # Qt can resize synchronously here, midway through a row
                    # refresh. Preserve hover identity until that batch finishes.
                    self.setMaximumWidth(limit)
                    # Follow content at the ceiling, preserving manually narrowed sizes.
                    if follow_content and was_at_limit and self.width() < limit:
                        self.resize(limit, self.height())
                finally:
                    self._suppress_geometry_persist = suppressed
            self._sync_metric_stretch_mode()
        finally:
            self._syncing_width_limit = False

    def _sync_delegate_and_panel(self) -> None:
        """Single bookkeeping point for (delegate hover/pin row caches →
        viewport repaint → panel content). Called from EVERY mutation site
        (cell entered/clicked/closed, leave, scroll, resize, fetch-done,
        applicant removed, on_cleared, etc). Avoids drift if any of the
        three pieces (hover, pin, panel) get out of sync."""
        hover_row = self._row_for_id.get(self._hover_id, -1) if self._hover_id else -1
        pinned_row = (
            self._row_for_id.get(self._pinned_id, -1) if self._pinned_id else -1
        )
        keyboard_row = (
            self._row_for_id.get(self._keyboard_id, -1)
            if self._keyboard_preview_active and self._keyboard_id
            else -1
        )
        changed_rows = self._delegate.set_rows(hover_row, pinned_row, keyboard_row)
        self._sync_row_accessible_descriptions()
        updates_enabled = self.updatesEnabled()
        batch_updates = updates_enabled and self.isVisible()
        if batch_updates:
            self.setUpdatesEnabled(False)
        try:
            self._refresh_panel()
            self._apply_panel_height_above_table()
        finally:
            if batch_updates:
                self.setUpdatesEnabled(True)
            self._update_table_interaction_rows(changed_rows)
            if batch_updates:
                self.update()
        self._record_usage_rows()

    def _record_usage_rows(self) -> None:
        activity = getattr(self, "usage_activity", None)
        if isinstance(activity, UsageActivity):
            rows = self._active_row_map()
            activity.rows_rendered(
                (rows[key] for index, key in enumerate(self._id_by_row)
                 if key in rows and not self._table.isRowHidden(index)),
                visible=self.isVisible() and not self.restored_snapshot_pending(),
                surface=self._active_tab,
            )

    def _reset_panel_height_reservation(self) -> None:
        self._panel_reserved_height = INFO_PANEL_PREFERRED_HEIGHT
        self._metric_legend.setMinimumHeight(0)

    def _on_cell_entered(self, row: int, _col: int) -> None:
        # Bounds check guards against (a) ever-zero state during init,
        # (b) any conceivable race between setRowCount and _id_by_row rebuild.
        if not (0 <= row < len(self._id_by_row)):
            return
        new_id = self._id_by_row[row]
        keyboard_was_active = self._keyboard_preview_active
        self._keyboard_preview_active = False
        if new_id == self._hover_id and not keyboard_was_active:
            return  # de-dup same-row entries
        self._hover_id = new_id
        self._hover_by_tab[self._active_tab] = new_id
        # Coalesce the heavy delegate+panel+geometry sync: a hover sweep
        # crosses many cells per frame but only the last identity matters.
        self._request_hover_sync()

    def _request_hover_sync(self) -> None:
        if self._hover_sync_pending:
            return
        self._hover_sync_pending = True
        QTimer.singleShot(0, self._flush_hover_sync)

    def _flush_hover_sync(self) -> None:
        self._hover_sync_pending = False
        if self._closed:
            return
        self._sync_delegate_and_panel()

    def _sync_interaction_stripe_now(self) -> None:
        """Apply delegate hover/pin/keyboard rows + viewport repaint only.

        Instant feedback path for clicks: the stripe must move on mousedown
        even though panel content and geometry follow on the next tick."""
        hover_row = self._row_for_id.get(self._hover_id, -1) if self._hover_id else -1
        pinned_row = (
            self._row_for_id.get(self._pinned_id, -1) if self._pinned_id else -1
        )
        keyboard_row = (
            self._row_for_id.get(self._keyboard_id, -1)
            if self._keyboard_preview_active and self._keyboard_id
            else -1
        )
        changed_rows = self._delegate.set_rows(hover_row, pinned_row, keyboard_row)
        self._sync_row_accessible_descriptions()
        self._update_table_interaction_rows(changed_rows)

    def _request_pin_sync(self) -> None:
        if self._pin_sync_pending:
            return
        self._pin_sync_pending = True
        QTimer.singleShot(0, self._flush_pin_sync)

    def _flush_pin_sync(self) -> None:
        self._pin_sync_pending = False
        if self._closed:
            return
        self._sync_delegate_and_panel()

    def _on_cell_clicked(self, row: int, _col: int) -> None:
        # cellClicked is left-button-only by Qt convention. REPLACE pin every
        # click — never toggle. The info-panel close button is the only un-pin path
        # (avoids "click pinned row to confirm" surprising the user with
        # silent un-pin).
        if not (0 <= row < len(self._id_by_row)):
            return
        applicant_id = self._id_by_row[row]
        self._keyboard_preview_active = False
        self._hover_id = applicant_id
        self._hover_by_tab[self._active_tab] = applicant_id
        self._pin_applicant_id(applicant_id)

    def _pin_applicant_id(self, applicant_id: str) -> None:
        if not self._is_row_visible_for_applicant(applicant_id):
            return
        self._pinned_id = applicant_id
        self._pinned_by_tab[self._active_tab] = self._pinned_id
        # Stripe now (cheap, synchronous), panel + geometry on next tick.
        self._sync_interaction_stripe_now()
        self._request_pin_sync()

    def _on_table_keyboard_navigated(self, row: int) -> None:
        if not (0 <= row < len(self._id_by_row)) or self._table.isRowHidden(row):
            return
        applicant_id = self._id_by_row[row]
        self._keyboard_id = applicant_id
        self._keyboard_by_tab[self._active_tab] = applicant_id
        self._keyboard_preview_active = True
        self._hover_id = None
        self._hover_by_tab[self._active_tab] = None
        self._sync_delegate_and_panel()

    def _on_table_row_activated(self, row: int) -> None:
        if not (0 <= row < len(self._id_by_row)) or self._table.isRowHidden(row):
            return
        self._on_table_keyboard_navigated(row)
        self._pin_applicant_id(self._id_by_row[row])

    def _clear_transient_interaction_preview(self) -> None:
        changed = self._hover_id is not None or self._keyboard_preview_active
        self._hover_id = None
        self._hover_by_tab[self._active_tab] = None
        self._keyboard_preview_active = False
        had_extra_reservation = (
            self._panel_reserved_height > INFO_PANEL_PREFERRED_HEIGHT
        )
        self._reset_panel_height_reservation()
        if changed or had_extra_reservation:
            self._sync_delegate_and_panel()

    def _clear_pin(self) -> None:
        if (
            self._pinned_id is None
            and self._pinned_by_tab.get(self._active_tab) is None
        ):
            return
        self._pinned_id = None
        self._pinned_by_tab[self._active_tab] = None
        self._reset_panel_height_reservation()
        self._sync_delegate_and_panel()

    def _update_table_accessibility_context(self) -> None:
        if self._active_tab == "party":
            self._table.setAccessibleName("Party members table")
        else:
            self._table.setAccessibleName("Applicant applications table")

    def _sync_table_current_id(self) -> None:
        # WHY: Qt scrolls to a changed current row. Once mouse interaction has
        # replaced keyboard preview, background sorting must not pull the view
        # back to the remembered keyboard candidate.
        scroll_positions = (
            [
                (bar, bar.value())
                for bar in (
                    self._table.verticalScrollBar(),
                    self._table.horizontalScrollBar(),
                )
                if bar is not None
            ]
            if not self._keyboard_preview_active
            else []
        )
        row = self._row_for_id.get(self._keyboard_id, -1) if self._keyboard_id else -1
        if row >= 0 and not self._table.isRowHidden(row):
            self._table.setCurrentCell(row, COL_NAME)
        else:
            self._table.clearSelection()
            self._table.setCurrentCell(-1, -1)
        for bar, position in scroll_positions:
            bar.setValue(position)

    def _reconcile_keyboard_current(
        self, previous_id: str | None, previous_row: int | None
    ) -> None:
        if previous_id and self._is_row_visible_for_applicant(previous_id):
            self._keyboard_id = previous_id
        elif previous_id is not None:
            visible = [
                (row, applicant_id)
                for row, applicant_id in enumerate(self._id_by_row)
                if not self._table.isRowHidden(row)
            ]
            if visible:
                anchor = previous_row if previous_row is not None else visible[0][0]
                self._keyboard_id = min(
                    visible, key=lambda item: (abs(item[0] - anchor), item[0])
                )[1]
            else:
                self._keyboard_id = None
                self._keyboard_preview_active = False
        self._keyboard_by_tab[self._active_tab] = self._keyboard_id
        self._sync_table_current_id()

    def _on_panel_detail_changed(self) -> None:
        self._panel_render_key = None
        self._reset_panel_height_reservation()
        self._sync_delegate_and_panel()

    def _resolve_hover_from_cursor(self) -> str | None:
        """Map global cursor position to an applicant_id under it (or None
        if cursor is outside the table viewport / over an empty area)."""
        if not self._table.hasMouseTracking():
            return None
        vp = self._table.viewport()
        if vp is None or not vp.hasMouseTracking():
            return None
        local = vp.mapFromGlobal(QCursor.pos())
        if not vp.rect().contains(local):
            return None
        row = self._table.rowAt(local.y())
        if 0 <= row < len(self._id_by_row):
            return self._id_by_row[row]
        return None

    def _reresolve_hover_from_cursor(self) -> None:
        """Called when scrolling or window resize shifts cells under the
        stationary cursor without firing cellEntered. Re-derive hover_id
        from current cursor position; sync if changed."""
        if self._keyboard_preview_active:
            return
        new_id = self._resolve_hover_from_cursor()
        if new_id != self._hover_id:
            if new_id is None:
                self._reset_panel_height_reservation()
            self._hover_id = new_id
            self._hover_by_tab[self._active_tab] = new_id
            self._sync_delegate_and_panel()

    # ─── internals ─────

    def _default_launcher_position(self) -> QPoint:
        if self._saved_launcher_position is not None:
            x, y, _w, _h = _clamp_geometry_to_screen(
                self._saved_launcher_position.x,
                self._saved_launcher_position.y,
                LAUNCHER_SIZE,
                LAUNCHER_SIZE,
                use_available_geometry=False,
                # WHY: keep the in-game launcher inside the physical screen,
                # not the Windows work area. Taskbar-reserved space can still
                # be valid inside fullscreen/borderless WoW.
                min_visible_px=1,
            )
            return QPoint(x, y)
        g = self.geometry()
        x = g.x() + max(0, g.width() - LAUNCHER_SIZE)
        y = g.y()
        x, y, _w, _h = _clamp_geometry_to_screen(
            x,
            y,
            LAUNCHER_SIZE,
            LAUNCHER_SIZE,
            use_available_geometry=False,
            min_visible_px=20,
        )
        return QPoint(x, y)

    def _persist_launcher_position(self) -> None:
        pos = self._launcher.pos()
        launcher_position = LauncherPosition(pos.x(), pos.y())
        self._saved_launcher_position = launcher_position
        save_launcher_position(self._config_dir, launcher_position)

    def _maybe_show(self) -> None:
        if self._closed:
            return
        if not self._game_foreground:
            if (
                not self._is_overlay_effectively_hidden()
                and self._foreground_state() == "unknown"
            ):
                # Snapshot/decode burst during a loading screen (NULL /
                # unresolvable foreground, stale cached flag): no app is
                # positively focused, so a visible overlay stays up instead
                # of hiding here.
                self._update_foreground_polling()
                return
            if (
                self._is_overlay_effectively_hidden()
                and self._launcher.is_dragging()
            ):
                return
            self._hide_launcher_for_foreground_loss()
            if not self.isActiveWindow():
                self.hide()
            self._update_foreground_polling()
            return
        if self._party_join_pending:
            if self._state.count() or self._active_tab != "party":
                self._party_join_pending = False
            elif not self._launcher.is_dragging() and self._foreground_state() == "game":
                self.restore_from_launcher()
                return
        if self._is_overlay_effectively_hidden():
            self._launcher.show_at(self._default_launcher_position())
            self._update_foreground_polling()
            return
        if not self.isVisible():
            self._reevaluate_source_tab_for_show()
            g = self.geometry()
            _log.info(
                "Showing overlay at (%d,%d) %dx%d",
                g.x(),
                g.y(),
                g.width(),
                g.height(),
            )
            self.show()
            self.raise_()
        self._update_foreground_polling()

    def _row_render_key(
        self,
        applicant: Applicant,
        listing: Listing | None,
        *,
        listing_key: object = None,
    ) -> tuple:
        raw_aid, _ = _split_composite(applicant.applicant_id)
        return (
            self._active_tab,
            self._refresh_render_keys.applicant(applicant)
            if self._refresh_render_keys is not None
            else _overlay_rows.rendered_applicant_key(applicant),
            listing_key if listing_key is not None else _listing_render_key(listing),
            self._metric_preferences.cache_key(),
            self._manual_target_key,
            self._group_size_by_raw.get(raw_aid, 1),
            self._group_ready_by_raw.get(raw_aid, False),
            self._refresh_render_keys.package(self._package_fit_by_raw.get(raw_aid))
            if self._refresh_render_keys is not None
            else _freeze_render_value(self._package_fit_by_raw.get(raw_aid)),
        )

    def _reuse_cell_item(self, row: int, col: int, text: str) -> QTableWidgetItem:
        """Return the live cell item, creating it only for fresh rows.

        Re-rendering a changed row updates items in place instead of
        allocating 9 new QTableWidgetItems + setItem insert churn per row.
        """
        item = self._table.item(row, col)
        if item is None:
            item = QTableWidgetItem(text)
            self._table.setItem(row, col, item)
        elif item.text() != text:
            item.setText(text)
        return item

    @staticmethod
    def _set_item_data_if_changed(
        item: QTableWidgetItem, role: Qt.ItemDataRole | int, value: object
    ) -> None:
        if item.data(role) != value:
            item.setData(role, value)

    def _render_row(
        self,
        row: int,
        applicant: Applicant,
        *,
        fit: CandidateFit | None = None,
    ) -> None:
        """Thin controller: resolve listing, delegate cells to overlay_row_renderer."""
        env = _overlay_row_renderer.RowRenderEnv(
            listing=self._effective_listing(),
            package_fit_by_raw=self._package_fit_by_raw,
            group_size_by_raw=self._group_size_by_raw,
            group_position_by_id=self._group_position_by_id,
            group_ready_by_raw=self._group_ready_by_raw,
            pinned_id=self._pinned_id,
            keyboard_id=self._keyboard_id,
            keyboard_preview_active=self._keyboard_preview_active,
            col_spec=COL_SPEC,
            col_name=COL_NAME,
            col_ilvl=COL_ILVL,
            col_rio=COL_RIO,
            col_n=COL_N,
            col_h=COL_H,
            col_m=COL_M,
            col_mplus=COL_MPLUS,
            col_fit=COL_FIT,
            package_text_role=MPLUS_PACKAGE_TEXT_ROLE,
            individual_text_role=MPLUS_INDIVIDUAL_TEXT_ROLE,
            row_base_role=ROW_BASE_ACCESSIBLE_DESCRIPTION_ROLE,
            reuse_item=self._reuse_cell_item,
            set_data=self._set_item_data_if_changed,
            set_row_height=self._table.setRowHeight,
            rio_cell_height=self._rio_cell_height,
            table_font=self._table.font,
            role_icon=_role_icon,
            bold_font=_bold_cell_font,
            metric_font=lambda font, bold: _metric_cell_font(font, bold=bold),
            text_colour_for_bg=_text_colour_for_bg,
            set_cell_foreground=_set_cell_foreground,
            set_cell_background=_set_cell_background,
            stamp_cell_font_sig=_stamp_cell_font_sig,
            raid_dual_cell=_raid_dual_cell,
            mplus_dual_cell=_mplus_dual_cell,
            mplus_group_cell=_mplus_group_cell,
            fit_cell=_fit_cell,
        )
        _overlay_row_renderer.render_row_cells(
            row, applicant, fit, table=self._table, env=env
        )

    def _sync_row_accessible_descriptions(self) -> None:
        current_state: dict[str, str] = {}
        if self._pinned_id is not None:
            current_state[self._pinned_id] = "Pinned."
        if self._keyboard_preview_active and self._keyboard_id is not None:
            current_state[self._keyboard_id] = (
                f"{current_state.get(self._keyboard_id, '')} Keyboard preview."
            ).strip()
        previous_state = getattr(self, "_accessible_interaction_state_by_id", {})
        for applicant_id in set(previous_state) | set(current_state):
            row = self._row_for_id.get(applicant_id)
            if row is None:
                continue
            for column in range(self._table.columnCount()):
                item = self._table.item(row, column)
                if item is None:
                    continue
                base = item.data(ROW_BASE_ACCESSIBLE_DESCRIPTION_ROLE) or ""
                state = current_state.get(applicant_id, "")
                suffix = f" {state}" if state else ""
                expected = f"{base}{suffix}".strip()
                if item.data(Qt.ItemDataRole.AccessibleDescriptionRole) != expected:
                    item.setData(
                        Qt.ItemDataRole.AccessibleDescriptionRole,
                        expected,
                    )
        self._accessible_interaction_state_by_id = current_state

    def _refresh_table(self) -> None:
        listing = self._effective_listing()
        previous_keys = self._refresh_render_keys
        self._refresh_render_keys = _overlay_rows.RefreshRenderKeys(listing)
        try:
            self._refresh_table_with_keys(listing)
        finally:
            self._refresh_render_keys = previous_keys

    def _refresh_table_with_keys(self, listing: Listing | None) -> None:
        """Refresh the table using the selected or default source order.
        Full rebuild when row identity/order changes; otherwise only rows whose
        render key changed are rewritten. This keeps burst snapshots from
        recreating every QTableWidgetItem when the visible order is stable.

        Hover & pin preservation:
        - Capture prev_hover_id / prev_pinned_id BEFORE rebuild.
        - Reset delegate row caches to (-1, -1) BEFORE setRowCount so any
          intra-rebuild repaint can't paint stripe at a stale row index.
        - After rebuild: if prev_hover_id is gone, fall back to cursor-resolved;
          if prev_pinned_id is gone, drop pin (no fallback — pin is intentional
          state, don't auto-replace).
        - End with _sync_delegate_and_panel — single bookkeeping point that
          re-applies correct stripe rows + refreshes panel content.

        Sort: M+/raid applications use the target Fit estimate, keeping
        groups together. Unknown listings preserve max-RIO order
        with higher RaiderIO main score folded into the max when available.

        Group markers: multi-member-group rows get a per-group hashed-hue
        bracket in the spec column. Solo rows get nothing — chrome reserved for
        actual grouping signal."""
        prev_hover = self._hover_id
        prev_pinned = self._pinned_id
        prev_keyboard = self._keyboard_id
        prev_keyboard_row = (
            self._row_for_id.get(prev_keyboard) if prev_keyboard is not None else None
        )
        active_rows = self._active_row_map()
        self._tab_bar.set_counts(
            applicants=_application_count(self._state.applicants),
            party=len(self._state.party_members),
        )

        self._apply_metric_column_visibility()
        # Frozen once per refresh: _row_render_key needs it per row and
        # freezing the same listing 30× dominated the same-order path.
        listing_key = (
            self._refresh_render_keys.listing()
            if self._refresh_render_keys is not None
            else _listing_render_key(listing)
        )
        # P2: sorting/grouping/fit-prefetch live in overlay_table; the window
        # keeps row-identity diffing, item lifetime, and hover/pin/filter sync.
        manual_sort = self._active_manual_sort()
        model = _overlay_table.refresh_table_model(
            self._state,
            listing,
            self._metric_preferences,
            active_tab=self._active_tab,
            package_fit_cache=self._package_fit_cache_by_raw,
            compute_party_fits=not self._table.isColumnHidden(COL_FIT)
            or (manual_sort is not None and manual_sort[0] == COL_FIT),
            package_fit_fn=package_fit,
            candidate_fit_fn=candidate_fit,
            refresh_keys=self._refresh_render_keys,
        )
        sorted_applicants = model.sorted_applicants
        sorted_candidate_fit_by_id = model.candidate_fit_by_id
        sorted_applicants = self._sort_rows_by_selected_column(
            sorted_applicants,
            listing,
            model.sort_package_fits_by_raw,
            sorted_candidate_fit_by_id,
        )
        # Group positions/package lanes follow the displayed (post-manual-sort)
        # order, exactly as the inlined block did before the P2 extraction.
        model.sorted_applicants = sorted_applicants
        _overlay_table.index_group_maps(model, listing, package_fit)
        self._group_size_by_raw = model.group_size_by_raw
        self._group_position_by_id = model.group_position_by_id
        self._group_ready_by_raw = model.group_ready_by_raw
        self._package_fit_by_raw = model.package_fit_by_raw

        new_id_by_row = [a.applicant_id for a in sorted_applicants]
        same_rows = (
            self._table.rowCount() == len(sorted_applicants)
            and self._id_by_row == new_id_by_row
        )
        new_render_key_by_id: dict[str, tuple] = {}
        dirty_ids: set[str] = set()
        if same_rows:
            for row, applicant in enumerate(sorted_applicants):
                self._row_for_id[applicant.applicant_id] = row
                row_key = self._row_render_key(applicant, listing, listing_key=listing_key)
                new_render_key_by_id[applicant.applicant_id] = row_key
                if self._row_render_key_by_id.get(applicant.applicant_id) != row_key:
                    previous_raid_width_signature = (
                        self._raid_metric_row_width_signature(row)
                    )
                    self._render_row(
                        row,
                        applicant,
                        fit=sorted_candidate_fit_by_id.get(applicant.applicant_id),
                    )
                    dirty_ids.add(applicant.applicant_id)
                    if previous_raid_width_signature != (
                        self._raid_metric_row_width_signature(row)
                    ):
                        self._metric_column_widths_dirty = True
            self._metric_dirty_ids = dirty_ids
        else:
            self._metric_column_widths_dirty = True
            # Reset delegate to "no highlight anywhere" BEFORE we tear down items.
            # Avoids a stripe / band paint at a row index that no longer maps if Qt
            # issues an intermediate paint event between setRowCount and the post-
            # rebuild marker reset. Symmetric with set_group_markers({}) below.
            self._delegate.set_rows(-1, -1, -1)
            self._delegate.set_group_markers({})
            # M7: same-count reorder must not tear down every row. setRowCount
            # runs only when the count actually changes; positions keeping the
            # same applicant with an unchanged render key keep their items.
            old_id_by_row = self._id_by_row
            old_render_key_by_id = self._row_render_key_by_id
            if self._table.rowCount() != len(sorted_applicants):
                self._table.setRowCount(len(sorted_applicants))
            self._row_for_id.clear()
            self._id_by_row = new_id_by_row
            rendered_ids: set[str] = set()
            for row, applicant in enumerate(sorted_applicants):
                self._row_for_id[applicant.applicant_id] = row
                row_key = self._row_render_key(
                    applicant, listing, listing_key=listing_key
                )
                new_render_key_by_id[applicant.applicant_id] = row_key
                if (
                    row < len(old_id_by_row)
                    and old_id_by_row[row] == applicant.applicant_id
                    and old_render_key_by_id.get(applicant.applicant_id) == row_key
                ):
                    continue
                self._render_row(
                    row,
                    applicant,
                    fit=sorted_candidate_fit_by_id.get(applicant.applicant_id),
                )
                rendered_ids.add(applicant.applicant_id)
            self._metric_dirty_ids = rendered_ids
        self._row_render_key_by_id = new_render_key_by_id
        self._maybe_grow_name_column(sorted_applicants)
        self._auto_size_metric_columns()

        # Preserve hover/pin BY ID; cursor fallback only when prev id is gone.
        if prev_hover not in active_rows:
            self._hover_id = (
                None
                if self._keyboard_preview_active
                else self._resolve_hover_from_cursor()
            )
        if prev_pinned not in active_rows:
            self._pinned_id = None
            self._pinned_by_tab[self._active_tab] = None

        # Apply current role filter to the freshly-rebuilt rows so newly-
        # arrived applicants in a filtered-out role come in pre-hidden.
        # This also owns group markers: when unfiltered, every row is visible;
        # when filtered, marker caps align to the visible group slice.
        self._apply_role_filter()
        self._reconcile_keyboard_current(prev_keyboard, prev_keyboard_row)
        # Re-apply correct stripe rows + refresh panel content (single point).
        previous_fits = self._candidate_fits_for_sync
        self._candidate_fits_for_sync = sorted_candidate_fit_by_id
        try:
            self._sync_delegate_and_panel()
        finally:
            self._candidate_fits_for_sync = previous_fits

    def _is_filter_active(self) -> bool:
        """True iff the role filter actually hides anything. Empty set OR
        all-3-selected (== ALL_ROLES) both mean 'show all' — count display
        and row visibility math both branch on this single helper."""
        return bool(self._role_filter) and self._role_filter != ALL_ROLES

    def _clear_role_filter(self) -> None:
        if not self._role_filter:
            return
        self._role_filter_bar._reset()

    def _on_role_filter_changed(self, active: set) -> None:
        """RoleFilterBar.filterChanged slot. Mutates _role_filter, possibly
        clears hidden hover/pin state, then re-applies filter + re-resolves
        hover + refreshes panel + updates title."""
        previous_keyboard = self._keyboard_id
        previous_keyboard_row = (
            self._row_for_id.get(previous_keyboard)
            if previous_keyboard is not None
            else None
        )
        self._role_filter = active
        self._apply_role_filter()
        self._reconcile_keyboard_current(previous_keyboard, previous_keyboard_row)
        # Hovered row may now be hidden — re-resolve from cursor position.
        if not self._keyboard_preview_active:
            self._reresolve_hover_from_cursor()
        self._sync_delegate_and_panel()
        self._update_title()

    def _role_filter_visible_raw_ids(self) -> set[str]:
        """Raw applicant groups visible under the role filter.

        Group applications are package decisions: if one member matches the
        selected role lens, every member must stay visible so the package risk
        can still be judged honestly.
        """
        raw_ids: set[str] = set()
        if not self._is_filter_active():
            for applicant_id in self._state.applicants:
                raw_aid, _ = _split_composite(applicant_id)
                raw_ids.add(raw_aid)
            return raw_ids
        for applicant in self._state.applicants.values():
            if applicant.role in self._role_filter:
                raw_aid, _ = _split_composite(applicant.applicant_id)
                raw_ids.add(raw_aid)
        return raw_ids

    def _apply_role_filter(self) -> None:
        """Apply role lens while preserving accepted-together group packages."""
        is_active = self._is_filter_active()
        visible_raw_ids = self._role_filter_visible_raw_ids()
        active_rows = self._active_row_map()
        visible_count = 0
        visible_id_by_row: list[tuple[int, str]] = []
        for row, applicant_id in enumerate(self._id_by_row):
            applicant = active_rows.get(applicant_id)
            if applicant is None:
                continue
            if self._active_tab == "party":
                is_visible = (not is_active) or applicant.role in self._role_filter
            else:
                raw_aid, _ = _split_composite(applicant_id)
                is_visible = (not is_active) or raw_aid in visible_raw_ids
            self._table.setRowHidden(row, not is_visible)
            if is_visible:
                visible_count += 1
                visible_id_by_row.append((row, applicant_id))

        if self._active_tab == "applicants":
            self._role_filter_bar.set_status(
                len(visible_raw_ids)
                if is_active
                else _application_count(self._id_by_row),
                _application_count(self._id_by_row),
            )
        else:
            self._role_filter_bar.set_status(visible_count, len(self._id_by_row))

        # Rebuild applicant group markers from visible-only rows so filtered
        # views keep the bracket shape aligned to what is actually on screen.
        if self._active_tab == "applicants":
            self._delegate.set_group_markers(_build_group_markers(visible_id_by_row))
        else:
            self._delegate.set_group_markers({})
        self._clear_hidden_hover_and_pin()

    def _clear_hidden_hover_and_pin(self) -> None:
        if self._hover_id is not None and not self._is_row_visible_for_applicant(
            self._hover_id
        ):
            self._hover_id = None
            self._hover_by_tab[self._active_tab] = None
        if self._pinned_id is not None and not self._is_row_visible_for_applicant(
            self._pinned_id
        ):
            self._pinned_id = None
            self._pinned_by_tab[self._active_tab] = None

    def _maybe_grow_name_column(self, applicants: list[Applicant]) -> None:
        """Grow Name column a little, capped to preserve compact overlay width."""
        if not applicants:
            return
        fm = self._table.fontMetrics()
        widest = max(fm.horizontalAdvance(a.name.split("-", 1)[0]) for a in applicants)
        target = max(COLUMN_WIDTHS[COL_NAME], min(NAME_COLUMN_MAX_WIDTH, widest + 18))
        if target > self._max_name_width_px:
            self._max_name_width_px = target
            self._table.setColumnWidth(COL_NAME, target)
            self._apply_metric_minimum_width()

    @staticmethod
    def _rio_cell_height(item: QTableWidgetItem) -> int:
        lines = item.text().count("\n") + 1
        if lines == 1:
            return APPLICANT_ROW_HEIGHT
        return max(APPLICANT_ROW_HEIGHT, QFontMetrics(item.font()).lineSpacing() * lines + 8)

    def _auto_size_metric_columns(self) -> None:
        """Measure intrinsic columns once per data/layout change, never from stretch."""
        self._column_remeasure_pending = False
        header = self._table.horizontalHeader()
        layout_key = (
            self._active_tab,
            tuple(self._table.isColumnHidden(col) for col in range(self._table.columnCount())),
            tuple(item.text() if (item := self._table.horizontalHeaderItem(col)) is not None else "" for col in range(self._table.columnCount())),
            header.sortIndicatorSection() if header is not None and header.isSortIndicatorShown() else -1,
        )
        measurement_key = (layout_key, self._table.font().toString(), header.font().toString() if header is not None else "")
        if measurement_key != self._column_measurement_key:
            self._metric_column_widths_dirty = True
        if not self._metric_column_widths_dirty:
            return
        self._prune_metric_width_cache()
        for row in range(self._table.rowCount()):
            item = self._table.item(row, COL_RIO)
            if item is not None:
                self._table.setRowHeight(row, self._rio_cell_height(item))
        required_width = 0
        intrinsic_widths: dict[int, int] = {}
        for col in range(self._table.columnCount()):
            if self._table.isColumnHidden(col):
                continue
            width = self._metric_column_required_width(col)
            intrinsic_widths[col] = width
            required_width += width
            if self._table.columnWidth(col) != width:
                self._table.setColumnWidth(col, width)
        # Reserve scroll/focus chrome even without a scrollbar so row count and
        # keyboard focus cannot oscillate the window's maximum width.
        scrollbar = self._table.verticalScrollBar()
        scroll_width = scrollbar.sizeHint().width() if scrollbar is not None else 0
        self._metric_intrinsic_widths = intrinsic_widths
        self._metric_width_reserve = scroll_width + WINDOW_CHROME_WIDTH
        natural_width = max(MIN_VISIBLE_WINDOW_WIDTH, required_width + scroll_width + WINDOW_CHROME_WIDTH)
        # Keep a content high-water mark within a view: a disappearing group or
        # background result must not shrink the window under the user's pointer.
        if measurement_key == self._width_layout_key:
            natural_width = max(natural_width, self._content_width_limit)
        content_grew = natural_width > self._content_width_limit
        self._content_width_limit = natural_width
        self._width_layout_key = measurement_key
        self._column_measurement_key = measurement_key
        self._metric_column_widths_dirty = False
        if hasattr(self, "_syncing_width_limit"):
            # A queued style remeasure may run before a screen-growth callback.
            # Only actual content growth should widen a window at its old ceiling.
            self._sync_window_width_limit(follow_content=content_grew)

    def _raid_metric_row_width_signature(self, row: int) -> tuple:
        signature = []
        for col in range(self._table.columnCount()):
            item = self._table.item(row, col)
            if item is None:
                signature.append(None)
                continue
            signature.append((item.text(), item.font().toString()))
        return tuple(signature)

    def _column_font_metrics(self, font: QFont) -> QFontMetrics:
        """Share QFontMetrics per font signature (H4).

        QFontMetrics construction hits font matching per call; the table
        uses a handful of distinct fonts, so steady-state measurement reuses
        instances. QFontMetrics is implicitly shared — safe to cache."""
        key = _font_sig_of(font)
        metrics = self._column_metrics_cache.get(key)
        if metrics is None:
            metrics = QFontMetrics(font)
            self._column_metrics_cache[key] = metrics
        return metrics

    @staticmethod
    def _metric_cell_width_signature(col: int, item: QTableWidgetItem) -> str:
        font_sig = item.data(CELL_FONT_SIG_ROLE)
        if not isinstance(font_sig, str):
            font_sig = item.font().toString()
        parts = [item.text(), font_sig]
        if col == COL_SPEC and not item.icon().isNull():
            parts.append("\x0016px-icon")
        if col == COL_FIT:
            parts.append(str(item.data(MPLUS_PACKAGE_TEXT_ROLE) or ""))
            parts.append(str(item.data(MPLUS_INDIVIDUAL_TEXT_ROLE) or ""))
        return "\x00".join(parts)

    def _prune_metric_width_cache(self) -> None:
        row_count = self._table.rowCount()
        live_ids = set(self._id_by_row)
        for col, cached in self._metric_cell_width_cache.items():
            if len(cached) > 2 * row_count + 16:
                for applicant_id in list(cached):
                    if applicant_id not in live_ids:
                        del cached[applicant_id]

    def _metric_column_required_width(self, col: int) -> int:
        width = COLUMN_WIDTHS[col]
        if col == COL_NAME:
            width = self._max_name_width_px
        header_item = self._table.horizontalHeaderItem(col)
        if header_item is not None:
            header = self._table.horizontalHeader()
            header_metrics = self._column_font_metrics(header.font() if header is not None else self._table.font())
            header_style = header.style() if header is not None else None
            arrow_width = (
                header_style.pixelMetric(QStyle.PixelMetric.PM_HeaderMarkSize)
                if header_style is not None and header is not None and header.isSortIndicatorShown() and header.sortIndicatorSection() == col
                else 0
            )
            width = max(
                width,
                header_metrics.horizontalAdvance(header_item.text())
                + METRIC_COLUMN_TEXT_PADDING + arrow_width,
            )
        # Per-(column, applicant) width cache: steady-state refreshes reuse
        # the width of rows whose text/font/roles did not change instead of
        # re-shaping every cell (the old O(rows×cols) horizontalAdvance).
        # Keyed by applicant id so reorder without content change still hits.
        # _refresh_table reports re-rendered ids; untouched rows reuse their
        # cached width with zero Qt reads. Missing entries (new rows, font
        # changes clear the cache) always fall through to measurement.
        col_cache = self._metric_cell_width_cache.setdefault(col, {})
        dirty = self._metric_dirty_ids
        icon_width = self._table.iconSize().width()
        pending_inputs: list[RowWidthInput] = []
        pending_keys: list[tuple[str | None, str]] = []
        for row in range(self._table.rowCount()):
            applicant_id = (
                self._id_by_row[row] if row < len(self._id_by_row) else None
            )
            if (
                applicant_id is not None
                and dirty is not None
                and applicant_id not in dirty
            ):
                cached_clean = col_cache.get(applicant_id)
                if cached_clean is not None:
                    width = max(width, cached_clean[1])
                    continue
            item = self._table.item(row, col)
            if item is None:
                continue
            signature = self._metric_cell_width_signature(col, item)
            if applicant_id is not None:
                cached = col_cache.get(applicant_id)
                if cached is not None and cached[0] == signature:
                    width = max(width, cached[1])
                    continue
            text = item.text()
            package_data = item.data(MPLUS_PACKAGE_TEXT_ROLE)
            if col == COL_FIT and isinstance(package_data, str):
                font_metrics = self._column_font_metrics(item.font())
                pending_inputs.append(
                    RowWidthInput(
                        text=text,
                        package_width=font_metrics.horizontalAdvance(str(package_data)),
                        individual_width=font_metrics.horizontalAdvance(
                            str(item.data(MPLUS_INDIVIDUAL_TEXT_ROLE))
                        ),
                    )
                )
            elif not text:
                continue
            else:
                metrics = self._column_font_metrics(item.font())
                if col == COL_RIO:
                    line_widths = tuple(
                        metrics.horizontalAdvance(line) for line in text.split("\n")
                    )
                    rio_cap = (
                        metrics.horizontalAdvance("9999 [9999]")
                        + METRIC_COLUMN_TEXT_PADDING
                        if "\n" not in text
                        else None
                    )
                else:
                    line_widths = (metrics.horizontalAdvance(text),)
                    rio_cap = None
                pending_inputs.append(
                    RowWidthInput(
                        text=text,
                        line_widths=line_widths,
                        has_icon=col == COL_SPEC and not item.icon().isNull(),
                        icon_width=icon_width,
                        rio_compact_cap=rio_cap,
                    )
                )
            pending_keys.append((applicant_id, signature))
        if pending_inputs:
            width = max(width, measure_column_width(col, pending_inputs))
            for (applicant_id, signature), row_input in zip(pending_keys, pending_inputs):
                row_width = _row_text_width(col, row_input)
                if row_width is None:
                    continue
                if applicant_id is not None:
                    col_cache[applicant_id] = (signature, row_width)
        return width

    def _apply_metric_column_visibility(self) -> None:
        previous_visibility = tuple(
            self._table.isColumnHidden(col) for col in (COL_N, COL_H, COL_M)
        )
        prefs = self._metric_preferences
        target_raid_col = _raid_target_col_for_listing(self._effective_listing())
        self._table.setColumnHidden(
            COL_N, not (prefs.raid_normal or target_raid_col == COL_N)
        )
        self._table.setColumnHidden(
            COL_H, not (prefs.raid_heroic or target_raid_col == COL_H)
        )
        self._table.setColumnHidden(
            COL_M, not (prefs.raid_mythic or target_raid_col == COL_M)
        )
        self._table.setColumnHidden(COL_MPLUS, not prefs.mplus)
        listing = self._effective_listing()
        context = detect_listing_context(listing)
        self._table.setColumnHidden(COL_FIT, context not in {CONTEXT_RAID, CONTEXT_MPLUS})
        sort_column = (
            COL_FIT if context in {CONTEXT_MPLUS, CONTEXT_RAID}
            else COL_MPLUS if listing is not None and listing.category_id == 2
            else COL_RIO
        )
        table_header = self._table.horizontalHeader()
        if table_header is not None:
            selected = self._active_manual_sort()
            descending = True
            if selected is not None:
                sort_column, descending = selected
            table_header.setSortIndicator(
                sort_column,
                Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder,
            )
            table_header.setSortIndicatorShown(
                (selected is not None or self._active_tab == "applicants")
                and not self._table.isColumnHidden(sort_column)
            )
        target = _raid_target_key_for_listing(listing)
        target_name = {"N": "Normal", "H": "Heroic", "M": "Mythic"}.get(target, "")
        if context == CONTEXT_MPLUS and listing is not None:
            target_name = f"+{listing.key_level}" if listing.key_level > 0 else "M+"
        header = self._table.horizontalHeaderItem(COL_FIT)
        if header is not None:
            title = f"Fit · {target_name}" if target_name else "Fit"
            if header.text() != title:
                header.setText(title)
                self._metric_column_widths_dirty = True
        self._update_sort_accessibility()
        current_visibility = tuple(
            self._table.isColumnHidden(col) for col in (COL_N, COL_H, COL_M)
        )
        if current_visibility != previous_visibility:
            self._metric_column_widths_dirty = True
        # M5: the delegate paints the interaction stripe in the first
        # visible column only; keep it aligned with column visibility.
        for col in range(self._table.columnCount()):
            if not self._table.isColumnHidden(col):
                self._delegate.set_first_visible_column(col)
                break
        self._apply_metric_minimum_width()

    def _apply_metric_minimum_width(self) -> None:
        if not self._metric_minimum_geometry_ready:
            return
        needed = self._measured_metric_window_width()
        if needed is None:
            return
        screen = self.screen()
        available = max(USER_MIN_WINDOW_WIDTH,
                        screen.availableGeometry().width() if screen is not None else needed)
        full_width = min(needed, available)
        basis = (needed, available)
        # Background refreshes must not ratchet a compact window after each
        # partially widened drag. Protect full width once it has been reached.
        if basis == self._metric_minimum_width_basis and self.width() < full_width:
            return
        self._metric_minimum_width_basis = basis
        floor = max(USER_MIN_WINDOW_WIDTH, min(full_width, self.width()))
        if self.minimumWidth() != floor:
            self.setMinimumWidth(floor)

    def _measured_metric_window_width(self) -> int | None:
        visible = [column for column in range(self._table.columnCount())
                   if not self._table.isColumnHidden(column)]
        if not visible or any(column not in self._metric_intrinsic_widths for column in visible):
            return None
        return max(USER_MIN_WINDOW_WIDTH,
                   sum(self._metric_intrinsic_widths[column] for column in visible) + self._metric_width_reserve)

    def _sync_metric_stretch_mode(self) -> None:
        """Stretch only when intrinsic columns fit; compact views scroll full values."""
        needed = self._measured_metric_window_width()
        header = self._table.horizontalHeader()
        viewport = self._table.viewport()
        if needed is None or header is None or viewport is None or viewport.width() <= 0:
            return
        visible = [column for column in range(self._table.columnCount())
                   if not self._table.isColumnHidden(column)]
        intrinsic = sum(self._metric_intrinsic_widths[column] for column in visible)
        fits = viewport.width() >= intrinsic
        if header.stretchLastSection() != fits:
            header.setStretchLastSection(fits)
        mode = (QHeaderView.ResizeMode.Stretch if fits and COL_MPLUS in visible
                else QHeaderView.ResizeMode.Interactive)
        if header.sectionResizeMode(COL_MPLUS) != mode:
            header.setSectionResizeMode(COL_MPLUS, mode)
        fill_column = max(visible, key=header.visualIndex) if fits else None
        for column in visible:
            if column == fill_column:
                continue
            width = self._metric_intrinsic_widths[column]
            if self._table.columnWidth(column) != width:
                self._table.setColumnWidth(column, width)

    def _retire_inapplicable_fetches(self, applicant: Applicant) -> None:
        row_source = self._row_source_for(applicant)
        storage_key = (
            applicant.applicant_id if row_source == "applicants"
            else f"{row_source}:{applicant.applicant_id}"
        )
        for in_flight, preferences, discard in (
            (self._fetches_in_flight, self._metric_preferences, self._discard_fetch_by_storage_key),
            (self._raid_boss_fetches_in_flight, self._raid_detail_preferences(),
             self._discard_raid_boss_fetch_by_storage_key),
        ):
            tracked = in_flight.get(storage_key)
            if tracked is None:
                continue
            current = _fetch_identity_for_applicant(
                applicant, self._state.player.full_name, self._wcl_client.region,
                preferences, self._wcl_runtime_generation,
                self._listing_session_generation, row_source=row_source,
            )
            if (
                current is None or not current[0].metric_preferences.any_enabled
                or not _same_fetch_target_except_preferences(tracked, current[0])
                or not tracked.metric_preferences.covers(current[0].metric_preferences)
            ):
                discard(storage_key)

    def apply_metric_preferences(
        self,
        metric_preferences: MetricPreferences,
        *,
        refetch_missing: bool = True,
    ) -> None:
        self._metric_preferences = metric_preferences
        self._wcl_client.metric_preferences = metric_preferences
        self._panel.set_metric_preferences(metric_preferences)
        self._apply_metric_column_visibility()
        self._apply_metric_minimum_width()
        for applicant in self._fetch_rows():
            self._retire_inapplicable_fetches(applicant)
            row_source = self._row_source_for(applicant)
            storage_key = (
                applicant.applicant_id
                if row_source == "applicants"
                else f"{row_source}:{applicant.applicant_id}"
            )
            if not metric_preferences.any_enabled:
                self._discard_fetch_by_storage_key(storage_key)
                applicant.clear_wcl_data(fetch_status="ready")
                continue
            effective_preferences = effective_wcl_preferences_for_spec(
                applicant.spec_id,
                metric_preferences,
            )
            if not effective_preferences.any_enabled:
                self._discard_fetch_by_storage_key(storage_key)
                applicant.clear_wcl_data(fetch_status="ready")
                continue
            applicant.project_wcl_data_to_preferences(effective_preferences)
            if not refetch_missing:
                # The caller is about to advance the WCL runtime generation.
                continue
            if (
                applicant.fetch_status == "ready"
                and not applicant.wcl_data_covers(effective_preferences)
            ):
                applicant.clear_wcl_data()
                self._launch_fetch(applicant)
            elif applicant.fetch_status in ("pending", "loading"):
                self._launch_fetch(applicant)
        self._refresh_table()
        self._update_title()

    def bump_wcl_runtime_generation(self) -> None:
        self._wcl_runtime_generation += 1
        self._wcl_retry_timer.stop()
        for storage_key in list(self._fetches_in_flight):
            self._discard_fetch_by_storage_key(storage_key)
        for storage_key in list(self._raid_boss_fetches_in_flight):
            self._discard_raid_boss_fetch_by_storage_key(storage_key)
        for applicant in self._fetch_rows():
            applicant.clear_wcl_data()
        self._refresh_table()
        self._update_title()
        for applicant in self._fetch_rows():
            self._launch_fetch(applicant)

    def _fetch_rows(self) -> Iterable[Applicant]:
        yield from self._state.applicants.values()
        yield from self._state.party_members.values()

    def _mark_fetch_in_flight(self, identity: _FetchIdentity) -> None:
        self._discard_fetch_by_storage_key(identity.storage_key)
        self._fetches_in_flight[identity.storage_key] = identity

    def _discard_fetch_by_storage_key(self, storage_key: str) -> None:
        _discard_tracked_fetch(
            storage_key,
            self._fetches_in_flight,
            self._fetch_waiters_by_target,
        )

    def _mark_fetch_waiting_on_target(self, identity: _FetchIdentity) -> None:
        self._fetch_waiters_by_target.setdefault(identity.network_key, {})[
            identity.storage_key
        ] = identity

    def _coalesce_fetch_if_target_in_flight(self, identity: _FetchIdentity) -> bool:
        return _coalesce_tracked_fetch(
            identity,
            self._fetches_in_flight,
            self._fetch_waiters_by_target,
        )

    def _mark_raid_boss_fetch_in_flight(self, identity: _FetchIdentity) -> None:
        self._discard_raid_boss_fetch_by_storage_key(identity.storage_key)
        self._raid_boss_fetches_in_flight[identity.storage_key] = identity

    def _discard_raid_boss_fetch_if_current(self, identity: _FetchIdentity) -> None:
        if self._raid_boss_fetches_in_flight.get(identity.storage_key) == identity:
            self._discard_raid_boss_fetch_by_storage_key(identity.storage_key)

    def _discard_raid_boss_fetch_by_storage_key(self, storage_key: str) -> None:
        _discard_tracked_fetch(
            storage_key,
            self._raid_boss_fetches_in_flight,
            self._raid_boss_fetch_waiters_by_target,
        )

    @staticmethod
    def _raid_detail_source_key(identity: _FetchIdentity) -> tuple:
        return (identity.charname_key, identity.server_slug, identity.region,
                identity.spec_id, identity.metric_role, identity.runtime_generation,
                identity.listing_session_generation)

    def _apply_character_not_found(self, identity: _FetchIdentity) -> None:
        def character_key(value: _FetchIdentity) -> tuple:
            return (value.charname_key, value.server_slug, value.region,
                    value.runtime_generation, value.listing_session_generation)
        key = character_key(identity)
        receipt = identity.response_publication_epoch
        baseline = receipt if receipt is not None else identity.cache_publication_epoch
        future_aggregate: set[str] = set()
        for tracked, discard, aggregate in (
            (self._fetches_in_flight, self._discard_fetch_by_storage_key, True),
            (self._raid_boss_fetches_in_flight, self._discard_raid_boss_fetch_by_storage_key, False),
        ):
            for waiter in list(tracked.values()):
                if character_key(waiter) != key:
                    continue
                start = waiter.cache_publication_epoch
                older = (start is None or baseline is None
                         or (start < baseline if receipt is not None else start <= baseline))
                if older:
                    discard(waiter.storage_key)
                elif aggregate:
                    future_aggregate.add(waiter.storage_key)
        for row in self._fetch_rows():
            resolved = _fetch_identity_for_applicant(
                row, self._state.player.full_name, self._wcl_client.region, self._metric_preferences,
                self._wcl_runtime_generation, self._listing_session_generation,
                row_source=self._row_source_for(row),
            )
            if resolved is None or character_key(resolved[0]) != key:
                continue
            row.clear_wcl_data(fetch_status="loading" if resolved[0].storage_key in future_aggregate else "not_found")
        self._schedule_overlay_refresh(update_title=False)

    def _retract_raid_detail_privacy(
        self, identity: _FetchIdentity, availability: Mapping[str, str], *, aggregate: bool,
    ) -> set[str]:
        private = {scope: "restricted" for scope, state in availability.items()
                   if scope in {"raid_normal", "raid_heroic", "raid_mythic"}
                   and state == "restricted"}
        if not private:
            return set()
        baseline = identity.cache_publication_epoch
        source_key = self._raid_detail_source_key(identity)
        difficulty_by_scope = {"raid_normal": "N", "raid_heroic": "H", "raid_mythic": "M"}
        current_manual: dict[str, RaidBossDetails] = {}
        getter = getattr(self._cache, "get_raid_boss_details", None)
        if callable(getter):
            for difficulty, scope in (("N", "raid_normal"), ("H", "raid_heroic"), ("M", "raid_mythic")):
                if scope not in private or not getattr(self._metric_preferences, scope):
                    continue
                scoped = MetricPreferences(mplus=False, raid_normal=difficulty == "N",
                                           raid_heroic=difficulty == "H", raid_mythic=difficulty == "M")
                cached = getter(identity.charname_key, identity.server_slug, identity.region,
                                identity.spec_id, identity.metric_role, scoped)
                if (isinstance(cached, RaidBossDetails)
                        and cached.availability.get(difficulty) in {"available", "partial"}):
                    current_manual[difficulty] = cached
        target_row = self._row_for_fetch_identity(identity)
        kept_for_target = set(current_manual)
        current_capabilities = set(current_manual)
        for row in self._fetch_rows():
            resolved = _fetch_identity_for_applicant(
                row, self._state.player.full_name, self._wcl_client.region,
                self._metric_preferences, self._wcl_runtime_generation,
                self._listing_session_generation, row_source=self._row_source_for(row),
            )
            if resolved is None or self._raid_detail_source_key(resolved[0]) != source_key:
                continue
            if aggregate:
                row.wcl_availability.update(private)
                row.project_wcl_data_to_preferences(self._metric_preferences)
            for difficulty, cached in current_manual.items():
                row.raid_boss_parses[difficulty] = [dict(item) for item in cached.get(difficulty, [])]
                row.raid_boss_availability[difficulty] = cached.availability[difficulty]
                if difficulty in cached.publication_epochs:
                    row.raid_boss_publication_epochs[difficulty] = cached.publication_epochs[difficulty]
            kept = set(current_manual)
            for scope in private:
                difficulty = difficulty_by_scope[scope]
                receipt = row.raid_boss_publication_epochs.get(difficulty)
                if (difficulty in kept or receipt is None
                        or row.raid_boss_availability.get(difficulty) not in {"available", "partial"}):
                    continue
                scoped = MetricPreferences(mplus=False, raid_normal=difficulty == "N",
                                           raid_heroic=difficulty == "H", raid_mythic=difficulty == "M")
                if _cache_response_may_be_delivered(
                    self._cache, replace(identity, metric_preferences=scoped, cache_publication_epoch=receipt,
                                         response_publication_epoch=None),
                    raid_details=True, not_found=False,
                ):
                    kept.add(difficulty)
            current_capabilities.update(kept)
            if row is target_row:
                kept_for_target.update(kept)
            superseded = {
                scope: state for scope, state in private.items()
                if difficulty_by_scope[scope] not in kept and not (
                    baseline is not None
                    and row.raid_boss_availability.get(difficulty_by_scope[scope]) == "restricted"
                    and not row.raid_boss_parses.get(difficulty_by_scope[scope])
                    and row.raid_boss_publication_epochs.get(difficulty_by_scope[scope], -1) >= baseline
                )
            }
            row.retract_private_raid_details(superseded, expected_publication_epoch=baseline)
        # A completing route has already left this map; its healthy scopes can
        # still fan out. Retire only older live requests for the revoked scopes.
        for waiters in list(self._raid_boss_fetch_waiters_by_target.values()):
            for waiter in list(waiters.values()):
                if self._raid_detail_source_key(waiter) != source_key:
                    continue
                if not any(
                    getattr(waiter.metric_preferences, scope)
                    and difficulty_by_scope[scope] not in current_capabilities
                    for scope in private
                ):
                    continue
                if (baseline is not None and waiter.cache_publication_epoch is not None
                        and waiter.cache_publication_epoch > baseline):
                    continue
                self._discard_raid_boss_fetch_by_storage_key(waiter.storage_key)
        return kept_for_target

    def _mark_raid_boss_fetch_waiting_on_target(self, identity: _FetchIdentity) -> None:
        self._raid_boss_fetch_waiters_by_target.setdefault(identity.network_key, {})[
            identity.storage_key
        ] = identity

    def _coalesce_raid_boss_fetch_if_target_in_flight(
        self, identity: _FetchIdentity
    ) -> bool:
        return _coalesce_tracked_fetch(
            identity,
            self._raid_boss_fetches_in_flight,
            self._raid_boss_fetch_waiters_by_target,
        )

    def _is_fetch_in_flight_for(self, identity: _FetchIdentity) -> bool:
        return _tracked_fetch_covers(identity, self._fetches_in_flight)

    def _raid_detail_preferences(self) -> MetricPreferences:
        return MetricPreferences(
            mplus=False,
            raid_normal=self._metric_preferences.raid_normal,
            raid_heroic=self._metric_preferences.raid_heroic,
            raid_mythic=self._metric_preferences.raid_mythic,
        )

    def _missing_raid_boss_details(self, applicant: Applicant) -> bool:
        prefs = self._raid_detail_preferences()
        for key, enabled in (
            ("N", prefs.raid_normal),
            ("H", prefs.raid_heroic),
            ("M", prefs.raid_mythic),
        ):
            if enabled and key not in applicant.raid_boss_parses and applicant.raid_boss_availability.get(key) != "restricted":
                return True
        return False

    def _current_raid_boss_fetch_for(
        self, applicant: Applicant
    ) -> tuple[_FetchIdentity, str] | None:
        listing = self._effective_listing()
        if detect_listing_context(listing) != CONTEXT_RAID:
            return None
        if self._panel._active_detail_mode() != "raid":
            return None
        if applicant.fetch_status != "ready" or not self._missing_raid_boss_details(
            applicant
        ):
            return None
        return _fetch_identity_for_applicant(
            applicant,
            self._state.player.full_name,
            self._wcl_client.region,
            self._raid_detail_preferences(),
            self._wcl_runtime_generation,
            self._listing_session_generation,
            row_source=self._row_source_for(applicant),
        )

    def _raid_boss_fetch_failure_state(self, identity: _FetchIdentity) -> str | None:
        key = _raid_boss_fetch_failure_key(identity)
        if key not in self._raid_boss_fetch_failures:
            return None
        failure = self._raid_boss_fetch_failures[key]
        if failure.expires_at is None:
            return "unavailable"
        if time.monotonic() < failure.expires_at:
            return "retrying"
        self._raid_boss_fetch_failures.pop(key, None)
        return None

    def _raid_boss_manual_retry_available(self, identity: _FetchIdentity) -> bool:
        failure = self._raid_boss_fetch_failures.get(
            _raid_boss_fetch_failure_key(identity)
        )
        if failure is None:
            return False
        return failure.error_kind in _MANUAL_WCL_RETRY_ERROR_KINDS | {_RAID_DETAIL_SUPERSEDED}

    def _raid_detail_status_for(
        self, applicant: Applicant
    ) -> tuple[str, bool, bool] | None:
        prefs = self._raid_detail_preferences()
        statuses = [
            applicant.raid_boss_availability.get(key)
            for key, enabled in (("N", prefs.raid_normal), ("H", prefs.raid_heroic), ("M", prefs.raid_mythic))
            if enabled
        ]
        if not self._missing_raid_boss_details(applicant) and any(
            status in {"restricted", "partial"} for status in statuses
        ):
            message = (
                "Raid boss rankings are private on Warcraft Logs"
                if all(status == "restricted" for status in statuses)
                else "Some raid boss rankings are private on Warcraft Logs"
            )
            return message, False, False
        resolved = self._current_raid_boss_fetch_for(applicant)
        if resolved is None:
            return None
        identity, _ = resolved
        if self._is_fetch_in_flight_for_raid_details(identity):
            return "Fetching raid boss details…", False, False
        failure_state = self._raid_boss_fetch_failure_state(identity)
        if failure_state == "retrying":
            return "Raid boss details on cooldown…", False, False
        if failure_state == "unavailable":
            return (
                "Raid boss details unavailable",
                True,
                self._raid_boss_manual_retry_available(identity),
            )
        return "Boss details not loaded", False, True

    def _schedule_raid_boss_retry(self, delay_ms: int) -> None:
        if self._closed:
            return
        if self._raid_boss_retry_timer.isActive():
            remaining = self._raid_boss_retry_timer.remainingTime()
            if remaining >= 0 and remaining <= delay_ms:
                return
        self._raid_boss_retry_timer.start(max(0, delay_ms))

    def _retry_ready_raid_boss_fetches(self) -> None:
        if self._closed:
            return
        now = time.monotonic()
        next_expiry = None
        for key, failure in list(self._raid_boss_fetch_failures.items()):
            expires_at = failure.expires_at
            if expires_at is None:
                continue
            if expires_at <= now:
                self._raid_boss_fetch_failures.pop(key)
            elif next_expiry is None or expires_at < next_expiry:
                next_expiry = expires_at
        if next_expiry is not None:
            # A coarse Qt timer can wake before its monotonic deadline.
            self._schedule_raid_boss_retry(ceil((next_expiry - now) * 1000))
        self._sync_delegate_and_panel()

    def _record_fetch_connection_status(
        self,
        fetched_identity: _FetchIdentity,
        ranks: CharacterRanks,
    ) -> None:
        if self._closed or (
            fetched_identity.runtime_generation != self._wcl_runtime_generation
        ) or not _operation_owns_route(fetched_identity, self._fetch_waiters_by_target):
            return
        record_api_result = getattr(self._wcl_client, "record_api_result", None)
        if callable(record_api_result):
            record_api_result(
                succeeded=(
                    ranks.not_found
                    or not bool(ranks.error)
                    or ranks.error_kind == WCL_ERROR_RESTRICTED
                ),
                error_kind=ranks.error_kind,
            )
        self._refresh_auth_label()

    def _record_raid_boss_connection_status(
        self,
        fetched_identity: _FetchIdentity,
        _rows: dict[str, list[dict[str, object]]],
        error: str,
        error_kind: str,
    ) -> None:
        if self._closed or (
            fetched_identity.runtime_generation != self._wcl_runtime_generation
        ) or not _operation_owns_route(fetched_identity, self._raid_boss_fetch_waiters_by_target):
            return
        record_api_result = getattr(self._wcl_client, "record_api_result", None)
        if callable(record_api_result):
            record_api_result(
                succeeded=(
                    not bool(error)
                    or isinstance(_rows, RaidBossDetails) and _rows.not_found
                ),
                error_kind=error_kind,
            )
        self._refresh_auth_label()

    def _launch_raid_boss_fetch_if_needed(self, applicant: Applicant) -> bool:
        if self._closed:
            return False
        resolved = self._current_raid_boss_fetch_for(applicant)
        if resolved is None:
            return False
        identity, charname = resolved
        identity = replace(identity, cache_publication_epoch=getattr(self._cache, "publication_epoch", None))
        cached = self._cache.get_raid_boss_details(
            charname,
            identity.server_slug,
            identity.region,
            identity.spec_id,
            identity.metric_role,
            identity.metric_preferences,
        )
        if cached is not None:
            self._on_raid_boss_fetch_done(identity, cached, "")
            return True
        if self._raid_boss_fetch_blocked_by_failure(identity):
            return False
        if self._is_fetch_in_flight_for_raid_details(identity):
            return False
        if self._coalesce_raid_boss_fetch_if_target_in_flight(identity):
            self._refresh_quota_label()
            return True
        identity = replace(identity, operation=FetchOperation(),
                           cache_publication_epoch=getattr(self._cache, "publication_epoch", None))
        self._mark_raid_boss_fetch_in_flight(identity)
        self._mark_raid_boss_fetch_waiting_on_target(identity)
        task = _RaidBossFetchTask(identity, charname, self._wcl_client, self._cache)
        task.signals.networkDone.connect(self._record_raid_boss_connection_status)
        task.signals.done.connect(self._on_raid_boss_fetch_done)
        if self._pool is not None:
            # WHY: terminal shutdown may have begun between the entry guard
            # and this point (queued retry/signal) — never start new work
            # after shutdown_fetches() discarded the pool.
            if self._closed:
                return False
            self._pool.start(task)
            self._refresh_quota_label()
            self._update_quota_polling()
        return True

    def _row_source_for(self, applicant: Applicant) -> str:
        if self._state.party_members.get(applicant.applicant_id) is applicant:
            return "party"
        return "applicants"

    def _row_for_fetch_identity(self, identity: _FetchIdentity) -> Applicant | None:
        if identity.row_source == "party":
            return self._state.party_members.get(identity.applicant_id)
        return self._state.applicants.get(identity.applicant_id)

    def _current_fetch_identity_for(
        self, applicant: Applicant
    ) -> _FetchIdentity | None:
        resolved = _fetch_identity_for_applicant(
            applicant,
            self._state.player.full_name,
            self._wcl_client.region,
            self._metric_preferences,
            self._wcl_runtime_generation,
            self._listing_session_generation,
            row_source=self._row_source_for(applicant),
        )
        if resolved is None:
            return None
        identity, _ = resolved
        return identity

    def _launch_fetch(self, applicant: Applicant) -> None:
        if self._closed:
            return
        if not self._metric_preferences.any_enabled:
            applicant.clear_wcl_data(fetch_status="ready")
            return
        resolved = _fetch_identity_for_applicant(
            applicant,
            self._state.player.full_name,
            self._wcl_client.region,
            self._metric_preferences,
            self._wcl_runtime_generation,
            self._listing_session_generation,
            row_source=self._row_source_for(applicant),
        )
        if resolved is None:
            applicant.fetch_status = "error"
            applicant.error_message = "missing realm"
            applicant.wcl_error_kind = ""
            return  # caller (on_applicant_added/_updated) refreshes table after
        identity, charname = resolved
        identity = replace(identity, cache_publication_epoch=getattr(self._cache, "publication_epoch", None))
        if not identity.metric_preferences.any_enabled:
            applicant.clear_wcl_data(fetch_status="ready")
            return
        if self._is_fetch_in_flight_for(identity):
            return  # avoid duplicate concurrent fetches for the same WCL scope
        cached, cached_identity = _read_cached_ranks(self._cache, identity, charname)
        if cached is not None:
            self._on_fetch_done(cached_identity, cached)
            return
        applicant.fetch_status = "loading"
        applicant.error_message = ""
        applicant.wcl_error_kind = ""
        if self._coalesce_fetch_if_target_in_flight(identity):
            self._refresh_quota_label()
            self._update_quota_polling()
            return
        identity = replace(identity, operation=FetchOperation(),
                           cache_publication_epoch=getattr(self._cache, "publication_epoch", None))
        self._mark_fetch_in_flight(identity)
        self._mark_fetch_waiting_on_target(identity)
        task = _FetchTask(identity, charname, self._wcl_client, self._cache)
        task.signals.networkDone.connect(self._record_fetch_connection_status)
        task.signals.done.connect(self._on_fetch_done)
        if self._pool is not None:
            # WHY: terminal shutdown may have begun between the entry guard
            # and this point (queued retry/signal) — never start new work
            # after shutdown_fetches() discarded the pool.
            if self._closed:
                return
            _log.debug(
                "WCL fetch queued: %s-%s region=%s spec=%s role=%s prefs=%s "
                "in_flight=%d",
                charname,
                identity.server_slug,
                identity.region,
                identity.spec_id,
                identity.metric_role,
                identity.metric_preferences.cache_key(),
                len(self._fetches_in_flight),
            )
            self._pool.start(task)
            self._refresh_quota_label()
            self._update_quota_polling()

    def _on_fetch_done(
        self,
        fetched_identity: _FetchIdentity,
        ranks: CharacterRanks,
    ) -> None:
        if self._closed or not _operation_owns_route(fetched_identity, self._fetch_waiters_by_target):
            return
        if ranks.not_found or not ranks.error or ranks.error_kind == WCL_ERROR_RESTRICTED:
            negative = _negative_response_identity(self._cache, replace(fetched_identity, response_publication_epoch=None))
            if negative.response_publication_epoch is not None:
                fetched_identity = negative
                ranks = replace(CharacterRanks.empty(), not_found=True)
        if (fetched_identity.cache_publication_epoch is not None or fetched_identity.response_publication_epoch is not None) and (
            ranks.not_found or not ranks.error or ranks.error_kind == WCL_ERROR_RESTRICTED
        ):
            getter = getattr(self._cache, "get", None)
            current = None
            if callable(getter):
                generation = getattr(self._cache, "generation", None)
                current, current_identity = _read_cached_ranks(self._cache, fetched_identity)
                if getattr(self._cache, "generation", None) != generation:
                    current = None
            if isinstance(current, CharacterRanks):
                ranks = current
                fetched_identity = current_identity
            elif not _cache_response_may_be_delivered(
                self._cache, fetched_identity, raid_details=False, not_found=ranks.not_found,
            ):
                ranks = _unavailable_ranks(fetched_identity.metric_preferences)
        if ranks.not_found:
            fetched_identity = _negative_response_identity(self._cache, fetched_identity)
        was_current = (
            self._fetches_in_flight.get(fetched_identity.storage_key)
            == fetched_identity
        )
        waiters = self._fetch_waiters_by_target.pop(
            _fetch_completion_route_key(fetched_identity, self._fetch_waiters_by_target),
            None,
        )
        if waiters is not None:
            operations = {waiter.operation for waiter in waiters.values()}
            if fetched_identity.operation is None:
                waiters.setdefault(fetched_identity.storage_key, fetched_identity)
            try:
                for waiter_identity in list(waiters.values()):
                    current = self._fetches_in_flight.get(waiter_identity.storage_key)
                    if waiter_identity.operation is not None and (
                        current is None or current != waiter_identity
                        or current.operation is not waiter_identity.operation
                    ):
                        continue
                    self._on_fetch_done(replace(waiter_identity, operation=None,
                                               cache_publication_epoch=fetched_identity.cache_publication_epoch,
                                               response_publication_epoch=fetched_identity.response_publication_epoch), ranks)
            finally:
                for operation in operations:
                    if operation is not None:
                        operation.retire()
            return
        if was_current:
            self._discard_fetch_by_storage_key(fetched_identity.storage_key)
        self._refresh_quota_label()
        self._update_quota_polling()
        applicant = self._row_for_fetch_identity(fetched_identity)
        if applicant is None:
            return
        # P2: the completion decision lives in overlay_fetch; the window keeps
        # waiter fan-out (above), quota/row bookkeeping, and Applicant mutation.
        current = None
        if self._metric_preferences.any_enabled:
            current = _fetch_identity_for_applicant(
                applicant,
                self._state.player.full_name,
                self._wcl_client.region,
                self._metric_preferences,
                self._wcl_runtime_generation,
                self._listing_session_generation,
                row_source=fetched_identity.row_source,
            )
        action = _overlay_fetch.reconcile_fetch_done(
            applicant=applicant,
            fetched_identity=fetched_identity,
            current=current,
            was_current=was_current,
            ranks=ranks,
            metrics_enabled=self._metric_preferences.any_enabled,
        ).action
        if action == "no_row":
            return
        if action == "metrics_disabled":
            applicant.clear_wcl_data(fetch_status="ready")
            self._sync_delegate_and_panel()
            return
        if action == "missing_realm":
            applicant.clear_wcl_data(fetch_status="error")
            applicant.error_message = "missing realm"
            applicant.wcl_error_kind = ""
            self._sync_delegate_and_panel()
            return
        assert current is not None
        current_identity, _ = current
        if action == "current_prefs_disabled":
            applicant.clear_wcl_data(fetch_status="ready")
            self._sync_delegate_and_panel()
            return
        if action == "already_current":
            return
        if action in {"stale_terminal", "stale_relaunch"}:
            if action == "stale_terminal":
                self._sync_delegate_and_panel()
                return
            if not self._is_fetch_in_flight_for(
                current_identity
            ) and not applicant.wcl_data_covers(current_identity.metric_preferences):
                applicant.clear_wcl_data()
                self._launch_fetch(applicant)
            self._sync_delegate_and_panel()
            return
        if ranks.not_found:
            self._apply_character_not_found(fetched_identity)
            applicant.clear_wcl_data(fetch_status="not_found")
            applicant.error_message = ""
            applicant.wcl_error_kind = ""
        elif ranks.error_kind == WCL_ERROR_RESTRICTED:
            current_manual = self._retract_raid_detail_privacy(fetched_identity, ranks.availability, aggregate=True)
            baseline = fetched_identity.cache_publication_epoch
            protected = {
                key for key, epoch in applicant.raid_boss_publication_epochs.items()
                if baseline is not None and epoch > baseline
            } | current_manual
            protected_rows = {key: [dict(row) for row in applicant.raid_boss_parses.get(key, [])]
                              for key in protected if key in applicant.raid_boss_parses}
            protected_states = {key: applicant.raid_boss_availability[key] for key in protected
                                if key in applicant.raid_boss_availability}
            protected_epochs = {key: epoch for key, epoch in applicant.raid_boss_publication_epochs.items()
                                if key in protected}
            applicant.clear_wcl_data(fetch_status="restricted")
            applicant.error_message = ranks.error
            applicant.wcl_error_kind = WCL_ERROR_RESTRICTED
            applicant.wcl_availability = dict(ranks.availability)
            applicant.wcl_metric_preferences = fetched_identity.metric_preferences
            applicant.project_wcl_data_to_preferences(current_identity.metric_preferences)
            applicant.raid_boss_parses.update(protected_rows)
            applicant.raid_boss_availability.update(protected_states)
            applicant.raid_boss_publication_epochs.update(protected_epochs)
        elif ranks.error:
            applicant.clear_wcl_data(fetch_status="error")
            applicant.error_message = ranks.error
            applicant.wcl_error_kind = ranks.error_kind
            self._schedule_wcl_retry()
        else:
            applicant.fetch_status = "ready"
            applicant.error_message = ""
            applicant.wcl_error_kind = ""
            applicant.wcl_metric_preferences = fetched_identity.metric_preferences
            applicant.wcl_availability = dict(ranks.availability)
            self._retract_raid_detail_privacy(fetched_identity, ranks.availability, aggregate=True)
            applicant.raid_normal = ranks.raid_normal
            applicant.raid_evidence = {
                difficulty: dict(evidence)
                for difficulty, evidence in ranks.raid_evidence.items()
            }
            applicant.raid_heroic = ranks.raid_heroic
            applicant.raid_mythic = ranks.raid_mythic
            applicant.raid_normal_median = ranks.raid_normal_median
            applicant.raid_heroic_median = ranks.raid_heroic_median
            applicant.raid_mythic_median = ranks.raid_mythic_median
            applicant.mplus_dps = ranks.mplus_dps
            applicant.mplus_hps = ranks.mplus_hps
            applicant.mplus_dps_median = ranks.mplus_dps_median
            applicant.mplus_hps_median = ranks.mplus_hps_median

            # Convert DungeonPerf → list[dict] for cross-module storage
            # (Applicant lives in state.py without WCL dependency).
            def _dungeon_perf_dict(d) -> dict:
                return {
                    "name": d.name,
                    "parse_percent": d.parse_percent,
                    "median_percent": d.median_percent,
                    "key_level": d.key_level,
                    "run_count": d.run_count,
                    "brackets": [
                        {
                            "key_level": b.key_level,
                            "parse_percent": b.parse_percent,
                            "median_percent": b.median_percent,
                            "run_count": b.run_count,
                        }
                        for b in d.brackets
                    ],
                }

            applicant.mplus_dps_breakdown = [
                _dungeon_perf_dict(d) for d in ranks.mplus_dps_breakdown
            ]
            applicant.mplus_hps_breakdown = [
                _dungeon_perf_dict(d) for d in ranks.mplus_hps_breakdown
            ]
            applicant.project_wcl_data_to_preferences(
                current_identity.metric_preferences
            )
        # Re-sort: this fetch may have produced a new M+ value that changes the
        # applicant's row position. _refresh_table ends with sync — so a pinned
        # panel showing this applicant rebuilds its HTML automatically here.
        # Don't add another _refresh_panel call — single bookkeeping point.
        self._schedule_overlay_refresh(update_title=False)

    def _on_raid_boss_fetch_done(
        self,
        fetched_identity: _FetchIdentity,
        rows: dict[str, list[dict[str, object]]],
        error: str,
        error_kind: str = "",
    ) -> None:
        if self._closed or not _operation_owns_route(fetched_identity, self._raid_boss_fetch_waiters_by_target):
            return
        verified_not_found = isinstance(rows, RaidBossDetails) and rows.not_found
        if not error or verified_not_found:
            negative = _negative_response_identity(self._cache, replace(fetched_identity, response_publication_epoch=None))
            if negative.response_publication_epoch is not None:
                fetched_identity = negative
                rows = RaidBossDetails({}, not_found=True)
                error, error_kind = "Character not found on Warcraft Logs", "not_found"
                verified_not_found = True
        if verified_not_found:
            getter = getattr(self._cache, "get", None)
            latest = _read_cached_ranks(self._cache, fetched_identity)[0] if callable(getter) else None
            if isinstance(latest, CharacterRanks) and latest.not_found:
                fetched_identity = _negative_response_identity(self._cache, fetched_identity)
            elif not _cache_response_may_be_delivered(
                self._cache, fetched_identity, raid_details=True, not_found=True,
            ):
                rows, error, error_kind = {}, "Boss details changed; load them again.", _RAID_DETAIL_SUPERSEDED
                verified_not_found = False
        if not error and (
            fetched_identity.cache_publication_epoch is not None
            or isinstance(rows, RaidBossDetails) and rows.publication_epochs
        ):
            getter = getattr(self._cache, "get_raid_boss_details", None)
            current_rows = None
            if callable(getter):
                current_rows = getter(
                    fetched_identity.charname_key, fetched_identity.server_slug,
                    fetched_identity.region, fetched_identity.spec_id,
                    fetched_identity.metric_role, fetched_identity.metric_preferences,
                )
            if isinstance(current_rows, RaidBossDetails):
                rows = current_rows
            else:
                projected = _raid_rows_for_delivery(self._cache, fetched_identity, rows)
                if projected is None:
                    rows, error, error_kind = {}, "Boss details changed; load them again.", _RAID_DETAIL_SUPERSEDED
                else:
                    rows = projected
        waiters = self._raid_boss_fetch_waiters_by_target.pop(
            _fetch_completion_route_key(fetched_identity, self._raid_boss_fetch_waiters_by_target),
            None,
        )
        if waiters is not None:
            operations = {waiter.operation for waiter in waiters.values()}
            if fetched_identity.operation is None:
                waiters.setdefault(fetched_identity.storage_key, fetched_identity)
            try:
                for waiter_identity in list(waiters.values()):
                    current = self._raid_boss_fetches_in_flight.get(waiter_identity.storage_key)
                    if waiter_identity.operation is not None and (
                        current is None or current != waiter_identity
                        or current.operation is not waiter_identity.operation
                    ):
                        continue
                    self._on_raid_boss_fetch_done(
                        replace(waiter_identity, operation=None,
                                cache_publication_epoch=fetched_identity.cache_publication_epoch,
                                response_publication_epoch=fetched_identity.response_publication_epoch),
                        rows, error, error_kind
                    )
            finally:
                for operation in operations:
                    if operation is not None:
                        operation.retire()
            return
        self._discard_raid_boss_fetch_if_current(fetched_identity)
        self._refresh_quota_label()
        self._update_quota_polling()
        applicant = self._row_for_fetch_identity(fetched_identity)
        if applicant is None:
            return
        current = _fetch_identity_for_applicant(
            applicant,
            self._state.player.full_name,
            self._wcl_client.region,
            self._raid_detail_preferences(),
            self._wcl_runtime_generation,
            self._listing_session_generation,
            row_source=fetched_identity.row_source,
        )
        if current is None:
            return
        current_identity, _ = current
        if not current_identity.metric_preferences.any_enabled:
            return
        if not _same_fetch_target_except_preferences(
            current_identity, fetched_identity
        ) or not fetched_identity.metric_preferences.covers(
            current_identity.metric_preferences
        ):
            self._sync_delegate_and_panel()
            return
        if error:
            if verified_not_found:
                self._apply_character_not_found(fetched_identity)
            if error_kind == _RAID_DETAIL_SUPERSEDED:
                baseline = fetched_identity.cache_publication_epoch
                for difficulty, enabled in (
                    ("N", current_identity.metric_preferences.raid_normal),
                    ("H", current_identity.metric_preferences.raid_heroic),
                    ("M", current_identity.metric_preferences.raid_mythic),
                ):
                    if not enabled or (baseline is not None
                                       and applicant.raid_boss_publication_epochs.get(difficulty, -1) > baseline):
                        continue
                    applicant.raid_boss_parses.pop(difficulty, None)
                    if applicant.raid_boss_availability.get(difficulty) != "restricted":
                        applicant.raid_boss_availability[difficulty] = "unavailable"
            self._record_raid_boss_fetch_failure(fetched_identity, error_kind, error)
            _log.debug(
                "WCL raid boss detail fetch failed: %s kind=%s",
                error,
                error_kind or "unknown",
            )
            self._sync_delegate_and_panel()
            return
        self._raid_boss_fetch_failures.pop(
            _raid_boss_fetch_failure_key(fetched_identity),
            None,
        )
        if applicant.fetch_status == "not_found":
            applicant.fetch_status = "ready"
            applicant.error_message = ""
            applicant.wcl_error_kind = ""
        if isinstance(rows, RaidBossDetails):
            for difficulty, scope in (("N", "raid_normal"), ("H", "raid_heroic"), ("M", "raid_mythic")):
                if rows.availability.get(difficulty) == "restricted":
                    proof = replace(fetched_identity, cache_publication_epoch=rows.publication_epochs.get(
                        difficulty, fetched_identity.cache_publication_epoch,
                    ))
                    self._retract_raid_detail_privacy(proof, {scope: "restricted"}, aggregate=False)
        previous_rows = applicant.raid_boss_parses
        previous_availability = applicant.raid_boss_availability
        previous_receipts = applicant.raid_boss_publication_epochs
        applicant.raid_boss_parses = {}
        applicant.raid_boss_availability = {}
        applicant.raid_boss_publication_epochs = {}
        for difficulty, enabled in (
            ("N", current_identity.metric_preferences.raid_normal),
            ("H", current_identity.metric_preferences.raid_heroic),
            ("M", current_identity.metric_preferences.raid_mythic),
        ):
            if enabled:
                availability = (
                    rows.availability.get(difficulty) if isinstance(rows, RaidBossDetails)
                    else "available"
                )
                if availability is not None:
                    applicant.raid_boss_availability[difficulty] = availability
                previous_receipt = previous_receipts.get(difficulty)
                if (availability == "unavailable" and previous_receipt is not None
                        and previous_availability.get(difficulty) in {"available", "partial"}):
                    scoped = MetricPreferences(mplus=False, raid_normal=difficulty == "N",
                                               raid_heroic=difficulty == "H", raid_mythic=difficulty == "M")
                    if _cache_response_may_be_delivered(
                        self._cache, replace(fetched_identity, metric_preferences=scoped,
                                             cache_publication_epoch=previous_receipt, response_publication_epoch=None),
                        raid_details=True, not_found=False,
                    ):
                        applicant.raid_boss_parses[difficulty] = [dict(row) for row in previous_rows.get(difficulty, [])]
                        applicant.raid_boss_availability[difficulty] = previous_availability[difficulty]
                        applicant.raid_boss_publication_epochs[difficulty] = previous_receipt
                        continue
                if isinstance(rows, RaidBossDetails) and difficulty in rows.publication_epochs:
                    applicant.raid_boss_publication_epochs[difficulty] = rows.publication_epochs[difficulty]
                if availability in UNUSABLE_AVAILABILITY_STATES:
                    continue
                applicant.raid_boss_parses[difficulty] = [
                    dict(row) for row in rows.get(difficulty, [])
                ]
        self._sync_delegate_and_panel()

    def _is_fetch_in_flight_for_raid_details(self, identity: _FetchIdentity) -> bool:
        return _tracked_fetch_covers(identity, self._raid_boss_fetches_in_flight)

    def _raid_boss_fetch_blocked_by_failure(self, identity: _FetchIdentity) -> bool:
        return self._raid_boss_fetch_failure_state(identity) is not None

    def _record_raid_boss_fetch_failure(
        self, identity: _FetchIdentity, error_kind: str, error: str = ""
    ) -> None:
        key = _raid_boss_fetch_failure_key(identity)
        if error_kind in _RETRYABLE_WCL_ERROR_KINDS:
            retry_delay_ms = max(
                WCL_RETRY_BATCH_DELAY_MS,
                int(self._wcl_client.retry_block_remaining_seconds() * 1000)
                + WCL_RETRY_CUSHION_MS,
            )
            retry_after = retry_delay_ms / 1000.0
            self._raid_boss_fetch_failures[key] = _RaidBossFetchFailure(
                expires_at=time.monotonic() + retry_after,
                error_kind=error_kind,
                message=error,
            )
            self._schedule_raid_boss_retry(retry_delay_ms)
            return
        self._raid_boss_fetch_failures[key] = _RaidBossFetchFailure(
            expires_at=None,
            error_kind=error_kind,
            message=error,
        )

    def _compute_title_key(self) -> tuple:
        """Cheap fingerprint of everything _update_title renders.

        L10: the title scan runs per flush; identical fingerprints skip the
        Qt writes. Role pairs (not just counts) keep filter-aware
        "(visible / total)" counts exact across role changes."""
        listing = self._effective_listing()
        if self._active_tab == "party":
            roles = tuple(
                sorted(
                    (member_id, member.role)
                    for member_id, member in self._state.party_members.items()
                )
            )
        else:
            roles = tuple(
                sorted(
                    (applicant_id, applicant.role)
                    for applicant_id, applicant in self._state.applicants.items()
                )
            )
        return (
            self._active_tab,
            _listing_render_key(listing),
            _listing_render_key(self._last_raid_listing),
            roles,
            self._manual_target_key,
            self._can_apply_manual_target_key(),
            tuple(sorted(self._role_filter)),
        )

    def _update_title(self) -> None:
        cache_key = self._compute_title_key()
        if cache_key == self._title_cache_key:
            return
        self._title_cache_key = cache_key
        self._tab_bar.set_counts(
            applicants=_application_count(self._state.applicants),
            party=len(self._state.party_members),
        )
        self._sync_target_key_control()
        if self._active_tab == "party":
            n = len(self._state.party_members)
            if self._is_filter_active():
                n_visible = sum(
                    1
                    for member in self._state.party_members.values()
                    if member.role in self._role_filter
                )
                count_str = f"({n_visible} / {n})"
            else:
                count_str = f"({n})"
            listing = self._effective_listing()
            if listing is not None:
                level = (
                    f" +{listing.key_level}"
                    if detect_listing_context(listing) == CONTEXT_MPLUS else ""
                )
                dn = listing.dungeon_name
                generic = (
                    (not dn)
                    or dn == "?"
                    or dn.lower()
                    in (
                        "mythic+",
                        "mythic plus",
                    )
                )
                if generic:
                    title = f"Party{level} {count_str}"
                else:
                    title = f"Party — {dn}{level} {count_str}"
            else:
                title = f"Party {count_str}"
            self._title_bar.setTitleContext(title, _format_listing_tooltip(listing))
            return
        listing = self._effective_listing()
        n = _application_count(self._state.applicants)
        # Filter-aware count: show (visible / total) when filter actually
        # hides applications; plain (total) otherwise. Single helper avoids the
        # ambiguity of "(20)" when 15 are hidden.
        if self._is_filter_active():
            visible_raw_ids = self._role_filter_visible_raw_ids()
            n_visible = len(visible_raw_ids)
            count_str = f"({n_visible} / {n})"
        else:
            count_str = f"({n})"
        if listing is not None:
            listing_context = detect_listing_context(listing)
            title_prefix = "Applicants"
            if listing_context == CONTEXT_RAID:
                title_prefix = "Raid Applicants"
            elif can_be_keystone_listing(listing.category_id, listing.difficulty_id):
                title_prefix = "M+ Applicants"
            level = (
                f" +{listing.key_level}"
                if listing_context == CONTEXT_MPLUS and listing.key_level > 0
                else ""
            )
            # Skip the dungeon-name segment when it's just the generic LFG
            # activity name "Mythic+" (host listed "any keystone" rather than a
            # specific dungeon). "M+ Applicants — Mythic+ (12)" is redundant —
            # collapse to "M+ Applicants (12)" or "M+ Applicants +12 (3)".
            dn = listing.dungeon_name
            generic = (not dn) or dn == "?" or dn.lower() in ("mythic+", "mythic plus")
            if generic:
                title = f"{title_prefix}{level} {count_str}"
            else:
                title = f"{title_prefix} — {dn}{level} {count_str}"
        else:
            title = f"M+ Applicants {count_str}"
        # Listing tooltip — host's listing_name + comment from in-game LFG UI.
        # Read by eventFilter title-label branch on hover.
        listing_tooltip = _format_listing_tooltip(listing)
        self._title_bar.setTitleContext(title, listing_tooltip)

    def _persist_geometry(self) -> None:
        g = self.geometry()
        extra = self._panel_anchor_extra_height
        y_offset = self._panel_anchor_y_offset
        save_geometry(
            self._config_dir,
            WindowGeometry(
                g.x(),
                g.y() + y_offset,
                g.width(),
                max(self.minimumHeight(), g.height() - extra),
            ),
        )

    def flush_geometry(self) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._persist_geometry()

    # ─── overrides ─────

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # type: ignore[override]
        """Routes tooltip events through QToolTip.showText(), AND handles
        hover-bookkeeping events on the table viewport + WindowDeactivate on self.

        Branches A/B/E handle ToolTip rendering (header column legends, title-
        bar listing tooltip, action buttons) — kept after refactor since Qt's
        standard tooltip path silently fails on this overlay's translucent flag
        combo. Tooltip branches return True to consume the event.

        Branches C/D handle row-hover panel state:
        - C: viewport Leave → clear hover; viewport MouseMove over empty area
          (rowAt(y) < 0) → clear hover.
        - D: WindowDeactivate (Alt-Tab away) → clear hover, KEEP pin.

        Hover/window branches return False so Qt continues normal processing
        after our bookkeeping runs."""
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QHelpEvent

        if not hasattr(self, "_table"):
            return super().eventFilter(obj, event)

        if (
            event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange)
            and hasattr(self, "_column_remeasure_pending")
            and obj in (self._table, self._table.horizontalHeader())
        ):
            self._metric_column_widths_dirty = True
            # Cell-width cache keys off font strings; font changes rebuild it
            # via the measurement-key path in _auto_size_metric_columns.
            self._column_metrics_cache.clear()
            self._metric_cell_width_cache.clear()
            if not self._column_remeasure_pending:
                self._column_remeasure_pending = True
                QTimer.singleShot(0, self._auto_size_metric_columns)

        if (
            event is not None
            and event.type() == QEvent.Type.ToolTip
            and isinstance(event, QHelpEvent)
        ):
            # Branch A — header viewport (column header tooltips).
            header = self._table.horizontalHeader()
            if header is not None and obj is header.viewport():
                col = header.logicalIndexAt(event.pos())
                tip = ""
                if 0 <= col < self._table.columnCount():
                    item = self._table.horizontalHeaderItem(col)
                    if item is not None:
                        tip = item.toolTip()
                return _render_tooltip(obj, tip, event.globalPos())
            # M+ cells explain the selected dungeon population through the
            # same screen-parented path as the panel and column legends.
            if obj is self._table.viewport() and self._table.columnAt(event.pos().x()) == COL_MPLUS:
                item = self._table.itemAt(event.pos())
                return _render_tooltip(obj, item.toolTip() if item is not None else "", event.globalPos())
            # Branch B — title-bar label (listing tooltip). Independent from
            # Branch A: only one matches per call by `obj is` identity.
            if obj is self._title_bar.title_label:
                return _render_tooltip(
                    obj, self._title_bar.title_label.toolTip(), event.globalPos()
                )
            # Branch E — action controls and panel status text. Long centered
            # errors rely on this bypass because their visible text is bounded.
            # Identity match only: objectName/text can change without affecting
            # which child widgets need the translucent-overlay tooltip bypass.
            if isinstance(obj, QWidget) and any(
                obj is widget for widget in self._action_tooltip_widgets
            ):
                return _render_tooltip(obj, obj.toolTip(), event.globalPos())
        # Branch C — table viewport Leave / MouseMove (hover bookkeeping).
        table_vp = self._table.viewport()
        if event is not None and table_vp is not None and obj is table_vp:
            if event.type() == QEvent.Type.Leave:
                # Qt can emit Leave while the overlay is resizing upward to
                # make room for the expanded info panel. Re-resolve from the
                # global cursor before clearing, otherwise hover can oscillate
                # between detailed and placeholder states.
                if self._keyboard_preview_active:
                    return False
                new_id = self._resolve_hover_from_cursor()
                if new_id != self._hover_id:
                    if new_id is None:
                        self._reset_panel_height_reservation()
                    self._hover_id = new_id
                    self._hover_by_tab[self._active_tab] = new_id
                    self._sync_delegate_and_panel()
            elif event.type() == QEvent.Type.MouseMove:
                # event has position() in Qt6 (returns QPointF).
                pos = event.position().toPoint()  # type: ignore[attr-defined]
                if self._keyboard_preview_active:
                    row = self._table.rowAt(pos.y())
                    new_id = self._resolve_hover_from_cursor()
                    if (
                        new_id is None
                        and 0 <= row < len(self._id_by_row)
                        and not self._table.isRowHidden(row)
                    ):
                        new_id = self._id_by_row[row]
                    self._keyboard_preview_active = False
                    if new_id is None:
                        self._reset_panel_height_reservation()
                    self._hover_id = new_id
                    self._hover_by_tab[self._active_tab] = new_id
                    self._sync_delegate_and_panel()
                # Cursor over the empty area below the last row → clear hover.
                # Re-resolve from the global cursor first because a panel height
                # change can move the window between Qt's local event coordinate
                # calculation and this filter, briefly making a valid hover look
                # like empty local space.
                if self._table.rowAt(pos.y()) < 0 and self._hover_id is not None:
                    new_id = self._resolve_hover_from_cursor()
                    if new_id != self._hover_id:
                        if new_id is None:
                            self._reset_panel_height_reservation()
                        self._hover_id = new_id
                        self._hover_by_tab[self._active_tab] = new_id
                        self._sync_delegate_and_panel()
            return False  # never consume — let Qt continue normal processing
        # Branch D — Alt-Tab away from window.
        if (
            event is not None
            and obj is self
            and event.type() == QEvent.Type.WindowDeactivate
        ):
            self._clear_transient_interaction_preview()
            return False
        return super().eventFilter(obj, event)

    def showEvent(self, event):  # type: ignore[override]
        self._clamp_runtime_geometry()
        self._collapsed_to_launcher = False
        # Toggle UX: the badge stays visible while the overlay is open (kept
        # at its saved position so a second badge click closes the window).
        self._ensure_launcher_visible_for_open_overlay()
        self._launcher.set_overlay_open(True)
        super().showEvent(event)
        # Mouse may have moved while window was hidden — drop stale hover.
        # Pin survives intentionally (it's persistent user state), but hover is
        # transient for every tab and must not resurrect from an inactive tab.
        had_transient_preview = (
            self._hover_id is not None
            or any(self._hover_by_tab.values())
            or self._keyboard_preview_active
        )
        self._hover_id = None
        self._keyboard_preview_active = False
        for tab_key in self._hover_by_tab:
            self._hover_by_tab[tab_key] = None
        self._reset_panel_height_reservation()
        if had_transient_preview:
            self._sync_delegate_and_panel()
        QTimer.singleShot(0, self._apply_panel_height_above_table)
        # Defer cursor-resolve to next event-loop tick: showEvent fires BEFORE
        # the show actually completes (Qt hasn't laid out the table viewport
        # yet, so viewport().rect() is zero-sized). singleShot(0, ...) runs
        # after Qt's layout pass, so rowAt(y) returns the row under the cursor
        # if the window pops up under a stationary mouse — no wiggle required.
        QTimer.singleShot(0, self._reresolve_hover_from_cursor)

    def moveEvent(self, event):
        super().moveEvent(event)
        if not self._suppress_geometry_persist:
            self._save_timer.start()

    def resizeEvent(self, event):
        self._handling_resize = True
        try:
            super().resizeEvent(event)
            if hasattr(self, "_metric_minimum_geometry_ready") and self._metric_minimum_geometry_ready:
                needed = self._measured_metric_window_width()
                screen = self.screen()
                available = screen.availableGeometry().width() if screen is not None else self.width()
                if needed is not None and self.width() >= min(needed, max(USER_MIN_WINDOW_WIDTH, available)):
                    self._apply_metric_minimum_width()
                self._sync_metric_stretch_mode()
            if hasattr(self, "_status_layout"):
                self._reflow_status_row(event.size().width())
            if hasattr(self, "_panel"):
                QTimer.singleShot(0, lambda: self._apply_panel_height_above_table(allow_window_resize=False))
            if self._suppress_geometry_persist:
                return
            self._save_timer.start()
            # Geometry change can shift cells under a stationary cursor without
            # firing cellEntered — re-resolve hover from cursor position.
            self._reresolve_hover_from_cursor()
        finally:
            self._handling_resize = False

    def hideEvent(self, event):
        self._sort_menu.close()
        super().hideEvent(event)

    def closeEvent(self, event):
        if self._closed:
            super().closeEvent(event)
            return
        # WHY: Alt+F4 is another user request to hide the tray-owned overlay,
        # not application shutdown. Keeping the window live lets later
        # snapshots refresh it and lets the tray restore the same instance.
        self.flush_geometry()
        self.collapse_to_launcher()
        event.ignore()

    def _begin_terminal_shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        for storage_key in list(self._fetches_in_flight):
            self._discard_fetch_by_storage_key(storage_key)
        for storage_key in list(self._raid_boss_fetches_in_flight):
            self._discard_raid_boss_fetch_by_storage_key(storage_key)
        self._foreground_timer.stop()
        self._quota_timer.stop()
        self._wcl_retry_timer.stop()
        self._raid_boss_retry_timer.stop()
        self._stop_foreground_hook()
        self.flush_geometry()
        self.hide()
        self._launcher.hide()
        self._launcher.close()

    def shutdown_fetches(self) -> bool:
        """Begin terminal teardown, discard queued work, and drain active fetches."""
        self._begin_terminal_shutdown()
        if self._fetch_shutdown_result is not None:
            return self._fetch_shutdown_result
        pool = self._pool
        if pool is None:
            self._fetch_shutdown_result = True
        else:
            # WHY: pool.clear() only discards queued runnables — in-flight
            # network tasks keep running. Closing the WCL client tears the
            # shared httpx client so stuck network waits fail fast instead
            # of hanging the bounded drain below.
            close_client = getattr(self._wcl_client, "close", None)
            if callable(close_client):
                try:
                    close_client()
                except Exception:  # noqa: BLE001 - terminal cleanup boundary
                    _log.warning("Could not close WCL client during fetch shutdown.")
            pool.clear()
            drained = pool.waitForDone(_FETCH_SHUTDOWN_TIMEOUT_MS)
            if not drained:
                _log.warning(
                    "WCL fetch pool did not drain within %dms during shutdown; "
                    "continuing quit without waiting for stragglers.",
                    _FETCH_SHUTDOWN_TIMEOUT_MS,
                )
            self._fetch_shutdown_result = drained
        return self._fetch_shutdown_result


# ───────────────────────────────────────────────────────────────────
# Geometry helper


def _normalize_loaded_geometry(geo: WindowGeometry) -> WindowGeometry:
    """Migrate saved geometry that came from wider pre-compact layouts."""
    if geo.layout_version >= WINDOW_GEOMETRY_LAYOUT_VERSION:
        return geo
    if LEGACY_COMPACT_WINDOW_WIDTH < geo.w <= 780:
        height = DEFAULT_WINDOW_HEIGHT if 420 <= geo.h <= 580 else geo.h
        return WindowGeometry(
            geo.x,
            geo.y,
            DEFAULT_WINDOW_WIDTH,
            height,
            WINDOW_GEOMETRY_LAYOUT_VERSION,
        )
    return WindowGeometry(geo.x, geo.y, geo.w, geo.h, WINDOW_GEOMETRY_LAYOUT_VERSION)


def _native_left_mouse_button_down() -> bool:
    if sys.platform != "win32":
        return False
    try:
        windll = getattr(ctypes, "windll")
        state = windll.user32.GetAsyncKeyState(VK_LBUTTON)
    except (AttributeError, OSError):
        return False
    return bool(state & 0x8000)


def _clamp_geometry_to_screen(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    min_visible_px: int = 80,
    use_available_geometry: bool = True,
    preserve_grabbable_geometry: bool = False,
    grabbable_height_px: int = 28,
) -> tuple[int, int, int, int]:
    """Clamp window rect to a visible screen. Picks first screen whose
    geometry intersects the saved rect by ≥80px on each axis (ensures the
    title bar is visibly grabbable, not just a 1-pixel sliver). Falls back
    to centering on primary screen.

    Why: Qt's setGeometry happily places windows at any coordinates including
    far off the visible desktop (e.g. (3000, 0) when a previous monitor at
    that position is now disconnected). The window would render but be
    invisible — looks identical to "overlay broken" from user's POV."""
    return clamp_geometry_to_screens(
        x,
        y,
        w,
        h,
        screens=QGuiApplication.screens(),
        primary_screen=QGuiApplication.primaryScreen(),
        min_visible_px=min_visible_px,
        use_available_geometry=use_available_geometry,
        preserve_grabbable_geometry=preserve_grabbable_geometry,
        grabbable_height_px=grabbable_height_px,
    )


# ───────────────────────────────────────────────────────────────────
# Cell rendering helper


def _text_colour_for_bg(bg_hex: str | None) -> str:
    return _presenters.text_colour_for_bg(bg_hex)


def _role_brush_colour(value: object) -> QColor | None:
    """Resolve the colour carried by a stored item-data brush role, if any."""
    if isinstance(value, QBrush):
        return value.color()
    if isinstance(value, QColor):
        return value
    return None


def _set_cell_foreground(item: QTableWidgetItem, colour: str | None) -> None:
    """Apply an optional foreground, restoring the view default when absent.

    Fresh items start role-free; reused rows must clear a stale colour when
    the new state carries none (e.g. parse → error), otherwise the old tint
    would survive the state change."""
    if colour is None:
        if item.data(Qt.ItemDataRole.ForegroundRole) is not None:
            item.setData(Qt.ItemDataRole.ForegroundRole, None)
        return
    wanted = QColor(colour)
    # WHY: compare the stored ForegroundRole, not item.foreground().color().
    # A fresh item's default brush already reports black, so a black request
    # (the contrast answer for every light percentile background: orange,
    # green, tan, pink) compared "equal" and skipped the write — leaving no
    # role, and the delegate then painted the QSS default off-white text.
    if _role_brush_colour(item.data(Qt.ItemDataRole.ForegroundRole)) != wanted:
        item.setForeground(wanted)


def _set_cell_background(item: QTableWidgetItem, colour: str | None) -> None:
    if colour is None:
        if item.data(Qt.ItemDataRole.BackgroundRole) is not None:
            item.setData(Qt.ItemDataRole.BackgroundRole, None)
        return
    wanted = QColor(colour)
    # Same stored-role comparison as the foreground: a fresh item's default
    # brush reports black, which must not shadow an explicit black request.
    if _role_brush_colour(item.data(Qt.ItemDataRole.BackgroundRole)) != wanted:
        item.setBackground(wanted)


def _stamp_cell_font_sig(item: QTableWidgetItem) -> None:
    """Record the live font string for cheap width-cache signatures."""
    item.setData(CELL_FONT_SIG_ROLE, _font_sig_of(item.font()))


def _raid_dual_cell(
    best: float | None,
    median: float | None,
    fetch_status: str,
    *,
    item: QTableWidgetItem | None = None,
) -> QTableWidgetItem:
    """Show WCL best/median performance averages and the best percentile colour.

    Pass an existing `item` to update a live row in place instead of
    allocating; callers without one get a fresh item as before."""
    text, fg, bg = _raid_cell_visuals(best, median, fetch_status)
    if item is None:
        item = QTableWidgetItem(text)
    elif item.text() != text:
        item.setText(text)
    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    _set_cell_foreground(item, fg)
    _set_cell_background(item, bg)
    item.setFont(_metric_cell_font(item.font(), bold=bg is not None))
    _stamp_cell_font_sig(item)
    return item


def _raid_cell_visuals(
    best: object,
    median: object,
    fetch_status: str,
) -> tuple[str, str | None, str | None]:
    return _presenters.raid_cell_visuals(best, median, fetch_status)


def _raid_values_for_key(
    applicant: Applicant, key: str
) -> tuple[float | None, float | None]:
    return _presenters.raid_values_for_key(applicant, key)


def _fit_cell_visuals(
    applicant: Applicant,
    listing: Listing | None = None,
    *,
    fit: CandidateFit | None = None,
) -> tuple[str, str | None, str | None]:
    current_fit = fit or candidate_fit(applicant, listing)
    if current_fit.context not in {CONTEXT_RAID, CONTEXT_MPLUS} or not current_fit.is_available:
        pending_evidence = applicant.fetch_status in {"loading", "pending"} and (
            current_fit.context == CONTEXT_RAID
            or (current_fit.context == CONTEXT_MPLUS
                and positive_int(applicant.spec_id) in SPEC_ID_TO_WCL_NAME
                and wcl_scope_usable(applicant, "mplus"))
        )
        return "…" if pending_evidence else "—", "#888", None
    text = f"~{int(round(current_fit.score))}"
    background = fit_colour(current_fit.score)
    return text, _text_colour_for_bg(background), background


def _fit_cell(
    applicant: Applicant,
    listing: Listing | None = None,
    *,
    fit: CandidateFit | None = None,
    item: QTableWidgetItem | None = None,
) -> QTableWidgetItem:
    text, fg, bg = _fit_cell_visuals(applicant, listing, fit=fit)
    if item is None:
        item = QTableWidgetItem(text)
    elif item.text() != text:
        item.setText(text)
    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    # A reused row may previously have held a group package cell: drop its
    # lane roles so the delegate paints (and readers announce) a plain cell.
    for role in (
        MPLUS_PACKAGE_TEXT_ROLE,
        MPLUS_PACKAGE_BG_ROLE,
        MPLUS_INDIVIDUAL_TEXT_ROLE,
        MPLUS_INDIVIDUAL_FG_ROLE,
        MPLUS_INDIVIDUAL_BG_ROLE,
    ):
        if item.data(role) is not None:
            item.setData(role, None)
    _set_cell_foreground(item, fg)
    _set_cell_background(item, bg)
    item.setFont(_metric_cell_font(item.font(), bold=bg is not None))
    _stamp_cell_font_sig(item)
    return item


def _raid_target_key_for_listing(listing: Listing | None) -> str:
    return _presenters.raid_target_key_for_listing(listing)


def _raid_target_col_for_listing(listing: Listing | None) -> int | None:
    target = _raid_target_key_for_listing(listing)
    return RAID_COL_BY_TARGET.get(target)


def _enabled_raid_difficulty_keys(metric_preferences: MetricPreferences) -> list[str]:
    return _presenters.enabled_raid_difficulty_keys(metric_preferences)


def _raid_boss_fetch_failure_key(
    identity: _FetchIdentity,
) -> tuple[str, str, str, str, int, str, str, int, int]:
    return (
        identity.storage_key,
        identity.charname_key,
        identity.server_slug,
        identity.region,
        identity.spec_id,
        identity.metric_role,
        identity.metric_preferences.cache_key(),
        identity.runtime_generation,
        identity.listing_session_generation,
    )


def _mplus_cell_visuals(
    applicant: Applicant,
    listing: Listing | None = None,
    *,
    fit: CandidateFit | None = None,
) -> tuple[str, str | None, str | None]:
    """Summarize the same WCL brackets selected for the dungeon details."""
    del fit
    status = _presenters.wcl_scope_status(applicant, "mplus")
    if status in {"loading", "pending"}:
        return "…", "#888", None

    if status == "error":
        return "?", "#ff5555", None
    if status in {"not_found", "restricted"}:
        return "—", "#5d5d5d", None

    summary = _presenters.mplus_display_summary(applicant, listing)
    best, median = summary.best, summary.median
    if best is None and median is None:
        return "—", "#5d5d5d", None

    if median is not None:
        headline_run_count = 2
    elif summary.all_single_run:
        headline_run_count = 1
    else:
        headline_run_count = 0
    text = _presenters.mplus_metric_display_text(best, median, headline_run_count, headline=True)

    key_range = _mplus_logged_key_range(summary.key_min, summary.key_max)
    if key_range:
        text = f"{text} {key_range}"

    bg = percentile_colour(best) if best is not None else None
    fg = _text_colour_for_bg(bg) if bg is not None else None
    return text, fg, bg


def _mplus_logged_key_range(key_min: object, key_max: object) -> str:
    lower, upper = positive_int(key_min), positive_int(key_max)
    if upper <= 0:
        return ""
    return f"+{lower}–{upper}" if 0 < lower < upper else f"+{upper}"


def _mplus_display_tooltip(applicant: Applicant, listing: Listing | None = None) -> str:
    if _presenters.wcl_scope_status(applicant, "mplus") != "ready":
        return ""
    summary = _presenters.mplus_display_summary(applicant, listing)
    if summary.best is None and summary.median is None:
        return ""
    key_range = _mplus_logged_key_range(summary.key_min, summary.key_max)
    if summary.is_contextual:
        explanation = (
            "WCL DPS averages the same selected dungeon brackets shown in details.\n"
            f"Target +{summary.target_key}: selects one bracket per dungeon within two key levels "
            "when available; otherwise uses another logged bracket.\n"
            f"Selected logged key range: {key_range or 'unknown'}."
        )
        highest = _presenters.mplus_display_summary(applicant, None)
        if highest.best is not None:
            raw_text = _presenters.mplus_metric_display_text(
                highest.best, highest.median,
                2 if highest.median is not None else 1 if highest.all_single_run else 0,
                headline=True,
            )
            highest_key = _mplus_logged_key_range(highest.key_min, highest.key_max)
            explanation += (
                f"\nHighest-key overview: {raw_text} {highest_key}. "
                "Uses each dungeon's highest logged bracket; its suffix is the maximum logged key."
            )
    else:
        explanation = (
            "WCL DPS averages each dungeon's highest logged bracket.\n"
            f"Maximum logged key: {key_range or 'unknown'}. "
            "The dungeon brackets can have different key levels."
        )
    if summary.median is None:
        explanation += "\nNo complete repeat-run median for these selected dungeon samples."
    explanation += "\nCurrent-specialization damage percentiles for every role; selected nearby brackets also feed M+ Fit."
    return explanation


def _mplus_dual_cell(
    applicant: Applicant,
    listing: Listing | None = None,
    *,
    fit: CandidateFit | None = None,
    item: QTableWidgetItem | None = None,
) -> QTableWidgetItem:
    """Qt adapter over the pure M+ headline render boundary."""
    text, fg, bg = _mplus_cell_visuals(applicant, listing, fit=fit)
    if item is None:
        item = QTableWidgetItem(text)
    elif item.text() != text:
        item.setText(text)
    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    _set_cell_foreground(item, fg)
    _set_cell_background(item, bg)
    item.setFont(_metric_cell_font(item.font(), bold=bg is not None))
    _stamp_cell_font_sig(item)
    explanation = _mplus_display_tooltip(applicant, listing)
    if item.toolTip() != explanation:
        item.setToolTip(explanation)
    return item


def _mplus_group_cell(
    package: PackageFit,
    applicant: Applicant,
    listing: Listing | None = None,
    *,
    fit: CandidateFit | None = None,
    item: QTableWidgetItem | None = None,
) -> QTableWidgetItem:
    package_text = _presenters.package_fit_text(package)
    package_bg = _package_fit_colour(package)
    individual_text, individual_fg, individual_bg = _fit_cell_visuals(
        applicant, listing, fit=fit
    )
    combined = f"{package_text} | {individual_text}"
    if item is None:
        item = QTableWidgetItem(combined)
    elif item.text() != combined:
        item.setText(combined)
    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    if item.data(MPLUS_PACKAGE_TEXT_ROLE) != package_text:
        item.setData(MPLUS_PACKAGE_TEXT_ROLE, package_text)
    if item.data(MPLUS_PACKAGE_BG_ROLE) != package_bg:
        item.setData(MPLUS_PACKAGE_BG_ROLE, package_bg)
    if item.data(MPLUS_INDIVIDUAL_TEXT_ROLE) != individual_text:
        item.setData(MPLUS_INDIVIDUAL_TEXT_ROLE, individual_text)
    if item.data(MPLUS_INDIVIDUAL_FG_ROLE) != (individual_fg or ""):
        item.setData(MPLUS_INDIVIDUAL_FG_ROLE, individual_fg or "")
    if item.data(MPLUS_INDIVIDUAL_BG_ROLE) != (individual_bg or ""):
        item.setData(MPLUS_INDIVIDUAL_BG_ROLE, individual_bg or "")
    item.setFont(_metric_cell_font(item.font(), bold=True))
    _stamp_cell_font_sig(item)
    return item


def _package_fit_colour(package: PackageFit) -> str:
    if not package.is_complete:
        return FIT_GROUP_BACKGROUND
    return fit_colour(package.score)


def _format_listing_tooltip(listing: Listing | None) -> str:
    return _presenters.format_listing_tooltip(listing)


# ───────────────────────────────────────────────────────────────────
# Stylesheet


_STYLESHEET = """
#rootContainer {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(16, 18, 25, 246),
        stop: 0.58 rgba(10, 12, 17, 246),
        stop: 1 rgba(6, 7, 11, 246)
    );
    border: 1px solid rgba(127, 99, 58, 230);
    border-radius: 7px;
}
#titleBar {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(40, 38, 36, 248),
        stop: 0.45 rgba(27, 27, 31, 248),
        stop: 1 rgba(16, 18, 24, 248)
    );
    border-bottom: 1px solid rgba(120, 91, 52, 205);
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
}
#titleLabel {
    color: #f0e8d7;
    font-size: 12px;
    font-weight: 600;
    padding: 3px 4px;
}
#settingsButton,
#hideButton {
    background-color: rgba(20, 22, 29, 130);
    color: #d9c8a7;
    border: 1px solid transparent;
    border-radius: 4px;
    font-size: 15px;
    font-weight: bold;
}
#settingsButton:hover,
#hideButton:hover {
    background-color: rgba(73, 62, 48, 215);
    color: #fff3d5;
    border-color: rgba(185, 145, 83, 190);
}
#settingsButton:pressed,
#hideButton:pressed {
    background-color: rgba(105, 72, 45, 235);
    border-color: #d7ad68;
}
#settingsButton:focus,
#hideButton:focus,
#sourceTabBar QPushButton:focus,
#roleFilterBar QPushButton:focus,
#infoDetailTabs QPushButton:focus,
#infoUnpinButton:focus,
#infoWclRetryButton:focus {
    border: 2px solid #e5cc80;
    border-radius: 4px;
}
#sourceTabBar {
    background-color: rgba(13, 15, 21, 218);
    border-bottom: 1px solid rgba(67, 56, 43, 185);
}
#sourceTabBar QPushButton {
    color: #bdb9b2;
    background-color: rgba(31, 34, 43, 205);
    border: 1px solid rgba(82, 80, 78, 175);
    border-radius: 4px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 600;
}
#sourceTabBar QPushButton:hover {
    color: #f2eadc;
    background-color: rgba(55, 55, 61, 225);
    border-color: rgba(145, 122, 85, 195);
}
#sourceTabBar QPushButton:checked {
    color: #fff5e8;
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(139, 79, 55, 245),
        stop: 1 rgba(83, 46, 36, 245)
    );
    border-color: rgba(218, 137, 95, 235);
}
#sourceTabBar QPushButton:pressed {
    background-color: rgba(111, 61, 43, 245);
    border-color: #edb47d;
}
#statusRow {
    background-color: rgba(11, 13, 18, 235);
    border-top: 1px solid rgba(75, 62, 46, 150);
}
#quotaChip,
#authChip,
#freshnessChip {
    color: #aaa9aa;
    background-color: rgba(32, 35, 44, 218);
    border: 1px solid rgba(78, 76, 73, 175);
    border-radius: 6px;
    font-size: 10px;
    padding: 1px 7px;
}
#quotaChip[statusState="active"],
#authChip[statusState="active"],
#freshnessChip[statusState="active"] {
    color: #c4ddf1;
    background-color: rgba(31, 57, 77, 220);
    border-color: rgba(76, 124, 157, 195);
}
#quotaChip[statusState="warning"],
#authChip[statusState="warning"],
#freshnessChip[statusState="warning"] {
    color: #f2daa5;
    background-color: rgba(78, 60, 29, 220);
    border-color: rgba(170, 132, 61, 205);
}
#quotaChip[statusState="critical"],
#authChip[statusState="critical"],
#freshnessChip[statusState="critical"] {
    color: #f3b6b0;
    background-color: rgba(82, 35, 39, 225);
    border-color: rgba(171, 72, 79, 205);
}
#overlayLauncher {
    background: qradialgradient(
        cx: 0.45, cy: 0.35, radius: 0.9,
        fx: 0.45, fy: 0.35,
        stop: 0 rgba(55, 48, 42, 248),
        stop: 0.55 rgba(25, 26, 32, 248),
        stop: 1 rgba(10, 11, 16, 248)
    );
    border: 2px solid rgba(199, 151, 83, 235);
    border-radius: 11px;
    color: #f0c77c;
    font-size: 14px;
    font-weight: bold;
}
#overlayLauncher:hover {
    color: #fff2c8;
    border-color: #e5c077;
    background-color: rgba(62, 52, 43, 248);
}
#overlayLauncher:pressed {
    color: #ffffff;
    background-color: rgba(111, 65, 44, 250);
    border-color: #f0bd7d;
}
#overlayLauncher:focus {
    border: 2px solid #e5cc80;
}
#targetKeyLabel {
    color: #d9bb78;
    font-size: 11px;
    font-weight: bold;
}
#targetKeyControl {
    background-color: rgba(24, 27, 35, 235);
    border: 1px solid rgba(188, 119, 79, 220);
    border-radius: 4px;
}
#targetKeySpin {
    color: #fff7e8;
    background-color: transparent;
    font-weight: bold;
}
#targetKeyControl[keyFocused="true"] {
    border-color: #e5cc80;
}
#targetKeyStepUp, #targetKeyStepDown {
    color: #e8ded0;
    background-color: rgba(48, 48, 56, 235);
    border: none;
    border-left: 1px solid rgba(115, 96, 73, 175);
    font-size: 12px;
    font-weight: bold;
    padding: 0;
}
#targetKeyStepUp {
    border-top-right-radius: 0;
    border-bottom-right-radius: 0;
}
#targetKeyStepDown {
    border-left-color: rgba(88, 77, 65, 190);
    border-top-right-radius: 2px;
    border-bottom-right-radius: 2px;
}
#targetKeyStepUp:hover, #targetKeyStepDown:hover {
    color: #ffffff;
    background-color: rgba(132, 77, 53, 225);
}
#targetKeyStepUp:focus, #targetKeyStepDown:focus {
    border: 2px solid #e5cc80;
}
#targetKeyStepUp:pressed, #targetKeyStepDown:pressed {
    background-color: rgba(165, 91, 59, 245);
}
/* Hover/pin info panel — opaque QWidget scout card. */
#infoPanel {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 1,
        stop: 0 rgba(18, 20, 27, 252),
        stop: 0.65 rgba(11, 13, 19, 252),
        stop: 1 rgba(18, 16, 17, 252)
    );
    border: 1px solid rgba(102, 84, 61, 215);
    border-radius: 6px;
}
#infoPanel QLabel {
    background-color: transparent;
    font-family: 'Segoe UI', 'Cantarell', 'Helvetica Neue', sans-serif;
}
#infoName {
    color: #f3ede1;
    font-size: 16px;
    font-weight: bold;
}
#infoRealm, #infoMeta, #infoDungeonKey {
    color: #99979a;
    font-size: 11px;
}
#infoPanelStatus {
    color: #9b999c;
    font-size: 12px;
    padding-top: 2px;
}
#infoPanelStateCard {
    background-color: rgba(27, 29, 37, 185);
    border: 1px solid rgba(91, 80, 66, 180);
    border-radius: 5px;
}
#infoPanelStateIcon {
    color: #b9a67e;
    font-size: 18px;
    font-weight: 600;
}
#infoPanelStateText {
    color: #b8b4ad;
    font-size: 12px;
}
#infoUnpinButton {
    color: #ddd3c2;
    background-color: rgba(38, 40, 48, 225);
    border: 1px solid rgba(103, 91, 74, 215);
    border-radius: 4px;
    font-size: 15px;
    font-weight: bold;
    padding-bottom: 2px;
}
#infoUnpinButton:hover {
    color: #fff6e6;
    background-color: rgba(72, 63, 51, 235);
    border-color: rgba(185, 145, 83, 220);
}
#infoUnpinButton:pressed {
    background-color: rgba(102, 71, 48, 245);
}
#infoWclRetryButton {
    color: #ffe8d8;
    background-color: rgba(82, 44, 35, 225);
    border: 1px solid rgba(205, 117, 80, 225);
    border-radius: 4px;
    font-size: 11px;
    font-weight: bold;
    padding: 1px 7px;
}
#infoWclRetryButton:hover {
    background-color: rgba(121, 62, 45, 240);
    border-color: #e69a72;
}
#infoWclRetryButton:pressed {
    background-color: rgba(151, 72, 48, 250);
}
#infoDetailTabs QPushButton {
    color: #bbb8b2;
    background-color: rgba(31, 34, 42, 195);
    border: 1px solid rgba(80, 77, 73, 175);
    border-radius: 4px;
    padding: 2px 8px;
    font-weight: bold;
    font-size: 11px;
}
#infoDetailTabs QPushButton:hover {
    color: #f2eadc;
    background-color: rgba(55, 54, 57, 220);
    border-color: rgba(145, 122, 85, 190);
}
#infoDetailTabs QPushButton:checked {
    background-color: rgba(132, 73, 51, 240);
    color: #fff7ed;
    border-color: rgba(222, 139, 96, 235);
}
#infoDetailTabs QPushButton:pressed {
    background-color: rgba(160, 84, 55, 245);
}
#infoDungeonName {
    color: #d8d2c8;
    font-size: 11px;
}
#infoDungeonMetric {
    font-size: 11px;
}
/* Role filter bar — toggle buttons checked-state lights up in the role
   colour for at-a-glance "what's filtered" reading. Per-role :checked
   selectors via objectName for distinct active colours. */
#roleFilterBar {
    background-color: rgba(14, 16, 22, 218);
    border-bottom: 1px solid rgba(68, 58, 46, 175);
}
#roleFilterBar QPushButton {
    color: #c5c2bd;
    background-color: rgba(31, 34, 42, 205);
    border: 1px solid rgba(80, 78, 75, 175);
    border-radius: 4px;
    padding: 2px 8px;
    font-weight: bold;
    font-size: 12px;
}
#roleFilterBar QPushButton:hover {
    color: #f4ede0;
    background-color: rgba(54, 55, 62, 225);
    border-color: rgba(139, 119, 86, 195);
}
#roleFilterBar QPushButton:pressed {
    background-color: rgba(76, 65, 52, 235);
}
#roleFilterBar QPushButton#roleBtn_DAMAGER:checked {
    background-color: #9f3f42;
    color: #ffffff;
    border-color: #d76668;
}
#roleFilterBar QPushButton#roleBtn_HEALER:checked {
    background-color: #287d49;
    color: #ffffff;
    border-color: #54b979;
}
#roleFilterBar QPushButton#roleBtn_TANK:checked {
    background-color: #315f99;
    color: #ffffff;
    border-color: #6497d0;
}
#roleFilterBar QPushButton#roleFilterReset {
    padding: 0 6px;
    font-size: 11px;
    color: #bbb6ad;
    background-color: rgba(44, 45, 51, 210);
    border-color: rgba(100, 91, 79, 190);
}
#roleFilterBar QPushButton#roleFilterReset:hover {
    color: #fff5e7;
    background-color: rgba(80, 68, 53, 235);
}
#roleFilterStatus {
    color: #8f8d8a;
    font-size: 11px;
}
QTableWidget {
    background-color: transparent;
    alternate-background-color: rgba(255, 245, 224, 7);
    color: #dfddd9;
    gridline-color: transparent;
    selection-background-color: transparent;
    border: none;
    font-size: 11px;
}
QTableWidget:focus {
    border: 2px solid #e5cc80;
}
QTableWidget::item {
    padding: 1px 3px;
}
QHeaderView::section {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 rgba(39, 40, 46, 248),
        stop: 1 rgba(23, 25, 31, 248)
    );
    color: #c2bdb4;
    padding: 3px 2px;
    border: none;
    border-right: 1px solid rgba(83, 75, 63, 120);
    border-bottom: 1px solid rgba(103, 84, 59, 185);
    font-size: 10px;
    font-weight: 600;
}
QHeaderView::section:hover {
    color: #f2e9d8;
    background-color: rgba(58, 56, 55, 250);
}
QScrollBar:vertical {
    background-color: rgba(9, 11, 16, 240);
    width: 10px;
    margin: 1px 0;
    border-left: 1px solid rgba(74, 64, 51, 125);
}
QScrollBar::handle:vertical {
    background-color: rgba(105, 91, 72, 220);
    min-height: 28px;
    border: 1px solid rgba(153, 123, 78, 190);
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background-color: rgba(142, 116, 79, 235);
    border-color: rgba(202, 158, 92, 220);
}
QScrollBar:horizontal {
    background-color: rgba(9, 11, 16, 240);
    height: 10px;
    margin: 0 1px;
    border-top: 1px solid rgba(74, 64, 51, 125);
}
QScrollBar::handle:horizontal {
    background-color: rgba(105, 91, 72, 220);
    min-width: 28px;
    border: 1px solid rgba(153, 123, 78, 190);
    border-radius: 4px;
}
QScrollBar::handle:horizontal:hover {
    background-color: rgba(142, 116, 79, 235);
    border-color: rgba(202, 158, 92, 220);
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
/* Explicit QToolTip styling so tooltips render reliably on this overlay. */
/* WHY: Qt.Tool + WA_TranslucentBackground + WindowStaysOnTopHint hits a Qt-on-Windows */
/* corner where the default platform tooltip widget paints with a transparent backing */
/* and becomes invisible (the text is set, but the user never sees it). Forcing an */
/* explicit background + opaque colours via QSS makes Qt route the tooltip through */
/* the styled-widget path, which paints reliably. */
QToolTip {
    background-color: #15171d;
    color: #eee8dd;
    border: 1px solid #8b7049;
    border-radius: 4px;
    padding: 7px;
    font-size: 11px;
    max-width: 400px;
    /* opacity must be 255 — translucency on tooltip in this overlay setup hides it */
    opacity: 255;
}
"""
