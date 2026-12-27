"""Short-lived restart bridge for the latest live ApplicantScout snapshot."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from functools import wraps
import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from .atomic_io import atomic_write_text
from .producer_identity import (
    ProducerIdentity,
    normalize_producer_identity,
    producer_identities_conflict,
)
from .screenshot import (
    DecodedApplicant,
    DecodedLeaderKey,
    DecodedListing,
    DecodedRosterMember,
    DecodedVersion,
    Snapshot,
    validate_snapshot_for_application,
)


_log = logging.getLogger("applicant_scout.live_snapshot_cache")

LIVE_SNAPSHOT_CACHE_FILENAME = "last-live-snapshot.json"
LIVE_SNAPSHOT_CACHE_SCHEMA = 2
LIVE_SNAPSHOT_CACHE_TTL_SECONDS = 90.0
LIVE_SNAPSHOT_RESTORE_GRACE_SECONDS = 30.0
LIVE_SNAPSHOT_CLOSE_TIMEOUT_SECONDS = 2.0
LIVE_SNAPSHOT_DUPLICATE_SUPPRESSION_SECONDS = 2.0
_UNSCOPED_SOURCE_ID = "unscoped"
_LIVE_SNAPSHOT_FILE_LOCK = threading.RLock()
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _serialized_live_snapshot_io(
    function: Callable[_P, _R],
) -> Callable[_P, _R]:
    @wraps(function)
    def locked(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with _LIVE_SNAPSHOT_FILE_LOCK:
            return function(*args, **kwargs)

    return locked


@dataclass(frozen=True)
class RestoredLiveSnapshot:
    snapshot: Snapshot
    saved_at: float
    source_id: str


@dataclass(frozen=True)
class _PendingLiveSnapshotCacheOperation:
    kind: str
    source_id: str
    saved_at: float | None = None
    content: dict[str, Any] | None = None
    # H5: cheap value digest of the snapshot a "save" was built from. Lets
    # submit() skip the full asdict + deep-== when the steady-state resubmit
    # provably duplicates the last saved snapshot (see _snapshot_digest_key).
    digest: tuple[Any, ...] | None = None


def _freeze_digest_value(value: Any) -> Any:
    if isinstance(value, dict):
        return tuple(sorted((key, _freeze_digest_value(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_digest_value(item) for item in value)
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return repr(value)


def _snapshot_digest_key(snap: Snapshot) -> tuple[Any, ...]:
    """Cheap value key mirroring _snapshot_to_dict field-for-field (H5).

    Scalar tuple reads (~10us for a 40-applicant snapshot) instead of a full
    asdict (~140us) plus deep dict comparison. Digest equality implies
    identical serialized content, so suppressing on digest equality can never
    drop a changed snapshot. If a field is ever added to the decoded
    dataclasses, test_snapshot_digest_covers_all_serialized_fields fails and
    points here.
    """
    listing = snap.listing
    version = snap.version
    leader_key = snap.leader_key
    return (
        bool(snap.terminal_clear),
        bool(snap.lfg_unavailable),
        bool(snap.roster_unavailable),
        bool(snap.applicants_unavailable),
        (
            listing.activity_id,
            listing.key_level,
            listing.dungeon_name,
            listing.listing_name,
            listing.comment,
            listing.category_id,
            listing.difficulty_id,
        )
        if listing is not None
        else None,
        (
            version.addon_version,
            version.game_version,
            version.region_id,
            version.player_name,
        )
        if version is not None
        else None,
        (leader_key.key_level, leader_key.challenge_map_id, leader_key.player_name)
        if leader_key is not None
        else None,
        tuple(
            (
                applicant.applicant_id,
                applicant.class_id,
                applicant.spec_id,
                applicant.ilvl,
                applicant.score,
                applicant.role,
                applicant.name,
                applicant.main_score,
                applicant.rio_profile,
                applicant.rio_best_key,
                applicant.rio_best_dungeon_key,
                applicant.rio_timed_at_or_above,
                applicant.rio_timed_at_or_above_minus1,
                applicant.rio_timed_at_or_above_minus2,
                applicant.rio_completed_at_or_above_minus1,
                applicant.rio_dungeon_count,
                _freeze_digest_value(applicant.rio_dungeons),
                applicant.member_idx,
            )
            for applicant in snap.applicants
        ),
        tuple(
            (
                member.unit_index,
                member.flags,
                member.subgroup,
                member.class_id,
                member.spec_id,
                member.ilvl,
                member.score,
                member.main_score,
                member.rio_profile,
                member.rio_best_key,
                member.rio_best_dungeon_key,
                member.rio_timed_at_or_above,
                member.rio_timed_at_or_above_minus1,
                member.rio_timed_at_or_above_minus2,
                member.rio_completed_at_or_above_minus1,
                member.rio_dungeon_count,
                member.role,
                member.name,
                _freeze_digest_value(member.rio_dungeons),
            )
            for member in snap.roster
        ),
    )


def live_snapshot_cache_path(cache_dir: Path) -> Path:
    return cache_dir / LIVE_SNAPSHOT_CACHE_FILENAME


def live_snapshot_source_identity(screenshots_dir: Path) -> str:
    """Return a stable lexical identity without probing the source filesystem."""
    return os.path.normcase(os.path.abspath(os.fspath(screenshots_dir)))


def _coerce_source_id(source_id: object) -> str:
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("live snapshot source identity is empty")
    return source_id


def _cache_content(snap: Snapshot, source_id: str) -> dict[str, Any]:
    return {
        "source_id": source_id,
        "snapshot": _snapshot_to_dict(snap),
    }


def _snapshot_context(snap: Snapshot) -> dict[str, Any]:
    return {
        "listing": asdict(snap.listing) if snap.listing is not None else None,
        "player_name": (
            snap.version.player_name if snap.version is not None else None
        ),
        "region_id": snap.version.region_id if snap.version is not None else None,
    }


def _saved_content_context(content: dict[str, Any]) -> dict[str, Any] | None:
    snapshot = content.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    version = snapshot.get("version")
    player_name = version.get("player_name") if isinstance(version, dict) else None
    region_id = version.get("region_id") if isinstance(version, dict) else None
    return {
        "listing": snapshot.get("listing"),
        "player_name": player_name,
        "region_id": region_id,
    }


def _snapshot_producer_context(snap: Snapshot) -> dict[str, Any] | None:
    if snap.version is None:
        return None
    return {
        "player_name": snap.version.player_name,
        "region_id": snap.version.region_id,
    }


def _saved_content_producer_context(
    content: dict[str, Any],
) -> dict[str, Any] | None:
    snapshot = content.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    version = snapshot.get("version")
    if not isinstance(version, dict):
        return None
    return {
        "player_name": version.get("player_name"),
        "region_id": version.get("region_id"),
    }


def _producer_identity(context: dict[str, Any] | None) -> ProducerIdentity:
    if context is None:
        return "", "", None
    return normalize_producer_identity(context.get("player_name"), context.get("region_id"))


def _producer_contexts_conflict(
    left: dict[str, Any] | None,
    right: dict[str, Any] | None,
) -> bool:
    return producer_identities_conflict(_producer_identity(left), _producer_identity(right))


def is_persistable_live_snapshot(snap: Snapshot) -> bool:
    return (
        snap.listing is not None
        and not snap.terminal_clear
        and not snap.lfg_unavailable
        and not snap.roster_unavailable
        and not snap.applicants_unavailable
    )


def _should_clear_cache_for_snapshot(snap: Snapshot) -> bool:
    if snap.terminal_clear:
        return True
    return snap.listing is None and not snap.lfg_unavailable


@_serialized_live_snapshot_io
def clear_live_snapshot(cache_dir: Path) -> bool:
    path = live_snapshot_cache_path(cache_dir)
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError as exc:
        _log.warning("Failed to remove live snapshot cache %s: %s", path, exc)
        return False
    return True


def save_live_snapshot(
    cache_dir: Path,
    snap: Snapshot,
    *,
    source_id: str = _UNSCOPED_SOURCE_ID,
    now: float | None = None,
) -> bool:
    try:
        source_id = _coerce_source_id(source_id)
    except ValueError as exc:
        _log.warning("Failed to save live snapshot cache: %s", exc)
        return False
    try:
        observed_at = _coerce_timestamp(time.time() if now is None else now)
    except ValueError as exc:
        _log.warning("Failed to save live snapshot cache: %s", exc)
        return False
    operation = _operation_for_snapshot(
        snap,
        source_id=source_id,
        now=observed_at,
    )
    if operation is None:
        return True
    return _perform_live_snapshot_cache_operation(cache_dir, operation)


def _clear_live_snapshot_if_context_differs(
    cache_dir: Path,
    expected_context: dict[str, Any],
    *,
    source_id: str,
    now: float | None,
) -> bool:
    restored, read_completed = _load_live_snapshot(
        cache_dir,
        expected_source_id=source_id,
        now=now,
    )
    if restored is None:
        return read_completed
    if _snapshot_context(restored.snapshot) == expected_context:
        return True
    return clear_live_snapshot(cache_dir)


def _clear_live_snapshot_if_producer_differs(
    cache_dir: Path,
    incoming_producer: dict[str, Any] | None,
    *,
    source_id: str,
    now: float | None,
) -> bool:
    restored, read_completed = _load_live_snapshot(
        cache_dir,
        expected_source_id=source_id,
        now=now,
    )
    if restored is None:
        return read_completed
    if not _producer_contexts_conflict(
        _snapshot_producer_context(restored.snapshot),
        incoming_producer,
    ):
        return True
    return clear_live_snapshot(cache_dir)


def _save_live_snapshot_content(
    cache_dir: Path,
    content: dict[str, Any],
    *,
    saved_at: float,
) -> bool:
    payload = {
        "schema": LIVE_SNAPSHOT_CACHE_SCHEMA,
        "saved_at": saved_at,
        **content,
    }
    path = live_snapshot_cache_path(cache_dir)
    try:
        atomic_write_text(
            path,
            json.dumps(
                payload,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ),
            private=True,
        )
    except (OSError, TypeError, ValueError) as exc:
        _log.warning("Failed to save live snapshot cache %s: %s", path, exc)
        return False
    return True


@_serialized_live_snapshot_io
def _perform_live_snapshot_cache_operation(
    cache_dir: Path,
    operation: _PendingLiveSnapshotCacheOperation,
) -> bool:
    if operation.kind == "clear":
        return clear_live_snapshot(cache_dir)
    if (
        operation.kind == "clear_if_context_differs"
        and operation.content is not None
    ):
        return _clear_live_snapshot_if_context_differs(
            cache_dir,
            operation.content,
            source_id=operation.source_id,
            now=operation.saved_at,
        )
    if operation.kind == "clear_if_producer_differs":
        return _clear_live_snapshot_if_producer_differs(
            cache_dir,
            operation.content,
            source_id=operation.source_id,
            now=operation.saved_at,
        )
    if (
        operation.kind == "save"
        and operation.content is not None
        and operation.saved_at is not None
    ):
        return _save_live_snapshot_content(
            cache_dir,
            operation.content,
            saved_at=operation.saved_at,
        )
    return True


class LiveSnapshotCacheWriter:
    def __init__(
        self,
        cache_dir: Path,
        *,
        source_id: str = _UNSCOPED_SOURCE_ID,
        defer_saves: bool = True,
        save_debounce_seconds: float = 0.25,
        close_timeout_seconds: float = LIVE_SNAPSHOT_CLOSE_TIMEOUT_SECONDS,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._source_id = _coerce_source_id(source_id)
        self._defer_saves = bool(defer_saves)
        self._save_debounce_seconds = max(0.0, float(save_debounce_seconds))
        self._close_timeout_seconds = max(0.0, float(close_timeout_seconds))
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: _PendingLiveSnapshotCacheOperation | None = None
        self._timer: threading.Timer | None = None
        self._closed = False
        self._close_requested = threading.Event()
        self._close_lock = threading.Lock()
        self._close_worker: threading.Thread | None = None
        self._close_result = False
        self._generation = 0
        self._last_saved_content: dict[str, Any] | None = None
        self._last_saved_at: float | None = None
        self._last_saved_digest: tuple[Any, ...] | None = None
        self._latest_logical_operation: (
            _PendingLiveSnapshotCacheOperation | None
        ) = None

    @property
    def source_id(self) -> str:
        with self._lock:
            return self._source_id

    def rebind_source(self, source_id: str) -> bool:
        """Commit a new source after draining and retiring old-source writes."""
        next_source_id = _coerce_source_id(source_id)
        with self._write_lock:
            with self._lock:
                if self._close_requested.is_set() or self._closed or next_source_id == self._source_id:
                    return False
                self._source_id = next_source_id
                self._generation += 1
                self._cancel_timer_locked()
                self._pending = None
                self._last_saved_content = None
                self._last_saved_at = None
                self._last_saved_digest = None
                clear_operation = _PendingLiveSnapshotCacheOperation(
                    "clear",
                    next_source_id,
                )
                self._latest_logical_operation = clear_operation
                generation = self._generation
            if not self._perform_operation(clear_operation):
                # WHY: a transient filesystem failure must not let a later
                # A -> B -> A rebind restore A's stale on-disk snapshot. A
                # concurrently submitted save is newer and therefore wins.
                self._requeue_failed_operation(clear_operation, generation)
                _log.warning(
                    "Could not remove the previous source's live snapshot cache."
                )
        return True

    def submit(self, snap: Snapshot, *, now: float | None = None) -> None:
        if self._close_requested.is_set():
            return
        with self._lock:
            source_id = self._source_id
            generation = self._generation
        try:
            observed_at = _coerce_timestamp(time.time() if now is None else now)
        except ValueError as exc:
            _log.warning(
                "Ignoring live snapshot cache operation with invalid timestamp: %s",
                exc,
            )
            return
        # H5: cheap digest first — a steady-state resubmit that provably
        # duplicates the last saved snapshot skips the full asdict build and
        # the deep content comparison entirely.
        digest = _snapshot_digest_key(snap)
        with self._lock:
            if self._closed or self._close_requested.is_set():
                return
            # Building outside the lock may overlap a clear or A -> B -> A
            # source switch. The same source name does not revive old work.
            if generation != self._generation or source_id != self._source_id:
                return
            if self._suppress_unchanged_save_locked(digest, observed_at):
                return
        operation = _operation_for_snapshot(snap, source_id=source_id, now=observed_at)
        if operation is None:
            return
        if operation.kind == "save":
            operation = replace(operation, digest=digest)
        flush_now = False
        with self._lock:
            if self._closed or self._close_requested.is_set():
                return
            # Building outside the lock may overlap a clear or A -> B -> A
            # source switch. The same source name does not revive old work.
            if generation != self._generation or operation.source_id != self._source_id:
                return
            operation = self._coalesce_operation_locked(operation)
            if operation is None:
                return
            if self._is_recent_duplicate_locked(operation):
                return
            self._pending = operation
            self._latest_logical_operation = operation
            if self._defer_saves:
                self._schedule_locked()
            else:
                flush_now = True
        if flush_now:
            self.flush()

    def _suppress_unchanged_save_locked(
        self, digest: tuple[Any, ...], observed_at: float
    ) -> bool:
        """Skip a resubmit the duplicate filter would provably drop (H5).

        Caller must hold self._lock with a current generation/source. Mirrors
        _is_recent_duplicate_locked's save branch without building the full
        operation: digest equality implies identical serialized content, so a
        pending-free writer whose latest logical and last saved snapshots share
        this digest performs no write and changes no state for the resubmit.
        """
        if self._pending is not None:
            return False
        latest = self._latest_logical_operation
        if (
            latest is None
            or latest.kind != "save"
            or latest.digest != digest
        ):
            return False
        if self._last_saved_digest != digest or self._last_saved_at is None:
            return False
        elapsed = observed_at - self._last_saved_at
        return 0.0 <= elapsed <= LIVE_SNAPSHOT_DUPLICATE_SUPPRESSION_SECONDS

    def flush(self) -> bool:
        # WHY: claim and requeue under the write barrier so close cannot observe
        # a false-empty queue between a failed I/O attempt and its retry state.
        with self._write_lock:
            with self._lock:
                self._cancel_timer_locked()
                if self._closed or self._close_requested.is_set():
                    return self._pending is None
                operation = self._pending
                self._pending = None
                generation = self._generation
            if operation is None:
                return True
            succeeded = self._perform_operation(operation)
            if succeeded:
                self._record_successful_operation(operation, generation)
            if not succeeded:
                self._requeue_failed_operation(operation, generation)
            return succeeded

    def invalidate(self) -> None:
        with self._lock:
            self._generation += 1
            self._cancel_timer_locked()
            self._pending = None
            self._last_saved_content = None
            self._last_saved_at = None
            self._last_saved_digest = None
            self._latest_logical_operation = None
        with self._write_lock:
            pass

    def clear(self) -> bool:
        """Serialize a durable clear after any in-flight save."""
        with self._write_lock:
            with self._lock:
                if self._closed or self._close_requested.is_set():
                    return False
                self._generation += 1
                self._cancel_timer_locked()
                self._pending = None
                self._last_saved_content = None
                self._last_saved_at = None
                self._last_saved_digest = None
                operation = _PendingLiveSnapshotCacheOperation(
                    "clear",
                    self._source_id,
                )
                self._latest_logical_operation = operation
                generation = self._generation
            succeeded = self._perform_operation(operation)
            if succeeded:
                self._record_successful_operation(operation, generation)
            else:
                self._requeue_failed_operation(operation, generation)
            return succeeded

    def close(self) -> bool:
        # Native persistence cannot be interrupted. Retain one daemon owner,
        # while the caller's single deadline includes locks and pending I/O.
        deadline = time.monotonic() + self._close_timeout_seconds
        self._close_requested.set()
        for _attempt in range(2):
            result = self._close_attempt(deadline)
            if result is not None:
                return result
        _log.warning("Live snapshot shutdown is incomplete; persistence remains pending.")
        return False

    def _close_attempt(self, deadline: float) -> bool | None:
        """Return None when a prior caller's worker has exited without saving."""
        if not self._close_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            _log.warning("Live snapshot shutdown did not complete within its deadline.")
            return False
        completed = False
        joining = False
        start_failed = False
        try:
            worker = self._close_worker
            if worker is None or not worker.is_alive():
                joining_existing = False
                if worker is not None and self._close_result:
                    completed = True
                    return True
                if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    return False
                try:
                    self._closed = True
                    self._cancel_timer_locked()
                    if time.monotonic() >= deadline:
                        if not self._write_lock.acquire(blocking=False):
                            return False
                        try:
                            completed = self._pending is None
                            return completed
                        finally:
                            self._write_lock.release()
                finally:
                    self._lock.release()
                self._close_result = False
                worker = threading.Thread(
                    target=lambda: self._finish_close(deadline),
                    name="ApplicantScoutLiveSnapshotClose",
                    daemon=True,
                )
                self._close_worker = worker
                try:
                    worker.start()
                except Exception:  # noqa: BLE001 - retain pending persistence
                    self._close_worker = None
                    start_failed = True
                    return False
            else:
                joining_existing = True
            joining = True
        finally:
            self._close_lock.release()
            if start_failed:
                _log.warning("Could not start live snapshot shutdown worker; persistence remains pending.")
            elif not joining and not completed:
                _log.warning("Live snapshot shutdown did not complete within its deadline.")
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if not worker.is_alive():
            if self._close_result:
                return True
            if joining_existing and time.monotonic() < deadline:
                # The worker kept the original caller's deadline. This caller
                # can still take ownership once within its own remaining time.
                return None
        _log.warning("Live snapshot shutdown is incomplete; persistence remains pending.")
        return False

    def _finish_close(self, deadline: float) -> None:
        if not self._write_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return
        operation: _PendingLiveSnapshotCacheOperation | None = None
        generation = 0
        try:
            if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return
            try:
                operation = self._pending
                generation = self._generation
                if operation is not None:
                    if time.monotonic() >= deadline:
                        return
                    self._pending = None
            finally:
                self._lock.release()
            if operation is None:
                self._close_result = True
                return
            # Retry once only while the same caller deadline permits a new
            # operation. A timed-out in-flight failure remains available to
            # a later close after this worker has finished.
            for _attempt in range(2):
                if time.monotonic() >= deadline:
                    break
                if self._perform_operation(operation):
                    self._record_successful_operation(operation, generation)
                    self._close_result = True
                    return
            self._requeue_failed_operation(operation, generation)
            _log.warning("Live snapshot shutdown persistence remains pending after failed attempts.")
        except Exception:  # noqa: BLE001 - shutdown must preserve failed work
            if operation is not None:
                self._requeue_failed_operation(operation, generation)
            _log.warning("Live snapshot shutdown persistence failed.", exc_info=True)
        finally:
            self._write_lock.release()

    def _schedule_locked(self) -> None:
        if self._timer is not None:
            return
        timer = threading.Timer(self._save_debounce_seconds, self.flush)
        timer.daemon = True
        self._timer = timer
        try:
            timer.start()
        except Exception:
            # A failed Thread.start leaves no worker that can clear this slot.
            # Keep the pending operation, but release the timer sentinel so a
            # later snapshot can schedule persistence again.
            if self._timer is timer:
                self._timer = None
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001 - retain the original start error
                pass
            raise

    def _cancel_timer_locked(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None:
            timer.cancel()

    def _requeue_failed_operation(
        self,
        operation: _PendingLiveSnapshotCacheOperation,
        generation: int,
    ) -> None:
        with self._lock:
            if self._pending is not None or generation != self._generation:
                return
            self._pending = operation
            if not self._closed and not self._close_requested.is_set() and self._defer_saves:
                self._schedule_locked()

    def _perform_operation(self, operation: _PendingLiveSnapshotCacheOperation) -> bool:
        return _perform_live_snapshot_cache_operation(self._cache_dir, operation)

    def _coalesce_operation_locked(
        self,
        operation: _PendingLiveSnapshotCacheOperation,
    ) -> _PendingLiveSnapshotCacheOperation | None:
        if operation.kind not in {
            "clear_if_context_differs",
            "clear_if_producer_differs",
        }:
            return operation
        if self._pending is not None and self._pending.kind == "clear":
            return None
        latest = self._latest_logical_operation
        if latest is None or latest.source_id != operation.source_id:
            return operation
        if latest.kind == "clear":
            return None
        if latest.kind == "save" and latest.content is not None:
            if operation.kind == "clear_if_producer_differs":
                conflicts = _producer_contexts_conflict(
                    _saved_content_producer_context(latest.content),
                    operation.content,
                )
                return (
                    _PendingLiveSnapshotCacheOperation("clear", operation.source_id)
                    if conflicts
                    else None
                )
            if operation.content is None:
                return operation
            return (
                None
                if _saved_content_context(latest.content) == operation.content
                else _PendingLiveSnapshotCacheOperation("clear", operation.source_id)
            )
        if latest.kind != operation.kind:
            return _PendingLiveSnapshotCacheOperation("clear", operation.source_id)
        if latest.kind == "clear_if_context_differs":
            return (
                None
                if latest.content == operation.content
                else _PendingLiveSnapshotCacheOperation("clear", operation.source_id)
            )
        if latest.kind == "clear_if_producer_differs":
            if latest.content == operation.content:
                return None
            # A later partial capture must not weaken an earlier check
            # against the on-disk producer. A placeholder proves nothing,
            # and compatible names can carry complementary realm/region data.
            previous = _producer_identity(latest.content)
            incoming = _producer_identity(operation.content)
            if producer_identities_conflict(previous, incoming):
                return _PendingLiveSnapshotCacheOperation("clear", operation.source_id)
            if not incoming[0] or operation.content is None:
                return None
            if not previous[0] or latest.content is None:
                return operation
            merged = operation.content.copy()
            if not incoming[1]:
                merged["player_name"] = latest.content["player_name"]
            if not incoming[2]:
                merged["region_id"] = latest.content["region_id"]
            return replace(operation, content=merged)
        return operation

    def _is_recent_duplicate_locked(
        self,
        operation: _PendingLiveSnapshotCacheOperation,
    ) -> bool:
        # Caller must hold self._lock. A pending operation is never skipped:
        # replacing it preserves the newest timestamp and lets clear/save order
        # continue to follow the latest accepted snapshot.
        if self._pending is not None or operation.kind != "save":
            return False
        if operation.content is None or operation.saved_at is None:
            return False
        latest = self._latest_logical_operation
        if (
            latest is None
            or latest.kind != "save"
            or latest.content != operation.content
        ):
            return False
        if self._last_saved_content != operation.content:
            return False
        if self._last_saved_at is None:
            return False
        elapsed = operation.saved_at - self._last_saved_at
        return 0.0 <= elapsed <= LIVE_SNAPSHOT_DUPLICATE_SUPPRESSION_SECONDS

    def _record_successful_operation(
        self,
        operation: _PendingLiveSnapshotCacheOperation,
        generation: int,
    ) -> None:
        with self._lock:
            if generation != self._generation:
                return
            if operation.kind == "save":
                self._last_saved_content = operation.content
                self._last_saved_at = operation.saved_at
                self._last_saved_digest = operation.digest
                return
            self._last_saved_content = None
            self._last_saved_at = None
            self._last_saved_digest = None


def _operation_for_snapshot(
    snap: Snapshot,
    *,
    source_id: str,
    now: float | None,
) -> _PendingLiveSnapshotCacheOperation | None:
    try:
        observed_at = _coerce_timestamp(time.time() if now is None else now)
    except ValueError as exc:
        _log.warning(
            "Ignoring live snapshot cache operation with invalid timestamp: %s",
            exc,
        )
        return None
    if _should_clear_cache_for_snapshot(snap):
        return _PendingLiveSnapshotCacheOperation("clear", source_id)
    if (
        (snap.applicants_unavailable or snap.roster_unavailable)
        and not snap.lfg_unavailable
        and snap.listing is not None
    ):
        return _PendingLiveSnapshotCacheOperation(
            "clear_if_context_differs",
            source_id,
            saved_at=observed_at,
            content=_snapshot_context(snap),
        )
    if snap.lfg_unavailable and snap.version is not None:
        return _PendingLiveSnapshotCacheOperation(
            "clear_if_producer_differs",
            source_id,
            saved_at=observed_at,
            content=_snapshot_producer_context(snap),
        )
    if not is_persistable_live_snapshot(snap):
        return None
    return _PendingLiveSnapshotCacheOperation(
        "save",
        source_id,
        saved_at=observed_at,
        content=_cache_content(snap, source_id),
    )


@_serialized_live_snapshot_io
def load_live_snapshot(
    cache_dir: Path,
    *,
    expected_source_id: str | None = None,
    now: float | None = None,
) -> RestoredLiveSnapshot | None:
    restored, _ = _load_live_snapshot(
        cache_dir, expected_source_id=expected_source_id, now=now,
    )
    return restored


def _load_live_snapshot(
    cache_dir: Path,
    *,
    expected_source_id: str | None,
    now: float | None,
) -> tuple[RestoredLiveSnapshot | None, bool]:
    """Read the snapshot and report whether inspection or removal completed."""
    path = live_snapshot_cache_path(cache_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, True
    except UnicodeDecodeError as exc:
        _log.warning("Discarding invalid live snapshot cache %s: %s", path, exc)
        return None, clear_live_snapshot(cache_dir)
    except OSError as exc:
        _log.warning("Failed to read live snapshot cache %s: %s", path, exc)
        return None, False
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("cache root is not an object")
        if data.get("schema") != LIVE_SNAPSHOT_CACHE_SCHEMA:
            raise ValueError("unsupported cache schema")
        source_id = _coerce_source_id(_required_field(data, "source_id"))
        if (
            expected_source_id is not None
            and source_id != _coerce_source_id(expected_source_id)
        ):
            return None, clear_live_snapshot(cache_dir)
        current_time = _coerce_timestamp(time.time() if now is None else now)
        saved_at = _strict_timestamp_field(data, "saved_at")
        if saved_at > current_time + 1.0:
            raise ValueError("saved_at is in the future")
        if current_time - saved_at > LIVE_SNAPSHOT_CACHE_TTL_SECONDS:
            return None, clear_live_snapshot(cache_dir)
        snapshot_data = _required_field(data, "snapshot")
        if not isinstance(snapshot_data, dict):
            raise ValueError("snapshot is not an object")
        snap = _snapshot_from_dict(snapshot_data)
        if not is_persistable_live_snapshot(snap):
            raise ValueError("cached snapshot is not a live listing snapshot")
        return RestoredLiveSnapshot(
            snapshot=snap,
            saved_at=saved_at,
            source_id=source_id,
        ), True
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
        _log.warning("Discarding invalid live snapshot cache %s: %s", path, exc)
        return None, clear_live_snapshot(cache_dir)


@_serialized_live_snapshot_io
def clear_live_snapshot_if_saved_at(
    cache_dir: Path,
    expected_saved_at: float,
    *,
    expected_source_id: str | None = None,
) -> bool:
    path = live_snapshot_cache_path(cache_dir)
    try:
        expected = _coerce_timestamp(expected_saved_at)
    except ValueError:
        return False
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning("Failed to inspect live snapshot cache %s: %s", path, exc)
        return False
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("cache root is not an object")
        if data.get("schema") != LIVE_SNAPSHOT_CACHE_SCHEMA:
            raise ValueError("unsupported cache schema")
        source_id = _coerce_source_id(_required_field(data, "source_id"))
        saved_at = _strict_timestamp_field(data, "saved_at")
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
        _log.warning("Discarding invalid live snapshot cache %s: %s", path, exc)
        return clear_live_snapshot(cache_dir)
    if saved_at != expected:
        return False
    if (
        expected_source_id is not None
        and source_id != _coerce_source_id(expected_source_id)
    ):
        return False
    return clear_live_snapshot(cache_dir)


def _snapshot_to_dict(snap: Snapshot) -> dict[str, Any]:
    return {
        "listing": asdict(snap.listing) if snap.listing is not None else None,
        "version": asdict(snap.version) if snap.version is not None else None,
        "leader_key": asdict(snap.leader_key) if snap.leader_key is not None else None,
        "applicants": [asdict(applicant) for applicant in snap.applicants],
        "roster": [asdict(member) for member in snap.roster],
        "terminal_clear": bool(snap.terminal_clear),
        "lfg_unavailable": bool(snap.lfg_unavailable),
        "roster_unavailable": bool(snap.roster_unavailable),
        "applicants_unavailable": bool(snap.applicants_unavailable),
    }


def _snapshot_from_dict(data: dict[str, Any]) -> Snapshot:
    snap = Snapshot(
        listing=_optional_object(data, "listing", _decoded_listing_from_dict),
        version=_optional_object(data, "version", _decoded_version_from_dict),
        leader_key=_optional_object(
            data,
            "leader_key",
            _decoded_leader_key_from_dict,
        ),
        applicants=[
            _decoded_applicant_from_dict(item)
            for item in _list_of_dicts(_required_field(data, "applicants"))
        ],
        roster=[
            _decoded_roster_member_from_dict(item)
            for item in _list_of_dicts(_required_field(data, "roster"))
        ],
        terminal_clear=_strict_bool(_required_field(data, "terminal_clear")),
        lfg_unavailable=_strict_bool(_required_field(data, "lfg_unavailable")),
        roster_unavailable=_optional_bool_field(data, "roster_unavailable"),
        applicants_unavailable=_optional_bool_field(
            data,
            "applicants_unavailable",
        ),
        source=None,
    )
    return validate_snapshot_for_application(snap)


def _decoded_listing_from_dict(data: dict[str, Any]) -> DecodedListing:
    return DecodedListing(
        activity_id=_strict_uint_field(data, "activity_id", maximum=0xFFFFFFFF),
        key_level=_strict_uint_field(data, "key_level"),
        dungeon_name=_strict_str_field(data, "dungeon_name"),
        listing_name=_strict_str_field(data, "listing_name"),
        comment=_strict_str_field(data, "comment"),
        category_id=_strict_uint_field(data, "category_id", maximum=0xFFFF),
        difficulty_id=_strict_uint_field(data, "difficulty_id", maximum=0xFFFF),
    )


def _decoded_leader_key_from_dict(data: dict[str, Any]) -> DecodedLeaderKey:
    return DecodedLeaderKey(
        key_level=_strict_uint_field(data, "key_level"),
        challenge_map_id=_strict_uint_field(data, "challenge_map_id", maximum=0xFFFF),
        player_name=_strict_str_field(data, "player_name"),
    )


def _decoded_version_from_dict(data: dict[str, Any]) -> DecodedVersion:
    return DecodedVersion(
        addon_version=_strict_str_field(data, "addon_version"),
        game_version=_strict_str_field(data, "game_version"),
        region_id=_strict_uint_field(data, "region_id"),
        player_name=_strict_str_field(data, "player_name"),
    )


def _decoded_applicant_from_dict(data: dict[str, Any]) -> DecodedApplicant:
    return DecodedApplicant(
        applicant_id=_strict_uint_field(data, "applicant_id", maximum=0xFFFFFFFF),
        class_id=_strict_uint_field(data, "class_id"),
        spec_id=_strict_uint_field(data, "spec_id", maximum=0xFFFF),
        ilvl=_strict_uint_field(data, "ilvl", maximum=0xFFFF),
        score=_strict_uint_field(data, "score", maximum=0xFFFF),
        role=_strict_uint_field(data, "role", maximum=3),
        name=_strict_str_field(data, "name"),
        main_score=_strict_uint_field(data, "main_score", maximum=0xFFFF),
        rio_profile=_strict_bool(_required_field(data, "rio_profile")),
        rio_best_key=_strict_uint_field(data, "rio_best_key"),
        rio_best_dungeon_key=_strict_uint_field(data, "rio_best_dungeon_key"),
        rio_timed_at_or_above=_strict_uint_field(data, "rio_timed_at_or_above"),
        rio_timed_at_or_above_minus1=_strict_uint_field(
            data,
            "rio_timed_at_or_above_minus1",
        ),
        rio_timed_at_or_above_minus2=_strict_uint_field(
            data,
            "rio_timed_at_or_above_minus2",
        ),
        rio_completed_at_or_above_minus1=_strict_uint_field(
            data,
            "rio_completed_at_or_above_minus1",
        ),
        rio_dungeon_count=_strict_uint_field(data, "rio_dungeon_count"),
        rio_dungeons=_list_of_dicts(_required_field(data, "rio_dungeons")),
        member_idx=_strict_uint_field(data, "member_idx", minimum=1, maximum=5),
    )


def _decoded_roster_member_from_dict(data: dict[str, Any]) -> DecodedRosterMember:
    return DecodedRosterMember(
        unit_index=_strict_uint_field(data, "unit_index"),
        flags=_strict_uint_field(data, "flags"),
        subgroup=_strict_uint_field(data, "subgroup"),
        class_id=_strict_uint_field(data, "class_id"),
        spec_id=_strict_uint_field(data, "spec_id", maximum=0xFFFF),
        ilvl=_strict_uint_field(data, "ilvl", maximum=0xFFFF),
        score=_strict_uint_field(data, "score", maximum=0xFFFF),
        main_score=_strict_uint_field(data, "main_score", maximum=0xFFFF),
        rio_profile=_strict_bool(_required_field(data, "rio_profile")),
        rio_best_key=_strict_uint_field(data, "rio_best_key"),
        rio_best_dungeon_key=_strict_uint_field(data, "rio_best_dungeon_key"),
        rio_timed_at_or_above=_strict_uint_field(data, "rio_timed_at_or_above"),
        rio_timed_at_or_above_minus1=_strict_uint_field(
            data,
            "rio_timed_at_or_above_minus1",
        ),
        rio_timed_at_or_above_minus2=_strict_uint_field(
            data,
            "rio_timed_at_or_above_minus2",
        ),
        rio_completed_at_or_above_minus1=_strict_uint_field(
            data,
            "rio_completed_at_or_above_minus1",
        ),
        rio_dungeon_count=_strict_uint_field(data, "rio_dungeon_count"),
        role=_strict_uint_field(data, "role", maximum=3),
        name=_strict_str_field(data, "name"),
        rio_dungeons=_list_of_dicts(_required_field(data, "rio_dungeons")),
    )


def _optional_object(
    data: dict[str, Any],
    key: str,
    loader,
):
    value = _required_field(data, key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{key} payload is not an object")
    return loader(value)


def _list_of_dicts(data: object) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        raise ValueError("expected list")
    if not all(isinstance(item, dict) for item in data):
        raise ValueError("expected list of objects")
    return [dict(item) for item in data]


def _required_field(data: dict[str, Any], key: str) -> object:
    if key not in data:
        raise ValueError(f"{key} is missing")
    return data[key]


def _strict_uint_field(
    data: dict[str, Any],
    key: str,
    *,
    minimum: int = 0,
    maximum: int = 0xFF,
) -> int:
    # These cached fields come from unsigned wire integers. Validate before
    # restoring them into scoring or Qt; Python integers have no size limit.
    value = _required_field(data, key)
    if type(value) is not int:
        raise ValueError(f"{key} expected int")
    if not minimum <= value <= maximum:
        raise ValueError(f"{key} outside supported range {minimum}..{maximum}")
    return value


def _strict_str_field(data: dict[str, Any], key: str) -> str:
    value = _required_field(data, key)
    if isinstance(value, str):
        return value
    raise ValueError(f"{key} expected string")


def _strict_bool(value: object) -> bool:
    if type(value) is bool:
        return value
    raise ValueError("expected bool")


def _optional_bool_field(
    data: dict[str, Any],
    key: str,
    *,
    default: bool = False,
) -> bool:
    if key not in data:
        return default
    return _strict_bool(data[key])


def _strict_timestamp_field(data: dict[str, Any], key: str) -> float:
    return _coerce_timestamp(_required_field(data, key))


def _coerce_timestamp(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timestamp is not numeric")
    try:
        timestamp = float(value)
    except OverflowError:
        raise ValueError("timestamp is not finite") from None
    if not math.isfinite(timestamp):
        raise ValueError("timestamp is not finite")
    return timestamp
