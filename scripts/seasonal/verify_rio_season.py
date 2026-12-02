"""Verify the shipped keystone pool against Raider.IO's active Midnight season."""

# ruff: noqa: E402 - executable scripts bootstrap the repository import roots

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

import httpx

from applicant_scout.constants import (
    MPLUS_CHALLENGE_MAP_ID_TO_DUNGEON_NAME,
    MPLUS_RAIDERIO_DUNGEON_ORDER,
    SEASON_NAME,
)
from scripts.seasonal._shared import SeasonalScriptError


RAIDERIO_URL = "https://raider.io/api/v1/mythic-plus/static-data"
MIDNIGHT_EXPANSION_ID = 11
MAIN_SEASON_SLUG = re.compile(r"season-mn-([1-9][0-9]*)")
SCHEDULE_REGION = "eu"


def _schedule_time(season: dict, field: str) -> datetime:
    schedule = season.get(field)
    value = schedule.get(SCHEDULE_REGION) if isinstance(schedule, dict) else None
    try:
        if isinstance(value, str):
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is not None:
                return timestamp
    except ValueError:
        pass
    raise SeasonalScriptError(f"Raider.IO season {season['slug']} has no valid {field} time for EU")


def verify_active_season(payload: object, *, now: datetime) -> str:
    seasons = payload.get("seasons") if isinstance(payload, dict) else None
    if not isinstance(seasons, list):
        raise SeasonalScriptError("Raider.IO did not return a seasons list")

    active = []
    for season in seasons:
        if not isinstance(season, dict) or not isinstance(season.get("slug"), str):
            raise SeasonalScriptError("Raider.IO returned an invalid season entry")
        # Event seasons can overlap the regular ladder. They do not replace it.
        match = MAIN_SEASON_SLUG.fullmatch(season["slug"])
        if match and _schedule_time(season, "starts") <= now < _schedule_time(season, "ends"):
            active.append((int(match.group(1)), season))
    if not active:
        raise SeasonalScriptError("Raider.IO has no active Midnight ladder for EU")
    # A provider may leave a placeholder end date on an older season.
    number, season = max(active, key=lambda item: item[0])
    if sum(other == number for other, _row in active) != 1:
        raise SeasonalScriptError(f"Raider.IO returned duplicate active season {season['slug']}")
    expected_name = f"Midnight Season {number}"
    if SEASON_NAME != expected_name:
        raise SeasonalScriptError(f"Raider.IO active season is {expected_name}; shipping {SEASON_NAME}")

    dungeons = season.get("dungeons")
    if not isinstance(dungeons, list):
        raise SeasonalScriptError("Raider.IO active season has no dungeon list")
    names_by_map: dict[int, str] = {}
    names_by_provider_id: dict[int, str] = {}
    for row in dungeons:
        if not isinstance(row, dict):
            raise SeasonalScriptError("Raider.IO returned an invalid dungeon row")
        provider_id, map_id, name = row.get("id"), row.get("challenge_mode_id"), row.get("name")
        if (
            type(provider_id) is not int or provider_id <= 0 or provider_id in names_by_provider_id
            or type(map_id) is not int or map_id <= 0 or map_id in names_by_map
            or not isinstance(name, str) or not name.strip()
        ):
            raise SeasonalScriptError("Raider.IO returned an invalid or duplicate dungeon identity")
        names_by_map[map_id] = name
        names_by_provider_id[provider_id] = name
    if names_by_map != MPLUS_CHALLENGE_MAP_ID_TO_DUNGEON_NAME:
        raise SeasonalScriptError(
            f"Raider.IO's active challenge maps differ from the shipped mapping: {names_by_map}"
        )
    packed_order = tuple(names_by_provider_id[key] for key in sorted(names_by_provider_id))
    if packed_order != MPLUS_RAIDERIO_DUNGEON_ORDER:
        raise SeasonalScriptError(f"Raider.IO's packed dungeon order changed: {packed_order}")
    return season["slug"]


def main() -> int:
    try:
        response = httpx.get(
            RAIDERIO_URL, params={"expansion_id": MIDNIGHT_EXPANSION_ID}, timeout=15.0,
        )
        response.raise_for_status()
        slug = verify_active_season(response.json(), now=datetime.now(timezone.utc))
    except (httpx.HTTPError, ValueError, SeasonalScriptError) as exc:
        print(f"Seasonal Raider.IO verification failed: {exc}", file=sys.stderr)
        return 1
    print(f"Raider.IO EU schedule, challenge maps and packed order match {slug}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
