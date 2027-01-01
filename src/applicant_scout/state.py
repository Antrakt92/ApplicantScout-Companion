"""Applicant + Listing data models, state machine, persisted window geometry."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional

from .atomic_io import atomic_write_text
from .metric_preferences import MetricPreferences
from .wcl_availability import (
    PRIVATE_RANKINGS_USER_MESSAGE,
    UNUSABLE_AVAILABILITY_STATES,
    all_selected_restricted,
    project_availability,
)


_log = logging.getLogger("applicant_scout.state")


WINDOW_GEOMETRY_LAYOUT_VERSION = 5
DEFAULT_WINDOW_WIDTH = 572
DEFAULT_WINDOW_HEIGHT = 440


@dataclass
class Applicant:
    """One row in the overlay table."""

    applicant_id: str
    name: str  # raw "Charname" or "Charname-Realm" as emitted
    cls: str  # locale-stable English token e.g. "MONK"
    spec_id: int
    ilvl: int
    score: int
    role: str  # TANK / HEALER / DAMAGER
    main_score: int = 0
    # Optional, approximate historical score from the local RaiderIO addon DB.
    # The season is RaiderIO's zero-based season index; neither value is QR data.
    rio_previous_score: int = 0
    rio_previous_season: Optional[int] = None
    rio_main_previous_score: int = 0
    rio_main_previous_season: Optional[int] = None
    rio_warband_previous_score: int = 0
    rio_warband_previous_season: Optional[int] = None
    # Compact target-relative RaiderIO completion summary from addon wire v5.
    # Counts are recorded at the captured key; they establish level floors
    # that remain valid when the requested target changes.
    rio_profile: bool = False
    rio_best_key: int = 0
    rio_best_dungeon_key: int = 0
    rio_timed_at_or_above: int = 0
    rio_timed_at_or_above_minus1: int = 0
    rio_timed_at_or_above_minus2: int = 0
    rio_completed_at_or_above_minus1: int = 0
    rio_dungeon_count: int = 0
    # Preserve the original target when re-evaluating these cumulative bounds.
    rio_summary_target_key: int = 0
    # The compact same-dungeon best also requires its captured dungeon identity.
    rio_summary_activity_id: int = 0
    rio_summary_dungeon_name: str = ""
    # Highest timed RaiderIO key per dungeon, enriched from the local RaiderIO
    # addon DB when available. Release QR payloads keep string rows out of
    # screenshot transport so the code stays small enough to paint reliably.
    rio_dungeons: list[dict] = field(default_factory=list)
    # Raw QR evidence is kept separately from local-DB enrichment so a later
    # RaiderIO refresh can retract or downgrade stale local values. These are
    # internal provenance fields, not additional UI columns.
    rio_transport_score: Optional[int] = field(
        default=None,
        repr=False,
        compare=False,
    )
    # Fit uses the raw flag to decide whether compact timed counts are valid
    # even when the local database supplies a separate, unchanged profile.
    rio_transport_profile: Optional[bool] = field(default=None, repr=False)
    rio_transport_dungeons: Optional[list[dict]] = field(
        default=None,
        repr=False,
        compare=False,
    )

    # Filled by WCL fetcher. None = not yet fetched OR fetched-but-no-data
    # (we never use NaN; `fetch_status` field disambiguates loading vs done).
    # Each raid difficulty stores BOTH best and median per-encounter avg parse %.
    # Overlay displays as "best/median" pair so user can spot consistency
    # (best 99 / median 50 = lucky pulls; best 90 / median 85 = stable pumper).
    raid_normal: Optional[float] = None
    raid_heroic: Optional[float] = None
    raid_mythic: Optional[float] = None
    raid_normal_median: Optional[float] = None
    raid_heroic_median: Optional[float] = None
    raid_mythic_median: Optional[float] = None
    # Observed matching-spec boss coverage from the existing WCL summary query.
    # Missing metadata/counts are unknown, never inferred from performance averages.
    raid_evidence: dict[str, dict] = field(default_factory=dict)
    # M+ headline best/median avg across the 8 dungeons. DPS is populated for
    # every role; legacy HPS slots remain empty to keep state/cache shape stable.
    # Querying one metric saves 8 unneeded WCL encounter queries per applicant.
    # Overlay displays best/median when median evidence exists; all-N=1 data is
    # marked as low-evidence from the populated metric.
    mplus_dps: Optional[float] = None
    mplus_hps: Optional[float] = None
    mplus_dps_median: Optional[float] = None
    mplus_hps_median: Optional[float] = None
    # Per-dungeon detail behind each headline — feeds the M+ cell tooltip.
    # list[dict] (not list[DungeonPerf]) to avoid wcl.py import cycle here;
    # each entry: {"name": str, "parse_percent": float|None,
    # "median_percent": float|None, "key_level": int, "run_count": int.
    # Optional "brackets" holds per-key summaries with the same metric fields.
    # run_count critical for confidence display: N=1 means single-run data
    # (lucky/unlucky risk); N>=2 enables median signal.
    mplus_dps_breakdown: list[dict] = field(default_factory=list)
    mplus_hps_breakdown: list[dict] = field(default_factory=list)
    # WCL per-boss raid detail keyed by difficulty ("N", "H", "M"). Each row is
    # a primitive dict so state.py does not import WCL transport dataclasses.
    raid_boss_parses: dict[str, list[dict]] = field(default_factory=dict)
    # RaiderIO local raid progress keyed by difficulty. This is not WCL data and
    # must survive WCL refetch/invalidation so `kill` evidence can still render.
    rio_raid_progress: dict[str, dict] = field(default_factory=dict)

    # Scope that the currently populated WCL fields are allowed to represent.
    # None means unknown/no usable WCL data, so runtime scope changes must refetch
    # before relying on enabled metrics.
    wcl_metric_preferences: Optional[MetricPreferences] = None
    wcl_availability: dict[str, str] = field(default_factory=dict)
    raid_boss_availability: dict[str, str] = field(default_factory=dict)
    # pending / loading / ready / error / not_found / restricted
    fetch_status: str = "pending"
    error_message: str = ""
    wcl_error_kind: str = ""
    # Session receipts keep a later manual access proof separate from an older
    # aggregate request. They are not timestamps, quality or persisted identity.
    raid_boss_publication_epochs: dict[str, int] = field(default_factory=dict)

    def clear_wcl_data(self, *, fetch_status: str = "pending") -> None:
        self.fetch_status = fetch_status
        self.error_message = ""
        self.wcl_error_kind = ""
        self.raid_normal = None
        self.raid_heroic = None
        self.raid_mythic = None
        self.raid_normal_median = None
        self.raid_heroic_median = None
        self.raid_mythic_median = None
        self.raid_evidence = {}
        self.mplus_dps = None
        self.mplus_hps = None
        self.mplus_dps_median = None
        self.mplus_hps_median = None
        self.mplus_dps_breakdown = []
        self.mplus_hps_breakdown = []
        self.raid_boss_parses = {}
        self.wcl_metric_preferences = None
        self.wcl_availability = {}
        self.raid_boss_availability = {}
        self.raid_boss_publication_epochs = {}

    def wcl_data_covers(self, metric_preferences: MetricPreferences) -> bool:
        return (
            (
                self.fetch_status == "ready"
                or self.fetch_status == "restricted"
                and all_selected_restricted(self.wcl_availability, metric_preferences)
            )
            and self.wcl_metric_preferences is not None
            and self.wcl_metric_preferences.covers(metric_preferences)
        )

    def retract_private_raid_details(
        self, availability: dict[str, str], *, expected_publication_epoch: int | None = None,
    ) -> bool:
        """A new privacy proof retires old details, not a later manual access proof."""
        restricted = [
            difficulty for difficulty, scope in
            (("N", "raid_normal"), ("H", "raid_heroic"), ("M", "raid_mythic"))
            if availability.get(scope) == "restricted"
            and (expected_publication_epoch is None
                 or self.raid_boss_publication_epochs.get(difficulty, 0) <= expected_publication_epoch)
        ]
        for difficulty in restricted:
            self.raid_boss_parses.pop(difficulty, None)
            self.raid_boss_availability[difficulty] = "restricted"
            self.raid_boss_publication_epochs.pop(difficulty, None)
        return bool(restricted)

    def project_wcl_data_to_preferences(
        self, metric_preferences: MetricPreferences
    ) -> None:
        """Drop disabled or explicitly unavailable fields at their own source boundary."""
        previous = self.wcl_metric_preferences
        previous_availability = self.wcl_availability
        if (not metric_preferences.raid_normal
                or previous_availability.get("raid_normal") in UNUSABLE_AVAILABILITY_STATES):
            self.raid_normal = None
            self.raid_normal_median = None
            self.raid_evidence.pop("N", None)
        if not metric_preferences.raid_normal:
            self.raid_boss_parses.pop("N", None)
            self.raid_boss_availability.pop("N", None)
            self.raid_boss_publication_epochs.pop("N", None)
        elif self.raid_boss_availability.get("N") in UNUSABLE_AVAILABILITY_STATES:
            self.raid_boss_parses.pop("N", None)
        if (not metric_preferences.raid_heroic
                or previous_availability.get("raid_heroic") in UNUSABLE_AVAILABILITY_STATES):
            self.raid_heroic = None
            self.raid_heroic_median = None
            self.raid_evidence.pop("H", None)
        if not metric_preferences.raid_heroic:
            self.raid_boss_parses.pop("H", None)
            self.raid_boss_availability.pop("H", None)
            self.raid_boss_publication_epochs.pop("H", None)
        elif self.raid_boss_availability.get("H") in UNUSABLE_AVAILABILITY_STATES:
            self.raid_boss_parses.pop("H", None)
        if (not metric_preferences.raid_mythic
                or previous_availability.get("raid_mythic") in UNUSABLE_AVAILABILITY_STATES):
            self.raid_mythic = None
            self.raid_mythic_median = None
            self.raid_evidence.pop("M", None)
        if not metric_preferences.raid_mythic:
            self.raid_boss_parses.pop("M", None)
            self.raid_boss_availability.pop("M", None)
            self.raid_boss_publication_epochs.pop("M", None)
        elif self.raid_boss_availability.get("M") in UNUSABLE_AVAILABILITY_STATES:
            self.raid_boss_parses.pop("M", None)
        if (not metric_preferences.mplus
                or previous_availability.get("mplus") in UNUSABLE_AVAILABILITY_STATES):
            self.mplus_dps = None
            self.mplus_hps = None
            self.mplus_dps_median = None
            self.mplus_hps_median = None
            self.mplus_dps_breakdown = []
            self.mplus_hps_breakdown = []
        self.wcl_metric_preferences = (
            metric_preferences
            if previous is not None and previous.covers(metric_preferences)
            else None
        )
        self.wcl_availability = project_availability(previous_availability, metric_preferences)
        if previous_availability and self.fetch_status in {"ready", "restricted"}:
            if all_selected_restricted(self.wcl_availability, metric_preferences):
                self.fetch_status = "restricted"
                self.error_message = PRIVATE_RANKINGS_USER_MESSAGE
                self.wcl_error_kind = "restricted"
            elif self.fetch_status == "restricted":
                self.fetch_status = "ready"
                self.error_message = ""
                self.wcl_error_kind = ""


@dataclass
class RosterMember(Applicant):
    """One current party/raid row rendered with applicant-style evidence."""

    unit_index: int = 0
    subgroup: int = 0
    is_self: bool = False
    is_raid_member: bool = False
    # None = older addon; 0 = observed but unsupported/unknown difficulty.
    raid_difficulty_id: int | None = None


@dataclass
class Listing:
    activity_id: int
    dungeon_name: str
    listing_name: str
    comment: str
    key_level: int = 0  # M+ keystone level (0 for non-M+ listings)
    category_id: int = 0  # WoW LFG category, 0 for legacy/unknown snapshots
    difficulty_id: int = 0  # WoW difficultyID, 0 for legacy/unknown snapshots


@dataclass
class LeaderKey:
    key_level: int
    challenge_map_id: int = 0
    player_name: str = ""


@dataclass
class WoWPlayer:
    """Info about the player from [APSCOUT|VERSION] line."""

    addon_version: str = ""
    game_version: str = ""
    region_id: int = 0  # 1=NA 2=KR 3=EU 4=TW 5=CN
    full_name: str = (
        ""  # Player's own Charname-Realm (used to fill realm for same-realm applicants)
    )


class AppState:
    """Mutable in-memory state — applicants set, listing, player info."""

    def __init__(self) -> None:
        self.applicants: dict[str, Applicant] = {}
        self.party_members: dict[str, RosterMember] = {}
        self.listing: Optional[Listing] = None
        self.leader_key: Optional[LeaderKey] = None
        self.player: WoWPlayer = WoWPlayer()

    def add_or_update(self, app: Applicant) -> None:
        self.applicants[app.applicant_id] = app

    def remove(self, applicant_id: str) -> None:
        self.applicants.pop(applicant_id, None)

    def clear_all(self) -> None:
        self.applicants.clear()

    def add_or_update_party_member(self, member: RosterMember) -> None:
        self.party_members[member.applicant_id] = member

    def remove_party_member(self, member_id: str) -> None:
        self.party_members.pop(member_id, None)

    def count(self) -> int:
        return len(self.applicants)


@dataclass
class WindowGeometry:
    x: int = 100
    y: int = 100
    # Default geometry keeps table headroom; the overlay adapts width bounds
    # to its visible content and screen while preserving saved compact layouts.
    w: int = DEFAULT_WINDOW_WIDTH
    h: int = DEFAULT_WINDOW_HEIGHT
    layout_version: int = WINDOW_GEOMETRY_LAYOUT_VERSION


@dataclass
class LauncherPosition:
    x: int
    y: int


def _coerce_geometry_int(
    value,
    *,
    default: int,
    min_value: int | None = None,
) -> int:
    parsed = _parse_strict_int(value)
    if parsed is None or (min_value is not None and parsed < min_value):
        return default
    return parsed


def _parse_strict_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        signless = text[1:] if text[0] in ("+", "-") else text
        if not signless.isdecimal():
            return None
        try:
            return int(text, 10)
        except ValueError:
            return None
    return None


def _geometry_from_dict(data: dict) -> WindowGeometry:
    defaults = WindowGeometry()
    layout_default = (
        1 if "layout_version" not in data else WINDOW_GEOMETRY_LAYOUT_VERSION
    )
    return WindowGeometry(
        x=_coerce_geometry_int(data.get("x"), default=defaults.x),
        y=_coerce_geometry_int(data.get("y"), default=defaults.y),
        w=_coerce_geometry_int(data.get("w"), default=defaults.w, min_value=1),
        h=_coerce_geometry_int(data.get("h"), default=defaults.h, min_value=1),
        layout_version=_coerce_geometry_int(
            data.get("layout_version"),
            default=layout_default,
            min_value=1,
        ),
    )


def _quarantine_corrupt_file(path: Path) -> Path | None:
    """Rename an undecodable state file aside, preserving evidence.

    Returns the backup path, or None when the rename itself fails. Callers
    fall back to defaults either way — the corrupt file must never be silently
    re-read on every startup.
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
            _log.warning("Could not quarantine corrupt state file %s: %s", path, exc)
            return None
        return backup
    _log.warning("Could not quarantine corrupt state file %s: no free backup name", path)
    return None


def load_geometry(config_dir: Path) -> WindowGeometry:
    path = config_dir / "window.json"
    if not path.exists():
        return WindowGeometry()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            _log.warning(
                "Ignoring non-dict window geometry %s: expected JSON object, got %s",
                path,
                type(data).__name__,
            )
            _quarantine_corrupt_file(path)
            return WindowGeometry()
        return _geometry_from_dict(data)
    except (ValueError, RecursionError) as exc:
        _log.warning("Ignoring corrupt window geometry %s: %s", path, exc)
        _quarantine_corrupt_file(path)
        return WindowGeometry()
    except OSError:
        return WindowGeometry()


def _launcher_position_from_dict(data: dict) -> LauncherPosition | None:
    if "x" not in data or "y" not in data:
        return None
    x = _coerce_launcher_position_int(data.get("x"))
    y = _coerce_launcher_position_int(data.get("y"))
    if x is None or y is None:
        return None
    return LauncherPosition(x, y)


def _coerce_launcher_position_int(value) -> int | None:
    return _parse_strict_int(value)


def load_launcher_position(config_dir: Path) -> LauncherPosition | None:
    path = config_dir / "launcher.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            _log.warning(
                "Ignoring non-dict launcher position %s: expected JSON object, got %s",
                path,
                type(data).__name__,
            )
            _quarantine_corrupt_file(path)
            return None
        return _launcher_position_from_dict(data)
    except (ValueError, RecursionError) as exc:
        _log.warning("Ignoring corrupt launcher position %s: %s", path, exc)
        _quarantine_corrupt_file(path)
        return None
    except OSError:
        return None


def save_launcher_position(config_dir: Path, pos: LauncherPosition) -> None:
    path = config_dir / "launcher.json"
    try:
        atomic_write_text(path, json.dumps(asdict(pos)))
    except OSError as e:
        _log.warning("Failed to save launcher position to %s: %s", path, e)


def save_geometry(config_dir: Path, geo: WindowGeometry) -> None:
    """Persist window geometry. Failure is non-fatal — caller is the debounced
    QTimer slot in OverlayWindow, an uncaught raise there propagates into Qt's
    event loop and ends the process. Disk-full / read-only fs / antivirus
    quarantine of our config_dir all become silent (logged-only) so the user's
    in-flight scout session continues."""
    path = config_dir / "window.json"
    try:
        atomic_write_text(path, json.dumps(asdict(geo)))
    except OSError as e:
        _log.warning("Failed to save window geometry to %s: %s", path, e)
