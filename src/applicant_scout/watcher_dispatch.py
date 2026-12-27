"""Order screenshot events and buffer GUI work during watcher replacement."""

from __future__ import annotations

from collections.abc import Callable
import threading
from typing import Literal

from .screenshot import same_snapshot_source_generation, snapshot_source_order_key


class WatcherSignalGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._pending_generation: int | None = None
        self._last_issued_generation = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def prepare_next(self) -> int:
        with self._lock:
            # A failed replacement may already have queued GUI work. Restoring
            # the old active generation must never make the failed ID reusable.
            self._last_issued_generation += 1
            self._pending_generation = self._last_issued_generation
            return self._pending_generation

    def _replace_generation(self, generation: int) -> None:
        with self._lock:
            self._generation = generation
            self._pending_generation = None

    def commit(self, generation: int) -> None:
        self._replace_generation(generation)

    def restore(self, generation: int) -> None:
        self._replace_generation(generation)

    def invalidate(self) -> None:
        with self._lock:
            self._last_issued_generation += 1
            self._generation = self._last_issued_generation
            self._pending_generation = None

    def is_current(self, generation: int) -> bool:
        with self._lock:
            return generation == self._generation or generation == self._pending_generation


class PreparedWatcherSignalScheduler:
    """Buffer a prepared watcher's GUI work until its source commit succeeds."""

    def __init__(
        self,
        scheduler: Callable[[Callable[[], None]], None],
    ) -> None:
        self._scheduler = scheduler
        self._lock = threading.Lock()
        self._pending: list[Callable[[], None]] = []
        self._state: Literal["prepared", "committed", "cancelled"] = "prepared"

    def _dispatch(self, callback: Callable[[], None]) -> None:
        # Never execute this callback as a fallback here. Watcher signals may
        # arrive on watchdog's worker thread, while the callback mutates Qt and
        # the GUI-owned state machine. A scheduling failure must abort the
        # source transition instead of turning into a cross-thread GUI call.
        self._scheduler(callback)

    def schedule(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if self._state == "cancelled":
                return
            if self._state == "prepared":
                self._pending.append(callback)
                return
        self._dispatch(callback)

    def commit(self) -> None:
        with self._lock:
            if self._state != "prepared":
                return
            self._state = "committed"
            callbacks, self._pending = self._pending, []
        for callback in callbacks:
            self._dispatch(callback)

    def cancel(self) -> None:
        with self._lock:
            self._state = "cancelled"
            self._pending = []


class SnapshotSourceGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest_source_key: tuple[int, str, int, int] | None = None
        self._latest_source: object | None = None
        self._fragment_order: tuple[int, int, int] | None = None

    def accept(
        self,
        source: object | None,
        *,
        advance: bool = True,
        fragment_order: tuple[int, int, int] | None = None,
    ) -> bool:
        with self._lock:
            return self._accept_locked(source, advance=advance, fragment_order=fragment_order)

    def _accept_locked(
        self,
        source: object | None,
        *,
        advance: bool,
        fragment_order: tuple[int, int, int] | None,
    ) -> bool:
        source_key = snapshot_source_order_key(source)
        if source_key is None:
            if advance:
                self._fragment_order = None
            return True
        newer_file = self._latest_source_key is None or source_key > self._latest_source_key
        same_file = same_snapshot_source_generation(source, self._latest_source)
        if not advance:
            return newer_file and not same_file
        previous = self._fragment_order
        # The assembler verified the generation within this watcher and stream.
        # Keep the physical high-water for whole frames, other streams and errors.
        if previous is not None and fragment_order is not None and fragment_order[:2] == previous[:2]:
            if fragment_order[2] <= previous[2]:
                return False
        elif not newer_file or same_file:
            return False
        self._fragment_order = fragment_order
        if newer_file:
            self._latest_source_key = source_key
            self._latest_source = source
        return True
