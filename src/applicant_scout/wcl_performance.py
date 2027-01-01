"""WCL numeric validation, dungeon performance and M+ aggregation without I/O."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional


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


def nonnegative_int(value: object) -> int:
    """Parse bounded evidence counts and identifiers, using zero for missing data."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value >= 0 and value.bit_length() <= 63 else 0
    if isinstance(value, str) and len(value) <= 19 and value.isdecimal():
        try:
            parsed = int(value)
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
        key_level=nonnegative_int(d.get("key_level")),
        parse_percent=_safe_cache_percent(d.get("parse_percent")),
        median_percent=_safe_cache_percent(d.get("median_percent")),
        run_count=nonnegative_int(d.get("run_count")),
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

    name = d.get("name")
    return DungeonPerf(
        name=name if isinstance(name, str) and name else "?",
        parse_percent=_safe_cache_percent(d.get("parse_percent")),
        median_percent=_safe_cache_percent(d.get("median_percent")),
        key_level=nonnegative_int(d.get("key_level")),
        run_count=nonnegative_int(d.get("run_count")),
        brackets=brackets,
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
    spec_norm = _spec_norm(spec_name)
    if not spec_norm:
        return None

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
        if not isinstance(bd, int) or nonnegative_int(bd) <= 0:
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
        if nonnegative_int(dungeon.run_count) < 2 or median is None:
            return best_avg, None
        medians.append(median)
    median_avg = sum(medians) / len(medians) if medians else None

    return best_avg, median_avg
