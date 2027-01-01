"""Unit tests for screenshot.py wire-format parsers.

Covers v1 backward-compat + v2 multi-member group app support. The v2
addition is a 1-byte member_idx between applicant_id and class_id, preserving
every member from a grouped application snapshot.
"""

from __future__ import annotations

import json
import logging
import os
import struct
import threading
import zlib
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from watchdog import events as watchdog_events

import applicant_scout.screenshot as screenshot_mod
from applicant_scout.screenshot import (
    DecodedApplicant,
    DecodedLeaderKey,
    MAGIC,
    ScreenshotWatcher,
    Snapshot,
    SnapshotSource,
    WIRE_VERSIONS_SUPPORTED,
    _Handler,
    _decode_screenshot_result,
    _is_supported_screenshot_path,
    _is_watched_screenshot_path,
    _iter_screenshot_candidates,
    _parse_payload,
    _try_parse_appscout_payload,
)
from support.qr_image import screenshot_canvas, synthetic_recovery_qr
from support.snapshot_builders import (
    FIXTURES,
    LUA_GOLDEN_STEM,
    LUA_LEADER_KEY_GOLDEN_STEM,
)


def decode_screenshot(image_path: Path) -> tuple[Snapshot | None, bool]:
    result = _decode_screenshot_result(image_path)
    return result.snapshot, result.has_marker


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeTimer:
    def __init__(self, delay: float, callback: Callable[[], None]) -> None:
        self.delay = delay
        self.callback = callback
        self.started = False
        self.cancelled = False
        self.daemon = False

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        if self.started and not self.cancelled:
            self.callback()


class _FakeTimerFactory:
    def __init__(self) -> None:
        self.timers: list[_FakeTimer] = []

    def __call__(
        self,
        delay: float,
        callback: Callable[[], None],
    ) -> _FakeTimer:
        timer = _FakeTimer(delay, callback)
        self.timers.append(timer)
        return timer


def _lua_golden_hex_path(stem: str = LUA_GOLDEN_STEM) -> Path:
    return FIXTURES / f"{stem}.hex"


def _lua_golden_expected_path(stem: str = LUA_GOLDEN_STEM) -> Path:
    return FIXTURES / f"{stem}.expected.json"


def _load_lua_golden_payload(stem: str = LUA_GOLDEN_STEM) -> bytes:
    return bytes.fromhex(_lua_golden_hex_path(stem).read_text(encoding="ascii"))


def _load_lua_golden_expected(stem: str = LUA_GOLDEN_STEM) -> dict:
    return json.loads(_lua_golden_expected_path(stem).read_text(encoding="utf-8"))


# ─── Helpers (mirror addon's _PackLenStr / per-applicant block layout) ──────


def _pack_len_str(b: bytes) -> bytes:
    """Mirror addon's _PackLenStr: u8 length-prefix + UTF-8 bytes."""
    if len(b) > 255:
        raise ValueError("name too long for u8 length prefix")
    return bytes([len(b)]) + b


def _build_applicant_block(
    aid: int,
    class_id: int,
    spec_id: int,
    ilvl: int,
    score: int,
    role: int,
    name: str,
    member_idx: int = 1,
    main_score: int = 0,
    rio_profile: int = 0,
    rio_best_key: int = 0,
    rio_best_dungeon_key: int = 0,
    rio_timed_at_or_above: int = 0,
    rio_timed_at_or_above_minus1: int = 0,
    rio_timed_at_or_above_minus2: int = 0,
    rio_completed_at_or_above_minus1: int = 0,
    rio_dungeon_count: int = 0,
    *,
    version: int,
) -> bytes:
    """Emit one applicant block matching addon's BuildPayload byte layout.

    version=1: legacy 13-byte fixed prefix (no member_idx byte).
    version=2: 14-byte fixed prefix (member_idx u8 between applicant_id +
    class_id).
    version=4: inserts main_score u16 after current score.
    version=5: inserts compact RaiderIO completion summary after main_score.
    """
    out = struct.pack(">I", aid)
    if version >= 2:
        out += bytes([member_idx])
    out += bytes([class_id])
    out += struct.pack(">H", spec_id)
    out += struct.pack(">H", ilvl)
    out += struct.pack(">H", score)
    if version >= 4:
        out += struct.pack(">H", main_score)
    if version >= 5:
        out += bytes(
            [
                rio_profile,
                rio_best_key,
                rio_best_dungeon_key,
                rio_timed_at_or_above,
                rio_timed_at_or_above_minus1,
                rio_timed_at_or_above_minus2,
                rio_completed_at_or_above_minus1,
                rio_dungeon_count,
            ]
        )
    out += bytes([role])
    out += _pack_len_str(name.encode("utf-8"))
    return out


def _build_body(applicants: list[bytes]) -> bytes:
    """Body = has_listing(0) + has_version(0) + applicant_count(u16 BE) + blocks.
    Used for parser-only unit tests (no listing/version blocks)."""
    body = bytes([0, 0])  # has_listing=0, has_version=0
    body += struct.pack(">H", len(applicants))
    for blk in applicants:
        body += blk
    return body


def _build_roster_block(
    *,
    unit_index: int,
    flags: int,
    subgroup: int,
    class_id: int,
    spec_id: int,
    ilvl: int,
    score: int,
    main_score: int,
    role: int,
    name: str,
    rio_profile: int = 0,
    rio_best_key: int = 0,
    rio_best_dungeon_key: int = 0,
    rio_timed_at_or_above: int = 0,
    rio_timed_at_or_above_minus1: int = 0,
    rio_timed_at_or_above_minus2: int = 0,
    rio_completed_at_or_above_minus1: int = 0,
    rio_dungeon_count: int = 0,
) -> bytes:
    return (
        bytes([unit_index, flags, subgroup, class_id])
        + struct.pack(">H", spec_id)
        + struct.pack(">H", ilvl)
        + struct.pack(">H", score)
        + struct.pack(">H", main_score)
        + bytes(
            [
                rio_profile,
                rio_best_key,
                rio_best_dungeon_key,
                rio_timed_at_or_above,
                rio_timed_at_or_above_minus1,
                rio_timed_at_or_above_minus2,
                rio_completed_at_or_above_minus1,
                rio_dungeon_count,
                role,
            ]
        )
        + _pack_len_str(name.encode("utf-8"))
    )


def _build_body_v6(applicants: list[bytes], roster: list[bytes]) -> bytes:
    body = _build_body(applicants)
    body += struct.pack(">H", len(roster))
    for block in roster:
        body += block
    return body


def _build_body_v7(
    applicants: list[bytes],
    roster: list[bytes],
    *,
    leader_key_level: int = 0,
    leader_key_challenge_map_id: int = 0,
    leader_key_player_name: str = "",
) -> bytes:
    body = bytes([0, 0])  # has_listing=0, has_version=0
    if leader_key_level > 0:
        body += bytes([1, leader_key_level])
        body += struct.pack(">H", leader_key_challenge_map_id)
        body += _pack_len_str(leader_key_player_name.encode("utf-8"))
    else:
        body += bytes([0])
    body += struct.pack(">H", len(applicants))
    for block in applicants:
        body += block
    body += struct.pack(">H", len(roster))
    for block in roster:
        body += block
    return body


def _build_listing_body(*, version: int) -> bytes:
    body = bytes([1])
    body += struct.pack(">I", 401)
    if version >= 3:
        body += struct.pack(">H", 2)
        body += struct.pack(">H", 8)
    body += bytes([16])
    body += _pack_len_str(b"Skyreach")
    body += _pack_len_str(b"+16 Skyreach")
    body += _pack_len_str(b"push")
    body += bytes([0])  # has_version=0
    body += struct.pack(">H", 0)
    return body


def _build_v8_listing_body(*, has_listing: int = 1) -> bytes:
    body = bytes([has_listing])
    body += struct.pack(">I", 401)
    body += struct.pack(">H", 2)
    body += struct.pack(">H", 8)
    body += bytes([16])
    body += _pack_len_str(b"Skyreach")
    body += _pack_len_str(b"+16 Skyreach")
    body += _pack_len_str(b"push")
    body += bytes([0, 0])  # has_version=0, has_leader_key=0
    body += struct.pack(">H", 0)  # applicant_count
    body += struct.pack(">H", 0)  # roster_count
    return body


def _build_v8_version_body(*, has_version: int = 1) -> bytes:
    body = bytes([0, has_version])  # has_listing=0
    body += _pack_len_str(b"0.8.2")
    body += _pack_len_str(b"12.0.7")
    body += bytes([3])
    body += _pack_len_str("Player-Realm".encode("utf-8"))
    body += bytes([0])  # has_leader_key=0
    body += struct.pack(">H", 0)  # applicant_count
    body += struct.pack(">H", 0)  # roster_count
    return body


def _build_v8_leader_key_body(*, has_leader_key: int = 1) -> bytes:
    body = bytes([0, 0, has_leader_key])  # no listing/version
    body += bytes([17])
    body += struct.pack(">H", 503)
    body += _pack_len_str("Leader-Realm".encode("utf-8"))
    body += struct.pack(">H", 0)  # applicant_count
    body += struct.pack(">H", 0)  # roster_count
    return body


def _wrap_payload(
    body: bytes,
    *,
    wire_ver: int = 0x04,
    flags: int = 0,
    reserved2: int = 0,
) -> bytes:
    total_len = 9 + len(body) + 4
    framed = (
        MAGIC
        + bytes([wire_ver])
        + struct.pack(">H", total_len)
        + bytes([flags, reserved2])
        + body
    )
    crc = zlib.crc32(framed) & 0xFFFFFFFF
    return framed + struct.pack(">I", crc)


def _large_v9_payload(row_count: int = 24) -> bytes:
    blocks = [
        _build_applicant_block(
            aid=index + 1,
            member_idx=1,
            class_id=8,
            spec_id=64,
            ilvl=280,
            score=2000 + index,
            role=2,
            name=f"Player{index}-Realm",
            version=5,
        )
        for index in range(row_count)
    ]
    return _wrap_payload(_build_body_v7(blocks, []), wire_ver=0x09)


def _wrap_fragments(
    inner: bytes,
    *,
    stream_id: int = 17,
    generation: int = 23,
) -> list[bytes]:
    chunk_size = screenshot_mod.APS1_FRAGMENT_CHUNK_BYTES
    count = (len(inner) + chunk_size - 1) // chunk_size
    assert screenshot_mod.APS1_FRAGMENT_MIN_CHUNKS <= count
    assert count <= screenshot_mod.APS1_FRAGMENT_MAX_CHUNKS
    inner_crc = struct.unpack(">I", inner[-4:])[0]
    frames = []
    for index in range(count):
        chunk = inner[index * chunk_size : (index + 1) * chunk_size]
        metadata = struct.pack(
            ">IIHHHI",
            stream_id,
            generation,
            index,
            count,
            len(inner),
            inner_crc,
        )
        frames.append(_wrap_payload(metadata + chunk, wire_ver=0x0A))
    return frames


def _parse_fragment(raw: bytes) -> screenshot_mod.SnapshotFragment:
    parsed, error = screenshot_mod._try_parse_appscout_candidate(raw)
    assert error is None
    assert isinstance(parsed, screenshot_mod.SnapshotFragment)
    return parsed


def _fragment_with_source(
    fragment: screenshot_mod.SnapshotFragment,
    *,
    path: Path,
    mtime_ns: int,
    size: int = 10,
) -> screenshot_mod.SnapshotFragment:
    return replace(
        fragment,
        source=screenshot_mod.SnapshotSource(
            mtime_ns=mtime_ns,
            file_id=str(path),
            size=size,
        ),
    )


def _write_blank_image(path: Path, width: int = 4, height: int = 4) -> None:
    image = QImage(width, height, QImage.Format.Format_Grayscale8)
    image.fill(Qt.GlobalColor.white)
    assert image.save(str(path))


def _decoded_size(frame: tuple[bytes, int, int]) -> tuple[int, int]:
    pixels, width, height = frame
    # Qt pads rows to a four-byte boundary, zbar requires packed rows.
    assert len(pixels) == width * height
    return width, height


def _write_fractionally_scaled_qr_candidate(path: Path) -> None:
    """Create the historical 771px v29/quiet=2 geometry without private data."""
    modules = 133
    quiet = 2
    matrix = [[False for _x in range(modules)] for _y in range(modules)]
    reserved: set[tuple[int, int]] = set()

    def paint_finder(row: int, column: int) -> None:
        for y in range(7):
            for x in range(7):
                matrix[row + y][column + x] = (
                    y in (0, 6) or x in (0, 6) or (2 <= y <= 4 and 2 <= x <= 4)
                )
                reserved.add((row + y, column + x))

    paint_finder(0, 0)
    paint_finder(0, modules - 7)
    paint_finder(modules - 7, 0)
    for index in range(8, modules - 8):
        matrix[6][index] = index % 2 == 0
        matrix[index][6] = index % 2 == 0
        reserved.add((6, index))
        reserved.add((index, 6))
    for y in range(modules):
        for x in range(modules):
            if (y, x) not in reserved:
                matrix[y][x] = ((x * 17 + y * 31 + x * y) % 11) < 5

    side = modules + 2 * quiet
    source = QImage(side, side, QImage.Format.Format_Grayscale8)
    source.fill(Qt.GlobalColor.white)
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if dark:
                source.setPixelColor(x + quiet, y + quiet, Qt.GlobalColor.black)
    screenshot = screenshot_canvas(1200, 900, source.scaled(771, 771))
    assert screenshot.save(str(path), quality=80)


# ─── v2: multi-member group (the bug we're fixing) ──────────────────────────


def test_v2_two_member_group_app_parses_two_decoded_applicants():
    """One applicant_id, member_idx 1+2 → two DecodedApplicant entries.
    Block-boundary alignment is the critical assertion: if the new u8 byte
    is misaligned, member 2's class_id would be misread as part of name length."""
    blocks = [
        _build_applicant_block(
            aid=42,
            member_idx=1,
            class_id=1,
            spec_id=71,
            ilvl=480,
            score=2443,
            role=2,
            name="Voodooghost-Twisting Nether",
            version=2,
        ),
        _build_applicant_block(
            aid=42,
            member_idx=2,
            class_id=9,
            spec_id=265,
            ilvl=475,
            score=1850,
            role=2,
            name="Umbranology-Twisting Nether",
            version=2,
        ),
    ]
    snap = _parse_payload(_build_body(blocks), wire_ver=0x02)
    assert len(snap.applicants) == 2
    assert snap.applicants[0].name == "Voodooghost-Twisting Nether"
    assert snap.applicants[0].member_idx == 1
    assert snap.applicants[0].class_id == 1
    assert snap.applicants[1].name == "Umbranology-Twisting Nether"
    assert snap.applicants[1].member_idx == 2
    assert snap.applicants[1].class_id == 9
    # Both share applicant_id (group identity).
    assert snap.applicants[0].applicant_id == snap.applicants[1].applicant_id == 42


def test_v2_solo_applicant_has_member_idx_one():
    blocks = [
        _build_applicant_block(
            aid=99,
            member_idx=1,
            class_id=10,
            spec_id=268,
            ilvl=470,
            score=2200,
            role=0,
            name="Drathmork-Stormrage",
            version=2,
        ),
    ]
    snap = _parse_payload(_build_body(blocks), wire_ver=0x02)
    assert len(snap.applicants) == 1
    assert snap.applicants[0].member_idx == 1


def test_v2_five_member_group_app_max_size():
    """Pin the LFG-max-group case (5 members)."""
    blocks = [
        _build_applicant_block(
            aid=7,
            member_idx=m,
            class_id=m,
            spec_id=100 + m,
            ilvl=470,
            score=2000,
            role=2,
            name=f"Char{m}-Realm",
            version=2,
        )
        for m in range(1, 6)
    ]
    snap = _parse_payload(_build_body(blocks), wire_ver=0x02)
    assert len(snap.applicants) == 5
    assert [a.member_idx for a in snap.applicants] == [1, 2, 3, 4, 5]


def test_v2_mixed_solo_and_group_in_one_snapshot():
    """Realistic scenario: 3 applicants, mix of solo + 2-person + 3-person."""
    blocks: list[bytes] = []
    # solo
    blocks.append(
        _build_applicant_block(
            aid=1,
            member_idx=1,
            class_id=8,
            spec_id=63,
            ilvl=470,
            score=2000,
            role=2,
            name="Solo-Realm",
            version=2,
        )
    )
    # 2-person
    blocks.append(
        _build_applicant_block(
            aid=2,
            member_idx=1,
            class_id=1,
            spec_id=71,
            ilvl=475,
            score=2100,
            role=2,
            name="GroupA1-Realm",
            version=2,
        )
    )
    blocks.append(
        _build_applicant_block(
            aid=2,
            member_idx=2,
            class_id=9,
            spec_id=265,
            ilvl=470,
            score=1900,
            role=2,
            name="GroupA2-Realm",
            version=2,
        )
    )
    # 3-person
    for m in range(1, 4):
        blocks.append(
            _build_applicant_block(
                aid=3,
                member_idx=m,
                class_id=m,
                spec_id=100,
                ilvl=480,
                score=2200,
                role=2,
                name=f"GroupB{m}-Realm",
                version=2,
            )
        )
    snap = _parse_payload(_build_body(blocks), wire_ver=0x02)
    assert len(snap.applicants) == 6
    by_aid: dict[int, list[DecodedApplicant]] = {}
    for a in snap.applicants:
        by_aid.setdefault(a.applicant_id, []).append(a)
    assert len(by_aid[1]) == 1
    assert len(by_aid[2]) == 2
    assert len(by_aid[3]) == 3


# ─── v1 backward compatibility ──────────────────────────────────────────────


def test_v1_payload_back_compat_member_idx_defaults_to_one():
    """Old companion / old screenshots must still parse. member_idx in
    DecodedApplicant defaults to 1 when wire_ver=1."""
    blocks = [
        _build_applicant_block(
            aid=42,
            class_id=1,
            spec_id=71,
            ilvl=480,
            score=2443,
            role=2,
            name="Solo-Realm",
            version=1,  # no member_idx in block
        ),
    ]
    snap = _parse_payload(_build_body(blocks), wire_ver=0x01)
    assert len(snap.applicants) == 1
    assert snap.applicants[0].member_idx == 1
    assert snap.applicants[0].name == "Solo-Realm"
    assert snap.applicants[0].class_id == 1
    assert snap.applicants[0].spec_id == 71


def test_v1_payload_back_compat_default_wire_ver():
    """_parse_payload defaults wire_ver=0x01 for callers that haven't been
    updated. Keeps test_screenshot import surface stable for legacy fixtures."""
    blocks = [
        _build_applicant_block(
            aid=1,
            class_id=4,
            spec_id=259,
            ilvl=460,
            score=1800,
            role=2,
            name="X-Y",
            version=1,
        ),
    ]
    snap = _parse_payload(_build_body(blocks))  # default wire_ver
    assert len(snap.applicants) == 1
    assert snap.applicants[0].member_idx == 1


# ─── Wire-version allow-list ────────────────────────────────────────────────


def test_wire_versions_supported_pin():
    """Sentinel: pinning the WIRE_VERSIONS_SUPPORTED set contents.

    Catches accidental relaxation of the allow-list (e.g., refactor adding
    blanket 0x00..0xFF acceptance) and accidental tightening (e.g., dropping
    0x01 back-compat)."""
    assert 0x01 in WIRE_VERSIONS_SUPPORTED
    assert 0x02 in WIRE_VERSIONS_SUPPORTED
    assert 0x03 in WIRE_VERSIONS_SUPPORTED
    assert 0x04 in WIRE_VERSIONS_SUPPORTED
    assert 0x05 in WIRE_VERSIONS_SUPPORTED
    assert 0x06 in WIRE_VERSIONS_SUPPORTED
    assert 0x07 in WIRE_VERSIONS_SUPPORTED
    assert 0x08 in WIRE_VERSIONS_SUPPORTED
    assert 0x09 in WIRE_VERSIONS_SUPPORTED
    assert 0x0A in WIRE_VERSIONS_SUPPORTED
    assert 0x0B in WIRE_VERSIONS_SUPPORTED
    assert 0x00 not in WIRE_VERSIONS_SUPPORTED  # canary


def test_unknown_wire_version_error_is_detectable_as_reject():
    """Pin the wire-reject classification the overlay debounce counts on.

    A future addon emitting an unknown wire version must be recognizable
    from the plain-string failure reason (the pipeline carries no structured
    flags), while other parse failures must not match."""
    raw = _wrap_payload(_build_body([]), wire_ver=0x0C)

    parsed, error = screenshot_mod._try_parse_appscout_candidate(raw)

    assert parsed is None
    assert error is not None
    assert screenshot_mod.WIRE_VERSION_REJECT_REASON in error
    assert screenshot_mod.is_wire_version_reject_reason(error)
    assert screenshot_mod.is_wire_version_reject_reason(f"hex: {error}")
    assert screenshot_mod.is_wire_version_reject_reason(f"raw: {error}")
    assert not screenshot_mod.is_wire_version_reject_reason(
        "CRC mismatch expected 00000000 actual 00000001"
    )
    assert not screenshot_mod.is_wire_version_reject_reason("")
    assert not screenshot_mod.is_wire_version_reject_reason(None)
    assert not screenshot_mod.is_wire_version_reject_reason(0)


def test_v10_non_fragment_body_is_rejected():
    raw = _wrap_payload(_build_body([]), wire_ver=0x0A)

    parsed, error = screenshot_mod._try_parse_appscout_candidate(raw)

    assert parsed is None
    assert error == "v10 fragment body is shorter than metadata plus one byte"


def test_v10_fragment_envelope_parses_fixed_chunk_contract():
    inner = _large_v9_payload()
    raw = _wrap_fragments(inner, stream_id=0x01020304, generation=99)[0]

    parsed, error = screenshot_mod._try_parse_appscout_candidate(raw)

    assert error is None
    assert isinstance(parsed, screenshot_mod.SnapshotFragment)
    assert parsed.stream_id == 0x01020304
    assert parsed.generation == 99
    assert parsed.chunk_index == 0
    assert parsed.chunk_count == len(_wrap_fragments(inner))
    assert parsed.inner_total_len == len(inner)
    assert parsed.inner_crc32 == struct.unpack(">I", inner[-4:])[0]
    assert len(parsed.chunk) == screenshot_mod.APS1_FRAGMENT_CHUNK_BYTES


@pytest.mark.parametrize(("flags", "reserved"), [(1, 0), (0, 1), (4, 2)])
def test_v10_fragment_rejects_flags_and_reserved_bytes(flags: int, reserved: int):
    inner = _large_v9_payload()
    body = _wrap_fragments(inner)[0][9:-4]

    parsed, error = screenshot_mod._try_parse_appscout_candidate(
        _wrap_payload(body, wire_ver=0x0A, flags=flags, reserved2=reserved)
    )

    assert parsed is None
    assert error == (
        f"unsupported APS1 v10 reserved bytes 0x{flags:02x} 0x{reserved:02x}"
    )


def test_v10_fragment_rejects_wrong_count_index_and_chunk_length():
    inner = _large_v9_payload()
    frames = _wrap_fragments(inner)
    body = bytearray(frames[0][9:-4])

    body[10:12] = struct.pack(">H", 1)
    parsed, error = screenshot_mod._try_parse_appscout_candidate(
        _wrap_payload(bytes(body), wire_ver=0x0A)
    )
    assert parsed is None
    assert error == "v10 chunk_count 1 outside 2..128"

    body = bytearray(frames[0][9:-4])
    body[8:10] = struct.pack(">H", len(frames))
    parsed, error = screenshot_mod._try_parse_appscout_candidate(
        _wrap_payload(bytes(body), wire_ver=0x0A)
    )
    assert parsed is None
    assert error == f"v10 chunk_index {len(frames)} outside chunk_count {len(frames)}"

    body = frames[0][9:-4][:-1]
    parsed, error = screenshot_mod._try_parse_appscout_candidate(
        _wrap_payload(body, wire_ver=0x0A)
    )
    assert parsed is None
    assert error is not None
    assert "has 639 bytes; expected 640" in error


def test_decode_result_fragment_field_preserves_existing_positional_arguments():
    fragment = _parse_fragment(_wrap_fragments(_large_v9_payload())[0])

    result = screenshot_mod.DecodeResult(None, True, None, False, fragment)

    assert result.snapshot is None
    assert result.has_marker is True
    assert result.error_reason is None
    assert result.decoder_unavailable is False
    assert result.fragment is fragment
    assert result.fragment_candidate is False
    assert result.transport_suspected is False


@pytest.mark.parametrize("row_count", [200, 201])
def test_applicant_row_bound_is_derived_from_wire_capacity(row_count: int):
    payload = _large_v9_payload(row_count)

    parsed, error = _try_parse_appscout_payload(payload)

    assert error is None
    assert isinstance(parsed, Snapshot)
    assert len(parsed.applicants) == row_count


def test_applicant_row_count_that_cannot_fit_is_rejected_before_row_loop():
    body = bytes([0, 0, 0]) + struct.pack(">H", 201) + struct.pack(">H", 0)

    parsed, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x09))

    assert parsed is None
    assert error is not None
    assert "applicant_count 201 cannot fit" in error


def test_v8_payload_parses_lfg_unavailable_flag():
    body = _build_body_v7([], [])
    raw = _wrap_payload(body, wire_ver=0x08)

    snap, error = _try_parse_appscout_payload(raw)

    assert error is None
    assert snap is not None
    assert snap.terminal_clear is False
    assert snap.lfg_unavailable is False

    raw = _wrap_payload(body, wire_ver=0x08, flags=0x02)

    snap, error = _try_parse_appscout_payload(raw)

    assert error is None
    assert snap is not None
    assert snap.terminal_clear is False
    assert snap.lfg_unavailable is True


def test_v8_payload_parses_terminal_clear_flag():
    raw = _wrap_payload(_build_body_v7([], []), wire_ver=0x08, flags=0x01)

    snap, error = _try_parse_appscout_payload(raw)

    assert error is None
    assert snap is not None
    assert snap.terminal_clear is True
    assert snap.lfg_unavailable is False
    assert snap.roster_unavailable is False


def test_v9_payload_parses_roster_unavailable_flag():
    body = _build_body_v7(
        [
            _build_applicant_block(
                aid=42,
                member_idx=1,
                class_id=8,
                spec_id=64,
                ilvl=281,
                score=2444,
                role=2,
                name="Fresh-Realm",
                version=5,
            )
        ],
        [],
    )
    raw = _wrap_payload(body, wire_ver=0x09, flags=0x04)

    snap, error = _try_parse_appscout_payload(raw)

    assert error is None
    assert snap is not None
    assert snap.terminal_clear is False
    assert snap.lfg_unavailable is False
    assert snap.roster_unavailable is True
    assert [app.name for app in snap.applicants] == ["Fresh-Realm"]


def test_v9_allows_simultaneous_lfg_and_roster_unavailable():
    raw = _wrap_payload(_build_body_v7([], []), wire_ver=0x09, flags=0x06)

    snap, error = _try_parse_appscout_payload(raw)

    assert error is None
    assert snap is not None
    assert snap.lfg_unavailable
    assert snap.roster_unavailable


@pytest.mark.parametrize("flags", [0x08, 0x0C])
def test_v11_parses_applicant_authority_flags_and_discards_flagged_rows(flags: int):
    body = _build_body_v7(
        [
            _build_applicant_block(
                aid=42,
                member_idx=1,
                class_id=8,
                spec_id=64,
                ilvl=281,
                score=2444,
                role=2,
                name="Partial-Realm",
                version=5,
            )
        ],
        [],
    )

    snap, error = _try_parse_appscout_payload(
        _wrap_payload(body, wire_ver=0x0B, flags=flags)
    )

    assert error is None
    assert snap is not None
    assert snap.applicants_unavailable
    assert snap.roster_unavailable is bool(flags & 0x04)
    assert snap.applicants == []


def test_v9_rejects_v11_applicant_flag_and_v11_rejects_terminal_partial():
    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body_v7([], []), wire_ver=0x09, flags=0x08)
    )
    assert snap is None
    assert error == "unsupported APS1 v9 flags 0x08"

    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body_v7([], []), wire_ver=0x0B, flags=0x09)
    )
    assert snap is None
    assert error == "terminal and partial-unavailable flags are mutually exclusive"


def test_v8_payload_rejects_unknown_or_conflicting_flags():
    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body_v7([], []), wire_ver=0x08, flags=0x04)
    )
    assert snap is None
    assert error == "unsupported APS1 v8 flags 0x04"

    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body_v7([], []), wire_ver=0x08, flags=0x03)
    )
    assert snap is None
    assert error == "terminal and LFG-unavailable flags are mutually exclusive"

    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body_v7([], []), wire_ver=0x08, reserved2=1)
    )
    assert snap is None
    assert error == "unsupported APS1 v8 reserved byte 0x01"


def test_pre_v8_reserved_bytes_do_not_become_v8_flags():
    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body_v7([], []), wire_ver=0x07, flags=0x02)
    )

    assert snap is None
    assert error == "unsupported APS1 pre-v8 reserved bytes 0x02 0x00"


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (_build_v8_listing_body(has_listing=2), "has_listing"),
        (_build_v8_version_body(has_version=2), "has_version"),
        (_build_v8_leader_key_body(has_leader_key=2), "has_leader_key"),
    ],
)
def test_crc_valid_payload_rejects_noncanonical_presence_byte(
    body: bytes,
    field: str,
):
    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x08))

    assert snap is None
    assert error is not None
    assert f"{field} must be 0 or 1, got 2" in error


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (
            _build_body_v7(
                [
                    _build_applicant_block(
                        42,
                        1,
                        71,
                        480,
                        2000,
                        2,
                        "Applicant-Realm",
                        rio_profile=2,
                        version=5,
                    )
                ],
                [],
            ),
            "applicant.rio_profile",
        ),
        (
            _build_body_v7(
                [],
                [
                    _build_roster_block(
                        unit_index=1,
                        flags=1,
                        subgroup=1,
                        class_id=1,
                        spec_id=71,
                        ilvl=480,
                        score=2000,
                        main_score=2100,
                        role=2,
                        name="Roster-Realm",
                        rio_profile=2,
                    )
                ],
            ),
            "roster.rio_profile",
        ),
    ],
)
def test_crc_valid_payload_rejects_noncanonical_rio_profile_byte(
    body: bytes,
    field: str,
):
    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x08))

    assert snap is None
    assert error is not None
    assert f"{field} must be 0 or 1, got 2" in error


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (
            _build_body_v7(
                [
                    _build_applicant_block(
                        42,
                        1,
                        71,
                        480,
                        2000,
                        4,
                        "Applicant-Realm",
                        version=5,
                    )
                ],
                [],
            ),
            "applicant.role",
        ),
        (
            _build_body_v7(
                [],
                [
                    _build_roster_block(
                        unit_index=1,
                        flags=1,
                        subgroup=1,
                        class_id=1,
                        spec_id=71,
                        ilvl=480,
                        score=2000,
                        main_score=2100,
                        role=4,
                        name="Roster-Realm",
                    )
                ],
            ),
            "roster.role",
        ),
    ],
)
def test_crc_valid_payload_rejects_role_byte_outside_wire_enum(
    body: bytes,
    field: str,
):
    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x08))

    assert snap is None
    assert error is not None
    assert f"{field} must be one of 0, 1, 2, 3, got 4" in error


def test_crc_valid_payload_accepts_unknown_role_byte_three():
    body = _build_body_v7(
        [
            _build_applicant_block(
                42,
                1,
                71,
                480,
                2000,
                3,
                "Applicant-Realm",
                version=5,
            )
        ],
        [
            _build_roster_block(
                unit_index=1,
                flags=1,
                subgroup=1,
                class_id=1,
                spec_id=71,
                ilvl=480,
                score=2000,
                main_score=2100,
                role=3,
                name="Roster-Realm",
            )
        ],
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x08))

    assert error is None
    assert snap is not None
    assert snap.applicants[0].role == 3
    assert snap.roster[0].role == 3


def test_v6_roster_block_parses_current_party_members():
    body = _build_body_v6(
        [],
        [
            _build_roster_block(
                unit_index=0,
                flags=1,
                subgroup=1,
                class_id=10,
                spec_id=270,
                ilvl=712,
                score=3301,
                main_score=3400,
                role=1,
                name="Healmonk-TwistingNether",
                rio_profile=1,
                rio_best_key=16,
                rio_best_dungeon_key=15,
                rio_timed_at_or_above=2,
                rio_timed_at_or_above_minus1=5,
                rio_timed_at_or_above_minus2=8,
                rio_completed_at_or_above_minus1=6,
                rio_dungeon_count=8,
            )
        ],
    )

    snap = _parse_payload(body, wire_ver=0x06)

    assert snap.applicants == []
    assert len(snap.roster) == 1
    member = snap.roster[0]
    assert member.name == "Healmonk-TwistingNether"
    assert member.is_self
    assert member.unit_index == 0
    assert member.subgroup == 1
    assert member.class_id == 10
    assert member.spec_id == 270
    assert member.ilvl == 712
    assert member.score == 3301
    assert member.main_score == 3400
    assert member.rio_best_key == 16
    assert member.role == 1


@pytest.mark.parametrize("flags, expected", [(2, None), (0x12, 0), (0x16, 14), (0x1A, 15), (0x1F, 16), (0x1C, None), (0x0E, None)])
def test_roster_raid_difficulty_flags(flags, expected):
    body = _build_body_v7([], [_build_roster_block(
        unit_index=1, flags=flags, subgroup=1, class_id=8, spec_id=62,
        ilvl=320, score=3000, main_score=0, role=2, name="Mage-Realm",
    )])
    snap = _parse_payload(body, wire_ver=0x09)
    assert snap.roster[0].raid_difficulty_id == expected
    assert snap.roster[0].is_raid_member == bool(flags & 2)
    assert snap.roster[0].is_self == bool(flags & 1)


def test_v6_roster_block_accepts_full_raid_size():
    roster = [
        _build_roster_block(
            unit_index=i,
            flags=2,
            subgroup=((i - 1) // 5) + 1,
            class_id=(i % 13) + 1,
            spec_id=250 + i,
            ilvl=700 + i,
            score=2500 + i,
            main_score=2600 + i,
            role=2,
            name=f"Raider{i}-Realm",
        )
        for i in range(1, 41)
    ]

    snap = _parse_payload(_build_body_v6([], roster), wire_ver=0x06)

    assert len(snap.roster) == 40
    assert snap.roster[0].name == "Raider1-Realm"
    assert snap.roster[-1].name == "Raider40-Realm"
    assert snap.roster[-1].subgroup == 8


def test_v5_snapshots_default_to_empty_roster():
    body = _build_body(
        [
            _build_applicant_block(
                42,
                1,
                71,
                480,
                2000,
                2,
                "Applicant-Realm",
                version=5,
            )
        ]
    )

    snap = _parse_payload(body, wire_ver=0x05)

    assert len(snap.applicants) == 1
    assert snap.roster == []


def test_v6_payload_crc_accepts_roster_block():
    body = _build_body_v6(
        [],
        [
            _build_roster_block(
                unit_index=1,
                flags=2,
                subgroup=1,
                class_id=1,
                spec_id=71,
                ilvl=701,
                score=3000,
                main_score=0,
                role=2,
                name="Warrior-Realm",
            )
        ],
    )
    header = MAGIC + bytes([0x06]) + b"\0\0\0\0"
    total_len = len(header) + len(body) + 4
    payload_without_crc = header[:5] + struct.pack(">H", total_len) + header[7:] + body
    payload = payload_without_crc + struct.pack(
        ">I", zlib.crc32(payload_without_crc) & 0xFFFFFFFF
    )

    snap, err = _try_parse_appscout_payload(payload)

    assert err is None
    assert snap is not None
    assert [m.name for m in snap.roster] == ["Warrior-Realm"]


def test_v7_payload_crc_accepts_leader_key_block():
    body = _build_body_v7(
        [],
        [],
        leader_key_level=17,
        leader_key_challenge_map_id=503,
        leader_key_player_name="Leader-Realm",
    )

    snap, err = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x07))

    assert err is None
    assert snap is not None
    assert snap.leader_key == DecodedLeaderKey(
        key_level=17,
        challenge_map_id=503,
        player_name="Leader-Realm",
    )


def test_crc_valid_payload_with_duplicate_applicant_composite_key_is_rejected():
    body = _build_body(
        [
            _build_applicant_block(
                42, 1, 71, 480, 2000, 2, "Tank-Realm", member_idx=1, version=2
            ),
            _build_applicant_block(
                42, 8, 267, 481, 2100, 2, "Warlock-Realm", member_idx=1, version=2
            ),
        ]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert snap is None
    assert error is not None
    assert "duplicate applicant identity 42:1" in error


def test_crc_valid_v1_payload_with_duplicate_applicant_id_is_rejected():
    body = _build_body(
        [
            _build_applicant_block(42, 1, 71, 480, 2000, 2, "Tank-Realm", version=1),
            _build_applicant_block(
                42, 8, 267, 481, 2100, 2, "Warlock-Realm", version=1
            ),
        ]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x01))

    assert snap is None
    assert error is not None
    assert "duplicate applicant identity 42:1" in error


def test_duplicate_validation_allows_same_applicant_id_with_distinct_member_idx():
    body = _build_body(
        [
            _build_applicant_block(
                42, 1, 71, 480, 2000, 2, "Tank-Realm", member_idx=1, version=2
            ),
            _build_applicant_block(
                42, 8, 267, 481, 2100, 2, "Warlock-Realm", member_idx=2, version=2
            ),
        ]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert error is None
    assert snap is not None
    assert [(a.applicant_id, a.member_idx) for a in snap.applicants] == [
        (42, 1),
        (42, 2),
    ]


def test_crc_valid_payload_skips_placeholder_applicants_before_duplicate_validation():
    body = _build_body(
        [
            _build_applicant_block(
                42, 1, 71, 480, 2000, 2, "Unknown-Realm", member_idx=1, version=2
            ),
            _build_applicant_block(
                42, 8, 267, 481, 2100, 2, " unknown-realm ", member_idx=1, version=2
            ),
            _build_applicant_block(
                99, 8, 63, 482, 2200, 2, "Solo-Realm", member_idx=1, version=2
            ),
        ]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert error is None
    assert snap is not None
    assert snap.applicants_unavailable
    assert snap.applicants == []


def test_crc_valid_payload_preserves_non_placeholder_unknown_prefix_applicant():
    body = _build_body(
        [
            _build_applicant_block(
                42, 1, 71, 480, 2000, 2, "Unknownhero-Realm", member_idx=1, version=2
            )
        ]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert error is None
    assert snap is not None
    assert [applicant.name for applicant in snap.applicants] == ["Unknownhero-Realm"]


def test_crc_valid_payload_with_blank_applicant_name_is_rejected():
    body = _build_body(
        [_build_applicant_block(42, 1, 71, 480, 2000, 2, "  ", member_idx=1, version=2)]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert snap is None
    assert error is not None
    assert "blank applicant identity 42:1" in error


def test_crc_valid_payload_with_invalid_applicant_member_index_is_rejected():
    body = _build_body(
        [
            _build_applicant_block(
                42, 1, 71, 480, 2000, 2, "Tank-Realm", member_idx=0, version=2
            )
        ]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert snap is None
    assert error is not None
    assert "invalid applicant member_idx 42:0" in error


def test_crc_valid_payload_rejects_invalid_placeholder_applicant_member_index():
    body = _build_body(
        [
            _build_applicant_block(
                42, 1, 71, 480, 2000, 2, "Unknown-Realm", member_idx=0, version=2
            )
        ]
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert snap is None
    assert error is not None
    assert "invalid applicant member_idx 42:0" in error


def test_crc_valid_payload_with_duplicate_roster_identity_is_rejected():
    body = _build_body_v6(
        [],
        [
            _build_roster_block(
                unit_index=1,
                flags=2,
                subgroup=1,
                class_id=1,
                spec_id=71,
                ilvl=701,
                score=3000,
                main_score=0,
                role=2,
                name="Warrior-Realm",
            ),
            _build_roster_block(
                unit_index=2,
                flags=2,
                subgroup=1,
                class_id=2,
                spec_id=72,
                ilvl=702,
                score=3100,
                main_score=0,
                role=2,
                name=" warrior-realm ",
            ),
        ],
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x06))

    assert snap is None
    assert error is not None
    assert "duplicate roster identity warrior-realm" in error


def test_crc_valid_payload_skips_placeholder_roster_identities_before_duplicate_validation():
    body = _build_body_v6(
        [],
        [
            _build_roster_block(
                unit_index=1,
                flags=2,
                subgroup=1,
                class_id=1,
                spec_id=71,
                ilvl=701,
                score=3000,
                main_score=0,
                role=2,
                name="Unknown-Realm",
            ),
            _build_roster_block(
                unit_index=2,
                flags=2,
                subgroup=1,
                class_id=2,
                spec_id=72,
                ilvl=702,
                score=3100,
                main_score=0,
                role=2,
                name=" unknown-realm ",
            ),
            _build_roster_block(
                unit_index=3,
                flags=2,
                subgroup=1,
                class_id=5,
                spec_id=256,
                ilvl=703,
                score=3200,
                main_score=0,
                role=1,
                name="Host-Realm",
            ),
        ],
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x06))

    assert error is None
    assert snap is not None
    assert snap.roster_unavailable
    assert snap.roster == []


def test_crc_valid_payload_skips_unqualified_placeholder_roster_identity():
    body = _build_body_v6(
        [],
        [
            _build_roster_block(
                unit_index=1,
                flags=2,
                subgroup=1,
                class_id=1,
                spec_id=71,
                ilvl=701,
                score=3000,
                main_score=0,
                role=2,
                name="?",
            ),
            _build_roster_block(
                unit_index=2,
                flags=2,
                subgroup=1,
                class_id=2,
                spec_id=72,
                ilvl=702,
                score=3100,
                main_score=0,
                role=2,
                name="UNKNOWNOBJECT",
            ),
            _build_roster_block(
                unit_index=3,
                flags=2,
                subgroup=1,
                class_id=5,
                spec_id=256,
                ilvl=703,
                score=3200,
                main_score=0,
                role=1,
                name="Host-Realm",
            ),
        ],
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x06))

    assert error is None
    assert snap is not None
    assert snap.roster_unavailable
    assert snap.roster == []


def test_crc_valid_payload_preserves_non_placeholder_unknown_prefix_roster_identity():
    body = _build_body_v6(
        [],
        [
            _build_roster_block(
                unit_index=1,
                flags=2,
                subgroup=1,
                class_id=1,
                spec_id=71,
                ilvl=701,
                score=3000,
                main_score=0,
                role=2,
                name="Unknownhero-Realm",
            )
        ],
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x06))

    assert error is None
    assert snap is not None
    assert [member.name for member in snap.roster] == ["Unknownhero-Realm"]


def test_crc_valid_payload_with_blank_roster_name_is_rejected():
    body = _build_body_v6(
        [],
        [
            _build_roster_block(
                unit_index=1,
                flags=2,
                subgroup=1,
                class_id=1,
                spec_id=71,
                ilvl=701,
                score=3000,
                main_score=0,
                role=2,
                name="  ",
            )
        ],
    )

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x06))

    assert snap is None
    assert error is not None
    assert "blank roster identity" in error


def test_crc_valid_payload_with_trailing_body_bytes_is_rejected():
    raw = _wrap_payload(_build_body([]) + b"extra")

    snap, error = _try_parse_appscout_payload(raw)

    assert snap is None
    assert error is not None
    assert "trailing or truncated payload bytes" in error


def test_crc_valid_payload_with_trailing_decoded_bytes_is_rejected():
    raw = _wrap_payload(_build_body([])) + b"extra"

    snap, error = _try_parse_appscout_payload(raw)

    assert snap is None
    assert error is not None
    assert "trailing decoded bytes" in error


def test_crc_valid_payload_with_overlong_final_name_is_rejected_with_field_reason():
    block = (
        struct.pack(">I", 42)
        + bytes([1, 1])
        + struct.pack(">H", 71)
        + struct.pack(">H", 480)
        + struct.pack(">H", 2443)
        + struct.pack(">H", 3468)
        + bytes([2, 10])
        + b"A"
    )
    raw = _wrap_payload(_build_body([block]), wire_ver=0x04)

    snap, error = _try_parse_appscout_payload(raw)

    assert snap is None
    assert error is not None
    assert "applicant.name" in error
    assert "exceeds remaining payload bytes" in error


def test_crc_valid_payload_rejects_invalid_utf8_applicant_name():
    block = (
        struct.pack(">I", 42)
        + bytes([1, 1])
        + struct.pack(">H", 71)
        + struct.pack(">H", 480)
        + struct.pack(">H", 2443)
        + struct.pack(">H", 3468)
        + bytes([2])
        + _pack_len_str(b"\xff")
    )

    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body([block]), wire_ver=0x04)
    )

    assert snap is None
    assert error is not None
    assert "applicant.name" in error
    assert "invalid utf-8" in error


def test_crc_valid_payload_rejects_invalid_utf8_listing_text():
    body = bytes([1])
    body += struct.pack(">I", 401)
    body += struct.pack(">H", 2)
    body += struct.pack(">H", 8)
    body += bytes([16])
    body += _pack_len_str(b"\xff")
    body += _pack_len_str(b"+16 Skyreach")
    body += _pack_len_str(b"push")
    body += bytes([0])
    body += struct.pack(">H", 0)

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x03))

    assert snap is None
    assert error is not None
    assert "listing.dungeon_name" in error
    assert "invalid utf-8" in error


def test_crc_valid_payload_rejects_invalid_ascii_version_text():
    body = bytes([0, 1])
    body += _pack_len_str(b"\xff")
    body += _pack_len_str(b"12.0.5")
    body += bytes([3])
    body += _pack_len_str(b"Player-Realm")
    body += struct.pack(">H", 0)

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x02))

    assert snap is None
    assert error is not None
    assert "version.addon_version" in error
    assert "invalid ascii" in error


def test_crc_valid_payload_rejects_invalid_utf8_roster_name():
    roster = (
        bytes([1, 2, 1, 1])
        + struct.pack(">H", 71)
        + struct.pack(">H", 701)
        + struct.pack(">H", 3000)
        + struct.pack(">H", 0)
        + bytes([0, 0, 0, 0, 0, 0, 0, 0, 2])
        + _pack_len_str(b"\xff")
    )

    snap, error = _try_parse_appscout_payload(
        _wrap_payload(_build_body_v6([], [roster]), wire_ver=0x06)
    )

    assert snap is None
    assert error is not None
    assert "roster.name" in error
    assert "invalid utf-8" in error


def test_crc_valid_payload_accepts_non_ascii_text_fields():
    applicant = _build_applicant_block(
        42,
        1,
        71,
        480,
        2443,
        2,
        "Игрок-Ревущийфьорд",
        member_idx=1,
        main_score=3468,
        version=6,
    )
    roster = _build_roster_block(
        unit_index=1,
        flags=2,
        subgroup=1,
        class_id=1,
        spec_id=71,
        ilvl=701,
        score=3000,
        main_score=0,
        role=2,
        name="Élite-Ravencrest",
    )
    body = bytes([1])
    body += struct.pack(">I", 401)
    body += struct.pack(">H", 2)
    body += struct.pack(">H", 8)
    body += bytes([16])
    body += _pack_len_str("Ключ".encode("utf-8"))
    body += _pack_len_str("+16 Академия".encode("utf-8"))
    body += _pack_len_str("пуш".encode("utf-8"))
    body += bytes([1])
    body += _pack_len_str(b"1.2.3")
    body += _pack_len_str(b"12.0.5")
    body += bytes([3])
    body += _pack_len_str("Хост-Гордунни".encode("utf-8"))
    body += struct.pack(">H", 1)
    body += applicant
    body += struct.pack(">H", 1)
    body += roster

    snap, error = _try_parse_appscout_payload(_wrap_payload(body, wire_ver=0x06))

    assert error is None
    assert snap is not None
    assert snap.listing is not None
    assert snap.listing.dungeon_name == "Ключ"
    assert snap.version is not None
    assert snap.version.player_name == "Хост-Гордунни"
    assert snap.applicants[0].name == "Игрок-Ревущийфьорд"
    assert snap.roster[0].name == "Élite-Ravencrest"


def test_v4_applicant_block_parses_current_and_main_score():
    """v4 adds main_score after current score; role/name alignment must hold."""
    blocks = [
        _build_applicant_block(
            aid=42,
            member_idx=1,
            class_id=1,
            spec_id=71,
            ilvl=480,
            score=2443,
            main_score=3468,
            role=2,
            name="Altwar-Twisting Nether",
            version=4,
        ),
    ]

    snap = _parse_payload(_build_body(blocks), wire_ver=0x04)

    assert len(snap.applicants) == 1
    applicant = snap.applicants[0]
    assert applicant.score == 2443
    assert applicant.main_score == 3468
    assert applicant.role == 2
    assert applicant.name == "Altwar-Twisting Nether"


def test_v5_applicant_block_parses_rio_completion_summary():
    """v5 adds target-relative RaiderIO completion bytes after main_score."""
    blocks = [
        _build_applicant_block(
            aid=7,
            member_idx=1,
            class_id=8,
            spec_id=63,
            ilvl=488,
            score=3321,
            main_score=3550,
            rio_profile=1,
            rio_best_key=17,
            rio_best_dungeon_key=15,
            rio_timed_at_or_above=1,
            rio_timed_at_or_above_minus1=8,
            rio_timed_at_or_above_minus2=8,
            rio_completed_at_or_above_minus1=8,
            rio_dungeon_count=8,
            role=2,
            name="Rio-Realm",
            version=5,
        ),
    ]

    snap = _parse_payload(_build_body(blocks), wire_ver=0x05)
    applicant = snap.applicants[0]

    assert applicant.main_score == 3550
    assert applicant.rio_profile is True
    assert applicant.rio_best_key == 17
    assert applicant.rio_best_dungeon_key == 15
    assert applicant.rio_timed_at_or_above == 1
    assert applicant.rio_timed_at_or_above_minus1 == 8
    assert applicant.rio_timed_at_or_above_minus2 == 8
    assert applicant.rio_completed_at_or_above_minus1 == 8
    assert applicant.rio_dungeon_count == 8
    assert applicant.role == 2
    assert applicant.name == "Rio-Realm"


def test_v3_payload_back_compat_main_score_defaults_to_zero():
    blocks = [
        _build_applicant_block(
            aid=99,
            member_idx=1,
            class_id=10,
            spec_id=268,
            ilvl=470,
            score=2200,
            role=0,
            name="Oldwire-Realm",
            version=3,
        ),
    ]

    snap = _parse_payload(_build_body(blocks), wire_ver=0x03)

    assert len(snap.applicants) == 1
    assert snap.applicants[0].score == 2200
    assert snap.applicants[0].main_score == 0
    assert snap.applicants[0].rio_profile is False
    assert snap.applicants[0].rio_best_key == 0


def test_v2_listing_defaults_context_fields_to_zero():
    snap = _parse_payload(_build_listing_body(version=2), wire_ver=0x02)

    assert snap.listing is not None
    assert snap.listing.activity_id == 401
    assert snap.listing.key_level == 16
    assert snap.listing.category_id == 0
    assert snap.listing.difficulty_id == 0


def test_v3_listing_parses_category_and_difficulty():
    snap = _parse_payload(_build_listing_body(version=3), wire_ver=0x03)

    assert snap.listing is not None
    assert snap.listing.activity_id == 401
    assert snap.listing.category_id == 2
    assert snap.listing.difficulty_id == 8
    assert snap.listing.key_level == 16


# ─── Screenshot decode boundary ──────────────────────────────────────────────


def test_decode_screenshot_accepts_raw_byte_qr_with_embedded_nul(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "raw_qr.png"
    _write_blank_image(image_path)
    raw_payload = _wrap_payload(_build_body([]))

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=raw_payload)],
    )

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert snap.applicants == []


def test_decode_result_exposes_v10_fragment_without_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "fragment_qr.png"
    _write_blank_image(image_path)
    raw_fragment = _wrap_fragments(_large_v9_payload())[0]
    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=raw_fragment)],
    )

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.has_marker is True
    assert result.snapshot is None
    assert isinstance(result.fragment, screenshot_mod.SnapshotFragment)
    assert result.error_reason is None


def test_decode_result_identifies_corrupt_v10_candidate_for_backlog_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "corrupt_fragment_qr.png"
    _write_blank_image(image_path)
    raw_fragment = bytearray(_wrap_fragments(_large_v9_payload())[0])
    raw_fragment[-1] ^= 0xFF
    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=bytes(raw_fragment))],
    )

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.has_marker is True
    assert result.snapshot is None
    assert result.fragment is None
    assert result.fragment_candidate is True
    assert result.error_reason is not None
    assert "CRC mismatch" in result.error_reason


@pytest.mark.parametrize(
    "fixture_stem",
    [LUA_GOLDEN_STEM, LUA_LEADER_KEY_GOLDEN_STEM],
    ids=["base", "leader-key"],
)
def test_decode_screenshot_accepts_lua_generated_aps1_v8_golden(
    monkeypatch, tmp_path: Path, fixture_stem: str
):
    image_path = tmp_path / "lua_golden_qr.png"
    _write_blank_image(image_path)
    raw_payload = _load_lua_golden_payload(fixture_stem)
    expected = _load_lua_golden_expected(fixture_stem)

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=raw_payload)],
    )

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert snap.listing is not None
    assert snap.version is not None
    assert snap.listing.__dict__ == expected["listing"]
    assert snap.version.__dict__ == expected["version"]
    assert (
        snap.leader_key.__dict__ if snap.leader_key is not None else None
    ) == expected.get("leader_key")
    assert [a.__dict__ for a in snap.applicants] == expected["applicants"]
    assert [m.__dict__ for m in snap.roster] == expected["roster"]


def test_decode_screenshot_accepts_legacy_hex_qr(monkeypatch, tmp_path: Path):
    image_path = tmp_path / "hex_qr.png"
    _write_blank_image(image_path)
    raw_payload = _wrap_payload(_build_body([]))
    hex_payload = raw_payload.hex().upper().encode("ascii")

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=hex_payload)],
    )

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert snap.applicants == []


def test_decode_log_includes_roster_count(monkeypatch, tmp_path: Path, caplog):
    image_path = tmp_path / "hex_qr.png"
    _write_blank_image(image_path)
    raw_payload = _wrap_payload(
        _build_body_v6(
            [],
            [
                _build_roster_block(
                    unit_index=1,
                    flags=1,
                    subgroup=1,
                    class_id=10,
                    spec_id=269,
                    ilvl=700,
                    score=3200,
                    main_score=0,
                    role=2,
                    name="Host-Realm",
                ),
                _build_roster_block(
                    unit_index=2,
                    flags=0,
                    subgroup=1,
                    class_id=2,
                    spec_id=65,
                    ilvl=701,
                    score=3100,
                    main_score=0,
                    role=1,
                    name="Healer-Realm",
                ),
            ],
        ),
        wire_ver=0x06,
    )
    hex_payload = raw_payload.hex().upper().encode("ascii")
    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=hex_payload)],
    )
    caplog.set_level(logging.DEBUG, logger="applicant_scout.screenshot")

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert len(snap.roster) == 2
    assert "applicant_rows=0 roster=2" in caplog.text


def test_decode_screenshot_accepts_lua_generated_golden_as_legacy_hex(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "lua_golden_hex_qr.png"
    _write_blank_image(image_path)
    raw_payload = _load_lua_golden_payload()
    hex_payload = raw_payload.hex().upper().encode("ascii")
    expected = _load_lua_golden_expected()

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=hex_payload)],
    )

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert snap.listing is not None
    assert snap.listing.__dict__ == expected["listing"]
    assert [(a.applicant_id, a.member_idx) for a in snap.applicants] == [
        (a["applicant_id"], a["member_idx"]) for a in expected["applicants"]
    ]


def test_decode_screenshot_uses_top_left_crop_before_full_image(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "large_qr.jpg"
    _write_blank_image(image_path, 1280, 720)
    raw_payload = _wrap_payload(_build_body([]))
    calls: list[tuple[int, int]] = []

    def fake_decode(img, symbols=None):
        calls.append(_decoded_size(img))
        return [SimpleNamespace(data=raw_payload)]

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fake_decode)

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert calls == [(screenshot_mod.QR_SCAN_CROP_PX, 720)]


def test_decode_screenshot_falls_back_to_full_image_when_crop_has_no_appscout_qr(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "moved_qr.jpg"
    _write_blank_image(image_path, 1280, 720)
    raw_payload = _wrap_payload(_build_body([]))
    calls: list[tuple[int, int]] = []

    def fake_decode(img, symbols=None):
        calls.append(_decoded_size(img))
        if len(calls) == 1:
            return [SimpleNamespace(data=b"https://example.invalid")]
        return [SimpleNamespace(data=raw_payload)]

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fake_decode)

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert calls == [(screenshot_mod.QR_SCAN_CROP_PX, 720), (1280, 720)]


def test_decode_screenshot_recovers_fractionally_scaled_top_left_qr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "fractional_qr.jpg"
    _write_fractionally_scaled_qr_candidate(image_path)
    raw_payload = _wrap_payload(_build_body([]))
    calls: list[tuple[int, int]] = []

    def fake_decode(img, symbols=None):
        calls.append(_decoded_size(img))
        if calls[-1] == ((133 + 8) * 4, (133 + 8) * 4):
            return [SimpleNamespace(data=raw_payload.hex().upper().encode("ascii"))]
        return []

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fake_decode)

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.has_marker is True
    assert result.snapshot is not None
    assert calls == [
        (screenshot_mod.QR_SCAN_CROP_PX, screenshot_mod.QR_SCAN_CROP_PX),
        ((133 + 8) * 4, (133 + 8) * 4),
    ]


def test_fractional_qr_recovery_does_not_claim_foreign_payload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "fractional_foreign_qr.jpg"
    _write_fractionally_scaled_qr_candidate(image_path)

    def fake_decode(img, symbols=None):
        if _decoded_size(img) == ((133 + 8) * 4, (133 + 8) * 4):
            return [SimpleNamespace(data=b"https://example.invalid")]
        return []

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fake_decode)

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.has_marker is False
    assert result.snapshot is None
    assert result.transport_suspected is False


def test_fractional_qr_recovery_preserves_corrupt_aps1_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "fractional_corrupt_aps1.jpg"
    _write_fractionally_scaled_qr_candidate(image_path)
    corrupt_payload = bytearray(_wrap_payload(_build_body([])))
    corrupt_payload[-1] ^= 0xFF

    def fake_decode(img, symbols=None):
        if _decoded_size(img) == ((133 + 8) * 4, (133 + 8) * 4):
            return [SimpleNamespace(data=bytes(corrupt_payload))]
        return []

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fake_decode)

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.has_marker is False
    assert result.snapshot is None
    assert result.transport_suspected is True


def test_decode_screenshot_prefers_valid_raw_candidate_over_legacy_hex(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "mixed_qr.png"
    _write_blank_image(image_path)
    raw_payload = _wrap_payload(_build_body([]))
    legacy_payload = _wrap_payload(
        _build_body(
            [
                _build_applicant_block(
                    aid=9,
                    class_id=8,
                    spec_id=63,
                    ilvl=470,
                    score=2000,
                    role=2,
                    name="Hex-Win",
                    version=1,
                )
            ]
        ),
        wire_ver=0x01,
    )
    legacy_hex = legacy_payload.hex().upper().encode("ascii")

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [
            SimpleNamespace(data=b"https://example.invalid"),
            SimpleNamespace(data=legacy_hex),
            SimpleNamespace(data=raw_payload),
        ],
    )

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert snap.applicants == []


def test_decode_screenshot_prefers_raw_lua_golden_over_hex_candidate(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "lua_golden_mixed_qr.png"
    _write_blank_image(image_path)
    raw_payload = _load_lua_golden_payload()
    legacy_payload = _wrap_payload(
        _build_body(
            [
                _build_applicant_block(
                    aid=9,
                    class_id=8,
                    spec_id=63,
                    ilvl=470,
                    score=2000,
                    role=2,
                    name="Hex-Win",
                    version=1,
                )
            ]
        ),
        wire_ver=0x01,
    )
    legacy_hex = legacy_payload.hex().upper().encode("ascii")

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [
            SimpleNamespace(data=legacy_hex),
            SimpleNamespace(data=raw_payload),
        ],
    )

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert snap.version is not None
    assert (
        snap.version.addon_version
        == _load_lua_golden_expected()["version"]["addon_version"]
    )


def test_decode_screenshot_falls_through_corrupt_raw_to_valid_hex(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "corrupt_then_hex.png"
    _write_blank_image(image_path)
    corrupt_raw = bytearray(_wrap_payload(_build_body([])))
    corrupt_raw[-1] ^= 0xFF
    legacy_payload = _wrap_payload(
        _build_body(
            [
                _build_applicant_block(
                    aid=11,
                    class_id=1,
                    spec_id=71,
                    ilvl=480,
                    score=2443,
                    role=2,
                    name="Fallback-Realm",
                    version=1,
                )
            ]
        ),
        wire_ver=0x01,
    )
    legacy_hex = legacy_payload.hex().upper().encode("ascii")

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [
            SimpleNamespace(data=bytes(corrupt_raw)),
            SimpleNamespace(data=legacy_hex),
        ],
    )

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert [a.name for a in snap.applicants] == ["Fallback-Realm"]


def test_decode_screenshot_falls_back_to_full_image_when_crop_has_corrupt_appscout_qr(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "crop_corrupt_full_valid.png"
    _write_blank_image(image_path, 1000, 1000)
    corrupt_crop = bytearray(_wrap_payload(_build_body([])))
    corrupt_crop[-1] ^= 0xFF
    full_payload = _wrap_payload(
        _build_body(
            [
                _build_applicant_block(
                    aid=11,
                    class_id=1,
                    spec_id=71,
                    ilvl=480,
                    score=2443,
                    role=2,
                    name="Full-Realm",
                    version=1,
                )
            ]
        ),
        wire_ver=0x01,
    )
    seen_sizes: list[tuple[int, int]] = []

    def fake_decode(img, symbols=None):
        seen_sizes.append(_decoded_size(img))
        if seen_sizes[-1] == (screenshot_mod.QR_SCAN_CROP_PX, screenshot_mod.QR_SCAN_CROP_PX):
            return [SimpleNamespace(data=bytes(corrupt_crop))]
        return [SimpleNamespace(data=full_payload)]

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fake_decode)

    snap, marker = decode_screenshot(image_path)

    assert marker is True
    assert snap is not None
    assert [a.name for a in snap.applicants] == ["Full-Realm"]
    assert seen_sizes == [
        (screenshot_mod.QR_SCAN_CROP_PX, screenshot_mod.QR_SCAN_CROP_PX),
        (1000, 1000),
    ]


def test_decode_screenshot_marks_corrupt_appscout_payload_as_ours(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "corrupt_raw_only.png"
    _write_blank_image(image_path)
    corrupt_raw = bytearray(_wrap_payload(_build_body([])))
    corrupt_raw[-1] ^= 0xFF

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=bytes(corrupt_raw))],
    )

    snap, marker = decode_screenshot(image_path)

    assert snap is None
    assert marker is True


def test_decode_result_records_corrupt_appscout_reason(monkeypatch, tmp_path: Path):
    image_path = tmp_path / "corrupt_raw_only.png"
    _write_blank_image(image_path)
    corrupt_raw = bytearray(_wrap_payload(_build_body([])))
    corrupt_raw[-1] ^= 0xFF

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=bytes(corrupt_raw))],
    )

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.snapshot is None
    assert result.has_marker is True
    assert result.error_reason is not None
    assert "CRC mismatch" in result.error_reason


def test_decode_result_reports_duplicate_identity_as_marker_parse_failure(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "duplicate_identity.png"
    _write_blank_image(image_path)
    body = _build_body(
        [
            _build_applicant_block(
                42, 1, 71, 480, 2000, 2, "Tank-Realm", member_idx=1, version=2
            ),
            _build_applicant_block(
                42, 8, 267, 481, 2100, 2, "Warlock-Realm", member_idx=1, version=2
            ),
        ]
    )

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [
            SimpleNamespace(data=_wrap_payload(body, wire_ver=0x02))
        ],
    )

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.snapshot is None
    assert result.has_marker is True
    assert result.error_reason is not None
    assert "duplicate applicant identity 42:1" in result.error_reason


def test_decode_result_records_unexpected_appscout_candidate_exception_as_marker_failure(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "unexpected_parser_error.png"
    _write_blank_image(image_path)
    raw_payload = _wrap_payload(_build_body([]))
    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=raw_payload)],
    )

    def raise_unexpected(_raw: bytes):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(screenshot_mod, "_try_parse_appscout_payload", raise_unexpected)

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.snapshot is None
    assert result.has_marker is True
    assert result.error_reason is not None
    assert (
        "unexpected parser error: RuntimeError: parser exploded" in result.error_reason
    )


def test_decode_result_continues_after_unexpected_candidate_exception_to_valid_candidate(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "unexpected_then_valid.png"
    _write_blank_image(image_path)
    broken_raw = _wrap_payload(_build_body([]))
    valid_payload = _wrap_payload(
        _build_body(
            [
                _build_applicant_block(
                    aid=11,
                    class_id=1,
                    spec_id=71,
                    ilvl=480,
                    score=2443,
                    role=2,
                    name="Fallback-Realm",
                    version=1,
                )
            ]
        ),
        wire_ver=0x01,
    )
    valid_hex = valid_payload.hex().upper().encode("ascii")
    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [
            SimpleNamespace(data=broken_raw),
            SimpleNamespace(data=valid_hex),
        ],
    )
    original_parse = screenshot_mod._try_parse_appscout_payload

    def parse_or_raise(raw: bytes):
        if raw == broken_raw:
            raise RuntimeError("parser exploded")
        return original_parse(raw)

    monkeypatch.setattr(screenshot_mod, "_try_parse_appscout_payload", parse_or_raise)

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.has_marker is True
    assert result.snapshot is not None
    assert [applicant.name for applicant in result.snapshot.applicants] == [
        "Fallback-Realm"
    ]


def test_decode_screenshot_ignores_foreign_qr_without_marker(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "foreign_qr.png"
    _write_blank_image(image_path)

    monkeypatch.setattr(
        screenshot_mod,
        "pyzbar_decode",
        lambda img, symbols=None: [SimpleNamespace(data=b"https://example.invalid")],
    )

    snap, marker = decode_screenshot(image_path)

    assert snap is None
    assert marker is False


# ─── Screenshot candidate filtering ─────────────────────────────────────────


def test_supported_screenshot_suffixes_accept_jpg_and_tga_case_insensitive():
    assert _is_supported_screenshot_path(Path("WoWScrnShot_1.jpg"))
    assert _is_supported_screenshot_path(Path("WoWScrnShot_1.JPG"))
    assert _is_supported_screenshot_path(Path("WoWScrnShot_1.jpeg"))
    assert _is_supported_screenshot_path(Path("WoWScrnShot_1.JPEG"))
    assert _is_supported_screenshot_path(Path("WoWScrnShot_1.tga"))
    assert _is_supported_screenshot_path(Path("WoWScrnShot_1.TGA"))
    assert not _is_supported_screenshot_path(Path("WoWScrnShot_1.png"))


def test_watched_screenshot_predicate_unifies_live_and_backlog(tmp_path: Path):
    assert _is_watched_screenshot_path(Path("WoWScrnShot_0001.jpeg"))
    assert not _is_watched_screenshot_path(Path("Manual_0001.jpeg"))
    assert not _is_watched_screenshot_path(Path("WoWScrnShot_0001.png"))

    seen: list[Path] = []
    handler = _Handler(seen.append, lambda: None)
    foreign = tmp_path / "Manual_0001.jpg"
    foreign.write_bytes(b"x")
    assert not handler._should_process(foreign)
    assert screenshot_mod.ScreenshotWatcher(
        tmp_path
    )._work_claims.try_claim(foreign) is None

    for name in ("WoWScrnShot_0001.jpeg", "WoWScrnShot_0002.JPG"):
        (tmp_path / name).write_bytes(b"x")

    got = {p.name for p in _iter_screenshot_candidates(tmp_path)}

    assert got == {"WoWScrnShot_0001.jpeg", "WoWScrnShot_0002.JPG"}


def test_iter_screenshot_candidates_filters_prefix_and_suffix(tmp_path: Path):
    for name in (
        "WoWScrnShot_0001.jpg",
        "WoWScrnShot_0002.JPG",
        "WoWScrnShot_0003.tga",
        "WoWScrnShot_0004.TGA",
        "WoWScrnShot_0005.png",
        "Manual_0006.jpg",
    ):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "WoWScrnShot_dir.tga").mkdir()

    got = {p.name for p in _iter_screenshot_candidates(tmp_path)}

    assert got == {
        "WoWScrnShot_0001.jpg",
        "WoWScrnShot_0002.JPG",
        "WoWScrnShot_0003.tga",
        "WoWScrnShot_0004.TGA",
    }


def test_handler_should_process_uses_supported_suffix_policy(tmp_path: Path):
    seen: list[Path] = []
    handler = _Handler(seen.append, lambda: None)

    unsupported = tmp_path / "WoWScrnShot_0001.png"
    unsupported.write_bytes(b"x")
    assert not handler._should_process(unsupported)

    supported = tmp_path / "WoWScrnShot_0001.tga"
    supported.write_bytes(b"x")
    assert handler._should_process(supported)
    assert handler._should_process(supported)


def test_shared_work_claim_distinguishes_reused_filename_by_precise_stat(
    tmp_path: Path,
):
    path = tmp_path / "WoWScrnShot_0001.jpg"
    path.write_bytes(b"first")
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    claims = screenshot_mod._ScreenshotWorkClaims()

    first = claims.try_claim(path)
    assert first is not None
    assert claims.try_claim(path) is None
    first.release()
    assert claims.try_claim(path) is None

    path.write_bytes(b"second-generation")
    os.utime(path, ns=(1_000_000_001, 1_000_000_001))
    second = claims.try_claim(path)
    assert second is not None
    second.release()


@pytest.mark.parametrize("width", [4, 5, 6, 7])
def test_decode_qr_symbols_removes_scanline_padding(monkeypatch, width):
    height = 3
    source = QImage(width, height, QImage.Format.Format_Grayscale8)
    expected = bytes(range(width * height))
    stride = source.bytesPerLine()
    pixels = memoryview(source.bits())
    assert not pixels.readonly
    pixels[:] = b"\xff" * len(pixels)
    for row in range(height):
        offset = row * stride
        pixels[offset:offset + width] = expected[row * width:(row + 1) * width]

    def decode(frame, symbols=None):
        assert frame == (expected, width, height)
        return [SimpleNamespace(data=b"packed")]

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", decode)
    assert screenshot_mod._decode_qr_symbols(source) == [b"packed"]


def test_decode_qr_symbols_surfaces_lazy_import_failure(
    monkeypatch: pytest.MonkeyPatch,
):
    screenshot_mod.pyzbar_decode = None
    screenshot_mod.ZBarSymbol = None
    original_import = __import__

    def fail_pyzbar_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "pyzbar.pyzbar":
            raise ImportError("zbar missing")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr("builtins.__import__", fail_pyzbar_import)

    with pytest.raises(screenshot_mod.QRDecoderUnavailable, match="zbar missing"):
        screenshot_mod._decode_qr_symbols(screenshot_canvas(1, 1))


def test_decode_result_marks_transient_zbar_failure_as_incomplete_scan(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    _write_blank_image(image_path)

    def fail_scan(_image, *, symbols=None):
        raise RuntimeError("temporary zbar failure")

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fail_scan)
    monkeypatch.setattr(screenshot_mod, "ZBarSymbol", None)

    result = screenshot_mod._decode_screenshot_result(image_path)

    assert result.snapshot is None
    assert not result.has_marker
    assert result.error_reason == "QR scan failed: temporary zbar failure"
    assert result.scan_incomplete is True


def test_iter_qr_batches_converts_oversized_header_to_scan_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_oversized.jpg"
    image_path.write_bytes(b"x")

    def bomb(_path: Path):
        raise OSError("Image size exceeds limit")

    monkeypatch.setattr(screenshot_mod, "_read_screenshot", bomb)

    with pytest.raises(
        screenshot_mod.QRScanFailed, match="could not read screenshot image"
    ):
        list(screenshot_mod._iter_qr_symbol_data_batches(image_path))


def test_cleanup_dry_run_reports_marker_files_without_deleting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    marker = tmp_path / "WoWScrnShot_0001.jpg"
    manual = tmp_path / "WoWScrnShot_0002.jpg"
    _write_blank_image(marker)
    _write_blank_image(manual)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)

    def fake_decode(path: Path) -> screenshot_mod.DecodeResult:
        if path == marker:
            return screenshot_mod.DecodeResult(None, True, "CRC mismatch")
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", fake_decode)

    summary = screenshot_mod.cleanup_appscout_screenshots(tmp_path, delete=False)

    assert summary.scanned == 2
    assert summary.markers_found == 1
    assert summary.deleted == 0
    assert summary.preserved == 2
    assert marker.exists()
    assert manual.exists()


def test_cleanup_delete_removes_marker_and_preserves_manual_screenshots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    marker = tmp_path / "WoWScrnShot_0001.jpg"
    manual = tmp_path / "WoWScrnShot_0002.jpg"
    _write_blank_image(marker)
    _write_blank_image(manual)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: screenshot_mod.DecodeResult(None, path == marker),
    )

    summary = screenshot_mod.cleanup_appscout_screenshots(tmp_path, delete=True)

    assert summary.markers_found == 1
    assert summary.deleted == 1
    assert summary.preserved == 1
    assert not marker.exists()
    assert manual.exists()


def test_cleanup_delete_removes_parse_failed_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    _write_blank_image(image_path)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True, "CRC mismatch"),
    )

    summary = screenshot_mod.cleanup_appscout_screenshots(tmp_path, delete=True)

    assert summary.markers_found == 1
    assert summary.deleted == 1
    assert summary.decode_errors == 0
    assert not image_path.exists()


def test_cleanup_delete_preserves_same_path_replacement_created_during_decode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"old-transport")
    os.utime(image_path, ns=(1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)

    def replace_during_decode(path: Path) -> screenshot_mod.DecodeResult:
        path.write_bytes(b"replacement-manual-screenshot")
        os.utime(path, ns=(2_000_000_000, 2_000_000_000))
        return screenshot_mod.DecodeResult(None, True, "old generation failed")

    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        replace_during_decode,
    )

    summary = screenshot_mod.cleanup_appscout_screenshots(tmp_path, delete=True)

    assert summary.markers_found == 1
    assert summary.deleted == 0
    assert summary.preserved == 1
    assert image_path.read_bytes() == b"replacement-manual-screenshot"


def test_cleanup_preserves_unreadable_file_when_ownership_not_proven(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    _write_blank_image(image_path)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)

    def raise_decode(_path: Path) -> screenshot_mod.DecodeResult:
        raise RuntimeError("decoder exploded")

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", raise_decode)

    summary = screenshot_mod.cleanup_appscout_screenshots(tmp_path, delete=True)

    assert summary.decode_errors == 1
    assert summary.deleted == 0
    assert summary.preserved == 1
    assert image_path.exists()


def test_cleanup_skips_unstable_candidate_without_decoding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    _write_blank_image(image_path)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: False)

    def fail_if_decoded(_path: Path) -> screenshot_mod.DecodeResult:
        raise AssertionError("unstable files must not be decoded or deleted")

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", fail_if_decoded)

    summary = screenshot_mod.cleanup_appscout_screenshots(tmp_path, delete=True)

    assert summary.unstable == 1
    assert summary.preserved == 1
    assert image_path.exists()


def test_cleanup_limit_scans_newest_candidates_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    older = tmp_path / "WoWScrnShot_0001.jpg"
    newer = tmp_path / "WoWScrnShot_0002.jpg"
    _write_blank_image(older)
    _write_blank_image(newer)
    os.utime(older, (100, 100))
    os.utime(newer, (200, 200))
    seen: list[str] = []
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)

    def fake_decode(path: Path) -> screenshot_mod.DecodeResult:
        seen.append(path.name)
        return screenshot_mod.DecodeResult(None, True)

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", fake_decode)

    summary = screenshot_mod.cleanup_appscout_screenshots(tmp_path, limit=1)

    assert seen == ["WoWScrnShot_0002.jpg"]
    assert summary.scanned == 1
    assert summary.limited is True


def test_screenshot_module_cli_preserves_legacy_single_file_decode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    _write_blank_image(image_path)
    snapshot = Snapshot(listing=None, version=None)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )

    assert screenshot_mod._main([str(image_path)]) == 0

    captured = capsys.readouterr()
    assert "DECODED OK:" in captured.out
    assert "applicants (0)" in captured.out


def test_screenshot_module_cli_cleanup_is_dry_run_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    _write_blank_image(image_path)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True),
    )

    assert screenshot_mod._main(["cleanup", str(tmp_path)]) == 0

    captured = capsys.readouterr()
    assert "dry run" in captured.out
    assert "--delete" in captured.out
    assert image_path.exists()


def test_screenshot_module_cli_with_explicit_argv_does_not_configure_root_logging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    _write_blank_image(image_path)
    snapshot = Snapshot(listing=None, version=None)
    calls: list[str] = []
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )
    monkeypatch.setattr(logging, "basicConfig", lambda **_kwargs: calls.append("basic"))

    assert screenshot_mod._main([str(image_path)]) == 0
    assert calls == []


def test_fragment_assembler_completes_out_of_order_exactly_once():
    inner = _large_v9_payload()
    fragments = [_parse_fragment(frame) for frame in _wrap_fragments(inner)]
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    completed = []

    for index in reversed(range(len(fragments))):
        path = Path(f"chunk-{index}.jpg")
        outcome = assembler.accept_fragment(
            _fragment_with_source(
                fragments[index],
                path=path,
                mtime_ns=100 + index,
            ),
            path,
        )
        if outcome.snapshot is not None:
            completed.append(outcome.snapshot)

    assert len(completed) == 1
    assert len(completed[0].applicants) == 24
    assert completed[0].source is not None
    assert completed[0].source.mtime_ns == 100 + len(fragments) - 1
    assert {item.path for item in outcome.retired_files} == {
        Path(f"chunk-{index}.jpg") for index in range(len(fragments))
    }

    repeated_path = Path("repeat.jpg")
    repeated = assembler.accept_fragment(
        _fragment_with_source(
            fragments[-1],
            path=repeated_path,
            mtime_ns=500,
        ),
        repeated_path,
    )
    assert repeated.snapshot is None
    assert [item.path for item in repeated.retired_files] == [repeated_path]


def test_fragment_assembler_identical_duplicate_is_idempotent():
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    first_path = Path("first.jpg")
    duplicate_path = Path("duplicate.jpg")

    first = assembler.accept_fragment(
        _fragment_with_source(fragments[0], path=first_path, mtime_ns=100),
        first_path,
    )
    duplicate = assembler.accept_fragment(
        _fragment_with_source(fragments[0], path=duplicate_path, mtime_ns=101),
        duplicate_path,
    )
    assert first.snapshot is None
    assert duplicate.snapshot is None
    assert duplicate.error_reason is None

    outcome = duplicate
    for index in range(1, len(fragments)):
        path = Path(f"rest-{index}.jpg")
        outcome = assembler.accept_fragment(
            _fragment_with_source(fragments[index], path=path, mtime_ns=101 + index),
            path,
        )
    assert outcome.snapshot is not None
    assert first_path in {item.path for item in outcome.retired_files}
    assert duplicate_path in {item.path for item in outcome.retired_files}


def test_fragment_assembler_conflicting_duplicate_poisons_generation():
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    first_path = Path("first.jpg")
    conflict_path = Path("conflict.jpg")
    assembler.accept_fragment(
        _fragment_with_source(fragments[0], path=first_path, mtime_ns=100),
        first_path,
    )
    conflicting = replace(
        fragments[0],
        chunk=bytes([fragments[0].chunk[0] ^ 0xFF]) + fragments[0].chunk[1:],
    )

    poisoned = assembler.accept_fragment(
        _fragment_with_source(conflicting, path=conflict_path, mtime_ns=101),
        conflict_path,
    )

    assert poisoned.snapshot is None
    assert poisoned.error_reason == "conflicting v10 chunk 0 for one generation"
    assert {item.path for item in poisoned.retired_files} == {
        first_path,
        conflict_path,
    }
    late_path = Path("late.jpg")
    late = assembler.accept_fragment(
        _fragment_with_source(fragments[1], path=late_path, mtime_ns=102),
        late_path,
    )
    assert late.snapshot is None
    assert [item.path for item in late.retired_files] == [late_path]


@pytest.mark.parametrize("nested", [False, True], ids=["inner-crc", "nested-v10"])
def test_fragment_assembler_rejects_invalid_completed_inner_payload(nested: bool):
    logical = _large_v9_payload()
    if nested:
        logical = _wrap_fragments(logical)[0]
        frames = _wrap_fragments(logical, stream_id=18, generation=24)
    else:
        frames = _wrap_fragments(logical)
    fragments = [_parse_fragment(frame) for frame in frames]
    if not nested:
        fragments[-1] = replace(
            fragments[-1],
            chunk=fragments[-1].chunk[:-5]
            + bytes([fragments[-1].chunk[-5] ^ 0xFF])
            + fragments[-1].chunk[-4:],
        )
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    outcome = None
    for index, fragment in enumerate(fragments):
        path = Path(f"invalid-{index}.jpg")
        outcome = assembler.accept_fragment(
            _fragment_with_source(fragment, path=path, mtime_ns=100 + index),
            path,
        )

    assert outcome is not None
    assert outcome.snapshot is None
    assert outcome.error_reason == (
        "nested v10 fragment payload is not allowed"
        if nested
        else "assembled v10 inner CRC mismatch"
    )


def test_fragment_assembler_matches_metadata_crc_to_inner_v9_trailer():
    fragments = [
        replace(_parse_fragment(frame), inner_crc32=0x01020304)
        for frame in _wrap_fragments(_large_v9_payload())
    ]
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    outcome = None
    for index, fragment in enumerate(fragments):
        path = Path(f"wrong-trailer-{index}.jpg")
        outcome = assembler.accept_fragment(
            _fragment_with_source(fragment, path=path, mtime_ns=100 + index),
            path,
        )

    assert outcome is not None
    assert outcome.snapshot is None
    assert outcome.error_reason == "assembled v10 inner CRC trailer mismatch"


def test_fragment_assembler_accepts_flagged_inner_v11_payload():
    v9 = _large_v9_payload()
    inner = _wrap_payload(v9[9:-4], wire_ver=0x0B, flags=0x08)
    fragments = [_parse_fragment(frame) for frame in _wrap_fragments(inner)]
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    outcome = None

    for index, fragment in enumerate(fragments):
        path = Path(f"v11-{index}.jpg")
        outcome = assembler.accept_fragment(
            _fragment_with_source(fragment, path=path, mtime_ns=100 + index),
            path,
        )

    assert outcome is not None
    assert outcome.error_reason is None
    assert outcome.snapshot is not None
    assert outcome.snapshot.applicants_unavailable
    assert outcome.snapshot.applicants == []


def test_fragment_assembler_newer_generation_supersedes_incomplete_old():
    inner = _large_v9_payload()
    old = [_parse_fragment(frame) for frame in _wrap_fragments(inner, generation=10)]
    new = [_parse_fragment(frame) for frame in _wrap_fragments(inner, generation=11)]
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    old_path = Path("old-0.jpg")
    assembler.accept_fragment(
        _fragment_with_source(old[0], path=old_path, mtime_ns=100),
        old_path,
    )

    new_path = Path("new-0.jpg")
    superseding = assembler.accept_fragment(
        _fragment_with_source(new[0], path=new_path, mtime_ns=101),
        new_path,
    )
    assert [item.path for item in superseding.retired_files] == [old_path]

    stale_path = Path("old-1.jpg")
    stale = assembler.accept_fragment(
        _fragment_with_source(old[1], path=stale_path, mtime_ns=102),
        stale_path,
    )
    assert stale.snapshot is None
    assert [item.path for item in stale.retired_files] == [stale_path]

    outcome = superseding
    for index in range(1, len(new)):
        path = Path(f"new-{index}.jpg")
        outcome = assembler.accept_fragment(
            _fragment_with_source(new[index], path=path, mtime_ns=103 + index),
            path,
        )
    assert outcome.snapshot is not None


def _record_watcher_delivery(watcher: ScreenshotWatcher):
    from applicant_scout import __main__ as main_mod

    applied: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    scheduled: list[Callable[[], None]] = []
    signal_gate = main_mod._WatcherSignalGate()
    machine = Mock(spec_set=main_mod.StateMachine)
    machine.apply_snapshot.side_effect = applied.append
    main_mod._connect_screenshot_watcher(
        watcher,
        machine,
        Mock(spec_set=main_mod.OverlayWindow),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=signal_gate,
        source_gate=main_mod._SnapshotSourceGate(),
        generation=0,
        scheduler=scheduled.append,
    )
    return applied, failures, scheduled, signal_gate


@pytest.mark.parametrize("second_mtime", [900, 1000], ids=["clock-rewind", "equal-mtime"])
@pytest.mark.parametrize("first_complete", [True, False], ids=["complete-stream", "partial-stream"])
@pytest.mark.usefixtures("qapp")
def test_same_stream_newer_fragment_generation_reaches_the_gui(
    tmp_path: Path, second_mtime: int, first_complete: bool,
):
    watcher = ScreenshotWatcher(tmp_path)
    applied, failures, scheduled, _ = _record_watcher_delivery(watcher)
    watcher.decodeFailed.emit(
        "old-error.jpg", "old decoder error",
        screenshot_mod.SnapshotSource(950, "old-error.jpg", 10),
    )
    try:
        if not first_complete:
            whole = Snapshot(
                None, None,
                source=screenshot_mod.SnapshotSource(1000, "whole.jpg", 10),
            )
            assert watcher._accept_snapshot_for_publication(whole)[0].accepted
            scheduled.pop(0)()
        for generation, mtime, rows, prefix in (
            (10, 1000 if first_complete else 1100, 24, "z-old"),
            (11, second_mtime, 25, "a-new"),
        ):
            frames = _wrap_fragments(_large_v9_payload(rows), generation=generation)
            complete = generation == 11 or first_complete
            if not complete:
                frames = frames[:1]
            for index, raw in enumerate(frames):
                path = tmp_path / f"{prefix}-{index}.jpg"
                fragment = _fragment_with_source(
                    _parse_fragment(raw), path=path, mtime_ns=mtime + index,
                )
                outcome, alive = watcher._accept_fragment_for_publication(fragment, path)
                assert alive
            assert outcome.accepted and (outcome.snapshot is not None) == complete
        if not first_complete:
            watcher.decodeFailed.emit(
                "between.jpg", "older than the stream ingress",
                screenshot_mod.SnapshotSource(1050, "between.jpg", 10),
            )
        while scheduled:
            scheduled.pop(0)()
        assert len(applied[-1].applicants) == 25
        assert failures == []
        if not first_complete:
            assert applied[-1].source is not None
            assert applied[-1].source.mtime_ns < 1100
            # A whole frame or fault between the old GUI stamp and the proven
            # stream ingress must remain stale after the clock moved backwards.
            stale_whole = Snapshot(
                None, None,
                source=screenshot_mod.SnapshotSource(1050, "stale-whole.jpg", 10),
            )
            watcher.snapshotReceived.emit(stale_whole)
            assert not scheduled
    finally:
        watcher.request_stop()


@pytest.mark.parametrize(
    ("scenario", "expected_failures"),
    [
        ("forward", 1),
        ("rewind", 1),
        ("rewind-with-pending-apply", 1),
        ("newer-whole", 0),
        ("newer-fragment", 0),
        ("newer-decode-failure", 1),
        ("older-decode-failure", 1),
        ("newer-decode-failure-first", 1),
        ("newer-decode-failure-already-reported", 1),
        ("older-decode-failure-first", 1),
        ("older-decode-failure-after-report", 1),
        ("newer-decode-failure-after-report", 2),
        ("snapshot-clears-earlier-failure", 2),
        ("superseded-timeout", 0),
        ("replaced-watcher", 0),
    ],
)
@pytest.mark.usefixtures("qapp")
def test_watcher_reports_only_current_fragment_timeout_to_gui(
    tmp_path: Path, scenario: str, expected_failures: int,
):
    clock = _FakeClock()
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path, fragment_clock=clock, fragment_timer_factory=timers,
    )
    applied, failures, scheduled, signal_gate = _record_watcher_delivery(watcher)

    def submit_fragments(generation: int, mtime: int, *, complete: bool) -> None:
        frames = _wrap_fragments(_large_v9_payload(24), generation=generation)
        if not complete:
            frames = frames[:1]
        for index, frame in enumerate(frames):
            path = tmp_path / f"g{generation}-{index}.jpg"
            fragment = _fragment_with_source(
                _parse_fragment(frame), path=path, mtime_ns=mtime + index,
            )
            outcome, alive = watcher._accept_fragment_for_publication(fragment, path)
            assert outcome.accepted and alive
        assert (outcome.snapshot is not None) == complete

    def flush() -> None:
        while scheduled:
            scheduled.pop(0)()

    def submit_decode_failure(mtime: int) -> None:
        watcher.decodeFailed.emit(
            "decode-error.jpg", "CRC mismatch",
            screenshot_mod.SnapshotSource(mtime, "decode-error.jpg", 10),
        )

    def submit_whole(mtime: int = 1300) -> None:
        whole = Snapshot(
            None, None, source=screenshot_mod.SnapshotSource(mtime, "whole.jpg", 10),
        )
        assert watcher._accept_snapshot_for_publication(whole)[0].accepted

    try:
        submit_fragments(10, 1100, complete=True)
        if scenario != "rewind-with-pending-apply":
            flush()

        incomplete_mtime = (
            1200 if scenario == "forward" or scenario.startswith("older-decode-failure")
            else 900
        )
        incomplete_generation = 11
        if scenario == "snapshot-clears-earlier-failure":
            submit_decode_failure(1400)
            flush()
            submit_whole(1600)
            submit_fragments(11, 1700, complete=False)
            incomplete_generation = 12
        submit_fragments(incomplete_generation, incomplete_mtime, complete=False)
        timer = timers.timers[-1]
        if scenario == "superseded-timeout":
            submit_whole()
        elif scenario in {"newer-decode-failure-first", "newer-decode-failure-already-reported"}:
            submit_decode_failure(1400)
            if scenario == "newer-decode-failure-already-reported":
                flush()
        elif scenario == "older-decode-failure-first":
            submit_decode_failure(1150)

        clock.advance(screenshot_mod.APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS + 0.1)
        timer.fire()

        if scenario == "newer-whole":
            submit_whole()
        elif scenario == "newer-fragment":
            submit_fragments(12, 850, complete=True)
        elif scenario == "replaced-watcher":
            signal_gate.commit(signal_gate.prepare_next())
        elif scenario == "newer-decode-failure":
            submit_decode_failure(1400)
        elif scenario == "older-decode-failure":
            submit_decode_failure(1150)
        elif scenario.endswith("after-report"):
            flush()
            submit_decode_failure(1400 if scenario.startswith("newer") else 1150)

        watcher.decodeFailed.emit(
            "old.jpg", "stale decoder error",
            screenshot_mod.SnapshotSource(1000, "old.jpg", 10),
        )
        flush()

        assert applied
        assert len(failures) == expected_failures
        timeout = (
            str(tmp_path / f"g{incomplete_generation}-0.jpg"),
            "v10 fragment assembly timed out",
        )
        decode_failure = ("decode-error.jpg", "CRC mismatch")
        if scenario == "newer-decode-failure-after-report":
            assert failures == [timeout, decode_failure]
        elif scenario == "snapshot-clears-earlier-failure":
            assert failures == [decode_failure, timeout]
            assert applied[-1].fragment_identity is None
        elif scenario.startswith("newer-decode-failure"):
            assert failures == [decode_failure]
        elif expected_failures:
            assert failures == [timeout]
            assert applied[-1].fragment_identity is not None
            assert applied[-1].fragment_identity[1] == 10
        elif scenario in {"newer-whole", "superseded-timeout"}:
            assert applied[-1].fragment_identity is None
        elif scenario == "newer-fragment":
            assert applied[-1].fragment_identity is not None
            assert applied[-1].fragment_identity[1] == 12
    finally:
        watcher.request_stop()


def test_fragment_assembler_terminal_barrier_blocks_older_late_chunks():
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    first_path = Path("fragment.jpg")
    assembler.accept_fragment(
        _fragment_with_source(fragments[0], path=first_path, mtime_ns=200),
        first_path,
    )
    older_terminal = Snapshot(
        listing=None,
        version=None,
        terminal_clear=True,
        source=screenshot_mod.SnapshotSource(150, "old-clear.jpg", 10),
    )
    assert assembler.accept_snapshot(older_terminal).accepted is False

    terminal = replace(
        older_terminal,
        source=screenshot_mod.SnapshotSource(250, "new-clear.jpg", 10),
    )
    barrier = assembler.accept_snapshot(terminal)
    assert barrier.accepted is True
    assert barrier.snapshot is terminal
    assert [item.path for item in barrier.retired_files] == [first_path]

    late_path = Path("late-fragment.jpg")
    late = assembler.accept_fragment(
        _fragment_with_source(fragments[1], path=late_path, mtime_ns=300),
        late_path,
    )
    assert late.snapshot is None
    assert [item.path for item in late.retired_files] == [late_path]


def test_fragment_assembler_timeout_allows_same_generation_repeat_to_rebuild():
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    assembler = screenshot_mod._SnapshotFragmentAssembler(ttl_seconds=5)
    first_path = Path("first.jpg")
    first = _fragment_with_source(fragments[0], path=first_path, mtime_ns=100)
    assembler.accept_fragment(first, first_path, now=0)

    repeated = assembler.accept_fragment(first, first_path, now=6)
    assert repeated.snapshot is None
    assert repeated.retired_files == ()

    outcome = repeated
    for index in range(1, len(fragments)):
        path = Path(f"chunk-{index}.jpg")
        outcome = assembler.accept_fragment(
            _fragment_with_source(fragments[index], path=path, mtime_ns=100 + index),
            path,
            now=6 + index,
        )
    assert outcome.snapshot is not None


def test_watcher_start_cleans_observer_when_observer_start_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeObserver:
        def __init__(self) -> None:
            self.scheduled: list[tuple[object, str, bool]] = []
            self.stopped = False
            self.joined: list[float | None] = []
            self.alive = False

        def schedule(self, handler: object, path: str, *, recursive: bool) -> None:
            self.scheduled.append((handler, path, recursive))

        def start(self) -> None:
            self.alive = True
            raise RuntimeError("observer start failed")

        def stop(self) -> None:
            self.stopped = True
            self.alive = False

        def join(self, timeout: float | None = None) -> None:
            self.joined.append(timeout)

        def is_alive(self) -> bool:
            return self.alive

    observer = FakeObserver()
    def make_observer(**kwargs):
        assert kwargs == ({"timeout": 0.02} if screenshot_mod.sys.platform == "win32" else {})
        return observer

    monkeypatch.setattr(screenshot_mod, "Observer", make_observer)
    watcher = ScreenshotWatcher(tmp_path)

    with pytest.raises(RuntimeError, match="observer start failed"):
        watcher.start()

    assert observer.scheduled
    assert observer.stopped
    assert observer.joined == [2]
    assert watcher._observer is None


def test_watcher_start_cleans_observer_when_backlog_thread_start_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FakeObserver:
        def __init__(self) -> None:
            self.stopped = False
            self.joined: list[float | None] = []
            self.alive = False

        def schedule(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            self.alive = True

        def stop(self) -> None:
            self.stopped = True
            self.alive = False

        def join(self, timeout: float | None = None) -> None:
            self.joined.append(timeout)

        def is_alive(self) -> bool:
            return self.alive

    class FailingThread:
        def __init__(self, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("thread start failed")

    observer = FakeObserver()
    monkeypatch.setattr(screenshot_mod, "Observer", lambda **_kwargs: observer)
    monkeypatch.setattr(screenshot_mod.threading, "Thread", FailingThread)
    watcher = ScreenshotWatcher(tmp_path)

    with pytest.raises(RuntimeError, match="thread start failed"):
        watcher.start()

    assert observer.stopped
    assert observer.joined == [2]
    assert watcher._observer is None
    assert watcher._backlog_thread is None


def test_watcher_replays_precommit_move_outside_backlog_apply_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_moved.jpg"
    image_path.write_bytes(b"fixture")
    os.utime(image_path, (1, 1))
    watcher = ScreenshotWatcher(tmp_path, cache_dir=tmp_path / "cache")
    ready = threading.Event()
    watcher._startup_ingestion_ready = ready
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(Snapshot(None, None), True),
    )

    watcher._on_new_file(image_path)
    assert image_path.exists()
    assert not snapshots
    ready.set()
    watcher._run_backlog_scans()

    assert len(snapshots) == 1
    assert not image_path.exists()


@pytest.mark.parametrize("stop_before_commit", [False, True])
def test_watcher_bounds_and_deduplicates_precommit_notifications(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stop_before_commit: bool,
):
    watcher = ScreenshotWatcher(tmp_path, cache_dir=tmp_path / "cache")
    ready = threading.Event()
    watcher._startup_ingestion_ready = ready
    processed: list[Path] = []
    monkeypatch.setattr(screenshot_mod, "_STARTUP_FILE_EVENT_LIMIT", 2)
    monkeypatch.setattr(watcher, "_on_new_file_guarded", processed.append)
    first, second, third = (tmp_path / f"WoWScrnShot_{i}.jpg" for i in range(3))
    for path in (first, second, first, third):
        watcher._on_new_file(path)
    assert not processed

    if stop_before_commit:
        watcher.request_stop()
    else:
        ready.set()
    assert ready.is_set()
    watcher._run_backlog_scans()

    assert processed == ([] if stop_before_commit else [first, third])


def test_watcher_stop_suppresses_direct_file_signals(monkeypatch, tmp_path: Path):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"x")
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None), True
        ),
    )

    watcher.stop()
    watcher._on_new_file(image_path)

    assert snapshots == []
    assert failures == []
    assert image_path.exists()


def test_watcher_callback_exception_is_contained(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    watcher = ScreenshotWatcher(tmp_path)
    calls = 0

    def fail_once(_path: Path) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("decode callback exploded")

    monkeypatch.setattr(watcher, "_on_new_file_guarded", fail_once)
    caplog.set_level(logging.WARNING, logger="applicant_scout.screenshot")

    watcher._on_new_file(tmp_path / "WoWScrnShot_0001.jpg")

    assert calls == 1
    assert "screenshot observer callback failed" in caplog.text
    assert "watcher remains active" in caplog.text


@pytest.mark.parametrize("failed_component", ["dispatcher", "native_reader", "stopped_reader"])
def test_watcher_supervisor_restarts_failed_observer_and_rescans_backlog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failed_component: str,
):
    class FakeObserver:
        def __init__(self, *, alive: bool) -> None:
            self.alive = alive
            self.scheduled = 0
            self.stopped = 0

        def schedule(self, *_args, **_kwargs) -> None:
            self.scheduled += 1

        def start(self) -> None:
            self.alive = True

        def stop(self) -> None:
            self.stopped += 1
            self.alive = False

        def join(self, timeout: float | None = None) -> None:
            del timeout

        def is_alive(self) -> bool:
            return self.alive

    if failed_component != "dispatcher":
        class FakeWindowsObserver(FakeObserver):
            emitters = (
                SimpleNamespace(
                    is_alive=lambda: True,
                    _reader=SimpleNamespace(
                        _reader_thread=(
                            None if failed_component == "stopped_reader"
                            else SimpleNamespace(is_alive=lambda: False)
                        ),
                    ),
                ),
            )

        dead = FakeWindowsObserver(alive=True)
    else:
        dead = FakeObserver(alive=False)
    replacement = FakeObserver(alive=False)
    watcher = ScreenshotWatcher(tmp_path)
    watcher._stopped.clear()
    watcher._observer = dead
    backlog_scans = threading.Event()
    monkeypatch.setattr(screenshot_mod, "Observer", lambda **_kwargs: replacement)
    monkeypatch.setattr(watcher, "_scan_recent_backlog", backlog_scans.set)

    assert watcher.ensure_running() is True
    assert replacement.scheduled == 1
    assert replacement.is_alive()
    assert watcher._observer_restart_count == 1
    assert backlog_scans.wait(timeout=1)

    watcher.stop()
    assert watcher.ensure_running() is False


def test_watcher_rescans_recent_screenshots_when_watchdog_reports_events_lost(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    handlers: list[_Handler] = []
    observer = SimpleNamespace(
        schedule=lambda handler, *_args, **_kwargs: handlers.append(handler),
        start=lambda: None,
        is_alive=lambda: True,
        stop=lambda: None,
        join=lambda **_kwargs: None,
    )
    monkeypatch.setattr(screenshot_mod, "Observer", lambda **_kwargs: observer)
    monkeypatch.setattr(
        screenshot_mod, "_decode_qr_symbols", lambda _img: [_load_lua_golden_payload()]
    )
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append, Qt.ConnectionType.DirectConnection)

    try:
        with watcher._observer_lock:
            watcher.start()
            startup_scan = watcher._backlog_thread
        assert startup_scan is not None
        startup_scan.join(timeout=3)
        assert not startup_scan.is_alive()

        path = tmp_path / "WoWScrnShot_0001.jpg"
        _write_blank_image(path)
        assert snapshots == []
        assert path.exists()

        # Watchdog 6 lacks EventsLostEvent, but uses the same event dispatch.
        event_class = getattr(watchdog_events, "EventsLostEvent", None)
        if event_class is None:
            lost = watchdog_events.DirModifiedEvent(str(tmp_path))
            lost.event_type = "events_lost"
        else:
            lost = event_class(str(tmp_path), is_directory=True)
        with watcher._observer_lock:
            handlers[0].dispatch(lost)
            recovery_scan = watcher._backlog_thread
        assert recovery_scan is not None
        recovery_scan.join(timeout=3)
        assert not recovery_scan.is_alive()
        assert watcher._observer is observer
        assert len(snapshots) == 1
        assert snapshots[0].source is not None
        assert snapshots[0].source.file_id == str(path)
        assert not path.exists()

        watcher.request_stop()
        handlers[0].dispatch(lost)
        assert watcher._backlog_thread is None
    finally:
        watcher.stop()


def test_watcher_restart_allows_inflight_dispatch_to_finish(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    watcher = ScreenshotWatcher(tmp_path)
    dispatcher_lock = threading.Lock()
    dispatch_ready = threading.Event()
    restart_stopping = threading.Event()
    stop_completed = threading.Event()

    class FailedObserver:
        emitters = (SimpleNamespace(is_alive=lambda: False),)

        def is_alive(self) -> bool:
            return True

        def stop(self) -> None:
            # Watchdog stops by taking the same lock it holds while dispatching.
            restart_stopping.set()
            if dispatcher_lock.acquire(timeout=1.0):
                dispatcher_lock.release()
                stop_completed.set()

        def join(self, timeout: float | None = None) -> None:
            dispatcher.join(timeout=timeout)

    def finish_dispatch() -> None:
        with dispatcher_lock:
            dispatch_ready.set()
            if restart_stopping.wait(timeout=2.0):
                watcher._request_backlog_rescan_after_deferred_resolution()

    watcher._observer = FailedObserver()
    monkeypatch.setattr(watcher, "_start_observer_locked", lambda: None)
    dispatcher = threading.Thread(target=finish_dispatch, daemon=True)
    dispatcher.start()
    try:
        assert dispatch_ready.wait(timeout=2.0)
        assert watcher.ensure_running()
        assert stop_completed.is_set()
    finally:
        dispatcher.join(timeout=2.0)
        watcher.stop()


def test_shutdown_cancels_an_observer_restart_while_teardown_is_in_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    watcher = ScreenshotWatcher(tmp_path)
    stop_started = threading.Event()
    finish_stop = threading.Event()
    replacements: list[bool] = []
    results: list[bool] = []

    class FailedObserver:
        def is_alive(self) -> bool:
            return False

        def stop(self) -> None:
            stop_started.set()
            finish_stop.wait(timeout=2.0)

    watcher._observer = FailedObserver()
    monkeypatch.setattr(watcher, "_start_observer_locked", lambda: replacements.append(True))
    restart = threading.Thread(target=lambda: results.append(watcher.ensure_running()), daemon=True)
    restart.start()
    try:
        assert stop_started.wait(timeout=2.0)
        assert not watcher.ensure_running()
        watcher.request_stop()
    finally:
        finish_stop.set()
        restart.join(timeout=2.0)
        watcher.stop()

    assert results == [False]
    assert not replacements


def test_watcher_coalesces_backlog_rescan_requests_into_one_worker(tmp_path: Path):
    watcher = ScreenshotWatcher(tmp_path)
    first_scan_entered = threading.Event()
    allow_first_scan_to_finish = threading.Event()
    scans_finished = threading.Event()
    state_lock = threading.Lock()
    calls = 0
    concurrent = 0
    max_concurrent = 0

    def scan() -> None:
        nonlocal calls, concurrent, max_concurrent
        with state_lock:
            calls += 1
            call_number = calls
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
        try:
            if call_number == 1:
                first_scan_entered.set()
                assert allow_first_scan_to_finish.wait(timeout=2)
            else:
                scans_finished.set()
        finally:
            with state_lock:
                concurrent -= 1

    watcher._scan_recent_backlog = scan  # type: ignore[method-assign]
    with watcher._observer_lock:
        watcher._request_backlog_scan_locked()
        worker = watcher._backlog_thread
    assert worker is not None
    assert first_scan_entered.wait(timeout=2)

    with watcher._observer_lock:
        watcher._request_backlog_scan_locked()
        assert watcher._backlog_thread is worker
    allow_first_scan_to_finish.set()

    assert scans_finished.wait(timeout=2)
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert calls == 2
    assert max_concurrent == 1
    assert watcher._backlog_thread is None


def test_watcher_retries_backlog_scan_after_unexpected_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    watcher = ScreenshotWatcher(tmp_path)
    calls = 0

    def scan() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary backlog failure")

    monkeypatch.setattr(
        screenshot_mod,
        "_BACKLOG_SCAN_RETRY_INITIAL_SECONDS",
        0.001,
    )
    watcher._scan_recent_backlog = scan  # type: ignore[method-assign]
    with watcher._observer_lock:
        watcher._request_backlog_scan_locked()
        worker = watcher._backlog_thread

    assert worker is not None
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert calls == 2
    assert watcher._backlog_thread is None


def test_watcher_stop_cancels_backlog_failure_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    watcher = ScreenshotWatcher(tmp_path)
    first_failure = threading.Event()
    calls = 0

    def scan() -> None:
        nonlocal calls
        calls += 1
        first_failure.set()
        raise RuntimeError("persistent backlog failure")

    monkeypatch.setattr(
        screenshot_mod,
        "_BACKLOG_SCAN_RETRY_INITIAL_SECONDS",
        60.0,
    )
    watcher._scan_recent_backlog = scan  # type: ignore[method-assign]
    with watcher._observer_lock:
        watcher._request_backlog_scan_locked()
        worker = watcher._backlog_thread

    assert worker is not None
    assert first_failure.wait(timeout=2)
    watcher.request_stop()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert calls == 1
    assert watcher._backlog_thread is None


def test_watcher_stop_discards_queued_backlog_rescan(tmp_path: Path):
    watcher = ScreenshotWatcher(tmp_path)
    first_scan_entered = threading.Event()
    allow_first_scan_to_finish = threading.Event()
    calls = 0

    def scan() -> None:
        nonlocal calls
        calls += 1
        first_scan_entered.set()
        assert allow_first_scan_to_finish.wait(timeout=2)

    watcher._scan_recent_backlog = scan  # type: ignore[method-assign]
    with watcher._observer_lock:
        watcher._request_backlog_scan_locked()
        worker = watcher._backlog_thread
    assert worker is not None
    assert first_scan_entered.wait(timeout=2)
    with watcher._observer_lock:
        watcher._request_backlog_scan_locked()

    watcher.request_stop()
    allow_first_scan_to_finish.set()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert calls == 1
    assert watcher._backlog_thread is None


def test_watcher_emits_decode_failed_for_marker_parse_failure(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"x")
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[str, str]] = []
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True),
    )

    watcher._on_new_file(image_path)

    assert failures == [(str(image_path), "parse failed")]
    assert not image_path.exists()


def test_watcher_retries_transient_scan_failure_without_new_filesystem_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_transient.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    results = iter(
        [
            screenshot_mod.DecodeResult(None, False, "transient scan failure"),
            screenshot_mod.DecodeResult(
                Snapshot(listing=None, version=None),
                True,
            ),
        ]
    )
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: next(results),
    )

    watcher._on_new_file(image_path)

    assert len(snapshots) == 1
    source = snapshots[0].source
    assert source is not None
    assert source.stable_wait is not None and source.stable_wait >= 0
    assert source.decode_elapsed is not None and source.decode_elapsed >= 0
    assert failures == []
    assert not image_path.exists()


def test_watcher_retries_unexpected_initial_decode_exception(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_decode_exception.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    decode_calls = 0

    def decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal decode_calls
        decode_calls += 1
        if decode_calls == 1:
            raise RuntimeError("temporary native decoder failure")
        return screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None),
            True,
        )

    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)

    assert decode_calls == 2
    assert len(snapshots) == 1
    assert failures == []
    assert not image_path.exists()


def test_watcher_does_not_report_stale_transient_failure_after_retry_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_mixed_failure.jpg"
    image_path.write_bytes(b"manual-or-transport")
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        generation_retry_timer_factory=timers,
    )
    failures: list[tuple[str, str]] = []
    results: Iterator[screenshot_mod.DecodeResult | BaseException] = iter(
        (
            screenshot_mod.DecodeResult(None, False, "transient scan failure"),
            RuntimeError("native retry failure"),
            RuntimeError("native retry failure"),
            RuntimeError("final native retry failure"),
            RuntimeError("final native retry failure"),
            RuntimeError("final native retry failure"),
        )
    )

    def decode(_path: Path) -> screenshot_mod.DecodeResult:
        result = next(results)
        if isinstance(result, BaseException):
            raise result
        return result

    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)

    assert failures == []
    assert image_path.exists()
    assert len(timers.timers) == 1

    timers.timers[0].fire()

    assert failures == []
    assert image_path.exists()
    assert len(timers.timers) == 1


def test_watcher_recovers_from_incomplete_scan_without_new_filesystem_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_delayed_recovery.jpg"
    _write_blank_image(image_path)
    payload = _wrap_payload(_build_body([]))
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        generation_retry_timer_factory=timers,
    )
    snapshots: list[Snapshot] = []
    decode_calls = 0

    def decode(_image, *, symbols=None):
        nonlocal decode_calls
        decode_calls += 1
        if decode_calls <= 3:
            raise RuntimeError("temporary native decoder failure")
        return [SimpleNamespace(data=payload)]

    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", decode)
    monkeypatch.setattr(screenshot_mod, "ZBarSymbol", None)

    watcher._on_new_file(image_path)

    assert decode_calls == 3
    assert snapshots == []
    assert image_path.exists()
    assert len(timers.timers) == 1
    assert timers.timers[0].delay == pytest.approx(
        screenshot_mod._INCOMPLETE_SCAN_RETRY_DELAY_SECONDS
    )

    timers.timers[0].fire()

    assert decode_calls == 4
    assert len(snapshots) == 1
    assert not image_path.exists()


def test_watcher_stop_cancels_incomplete_scan_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_cancel_delayed_scan.jpg"
    image_path.write_bytes(b"transport")
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        generation_retry_timer_factory=timers,
    )
    decode_calls = 0

    def decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal decode_calls
        decode_calls += 1
        raise RuntimeError("native decoder failure")

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)
    watcher.request_stop()
    timers.timers[0].fire()

    assert decode_calls == 3
    assert timers.timers[0].cancelled is True
    assert image_path.exists()


def test_watcher_stop_during_stable_wait_skips_native_decode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_stop_during_stable_wait.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    decode_calls = 0

    def stop_during_wait(_path: Path) -> bool:
        watcher.request_stop()
        return True

    def decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal decode_calls
        decode_calls += 1
        return screenshot_mod.DecodeResult(Snapshot(listing=None, version=None), True)

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", stop_during_wait)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)

    assert decode_calls == 0
    assert image_path.exists()


def test_watcher_transient_retry_follows_same_path_replacement_generation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_replaced.jpg"
    image_path.write_bytes(b"old")
    os.utime(image_path, ns=(1_000_000_000, 1_000_000_000))
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    decode_calls = 0

    def decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal decode_calls
        decode_calls += 1
        if decode_calls == 1:
            return screenshot_mod.DecodeResult(None, False, "transient scan failure")
        return screenshot_mod.DecodeResult(Snapshot(listing=None, version=None), True)

    def replace_during_retry(_delay: float) -> bool:
        image_path.write_bytes(b"replacement-generation")
        os.utime(image_path, ns=(1_000_000_001, 1_000_000_001))
        return False

    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)
    monkeypatch.setattr(watcher._stopped, "wait", replace_during_retry)

    watcher._on_new_file(image_path)

    assert decode_calls == 2
    assert len(snapshots) == 1
    assert snapshots[0].source is not None
    assert snapshots[0].source.size == len(b"replacement-generation")
    assert not image_path.exists()


def test_watcher_reports_transient_scan_failure_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_failed.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[str, str]] = []
    decode_calls = 0

    def fail_decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal decode_calls
        decode_calls += 1
        return screenshot_mod.DecodeResult(None, False, "transient scan failure")

    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", fail_decode)

    watcher._on_new_file(image_path)

    assert decode_calls == 3
    assert failures == [(str(image_path), "transient scan failure")]
    assert image_path.exists()


def test_watcher_stop_cancels_transient_scan_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_stopped.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[str, str]] = []
    decode_calls = 0

    def fail_decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal decode_calls
        decode_calls += 1
        return screenshot_mod.DecodeResult(None, False, "transient scan failure")

    def stop_during_retry(_delay: float) -> bool:
        watcher.request_stop()
        return True

    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", fail_decode)
    monkeypatch.setattr(watcher._stopped, "wait", stop_during_retry)

    watcher._on_new_file(image_path)

    assert decode_calls == 1
    assert failures == []
    assert image_path.exists()


def test_watcher_retains_incomplete_fragments_and_emits_one_complete_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    paths = [
        tmp_path / f"WoWScrnShot_{index:04d}.jpg" for index in range(len(fragments))
    ]
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    by_path = {
        path: screenshot_mod.DecodeResult(None, True, fragment=fragment)
        for path, fragment in zip(paths, fragments, strict=True)
    }
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: by_path[path],
    )

    for path in paths[:-1]:
        path.write_bytes(b"x")
        watcher._on_new_file(path)
        assert path.exists()
        assert snapshots == []
        assert failures == []

    paths[-1].write_bytes(b"x")
    watcher._on_new_file(paths[-1])

    assert len(snapshots) == 1
    assert len(snapshots[0].applicants) == 24
    assert failures == []
    assert not any(path.exists() for path in paths)


def test_watcher_expires_incomplete_fragment_without_another_screenshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragment = _parse_fragment(_wrap_fragments(_large_v9_payload())[0])
    path = tmp_path / "WoWScrnShot_incomplete.jpg"
    path.write_bytes(b"fragment")
    clock = _FakeClock()
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        fragment_clock=clock,
        fragment_timer_factory=timers,
    )
    failures: list[tuple[str, str, SnapshotSource | None]] = []
    snapshots: list[Snapshot] = []
    watcher.decodeFailed.connect(
        lambda failed_path, reason, source: failures.append(
            (failed_path, reason, source)
        )
    )
    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True, fragment=fragment),
    )

    watcher._on_new_file(path)

    assert path.exists()
    assert len(timers.timers) == 1
    assert timers.timers[0].started is True
    assert timers.timers[0].delay == pytest.approx(
        screenshot_mod.APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS
    )

    clock.advance(screenshot_mod.APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS + 0.1)
    timers.timers[0].fire()
    timers.timers[0].fire()

    assert snapshots == []
    assert [(failed_path, reason) for failed_path, reason, _source in failures] == [
        (str(path), "v10 fragment assembly timed out")
    ]
    assert failures[0][2] is not None
    assert not path.exists()


def test_watcher_stop_cancels_fragment_expiry_and_preserves_pending_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragment = _parse_fragment(_wrap_fragments(_large_v9_payload())[0])
    path = tmp_path / "WoWScrnShot_pending-on-stop.jpg"
    path.write_bytes(b"fragment")
    clock = _FakeClock()
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        fragment_clock=clock,
        fragment_timer_factory=timers,
    )
    failures: list[tuple[str, str]] = []
    watcher.decodeFailed.connect(
        lambda failed_path, reason: failures.append((failed_path, reason))
    )
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True, fragment=fragment),
    )

    watcher._on_new_file(path)
    watcher.stop()
    clock.advance(screenshot_mod.APS1_FRAGMENT_ASSEMBLY_TTL_SECONDS + 1)
    timers.timers[0].fire()

    assert timers.timers[0].cancelled is True
    assert failures == []
    assert path.exists()


def test_watcher_stop_during_fragment_completion_preserves_all_chunk_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    paths = [
        tmp_path / f"WoWScrnShot_{index:04d}.jpg" for index in range(len(fragments))
    ]
    watcher = ScreenshotWatcher(tmp_path)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    by_path = {
        path: screenshot_mod.DecodeResult(None, True, fragment=fragment)
        for path, fragment in zip(paths, fragments, strict=True)
    }
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: by_path[path],
    )
    for path in paths[:-1]:
        path.write_bytes(b"x")
        watcher._on_new_file(path)

    def stop_before_emit(_snap: Snapshot) -> bool:
        watcher.stop()
        return False

    monkeypatch.setattr(watcher, "_emit_snapshot", stop_before_emit)
    paths[-1].write_bytes(b"x")
    watcher._on_new_file(paths[-1])

    assert all(path.exists() for path in paths)


def test_watcher_real_fragment_snapshot_callback_stop_preserves_all_chunks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    paths = [
        tmp_path / f"WoWScrnShot_{index:04d}.jpg" for index in range(len(fragments))
    ]
    watcher = ScreenshotWatcher(tmp_path)
    watcher.snapshotReceived.connect(lambda _snap: watcher.request_stop())
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    by_path = {
        path: screenshot_mod.DecodeResult(None, True, fragment=fragment)
        for path, fragment in zip(paths, fragments, strict=True)
    }
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: by_path[path],
    )

    for path in paths:
        path.write_bytes(b"fragment")
        watcher._on_new_file(path)

    assert watcher._stopped.is_set()
    assert all(path.exists() for path in paths)


def test_watcher_stable_timeout_preserves_manual_screenshot_without_failure(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"manual")
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: False)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, False),
    )

    watcher._on_new_file(image_path)

    assert snapshots == []
    assert failures == []
    assert image_path.exists()


def test_watcher_preserves_manual_screenshot_when_decode_raises(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"manual")
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        generation_retry_timer_factory=timers,
    )
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)

    def raise_decode(_path: Path):
        raise RuntimeError("decoder exploded")

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", raise_decode)

    watcher._on_new_file(image_path)

    assert snapshots == []
    assert failures == []
    assert image_path.exists()
    assert len(timers.timers) == 1
    watcher.request_stop()


def test_watcher_stable_timeout_preserves_manual_screenshot_when_decode_raises(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"manual")
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        generation_retry_timer_factory=timers,
    )
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: False)

    def raise_decode(_path: Path):
        raise RuntimeError("decoder exploded")

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", raise_decode)

    watcher._on_new_file(image_path)

    assert snapshots == []
    assert failures == []
    assert image_path.exists()
    assert len(timers.timers) == 1
    watcher.request_stop()


def test_watcher_stable_timeout_emits_marker_snapshot_and_deletes_transport(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: False)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )

    watcher._on_new_file(image_path)

    assert snapshots == [snapshot]
    assert failures == []
    assert not image_path.exists()


def test_watcher_stamps_live_snapshot_source_from_file_stat(
    monkeypatch, tmp_path: Path
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    content = b"transport"
    image_path.write_bytes(content)
    os.utime(image_path, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    expected_mtime_ns = image_path.stat().st_mtime_ns
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )

    watcher._on_new_file(image_path)

    assert snapshots == [snapshot]
    source = snapshots[0].source
    assert source is not None
    assert source.mtime_ns == expected_mtime_ns
    assert source.file_id == str(image_path)
    assert source.size == len(content)


def test_watcher_stable_timeout_emits_marker_parse_failure_and_deletes_transport(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[str, str]] = []
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: False)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True, "CRC mismatch"),
    )

    watcher._on_new_file(image_path)

    assert failures == [(str(image_path), "CRC mismatch")]
    assert not image_path.exists()


def test_watcher_decode_failure_includes_snapshot_source(monkeypatch, tmp_path: Path):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    content = b"transport"
    image_path.write_bytes(content)
    os.utime(image_path, ns=(1_700_000_001_123_456_789, 1_700_000_001_123_456_789))
    expected_mtime_ns = image_path.stat().st_mtime_ns
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[str, str, SnapshotSource]] = []
    watcher.decodeFailed.connect(
        lambda path, reason, source: failures.append((path, reason, source))
    )
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True, "CRC mismatch"),
    )

    watcher._on_new_file(image_path)

    assert len(failures) == 1
    path, reason, source = failures[0]
    assert path == str(image_path)
    assert reason == "CRC mismatch"
    assert source is not None
    assert source.mtime_ns == expected_mtime_ns
    assert source.file_id == str(image_path)
    assert source.size == len(content)


def test_watcher_surfaces_decoder_unavailable_without_deleting_screenshot(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    content = b"maybe-transport"
    image_path.write_bytes(content)
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[str, str, object]] = []
    watcher.decodeFailed.connect(
        lambda path, reason, source: failures.append((path, reason, source))
    )
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(
            None,
            False,
            "QR decoder unavailable: zbar missing",
            decoder_unavailable=True,
        ),
    )

    watcher._on_new_file(image_path)

    assert len(failures) == 1
    path, reason, source = failures[0]
    assert path == str(image_path)
    assert reason.startswith("QR decoder unavailable: zbar missing")
    assert "zbar DLL" in reason
    assert source is not None
    assert image_path.exists()


def test_watcher_stop_mid_new_file_does_not_delete_unemitted_marker_snapshot(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))

    def stop_during_stable_wait(_path: Path) -> bool:
        watcher.stop()
        return True

    monkeypatch.setattr(
        screenshot_mod,
        "_wait_for_stable_size",
        stop_during_stable_wait,
    )
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )

    watcher._on_new_file(image_path)

    assert snapshots == []
    assert failures == []
    assert image_path.exists()


def test_watcher_stop_during_snapshot_emit_preserves_marker_file(
    monkeypatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )

    def stop_before_emit(_snap: Snapshot) -> bool:
        watcher.stop()
        return False

    monkeypatch.setattr(watcher, "_emit_snapshot", stop_before_emit)

    watcher._on_new_file(image_path)

    assert snapshots == []
    assert image_path.exists()


def test_watcher_real_snapshot_callback_stop_preserves_marker_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    watcher.snapshotReceived.connect(lambda _snap: watcher.request_stop())
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None),
            True,
        ),
    )

    watcher._on_new_file(image_path)

    assert watcher._stopped.is_set()
    assert image_path.exists()


def test_watcher_real_failure_callback_stop_preserves_marker_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    watcher.decodeFailed.connect(lambda _path, _reason, _source: watcher.request_stop())
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(None, True, "CRC mismatch"),
    )

    watcher._on_new_file(image_path)

    assert watcher._stopped.is_set()
    assert image_path.exists()


def test_backlog_reassembles_newest_fragments_and_never_applies_older_whole(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    now = 2_000_000_000.0
    fragment_paths = [
        tmp_path / f"WoWScrnShot_fragment-{index}.jpg"
        for index in range(len(fragments))
    ]
    older_whole_path = tmp_path / "WoWScrnShot_older-whole.jpg"
    for index, path in enumerate(fragment_paths):
        path.write_bytes(b"x")
        os.utime(path, (now + index, now + index))
    older_whole_path.write_bytes(b"x")
    os.utime(older_whole_path, (now - 1, now - 1))
    older = Snapshot(listing=None, version=None)
    results = {
        path: screenshot_mod.DecodeResult(None, True, fragment=fragment)
        for path, fragment in zip(fragment_paths, fragments, strict=True)
    }
    results[older_whole_path] = screenshot_mod.DecodeResult(older, True)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now + len(fragments))
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: results[path],
    )

    watcher._scan_recent_backlog()

    assert len(snapshots) == 1
    assert len(snapshots[0].applicants) == 24
    assert failures == []
    assert not any(path.exists() for path in fragment_paths)
    assert not older_whole_path.exists()


def test_backlog_corrupt_newest_marker_defers_failure_for_redundant_fragment_pass(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragments = [
        _parse_fragment(frame) for frame in _wrap_fragments(_large_v9_payload())
    ]
    now = 2_000_000_000.0
    corrupt = tmp_path / "WoWScrnShot_newest-corrupt.jpg"
    fragment_paths = [
        tmp_path / f"WoWScrnShot_retry-{index}.jpg" for index in range(len(fragments))
    ]
    manual = tmp_path / "WoWScrnShot_manual.jpg"
    corrupt.write_bytes(b"corrupt")
    os.utime(corrupt, (now, now))
    for index, path in enumerate(reversed(fragment_paths), start=1):
        path.write_bytes(b"fragment")
        os.utime(path, (now - index, now - index))
    manual.write_bytes(b"manual")
    os.utime(manual, (now - len(fragment_paths) - 1, now - len(fragment_paths) - 1))
    results = {
        corrupt: screenshot_mod.DecodeResult(
            None,
            True,
            "CRC mismatch",
            fragment_candidate=True,
        ),
        manual: screenshot_mod.DecodeResult(None, False),
    }
    results.update(
        {
            path: screenshot_mod.DecodeResult(None, True, fragment=fragment)
            for path, fragment in zip(fragment_paths, fragments, strict=True)
        }
    )
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: results[path],
    )

    watcher._scan_recent_backlog()

    assert len(snapshots) == 1
    assert len(snapshots[0].applicants) == 24
    assert failures == []
    assert not corrupt.exists()
    assert not any(path.exists() for path in fragment_paths)
    assert manual.exists()


def test_backlog_incomplete_newest_generation_suppresses_older_whole_without_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    fragment = _parse_fragment(_wrap_fragments(_large_v9_payload())[0])
    now = 2_000_000_000.0
    newest = tmp_path / "WoWScrnShot_newest-fragment.jpg"
    older = tmp_path / "WoWScrnShot_older-whole.jpg"
    oldest_corrupt = tmp_path / "WoWScrnShot_oldest-corrupt.jpg"
    newest.write_bytes(b"fragment")
    older.write_bytes(b"whole")
    oldest_corrupt.write_bytes(b"corrupt")
    os.utime(newest, (now, now))
    os.utime(older, (now - 1, now - 1))
    os.utime(oldest_corrupt, (now - 2, now - 2))
    results = {
        newest: screenshot_mod.DecodeResult(None, True, fragment=fragment),
        older: screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None),
            True,
        ),
        oldest_corrupt: screenshot_mod.DecodeResult(None, True, "CRC mismatch"),
    }
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: results[path],
    )

    watcher._scan_recent_backlog()

    assert snapshots == []
    assert failures == []
    assert newest.exists()
    assert older.exists()
    assert oldest_corrupt.exists()


def test_backlog_does_not_apply_older_snapshot_after_newest_marker_decode_failure(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    newest = tmp_path / "WoWScrnShot_0001.jpg"
    older = tmp_path / "WoWScrnShot_9999.jpg"
    newest.write_bytes(b"newest")
    older.write_bytes(b"older")
    os.utime(newest, (now, now))
    os.utime(older, (now - 5.0, now - 5.0))
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: (
            screenshot_mod.DecodeResult(None, True, "CRC mismatch")
            if path == newest
            else screenshot_mod.DecodeResult(snapshot, True)
        ),
    )

    watcher._scan_recent_backlog()

    assert snapshots == []
    assert failures == [(str(newest), "CRC mismatch")]
    assert not newest.exists()
    assert not older.exists()


def test_backlog_marker_parser_exception_suppresses_older_snapshot(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    newest = tmp_path / "WoWScrnShot_0001.jpg"
    older = tmp_path / "WoWScrnShot_9999.jpg"
    _write_blank_image(newest, 5, 4)
    _write_blank_image(older)
    os.utime(newest, (now, now))
    os.utime(older, (now - 5.0, now - 5.0))
    newest_payload = _wrap_payload(_build_body([]))
    older_payload = _wrap_payload(
        _build_body(
            [
                _build_applicant_block(
                    aid=11,
                    class_id=1,
                    spec_id=71,
                    ilvl=480,
                    score=2443,
                    role=2,
                    name="Older-Realm",
                    version=1,
                )
            ]
        ),
        wire_ver=0x01,
    )
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)

    def fake_decode(img, symbols=None):
        payload = newest_payload if _decoded_size(img) == (5, 4) else older_payload
        return [SimpleNamespace(data=payload)]

    monkeypatch.setattr(screenshot_mod, "pyzbar_decode", fake_decode)
    original_parse = screenshot_mod._try_parse_appscout_payload

    def parse_or_raise(raw: bytes):
        if raw == newest_payload:
            raise RuntimeError("parser exploded")
        return original_parse(raw)

    monkeypatch.setattr(screenshot_mod, "_try_parse_appscout_payload", parse_or_raise)

    watcher._scan_recent_backlog()

    assert snapshots == []
    assert len(failures) == 1
    assert failures[0][0] == str(newest)
    assert "unexpected parser error: RuntimeError: parser exploded" in failures[0][1]
    assert not newest.exists()
    assert not older.exists()


def test_backlog_can_apply_older_snapshot_when_newest_file_has_no_marker(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    manual = tmp_path / "WoWScrnShot_0001.jpg"
    older = tmp_path / "WoWScrnShot_9999.jpg"
    manual.write_bytes(b"manual")
    older.write_bytes(b"older")
    os.utime(manual, (now, now))
    os.utime(older, (now - 5.0, now - 5.0))
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: (
            screenshot_mod.DecodeResult(None, False)
            if path == manual
            else screenshot_mod.DecodeResult(snapshot, True)
        ),
    )

    watcher._scan_recent_backlog()

    assert snapshots == [snapshot]
    assert failures == []
    assert manual.exists()
    assert not older.exists()


def test_backlog_stamps_snapshot_source_from_candidate_stat(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    content = b"transport"
    image_path.write_bytes(content)
    os.utime(image_path, ns=(1_700_000_002_123_456_789, 1_700_000_002_123_456_789))
    expected_mtime_ns = image_path.stat().st_mtime_ns
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )

    watcher._scan_recent_backlog()

    assert snapshots == [snapshot]
    source = snapshots[0].source
    assert source is not None
    assert source.mtime_ns == expected_mtime_ns
    assert source.file_id == str(image_path)
    assert source.size == len(content)


def test_backlog_skips_unstable_recent_file_without_decoding_or_deleting(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"partial")
    os.utime(image_path, (now, now))
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: False)
    decoded_paths: list[Path] = []

    def fail_if_decoded(_path: Path) -> screenshot_mod.DecodeResult:
        decoded_paths.append(_path)
        raise AssertionError("backlog decoded an unstable startup screenshot")

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", fail_if_decoded)

    watcher._scan_recent_backlog()

    assert decoded_paths == []
    assert snapshots == []
    assert failures == []
    assert image_path.exists()


def test_backlog_unstable_newest_manual_does_not_delete_older_valid_snapshot_without_applying(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    newest = tmp_path / "WoWScrnShot_0001.jpg"
    older = tmp_path / "WoWScrnShot_9999.jpg"
    newest.write_bytes(b"manual-still-writing")
    older.write_bytes(b"transport")
    os.utime(newest, (now, now))
    os.utime(older, (now - 5.0, now - 5.0))
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(
        screenshot_mod,
        "_wait_for_stable_size",
        lambda path: path != newest,
    )
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: (
            screenshot_mod.DecodeResult(snapshot, True)
            if path == older
            else screenshot_mod.DecodeResult(None, False)
        ),
    )

    watcher._scan_recent_backlog()

    assert snapshots == [snapshot]
    assert failures == []
    assert newest.exists()
    assert not older.exists()


def test_backlog_stop_mid_scan_preserves_unapplied_marker_files(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    os.utime(image_path, (now, now))
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    watcher.snapshotReceived.connect(snapshots.append)
    watcher.decodeFailed.connect(lambda path, reason: failures.append((path, reason)))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)

    def stop_during_decode(_path: Path) -> screenshot_mod.DecodeResult:
        watcher.stop()
        return screenshot_mod.DecodeResult(snapshot, True)

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", stop_during_decode)

    watcher._scan_recent_backlog()

    assert snapshots == []
    assert failures == []
    assert image_path.exists()


def test_backlog_stop_during_snapshot_emit_preserves_marker_file(
    monkeypatch,
    tmp_path: Path,
):
    now = 1_000.0
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"transport")
    os.utime(image_path, (now, now))
    snapshot = Snapshot(listing=None, version=None)
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(snapshot, True),
    )

    def stop_before_emit(_snap: Snapshot) -> bool:
        watcher.stop()
        return False

    monkeypatch.setattr(watcher, "_emit_snapshot", stop_before_emit)

    watcher._scan_recent_backlog()

    assert snapshots == []
    assert image_path.exists()


def test_backlog_retries_replacement_created_during_snapshot_callback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    now = 1_000.0
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"old-transport")
    os.utime(image_path, (now, now))
    watcher = ScreenshotWatcher(tmp_path)
    decoded_contents: list[bytes] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        contents = path.read_bytes()
        decoded_contents.append(contents)
        if contents == b"old-transport":
            return screenshot_mod.DecodeResult(
                Snapshot(listing=None, version=None),
                True,
            )
        return screenshot_mod.DecodeResult(None, False)

    def replace_after_snapshot(_snapshot: Snapshot) -> None:
        image_path.write_bytes(b"replacement-manual-screenshot")
        os.utime(image_path, (now + 1, now + 1))

    watcher.snapshotReceived.connect(replace_after_snapshot)
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: now)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._scan_recent_backlog()

    assert decoded_contents == [
        b"old-transport",
        b"replacement-manual-screenshot",
    ]
    assert image_path.read_bytes() == b"replacement-manual-screenshot"


def test_watcher_stop_suppresses_backlog_signals(monkeypatch, tmp_path: Path):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"x")
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    monkeypatch.setattr(
        screenshot_mod,
        "_iter_screenshot_candidates",
        lambda _path: [image_path],
    )
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda _path: screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None), True
        ),
    )

    watcher.stop()
    watcher._scan_recent_backlog()

    assert snapshots == []
    assert image_path.exists()


def test_backlog_persists_manual_fingerprint_across_watcher_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    image_path = screenshots / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"manual")
    os.utime(image_path, (900.0, 900.0))
    calls: list[Path] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        calls.append(path)
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    ScreenshotWatcher(
        screenshots,
        cache_dir=cache_dir,
        generation_retry_timer_factory=_FakeTimerFactory(),
    )._scan_recent_backlog()
    assert calls == [image_path]

    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_REGISTRY", {})
    ScreenshotWatcher(
        screenshots,
        cache_dir=cache_dir,
        generation_retry_timer_factory=_FakeTimerFactory(),
    )._scan_recent_backlog()

    assert calls == [image_path]


def test_backlog_does_not_persist_transient_scan_failure_as_manual(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    image_path = screenshots / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"maybe-transport")
    os.utime(image_path, (900.0, 900.0))
    calls: list[Path] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        calls.append(path)
        if len(calls) == 1:
            return screenshot_mod.DecodeResult(None, False, "transient scan failure")
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    ScreenshotWatcher(
        screenshots,
        cache_dir=cache_dir,
        generation_retry_timer_factory=_FakeTimerFactory(),
    )._scan_recent_backlog()
    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_REGISTRY", {})
    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()

    assert calls == [image_path, image_path]


def test_backlog_does_not_persist_qr_shaped_transport_candidate_as_manual(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    image_path = screenshots / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"unreadable-transport")
    os.utime(image_path, (900.0, 900.0))
    calls: list[Path] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        calls.append(path)
        return screenshot_mod.DecodeResult(
            None,
            False,
            transport_suspected=True,
        )

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()
    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_REGISTRY", {})
    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()

    assert calls == [image_path, image_path]


def test_manual_index_revision_invalidates_prior_no_marker_fingerprints(
    tmp_path: Path,
):
    state_path = tmp_path / "manual-index.json"
    key = screenshot_mod._ScreenshotWorkKey("old.jpg", 123, 456)
    state_path.write_text(
        json.dumps({"version": 1, "manual": [[key.path, key.mtime_ns, key.size]]}),
        encoding="utf-8",
    )

    index = screenshot_mod._ManualScreenshotIndex(state_path)

    assert screenshot_mod._MANUAL_INDEX_VERSION == 3
    assert index.contains(key) is False
    assert not state_path.exists()
    index.flush()
    assert state_path.exists()
    assert json.loads(state_path.read_text(encoding="utf-8"))["version"] == (
        screenshot_mod._MANUAL_INDEX_VERSION
    )


@pytest.mark.parametrize(
    ("older", "newer", "budget"),
    [
        ("220001", "220002", 2),
        ("220001", "220002", 1),
        ("220001_10", "220001_2", 1),
        ("Z", "a", 1),
    ],
)
def test_backlog_uses_live_source_order_when_timestamps_tie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older: str, newer: str, budget: int,
):
    # A coarse filesystem clock can put the listing and its clear in one tick.
    # The live gate compares the original path before size or observation order.
    listing = tmp_path / f"WoWScrnShot_{older}.jpg"
    clear = tmp_path / f"WoWScrnShot_{newer}.jpg"
    listing.write_bytes(b"older listing")
    clear.write_bytes(b"clear")
    for path in (listing, clear):
        os.utime(path, (1000.0, 1000.0))
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1000.0)
    monkeypatch.setattr(screenshot_mod, "_BACKLOG_CLEANUP_LIMIT", budget)
    monkeypatch.setattr(
        screenshot_mod, "_iter_screenshot_candidates", lambda _: iter((listing, clear))
    )
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _: True)
    monkeypatch.setattr(
        screenshot_mod, "_decode_screenshot_result",
        lambda _: screenshot_mod.DecodeResult(Snapshot(listing=None, version=None), True),
    )
    watcher = ScreenshotWatcher(tmp_path)
    seen: list[Snapshot] = []
    watcher.snapshotReceived.connect(seen.append)
    watcher._scan_recent_backlog()

    assert [snap.source.file_id for snap in seen if snap.source] == [str(clear)]
    assert not clear.exists()
    assert listing.exists() == (budget == 1)


def test_backlog_resumes_beyond_unknown_decode_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    newer_manual = screenshots / "WoWScrnShot_0001.jpg"
    older_manual = screenshots / "WoWScrnShot_0002.jpg"
    oldest_transport = screenshots / "WoWScrnShot_0003.jpg"
    for path, content, mtime in (
        (newer_manual, b"manual-newer", 900.0),
        (older_manual, b"manual-older", 800.0),
        (oldest_transport, b"transport", 700.0),
    ):
        path.write_bytes(content)
        os.utime(path, (mtime, mtime))
    decoded: list[Path] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        decoded.append(path)
        return screenshot_mod.DecodeResult(None, path == oldest_transport)

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_BACKLOG_CLEANUP_LIMIT", 2)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()
    assert decoded == [newer_manual, older_manual]
    assert oldest_transport.exists()

    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_REGISTRY", {})
    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()

    assert decoded == [newer_manual, older_manual, oldest_transport]
    assert not oldest_transport.exists()
    assert newer_manual.exists()
    assert older_manual.exists()


def test_default_backlog_decode_budget_is_bounded_for_startup_work():
    assert 0 < screenshot_mod._BACKLOG_CLEANUP_LIMIT <= 500
    assert 0 < screenshot_mod._BACKLOG_HISTORICAL_CLEANUP_LIMIT <= 4


def test_backlog_limits_historical_cleanup_without_reducing_recent_restore_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    recent = [screenshots / f"WoWScrnShot_recent_{index}.jpg" for index in range(3)]
    historical = [
        screenshots / f"WoWScrnShot_historical_{index}.jpg" for index in range(6)
    ]
    for index, path in enumerate([*recent, *historical]):
        path.write_bytes(path.name.encode("ascii"))
        mtime = 990.0 - index if path in recent else 600.0 - index
        os.utime(path, (mtime, mtime))

    decoded: list[Path] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        decoded.append(path)
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)
    monkeypatch.setattr(screenshot_mod, "_BACKLOG_CLEANUP_LIMIT", 500)
    monkeypatch.setattr(screenshot_mod, "_BACKLOG_HISTORICAL_CLEANUP_LIMIT", 2)

    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()

    assert decoded[:3] == recent
    assert decoded[3:] == historical[:2]


def test_backlog_rotates_bounded_deferred_retries_without_reordering_authority(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    paths = [screenshots / f"WoWScrnShot_{index:04d}.jpg" for index in range(6)]
    for index, path in enumerate(paths):
        path.write_bytes(b"unknown")
        mtime = 900.0 - index
        os.utime(path, (mtime, mtime))
    calls: list[Path] = []

    def raise_decode(path: Path) -> screenshot_mod.DecodeResult:
        calls.append(path)
        raise RuntimeError("native decoder failure")

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", raise_decode)
    monkeypatch.setattr(
        ScreenshotWatcher,
        "_schedule_incomplete_scan_retry",
        lambda *_args, **_kwargs: None,
    )

    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()
    first_attempted = set(calls)
    assert first_attempted == set(paths[:4])
    assert len(calls) == 12

    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_REGISTRY", {})
    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()
    second_attempt_order = calls[12::3]

    assert second_attempt_order == paths[:4]
    assert len(calls) == 24

    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_REGISTRY", {})
    ScreenshotWatcher(screenshots, cache_dir=cache_dir)._scan_recent_backlog()
    third_attempt_order = calls[24::3]

    assert third_attempt_order == [paths[0], paths[1], paths[4], paths[5]]
    assert len(calls) == 36


def test_backlog_recovered_newest_deferred_beats_older_unseen_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    newer = screenshots / "WoWScrnShot_newer.jpg"
    older = screenshots / "WoWScrnShot_older.jpg"
    newer.write_bytes(b"newer")
    older.write_bytes(b"older")
    os.utime(newer, (999.0, 999.0))
    os.utime(older, (998.0, 998.0))

    watcher = ScreenshotWatcher(screenshots, cache_dir=cache_dir)
    newer_stat = newer.stat()
    watcher._manual_index.note_deferred(
        screenshot_mod._work_key_from_stat(newer, newer_stat),
        flush=True,
    )
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        return screenshot_mod.DecodeResult(
            Snapshot(
                listing=None,
                version=screenshot_mod.DecodedVersion(
                    addon_version=path.stem,
                    game_version="12.0.0",
                    region_id=3,
                    player_name="Host-Realm",
                ),
            ),
            True,
        )

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._scan_recent_backlog()

    assert len(snapshots) == 1
    assert snapshots[0].version is not None
    assert snapshots[0].version.addon_version == newer.stem
    assert not newer.exists()
    assert not older.exists()


def test_backlog_skipped_newer_deferred_preserves_older_valid_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    paths = [screenshots / f"WoWScrnShot_{index:04d}.jpg" for index in range(6)]
    for index, path in enumerate(paths):
        path.write_bytes(f"generation-{index}".encode())
        os.utime(path, (999.0 - index, 999.0 - index))

    watcher = ScreenshotWatcher(screenshots, cache_dir=cache_dir)
    ordered_keys = [
        screenshot_mod._work_key_from_stat(path, path.stat()) for path in paths
    ]
    for key in ordered_keys:
        watcher._manual_index.note_deferred(key, flush=False)
    # Prime two bounded windows. The scan's own third selection is paths 2..5,
    # so unresolved newer paths 0 and 1 become an authority barrier.
    watcher._manual_index.select_retry_window(ordered_keys, limit=4)
    watcher._manual_index.select_retry_window(ordered_keys, limit=4)
    watcher._manual_index.flush()
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        if path == paths[4]:
            return screenshot_mod.DecodeResult(
                Snapshot(listing=None, version=None),
                True,
            )
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._scan_recent_backlog()

    assert snapshots == []
    assert paths[0].exists()
    assert paths[1].exists()
    assert paths[4].exists()


def test_missing_persisted_deferred_barrier_does_not_block_valid_backlog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    missing_newer = screenshots / "WoWScrnShot_rotated.jpg"
    older_transport = screenshots / "WoWScrnShot_valid.jpg"
    missing_newer.write_bytes(b"deferred")
    older_transport.write_bytes(b"transport")
    os.utime(missing_newer, (999.0, 999.0))
    os.utime(older_transport, (998.0, 998.0))

    watcher = ScreenshotWatcher(screenshots, cache_dir=cache_dir)
    watcher._manual_index.note_deferred(
        screenshot_mod._work_key_from_stat(missing_newer, missing_newer.stat()),
        flush=True,
    )
    missing_newer.unlink()
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_decode_screenshot_result",
        lambda path: screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None),
            path == older_transport,
        ),
    )

    watcher._scan_recent_backlog()

    assert len(snapshots) == 1
    assert not older_transport.exists()
    assert watcher._manual_index.deferred_snapshot() == set()


def test_recent_backlog_incomplete_scan_recovers_without_process_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    image_path = screenshots / "WoWScrnShot_current_listing.jpg"
    image_path.write_bytes(b"valid-transport-generation")
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        screenshots,
        cache_dir=cache_dir,
        generation_retry_timer_factory=timers,
    )
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    decode_calls = 0

    def decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal decode_calls
        if _path != image_path:
            return screenshot_mod.DecodeResult(None, False)
        decode_calls += 1
        if decode_calls <= 3:
            return screenshot_mod.DecodeResult(
                None,
                False,
                "temporary native failure",
                scan_incomplete=True,
            )
        return screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None),
            True,
        )

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._scan_recent_backlog()

    assert decode_calls == 3
    assert len(timers.timers) == 1
    assert snapshots == []
    timers.timers[0].fire()

    assert decode_calls == 4
    assert len(snapshots) == 1
    assert not image_path.exists()


def test_resolved_manual_authority_barrier_resumes_older_valid_backlog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    newer_manual = screenshots / "WoWScrnShot_newer_manual.jpg"
    older_transport = screenshots / "WoWScrnShot_older_transport.jpg"
    newer_manual.write_bytes(b"manual")
    older_transport.write_bytes(b"transport")
    os.utime(newer_manual, (999.0, 999.0))
    os.utime(older_transport, (998.0, 998.0))
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        screenshots,
        cache_dir=cache_dir,
        generation_retry_timer_factory=timers,
    )
    snapshot_applied = threading.Event()
    snapshots: list[Snapshot] = []

    def emit_snapshot(snapshot: Snapshot) -> bool:
        snapshots.append(snapshot)
        snapshot_applied.set()
        return True

    monkeypatch.setattr(watcher, "_emit_snapshot", emit_snapshot)
    newer_decode_calls = 0

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        nonlocal newer_decode_calls
        if path == newer_manual:
            newer_decode_calls += 1
            if newer_decode_calls <= 3:
                return screenshot_mod.DecodeResult(
                    None,
                    False,
                    "temporary native failure",
                    scan_incomplete=True,
                )
            return screenshot_mod.DecodeResult(None, False)
        assert path == older_transport
        return screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None),
            True,
        )

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._scan_recent_backlog()

    assert newer_decode_calls == 3
    assert len(timers.timers) == 1
    assert snapshots == []
    assert older_transport.exists()

    # Model the already-running watchdog without starting a real filesystem
    # observer. Resolving the deferred newest generation must request one
    # serialized backlog rescan by itself.
    watcher._observer = object()
    timers.timers[0].fire()

    assert snapshot_applied.wait(timeout=2)
    worker = watcher._backlog_thread
    if worker is not None:
        worker.join(timeout=2)
        assert not worker.is_alive()
    watcher._observer = None
    watcher.request_stop()

    assert newer_decode_calls == 4
    assert len(snapshots) == 1
    assert newer_manual.exists()
    assert not older_transport.exists()


def test_backlog_retries_persisted_incomplete_snapshot_after_process_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    screenshots = tmp_path / "Screenshots"
    cache_dir = tmp_path / "cache"
    screenshots.mkdir()
    cache_dir.mkdir()
    image_path = screenshots / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"valid-transport-generation")
    os.utime(image_path, (995.0, 995.0))
    failed_calls = 0

    def raise_decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal failed_calls
        failed_calls += 1
        raise RuntimeError("temporary native decoder failure")

    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(
        screenshot_mod,
        "_TRANSIENT_SCAN_RETRY_DELAY_SECONDS",
        0.0,
    )
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", raise_decode)

    first_timers = _FakeTimerFactory()
    first_watcher = ScreenshotWatcher(
        screenshots,
        cache_dir=cache_dir,
        generation_retry_timer_factory=first_timers,
    )
    first_watcher._scan_recent_backlog()

    assert failed_calls == 3
    assert image_path.exists()
    assert len(first_timers.timers) == 1
    first_watcher.request_stop()
    assert first_timers.timers[0].cancelled is True

    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_REGISTRY", {})
    snapshots: list[Snapshot] = []
    recovered_calls = 0

    def recover_decode(_path: Path) -> screenshot_mod.DecodeResult:
        nonlocal recovered_calls
        recovered_calls += 1
        return screenshot_mod.DecodeResult(
            Snapshot(listing=None, version=None),
            True,
        )

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", recover_decode)
    restarted = ScreenshotWatcher(screenshots, cache_dir=cache_dir)
    restarted.snapshotReceived.connect(snapshots.append)

    restarted._scan_recent_backlog()

    assert recovered_calls == 1
    assert len(snapshots) == 1
    assert not image_path.exists()
    index_path = next(cache_dir.glob("screenshot-manual-index-*.json"))
    persisted = json.loads(index_path.read_text(encoding="utf-8"))
    assert persisted["deferred"] == []


def test_backlog_retry_window_does_not_cache_a_skipped_screenshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    newer = tmp_path / "WoWScrnShot_newer.jpg"
    intervening = tmp_path / "WoWScrnShot_intervening.jpg"
    older = tmp_path / "WoWScrnShot_older.jpg"
    for path, timestamp in ((newer, 999), (intervening, 998), (older, 997)):
        path.write_bytes(b"screenshot")
        os.utime(path, (timestamp, timestamp))

    watcher = ScreenshotWatcher(tmp_path)
    deferred_key = screenshot_mod._work_key_from_stat(newer, newer.stat())
    watcher._manual_index.note_deferred(deferred_key, flush=False)
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1000.0)
    monkeypatch.setattr(screenshot_mod, "_BACKLOG_INCOMPLETE_SCAN_LIMIT", 2)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    decoded: list[Path] = []
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        decoded.append(path)
        if path == older:
            return screenshot_mod.DecodeResult(Snapshot(listing=None, version=None), True)
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._scan_recent_backlog()
    assert decoded == [newer, intervening]
    assert not watcher._manual_index.is_deferred(deferred_key)
    assert older.exists()
    assert snapshots == []

    # A deferred-authority resolution immediately requests a coalesced
    # rescan. The deliberately skipped older file must still be eligible.
    watcher._scan_recent_backlog()
    assert decoded == [newer, intervening, older]
    assert len(snapshots) == 1
    assert not older.exists()


def test_observer_and_backlog_share_single_in_flight_decode_claim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"manual")
    watcher = ScreenshotWatcher(tmp_path)
    decode_entered = screenshot_mod.threading.Event()
    allow_decode = screenshot_mod.threading.Event()
    decoded: list[Path] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        decoded.append(path)
        decode_entered.set()
        assert allow_decode.wait(timeout=2)
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)
    observer_thread = screenshot_mod.threading.Thread(
        target=watcher._on_new_file,
        args=(image_path,),
    )
    observer_thread.start()
    assert decode_entered.wait(timeout=2)

    watcher._scan_recent_backlog()
    allow_decode.set()
    observer_thread.join(timeout=2)

    assert not observer_thread.is_alive()
    assert decoded == [image_path]
    assert image_path.exists()


def test_backlog_claim_recovers_replacement_observed_during_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"old manual screenshot")
    os.utime(image_path, (998, 998))
    replacement = tmp_path / "incoming.tmp"
    replacement.write_bytes(b"new transport")
    os.utime(replacement, (999, 999))
    watcher = ScreenshotWatcher(tmp_path)
    decoded: list[bytes] = []
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    release = watcher._work_claims._release

    def replace_at_release(path_key, seen_keys):
        if replacement.exists():
            replacement.replace(image_path)
            # The observer sees the replacement while the backlog still
            # owns the pathname, so this callback cannot claim it yet.
            watcher._on_new_file(image_path)
        release(path_key, seen_keys)

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        contents = path.read_bytes()
        decoded.append(contents)
        if contents == b"new transport":
            return screenshot_mod.DecodeResult(Snapshot(listing=None, version=None), True)
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(watcher._work_claims, "_release", replace_at_release)
    monkeypatch.setattr(screenshot_mod.time, "time", lambda: 1000.0)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._scan_recent_backlog()

    assert decoded == [b"old manual screenshot", b"new transport"]
    assert len(snapshots) == 1
    assert not image_path.exists()


def test_backlog_skipped_claim_recovers_a_later_live_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"old deferred")
    replacement = tmp_path / "incoming.tmp"
    replacement.write_bytes(b"new transport")
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    release = watcher._work_claims._release

    def replace_at_release(path_key, seen_keys):
        if replacement.exists():
            replacement.replace(image_path)
            watcher._on_new_file(image_path)
        release(path_key, seen_keys)

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        assert path.read_bytes() == b"new transport"
        return screenshot_mod.DecodeResult(Snapshot(listing=None, version=None), True)

    monkeypatch.setattr(watcher._work_claims, "_release", replace_at_release)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    remaining, _, authority_blocked, _, _ = watcher._scan_backlog_phase(
        [(image_path, image_path.stat())],
        recent=True, remaining=1, apply_closed=False, authority_blocked=False,
        retry_window_active=True, selected_deferred_keys=set(),
        snapshot_apply_cutoff_ns=0,
    )

    assert authority_blocked
    assert remaining == 1
    assert len(snapshots) == 1
    assert not image_path.exists()


def test_watcher_retries_changed_generation_without_deleting_replacement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"old-transport")
    watcher = ScreenshotWatcher(tmp_path)
    decoded_contents: list[bytes] = []
    failures: list[tuple[object, ...]] = []
    watcher.decodeFailed.connect(lambda *args: failures.append(args))

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        decoded_contents.append(path.read_bytes())
        if len(decoded_contents) == 1:
            path.write_bytes(b"replacement-manual-screenshot")
            os.utime(path, ns=(2_000_000_001, 2_000_000_001))
            return screenshot_mod.DecodeResult(None, True, "old generation failed")
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)

    assert decoded_contents == [
        b"old-transport",
        b"replacement-manual-screenshot",
    ]
    assert failures == []
    assert image_path.read_bytes() == b"replacement-manual-screenshot"


def test_watcher_defers_third_changed_generation_without_another_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"generation-a")
    os.utime(image_path, ns=(1_000_000_000, 1_000_000_000))
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        generation_retry_timer_factory=timers,
    )
    decoded_contents: list[bytes] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        contents = path.read_bytes()
        decoded_contents.append(contents)
        if contents == b"generation-a":
            path.write_bytes(b"generation-b")
            os.utime(path, ns=(2_000_000_000, 2_000_000_000))
        elif contents == b"generation-b":
            path.write_bytes(b"generation-c")
            os.utime(path, ns=(3_000_000_000, 3_000_000_000))
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)

    assert decoded_contents == [b"generation-a", b"generation-b"]
    assert len(timers.timers) == 1
    assert timers.timers[0].started is True
    assert timers.timers[0].daemon is True
    assert timers.timers[0].delay == pytest.approx(
        screenshot_mod._GENERATION_RETRY_DELAY_SECONDS
    )

    timers.timers[0].fire()

    assert decoded_contents == [
        b"generation-a",
        b"generation-b",
        b"generation-c",
    ]
    assert len(timers.timers) == 1
    assert image_path.read_bytes() == b"generation-c"


def test_watcher_stop_cancels_deferred_generation_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"generation-a")
    os.utime(image_path, ns=(1_000_000_000, 1_000_000_000))
    timers = _FakeTimerFactory()
    watcher = ScreenshotWatcher(
        tmp_path,
        generation_retry_timer_factory=timers,
    )
    decoded_contents: list[bytes] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        contents = path.read_bytes()
        decoded_contents.append(contents)
        if contents == b"generation-a":
            path.write_bytes(b"generation-b")
            os.utime(path, ns=(2_000_000_000, 2_000_000_000))
        elif contents == b"generation-b":
            path.write_bytes(b"generation-c")
            os.utime(path, ns=(3_000_000_000, 3_000_000_000))
        return screenshot_mod.DecodeResult(None, False)

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)
    watcher.request_stop()
    timers.timers[0].fire()

    assert decoded_contents == [b"generation-a", b"generation-b"]
    assert timers.timers[0].cancelled is True
    assert image_path.read_bytes() == b"generation-c"


def test_watcher_retries_replacement_created_during_snapshot_callback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    image_path = tmp_path / "WoWScrnShot_0001.jpg"
    image_path.write_bytes(b"old-transport")
    os.utime(image_path, ns=(1_000_000_000, 1_000_000_000))
    watcher = ScreenshotWatcher(tmp_path)
    decoded_contents: list[bytes] = []

    def decode(path: Path) -> screenshot_mod.DecodeResult:
        contents = path.read_bytes()
        decoded_contents.append(contents)
        if contents == b"old-transport":
            return screenshot_mod.DecodeResult(
                Snapshot(listing=None, version=None),
                True,
            )
        return screenshot_mod.DecodeResult(None, False)

    def replace_after_snapshot(_snapshot: Snapshot) -> None:
        image_path.write_bytes(b"replacement-manual-screenshot")
        os.utime(image_path, ns=(2_000_000_000, 2_000_000_000))

    watcher.snapshotReceived.connect(replace_after_snapshot)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _path: True)
    monkeypatch.setattr(screenshot_mod, "_decode_screenshot_result", decode)

    watcher._on_new_file(image_path)

    assert decoded_contents == [
        b"old-transport",
        b"replacement-manual-screenshot",
    ]
    assert image_path.read_bytes() == b"replacement-manual-screenshot"


def test_qr_recovery_narrows_versions_by_measured_side():
    versions = list(screenshot_mod._qr_recovery_candidate_versions(390))
    assert 10 in versions
    assert len(versions) < 40
    assert versions == sorted(versions)
    assert list(screenshot_mod._qr_recovery_candidate_versions(100_000)) == []


def test_qr_recovery_perfect_score_exits_early(monkeypatch: pytest.MonkeyPatch):
    calls = []
    original = screenshot_mod._sample_qr_recovery_candidate

    def counting(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(
        screenshot_mod, "_sample_qr_recovery_candidate", counting
    )
    recovered = screenshot_mod._normalized_top_left_qr(synthetic_recovery_qr(10))
    assert recovered is not None and not recovered.isNull()
    assert 0 < len(calls) < 120


def test_manual_index_caps_keys_with_fifo_eviction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(screenshot_mod, "_MANUAL_INDEX_MAX_KEYS", 5)
    index = screenshot_mod._ManualScreenshotIndex(tmp_path / "index.json")
    keys = [
        screenshot_mod._ScreenshotWorkKey(f"WoWScrnShot_{i:04d}.jpg", 1000 + i, 500)
        for i in range(7)
    ]
    for key in keys:
        index.note_manual(key, flush=False)

    current = index.snapshot()
    assert len(current) == 5
    assert keys[-1] in current
    assert keys[0] not in current
    assert keys[1] not in current


def test_manual_index_scan_view_prunes_missing_in_one_pass(tmp_path: Path):
    index = screenshot_mod._ManualScreenshotIndex(tmp_path / "index.json")
    present = screenshot_mod._ScreenshotWorkKey("WoWScrnShot_0001.jpg", 1000, 500)
    stale = screenshot_mod._ScreenshotWorkKey("WoWScrnShot_0002.jpg", 1001, 500)
    deferred = screenshot_mod._ScreenshotWorkKey("WoWScrnShot_0003.jpg", 1002, 500)
    index.note_manual(present, flush=False)
    index.note_manual(stale, flush=False)
    index.note_deferred(deferred, flush=False)

    manual, deferred_keys = index.scan_view({present, deferred})

    assert manual == frozenset({present})
    assert deferred_keys == frozenset({deferred})
    assert index.snapshot() == {present, deferred}


def _backlog_test_ctx(**overrides) -> screenshot_mod.BacklogScanCtx:
    params = {
        "recent": True,
        "retry_window_active": False,
        "selected_deferred_keys": set(),
        "snapshot_apply_cutoff_ns": None,
    }
    params.update(overrides)
    return screenshot_mod.BacklogScanCtx(**params)


def test_backlog_classify_pre_claim_skips_unstable_without_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    path = tmp_path / "WoWScrnShot_0001.jpg"
    path.write_bytes(b"unstable")
    watcher = ScreenshotWatcher(tmp_path)
    ctx = _backlog_test_ctx(remaining=5)
    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _p: False)

    assert (
        watcher._classify_backlog_candidate(path, None, ctx)
        is screenshot_mod.BacklogAction.SKIP
    )
    assert ctx.remaining == 5
    assert not ctx.authority_blocked

    monkeypatch.setattr(screenshot_mod, "_wait_for_stable_size", lambda _p: True)
    assert (
        watcher._classify_backlog_candidate(path, None, ctx)
        is screenshot_mod.BacklogAction.PROCEED
    )


def test_backlog_classify_post_claim_gates_preserve_budget(tmp_path: Path):
    manual_path = tmp_path / "WoWScrnShot_manual.jpg"
    retry_path = tmp_path / "WoWScrnShot_retry.jpg"
    manual_path.write_bytes(b"manual")
    retry_path.write_bytes(b"retry")
    watcher = ScreenshotWatcher(tmp_path)
    watcher._manual_index.note_manual(
        screenshot_mod._work_key_from_stat(manual_path, manual_path.stat()),
        flush=False,
    )
    ctx = _backlog_test_ctx(remaining=5)

    manual_claim = watcher._work_claims.try_claim(manual_path)
    assert manual_claim is not None
    try:
        assert (
            watcher._classify_backlog_candidate(manual_path, manual_claim, ctx)
            is screenshot_mod.BacklogAction.SKIP
        )
    finally:
        manual_claim.release()
    assert ctx.remaining == 5
    assert not ctx.authority_blocked

    windowed = _backlog_test_ctx(
        remaining=5, retry_window_active=True, selected_deferred_keys=set()
    )
    retry_claim = watcher._work_claims.try_claim(retry_path)
    assert retry_claim is not None
    try:
        assert (
            watcher._classify_backlog_candidate(retry_path, retry_claim, windowed)
            is screenshot_mod.BacklogAction.SKIP
        )
    finally:
        retry_claim.release()
    # Retry fairness must never change snapshot authority: the skipped newer
    # generation stays unresolved, so older owned files must be preserved.
    assert windowed.authority_blocked
    assert windowed.remaining == 5


def test_backlog_handle_decoder_unavailable_closes_apply_and_stops(tmp_path: Path):
    path = tmp_path / "WoWScrnShot_0001.jpg"
    path.write_bytes(b"decoder gone")
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[str, str]] = []
    watcher.decodeFailed.connect(
        lambda failed, reason, _source: failures.append((failed, reason))
    )
    claim = watcher._work_claims.try_claim(path)
    assert claim is not None
    try:
        decoded_key = claim.key
        ctx = _backlog_test_ctx()
        outcome = watcher._handle_decoded_generation(
            claim,
            decoded_key,
            screenshot_mod.DecodeResult(None, False, "decoder gone",
                                       decoder_unavailable=True),
            True,
            ctx,
        )
    finally:
        claim.release()

    assert not outcome.terminate
    assert outcome.stop_scan
    assert outcome.retry_owned_generation is None
    assert ctx.apply_closed
    assert len(failures) == 1
    failed, reason = failures[0]
    assert failed == str(path)
    assert reason.startswith("decoder gone")
    assert "zbar DLL" in reason


def test_backlog_handle_scan_incomplete_defers_and_blocks_authority(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    scheduled: list[Path] = []
    monkeypatch.setattr(
        ScreenshotWatcher,
        "_schedule_incomplete_scan_retry",
        lambda _self, path, _source: scheduled.append(path),
    )
    first = tmp_path / "WoWScrnShot_0001.jpg"
    second = tmp_path / "WoWScrnShot_0002.jpg"
    first.write_bytes(b"transient")
    second.write_bytes(b"transient")
    watcher = ScreenshotWatcher(tmp_path)
    ctx = _backlog_test_ctx()

    for path, expect_stop in ((first, False), (second, False)):
        claim = watcher._work_claims.try_claim(path)
        assert claim is not None
        try:
            outcome = watcher._handle_decoded_generation(
                claim,
                claim.key,
                screenshot_mod.DecodeResult(
                    None, False, "temporary screenshot decode failure",
                    scan_incomplete=True,
                ),
                True,
                ctx,
            )
        finally:
            claim.release()
        assert not outcome.terminate
        assert outcome.stop_scan is expect_stop
        assert outcome.retry_owned_generation is None

    assert ctx.incomplete_scans == 2
    assert ctx.authority_blocked
    assert scheduled == [first, second]
    assert watcher._manual_index.is_deferred(
        screenshot_mod._work_key_from_stat(first, first.stat())
    )

    ctx.incomplete_scans = screenshot_mod._BACKLOG_INCOMPLETE_SCAN_LIMIT - 1
    third = tmp_path / "WoWScrnShot_0003.jpg"
    third.write_bytes(b"transient")
    claim = watcher._work_claims.try_claim(third)
    assert claim is not None
    try:
        limited = watcher._handle_decoded_generation(
            claim,
            claim.key,
            screenshot_mod.DecodeResult(
                None, False, "temporary screenshot decode failure",
                scan_incomplete=True,
            ),
            True,
            ctx,
        )
    finally:
        claim.release()
    assert limited.stop_scan


def test_decoder_unavailable_reason_carries_reinstall_hint():
    reason = screenshot_mod._actionable_decoder_reason(
        "QR decoder unavailable: zbar missing"
    )
    assert reason.startswith("QR decoder unavailable: zbar missing")
    assert "zbar DLL" in reason
    assert screenshot_mod._actionable_decoder_reason(None).startswith(
        "QR decoder unavailable"
    )


def test_live_consecutive_incomplete_scans_emit_single_decoder_failing(
    tmp_path: Path,
):
    path = tmp_path / "WoWScrnShot_0001.jpg"
    path.write_bytes(b"transport")
    watcher = ScreenshotWatcher(tmp_path)
    failures: list[tuple[object, ...]] = []
    watcher.decodeFailed.connect(lambda *args: failures.append(args))
    source = SnapshotSource(mtime_ns=1, file_id=str(path), size=1)
    incomplete = screenshot_mod.DecodeResult(
        None,
        False,
        "temporary screenshot decode failure",
        scan_incomplete=True,
    )
    limit = screenshot_mod._BACKLOG_INCOMPLETE_SCAN_LIMIT
    for _ in range(limit - 1):
        watcher._dispatch_live_decode_result(
            path,
            incomplete,
            source,
            marker_failure_reason="parse failed",
            allow_incomplete_retry=False,
        )
    assert failures == []

    watcher._dispatch_live_decode_result(
        path,
        incomplete,
        source,
        marker_failure_reason="parse failed",
        allow_incomplete_retry=False,
    )
    assert len(failures) == 1
    assert failures[0][0] == str(path)
    assert isinstance(failures[0][1], str)
    assert "decoder keeps failing" in failures[0][1]

    # The streak resets after surfacing: the next incomplete starts a new count.
    watcher._dispatch_live_decode_result(
        path,
        incomplete,
        source,
        marker_failure_reason="parse failed",
        allow_incomplete_retry=False,
    )
    assert len(failures) == 1

    # Any completed scan resets the streak.
    watcher._dispatch_live_decode_result(
        path,
        screenshot_mod.DecodeResult(None, False),
        source,
        marker_failure_reason="parse failed",
        allow_incomplete_retry=False,
    )
    assert watcher._consecutive_incomplete_scans == 0


def test_backlog_logs_remaining_historical_count_when_capped(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    import time

    old_ns = time.time_ns() - 400_000_000_000
    total = screenshot_mod._BACKLOG_HISTORICAL_CLEANUP_LIMIT + 2
    for index in range(total):
        shot = tmp_path / f"WoWScrnShot_hist_{index:04d}.jpg"
        _write_blank_image(shot)
        os.utime(shot, ns=(old_ns, old_ns))
    watcher = ScreenshotWatcher(tmp_path)

    with caplog.at_level(logging.INFO, logger="applicant_scout.screenshot"):
        watcher._scan_recent_backlog()

    assert any(
        "historical screenshots remaining" in record.message
        for record in caplog.records
    )


def test_backlog_handle_owned_generation_rearms_after_barrier(tmp_path: Path):
    path = tmp_path / "WoWScrnShot_older.jpg"
    path.write_bytes(b"owned")
    watcher = ScreenshotWatcher(tmp_path)
    snapshots: list[Snapshot] = []
    watcher.snapshotReceived.connect(snapshots.append)
    claim = watcher._work_claims.try_claim(path)
    assert claim is not None
    try:
        decoded_key = claim.key
        # Newer unresolved barrier: the owned whole snapshot must be
        # preserved (never applied, never deleted) and re-armed for the
        # coalesced rescan after barrier resolution.
        ctx = _backlog_test_ctx(authority_blocked=True)
        outcome = watcher._handle_decoded_generation(
            claim,
            decoded_key,
            screenshot_mod.DecodeResult(
                Snapshot(listing=None, version=None), True
            ),
            True,
            ctx,
        )
    finally:
        claim.release()

    assert not outcome.terminate
    assert not outcome.stop_scan
    assert outcome.retry_owned_generation == decoded_key
    assert snapshots == []
    assert not ctx.apply_closed
    assert path.exists()


def _poison_fragment(*, chunk, chunk_count=1, inner_total_len=2, inner_crc32=0):
    return screenshot_mod.SnapshotFragment(
        stream_id=99,
        generation=7,
        chunk_index=0,
        chunk_count=chunk_count,
        inner_total_len=inner_total_len,
        inner_crc32=inner_crc32,
        chunk=chunk,
        source=screenshot_mod.SnapshotSource(
            mtime_ns=100, file_id="poison.jpg", size=2
        ),
    )


def test_fragment_assembler_short_inner_struct_error_poisons_generation():
    # F8/F9: struct.unpack on a short assembled payload raises struct.error;
    # the completion block must poison the generation with an error reason
    # instead of crashing.
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    outcome = assembler.accept_fragment(
        _poison_fragment(chunk=b"\x00\x00"), Path("poison-0.jpg")
    )

    assert outcome.snapshot is None
    assert outcome.error_reason is not None
    assert outcome.error_reason.startswith("assembled v10 payload is invalid")

    follow_up = assembler.accept_fragment(
        _poison_fragment(chunk=b"\x00\x00"), Path("poison-1.jpg")
    )
    assert follow_up.snapshot is None


def test_fragment_assembler_non_bytes_chunk_type_error_poisons_generation():
    # F8/F9: b"".join on a non-bytes chunk raises TypeError; same poison path.
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    outcome = assembler.accept_fragment(
        _poison_fragment(chunk="ab"),  # type: ignore[arg-type]
        Path("poison-str.jpg"),
    )

    assert outcome.snapshot is None
    assert outcome.error_reason is not None
    assert outcome.error_reason.startswith("assembled v10 payload is invalid")


def test_fragment_assembler_parse_value_error_poisons_generation(monkeypatch):
    # F8/F9: a ValueError from inner parsing must poison the generation too.
    inner = _wrap_payload(_build_body([]))
    fragment = _poison_fragment(
        chunk=inner,
        inner_total_len=len(inner),
        inner_crc32=struct.unpack(">I", inner[-4:])[0],
    )

    def boom(_data):
        raise ValueError("fuzzed inner")

    monkeypatch.setattr(screenshot_mod, "_try_parse_appscout_candidate", boom)
    assembler = screenshot_mod._SnapshotFragmentAssembler()
    outcome = assembler.accept_fragment(fragment, Path("poison-v.jpg"))

    assert outcome.snapshot is None
    assert outcome.error_reason is not None
    assert "invalid" in outcome.error_reason
