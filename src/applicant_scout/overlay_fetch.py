"""Pure fetch-completion reconciliation for the overlay (P2 extraction).

Decision half of ``OverlayWindow._on_fetch_done``: given the fetched
identity, the applicant's current identity, and the delivered ranks, decide
what the window must do — without touching Qt, timers, or the thread pool.
The window method stays a thin controller: it owns waiter fan-out,
in-flight bookkeeping, quota refresh, and Applicant mutation, and branches
on the returned :class:`FetchReconciliation`.

"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from .fetch_operation import FetchOperation
from .metric_preferences import DEFAULT_METRIC_PREFERENCES, MetricPreferences
from .wcl import WCL_ERROR_RESTRICTED

@dataclass(frozen=True)
class FetchIdentity:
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


#: Terminal fetch states that keep their row content when a stale completion
#: for another target arrives.
_TERMINAL_FETCH_STATUSES: frozenset[str] = frozenset(
    {"error", "not_found", "restricted"}
)

FetchAction = Literal[
    "no_row",
    "metrics_disabled",
    "missing_realm",
    "current_prefs_disabled",
    "already_current",
    "stale_terminal",
    "stale_relaunch",
    "apply_not_found",
    "apply_restricted",
    "apply_error",
    "apply_ready",
]


@dataclass(frozen=True, slots=True)
class FetchReconciliation:
    """What ``_on_fetch_done`` must do for one fetched identity."""

    action: FetchAction


def same_fetch_target(
    left: FetchIdentity, right: FetchIdentity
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


def reconcile_fetch_done(
    *,
    applicant: object | None,
    fetched_identity: FetchIdentity,
    current: tuple[FetchIdentity, str] | None,
    was_current: bool,
    ranks: object,
    metrics_enabled: bool,
) -> FetchReconciliation:
    """Decide the outcome of one fetch completion.

    ``applicant`` is the row for the fetched identity (or ``None`` when the
    row is gone); ``current`` is the freshly computed
    ``(identity, charname)`` for that applicant (or ``None`` for missing
    realm); ``ranks`` carries ``not_found``/``error``/``error_kind``.
    Branch order matches ``OverlayWindow._on_fetch_done``.
    """
    if applicant is None:
        return FetchReconciliation(action="no_row")
    if not metrics_enabled:
        return FetchReconciliation(action="metrics_disabled")
    if current is None:
        return FetchReconciliation(action="missing_realm")
    current_identity, _charname = current
    current_prefs = current_identity.metric_preferences
    if not current_prefs.any_enabled:
        return FetchReconciliation(action="current_prefs_disabled")
    covers_current = fetched_identity.metric_preferences.covers(current_prefs)
    same_target = same_fetch_target(current_identity, fetched_identity)
    if (
        not was_current
        and getattr(applicant, "fetch_status", None) == "ready"
        and bool(getattr(applicant, "wcl_data_covers")(current_prefs))
        and same_target
        and covers_current
    ):
        return FetchReconciliation(action="already_current")
    if not same_target or not covers_current:
        if getattr(applicant, "fetch_status", None) in _TERMINAL_FETCH_STATUSES:
            return FetchReconciliation(action="stale_terminal")
        return FetchReconciliation(action="stale_relaunch")
    if bool(getattr(ranks, "not_found", False)):
        return FetchReconciliation(action="apply_not_found")
    if getattr(ranks, "error_kind", "") == WCL_ERROR_RESTRICTED:
        return FetchReconciliation(action="apply_restricted")
    if getattr(ranks, "error", ""):
        return FetchReconciliation(action="apply_error")
    return FetchReconciliation(action="apply_ready")
