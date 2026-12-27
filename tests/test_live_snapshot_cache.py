from __future__ import annotations

from dataclasses import replace
import json
import threading

import pytest

import applicant_scout.live_snapshot_cache as cache_mod
from applicant_scout.__main__ import StateMachine
from applicant_scout.live_snapshot_cache import (
    LIVE_SNAPSHOT_CACHE_FILENAME,
    LIVE_SNAPSHOT_CACHE_TTL_SECONDS,
    LiveSnapshotCacheWriter,
    clear_live_snapshot_if_saved_at,
    live_snapshot_source_identity,
    load_live_snapshot,
    save_live_snapshot,
)
from applicant_scout.screenshot import (
    DecodedApplicant,
    DecodedLeaderKey,
    DecodedListing,
    DecodedRosterMember,
    DecodedVersion,
    Snapshot,
    SnapshotSource,
)
from applicant_scout.state import AppState
from support.snapshot_builders import _live_snapshot


def _cache_path(tmp_path):
    return tmp_path / LIVE_SNAPSHOT_CACHE_FILENAME


def _cache_payload(tmp_path, *, now: float = 100.0) -> dict:
    save_live_snapshot(tmp_path, _live_snapshot(), now=now)
    return json.loads(_cache_path(tmp_path).read_text(encoding="utf-8"))


def _write_cache_payload(tmp_path, payload: dict) -> None:
    _cache_path(tmp_path).write_text(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
        encoding="utf-8",
    )


@pytest.mark.parametrize("transition", ["clear", "invalidate", "source-round-trip"])
def test_snapshot_prepared_before_cache_transition_cannot_replace_newer_snapshot(
    tmp_path, monkeypatch, transition
):
    source_a = live_snapshot_source_identity(tmp_path / "screenshots-a")
    source_b = live_snapshot_source_identity(tmp_path / "screenshots-b")
    writer = LiveSnapshotCacheWriter(tmp_path, source_id=source_a, defer_saves=False)
    old_snapshot = _live_snapshot()
    new_snapshot = replace(old_snapshot, applicants=[])
    original_build = cache_mod._operation_for_snapshot

    def build_with_transition(snap, **kwargs):
        operation = original_build(snap, **kwargs)
        if snap is old_snapshot:
            if transition == "clear":
                assert writer.clear()
            elif transition == "invalidate":
                writer.invalidate()
            else:
                assert writer.rebind_source(source_b)
                assert writer.rebind_source(source_a)
            writer.submit(new_snapshot, now=101.0)
        return operation

    monkeypatch.setattr(cache_mod, "_operation_for_snapshot", build_with_transition)
    writer.submit(old_snapshot, now=100.0)
    assert writer.close()
    restored = load_live_snapshot(tmp_path, expected_source_id=source_a, now=102.0)
    assert restored is not None
    assert restored.saved_at == 101.0
    assert restored.snapshot.applicants == []


def test_save_and_load_live_snapshot_round_trips_without_source(tmp_path):
    snap = _live_snapshot()

    save_live_snapshot(tmp_path, snap, now=100.0)
    restored = load_live_snapshot(tmp_path, now=120.0)

    assert restored is not None
    assert restored.saved_at == 100.0
    assert restored.snapshot.source is None
    assert restored.snapshot.listing == snap.listing
    assert restored.snapshot.version == snap.version
    assert restored.snapshot.applicants == snap.applicants
    assert restored.snapshot.roster == snap.roster
    assert not restored.snapshot.terminal_clear
    assert not restored.snapshot.lfg_unavailable
    assert not restored.snapshot.roster_unavailable
    assert not restored.snapshot.applicants_unavailable


@pytest.mark.parametrize("guard", ["listing", "producer"])
@pytest.mark.parametrize("failure", ["unreadable", "expired-but-locked"])
def test_conditional_cache_clear_retries_after_io_failure(
    tmp_path, monkeypatch, guard, failure,
):
    original = _live_snapshot()
    assert save_live_snapshot(tmp_path, original, now=100.0)
    assert original.listing is not None and original.version is not None
    if guard == "listing":
        incoming = replace(
            original,
            listing=replace(original.listing, key_level=original.listing.key_level + 1),
            applicants=[],
            applicants_unavailable=True,
        )
    else:
        incoming = replace(
            original,
            listing=None,
            version=replace(original.version, player_name="Different-Realm"),
            applicants=[],
            lfg_unavailable=True,
        )
    method = "read_text" if failure == "unreadable" else "unlink"
    now = 101.0 if failure == "unreadable" else 100.0 + LIVE_SNAPSHOT_CACHE_TTL_SECONDS + 1.0
    writer = LiveSnapshotCacheWriter(tmp_path, save_debounce_seconds=3600.0)
    writer.submit(incoming, now=now)
    cache_path = _cache_path(tmp_path)
    path_type = type(cache_path)
    original_method = getattr(path_type, method)

    def fail_cache_access(path, *args, **kwargs):
        if path == cache_path:
            raise PermissionError("temporary cache sharing violation")
        return original_method(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(path_type, method, fail_cache_access)
        assert not writer.flush()
        assert cache_path.exists()

    assert writer.flush()
    assert not cache_path.exists()
    assert writer.close()


@pytest.mark.parametrize("write_mode", ["sync", "writer"])
@pytest.mark.parametrize("operation_kind", ["partial", "clear"])
@pytest.mark.parametrize("now", [float("nan"), pytest.param(10**400, id="oversized-integer")])
def test_invalid_timestamp_preserves_existing_live_snapshot_cache(
    tmp_path,
    write_mode: str,
    operation_kind: str,
    now,
):
    original = _live_snapshot()
    assert save_live_snapshot(tmp_path, original, now=100.0)
    incoming = (
        replace(
            original,
            applicants=[],
            applicants_unavailable=True,
        )
        if operation_kind == "partial"
        else Snapshot(listing=None, version=None, terminal_clear=True)
    )

    if write_mode == "sync":
        assert not save_live_snapshot(tmp_path, incoming, now=now)
    else:
        writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
        writer.submit(incoming, now=now)

    restored = load_live_snapshot(tmp_path, now=101.0)
    assert restored is not None
    assert restored.saved_at == 100.0
    assert restored.snapshot.applicants == original.applicants


def test_sync_and_writer_use_shared_live_snapshot_operation_executor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    calls: list[tuple[object, str]] = []
    perform = cache_mod._perform_live_snapshot_cache_operation

    def track(cache_dir, operation):
        calls.append((cache_dir, operation.kind))
        return perform(cache_dir, operation)

    monkeypatch.setattr(
        cache_mod,
        "_perform_live_snapshot_cache_operation",
        track,
    )
    sync_cache_dir = tmp_path / "sync"
    writer_cache_dir = tmp_path / "writer"

    assert save_live_snapshot(sync_cache_dir, _live_snapshot(), now=100.0)
    writer = LiveSnapshotCacheWriter(writer_cache_dir, defer_saves=False)
    writer.submit(_live_snapshot(), now=100.0)

    assert calls == [
        (sync_cache_dir, "save"),
        (writer_cache_dir, "save"),
    ]


def test_live_snapshot_source_identity_is_lexical_and_canonical(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    monkeypatch.setattr(
        type(tmp_path),
        "resolve",
        lambda *_args, **_kwargs: pytest.fail("source identity must not resolve paths"),
    )
    canonical = tmp_path / "WoW" / "_retail_" / "Screenshots"
    equivalent = canonical / ".." / "Screenshots"

    assert live_snapshot_source_identity(equivalent) == live_snapshot_source_identity(
        canonical
    )


def test_load_live_snapshot_rejects_mismatched_source_and_unscoped_schema(
    tmp_path,
):
    source_a = live_snapshot_source_identity(tmp_path / "A" / "Screenshots")
    source_b = live_snapshot_source_identity(tmp_path / "B" / "Screenshots")
    assert save_live_snapshot(
        tmp_path,
        _live_snapshot(),
        source_id=source_a,
        now=100.0,
    )

    assert (
        load_live_snapshot(
            tmp_path,
            expected_source_id=source_b,
            now=101.0,
        )
        is None
    )
    assert not _cache_path(tmp_path).exists()

    assert save_live_snapshot(
        tmp_path,
        _live_snapshot(),
        source_id=source_a,
        now=102.0,
    )
    payload = json.loads(_cache_path(tmp_path).read_text(encoding="utf-8"))
    payload["schema"] = 1
    payload.pop("source_id")
    _write_cache_payload(tmp_path, payload)

    assert (
        load_live_snapshot(
            tmp_path,
            expected_source_id=source_a,
            now=103.0,
        )
        is None
    )
    assert not _cache_path(tmp_path).exists()


def test_partial_snapshot_from_new_player_cannot_preserve_old_player_cache(tmp_path):
    source_id = live_snapshot_source_identity(tmp_path / "Screenshots")
    original = _live_snapshot()
    assert save_live_snapshot(
        tmp_path,
        original,
        source_id=source_id,
        now=100.0,
    )
    assert original.version is not None
    partial = replace(
        original,
        version=replace(original.version, player_name="Alt-Realm"),
        applicants=[],
        applicants_unavailable=True,
    )

    assert save_live_snapshot(
        tmp_path,
        partial,
        source_id=source_id,
        now=101.0,
    )
    assert (
        load_live_snapshot(
            tmp_path,
            expected_source_id=source_id,
            now=102.0,
        )
        is None
    )


def test_partial_snapshot_from_new_region_cannot_preserve_old_region_cache(tmp_path):
    source_id = live_snapshot_source_identity(tmp_path / "Screenshots")
    original = _live_snapshot()
    assert original.version is not None
    assert save_live_snapshot(
        tmp_path,
        original,
        source_id=source_id,
        now=100.0,
    )
    partial = replace(
        original,
        version=replace(original.version, region_id=1),
        applicants=[],
        applicants_unavailable=True,
    )

    assert save_live_snapshot(
        tmp_path,
        partial,
        source_id=source_id,
        now=101.0,
    )
    assert (
        load_live_snapshot(
            tmp_path,
            expected_source_id=source_id,
            now=102.0,
        )
        is None
    )


def test_restored_snapshot_reenrichment_uses_cached_transport_provenance(tmp_path):
    class MutableReader:
        def __init__(self) -> None:
            self.profile: object | None = type(
                "Profile",
                (),
                {
                    "current_score": 4000,
                    "dungeons": [{"name": "Local Current", "key_level": 20}],
                    "raid_progress": {"M": {"killed": 4, "total": 8}},
                    "has_mplus_profile": True,
                },
            )()

        def lookup_profile(
            self, *_args: object, **_kwargs: object
        ) -> object | None:
            return self.profile

    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    restored = load_live_snapshot(tmp_path, now=101.0)
    assert restored is not None
    reader = MutableReader()
    state = AppState()
    machine = StateMachine(state, rio_reader=reader)

    machine.apply_snapshot(restored.snapshot)

    applicant = state.applicants["42:1"]
    member = state.party_members["tank-realm"]
    assert applicant.score == 4000
    assert member.score == 4000

    reader.profile = None
    machine._reenrich_local_rio_rows()

    assert applicant.score == 3100
    assert applicant.rio_profile is True
    assert applicant.rio_dungeons == [
        {"name": "Theater of Pain", "key_level": 14}
    ]
    assert member.score == 3000
    assert member.rio_profile is False
    assert member.rio_dungeons == []


def test_load_live_snapshot_rejects_and_removes_expired_snapshot(tmp_path):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)

    restored = load_live_snapshot(
        tmp_path,
        now=100.0 + LIVE_SNAPSHOT_CACHE_TTL_SECONDS + 0.1,
    )

    assert restored is None
    assert not (tmp_path / LIVE_SNAPSHOT_CACHE_FILENAME).exists()


def test_save_live_snapshot_ignores_partial_snapshot_without_clearing_previous(tmp_path):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    partial = Snapshot(
        listing=None,
        version=DecodedVersion("0.4.3", "12.0.5", 3, "Host-Realm"),
        lfg_unavailable=True,
    )

    save_live_snapshot(tmp_path, partial, now=110.0)
    restored = load_live_snapshot(tmp_path, now=120.0)

    assert restored is not None
    assert restored.saved_at == 100.0


def test_save_live_snapshot_ignores_roster_unavailable_without_clearing_previous(
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    partial = Snapshot(
        listing=_live_snapshot().listing,
        version=DecodedVersion("0.4.3", "12.0.5", 3, "Host-Realm"),
        applicants=[
            DecodedApplicant(
                applicant_id=99,
                member_idx=1,
                class_id=8,
                spec_id=64,
                ilvl=281,
                score=2444,
                role=2,
                name="Fresh-Realm",
            )
        ],
        roster=[],
        roster_unavailable=True,
    )

    save_live_snapshot(tmp_path, partial, now=110.0)
    restored = load_live_snapshot(tmp_path, now=120.0)

    assert restored is not None
    assert restored.saved_at == 100.0
    assert restored.snapshot.applicants[0].name == "Healer-Realm"


def test_applicant_partial_preserves_only_same_listing_cache_context(tmp_path):
    original = _live_snapshot()
    save_live_snapshot(tmp_path, original, now=100.0)
    same_context = Snapshot(
        listing=original.listing,
        version=original.version,
        applicants_unavailable=True,
    )

    assert save_live_snapshot(tmp_path, same_context, now=110.0)
    restored = load_live_snapshot(tmp_path, now=111.0)
    assert restored is not None
    assert restored.saved_at == 100.0

    assert original.listing is not None
    changed_listing = replace(original.listing, key_level=15)
    changed_context = replace(same_context, listing=changed_listing)

    assert save_live_snapshot(tmp_path, changed_context, now=112.0)
    assert load_live_snapshot(tmp_path, now=113.0) is None


def test_deferred_writer_context_checks_preserve_clear_and_matching_save(tmp_path):
    original = _live_snapshot()
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    same_context_partial = Snapshot(
        listing=original.listing,
        version=original.version,
        applicants_unavailable=True,
    )

    writer.submit(original, now=100.0)
    writer.submit(same_context_partial, now=101.0)
    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=102.0)
    assert restored is not None
    assert restored.saved_at == 100.0

    writer.submit(Snapshot(listing=None, version=None, terminal_clear=True), now=103.0)
    writer.submit(same_context_partial, now=104.0)
    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=105.0) is None


def test_deferred_writer_recovers_after_timer_start_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    timers: list[object] = []

    class FakeTimer:
        def __init__(self, _delay: float, _callback) -> None:
            self.daemon = False
            self.cancelled = False
            timers.append(self)

        def start(self) -> None:
            if len(timers) == 1:
                raise RuntimeError("timer thread unavailable")

        def cancel(self) -> None:
            self.cancelled = True

    monkeypatch.setattr(cache_mod.threading, "Timer", FakeTimer)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    first = _live_snapshot()
    assert first.listing is not None

    with pytest.raises(RuntimeError, match="timer thread unavailable"):
        writer.submit(first, now=100.0)

    assert writer._timer is None
    assert writer._pending is not None
    writer.submit(replace(first, listing=replace(first.listing, key_level=15)), now=101.0)

    assert len(timers) == 2
    assert writer._timer is timers[1]
    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=102.0)
    assert restored is not None
    assert restored.snapshot.listing is not None
    assert restored.snapshot.listing.key_level == 15


def test_save_live_snapshot_clears_on_terminal_clear_or_no_listing(tmp_path):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    save_live_snapshot(
        tmp_path,
        Snapshot(listing=None, version=None, terminal_clear=True),
        now=110.0,
    )

    assert load_live_snapshot(tmp_path, now=111.0) is None

    save_live_snapshot(tmp_path, _live_snapshot(), now=120.0)
    save_live_snapshot(tmp_path, Snapshot(listing=None, version=None), now=121.0)

    assert load_live_snapshot(tmp_path, now=122.0) is None


def test_load_live_snapshot_rejects_malformed_or_non_live_payload(tmp_path):
    path = tmp_path / LIVE_SNAPSHOT_CACHE_FILENAME
    path.write_text("{not json", encoding="utf-8")

    assert load_live_snapshot(tmp_path, now=100.0) is None
    assert not path.exists()

    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "saved_at": 100.0,
                "snapshot": {
                    "listing": None,
                    "version": None,
                    "leader_key": None,
                    "applicants": [],
                    "roster": [],
                    "terminal_clear": False,
                    "lfg_unavailable": False,
                },
            }
        ),
        encoding="utf-8",
    )

    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert not path.exists()


def test_load_live_snapshot_rejects_wrong_scalar_types_from_disk(tmp_path):
    payload = _cache_payload(tmp_path)
    payload["snapshot"]["applicants"][0]["spec_id"] = "270"
    _write_cache_payload(tmp_path, payload)

    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert not _cache_path(tmp_path).exists()

    payload = _cache_payload(tmp_path)
    payload["snapshot"]["applicants"][0]["rio_profile"] = "false"
    _write_cache_payload(tmp_path, payload)

    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert not _cache_path(tmp_path).exists()


@pytest.mark.parametrize("saved_at", [float("nan"), float("inf"), 130.0, pytest.param(10**400, id="oversized-integer")])
def test_load_live_snapshot_rejects_nonfinite_or_future_saved_at(tmp_path, saved_at):
    payload = _cache_payload(tmp_path)
    payload["saved_at"] = saved_at
    _write_cache_payload(tmp_path, payload)

    assert load_live_snapshot(tmp_path, now=100.0) is None
    assert not _cache_path(tmp_path).exists()


def test_load_live_snapshot_rejects_invalid_utf8_cache_file(tmp_path):
    _cache_path(tmp_path).write_bytes(b"\xff\xfe\x00")

    assert load_live_snapshot(tmp_path, now=100.0) is None
    assert not _cache_path(tmp_path).exists()


def test_load_live_snapshot_requires_explicit_applicant_and_roster_arrays(tmp_path):
    payload = _cache_payload(tmp_path)
    del payload["snapshot"]["applicants"]
    _write_cache_payload(tmp_path, payload)

    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert not _cache_path(tmp_path).exists()

    payload = _cache_payload(tmp_path)
    del payload["snapshot"]["roster"]
    _write_cache_payload(tmp_path, payload)

    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert not _cache_path(tmp_path).exists()


def test_load_live_snapshot_rejects_malformed_rio_dungeons_from_disk(tmp_path):
    payload = _cache_payload(tmp_path)
    payload["snapshot"]["applicants"][0]["rio_dungeons"] = ["Theater of Pain"]
    _write_cache_payload(tmp_path, payload)

    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert not _cache_path(tmp_path).exists()


def test_load_live_snapshot_rejects_placeholder_partial_surfaces(tmp_path):
    snap = _live_snapshot()
    placeholder_applicant = replace(
        snap.applicants[0],
        applicant_id=43,
        member_idx=1,
        name="UNKNOWNOBJECT",
    )
    placeholder_roster = replace(
        snap.roster[0],
        unit_index=2,
        name="Unknown-Realm",
    )
    snap = replace(
        snap,
        applicants=[snap.applicants[0], placeholder_applicant],
        roster=[snap.roster[0], placeholder_roster],
    )

    save_live_snapshot(tmp_path, snap, now=100.0)
    restored = load_live_snapshot(tmp_path, now=101.0)

    assert restored is None
    assert not _cache_path(tmp_path).exists()


def test_load_live_snapshot_rejects_duplicate_real_identities(tmp_path):
    snap = _live_snapshot()
    duplicate = replace(snap.applicants[0])
    snap = replace(snap, applicants=[snap.applicants[0], duplicate])
    save_live_snapshot(tmp_path, snap, now=100.0)

    assert load_live_snapshot(tmp_path, now=101.0) is None
    assert not _cache_path(tmp_path).exists()


def test_clear_live_snapshot_if_saved_at_preserves_newer_snapshot(tmp_path):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    save_live_snapshot(tmp_path, _live_snapshot(), now=120.0)

    assert not clear_live_snapshot_if_saved_at(tmp_path, 100.0)
    restored = load_live_snapshot(tmp_path, now=121.0)

    assert restored is not None
    assert restored.saved_at == 120.0


def test_clear_live_snapshot_if_saved_at_serializes_newer_writer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    original_clear = cache_mod.clear_live_snapshot
    clear_entered = threading.Event()
    release_clear = threading.Event()
    writer_started = threading.Event()
    clear_result: list[bool] = []

    def paused_clear(cache_dir) -> bool:
        clear_entered.set()
        assert release_clear.wait(timeout=2.0)
        return original_clear(cache_dir)

    def clear_old_snapshot() -> None:
        clear_result.append(clear_live_snapshot_if_saved_at(tmp_path, 100.0))

    def save_new_snapshot() -> None:
        writer_started.set()
        assert save_live_snapshot(tmp_path, _live_snapshot(), now=101.0)

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", paused_clear)
    clear_thread = threading.Thread(target=clear_old_snapshot)
    clear_thread.start()
    assert clear_entered.wait(timeout=2.0)

    writer_thread = threading.Thread(target=save_new_snapshot)
    writer_thread.start()
    assert writer_started.wait(timeout=2.0)
    release_clear.set()
    clear_thread.join(timeout=2.0)
    writer_thread.join(timeout=2.0)

    assert not clear_thread.is_alive()
    assert not writer_thread.is_alive()
    assert clear_result == [True]
    restored = load_live_snapshot(tmp_path, now=102.0)
    assert restored is not None
    assert restored.saved_at == 101.0


def test_clear_live_snapshot_if_saved_at_removes_matching_snapshot(tmp_path):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)

    assert clear_live_snapshot_if_saved_at(tmp_path, 100.0)
    assert not _cache_path(tmp_path).exists()


def test_live_snapshot_writer_suppresses_bounded_source_only_resend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    original_save = cache_mod._save_live_snapshot_content
    save_times: list[float | None] = []

    def counting_save(cache_dir, content, *, saved_at):
        save_times.append(saved_at)
        return original_save(cache_dir, content, saved_at=saved_at)

    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", counting_save)
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
    first = _live_snapshot()
    resend = replace(
        first,
        source=SnapshotSource(
            mtime_ns=456,
            file_id="WoWScrnShot-resend.jpg",
            size=456,
        ),
    )

    writer.submit(first, now=100.0)
    writer.submit(resend, now=100.5)

    assert save_times == [100.0]
    restored = load_live_snapshot(tmp_path, now=101.0)
    assert restored is not None
    assert restored.saved_at == 100.0

    writer.submit(resend, now=103.0)

    assert save_times == [100.0, 103.0]
    refreshed = load_live_snapshot(tmp_path, now=104.0)
    assert refreshed is not None
    assert refreshed.saved_at == 103.0


def test_live_snapshot_writer_duplicate_suppression_resets_after_clear_and_invalidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    original_save = cache_mod._save_live_snapshot_content
    save_times: list[float | None] = []

    def counting_save(cache_dir, content, *, saved_at):
        save_times.append(saved_at)
        return original_save(cache_dir, content, saved_at=saved_at)

    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", counting_save)
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
    snapshot = _live_snapshot()

    writer.submit(snapshot, now=100.0)
    writer.submit(Snapshot(listing=None, version=None), now=100.1)
    writer.submit(snapshot, now=100.2)
    writer.invalidate()
    writer.submit(snapshot, now=100.3)

    assert save_times == [100.0, 100.2, 100.3]


def test_live_snapshot_writer_rebind_drops_pending_old_source_and_resets_dedup(
    tmp_path,
):
    source_a = live_snapshot_source_identity(tmp_path / "A" / "Screenshots")
    source_b = live_snapshot_source_identity(tmp_path / "B" / "Screenshots")
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        source_id=source_a,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    snapshot = _live_snapshot()
    writer.submit(snapshot, now=100.0)

    assert writer.rebind_source(source_b)
    assert writer.source_id == source_b
    assert writer.flush()
    assert not _cache_path(tmp_path).exists()

    writer.submit(snapshot, now=100.1)
    assert writer.flush()
    restored = load_live_snapshot(
        tmp_path,
        expected_source_id=source_b,
        now=101.0,
    )
    assert restored is not None
    assert restored.source_id == source_b


def test_live_snapshot_writer_rebind_waits_for_in_flight_old_source_then_clears(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    source_a = live_snapshot_source_identity(tmp_path / "A" / "Screenshots")
    source_b = live_snapshot_source_identity(tmp_path / "B" / "Screenshots")
    started = threading.Event()
    release = threading.Event()
    rebound = threading.Event()
    original_save = cache_mod._save_live_snapshot_content

    def slow_save(cache_dir, content, *, saved_at):
        started.set()
        assert release.wait(timeout=2.0)
        return original_save(cache_dir, content, saved_at=saved_at)

    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", slow_save)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        source_id=source_a,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)
    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    rebind_thread = threading.Thread(
        target=lambda: (writer.rebind_source(source_b), rebound.set())
    )
    rebind_thread.start()
    assert not rebound.wait(timeout=0.05)
    release.set()
    flush_thread.join(timeout=2.0)
    rebind_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert not rebind_thread.is_alive()
    assert rebound.is_set()
    assert writer.source_id == source_b
    assert not _cache_path(tmp_path).exists()


def test_live_snapshot_writer_retries_failed_rebind_clear_after_source_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    source_a = live_snapshot_source_identity(tmp_path / "A" / "Screenshots")
    source_b = live_snapshot_source_identity(tmp_path / "B" / "Screenshots")
    assert save_live_snapshot(
        tmp_path,
        _live_snapshot(),
        source_id=source_a,
        now=100.0,
    )
    original_clear = cache_mod.clear_live_snapshot
    calls = 0

    def flaky_clear(cache_dir):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return False
        return original_clear(cache_dir)

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", flaky_clear)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        source_id=source_a,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    assert writer.rebind_source(source_b)
    assert writer.rebind_source(source_a)
    assert writer.flush()

    assert calls == 3
    assert not _cache_path(tmp_path).exists()
    assert (
        load_live_snapshot(tmp_path, expected_source_id=source_a, now=101.0)
        is None
    )


def test_live_snapshot_writer_new_source_save_wins_over_failed_rebind_clear(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    source_a = live_snapshot_source_identity(tmp_path / "A" / "Screenshots")
    source_b = live_snapshot_source_identity(tmp_path / "B" / "Screenshots")
    assert save_live_snapshot(
        tmp_path,
        _live_snapshot(),
        source_id=source_a,
        now=100.0,
    )
    started = threading.Event()
    release = threading.Event()

    def blocked_failed_clear(_cache_dir):
        started.set()
        assert release.wait(timeout=2.0)
        return False

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", blocked_failed_clear)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        source_id=source_a,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    rebind_thread = threading.Thread(target=lambda: writer.rebind_source(source_b))
    rebind_thread.start()
    assert started.wait(timeout=2.0)

    snapshot_b = _live_snapshot()
    snapshot_b = replace(
        snapshot_b,
        applicants=[replace(snapshot_b.applicants[0], name="Fresh-Realm")],
    )
    writer.submit(snapshot_b, now=120.0)
    release.set()
    rebind_thread.join(timeout=2.0)

    assert not rebind_thread.is_alive()
    assert writer.flush()
    restored = load_live_snapshot(
        tmp_path,
        expected_source_id=source_b,
        now=121.0,
    )
    assert restored is not None
    assert restored.saved_at == 120.0
    assert restored.snapshot.applicants[0].name == "Fresh-Realm"


def test_live_snapshot_writer_partial_snapshot_does_not_cancel_pending_full_save(tmp_path):
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)
    writer.submit(
        Snapshot(
            listing=None,
            version=DecodedVersion("0.4.3", "12.0.5", 3, "Host-Realm"),
            lfg_unavailable=True,
        ),
        now=110.0,
    )

    writer.flush()
    restored = load_live_snapshot(tmp_path, now=111.0)

    assert restored is not None
    assert restored.saved_at == 100.0


def test_live_snapshot_writer_context_conflict_clears_older_disk_cache(
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert save_live_snapshot(tmp_path, disk_snapshot, now=100.0)
    assert disk_snapshot.listing is not None
    pending_snapshot = replace(
        disk_snapshot,
        listing=replace(
            disk_snapshot.listing,
            key_level=15,
            listing_name="+15 push",
        ),
    )
    partial_disk_context = replace(
        disk_snapshot,
        applicants=[],
        applicants_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(pending_snapshot, now=110.0)
    writer.submit(partial_disk_context, now=120.0)

    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=121.0) is None


def test_live_snapshot_writer_producer_conflict_clears_older_disk_cache(
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert save_live_snapshot(tmp_path, disk_snapshot, now=100.0)
    assert disk_snapshot.version is not None
    pending_snapshot = replace(
        disk_snapshot,
        version=replace(disk_snapshot.version, player_name="Alt-Realm"),
    )
    partial_disk_producer = replace(
        disk_snapshot,
        applicants=[],
        roster=[],
        lfg_unavailable=True,
        applicants_unavailable=True,
        roster_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(pending_snapshot, now=110.0)
    writer.submit(partial_disk_producer, now=120.0)

    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=121.0) is None


@pytest.mark.parametrize("placeholder_name", ["?", "unknown", "UnknownObject-Realm"])
def test_live_snapshot_writer_placeholder_producer_preserves_pending_full_save(
    tmp_path,
    placeholder_name: str,
):
    full = _live_snapshot()
    assert full.version is not None
    restricted = replace(
        full,
        listing=None,
        version=replace(full.version, player_name=placeholder_name),
        applicants=[],
        roster=[],
        lfg_unavailable=True,
        applicants_unavailable=True,
        roster_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(full, now=100.0)
    writer.submit(restricted, now=101.0)

    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=102.0)
    assert restored is not None
    assert restored.saved_at == 100.0
    assert restored.snapshot == replace(full, source=None)


def test_live_snapshot_writer_same_context_partial_preserves_pending_full_save(
    tmp_path,
):
    pending_snapshot = _live_snapshot()
    partial_same_context = replace(
        pending_snapshot,
        applicants=[],
        applicants_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(pending_snapshot, now=100.0)
    writer.submit(partial_same_context, now=110.0)

    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=111.0)
    assert restored is not None
    assert restored.saved_at == 100.0
    assert restored.snapshot.applicants == pending_snapshot.applicants


def test_live_snapshot_writer_new_region_partial_clears_pending_full_save(
    tmp_path,
):
    pending_snapshot = _live_snapshot()
    assert pending_snapshot.version is not None
    partial_new_region = replace(
        pending_snapshot,
        version=replace(pending_snapshot.version, region_id=1),
        applicants=[],
        applicants_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(pending_snapshot, now=100.0)
    writer.submit(partial_new_region, now=110.0)

    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=111.0) is None


def test_live_snapshot_writer_context_checks_cannot_restore_older_context(
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert save_live_snapshot(tmp_path, disk_snapshot, now=100.0)
    assert disk_snapshot.listing is not None
    partial_new_context = replace(
        disk_snapshot,
        listing=replace(
            disk_snapshot.listing,
            key_level=15,
            listing_name="+15 push",
        ),
        applicants=[],
        applicants_unavailable=True,
    )
    partial_disk_context = replace(
        disk_snapshot,
        applicants=[],
        applicants_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(partial_new_context, now=110.0)
    writer.submit(partial_disk_context, now=120.0)

    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=121.0) is None


def test_live_snapshot_writer_producer_checks_cannot_restore_older_producer(
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert save_live_snapshot(tmp_path, disk_snapshot, now=100.0)
    assert disk_snapshot.version is not None
    partial_new_producer = replace(
        disk_snapshot,
        listing=None,
        version=replace(disk_snapshot.version, player_name="Alt-Realm"),
        applicants=[],
        roster=[],
        lfg_unavailable=True,
        applicants_unavailable=True,
        roster_unavailable=True,
    )
    partial_disk_producer = replace(
        partial_new_producer,
        version=disk_snapshot.version,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(partial_new_producer, now=110.0)
    writer.submit(partial_disk_producer, now=120.0)

    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=121.0) is None


@pytest.mark.parametrize(
    ("first", "second", "keep"),
    [
        (("Alt-Realm", 3), ("?", 3), False),
        (("Host-Other", 3), ("Host", 3), False),
        (("Host-Realm", 1), ("Host-Realm", 0), False),
        (("Host-Other", 0), ("Host", 3), False),
        (("Host", 1), ("Host-Realm", 0), False),
        (("Host-Realm", 0), ("Host", 3), True),
        (("?", 1), ("Host-Realm", 3), True),
    ],
)
def test_deferred_producer_checks_preserve_known_identity_fields(
    tmp_path, first, second, keep,
):
    disk = _live_snapshot()
    assert disk.version is not None
    assert save_live_snapshot(tmp_path, disk, now=100.0)
    writer = LiveSnapshotCacheWriter(
        tmp_path, defer_saves=True, save_debounce_seconds=60.0,
    )
    for now, (name, region) in enumerate((first, second), 101):
        writer.submit(
            Snapshot(
                listing=None,
                version=replace(disk.version, player_name=name, region_id=region),
                lfg_unavailable=True,
                applicants_unavailable=True,
                roster_unavailable=True,
            ),
            now=now,
        )
    assert writer.flush()
    assert (load_live_snapshot(tmp_path, now=103.0) is not None) is keep


def test_live_snapshot_writer_repeated_same_context_check_preserves_disk_cache(
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert save_live_snapshot(tmp_path, disk_snapshot, now=100.0)
    partial_same_context = replace(
        disk_snapshot,
        applicants=[],
        applicants_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(partial_same_context, now=110.0)
    writer.submit(partial_same_context, now=120.0)

    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=121.0)
    assert restored is not None
    assert restored.saved_at == 100.0


def test_live_snapshot_writer_mixed_partial_guards_clear_unproven_disk_cache(
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert save_live_snapshot(tmp_path, disk_snapshot, now=100.0)
    partial_same_context = replace(
        disk_snapshot,
        applicants=[],
        applicants_unavailable=True,
    )
    partial_same_producer = replace(
        disk_snapshot,
        listing=None,
        applicants=[],
        roster=[],
        lfg_unavailable=True,
        applicants_unavailable=True,
        roster_unavailable=True,
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(partial_same_context, now=110.0)
    writer.submit(partial_same_producer, now=120.0)

    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=121.0) is None


@pytest.mark.parametrize("save_succeeds", [False, True])
def test_live_snapshot_writer_in_flight_save_then_context_conflict_clears(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    save_succeeds: bool,
):
    disk_snapshot = _live_snapshot()
    assert disk_snapshot.listing is not None
    pending_snapshot = replace(
        disk_snapshot,
        listing=replace(
            disk_snapshot.listing,
            key_level=15,
            listing_name="+15 push",
        ),
    )
    partial_disk_context = replace(
        disk_snapshot,
        applicants=[],
        applicants_unavailable=True,
    )
    started = threading.Event()
    release = threading.Event()
    original_save = cache_mod._save_live_snapshot_content

    def blocked_save(cache_dir, content, *, saved_at):
        started.set()
        assert release.wait(timeout=2.0)
        if not save_succeeds:
            return False
        return original_save(cache_dir, content, saved_at=saved_at)

    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(disk_snapshot, now=100.0)
    assert writer.flush()
    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", blocked_save)
    writer.submit(pending_snapshot, now=110.0)
    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    writer.submit(partial_disk_context, now=120.0)
    release.set()
    flush_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert writer.flush()
    assert load_live_snapshot(tmp_path, now=121.0) is None


def test_live_snapshot_writer_in_flight_save_does_not_hide_newer_full_duplicate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert disk_snapshot.listing is not None
    in_flight_snapshot = replace(
        disk_snapshot,
        listing=replace(
            disk_snapshot.listing,
            key_level=15,
            listing_name="+15 push",
        ),
    )
    started = threading.Event()
    release = threading.Event()
    original_save = cache_mod._save_live_snapshot_content

    def blocked_save(cache_dir, content, *, saved_at):
        started.set()
        assert release.wait(timeout=2.0)
        return original_save(cache_dir, content, saved_at=saved_at)

    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(disk_snapshot, now=100.0)
    assert writer.flush()
    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", blocked_save)
    writer.submit(in_flight_snapshot, now=100.5)
    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    writer.submit(disk_snapshot, now=101.0)
    release.set()
    flush_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=102.0)
    assert restored is not None
    assert restored.saved_at == 101.0
    assert restored.snapshot.listing == disk_snapshot.listing


def test_live_snapshot_writer_valid_recovery_replaces_conflict_clear(
    tmp_path,
):
    disk_snapshot = _live_snapshot()
    assert save_live_snapshot(tmp_path, disk_snapshot, now=100.0)
    assert disk_snapshot.listing is not None
    pending_snapshot = replace(
        disk_snapshot,
        listing=replace(
            disk_snapshot.listing,
            key_level=15,
            listing_name="+15 push",
        ),
    )
    partial_disk_context = replace(
        disk_snapshot,
        applicants=[],
        applicants_unavailable=True,
    )
    recovered_snapshot = replace(
        disk_snapshot,
        applicants=[replace(disk_snapshot.applicants[0], name="Fresh-Realm")],
    )
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(pending_snapshot, now=110.0)
    writer.submit(partial_disk_context, now=120.0)
    writer.submit(recovered_snapshot, now=130.0)

    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=131.0)
    assert restored is not None
    assert restored.saved_at == 130.0
    assert restored.snapshot.applicants[0].name == "Fresh-Realm"


def test_live_snapshot_writer_identity_changing_partial_clears_old_producer(
    tmp_path,
):
    assert save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
    writer.submit(
        Snapshot(
            listing=None,
            version=DecodedVersion("0.4.3", "12.0.5", 3, "Host-OtherRealm"),
            lfg_unavailable=True,
            roster_unavailable=True,
            applicants_unavailable=True,
        ),
        now=101.0,
    )

    assert load_live_snapshot(tmp_path, now=102.0) is None


def test_live_snapshot_writer_clear_wins_over_pending_save(tmp_path):
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)
    writer.submit(Snapshot(listing=None, version=None), now=101.0)

    writer.flush()

    assert load_live_snapshot(tmp_path, now=102.0) is None
    assert not _cache_path(tmp_path).exists()


def test_live_snapshot_writer_save_after_clear_persists_newer_snapshot(tmp_path):
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(Snapshot(listing=None, version=None), now=100.0)
    writer.submit(_live_snapshot(), now=120.0)

    writer.flush()
    restored = load_live_snapshot(tmp_path, now=121.0)

    assert restored is not None
    assert restored.saved_at == 120.0


def test_live_snapshot_writer_retries_failed_save_on_next_flush(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    original_write = cache_mod.atomic_write_text
    calls = 0

    def flaky_write(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("locked")
        return original_write(*args, **kwargs)

    monkeypatch.setattr(cache_mod, "atomic_write_text", flaky_write)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)

    writer.flush()
    assert not _cache_path(tmp_path).exists()

    writer.flush()
    restored = load_live_snapshot(tmp_path, now=101.0)

    assert calls == 2
    assert restored is not None
    assert restored.saved_at == 100.0


def test_live_snapshot_writer_materializes_content_once_across_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    original_snapshot_to_dict = cache_mod._snapshot_to_dict
    original_write = cache_mod.atomic_write_text
    conversions = 0
    writes = 0

    def counting_snapshot_to_dict(snapshot):
        nonlocal conversions
        conversions += 1
        return original_snapshot_to_dict(snapshot)

    def flaky_write(*args, **kwargs):
        nonlocal writes
        writes += 1
        if writes == 1:
            raise OSError("locked")
        return original_write(*args, **kwargs)

    monkeypatch.setattr(cache_mod, "_snapshot_to_dict", counting_snapshot_to_dict)
    monkeypatch.setattr(cache_mod, "atomic_write_text", flaky_write)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )

    writer.submit(_live_snapshot(), now=100.0)
    assert not writer.flush()
    assert writer.flush()

    assert conversions == 1
    assert writes == 2
    restored = load_live_snapshot(tmp_path, now=101.0)
    assert restored is not None
    assert restored.saved_at == 100.0


def test_live_snapshot_writer_invalidate_waits_for_in_flight_save(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    started = threading.Event()
    release = threading.Event()
    invalidate_returned = threading.Event()
    original_save = cache_mod._save_live_snapshot_content

    def slow_save(cache_dir, content, *, saved_at):
        started.set()
        assert release.wait(timeout=2.0)
        return original_save(cache_dir, content, saved_at=saved_at)

    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", slow_save)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)

    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    invalidate_thread = threading.Thread(
        target=lambda: (writer.invalidate(), invalidate_returned.set())
    )
    invalidate_thread.start()
    assert not invalidate_returned.wait(timeout=0.05)

    release.set()
    flush_thread.join(timeout=2.0)
    invalidate_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert not invalidate_thread.is_alive()
    assert invalidate_returned.is_set()


def test_live_snapshot_writer_clear_waits_for_in_flight_save_then_removes_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    started = threading.Event()
    release = threading.Event()
    clear_returned = threading.Event()
    clear_results: list[bool] = []
    original_save = cache_mod._save_live_snapshot_content

    def slow_save(cache_dir, content, *, saved_at):
        started.set()
        assert release.wait(timeout=2.0)
        return original_save(cache_dir, content, saved_at=saved_at)

    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", slow_save)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)

    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    clear_thread = threading.Thread(
        target=lambda: (clear_results.append(writer.clear()), clear_returned.set())
    )
    clear_thread.start()
    assert not clear_returned.wait(timeout=0.05)

    release.set()
    flush_thread.join(timeout=2.0)
    clear_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert not clear_thread.is_alive()
    assert clear_results == [True]
    assert not _cache_path(tmp_path).exists()


def test_live_snapshot_writer_invalidate_drops_failed_in_flight_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    started = threading.Event()
    release = threading.Event()
    invalidate_returned = threading.Event()
    calls = 0
    original_save = cache_mod._save_live_snapshot_content

    def failing_save(_cache_dir, _content, *, saved_at):
        nonlocal calls
        assert saved_at == 100.0
        calls += 1
        started.set()
        assert release.wait(timeout=2.0)
        return False

    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", failing_save)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(_live_snapshot(), now=100.0)

    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    invalidate_thread = threading.Thread(
        target=lambda: (writer.invalidate(), invalidate_returned.set())
    )
    invalidate_thread.start()
    assert not invalidate_returned.wait(timeout=0.05)

    release.set()
    flush_thread.join(timeout=2.0)
    invalidate_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert not invalidate_thread.is_alive()
    assert invalidate_returned.is_set()
    assert writer.flush()
    assert calls == 1

    monkeypatch.setattr(cache_mod, "_save_live_snapshot_content", original_save)
    writer.submit(_live_snapshot(), now=120.0)
    assert writer.flush()
    restored = load_live_snapshot(tmp_path, now=121.0)
    assert restored is not None
    assert restored.saved_at == 120.0


def test_live_snapshot_writer_retries_failed_clear_on_next_flush(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    original_clear = cache_mod.clear_live_snapshot
    calls = 0

    def flaky_clear(cache_dir):
        nonlocal calls
        calls += 1
        if calls == 1:
            return False
        return original_clear(cache_dir)

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", flaky_clear)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(Snapshot(listing=None, version=None), now=101.0)

    writer.flush()
    assert _cache_path(tmp_path).exists()

    writer.flush()

    assert calls == 2
    assert not _cache_path(tmp_path).exists()


def test_live_snapshot_writer_close_waits_for_dequeued_failed_clear_and_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    started = threading.Event()
    release = threading.Event()
    close_returned = threading.Event()
    original_clear = cache_mod.clear_live_snapshot
    close_results: list[bool] = []
    calls = 0

    def blocked_flaky_clear(cache_dir):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            assert release.wait(timeout=2.0)
            return False
        return original_clear(cache_dir)

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", blocked_flaky_clear)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(Snapshot(listing=None, version=None), now=101.0)

    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    close_thread = threading.Thread(
        target=lambda: (close_results.append(writer.close()), close_returned.set())
    )
    close_thread.start()
    try:
        assert not close_returned.wait(timeout=0.05)
    finally:
        release.set()
    flush_thread.join(timeout=2.0)
    close_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    assert not close_thread.is_alive()
    assert close_results == [True]
    assert calls == 2
    assert load_live_snapshot(tmp_path, now=102.0) is None


def test_live_snapshot_writer_close_retries_once_on_quit_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    original_clear = cache_mod.clear_live_snapshot
    calls = 0

    def flaky_clear(cache_dir):
        nonlocal calls
        calls += 1
        if calls == 1:
            return False
        return original_clear(cache_dir)

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", flaky_clear)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(Snapshot(listing=None, version=None), now=101.0)

    # M7 (unified with CharacterCache.close): the quit path retries once, so
    # a transient failure is still persisted instead of requeued.
    assert writer.close()
    assert calls == 2
    assert load_live_snapshot(tmp_path, now=102.0) is None


def test_live_snapshot_writer_close_requeues_twice_failed_operation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    original_clear = cache_mod.clear_live_snapshot
    calls = 0

    def always_failing_clear(_cache_dir):
        nonlocal calls
        calls += 1
        return False

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", always_failing_clear)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
    )
    writer.submit(Snapshot(listing=None, version=None), now=101.0)

    # Exactly one bounded retry; the twice-failed operation is requeued, so
    # a later close() still gets its chance instead of losing the write.
    assert not writer.close()
    assert calls == 2
    monkeypatch.setattr(cache_mod, "clear_live_snapshot", original_clear)
    assert writer.close()
    assert load_live_snapshot(tmp_path, now=102.0) is None


def test_live_snapshot_writer_close_times_out_but_can_finish_later(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    started = threading.Event()
    release = threading.Event()
    original_clear = cache_mod.clear_live_snapshot
    calls = 0

    def blocked_flaky_clear(cache_dir):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            assert release.wait(timeout=2.0)
            return False
        return original_clear(cache_dir)

    monkeypatch.setattr(cache_mod, "clear_live_snapshot", blocked_flaky_clear)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
        close_timeout_seconds=0.05,
    )
    writer.submit(Snapshot(listing=None, version=None), now=101.0)
    flush_thread = threading.Thread(target=writer.flush)
    flush_thread.start()
    assert started.wait(timeout=2.0)

    try:
        assert not writer.close()
        assert flush_thread.is_alive()
    finally:
        release.set()
    flush_thread.join(timeout=2.0)

    assert not flush_thread.is_alive()
    monkeypatch.setattr(writer, "_close_timeout_seconds", 2.0)
    assert writer.close()
    assert calls == 2
    assert load_live_snapshot(tmp_path, now=102.0) is None


def test_live_snapshot_close_uses_new_deadline_after_joining_expired_worker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    save_live_snapshot(tmp_path, _live_snapshot(), now=100.0)
    writer = LiveSnapshotCacheWriter(
        tmp_path,
        defer_saves=True,
        save_debounce_seconds=60.0,
        close_timeout_seconds=0.5,
    )
    writer.submit(Snapshot(listing=None, version=None), now=101.0)
    stale_started = threading.Event()
    release_stale = threading.Event()
    join_entered = threading.Event()
    original_finish = writer._finish_close
    results: list[bool] = []

    def delay_first_worker(deadline):
        stale_started.set()
        assert release_stale.wait(timeout=5.0)
        original_finish(deadline)

    monkeypatch.setattr(writer, "_finish_close", delay_first_worker)
    retry = None
    try:
        assert writer.close() is False
        assert stale_started.wait(timeout=2.0)
        stale = writer._close_worker
        assert stale is not None
        original_join = stale.join

        def observe_retry_join(timeout=None):
            join_entered.set()
            return original_join(timeout)

        monkeypatch.setattr(stale, "join", observe_retry_join)
        monkeypatch.setattr(writer, "_finish_close", original_finish)
        monkeypatch.setattr(writer, "_close_timeout_seconds", 5.0)
        retry = threading.Thread(target=lambda: results.append(writer.close()))
        retry.start()
        assert join_entered.wait(timeout=2.0)
    finally:
        release_stale.set()
        if retry is not None:
            retry.join(timeout=5.0)

    assert retry is not None and not retry.is_alive()
    assert results == [True]
    assert load_live_snapshot(tmp_path, now=102.0) is None


def test_snapshot_digest_covers_all_serialized_fields():
    from dataclasses import fields as dataclass_fields

    # H5: _snapshot_digest_key must mirror _snapshot_to_dict field-for-field.
    # A new field here without a digest update silently drops changed
    # snapshots, so this pins the contract instead of trusting memory.
    assert {f.name for f in dataclass_fields(DecodedListing)} == {
        "activity_id", "key_level", "dungeon_name", "listing_name",
        "comment", "category_id", "difficulty_id",
    }
    assert {f.name for f in dataclass_fields(DecodedVersion)} == {
        "addon_version", "game_version", "region_id", "player_name",
    }
    assert {f.name for f in dataclass_fields(DecodedLeaderKey)} == {
        "key_level", "challenge_map_id", "player_name",
    }
    assert {f.name for f in dataclass_fields(DecodedApplicant)} == {
        "applicant_id", "class_id", "spec_id", "ilvl", "score", "role",
        "name", "main_score", "rio_profile", "rio_best_key",
        "rio_best_dungeon_key", "rio_timed_at_or_above",
        "rio_timed_at_or_above_minus1", "rio_timed_at_or_above_minus2",
        "rio_completed_at_or_above_minus1", "rio_dungeon_count",
        "rio_dungeons", "member_idx",
    }
    assert {f.name for f in dataclass_fields(DecodedRosterMember)} == {
        "unit_index", "flags", "subgroup", "class_id", "spec_id", "ilvl",
        "score", "main_score", "rio_profile", "rio_best_key",
        "rio_best_dungeon_key", "rio_timed_at_or_above",
        "rio_timed_at_or_above_minus1", "rio_timed_at_or_above_minus2",
        "rio_completed_at_or_above_minus1", "rio_dungeon_count",
        "role", "name", "rio_dungeons",
    }


def test_submit_skips_serialization_for_unchanged_resubmit(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    to_dict_calls = []
    original_to_dict = cache_mod._snapshot_to_dict

    def counting_to_dict(snap):
        to_dict_calls.append(snap)
        return original_to_dict(snap)

    monkeypatch.setattr(cache_mod, "_snapshot_to_dict", counting_to_dict)
    writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
    snap = _live_snapshot()

    writer.submit(snap, now=100.0)
    assert len(to_dict_calls) == 1
    # Steady-state resubmit inside the suppression window: no rebuild.
    writer.submit(snap, now=100.5)
    assert len(to_dict_calls) == 1
    # A changed snapshot still serializes.
    writer.submit(replace(snap, applicants=[]), now=101.0)
    assert len(to_dict_calls) == 2
    assert writer.close()


def test_submit_reserializes_unchanged_snapshot_after_suppression_window(tmp_path):
    original_to_dict = cache_mod._snapshot_to_dict
    calls = []
    cache_mod._snapshot_to_dict = lambda snap: calls.append(snap) or original_to_dict(snap)
    try:
        writer = LiveSnapshotCacheWriter(tmp_path, defer_saves=False)
        snap = _live_snapshot()
        writer.submit(snap, now=100.0)
        # Outside the duplicate window the resubmit refreshes saved_at.
        writer.submit(snap, now=200.0)
        assert len(calls) == 2
        restored = load_live_snapshot(tmp_path, now=201.0)
        assert restored is not None
        assert restored.saved_at == 200.0
        assert writer.close()
    finally:
        cache_mod._snapshot_to_dict = original_to_dict


def test_load_live_snapshot_discards_deeply_nested_cache_without_crashing(tmp_path):
    # F2: json.loads raises RecursionError on deeply-nested input; the loader
    # must discard it like any other invalid cache instead of crashing.
    # 20000-deep nesting exceeds the JSON loader's recursion budget on every
    # supported interpreter (3.14 still parses 5000-deep iteratively).
    _cache_path(tmp_path).write_text("[" * 20000 + "]" * 20000, encoding="utf-8")

    assert load_live_snapshot(tmp_path) is None
    assert not _cache_path(tmp_path).exists()
