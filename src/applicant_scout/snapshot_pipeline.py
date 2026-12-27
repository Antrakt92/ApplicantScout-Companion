"""Snapshot coalescing, producer isolation, and GUI-apply queue."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import logging
import threading
from typing import Any, Protocol

from . import log_throttle as _log_throttle
from .producer_identity import (
    is_placeholder_transport_identity,
    normalize_producer_identity,
    producer_identities_conflict as normalized_producer_identities_conflict,
    producer_identity_matches as normalized_producer_identity_matches,
    resolve_transport_player,
)
from .screenshot import (
    DecodedApplicant,
    DecodedRosterMember,
    RioSummaryContext,
    Snapshot,
    snapshot_ordering_source,
    snapshot_rio_context,
    snapshot_source_order_key,
)
from .state import WoWPlayer


_log = logging.getLogger("applicant_scout.snapshot_pipeline")


_SNAPSHOT_AUTHORITY_LISTING = 1 << 0
_SNAPSHOT_AUTHORITY_APPLICANTS = 1 << 1
_SNAPSHOT_AUTHORITY_ROSTER = 1 << 2
_SNAPSHOT_AUTHORITY_VERSION = 1 << 3
_SNAPSHOT_AUTHORITY_LEADER = 1 << 4
_SNAPSHOT_AUTHORITY_LISTING_SEED = 1 << 5


class SignalGate(Protocol):
    def is_current(self, generation: int) -> bool: ...


def snapshot_carries_leader_update(snap: object) -> bool:
    if bool(getattr(snap, "terminal_clear", False)) or not bool(
        getattr(snap, "lfg_unavailable", False)
    ):
        return True
    leader_key = getattr(snap, "leader_key", None)
    key_level = getattr(leader_key, "key_level", None)
    return isinstance(key_level, int) and key_level > 0


def snapshot_authority_mask(snap: object) -> int:
    terminal_clear = bool(getattr(snap, "terminal_clear", False))
    lfg_unavailable = bool(getattr(snap, "lfg_unavailable", False))
    roster_unavailable = bool(getattr(snap, "roster_unavailable", False))
    applicants_unavailable = bool(getattr(snap, "applicants_unavailable", False))
    authority = 0
    if terminal_clear or not lfg_unavailable:
        authority |= (
            _SNAPSHOT_AUTHORITY_LISTING
            | _SNAPSHOT_AUTHORITY_LEADER
            | _SNAPSHOT_AUTHORITY_LISTING_SEED
        )
        if terminal_clear or not applicants_unavailable:
            authority |= _SNAPSHOT_AUTHORITY_APPLICANTS
    else:
        # A restricted LFG read can still carry independently useful context.
        if snapshot_carries_leader_update(snap):
            authority |= _SNAPSHOT_AUTHORITY_LEADER
        if getattr(snap, "listing", None) is not None:
            authority |= _SNAPSHOT_AUTHORITY_LISTING_SEED
    if terminal_clear or not roster_unavailable:
        authority |= _SNAPSHOT_AUTHORITY_ROSTER
    if getattr(snap, "version", None) is not None:
        authority |= _SNAPSHOT_AUTHORITY_VERSION
    return authority


def listing_snapshot_segments(
    snapshots: tuple[object, ...],
) -> tuple[tuple[object, ...], ...]:
    segments: list[tuple[object, ...]] = []
    current: list[object] = []
    listing_known = False
    listing: object = None
    for snap in snapshots:
        if not bool(getattr(snap, "lfg_unavailable", False)):
            observed_listing = getattr(snap, "listing", None)
            if listing_known and observed_listing != listing:
                segments.append(tuple(current))
                current = []
            listing = observed_listing
            listing_known = True
        current.append(snap)
    if current:
        segments.append(tuple(current))
    return tuple(segments)


def compact_snapshot_segment(snapshots: tuple[object, ...]) -> tuple[object, ...]:
    """Coalesce authority without discarding fallback or row lifecycle steps."""
    retained: list[object] = []
    # A -> B -> A is still a listing transition: losing B would preserve or
    # resurrect departed applicants when the last A has a restricted read.
    for segment in snapshot_semantic_segments(snapshots):
        covered = 0
        retained_reversed: list[object] = []
        for snap in reversed(segment):
            authority = snapshot_authority_mask(snap)
            if not retained_reversed or authority & ~covered:
                retained_reversed.append(snap)
                covered |= authority
        retained.extend(reversed(retained_reversed))
    return tuple(retained)


def _row_continuity_signature(snap: Snapshot, *, roster: bool) -> tuple:
    rows = snap.roster if roster else snap.applicants
    by_id = {}
    for row in rows:
        name = row.name.strip()
        if not name or (not roster and is_placeholder_transport_identity(name)):
            continue
        row_id = (
            f"{row.applicant_id}:{row.member_idx}"
            if isinstance(row, DecodedApplicant) else name.lower()
        )
        # Class transitions also retire spec/gear fallback and enrichment, even
        # when a subsequent partial row returns to the previous class.
        # Roster flags carry raid membership and difficulty. An intermediate
        # non-raid frame invalidates the remembered listing even if the same
        # members return to a raid before the GUI applies the next batch.
        by_id[row_id] = (
            row.name, row.class_id, row.spec_id, row.ilvl, row.role,
            row.flags if isinstance(row, DecodedRosterMember) else None,
        )
    return tuple(sorted(by_id.items()))


def snapshot_semantic_segments(
    snapshots: tuple[object, ...],
) -> tuple[tuple[object, ...], ...]:
    """Preserve sequential fallback and removal/reappearance before merging.

    Each surface tracks its last authoritative observation across partial
    frames. Repeated observations still coalesce; dependent transitions apply
    in order so existing rows and producer identity resolve against real state.
    """
    segments: list[tuple[object, ...]] = []
    for listing_segment in listing_snapshot_segments(snapshots):
        current: list[object] = []
        observed: dict[str, object] = {}
        for snap in listing_segment:
            incoming: dict[str, object] = {}
            if isinstance(snap, Snapshot):
                if snap.version is not None:
                    incoming["version"] = (
                        snap.version.player_name, snap.version.region_id,
                        snap.producer_version_history,
                        # Resolve partial identity updates before another
                        # surface gains authority and uses existing fallback.
                        snapshot_authority_mask(snap),
                    )
                else:
                    # Identity resolution must settle before a later partial
                    # row uses fallback, just as in sequential application.
                    # Earlier unbound rows must also retain their own step.
                    incoming["version"] = None
                if not snap.lfg_unavailable or snap.listing is not None:
                    incoming["listing_seed"] = snap.listing
                if not snap.lfg_unavailable and (
                    snap.listing is None or not snap.applicants_unavailable
                ):
                    incoming["applicants"] = (
                        _row_continuity_signature(snap, roster=False)
                        if snap.listing is not None else ()
                    )
                if not snap.roster_unavailable:
                    incoming["roster"] = _row_continuity_signature(snap, roster=True)
            if current and any(
                key in observed and observed[key] != value
                for key, value in incoming.items()
            ):
                segments.append(tuple(current))
                current = []
                observed = {}
            current.append(snap)
            observed.update(incoming)
        if current:
            segments.append(tuple(current))
    return tuple(segments)


def append_pending_snapshot(
    pending: tuple[object, ...],
    snap: object,
) -> tuple[object, ...]:
    # A clear invalidates earlier rows and listings. Producer fallback is still
    # needed when its own name/realm/region read is incomplete.
    history = tuple(
        version
        for previous in pending
        if isinstance(previous, Snapshot)
        for version in (
            *previous.producer_version_history,
            *((previous.version,) if previous.version is not None else ()),
        )
    )
    # A fully specified identity/region makes older fallback context redundant.
    # Keep only its suffix so ordinary character-switch bursts stay bounded.
    history_has_seed = False
    for index in range(len(history) - 1, -1, -1):
        name, realm, region = version_producer_identity(history[index])
        if name and realm and region is not None:
            history = history[index:]
            history_has_seed = True
            break
    if bool(getattr(snap, "terminal_clear", False)):
        if isinstance(snap, Snapshot) and snap.reset_producer_identity:
            return (replace(snap, producer_version_history=()),)
        if (
            not isinstance(snap, Snapshot)
            or not history
        ):
            return (snap,)
        terminal_version = snap.version
        if terminal_version is None:
            terminal_version = history[-1]
            history = history[:-1]
        return (replace(
            snap, version=terminal_version,
            producer_version_history=history + snap.producer_version_history,
        ),)
    # Partial identities can resolve differently against the already applied
    # player. Without a complete seed, leave the decision to the state machine.
    if history_has_seed and isinstance(snap, Snapshot) and snap.version is not None:
        player = WoWPlayer()
        for version in history:
            player = resolve_transport_player(player, version)
        incoming_player = resolve_transport_player(player, snap.version)
        if normalized_producer_identities_conflict(
            normalize_producer_identity(player.full_name, player.region_id),
            normalize_producer_identity(incoming_player.full_name, incoming_player.region_id),
        ):
            # Keep the reset even if the producer switches back before GUI apply.
            # Cache writes retain the original frames.
            return (
                Snapshot(
                    listing=None, version=None, terminal_clear=True,
                    reset_producer_identity=True,
                ),
                replace(snap, producer_version_history=history + snap.producer_version_history),
            )
    if pending and bool(getattr(pending[0], "terminal_clear", False)):
        return (pending[0],) + compact_snapshot_segment(pending[1:] + (snap,))
    return compact_snapshot_segment(pending + (snap,))


def version_producer_identity(version: object) -> tuple[str, str, str | None]:
    return normalize_producer_identity(
        getattr(version, "player_name", ""),
        getattr(version, "region_id", None),
    )


def producer_identities_conflict(left: object, right: object) -> bool:
    return normalized_producer_identities_conflict(
        version_producer_identity(left),
        version_producer_identity(right),
    )


def producer_identity_matches(candidate: object, reference: object) -> bool:
    return normalized_producer_identity_matches(
        version_producer_identity(candidate),
        version_producer_identity(reference),
    )


def latest_producer_segment(snapshots: tuple[Snapshot, ...]) -> tuple[Snapshot, ...]:
    versioned = tuple(
        (index, snap.version)
        for index, snap in enumerate(snapshots)
        if snap.version is not None
    )
    if len(versioned) < 2:
        return snapshots
    latest_index, latest_version = versioned[-1]
    start_index = latest_index
    conflict_found = False
    for index, version in reversed(versioned[:-1]):
        if producer_identities_conflict(version, latest_version):
            conflict_found = True
            break
        if producer_identity_matches(version, latest_version):
            start_index = index
    return snapshots[start_index:] if conflict_found else snapshots


def merge_snapshot_segment(snapshots: tuple[Snapshot, ...]) -> Snapshot:
    """Compose one semantic segment without fabricating a cache snapshot.

    Fallback and row lifecycle boundaries must first be separated by
    snapshot_semantic_segments; they require distinct state application steps.
    """
    snapshots = latest_producer_segment(snapshots)
    latest = snapshots[-1]
    listing_source = next(
        (snap for snap in reversed(snapshots) if not snap.lfg_unavailable),
        None,
    )
    applicants_source = None
    if listing_source is not None:
        applicants_source = next(
            (
                snap
                for snap in reversed(snapshots)
                if not snap.lfg_unavailable
                and not snap.applicants_unavailable
                and snap.listing == listing_source.listing
            ),
            None,
        )
    roster_source = next(
        (snap for snap in reversed(snapshots) if not snap.roster_unavailable),
        None,
    )
    version_source = next(
        (snap for snap in reversed(snapshots) if snap.version is not None),
        None,
    )
    leader_source = next(
        (snap for snap in reversed(snapshots) if snapshot_carries_leader_update(snap)),
        None,
    )
    listing_seed_source = None
    if listing_source is None:
        listing_seed_source = next(
            (snap for snap in reversed(snapshots) if snap.listing is not None),
            None,
        )
    return replace(
        latest,
        listing=(
            listing_source.listing
            if listing_source is not None
            else (
                listing_seed_source.listing if listing_seed_source is not None else None
            )
        ),
        version=version_source.version if version_source is not None else None,
        producer_version_history=(
            version_source.producer_version_history if version_source is not None else ()
        ),
        leader_key=(leader_source.leader_key if leader_source is not None else None),
        applicants=(
            list(applicants_source.applicants) if applicants_source is not None else []
        ),
        roster=list(roster_source.roster) if roster_source is not None else [],
        terminal_clear=False,
        lfg_unavailable=listing_source is None,
        roster_unavailable=roster_source is None,
        applicants_unavailable=applicants_source is None,
        applicants_rio_context=(
            snapshot_rio_context(applicants_source) if applicants_source is not None
            else RioSummaryContext()
        ),
        roster_rio_context=(
            snapshot_rio_context(roster_source, roster=True) if roster_source is not None
            else RioSummaryContext()
        ),
    )


def snapshot_application_plan(
    snapshots: tuple[object, ...],
    cache_snapshots: tuple[Snapshot, ...],
) -> tuple[tuple[object, tuple[object, ...]], ...]:
    """Build state-application steps while retaining original cache inputs."""
    typed_snapshots = tuple(snap for snap in snapshots if isinstance(snap, Snapshot))
    if len(typed_snapshots) != len(snapshots):
        return tuple((snap, (snap,)) for snap in snapshots)

    steps: list[tuple[object, tuple[object, ...]]] = []
    segment = typed_snapshots
    cache_segment = cache_snapshots
    if segment and segment[0].terminal_clear:
        terminal = segment[0]
        segment = segment[1:]
        cache_terminal: tuple[object, ...] = ()
        if cache_segment and cache_segment[0].terminal_clear:
            cache_terminal = (cache_segment[0],)
            cache_segment = cache_segment[1:]
        planned_terminal = terminal
        if segment and segment[0].version is not None:
            # Suppress an obsolete terminal VERSION signal while resolving the
            # next producer against its fallback, just as sequential apply does.
            first = segment[0]
            if terminal.version is not None:
                first = replace(
                    first,
                    producer_version_history=(
                        *terminal.producer_version_history,
                        terminal.version,
                        *first.producer_version_history,
                    ),
                )
                segment = (first, *segment[1:])
            planned_terminal = replace(terminal, version=None)
        steps.append((planned_terminal, cache_terminal))
    if segment:
        listing_segments = snapshot_semantic_segments(segment)
        for index, listing_segment in enumerate(listing_segments):
            typed_segment = tuple(
                snap for snap in listing_segment if isinstance(snap, Snapshot)
            )
            steps.append(
                (
                    merge_snapshot_segment(typed_segment),
                    tuple(cache_segment) if index == len(listing_segments) - 1 else (),
                )
            )
    return tuple(steps)


class SnapshotApplyQueue:
    def __init__(
        self,
        machine: Any,
        window: Any,
        decode_failed_callback: Callable[[str, str], None],
        *,
        signal_gate: SignalGate,
        generation: int,
        live_snapshot_cache_writer: Any | None = None,
        scheduler: Callable[[Callable[[], None]], None],
    ) -> None:
        self._machine = machine
        self._window = window
        self._decode_failed_callback = decode_failed_callback
        self._signal_gate = signal_gate
        self._generation = generation
        self._live_snapshot_cache_writer = live_snapshot_cache_writer
        self._scheduler = scheduler
        self._lock = threading.RLock()
        self._pending: tuple[str, tuple[object, ...]] | None = None
        self._pending_cache_snapshots: tuple[Snapshot, ...] = ()
        self._retained_decode_failure: tuple[str, str, object | None] | None = None
        self._pending_fragment_timeout: tuple[str, str] | None = None
        self._fragment_timeout_source_key: tuple[int, str, int, int] | None = None
        self._last_enqueued_source_key: tuple[int, str, int, int] | None = None
        self._last_applied_source_key: tuple[int, str, int, int] | None = None
        self._last_reported_failure_key: tuple[int, str, int, int] | None = None
        self._flush_pending = False
        self._planning_retry_attempted = False
        self._apply_retry_attempted = False

    def enqueue_snapshot(self, snap: object) -> None:
        with self._lock:
            self._enqueue_snapshot_locked(snap)

    def _enqueue_snapshot_locked(self, snap: object) -> None:
        # A later valid publication supersedes any queued assembly timeout,
        # including a same-stream generation with a lower file timestamp.
        self._pending_fragment_timeout = None
        self._fragment_timeout_source_key = None
        if self._pending is None and not self._flush_pending:
            self._apply_retry_attempted = False
        source_key = self._source_order_key(snapshot_ordering_source(snap))
        if source_key is not None and (
            self._last_enqueued_source_key is None
            or source_key > self._last_enqueued_source_key
        ):
            # Coalescing may discard the highest physical timestamp when a
            # later v10 generation arrived after the file clock moved back.
            self._last_enqueued_source_key = source_key
        pending_snapshots: tuple[object, ...] = ()
        if self._pending is not None and self._pending[0] == "snapshot":
            pending_snapshots = self._pending[1]
        else:
            self._pending_cache_snapshots = ()
        if isinstance(snap, Snapshot):
            if snap.terminal_clear:
                self._pending_cache_snapshots = (snap,)
            else:
                self._pending_cache_snapshots += (snap,)
        self._pending = (
            "snapshot",
            append_pending_snapshot(pending_snapshots, snap),
        )
        self._planning_retry_attempted = False
        self._schedule_flush()

    @staticmethod
    def _source_order_key(
        source: object | None,
    ) -> tuple[int, str, int, int] | None:
        return snapshot_source_order_key(source)

    def enqueue_fragment_timeout(self, path: str, reason: str, source: object) -> None:
        with self._lock:
            timeout_key = self._source_order_key(source)
            retained = self._retained_decode_failure
            retained_key = self._source_order_key(retained[2]) if retained is not None else None
            if retained_key is not None:
                latest_snapshot = self._last_enqueued_source_key
                if (latest_snapshot is None or retained_key > latest_snapshot) and (
                    timeout_key is None or retained_key > timeout_key
                ):
                    return
                self._retained_decode_failure = None
                pending = self._pending
                if (
                    pending is not None
                    and pending[0] == "decode_failed"
                    and self._source_order_key(pending[1][2]) is not None
                ):
                    self._pending = None

            # Keep the diagnostic frontier across GUI flushes. It never
            # participates in snapshot acceptance or file ownership.
            if timeout_key is not None and (
                self._fragment_timeout_source_key is None
                or timeout_key > self._fragment_timeout_source_key
            ):
                self._fragment_timeout_source_key = timeout_key
            self._pending_fragment_timeout = (path, reason)
            self._schedule_flush()

    def enqueue_decode_failed(
        self,
        path: str,
        reason: str,
        source: object | None = None,
    ) -> None:
        with self._lock:
            self._enqueue_decode_failed_locked(path, reason, source)

    def _enqueue_decode_failed_locked(
        self,
        path: str,
        reason: str,
        source: object | None = None,
    ) -> None:
        # WHY: a decode failure has no usable state. If a valid snapshot is
        # already waiting for the GUI flush, keep that state update and retain
        # only a source-stamped failure that may prove newer after apply.
        failure = (path, reason, source)
        failure_key = self._source_order_key(source)
        if failure_key is not None and self._fragment_timeout_source_key is not None:
            if failure_key <= self._fragment_timeout_source_key:
                return
            self._pending_fragment_timeout = None
            self._fragment_timeout_source_key = None
        retained = self._retained_decode_failure
        retained_key = (
            self._source_order_key(retained[2]) if retained is not None else None
        )
        if failure_key is not None and (
            retained_key is None or failure_key >= retained_key
        ):
            self._retained_decode_failure = failure
        if self._pending is not None and self._pending[0] == "snapshot":
            # A scheduler interruption can leave valid state without a GUI
            # callback. Retry dispatch without extending the planning budget.
            if not self._planning_retry_attempted:
                self._schedule_flush()
            return
        self._pending = ("decode_failed", (path, reason, source))
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if self._flush_pending:
            return
        self._flush_pending = True
        try:
            self._scheduler(self.flush)
        except Exception:  # noqa: BLE001 - retain pending state for the next event
            self._flush_pending = False
            _log_throttle.warn_once_per_interval(
                "snapshot_pipeline.schedule_flush",
                "could not schedule snapshot flush; pending state retained",
                logger=_log,
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )

    def _retain_failed_snapshot_apply(
        self,
        snapshots: tuple[object, ...],
        cache_snapshots: tuple[Snapshot, ...],
    ) -> None:
        if not self._signal_gate.is_current(self._generation):
            return
        self._pending = ("snapshot", snapshots)
        self._pending_cache_snapshots = cache_snapshots

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()

    def _flush_locked(self) -> None:
        """Dequeue one pending event and route it to its own state machine.

        Keeps only the dequeue plus the generation gate. Snapshot batches go
        to ``_flush_snapshot_locked`` (via ``_apply_plan_step`` per step) and
        decode-failure events go to ``_flush_failure_event_locked``. The two
        state machines stay separate on purpose; no unified abstraction.
        """
        pending, cache_snapshots = self._pending, self._pending_cache_snapshots
        self._pending = None
        self._pending_cache_snapshots = ()
        self._flush_pending = False
        if not self._signal_gate.is_current(self._generation):
            self._pending_fragment_timeout = None
            self._fragment_timeout_source_key = None
            return
        if pending is not None:
            kind, args = pending
            if kind == "snapshot":
                self._flush_snapshot_locked(args, cache_snapshots)
            else:
                self._flush_failure_event_locked(args)
        if self._pending is None and self._pending_fragment_timeout is not None:
            timeout, self._pending_fragment_timeout = self._pending_fragment_timeout, None
            if self._signal_gate.is_current(self._generation):
                self._notify_decode_failure(*timeout)

    def _flush_snapshot_locked(
        self,
        args: tuple[object, ...],
        cache_snapshots: tuple[Snapshot, ...],
    ) -> None:
        """Apply one dequeued snapshot batch; snapshot state machine."""
        latest_snap = args[-1]
        source_high_water = self._last_enqueued_source_key
        try:
            getattr(self._window, "note_decode", lambda *_args: None)(latest_snap)
        except Exception:  # noqa: BLE001 - UI health must not drop state
            _log.warning(
                "snapshot decode notification failed",
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )
        try:
            application_plan = snapshot_application_plan(args, cache_snapshots)
        except Exception:  # noqa: BLE001 - retain undecided authoritative state
            _log.warning(
                "snapshot application planning failed; retaining state",
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )
            self._retain_failed_snapshot_apply(
                args,
                cache_snapshots,
            )
            if not self._planning_retry_attempted:
                self._planning_retry_attempted = True
                self._schedule_flush()
            return
        self._planning_retry_attempted = False
        for snap, step_cache_snapshots in application_plan:
            if not self._apply_plan_step(
                snap,
                step_cache_snapshots,
                args,
                cache_snapshots,
            ):
                return
        if not self._signal_gate.is_current(self._generation):
            return
        self._apply_retry_attempted = False
        if source_high_water is not None and (
            self._last_applied_source_key is None
            or source_high_water > self._last_applied_source_key
        ):
            self._last_applied_source_key = source_high_water
        retained = self._retained_decode_failure
        if retained is None:
            return
        failure_key = self._source_order_key(retained[2])
        if (
            failure_key is not None
            and self._last_applied_source_key is not None
            and self._source_order_key(snapshot_ordering_source(latest_snap)) is not None
            and failure_key > self._last_applied_source_key
        ):
            self._report_decode_failure(retained)
            return
        self._retained_decode_failure = None
        self._last_reported_failure_key = None

    def _apply_plan_step(
        self,
        snap: object,
        step_cache_snapshots: tuple[object, ...],
        snapshots: tuple[object, ...],
        cache_snapshots: tuple[Snapshot, ...],
    ) -> bool:
        """Apply one snapshot plan step; snapshot state machine.

        Returns True to continue with the next step, False to abort the
        flush (stale generation, or an apply failure that retained state and
        scheduled at most one retry).
        """
        if not self._signal_gate.is_current(self._generation):
            return False
        try:
            getattr(self._machine, "apply_snapshot", lambda *_args: None)(snap)
        except Exception:  # noqa: BLE001 - preserve state at the GUI boundary
            _log.warning(
                "snapshot apply failed; resetting transport state",
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )
            try:
                getattr(
                    self._machine,
                    "recover_snapshot_apply_failure",
                    lambda: None,
                )()
            except Exception:  # noqa: BLE001 - still surface the root failure
                _log.warning(
                    "snapshot apply failure recovery also failed",
                    exc_info=_log.isEnabledFor(logging.DEBUG),
                )
            if self._live_snapshot_cache_writer is not None:
                try:
                    cleared = getattr(
                        self._live_snapshot_cache_writer,
                        "clear",
                        lambda: False,
                    )()
                    if not cleared:
                        _log.warning(
                            "live snapshot cache clear remains pending "
                            "after apply failure"
                        )
                except Exception:  # noqa: BLE001 - keep memory fail-closed
                    _log.warning(
                        "live snapshot cache clear failed after apply failure",
                        exc_info=_log.isEnabledFor(logging.DEBUG),
                    )
            source = getattr(snap, "source", None)
            path = getattr(source, "file_id", "screenshot")
            will_retry = (
                not self._apply_retry_attempted
                and self._signal_gate.is_current(self._generation)
            )
            self._report_decode_failure(
                (
                    str(path),
                    (
                        "Snapshot apply failed; state was reset. "
                        + (
                            "Retrying once."
                            if will_retry
                            else "Waiting for a fresh capture."
                        )
                    ),
                    source,
                )
            )
            if will_retry:
                self._apply_retry_attempted = True
                # Recovery clears every transport surface because the
                # failed step may have partially mutated any of them.
                # Rebuild from the complete original snapshot sequence;
                # retrying only the unapplied tail would lose authority
                # established by an earlier successful step.
                self._retain_failed_snapshot_apply(
                    snapshots,
                    cache_snapshots,
                )
                self._schedule_flush()
            return False
        if not self._signal_gate.is_current(self._generation):
            return False
        if self._live_snapshot_cache_writer is not None:
            for cache_snap in step_cache_snapshots:
                if isinstance(cache_snap, Snapshot):
                    try:
                        self._live_snapshot_cache_writer.submit(cache_snap)
                    except Exception:  # noqa: BLE001 - live state is authoritative
                        _log.warning(
                            "live snapshot cache submission failed",
                            exc_info=_log.isEnabledFor(logging.DEBUG),
                        )
        try:
            getattr(
                self._window,
                "note_snapshot_applied",
                lambda *_args: None,
            )(snap)
        except Exception:  # noqa: BLE001 - observer UI must not replay state
            _log.warning(
                "snapshot applied notification failed",
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )
        return True

    def _flush_failure_event_locked(self, args: tuple[object, ...]) -> None:
        """Report one dequeued decode-failure event; failure state machine."""
        event_failure = (str(args[0]), str(args[1]), args[2])
        event_key = self._source_order_key(event_failure[2])
        if event_key is None:
            self._report_decode_failure(event_failure)
            return
        retained = self._retained_decode_failure
        retained_key = (
            self._source_order_key(retained[2]) if retained is not None else None
        )
        if retained is None or retained_key is None:
            return
        if (
            self._last_applied_source_key is not None
            and retained_key <= self._last_applied_source_key
        ):
            self._retained_decode_failure = None
            self._last_reported_failure_key = None
            return
        if retained_key != self._last_reported_failure_key:
            self._report_decode_failure(retained)

    def _report_decode_failure(
        self,
        failure: tuple[str, str, object | None],
    ) -> None:
        path, reason, _source = failure
        self._last_reported_failure_key = self._source_order_key(_source)
        self._notify_decode_failure(path, reason)

    def _notify_decode_failure(self, path: str, reason: str) -> None:
        try:
            self._decode_failed_callback(str(path), str(reason))
        except Exception:  # noqa: BLE001 - one observer must not suppress another
            _log.warning(
                "snapshot decode failure callback failed",
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )
        try:
            getattr(self._window, "note_decode_failed", lambda *_args: None)(
                str(path),
                str(reason),
            )
        except Exception:  # noqa: BLE001 - failure reporting is an isolation boundary
            _log.warning(
                "snapshot decode failure notification failed",
                exc_info=_log.isEnabledFor(logging.DEBUG),
            )
