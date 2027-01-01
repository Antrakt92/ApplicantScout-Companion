"""Pure row grouping, sorting, and render-key helpers for the overlay."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
import math

from .constants import MPLUS_CATEGORY_ID, group_id_colour
from .scoring import (
    CONTEXT_MPLUS,
    CONTEXT_RAID,
    CandidateFit,
    PackageFit,
    detect_listing_context,
    effective_rio_score,
    package_fit,
    positive_int,
)
from .state import Applicant, Listing


_CANONICAL_PACKAGE_FIT = package_fit
_SUNK_STATES: frozenset[str] = frozenset({"error", "not_found", "restricted"})
_PROVISIONAL_STATES: frozenset[str] = frozenset({"loading", "pending"})

#: Applicant fields excluded from row render keys. `raid_boss_parses` feeds
#: only the info-panel raid detail view. Raw score and dungeon rows have
#: displayed counterparts, but the raw profile flag independently affects Fit.
_NON_RENDERED_APPLICANT_FIELDS: frozenset[str] = frozenset(
    {
        "raid_boss_parses",
        "rio_transport_score",
        "rio_transport_dungeons",
    }
)

# Rendered field names per dataclass type, resolved once. fields() and
# is_dataclass() introspection per row per refresh dominated _refresh_table
# once keys narrowed to field granularity — the shape never changes at
# runtime, so cache it by type.
_RENDERED_FIELD_NAMES_BY_TYPE: dict[type, tuple[str, ...]] = {}

# Exact scalar types returned as-is by freeze_render_value.
_FREEZE_ATOM_TYPES: frozenset[type] = frozenset({str, int, float, bool, type(None)})


def _rendered_field_names(applicant: Applicant) -> tuple[str, ...]:
    cls = type(applicant)
    names = _RENDERED_FIELD_NAMES_BY_TYPE.get(cls)
    if names is None:
        if is_dataclass(applicant) and not isinstance(applicant, type):
            names = tuple(
                field.name
                for field in fields(applicant)
                if field.name not in _NON_RENDERED_APPLICANT_FIELDS
            )
        else:
            names = ()
        _RENDERED_FIELD_NAMES_BY_TYPE[cls] = names
    return names


def rendered_applicant_key(applicant: Applicant) -> tuple:
    """Freeze shared table and panel fields; the panel adds its own detail key.

    Whole-object freezes re-hash the large `raid_boss_parses` detail payload
    on every hover tick and fetch completion even though no cell reads it.
    Identity (`applicant_id`) stays in the key; row identity/order changes
    are still detected by the caller's id lists, not by this key.
    """
    return tuple(
        (name, freeze_render_value(getattr(applicant, name)))
        for name in _rendered_field_names(applicant)
    )


@dataclass(frozen=True)
class GroupMarker:
    colour: str
    first_visible: bool
    last_visible: bool
    position: int
    size: int


def split_composite(composite_id: str) -> tuple[str, int]:
    """Parse a rendered member id without letting malformed input escape."""
    if ":" not in composite_id:
        return composite_id, 1
    raw, member = composite_id.split(":", 1)
    try:
        return raw, int(member)
    except ValueError:
        return raw, 1


def application_count(applicant_ids: Iterable[str]) -> int:
    """Count distinct Blizzard LFG applications, not rendered member rows."""
    return len(
        {
            raw_aid
            for applicant_id in applicant_ids
            if (raw_aid := split_composite(applicant_id)[0])
        }
    )


def freeze_render_value(value: object) -> object:
    # Fast path: table/panel state is overwhelmingly scalars. Exact-type
    # membership is cheaper than the isinstance chain + is_dataclass probe
    # below, which only containers and dataclass payloads need.
    if type(value) in _FREEZE_ATOM_TYPES:
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return tuple(
            (field.name, freeze_render_value(getattr(value, field.name)))
            for field in fields(value)
        )
    if isinstance(value, Mapping):
        pairs = [
            (freeze_render_value(key), freeze_render_value(item_value))
            for key, item_value in value.items()
        ]
        # Exact string repr literals cannot prefix each other, so their key
        # alone preserves pair-repr ordering without formatting nested values.
        # Other keys can share a repr and need the original value tie-breaker.
        if all(type(key) is str for key, _item_value in pairs):
            pairs.sort(key=lambda pair: repr(pair[0]))
        else:
            pairs.sort(key=repr)
        return tuple(pairs)
    if isinstance(value, (list, tuple)):
        return tuple(freeze_render_value(item) for item in value)
    if isinstance(value, set):
        return tuple(sorted((freeze_render_value(item) for item in value), key=repr))
    return value


def listing_render_key(listing: Listing | None) -> object:
    return freeze_render_value(listing)


class RefreshRenderKeys:
    """Detached comparison keys shared only within one synchronous refresh.

    Source references guard object identity; comparison values contain the
    same immutable tuples as the uncached helpers. Create a new context for
    every refresh so in-place evidence changes are observed on the next one.
    """

    def __init__(self, listing: Listing | None) -> None:
        self._listing_key = listing_render_key(listing)
        self._applicant_keys: dict[int, tuple[Applicant, tuple]] = {}
        self._package_keys: dict[int, tuple[PackageFit, object]] = {}

    def applicant(self, applicant: Applicant) -> tuple:
        cached = self._applicant_keys.get(id(applicant))
        if cached is not None and cached[0] is applicant:
            return cached[1]
        key = rendered_applicant_key(applicant)
        self._applicant_keys[id(applicant)] = (applicant, key)
        return key

    def listing(self) -> object:
        return self._listing_key

    def package(self, package: PackageFit | None) -> object:
        if package is None:
            return None
        cached = self._package_keys.get(id(package))
        if cached is not None and cached[0] is package:
            return cached[1]
        key = freeze_render_value(package)
        self._package_keys[id(package)] = (package, key)
        return key


def _package_fit_render_key(
    render_key: tuple,
    package_fit_fn: Callable[[Iterable[Applicant], Listing | None], PackageFit],
) -> tuple:
    # Item level affects display, but canonical scoring never reads it. Custom
    # scorers retain every field because their inputs may include item level.
    if package_fit_fn is _CANONICAL_PACKAGE_FIT:
        return tuple(field for field in render_key if field[0] != "ilvl")
    return render_key


def mplus_key_level(entry: object) -> int:
    if not isinstance(entry, dict):
        return 0
    return positive_int(entry.get("key_level"))


def sort_rows_by_value(
    rows: Iterable[Applicant],
    *,
    value_for: Callable[[Applicant], float | str | None],
    descending: bool,
    grouped: bool,
) -> list[Applicant]:
    """Sort stably with groups intact and missing evidence last in either direction."""
    groups: list[list[Applicant]] = []
    members_by_id: dict[str, list[Applicant]] = {}
    for row in rows:
        if grouped:
            raw_id, _ = split_composite(row.applicant_id)
            if raw_id not in members_by_id:
                members_by_id[raw_id] = []
                groups.append(members_by_id[raw_id])
            members_by_id[raw_id].append(row)
        else:
            groups.append([row])

    present: list[tuple[tuple[int, float | str], list[Applicant]]] = []
    missing: list[list[Applicant]] = []
    for members in groups:
        values: list[tuple[int, float | str]] = []
        for member in members:
            value = value_for(member)
            if isinstance(value, str):
                values.append((1, value.casefold()))
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                if isinstance(value, int) or math.isfinite(value):
                    values.append((0, value))
        # A partial group must not rank from only its members with usable data.
        if len(values) != len(members) or len({kind for kind, _ in values}) != 1:
            missing.append(members)
        else:
            present.append((min(values), members))

    present.sort(key=lambda item: item[0], reverse=descending)
    ordered_groups = [members for _, members in present] + missing
    return [member for members in ordered_groups for member in members]


def sort_applicants_grouped_with_package_fits(
    applicants: Iterable[Applicant],
    listing: Listing | None = None,
    *,
    package_fit_cache: dict[str, tuple[object, PackageFit]] | None = None,
    fit_cache_context: object = None,
    package_fit_fn: Callable[[Iterable[Applicant], Listing | None], PackageFit] = package_fit,
    refresh_keys: RefreshRenderKeys | None = None,
) -> tuple[list[Applicant], dict[str, PackageFit], dict[str, CandidateFit]]:
    """Sort groups atomically while retaining package and member fit results."""
    apps = list(applicants)
    package_fits: dict[str, PackageFit] = {}
    candidate_fits: dict[str, CandidateFit] = {}
    group_max: dict[str, int] = {}
    group_fit: dict[str, float] = {}
    group_complete: dict[str, bool] = {}
    group_evidence: dict[str, tuple[int, int, int, int]] = {}
    group_parse: dict[str, float | None] = {}
    group_has_ready: dict[str, bool] = {}
    group_has_provisional: dict[str, bool] = {}
    use_fit = detect_listing_context(listing) in (CONTEXT_MPLUS, CONTEXT_RAID)
    use_parse = use_fit or (listing is not None and listing.category_id == MPLUS_CATEGORY_ID)
    group_members: dict[str, list[Applicant]] = {}
    for applicant in apps:
        raw_aid, _ = split_composite(applicant.applicant_id)
        group_members.setdefault(raw_aid, []).append(applicant)
        rio_score = effective_rio_score(applicant)
        if rio_score > group_max.get(raw_aid, -1):
            group_max[raw_aid] = rio_score
        if applicant.fetch_status not in _SUNK_STATES:
            group_has_ready[raw_aid] = True
        if applicant.fetch_status in _PROVISIONAL_STATES:
            group_has_provisional[raw_aid] = True
    if package_fit_cache is not None:
        for stale_raw_aid in set(package_fit_cache) - set(group_members):
            package_fit_cache.pop(stale_raw_aid, None)
    if use_parse:
        for raw_aid, members in group_members.items():
            fit_cache_key = (
                fit_cache_context,
                refresh_keys.listing() if refresh_keys is not None else listing_render_key(listing),
                tuple(
                    _package_fit_render_key(
                        refresh_keys.applicant(member)
                        if refresh_keys is not None else rendered_applicant_key(member),
                        package_fit_fn,
                    )
                    for member in members
                ),
            )
            cached_fit = (
                package_fit_cache.get(raw_aid)
                if package_fit_cache is not None
                else None
            )
            if cached_fit is not None and cached_fit[0] == fit_cache_key:
                fit = cached_fit[1]
            else:
                fit = package_fit_fn(members, listing)
                if package_fit_cache is not None:
                    package_fit_cache[raw_aid] = (fit_cache_key, fit)
            package_fits[raw_aid] = fit
            if use_fit:
                for member, member_fit in zip(members, fit.member_fits, strict=True):
                    candidate_fits[member.applicant_id] = member_fit
            group_fit[raw_aid] = fit.score
            group_complete[raw_aid] = fit.is_complete
            # Keep timed experience and logged samples separate. A single
            # well-documented member cannot stand in for the whole group.
            group_evidence[raw_aid] = (
                min((member.relevant_dungeon_count or member.raid_boss_count
                     for member in fit.member_fits), default=0),
                min((member.evidence_count or member.raid_kill_count
                     for member in fit.member_fits), default=0),
                min((member.wcl_dungeon_count for member in fit.member_fits), default=0),
                min((member.wcl_run_count or 0 for member in fit.member_fits), default=0),
            )
            group_parse[raw_aid] = fit.parse_percentile

    def _key(applicant: Applicant):
        raw_aid, member_idx = split_composite(applicant.applicant_id)
        group_rio = group_max.get(raw_aid, 0)
        group_score = group_fit.get(raw_aid, 0.0)
        complete = group_complete.get(raw_aid, False)
        parse_percentile = group_parse.get(raw_aid)
        all_sunk = not group_has_ready.get(raw_aid, False)
        provisional = group_has_provisional.get(raw_aid, False)
        sunk = applicant.fetch_status in _SUNK_STATES
        if use_fit:
            coverage, samples, logged, runs = group_evidence[raw_aid]
            return (
                not complete,
                -int(round(group_score)) if complete else 0,
                -coverage if complete else 0,
                -samples if complete else 0,
                -logged if complete else 0,
                -runs if complete else 0,
                -group_score if complete else 0,
                provisional if not complete else False,
                all_sunk if not complete else False,
                -group_rio if not complete else 0,
                raw_aid,
                member_idx,
                sunk if not complete else False,
            )
        if use_parse:
            return (
                parse_percentile is None,
                -parse_percentile if parse_percentile is not None else 0.0,
                all_sunk,
                -group_rio,
                raw_aid,
                member_idx,
                sunk,
            )
        return (group_rio == 0, -group_rio, all_sunk, raw_aid, member_idx, sunk)

    return sorted(apps, key=_key), package_fits, candidate_fits


def sort_roster_members(members: Iterable[Applicant]) -> list[Applicant]:
    role_order = {"TANK": 0, "HEALER": 1, "DAMAGER": 2}
    return sorted(
        members,
        key=lambda member: (
            role_order.get(member.role, 3),
            -effective_rio_score(member),
            member.name.lower(),
        ),
    )


def build_group_markers(
    visible_id_by_row: Iterable[tuple[int, str]],
) -> dict[int, GroupMarker]:
    """Build bracket metadata from currently visible rows."""
    members_by_raw: dict[str, list[tuple[int, str]]] = {}
    for row, applicant_id in visible_id_by_row:
        raw_aid, _member_idx = split_composite(applicant_id)
        members_by_raw.setdefault(raw_aid, []).append((row, applicant_id))

    markers: dict[int, GroupMarker] = {}
    for raw_aid, members in members_by_raw.items():
        size = len(members)
        if size < 2:
            continue
        colour = group_id_colour(raw_aid)
        for position, (row, _applicant_id) in enumerate(members, start=1):
            markers[row] = GroupMarker(
                colour=colour,
                first_visible=position == 1,
                last_visible=position == size,
                position=position,
                size=size,
            )
    return markers
