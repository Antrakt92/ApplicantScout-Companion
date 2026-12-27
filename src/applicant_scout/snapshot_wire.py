"""APS1 snapshot values, body reader and application-level validation.

The screenshot transport verifies envelopes and assembles fragments before
calling the body reader. This module has no filesystem or GUI dependencies.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field, replace
from typing import Optional

from .constants import can_be_keystone_listing
from .producer_identity import is_placeholder_transport_identity


# ─── Decoded data model ─────────────────────────────────────────────────────
@dataclass
class DecodedApplicant:
    applicant_id: int
    class_id: int  # 1-13 retail WoW classID, 0 if unknown
    spec_id: int
    ilvl: int
    score: int
    role: int  # 0=tank, 1=healer, 2=damager, 3=unknown
    name: str  # utf-8, "Charname-Realm"
    main_score: int = 0
    rio_profile: bool = False
    rio_best_key: int = 0
    rio_best_dungeon_key: int = 0
    rio_timed_at_or_above: int = 0
    rio_timed_at_or_above_minus1: int = 0
    rio_timed_at_or_above_minus2: int = 0
    rio_completed_at_or_above_minus1: int = 0
    rio_dungeon_count: int = 0
    rio_dungeons: list[dict] = field(default_factory=list)
    # 1-based, matches WoW API's GetApplicantMemberInfo(id, m). For wire v0x01
    # payloads (single-member-only) this defaults to 1 — back-compat keeps the
    # composite-id construction `f"{applicant_id}:{member_idx}"` valid for
    # legacy snapshots/screenshots without the addon needing the v2 emit path.
    member_idx: int = 1


@dataclass
class DecodedRosterMember:
    unit_index: int
    flags: int
    subgroup: int
    class_id: int
    spec_id: int
    ilvl: int
    score: int
    main_score: int
    rio_profile: bool = False
    rio_best_key: int = 0
    rio_best_dungeon_key: int = 0
    rio_timed_at_or_above: int = 0
    rio_timed_at_or_above_minus1: int = 0
    rio_timed_at_or_above_minus2: int = 0
    rio_completed_at_or_above_minus1: int = 0
    rio_dungeon_count: int = 0
    role: int = 3
    name: str = ""
    rio_dungeons: list[dict] = field(default_factory=list)

    @property
    def is_self(self) -> bool:
        return bool(self.flags & 0x01)

    @property
    def is_raid_member(self) -> bool:
        return bool(self.flags & 0x02)

    @property
    def raid_difficulty_id(self) -> int | None:
        # An additive roster-flag extension keeps older decoders compatible.
        # None is a legacy row; zero explicitly clears unsupported/unknown context.
        if not self.is_raid_member or not self.flags & 0x10:
            return None
        return (0, 14, 15, 16)[(self.flags & 0x0C) >> 2]


@dataclass
class DecodedListing:
    activity_id: int
    key_level: int
    dungeon_name: str
    listing_name: str
    comment: str
    category_id: int = 0
    difficulty_id: int = 0


@dataclass
class DecodedLeaderKey:
    key_level: int
    challenge_map_id: int = 0
    player_name: str = ""


@dataclass
class DecodedVersion:
    addon_version: str
    game_version: str
    region_id: int  # 1=NA 2=KR 3=EU 4=TW 5=CN
    player_name: str  # "Charname-Realm"


@dataclass(frozen=True)
class SnapshotSource:
    mtime_ns: int
    file_id: str
    size: int
    file_identity: tuple[int, int] | None = field(default=None, compare=False, repr=False)
    observation_order: int = field(default=0, compare=False, repr=False)
    fragment_timeout: bool = field(default=False, compare=False, repr=False)
    # Live file diagnostics only. Never part of transport ordering or equality.
    stable_wait: float | None = field(default=None, compare=False, repr=False)
    decode_elapsed: float | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class RioSummaryContext:
    """Capture target for compact evidence, independent of later UI context."""

    key_level: int = 0
    activity_id: int = 0
    dungeon_name: str = ""


@dataclass
class Snapshot:
    """Result of decoding one screenshot."""

    listing: Optional[DecodedListing]
    version: Optional[DecodedVersion]
    leader_key: Optional[DecodedLeaderKey] = None
    applicants: list[DecodedApplicant] = field(default_factory=list)
    roster: list[DecodedRosterMember] = field(default_factory=list)
    terminal_clear: bool = False
    lfg_unavailable: bool = False
    roster_unavailable: bool = False
    applicants_unavailable: bool = False
    source: SnapshotSource | None = field(default=None, compare=False, repr=False)
    # GUI coalescing provenance only; original wire/cache snapshots infer it
    # from their own listing/leader blocks, never from current application state.
    applicants_rio_context: RioSummaryContext | None = field(
        default=None, compare=False, repr=False
    )
    roster_rio_context: RioSummaryContext | None = field(
        default=None, compare=False, repr=False
    )
    producer_version_history: tuple[DecodedVersion, ...] = field(
        default=(), compare=False, repr=False
    )
    reset_producer_identity: bool = field(default=False, compare=False, repr=False)
    # Validated in-memory v10 stream and generation, separate from file identity.
    fragment_identity: tuple[int, int] | None = field(
        default=None, compare=False, repr=False
    )
    # File frontier proven by the fragment assembler. Keep source bound to
    # this snapshot's actual file generation for ownership and diagnostics.
    fragment_order_source: SnapshotSource | None = field(
        default=None, compare=False, repr=False
    )


def snapshot_ordering_source(snap: object) -> object | None:
    if isinstance(snap, Snapshot) and snap.fragment_identity is not None:
        if snap.fragment_order_source is not None:
            return snap.fragment_order_source
    return getattr(snap, "source", None)


def snapshot_rio_context(snap: Snapshot, *, roster: bool = False) -> RioSummaryContext:
    if snap.terminal_clear:
        return RioSummaryContext()
    preserved = snap.roster_rio_context if roster else snap.applicants_rio_context
    if preserved is not None:
        return preserved
    listing = snap.listing
    key_level = 0
    if listing is not None:
        if can_be_keystone_listing(listing.category_id, listing.difficulty_id):
            key_level = listing.key_level
    elif snap.leader_key is not None:
        key_level = snap.leader_key.key_level
    return RioSummaryContext(
        key_level=max(0, key_level),
        activity_id=listing.activity_id if listing is not None else 0,
        dungeon_name=listing.dungeon_name if listing is not None else "",
    )


@dataclass(frozen=True)
class SnapshotFragment:
    """One bounded v10 slice of a complete logical APS1 snapshot."""

    stream_id: int
    generation: int
    chunk_index: int
    chunk_count: int
    inner_total_len: int
    inner_crc32: int
    chunk: bytes = field(repr=False)
    source: SnapshotSource | None = field(default=None, compare=False, repr=False)


def validate_snapshot_for_application(snap: Snapshot) -> Snapshot:
    _validate_snapshot_applicant_shapes(snap)
    snap = _without_placeholder_transport_identities(snap)
    _validate_snapshot_unique_identities(snap)
    return snap


def _without_placeholder_transport_identities(snap: Snapshot) -> Snapshot:
    applicants = [
        applicant
        for applicant in snap.applicants
        if not is_placeholder_transport_identity(applicant.name)
    ]
    roster = [
        member
        for member in snap.roster
        if not is_placeholder_transport_identity(member.name)
    ]
    applicants_unavailable = snap.applicants_unavailable or len(applicants) != len(
        snap.applicants
    )
    roster_unavailable = snap.roster_unavailable or len(roster) != len(snap.roster)
    normalized_applicants = [] if applicants_unavailable else applicants
    normalized_roster = [] if roster_unavailable else roster
    if (
        normalized_applicants == snap.applicants
        and normalized_roster == snap.roster
        and applicants_unavailable == snap.applicants_unavailable
        and roster_unavailable == snap.roster_unavailable
    ):
        return snap
    return replace(
        snap,
        applicants=normalized_applicants,
        roster=normalized_roster,
        applicants_unavailable=applicants_unavailable,
        roster_unavailable=roster_unavailable,
    )


def _validate_snapshot_applicant_shapes(snap: Snapshot) -> None:
    for applicant in snap.applicants:
        if not 1 <= applicant.member_idx <= 5:
            raise ValueError(
                f"invalid applicant member_idx {applicant.applicant_id}:"
                f"{applicant.member_idx}"
            )
        if not applicant.name.strip():
            raise ValueError(
                f"blank applicant identity {applicant.applicant_id}:"
                f"{applicant.member_idx}"
            )


def _validate_snapshot_unique_identities(snap: Snapshot) -> None:
    seen_applicants: set[tuple[int, int]] = set()
    for applicant in snap.applicants:
        identity = (applicant.applicant_id, applicant.member_idx)
        if identity in seen_applicants:
            raise ValueError(
                f"duplicate applicant identity {applicant.applicant_id}:"
                f"{applicant.member_idx}"
            )
        seen_applicants.add(identity)

    seen_roster: set[str] = set()
    for member in snap.roster:
        identity = member.name.strip().lower()
        if not identity:
            raise ValueError("blank roster identity")
        if identity in seen_roster:
            raise ValueError(f"duplicate roster identity {identity}")
        seen_roster.add(identity)


def _read_len_str(
    buf: bytes,
    cursor: int,
    *,
    encoding: str,
    field: str,
) -> tuple[str, int]:
    if cursor >= len(buf):
        raise ValueError(f"{field} length byte missing")
    length = buf[cursor]
    cursor += 1
    end = cursor + length
    if end > len(buf):
        raise ValueError(f"{field} length {length} exceeds remaining payload bytes")
    raw = buf[cursor:end]
    try:
        return raw.decode(encoding), end
    except UnicodeDecodeError as exc:
        raise ValueError(f"{field} contains invalid {encoding}") from exc


def _read_wire_bool(buf: bytes, cursor: int, *, field: str) -> tuple[bool, int]:
    value = buf[cursor]
    cursor += 1
    if value not in (0, 1):
        raise ValueError(f"{field} must be 0 or 1, got {value}")
    return value == 1, cursor


def _read_wire_role(buf: bytes, cursor: int, *, field: str) -> tuple[int, int]:
    value = buf[cursor]
    cursor += 1
    if value not in (0, 1, 2, 3):
        raise ValueError(f"{field} must be one of 0, 1, 2, 3, got {value}")
    return value, cursor


def _minimum_applicant_record_size(wire_ver: int) -> int:
    # Includes the one-byte length prefix for an empty name. The later
    # application validator rejects blank identities; this is only a structural
    # bound that prevents impossible loop counts before cursor parsing.
    size = 4 + 1 + 2 + 2 + 2 + 1 + 1
    if wire_ver >= 0x02:
        size += 1
    if wire_ver >= 0x04:
        size += 2
    if wire_ver >= 0x05:
        size += 8
    return size


@dataclass(frozen=True)
class SnapshotFlags:
    """Header-level partial-snapshot flags carried outside the body bytes."""

    terminal_clear: bool = False
    lfg_unavailable: bool = False
    roster_unavailable: bool = False
    applicants_unavailable: bool = False


def _parse_listing_block(
    buf: bytes, cursor: int, wire_ver: int
) -> tuple[Optional[DecodedListing], int]:
    has_listing, cursor = _read_wire_bool(buf, cursor, field="has_listing")
    if not has_listing:
        return None, cursor
    activity_id = struct.unpack(">I", buf[cursor : cursor + 4])[0]
    cursor += 4
    category_id = 0
    difficulty_id = 0
    if wire_ver >= 0x03:
        category_id = struct.unpack(">H", buf[cursor : cursor + 2])[0]
        cursor += 2
        difficulty_id = struct.unpack(">H", buf[cursor : cursor + 2])[0]
        cursor += 2
    key_level = buf[cursor]
    cursor += 1
    dungeon_name, cursor = _read_len_str(
        buf, cursor, encoding="utf-8", field="listing.dungeon_name"
    )
    listing_name, cursor = _read_len_str(
        buf, cursor, encoding="utf-8", field="listing.listing_name"
    )
    comment, cursor = _read_len_str(
        buf, cursor, encoding="utf-8", field="listing.comment"
    )
    listing = DecodedListing(
        activity_id=activity_id,
        key_level=key_level,
        dungeon_name=dungeon_name,
        listing_name=listing_name,
        comment=comment,
        category_id=category_id,
        difficulty_id=difficulty_id,
    )
    return listing, cursor


def _parse_applicants_block(
    buf: bytes, cursor: int, wire_ver: int
) -> tuple[list[DecodedApplicant], int]:
    # Bound the count by what can structurally fit in this uint16-sized
    # payload rather than a stale product assumption. Grouped applications
    # can legitimately exceed 200 member rows.
    applicants: list[DecodedApplicant] = []
    count = struct.unpack(">H", buf[cursor : cursor + 2])[0]
    cursor += 2
    minimum_tail = 2 if wire_ver >= 0x06 else 0
    remaining_for_applicants = len(buf) - cursor - minimum_tail
    max_structural_count = max(
        0,
        remaining_for_applicants // _minimum_applicant_record_size(wire_ver),
    )
    if count > max_structural_count:
        raise ValueError(
            f"applicant_count {count} cannot fit in {remaining_for_applicants} bytes"
        )
    for _ in range(count):
        aid = struct.unpack(">I", buf[cursor : cursor + 4])[0]
        cursor += 4
        # v0x02 inserts a 1-byte member_idx between applicant_id and class_id.
        # v0x01 has no such byte — implicit member_idx=1 (the leader).
        if wire_ver >= 0x02:
            member_idx = buf[cursor]
            cursor += 1
        else:
            member_idx = 1
        class_id = buf[cursor]
        cursor += 1
        spec_id = struct.unpack(">H", buf[cursor : cursor + 2])[0]
        cursor += 2
        ilvl = struct.unpack(">H", buf[cursor : cursor + 2])[0]
        cursor += 2
        score = struct.unpack(">H", buf[cursor : cursor + 2])[0]
        cursor += 2
        if wire_ver >= 0x04:
            main_score = struct.unpack(">H", buf[cursor : cursor + 2])[0]
            cursor += 2
        else:
            main_score = 0
        if wire_ver >= 0x05:
            rio_profile, cursor = _read_wire_bool(
                buf,
                cursor,
                field="applicant.rio_profile",
            )
            rio_best_key = buf[cursor]
            cursor += 1
            rio_best_dungeon_key = buf[cursor]
            cursor += 1
            rio_timed_at_or_above = buf[cursor]
            cursor += 1
            rio_timed_at_or_above_minus1 = buf[cursor]
            cursor += 1
            rio_timed_at_or_above_minus2 = buf[cursor]
            cursor += 1
            rio_completed_at_or_above_minus1 = buf[cursor]
            cursor += 1
            rio_dungeon_count = buf[cursor]
            cursor += 1
        else:
            rio_profile = False
            rio_best_key = 0
            rio_best_dungeon_key = 0
            rio_timed_at_or_above = 0
            rio_timed_at_or_above_minus1 = 0
            rio_timed_at_or_above_minus2 = 0
            rio_completed_at_or_above_minus1 = 0
            rio_dungeon_count = 0
        role, cursor = _read_wire_role(buf, cursor, field="applicant.role")
        name, cursor = _read_len_str(
            buf, cursor, encoding="utf-8", field="applicant.name"
        )
        applicants.append(
            DecodedApplicant(
                applicant_id=aid,
                class_id=class_id,
                spec_id=spec_id,
                ilvl=ilvl,
                score=score,
                role=role,
                name=name,
                main_score=main_score,
                rio_profile=rio_profile,
                rio_best_key=rio_best_key,
                rio_best_dungeon_key=rio_best_dungeon_key,
                rio_timed_at_or_above=rio_timed_at_or_above,
                rio_timed_at_or_above_minus1=rio_timed_at_or_above_minus1,
                rio_timed_at_or_above_minus2=rio_timed_at_or_above_minus2,
                rio_completed_at_or_above_minus1=rio_completed_at_or_above_minus1,
                rio_dungeon_count=rio_dungeon_count,
                rio_dungeons=[],
                member_idx=member_idx,
            )
        )
    return applicants, cursor


def _parse_roster_block(
    buf: bytes, cursor: int, wire_ver: int
) -> tuple[list[DecodedRosterMember], int]:
    roster: list[DecodedRosterMember] = []
    if wire_ver >= 0x06:
        roster_count = struct.unpack(">H", buf[cursor : cursor + 2])[0]
        cursor += 2
        if roster_count > 40:
            raise ValueError(f"roster_count {roster_count} exceeds sane limit 40")
        for _ in range(roster_count):
            unit_index = buf[cursor]
            cursor += 1
            flags = buf[cursor]
            cursor += 1
            subgroup = buf[cursor]
            cursor += 1
            class_id = buf[cursor]
            cursor += 1
            spec_id = struct.unpack(">H", buf[cursor : cursor + 2])[0]
            cursor += 2
            ilvl = struct.unpack(">H", buf[cursor : cursor + 2])[0]
            cursor += 2
            score = struct.unpack(">H", buf[cursor : cursor + 2])[0]
            cursor += 2
            main_score = struct.unpack(">H", buf[cursor : cursor + 2])[0]
            cursor += 2
            rio_profile, cursor = _read_wire_bool(
                buf,
                cursor,
                field="roster.rio_profile",
            )
            rio_best_key = buf[cursor]
            cursor += 1
            rio_best_dungeon_key = buf[cursor]
            cursor += 1
            rio_timed_at_or_above = buf[cursor]
            cursor += 1
            rio_timed_at_or_above_minus1 = buf[cursor]
            cursor += 1
            rio_timed_at_or_above_minus2 = buf[cursor]
            cursor += 1
            rio_completed_at_or_above_minus1 = buf[cursor]
            cursor += 1
            rio_dungeon_count = buf[cursor]
            cursor += 1
            role, cursor = _read_wire_role(buf, cursor, field="roster.role")
            name, cursor = _read_len_str(
                buf, cursor, encoding="utf-8", field="roster.name"
            )
            roster.append(
                DecodedRosterMember(
                    unit_index=unit_index,
                    flags=flags,
                    subgroup=subgroup,
                    class_id=class_id,
                    spec_id=spec_id,
                    ilvl=ilvl,
                    score=score,
                    main_score=main_score,
                    rio_profile=rio_profile,
                    rio_best_key=rio_best_key,
                    rio_best_dungeon_key=rio_best_dungeon_key,
                    rio_timed_at_or_above=rio_timed_at_or_above,
                    rio_timed_at_or_above_minus1=rio_timed_at_or_above_minus1,
                    rio_timed_at_or_above_minus2=rio_timed_at_or_above_minus2,
                    rio_completed_at_or_above_minus1=rio_completed_at_or_above_minus1,
                    rio_dungeon_count=rio_dungeon_count,
                    role=role,
                    name=name,
                    rio_dungeons=[],
                )
            )
    return roster, cursor


def _parse_payload(
    buf: bytes,
    wire_ver: int = 0x01,
    *,
    flags: SnapshotFlags | None = None,
    terminal_clear: bool = False,
    lfg_unavailable: bool = False,
    roster_unavailable: bool = False,
    applicants_unavailable: bool = False,
) -> Snapshot:
    """Cursor-based parse of body (already past 9-byte header). Returns Snapshot.
    Raises IndexError if buf truncated (caught by caller as decode failure).

    Pass header-level partial flags as `flags`; the legacy boolean kwargs
    remain as a compat wrapper and are folded into `SnapshotFlags` when
    `flags` is None. When both are given, `flags` wins.

    wire_ver gates block layout:
      * v0x01: legacy single-member applicants.
      * v0x02: adds applicant member_idx.
      * v0x03: adds listing category_id + difficulty_id.
      * v0x04: adds applicant main_score after current score.
      * v0x05: adds compact RaiderIO completion summary after main_score.
      * v0x06: adds current party/raid roster after applicants.
      * v0x07: adds optional leader keystone context after version block.
      * v0x08: adds header flags for terminal clear and partial LFG snapshots.
      * v0x09: adds a header flag for snapshots that omitted the roster block.
      * v0x0B: adds an applicant-surface flag while retaining the v9 body.
    """
    if flags is None:
        flags = SnapshotFlags(
            terminal_clear=terminal_clear,
            lfg_unavailable=lfg_unavailable,
            roster_unavailable=roster_unavailable,
            applicants_unavailable=applicants_unavailable,
        )
    cursor = 0
    listing, cursor = _parse_listing_block(buf, cursor, wire_ver)
    version: Optional[DecodedVersion] = None
    leader_key: Optional[DecodedLeaderKey] = None

    # Version block
    has_version, cursor = _read_wire_bool(buf, cursor, field="has_version")
    if has_version:
        addon_version, cursor = _read_len_str(
            buf, cursor, encoding="ascii", field="version.addon_version"
        )
        game_version, cursor = _read_len_str(
            buf, cursor, encoding="ascii", field="version.game_version"
        )
        region_id = buf[cursor]
        cursor += 1
        player_name, cursor = _read_len_str(
            buf, cursor, encoding="utf-8", field="version.player_name"
        )
        version = DecodedVersion(
            addon_version=addon_version,
            game_version=game_version,
            region_id=region_id,
            player_name=player_name,
        )

    if wire_ver >= 0x07:
        has_leader_key, cursor = _read_wire_bool(
            buf,
            cursor,
            field="has_leader_key",
        )
        if has_leader_key:
            key_level = buf[cursor]
            cursor += 1
            challenge_map_id = struct.unpack(">H", buf[cursor : cursor + 2])[0]
            cursor += 2
            player_name, cursor = _read_len_str(
                buf, cursor, encoding="utf-8", field="leader_key.player_name"
            )
            leader_key = DecodedLeaderKey(
                key_level=key_level,
                challenge_map_id=challenge_map_id,
                player_name=player_name,
            )

    applicants, cursor = _parse_applicants_block(buf, cursor, wire_ver)

    roster, cursor = _parse_roster_block(buf, cursor, wire_ver)

    if cursor != len(buf):
        raise ValueError(
            f"trailing or truncated payload bytes: consumed {cursor} of {len(buf)}"
        )

    return Snapshot(
        listing=listing,
        version=version,
        leader_key=leader_key,
        applicants=applicants,
        roster=roster,
        terminal_clear=flags.terminal_clear,
        lfg_unavailable=flags.lfg_unavailable,
        roster_unavailable=flags.roster_unavailable,
        applicants_unavailable=flags.applicants_unavailable,
    )
