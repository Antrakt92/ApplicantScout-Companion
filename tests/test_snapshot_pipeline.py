from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace

import pytest

from applicant_scout.__main__ import StateMachine
from applicant_scout.overlay import OverlayWindow
from applicant_scout.screenshot import (
    DecodedApplicant,
    DecodedLeaderKey,
    DecodedListing,
    DecodedRosterMember,
    DecodedVersion,
    Snapshot,
    SnapshotSource,
)
from applicant_scout.snapshot_pipeline import SnapshotApplyQueue
from applicant_scout.state import AppState
from applicant_scout.wcl import CharacterCache, WCLAuth, WCLClient


class _CurrentGate:
    def is_current(self, generation: int) -> bool:
        return generation == 0


@pytest.fixture
def party_pipeline(qtbot, tmp_path):
    state = AppState()
    machine = StateMachine(state)
    auth = WCLAuth("test-client", "test-secret", tmp_path)
    client = WCLClient(auth)
    window = OverlayWindow(state, client, CharacterCache(tmp_path), tmp_path)
    qtbot.addWidget(window, before_close_func=lambda window: window.shutdown_fetches())
    qtbot.addWidget(window._launcher)
    window._launch_fetch = lambda *_args, **_kwargs: None
    window._foreground_state = lambda: "game"
    window._game_foreground = True
    machine.rosterChanged.connect(window.on_roster_changed)
    machine.listingChanged.connect(window.on_listing_changed)
    machine.cleared.connect(window.on_cleared)
    callbacks = []
    queue = SnapshotApplyQueue(
        machine, window, lambda *_args: None,
        signal_gate=_CurrentGate(), generation=0, scheduler=callbacks.append,
    )

    def apply_batch(*snapshots):
        for snapshot in snapshots:
            queue.enqueue_snapshot(snapshot)
        callbacks.pop(0)()
        window._flush_overlay_refresh()

    try:
        yield state, window, apply_batch
    finally:
        client.close()


def _party_rows(*, raid=False):
    raid_flag = 2 if raid else 0
    return [
        DecodedRosterMember(1, 1 | raid_flag, 1, 8, 62, 685, 2200, 0,
                            role=2, name="Host-Realm"),
        DecodedRosterMember(2, raid_flag, 1, 8, 62, 680, 2100, 0,
                            role=2, name="Friend-Realm"),
    ]


def test_authoritative_join_in_batch_reveals_party_before_newer_restricted_roster(
    qtbot, party_pipeline,
):
    state, window, apply_batch = party_pipeline
    states_at_fetch_start = []

    def launch_fetch(member):
        states_at_fetch_start.append((window.isVisible(), window._table.rowCount()))
        member.fetch_status = "loading"

    window._launch_fetch = launch_fetch
    version = DecodedVersion("0.14.11", "12.1.7", 3, "Host-Realm")
    apply_batch(
        Snapshot(None, version, roster=_party_rows()),
        Snapshot(None, version, roster_unavailable=True),
    )

    assert len(state.party_members) == 2
    assert window._last_decode_roster_unavailable
    assert window.isVisible()
    assert window._active_tab == "party"
    assert window._table.rowCount() == 2
    qtbot.waitUntil(lambda: len(states_at_fetch_start) >= 2)
    assert states_at_fetch_start == [(True, 2), (True, 2)]


@pytest.mark.parametrize("final_roster", ["unavailable", "raid"])
def test_authoritative_party_transition_discards_older_raid_context(
    party_pipeline, final_roster,
):
    state, window, apply_batch = party_pipeline
    version = DecodedVersion("0.14.11", "12.1.7", 3, "Host-Realm")
    raid = DecodedListing(
        activity_id=459, key_level=0, dungeon_name="Manaforge Omega",
        listing_name="Heroic", comment="", category_id=3, difficulty_id=15,
    )
    apply_batch(Snapshot(raid, version, roster=_party_rows(raid=True)))
    apply_batch(Snapshot(None, version, roster=_party_rows(raid=True)))
    assert window._last_raid_listing is not None
    assert window._effective_listing() == window._last_raid_listing

    party = Snapshot(None, version, roster=_party_rows())
    followup = (
        Snapshot(None, version, lfg_unavailable=True, roster_unavailable=True)
        if final_roster == "unavailable"
        else Snapshot(None, version, roster=_party_rows(raid=True))
    )
    apply_batch(party, followup)

    assert state.listing is None
    assert window._party_roster_is_raid() == (final_roster == "raid")
    assert window._last_raid_listing is None
    assert window._effective_listing() is None
    assert window._can_apply_manual_target_key() == (final_roster != "raid")


@pytest.mark.parametrize("leader_key_changes", [False, True])
def test_raid_fallback_stays_cleared_after_restricted_listing_is_delisted(
    party_pipeline, leader_key_changes,
):
    state, window, apply_batch = party_pipeline
    version = DecodedVersion("0.14.11", "12.1.7", 3, "Host-Realm")
    raid = DecodedListing(
        activity_id=459, key_level=0, dungeon_name="Manaforge Omega",
        listing_name="Heroic", comment="", category_id=3, difficulty_id=15,
    )
    apply_batch(Snapshot(raid, version, roster=_party_rows(raid=True)))
    assert window._effective_listing() == window._last_raid_listing

    apply_batch(Snapshot(
        None, version, lfg_unavailable=True, roster=_party_rows(),
    ))
    assert not window._party_roster_is_raid()
    assert state.listing is not None
    assert window._effective_listing() == state.listing
    if leader_key_changes:
        apply_batch(Snapshot(
            None, version, lfg_unavailable=True, roster_unavailable=True,
            leader_key=DecodedLeaderKey(8),
        ))
        assert window._effective_listing() == state.listing

    apply_batch(Snapshot(None, version, roster_unavailable=True))

    assert state.listing is None
    assert window._last_raid_listing is None
    assert window._can_apply_manual_target_key()


@pytest.mark.parametrize("terminal_name", ["?", "Host", None])
@pytest.mark.parametrize("followup", [False, True])
def test_terminal_clear_preserves_only_pending_producer_fallback(
    terminal_name, followup
):
    version = DecodedVersion("0.14.4", "12.1.5", 3, "Host-Realm")
    first = Snapshot(
        listing=DecodedListing(100, 12, "Dungeon", "Listing", ""),
        version=version,
        applicants=[DecodedApplicant(1, 8, 62, 200, 2000, 2, "Old-Realm")],
    )
    terminal = Snapshot(
        listing=None,
        version=replace(version, player_name=terminal_name, region_id=0)
        if terminal_name is not None else None,
        terminal_clear=True,
    )
    snapshots = [first, terminal]
    if followup:
        snapshots.append(Snapshot(
            listing=first.listing,
            version=replace(version, player_name="Host", region_id=0),
            applicants=[DecodedApplicant(2, 8, 62, 200, 2000, 2, "New")],
            roster_unavailable=True,
        ))
    sequential, coalesced = AppState(), AppState()
    expected, actual = StateMachine(sequential), StateMachine(coalesced)
    callbacks = []
    cached = []
    queue = SnapshotApplyQueue(
        actual, object(), lambda *_args: None,
        signal_gate=_CurrentGate(), generation=0, scheduler=callbacks.append,
        live_snapshot_cache_writer=SimpleNamespace(submit=cached.append),
    )
    for snap in snapshots:
        expected.apply_snapshot(snap)
        queue.enqueue_snapshot(snap)
    while callbacks:
        callbacks.pop(0)()
    assert coalesced.player == sequential.player
    assert coalesced.player.full_name == "Host-Realm"
    assert coalesced.player.region_id == 3
    assert coalesced.applicants == sequential.applicants
    assert coalesced.listing == sequential.listing
    assert all(row.name != "Old-Realm" for row in coalesced.applicants.values())
    assert len(cached) == len(snapshots) - 1
    assert all(left is right for left, right in zip(cached, snapshots[1:]))


def test_explicit_terminal_producer_reset_discards_pending_fallback():
    first = Snapshot(None, DecodedVersion("1", "12", 3, "Host-Realm"))
    assert first.version is not None
    reset = Snapshot(
        None, DecodedVersion("1", "12", 0, "?"), terminal_clear=True,
        reset_producer_identity=True,
        producer_version_history=(first.version,),
    )
    state = AppState()
    callbacks = []
    queue = SnapshotApplyQueue(
        StateMachine(state), object(), lambda *_args: None,
        signal_gate=_CurrentGate(), generation=0, scheduler=callbacks.append,
    )
    queue.enqueue_snapshot(first)
    queue.enqueue_snapshot(reset)
    callbacks.pop(0)()
    assert state.player.full_name == ""
    assert state.player.region_id == 0


def test_terminal_clear_does_not_restore_a_previous_character_realm():
    host = DecodedVersion("0.14.10", "12.1.5", 3, "Host-OldRealm")
    initial = Snapshot(None, host)
    other = Snapshot(None, replace(host, player_name="Other-Realm"))
    returned_host = replace(host, player_name="Host")
    terminal = Snapshot(None, returned_host, terminal_clear=True)
    roster = Snapshot(
        None, returned_host,
        roster=[DecodedRosterMember(1, 1, 1, 8, 62, 685, 2200, 0,
                                    role=2, name="Mage-Realm")],
    )
    realm_resolved = Snapshot(
        None, replace(host, player_name="Host-NewRealm"),
        lfg_unavailable=True, roster_unavailable=True,
    )
    expected_state, actual_state = AppState(), AppState()
    expected, actual = StateMachine(expected_state), StateMachine(actual_state)
    expected.apply_snapshot(initial)
    actual.apply_snapshot(initial)
    callbacks: list[Callable[[], None]] = []
    queue = SnapshotApplyQueue(
        actual, object(), lambda *_args: None,
        signal_gate=_CurrentGate(), generation=0, scheduler=callbacks.append,
    )
    for snapshots in ((other, terminal), (roster,), (realm_resolved,)):
        for snap in snapshots:
            expected.apply_snapshot(snap)
            queue.enqueue_snapshot(snap)
        callbacks.pop(0)()

    assert actual_state.player == expected_state.player
    assert expected_state.party_members
    assert actual_state.party_members == expected_state.party_members


def test_partial_producer_region_resolves_against_already_applied_player():
    host = DecodedVersion("0.14.10", "12.1.5", 3, "Host")
    listing = DecodedListing(401, 12, "Dungeon", "Listing", "")
    initial = Snapshot(None, replace(host, player_name="Other-Realm", region_id=1))
    pending = (
        Snapshot(
            None, replace(host, player_name="Host-OldRealm", region_id=0),
            lfg_unavailable=True, roster_unavailable=True,
        ),
        Snapshot(None, host),
        Snapshot(listing, host),
        Snapshot(
            None, replace(host, player_name="Host-NewRealm"),
            lfg_unavailable=True, roster_unavailable=True,
        ),
    )
    expected_state, actual_state = AppState(), AppState()
    expected, actual = StateMachine(expected_state), StateMachine(actual_state)
    expected.apply_snapshot(initial)
    actual.apply_snapshot(initial)
    callbacks: list[Callable[[], None]] = []
    queue = SnapshotApplyQueue(
        actual, object(), lambda *_args: None,
        signal_gate=_CurrentGate(), generation=0, scheduler=callbacks.append,
    )
    for snap in pending:
        expected.apply_snapshot(snap)
        queue.enqueue_snapshot(snap)
    callbacks.pop(0)()

    assert expected_state.listing is not None
    assert actual_state.listing == expected_state.listing
    assert actual_state.player == expected_state.player


@pytest.mark.parametrize("boundary", [
    "repeated-clear", "character-switch", "region-switch", "versionless-rows",
])
def test_terminal_producer_fallback_keeps_sequential_identity_boundaries(boundary):
    version = DecodedVersion("1", "12", 3, "Host-Realm")
    first = Snapshot(None, version)
    terminal_version = replace(version, player_name="?", region_id=0)
    if boundary == "character-switch":
        terminal_version = replace(terminal_version, player_name="Other")
    elif boundary == "region-switch":
        terminal_version = replace(version, region_id=1)
    snapshots = [first, Snapshot(None, terminal_version, terminal_clear=True)]
    if boundary == "repeated-clear":
        snapshots.append(Snapshot(None, None, terminal_clear=True))
    if boundary == "versionless-rows":
        snapshots.append(Snapshot(
            DecodedListing(100, 12, "Dungeon", "Listing", ""), None,
            applicants=[DecodedApplicant(1, 8, 62, 200, 2000, 2, "Mage")],
        ))
    snapshots.append(Snapshot(None, replace(version, player_name="Host", region_id=0)))
    expected_state, actual_state = AppState(), AppState()
    expected, actual = StateMachine(expected_state), StateMachine(actual_state)
    callbacks = []
    observed_players = []
    actual.applicantAdded.connect(lambda _row: observed_players.append(actual_state.player))
    expected_players = []
    expected.applicantAdded.connect(lambda _row: expected_players.append(expected_state.player))
    queue = SnapshotApplyQueue(
        actual, object(), lambda *_args: None,
        signal_gate=_CurrentGate(), generation=0, scheduler=callbacks.append,
    )
    for snap in snapshots:
        expected.apply_snapshot(snap)
        queue.enqueue_snapshot(snap)
    while callbacks:
        callbacks.pop(0)()
    assert vars(actual_state) == vars(expected_state)
    assert observed_players == expected_players


@pytest.mark.parametrize("already_applied", [False, True])
def test_listing_roundtrip_does_not_restore_departed_applicants(already_applied):
    full = Snapshot(
        listing=DecodedListing(100, 12, "Dungeon", "Listing", ""),
        version=DecodedVersion("0.9.13", "12.0.5", 3, "Host-Realm"),
        applicants=[DecodedApplicant(1, 8, 62, 200, 2000, 2, "Mage-Realm")],
    )
    assert full.listing is not None
    changed = replace(
        full,
        listing=replace(full.listing, key_level=13),
        applicants=[],
        applicants_unavailable=True,
    )
    returned = replace(changed, listing=full.listing)
    state = AppState()
    machine = StateMachine(state)
    expected_state = AppState()
    expected_machine = StateMachine(expected_state)
    callbacks: list[Callable[[], None]] = []
    queue = SnapshotApplyQueue(
        machine,
        object(),
        lambda *_args: None,
        signal_gate=_CurrentGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    if already_applied:
        machine.apply_snapshot(full)
    else:
        queue.enqueue_snapshot(full)
    for snap in (full, changed, returned):
        expected_machine.apply_snapshot(snap)
    for snap in (changed, returned):
        queue.enqueue_snapshot(snap)
    assert len(callbacks) == 1
    callbacks.pop(0)()

    assert state.listing == expected_state.listing
    assert state.applicants == expected_state.applicants == {}


@pytest.mark.parametrize("already_applied", [False, True])
def test_producer_roundtrip_does_not_restore_previous_session(already_applied):
    full = Snapshot(
        listing=DecodedListing(100, 12, "Dungeon", "Listing", ""),
        version=DecodedVersion("0.9.13", "12.0.5", 3, "Host-Realm"),
        applicants=[DecodedApplicant(1, 8, 62, 200, 2000, 2, "Mage-Realm")],
    )
    assert full.version is not None
    changed = Snapshot(
        listing=None,
        version=replace(full.version, player_name="Other-Realm"),
        lfg_unavailable=True,
        roster_unavailable=True,
        applicants_unavailable=True,
    )
    returned = replace(changed, version=full.version)
    state = AppState()
    machine = StateMachine(state)
    expected_state = AppState()
    expected_machine = StateMachine(expected_state)
    callbacks: list[Callable[[], None]] = []
    queue = SnapshotApplyQueue(
        machine,
        object(),
        lambda *_args: None,
        signal_gate=_CurrentGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    if already_applied:
        machine.apply_snapshot(full)
    else:
        queue.enqueue_snapshot(full)
    for snap in (full, changed, returned):
        expected_machine.apply_snapshot(snap)
    for snap in (changed, returned):
        queue.enqueue_snapshot(snap)
    callbacks.pop(0)()

    assert state.player == expected_state.player
    assert state.listing == expected_state.listing is None
    assert state.applicants == expected_state.applicants == {}


@pytest.mark.parametrize("change_producer", [False, True])
def test_snapshot_bursts_keep_bounded_state_and_cache_only_originals(change_producer):
    callbacks: list[Callable[[], None]] = []
    cached: list[Snapshot] = []
    queue = SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=lambda _snap: None),
        object(),
        lambda *_args: None,
        signal_gate=_CurrentGate(),
        generation=0,
        scheduler=callbacks.append,
        live_snapshot_cache_writer=SimpleNamespace(submit=cached.append),
    )
    originals = [
        Snapshot(
            listing=DecodedListing(100, 12, "Dungeon", "Listing", ""),
            version=DecodedVersion(
                "0.9.13",
                "12.0.5",
                3,
                "Other-Realm" if change_producer and index % 2 else "Host-Realm",
            ),
        )
        for index in range(100)
    ]
    for snap in originals:
        queue.enqueue_snapshot(snap)

    assert queue._pending is not None
    assert len(queue._pending[1]) == (2 if change_producer else 1)
    assert len(callbacks) == 1
    callbacks.pop(0)()
    assert len(cached) == len(originals)
    assert all(actual is original for actual, original in zip(cached, originals))


def _stamped_snapshot(mtime_ns: int, file_id: str = "shot.jpg") -> Snapshot:
    return Snapshot(
        listing=None,
        version=None,
        source=SnapshotSource(mtime_ns, file_id, 10),
    )


def test_decode_error_reschedules_snapshot_after_scheduler_interruption():
    applied: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    callbacks: list[Callable[[], None]] = []
    interrupted = True

    def schedule(callback: Callable[[], None]) -> None:
        nonlocal interrupted
        if interrupted:
            interrupted = False
            raise RuntimeError("scheduler temporarily unavailable")
        callbacks.append(callback)

    queue = SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=applied.append),
        SimpleNamespace(),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=_CurrentGate(),
        generation=0,
        scheduler=schedule,
    )
    snap = _stamped_snapshot(100)
    queue.enqueue_snapshot(snap)
    assert callbacks == []
    queue.enqueue_decode_failed("bad.jpg", "failed", SnapshotSource(200, "bad.jpg", 10))
    assert len(callbacks) == 1
    callbacks.pop()()
    assert applied == [snap]
    assert failures == [("bad.jpg", "failed")]


def test_flush_snapshot_reports_only_newer_retained_failure():
    applied: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    callbacks: list[Callable[[], None]] = []
    queue = SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=applied.append),
        SimpleNamespace(),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=_CurrentGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    new = _stamped_snapshot(200, "new.jpg")
    queue.enqueue_snapshot(new)
    callbacks.pop(0)()
    assert applied == [new]

    # A failure older than the applied snapshot is stale: reported never,
    # retained never.
    queue.enqueue_decode_failed("old.jpg", "stale", SnapshotSource(100, "old.jpg", 10))
    callbacks.pop(0)()
    assert failures == []
    assert queue._retained_decode_failure is None

    # A failure newer than the applied snapshot survives it and is reported.
    queue.enqueue_decode_failed(
        "newer.jpg", "fresh", SnapshotSource(300, "newer.jpg", 10)
    )
    callbacks.pop(0)()
    assert failures == [("newer.jpg", "fresh")]

    # An unstamped failure carries no order key and is always reported.
    queue.enqueue_decode_failed("plain.jpg", "no source", None)
    callbacks.pop(0)()
    assert failures == [("newer.jpg", "fresh"), ("plain.jpg", "no source")]


def test_apply_plan_step_failure_retains_and_retries_once():
    applied: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    callbacks: list[Callable[[], None]] = []

    def failing(snap: Snapshot) -> None:
        applied.append(snap)
        raise RuntimeError("gui down")

    queue = SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=failing),
        SimpleNamespace(),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=_CurrentGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    snap = Snapshot(listing=None, version=None)
    snapshots = (snap,)

    assert queue._apply_plan_step(snap, (snap,), snapshots, snapshots) is False
    assert applied == [snap]
    assert failures == [
        ("screenshot", "Snapshot apply failed; state was reset. Retrying once.")
    ]
    assert queue._pending == ("snapshot", snapshots)
    assert len(callbacks) == 1

    # The scheduled retry replays the full original sequence, not the tail.
    # The repeated failure is single-shot: it waits for a fresh capture.
    callbacks.pop(0)()
    assert applied == [snap, snap]
    assert failures == [
        ("screenshot", "Snapshot apply failed; state was reset. Retrying once."),
        (
            "screenshot",
            "Snapshot apply failed; state was reset. Waiting for a fresh capture.",
        ),
    ]
    assert callbacks == []
    assert queue._pending is None


class _RetiredGate:
    def is_current(self, generation: int) -> bool:
        del generation
        return False


def test_apply_plan_step_aborts_when_generation_retired():
    applied: list[Snapshot] = []
    failures: list[tuple[str, str]] = []
    callbacks: list[Callable[[], None]] = []
    queue = SnapshotApplyQueue(
        SimpleNamespace(apply_snapshot=applied.append),
        SimpleNamespace(),
        lambda path, reason: failures.append((path, reason)),
        signal_gate=_RetiredGate(),
        generation=0,
        scheduler=callbacks.append,
    )
    snap = Snapshot(listing=None, version=None)

    assert queue._apply_plan_step(snap, (snap,), (snap,), (snap,)) is False
    assert applied == []
    assert failures == []
    assert callbacks == []
    assert queue._pending is None
