from __future__ import annotations

from datetime import datetime
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from applicant_scout.constants import (
    CURRENT_MPLUS_ZONE_ID,
    CURRENT_RAID_ENCOUNTERS,
    CURRENT_RAID_ENCOUNTER_ZONE_IDS,
    CURRENT_RAID_ZONE_ID,
    MPLUS_CHALLENGE_MAP_ID_TO_DUNGEON_NAME,
    MPLUS_ENCOUNTERS,
    MPLUS_RAIDERIO_DUNGEON_ORDER,
)
from scripts.seasonal import (
    _shared as seasonal_shared,
    get_mplus_activity_ids,
    get_mplus_challenge_map_ids,
    verify_rio_season,
    verify_wcl_season,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


def _rio_season(slug: str, start: str, end: str) -> dict[str, Any]:
    map_by_name = {name: key for key, name in MPLUS_CHALLENGE_MAP_ID_TO_DUNGEON_NAME.items()}
    return {
        "slug": slug,
        "starts": {"eu": start},
        "ends": {"eu": end},
        "dungeons": [
            {"id": provider_id, "challenge_mode_id": map_by_name[name], "name": name}
            for provider_id, name in enumerate(MPLUS_RAIDERIO_DUNGEON_ORDER, start=1)
        ],
    }


def test_rio_season_changes_only_when_new_ladder_opens():
    current = _rio_season("season-mn-2", "2026-08-19T04:00:00Z", "2030-01-01T00:00:00Z")
    future = _rio_season("season-mn-3", "2027-01-13T04:00:00Z", "2030-01-01T00:00:00Z")
    event = {"slug": "season-mn-2-break-the-meta"}
    payload = {"seasons": [event, future, current]}

    before_open = datetime.fromisoformat("2027-01-13T03:59:59Z")
    assert verify_rio_season.verify_active_season(payload, now=before_open) == "season-mn-2"

    opening = datetime.fromisoformat("2027-01-13T04:00:00Z")
    with pytest.raises(seasonal_shared.SeasonalScriptError, match="active season is Midnight Season 3"):
        verify_rio_season.verify_active_season(payload, now=opening)


@pytest.mark.parametrize("difference", ["new_map", "reordered_provider_ids", "duplicate_provider_id"])
def test_rio_season_rejects_live_dungeon_drift(difference):
    season = _rio_season("season-mn-2", "2026-08-19T04:00:00Z", "2030-01-01T00:00:00Z")
    first, second = season["dungeons"][:2]
    if difference == "new_map":
        first["challenge_mode_id"] = 99999
        message = "active challenge maps differ"
    elif difference == "reordered_provider_ids":
        first["id"], second["id"] = second["id"], first["id"]
        message = "packed dungeon order changed"
    else:
        second["id"] = first["id"]
        message = "duplicate dungeon identity"
    with pytest.raises(seasonal_shared.SeasonalScriptError, match=message):
        verify_rio_season.verify_active_season(
            {"seasons": [season]}, now=datetime.fromisoformat("2026-12-02T12:00:00Z"),
        )


@pytest.mark.parametrize(
    "script_name",
    (
        "get_mplus_activity_ids.py",
        "get_mplus_challenge_map_ids.py",
        "verify_wcl_season.py",
    ),
)
def test_seasonal_cli_direct_execution_bootstraps_repo_imports(
    script_name: str,
    tmp_path: Path,
):
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "seasonal" / script_name),
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_format_mplus_tuples_outputs_copyable_constants():
    zone = verify_wcl_season.ZoneSnapshot(
        55,
        "Midnight Season 2",
        ((12993, "Altar of Fangs"), (61762, "Kings' Rest")),
    )

    text = verify_wcl_season.format_mplus_tuples(zone)

    assert "# WCL zone 55: Midnight Season 2" in text
    assert '("af", 12993, "Altar of Fangs"),' in text
    assert '("kr", 61762, "Kings\' Rest"),' in text


def test_format_mplus_tuples_escapes_double_quotes():
    zone = verify_wcl_season.ZoneSnapshot(47, "Test", ((1, 'Vault "Prime"'),))

    text = verify_wcl_season.format_mplus_tuples(zone)

    assert '("vp", 1, "Vault \\"Prime\\""),' in text


def _activity_csv(*rows: str) -> str:
    header = (
        "ID,FullName_lang,ShortName_lang,GroupFinderCategoryID,"
        "GroupFinderActivityGrpID,MapID,DifficultyID,ExpansionID,"
        "MaxPlayers,MapChallengeModeID"
    )
    return "\n".join((header, *rows))


def _challenge_map_csv(*rows: str) -> str:
    header = "Name_lang,ID,MapID"
    return "\n".join((header, *rows))


def _season_tracked_map_csv(*rows: str) -> str:
    header = "ID,MapChallengeModeID,DisplaySeasonID"
    return "\n".join((header, *rows))


@pytest.mark.parametrize("fetcher", ("activity", "challenge-map"))
@pytest.mark.parametrize(
    ("outcome", "error_match"),
    (
        ("connection", "request failed"),
        ("status", "HTTP 503"),
        ("marker", "does not look like"),
    ),
)
def test_wago_csv_fetchers_translate_transport_and_validation_failures(
    monkeypatch: pytest.MonkeyPatch,
    fetcher: str,
    outcome: str,
    error_match: str,
):
    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url: str):
            if outcome == "connection":
                raise httpx.ConnectError(
                    "network unavailable",
                    request=httpx.Request("GET", url),
                )
            if outcome == "status":
                return SimpleNamespace(status_code=503, text="temporarily unavailable")
            return SimpleNamespace(status_code=200, text="not csv data")

    def fake_client(*, timeout: float):
        assert timeout == 15.0
        return FakeClient()

    monkeypatch.setattr(seasonal_shared.httpx, "Client", fake_client)

    with pytest.raises(seasonal_shared.SeasonalScriptError, match=error_match):
        if fetcher == "activity":
            get_mplus_activity_ids.fetch_wago_activity_csv("https://wago.invalid/a")
        else:
            get_mplus_challenge_map_ids.fetch_wago_csv(
                "https://wago.invalid/c",
                "MapChallengeMode",
                get_mplus_challenge_map_ids.REQUIRED_CHALLENGE_COLUMNS,
            )


def test_activity_fetch_accepts_localized_columns_before_id(monkeypatch: pytest.MonkeyPatch):
    body = (
        "FullName_lang,ShortName_lang,ID,GroupFinderCategoryID,"
        "GroupFinderActivityGrpID,DifficultyID\n"
        "Magisters' Terrace (Mythic Keystone),Mythic+,1760,2,399,8\n"
    )
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, text=body),
    ))
    monkeypatch.setattr(seasonal_shared.httpx, "Client", lambda **_kwargs: client)

    fetched = get_mplus_activity_ids.fetch_wago_activity_csv()

    assert get_mplus_activity_ids.extract_mplus_activity_mapping(
        fetched, ["Magisters' Terrace"],
    ) == {1760: "Magisters' Terrace"}


@pytest.mark.parametrize(
    ("body", "error"),
    [("\ufeffID,Name\n1,Sample\n", None), ("ID,Name,ID\n1,Sample,2\n", "duplicate.*ID")],
)
def test_wago_csv_header_handles_bom_and_duplicate_required_columns(monkeypatch, body, error):
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, text=body),
    ))
    monkeypatch.setattr(seasonal_shared.httpx, "Client", lambda **_kwargs: client)
    arguments = ("https://wago.invalid/table", "Table", frozenset({"ID", "Name"}))
    if error is None:
        assert seasonal_shared.fetch_wago_csv(*arguments) == "ID,Name\n1,Sample\n"
    else:
        with pytest.raises(seasonal_shared.SeasonalScriptError, match=error):
            seasonal_shared.fetch_wago_csv(*arguments)


def test_extract_mplus_activity_mapping_selects_current_group_with_keystone_row():
    csv_text = _activity_csv(
        '99,Magisters\' Terrace (Heroic),Heroic,2,20,585,2,1,5,0',
        '100,Magisters\' Terrace (Mythic),Mythic,2,20,585,23,1,5,0',
        '1757,Magisters\' Terrace (Normal),Normal,2,399,2811,1,11,5,0',
        '1758,Magisters\' Terrace (Heroic),Heroic,2,399,2811,2,11,5,0',
        '1759,Magisters\' Terrace (Mythic),Mythic,2,399,2811,23,11,5,0',
        '1760,Magisters\' Terrace (Mythic Keystone),Mythic+,2,399,2811,8,11,5,0',
    )

    mapping = get_mplus_activity_ids.extract_mplus_activity_mapping(
        csv_text, ["Magisters' Terrace"]
    )

    assert mapping == {
        1757: "Magisters' Terrace",
        1758: "Magisters' Terrace",
        1759: "Magisters' Terrace",
        1760: "Magisters' Terrace",
    }


def test_extract_mplus_activity_mapping_keeps_duplicate_same_name_groups():
    csv_text = _activity_csv(
        "484,Seat of the Triumvirate (Heroic),Heroic,2,133,1753,2,6,5,0",
        "485,Seat of the Triumvirate (Mythic),Mythic,2,133,1753,23,6,5,0",
        "486,Seat of the Triumvirate (Mythic Keystone),Mythic+,2,133,1753,8,6,5,0",
        "1622,Seat of the Triumvirate (Heroic),Heroic,2,133,1753,2,6,5,0",
        "1644,Seat of the Triumvirate (Mythic),Mythic,2,133,1753,23,6,5,0",
    )

    mapping = get_mplus_activity_ids.extract_mplus_activity_mapping(
        csv_text, ["Seat of the Triumvirate"]
    )

    assert mapping == {
        484: "Seat of the Triumvirate",
        485: "Seat of the Triumvirate",
        486: "Seat of the Triumvirate",
        1622: "Seat of the Triumvirate",
        1644: "Seat of the Triumvirate",
    }


def test_extract_mplus_activity_mapping_rejects_missing_columns():
    csv_text = "ID,FullName_lang\n1,Skyreach (Mythic Keystone)"

    with pytest.raises(get_mplus_activity_ids.SeasonalScriptError, match="columns"):
        get_mplus_activity_ids.extract_mplus_activity_mapping(csv_text, ["Skyreach"])


def test_extract_mplus_activity_mapping_rejects_bad_numeric_fields():
    csv_text = _activity_csv(
        "bad,Skyreach (Mythic Keystone),Mythic+,2,9,1209,8,5,5,0"
    )

    with pytest.raises(get_mplus_activity_ids.SeasonalScriptError, match="ID"):
        get_mplus_activity_ids.extract_mplus_activity_mapping(csv_text, ["Skyreach"])


def test_extract_mplus_activity_mapping_rejects_missing_keystone_group():
    csv_text = _activity_csv(
        "24,Skyreach (Normal),Normal,2,9,1209,1,5,5,0",
        "32,Skyreach (Heroic),Heroic,2,9,1209,2,5,5,0",
    )

    with pytest.raises(get_mplus_activity_ids.SeasonalScriptError, match="Skyreach"):
        get_mplus_activity_ids.extract_mplus_activity_mapping(csv_text, ["Skyreach"])


def test_extract_mplus_activity_mapping_rejects_conflicting_duplicate_ids():
    csv_text = _activity_csv(
        "182,Skyreach (Mythic Keystone),Mythic+,2,9,1209,8,5,5,0",
        "182,Pit of Saron (Mythic Keystone),Mythic+,2,52,658,8,2,5,0",
    )

    with pytest.raises(get_mplus_activity_ids.SeasonalScriptError, match="Duplicate"):
        get_mplus_activity_ids.extract_mplus_activity_mapping(
            csv_text, ["Skyreach", "Pit of Saron"]
        )


def test_format_activity_mapping_outputs_copyable_constants():
    text = get_mplus_activity_ids.format_activity_mapping(
        {182: "Skyreach", 404: "Skyreach", 1770: "Pit of Saron"}
    )

    assert "MPLUS_ACTIVITY_ID_TO_DUNGEON_NAME" in text
    assert '182: "Skyreach",' in text
    assert '404: "Skyreach",' in text
    assert '1770: "Pit of Saron",' in text


def test_extract_mplus_challenge_map_mapping_ignores_scheduled_future_season():
    challenge_csv = _challenge_map_csv(
        "Skyreach,161,1209",
        "Pit of Saron,556,658",
        "Old Dungeon,999,1",
    )
    tracked_csv = _season_tracked_map_csv(
        "1,999,33",
        "2,161,34",
        "3,556,34",
        "4,999,35",
    )

    mapping = get_mplus_challenge_map_ids.extract_mplus_challenge_map_mapping(
        challenge_csv, tracked_csv, ["Skyreach", "Pit of Saron"]
    )

    assert mapping == {
        161: "Skyreach",
        556: "Pit of Saron",
    }


def test_extract_mplus_challenge_map_mapping_rejects_missing_columns():
    challenge_csv = "ID,Name_lang\n161,Skyreach"
    tracked_csv = _season_tracked_map_csv("1,161,34")

    with pytest.raises(
        get_mplus_challenge_map_ids.SeasonalScriptError, match="columns"
    ):
        get_mplus_challenge_map_ids.extract_mplus_challenge_map_mapping(
            challenge_csv, tracked_csv, ["Skyreach"]
        )


def test_extract_mplus_challenge_map_mapping_rejects_missing_current_dungeon():
    challenge_csv = _challenge_map_csv("Skyreach,161,1209")
    tracked_csv = _season_tracked_map_csv("1,161,34")

    with pytest.raises(
        get_mplus_challenge_map_ids.SeasonalScriptError, match="Pit of Saron"
    ):
        get_mplus_challenge_map_ids.extract_mplus_challenge_map_mapping(
            challenge_csv, tracked_csv, ["Skyreach", "Pit of Saron"]
        )


def test_extract_mplus_challenge_map_mapping_rejects_unknown_tracked_dungeon():
    challenge_csv = _challenge_map_csv(
        "Skyreach,161,1209",
        "Old Dungeon,999,1",
    )
    tracked_csv = _season_tracked_map_csv(
        "1,161,34",
        "2,999,34",
    )

    with pytest.raises(
        get_mplus_challenge_map_ids.SeasonalScriptError, match="Old Dungeon"
    ):
        get_mplus_challenge_map_ids.extract_mplus_challenge_map_mapping(
            challenge_csv, tracked_csv, ["Skyreach"]
        )


def test_format_challenge_map_mapping_outputs_copyable_constants():
    text = get_mplus_challenge_map_ids.format_challenge_map_mapping(
        {161: "Skyreach", 556: "Pit of Saron"}
    )

    assert "MPLUS_CHALLENGE_MAP_ID_TO_DUNGEON_NAME" in text
    assert '161: "Skyreach",' in text
    assert '556: "Pit of Saron",' in text


def _wcl_zone(
    zone_id: int,
    encounters: list[tuple[int, str]],
) -> dict[str, object]:
    return {
        "id": zone_id,
        "name": f"Test zone {zone_id}",
        "encounters": [
            {"id": encounter_id, "name": name}
            for encounter_id, name in encounters
        ],
    }


def _valid_wcl_season_payload() -> dict[str, Any]:
    # This deliberate season-shaped fixture must be updated when WCL moves the
    # shipped boss-detail encounters to different zones.
    assert CURRENT_RAID_ENCOUNTER_ZONE_IDS == (CURRENT_RAID_ZONE_ID,)
    raid_rows = [
        (encounter_id, name)
        for _alias, encounter_id, name in CURRENT_RAID_ENCOUNTERS
    ]
    assert raid_rows[-1] == (3513, "Kith'ix")
    return {
        "data": {
            "rateLimitData": {
                "limitPerHour": 3600.0,
                "pointsSpentThisHour": 25.5,
                "pointsResetIn": 1200,
            },
            "worldData": {
                f"zone_{CURRENT_MPLUS_ZONE_ID}": _wcl_zone(
                    CURRENT_MPLUS_ZONE_ID,
                    [
                        (encounter_id, name)
                        for _alias, encounter_id, name in MPLUS_ENCOUNTERS
                    ],
                ),
                f"zone_{CURRENT_RAID_ZONE_ID}": _wcl_zone(
                    CURRENT_RAID_ZONE_ID,
                    raid_rows,
                ),
            },
        }
    }


@pytest.mark.parametrize("zone_ids", [(), (47, 47), (True,), (0,), ("47",)])
def test_wcl_season_query_rejects_unsafe_zone_ids(zone_ids):
    with pytest.raises(verify_wcl_season.SeasonalWCLVerificationError):
        verify_wcl_season.build_query(zone_ids)


def test_wcl_season_query_requests_quota_and_each_zone_once():
    zone_ids = verify_wcl_season.seasonal_zone_ids()

    query = verify_wcl_season.build_query(zone_ids)

    assert "rateLimitData" in query
    assert "pointsSpentThisHour" in query
    for zone_id in zone_ids:
        assert query.count(f"zone_{zone_id}: zone(id: {zone_id})") == 1


def test_wcl_season_payload_matches_current_constants_with_live_kithix():
    zone_ids = verify_wcl_season.seasonal_zone_ids()

    zones, quota = verify_wcl_season.extract_payload(
        _valid_wcl_season_payload(), zone_ids
    )
    verify_wcl_season.validate_current_constants(zones)
    verify_wcl_season.require_quota_floor(quota, 50.0)

    assert quota.remaining_points == pytest.approx(3574.5)


def test_wcl_season_payload_rejects_renamed_kithix_encounter():
    payload = _valid_wcl_season_payload()
    encounters = payload["data"]["worldData"][f"zone_{CURRENT_RAID_ZONE_ID}"]["encounters"]
    encounters[-1]["name"] = "Kithix"

    zones, _quota = verify_wcl_season.extract_payload(
        payload, verify_wcl_season.seasonal_zone_ids()
    )
    with pytest.raises(
        verify_wcl_season.SeasonalWCLVerificationError,
        match="Raid encounter constants are stale",
    ):
        verify_wcl_season.validate_current_constants(zones)


def test_wcl_season_payload_rejects_unrecognized_raid_encounter():
    payload = _valid_wcl_season_payload()
    encounters = payload["data"]["worldData"][f"zone_{CURRENT_RAID_ZONE_ID}"]["encounters"]
    encounters.append({"id": 99999, "name": "Unannounced Boss"})

    zones, _quota = verify_wcl_season.extract_payload(
        payload, verify_wcl_season.seasonal_zone_ids()
    )
    with pytest.raises(
        verify_wcl_season.SeasonalWCLVerificationError,
        match="Raid encounter constants are stale",
    ):
        verify_wcl_season.validate_current_constants(zones)


def test_wcl_season_payload_rejects_missing_current_raid_encounter():
    payload = _valid_wcl_season_payload()
    encounters = payload["data"]["worldData"][f"zone_{CURRENT_RAID_ZONE_ID}"]["encounters"]
    encounters.pop(0)

    zones, _quota = verify_wcl_season.extract_payload(
        payload, verify_wcl_season.seasonal_zone_ids()
    )
    with pytest.raises(
        verify_wcl_season.SeasonalWCLVerificationError,
        match="Raid encounter constants are stale",
    ):
        verify_wcl_season.validate_current_constants(zones)


def test_wcl_season_payload_rejects_stale_encounter_name():
    payload = _valid_wcl_season_payload()
    world_data = payload["data"]["worldData"]
    world_data[f"zone_{CURRENT_MPLUS_ZONE_ID}"]["encounters"][0]["name"] = "Stale"

    zones, _quota = verify_wcl_season.extract_payload(
        payload, verify_wcl_season.seasonal_zone_ids()
    )
    with pytest.raises(
        verify_wcl_season.SeasonalWCLVerificationError,
        match="M\\+ encounter constants are stale",
    ):
        verify_wcl_season.validate_current_constants(zones)


def test_wcl_season_payload_rejects_duplicate_encounter_ids():
    payload = _valid_wcl_season_payload()
    world_data = payload["data"]["worldData"]
    encounters = world_data[f"zone_{CURRENT_MPLUS_ZONE_ID}"]["encounters"]
    encounters.append({"id": encounters[0]["id"], "name": "Other name"})

    with pytest.raises(
        verify_wcl_season.SeasonalWCLVerificationError,
        match="duplicate encounter IDs",
    ):
        verify_wcl_season.extract_payload(
            payload, verify_wcl_season.seasonal_zone_ids()
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("limitPerHour", float("nan")),
        ("pointsSpentThisHour", True),
        ("pointsResetIn", 1.5),
    ],
)
def test_wcl_season_payload_rejects_invalid_quota(field, value):
    payload = _valid_wcl_season_payload()
    payload["data"]["rateLimitData"][field] = value

    with pytest.raises(verify_wcl_season.SeasonalWCLVerificationError):
        verify_wcl_season.extract_payload(
            payload, verify_wcl_season.seasonal_zone_ids()
        )


def test_wcl_season_quota_floor_fails_closed():
    quota = verify_wcl_season.QuotaSnapshot(100.0, 60.1, 300)

    with pytest.raises(
        verify_wcl_season.SeasonalWCLVerificationError,
        match="below required floor",
    ):
        verify_wcl_season.require_quota_floor(quota, 40.0)


def test_wcl_season_main_refuses_before_loading_config(monkeypatch):
    def unexpected_load():
        pytest.fail("load_config must not run without explicit quota confirmation")

    monkeypatch.setattr(verify_wcl_season, "load_config", unexpected_load)

    with pytest.raises(
        verify_wcl_season.SeasonalWCLVerificationError,
        match="Refusing live WCL query",
    ):
        verify_wcl_season.main([])


def test_wcl_season_main_executes_one_confirmed_query(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        verify_wcl_season,
        "load_config",
        lambda: SimpleNamespace(
            wcl_client_id="client",
            wcl_client_secret="secret",
            cache_dir=tmp_path,
        ),
    )

    class FakeAuth:
        def __init__(self, client_id, client_secret, cache_dir):
            assert (client_id, client_secret, cache_dir) == (
                "client",
                "secret",
                tmp_path,
            )

        def get_token(self):
            return "token"

    calls: list[tuple[str, str]] = []

    def fake_fetch(token, query):
        calls.append((token, query))
        return _valid_wcl_season_payload()

    monkeypatch.setattr(verify_wcl_season, "WCLAuth", FakeAuth)
    monkeypatch.setattr(verify_wcl_season, "fetch_live_payload", fake_fetch)

    assert verify_wcl_season.main(["--confirm-spend-wcl-quota"]) == 0
    assert len(calls) == 1
    assert calls[0][0] == "token"
    assert "WCL quota after check" in capsys.readouterr().out


def test_wcl_season_main_prints_mplus_tuples_with_one_zone_query(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(
        verify_wcl_season,
        "load_config",
        lambda: SimpleNamespace(
            wcl_client_id="client",
            wcl_client_secret="secret",
            cache_dir=tmp_path,
        ),
    )

    class FakeAuth:
        def __init__(self, client_id, client_secret, cache_dir):
            assert (client_id, client_secret, cache_dir) == (
                "client",
                "secret",
                tmp_path,
            )

        def get_token(self):
            return "token"

    calls: list[tuple[str, str]] = []

    def fake_fetch(token, query):
        calls.append((token, query))
        return _valid_wcl_season_payload()

    monkeypatch.setattr(verify_wcl_season, "WCLAuth", FakeAuth)
    monkeypatch.setattr(verify_wcl_season, "fetch_live_payload", fake_fetch)

    assert (
        verify_wcl_season.main(
            ["--confirm-spend-wcl-quota", "--print-mplus-tuples"]
        )
        == 0
    )
    assert len(calls) == 1
    token, query = calls[0]
    assert token == "token"
    assert f"zone(id: {CURRENT_MPLUS_ZONE_ID})" in query
    assert f"zone(id: {CURRENT_RAID_ZONE_ID})" not in query
    output = capsys.readouterr().out
    assert f"# WCL zone {CURRENT_MPLUS_ZONE_ID}:" in output
    assert '("af", 12993, "Altar of Fangs"),' in output
    assert "WCL seasonal constants match zones" not in output
    assert "WCL quota after check" in output
