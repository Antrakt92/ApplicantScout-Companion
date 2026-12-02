"""Warcraft Logs API v2 client: OAuth, GraphQL, server-slug derivation, cache."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, asdict, field, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from pathlib import Path
from typing import Optional

import httpx

from .atomic_io import apply_private_file_mode, atomic_write_text
from .fetch_operation import FetchOperation
from .wcl_availability import (
    METRIC_SCOPES, PRIVATE_RANKINGS_USER_MESSAGE, RAID_DETAIL_SCOPES, RaidBossDetails,
    UNUSABLE_AVAILABILITY_STATES,
    all_selected_restricted, normalize_availability, project_availability,
)
from .constants import (
    CURRENT_MPLUS_ZONE_ID,
    CURRENT_RAID_ENCOUNTER_ZONE_IDS,
    CURRENT_RAID_ENCOUNTERS,
    CURRENT_RAID_ZONE_ID,
    MPLUS_ENCOUNTERS,
    ROLE_TO_RAID_METRIC,
    SEASON_NAME,
    SPEC_ID_TO_WCL_NAME,
)
from .metric_preferences import (
    DEFAULT_METRIC_PREFERENCES,
    MetricPreferences,
    effective_wcl_preferences_for_spec,
)
from .wcl_cache_store import (
    _CacheEntry,
    _cap_entries_data,
    _entry_is_fresh_raw,
    cache_evict,
    cache_get,
    cache_put,
    newer_public_raid_detail_evidence,
    newer_raid_detail_evidence,
    newer_rank_scope_evidence,
    retract_private_raid_details,
    retract_private_rank_summaries,
    raid_detail_candidates,
    raid_detail_scope_epoch,
    record_publication_proofs,
    sanitize_raid_evidence,
)


_log = logging.getLogger("applicant_scout.wcl")


WCL_OAUTH_URL = "https://www.warcraftlogs.com/oauth/token"
WCL_API_URL = "https://www.warcraftlogs.com/api/v2/client"


WCL_ERROR_RATE_LIMITED = "rate_limited"
WCL_ERROR_AUTH = "auth"
WCL_ERROR_SERVER = "server"
WCL_ERROR_MALFORMED = "malformed"
WCL_ERROR_GRAPHQL = "graphql"
WCL_ERROR_NETWORK = "network"
WCL_ERROR_HTTP = "http"
WCL_ERROR_RESTRICTED = "restricted"

_PRIVATE_RANKINGS_PROVIDER_MESSAGE = (
    "you do not have permission to see this character's rankings."
)
_PRIVATE_RANKINGS_USER_MESSAGE = PRIVATE_RANKINGS_USER_MESSAGE
WCL_RATE_LIMIT_RETRY_SECONDS = 300.0
WCL_MAX_RETRY_AFTER_SECONDS = 86400.0


def _retry_after_seconds(value: str | None, *, now: float) -> float:
    """Accept HTTP delay-seconds or dates without unbounded provider cooldowns."""
    if not isinstance(value, str) or len(value) > 128:
        return WCL_RATE_LIMIT_RETRY_SECONDS
    value = value.strip()
    if value and value.isascii() and value.isdecimal():
        if len(value) > 10:
            return WCL_RATE_LIMIT_RETRY_SECONDS
        return min(float(int(value)), WCL_MAX_RETRY_AFTER_SECONDS)
    try:
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        seconds = deadline.timestamp() - now
    except (TypeError, ValueError, OverflowError, OSError):
        return WCL_RATE_LIMIT_RETRY_SECONDS
    return min(max(0.0, seconds), WCL_MAX_RETRY_AFTER_SECONDS)
WCL_SERVER_RETRY_SECONDS = 30.0
WCL_NETWORK_RETRY_SECONDS = 30.0


# Query builder — encounterRankings encounterID args MUST be literal ints
# (GraphQL variable substitution works but produces 8x repetitive var declarations
# for no benefit — IDs are stable per season). M+ uses DPS for every role because
# healer damage is the more useful scouting signal; raid metrics remain role-aware
# (HPS for healers, DPS otherwise). Only one M+ metric is queried, saving 8
# encounter queries per applicant. Cache query text per raid metric role.
#
# Why per-encounter (encounterRankings) not zone-level (zoneRankings):
# zoneRankings aggregates across ALL bracket levels — a +20-pusher gets 99%
# inflated by +5 farm runs they did. encounterRankings returns per-RUN data
# (`ranks[]` array) so we can client-side filter to applicant's highest logged
# key per dungeon — what raid leads care about for high-key push scouting.
#
# byBracket: true: percentile filtered to bracket of player's highest logged key.
# Within that bracket, rankPercent = comparison against same-bracket peers.
_QUERY_CACHE: dict[tuple[str, str], str] = {}
_RAID_DETAIL_QUERY_CACHE: dict[tuple[str, str], str] = {}
_RAID_DETAIL_DIFFICULTIES: dict[str, tuple[str, int, str]] = {
    "N": ("raid_n", 3, "raid_normal"),
    "H": ("raid_h", 4, "raid_heroic"),
    "M": ("raid_m", 5, "raid_mythic"),
}


def wcl_metric_role(role: str) -> str:
    """Return the raid-metric/cache shape for an ApplicantScout role."""
    return "HEALER" if role == "HEALER" else "DPS"


def _build_character_ranks_query(
    role: str,
    metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
) -> str:
    """Returns GraphQL query string with M+ encounter aliases inlined.

    role: TANK/DAMAGER/HEALER, or normalized DPS from wcl_metric_role().
    Every role gets only DPS encounter queries for M+; raid zone rankings use
    the role-specific metric supplied separately in GraphQL variables.
    """
    metric_role = wcl_metric_role(role)
    cache_key = (metric_role, metric_preferences.cache_key())
    cached = _QUERY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    encounter_lines = []
    if metric_preferences.mplus:
        for alias, eid, _name in MPLUS_ENCOUNTERS:
            encounter_lines.append(
                f"      {alias}: encounterRankings(encounterID: {eid}, "
                "metric: dps, byBracket: true)"
            )
    encounters_block = "\n".join(encounter_lines)
    raid_lines = []
    if metric_preferences.raid_normal:
        raid_lines.append(
            "      raidNormal: zoneRankings(zoneID: $raidZoneID, "
            "difficulty: 3, metric: $raidMetric, specName: $specName)"
        )
    if metric_preferences.raid_heroic:
        raid_lines.append(
            "      raidHeroic: zoneRankings(zoneID: $raidZoneID, "
            "difficulty: 4, metric: $raidMetric, specName: $specName)"
        )
    if metric_preferences.raid_mythic:
        raid_lines.append(
            "      raidMythic: zoneRankings(zoneID: $raidZoneID, "
            "difficulty: 5, metric: $raidMetric, specName: $specName)"
        )
    metric_blocks = "\n".join([*raid_lines, encounters_block]).rstrip()
    raid_vars = ""
    if metric_preferences.raid_enabled:
        raid_vars = (
            ",\n                     $raidZoneID: Int!,"
            "\n                     $raidMetric: CharacterPageRankingMetricType,"
            "\n                     $specName: String!"
        )

    q = f"""
query CharacterRanks($name: String!, $serverSlug: String!, $serverRegion: String!{raid_vars}) {{
  rateLimitData {{
    limitPerHour
    pointsSpentThisHour
    pointsResetIn
  }}
  characterData {{
    character(name: $name, serverSlug: $serverSlug, serverRegion: $serverRegion) {{
      name
      classID
{metric_blocks}
    }}
  }}
}}
""".strip()
    _QUERY_CACHE[cache_key] = q
    return q


def _build_raid_boss_detail_query(
    role: str,
    metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
) -> str:
    metric_role = wcl_metric_role(role)
    cache_key = (metric_role, metric_preferences.cache_key())
    cached = _RAID_DETAIL_QUERY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    metric = "hps" if metric_role == "HEALER" else "dps"
    lines: list[str] = []
    for alias_prefix, wcl_difficulty, pref_name in _RAID_DETAIL_DIFFICULTIES.values():
        if not getattr(metric_preferences, pref_name):
            continue
        for encounter_alias, encounter_id, _name in CURRENT_RAID_ENCOUNTERS:
            base = f"{alias_prefix}_{encounter_alias}"
            lines.append(
                f"      {base}_overall: encounterRankings(encounterID: {encounter_id}, "
                f"difficulty: {wcl_difficulty}, metric: {metric}, "
                "specName: $specName, compare: Parses)"
            )
            lines.append(
                f"      {base}_ilvl: encounterRankings(encounterID: {encounter_id}, "
                f"difficulty: {wcl_difficulty}, metric: {metric}, "
                "specName: $specName, compare: Parses, byBracket: true)"
            )
    metric_blocks = "\n".join(lines).rstrip()
    q = f"""
query RaidBossDetails($name: String!, $serverSlug: String!, $serverRegion: String!, $specName: String!) {{
  rateLimitData {{
    limitPerHour
    pointsSpentThisHour
    pointsResetIn
  }}
  characterData {{
    character(name: $name, serverSlug: $serverSlug, serverRegion: $serverRegion) {{
      name
      classID
{metric_blocks}
    }}
  }}
}}
""".strip()
    _RAID_DETAIL_QUERY_CACHE[cache_key] = q
    return q


@dataclass
class RateLimitInfo:
    """WCL API quota snapshot — piggybacked on every CharacterRanks query.

    limit_per_hour: total points budget per rolling hour (varies by WCL
    subscription tier — free clients ~3600, paid tiers higher).
    points_spent: how many points used since the rolling hour window started.
    reset_in_seconds: seconds until the rolling hour window resets to 0."""

    limit_per_hour: float
    points_spent: float
    reset_in_seconds: float


@dataclass
class _QuotaSnapshot:
    info: RateLimitInfo
    observed_at: float


@dataclass
class KeyBracketPerf:
    """One M+ key-level bracket within a dungeon for the applicant's current spec."""

    key_level: int
    parse_percent: Optional[float]
    median_percent: Optional[float] = None
    run_count: int = 0


@dataclass
class DungeonPerf:
    """Per-dungeon M+ breakdown entry — fed to the M+ cell tooltip so user can
    inspect WHICH dungeons + key levels contributed to the headline best/median.

    Each entry represents the applicant's performance at their highest logged
    key in this dungeon, in their currently-applying spec only. Values are
    aggregated across ONLY runs at that top key level (lower-key runs excluded
    from this dungeon's stats — see _process_encounter_ranks).

    parse_percent: best DPS percentile across the top-key runs (max).
    median_percent: median percentile across the same run set.
    key_level: the bracket level these stats are computed at (player's highest
    logged key in this dungeon, for their current spec).
    run_count: how many runs at that key level fed into best/median. Critical
    confidence signal — N=1 means best=median=single run (lucky/unlucky risk),
    More runs provide additional context without proving mechanics or timing.

    brackets: all key-level summaries from the same WCL response. The top-level
    fields stay highest-key/back-compat. These logged performance brackets do
    not establish in-time completions. Nearby brackets supply Fit's output
    component; verified timer experience comes from RaiderIO."""

    name: str
    parse_percent: Optional[float]
    median_percent: Optional[float] = None
    key_level: int = 0  # 0 = unknown / no data extracted
    run_count: int = 0  # Default 0 for cache back-compat with pre-perEncounter entries.
    brackets: list[KeyBracketPerf] = field(default_factory=list)


@dataclass
class CharacterRanks:
    """Result of one CharacterRanks query — already aggregated to display values.

    Raid: each difficulty stores BOTH best and median per-encounter avg. Best
    shows skill ceiling, median shows consistency — overlay displays as
    "best/median" pair. WCL UI calls these "Best Perf. Avg." and "Median Perf.
    Avg." in the character profile.

    M+: DPS is populated for every role. The legacy mplus_hps fields remain
    empty so persisted/state shapes stay stable while healer scouting uses the
    same damage evidence as tanks and damage dealers.

    mplus_dps_breakdown: per-dungeon detail (DungeonPerf list, top-key only).
    mplus_dps: avg of per-dungeon best % across all dungeons with data.
    mplus_dps_median: avg of per-dungeon median % across the same dungeons as
        mplus_dps, only when all have run_count >= 2 and a numeric median.
        Otherwise None; different populations cannot describe consistency.
    mplus_hps fields: legacy empty slots retained for stable serialization."""

    raid_normal: Optional[float]
    raid_heroic: Optional[float]
    raid_mythic: Optional[float]
    raid_normal_median: Optional[float]
    raid_heroic_median: Optional[float]
    raid_mythic_median: Optional[float]
    mplus_dps: Optional[float]
    mplus_hps: Optional[float]
    # Median headline averages — None for non-relevant role metric or all-N=1
    # data. Default None for cache back-compat with pre-median entries.
    mplus_dps_median: Optional[float] = None
    mplus_hps_median: Optional[float] = None
    mplus_dps_breakdown: list[DungeonPerf] = field(default_factory=list)
    mplus_hps_breakdown: list[DungeonPerf] = field(default_factory=list)
    not_found: bool = False
    error: str = ""
    error_kind: str = ""

    availability: dict[str, str] = field(default_factory=dict)
    raid_evidence: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def empty(
        cls,
        *,
        error: str = "",
        not_found: bool = False,
        error_kind: str = "",
    ) -> "CharacterRanks":
        """Build a CharacterRanks with all metric fields None — used for error
        paths and not-found responses.

        Centralised because the dataclass has 8 required positional args; raw
        construction at call sites repeatedly forgets a field (silent TypeError
        crashes the QRunnable, applicant row stays on 'loading' forever).
        Always prefer this over `CharacterRanks(None, None, ...)`."""
        return cls(
            raid_normal=None,
            raid_heroic=None,
            raid_mythic=None,
            raid_normal_median=None,
            raid_heroic_median=None,
            raid_mythic_median=None,
            mplus_dps=None,
            mplus_hps=None,
            error=error,
            not_found=not_found,
            error_kind=error_kind,
        )


# ───────────────────────────────────────────────────────────────────
# OAuth


@dataclass
class _Token:
    access_token: str
    expires_at: float  # epoch seconds
    client_fingerprint: str = ""


def _client_fingerprint(client_id: str, client_secret: str) -> str:
    """Return a cache binding for the configured WCL credentials."""
    normalized = f"{client_id.strip()}\0{client_secret.strip()}".encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()


class _TokenCachePublicationRetired(Exception):
    """The token or credential owner changed while a cache write was staged."""


class WCLAuth:
    """Manages OAuth client_credentials token, refreshes when near expiry."""

    _cache_ownership_lock = threading.Lock()
    _cache_owner_generation_by_path: dict[str, int] = {}

    def __init__(
        self, client_id: str, client_secret: str, cache_dir: Path, *,
        defer_token_load: bool = False,
    ):
        self._client_id = client_id
        self._client_secret = client_secret
        self._client_fingerprint = _client_fingerprint(client_id, client_secret)
        self._token_path = cache_dir / "token.json"
        self._token_cache_key = os.path.normcase(
            os.path.abspath(os.fspath(self._token_path))
        )
        with self._cache_ownership_lock:
            self._cache_owner_generation = (
                self._cache_owner_generation_by_path.get(self._token_cache_key, 0) + 1
            )
            self._cache_owner_generation_by_path[self._token_cache_key] = (
                self._cache_owner_generation
            )
        # Two QRunnable workers can hit get_token() simultaneously for the
        # first request after token expiry. Without this lock both would call
        # _refresh — wasted HTTP roundtrip + theoretical race on token.json
        # write. Lock keeps the second caller waiting for the first refresh
        # to finish, then returns the same fresh token.
        self._refresh_lock = threading.Lock()
        self._token_state_lock = threading.Lock()
        self._invalidate_generation = 0
        self._token: Optional[_Token] = None
        self._token_preload_pending = True
        if not defer_token_load:
            self._load_token_if_needed()

    def _load_token_if_needed(self) -> None:
        # Lazy callers hold the refresh lock so loading and refresh stay ordered.
        with self._token_state_lock:
            if not self._token_preload_pending:
                return
            self._token_preload_pending = False
            load_generation = self._invalidate_generation
        with self._cache_ownership_lock:
            if not self._owns_token_cache():
                return
        try:
            if not self._token_path.exists():
                return
            if not apply_private_file_mode(self._token_path):
                _log.warning("Cached OAuth token protection failed; ignoring the cached token.")
                return
        except OSError:
            return
        token = self._load_cached()
        with self._token_state_lock:
            if load_generation == self._invalidate_generation:
                self._token = token

    def _load_cached(self) -> Optional[_Token]:
        # Cache read failures must not prevent startup or a fresh OAuth request.
        try:
            data = json.loads(self._token_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            access_token = data.get("access_token")
            expires_at = data.get("expires_at")
            client_fingerprint = data.get("client_fingerprint")
            if not isinstance(access_token, str) or not access_token.strip():
                return None
            if (
                isinstance(expires_at, bool)
                or not isinstance(expires_at, (int, float))
                or (expires_at := _safe_nonnegative_finite_float(expires_at)) is None
                or expires_at <= 0.0
            ):
                return None
            if (
                not isinstance(client_fingerprint, str)
                or client_fingerprint != self._client_fingerprint
            ):
                self._delete_cached_token()
                return None
            return _Token(
                access_token=access_token.strip(),
                expires_at=expires_at,
                client_fingerprint=client_fingerprint,
            )
        except (TypeError, ValueError, RecursionError, OSError):
            return None

    def _save_cached(self, token: _Token) -> None:
        # Failure is non-fatal — the fresh token is still in memory and will
        # serve the next get_token call. Only side effect of a missed save is
        # one extra OAuth refresh on next process start (~1s). Better than
        # propagating OSError up through fetch_character_ranks and surfacing
        # "Permission denied: token.json" to the user as a WCL fetch error.
        with self._cache_ownership_lock:
            if not self._owns_token_cache():
                return
        try:
            atomic_write_text(
                self._token_path,
                json.dumps(asdict(token)),
                private=True,
                publication_guard=lambda: self._cache_publication_guard(token),
            )
        except _TokenCachePublicationRetired:
            pass
        except OSError as e:
            _log.warning("Could not persist OAuth token cache: %s", e)

    def _owns_token_cache(self) -> bool:
        return (
            self._cache_owner_generation_by_path.get(self._token_cache_key)
            == self._cache_owner_generation
        )

    @contextmanager
    def _cache_publication_guard(self, token: _Token) -> Iterator[None]:
        # Only the rename serializes with invalidation and credential promotion.
        with self._token_state_lock, self._cache_ownership_lock:
            if self._token is not token or not self._owns_token_cache():
                raise _TokenCachePublicationRetired
            yield

    def _usable_cached_token(self) -> str | None:
        token = self._token
        if token and token.expires_at - 60 > time.time():
            return token.access_token
        return None

    def get_token(self) -> str:
        """Returns valid access token, refreshing if within 60s of expiry."""
        token = self._usable_cached_token()
        if token is not None:
            return token
        with self._refresh_lock:
            self._load_token_if_needed()
            # Double-check inside the lock: a parallel caller may have just
            # refreshed; if so we serve the new token without firing again.
            token = self._usable_cached_token()
            return token if token is not None else self._refresh()

    def probe_online(self) -> None:
        """Verify credentials online while preserving a usable token on failure."""
        with self._refresh_lock:
            self._load_token_if_needed()
            self._refresh()

    def invalidate(self, rejected_token: str | None = None) -> None:
        """Invalidate only the rejected token, or explicitly reset all token state."""
        with self._token_state_lock:
            if rejected_token is not None and (
                self._token is None or self._token.access_token != rejected_token
            ):
                return
            self._invalidate_generation += 1
            self._token = None
            self._token_preload_pending = False
            # Keep deletion ordered before a parallel refresh publishes its cache.
            self._delete_cached_token()

    def _refresh(self) -> str:
        with self._token_state_lock:
            refresh_generation = self._invalidate_generation
        token = self._request_token()
        with self._token_state_lock:
            if refresh_generation != self._invalidate_generation:
                return token.access_token
            self._token = token
        self._save_cached(token)
        return token.access_token

    def _request_token(self) -> _Token:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                WCL_OAUTH_URL,
                data={"grant_type": "client_credentials"},
                auth=(self._client_id, self._client_secret),
            )
        if resp.status_code != 200:
            error_kind = WCL_ERROR_AUTH
            retry_seconds = None
            if resp.status_code == 429:
                error_kind = WCL_ERROR_RATE_LIMITED
                retry_seconds = _retry_after_seconds(
                    getattr(resp, "headers", {}).get("Retry-After"), now=time.time()
                )
            elif resp.status_code >= 500:
                error_kind = WCL_ERROR_SERVER
            # Settings displays this error. Keep provider payloads out of it.
            raise WCLAuthError(
                f"OAuth failed (HTTP {resp.status_code})",
                error_kind=error_kind,
                retry_seconds=retry_seconds,
            )
        body = _json_object_response(resp, WCLAuthError, "OAuth response")
        access_token = body.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise WCLAuthError(
                "OAuth response missing access_token",
                error_kind=WCL_ERROR_MALFORMED,
            )
        expires_raw = body.get("expires_in", 86400)
        if isinstance(expires_raw, bool):
            raise WCLAuthError(
                "OAuth response has invalid expires_in",
                error_kind=WCL_ERROR_MALFORMED,
            )
        try:
            expires_in = int(expires_raw)
        except (TypeError, ValueError, OverflowError):
            raise WCLAuthError(
                "OAuth response has invalid expires_in",
                error_kind=WCL_ERROR_MALFORMED,
            ) from None
        if expires_in <= 0:
            raise WCLAuthError(
                "OAuth response has invalid expires_in",
                error_kind=WCL_ERROR_MALFORMED,
            )
        try:
            expires_at = time.time() + expires_in
        except OverflowError:
            raise WCLAuthError(
                "OAuth response has invalid expires_in",
                error_kind=WCL_ERROR_MALFORMED,
            ) from None
        if not math.isfinite(expires_at):
            raise WCLAuthError(
                "OAuth response has invalid expires_in",
                error_kind=WCL_ERROR_MALFORMED,
            )
        return _Token(
            access_token=access_token.strip(),
            expires_at=expires_at,
            client_fingerprint=self._client_fingerprint,
        )

    def _delete_cached_token(self) -> None:
        with self._cache_ownership_lock:
            if not self._owns_token_cache():
                return
            try:
                self._token_path.unlink(missing_ok=True)
            except OSError as exc:
                _log.debug("Could not delete cached OAuth token: %s", exc)


class _WCLError(Exception):
    def __init__(self, message: str, *, error_kind: str = ""):
        super().__init__(message)
        self.error_kind = error_kind


class WCLAuthError(_WCLError):
    def __init__(
        self, message: str, *, error_kind: str = "", retry_seconds: float | None = None
    ):
        super().__init__(message, error_kind=error_kind)
        self.retry_seconds = retry_seconds


class WCLApiError(_WCLError):
    pass


class WCLRequestCancelled(Exception):
    """A retired worker must not start another request or publish a result."""


def _require_active_operation(operation: FetchOperation | None) -> None:
    if operation is not None and not operation.is_active():
        raise WCLRequestCancelled


def _json_object_response(resp, error_cls: type[Exception], context: str) -> dict:
    try:
        body = resp.json()
    except ValueError as e:
        if error_cls in (WCLApiError, WCLAuthError):
            raise error_cls(
                f"Malformed {context}: invalid JSON",
                error_kind=WCL_ERROR_MALFORMED,
            ) from e
        raise error_cls(f"Malformed {context}: invalid JSON") from e
    if not isinstance(body, dict):
        if error_cls in (WCLApiError, WCLAuthError):
            raise error_cls(
                f"Malformed {context}: expected JSON object",
                error_kind=WCL_ERROR_MALFORMED,
            )
        raise error_cls(f"Malformed {context}: expected JSON object")
    return body


def _safe_nonnegative_finite_float(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or f < 0.0:
        return None
    return f


def _rate_limit_info_from_dict(d) -> Optional[RateLimitInfo]:
    if not isinstance(d, dict):
        return None
    limit_per_hour = _safe_nonnegative_finite_float(d.get("limitPerHour"))
    points_spent = _safe_nonnegative_finite_float(d.get("pointsSpentThisHour"))
    reset_in_seconds = _safe_nonnegative_finite_float(d.get("pointsResetIn"))
    if limit_per_hour is None or points_spent is None or reset_in_seconds is None:
        return None
    return RateLimitInfo(
        limit_per_hour=limit_per_hour,
        points_spent=points_spent,
        reset_in_seconds=reset_in_seconds,
    )


@dataclass(frozen=True)
class _GraphQLErrorInfo:
    message: str
    path: tuple[str, ...] = ()


def _graphql_errors(errors) -> list[_GraphQLErrorInfo]:
    if not errors:
        return []
    raw_errors = errors if isinstance(errors, list) else [errors]
    parsed: list[_GraphQLErrorInfo] = []
    for entry in raw_errors:
        path: tuple[str, ...] = ()
        if isinstance(entry, dict):
            raw_message = entry.get("message")
            if isinstance(raw_message, str) and raw_message.strip():
                message = raw_message.strip()
            else:
                message = "unknown error"
            raw_path = entry.get("path")
            if isinstance(raw_path, list):
                path = tuple(str(part) for part in raw_path)
        elif isinstance(entry, str) and entry.strip():
            message = entry.strip()
        else:
            message = "unknown error"
        parsed.append(_GraphQLErrorInfo(message=message, path=path))
    return parsed


def _is_character_not_found_graphql_error(error: _GraphQLErrorInfo) -> bool:
    low = error.message.lower()
    if "could not find character" in low or "character not found" in low:
        return True
    if low not in {"not found", "could not find"}:
        return False
    path = tuple(part.lower() for part in error.path)
    return bool(path) and path[-1:] == ("character",) and "characterdata" in path


def _ranks_for_graphql_errors(
    errors: list[_GraphQLErrorInfo],
) -> CharacterRanks | None:
    if not errors:
        return None
    non_character_error = next(
        (error for error in errors if not _is_character_not_found_graphql_error(error)),
        None,
    )
    if non_character_error is None:
        return CharacterRanks.empty(not_found=True, error=errors[0].message)
    raise WCLApiError(
        f"GraphQL error: {non_character_error.message}",
        error_kind=WCL_ERROR_GRAPHQL,
    )


def _is_private_rankings_payload(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    error = value.get("error")
    return (
        isinstance(error, str)
        and _PRIVATE_RANKINGS_PROVIDER_MESSAGE in error.strip().casefold()
    )


def _ranking_alias_payload(char: dict, alias: str) -> dict:
    if alias not in char:
        raise WCLApiError(
            f"Malformed WCL response: {alias} is missing",
            error_kind=WCL_ERROR_MALFORMED,
        )
    enc_data = char.get(alias)
    if enc_data is None:
        raise WCLApiError(
            f"Malformed WCL response: {alias} is null",
            error_kind=WCL_ERROR_MALFORMED,
        )
    if not isinstance(enc_data, dict):
        raise WCLApiError(
            f"Malformed WCL response: {alias} is not an object",
            error_kind=WCL_ERROR_MALFORMED,
        )
    if _is_private_rankings_payload(enc_data):
        return {"ranks": []}
    if "ranks" not in enc_data:
        raise WCLApiError(
            f"Malformed WCL response: {alias}.ranks is missing",
            error_kind=WCL_ERROR_MALFORMED,
        )
    if not isinstance(enc_data.get("ranks"), list):
        raise WCLApiError(
            f"Malformed WCL response: {alias}.ranks is not a list",
            error_kind=WCL_ERROR_MALFORMED,
        )
    return enc_data


def _raid_zone_alias_payload(char: dict, alias: str) -> dict:
    if alias not in char:
        raise WCLApiError(
            f"Malformed WCL response: {alias} is missing",
            error_kind=WCL_ERROR_MALFORMED,
        )
    zone_data = char.get(alias)
    if zone_data is None:
        raise WCLApiError(
            f"Malformed WCL response: {alias} is null",
            error_kind=WCL_ERROR_MALFORMED,
        )
    if not isinstance(zone_data, dict):
        raise WCLApiError(
            f"Malformed WCL response: {alias} is not an object",
            error_kind=WCL_ERROR_MALFORMED,
        )
    if "error" in zone_data and not _is_private_rankings_payload(zone_data):
        raise WCLApiError(
            f"Malformed WCL response: {alias}.error is unexpected",
            error_kind=WCL_ERROR_MALFORMED,
        )
    return {} if _is_private_rankings_payload(zone_data) else zone_data


def _alias_availability(char: dict, aliases: list[str]) -> str:
    private = sum(_is_private_rankings_payload(char.get(alias)) for alias in aliases)
    if private == len(aliases) and aliases:
        return "restricted"
    return "partial" if private else "available"


# ───────────────────────────────────────────────────────────────────
# GraphQL


@dataclass(frozen=True)
class WCLConnectionStatus:
    """Secret-free credential/API status snapshot exposed to the UI."""

    state: str = "unknown"
    error_kind: str = ""


@dataclass(frozen=True)
class _WCLAuthValidation:
    auth: WCLAuth
    auth_generation: int
    status_revision: int


def _resolve_raid_variables(
    *,
    name: str,
    server_slug: str,
    region_used: str,
    raid_metric: str,
    spec_name: str,
    metric_preferences: MetricPreferences,
) -> dict[str, object]:
    """Build GraphQL variables for a CharacterRanks query.

    Pure move out of fetch_character_ranks: the identity triple is always
    present, raid keys only when a raid scope is enabled. The region snapshot
    itself stays with the caller (see fetch_character_ranks docstring)."""
    variables: dict[str, object] = {
        "name": name,
        "serverSlug": server_slug,
        "serverRegion": region_used,
    }
    if metric_preferences.raid_enabled:
        variables["raidZoneID"] = CURRENT_RAID_ZONE_ID
        variables["raidMetric"] = raid_metric
        variables["specName"] = spec_name
    return variables


def _ranks_from_graphql(
    data: dict,
    *,
    metric_preferences: MetricPreferences,
    spec_name: str,
) -> CharacterRanks:
    """Build CharacterRanks from a parsed CharacterRanks GraphQL response.

    Pure parse/aggregate step extracted from fetch_character_ranks: raises
    WCLApiError on malformed payloads, returns empty/not_found CharacterRanks
    for GraphQL-level miss/private responses. Quota snapshot recording stays
    with the caller (it needs the client's auth-generation guard)."""
    graphql_errors = _graphql_errors(data.get("errors"))
    data_root_obj = data.get("data")
    if not isinstance(data_root_obj, dict):
        graphql_result = _ranks_for_graphql_errors(graphql_errors)
        if graphql_result is not None:
            return graphql_result
        raise WCLApiError(
            "Malformed WCL response: data is not an object",
            error_kind=WCL_ERROR_MALFORMED,
        )
    data_root = data_root_obj
    graphql_result = _ranks_for_graphql_errors(graphql_errors)
    if graphql_result is not None:
        return graphql_result
    if "characterData" not in data_root or not isinstance(
        data_root.get("characterData"), dict
    ):
        raise WCLApiError(
            "Malformed WCL response: characterData is not an object",
            error_kind=WCL_ERROR_MALFORMED,
        )
    character_data = data_root["characterData"]
    if "character" not in character_data:
        raise WCLApiError(
            "Malformed WCL response: character key is missing",
            error_kind=WCL_ERROR_MALFORMED,
        )
    char = character_data.get("character")
    if char is None:
        return CharacterRanks.empty(not_found=True)
    if not isinstance(char, dict):
        raise WCLApiError(
            "Malformed WCL response: character is not an object",
            error_kind=WCL_ERROR_MALFORMED,
        )

    # Build per-dungeon breakdown from the 8 aliased encounterRankings.
    # _process_encounter_ranks filters to applicant's spec + highest
    # logged key, then computes best/median/run_count for that subset.
    breakdown: list[DungeonPerf] = []
    if metric_preferences.mplus:
        for alias, _eid, dungeon_name in MPLUS_ENCOUNTERS:
            perf = _process_encounter_ranks(
                _ranking_alias_payload(char, alias), spec_name, dungeon_name
            )
            if perf is not None:
                breakdown.append(perf)
    breakdown.sort(key=lambda d: d.name)

    best_avg, median_avg = _compute_mplus_headline(breakdown)

    raid_normal_data = (
        _raid_zone_alias_payload(char, "raidNormal")
        if metric_preferences.raid_normal
        else None
    )
    raid_heroic_data = (
        _raid_zone_alias_payload(char, "raidHeroic")
        if metric_preferences.raid_heroic
        else None
    )
    raid_mythic_data = (
        _raid_zone_alias_payload(char, "raidMythic")
        if metric_preferences.raid_mythic
        else None
    )

    availability = {
        scope: _alias_availability(char, aliases)
        for scope, aliases in (
            ("mplus", [alias for alias, _eid, _name in MPLUS_ENCOUNTERS]),
            ("raid_normal", ["raidNormal"]),
            ("raid_heroic", ["raidHeroic"]),
            ("raid_mythic", ["raidMythic"]),
        )
        if getattr(metric_preferences, scope)
    }
    raid_zones = {"N": raid_normal_data, "H": raid_heroic_data, "M": raid_mythic_data}
    for key, scope in (("N", "raid_normal"), ("H", "raid_heroic"), ("M", "raid_mythic")):
        if (state := _raid_summary_unusable_state(raid_zones[key], spec_name)):
            availability[scope] = state
            raid_zones[key] = None
    restricted = all_selected_restricted(availability, metric_preferences)
    return CharacterRanks(
        raid_normal=_zone_avg(raid_zones["N"]),
        raid_heroic=_zone_avg(raid_zones["H"]),
        raid_mythic=_zone_avg(raid_zones["M"]),
        raid_normal_median=_zone_avg(raid_zones["N"], "medianPerformanceAverage"),
        raid_heroic_median=_zone_avg(raid_zones["H"], "medianPerformanceAverage"),
        raid_mythic_median=_zone_avg(raid_zones["M"], "medianPerformanceAverage"),
        mplus_dps=best_avg,
        mplus_hps=None,
        mplus_dps_median=median_avg,
        mplus_hps_median=None,
        mplus_dps_breakdown=breakdown,
        raid_evidence={
            key: evidence
            for key, zone in raid_zones.items()
            if (evidence := _raid_evidence_from_zone(zone, spec_name))
        },
        mplus_hps_breakdown=[],
        availability=availability,
        error=_PRIVATE_RANKINGS_USER_MESSAGE if restricted else "",
        error_kind=WCL_ERROR_RESTRICTED if restricted else "",
    )


class WCLClient:
    """Synchronous WCL GraphQL client with token-aware retry and result aggregation."""

    def __init__(
        self,
        auth: WCLAuth,
        region: str = "EU",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
    ):
        self._auth = auth
        self.metric_preferences = metric_preferences
        # Public attribute: state machine updates this from the VERSION line's
        # region_id so non-EU users don't silently get "Server not found" with
        # the default APSCOUT_REGION=EU. Read fresh on each fetch.
        self.region = region
        self._http = httpx.Client(timeout=15.0)
        # Retry backoff: when WCL rate-limits or temporarily returns 5xx, every
        # subsequent fetch in the block returns immediately instead of
        # hammering the API. Deadlines and quota elapsed time use monotonic
        # time so a system clock correction cannot change their durations.
        # WCL's "points" budget is per-hour rolling; 429
        # sleeps longer than transient server errors.
        self._quota_lock = threading.Lock()
        self._rate_limited_until: float = 0.0
        self._server_retry_until: float = 0.0
        self._network_retry_until: float = 0.0
        # Latest API quota snapshot, parsed from rateLimitData on every fetch.
        # Overlay polls this via QTimer to display "spent / limit" in status bar.
        # None until first successful fetch.
        self.last_quota: Optional[RateLimitInfo] = None
        self._quota_snapshot: Optional[_QuotaSnapshot] = None
        self._auth_generation: int = 0
        self._auth_token_lock = threading.Lock()
        self._connection_status = WCLConnectionStatus()
        self._connection_status_revision = 0
        self._closed = False

    def close(self) -> None:
        with self._quota_lock:
            self._closed = True
            self._auth_generation += 1
            self._connection_status_revision += 1
            self._connection_status = WCLConnectionStatus()
        self._http.close()

    @property
    def connection_status(self) -> WCLConnectionStatus:
        with self._quota_lock:
            return self._connection_status

    def begin_auth_validation(self) -> _WCLAuthValidation | None:
        """Snapshot active auth and publish `checking` before worker launch."""
        with self._quota_lock:
            if self._closed:
                return None
            self._connection_status_revision += 1
            validation = _WCLAuthValidation(
                self._auth,
                self._auth_generation,
                self._connection_status_revision,
            )
            self._connection_status = WCLConnectionStatus(state="checking")
            return validation

    def run_auth_validation(self, validation: _WCLAuthValidation) -> None:
        """Run a fresh OAuth probe and ignore stale/reconfigured completion."""
        with self._quota_lock:
            if not self._auth_validation_is_current_locked(validation):
                return
            token_lock = self._auth_token_lock
        # Rank requests use the same generation's token gate. Publish the
        # probe's retry state before a waiting rank request can refresh OAuth.
        with token_lock:
            with self._quota_lock:
                if not self._auth_validation_is_current_locked(validation):
                    return
            retry_block = self._active_wcl_retry_block(monotonic())
            if retry_block is not None:
                self._set_connection_status_if_current(
                    validation,
                    WCLConnectionStatus(state="error", error_kind=retry_block[0]),
                )
                return
            self._probe_online_and_record_validation(validation)

    def _probe_online_and_record_validation(self, validation: _WCLAuthValidation) -> None:
        retry_seconds = None
        try:
            validation.auth.probe_online()
        except WCLAuthError as exc:
            error_kind = exc.error_kind
            retry_seconds = exc.retry_seconds
            _log.warning(
                "WCL OAuth validation failed: kind=%s type=%s",
                error_kind or "unknown",
                type(exc).__name__,
            )
            status = WCLConnectionStatus(state="error", error_kind=error_kind)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            _log.warning(
                "WCL OAuth validation failed: kind=%s type=%s",
                WCL_ERROR_NETWORK,
                type(exc).__name__,
            )
            status = WCLConnectionStatus(
                state="error",
                error_kind=WCL_ERROR_NETWORK,
            )
        except Exception as exc:  # noqa: BLE001 — UI status stays category-only
            _log.warning(
                "WCL OAuth validation failed: kind=unknown type=%s",
                type(exc).__name__,
            )
            status = WCLConnectionStatus(state="error")
        else:
            _log.info("WCL OAuth validation: OK")
            status = WCLConnectionStatus(state="oauth_ready")
        self._set_connection_status_if_current(
            validation,
            status,
            update_retry=True,
            retry_seconds=retry_seconds,
        )

    def cancel_auth_validation(self, validation: _WCLAuthValidation) -> None:
        """Clear a current validation whose background worker could not start."""
        self._set_connection_status_if_current(validation, WCLConnectionStatus())

    def _auth_validation_is_current_locked(self, validation: _WCLAuthValidation) -> bool:
        return (
            not self._closed
            and validation.auth_generation == self._auth_generation
            and validation.status_revision == self._connection_status_revision
        )

    def _set_connection_status_if_current(
        self,
        validation: _WCLAuthValidation,
        status: WCLConnectionStatus,
        *,
        update_retry: bool = False,
        retry_seconds: float | None = None,
    ) -> None:
        with self._quota_lock:
            if not self._auth_validation_is_current_locked(validation):
                return
            if update_retry and status.error_kind:
                self._set_retry_block_locked(status.error_kind, retry_seconds=retry_seconds)
            self._connection_status_revision += 1
            self._connection_status = status

    def record_api_result(self, *, succeeded: bool, error_kind: str = "") -> None:
        """Record a current-generation network result without raw response data."""
        with self._quota_lock:
            if self._closed:
                return
            self._connection_status_revision += 1
            self._connection_status = WCLConnectionStatus(
                state="api_ready" if succeeded else "error",
                error_kind="" if succeeded else error_kind,
            )

    def mark_active_auth_validated(self) -> None:
        """Publish a successful Settings test for the unchanged active auth."""
        with self._quota_lock:
            if self._closed:
                return
            self._connection_status_revision += 1
            self._connection_status = WCLConnectionStatus(state="oauth_ready")

    def reconfigure_auth(self, auth: WCLAuth, *, validated: bool = False) -> None:
        with self._quota_lock:
            self._auth = auth
            self._auth_generation += 1
            self._auth_token_lock = threading.Lock()
            self._connection_status_revision += 1
            self._rate_limited_until = 0.0
            self._server_retry_until = 0.0
            self._network_retry_until = 0.0
            self.last_quota = None
            self._quota_snapshot = None
            self._connection_status = WCLConnectionStatus(
                state="oauth_ready" if validated else "unknown"
            )

    def _record_quota_snapshot(
        self,
        quota: RateLimitInfo,
        now: float | None = None,
        auth_generation: int | None = None,
    ) -> None:
        observed_at = monotonic() if now is None else now
        with self._quota_lock:
            if auth_generation is not None and auth_generation != self._auth_generation:
                return
            self.last_quota = quota
            self._quota_snapshot = _QuotaSnapshot(info=quota, observed_at=observed_at)

    def quota_reset_remaining_seconds(self, now: float | None = None) -> float | None:
        with self._quota_lock:
            snapshot = self._quota_snapshot
        if snapshot is None:
            return None
        current_time = monotonic() if now is None else now
        elapsed = max(0.0, current_time - snapshot.observed_at)
        return max(0.0, snapshot.info.reset_in_seconds - elapsed)

    def retry_block_remaining_seconds(self, now: float | None = None) -> float:
        with self._quota_lock:
            retry_until = max(
                self._rate_limited_until,
                self._server_retry_until,
                self._network_retry_until,
            )
        current_time = monotonic() if now is None else now
        return max(0.0, retry_until - current_time)

    def _active_wcl_retry_block(self, now: float) -> tuple[str, str, float] | None:
        with self._quota_lock:
            rate_limited_until = self._rate_limited_until
            server_retry_until = self._server_retry_until
            network_retry_until = self._network_retry_until
        if now < rate_limited_until:
            return WCL_ERROR_RATE_LIMITED, "WCL rate-limited", rate_limited_until
        if now < server_retry_until:
            return WCL_ERROR_SERVER, "WCL server error", server_retry_until
        if now < network_retry_until:
            return WCL_ERROR_NETWORK, "WCL network error", network_retry_until
        return None

    def _set_network_retry_if_current(self, auth_generation: int) -> None:
        self._set_retry_block_if_current(auth_generation, WCL_ERROR_NETWORK)

    def _set_retry_block_if_current(
        self, auth_generation: int, error_kind: str, *, retry_seconds: float | None = None
    ) -> None:
        with self._quota_lock:
            if auth_generation != self._auth_generation:
                return
            self._set_retry_block_locked(error_kind, retry_seconds=retry_seconds)

    def _set_retry_block_locked(self, error_kind: str, *, retry_seconds: float | None) -> None:
        now = monotonic()
        if error_kind == WCL_ERROR_RATE_LIMITED:
            delay = WCL_RATE_LIMIT_RETRY_SECONDS if retry_seconds is None else retry_seconds
            self._rate_limited_until = max(self._rate_limited_until, now + delay)
        elif error_kind == WCL_ERROR_SERVER:
            self._server_retry_until = now + WCL_SERVER_RETRY_SECONDS
        elif error_kind == WCL_ERROR_NETWORK:
            self._network_retry_until = now + WCL_NETWORK_RETRY_SECONDS

    def _require_current_auth(self, auth_generation: int) -> threading.Lock:
        with self._quota_lock:
            if self._closed or auth_generation != self._auth_generation:
                raise WCLApiError("Request cancelled because the WCL connection changed.")
            return self._auth_token_lock

    def _post_graphql_with_auth_retry(
        self,
        auth: WCLAuth,
        auth_generation: int,
        body: dict[str, object],
        *,
        expected_operation: FetchOperation | None = None,
    ) -> httpx.Response:
        for attempt in range(2):
            _require_active_operation(expected_operation)
            token_lock = self._require_current_auth(auth_generation)
            cached = auth._usable_cached_token() if isinstance(auth, WCLAuth) else None
            # Publish OAuth retry state before the next waiter starts a refresh.
            # A usable token needs no refresh and can bypass a running probe.
            with token_lock if cached is None else nullcontext():
                _require_active_operation(expected_operation)
                self._require_current_auth(auth_generation)
                now = monotonic()
                retry_block = self._active_wcl_retry_block(now)
                if retry_block is not None:
                    error_kind, error_prefix, retry_until = retry_block
                    raise WCLApiError(
                        f"{error_prefix}; retrying in {int(retry_until - now)}s",
                        error_kind=error_kind,
                    )
                try:
                    token = cached if cached is not None else auth.get_token()
                except WCLAuthError as exc:
                    self._set_retry_block_if_current(
                        auth_generation, exc.error_kind, retry_seconds=exc.retry_seconds
                    )
                    raise
                except (httpx.TimeoutException, httpx.RequestError):
                    self._set_network_retry_if_current(auth_generation)
                    raise
            # OAuth can block while Settings replaces credentials or shutdown
            # retires the client. Do not start another request for that work.
            _require_active_operation(expected_operation)
            self._require_current_auth(auth_generation)
            try:
                resp = self._http.post(
                    WCL_API_URL,
                    json=body,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except (httpx.TimeoutException, httpx.RequestError):
                self._set_network_retry_if_current(auth_generation)
                raise
            if resp.status_code == 401 and attempt == 0:
                with self._quota_lock:
                    is_current_auth = auth_generation == self._auth_generation
                if is_current_auth:
                    auth.invalidate(token)
                    continue
            if resp.status_code in (401, 403):
                raise WCLApiError(
                    f"Authentication failed (HTTP {resp.status_code})",
                    error_kind=WCL_ERROR_AUTH,
                )
            if resp.status_code == 429:
                retry_seconds = _retry_after_seconds(
                    getattr(resp, "headers", {}).get("Retry-After"), now=time.time()
                )
                self._set_retry_block_if_current(
                    auth_generation, WCL_ERROR_RATE_LIMITED, retry_seconds=retry_seconds
                )
                raise WCLApiError(
                    f"Rate limited (HTTP 429) — retrying in {retry_seconds:.0f}s",
                    error_kind=WCL_ERROR_RATE_LIMITED,
                )
            if resp.status_code >= 500:
                self._set_retry_block_if_current(auth_generation, WCL_ERROR_SERVER)
                raise WCLApiError(
                    f"Server error (HTTP {resp.status_code})",
                    error_kind=WCL_ERROR_SERVER,
                )
            if resp.status_code != 200:
                raise WCLApiError(
                    f"Unexpected HTTP {resp.status_code}: {resp.text[:200]}",
                    error_kind=WCL_ERROR_HTTP,
                )
            return resp
        raise WCLApiError("Authentication failed (HTTP 401)", error_kind=WCL_ERROR_AUTH)

    def _post_ranks_query(
        self,
        auth: WCLAuth,
        auth_generation: int,
        body: dict[str, object],
        *,
        expected_operation: FetchOperation | None = None,
    ) -> dict:
        """POST a CharacterRanks GraphQL body, return the parsed response dict.

        Thin wrapper over _post_graphql_with_auth_retry: token-aware retry,
        401/429/5xx classification, and malformed-body rejection all stay on
        the shared path untouched."""
        resp = self._post_graphql_with_auth_retry(
            auth, auth_generation, body, expected_operation=expected_operation,
        )
        return _json_object_response(resp, WCLApiError, "WCL response")

    def fetch_character_ranks(
        self,
        name: str,
        server_slug: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
        region: Optional[str] = None,
        metric_preferences: MetricPreferences | None = None,
        *,
        expected_operation: FetchOperation | None = None,
    ) -> CharacterRanks:
        """One query → raid (3 difficulties) + 8 per-encounter M+ rankings.

        spec_id: WoW retail spec ID. Both raid summaries and M+ runs must belong
            to this spec. Unknown specs return no rankings without a request.
        role: TANK/DAMAGER/HEALER. Determines:
            - Raid metric (dps for tank+damager, hps for healer).
            - M+ encounter metric is DPS for every role; only one metric is
              queried to save quota (8 encounter calls instead of 16).
        region: explicit WCL region ("EU"/"US"/etc). Caller (overlay
            _FetchTask) snapshots self.region once and passes it both here and
            to CharacterCache.get/put — without this parameter the fetch read
            self.region independently and a region update mid-task (VERSION
            snapshot arrives between cache lookup and HTTP send) would query
            new region while the result got cached under the old region key,
            polluting cache + wasting one fetch per character on next session.
            None → fall back to self.region (back-compat for any caller that
            doesn't snapshot)."""
        # Short-circuit during rate-limit cooldown.
        metric_preferences = metric_preferences or self.metric_preferences
        metric_preferences = effective_wcl_preferences_for_spec(
            spec_id,
            metric_preferences,
        )
        if not metric_preferences.any_enabled:
            return CharacterRanks.empty()
        spec_name = SPEC_ID_TO_WCL_NAME.get(spec_id, "")
        # WCL zoneRankings defaults to all specs when its filter is omitted.
        # An unknown snapshot must never borrow another spec's raid history.
        if spec_id <= 0 or not spec_name:
            return CharacterRanks.empty()
        now = monotonic()
        with self._quota_lock:
            auth = self._auth
            auth_generation = self._auth_generation
        retry_block = self._active_wcl_retry_block(now)
        if retry_block is not None:
            error_kind, error_prefix, retry_until = retry_block
            return CharacterRanks.empty(
                error=f"{error_prefix}; retrying in {int(retry_until - now)}s",
                error_kind=error_kind,
            )

        # Resolve region once: explicit param wins, else snapshot self.region
        # AT METHOD ENTRY (single read). Without snapshotting, a state-machine
        # versionUpdated firing between this point and the GraphQL POST below
        # would query a different region than the caller passed to cache.get.
        region_used = region if region is not None else self.region
        raid_metric = ROLE_TO_RAID_METRIC.get(role, "dps")
        query = _build_character_ranks_query(role, metric_preferences)
        body = {
            "query": query,
            "variables": _resolve_raid_variables(
                name=name,
                server_slug=server_slug,
                region_used=region_used,
                raid_metric=raid_metric,
                spec_name=spec_name,
                metric_preferences=metric_preferences,
            ),
        }

        data = self._post_ranks_query(
            auth, auth_generation, body, expected_operation=expected_operation,
        )
        # Update quota snapshot regardless of errors — rateLimitData is at
        # the root, present even on GraphQL-level errors (HTTP 200).
        data_root_obj = data.get("data")
        if isinstance(data_root_obj, dict):
            quota = _rate_limit_info_from_dict(data_root_obj.get("rateLimitData"))
            if quota is not None:
                self._record_quota_snapshot(
                    quota,
                    auth_generation=auth_generation,
                )
        return _ranks_from_graphql(
            data,
            metric_preferences=metric_preferences,
            spec_name=spec_name,
        )

    def fetch_character_raid_boss_details(
        self,
        name: str,
        server_slug: str,
        spec_id: int,
        role: str = "DAMAGER",
        region: Optional[str] = None,
        metric_preferences: MetricPreferences | None = None,
        *,
        expected_operation: FetchOperation | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        metric_preferences = metric_preferences or self.metric_preferences
        metric_preferences = MetricPreferences(
            mplus=False,
            raid_normal=metric_preferences.raid_normal,
            raid_heroic=metric_preferences.raid_heroic,
            raid_mythic=metric_preferences.raid_mythic,
        )
        if not metric_preferences.raid_enabled:
            return {}
        spec_name = SPEC_ID_TO_WCL_NAME.get(spec_id, "")
        if spec_id <= 0 or not spec_name:
            return {}
        now = monotonic()
        with self._quota_lock:
            auth = self._auth
            auth_generation = self._auth_generation
        retry_block = self._active_wcl_retry_block(now)
        if retry_block is not None:
            error_kind, error_prefix, retry_until = retry_block
            raise WCLApiError(
                f"{error_prefix}; retrying in {int(retry_until - now)}s",
                error_kind=error_kind,
            )
        body = {
            "query": _build_raid_boss_detail_query(role, metric_preferences),
            "variables": {
                "name": name,
                "serverSlug": server_slug,
                "serverRegion": region if region is not None else self.region,
                "specName": spec_name,
            },
        }
        resp = self._post_graphql_with_auth_retry(
            auth, auth_generation, body, expected_operation=expected_operation,
        )
        data = _json_object_response(resp, WCLApiError, "WCL response")
        graphql_errors = _graphql_errors(data.get("errors"))
        data_root = data.get("data")
        if not isinstance(data_root, dict):
            graphql_result = _ranks_for_graphql_errors(graphql_errors)
            if graphql_result is not None and graphql_result.not_found:
                return RaidBossDetails(not_found=True)
            raise WCLApiError(
                "Malformed WCL response: data is not an object",
                error_kind=WCL_ERROR_MALFORMED,
            )
        quota = _rate_limit_info_from_dict(data_root.get("rateLimitData"))
        if quota is not None:
            self._record_quota_snapshot(quota, auth_generation=auth_generation)
        graphql_result = _ranks_for_graphql_errors(graphql_errors)
        if graphql_result is not None:
            if graphql_result.not_found:
                return RaidBossDetails(not_found=True)
            if graphql_result.error:
                raise WCLApiError(
                    graphql_result.error,
                    error_kind=graphql_result.error_kind or WCL_ERROR_GRAPHQL,
                )
        character_data = data_root.get("characterData")
        if not isinstance(character_data, dict):
            raise WCLApiError(
                "Malformed WCL response: characterData is not an object",
                error_kind=WCL_ERROR_MALFORMED,
            )
        if "character" not in character_data:
            raise WCLApiError(
                "Malformed WCL response: character key is missing",
                error_kind=WCL_ERROR_MALFORMED,
            )
        char = character_data.get("character")
        if char is None:
            return RaidBossDetails(not_found=True)
        if not isinstance(char, dict):
            raise WCLApiError(
                "Malformed WCL response: character is not an object",
                error_kind=WCL_ERROR_MALFORMED,
            )
        rows: dict[str, list[dict[str, object]]] = {}
        availability: dict[str, str] = {}
        for difficulty, (
            _prefix,
            _wcl_difficulty,
            pref_name,
        ) in _RAID_DETAIL_DIFFICULTIES.items():
            if not getattr(metric_preferences, pref_name):
                continue
            _validate_raid_boss_detail_aliases(
                char, difficulty, CURRENT_RAID_ENCOUNTERS
            )
            availability[difficulty] = _alias_availability(char, [
                f"{_prefix}_{alias}_{metric}"
                for alias, _eid, _name in CURRENT_RAID_ENCOUNTERS
                for metric in ("overall", "ilvl")
            ])
            parsed = _raid_boss_rows_from_character(
                char, difficulty, CURRENT_RAID_ENCOUNTERS, spec_name
            )
            if parsed:
                rows[difficulty] = parsed
        return RaidBossDetails(rows, availability=availability)


def _safe_nonnegative_cache_int(v) -> int:
    if isinstance(v, bool) or v is None:
        return 0
    if isinstance(v, int):
        return v if v >= 0 and v.bit_length() <= 63 else 0
    if isinstance(v, str) and len(v) <= 19 and v.isdecimal():
        try:
            parsed = int(v)
        except (ValueError, OverflowError):
            return 0
        return parsed if parsed.bit_length() <= 63 else 0
    return 0


def _safe_cache_percent(v) -> Optional[float]:
    f = _safe_nonnegative_finite_float(v)
    if f is None or f > 100.0:
        return None
    return f


def _dict_to_key_bracket_perf(d: dict) -> "KeyBracketPerf":
    if not isinstance(d, dict):
        return KeyBracketPerf(key_level=0, parse_percent=None)
    return KeyBracketPerf(
        key_level=_safe_nonnegative_cache_int(d.get("key_level")),
        parse_percent=_safe_cache_percent(d.get("parse_percent")),
        median_percent=_safe_cache_percent(d.get("median_percent")),
        run_count=_safe_nonnegative_cache_int(d.get("run_count")),
    )


def _dict_to_dungeon_perf(d: dict) -> "DungeonPerf":
    """Reconstructs DungeonPerf from a cache-loaded dict.

    Filters to known fields only — older cached entries (pre-run_count) lack
    the new field, dataclass __init__ would raise on unknown keys if we passed
    them blindly. Defaults from the dataclass apply for missing fields."""
    if not isinstance(d, dict):
        return DungeonPerf(name="?", parse_percent=None)

    # Cache writer emits typed values, but corrupt / hand-edited cache data must
    # not crash row rendering. Keep bad fields local: only that field defaults,
    # while the rest of the cached row stays usable.
    raw_brackets = d.get("brackets") or []
    if not isinstance(raw_brackets, list):
        raw_brackets = []
    brackets = [_dict_to_key_bracket_perf(row) for row in raw_brackets]
    brackets = [
        row
        for row in brackets
        if row.key_level > 0 and row.parse_percent is not None and row.run_count > 0
    ]

    return DungeonPerf(
        name=str(d.get("name") or "?"),
        parse_percent=_safe_cache_percent(d.get("parse_percent")),
        median_percent=_safe_cache_percent(d.get("median_percent")),
        key_level=_safe_nonnegative_cache_int(d.get("key_level")),
        run_count=_safe_nonnegative_cache_int(d.get("run_count")),
        brackets=brackets,
    )


def _project_ranks_to_metric_preferences(
    ranks: CharacterRanks,
    metric_preferences: MetricPreferences,
) -> CharacterRanks:
    projected = ranks
    availability = project_availability(ranks.availability, metric_preferences)
    evidence = sanitize_raid_evidence(ranks.raid_evidence)
    for key, scope in (("N", "raid_normal"), ("H", "raid_heroic"), ("M", "raid_mythic")):
        if (
            getattr(metric_preferences, scope)
            and evidence.get(key, {}).get("boss_count") == 0
            and (getattr(ranks, scope) is not None or getattr(ranks, scope + "_median") is not None)
            and availability.get(scope) not in UNUSABLE_AVAILABILITY_STATES
        ):
            availability[scope] = "empty"
    if not metric_preferences.raid_normal or availability.get("raid_normal") in UNUSABLE_AVAILABILITY_STATES:
        projected = replace(
            projected,
            raid_normal=None,
            raid_normal_median=None,
        )
    if not metric_preferences.raid_heroic or availability.get("raid_heroic") in UNUSABLE_AVAILABILITY_STATES:
        projected = replace(
            projected,
            raid_heroic=None,
            raid_heroic_median=None,
        )
    if not metric_preferences.raid_mythic or availability.get("raid_mythic") in UNUSABLE_AVAILABILITY_STATES:
        projected = replace(
            projected,
            raid_mythic=None,
            raid_mythic_median=None,
        )
    if not metric_preferences.mplus or availability.get("mplus") in UNUSABLE_AVAILABILITY_STATES:
        projected = replace(
            projected,
            mplus_dps=None,
            mplus_hps=None,
            mplus_dps_median=None,
            mplus_hps_median=None,
            mplus_dps_breakdown=[],
            mplus_hps_breakdown=[],
        )
    error, error_kind = projected.error, projected.error_kind
    if availability:
        if all_selected_restricted(availability, metric_preferences):
            error, error_kind = _PRIVATE_RANKINGS_USER_MESSAGE, WCL_ERROR_RESTRICTED
        elif error_kind == WCL_ERROR_RESTRICTED:
            error, error_kind = "", ""
    selected_difficulties = _raid_difficulty_keys_for_preferences(metric_preferences)
    raid_evidence = {
        key: row for key, row in evidence.items()
        if key in selected_difficulties
        and availability.get({"N": "raid_normal", "H": "raid_heroic", "M": "raid_mythic"}[key])
        not in UNUSABLE_AVAILABILITY_STATES
    }
    return replace(
        projected, availability=availability, error=error, error_kind=error_kind,
        raid_evidence=raid_evidence,
    )


def _spec_norm(s: object) -> str:
    """Normalises spec-name strings for comparison (case-insensitive, no spaces).

    WCL returns `spec` field as display form ("Beast Mastery" with space, or
    "Brewmaster" single word) while our SPEC_ID_TO_WCL_NAME mapping mirrors the
    same form. Lowercase + strip spaces both sides → safe match across formats.

    Defensive against non-str inputs — callers all guard via `or ""` but a
    None / int slip past would AttributeError here and crash the whole
    breakdown build for one applicant."""
    if not isinstance(s, str):
        return ""
    return s.lower().replace(" ", "")


def _validate_raid_boss_detail_aliases(
    char: dict,
    difficulty_key: str,
    encounters: list[tuple[str, int, str]] = CURRENT_RAID_ENCOUNTERS,
) -> None:
    alias_info = _RAID_DETAIL_DIFFICULTIES.get(difficulty_key)
    if not alias_info:
        return
    alias_prefix, _wcl_difficulty, _pref_name = alias_info
    for encounter_alias, _encounter_id, _name in encounters:
        base = f"{alias_prefix}_{encounter_alias}"
        _ranking_alias_payload(char, f"{base}_overall")
        _ranking_alias_payload(char, f"{base}_ilvl")


def _raid_boss_rows_from_character(
    char: dict,
    difficulty_key: str,
    encounters: list[tuple[str, int, str]] = CURRENT_RAID_ENCOUNTERS,
    spec_name: str = "",
) -> list[dict[str, object]]:
    alias_info = _RAID_DETAIL_DIFFICULTIES.get(difficulty_key)
    if not alias_info:
        return []
    alias_prefix, _wcl_difficulty, _pref_name = alias_info
    rows: list[dict[str, object]] = []
    for encounter_alias, encounter_id, name in encounters:
        base = f"{alias_prefix}_{encounter_alias}"
        overall = _best_rank_percent(char.get(f"{base}_overall"), spec_name)
        ilvl = _best_rank_percent(char.get(f"{base}_ilvl"), spec_name)
        if overall is None and ilvl is None:
            continue
        rows.append(
            {
                "encounter_id": encounter_id,
                "name": name,
                "overall": overall,
                "ilvl": ilvl,
            }
        )
    return rows


def _best_rank_percent(enc_data: object, spec_name: str = "") -> Optional[float]:
    if not isinstance(enc_data, dict) or _is_private_rankings_payload(enc_data):
        return None
    ranks = enc_data.get("ranks")
    if not isinstance(ranks, list):
        return None
    wanted_spec = _spec_norm(spec_name)
    values: list[float] = []
    for rank in ranks:
        if not isinstance(rank, dict):
            continue
        if wanted_spec:
            rank_spec = rank.get("spec")
            if not isinstance(rank_spec, str) or _spec_norm(rank_spec) != wanted_spec:
                continue
        value = _safe_cache_percent(rank.get("rankPercent"))
        if value is not None:
            values.append(value)
    return max(values) if values else None


def _process_encounter_ranks(
    enc_data: Optional[dict], spec_name: str, display_name: str
) -> Optional["DungeonPerf"]:
    """Reduces one encounterRankings response into a single DungeonPerf entry.

    enc_data: the encounter's `ranks[]` container (the value of one alias in
        the GraphQL response, e.g. `data.characterData.character.mt`).
    spec_name: applicant's current spec display name (e.g. "Brewmaster") —
        runs in OTHER specs are filtered out so a Blood DK applicant doesn't
        pick up their Unholy main's parses.
    display_name: human-friendly dungeon name for tooltip ("Temple of Sethraliss").

    Algorithm:
    1. Filter ranks[] to entries matching applicant's spec (norm comparison).
    2. Find max bracketData (= player's highest logged key in this dungeon, IN
       this spec).
    3. Filter again to ranks at that exact key level.
    4. Compute best (max rankPercent), median across that subset.
    5. Return DungeonPerf with run_count = how many runs at top key.

    Returns None if no runs in current spec OR if spec_name is empty (caller
    couldn't resolve the spec_id) — overlay shows "—" rather than falling back
    to wrong-spec data (which would mislead about applicant's abilities in
    their applying role)."""
    if not isinstance(enc_data, dict):
        return None
    ranks = enc_data.get("ranks") or []
    if not isinstance(ranks, list):
        return None

    # Empty spec_name means caller couldn't resolve spec_id (unmapped retail
    # spec, or spec_id=0 debug path). Without a filter, we'd silently mix the
    # applicant's other specs into the result (Blood DK getting Unholy parses,
    # etc.) — fail loud instead. Caller already logged a warning at this point.
    if not spec_name:
        return None

    spec_norm = _spec_norm(spec_name)
    spec_runs: list[dict] = []
    for r in ranks:
        if not isinstance(r, dict):
            continue
        # Spec filter: applicant's CURRENT spec only. WCL's `spec` field on each
        # rank entry = which spec the player was in for that run.
        rspec = r.get("spec") or ""
        if not isinstance(rspec, str):
            continue
        if _spec_norm(rspec) != spec_norm:
            continue
        spec_runs.append(r)

    if not spec_runs:
        return None

    # Group all valid percentiles by key bracket. The old model kept only the
    # highest key, which lost useful target-key evidence (for example +20 grey
    # plus +16 purple when the user is hosting a +16).
    by_key: dict[int, list[float]] = {}
    for r in spec_runs:
        bd = r.get("bracketData")
        if not isinstance(bd, int) or _safe_nonnegative_cache_int(bd) <= 0:
            continue
        rp = r.get("rankPercent")
        if isinstance(rp, bool) or not isinstance(rp, (int, float)):
            continue
        pct = _safe_cache_percent(rp)
        if pct is None:
            continue
        by_key.setdefault(bd, []).append(pct)

    brackets: list[KeyBracketPerf] = []
    for key_level in sorted(by_key):
        percentiles = by_key[key_level]
        sorted_p = sorted(percentiles)
        n = len(sorted_p)
        if n % 2 == 1:
            median = sorted_p[n // 2]
        else:
            median = (sorted_p[n // 2 - 1] + sorted_p[n // 2]) / 2.0
        brackets.append(
            KeyBracketPerf(
                key_level=key_level,
                parse_percent=max(percentiles),
                median_percent=median,
                run_count=n,
            )
        )

    if not brackets:
        return None

    top = brackets[-1]

    return DungeonPerf(
        name=display_name,
        parse_percent=top.parse_percent,
        median_percent=top.median_percent,
        key_level=top.key_level,
        run_count=top.run_count,
        brackets=brackets,
    )


def _compute_mplus_headline(
    breakdown: list["DungeonPerf"],
) -> tuple[Optional[float], Optional[float]]:
    """Aggregates per-dungeon DungeonPerf list into headline (best, median).

    best_avg: mean of per-dungeon best % across ALL dungeons with data —
        represents player's ceiling. Computed even from N=1 dungeons.
    median_avg: mean over the same logged dungeons as best_avg, only when every
        included dungeon has N >= 2 and a usable median. A partial repeat-run
        population must not be presented as the median of the whole headline.

    Both None if breakdown is empty."""
    if not breakdown:
        return None, None

    included = [(d, _safe_cache_percent(d.parse_percent)) for d in breakdown]
    included = [(d, best) for d, best in included if best is not None]
    bests = [best for _d, best in included]
    best_avg = (sum(bests) / len(bests)) if bests else None

    medians: list[float] = []
    for dungeon, _best in included:
        median = _safe_cache_percent(dungeon.median_percent)
        if _safe_nonnegative_cache_int(dungeon.run_count) < 2 or median is None:
            return best_avg, None
        medians.append(median)
    median_avg = sum(medians) / len(medians) if medians else None

    return best_avg, median_avg


def _raid_summary_unusable_state(zone_data: object, spec_name: str) -> str:
    """Reject explicit row contradictions without requiring optional provider fields."""
    if not isinstance(zone_data, dict) or (
        _zone_avg(zone_data) is None
        and _zone_avg(zone_data, "medianPerformanceAverage") is None
    ):
        return ""
    rows = zone_data.get("rankings")
    if not isinstance(rows, list):
        return ""
    if not rows:
        return "empty"
    if spec_name not in SPEC_ID_TO_WCL_NAME.values():
        return ""
    known_encounters = {eid for _alias, eid, _name in CURRENT_RAID_ENCOUNTERS}
    wanted_spec = _spec_norm(spec_name)
    for row in rows:
        if not isinstance(row, dict) or "spec" not in row:
            continue
        encounter = row.get("encounter")
        if not isinstance(encounter, dict):
            continue
        if _safe_nonnegative_cache_int(encounter.get("id")) not in known_encounters:
            continue
        if (
            _safe_cache_percent(row.get("rankPercent")) is not None
            or _safe_nonnegative_cache_int(row.get("totalKills")) > 0
        ) and _spec_norm(row.get("spec")) != wanted_spec:
            # The provider average cannot safely be recomputed from an optional
            # subset once even one observed row contradicts the requested spec.
            return "unavailable"
    return ""


def _raid_evidence_from_zone(zone_data: object, spec_name: str) -> dict:
    """Read optional summary boss rows without additional queries or invented kills."""
    if (
        not isinstance(zone_data, dict)
        or _is_private_rankings_payload(zone_data)
        or spec_name not in SPEC_ID_TO_WCL_NAME.values()
    ):
        return {}
    rows = zone_data.get("rankings")
    if not isinstance(rows, list):
        return {}
    known_encounters = {eid for _alias, eid, _name in CURRENT_RAID_ENCOUNTERS}
    wanted_spec = _spec_norm(spec_name)
    kills_by_boss: dict[int, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        # The query filters specName. Reject explicit contradictory row identity;
        # a missing row spec can only inherit that already-known request scope.
        if "spec" in row and _spec_norm(row.get("spec")) != wanted_spec:
            continue
        encounter = row.get("encounter")
        if not isinstance(encounter, dict):
            continue
        encounter_id = _safe_nonnegative_cache_int(encounter.get("id"))
        if encounter_id not in known_encounters:
            continue
        kills = _safe_nonnegative_cache_int(row.get("totalKills"))
        if kills <= 0 and _safe_cache_percent(row.get("rankPercent")) is None:
            continue
        kills_by_boss[encounter_id] = max(kills_by_boss.get(encounter_id, 0), kills)
    if rows and not kills_by_boss:
        return {}
    kill_count = sum(kills_by_boss.values())
    sample_known = (
        bool(kills_by_boss)
        and all(kills > 0 for kills in kills_by_boss.values())
        and kill_count.bit_length() <= 63
    )
    evidence = {
        "boss_count": len(kills_by_boss),
        "total_bosses": len(known_encounters),
        "sample_known": sample_known,
    }
    if sample_known:
        evidence["kill_count"] = kill_count
    return evidence


def _zone_avg(
    zone_data: Optional[dict], key: str = "bestPerformanceAverage"
) -> Optional[float]:
    """Read the provider's raid average percentile for the requested difficulty.

    A summary value does not prove boss coverage or sample counts. These are
    extracted separately from optional matching-spec encounter rows.
    """
    if not isinstance(zone_data, dict):
        return None
    val = zone_data.get(key)
    if val is None:
        return None
    return _safe_cache_percent(val)


# ───────────────────────────────────────────────────────────────────
# Server-slug derivation
# Realm names from WoW LFG API may be: bare "Charname" (same-realm), or
# "Charname-Realm" (cross-realm). Realm part may be Cyrillic for RU realms.
# WCL ServerSlug: lowercase, hyphens for spaces, no apostrophes.

# Hardcoded RU realm map — verified via WCL search per realm.
RU_REALM_MAP: dict[str, str] = {
    "Соулфлэйер": "soulflayer",
    "Ревущий фьорд": "howling-fjord",
    "Голдрин": "goldrinn",
    "Гордунни": "gordunni",
    "Страж смерти": "deathguard",
    "Ткач снов": "dreamweaver",
    "Подземье": "deepholm",
    "Седогрив": "greymane",
    "Свежеватель душ": "soulflayer",  # alt name
    "Вечная песня": "eversong",
    "Ясеневый лес": "ashenvale",
    "Лазурная стража": "azuregos",
    "Король-лич": "lich-king",
    "Черный шрам": "blackscar",
    "Пиратская бухта": "booty-bay",
    "Корона земли": "thunderhorn",
    "Галакронд": "galakrond",
    "Борейская тундра": "borean-tundra",
    "Разувий": "razuvious",
    "Термоштепсель": "termoplug",
}


def _realm_map_keys(realm: str) -> tuple[str, str]:
    lower = realm.lower()
    compact = "".join(char for char in lower if char.isalnum())
    return lower, compact


_RU_REALM_MAP_LOWER: dict[str, str] = {}
for _realm_name, _realm_slug in RU_REALM_MAP.items():
    for _realm_key in _realm_map_keys(_realm_name):
        _RU_REALM_MAP_LOWER[_realm_key] = _realm_slug


def derive_server_slug(realm_raw: str) -> str:
    """Convert WoW-side realm name to WCL server slug.

    RU map lookup is case-insensitive and also accepts WoW-normalized realm
    names without spaces/dashes. Without that, "Ревущийфьорд" falls through to a
    Cyrillic generic fallback, which is not a valid WCL server slug."""
    realm = realm_raw.strip()
    if not realm:
        return ""
    for key in _realm_map_keys(realm):
        mapped = _RU_REALM_MAP_LOWER.get(key)
        if mapped:
            return mapped
    # Generic fallback: lowercase + replace whitespace/apostrophes with hyphens
    s = realm.lower()
    s = s.replace("'", "").replace("’", "")  # straight + curly apostrophes
    s = "".join(c if c.isalnum() else "-" for c in s)
    s = "-".join(part for part in s.split("-") if part)  # collapse multi-hyphens
    return s


def split_name_realm(raw: str, default_realm: str) -> tuple[str, str]:
    """
    Splits emitted name field into (charname, realm).
    Same-realm applicants come without "-Realm" suffix; default_realm fills in.
    """
    if "-" in raw:
        parts = raw.split("-", 1)
        return parts[0].strip(), parts[1].strip()
    return raw.strip(), default_realm.strip()


def default_realm_from_player(player_full_name: str) -> str:
    """Return the realm suffix from the host character name, if present."""
    return player_full_name.split("-", 1)[-1].strip() if "-" in player_full_name else ""


def applicant_has_explicit_realm(raw: str) -> bool:
    """Return whether an emitted applicant name already carries its realm."""
    return "-" in raw


def _raid_difficulty_keys_for_preferences(
    metric_preferences: MetricPreferences,
) -> tuple[str, ...]:
    keys: list[str] = []
    if metric_preferences.raid_normal:
        keys.append("N")
    if metric_preferences.raid_heroic:
        keys.append("H")
    if metric_preferences.raid_mythic:
        keys.append("M")
    return tuple(keys)


def _sanitize_raid_boss_detail_rows(
    rows: object,
    metric_preferences: MetricPreferences,
) -> dict[str, list[dict[str, object]]]:
    if not isinstance(rows, dict):
        rows = {}
    sanitized: dict[str, list[dict[str, object]]] = {}
    for difficulty in _raid_difficulty_keys_for_preferences(metric_preferences):
        raw_rows = rows.get(difficulty, [])
        if not isinstance(raw_rows, list):
            raw_rows = []
        clean_rows: list[dict[str, object]] = []
        for raw_row in raw_rows:
            if not isinstance(raw_row, dict):
                continue
            encounter_id = _safe_nonnegative_cache_int(raw_row.get("encounter_id"))
            name = raw_row.get("name")
            if encounter_id <= 0 or not isinstance(name, str) or not name.strip():
                continue
            overall = _safe_cache_percent(raw_row.get("overall"))
            ilvl = _safe_cache_percent(raw_row.get("ilvl"))
            if overall is None and ilvl is None:
                continue
            clean_rows.append(
                {
                    "encounter_id": encounter_id,
                    "name": name.strip(),
                    "overall": overall,
                    "ilvl": ilvl,
                }
            )
        sanitized[difficulty] = clean_rows
    return sanitized


# ───────────────────────────────────────────────────────────────────
# Cache (TTL + persistent)


def _character_cache_query_fingerprint() -> str:
    """Bind persisted WCL evidence to the exact seasonal query contract."""
    payload = {
        "season_name": SEASON_NAME,
        "mplus_zone_id": CURRENT_MPLUS_ZONE_ID,
        "raid_zone_id": CURRENT_RAID_ZONE_ID,
        "raid_encounter_zone_ids": CURRENT_RAID_ENCOUNTER_ZONE_IDS,
        "mplus_encounters": MPLUS_ENCOUNTERS,
        "raid_encounters": CURRENT_RAID_ENCOUNTERS,
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class _CacheLookupSnapshot:
    generation: int
    negative_candidate: _CacheEntry | None
    candidates: tuple[_CacheEntry, ...]
    publication_epoch: int = 0


@dataclass(frozen=True)
class _CacheSaveSnapshot:
    entries: tuple[tuple[str, _CacheEntry], ...]
    epoch: int
    generation: int


# Bumped when CharacterRanks / DungeonPerf shape or aggregation logic changes —
# old cached entries with stale schema or numbers get auto-discarded on load.
# v2 = per-encounter top-key filtering with run_count (was: zoneRankings best/median).
# v3 = cache key includes role (DPS vs HEALER) — pre-v3 entries were keyed
# without role and would silently serve DPS-shaped data when role flips
# HEALER→DAMAGER on the same character/spec.
# v4 = DungeonPerf carries per-key bracket summaries, not only the top key.
# v5 = spec 1480 maps to Devourer instead of empty placeholder; pre-v5 entries
# for that spec could contain intentionally blank M+ data.
# v6 = enabled raid aliases are strict; pre-v6 entries may contain cached empty
# raid evidence from partial WCL responses.
# v7 = healer M+ evidence uses DPS; pre-v7 healer entries contain HPS-shaped
# data and must not survive the metric change.
# v8 = raid summaries filter to the applying spec; pre-v8 raid aggregates
# combine specs even though their cache keys already contain a spec ID.
# v9 = scope availability distinguishes private rankings from accessible empty data.
# v10 = raid summary coverage is retained; M+ best/median share a dungeon population.
# v11 = explicit empty/contradictory summary rows cannot certify raid aggregates.
# v12 = independently ordered difficulty proofs survive narrow/broad cache projection.
_CACHE_VERSION = 12


def _quarantine_corrupt_file(path: Path) -> Path | None:
    """Rename an undecodable cache file aside, preserving evidence.

    Returns the backup path, or None when the rename itself fails. Callers
    fall back to an empty cache either way — the corrupt file must never be
    silently re-read on every startup.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    pid = os.getpid()
    for counter in range(100):
        suffix = f"{stamp}-pid{pid}" if counter == 0 else f"{stamp}-pid{pid}-{counter}"
        backup = path.with_name(f"{path.name}.corrupt-{suffix}")
        if backup.exists():
            continue
        try:
            path.rename(backup)
        except FileExistsError:
            continue
        except OSError as exc:
            _log.warning("Could not quarantine corrupt cache file %s: %s", path, exc)
            return None
        return backup
    _log.warning("Could not quarantine corrupt cache file %s: no free backup name", path)
    return None


class CharacterCache:
    """Per-character TTL cache, persisted to disk. Thread-safe (QThreadPool fetches)."""

    # 12h default. WCL data updates only when a new log is uploaded; within the
    # same play session/day, re-fetching the same applicant usually spends quota
    # without changing the scouting decision. A Config-provided
    # APSCOUT_CACHE_TTL_SECONDS override is stored per CharacterCache instance.
    TTL_SECONDS = 12 * 60 * 60
    NOT_FOUND_TTL_SECONDS = 30 * 60
    # H4: TTL alone lets region x realm x name x spec x role x prefs (plus
    # rb:/nf: variants) explode without bound. Cap entries with
    # oldest-fetched_at eviction; steady-state LFG traffic stays far below.
    MAX_ENTRIES = 1500

    def __init__(
        self,
        cache_dir: Path,
        ttl_seconds: int | None = None,
        *,
        defer_saves: bool = False,
        save_debounce_seconds: float = 1.0,
        close_timeout_seconds: float = 2.0,
    ):
        self._path = cache_dir / "character-cache.json"
        self._query_fingerprint = _character_cache_query_fingerprint()
        self._ttl_seconds = ttl_seconds if ttl_seconds is not None else self.TTL_SECONDS
        self._defer_saves = defer_saves
        self._save_debounce_seconds = max(0.0, save_debounce_seconds)
        self._save_timer: threading.Timer | None = None
        self._dirty = False
        if self._path.exists():
            apply_private_file_mode(self._path, allow_deferred=True)
        self._data: dict[str, _CacheEntry] = self._load()
        # Without this, two workers calling put() in parallel can race: thread A
        # iterating self._data inside json.dumps while thread B inserts a new
        # key via __setitem__ raises RuntimeError("dictionary changed size
        # during iteration"). Not caught by `except OSError` → kills the
        # QRunnable, signal never fires, applicant row stuck on "loading".
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._save_epoch = 0
        self._generation = 0
        # Source order outlives cached rows. Histories stay separated by
        # capability; retired proofs conservatively reject older publishers.
        self._raid_detail_privacy_epochs: dict[tuple[str, str], int] = {}
        self._raid_detail_privacy_floor = 0
        self._raid_summary_privacy_epochs: dict[tuple[str, str], int] = {}
        self._raid_summary_privacy_floor = 0
        self._character_positive_epochs: dict[tuple[str, str], int] = {}
        self._character_positive_floor = 0
        self._character_negative_epochs: dict[tuple[str, str], int] = {}
        self._character_negative_floor = 0
        self._closing = False
        self._close_done = threading.Event()
        self._close_result: bool | None = None
        self._close_requested = threading.Event()
        self._close_lock = threading.Lock()
        self._close_worker: threading.Thread | None = None
        self._close_timeout_seconds = max(0.0, close_timeout_seconds)
        self._close_failed_attempts = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def publication_epoch(self) -> int:
        with self._lock:
            return self._save_epoch

    @staticmethod
    def _key_prefix(
        name: str,
        server_slug: str,
        region: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
    ) -> str:
        # spec_id in key: M+ percentiles are per-spec (encounterRankings filters
        # by spec field); cache ignoring spec would serve stale data when
        # applicant re-applies under a different spec.
        # role in key: raid metrics are role-aware (DPS for tank+damager, HPS
        # for healer) even though M+ now uses DPS for every role. A role change
        # must not reuse raid percentiles with the wrong metric. Tank and
        # damager share the same raid/M+ shape and cache-collide intentionally.
        return (
            f"{region}:{server_slug}:{name.lower()}:{spec_id}:{wcl_metric_role(role)}"
        )

    @staticmethod
    def _not_found_key(name: str, server_slug: str, region: str) -> str:
        return f"nf:{region}:{server_slug}:{name.lower()}"

    @staticmethod
    def _key(
        name: str,
        server_slug: str,
        region: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
    ) -> str:
        return (
            f"{CharacterCache._key_prefix(name, server_slug, region, spec_id, role)}:"
            f"{metric_preferences.cache_key()}"
        )

    @staticmethod
    def _raid_boss_key_prefix(
        name: str,
        server_slug: str,
        region: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
    ) -> str:
        return (
            f"rb:{CharacterCache._key_prefix(name, server_slug, region, spec_id, role)}"
        )

    @staticmethod
    def _raid_boss_key(
        name: str,
        server_slug: str,
        region: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
    ) -> str:
        return (
            f"{CharacterCache._raid_boss_key_prefix(name, server_slug, region, spec_id, role)}:"
            f"{metric_preferences.cache_key()}"
        )

    def _load(self) -> dict[str, _CacheEntry]:
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (ValueError, RecursionError) as exc:
            _log.warning("Ignoring corrupt character cache %s: %s", self._path, exc)
            _quarantine_corrupt_file(self._path)
            return {}
        except OSError:
            return {}
        if not isinstance(raw, dict):
            return {}
        # Schema-version gate: old format = no __version__ key, OR mismatched
        # version. Either way we discard — better one-time refetch (per
        # applicant, ~25 quota) than show wrong percentiles for 10 min.
        if raw.get("__version__") != _CACHE_VERSION:
            return {}
        # A cache schema can stay stable while a season rollover changes the
        # WCL zone or encounter IDs behind otherwise identical character keys.
        # Missing fingerprints are legacy files and must refetch once rather
        # than present previous-season evidence as current.
        if raw.get("__query_fingerprint__") != self._query_fingerprint:
            return {}
        entries = raw.get("entries") or {}
        if not isinstance(entries, dict):
            return {}
        # Per-entry construction (was: dict-comprehension). One corrupt entry
        # used to TypeError out of the comprehension, caught by the outer
        # try/except, returning {} — wiping the entire cache and forcing a
        # ~25-quota refetch for EVERY applicant on next session. Granular skip
        # keeps the rest of the cache intact.
        result: dict[str, _CacheEntry] = {}
        now = time.time()
        for k, v in entries.items():
            if not isinstance(v, dict):
                continue
            # H4: prune expired entries from the raw payload first — no
            # _CacheEntry construction (and no asdict-shaped validation cost)
            # for entries that cannot survive anyway.
            fetched_at = v.get("fetched_at")
            if (
                isinstance(fetched_at, bool)
                or not isinstance(fetched_at, (int, float))
                or _safe_nonnegative_finite_float(fetched_at) is None
            ):
                _log.debug("Discarding corrupt cache entry for key=%s", k)
                continue
            if not _entry_is_fresh_raw(
                k,
                float(fetched_at),
                now=now,
                ttl_seconds=self._ttl_seconds,
                not_found_ttl_seconds=self._not_found_ttl_seconds(),
            ):
                continue
            try:
                # Publication ordering starts anew for each cache instance;
                # persisted or injected session metadata is never authority.
                entry = _CacheEntry(**{
                    field: value for field, value in v.items()
                    if field not in {"publication_epoch", "raid_boss_publication_epochs"}
                })
            except (TypeError, ValueError):
                _log.debug("Discarding corrupt cache entry for key=%s", k)
                continue
            result[k] = entry
        _cap_entries_data(result, self.MAX_ENTRIES)
        return result

    def _prune_expired_locked(self, now: float) -> bool:
        # Caller must hold self._lock.
        return cache_evict(
            self._data,
            now=now,
            ttl_seconds=self._ttl_seconds,
            not_found_ttl_seconds=self._not_found_ttl_seconds(),
        )

    def _snapshot_for_save_locked(self) -> _CacheSaveSnapshot:
        # Caller must hold self._lock.
        if self._prune_expired_locked(time.time()):
            self._save_epoch += 1
        # Cache entries are replaced, not mutated in place. The shallow snapshot
        # keeps GUI-thread cache reads from waiting on JSON serialization or disk
        # replacement while preserving a consistent key->entry view for the save.
        return _CacheSaveSnapshot(
            entries=tuple(self._data.items()),
            epoch=self._save_epoch,
            generation=self._generation,
        )

    def _snapshot_is_current_locked(self, snapshot: _CacheSaveSnapshot) -> bool:
        return (
            snapshot.epoch == self._save_epoch
            and snapshot.generation == self._generation
        )

    def _encode_snapshot(self, snapshot: _CacheSaveSnapshot) -> str:
        return json.dumps(
            {
                "__version__": _CACHE_VERSION,
                "__query_fingerprint__": self._query_fingerprint,
                "entries": {
                    k: {
                        "fetched_at": v.fetched_at,
                        "ranks": v.ranks,
                        "raid_boss_details": v.raid_boss_details,
                        "raid_boss_availability": v.raid_boss_availability,
                    }
                    for k, v in snapshot.entries
                },
            }
        )

    def _write_snapshot_with_write_lock(
        self, snapshot: _CacheSaveSnapshot, *, encoded_text: str | None = None,
    ) -> bool:
        # Caller must hold self._write_lock.
        try:
            atomic_write_text(
                self._path,
                self._encode_snapshot(snapshot) if encoded_text is None else encoded_text,
                private=True,
            )
        except OSError:
            return False
        return True

    def _start_save_timer_locked(self) -> None:
        # Caller must hold self._lock.
        if self._closing or self._close_requested.is_set():
            return
        self._save_timer = threading.Timer(
            self._save_debounce_seconds, lambda: self.flush(_deferred=True),
        )
        self._save_timer.daemon = True
        self._save_timer.start()

    def _schedule_save_locked(self) -> bool:
        # Caller must hold self._lock.
        self._dirty = True
        if not self._defer_saves:
            return True
        if self._save_timer is not None and self._save_timer.is_alive():
            return False
        self._start_save_timer_locked()
        return False

    def flush(self, *, _deferred: bool = False) -> bool:
        """Serialize and persist the newest dirty snapshot."""
        timer: threading.Timer | None = None
        snapshot: _CacheSaveSnapshot | None = None
        with self._write_lock:
            with self._lock:
                # Cancel cannot stop a timer callback already waiting for this
                # barrier. It must not retry terminal shutdown failures later.
                if _deferred and self._close_requested.is_set():
                    return not self._dirty
                timer = self._save_timer
                self._save_timer = None
                if not self._dirty:
                    return True
                self._dirty = False
                snapshot = self._snapshot_for_save_locked()
            if (
                timer is not None
                and timer.is_alive()
                and timer is not threading.current_thread()
            ):
                timer.cancel()
            write_succeeded = self._write_snapshot_with_write_lock(snapshot)
            with self._lock:
                if not write_succeeded and self._snapshot_is_current_locked(snapshot):
                    self._dirty = True
                if (
                    self._dirty
                    and self._defer_saves
                    and not self._closing and not self._close_requested.is_set()
                    and (self._save_timer is None or not self._save_timer.is_alive())
                ):
                    self._start_save_timer_locked()
            return write_succeeded

    def close(self) -> bool:
        """Reject mutations and boundedly wait for one final persistence owner."""
        deadline = time.monotonic() + self._close_timeout_seconds
        self._close_requested.set()
        if not self._close_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            _log.warning("Character cache shutdown exceeded its deadline.")
            return False
        joining = False
        result: bool | None = None
        try:
            if self._close_result is not None:
                result = self._close_result
                return result
            worker = self._close_worker
            if worker is None or not worker.is_alive():
                if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    return False
                try:
                    self._closing = True
                    timer = self._save_timer
                    self._save_timer = None
                    if timer is not None:
                        timer.cancel()
                finally:
                    self._lock.release()
                if time.monotonic() >= deadline:
                    return False
                self._close_done.clear()
                worker = threading.Thread(
                    target=lambda: self._finish_close(deadline),
                    name="ApplicantScoutCharacterCacheClose", daemon=True,
                )
                self._close_worker = worker
                try:
                    worker.start()
                except Exception:  # noqa: BLE001 - pending work stays retryable
                    self._close_worker = None
                    return False
            joining = True
        finally:
            self._close_lock.release()
            if not joining and result is None:
                _log.warning("Character cache shutdown is incomplete; persistence remains pending.")
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
        result = self._close_result if not worker.is_alive() else None
        if result is None:
            _log.warning("Character cache shutdown is incomplete; persistence remains pending.")
        return bool(result)

    def _finish_close(self, deadline: float) -> None:
        # The write barrier accounts for claimed saves and accepted clears even
        # when dirty is false. Native I/O already started cannot be interrupted.
        if not self._write_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return
        try:
            while self._close_failed_attempts < 2:
                if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    return
                try:
                    if not self._dirty:
                        self._close_result = True
                        return
                    if time.monotonic() >= deadline:
                        return
                    snapshot = self._snapshot_for_save_locked()
                    if time.monotonic() >= deadline:
                        return
                    self._dirty = False
                finally:
                    self._lock.release()
                succeeded = False
                try:
                    encoded_text = self._encode_snapshot(snapshot)
                    if time.monotonic() >= deadline:
                        with self._lock:
                            if self._snapshot_is_current_locked(snapshot):
                                self._dirty = True
                        return
                    succeeded = self._write_snapshot_with_write_lock(snapshot, encoded_text=encoded_text)
                except Exception:  # noqa: BLE001 - retain accepted snapshot
                    _log.exception("Unexpected failure while closing character cache")
                with self._lock:
                    if not succeeded:
                        self._close_failed_attempts += 1
                        if self._snapshot_is_current_locked(snapshot):
                            self._dirty = True
                    elif not self._dirty:
                        self._close_result = True
                        return
                if time.monotonic() >= deadline:
                    break
            if self._close_failed_attempts >= 2:
                self._close_result = False
                _log.warning("Character cache shutdown failed after two persistence attempts.")
        finally:
            self._write_lock.release()
            if self._close_result is not None:
                self._close_done.set()

    def clear(self) -> bool:
        """Drop both in-memory and persisted character-rank cache."""
        if self._close_requested.is_set():
            return False
        timer: threading.Timer | None = None
        with self._write_lock:
            with self._lock:
                if self._closing or self._close_requested.is_set():
                    return False
                timer = self._save_timer
                self._save_timer = None
                self._dirty = False
                self._generation += 1
                self._save_epoch += 1
                self._data.clear()
                self._raid_detail_privacy_epochs.clear()
                self._raid_detail_privacy_floor = 0
                self._raid_summary_privacy_epochs.clear()
                self._raid_summary_privacy_floor = 0
                self._character_positive_epochs.clear()
                self._character_positive_floor = 0
                self._character_negative_epochs.clear()
                self._character_negative_floor = 0
                snapshot = self._snapshot_for_save_locked()
            if timer is not None and timer.is_alive():
                timer.cancel()
            write_succeeded = True
            try:
                if self._path.exists():
                    self._path.unlink()
            except OSError:
                write_succeeded = self._write_snapshot_with_write_lock(snapshot)
            if not write_succeeded:
                with self._lock:
                    if self._snapshot_is_current_locked(snapshot):
                        self._dirty = True
                    if (
                        self._dirty
                        and self._defer_saves
                        and not self._closing and not self._close_requested.is_set()
                        and (
                            self._save_timer is None or not self._save_timer.is_alive()
                        )
                    ):
                        self._start_save_timer_locked()
            return write_succeeded

    def _not_found_ttl_seconds(self) -> int:
        return min(self._ttl_seconds, self.NOT_FOUND_TTL_SECONDS)

    def _lookup_snapshot(
        self,
        *,
        prefix: str,
        not_found_key: str,
        metric_preferences: MetricPreferences,
        raid_details: bool = False,
    ) -> _CacheLookupSnapshot:
        now = time.time()
        with self._lock:
            generation = self._generation
            negative_candidate, candidates = cache_get(
                self._data,
                prefix=prefix,
                not_found_key=not_found_key,
                metric_preferences=metric_preferences,
                ttl_seconds=self._ttl_seconds,
                not_found_ttl_seconds=self._not_found_ttl_seconds(),
                now=now,
            )
            if raid_details:
                candidates = raid_detail_candidates(
                    self._data, prefix=prefix, ttl_seconds=self._ttl_seconds,
                    not_found_ttl_seconds=self._not_found_ttl_seconds(), now=now,
                    metric_preferences=metric_preferences,
                )
            publication_epoch = self._save_epoch
        return _CacheLookupSnapshot(
            generation=generation,
            negative_candidate=negative_candidate,
            candidates=candidates,
            publication_epoch=publication_epoch,
        )

    def get(
        self,
        name: str,
        server_slug: str,
        region: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
        *,
        publication_receipt: list[int] | None = None,
    ) -> Optional[CharacterRanks]:
        prefix = self._key_prefix(name, server_slug, region, spec_id, role)
        not_found_key = self._not_found_key(name, server_slug, region)
        for _attempt in range(3):
            snapshot = self._lookup_snapshot(
                prefix=prefix, not_found_key=not_found_key,
                metric_preferences=metric_preferences,
            )
            result = None
            negative = snapshot.negative_candidate
            ranks = self._ranks_from_entry(negative) if negative is not None else None
            if ranks is not None and ranks.not_found:
                result = CharacterRanks.empty(
                    not_found=True, error=ranks.error, error_kind=ranks.error_kind,
                )
            else:
                for entry in snapshot.candidates:
                    ranks = self._ranks_from_entry(entry)
                    if ranks is not None:
                        result = _project_ranks_to_metric_preferences(ranks, metric_preferences)
                        break
            with self._lock:
                if snapshot.generation != self._generation:
                    return None
                if snapshot.publication_epoch == self._save_epoch:
                    if result is not None and publication_receipt is not None:
                        # The read watermark includes scope privacy amendments;
                        # character negatives retain their exact retirement clock.
                        receipt = (negative.publication_epoch if result.not_found and negative is not None
                                   else snapshot.publication_epoch)
                        publication_receipt.append(receipt)
                    return result
        return None

    def can_deliver_response(
        self,
        name: str,
        server_slug: str,
        region: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
        *,
        expected_publication_epoch: int | None,
        raid_details: bool = False,
        not_found: bool = False,
    ) -> bool:
        """Allow uncached active evidence only when no later source proof supersedes it.

        Clearing storage alone does not invalidate a still-active provider response.
        Row identity, operation ownership and request-generation checks stay with
        the caller; this read-only guard checks chronological source evidence.
        """
        prefix = self._key_prefix(name, server_slug, region, spec_id, role)
        negative_key = self._not_found_key(name, server_slug, region)
        with self._lock:
            return self._source_response_current_locked(
                prefix, negative_key, metric_preferences, expected_publication_epoch,
                raid_details=raid_details, not_found=not_found,
            )

    def _source_response_current_locked(
        self, prefix: str, negative_key: str, metric_preferences: MetricPreferences,
        expected_publication_epoch: int | None, *, raid_details: bool, not_found: bool,
    ) -> bool:
        if expected_publication_epoch is None:
            return True
        negative = self._data.get(negative_key)
        if (
            expected_publication_epoch < self._character_negative_floor
            or self._character_negative_epochs.get((negative_key, "not_found"), 0) > expected_publication_epoch
            or negative is not None and negative.publication_epoch > expected_publication_epoch
        ):
            return False
        if not_found:
            character_prefix = f"{negative_key.removeprefix('nf:')}:"
            return not (
                expected_publication_epoch < self._character_positive_floor
                or self._character_positive_epochs.get((negative_key, "present"), 0) > expected_publication_epoch
                or any(
                    entry.publication_epoch > expected_publication_epoch
                    for key, entry in self._data.items()
                    if key.startswith((character_prefix, f"rb:{character_prefix}"))
                )
            )
        selected_scopes = (
            set(_raid_difficulty_keys_for_preferences(metric_preferences)) if raid_details
            else {scope for scope in METRIC_SCOPES if getattr(metric_preferences, scope)}
        )
        proofs = self._raid_detail_privacy_epochs if raid_details else self._raid_summary_privacy_epochs
        floor = self._raid_detail_privacy_floor if raid_details else self._raid_summary_privacy_floor
        if selected_scopes and (
            expected_publication_epoch < floor
            or any(proofs.get((prefix, scope), 0) > expected_publication_epoch for scope in selected_scopes)
        ):
            return False
        if raid_details:
            return not any(
                newer_raid_detail_evidence(
                    self._data, identity_prefix=prefix, difficulty=difficulty,
                    expected_publication_epoch=expected_publication_epoch,
                ) for difficulty in selected_scopes
            )
        exact = self._data.get(f"{prefix}:{metric_preferences.cache_key()}")
        return not (
            exact is not None and exact.publication_epoch > expected_publication_epoch
            or newer_rank_scope_evidence(
                self._data, identity_prefix=prefix, metric_preferences=metric_preferences,
                expected_publication_epoch=expected_publication_epoch,
            )
        )

    def current_not_found_publication_epoch(self, name: str, server_slug: str, region: str) -> int | None:
        """Return an exact current negative receipt, including accepted evicted negatives."""
        key = self._not_found_key(name, server_slug, region)
        with self._lock:
            epoch = self._character_negative_epochs.get((key, "not_found"))
            if epoch is None:
                entry = self._data.get(key)
                if (entry is not None and isinstance(entry.ranks, dict)
                        and entry.ranks.get("not_found") is True
                        and _entry_is_fresh_raw(
                            key, entry.fetched_at, now=time.time(), ttl_seconds=self._ttl_seconds,
                            not_found_ttl_seconds=self._not_found_ttl_seconds(),
                        )):
                    epoch = entry.publication_epoch
            if epoch is None or epoch < max(self._character_negative_floor, self._character_positive_floor):
                return None
            if self._character_positive_epochs.get((key, "present"), 0) > epoch:
                return None
            return epoch

    def get_raid_boss_details(
        self,
        name: str,
        server_slug: str,
        region: str,
        spec_id: int = 0,
        role: str = "DAMAGER",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
    ) -> RaidBossDetails | None:
        prefix = self._raid_boss_key_prefix(name, server_slug, region, spec_id, role)
        not_found_key = self._not_found_key(name, server_slug, region)
        selected = _raid_difficulty_keys_for_preferences(metric_preferences)
        for _attempt in range(3):
            snapshot = self._lookup_snapshot(
                prefix=prefix, not_found_key=not_found_key,
                metric_preferences=metric_preferences, raid_details=True,
            )
            negative = snapshot.negative_candidate
            ranks = self._ranks_from_entry(negative) if negative is not None else None
            if ranks is not None and ranks.not_found:
                result = None
            else:
                winners: dict[str, tuple[int, float, RaidBossDetails]] = {}
                for entry in snapshot.candidates:
                    rows = self._raid_boss_details_from_entry(entry, metric_preferences)
                    if rows is None:
                        continue
                    for difficulty in selected:
                        if difficulty not in rows.availability:
                            continue
                        clock = (rows.publication_epochs[difficulty], entry.fetched_at)
                        old = winners.get(difficulty)
                        if old is None or clock > old[:2]:
                            winners[difficulty] = (*clock, rows)
                result = (
                    RaidBossDetails(
                        {difficulty: winner[2].get(difficulty, [])
                         for difficulty, winner in winners.items()
                         if winner[2].availability[difficulty] not in UNUSABLE_AVAILABILITY_STATES},
                        availability={difficulty: winner[2].availability[difficulty]
                                      for difficulty, winner in winners.items()},
                        publication_epochs={difficulty: winner[0] for difficulty, winner in winners.items()},
                    ) if all(difficulty in winners for difficulty in selected) else None
                )
            with self._lock:
                if snapshot.generation != self._generation:
                    return None
                if snapshot.publication_epoch == self._save_epoch:
                    return result
        return None

    def _ranks_from_entry(self, entry: _CacheEntry) -> Optional[CharacterRanks]:
        # Rebuild DungeonPerf list from dicts — asdict flattens dataclass
        # fields recursively, so cached breakdown is list[dict]. Without this
        # rebuild, overlay's `d.name` attribute access would fail on cache hit.
        # Defensive: any corruption (wrong type, unknown CharacterRanks fields)
        # → discard cache entry and return None instead of letting the worker
        # crash on bad data. The fetch path will refill on next request.
        try:
            if not isinstance(entry.ranks, dict):
                return None
            ranks_dict = dict(entry.ranks)
            required_scalar_fields = (
                "raid_normal",
                "raid_heroic",
                "raid_mythic",
                "raid_normal_median",
                "raid_heroic_median",
                "raid_mythic_median",
                "mplus_dps",
                "mplus_hps",
            )
            for fld in required_scalar_fields:
                if fld not in ranks_dict:
                    return None
                ranks_dict[fld] = _safe_cache_percent(ranks_dict.get(fld))
            for fld in (
                "mplus_dps_median",
                "mplus_hps_median",
            ):
                ranks_dict[fld] = _safe_cache_percent(ranks_dict.get(fld))
            for fld in ("mplus_dps_breakdown", "mplus_hps_breakdown"):
                raw = ranks_dict.get(fld) or []
                if not isinstance(raw, list):
                    raw = []
                ranks_dict[fld] = [_dict_to_dungeon_perf(d) for d in raw]
            terminal_scalar_defaults = {
                "not_found": (False, bool),
                "error": ("", str),
                "error_kind": ("", str),
            }
            for fld, (default, expected_type) in terminal_scalar_defaults.items():
                if fld not in ranks_dict:
                    ranks_dict[fld] = default
                elif not isinstance(ranks_dict[fld], expected_type):
                    return None
            ranks_dict["availability"] = normalize_availability(ranks_dict.get("availability"))
            ranks_dict["raid_evidence"] = sanitize_raid_evidence(ranks_dict.get("raid_evidence"))
            return CharacterRanks(**ranks_dict)
        except (TypeError, ValueError):
            return None

    def _raid_boss_details_from_entry(
        self,
        entry: _CacheEntry,
        metric_preferences: MetricPreferences,
    ) -> RaidBossDetails | None:
        if not isinstance(entry.raid_boss_details, dict):
            return None
        availability = normalize_availability(entry.raid_boss_availability, scopes=RAID_DETAIL_SCOPES)
        selected = _raid_difficulty_keys_for_preferences(metric_preferences)
        availability = {key: value for key, value in availability.items() if key in selected}
        if not availability:
            return None
        rows = _sanitize_raid_boss_detail_rows(entry.raid_boss_details, metric_preferences)
        return RaidBossDetails(
            {key: value for key, value in rows.items()
             if key in availability and availability[key] not in UNUSABLE_AVAILABILITY_STATES},
            availability=availability,
            publication_epochs={key: raid_detail_scope_epoch(entry, key) for key in availability},
        )

    def _record_raid_privacy_locked(
        self,
        identity_prefix: str,
        difficulties: set[str],
        expected_publication_epoch: int | None,
    ) -> None:
        if not difficulties:
            return
        if expected_publication_epoch is not None:
            difficulties = {
                difficulty for difficulty in difficulties
                if expected_publication_epoch >= self._raid_detail_privacy_floor
                and self._raid_detail_privacy_epochs.get((identity_prefix, difficulty), 0)
                <= expected_publication_epoch
                and not newer_public_raid_detail_evidence(
                    self._data, identity_prefix=identity_prefix, difficulties={difficulty},
                    expected_publication_epoch=expected_publication_epoch,
                )
            }
        retract_private_raid_details(
            self._data, identity_prefix=identity_prefix, difficulties=difficulties,
            publication_epoch=self._save_epoch + 1,
            expected_publication_epoch=expected_publication_epoch,
        )
        for difficulty in difficulties:
            preferences = MetricPreferences(
                mplus=False, raid_normal=difficulty == "N", raid_heroic=difficulty == "H",
                raid_mythic=difficulty == "M",
            )
            # Keep the fresh privacy proof independently of older other-scope
            # rows. Its timestamp remains meaningful after session clocks reset.
            self._data[f"rb:{identity_prefix}:{preferences.cache_key()}"] = _CacheEntry(
                fetched_at=time.time(), raid_boss_details={},
                raid_boss_availability={difficulty: "restricted"},
                publication_epoch=self._save_epoch + 1,
                raid_boss_publication_epochs={difficulty: self._save_epoch + 1},
            )
        _cap_entries_data(self._data, self.MAX_ENTRIES)
        self._raid_detail_privacy_floor = record_publication_proofs(
            self._raid_detail_privacy_epochs, identity=identity_prefix, scopes=difficulties,
            publication_epoch=self._save_epoch + 1, max_entries=self.MAX_ENTRIES * len(RAID_DETAIL_SCOPES),
            retired_floor=self._raid_detail_privacy_floor,
        )

    def put(
        self,
        name: str,
        server_slug: str,
        region: str,
        spec_id: int,
        ranks: CharacterRanks,
        role: str = "DAMAGER",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
        *,
        expected_generation: int | None = None,
        expected_operation: FetchOperation | None = None,
        expected_publication_epoch: int | None = None,
        publication_receipt: list[int] | None = None,
    ) -> bool:
        if self._close_requested.is_set():
            return False
        ranks = _project_ranks_to_metric_preferences(ranks, metric_preferences)
        key = self._key(name, server_slug, region, spec_id, role, metric_preferences)
        not_found_key = self._not_found_key(name, server_slug, region)
        with self._lock:
            if self._closing or self._close_requested.is_set():
                return False
            if expected_operation is not None and not expected_operation.is_active():
                return False
            if (
                expected_generation is not None
                and expected_generation != self._generation
            ):
                return False
            source_prefix = self._key_prefix(name, server_slug, region, spec_id, role)
            if not self._source_response_current_locked(
                source_prefix, not_found_key, metric_preferences, expected_publication_epoch,
                raid_details=False, not_found=ranks.not_found,
            ):
                return False
            if ranks.not_found:
                identity_prefix = f"{region}:{server_slug}:{name.lower()}:"
                raid_boss_identity_prefix = f"rb:{identity_prefix}"
                cache_put(
                    self._data,
                    key=key,
                    not_found_key=not_found_key,
                    entry=_CacheEntry(
                        fetched_at=time.time(), ranks=asdict(ranks),
                        publication_epoch=self._save_epoch + 1,
                    ),
                    not_found=True,
                    sweep_prefixes=(identity_prefix, raid_boss_identity_prefix),
                    max_entries=self.MAX_ENTRIES,
                )
                self._character_negative_floor = record_publication_proofs(
                    self._character_negative_epochs, identity=not_found_key, scopes={"not_found"},
                    publication_epoch=self._save_epoch + 1, max_entries=self.MAX_ENTRIES,
                    retired_floor=self._character_negative_floor,
                )
            else:
                cache_put(
                    self._data,
                    key=key,
                    not_found_key=not_found_key,
                    entry=_CacheEntry(
                        fetched_at=time.time(), ranks=asdict(ranks),
                        publication_epoch=self._save_epoch + 1,
                    ),
                    max_entries=self.MAX_ENTRIES,
                )
                self._raid_summary_privacy_floor = record_publication_proofs(
                    self._raid_summary_privacy_epochs, identity=source_prefix,
                    scopes={scope for scope in METRIC_SCOPES if getattr(metric_preferences, scope)},
                    publication_epoch=self._save_epoch + 1, max_entries=self.MAX_ENTRIES * len(METRIC_SCOPES),
                    retired_floor=self._raid_summary_privacy_floor,
                )
                self._character_positive_floor = record_publication_proofs(
                    self._character_positive_epochs, identity=not_found_key, scopes={"present"},
                    publication_epoch=self._save_epoch + 1, max_entries=self.MAX_ENTRIES,
                    retired_floor=self._character_positive_floor,
                )
                private_scopes = {scope for scope in METRIC_SCOPES if ranks.availability.get(scope) == "restricted"}
                if private_scopes:
                    identity_prefix = self._key_prefix(name, server_slug, region, spec_id, role)
                    retract_private_rank_summaries(
                        self._data,
                        identity_prefix=identity_prefix,
                        scopes=private_scopes,
                        expected_publication_epoch=expected_publication_epoch,
                    )
                    self._record_raid_privacy_locked(
                        identity_prefix,
                        {difficulty for difficulty, scope in
                         (("N", "raid_normal"), ("H", "raid_heroic"), ("M", "raid_mythic"))
                         if scope in private_scopes}, expected_publication_epoch,
                    )
            self._save_epoch += 1
            # Persistence may overlap later publications; capture this response's
            # accepted clock while the publication lock still owns it.
            if publication_receipt is not None:
                publication_receipt.append(self._save_epoch)
            flush_now = self._schedule_save_locked()
        if flush_now:
            self.flush()
        return True

    def put_raid_boss_details(
        self,
        name: str,
        server_slug: str,
        region: str,
        spec_id: int,
        rows: dict[str, list[dict[str, object]]],
        role: str = "DAMAGER",
        metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
        *,
        expected_generation: int | None = None,
        expected_operation: FetchOperation | None = None,
        expected_publication_epoch: int | None = None,
        publication_receipts: dict[str, int] | None = None,
    ) -> bool:
        if self._close_requested.is_set():
            return False
        if isinstance(rows, RaidBossDetails) and rows.not_found:
            negative_receipt: list[int] | None = [] if publication_receipts is not None else None
            accepted = self.put(
                name, server_slug, region, spec_id, CharacterRanks.empty(not_found=True),
                role, metric_preferences, expected_generation=expected_generation,
                expected_operation=expected_operation, expected_publication_epoch=expected_publication_epoch,
                publication_receipt=negative_receipt,
            )
            if accepted and publication_receipts is not None and negative_receipt:
                publication_receipts["not_found"] = negative_receipt[0]
            return accepted
        key = self._raid_boss_key(
            name,
            server_slug,
            region,
            spec_id,
            role,
            metric_preferences,
        )
        sanitized = _sanitize_raid_boss_detail_rows(rows, metric_preferences)
        availability = (
            dict(rows.availability) if isinstance(rows, RaidBossDetails)
            else {key: "available" for key in _raid_difficulty_keys_for_preferences(metric_preferences)}
        )
        sanitized = {
            key: value for key, value in sanitized.items()
            if availability.get(key) not in UNUSABLE_AVAILABILITY_STATES
        }
        private_difficulties = {key for key in RAID_DETAIL_SCOPES if availability.get(key) == "restricted"}
        with self._lock:
            if self._closing or self._close_requested.is_set():
                return False
            if expected_operation is not None and not expected_operation.is_active():
                return False
            if (
                expected_generation is not None
                and expected_generation != self._generation
            ):
                return False
            not_found_key = self._not_found_key(name, server_slug, region)
            identity_prefix = self._key_prefix(name, server_slug, region, spec_id, role)
            eligible = set(_raid_difficulty_keys_for_preferences(metric_preferences)).intersection(availability)
            if expected_publication_epoch is not None:
                eligible = {
                    difficulty for difficulty in eligible
                    if self._source_response_current_locked(
                        identity_prefix, not_found_key,
                        MetricPreferences(mplus=False, raid_normal=difficulty == "N",
                                          raid_heroic=difficulty == "H", raid_mythic=difficulty == "M"),
                        expected_publication_epoch, raid_details=True, not_found=False,
                    )
                }
            if not eligible:
                return False
            availability = {key: value for key, value in availability.items() if key in eligible}
            sanitized = {key: value for key, value in sanitized.items() if key in eligible}
            private_difficulties.intersection_update(eligible)
            self._data.pop(not_found_key, None)
            self._data[key] = _CacheEntry(
                fetched_at=time.time(),
                raid_boss_details=sanitized,
                raid_boss_availability=availability,
                publication_epoch=self._save_epoch + 1,
                raid_boss_publication_epochs={difficulty: self._save_epoch + 1 for difficulty in eligible},
            )
            self._record_raid_privacy_locked(
                self._key_prefix(name, server_slug, region, spec_id, role),
                private_difficulties, expected_publication_epoch,
            )
            self._raid_detail_privacy_floor = record_publication_proofs(
                self._raid_detail_privacy_epochs, identity=identity_prefix, scopes=eligible,
                publication_epoch=self._save_epoch + 1, max_entries=self.MAX_ENTRIES * len(RAID_DETAIL_SCOPES),
                retired_floor=self._raid_detail_privacy_floor,
            )
            self._character_positive_floor = record_publication_proofs(
                self._character_positive_epochs, identity=not_found_key, scopes={"present"},
                publication_epoch=self._save_epoch + 1, max_entries=self.MAX_ENTRIES,
                retired_floor=self._character_positive_floor,
            )
            _cap_entries_data(self._data, self.MAX_ENTRIES)
            self._save_epoch += 1
            if publication_receipts is not None:
                publication_receipts.update({difficulty: self._save_epoch for difficulty in eligible})
            flush_now = self._schedule_save_locked()
        if flush_now:
            self.flush()
        return True
