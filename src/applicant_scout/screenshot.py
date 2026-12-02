"""Screenshot-folder watcher + QR decoder for ApplicantScout transport.

Replaces the prior custom pixel-marker transport. Addon encodes binary payload
as a QR code via embedded lua-qrcode library, renders it in a frame anchored
TOPLEFT of UIParent, calls Screenshot() — image appears in _retail_/Screenshots/.
We watch that folder, decode QR via pyzbar (battle-tested zbar library —
handles dense QR versions reliably when module boundaries are pixel-aligned,
where opencv's QRCodeDetector empirically failed for large applicant payloads),
parse bytes through the binary format below, and emit a Snapshot via Qt signal.

Complete logical snapshots mirror `ApplicantScout.lua::BuildPayload`
byte-for-byte: header "APS1" + version + uint16 length + flags/reserved bytes,
then listing block + version block + applicant array + CRC32 trailer. Oversized
snapshots use bounded APS1 v10 fragment envelopes and are emitted only after
the original logical payload has been reassembled and validated. Pure binary,
big-endian, see addon for spec.
QR is purely a transport layer over those bytes — Reed-Solomon ECC built into
QR handles JPG quantization noise, partial occlusion, and rotation. Current
Addon builds use legacy-compatible hex text for normal payloads and bounded
hex fragment frames for oversized payloads.

CRITICAL: only files whose QR successfully decodes AND magic matches "APS1"
are deleted. User's manual screenshots (no QR / unrelated QR / wrong magic)
are preserved.
"""

from __future__ import annotations

import argparse
from collections import deque
from itertools import count
import hashlib
import json
import logging
import math
import os
import struct
import sys
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Optional, cast

from PIL import Image
from PySide6.QtCore import QObject, Signal
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from . import log_throttle as _log_throttle
from .atomic_io import atomic_write_text
from .constants import can_be_keystone_listing
from .producer_identity import is_placeholder_transport_identity
from .verified_file_cleanup import unlink_verified_file


_log = logging.getLogger("applicant_scout.screenshot")
pyzbar_decode = None
ZBarSymbol = None


class QRDecoderUnavailable(RuntimeError):
    """Raised when the native zbar/pyzbar decoder cannot be imported."""


class QRScanFailed(RuntimeError):
    """Raised when an available decoder cannot complete this image scan."""


# ─── Wire format constants (must match addon's ApplicantScout.lua) ───────────
MAGIC = b"APS1"
# Allow-list of accepted wire versions. v0x01 = single member only (legacy);
# v0x02 = adds 1-byte member_idx between applicant_id and class_id, supports
# multi-member group apps (one block per member, all sharing applicant_id).
# v0x03 = adds listing category_id + difficulty_id.
# v0x04 = adds per-applicant RaiderIO main_score after current score.
# v0x05 = adds compact target-relative RaiderIO completion summary.
# v0x06 = adds current group roster.
# v0x07 = adds current group leader keystone context.
# v0x08 = adds terminal/LFG-unavailable partial flags.
# v0x09 = adds roster-unavailable partial flag for QR-overflow fallback.
# v0x0A = bounded transport fragment containing one slice of a complete logical
# payload. Fragments are assembled before any Snapshot reaches application code.
# v0x0B = v9 body plus an applicant-surface-unavailable flag. Producers retain
# v9 for ordinary frames so mixed-version rollout fails closed only on the new
# applicant-partial generations.
# Set, not a min/max range — future versions may be incompatible with v1 but compatible
# with v2; explicit allow-list is the cleanest contract.
WIRE_VERSIONS_SUPPORTED = {
    0x01,
    0x02,
    0x03,
    0x04,
    0x05,
    0x06,
    0x07,
    0x08,
    0x09,
    0x0A,
    0x0B,
}
APS1_FLAG_TERMINAL_CLEAR = 0x01
APS1_FLAG_LFG_UNAVAILABLE = 0x02
APS1_FLAG_ROSTER_UNAVAILABLE = 0x04
APS1_FLAG_APPLICANTS_UNAVAILABLE = 0x08
APS1_KNOWN_V8_FLAGS = APS1_FLAG_TERMINAL_CLEAR | APS1_FLAG_LFG_UNAVAILABLE
APS1_KNOWN_V9_FLAGS = APS1_KNOWN_V8_FLAGS | APS1_FLAG_ROSTER_UNAVAILABLE
APS1_KNOWN_V11_FLAGS = APS1_KNOWN_V9_FLAGS | APS1_FLAG_APPLICANTS_UNAVAILABLE
APS1_FRAGMENT_VERSION = 0x0A
APS1_FRAGMENT_CHUNK_BYTES = 640
APS1_FRAGMENT_MIN_CHUNKS = 2
APS1_FRAGMENT_MAX_CHUNKS = 128
APS1_FRAGMENT_METADATA_BYTES = 18
APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS = 300.0

STABLE_SIZE_TIMEOUT = 2.0  # seconds to wait for file size to stabilize
STABLE_SIZE_POLL = 0.05  # poll interval
SUPPORTED_SCREENSHOT_SUFFIXES = frozenset({".jpg", ".jpeg", ".tga"})
_SCREENSHOT_NAME_PREFIX = "WoWScrnShot_"
QR_SCAN_CROP_PX = 720
SLOW_SCREENSHOT_STAGE_LOG_S = 0.75
_QR_RECOVERY_WHITE_THRESHOLD = 220
_QR_RECOVERY_MIN_SIDE_PX = 84
_QR_MIN_VERSION = 1
_QR_MAX_VERSION = 40
_QR_MODULES_BASE = 17
_QR_MODULES_PER_VERSION = 4
_QR_FINDER_MODULES = 7
_QR_TIMING_PATTERN_MARGIN = 8
_QR_STANDARD_QUIET_MODULES = 4
_QR_RECOVERY_RENDER_MODULE_PX = 4
_QR_RECOVERY_QUIET_ZONES = (2, 3, _QR_STANDARD_QUIET_MODULES)
_QR_RECOVERY_MAX_FINDER_ERRORS = 6
_QR_RECOVERY_MAX_TIMING_ERRORS = 4
_QR_RECOVERY_EDGE_NONWHITE_RUN = 2
_QR_RECOVERY_BLACK_THRESHOLD = 128
_QR_RECOVERY_MIN_MODULE_PX = 2.0
_QR_RECOVERY_MAX_MODULE_PX = 10.0

# WHY: stable prefix lets the overlay count consecutive rejects into an update banner.
WIRE_VERSION_REJECT_REASON = "unsupported wire version"


# Cap each startup-cleanup pass at the most-recent N unknown screenshots.
# Manual fingerprints persist. Later starts and the background sweep advance
# through older files without monopolizing decoding beside WoW.
_BACKLOG_CLEANUP_LIMIT = 500
_BACKLOG_EXAMINED_LIMIT = 500
_BACKLOG_PHASE_SECONDS = 1.0
_STARTUP_FILE_EVENT_LIMIT = 500
# Recent frames retain the larger envelope above because a fresh fragmented
# snapshot may need many files to reassemble. Historical files are cleanup-only:
# keep startup and supervisor slices small so old QR/JPG work yields to live
# captures instead of occupying the decoder for a whole folder.
_BACKLOG_HISTORICAL_CLEANUP_LIMIT = 4
_HISTORICAL_SWEEP_INTERVAL_SECONDS = 600.0
_CLEANUP_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0)
_CLEANUP_PENDING_LIMIT = 256
_BACKLOG_INCOMPLETE_SCAN_LIMIT = 4
# The live observer can remain healthy after an unexpected startup backlog
# failure, so it will not trigger the normal observer-restart rescan. Keep one
# worker alive with a capped backoff until the transient filesystem/decoder
# failure clears or shutdown cancels the wait.
_BACKLOG_SCAN_RETRY_INITIAL_SECONDS = 0.5
_BACKLOG_SCAN_RETRY_MAX_SECONDS = 30.0
_RECENT_WORK_KEY_TTL_SECONDS = 3.0
_GENERATION_RETRY_DELAY_SECONDS = 0.05
_INCOMPLETE_SCAN_RETRY_DELAY_SECONDS = 0.35
_TRANSIENT_SCAN_RETRY_DELAY_SECONDS = 0.15
_TRANSIENT_SCAN_MAX_RETRIES = 2
# Bump when no-marker classification changes so older fingerprints are
# reconsidered exactly once by the new decoder rather than hidden forever.
_MANUAL_INDEX_VERSION = 3
_SOURCE_OBSERVATION_ORDER = count(1)
_MANUAL_INDEX_FILE_PREFIX = f"screenshot-manual-index-v{_MANUAL_INDEX_VERSION}"
# M5: fingerprints are write-once per decoder revision, but a pathological
# Screenshots folder (years of captures) could still grow the JSON without
# bound. FIFO cap keeps the file small; evicted fingerprints are simply
# re-examined once by a later scan.
_MANUAL_INDEX_MAX_KEYS = 10000


_DECODER_UNAVAILABLE_ACTION = (
    "reinstall pyzbar/zbar and check the zbar DLL is on PATH"
)


def _actionable_decoder_reason(reason: str | None) -> str:
    """Keep the decoder chip prefix, append the reinstall/DLL fix-it hint."""
    base = (reason or "").strip() or "QR decoder unavailable"
    if _DECODER_UNAVAILABLE_ACTION in base:
        return base
    return f"{base} ({_DECODER_UNAVAILABLE_ACTION})"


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


def _unlink_if_source_matches(
    path: Path,
    expected: SnapshotSource | None,
) -> bool:
    """Delete only the file generation that was inspected by the caller."""
    if expected is None or expected.file_identity is None:
        return False
    if os.path.normcase(os.path.abspath(expected.file_id)) != os.path.normcase(
        os.path.abspath(path)
    ):
        return False
    return unlink_verified_file(
        path,
        identity=expected.file_identity,
        mtime_ns=expected.mtime_ns,
        size=expected.size,
    )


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


@dataclass(frozen=True)
class DecodeResult:
    snapshot: Optional[Snapshot]
    has_marker: bool
    error_reason: Optional[str] = None
    decoder_unavailable: bool = False
    fragment: Optional[SnapshotFragment] = None
    fragment_candidate: bool = False
    transport_suspected: bool = False
    scan_incomplete: bool = False


@dataclass
class _QRScanDiagnostics:
    transport_suspected: bool = False


@dataclass(frozen=True)
class ScreenshotCleanupSummary:
    scanned: int
    markers_found: int
    deleted: int
    preserved: int
    unstable: int
    scan_errors: int
    decode_errors: int
    delete_failed: int
    limited: bool


# ─── QR detection + payload extraction ──────────────────────────────────────
def _decode_qr_symbols(img: Image.Image) -> list[bytes]:
    try:
        global pyzbar_decode
        global ZBarSymbol
        # WHY: pyzbar loads the native zbar wrapper and can cost about a second
        # on Windows. Keep it off the companion startup path; screenshot decode
        # runs from the watcher/backlog worker after the UI can paint.
        decoder = pyzbar_decode
        symbol_type = ZBarSymbol
        if decoder is None:
            try:
                from pyzbar.pyzbar import ZBarSymbol as imported_symbol_type
                from pyzbar.pyzbar import decode as imported_decoder
            except Exception as exc:  # noqa: BLE001
                raise QRDecoderUnavailable(f"QR decoder unavailable: {exc}") from exc

            decoder = imported_decoder
            symbol_type = imported_symbol_type
            pyzbar_decode = imported_decoder
            ZBarSymbol = imported_symbol_type

        symbols = [symbol_type.QRCODE] if symbol_type is not None else None
        results = decoder(img, symbols=symbols)
    except QRDecoderUnavailable:
        raise
    except Exception as e:
        _log.debug("pyzbar error: %s", e)
        raise QRScanFailed(f"QR scan failed: {e}") from e
    return [bytes(r.data) for r in results]


def _has_appscout_symbol(payloads: list[bytes]) -> bool:
    return bool(_collect_appscout_qr_candidates(payloads))


def _white_edge_extent(img: Image.Image, *, horizontal: bool) -> int | None:
    """Measure a white square flush with the image's top-left corner."""
    major = img.width if horizontal else img.height
    cross = min(2, img.height if horizontal else img.width)
    if major < _QR_RECOVERY_MIN_SIDE_PX or cross <= 0:
        return None

    def edge_is_white(index: int) -> bool:
        for offset in range(cross):
            point = (index, offset) if horizontal else (offset, index)
            if cast(int, img.getpixel(point)) < _QR_RECOVERY_WHITE_THRESHOLD:
                return False
        return True

    if not edge_is_white(0):
        return None
    nonwhite_run = 0
    for index in range(1, major):
        if edge_is_white(index):
            nonwhite_run = 0
            continue
        nonwhite_run += 1
        if nonwhite_run >= _QR_RECOVERY_EDGE_NONWHITE_RUN:
            return index - 1
    return major


def _finder_pattern_errors(
    pixels: Any,
    *,
    row: int,
    column: int,
) -> int:
    errors = 0
    last = _QR_FINDER_MODULES - 1
    for y in range(_QR_FINDER_MODULES):
        for x in range(_QR_FINDER_MODULES):
            expected_dark = (
                y in (0, last) or x in (0, last) or (2 <= y <= 4 and 2 <= x <= 4)
            )
            actual_dark = (
                cast(int, pixels[column + x, row + y]) < _QR_RECOVERY_BLACK_THRESHOLD
            )
            errors += actual_dark != expected_dark
    return errors


def _timing_pattern_errors(pixels: Any, modules: int) -> int:
    errors = 0
    timing_index = _QR_FINDER_MODULES - 1
    for index in range(
        _QR_TIMING_PATTERN_MARGIN,
        modules - _QR_TIMING_PATTERN_MARGIN,
    ):
        expected_dark = index % 2 == 0
        errors += (
            cast(int, pixels[index, timing_index]) < _QR_RECOVERY_BLACK_THRESHOLD
        ) != expected_dark
        errors += (
            cast(int, pixels[timing_index, index]) < _QR_RECOVERY_BLACK_THRESHOLD
        ) != expected_dark
    return errors


def _sample_qr_recovery_candidate(
    square: Image.Image,
    *,
    side: int,
    version: int,
    quiet: int,
) -> tuple[tuple[int, int, int], Image.Image] | None:
    modules = _QR_MODULES_BASE + _QR_MODULES_PER_VERSION * version
    total = modules + 2 * quiet
    module_px = side / total
    if not _QR_RECOVERY_MIN_MODULE_PX <= module_px <= _QR_RECOVERY_MAX_MODULE_PX:
        return None

    with square.resize(
        (total, total),
        resample=Image.Resampling.NEAREST,
    ) as sampled_total:
        sampled = sampled_total.crop((quiet, quiet, quiet + modules, quiet + modules))

    accepted = False
    try:
        pixels = sampled.load()
        assert pixels is not None
        finder_errors = _finder_pattern_errors(pixels, row=0, column=0)
        if finder_errors > _QR_RECOVERY_MAX_FINDER_ERRORS:
            return None
        finder_errors += _finder_pattern_errors(
            pixels,
            row=0,
            column=modules - _QR_FINDER_MODULES,
        )
        if finder_errors > _QR_RECOVERY_MAX_FINDER_ERRORS:
            return None
        finder_errors += _finder_pattern_errors(
            pixels,
            row=modules - _QR_FINDER_MODULES,
            column=0,
        )
        if finder_errors > _QR_RECOVERY_MAX_FINDER_ERRORS:
            return None
        timing_errors = _timing_pattern_errors(pixels, modules)
        if timing_errors > _QR_RECOVERY_MAX_TIMING_ERRORS:
            return None
        accepted = True
        return (finder_errors + timing_errors, version, quiet), sampled
    finally:
        if not accepted:
            sampled.close()


def _render_normalized_qr(sampled: Image.Image) -> Image.Image:
    modules = sampled.width
    render_px = _QR_RECOVERY_RENDER_MODULE_PX
    quiet_px = _QR_STANDARD_QUIET_MODULES * render_px
    total_modules = modules + 2 * _QR_STANDARD_QUIET_MODULES
    normalized = Image.new(
        "L",
        (total_modules * render_px, total_modules * render_px),
        255,
    )
    with sampled.resize(
        (modules * render_px, modules * render_px),
        resample=Image.Resampling.NEAREST,
    ) as rendered_modules:
        normalized.paste(rendered_modules, (quiet_px, quiet_px))
    return normalized


def _qr_recovery_candidate_versions(side: int) -> range:
    """Narrow QR versions by measured side before sampling (M3).

    A hypothesis with ``modules = 17 + 4*version`` and ``quiet`` border
    modules only survives _sample_qr_recovery_candidate when
    ``side / (modules + 2*quiet)`` falls inside the accepted module-pixel
    window. Solve that window for the version range per quiet zone and take
    the union: versions outside it score nothing, so skipping them is
    behavior-preserving while cutting the worst case from 120 hypotheses.
    """
    low = 10**9
    high = -(10**9)
    for quiet in _QR_RECOVERY_QUIET_ZONES:
        raw_low = (
            side / _QR_RECOVERY_MAX_MODULE_PX - 2 * quiet - _QR_MODULES_BASE
        ) / _QR_MODULES_PER_VERSION
        raw_high = (
            side / _QR_RECOVERY_MIN_MODULE_PX - 2 * quiet - _QR_MODULES_BASE
        ) / _QR_MODULES_PER_VERSION
        # WHY: the epsilon keeps float-division drift from excluding a version
        # whose module size sits exactly on the acceptance boundary.
        # Over-inclusion is harmless (the sampler still scores fairly).
        low = min(low, math.ceil(raw_low - 1e-9))
        high = max(high, math.floor(raw_high + 1e-9))
    low = max(low, _QR_MIN_VERSION)
    high = min(high, _QR_MAX_VERSION)
    if low > high:
        return range(0)
    return range(low, high + 1)


def _normalized_top_left_qr(img: Image.Image) -> Image.Image | None:
    """Recover a QR whose fractional UI scale blurred module boundaries.

    ApplicantScout's historical renderer placed the QR flush with TOPLEFT and
    used UI units as if they were physical pixels. At fractional effective
    scales that produces alternating module widths which zbar may reject even
    though module centres remain intact. Recognise the three finder patterns
    plus both timing rows, then rebuild an integer-pixel QR for one final zbar
    pass. This is only candidate recovery; APS1 parsing and CRC remain the
    ownership boundary used by callers.
    """
    # WHY: reject ordinary screenshots using only the measured edge pixels;
    # converting an entire 4K frame allocates work unrelated to QR recovery.
    with img.crop((0, 0, img.width, min(2, img.height))) as edge:
        with edge.convert("L") as gray_edge:
            width = _white_edge_extent(gray_edge, horizontal=True)
    if width is None:
        return None
    with img.crop((0, 0, min(2, img.width), img.height)) as edge:
        with edge.convert("L") as gray_edge:
            height = _white_edge_extent(gray_edge, horizontal=False)
    if height is None:
        return None
    side = min(width, height)
    if side < _QR_RECOVERY_MIN_SIDE_PX or abs(width - height) > max(2, side // 100):
        return None
    with img.crop((0, 0, side, side)) as square_source:
        gray = square_source.convert("L")
    best: tuple[tuple[int, int, int], Image.Image] | None = None
    try:
        with gray.crop((0, 0, side, side)) as square:
            # M3: versions iterate ascending, so the first zero-error
            # (finder + timing) candidate is the global minimum — no later
            # hypothesis can beat (0, version, quiet).
            perfect = False
            for version in _qr_recovery_candidate_versions(side):
                for quiet in _QR_RECOVERY_QUIET_ZONES:
                    candidate = _sample_qr_recovery_candidate(
                        square,
                        side=side,
                        version=version,
                        quiet=quiet,
                    )
                    if candidate is None:
                        continue
                    if best is None or candidate[0] < best[0]:
                        if best is not None:
                            best[1].close()
                        best = candidate
                        if best[0][0] == 0:
                            perfect = True
                            break
                    else:
                        candidate[1].close()
                if perfect:
                    break

        if best is None:
            return None
        (_score, version, source_quiet), sampled = best
        normalized = _render_normalized_qr(sampled)
        _log.debug(
            "normalised top-left QR candidate: version=%d source_quiet=%d side=%d",
            version,
            source_quiet,
            side,
        )
        return normalized
    finally:
        if best is not None:
            best[1].close()
        gray.close()


def _recover_top_left_qr_symbols(img: Image.Image) -> tuple[list[bytes], bool]:
    normalized = _normalized_top_left_qr(img)
    if normalized is None:
        return [], False
    with normalized:
        payloads = _decode_qr_symbols(normalized)
    # Recovery is heuristic candidate discovery. Do not let geometry plus the
    # four-byte magic broaden the deletion boundary: only return a symbol after
    # the complete APS1 parser (including CRC and fragment validation) accepts
    # it. Normal zbar scans retain their historical marker-failure behaviour.
    accepted: list[bytes] = []
    appscout_candidate_found = False
    for symbol_payload in payloads:
        candidates = _collect_appscout_qr_candidates([symbol_payload])
        appscout_candidate_found = appscout_candidate_found or bool(candidates)
        for _kind, raw in candidates:
            try:
                parsed, _error = _try_parse_appscout_candidate(raw)
            except Exception:  # noqa: BLE001 - preserve uncertain screenshots
                parsed = None
            if isinstance(parsed, (Snapshot, SnapshotFragment)):
                accepted.append(symbol_payload)
                break
    return accepted, appscout_candidate_found


def _recover_top_left_qr_symbols_with_diagnostics(
    img: Image.Image,
    diagnostics: _QRScanDiagnostics | None,
) -> list[bytes]:
    recovered_payloads, suspected = _recover_top_left_qr_symbols(img)
    if diagnostics is not None and suspected:
        diagnostics.transport_suspected = True
    return recovered_payloads


def _iter_qr_symbol_data_batches(
    image_path: Path,
    diagnostics: _QRScanDiagnostics | None = None,
) -> Iterator[list[bytes]]:
    """Yield raw pyzbar symbol batches from one screenshot image.

    pyzbar exposes zbar's payload pointer together with an explicit data length,
    so embedded NUL bytes survive intact. That lets us support both transport
    variants the addon may emit:
      * legacy hex text QR (decode via `bytes.fromhex(...)`)
      * raw APS1 byte-mode QR fallback for oversized payloads

    The top-left crop is yielded first for normal transport performance. If the
    crop contains an ApplicantScout marker but its payload later fails parsing,
    callers can continue to the full-image batch and recover from a stale/corrupt
    QR in the crop while a valid moved/debug QR exists elsewhere in the screenshot.
    """
    # Context-managed Image.open: PIL keeps a lazy file handle until pixel
    # access. If pyzbar_decode raises before the bitmap is materialised
    # (corrupt image, library bug), bare `Image.open(...)` leaks the handle —
    # subsequent `path.unlink()` in `_on_new_file` then PermissionErrors on
    # Windows (file in use). With-block guarantees release on every exit path.
    try:
        with Image.open(image_path) as img:
            width, height = img.size
            crop_width = min(QR_SCAN_CROP_PX, width)
            crop_height = min(QR_SCAN_CROP_PX, height)
            if crop_width < width or crop_height < height:
                # WHY: ApplicantScout keeps the transport QR at TOPLEFT during
                # normal sessions. Scanning a 720px crop avoids a full-screen
                # zbar pass on 1440p/4K screenshots; fallback preserves manual
                # /apscout qrmove positions and future non-default layouts.
                with img.crop((0, 0, crop_width, crop_height)) as cropped:
                    payloads = _decode_qr_symbols(cropped)
                if _has_appscout_symbol(payloads):
                    yield payloads
                    full_payloads = _decode_qr_symbols(img)
                    if full_payloads:
                        yield full_payloads
                    return
                recovered_payloads = _recover_top_left_qr_symbols_with_diagnostics(
                    img,
                    diagnostics,
                )
                if recovered_payloads:
                    yield recovered_payloads
                    return
                full_payloads = _decode_qr_symbols(img)
                if full_payloads:
                    yield full_payloads
                return
            payloads = _decode_qr_symbols(img)
            if payloads:
                yield payloads
            if not _has_appscout_symbol(payloads):
                recovered_payloads = _recover_top_left_qr_symbols_with_diagnostics(
                    img,
                    diagnostics,
                )
                if recovered_payloads:
                    yield recovered_payloads
    except (QRDecoderUnavailable, QRScanFailed):
        raise
    except Exception as e:  # noqa: BLE001 - oversized/corrupt images must surface as scan failure
        _log.debug("Image.open failed %s: %s", image_path.name, e)
        raise QRScanFailed(f"could not read screenshot image: {e}") from e


def _decode_legacy_hex_qr(data: bytes) -> Optional[bytes]:
    try:
        decoded = bytes.fromhex(data.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    return decoded if decoded.startswith(MAGIC) else None


def _collect_appscout_qr_candidates(
    symbol_payloads: list[bytes],
) -> list[tuple[str, bytes]]:
    """Return ordered ApplicantScout payload candidates from one QR scan.

    WHY preserve this order: legacy companions only understand hex, so the
    addon keeps hex as its normal path and uses raw byte-mode only for
    oversize-overflow escape. New companions should still prefer raw APS1
    payloads when both appear in one image, but they must keep legacy hex
    support for backlog screenshots and mixed-version rollouts.
    """
    raw_candidates: list[tuple[str, bytes]] = []
    hex_candidates: list[tuple[str, bytes]] = []
    for data in symbol_payloads:
        if data.startswith(MAGIC):
            raw_candidates.append(("raw", data))
            continue
        decoded = _decode_legacy_hex_qr(data)
        if decoded is not None:
            hex_candidates.append(("hex", decoded))
    return raw_candidates + hex_candidates


def _try_parse_appscout_candidate(
    raw: bytes,
) -> tuple[Snapshot | SnapshotFragment | None, Optional[str]]:
    """Validate and parse one already-identified APS1 payload candidate."""
    if len(raw) < 9:
        return None, "payload shorter than 9-byte header"

    wire_ver = raw[4]
    if wire_ver not in WIRE_VERSIONS_SUPPORTED:
        return None, f"{WIRE_VERSION_REJECT_REASON} 0x{wire_ver:02x}"
    flags = raw[7]
    reserved2 = raw[8]
    if wire_ver == APS1_FRAGMENT_VERSION:
        if flags or reserved2:
            return (
                None,
                f"unsupported APS1 v10 reserved bytes 0x{flags:02x} 0x{reserved2:02x}",
            )
    elif wire_ver >= 0x08:
        known_flags = (
            APS1_KNOWN_V11_FLAGS
            if wire_ver == 0x0B
            else APS1_KNOWN_V9_FLAGS
            if wire_ver >= 0x09
            else APS1_KNOWN_V8_FLAGS
        )
        unknown_flags = flags & ~known_flags
        if unknown_flags:
            return None, f"unsupported APS1 v{wire_ver} flags 0x{unknown_flags:02x}"
        if flags & APS1_FLAG_TERMINAL_CLEAR and flags & APS1_FLAG_LFG_UNAVAILABLE:
            return None, "terminal and LFG-unavailable flags are mutually exclusive"
        if flags & APS1_FLAG_TERMINAL_CLEAR and flags & (
            APS1_FLAG_ROSTER_UNAVAILABLE | APS1_FLAG_APPLICANTS_UNAVAILABLE
        ):
            return (
                None,
                "terminal and partial-unavailable flags are mutually exclusive",
            )
        if reserved2:
            return None, f"unsupported APS1 v{wire_ver} reserved byte 0x{reserved2:02x}"
    elif flags or reserved2:
        return (
            None,
            f"unsupported APS1 pre-v8 reserved bytes 0x{flags:02x} 0x{reserved2:02x}",
        )

    total_len = struct.unpack(">H", raw[5:7])[0]
    # Sanity: 13 = minimum valid body (9 header + 1 has_listing=0 + 1
    # has_version=0 + 2 applicant_count=0 + 4 CRC trailer).
    if total_len < 13 or total_len > len(raw):
        return None, f"invalid total_len {total_len} for {len(raw)} decoded bytes"
    if total_len != len(raw):
        return (
            None,
            f"trailing decoded bytes: total_len {total_len} for {len(raw)} decoded bytes",
        )

    payload = raw[:total_len]
    body = payload[:-4]
    expected_crc = struct.unpack(">I", payload[-4:])[0]
    actual_crc = zlib.crc32(body) & 0xFFFFFFFF
    if expected_crc != actual_crc:
        return (
            None,
            f"CRC mismatch expected {expected_crc:08x} actual {actual_crc:08x}",
        )

    if wire_ver == APS1_FRAGMENT_VERSION:
        fragment_body = body[9:]
        if len(fragment_body) < APS1_FRAGMENT_METADATA_BYTES + 1:
            return None, "v10 fragment body is shorter than metadata plus one byte"
        (
            stream_id,
            generation,
            chunk_index,
            chunk_count,
            inner_total_len,
            inner_crc32,
        ) = struct.unpack(">IIHHHI", fragment_body[:APS1_FRAGMENT_METADATA_BYTES])
        chunk = fragment_body[APS1_FRAGMENT_METADATA_BYTES:]
        if not APS1_FRAGMENT_MIN_CHUNKS <= chunk_count <= APS1_FRAGMENT_MAX_CHUNKS:
            return (
                None,
                f"v10 chunk_count {chunk_count} outside "
                f"{APS1_FRAGMENT_MIN_CHUNKS}..{APS1_FRAGMENT_MAX_CHUNKS}",
            )
        if chunk_index >= chunk_count:
            return (
                None,
                f"v10 chunk_index {chunk_index} outside chunk_count {chunk_count}",
            )
        if not 13 <= inner_total_len <= 0xFFFF:
            return None, f"v10 invalid inner_total_len {inner_total_len}"
        expected_count = (
            inner_total_len + APS1_FRAGMENT_CHUNK_BYTES - 1
        ) // APS1_FRAGMENT_CHUNK_BYTES
        if chunk_count != expected_count:
            return (
                None,
                f"v10 chunk_count {chunk_count} does not match inner_total_len "
                f"{inner_total_len} ({expected_count} expected)",
            )
        expected_chunk_len = APS1_FRAGMENT_CHUNK_BYTES
        if chunk_index == chunk_count - 1:
            expected_chunk_len = inner_total_len - (
                APS1_FRAGMENT_CHUNK_BYTES * (chunk_count - 1)
            )
        if len(chunk) != expected_chunk_len:
            return (
                None,
                f"v10 chunk {chunk_index}/{chunk_count} has {len(chunk)} bytes; "
                f"expected {expected_chunk_len}",
            )
        return (
            SnapshotFragment(
                stream_id=stream_id,
                generation=generation,
                chunk_index=chunk_index,
                chunk_count=chunk_count,
                inner_total_len=inner_total_len,
                inner_crc32=inner_crc32,
                chunk=chunk,
            ),
            None,
        )

    try:
        snap = _parse_payload(
            body[9:],
            wire_ver,
            terminal_clear=bool(flags & APS1_FLAG_TERMINAL_CLEAR),
            lfg_unavailable=bool(flags & APS1_FLAG_LFG_UNAVAILABLE),
            roster_unavailable=bool(flags & APS1_FLAG_ROSTER_UNAVAILABLE),
            applicants_unavailable=bool(flags & APS1_FLAG_APPLICANTS_UNAVAILABLE),
        )  # skip 9-byte header
        snap = validate_snapshot_for_application(snap)
    except (IndexError, UnicodeDecodeError, struct.error, ValueError) as e:
        return None, f"parse error: {e}"
    return snap, None


def _try_parse_appscout_payload(raw: bytes) -> tuple[Optional[Snapshot], Optional[str]]:
    """Parse one complete logical snapshot while preserving the legacy API."""
    parsed, error = _try_parse_appscout_candidate(raw)
    if isinstance(parsed, SnapshotFragment):
        return None, "v10 fragment requires watcher assembly"
    return parsed, error


def is_wire_version_reject_reason(reason: object) -> bool:
    """True when a decode-failure reason reports an unknown wire version.

    Callers match on the WIRE_VERSION_REJECT_REASON prefix rather than the
    full string because the pipeline prefixes the transport kind
    ("hex: ..."/"raw: ..."). Non-string and empty reasons never match.
    """
    return isinstance(reason, str) and WIRE_VERSION_REJECT_REASON in reason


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


def _decode_screenshot_result(image_path: Path) -> DecodeResult:
    """Decode and parse a screenshot image with diagnostics.

    has_marker=True when the image's QR contained the APS1 magic, REGARDLESS of
    whether the rest of the payload parsed cleanly. snapshot=None with
    has_marker=True means our file but corrupt (truncated write / version
    skew / CRC mismatch) — caller should still delete it; the next snapshot
    in ≤0.5s will succeed.

    Normal pixel-aligned transport stops after the top-left crop. Full-screen
    and normalized scans run only as fallbacks when that fast path has no valid
    ApplicantScout candidate.
    """
    first_error: Optional[str] = None
    has_marker = False
    has_fragment_candidate = False
    try:
        diagnostics = _QRScanDiagnostics()
        batches = _iter_qr_symbol_data_batches(image_path, diagnostics)
        for symbol_payloads in batches:
            candidates = _collect_appscout_qr_candidates(symbol_payloads)
            if not candidates:
                continue
            has_marker = True
            for kind, raw in candidates:
                is_fragment_candidate = len(raw) > 4 and raw[4] == APS1_FRAGMENT_VERSION
                has_fragment_candidate = has_fragment_candidate or is_fragment_candidate
                try:
                    if is_fragment_candidate:
                        parsed, err = _try_parse_appscout_candidate(raw)
                    else:
                        parsed, err = _try_parse_appscout_payload(raw)
                except Exception as exc:  # noqa: BLE001
                    err = (
                        f"unexpected parser error: {type(exc).__name__}: "
                        f"{str(exc)[:200]}"
                    )
                    if first_error is None:
                        first_error = f"{kind}: {err}"
                    _log.warning(
                        "candidate parser error in %s (%s)",
                        image_path.name,
                        kind,
                        exc_info=_log.isEnabledFor(logging.DEBUG),
                    )
                    continue
                if isinstance(parsed, SnapshotFragment):
                    _log.debug(
                        "decoded %s: mode=%s wire=0x%02x fragment=%d/%d generation=%d",
                        image_path.name,
                        kind,
                        raw[4],
                        parsed.chunk_index + 1,
                        parsed.chunk_count,
                        parsed.generation,
                    )
                    return DecodeResult(None, True, fragment=parsed)
                if isinstance(parsed, Snapshot):
                    wire_ver = raw[4]
                    # Diagnostic: confirms which wire version we just parsed.
                    # v0x01 = leader-only (legacy); v0x02 = multi-member groups;
                    # v0x03 = listing context. If you reload the addon and still
                    # see an older wire version, you're likely processing a stale
                    # screenshot taken before the addon update.
                    _log.debug(
                        "decoded %s: mode=%s wire=0x%02x applicant_rows=%d roster=%d",
                        image_path.name,
                        kind,
                        wire_ver,
                        len(parsed.applicants),
                        len(parsed.roster),
                    )
                    return DecodeResult(parsed, True)
                if err is not None:
                    if first_error is None:
                        first_error = f"{kind}: {err}"
                    _log.debug(
                        "candidate rejected in %s (%s): %s",
                        image_path.name,
                        kind,
                        err,
                    )
    except QRDecoderUnavailable as exc:
        reason = _actionable_decoder_reason(str(exc) or None)
        _log.warning("%s", reason)
        return DecodeResult(
            None,
            False,
            reason,
            decoder_unavailable=True,
        )
    except QRScanFailed as exc:
        reason = str(exc) or "QR scan failed"
        _log.debug("could not scan %s: %s", image_path.name, reason)
        # QRScanFailed means zbar was present but could not finish this image.
        # It is not evidence that the generation has no APS1 marker, so keep it
        # eligible for the watcher's delayed retry just like an exception that
        # escapes the image/native boundary.
        return DecodeResult(None, False, reason, scan_incomplete=True)

    if not has_marker:
        return DecodeResult(
            None,
            False,
            transport_suspected=diagnostics.transport_suspected,
        )

    if first_error is not None:
        _log.debug("decode failed in %s: %s", image_path.name, first_error)
    return DecodeResult(
        None,
        True,
        first_error or "parse failed",
        fragment_candidate=has_fragment_candidate,
    )


# ─── File watcher ────────────────────────────────────────────────────────────
def _wait_for_stable_size(path: Path, timeout: float = STABLE_SIZE_TIMEOUT) -> bool:
    """Watchdog on_created fires BEFORE write completes. Poll size until
    it stops changing (= write done). Returns True on stable size, False on
    timeout."""
    last_size = -1
    elapsed = 0.0
    while elapsed < timeout:
        try:
            sz = path.stat().st_size
        except OSError:
            time.sleep(STABLE_SIZE_POLL)
            elapsed += STABLE_SIZE_POLL
            continue
        if sz == last_size and sz > 0:
            return True
        last_size = sz
        time.sleep(STABLE_SIZE_POLL)
        elapsed += STABLE_SIZE_POLL
    return False


def _is_supported_screenshot_path(path: Path) -> bool:
    return path.suffix.lower() in SUPPORTED_SCREENSHOT_SUFFIXES


def _is_watched_screenshot_path(path: Path) -> bool:
    """Single live/backlog candidate predicate: WoW name + supported suffix."""
    return path.name.startswith(
        _SCREENSHOT_NAME_PREFIX
    ) and _is_supported_screenshot_path(path)


def _iter_screenshot_candidates(directory: Path) -> Iterator[Path]:
    for path in directory.glob(f"{_SCREENSHOT_NAME_PREFIX}*"):
        if path.is_file() and _is_watched_screenshot_path(path):
            yield path


def cleanup_appscout_screenshots(
    directory: Path,
    *,
    delete: bool = False,
    limit: int | None = None,
) -> ScreenshotCleanupSummary:
    """Find ApplicantScout-owned screenshots and optionally remove them.

    This is an explicit support/privacy cleanup path. It deliberately does not
    reuse ScreenshotWatcher backlog logic because the watcher emits snapshots,
    has startup recency rules, and is capped for background work.
    """
    if limit is not None and limit <= 0:
        raise ValueError("limit must be a positive integer")
    directory = Path(directory)
    if not directory.exists():
        raise FileNotFoundError(f"Screenshots folder does not exist: {directory}")
    if not directory.is_dir():
        raise NotADirectoryError(f"Screenshots path is not a folder: {directory}")

    candidates: list[tuple[Path, os.stat_result]] = []
    scan_errors = 0
    for path in _iter_screenshot_candidates(directory):
        try:
            candidates.append((path, path.stat()))
        except OSError as exc:
            scan_errors += 1
            _log.warning("could not stat screenshot candidate %s: %s", path.name, exc)

    candidates.sort(key=lambda t: t[1].st_mtime_ns, reverse=True)
    limited = limit is not None and len(candidates) > limit
    if limit is not None:
        candidates = candidates[:limit]

    scanned = 0
    markers_found = 0
    deleted = 0
    preserved = 0
    unstable = 0
    decode_errors = 0
    delete_failed = 0

    for path, _stat_result in candidates:
        scanned += 1
        if not _wait_for_stable_size(path):
            unstable += 1
            preserved += 1
            continue
        try:
            decoded_stat = path.stat()
            result = _decode_screenshot_result(path)
        except Exception as exc:  # noqa: BLE001
            decode_errors += 1
            preserved += 1
            _log.warning(
                "cleanup decode error before APS1 ownership for %s: %s",
                path.name,
                exc,
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )
            continue

        if result.decoder_unavailable:
            decode_errors += 1
            preserved += 1
            continue

        if result.error_reason is not None and not result.has_marker:
            decode_errors += 1
            preserved += 1
            continue

        if not result.has_marker:
            preserved += 1
            continue

        markers_found += 1
        if not delete:
            preserved += 1
            continue

        decoded_source = SnapshotSource(
            mtime_ns=decoded_stat.st_mtime_ns,
            file_id=str(path),
            size=decoded_stat.st_size,
            file_identity=(decoded_stat.st_dev, decoded_stat.st_ino),
        )
        try:
            if _unlink_if_source_matches(path, decoded_source):
                deleted += 1
            else:
                preserved += 1
                _log.debug(
                    "cleanup preserved replacement screenshot: %s",
                    path.name,
                )
        except OSError as exc:
            delete_failed += 1
            preserved += 1
            _log.warning("cleanup could not delete %s: %s", path.name, exc)

    return ScreenshotCleanupSummary(
        scanned=scanned,
        markers_found=markers_found,
        deleted=deleted,
        preserved=preserved,
        unstable=unstable,
        scan_errors=scan_errors,
        decode_errors=decode_errors,
        delete_failed=delete_failed,
        limited=limited,
    )


def format_screenshot_cleanup_summary(
    summary: ScreenshotCleanupSummary,
    *,
    delete: bool,
) -> str:
    mode = "removed" if delete else "dry run"
    lines = [
        f"ApplicantScout screenshot cleanup {mode}: scanned {summary.scanned} "
        f"candidate(s), found {summary.markers_found} ApplicantScout marker file(s), "
        f"removed {summary.deleted}, preserved {summary.preserved}."
    ]
    if not delete and summary.markers_found:
        lines.append("Pass --delete to remove the marker-bearing screenshots.")
    if summary.limited:
        lines.append("Scan was limited to the newest requested candidate count.")
    if summary.unstable:
        lines.append(f"Preserved {summary.unstable} unstable file(s).")
    if summary.scan_errors or summary.decode_errors or summary.delete_failed:
        lines.append(
            "Errors: "
            f"scan={summary.scan_errors}, decode={summary.decode_errors}, "
            f"delete={summary.delete_failed}."
        )
    return "\n".join(lines)


def screenshot_cleanup_exit_code(summary: ScreenshotCleanupSummary) -> int:
    return (
        1
        if (summary.scan_errors or summary.decode_errors or summary.delete_failed)
        else 0
    )


@dataclass(frozen=True)
class _ScreenshotWorkKey:
    path: str
    mtime_ns: int
    size: int
    file_identity: tuple[int, int] | None = None


def _normalized_work_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _work_key_from_stat(path: Path, stat_result: os.stat_result) -> _ScreenshotWorkKey:
    return _ScreenshotWorkKey(
        path=_normalized_work_path(path),
        mtime_ns=int(
            getattr(
                stat_result,
                "st_mtime_ns",
                int(float(stat_result.st_mtime) * 1_000_000_000),
            )
        ),
        size=int(stat_result.st_size),
        file_identity=(int(stat_result.st_dev), int(stat_result.st_ino))
        if hasattr(stat_result, "st_dev") and hasattr(stat_result, "st_ino") else None,
    )


class _ScreenshotWorkClaim:
    def __init__(
        self,
        owner: _ScreenshotWorkClaims,
        path: Path,
        key: _ScreenshotWorkKey,
        stat_result: os.stat_result,
    ) -> None:
        self._owner = owner
        self.path = path
        self.path_key = key.path
        self.key = key
        self.stat_result = stat_result
        self.observation_order = next(_SOURCE_OBSERVATION_ORDER)
        self._seen_keys = {key}
        self._released = False
        self._release_keys_override: set[_ScreenshotWorkKey] | None = None
        self.retry_requested = False

    def refresh(self) -> os.stat_result | None:
        try:
            stat_result = self.path.stat()
        except OSError:
            return None
        key = _work_key_from_stat(self.path, stat_result)
        if key != self.key:
            self.observation_order = next(_SOURCE_OBSERVATION_ORDER)
        self.key = key
        self.stat_result = stat_result
        self._seen_keys.add(key)
        return stat_result

    def request_retry_for_changed_generation(
        self,
        decoded_key: _ScreenshotWorkKey,
    ) -> None:
        self.retry_requested = True
        # The new generation has not been processed. Do not put its key in the
        # recent set, or the bounded retry below would suppress the very work
        # needed to replace the stale decode result.
        self._release_keys_override = {decoded_key}

    def mark_processed_generation(self, decoded_key: _ScreenshotWorkKey) -> None:
        # Only the generation actually decoded may enter the recent-work cache.
        # A same-path replacement arriving during signal dispatch remains new work.
        self._release_keys_override = {decoded_key}

    def defer_unprocessed_generation(self) -> None:
        # A rotated backlog pass can skip a claim without decoding it. Keep
        # that generation eligible for the next scan or a live event.
        self._release_keys_override = set()

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        seen_keys = self._seen_keys.copy()
        recent_keys = (
            seen_keys
            if self._release_keys_override is None
            else self._release_keys_override
        )
        self._owner._release(self.path_key, recent_keys)
        # Check after releasing the path. An event that arrived while this
        # claim was active may have been the replacement's only notification.
        if (
            not self.retry_requested
            and self.refresh() is not None
            and self.key not in (recent_keys or seen_keys)
        ):
            self.retry_requested = True


class _ScreenshotWorkClaims:
    """One in-process arbitration point for watchdog and startup work."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_paths: set[str] = set()
        self._recent_keys: dict[_ScreenshotWorkKey, float] = {}

    def try_claim(self, path: Path) -> _ScreenshotWorkClaim | None:
        if not _is_watched_screenshot_path(path):
            return None
        try:
            stat_result = path.stat()
        except OSError:
            return None
        key = _work_key_from_stat(path, stat_result)
        now = time.monotonic()
        with self._lock:
            self._recent_keys = {
                recent_key: seen_at
                for recent_key, seen_at in self._recent_keys.items()
                if now - seen_at < _RECENT_WORK_KEY_TTL_SECONDS
            }
            if key.path in self._active_paths or key in self._recent_keys:
                return None
            self._active_paths.add(key.path)
        return _ScreenshotWorkClaim(self, path, key, stat_result)

    def _release(
        self,
        path_key: str,
        seen_keys: set[_ScreenshotWorkKey],
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._active_paths.discard(path_key)
            for key in seen_keys:
                self._recent_keys[key] = now

    def forget_recent_generation(self, key: _ScreenshotWorkKey) -> None:
        """Allow one explicitly scheduled retry of an unchanged generation."""
        with self._lock:
            self._recent_keys.pop(key, None)


def _manual_index_path(cache_dir: Path, screenshots_dir: Path) -> Path:
    directory_key = _normalized_work_path(screenshots_dir).encode(
        "utf-8",
        errors="surrogatepass",
    )
    digest = hashlib.sha256(directory_key).hexdigest()[:16]
    return Path(cache_dir) / f"{_MANUAL_INDEX_FILE_PREFIX}-{digest}.json"


class _ManualScreenshotIndex:
    """Persistent fingerprints for files not decoded as APS1 by this revision."""

    def __init__(self, state_path: Path | None) -> None:
        self._state_path = state_path
        self._lock = threading.Lock()
        self._loaded = False
        self._keys: set[_ScreenshotWorkKey] = set()
        self._deferred_keys: set[_ScreenshotWorkKey] = set()
        self._deferred_cursor: _ScreenshotWorkKey | None = None
        # M5: insertion order for FIFO cap eviction (fingerprints are
        # write-once, so insertion order approximates recency).
        self._insertion_order: OrderedDict[_ScreenshotWorkKey, None] = OrderedDict()
        self._dirty = False

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self._state_path is None:
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            _log.warning("could not load screenshot manual index: %s", exc)
            return
        if not isinstance(raw, dict):
            return
        if raw.get("version") != _MANUAL_INDEX_VERSION:
            # Stale revision: drop it so fingerprints are re-reviewed under the
            # current rules instead of being silently ignored forever. The
            # fresh revision materializes on the next flush.
            _log.info(
                "dropping stale screenshot manual index version %r from %s",
                raw.get("version"),
                self._state_path,
            )
            try:
                self._state_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                _log.warning(
                    "could not clear stale screenshot manual index %s: %s",
                    self._state_path,
                    exc,
                )
            else:
                self._dirty = True
            return
        entries = raw.get("manual")
        if not isinstance(entries, list):
            return
        deferred_entries = raw.get("deferred", [])
        if not isinstance(deferred_entries, list):
            deferred_entries = []
        deferred_cursor = raw.get("deferred_cursor")
        for source_entries, target in (
            (entries, self._keys),
            (deferred_entries, self._deferred_keys),
        ):
            for entry in source_entries:
                if (
                    not isinstance(entry, list)
                    or len(entry) != 4
                    or not isinstance(entry[0], str)
                    or not isinstance(entry[1], int)
                    or not isinstance(entry[2], int)
                    or entry[1] < 0
                    or entry[2] < 0
                    or not (
                        entry[3] is None or (
                            isinstance(entry[3], list) and len(entry[3]) == 2
                            and all(isinstance(value, int) and not isinstance(value, bool) and value >= 0 for value in entry[3])
                        )
                    )
                ):
                    continue
                target.add(_ScreenshotWorkKey(
                    entry[0], entry[1], entry[2],
                    tuple(entry[3]) if entry[3] is not None else None,
                ))
        # M5: persisted entries are already sorted; replay that order for
        # FIFO cap eviction (each fingerprint tracked exactly once).
        self._insertion_order.update(
            (key, None) for key in sorted(
                self._keys | self._deferred_keys,
                key=lambda item: (item.path, item.mtime_ns, item.size),
            )
        )
        if (
            isinstance(deferred_cursor, list)
            and len(deferred_cursor) == 4
            and isinstance(deferred_cursor[0], str)
            and isinstance(deferred_cursor[1], int)
            and isinstance(deferred_cursor[2], int)
            and deferred_cursor[1] >= 0
            and deferred_cursor[2] >= 0
            and (
                deferred_cursor[3] is None or (
                    isinstance(deferred_cursor[3], list) and len(deferred_cursor[3]) == 2
                    and all(isinstance(value, int) and not isinstance(value, bool) and value >= 0 for value in deferred_cursor[3])
                )
            )
        ):
            self._deferred_cursor = _ScreenshotWorkKey(
                deferred_cursor[0],
                deferred_cursor[1],
                deferred_cursor[2],
                tuple(deferred_cursor[3]) if deferred_cursor[3] is not None else None,
            )

    def snapshot(self) -> set[_ScreenshotWorkKey]:
        with self._lock:
            self._load_locked()
            return self._keys | self._deferred_keys

    def deferred_snapshot(self) -> set[_ScreenshotWorkKey]:
        with self._lock:
            self._load_locked()
            return set(self._deferred_keys)

    def contains(self, key: _ScreenshotWorkKey) -> bool:
        with self._lock:
            self._load_locked()
            return key in self._keys

    def select_retry_window(
        self,
        ordered_keys: list[_ScreenshotWorkKey],
        *,
        limit: int,
    ) -> set[_ScreenshotWorkKey]:
        """Rotate bounded retries without changing newest-to-oldest authority."""
        with self._lock:
            self._load_locked()
            eligible = list(ordered_keys)
            if not eligible or limit <= 0:
                return set()
            start = 0
            if self._deferred_cursor in eligible:
                start = (eligible.index(self._deferred_cursor) + 1) % len(eligible)
            count = min(limit, len(eligible))
            selected = [
                eligible[(start + offset) % len(eligible)] for offset in range(count)
            ]
            if self._deferred_cursor != selected[-1]:
                self._deferred_cursor = selected[-1]
                self._dirty = True
            return set(selected)

    def note_manual(self, key: _ScreenshotWorkKey, *, flush: bool) -> None:
        with self._lock:
            self._load_locked()
            if key not in self._keys:
                self._keys.add(key)
                self._insertion_order.setdefault(key, None)
                self._dirty = True
            if key in self._deferred_keys:
                self._deferred_keys.discard(key)
                self._dirty = True
            self._evict_overflow_locked()
            if flush:
                self._flush_locked()

    def note_deferred(self, key: _ScreenshotWorkKey, *, flush: bool) -> None:
        with self._lock:
            self._load_locked()
            if key not in self._deferred_keys:
                self._deferred_keys.add(key)
                if key not in self._keys:
                    self._insertion_order.setdefault(key, None)
                self._dirty = True
            self._evict_overflow_locked()
            if flush:
                self._flush_locked()

    def _evict_overflow_locked(self) -> None:
        """FIFO-cap fingerprints so the JSON stays bounded (M5)."""
        while len(self._keys) + len(self._deferred_keys) > _MANUAL_INDEX_MAX_KEYS:
            if not self._insertion_order:
                break
            oldest, _ = self._insertion_order.popitem(last=False)
            if oldest not in self._keys and oldest not in self._deferred_keys:
                continue
            self._keys.discard(oldest)
            self._deferred_keys.discard(oldest)
            if self._deferred_cursor == oldest:
                self._deferred_cursor = None
            self._dirty = True

    def is_deferred(self, key: _ScreenshotWorkKey) -> bool:
        """Membership check without copying the deferred set (M5)."""
        with self._lock:
            self._load_locked()
            return key in self._deferred_keys

    def scan_view(
        self, current: set[_ScreenshotWorkKey]
    ) -> tuple[frozenset[_ScreenshotWorkKey], frozenset[_ScreenshotWorkKey]]:
        """Prune-then-view in one locked pass (M5).

        Replaces baseline snapshot + prune_missing + two re-snapshots per
        backlog scan with a single pass: stale fingerprints drop against the
        live directory listing, and the caller gets immutable views without
        further full-set copies.
        """
        with self._lock:
            self._load_locked()
            stale = (self._keys | self._deferred_keys) - current
            if stale:
                self._keys.difference_update(stale)
                self._deferred_keys.difference_update(stale)
                for key in stale:
                    self._insertion_order.pop(key, None)
                if self._deferred_cursor in stale:
                    self._deferred_cursor = None
                self._dirty = True
            return frozenset(self._keys), frozenset(self._deferred_keys)

    def forget_deferred(self, key: _ScreenshotWorkKey, *, flush: bool) -> None:
        with self._lock:
            self._load_locked()
            if key in self._deferred_keys:
                self._deferred_keys.discard(key)
                if key not in self._keys:
                    self._insertion_order.pop(key, None)
                self._dirty = True
            if flush:
                self._flush_locked()

    def prune_missing(
        self,
        baseline: set[_ScreenshotWorkKey],
        current: set[_ScreenshotWorkKey],
    ) -> None:
        with self._lock:
            self._load_locked()
            stale = baseline - current
            if stale:
                self._keys.difference_update(stale)
                self._deferred_keys.difference_update(stale)
                for key in stale:
                    self._insertion_order.pop(key, None)
                if self._deferred_cursor in stale:
                    self._deferred_cursor = None
                self._dirty = True

    def flush(self) -> None:
        with self._lock:
            self._load_locked()
            self._flush_locked()

    def reset(self) -> None:
        with self._lock:
            self._keys.clear()
            self._deferred_keys.clear()
            self._deferred_cursor = None
            self._insertion_order.clear()
            self._loaded = True
            self._dirty = False
            if self._state_path is None:
                return
            try:
                self._state_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                _log.warning("could not clear screenshot manual index: %s", exc)

    def _flush_locked(self) -> None:
        if not self._dirty or self._state_path is None:
            return
        entries = [
            [key.path, key.mtime_ns, key.size, key.file_identity]
            for key in sorted(
                self._keys,
                key=lambda item: (item.path, item.mtime_ns, item.size),
            )
        ]
        deferred_entries = [
            [key.path, key.mtime_ns, key.size, key.file_identity]
            for key in sorted(
                self._deferred_keys,
                key=lambda item: (item.path, item.mtime_ns, item.size),
            )
        ]
        payload = json.dumps(
            {
                "version": _MANUAL_INDEX_VERSION,
                "manual": entries,
                "deferred": deferred_entries,
                "deferred_cursor": (
                    [
                        self._deferred_cursor.path,
                        self._deferred_cursor.mtime_ns,
                        self._deferred_cursor.size,
                        self._deferred_cursor.file_identity,
                    ]
                    if self._deferred_cursor is not None
                    else None
                ),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            atomic_write_text(self._state_path, payload, private=True)
        except Exception as exc:  # noqa: BLE001 - best-effort cache state
            _log.warning("could not save screenshot manual index: %s", exc)
            return
        self._dirty = False


_MANUAL_INDEX_REGISTRY_LOCK = threading.Lock()
_MANUAL_INDEX_REGISTRY: dict[str, _ManualScreenshotIndex] = {}


def _manual_index_for(
    screenshots_dir: Path,
    cache_dir: Path | None,
) -> _ManualScreenshotIndex:
    if cache_dir is None:
        return _ManualScreenshotIndex(None)
    state_path = _manual_index_path(cache_dir, screenshots_dir)
    registry_key = _normalized_work_path(state_path)
    with _MANUAL_INDEX_REGISTRY_LOCK:
        index = _MANUAL_INDEX_REGISTRY.get(registry_key)
        if index is None:
            index = _ManualScreenshotIndex(state_path)
            _MANUAL_INDEX_REGISTRY[registry_key] = index
        return index


def clear_screenshot_manual_indexes(cache_dir: Path) -> None:
    cache_key = _normalized_work_path(cache_dir)
    with _MANUAL_INDEX_REGISTRY_LOCK:
        indexes = [
            index
            for index in _MANUAL_INDEX_REGISTRY.values()
            if index._state_path is not None
            and _normalized_work_path(index._state_path.parent) == cache_key
        ]
    for index in indexes:
        index.reset()


class _Handler(FileSystemEventHandler):
    """Filters JPG/TGA file events and dispatches all relevant paths.

    ScreenshotWatcher owns deduplication so observer and backlog work share the
    same claim. Listening to all three event types because:

    - on_created fires when a new file appears (typical WoW Screenshot() path)
    - on_modified fires if WoW writes via fwrite-without-create-flag, or if two
      shots in the same second overwrite the same filename
    - on_moved fires if WoW writes to a .tmp then atomically renames (some
      versions of Windows + some antivirus products force atomic-rename pattern)

    Without on_modified+on_moved, subsequent screenshots in the same second OR
    via tmp-rename pattern silently disappear from the pipeline."""

    def __init__(self, callback: Callable[[Path], None], events_lost: Callable[[], None]):
        super().__init__()
        self._callback = callback
        self._events_lost = events_lost

    def _should_process(self, path: Path) -> bool:
        if not _is_watched_screenshot_path(path):
            return False
        try:
            return path.is_file()
        except OSError:
            return False

    @staticmethod
    def _path_from_event(value: str | bytes) -> Path:
        return Path(os.fsdecode(value))

    def _handle_path_event(self, event, path_value: str | bytes) -> None:
        if event.is_directory:
            return
        path = self._path_from_event(path_value)
        if self._should_process(path):
            self._callback(path)

    def on_created(self, event):
        self._handle_path_event(event, event.src_path)

    def on_modified(self, event):
        self._handle_path_event(event, event.src_path)

    def on_moved(self, event):
        # For move/rename, the destination is the final filename we care about.
        dest = getattr(event, "dest_path", None) or event.src_path
        self._handle_path_event(event, dest)

    def on_events_lost(self, _event) -> None:
        # Watchdog 7 reports the loss while the observer remains healthy.
        self._events_lost()


@dataclass(frozen=True)
class _FragmentAssemblyOutcome:
    snapshot: Snapshot | None = None
    retired_files: tuple["_RetainedFragmentFile", ...] = ()
    error_reason: str | None = None
    accepted: bool = False
    retry_after: float | None = None
    diagnostic_path: Path | None = None
    diagnostic_source: SnapshotSource | None = None


@dataclass(frozen=True)
class _RetainedFragmentFile:
    path: Path
    source: SnapshotSource | None


@dataclass(frozen=True)
class _SnapshotPublication:
    snapshot: Snapshot
    files: tuple[_RetainedFragmentFile, ...]


@dataclass(frozen=True)
class _FragmentTimeoutNotification:
    token: int
    path: Path
    reason: str
    source: SnapshotSource | None


@dataclass
class _PendingFragmentAssembly:
    chunks: dict[int, bytes]
    files: dict[Path, SnapshotSource | None]
    newest_source: SnapshotSource | None
    newest_source_key: tuple[int, str, int, int] | None
    last_seen: float


def snapshot_source_order_key(
    source: object | None,
) -> tuple[int, str, int, int] | None:
    if source is None:
        return None
    mtime_ns = getattr(source, "mtime_ns", None)
    file_id = getattr(source, "file_id", None)
    size = getattr(source, "size", None)
    if (
        not isinstance(mtime_ns, int)
        or not isinstance(file_id, str)
        or not isinstance(size, int)
    ):
        return None
    observation_order = getattr(source, "observation_order", 0)
    if not isinstance(observation_order, int) or isinstance(observation_order, bool):
        observation_order = 0
    return mtime_ns, file_id, size, observation_order


def same_snapshot_source_generation(left: object | None, right: object | None) -> bool:
    left_key = snapshot_source_order_key(left)
    right_key = snapshot_source_order_key(right)
    if left_key is None or right_key is None or left_key[:3] != right_key[:3]:
        return False
    left_identity = getattr(left, "file_identity", None)
    right_identity = getattr(right, "file_identity", None)
    # Unknown identity cannot prove that equal metadata represents new work.
    return left_identity is None or right_identity is None or left_identity == right_identity


class _SnapshotFragmentAssembler:
    """Thread-safe authority boundary between transport chunks and Snapshots."""

    def __init__(self, *, ttl_seconds: float = APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS):
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._stream_id: int | None = None
        self._generation: int | None = None
        self._signature: tuple[int, int, int] | None = None
        self._completed = False
        self._poisoned = False
        self._frontier_source_key: tuple[int, str, int, int] | None = None
        self._frontier_source: SnapshotSource | None = None
        self._pending: _PendingFragmentAssembly | None = None
        self._barred_stream_id: int | None = None
        self._barred_generation: int | None = None

    @staticmethod
    def _sorted_files(
        files: dict[Path, SnapshotSource | None],
    ) -> tuple[_RetainedFragmentFile, ...]:
        return tuple(
            _RetainedFragmentFile(path, files[path])
            for path in sorted(files, key=lambda item: str(item))
        )

    def _retire_pending_locked(self) -> tuple[_RetainedFragmentFile, ...]:
        if self._pending is None:
            return ()
        files = self._sorted_files(self._pending.files)
        self._pending = None
        return files

    def _expire_locked(self, now: float) -> tuple[_RetainedFragmentFile, ...]:
        pending = self._pending
        if pending is None or now - pending.last_seen <= self._ttl_seconds:
            return ()
        return self._retire_pending_locked()

    def expire(self, *, now: float | None = None) -> _FragmentAssemblyOutcome:
        """Expire pending bytes without requiring another screenshot arrival."""
        current_time = time.monotonic() if now is None else now
        with self._lock:
            pending = self._pending
            if pending is None:
                return _FragmentAssemblyOutcome()
            remaining = self._ttl_seconds - (current_time - pending.last_seen)
            if remaining > 0:
                return _FragmentAssemblyOutcome(retry_after=remaining)
            diagnostic_source = pending.newest_source
            if diagnostic_source is not None:
                diagnostic_path = Path(diagnostic_source.file_id)
            elif pending.files:
                diagnostic_path = next(iter(pending.files))
            else:
                diagnostic_path = None
            retired = self._retire_pending_locked()
            return _FragmentAssemblyOutcome(
                retired_files=retired,
                error_reason="v10 fragment assembly timed out",
                diagnostic_path=diagnostic_path,
                diagnostic_source=diagnostic_source,
            )

    @staticmethod
    def _is_newer_source(
        candidate: tuple[int, str, int, int] | None,
        frontier: tuple[int, str, int, int] | None,
    ) -> bool:
        if frontier is None:
            return True
        return candidate is not None and candidate > frontier

    def accept_snapshot(
        self,
        snap: Snapshot,
    ) -> _FragmentAssemblyOutcome:
        """Apply a whole-frame barrier and reject snapshots behind chunk work."""
        source_key = snapshot_source_order_key(snap.source)
        with self._lock:
            if same_snapshot_source_generation(snap.source, self._frontier_source) or not self._is_newer_source(source_key, self._frontier_source_key):
                # Leave the current assembly and its timeout with the timer.
                return _FragmentAssemblyOutcome()
            retired = self._retire_pending_locked()
            if self._stream_id is not None and self._generation is not None:
                self._barred_stream_id = self._stream_id
                self._barred_generation = self._generation
            self._stream_id = None
            self._generation = None
            self._signature = None
            self._completed = False
            self._poisoned = False
            self._frontier_source_key = source_key
            self._frontier_source = snap.source
            return _FragmentAssemblyOutcome(
                snapshot=snap,
                retired_files=retired,
                accepted=True,
            )

    def accept_fragment(
        self,
        fragment: SnapshotFragment,
        path: Path,
        *,
        now: float | None = None,
    ) -> _FragmentAssemblyOutcome:
        current_time = time.monotonic() if now is None else now
        source_key = snapshot_source_order_key(fragment.source)
        signature = (
            fragment.chunk_count,
            fragment.inner_total_len,
            fragment.inner_crc32,
        )
        with self._lock:
            retired: list[_RetainedFragmentFile] = []
            if (
                fragment.stream_id == self._barred_stream_id
                and self._barred_generation is not None
                and fragment.generation <= self._barred_generation
            ):
                retired.append(_RetainedFragmentFile(path, fragment.source))
                return _FragmentAssemblyOutcome(retired_files=tuple(retired))
            same_stream = fragment.stream_id == self._stream_id
            if not same_stream:
                if same_snapshot_source_generation(fragment.source, self._frontier_source) or not self._is_newer_source(source_key, self._frontier_source_key):
                    retired.append(_RetainedFragmentFile(path, fragment.source))
                    return _FragmentAssemblyOutcome(retired_files=tuple(retired))
                retired.extend(self._retire_pending_locked())
                self._stream_id = fragment.stream_id
                self._generation = fragment.generation
                self._signature = signature
                self._completed = False
                self._poisoned = False
            else:
                assert self._generation is not None
                if fragment.generation < self._generation:
                    retired.append(_RetainedFragmentFile(path, fragment.source))
                    return _FragmentAssemblyOutcome(retired_files=tuple(retired))
                if fragment.generation > self._generation:
                    retired.extend(self._retire_pending_locked())
                    self._generation = fragment.generation
                    self._signature = signature
                    self._completed = False
                    self._poisoned = False
                elif self._completed or self._poisoned:
                    retired.append(_RetainedFragmentFile(path, fragment.source))
                    return _FragmentAssemblyOutcome(retired_files=tuple(retired))
                elif signature != self._signature:
                    retired.extend(self._retire_pending_locked())
                    retired.append(_RetainedFragmentFile(path, fragment.source))
                    self._poisoned = True
                    return _FragmentAssemblyOutcome(
                        retired_files=tuple(retired),
                        error_reason="conflicting v10 metadata for one generation",
                    )

            # Only a fragment allowed to continue or replace the assembly
            # may retire expired bytes before the timer publishes its timeout.
            retired.extend(self._expire_locked(current_time))
            if source_key is not None and (
                self._frontier_source_key is None
                or source_key > self._frontier_source_key
            ):
                self._frontier_source_key = source_key
                self._frontier_source = fragment.source

            if self._pending is None:
                self._pending = _PendingFragmentAssembly(
                    chunks={},
                    files={},
                    newest_source=fragment.source,
                    newest_source_key=source_key,
                    last_seen=current_time,
                )
            pending = self._pending
            pending.files[path] = fragment.source
            retired = [
                item
                for item in retired
                if not (item.path == path and item.source == fragment.source)
            ]
            pending.last_seen = current_time
            if source_key is not None and (
                pending.newest_source_key is None
                or source_key > pending.newest_source_key
            ):
                pending.newest_source = fragment.source
                pending.newest_source_key = source_key

            prior = pending.chunks.get(fragment.chunk_index)
            if prior is not None and prior != fragment.chunk:
                retired.extend(self._retire_pending_locked())
                self._poisoned = True
                return _FragmentAssemblyOutcome(
                    retired_files=tuple(retired),
                    error_reason=(
                        f"conflicting v10 chunk {fragment.chunk_index} "
                        "for one generation"
                    ),
                )
            pending.chunks[fragment.chunk_index] = fragment.chunk
            if len(pending.chunks) < fragment.chunk_count:
                return _FragmentAssemblyOutcome(
                    retired_files=tuple(retired),
                    accepted=True,
                )

            parsed: Snapshot | SnapshotFragment | None = None
            try:
                inner = b"".join(
                    pending.chunks[index] for index in range(fragment.chunk_count)
                )
                if len(inner) != fragment.inner_total_len:
                    error = (
                        f"assembled v10 payload has {len(inner)} bytes; "
                        f"expected {fragment.inner_total_len}"
                    )
                elif struct.unpack(">I", inner[-4:])[0] != fragment.inner_crc32:
                    error = "assembled v10 inner CRC trailer mismatch"
                elif zlib.crc32(inner[:-4]) & 0xFFFFFFFF != fragment.inner_crc32:
                    error = "assembled v10 inner CRC mismatch"
                else:
                    parsed, error = _try_parse_appscout_candidate(inner)
                    if isinstance(parsed, SnapshotFragment):
                        parsed = None
                        error = "nested v10 fragment payload is not allowed"
                    elif parsed is not None:
                        parsed = replace(
                            parsed,
                            source=pending.newest_source,
                            fragment_identity=(fragment.stream_id, fragment.generation),
                            fragment_order_source=self._frontier_source,
                        )
            except (struct.error, TypeError, ValueError) as exc:
                parsed, error = None, f"assembled v10 payload is invalid: {exc}"

            retired.extend(self._retire_pending_locked())
            if error is not None or not isinstance(parsed, Snapshot):
                self._poisoned = True
                return _FragmentAssemblyOutcome(
                    retired_files=tuple(retired),
                    error_reason=error
                    or "assembled v10 payload did not contain a snapshot",
                )
            self._completed = True
            return _FragmentAssemblyOutcome(
                snapshot=parsed,
                retired_files=tuple(retired),
                accepted=True,
            )


class BacklogAction(Enum):
    """Decision for one backlog candidate: skip it or decode its generation."""

    SKIP = "skip"
    PROCEED = "proceed"


@dataclass
class BacklogScanCtx:
    """Mutable per-phase state for the backlog scan.

    Carries the phase inputs (retry fairness, apply window) together with the
    running accumulators, so the classify/handle helpers stay pure moves of
    the original phase body without changing authority semantics.
    """

    recent: bool
    retry_window_active: bool
    selected_deferred_keys: set[_ScreenshotWorkKey]
    snapshot_apply_cutoff_ns: int | None
    remaining: int = 0
    apply_closed: bool = False
    authority_blocked: bool = False
    deleted: int = 0
    fragment_frontier_active: bool = False
    incomplete_scans: int = 0
    deferred_failure: tuple[Path, str, SnapshotSource] | None = None


@dataclass
class GenerationOutcome:
    """What the orchestrator must do after one decoded generation.

    ``terminate`` returns from the phase immediately (the claim is already
    released by the orchestrator's finally block); ``stop_scan`` finishes
    this iteration's post-processing first, then returns. Either way the
    phase reports stop_scan=True to its caller. ``retry_owned_generation``
    re-arms one preserved generation for the coalesced rescan that follows
    barrier resolution.
    """

    terminate: bool = False
    stop_scan: bool = False
    retry_owned_generation: _ScreenshotWorkKey | None = None


class ScreenshotWatcher(QObject):
    """Watches Screenshots/ folder via watchdog Observer. On each new JPG/TGA:
    waits for write to complete, decodes QR, emits snapshotReceived(Snapshot)
    on success. Deletes the file if it carries our APS1 marker. Skips delete
    if no marker (preserves manual, unrelated, and uncertain transport images).

    On startup: applies the most recent valid snapshot from the last 60 seconds
    and may reassemble incomplete v10 fragment sets retained for up to five
    minutes. This handles starting the companion after capture began without
    allowing an older logical snapshot to become fresh again."""

    snapshotReceived = Signal(object)  # Snapshot
    decodeFailed = Signal(str, str, object)  # path, reason, SnapshotSource | None
    cleanupStatus = Signal(str)

    def __init__(
        self,
        screenshots_dir: Path,
        parent=None,
        *,
        cache_dir: Path | None = None,
        fragment_clock: Callable[[], float] | None = None,
        fragment_timer_factory: Callable[[float, Callable[[], None]], Any]
        | None = None,
        generation_retry_timer_factory: Callable[[float, Callable[[], None]], Any]
        | None = None,
    ):
        super().__init__(parent)
        self._dir = screenshots_dir
        self._observer: Optional[Any] = None
        self._backlog_thread: Optional[threading.Thread] = None
        self._backlog_rescan_requested = False
        self._observer_lock = threading.RLock()
        self._observer_restarting = False
        self._supervisor_thread: Optional[threading.Thread] = None
        self._observer_restart_count = 0
        self._stopped = threading.Event()
        self._startup_ingestion_ready: threading.Event | None = None
        self._startup_events_replayed = threading.Event()
        self._startup_files_lock = threading.Lock()
        self._startup_files: OrderedDict[Path, None] = OrderedDict()
        self._work_claims = _ScreenshotWorkClaims()
        self._manual_index = _manual_index_for(screenshots_dir, cache_dir)
        self._fragment_assembler = _SnapshotFragmentAssembler()
        self._snapshot_publication_lock = threading.Lock()
        self._snapshot_publications: deque[_SnapshotPublication | _FragmentTimeoutNotification] = deque()
        self._pending_publication_files: set[_ScreenshotWorkKey] = set()
        self._snapshot_publication_active = False
        self._snapshot_handoff_is_current: Callable[[], bool] | None = None
        self._snapshot_awaiting_handoff: Snapshot | None = None
        self._fragment_clock = fragment_clock or time.monotonic
        self._fragment_timer_factory = fragment_timer_factory or threading.Timer
        self._fragment_expiry_lock = threading.Lock()
        self._fragment_expiry_timer: Any | None = None
        self._fragment_expiry_token = 0
        self._fragment_expiry_identity: tuple[int, int] | None = None
        self._fragment_degraded_reported = False
        self._generation_retry_timer_factory = (
            generation_retry_timer_factory or threading.Timer
        )
        self._generation_retry_lock = threading.Lock()
        self._generation_retry_timers: dict[str, Any] = {}
        self._incomplete_retry_lock = threading.Lock()
        self._incomplete_retry_timers: dict[
            str,
            tuple[_ScreenshotWorkKey, Any],
        ] = {}
        self._consecutive_incomplete_scans = 0
        self._cleanup_lock = threading.RLock()
        self._cleanup_notification_lock = threading.RLock()
        self._cleanup_pending: dict[str, tuple[Path, SnapshotSource, int, float]] = {}
        self._cleanup_failed: dict[str, SnapshotSource] = {}
        self._cleanup_active: dict[str, tuple[SnapshotSource, object]] = {}
        self._cleanup_error = ""
        self._cleanup_last_status: str | None = None
        self._historical_candidates: Iterator[Path] | None = None
        self._historical_next_sweep = 0.0
        self._last_live_activity = float("-inf")

    @staticmethod
    def _observer_is_healthy(observer: Any | None) -> bool:
        if observer is None:
            return False
        try:
            is_alive = getattr(observer, "is_alive", None)
            if callable(is_alive) and not is_alive():
                return False
            emitters = getattr(observer, "emitters", None)
            if emitters is not None:
                emitters = tuple(emitters)
                if not emitters:
                    return False
                for emitter in emitters:
                    emitter_is_alive = getattr(emitter, "is_alive", None)
                    if callable(emitter_is_alive) and not emitter_is_alive():
                        return False
                    # The Windows backend in watchdog 7 has a separate I/O thread.
                    # It can exit while the emitter keeps polling an empty queue.
                    reader = getattr(emitter, "_reader", None)
                    if reader is not None:
                        reader_thread = reader._reader_thread
                        if reader_thread is None or not reader_thread.is_alive():
                            return False
        except Exception:  # noqa: BLE001 - broken watchdog state is unhealthy
            return False
        return True

    @staticmethod
    def _stop_observer(observer: Any | None) -> None:
        if observer is None:
            return
        try:
            is_alive = getattr(observer, "is_alive", None)
            was_alive = not callable(is_alive) or is_alive()
        except Exception:  # noqa: BLE001 - attempt a bounded join when uncertain
            was_alive = True
        try:
            observer.stop()
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            _log.debug("observer cleanup stop failed: %s", exc)
        try:
            if was_alive:
                observer.join(timeout=2)
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            _log.debug("observer cleanup join failed: %s", exc)

    def _start_observer_locked(self) -> None:
        # Ensure folder exists (WoW creates it on first screenshot, but companion
        # may start before WoW ever takes one)
        self._dir.mkdir(parents=True, exist_ok=True)
        # Observer first so any new file arriving during the backlog scan still
        # gets routed through _on_new_file. Both paths share _work_claims, so
        # only one may decode a given file generation.
        # Windows watchdog batches the events after the first native read for
        # its timeout. Keep that window short for the live QR transport.
        observer = Observer(timeout=0.02) if sys.platform == "win32" else Observer()
        # Transfer even a partially started observer to the caller's rollback.
        self._observer = observer
        observer.schedule(
            _Handler(self._on_new_file, self._on_observer_events_lost),
            str(self._dir),
            recursive=False,
        )
        observer.start()
        _log.info("watching %s", self._dir)
        # Decode historical screenshots off the GUI thread so the overlay can
        # appear immediately even when the folder contains hundreds of images.
        self._request_backlog_scan_locked()

    def _request_backlog_scan_locked(self) -> None:
        self._backlog_rescan_requested = True
        current = self._backlog_thread
        if current is not None and current.is_alive():
            return
        worker = threading.Thread(
            target=self._run_backlog_scans,
            name="ApplicantScoutBacklogScan",
            daemon=True,
        )
        self._backlog_thread = worker
        try:
            worker.start()
        except Exception:
            self._backlog_thread = None
            self._backlog_rescan_requested = False
            raise

    def _on_observer_events_lost(self) -> None:
        with self._observer_lock:
            if not self._stopped.is_set() and self._observer is not None:
                self._request_backlog_scan_locked()

    def _request_backlog_rescan_after_deferred_resolution(self) -> None:
        with self._observer_lock:
            if self._stopped.is_set():
                return
            # Direct cleanup/tests can scan without starting the live watcher.
            # Only a live observer or an existing backlog worker owns follow-up
            # scans; otherwise a classified manual file would unexpectedly
            # create a background thread from a synchronous helper call.
            if self._observer is None and self._backlog_thread is None:
                return
            self._request_backlog_scan_locked()

    def _run_backlog_scans(self) -> None:
        startup_ready = self._startup_ingestion_ready
        if startup_ready is not None:
            startup_ready.wait()
            with self._startup_files_lock:
                startup_files = tuple(self._startup_files)
                self._startup_files.clear()
            # Handle observed file events as live work. A time-limited backlog
            # pass can skip them or only clean up their stale timestamps.
            for path in startup_files:
                if self._stopped.is_set():
                    break
                self._on_new_file(path)
            self._startup_events_replayed.set()
        retry_delay = _BACKLOG_SCAN_RETRY_INITIAL_SECONDS
        while True:
            with self._observer_lock:
                if self._stopped.is_set():
                    self._backlog_rescan_requested = False
                    self._backlog_thread = None
                    return
                self._backlog_rescan_requested = False
            scan_failed = False
            try:
                self._scan_recent_backlog()
            except Exception:  # noqa: BLE001 - retry off the GUI thread
                scan_failed = True
                _log_throttle.warn_once_per_interval(
                    "screenshot.backlog_scan",
                    "screenshot backlog scan failed",
                    logger=_log,
                    exc_info=_log.isEnabledFor(logging.DEBUG),
                )
                with self._observer_lock:
                    if not self._stopped.is_set():
                        self._backlog_rescan_requested = True
            if scan_failed:
                if self._stopped.wait(retry_delay):
                    with self._observer_lock:
                        self._backlog_rescan_requested = False
                        self._backlog_thread = None
                    return
                retry_delay = min(
                    retry_delay * 2,
                    _BACKLOG_SCAN_RETRY_MAX_SECONDS,
                )
            else:
                retry_delay = _BACKLOG_SCAN_RETRY_INITIAL_SECONDS
            with self._observer_lock:
                if self._stopped.is_set() or not self._backlog_rescan_requested:
                    self._backlog_rescan_requested = False
                    self._backlog_thread = None
                    return

    def _supervise_observer(self) -> None:
        while not self._stopped.wait(5.0):
            try:
                self.ensure_running()
            except Exception:  # noqa: BLE001 - retry on the next supervisor tick
                _log_throttle.warn_once_per_interval(
                    "screenshot.observer_restart",
                    "could not restart failed screenshot observer",
                    logger=_log,
                    exc_info=_log.isEnabledFor(logging.DEBUG),
                )
            startup_ready = self._startup_ingestion_ready
            if startup_ready is not None and not self._startup_events_replayed.is_set():
                continue
            try:
                self._cleanup_tick()
            except Exception:  # noqa: BLE001 - preserve files and retry next tick
                _log_throttle.warn_once_per_interval(
                    "screenshot.background_cleanup",
                    "could not complete background screenshot cleanup",
                    logger=_log,
                    exc_info=_log.isEnabledFor(logging.DEBUG),
                )

    def start(self) -> None:
        failed_observer = None
        try:
            with self._observer_lock:
                self._stopped.clear()
                try:
                    self._start_observer_locked()
                    supervisor = threading.Thread(
                        target=self._supervise_observer,
                        name="ApplicantScoutScreenshotSupervisor",
                        daemon=True,
                    )
                    supervisor.start()
                    self._supervisor_thread = supervisor
                except Exception:
                    self._stopped.set()
                    failed_observer, self._observer = self._observer, None
                    self._supervisor_thread = None
                    raise
        finally:
            self._stop_observer(failed_observer)

    def ensure_running(self) -> bool:
        """Restart a dead watchdog dispatcher/emitter and rescan recent files."""
        with self._observer_lock:
            if self._stopped.is_set() or self._observer_restarting:
                return False
            if self._observer_is_healthy(self._observer):
                return True
            failed_observer, self._observer = self._observer, None
            self._observer_restarting = True
        failed_replacement = None
        try:
            # Watchdog stops under its dispatch lock. An in-flight handler can
            # request a backlog rescan and needs our observer lock to finish.
            self._stop_observer(failed_observer)
            with self._observer_lock:
                if self._stopped.is_set():
                    return False
                try:
                    self._start_observer_locked()
                except Exception:
                    failed_replacement, self._observer = self._observer, None
                    raise
                self._observer_restart_count += 1
                _log.warning(
                    "restarted failed screenshot observer (restart %d)",
                    self._observer_restart_count,
                )
                return True
        finally:
            self._stop_observer(failed_replacement)
            with self._observer_lock:
                self._observer_restarting = False

    def request_stop(self) -> None:
        # Publish cancellation before waiting for short state bookkeeping.
        self._stopped.set()
        with self._startup_files_lock:
            self._startup_files.clear()
        if self._startup_ingestion_ready is not None:
            self._startup_ingestion_ready.set()
        with self._cleanup_lock:
            self._cleanup_pending.clear()
        with self._fragment_expiry_lock:
            self._fragment_expiry_token += 1
            timer = self._fragment_expiry_timer
            self._fragment_expiry_timer = None
        with self._generation_retry_lock:
            generation_retry_timers = tuple(self._generation_retry_timers.values())
            self._generation_retry_timers.clear()
        with self._incomplete_retry_lock:
            incomplete_retry_timers = tuple(
                timer for _key, timer in self._incomplete_retry_timers.values()
            )
            self._incomplete_retry_timers.clear()
        if timer is not None:
            timer.cancel()
        for generation_retry_timer in generation_retry_timers:
            generation_retry_timer.cancel()
        for incomplete_retry_timer in incomplete_retry_timers:
            incomplete_retry_timer.cancel()

    def stop(self) -> None:
        self.request_stop()
        with self._observer_lock:
            observer = self._observer
            self._observer = None
            supervisor = self._supervisor_thread
            self._supervisor_thread = None
            self._backlog_rescan_requested = False
        self._stop_observer(observer)
        if supervisor is not None and supervisor is not threading.current_thread():
            supervisor.join(timeout=2)
        self._manual_index.flush()
        # Backlog thread is daemon=True so process exit doesn't wait for it.
        # We don't .join here: it may be in the middle of a 30-80 ms pyzbar
        # call we can't interrupt cleanly. Daemonised so it dies with us.

    @staticmethod
    def _set_timer_daemon(timer: Any) -> None:
        try:
            timer.daemon = True
        except (AttributeError, RuntimeError):
            pass

    def _start_fragment_timer(self, timer: Any) -> None:
        self._set_timer_daemon(timer)
        try:
            timer.start()
        except Exception as exc:  # noqa: BLE001
            with self._fragment_expiry_lock:
                if self._fragment_expiry_timer is timer:
                    self._fragment_expiry_timer = None
                    self._fragment_expiry_token += 1
            _log.warning("could not start fragment expiry timer: %s", exc)

    def _make_fragment_timer_locked(
        self,
        identity: tuple[int, int],
        delay: float,
    ) -> Any:
        self._fragment_expiry_token += 1
        token = self._fragment_expiry_token
        timer = self._fragment_timer_factory(
            max(0.001, delay),
            lambda: self._on_fragment_expiry(token, identity),
        )
        self._fragment_expiry_timer = timer
        return timer

    def _arm_fragment_expiry(self, fragment: SnapshotFragment) -> None:
        identity = fragment.stream_id, fragment.generation
        with self._fragment_expiry_lock:
            if self._stopped.is_set():
                return
            old_timer = self._fragment_expiry_timer
            if identity != self._fragment_expiry_identity:
                self._fragment_degraded_reported = False
            self._fragment_expiry_identity = identity
            timer = self._make_fragment_timer_locked(
                identity,
                APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS,
            )
        if old_timer is not None:
            old_timer.cancel()
        self._start_fragment_timer(timer)

    def _cancel_fragment_expiry(self) -> None:
        with self._fragment_expiry_lock:
            self._fragment_expiry_token += 1
            timer = self._fragment_expiry_timer
            self._fragment_expiry_timer = None
            self._fragment_expiry_identity = None
            self._fragment_degraded_reported = False
        if timer is not None:
            timer.cancel()

    def _note_fragment_degraded_failure(self) -> None:
        with self._fragment_expiry_lock:
            if self._fragment_expiry_identity is not None:
                self._fragment_degraded_reported = True

    def _on_fragment_expiry(
        self,
        token: int,
        identity: tuple[int, int],
    ) -> None:
        retry_timer: Any | None = None
        failure: _FragmentTimeoutNotification | None = None
        with self._snapshot_publication_lock:
            with self._fragment_expiry_lock:
                if (
                    self._stopped.is_set()
                    or token != self._fragment_expiry_token
                    or identity != self._fragment_expiry_identity
                ):
                    return
                self._fragment_expiry_timer = None
                outcome = self._fragment_assembler.expire(now=self._fragment_clock())
                if outcome.retry_after is not None:
                    retry_timer = self._make_fragment_timer_locked(
                        identity,
                        outcome.retry_after,
                    )
                else:
                    if (
                        outcome.error_reason is not None
                        and not self._fragment_degraded_reported
                    ):
                        self._fragment_degraded_reported = True
                        source = outcome.diagnostic_source
                        failure = _FragmentTimeoutNotification(
                            token,
                            outcome.diagnostic_path or self._dir,
                            outcome.error_reason,
                            replace(source, fragment_timeout=True)
                            if source is not None else None,
                        )
                    self._fragment_expiry_identity = None
        # File generations were detached atomically, but deletion may stall on
        # antivirus or storage. Neither shutdown nor new arrivals wait for it.
        if outcome.retired_files:
            self._delete_retired_fragment_files(outcome.retired_files)
        if retry_timer is not None:
            self._start_fragment_timer(retry_timer)
        if failure is not None:
            with self._snapshot_publication_lock:
                with self._fragment_expiry_lock:
                    if self._stopped.is_set() or token != self._fragment_expiry_token:
                        return
                    drain = self._queue_snapshot_publication_locked(failure)
            if drain:
                self._drain_snapshot_publications()

    def _queue_snapshot_publication_locked(
        self, publication: _SnapshotPublication | _FragmentTimeoutNotification,
    ) -> bool:
        self._snapshot_publications.append(publication)
        if isinstance(publication, _SnapshotPublication):
            self._pending_publication_files.update(
                self._publication_file_key(item.path, item.source)
                for item in publication.files if item.source is not None
            )
        if self._snapshot_publication_active:
            return False
        self._snapshot_publication_active = True
        return True

    def _drain_snapshot_publications(self) -> bool:
        # WHY: acceptance orders frames, but signal callbacks can block or
        # re-enter the watcher. One publisher drains that order outside locks.
        delivered_files: list[_RetainedFragmentFile] = []
        try:
            while True:
                with self._snapshot_publication_lock:
                    if self._stopped.is_set():
                        self._snapshot_publications.clear()
                        self._pending_publication_files.clear()
                        self._snapshot_publication_active = False
                        return False
                    if not self._snapshot_publications:
                        self._snapshot_publication_active = False
                        return True
                    item = self._snapshot_publications.popleft()
                    if isinstance(item, _FragmentTimeoutNotification):
                        with self._fragment_expiry_lock:
                            if item.token != self._fragment_expiry_token:
                                continue
                try:
                    if isinstance(item, _FragmentTimeoutNotification):
                        alive = self._emit_decode_failed(item.path, item.reason, item.source)
                    else:
                        alive = self._emit_snapshot(item.snapshot)
                        if alive:
                            delivered_files.extend(item.files)
                except Exception:
                    with self._snapshot_publication_lock:
                        if isinstance(item, _SnapshotPublication):
                            self._snapshot_publications.appendleft(item)
                        self._snapshot_publication_active = False
                    raise
                if not alive:
                    with self._snapshot_publication_lock:
                        self._snapshot_publications.clear()
                        self._pending_publication_files.clear()
                        self._snapshot_publication_active = False
                    return False
        finally:
            if delivered_files:
                with self._snapshot_publication_lock:
                    self._pending_publication_files.difference_update(
                        self._publication_file_key(item.path, item.source)
                        for item in delivered_files if item.source is not None
                    )
                # Disk I/O must not hold up the next publication. Retain all
                # undelivered files if stop cancels the queued frames.
                self._delete_retired_fragment_files(tuple(delivered_files))

    @staticmethod
    def _publication_file_key(path: Path, source: SnapshotSource) -> _ScreenshotWorkKey:
        return _ScreenshotWorkKey(_normalized_work_path(path), source.mtime_ns, source.size, source.file_identity)

    def _accept_snapshot_for_publication(
        self, snap: Snapshot, *, publish: bool = True,
        owned_file: _RetainedFragmentFile | None = None,
    ) -> tuple[_FragmentAssemblyOutcome, bool]:
        with self._snapshot_publication_lock:
            outcome = self._fragment_assembler.accept_snapshot(snap)
            if outcome.accepted:
                self._cancel_fragment_expiry()
            drain = False
            if outcome.accepted and publish:
                files = outcome.retired_files
                if owned_file is not None:
                    files += (owned_file,)
                drain = self._queue_snapshot_publication_locked(_SnapshotPublication(snap, files))
                outcome = replace(outcome, retired_files=())
        alive = self._drain_snapshot_publications() if drain else not self._stopped.is_set()
        return outcome, alive

    def _accept_fragment_for_publication(
        self, fragment: SnapshotFragment, path: Path, *,
        publish: bool = True, apply_cutoff_ns: int | None = None,
    ) -> tuple[_FragmentAssemblyOutcome, bool]:
        with self._snapshot_publication_lock:
            outcome = self._fragment_assembler.accept_fragment(
                fragment, path, now=self._fragment_clock(),
            )
            drain = False
            if outcome.error_reason is not None or outcome.snapshot is not None:
                self._cancel_fragment_expiry()
            elif outcome.accepted:
                self._arm_fragment_expiry(fragment)
            snap = outcome.snapshot
            if snap is not None and publish and (
                apply_cutoff_ns is None
                or (snap.source is not None and snap.source.mtime_ns >= apply_cutoff_ns)
            ):
                drain = self._queue_snapshot_publication_locked(
                    _SnapshotPublication(snap, outcome.retired_files),
                )
                outcome = replace(outcome, retired_files=())
        alive = self._drain_snapshot_publications() if drain else not self._stopped.is_set()
        return outcome, alive

    def require_snapshot_handoff(self, is_current: Callable[[], bool]) -> Callable[[object], None]:
        """Require the production queue receiver to acknowledge this emission."""
        self._snapshot_handoff_is_current = is_current
        return self._acknowledge_snapshot_handoff

    def _acknowledge_snapshot_handoff(self, snap: object) -> None:
        if self._snapshot_awaiting_handoff is snap:
            self._snapshot_awaiting_handoff = None

    def _emit_snapshot(self, snap: Snapshot) -> bool:
        if self._stopped.is_set():
            return False
        # Only the single publication owner enters here. Direct Qt slots can
        # acknowledge the exact object before emit returns; stand-alone
        # watcher users can continue observing the original signal contract.
        if self._snapshot_handoff_is_current is not None:
            self._snapshot_awaiting_handoff = snap
        try:
            self.snapshotReceived.emit(snap)
            return self._snapshot_awaiting_handoff is None and not self._stopped.is_set()
        finally:
            self._snapshot_awaiting_handoff = None

    def _emit_decode_failed(
        self,
        path: Path,
        reason: str,
        source: SnapshotSource | None = None,
    ) -> bool:
        if self._stopped.is_set():
            return False
        self.decodeFailed.emit(str(path), reason, source)
        return not self._stopped.is_set()

    @staticmethod
    def _source_from_stat(
        path: Path, stat_result: os.stat_result, *, observation_order: int = 0,
    ) -> SnapshotSource:
        return SnapshotSource(
            mtime_ns=stat_result.st_mtime_ns,
            file_id=str(path),
            size=stat_result.st_size,
            file_identity=(stat_result.st_dev, stat_result.st_ino),
            observation_order=observation_order,
        )

    @staticmethod
    def _snapshot_with_source(
        snap: Snapshot,
        source: SnapshotSource | None,
    ) -> Snapshot:
        if source is None:
            return snap
        return replace(snap, source=source)

    @staticmethod
    def _fragment_with_source(
        fragment: SnapshotFragment,
        source: SnapshotSource | None,
    ) -> SnapshotFragment:
        if source is None:
            return fragment
        return replace(fragment, source=source)

    @staticmethod
    def _same_cleanup_source(left: SnapshotSource | None, right: SnapshotSource) -> bool:
        return (left is not None and left == right
                and left.file_identity == right.file_identity)

    def retry_cleanup_status(self) -> None:
        """Retry a failed GUI handoff on the next supervisor tick."""
        with self._cleanup_lock:
            self._cleanup_last_status = None

    def _publish_cleanup_status(self) -> None:
        # Serialize delivery without holding the lifecycle/queue lock across a
        # receiver callback. Cancellation must not wait for GUI scheduling.
        with self._cleanup_notification_lock:
            with self._cleanup_lock:
                count = len(self._cleanup_failed)
                count_label = f"{count}+" if count >= _CLEANUP_PENDING_LIMIT else str(count)
                message = (
                    f"Could not remove {count_label} confirmed ApplicantScout screenshot(s). "
                    f"{self._cleanup_error} Background cleanup will try again later."
                    if count else ""
                )
                if message == self._cleanup_last_status or self._stopped.is_set():
                    return
                self._cleanup_last_status = message
            try:
                if not self._stopped.is_set():
                    self.cleanupStatus.emit(message)
            except Exception:
                self.retry_cleanup_status()
                raise

    def _delete_owned_screenshot(
        self, path: Path, source: SnapshotSource | None, *, attempt: int = 0,
    ) -> bool:
        """Only call after APS1 ownership and snapshot/fragment retirement gates.

        Every retry retains the original native identity, size and timestamp;
        a replacement never inherits permission to delete from this queue.
        """
        if self._stopped.is_set() or source is None:
            return False
        is_current = self._snapshot_handoff_is_current
        if is_current is not None and not is_current():
            return False
        with self._snapshot_publication_lock:
            if self._publication_file_key(path, source) in self._pending_publication_files:
                return False
        key = _normalized_work_path(path)
        with self._cleanup_lock:
            pending = self._cleanup_pending.get(key)
            active = self._cleanup_active.get(key)
            tracked_source = pending[1] if pending is not None else active[0] if active is not None else None
        if tracked_source is not None and not self._same_cleanup_source(tracked_source, source):
            # A new generation may supersede an older queued failure. A stale
            # callback must not supersede the new queue entry in the other direction.
            try:
                current = self._source_from_stat(path, path.stat())
            except OSError:
                return False
            if not self._same_cleanup_source(current, source):
                return False
        token = object()
        with self._cleanup_lock:
            if self._stopped.is_set():
                return False
            pending = self._cleanup_pending.get(key)
            if attempt:
                if (pending is None or pending[2] != attempt
                        or not self._same_cleanup_source(pending[1], source)):
                    return False
            elif pending is not None:
                if self._same_cleanup_source(pending[1], source):
                    return False  # The scheduled retry owns this generation.
                self._cleanup_pending.pop(key, None)
            active = self._cleanup_active.get(key)
            if active is not None and self._same_cleanup_source(active[0], source):
                return False
            self._cleanup_active[key] = source, token
        error = None
        try:
            try:
                removed = _unlink_if_source_matches(path, source)
            except OSError as exc:
                removed = False
                error = str(exc)
            with self._cleanup_lock:
                active = self._cleanup_active.get(key)
                if active is None or active[1] is not token:
                    return removed  # A newer operation owns all queue/status changes.
                pending = self._cleanup_pending.get(key)
                if pending is not None and self._same_cleanup_source(pending[1], source):
                    self._cleanup_pending.pop(key, None)
                if error is not None and not self._stopped.is_set():
                    if (attempt < len(_CLEANUP_RETRY_DELAYS)
                            and len(self._cleanup_pending) < _CLEANUP_PENDING_LIMIT):
                        self._cleanup_pending[key] = (
                            path, source, attempt + 1,
                            time.monotonic() + _CLEANUP_RETRY_DELAYS[attempt],
                        )
                    else:
                        if key in self._cleanup_failed or len(self._cleanup_failed) < _CLEANUP_PENDING_LIMIT:
                            self._cleanup_failed[key] = source
                        self._cleanup_error = error
                elif self._same_cleanup_source(self._cleanup_failed.get(key), source):
                    self._cleanup_failed.pop(key, None)
            if error is not None:
                _log.warning("could not delete owned screenshot %s (attempt %d): %s",
                             path.name, attempt + 1, error)
            self._publish_cleanup_status()
            return removed
        finally:
            with self._cleanup_lock:
                active = self._cleanup_active.get(key)
                if active is not None and active[1] is token:
                    self._cleanup_active.pop(key, None)

    def _historical_cleanup_should_yield(self) -> bool:
        if self._stopped.is_set() or time.monotonic() - self._last_live_activity < 1.0:
            return True
        backlog = self._backlog_thread
        return backlog is not None and backlog.is_alive()

    def _cleanup_tick(self) -> None:
        """Supervisor-only, bounded background work; never applies old snapshots."""
        if self._stopped.is_set():
            return
        now = time.monotonic()
        with self._cleanup_lock:
            failed = list(self._cleanup_failed.items())[:_BACKLOG_HISTORICAL_CLEANUP_LIMIT]
            # Rotate bounded work so a permanently locked file cannot starve
            # status recovery for the rest of the warning set.
            for key, source in failed:
                self._cleanup_failed.pop(key)
                self._cleanup_failed[key] = source
        for key, source in failed:
            try:
                current = self._source_from_stat(Path(source.file_id), Path(source.file_id).stat())
            except FileNotFoundError:
                current = None
            except OSError:
                continue
            if not self._same_cleanup_source(current, source):
                with self._cleanup_lock:
                    if self._same_cleanup_source(self._cleanup_failed.get(key), source):
                        self._cleanup_failed.pop(key, None)
        self._publish_cleanup_status()
        with self._cleanup_lock:
            due = [entry for entry in self._cleanup_pending.values() if entry[3] <= now]
        for path, source, attempt, _due in due[:_BACKLOG_HISTORICAL_CLEANUP_LIMIT]:
            self._delete_owned_screenshot(path, source, attempt=attempt)
        # Live captures and startup restoration always have priority. One native
        # image scan already in progress cannot be interrupted safely.
        if self._historical_cleanup_should_yield():
            return
        if self._historical_candidates is None:
            if now < self._historical_next_sweep:
                return
            self._historical_candidates = _iter_screenshot_candidates(self._dir)
        deadline = time.monotonic() + _BACKLOG_PHASE_SECONDS
        decoded = 0
        for _ in range(_BACKLOG_EXAMINED_LIMIT):
            if (self._historical_cleanup_should_yield()
                    or decoded >= _BACKLOG_HISTORICAL_CLEANUP_LIMIT
                    or time.monotonic() >= deadline):
                break
            try:
                path = next(self._historical_candidates)
            except StopIteration:
                self._historical_candidates = None
                self._historical_next_sweep = time.monotonic() + _HISTORICAL_SWEEP_INTERVAL_SECONDS
                self._manual_index.flush()
                break
            try:
                stat_result = path.stat()
            except OSError:
                continue
            # Keep recent snapshots and all potentially live fragment assemblies
            # with the publication owner. This worker only retires historical files.
            if stat_result.st_mtime >= time.time() - APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS:
                continue
            key = _work_key_from_stat(path, stat_result)
            if self._manual_index.contains(key):
                continue
            with self._cleanup_lock:
                if _normalized_work_path(path) in self._cleanup_pending:
                    continue
            claim = self._work_claims.try_claim(path)
            if claim is None:
                continue
            retry_live = False
            try:
                # Recheck after claiming: a historical pathname may already
                # refer to a fresh capture that must reach the live consumer.
                if claim.stat_result.st_mtime >= time.time() - APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS:
                    retry_live = True
                    continue
                decoded += 1
                result = self._decode_current_claim(path, claim)
                if result is None:
                    continue
                image, source, _elapsed = result
                if source.mtime_ns >= int((time.time() - APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS) * 1e9):
                    retry_live = True
                    continue
                if image.has_marker and not image.scan_incomplete and not image.decoder_unavailable:
                    self._delete_owned_screenshot(path, source)
                if image.decoder_unavailable:
                    # Avoid repeatedly loading a missing native decoder for a
                    # whole folder; the next sweep can retry after repair.
                    self._historical_candidates = None
                    self._historical_next_sweep = time.monotonic() + _HISTORICAL_SWEEP_INTERVAL_SECONDS
                    break
            finally:
                claim.release()
                if (retry_live or claim.retry_requested) and not self._stopped.is_set():
                    self._work_claims.forget_recent_generation(claim.key)
                    # A replacement can itself be historical, or become so
                    # before the callback runs. The backlog owner checks age
                    # again and never publishes an old capture as live state.
                    self._request_backlog_rescan_after_deferred_resolution()

    def _delete_retired_fragment_files(
        self, files: tuple[_RetainedFragmentFile, ...],
    ) -> int:
        return sum(self._delete_owned_screenshot(item.path, item.source) for item in files)

    def _scan_recent_backlog(self) -> None:
        """Restore recent state, then advance bounded historical cleanup.

        No-marker screenshots are fingerprinted for the current decoder
        revision. Recovered APS1 candidates that fail full validation remain
        retryable; a decoder revision bump reconsiders all other no-marker
        fingerprints exactly once.
        """
        if self._stopped.is_set():
            return
        now = time.time()
        apply_cutoff = now - 60
        fragment_cutoff = now - APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS
        all_files: list[tuple[Path, os.stat_result]] = []
        for p in _iter_screenshot_candidates(self._dir):
            try:
                all_files.append((p, p.stat()))
            except OSError:
                continue
        current_keys = {
            _work_key_from_stat(path, stat_result) for path, stat_result in all_files
        }
        # M5: prune + view in one locked pass (was: baseline snapshot,
        # prune, then two more full-set snapshots per scan). Pruning can
        # remove a persisted deferred authority barrier whose file was
        # rotated or deleted while stopped, so every retry/manual decision
        # below uses this post-prune view.
        current_manual_keys, current_deferred_keys = self._manual_index.scan_view(
            current_keys
        )
        try:
            if not all_files:
                return
            all_files.sort(key=lambda item: item[1].st_mtime_ns, reverse=True)
            recent = [item for item in all_files if item[1].st_mtime >= fragment_cutoff]
            historical = [
                item for item in all_files if item[1].st_mtime < fragment_cutoff
            ]
            manual_only_keys = current_manual_keys - current_deferred_keys
            ordered_retry_candidates = [
                _work_key_from_stat(path, stat_result)
                for path, stat_result in all_files
                if _work_key_from_stat(path, stat_result) not in manual_only_keys
            ]
            retry_window_active = bool(current_deferred_keys)
            selected_deferred = (
                self._manual_index.select_retry_window(
                    ordered_retry_candidates,
                    limit=_BACKLOG_INCOMPLETE_SCAN_LIMIT,
                )
                if retry_window_active
                else set()
            )
            remaining = _BACKLOG_CLEANUP_LIMIT
            apply_closed = False
            authority_blocked = False
            deleted = 0
            remaining, apply_closed, authority_blocked, phase_deleted, stop_scan = (
                self._scan_backlog_phase(
                    recent,
                    recent=True,
                    remaining=remaining,
                    apply_closed=apply_closed,
                    authority_blocked=authority_blocked,
                    retry_window_active=retry_window_active,
                    selected_deferred_keys=selected_deferred,
                    snapshot_apply_cutoff_ns=int(apply_cutoff * 1_000_000_000),
                )
            )
            deleted += phase_deleted
            if not stop_scan and remaining > 0 and not self._stopped.is_set():
                historical_remaining = min(
                    remaining,
                    _BACKLOG_HISTORICAL_CLEANUP_LIMIT,
                )
                (
                    _historical_remaining,
                    apply_closed,
                    authority_blocked,
                    phase_deleted,
                    _stop_scan,
                ) = self._scan_backlog_phase(
                    historical,
                    recent=False,
                    remaining=historical_remaining,
                    apply_closed=apply_closed,
                    authority_blocked=authority_blocked,
                    retry_window_active=retry_window_active,
                    selected_deferred_keys=selected_deferred,
                    snapshot_apply_cutoff_ns=None,
                )
                deleted += phase_deleted
                if len(historical) > historical_remaining:
                    _log.info(
                        "backlog cleanup: %d historical screenshots remaining "
                        "(capped at %d this pass)",
                        len(historical) - historical_remaining,
                        historical_remaining,
                    )
            if deleted:
                _log.info(
                    "backlog cleanup: deleted %d ApScout screenshots",
                    deleted,
                )
        finally:
            self._manual_index.flush()

    def _classify_backlog_candidate(
        self,
        path: Path,
        claim: _ScreenshotWorkClaim | None,
        ctx: BacklogScanCtx,
    ) -> BacklogAction:
        """Decide whether one backlog candidate is decoded or skipped.

        Pre-claim gate (``claim is None``): unstable recent files are never
        claimed, so a file that is still being written stays available to
        later passes and the live observer. Post-claim gates: manual
        fingerprints and the deferred retry window. The retry-window skip
        preserves snapshot authority by marking ``ctx.authority_blocked``.
        Consumes no scan budget; the orchestrator decrements ``ctx.remaining``
        only on PROCEED.
        """
        if claim is None:
            try:
                key = _work_key_from_stat(path, path.stat())
            except OSError:
                return BacklogAction.SKIP
            if self._manual_index.contains(key):
                return BacklogAction.SKIP
            if ctx.recent and not _wait_for_stable_size(path):
                _log.debug(
                    "backlog: skipping unstable recent screenshot %s",
                    path.name,
                )
                return BacklogAction.SKIP
            return BacklogAction.PROCEED
        if self._manual_index.contains(claim.key):
            return BacklogAction.SKIP
        if ctx.retry_window_active and claim.key not in ctx.selected_deferred_keys:
            # Retry fairness must never change snapshot authority. A
            # skipped newer generation remains unresolved, so preserve
            # every older owned screenshot until a rotated pass classifies it.
            ctx.authority_blocked = True
            return BacklogAction.SKIP
        return BacklogAction.PROCEED

    def _handle_decoded_generation(
        self,
        claim: _ScreenshotWorkClaim,
        decoded_key: _ScreenshotWorkKey,
        result: DecodeResult,
        decode_succeeded: bool,
        ctx: BacklogScanCtx,
    ) -> GenerationOutcome:
        """Apply one decoded backlog generation; pure move of the phase body.

        ``decoded_key`` is the pre-decode generation (the decode retry loop
        may refresh ``claim`` past it) and ``decode_succeeded`` records
        whether any decode attempt ran the real decoder; both are required to
        preserve generation-fairness semantics. Mutates only ``ctx``
        accumulators (apply/authority/fragment/deferred state). Never consumes
        scan budget and never releases the claim; the orchestrator owns
        ``remaining``, claim release, retry re-arm, and phase returns.
        """
        outcome = GenerationOutcome()
        path = claim.path
        generation_current = self._finalize_decode_result(
            claim,
            decoded_key,
            result,
            decode_succeeded=decode_succeeded,
            flush=False,
        )
        source = self._source_from_stat(
            path, claim.stat_result, observation_order=getattr(claim, "observation_order", 0),
        )
        delete_current_marker = result.fragment is None
        if not generation_current:
            pass
        elif result.decoder_unavailable:
            if (
                ctx.recent
                and not ctx.apply_closed
                and not ctx.authority_blocked
                and not ctx.fragment_frontier_active
            ):
                if not self._emit_decode_failed(
                    path,
                    _actionable_decoder_reason(result.error_reason),
                    source,
                ):
                    outcome.terminate = True
                    return outcome
                ctx.apply_closed = True
            outcome.stop_scan = True
        elif result.scan_incomplete:
            # A native/image exception does not establish ownership.
            # Persist a separate deferred fingerprint (not a manual
            # classification) so later starts advance through the
            # backlog. Bound new failures per pass to avoid minutes of
            # retry waits when the decoder itself is unavailable.
            self._manual_index.note_deferred(decoded_key, flush=False)
            if ctx.recent:
                # A current listing discovered during startup should not
                # require a companion restart after a transient decoder
                # failure. Historical cleanup stays restart-bounded.
                self._schedule_incomplete_scan_retry(path, source)
            ctx.incomplete_scans += 1
            ctx.authority_blocked = True
            outcome.stop_scan = (
                ctx.incomplete_scans >= _BACKLOG_INCOMPLETE_SCAN_LIMIT
            )
        elif result.error_reason is not None and not result.has_marker:
            if (
                ctx.recent
                and not ctx.apply_closed
                and not ctx.authority_blocked
                and not ctx.fragment_frontier_active
            ):
                if not self._emit_decode_failed(
                    path,
                    result.error_reason,
                    source,
                ):
                    outcome.terminate = True
                    return outcome
                ctx.apply_closed = True
        elif result.fragment is not None:
            if ctx.authority_blocked:
                delete_current_marker = False
            elif not ctx.recent or ctx.apply_closed:
                delete_current_marker = True
            else:
                fragment_outcome, publication_alive = self._accept_fragment_for_publication(
                    self._fragment_with_source(result.fragment, source),
                    path,
                    publish=ctx.snapshot_apply_cutoff_ns is not None,
                    apply_cutoff_ns=ctx.snapshot_apply_cutoff_ns,
                )
                if fragment_outcome.error_reason is not None:
                    ctx.fragment_frontier_active = False
                    if not self._emit_decode_failed(
                        path,
                        fragment_outcome.error_reason,
                        source,
                    ):
                        outcome.terminate = True
                        return outcome
                    ctx.deleted += self._delete_retired_fragment_files(
                        fragment_outcome.retired_files
                    )
                    ctx.apply_closed = True
                elif fragment_outcome.snapshot is not None:
                    ctx.fragment_frontier_active = False
                    assembled_source = fragment_outcome.snapshot.source
                    is_fresh = (
                        ctx.snapshot_apply_cutoff_ns is not None
                        and assembled_source is not None
                        and assembled_source.mtime_ns
                        >= ctx.snapshot_apply_cutoff_ns
                    )
                    if is_fresh:
                        if not publication_alive:
                            outcome.terminate = True
                            return outcome
                        ctx.deleted += self._delete_retired_fragment_files(
                            fragment_outcome.retired_files
                        )
                        _log.debug(
                            "backlog: applied assembled snapshot ending at %s",
                            path.name,
                        )
                        ctx.apply_closed = True
                    else:
                        ctx.deleted += self._delete_retired_fragment_files(
                            fragment_outcome.retired_files
                        )
                else:
                    ctx.deleted += self._delete_retired_fragment_files(
                        fragment_outcome.retired_files
                    )
                    if fragment_outcome.accepted:
                        ctx.fragment_frontier_active = True
        elif result.snapshot is not None:
            if (
                ctx.deferred_failure is None
                and not ctx.fragment_frontier_active
                and not ctx.authority_blocked
            ):
                whole = self._snapshot_with_source(result.snapshot, source)
                is_fresh = (
                    ctx.recent
                    and ctx.snapshot_apply_cutoff_ns is not None
                    and source.mtime_ns >= ctx.snapshot_apply_cutoff_ns
                )
                snapshot_outcome, publication_alive = self._accept_snapshot_for_publication(
                    whole,
                    publish=is_fresh and not ctx.apply_closed,
                    owned_file=_RetainedFragmentFile(path, source) if result.has_marker else None,
                )
                ctx.deleted += self._delete_retired_fragment_files(
                    snapshot_outcome.retired_files
                )
                if (
                    snapshot_outcome.accepted
                    and is_fresh
                    and not ctx.apply_closed
                ):
                    delete_current_marker = False
                    if not publication_alive:
                        outcome.terminate = True
                        return outcome
                    _log.debug("backlog: applied snapshot from %s", path.name)
                    ctx.apply_closed = True
        elif (
            result.has_marker
            and ctx.recent
            and not ctx.apply_closed
            and not ctx.authority_blocked
            and not ctx.fragment_frontier_active
        ):
            if result.fragment_candidate:
                if ctx.deferred_failure is None:
                    ctx.deferred_failure = (
                        path,
                        result.error_reason or "parse failed",
                        source,
                    )
                _log.warning(
                    "backlog: newest recent ApScout v10 screenshot %s is "
                    "invalid; deferring failure while checking fragment retries",
                    path.name,
                )
            else:
                if not self._emit_decode_failed(
                    path,
                    result.error_reason or "parse failed",
                    source,
                ):
                    outcome.terminate = True
                    return outcome
                ctx.apply_closed = True
        if (
            generation_current
            and result.has_marker
            and delete_current_marker
            and not ctx.authority_blocked
            and (ctx.apply_closed or not ctx.fragment_frontier_active)
        ):
            if self._stopped.is_set():
                outcome.terminate = True
                return outcome
            if self._delete_owned_screenshot(path, source):
                ctx.deleted += 1
        if (
            generation_current
            and ctx.authority_blocked
            and not result.scan_incomplete
            and (result.has_marker or result.transport_suspected)
        ):
            # This owned generation was intentionally preserved behind
            # a newer unresolved authority barrier. It must not enter
            # the recent-work dedupe cache, or the coalesced rescan that
            # follows barrier resolution cannot apply it in-process.
            outcome.retry_owned_generation = decoded_key
        return outcome

    def _scan_backlog_phase(
        self,
        candidates: list[tuple[Path, os.stat_result]],
        *,
        recent: bool,
        remaining: int,
        apply_closed: bool,
        authority_blocked: bool,
        retry_window_active: bool,
        selected_deferred_keys: set[_ScreenshotWorkKey],
        snapshot_apply_cutoff_ns: int | None,
    ) -> tuple[int, bool, bool, int, bool]:
        """Iterate one backlog phase; iteration/limits orchestration only.

        Classification (stable/manual/retry-window gates) lives in
        ``_classify_backlog_candidate`` and per-generation application in
        ``_handle_decoded_generation``. This method owns the loop, the scan
        budget (``ctx.remaining``), claim lifetimes, retry re-arm, and phase
        returns. Authority/retry-fairness semantics are unchanged.
        """
        ctx = BacklogScanCtx(
            recent=recent,
            retry_window_active=retry_window_active,
            selected_deferred_keys=selected_deferred_keys,
            snapshot_apply_cutoff_ns=snapshot_apply_cutoff_ns,
            remaining=remaining,
            apply_closed=apply_closed,
            authority_blocked=authority_blocked,
        )
        examined = 0
        deadline: float | None = None
        for path, _candidate_stat in candidates:
            if self._stopped.is_set() or ctx.remaining <= 0:
                break
            # Known manual generations are bounded by the index's own key
            # limit, and cannot consume the unknown-file restore budget.
            try:
                current_key = _work_key_from_stat(path, path.stat())
            except OSError:
                continue
            if self._manual_index.contains(current_key):
                continue
            if deadline is None:
                deadline = time.monotonic() + _BACKLOG_PHASE_SECONDS
            if examined >= _BACKLOG_EXAMINED_LIMIT or time.monotonic() >= deadline:
                # A truncated phase must not emit a deferred failure or start
                # older cleanup as if the unseen candidates were classified.
                return (
                    ctx.remaining, ctx.apply_closed, True, ctx.deleted, True,
                )
            examined += 1
            if (
                self._classify_backlog_candidate(path, None, ctx)
                is BacklogAction.SKIP
            ):
                continue
            claim = self._work_claims.try_claim(path)
            if claim is None:
                continue
            stop_scan = False
            retry_owned_generation: _ScreenshotWorkKey | None = None
            try:
                if (
                    self._classify_backlog_candidate(path, claim, ctx)
                    is BacklogAction.SKIP
                ):
                    claim.defer_unprocessed_generation()
                else:
                    ctx.remaining -= 1
                    decoded_key = claim.key
                    decoded = self._decode_claim_generation(path, claim, decoded_key)
                    if self._stopped.is_set():
                        return (
                            ctx.remaining,
                            ctx.apply_closed,
                            ctx.authority_blocked,
                            ctx.deleted,
                            True,
                        )
                    if decoded is not None:
                        result, decode_succeeded = decoded
                        outcome = self._handle_decoded_generation(
                            claim,
                            decoded_key,
                            result,
                            decode_succeeded,
                            ctx,
                        )
                        if outcome.terminate:
                            return (
                                ctx.remaining,
                                ctx.apply_closed,
                                ctx.authority_blocked,
                                ctx.deleted,
                                True,
                            )
                        stop_scan = outcome.stop_scan
                        retry_owned_generation = outcome.retry_owned_generation
            finally:
                claim.release()
            if retry_owned_generation is not None:
                self._work_claims.forget_recent_generation(retry_owned_generation)
            if claim.retry_requested and not self._stopped.is_set():
                self._on_new_file(path)
            if stop_scan:
                return (
                    ctx.remaining,
                    ctx.apply_closed,
                    ctx.authority_blocked,
                    ctx.deleted,
                    True,
                )
        if (
            ctx.deferred_failure is not None
            and not ctx.apply_closed
            and not ctx.authority_blocked
            and not self._stopped.is_set()
        ):
            failed_path, reason, source = ctx.deferred_failure
            if ctx.fragment_frontier_active:
                self._note_fragment_degraded_failure()
            if not self._emit_decode_failed(failed_path, reason, source):
                return (
                    ctx.remaining,
                    ctx.apply_closed,
                    ctx.authority_blocked,
                    ctx.deleted,
                    True,
                )
            ctx.apply_closed = True
        return (
            ctx.remaining,
            ctx.apply_closed,
            ctx.authority_blocked,
            ctx.deleted,
            False,
        )

    def _decode_claim_generation(
        self,
        path: Path,
        claim: _ScreenshotWorkClaim,
        decoded_key: _ScreenshotWorkKey,
    ) -> tuple[DecodeResult, bool] | None:
        decode_succeeded = False
        try:
            result = _decode_screenshot_result(path)
            decode_succeeded = True
        except Exception as exc:  # noqa: BLE001
            _log.debug(
                "decode error before APS1 ownership for %s: %r",
                path.name,
                exc,
                exc_info=True,
            )
            # Treat an unexpected native/image exception like every other
            # transient scan failure. Returning a clean no-marker result here
            # permanently marked this exact file generation as processed.
            result = DecodeResult(
                None,
                False,
                "temporary screenshot decode failure",
                scan_incomplete=True,
            )
        retries = 0
        while (
            result.error_reason is not None
            and not result.has_marker
            and not result.decoder_unavailable
            and retries < _TRANSIENT_SCAN_MAX_RETRIES
        ):
            if self._stopped.wait(_TRANSIENT_SCAN_RETRY_DELAY_SECONDS):
                return None
            current_stat = claim.refresh()
            if current_stat is None:
                return None
            if claim.key != decoded_key:
                break
            retries += 1
            try:
                result = _decode_screenshot_result(path)
                decode_succeeded = True
            except Exception as exc:  # noqa: BLE001
                decode_succeeded = False
                _log.debug(
                    "transient screenshot retry failed for %s: %r",
                    path.name,
                    exc,
                    exc_info=True,
                )
                result = DecodeResult(
                    None,
                    False,
                    "temporary screenshot decode failure",
                    scan_incomplete=True,
                )
        if not decode_succeeded:
            # Repeated unexpected exceptions still do not prove that a manual
            # screenshot belongs to ApplicantScout. Preserve it silently after
            # the bounded retry, while leaving the generation unclassified.
            result = DecodeResult(None, False, scan_incomplete=True)
        return result, decode_succeeded

    def _finalize_decode_result(
        self,
        claim: _ScreenshotWorkClaim,
        decoded_key: _ScreenshotWorkKey,
        result: DecodeResult,
        *,
        decode_succeeded: bool,
        flush: bool,
    ) -> bool:
        current_stat = claim.refresh()
        if current_stat is not None and claim.key != decoded_key:
            _log.debug(
                "screenshot changed during decode; retrying current generation: %s",
                claim.path.name,
            )
            claim.request_retry_for_changed_generation(decoded_key)
            return False
        was_deferred = self._manual_index.is_deferred(decoded_key)
        if (
            decode_succeeded
            and current_stat is not None
            and not result.has_marker
            and not result.decoder_unavailable
            and result.error_reason is None
            and not result.transport_suspected
        ):
            self._manual_index.note_manual(decoded_key, flush=flush)
        elif not result.scan_incomplete:
            # A later process/live event may successfully classify a generation
            # that an earlier backlog pass deferred. Remove the cursor entry so
            # it cannot become a permanent blacklist.
            self._manual_index.forget_deferred(decoded_key, flush=flush)
        claim.mark_processed_generation(decoded_key)
        if was_deferred and not result.scan_incomplete:
            # A deferred newest screenshot is an authority barrier for every
            # older candidate. Once a later retry classifies that generation,
            # immediately resume the coalesced backlog so an older valid APS
            # snapshot cannot remain stuck until another filesystem event.
            self._request_backlog_rescan_after_deferred_resolution()
        return True

    def _on_new_file(self, path: Path) -> None:
        startup_ready = self._startup_ingestion_ready
        if startup_ready is not None and not startup_ready.is_set():
            with self._startup_files_lock:
                # Once activated, the backlog worker can already be draining
                # the queue. Check again under the same lock before buffering.
                if not startup_ready.is_set():
                    if not self._stopped.is_set():
                        self._startup_files[path] = None
                        self._startup_files.move_to_end(path)
                        if len(self._startup_files) > _STARTUP_FILE_EVENT_LIMIT:
                            self._startup_files.popitem(last=False)
                    return
        if self._stopped.is_set():
            return
        self._last_live_activity = time.monotonic()
        try:
            self._on_new_file_guarded(path)
        except Exception:  # noqa: BLE001 - never kill watchdog's dispatcher thread
            _log_throttle.warn_once_per_interval(
                "screenshot.observer_callback",
                f"screenshot observer callback failed for {path.name}; "
                "watcher remains active",
                logger=_log,
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )

    def _on_new_file_guarded(
        self,
        path: Path,
        *,
        allow_incomplete_retry: bool = True,
    ) -> None:
        for _attempt in range(2):
            claim = self._work_claims.try_claim(path)
            if claim is None:
                return
            try:
                self._process_new_file(
                    path,
                    claim,
                    allow_incomplete_retry=allow_incomplete_retry,
                )
            finally:
                claim.release()
            if not claim.retry_requested:
                return
        self._schedule_generation_retry(path)

    def _schedule_generation_retry(self, path: Path) -> None:
        path_key = _normalized_work_path(path)
        with self._generation_retry_lock:
            if self._stopped.is_set() or path_key in self._generation_retry_timers:
                return
            timer_ref: list[Any] = []

            def retry() -> None:
                if timer_ref:
                    self._run_generation_retry(path, path_key, timer_ref[0])

            timer = self._generation_retry_timer_factory(
                _GENERATION_RETRY_DELAY_SECONDS,
                retry,
            )
            timer_ref.append(timer)
            self._generation_retry_timers[path_key] = timer
        self._set_timer_daemon(timer)
        try:
            timer.start()
        except Exception as exc:  # noqa: BLE001 - observer remains usable
            with self._generation_retry_lock:
                if self._generation_retry_timers.get(path_key) is timer:
                    self._generation_retry_timers.pop(path_key, None)
            _log.warning("could not start screenshot generation retry timer: %s", exc)

    def _run_generation_retry(self, path: Path, path_key: str, timer: Any) -> None:
        with self._generation_retry_lock:
            if self._generation_retry_timers.get(path_key) is not timer:
                return
            self._generation_retry_timers.pop(path_key, None)
        if not self._stopped.is_set():
            self._on_new_file(path)

    def _schedule_incomplete_scan_retry(
        self,
        path: Path,
        source: SnapshotSource,
    ) -> None:
        path_key = _normalized_work_path(path)
        expected_key = _ScreenshotWorkKey(path_key, source.mtime_ns, source.size, source.file_identity)
        with self._incomplete_retry_lock:
            if self._stopped.is_set():
                return
            previous = self._incomplete_retry_timers.get(path_key)
            if previous is not None and previous[0] == expected_key:
                return
            timer_ref: list[Any] = []

            def retry() -> None:
                if timer_ref:
                    self._run_incomplete_scan_retry(
                        path,
                        path_key,
                        expected_key,
                        timer_ref[0],
                    )

            timer = self._generation_retry_timer_factory(
                _INCOMPLETE_SCAN_RETRY_DELAY_SECONDS,
                retry,
            )
            timer_ref.append(timer)
            self._incomplete_retry_timers[path_key] = expected_key, timer
        if previous is not None:
            previous[1].cancel()
        self._set_timer_daemon(timer)
        try:
            timer.start()
        except Exception as exc:  # noqa: BLE001 - observer remains usable
            with self._incomplete_retry_lock:
                if self._incomplete_retry_timers.get(path_key) == (
                    expected_key,
                    timer,
                ):
                    self._incomplete_retry_timers.pop(path_key, None)
            _log.warning("could not start incomplete screenshot retry timer: %s", exc)

    def _run_incomplete_scan_retry(
        self,
        path: Path,
        path_key: str,
        expected_key: _ScreenshotWorkKey,
        timer: Any,
    ) -> None:
        with self._incomplete_retry_lock:
            if self._incomplete_retry_timers.get(path_key) != (
                expected_key,
                timer,
            ):
                return
            self._incomplete_retry_timers.pop(path_key, None)
        if self._stopped.is_set():
            return
        try:
            current_key = _work_key_from_stat(path, path.stat())
        except OSError:
            return
        if current_key != expected_key:
            return
        self._work_claims.forget_recent_generation(expected_key)
        self._on_new_file_guarded(path, allow_incomplete_retry=False)

    def _dispatch_live_decode_result(
        self,
        path: Path,
        result: DecodeResult,
        source: SnapshotSource,
        *,
        marker_failure_reason: str,
        allow_incomplete_retry: bool,
    ) -> None:
        if result.scan_incomplete:
            self._consecutive_incomplete_scans += 1
            if self._consecutive_incomplete_scans >= _BACKLOG_INCOMPLETE_SCAN_LIMIT:
                self._consecutive_incomplete_scans = 0
                self._emit_decode_failed(
                    path,
                    "decoder keeps failing: consecutive incomplete scans "
                    "(check the screenshots folder and decoders)",
                    source,
                )
                return
            if allow_incomplete_retry:
                _log.debug(
                    "deferring one final incomplete screenshot scan for %s",
                    path.name,
                )
                self._schedule_incomplete_scan_retry(path, source)
            else:
                _log.debug(
                    "preserving %s after final incomplete screenshot scan",
                    path.name,
                )
            return
        self._consecutive_incomplete_scans = 0
        if result.decoder_unavailable:
            self._emit_decode_failed(
                path,
                _actionable_decoder_reason(result.error_reason),
                source,
            )
            return

        if result.error_reason is not None and not result.has_marker:
            self._emit_decode_failed(path, result.error_reason, source)
            return

        if result.fragment is not None:
            outcome, publication_alive = self._accept_fragment_for_publication(
                self._fragment_with_source(result.fragment, source),
                path,
            )
            if outcome.error_reason is not None:
                if not self._emit_decode_failed(path, outcome.error_reason, source):
                    return
                self._delete_retired_fragment_files(outcome.retired_files)
            elif outcome.snapshot is not None:
                if not publication_alive:
                    return
                self._delete_retired_fragment_files(outcome.retired_files)
            else:
                self._delete_retired_fragment_files(outcome.retired_files)
            # Valid incomplete fragments intentionally remain on disk and emit
            # no GUI signal. Completion/supersession/poison/TTL retires them.
            return

        snap = result.snapshot
        if snap is not None:
            whole = self._snapshot_with_source(snap, source)
            outcome, publication_alive = self._accept_snapshot_for_publication(
                whole, owned_file=_RetainedFragmentFile(path, source) if result.has_marker else None,
            )
            self._delete_retired_fragment_files(outcome.retired_files)
            if outcome.accepted or not publication_alive:
                return

        if not result.has_marker:
            if result.transport_suspected:
                _log.warning(
                    "skip %s — recovered top-left APS1 candidate was not "
                    "valid APS1 (preserved and left retryable)",
                    path.name,
                )
            else:
                _log.debug(
                    "skip %s — no decodable APS1 marker (manual screenshot, preserved)",
                    path.name,
                )
            return
        if snap is None:
            if not self._emit_decode_failed(
                path,
                result.error_reason or marker_failure_reason,
                source,
            ):
                return
            _log.warning(
                "decode returned None for %s — APS1 marker FOUND but parse failed",
                path.name,
            )
        if self._stopped.is_set():
            return
        self._delete_owned_screenshot(path, source)

    def _decode_current_claim(
        self,
        path: Path,
        claim: _ScreenshotWorkClaim,
    ) -> tuple[DecodeResult, SnapshotSource, float] | None:
        # A delayed watchdog/timer callback can enter _process_new_file just
        # before a watcher replacement requests stop, then resume after the
        # stable-size wait. Recheck at the native-decode boundary so the retired
        # watcher cannot spend another expensive pyzbar/JPG pass beside its
        # replacement.
        if self._stopped.is_set():
            return None
        decode_started = time.perf_counter()
        if claim.refresh() is None or self._manual_index.contains(claim.key):
            return None
        decoded_key = claim.key
        source = self._source_from_stat(
            path, claim.stat_result, observation_order=getattr(claim, "observation_order", 0),
        )
        decoded = self._decode_claim_generation(path, claim, decoded_key)
        if decoded is None:
            return None
        result, decode_succeeded = decoded
        if self._stopped.is_set():
            return None
        if not self._finalize_decode_result(
            claim,
            decoded_key,
            result,
            decode_succeeded=decode_succeeded,
            flush=True,
        ):
            return None
        return result, source, time.perf_counter() - decode_started

    def _process_new_file(
        self,
        path: Path,
        claim: _ScreenshotWorkClaim,
        *,
        allow_incomplete_retry: bool = True,
    ) -> None:
        """Called from watchdog observer thread. Decode + emit + cleanup.

        Cleanup logic (single pyzbar pass via decode_screenshot's tuple return):
        - parse succeeded (snap, marker=True) → delete (ours, applied)
        - parse failed but marker present (None, True) → delete (ours but
          corrupt — truncated write or transient image artifact; next snapshot
          in ≤0.5s will succeed)
        - no marker (None, False) → preserve (manual, unrelated QR, or an
          unreadable transport candidate)"""
        # INFO log on every screenshot arrival so user can verify watchdog is firing.
        if self._stopped.is_set():
            return
        if self._manual_index.contains(claim.key):
            return
        _log.debug("new file: %s", path.name)
        wait_started = time.perf_counter()
        if not _wait_for_stable_size(path):
            if self._stopped.is_set():
                return
            wait_elapsed = time.perf_counter() - wait_started
            if wait_elapsed >= SLOW_SCREENSHOT_STAGE_LOG_S:
                _log.debug(
                    "screenshot stable wait timed out for %s in %.2fs",
                    path.name,
                    wait_elapsed,
                )
            # Manual screenshots can be large/slow too. Only surface a health
            # failure when the timed-out file is actually an ApScout transport
            # image; unrelated screenshots must stay silent and preserved.
            decoded = self._decode_current_claim(path, claim)
            if decoded is None:
                return
            result, source, _decode_elapsed = decoded
            self._dispatch_live_decode_result(
                path,
                result,
                source,
                marker_failure_reason="size never stabilized",
                allow_incomplete_retry=allow_incomplete_retry,
            )
            return
        wait_elapsed = time.perf_counter() - wait_started
        decoded = self._decode_current_claim(path, claim)
        if decoded is None:
            return
        result, source, decode_elapsed = decoded
        if (
            wait_elapsed >= SLOW_SCREENSHOT_STAGE_LOG_S
            or decode_elapsed >= SLOW_SCREENSHOT_STAGE_LOG_S
        ):
            _log.debug(
                "screenshot processed %s: stable_wait=%.2fs decode=%.2fs marker=%s",
                path.name,
                wait_elapsed,
                decode_elapsed,
                result.has_marker,
            )
        self._dispatch_live_decode_result(
            path,
            result,
            source,
            marker_failure_reason="parse failed",
            allow_incomplete_retry=allow_incomplete_retry,
        )


def positive_int_arg(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def system_exit_code(code: object) -> int:
    return code if isinstance(code, int) else 1


def _decode_file_cli(path: Path) -> int:
    result = _decode_screenshot_result(path)
    if result.snapshot is None:
        if result.decoder_unavailable:
            reason = _actionable_decoder_reason(result.error_reason)
            print(f"DECODE FAILED — {reason}")
        elif result.has_marker:
            reason = result.error_reason or "parse error / CRC mismatch"
            print(f"DECODE FAILED — APS1 marker found but {reason}")
        else:
            print("DECODE FAILED — no QR / wrong magic")
        return 2
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8", errors="replace")
    snap = result.snapshot
    print("DECODED OK:")
    print(f"  listing: {snap.listing}")
    print(f"  version: {snap.version}")
    print(f"  applicants ({len(snap.applicants)}):")
    for a in snap.applicants:
        print(
            f"    id={a.applicant_id} m={a.member_idx} cls={a.class_id} spec={a.spec_id} "
            f"ilvl={a.ilvl} score={a.score} main={a.main_score} "
            f"role={a.role} name={a.name!r}"
        )
    return 0


def _cleanup_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m applicant_scout.screenshot cleanup"
    )
    parser.add_argument("screenshots_dir")
    parser.add_argument("--delete", action="store_true")
    parser.add_argument("--limit", type=positive_int_arg)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return system_exit_code(exc.code)
    try:
        summary = cleanup_appscout_screenshots(
            Path(args.screenshots_dir),
            delete=args.delete,
            limit=args.limit,
        )
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(format_screenshot_cleanup_summary(summary, delete=args.delete))
    return screenshot_cleanup_exit_code(summary)


def _main(argv: list[str] | None = None) -> int:
    if argv is None:
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(message)s")
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        print("usage: python -m applicant_scout.screenshot <path-to-screenshot>")
        print(
            "       python -m applicant_scout.screenshot cleanup "
            "<ScreenshotsDir> [--delete] [--limit N]"
        )
        return 1
    if args[0] == "cleanup":
        return _cleanup_cli(args[1:])
    if len(args) != 1:
        print("usage: python -m applicant_scout.screenshot <path-to-screenshot>")
        return 1
    return _decode_file_cli(Path(args[0]))


# ─── CLI for standalone testing ─────────────────────────────────────────────
if __name__ == "__main__":
    raise SystemExit(_main())
