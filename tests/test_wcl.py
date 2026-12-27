"""Unit tests for wcl.py pure functions (no I/O, no network, no Qt)."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path
import stat
import threading
import time

import httpx
import pytest

from applicant_scout import atomic_io
import applicant_scout.wcl as wcl_mod
from applicant_scout import wcl_cache_store as wcl_store_mod
from applicant_scout.constants import (
    CURRENT_RAID_ENCOUNTERS,
    MPLUS_ENCOUNTERS,
    REGION_ID_TO_WCL,
)
from applicant_scout.metric_preferences import MetricPreferences
from applicant_scout.wcl import (
    CharacterCache,
    CharacterRanks,
    DungeonPerf,
    KeyBracketPerf,
    RateLimitInfo,
    _PRIVATE_RANKINGS_PROVIDER_MESSAGE,
    _RU_REALM_MAP_LOWER,
    WCL_ERROR_AUTH,
    WCL_ERROR_GRAPHQL,
    WCL_ERROR_MALFORMED,
    WCL_ERROR_NETWORK,
    WCL_ERROR_RATE_LIMITED,
    WCL_ERROR_RESTRICTED,
    WCL_ERROR_SERVER,
    WCLAuth,
    WCLAuthError,
    WCL_API_URL,
    WCLApiError,
    WCLClient,
    _CACHE_VERSION,
    _build_character_ranks_query,
    _build_raid_boss_detail_query,
    _compute_mplus_headline,
    _dict_to_dungeon_perf,
    _process_encounter_ranks,
    _raid_boss_rows_from_character,
    _ranks_from_graphql,
    _resolve_raid_variables,
    _spec_norm,
    _zone_avg,
    derive_server_slug,
)


def _dp(name="X", best=80.0, median=70.0, key=12, runs=3):
    """DungeonPerf factory with sensible defaults — keeps test cases self-doc."""
    return DungeonPerf(
        name=name,
        parse_percent=best,
        median_percent=median,
        key_level=key,
        run_count=runs,
    )


# ─── region mapping ───────────────────────────────────────────────────────────


def test_wow_region_ids_map_to_wcl_server_region_tokens():
    assert REGION_ID_TO_WCL[1] == "US"
    assert REGION_ID_TO_WCL[3] == "EU"


# ─── _spec_norm ───────────────────────────────────────────────────────────────


def test_spec_norm_multi_word():
    assert _spec_norm("Beast Mastery") == "beastmastery"


def test_spec_norm_single_word():
    assert _spec_norm("Brewmaster") == "brewmaster"


def test_spec_norm_non_str_returns_empty():
    assert _spec_norm(None) == ""  # type: ignore[arg-type]
    assert _spec_norm(123) == ""  # type: ignore[arg-type]


def test_spec_norm_strips_all_spaces_and_lowers():
    # replace(" ", "") strips ALL spaces including leading/trailing.
    assert _spec_norm(" FROST ") == "frost"


# ─── derive_server_slug ───────────────────────────────────────────────────────


def test_derive_server_slug_empty():
    assert derive_server_slug("") == ""
    assert derive_server_slug("   ") == ""


def test_derive_server_slug_simple_latin():
    assert derive_server_slug("Ravencrest") == "ravencrest"


def test_derive_server_slug_multi_word_latin():
    assert derive_server_slug("Twisting Nether") == "twisting-nether"


def test_derive_server_slug_strips_apostrophes():
    # Both straight and curly apostrophes removed before alnum split.
    assert derive_server_slug("Kil'jaeden") == "kiljaeden"


def test_derive_server_slug_ru_map_hit():
    # Pin against the canonical RU realm "Гордунни" — if RU_REALM_MAP loses
    # this entry the test fails loudly (desired — that's the canary purpose).
    assert "гордунни" in _RU_REALM_MAP_LOWER  # safety guard
    assert derive_server_slug("Гордунни") == "gordunni"
    # Case-insensitive lookup: lower() applied before map lookup.
    assert derive_server_slug("ГОРДУННИ") == "gordunni"


def test_derive_server_slug_ru_map_accepts_wow_normalized_realm_names():
    assert derive_server_slug("Ревущийфьорд") == "howling-fjord"
    assert derive_server_slug("Корольлич") == "lich-king"
    assert derive_server_slug("СвежевательДуш") == "soulflayer"


# ─── _zone_avg ────────────────────────────────────────────────────────────────


def test_zone_avg_none_data():
    assert _zone_avg(None) is None


def test_zone_avg_missing_key():
    assert _zone_avg({"someOtherKey": 50.0}) is None


def test_zone_avg_valid_float():
    assert _zone_avg({"bestPerformanceAverage": 85.5}) == pytest.approx(85.5)


def test_zone_avg_numeric_string():
    # Impl tolerates strings via float(val).
    assert _zone_avg({"bestPerformanceAverage": "95.5"}) == pytest.approx(95.5)


def test_zone_avg_non_numeric_string():
    assert _zone_avg({"bestPerformanceAverage": "bad"}) is None


def test_zone_avg_non_dict_data_returns_none():
    assert _zone_avg("bad") is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), -1.0, 100.1, pytest.param(10**400, id="oversized-integer")],
)
def test_zone_avg_rejects_malformed_percentiles(bad_value):
    assert _zone_avg({"bestPerformanceAverage": bad_value}) is None


def test_zone_avg_custom_key():
    assert _zone_avg(
        {"medianPerformanceAverage": 50.0}, key="medianPerformanceAverage"
    ) == pytest.approx(50.0)


# ─── _process_encounter_ranks ─────────────────────────────────────────────────


def _rank(spec: str = "Brewmaster", bracket: int = 12, percent: float | None = 80.0):
    """Inline rank-dict factory matching WCL's encounterRankings shape."""
    return {"spec": spec, "bracketData": bracket, "rankPercent": percent}


class _FakeAuth:
    def __init__(self):
        self.invalidations = 0

    def get_token(self) -> str:
        return "test-token"

    def invalidate(self, _rejected_token: str | None = None) -> None:
        self.invalidations += 1


class _ProbeAuth(_FakeAuth):
    def __init__(self, error: Exception | None = None):
        super().__init__()
        self.error = error
        self.probes = 0

    def probe_online(self) -> None:
        self.probes += 1
        if self.error is not None:
            raise self.error


class _FakeResponse:
    def __init__(
        self,
        body: object,
        status_code: int = 200,
        *,
        json_error: Exception | None = None,
    ):
        self._body = body
        self.status_code = status_code
        self.text = "fake response"
        self._json_error = json_error

    def json(self) -> object:
        if self._json_error is not None:
            raise self._json_error
        return self._body


class _FakeHTTP:
    def __init__(
        self,
        body: object,
        status_code: int = 200,
        *,
        json_error: Exception | None = None,
    ):
        self._body = body
        self._status_code = status_code
        self._json_error = json_error
        self.calls: list[dict] = []

    def post(self, url: str, *, json: dict, headers: dict) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "headers": headers})
        return _FakeResponse(
            self._body,
            self._status_code,
            json_error=self._json_error,
        )

    def close(self) -> None:
        pass


class _TimeoutHTTP:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def post(self, url: str, *, json: dict, headers: dict) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "headers": headers})
        raise httpx.ReadTimeout("read timed out")

    def close(self) -> None:
        pass


class _SequenceHTTP:
    def __init__(self, responses: list[_FakeResponse]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url: str, *, json: dict, headers: dict) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "headers": headers})
        if not self._responses:
            raise AssertionError("unexpected HTTP call")
        return self._responses.pop(0)

    def close(self) -> None:
        pass


class _OAuthHTTP:
    def __init__(self, *responses: _FakeResponse) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def post(self, url: str, *, data: dict, auth: tuple[str, str]) -> _FakeResponse:
        self.calls.append({"url": url, "data": data, "auth": auth})
        if not self._responses:
            raise AssertionError("unexpected OAuth HTTP call")
        return self._responses.pop(0)


class _ReentrantHTTP:
    def __init__(self, body: object, callback):
        self._body = body
        self._callback = callback
        self.calls: list[dict] = []

    def post(self, url: str, *, json: dict, headers: dict) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "headers": headers})
        if len(self.calls) == 1:
            self._callback()
        return _FakeResponse(self._body)

    def close(self) -> None:
        pass


def _wcl_payload(character: dict | None, *, errors: object = None) -> dict:
    return {
        "data": {
            "rateLimitData": {
                "limitPerHour": 3600,
                "pointsSpentThisHour": 10,
                "pointsResetIn": 300,
            },
            "characterData": {"character": character},
        },
        "errors": errors or [],
    }


def _client_for_payload(payload: dict) -> tuple[WCLClient, _FakeHTTP]:
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    fake_http = _FakeHTTP(payload)
    client._http = fake_http  # type: ignore[assignment]
    return client, fake_http


def _ranks() -> CharacterRanks:
    return CharacterRanks(
        raid_normal=11.0,
        raid_heroic=22.0,
        raid_mythic=33.0,
        raid_normal_median=10.0,
        raid_heroic_median=20.0,
        raid_mythic_median=30.0,
        mplus_dps=77.0,
        mplus_hps=None,
        mplus_dps_median=70.0,
        mplus_hps_median=None,
    )


def _raid_boss_rows() -> dict[str, list[dict[str, object]]]:
    return {
        "M": [
            {
                "encounter_id": 3470,
                "name": "Nek'zali the Soulcoiler",
                "overall": 46.2,
                "ilvl": 68.4,
            }
        ]
    }


def _character(**encounters: object) -> dict:
    return {
        "raidNormal": {"bestPerformanceAverage": 71.0},
        "raidHeroic": {"bestPerformanceAverage": 81.0},
        "raidMythic": {"bestPerformanceAverage": 91.0},
        **encounters,
    }


def _character_with_empty_mplus(**encounters: object) -> dict:
    payload: dict[str, object] = {
        alias: {"ranks": []} for alias, _eid, _name in MPLUS_ENCOUNTERS
    }
    payload.update(encounters)
    return _character(**payload)


def _character_with_empty_raid_boss_details(
    difficulty: str = "M", **aliases: dict
) -> dict:
    prefix = {"N": "raid_n", "H": "raid_h", "M": "raid_m"}[difficulty]
    payload: dict[str, dict] = {}
    for encounter_alias, _eid, _name in CURRENT_RAID_ENCOUNTERS:
        base = f"{prefix}_{encounter_alias}"
        payload[f"{base}_overall"] = {"ranks": []}
        payload[f"{base}_ilvl"] = {"ranks": []}
    payload.update(aliases)
    return _character(**payload)


def test_process_ranks_none_data():
    assert _process_encounter_ranks(None, "Brewmaster", "X") is None


def test_process_ranks_empty_ranks():
    assert _process_encounter_ranks({"ranks": []}, "Brewmaster", "X") is None


def test_process_ranks_empty_spec_name():
    # Caller couldn't resolve spec_id (unmapped retail spec) → fail loud.
    enc = {"ranks": [_rank()]}
    assert _process_encounter_ranks(enc, "", "X") is None


def test_process_ranks_no_matching_spec():
    enc = {"ranks": [_rank(spec="Mistweaver")]}
    assert _process_encounter_ranks(enc, "Brewmaster", "X") is None


def test_process_ranks_ignores_oversized_percentile_and_keeps_valid_evidence():
    result = _process_encounter_ranks(
        {"ranks": [_rank(percent=10**400), _rank(percent=75.0)]},
        "Brewmaster",
        "Test dungeon",
    )

    assert result is not None
    assert result.parse_percent == 75.0
    assert result.run_count == 1


def test_process_ranks_single_run():
    enc = {"ranks": [_rank(spec="Brewmaster", bracket=15, percent=85.0)]}
    result = _process_encounter_ranks(enc, "Brewmaster", "Pit of Saron")
    assert result is not None
    assert result.name == "Pit of Saron"
    assert result.parse_percent == pytest.approx(85.0)
    assert result.median_percent == pytest.approx(85.0)  # N=1 → median == best
    assert result.key_level == 15
    assert result.run_count == 1


def test_process_ranks_multiple_runs_at_top_key():
    enc = {
        "ranks": [
            _rank(bracket=12, percent=60.0),
            _rank(bracket=12, percent=80.0),
            _rank(bracket=12, percent=100.0),
        ]
    }
    result = _process_encounter_ranks(enc, "Brewmaster", "X")
    assert result is not None
    assert result.parse_percent == pytest.approx(100.0)  # max
    assert result.median_percent == pytest.approx(80.0)  # middle of 3
    assert result.run_count == 3
    assert result.key_level == 12


def test_process_ranks_lower_brackets_filtered_out():
    # Top key still drives legacy headline fields, while lower bracket remains
    # available for context-fit scoring.
    enc = {
        "ranks": [
            _rank(bracket=8, percent=50.0),  # lower key, ignored
            _rank(bracket=12, percent=70.0),
            _rank(bracket=12, percent=90.0),
        ]
    }
    result = _process_encounter_ranks(enc, "Brewmaster", "X")
    assert result is not None
    assert result.parse_percent == pytest.approx(90.0)
    assert result.median_percent == pytest.approx(80.0)  # avg of 70 + 90
    assert result.run_count == 2
    assert result.key_level == 12
    assert [b.key_level for b in result.brackets] == [8, 12]
    assert result.brackets[0].parse_percent == pytest.approx(50.0)


def test_process_ranks_matches_multi_word_spec_without_spaces():
    enc = {
        "ranks": [
            _rank(spec="Marksmanship", bracket=14, percent=99.0),
            _rank(spec="BeastMastery", bracket=14, percent=82.0),
            _rank(spec="Beast Mastery", bracket=14, percent=62.0),
            _rank(spec="BeastMastery", bracket=12, percent=100.0),
        ]
    }

    result = _process_encounter_ranks(enc, "Beast Mastery", "Algeth'ar Academy")

    assert result is not None
    assert result.name == "Algeth'ar Academy"
    assert result.parse_percent == pytest.approx(82.0)
    assert result.median_percent == pytest.approx(72.0)
    assert result.key_level == 14
    assert result.run_count == 2


def test_process_ranks_retains_relevant_lower_key_bracket():
    enc = {
        "ranks": [
            _rank(spec="Beast Mastery", bracket=20, percent=31.0),
            _rank(spec="Beast Mastery", bracket=16, percent=88.0),
            _rank(spec="Beast Mastery", bracket=16, percent=78.0),
            _rank(spec="Beast Mastery", bracket=10, percent=99.0),
        ]
    }

    result = _process_encounter_ranks(enc, "Beast Mastery", "Skyreach")

    assert result is not None
    assert result.key_level == 20
    assert result.parse_percent == pytest.approx(31.0)
    assert [(b.key_level, b.run_count) for b in result.brackets] == [
        (10, 1),
        (16, 2),
        (20, 1),
    ]
    assert result.brackets[1].parse_percent == pytest.approx(88.0)
    assert result.brackets[1].median_percent == pytest.approx(83.0)


def test_process_ranks_death_knight_single_word_spec_filters_other_specs():
    enc = {
        "ranks": [
            _rank(spec="Unholy", bracket=15, percent=95.0),
            _rank(spec="Frost", bracket=15, percent=73.0),
            _rank(spec="Frost", bracket=15, percent=83.0),
        ]
    }

    result = _process_encounter_ranks(enc, "Frost", "Magisters' Terrace")

    assert result is not None
    assert result.parse_percent == pytest.approx(83.0)
    assert result.median_percent == pytest.approx(78.0)
    assert result.key_level == 15
    assert result.run_count == 2


def test_process_ranks_top_key_with_all_none_percentiles():
    # Spec matches AND bracketData is positive int (so max_key > 0 path runs)
    # AND rankPercent is None. Exercises the "percentiles list empty" branch
    # specifically — NOT the earlier max_key=0 branch.
    enc = {
        "ranks": [
            _rank(spec="Brewmaster", bracket=12, percent=None),
            _rank(spec="Brewmaster", bracket=12, percent=None),
        ]
    }
    assert _process_encounter_ranks(enc, "Brewmaster", "X") is None


# ─── _compute_mplus_headline ──────────────────────────────────────────────────


def test_headline_empty_list():
    assert _compute_mplus_headline([]) == (None, None)


def _encounter_query_lines(role: str) -> list[str]:
    return [
        line.strip()
        for line in _build_character_ranks_query(role).splitlines()
        if "encounterRankings" in line
    ]


def test_character_ranks_query_healer_uses_dps_for_mplus_encounters():
    lines = _encounter_query_lines("HEALER")

    assert len(lines) == len(MPLUS_ENCOUNTERS)
    assert all("metric: dps" in line for line in lines)
    assert not any("metric: hps" in line for line in lines)


@pytest.mark.parametrize("role", ["DAMAGER", "TANK", "DPS"])
def test_character_ranks_query_dps_roles_use_dps_for_mplus_encounters(role):
    lines = _encounter_query_lines(role)

    assert len(lines) == len(MPLUS_ENCOUNTERS)
    assert all("metric: dps" in line for line in lines)
    assert not any("metric: hps" in line for line in lines)


def test_character_ranks_query_omits_disabled_mplus():
    query = _build_character_ranks_query(
        "DAMAGER",
        MetricPreferences(
            mplus=False,
            raid_normal=True,
            raid_heroic=True,
            raid_mythic=True,
        ),
    )

    assert "encounterRankings" not in query
    assert "raidNormal: zoneRankings" in query
    assert "raidHeroic: zoneRankings" in query
    assert "raidMythic: zoneRankings" in query


def test_character_ranks_query_omits_disabled_raid_variables():
    query = _build_character_ranks_query(
        "HEALER",
        MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=False,
        ),
    )

    assert "$raidZoneID" not in query
    assert "$raidMetric" not in query
    assert "$specName" not in query
    assert "zoneRankings" not in query
    assert "encounterRankings" in query
    assert "metric: dps" in query


@pytest.mark.parametrize("with_mplus", [False, True])
@pytest.mark.parametrize(
    "spec_id,role,spec_name,metric",
    [(71, "DAMAGER", "Arms", "dps"), (73, "TANK", "Protection", "dps"),
     (257, "HEALER", "Holy", "hps")],
)
def test_raid_summaries_request_applying_spec_for_every_role_and_scope(
    with_mplus, spec_id, role, spec_name, metric,
):
    client, http = _client_for_payload(_wcl_payload(_character_with_empty_mplus()))
    prefs = MetricPreferences(mplus=with_mplus)

    result = client.fetch_character_ranks(
        "Scout", "ravencrest", spec_id=spec_id, role=role, metric_preferences=prefs,
    )

    request = http.calls[0]["json"]
    assert request["variables"]["specName"] == spec_name
    assert request["variables"]["raidMetric"] == metric
    raid_lines = [line for line in request["query"].splitlines() if "zoneRankings" in line]
    assert len(raid_lines) == 3
    assert all("specName: $specName" in line for line in raid_lines)
    assert "$specName: String!" in request["query"]
    assert result.raid_heroic == pytest.approx(81.0)


@pytest.mark.parametrize("spec_id,expected", [(71, 46.2), (72, 99.0)])
def test_raid_summary_does_not_borrow_other_spec_performance(spec_id, expected):
    # One boss with an Arms parse and a stronger Fury parse: without the server
    # spec filter the zone aggregate reports the stronger result for both specs.
    by_spec = {"Arms": 46.2, "Fury": 99.0}

    class SpecAwareHTTP(_FakeHTTP):
        def post(self, url, *, json, headers):
            spec_name = json["variables"].get("specName")
            filters_spec = "specName: $specName" in json["query"]
            best = by_spec[spec_name] if filters_spec and spec_name else max(by_spec.values())
            self._body = _wcl_payload({
                "raidHeroic": {
                    "bestPerformanceAverage": best,
                    "medianPerformanceAverage": best,
                },
            })
            return super().post(url, json=json, headers=headers)

    client, _http = _client_for_payload({})
    client._http = SpecAwareHTTP({})
    prefs = MetricPreferences(
        mplus=False, raid_normal=False, raid_heroic=True, raid_mythic=False,
    )
    result = client.fetch_character_ranks(
        "Scout", "ravencrest", spec_id=spec_id, role="DAMAGER", metric_preferences=prefs,
    )

    assert result.raid_heroic == pytest.approx(expected)
    assert result.raid_heroic_median == pytest.approx(expected)


@pytest.mark.parametrize("spec_id", [-1, 0, 999999])
@pytest.mark.parametrize("with_mplus", [False, True])
def test_unknown_spec_raid_summary_is_empty_without_a_request(spec_id, with_mplus):
    client, http = _client_for_payload(_wcl_payload(_character()))

    result = client.fetch_character_ranks(
        "Unknown", "ravencrest", spec_id=spec_id,
        metric_preferences=MetricPreferences(mplus=with_mplus),
    )

    assert result == CharacterRanks.empty()
    assert http.calls == []
    assert client.last_quota is None


def test_raid_boss_detail_query_uses_two_aliases_per_enabled_boss():
    query = _build_raid_boss_detail_query(
        "DAMAGER",
        MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )

    lines = [line for line in query.splitlines() if "encounterRankings" in line]
    assert len(lines) == len(CURRENT_RAID_ENCOUNTERS) * 2
    assert all("difficulty: 5" in line for line in lines)
    assert all("metric: dps" in line for line in lines)
    assert all("compare: Parses" in line for line in lines)
    assert any("byBracket: true" in line for line in lines)
    assert "difficulty: 3" not in query
    assert "difficulty: 4" not in query


def test_raid_boss_detail_query_healer_keeps_hps_metric():
    query = _build_raid_boss_detail_query(
        "HEALER",
        MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=False,
        ),
    )

    lines = [line for line in query.splitlines() if "encounterRankings" in line]
    assert len(lines) == len(CURRENT_RAID_ENCOUNTERS) * 2
    assert all("metric: hps" in line for line in lines)
    assert not any("metric: dps" in line for line in lines)


def test_raid_boss_detail_query_includes_tidebound_grotto_nymrissa():
    query = _build_raid_boss_detail_query(
        "DAMAGER",
        MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )

    assert (
        "raid_m_nw_overall: encounterRankings(encounterID: 3379, "
        "difficulty: 5, metric: dps"
    ) in query
    assert (
        "raid_m_nw_ilvl: encounterRankings(encounterID: 3379, "
        "difficulty: 5, metric: dps"
    ) in query


def test_raid_boss_rows_parse_overall_and_ilvl_percentiles_by_spec():
    char = {
        "raid_m_nz_overall": {
            "ranks": [
                {"spec": "Fury", "rankPercent": 99.0},
                {"spec": "Arms", "rankPercent": 46.2},
            ]
        },
        "raid_m_nz_ilvl": {
            "ranks": [
                {"spec": "Arms", "rankPercent": 68.4},
                {"spec": "Arms", "rankPercent": 66.0},
            ]
        },
        "raid_m_es_overall": {"ranks": []},
    }

    rows = _raid_boss_rows_from_character(char, "M", spec_name="Arms")

    assert rows == [
        {
            "encounter_id": 3470,
            "name": "Nek'zali the Soulcoiler",
            "overall": 46.2,
            "ilvl": 68.4,
        }
    ]


def test_fetch_character_raid_boss_details_returns_enabled_difficulty_rows():
    client, http = _client_for_payload(
        _wcl_payload(
            _character_with_empty_raid_boss_details(
                "M",
                raid_m_nz_overall={"ranks": [{"spec": "Arms", "rankPercent": 46.2}]},
                raid_m_nz_ilvl={"ranks": [{"spec": "Arms", "rankPercent": 68.4}]},
            )
        )
    )

    rows = client.fetch_character_raid_boss_details(
        "Scout",
        "ravencrest",
        spec_id=71,
        role="DAMAGER",
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )

    assert http.calls[0]["json"]["variables"]["specName"] == "Arms"
    assert rows == {
        "M": [
            {
                "encounter_id": 3470,
                "name": "Nek'zali the Soulcoiler",
                "overall": 46.2,
                "ilvl": 68.4,
            }
        ]
    }


def test_fetch_character_raid_boss_details_503_sets_server_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP({"error": "unavailable"}, status_code=503)
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLApiError, match="Server error"):
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=False,
                raid_mythic=True,
            ),
        )

    assert len(http.calls) == 1
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=False,
                raid_mythic=True,
            ),
        )

    assert excinfo.value.error_kind == WCL_ERROR_SERVER
    assert len(http.calls) == 1


def test_fetch_character_raid_boss_details_network_timeout_sets_short_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _TimeoutHTTP()
    client._http = http  # type: ignore[assignment]

    with pytest.raises(httpx.TimeoutException):
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=False,
                raid_mythic=True,
            ),
        )

    assert len(http.calls) == 1
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=False,
                raid_mythic=True,
            ),
        )

    assert excinfo.value.error_kind == WCL_ERROR_NETWORK
    assert len(http.calls) == 1


def test_fetch_character_raid_boss_details_oauth_timeout_sets_short_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class FlakyAuth(_FakeAuth):
        calls = 0

        def get_token(self) -> str:
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("oauth timed out")
            return "fresh-token"

    auth = FlakyAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP(_wcl_payload(_character()))
    client._http = http  # type: ignore[assignment]

    with pytest.raises(httpx.TimeoutException):
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert auth.calls == 1
    assert len(http.calls) == 0
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert excinfo.value.error_kind == WCL_ERROR_NETWORK
    assert auth.calls == 1
    assert len(http.calls) == 0


def test_fetch_character_raid_boss_details_oauth_503_uses_retryable_server_kind(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class ServerFailingAuth(_FakeAuth):
        calls = 0

        def get_token(self) -> str:
            self.calls += 1
            raise WCLAuthError(
                "OAuth failed (HTTP 503): unavailable",
                error_kind=WCL_ERROR_SERVER,
            )

    auth = ServerFailingAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP(_wcl_payload(_character()))
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLAuthError):
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert auth.calls == 1
    assert len(http.calls) == 0
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert excinfo.value.error_kind == WCL_ERROR_SERVER
    assert auth.calls == 1
    assert len(http.calls) == 0


def test_fetch_character_raid_boss_details_stale_oauth_timeout_does_not_set_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class ReconfiguredTimeoutAuth(_FakeAuth):
        def get_token(self) -> str:
            client.reconfigure_auth(_FakeAuth())
            raise httpx.ReadTimeout("old oauth timed out")

    client = WCLClient(ReconfiguredTimeoutAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    client._http = _FakeHTTP(_wcl_payload(_character()))  # type: ignore[assignment]

    with pytest.raises(httpx.TimeoutException):
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert client.retry_block_remaining_seconds(now=current[0]) == 0.0


def test_fetch_character_raid_boss_details_stale_401_does_not_invalidate_old_auth():
    class ReconfigureThenAuthErrorHTTP:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        def post(self, url: str, *, json: dict, headers: dict) -> _FakeResponse:
            self.calls.append({"url": url, "json": json, "headers": headers})
            if len(self.calls) == 1:
                client.reconfigure_auth(_FakeAuth())
                return _FakeResponse({"error": "unauthorized"}, status_code=401)
            return _FakeResponse({"error": "forbidden"}, status_code=403)

        def close(self) -> None:
            pass

    auth = _FakeAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    client._http = ReconfigureThenAuthErrorHTTP()  # type: ignore[assignment]

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert excinfo.value.error_kind == WCL_ERROR_AUTH
    assert auth.invalidations == 0
    assert len(client._http.calls) == 1


def test_fetch_character_ranks_healer_routes_mplus_to_dps_breakdown():
    client, http = _client_for_payload(
        _wcl_payload(
            _character_with_empty_mplus(
                af={
                    "ranks": [
                        _rank(spec="Windwalker", bracket=14, percent=99.0),
                        _rank(spec="Mistweaver", bracket=14, percent=82.0),
                        _rank(spec="Mistweaver", bracket=14, percent=62.0),
                        _rank(spec="Mistweaver", bracket=12, percent=100.0),
                    ]
                }
            )
        )
    )

    result = client.fetch_character_ranks(
        "Healz",
        "ravencrest",
        spec_id=270,
        role="HEALER",
        region="US",
        metric_preferences=MetricPreferences(),
    )

    assert len(http.calls) == 1
    call = http.calls[0]
    assert call["url"] == WCL_API_URL
    assert call["headers"] == {"Authorization": "Bearer test-token"}
    assert call["json"]["variables"]["serverRegion"] == "US"
    assert call["json"]["variables"]["serverSlug"] == "ravencrest"
    assert call["json"]["variables"]["raidMetric"] == "hps"

    assert result.mplus_hps is None
    assert result.mplus_hps_median is None
    assert result.mplus_hps_breakdown == []
    assert result.mplus_dps == pytest.approx(82.0)
    assert result.mplus_dps_median == pytest.approx(72.0)
    assert len(result.mplus_dps_breakdown) == 1
    perf = result.mplus_dps_breakdown[0]
    assert perf.name == "Altar of Fangs"
    assert perf.parse_percent == pytest.approx(82.0)
    assert perf.median_percent == pytest.approx(72.0)
    assert perf.key_level == 14
    assert perf.run_count == 2
    assert client.last_quota is not None
    assert client.last_quota.limit_per_hour == pytest.approx(3600)
    assert client.last_quota.points_spent == pytest.approx(10)
    assert client.last_quota.reset_in_seconds == pytest.approx(300)


@pytest.mark.parametrize("role", ["DAMAGER", "DPS"])
def test_fetch_character_ranks_dps_roles_route_mplus_to_dps_breakdown(role):
    client, http = _client_for_payload(
        _wcl_payload(
            _character_with_empty_mplus(
                ts={
                    "ranks": [
                        _rank(spec="Marksmanship", bracket=13, percent=97.0),
                        _rank(spec="BeastMastery", bracket=13, percent=80.0),
                        _rank(spec="Beast Mastery", bracket=13, percent=60.0),
                    ]
                }
            )
        )
    )

    result = client.fetch_character_ranks(
        "Shots",
        "twisting-nether",
        spec_id=253,
        role=role,
        metric_preferences=MetricPreferences(),
    )

    assert len(http.calls) == 1
    call = http.calls[0]
    assert call["headers"] == {"Authorization": "Bearer test-token"}
    assert call["json"]["variables"]["serverRegion"] == "EU"
    assert call["json"]["variables"]["serverSlug"] == "twisting-nether"
    assert call["json"]["variables"]["raidMetric"] == "dps"

    assert result.mplus_hps is None
    assert result.mplus_hps_median is None
    assert result.mplus_hps_breakdown == []
    assert result.mplus_dps == pytest.approx(80.0)
    assert result.mplus_dps_median == pytest.approx(70.0)
    assert len(result.mplus_dps_breakdown) == 1
    perf = result.mplus_dps_breakdown[0]
    assert perf.name == "Temple of Sethraliss"
    assert perf.parse_percent == pytest.approx(80.0)
    assert perf.median_percent == pytest.approx(70.0)
    assert perf.key_level == 13
    assert perf.run_count == 2


def test_fetch_character_ranks_devourer_filters_other_dh_specs():
    client, http = _client_for_payload(
        _wcl_payload(
            _character_with_empty_mplus(
                ts={
                    "ranks": [
                        _rank(spec="Havoc", bracket=13, percent=97.0),
                        _rank(spec="Vengeance", bracket=13, percent=88.0),
                        _rank(spec="Devourer", bracket=13, percent=80.0),
                        _rank(spec="Devourer", bracket=13, percent=60.0),
                    ]
                }
            )
        )
    )

    result = client.fetch_character_ranks(
        "Bites",
        "ravencrest",
        spec_id=1480,
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )

    assert len(http.calls) == 1
    call = http.calls[0]
    assert call["json"]["variables"]["raidMetric"] == "dps"
    assert result.mplus_hps is None
    assert result.mplus_hps_breakdown == []
    assert result.mplus_dps == pytest.approx(80.0)
    assert result.mplus_dps_median == pytest.approx(70.0)
    assert len(result.mplus_dps_breakdown) == 1
    perf = result.mplus_dps_breakdown[0]
    assert perf.name == "Temple of Sethraliss"
    assert perf.parse_percent == pytest.approx(80.0)
    assert perf.median_percent == pytest.approx(70.0)
    assert perf.key_level == 13
    assert perf.run_count == 2


def test_fetch_character_ranks_respects_metric_preferences():
    client, http = _client_for_payload(_wcl_payload(_character()))
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )

    result = client.fetch_character_ranks(
        "Raidonly",
        "ravencrest",
        spec_id=71,
        role="DAMAGER",
        metric_preferences=prefs,
    )

    assert len(http.calls) == 1
    query = http.calls[0]["json"]["query"]
    assert "encounterRankings" not in query
    assert "raidNormal: zoneRankings" not in query
    assert "raidHeroic: zoneRankings" in query
    assert "raidMythic: zoneRankings" not in query
    assert result.raid_normal is None
    assert result.raid_heroic == pytest.approx(81.0)
    assert result.raid_mythic is None
    assert result.mplus_dps is None
    assert result.mplus_dps_breakdown == []


def test_fetch_character_ranks_spec_zero_mplus_only_returns_empty_without_http():
    client, http = _client_for_payload(_wcl_payload(_character_with_empty_mplus()))
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=False,
    )

    result = client.fetch_character_ranks(
        "Unknown",
        "ravencrest",
        spec_id=0,
        role="DAMAGER",
        metric_preferences=prefs,
    )

    assert len(http.calls) == 0
    assert client.last_quota is None
    assert result == CharacterRanks.empty()


def test_fetch_character_ranks_spec_zero_omits_all_queries():
    client, http = _client_for_payload(_wcl_payload(_character()))
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )

    result = client.fetch_character_ranks(
        "Unknown",
        "ravencrest",
        spec_id=0,
        role="DAMAGER",
        metric_preferences=prefs,
    )

    assert http.calls == []
    assert result == CharacterRanks.empty()


def test_fetch_character_ranks_unmapped_positive_spec_omits_all_queries():
    client, http = _client_for_payload(_wcl_payload(_character_with_empty_mplus()))
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )

    result = client.fetch_character_ranks(
        "Future",
        "ravencrest",
        spec_id=999999,
        role="DAMAGER",
        metric_preferences=prefs,
    )

    assert http.calls == []
    assert result == CharacterRanks.empty()


def test_fetch_character_ranks_second_401_is_auth_error_kind():
    auth = _FakeAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _SequenceHTTP(
        [
            _FakeResponse({"error": "expired"}, status_code=401),
            _FakeResponse({"error": "still bad"}, status_code=401),
        ]
    )
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert excinfo.value.error_kind == WCL_ERROR_AUTH
    assert auth.invalidations == 1
    assert len(http.calls) == 2


def test_fetch_character_ranks_401_retry_success_preserves_token_refresh():
    auth = _FakeAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _SequenceHTTP(
        [
            _FakeResponse({"error": "expired"}, status_code=401),
            _FakeResponse(_wcl_payload(_character_with_empty_mplus())),
        ]
    )
    client._http = http  # type: ignore[assignment]

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == ""
    assert auth.invalidations == 1
    assert len(http.calls) == 2
    assert client.last_quota is not None
    assert client.last_quota.points_spent == pytest.approx(10.0)


def test_fetch_character_ranks_403_is_auth_error_kind():
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP({"error": "forbidden"}, status_code=403)
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert excinfo.value.error_kind == WCL_ERROR_AUTH
    assert len(http.calls) == 1


def test_network_exception_sets_cooldown_until_retry_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    now = 1_000.0
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: now)
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]

    class RaisingHTTP:
        calls = 0

        def post(self, *_args, **_kwargs):
            self.calls += 1
            raise httpx.RequestError("network down")

        def close(self) -> None:
            pass

    failing_http = RaisingHTTP()
    client._http.close()
    client._http = failing_http  # type: ignore[assignment]

    with pytest.raises(httpx.RequestError):
        client.fetch_character_ranks("First", "ravencrest", spec_id=71)

    http = _FakeHTTP(_wcl_payload(_character_with_empty_mplus()))
    client._http = http  # type: ignore[assignment]

    blocked = client.fetch_character_ranks("Second", "ravencrest", spec_id=71)
    assert blocked.error_kind == WCL_ERROR_NETWORK
    assert len(http.calls) == 0

    now += 31.0
    result = client.fetch_character_ranks("Second", "ravencrest", spec_id=71)

    assert result.error == ""
    assert len(http.calls) == 1


def test_reconfigure_auth_clears_quota_snapshot():
    now = 1_000.0
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._record_quota_snapshot(
        RateLimitInfo(limit_per_hour=100.0, points_spent=84.0, reset_in_seconds=60.0),
        now=now,
    )
    assert client.last_quota is not None

    client.reconfigure_auth(_FakeAuth())  # type: ignore[arg-type]

    assert client.last_quota is None


def test_auth_validation_status_is_generation_safe_and_secret_free():
    old_auth = _ProbeAuth(
        WCLAuthError("raw provider body", error_kind=WCL_ERROR_AUTH)
    )
    client = WCLClient(old_auth, region="EU")  # type: ignore[arg-type]
    validation = client.begin_auth_validation()

    assert validation is not None
    assert client.connection_status.state == "checking"

    new_auth = _ProbeAuth()
    client.reconfigure_auth(new_auth, validated=True)  # type: ignore[arg-type]
    client.run_auth_validation(validation)

    assert old_auth.probes == 0
    assert client.connection_status.state == "oauth_ready"
    assert client.connection_status.error_kind == ""
    assert "raw provider body" not in repr(client.connection_status)


def test_late_auth_validation_cannot_overwrite_newer_api_result():
    auth = _ProbeAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    validation = client.begin_auth_validation()

    assert validation is not None
    client.record_api_result(succeeded=False, error_kind=WCL_ERROR_NETWORK)
    client.run_auth_validation(validation)

    assert auth.probes == 0
    assert client.connection_status.state == "error"
    assert client.connection_status.error_kind == WCL_ERROR_NETWORK


def test_settings_validation_of_same_auth_invalidates_old_startup_probe():
    auth = _ProbeAuth(
        WCLAuthError("old failure", error_kind=WCL_ERROR_AUTH)
    )
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    validation = client.begin_auth_validation()

    assert validation is not None
    client.mark_active_auth_validated()
    client.run_auth_validation(validation)

    assert auth.probes == 0
    assert client.connection_status.state == "oauth_ready"
    assert client.connection_status.error_kind == ""


@pytest.mark.parametrize(
    ("error", "expected_kind"),
    (
        (
            WCLAuthError("provider-auth-body", error_kind=WCL_ERROR_AUTH),
            WCL_ERROR_AUTH,
        ),
        (
            WCLAuthError("provider-server-body", error_kind=WCL_ERROR_SERVER),
            WCL_ERROR_SERVER,
        ),
        (
            WCLAuthError("provider-malformed-body", error_kind=WCL_ERROR_MALFORMED),
            WCL_ERROR_MALFORMED,
        ),
        (httpx.ConnectError("provider-offline-body"), WCL_ERROR_NETWORK),
        (RuntimeError("provider-unknown-body"), ""),
    ),
)
def test_auth_validation_classifies_failure_without_raw_detail(error, expected_kind):
    auth = _ProbeAuth(error)
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    validation = client.begin_auth_validation()

    assert validation is not None
    client.run_auth_validation(validation)

    assert client.connection_status.state == "error"
    assert client.connection_status.error_kind == expected_kind
    assert str(error) not in repr(client.connection_status)


def test_auth_validation_success_and_current_api_result_update_status():
    auth = _ProbeAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    validation = client.begin_auth_validation()

    assert validation is not None
    client.run_auth_validation(validation)
    assert client.connection_status.state == "oauth_ready"

    client.record_api_result(succeeded=False, error_kind=WCL_ERROR_NETWORK)
    assert client.connection_status.state == "error"
    assert client.connection_status.error_kind == WCL_ERROR_NETWORK

    client.record_api_result(succeeded=True)
    assert client.connection_status.state == "api_ready"
    assert client.connection_status.error_kind == ""


def test_late_auth_validation_completion_after_close_is_ignored():
    auth = _ProbeAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    validation = client.begin_auth_validation()

    assert validation is not None
    client.close()
    client.run_auth_validation(validation)

    assert auth.probes == 0
    assert client.connection_status.state == "unknown"


def test_cancel_auth_validation_clears_only_current_checking_state():
    auth = _ProbeAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    first = client.begin_auth_validation()
    second = client.begin_auth_validation()

    assert first is not None
    assert second is not None
    client.cancel_auth_validation(first)
    assert client.connection_status.state == "checking"

    client.cancel_auth_validation(second)
    assert client.connection_status.state == "unknown"
    client.run_auth_validation(first)
    client.run_auth_validation(second)
    assert auth.probes == 0


@pytest.mark.parametrize("retire", ["close", "reconfigure"])
def test_in_flight_auth_validation_completion_still_ignores_retired_connection(retire):
    class RetiringProbeAuth(_ProbeAuth):
        def probe_online(self):
            super().probe_online()
            if retire == "close":
                client.close()
            else:
                client.reconfigure_auth(_FakeAuth(), validated=True)
            raise WCLAuthError("retired response", error_kind=WCL_ERROR_AUTH)

    auth = RetiringProbeAuth()
    client = WCLClient(auth)
    validation = client.begin_auth_validation()
    assert validation is not None
    client.run_auth_validation(validation)
    assert auth.probes == 1
    assert client.connection_status.state == (
        "unknown" if retire == "close" else "oauth_ready"
    )


@pytest.mark.parametrize("retire", ["close", "reconfigure"])
@pytest.mark.parametrize("details", [False, True])
def test_oauth_completion_after_connection_retired_does_not_send_graphql(retire, details):
    class RetiringAuth(_FakeAuth):
        def get_token(self):
            if retire == "close":
                client.close()
            else:
                client.reconfigure_auth(_FakeAuth())
            return super().get_token()

    client = WCLClient(RetiringAuth())
    client._http.close()
    http = _FakeHTTP(_wcl_payload(None))
    client._http = http
    fetch = (
        client.fetch_character_raid_boss_details
        if details
        else client.fetch_character_ranks
    )
    with pytest.raises(WCLApiError, match="cancelled"):
        fetch(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=True, raid_mythic=True),
        )
    assert http.calls == []


def test_fetch_after_close_does_not_request_oauth_token():
    class CountingAuth(_FakeAuth):
        calls = 0

        def get_token(self):
            self.calls += 1
            return super().get_token()

    auth = CountingAuth()
    client = WCLClient(auth)
    client._http.close()
    http = _FakeHTTP(_wcl_payload(None))
    client._http = http
    client.close()
    with pytest.raises(WCLApiError, match="cancelled"):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)
    assert auth.calls == 0
    assert http.calls == []


def test_reconfigure_auth_ignores_stale_quota_snapshot_from_in_flight_fetch():
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]

    def reconfigure_before_response() -> None:
        client.reconfigure_auth(_FakeAuth())  # type: ignore[arg-type]

    client._http.close()
    client._http = _ReentrantHTTP(  # type: ignore[assignment]
        _wcl_payload(_character_with_empty_mplus()),
        reconfigure_before_response,
    )

    result = client.fetch_character_ranks("First", "ravencrest", spec_id=71)

    assert result.error == ""
    assert client.last_quota is None


def test_reconfigure_auth_ignores_stale_429_from_in_flight_fetch(
    monkeypatch: pytest.MonkeyPatch,
):
    now = 1_000.0
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: now)
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]

    class ReconfigureThenRateLimitHTTP:
        calls = 0

        def post(self, *_args, **_kwargs):
            self.calls += 1
            client.reconfigure_auth(_FakeAuth())  # type: ignore[arg-type]
            return _FakeResponse({"error": "rate limited"}, status_code=429)

        def close(self) -> None:
            pass

    client._http.close()
    client._http = ReconfigureThenRateLimitHTTP()  # type: ignore[assignment]

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_ranks("First", "ravencrest", spec_id=71)

    assert excinfo.value.error_kind == WCL_ERROR_RATE_LIMITED
    assert client.retry_block_remaining_seconds(now=now) == 0.0


def test_reconfigure_auth_ignores_stale_401_invalidation():
    old_auth = _FakeAuth()
    client = WCLClient(old_auth, region="EU")  # type: ignore[arg-type]

    class ReconfigureThenUnauthorizedHTTP:
        calls = 0

        def post(self, *_args, **_kwargs):
            self.calls += 1
            client.reconfigure_auth(_FakeAuth())  # type: ignore[arg-type]
            return _FakeResponse({"error": "unauthorized"}, status_code=401)

        def close(self) -> None:
            pass

    client._http.close()
    client._http = ReconfigureThenUnauthorizedHTTP()  # type: ignore[assignment]

    with pytest.raises(WCLApiError) as excinfo:
        client.fetch_character_ranks("First", "ravencrest", spec_id=71)

    assert excinfo.value.error_kind == WCL_ERROR_AUTH
    assert old_auth.invalidations == 0
    assert client._http.calls == 1


def test_quota_snapshot_near_limit_does_not_soft_block_fetch(
    monkeypatch: pytest.MonkeyPatch,
):
    now = 1_000.0
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: now + 10.0)
    client, http = _client_for_payload(_wcl_payload(_character_with_empty_mplus()))
    client._record_quota_snapshot(
        RateLimitInfo(limit_per_hour=100.0, points_spent=90.0, reset_in_seconds=60.0),
        now=now,
    )

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == ""
    assert len(http.calls) == 1


def test_429_sets_cooldown_and_short_circuits_until_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP(_wcl_payload(_character()), status_code=429)
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLApiError, match="Rate limited"):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert len(http.calls) == 1
    current[0] += 1.0
    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == "WCL rate-limited; retrying in 299s"
    assert result.error_kind == WCL_ERROR_RATE_LIMITED
    assert len(http.calls) == 1


def test_503_sets_short_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP({"error": "unavailable"}, status_code=503)
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLApiError, match="Server error"):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert len(http.calls) == 1
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0
    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == "WCL server error; retrying in 29s"
    assert result.error_kind == WCL_ERROR_SERVER
    assert len(http.calls) == 1


def test_network_timeout_sets_short_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _TimeoutHTTP()
    client._http = http  # type: ignore[assignment]

    with pytest.raises(httpx.TimeoutException):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert len(http.calls) == 1
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0
    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == "WCL network error; retrying in 29s"
    assert result.error_kind == WCL_ERROR_NETWORK
    assert len(http.calls) == 1


def test_oauth_refresh_network_error_sets_short_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class FlakyAuth(_FakeAuth):
        calls = 0

        def get_token(self) -> str:
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("oauth timed out")
            return "fresh-token"

    auth = FlakyAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP(_wcl_payload(_character_with_empty_mplus()))
    client._http = http  # type: ignore[assignment]

    with pytest.raises(httpx.TimeoutException):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert auth.calls == 1
    assert len(http.calls) == 0
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0
    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == "WCL network error; retrying in 29s"
    assert result.error_kind == WCL_ERROR_NETWORK
    assert auth.calls == 1
    assert len(http.calls) == 0
    current[0] += 30.0
    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == ""
    assert auth.calls == 2
    assert len(http.calls) == 1


def test_second_oauth_refresh_network_error_sets_short_retry_after_401(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class TimeoutAfterInvalidateAuth(_FakeAuth):
        calls = 0
        invalidated = False

        def get_token(self) -> str:
            self.calls += 1
            if self.invalidated:
                raise httpx.ReadTimeout("oauth refresh timed out")
            return "stale-token"

        def invalidate(self, _rejected_token: str | None = None) -> None:
            self.invalidated = True

    auth = TimeoutAfterInvalidateAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP({"error": "unauthorized"}, status_code=401)
    client._http = http  # type: ignore[assignment]

    with pytest.raises(httpx.TimeoutException):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert auth.calls == 2
    assert len(http.calls) == 1
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)


def test_fetch_character_ranks_oauth_429_sets_rate_limit_block_and_short_circuits_until_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class RateLimitedAuth(_FakeAuth):
        calls = 0

        def get_token(self) -> str:
            self.calls += 1
            raise WCLAuthError(
                "OAuth failed (HTTP 429): slow down",
                error_kind=WCL_ERROR_RATE_LIMITED,
            )

    auth = RateLimitedAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP(_wcl_payload(_character_with_empty_mplus()))
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLAuthError):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert auth.calls == 1
    assert len(http.calls) == 0
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(300.0)
    current[0] += 1.0

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == "WCL rate-limited; retrying in 299s"
    assert result.error_kind == WCL_ERROR_RATE_LIMITED
    assert auth.calls == 1
    assert len(http.calls) == 0


def test_fetch_character_ranks_oauth_503_sets_server_retry_block_and_short_circuits_until_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class ServerFailingAuth(_FakeAuth):
        calls = 0

        def get_token(self) -> str:
            self.calls += 1
            raise WCLAuthError(
                "OAuth failed (HTTP 503): unavailable",
                error_kind=WCL_ERROR_SERVER,
            )

    auth = ServerFailingAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP(_wcl_payload(_character_with_empty_mplus()))
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLAuthError):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert auth.calls == 1
    assert len(http.calls) == 0
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)
    current[0] += 1.0

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == "WCL server error; retrying in 29s"
    assert result.error_kind == WCL_ERROR_SERVER
    assert auth.calls == 1
    assert len(http.calls) == 0


def test_second_oauth_refresh_503_sets_short_retry_after_401(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class ServerErrorAfterInvalidateAuth(_FakeAuth):
        calls = 0
        invalidated = False

        def get_token(self) -> str:
            self.calls += 1
            if self.invalidated:
                raise WCLAuthError(
                    "OAuth failed (HTTP 503): unavailable",
                    error_kind=WCL_ERROR_SERVER,
                )
            return "stale-token"

        def invalidate(self, _rejected_token: str | None = None) -> None:
            self.invalidated = True

    auth = ServerErrorAfterInvalidateAuth()
    client = WCLClient(auth, region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP({"error": "unauthorized"}, status_code=401)
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLAuthError):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert auth.calls == 2
    assert len(http.calls) == 1
    assert client.retry_block_remaining_seconds(now=current[0]) == pytest.approx(30.0)


def test_stale_oauth_refresh_network_error_does_not_set_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class ReconfiguredTimeoutAuth(_FakeAuth):
        def get_token(self) -> str:
            client.reconfigure_auth(_FakeAuth())
            raise httpx.ReadTimeout("old oauth timed out")

    client = WCLClient(ReconfiguredTimeoutAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    client._http = _FakeHTTP(_wcl_payload(_character()))  # type: ignore[assignment]

    with pytest.raises(httpx.TimeoutException):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert client.retry_block_remaining_seconds(now=current[0]) == 0.0


def test_stale_oauth_503_after_reconfigure_does_not_set_retry_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])

    class ReconfiguredServerErrorAuth(_FakeAuth):
        def get_token(self) -> str:
            client.reconfigure_auth(_FakeAuth())
            raise WCLAuthError(
                "old oauth failed",
                error_kind=WCL_ERROR_SERVER,
            )

    client = WCLClient(ReconfiguredServerErrorAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    client._http = _FakeHTTP(_wcl_payload(_character()))  # type: ignore[assignment]

    with pytest.raises(WCLAuthError):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert client.retry_block_remaining_seconds(now=current[0]) == 0.0


def test_fetch_character_ranks_unexpected_400_is_non_retryable_http_error():
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    http = _FakeHTTP({"error": "bad request"}, status_code=400)
    client._http = http  # type: ignore[assignment]

    with pytest.raises(WCLApiError, match="Unexpected HTTP 400") as excinfo:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert excinfo.value.error_kind == wcl_mod.WCL_ERROR_HTTP
    assert excinfo.value.error_kind != WCL_ERROR_SERVER
    assert client.retry_block_remaining_seconds() == 0.0
    assert len(http.calls) == 1


def test_character_ranks_empty_preserves_error_kind():
    result = CharacterRanks.empty(error="paused", error_kind=WCL_ERROR_NETWORK)

    assert result.error == "paused"
    assert result.error_kind == WCL_ERROR_NETWORK


def test_wcl_api_error_preserves_message_and_kind():
    err = WCLApiError("boom", error_kind=WCL_ERROR_RATE_LIMITED)

    assert str(err) == "boom"
    assert err.error_kind == WCL_ERROR_RATE_LIMITED


def test_retry_block_remaining_seconds_uses_max_remaining_block(
    monkeypatch: pytest.MonkeyPatch,
):
    current = [1_000.0]
    monkeypatch.setattr(wcl_mod, "monotonic", lambda: current[0])
    client, _http = _client_for_payload(_wcl_payload(_character()))
    client._record_quota_snapshot(
        RateLimitInfo(limit_per_hour=100.0, points_spent=90.0, reset_in_seconds=60.0),
        now=current[0],
    )
    client._rate_limited_until = current[0] + 120.0
    client._network_retry_until = current[0] + 90.0

    assert client.retry_block_remaining_seconds() == pytest.approx(120.0)


def test_character_cache_reads_current_entry_without_error_kind(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    key = CharacterCache._key("Scout", "ravencrest", "EU", 71, "DAMAGER")
    del raw["entries"][key]["ranks"]["error_kind"]
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)
    result = loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER")

    assert result is not None
    assert result.error_kind == ""


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("not_found", "yes"),
        ("error", ["boom"]),
        ("error_kind", {"kind": "network"}),
    ),
)
def test_character_cache_discards_malformed_terminal_scalar_fields(
    tmp_path,
    field,
    value,
):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    key = CharacterCache._key("Scout", "ravencrest", "EU", 71, "DAMAGER")
    raw["entries"][key]["ranks"][field] = value
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_reuses_broader_metric_scope_for_narrow_request(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )
    narrow = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )

    loaded = CharacterCache(tmp_path)
    result = loaded.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=narrow,
    )

    assert result is not None
    assert result.raid_normal is None
    assert result.raid_heroic == pytest.approx(22.0)
    assert result.raid_mythic is None
    assert result.mplus_dps is None
    assert result.mplus_dps_breakdown == []


def test_character_cache_does_not_reuse_narrow_scope_for_broad_request(tmp_path):
    cache = CharacterCache(tmp_path)
    narrow = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        metric_preferences=narrow,
    )

    loaded = CharacterCache(tmp_path)
    result = loaded.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=MetricPreferences(),
    )

    assert result is None


def test_character_cache_not_found_is_scoped_to_character_identity_only(tmp_path):
    cache = CharacterCache(tmp_path)
    stored = cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        CharacterRanks.empty(not_found=True, error="Could not find character"),
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )

    assert stored is True
    for spec_id, role, prefs in (
        (71, "DAMAGER", MetricPreferences()),
        (72, "DAMAGER", MetricPreferences()),
        (71, "HEALER", MetricPreferences()),
        (
            71,
            "DAMAGER",
            MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=True,
                raid_mythic=False,
            ),
        ),
    ):
        result = cache.get(
            "Scout",
            "ravencrest",
            "EU",
            spec_id,
            role,
            metric_preferences=prefs,
        )
        assert result is not None
        assert result.not_found is True
        assert result.error == "Could not find character"

    assert cache.get("Other", "ravencrest", "EU", 71, "DAMAGER") is None
    assert cache.get("Scout", "argent-dawn", "EU", 71, "DAMAGER") is None
    assert cache.get("Scout", "ravencrest", "US", 71, "DAMAGER") is None


def test_character_cache_not_found_expires_with_negative_ttl(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        CharacterRanks.empty(not_found=True),
        role="DAMAGER",
    )
    key = CharacterCache._not_found_key("Scout", "ravencrest", "EU")
    cache._data[key].fetched_at = time.time() - CharacterCache.NOT_FOUND_TTL_SECONDS - 1

    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_not_found_evicts_stale_positive_identity_entries(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        72,
        _ranks(),
        role="HEALER",
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=False,
        ),
    )

    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        CharacterRanks.empty(not_found=True),
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )
    not_found_key = CharacterCache._not_found_key("Scout", "ravencrest", "EU")
    cache._data[not_found_key].fetched_at = (
        time.time() - CharacterCache.NOT_FOUND_TTL_SECONDS - 1
    )

    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None
    assert cache.get("Scout", "ravencrest", "EU", 72, "HEALER") is None


def test_character_cache_raid_boss_details_round_trips_enabled_empty_difficulty(
    tmp_path,
):
    cache = CharacterCache(tmp_path)
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=True,
    )

    stored = cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _raid_boss_rows(),
        role="DAMAGER",
        metric_preferences=prefs,
    )

    loaded = CharacterCache(tmp_path)
    result = loaded.get_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=prefs,
    )

    assert stored is True
    assert result == {
        "H": [],
        "M": [
            {
                "encounter_id": 3470,
                "name": "Nek'zali the Soulcoiler",
                "overall": pytest.approx(46.2),
                "ilvl": pytest.approx(68.4),
            }
        ],
    }


def test_character_cache_raid_boss_details_reuses_broader_scope_for_narrow_request(
    tmp_path,
):
    cache = CharacterCache(tmp_path)
    broad = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )
    narrow = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _raid_boss_rows(),
        role="DAMAGER",
        metric_preferences=broad,
    )

    loaded = CharacterCache(tmp_path)
    result = loaded.get_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=narrow,
    )

    assert result == _raid_boss_rows()


def test_character_cache_scoped_reads_do_not_scan_unrelated_entries(tmp_path):
    class LookupOnlyCacheData(dict):
        def items(self):
            raise AssertionError("scoped cache lookup scanned all entries")

    cache = CharacterCache(tmp_path)
    broad = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )
    narrow = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        metric_preferences=broad,
    )
    cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _raid_boss_rows(),
        role="DAMAGER",
        metric_preferences=broad,
    )
    cache._data.update(
        {
            f"EU:other-realm:other-{index}:71:DPS:mp1.n0.h0.m0": entry
            for index, entry in enumerate(tuple(cache._data.values()) * 20)
        }
    )
    cache._data = LookupOnlyCacheData(cache._data)

    ranks = cache.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=narrow,
    )
    details = cache.get_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=narrow,
    )

    assert ranks is not None
    assert ranks.raid_heroic == pytest.approx(22.0)
    assert details == {"H": []}


def test_character_cache_not_found_evicts_raid_boss_detail_entries(tmp_path):
    cache = CharacterCache(tmp_path)
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _raid_boss_rows(),
        role="DAMAGER",
        metric_preferences=prefs,
    )

    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        CharacterRanks.empty(not_found=True),
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )

    assert (
        cache.get_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DAMAGER",
            metric_preferences=prefs,
        )
        is None
    )


def test_character_cache_stale_generation_rejects_raid_boss_detail_put(tmp_path):
    cache = CharacterCache(tmp_path)
    old_generation = cache.generation
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )

    cache.clear()
    stored = cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _raid_boss_rows(),
        role="DAMAGER",
        metric_preferences=prefs,
        expected_generation=old_generation,
    )

    assert stored is False
    assert (
        cache.get_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DAMAGER",
            metric_preferences=prefs,
        )
        is None
    )


def test_character_cache_raid_boss_details_sanitizes_malformed_disk_rows(tmp_path):
    cache = CharacterCache(tmp_path)
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )
    cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _raid_boss_rows(),
        role="DAMAGER",
        metric_preferences=prefs,
    )
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    raid_key = next(key for key in raw["entries"] if key.startswith("rb:"))
    raw["entries"][raid_key]["raid_boss_details"] = {
        "N": "not-a-list",
        "H": [
            "not-a-row",
            {"encounter_id": 0, "name": "Skipped", "overall": 90, "ilvl": 90},
            {
                "encounter_id": 3445,
                "name": " Entombed Sentinels ",
                "overall": "93.5",
                "ilvl": True,
            },
            {
                "encounter_id": 3455,
                "name": "No Percentile",
                "overall": None,
                "ilvl": None,
            },
        ],
        "M": [
            {
                "encounter_id": 3470,
                "name": "Nek'zali the Soulcoiler",
                "overall": float("inf"),
                "ilvl": "68.4",
            }
        ],
        "LFR": [
            {
                "encounter_id": 9999,
                "name": "Ignored Difficulty",
                "overall": 100,
                "ilvl": 100,
            }
        ],
    }
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)
    result = loaded.get_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=prefs,
    )

    assert result == {
        "N": [],
        "H": [
            {
                "encounter_id": 3445,
                "name": "Entombed Sentinels",
                "overall": pytest.approx(93.5),
                "ilvl": None,
            }
        ],
        "M": [
            {
                "encounter_id": 3470,
                "name": "Nek'zali the Soulcoiler",
                "overall": None,
                "ilvl": pytest.approx(68.4),
            }
        ],
    }


def test_character_cache_not_found_respects_ttl_override(tmp_path):
    cache = CharacterCache(tmp_path, ttl_seconds=1)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        CharacterRanks.empty(not_found=True),
        role="DAMAGER",
    )
    key = CharacterCache._not_found_key("Scout", "ravencrest", "EU")
    cache._data[key].fetched_at = time.time() - 2

    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_positive_put_clears_prior_not_found(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        CharacterRanks.empty(not_found=True),
        role="DAMAGER",
    )

    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )

    key = CharacterCache._not_found_key("Scout", "ravencrest", "EU")
    assert key not in cache._data
    result = cache.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=MetricPreferences(),
    )
    assert result is not None
    assert result.not_found is False
    assert result.raid_heroic == pytest.approx(22.0)


def test_character_cache_stale_generation_rejects_not_found_put(tmp_path):
    cache = CharacterCache(tmp_path)
    old_generation = cache.generation

    cache.clear()
    stored = cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        CharacterRanks.empty(not_found=True),
        role="DAMAGER",
        expected_generation=old_generation,
    )

    assert stored is False
    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None
    assert not cache._path.exists()


def test_character_cache_prefers_exact_scope_over_broader_scope(tmp_path):
    cache = CharacterCache(tmp_path)
    broad = _ranks()
    exact = _ranks()
    exact.raid_heroic = 44.0
    narrow = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        broad,
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        exact,
        role="DAMAGER",
        metric_preferences=narrow,
    )

    loaded = CharacterCache(tmp_path)
    result = loaded.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=narrow,
    )

    assert result is not None
    assert result.raid_heroic == pytest.approx(44.0)


def test_character_cache_tie_breaks_same_timestamp_broader_scopes(tmp_path):
    cache = CharacterCache(tmp_path)
    normal_heroic = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=False,
    )
    heroic_mythic = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=True,
    )
    requested = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    first = _ranks()
    first.raid_heroic = 31.0
    second = _ranks()
    second.raid_heroic = 32.0
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        first,
        role="DAMAGER",
        metric_preferences=normal_heroic,
    )
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        second,
        role="DAMAGER",
        metric_preferences=heroic_mythic,
    )
    same_time = time.time()
    for entry in cache._data.values():
        entry.fetched_at = same_time

    result = cache.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=requested,
    )

    assert result is not None
    assert result.raid_heroic in {31.0, 32.0}


def test_character_cache_prefers_newest_covering_scope_when_exact_missing(tmp_path):
    cache = CharacterCache(tmp_path)
    normal_heroic = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=False,
    )
    all_metrics = MetricPreferences()
    requested = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    older = _ranks()
    older.raid_heroic = 31.0
    newer = _ranks()
    newer.raid_heroic = 64.0
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        older,
        role="DAMAGER",
        metric_preferences=normal_heroic,
    )
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        newer,
        role="DAMAGER",
        metric_preferences=all_metrics,
    )
    now = time.time()
    for key, entry in cache._data.items():
        preferences_key = key.rsplit(":", 1)[-1]
        if preferences_key == normal_heroic.cache_key():
            entry.fetched_at = now - 60 * 60
        elif preferences_key == all_metrics.cache_key():
            entry.fetched_at = now

    result = cache.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=requested,
    )

    assert result is not None
    assert result.raid_heroic == pytest.approx(64.0)


@pytest.mark.parametrize("cache_kind", ["ranks", "raid_boss_details"])
@pytest.mark.parametrize(
    ("exact_age", "broader_age", "expected_value"),
    [
        (60 * 60, 0, 64.0),
        (0, 60 * 60, 31.0),
        (0, 0, 31.0),
    ],
)
def test_character_cache_orders_exact_and_covering_scopes_by_freshness(
    tmp_path: Path,
    cache_kind: str,
    exact_age: int,
    broader_age: int,
    expected_value: float,
):
    cache = CharacterCache(tmp_path)
    exact = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=False,
    )
    broader = MetricPreferences()

    if cache_kind == "ranks":
        exact_ranks = _ranks()
        exact_ranks.raid_heroic = 31.0
        broader_ranks = _ranks()
        broader_ranks.raid_heroic = 64.0
        cache.put(
            "Scout",
            "ravencrest",
            "EU",
            71,
            exact_ranks,
            role="DAMAGER",
            metric_preferences=exact,
        )
        cache.put(
            "Scout",
            "ravencrest",
            "EU",
            71,
            broader_ranks,
            role="DAMAGER",
            metric_preferences=broader,
        )
    else:

        def rows(overall: float) -> dict[str, list[dict[str, object]]]:
            return {
                "H": [
                    {
                        "encounter_id": 3470,
                        "name": "Nek'zali the Soulcoiler",
                        "overall": overall,
                        "ilvl": overall,
                    }
                ]
            }

        cache.put_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            rows(31.0),
            role="DAMAGER",
            metric_preferences=exact,
        )
        cache.put_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            rows(64.0),
            role="DAMAGER",
            metric_preferences=broader,
        )

    now = time.time()
    for key, entry in cache._data.items():
        scope_key = key.rsplit(":", 1)[-1]
        if scope_key == exact.cache_key():
            entry.fetched_at = now - exact_age
        elif scope_key == broader.cache_key():
            entry.fetched_at = now - broader_age
        if cache_kind == "raid_boss_details":
            # These backdated observations model persisted history; they have
            # no live causal publication order in the current cache session.
            entry.publication_epoch = 0
            entry.raid_boss_publication_epochs = None

    if cache_kind == "ranks":
        result = cache.get(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DAMAGER",
            metric_preferences=exact,
        )
        assert result is not None
        actual_value = result.raid_heroic
    else:
        result = cache.get_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DAMAGER",
            metric_preferences=exact,
        )
        assert result is not None
        actual_value = result["H"][0]["overall"]

    assert actual_value == pytest.approx(expected_value)


def test_character_cache_ignores_malformed_scope_key_entries(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    valid_key = CharacterCache._key("Scout", "ravencrest", "EU", 71, "DAMAGER")
    raw["entries"][
        "EU:ravencrest:scout:71:DPS:not-a-preference-key"
    ] = raw["entries"].pop(valid_key)
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)
    result = loaded.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=MetricPreferences(mplus=False),
    )

    assert result is None


def test_character_cache_discards_previous_version_entries(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    assert raw["__version__"] == _CACHE_VERSION
    raw["__version__"] = _CACHE_VERSION - 1
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_persists_current_query_fingerprint(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    raw = json.loads(cache._path.read_text(encoding="utf-8"))

    assert raw["__query_fingerprint__"] == wcl_mod._character_cache_query_fingerprint()


def test_character_cache_discards_entries_without_query_fingerprint(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    raw.pop("__query_fingerprint__")
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_quarantines_corrupt_file(tmp_path, caplog):
    cache_path = tmp_path / "character-cache.json"
    cache_path.write_text("{bad", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="applicant_scout.wcl"):
        cache = CharacterCache(tmp_path)

    assert cache._data == {}
    backups = list(tmp_path.glob("character-cache.json.corrupt-*"))
    assert len(backups) == 1
    assert not cache_path.exists()
    assert "corrupt" in caplog.text.lower()


def test_character_cache_keeps_file_on_query_fingerprint_mismatch(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    raw.pop("__query_fingerprint__")
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None
    assert cache._path.exists()
    assert list(tmp_path.glob("character-cache.json.corrupt-*")) == []


@pytest.mark.parametrize(
    ("constant_name", "replacement"),
    [
        ("SEASON_NAME", f"{wcl_mod.SEASON_NAME} rollover"),
        ("CURRENT_MPLUS_ZONE_ID", wcl_mod.CURRENT_MPLUS_ZONE_ID + 1),
        ("CURRENT_RAID_ZONE_ID", wcl_mod.CURRENT_RAID_ZONE_ID + 1),
        (
            "CURRENT_RAID_ENCOUNTER_ZONE_IDS",
            (*wcl_mod.CURRENT_RAID_ENCOUNTER_ZONE_IDS, 999_000),
        ),
        (
            "MPLUS_ENCOUNTERS",
            [*wcl_mod.MPLUS_ENCOUNTERS, ("future", 999_001, "Future Dungeon")],
        ),
        (
            "CURRENT_RAID_ENCOUNTERS",
            [
                *wcl_mod.CURRENT_RAID_ENCOUNTERS,
                ("future", 999_002, "Future Raid Boss"),
            ],
        ),
    ],
)
def test_character_cache_discards_rank_and_boss_entries_when_query_shape_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    constant_name: str,
    replacement: object,
):
    preferences = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        metric_preferences=preferences,
    )
    cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        {
            "M": [
                {
                    "encounter_id": CURRENT_RAID_ENCOUNTERS[0][1],
                    "name": CURRENT_RAID_ENCOUNTERS[0][2],
                    "overall": 91.0,
                    "ilvl": 83.0,
                }
            ]
        },
        role="DAMAGER",
        metric_preferences=preferences,
    )

    monkeypatch.setattr(wcl_mod, constant_name, replacement)
    loaded = CharacterCache(tmp_path)

    assert (
        loaded.get(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DAMAGER",
            metric_preferences=preferences,
        )
        is None
    )
    assert (
        loaded.get_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DAMAGER",
            metric_preferences=preferences,
        )
        is None
    )


def test_character_cache_failed_replace_preserves_previous_disk_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    before = cache._path.read_text(encoding="utf-8")

    def fail_replace(_src: object, _dst: object) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(atomic_io.os, "replace", fail_replace)

    cache.put("Other", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    assert cache._path.read_text(encoding="utf-8") == before
    assert cache.get("Other", "ravencrest", "EU", 71, "DAMAGER") is not None
    loaded = CharacterCache(tmp_path)
    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is not None
    assert loaded.get("Other", "ravencrest", "EU", 71, "DAMAGER") is None
    assert list(tmp_path.glob(".character-cache.json.*.tmp")) == []


def test_character_cache_saves_private_file_mode(monkeypatch: pytest.MonkeyPatch, tmp_path):
    cache = CharacterCache(tmp_path)
    calls: list[tuple[object, int]] = []
    path_type = type(cache._path)
    original_chmod = path_type.chmod

    def record_chmod(self, mode: int) -> None:
        calls.append((self, mode))
        original_chmod(self, mode)

    monkeypatch.setattr(atomic_io, "_is_windows", lambda: False)
    monkeypatch.setattr(path_type, "chmod", record_chmod)

    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    assert (cache._path, stat.S_IRUSR | stat.S_IWUSR) in calls
    assert (cache._path.parent, stat.S_IRWXU) in calls
    assert {mode for _path, mode in calls} <= {
        stat.S_IRUSR | stat.S_IWUSR,
        stat.S_IRWXU,
    }


def test_character_cache_applies_private_mode_to_existing_cache_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache_file = tmp_path / "character-cache.json"
    cache_file.write_text(
        json.dumps({"__version__": _CACHE_VERSION, "entries": {}}),
        encoding="utf-8",
    )
    calls: list[tuple[object, int]] = []
    path_type = type(cache_file)
    original_chmod = path_type.chmod

    def record_chmod(self, mode: int) -> None:
        calls.append((self, mode))
        original_chmod(self, mode)

    monkeypatch.setattr(path_type, "chmod", record_chmod)

    CharacterCache(tmp_path)

    assert (cache_file, stat.S_IRUSR | stat.S_IWUSR) in calls


def test_character_cache_private_mode_failure_does_not_break_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path)
    calls: list[object] = []

    def fail_chmod(self, _mode: int) -> None:
        calls.append(self)
        raise PermissionError("policy")

    monkeypatch.setattr(atomic_io, "_is_windows", lambda: False)
    monkeypatch.setattr(type(cache._path), "chmod", fail_chmod)

    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    assert cache._path.exists()
    assert any(path == cache._path for path in calls)


def test_character_cache_load_prunes_expired_positive_and_not_found_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    now = 1_000_000.0
    monkeypatch.setattr(wcl_mod.time, "time", lambda: now)
    fresh_key = CharacterCache._key("Fresh", "ravencrest", "EU", 71, "DAMAGER")
    expired_key = CharacterCache._key("Expired", "ravencrest", "EU", 71, "DAMAGER")
    fresh_not_found_key = CharacterCache._not_found_key("Missing", "ravencrest", "EU")
    expired_not_found_key = CharacterCache._not_found_key("Gone", "ravencrest", "EU")
    cache_file = tmp_path / "character-cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "__version__": _CACHE_VERSION,
                "__query_fingerprint__": wcl_mod._character_cache_query_fingerprint(),
                "entries": {
                    fresh_key: {
                        "fetched_at": now - 60,
                        "ranks": _ranks().__dict__,
                    },
                    expired_key: {
                        "fetched_at": now - CharacterCache.TTL_SECONDS - 1,
                        "ranks": _ranks().__dict__,
                    },
                    fresh_not_found_key: {
                        "fetched_at": now - 60,
                        "ranks": CharacterRanks.empty(not_found=True).__dict__,
                    },
                    expired_not_found_key: {
                        "fetched_at": now - CharacterCache.NOT_FOUND_TTL_SECONDS - 1,
                        "ranks": CharacterRanks.empty(not_found=True).__dict__,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    loaded = CharacterCache(tmp_path)

    assert fresh_key in loaded._data
    assert fresh_not_found_key in loaded._data
    assert expired_key not in loaded._data
    assert expired_not_found_key not in loaded._data


def test_character_cache_save_prunes_expired_entries_before_persisting(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    now = 1_000_000.0
    monkeypatch.setattr(wcl_mod.time, "time", lambda: now)
    cache = CharacterCache(tmp_path)
    cache.put("Old", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    old_key = CharacterCache._key("Old", "ravencrest", "EU", 71, "DAMAGER")
    cache._data[old_key].fetched_at = now - CharacterCache.TTL_SECONDS - 1

    cache.put("Fresh", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    fresh_key = CharacterCache._key("Fresh", "ravencrest", "EU", 71, "DAMAGER")
    assert old_key not in raw["entries"]
    assert fresh_key in raw["entries"]


def test_character_cache_deferred_save_batches_puts_until_flush(tmp_path):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=60.0)

    cache.put("One", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    cache.put("Two", "ravencrest", "EU", 72, _ranks(), role="DAMAGER")

    assert not cache._path.exists()
    assert cache.get("One", "ravencrest", "EU", 71, "DAMAGER") is not None
    assert cache.get("Two", "ravencrest", "EU", 72, "DAMAGER") is not None

    cache.flush()

    loaded = CharacterCache(tmp_path)
    assert loaded.get("One", "ravencrest", "EU", 71, "DAMAGER") is not None
    assert loaded.get("Two", "ravencrest", "EU", 72, "DAMAGER") is not None


def test_character_cache_get_is_not_blocked_by_slow_snapshot_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    write_started = threading.Event()
    release_write = threading.Event()
    writer_done = threading.Event()
    getter_done = threading.Event()
    getter_result: list[CharacterRanks | None] = []

    def slow_atomic_write_text(*_args, **_kwargs) -> None:
        write_started.set()
        assert release_write.wait(2.0)

    monkeypatch.setattr(wcl_mod, "atomic_write_text", slow_atomic_write_text)

    def writer() -> None:
        try:
            cache.put("Other", "ravencrest", "EU", 72, _ranks(), role="DAMAGER")
        finally:
            writer_done.set()

    def getter() -> None:
        getter_result.append(cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER"))
        getter_done.set()

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    assert write_started.wait(1.0)

    getter_thread = threading.Thread(target=getter)
    getter_thread.start()
    try:
        assert getter_done.wait(0.25), "cache get blocked behind slow disk write"
    finally:
        release_write.set()
        writer_done.wait(1.0)
        writer_thread.join(timeout=1.0)
        getter_thread.join(timeout=1.0)

    assert getter_result and getter_result[0] is not None


def test_character_cache_stale_slow_snapshot_write_cannot_overwrite_newer_put(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    original_write = wcl_mod.atomic_write_text
    first_write_started = threading.Event()
    release_first_write = threading.Event()
    call_lock = threading.Lock()
    call_count = 0

    def slow_first_write(path, text, *, private=False) -> None:
        nonlocal call_count
        with call_lock:
            call_count += 1
            is_first = call_count == 1
        if is_first:
            first_write_started.set()
            assert release_first_write.wait(2.0)
        original_write(path, text, private=private)

    monkeypatch.setattr(wcl_mod, "atomic_write_text", slow_first_write)

    first_done = threading.Event()
    second_done = threading.Event()

    def put_first() -> None:
        try:
            cache.put("One", "ravencrest", "EU", 72, _ranks(), role="DAMAGER")
        finally:
            first_done.set()

    def put_second() -> None:
        try:
            cache.put("Two", "ravencrest", "EU", 73, _ranks(), role="DAMAGER")
        finally:
            second_done.set()

    first_thread = threading.Thread(target=put_first)
    first_thread.start()
    assert first_write_started.wait(1.0)
    second_thread = threading.Thread(target=put_second)
    second_thread.start()
    deadline = time.monotonic() + 1.0
    while cache.get("Two", "ravencrest", "EU", 73, "DAMAGER") is None:
        assert time.monotonic() < deadline, "second put was not accepted"
        time.sleep(0.01)
    close_result: list[bool] = []
    close_thread = threading.Thread(target=lambda: close_result.append(cache.close()))
    close_thread.start()
    release_first_write.set()
    assert first_done.wait(1.0)
    assert second_done.wait(1.0)
    first_thread.join(timeout=1.0)
    second_thread.join(timeout=1.0)
    close_thread.join(timeout=1.0)

    assert close_result == [True]
    loaded = CharacterCache(tmp_path)
    assert loaded.get("One", "ravencrest", "EU", 72, "DAMAGER") is not None
    assert loaded.get("Two", "ravencrest", "EU", 73, "DAMAGER") is not None


def test_character_cache_deferred_flush_keeps_dirty_after_save_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=60.0)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    def fail_replace(_src, _dst) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(atomic_io.os, "replace", fail_replace)

    cache.flush()

    assert cache._dirty is True
    assert not cache._path.exists()
    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is not None


def test_character_cache_deferred_flush_retries_after_transient_save_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=60.0)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    original_replace = atomic_io.os.replace
    calls = 0

    def fail_once(src, dst) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("locked")
        original_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", fail_once)

    cache.flush()
    cache.flush()

    assert calls == 2
    assert cache._dirty is False
    loaded = CharacterCache(tmp_path)
    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is not None


def test_character_cache_close_waits_for_active_deferred_writer_and_persists(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=0.0)
    original_write = wcl_mod.atomic_write_text
    write_started = threading.Event()
    release_write = threading.Event()
    close_done = threading.Event()
    close_result: list[bool] = []

    def slow_write(path, text, *, private=False) -> None:
        write_started.set()
        assert release_write.wait(2.0)
        original_write(path, text, private=private)

    monkeypatch.setattr(wcl_mod, "atomic_write_text", slow_write)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    assert write_started.wait(1.0)

    def close_cache() -> None:
        try:
            close_result.append(cache.close())
        finally:
            close_done.set()

    closer = threading.Thread(target=close_cache)
    closer.start()
    try:
        assert not close_done.wait(0.1), "close returned while cache writer was active"
    finally:
        release_write.set()
        assert close_done.wait(2.0)
        closer.join(timeout=1.0)

    assert close_result == [True]
    loaded = CharacterCache(tmp_path)
    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is not None


def test_character_cache_close_retries_active_writer_failure_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=0.0)
    original_write = wcl_mod.atomic_write_text
    write_started = threading.Event()
    release_write = threading.Event()
    close_done = threading.Event()
    close_result: list[bool] = []
    calls = 0

    def fail_first_write(path, text, *, private=False) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            write_started.set()
            assert release_write.wait(2.0)
            raise PermissionError("locked")
        original_write(path, text, private=private)

    monkeypatch.setattr(wcl_mod, "atomic_write_text", fail_first_write)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    assert write_started.wait(1.0)

    def close_cache() -> None:
        try:
            close_result.append(cache.close())
        finally:
            close_done.set()

    closer = threading.Thread(target=close_cache)
    closer.start()
    try:
        assert not close_done.wait(0.1), "close returned while cache writer was active"
    finally:
        release_write.set()
        assert close_done.wait(2.0)
        closer.join(timeout=1.0)

    assert calls == 2
    assert close_result == [True]
    loaded = CharacterCache(tmp_path)
    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is not None


def test_character_cache_close_waits_for_accepted_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    original_unlink = wcl_mod.Path.unlink
    clear_started = threading.Event()
    release_clear = threading.Event()
    clear_done = threading.Event()
    close_done = threading.Event()
    clear_result: list[bool] = []
    close_result: list[bool] = []

    def slow_unlink(path, *args, **kwargs):
        if path == cache._path:
            clear_started.set()
            assert release_clear.wait(2.0)
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(wcl_mod.Path, "unlink", slow_unlink)

    def clear_cache() -> None:
        try:
            clear_result.append(cache.clear())
        finally:
            clear_done.set()

    def close_cache() -> None:
        try:
            close_result.append(cache.close())
        finally:
            close_done.set()

    clearer = threading.Thread(target=clear_cache)
    closer = threading.Thread(target=close_cache)
    clearer.start()
    assert clear_started.wait(1.0)
    closer.start()
    try:
        assert not close_done.wait(0.1), "close returned while clear was active"
    finally:
        release_clear.set()
        assert clear_done.wait(2.0)
        assert close_done.wait(2.0)
        clearer.join(timeout=1.0)
        closer.join(timeout=1.0)

    assert clear_result == [True]
    assert close_result == [True]
    loaded = CharacterCache(tmp_path)
    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_close_retries_failed_clear_persistence(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    original_unlink = wcl_mod.Path.unlink
    original_write = wcl_mod.atomic_write_text
    write_calls = 0

    def fail_cache_unlink(path, *args, **kwargs):
        if path == cache._path:
            raise PermissionError("locked")
        return original_unlink(path, *args, **kwargs)

    def fail_first_write(path, text, *, private=False) -> None:
        nonlocal write_calls
        write_calls += 1
        if write_calls == 1:
            raise PermissionError("locked")
        original_write(path, text, private=private)

    monkeypatch.setattr(wcl_mod.Path, "unlink", fail_cache_unlink)
    monkeypatch.setattr(wcl_mod, "atomic_write_text", fail_first_write)

    assert cache.clear() is False
    assert cache._dirty is True
    assert cache.close() is True

    assert write_calls == 2
    loaded = CharacterCache(tmp_path)
    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_close_bounds_persistent_write_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=60.0)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    calls = 0

    def fail_write(_path, _text, *, private=False) -> None:
        nonlocal calls
        calls += 1
        raise PermissionError("locked")

    monkeypatch.setattr(wcl_mod, "atomic_write_text", fail_write)

    assert cache.close() is False
    assert cache.close() is False

    assert calls == 2
    assert cache._dirty is True
    assert cache._save_timer is None


def test_character_cache_close_rejects_late_puts(tmp_path):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=60.0)

    assert cache.close() is True
    assert cache.close() is True
    assert (
        cache.put("Late", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
        is False
    )
    assert (
        cache.put_raid_boss_details(
            "Late",
            "ravencrest",
            "EU",
            71,
            {},
            role="DAMAGER",
        )
        is False
    )
    assert cache.clear() is False
    assert not cache._path.exists()


def test_character_cache_clear_cancels_deferred_save(tmp_path):
    cache = CharacterCache(tmp_path, defer_saves=True, save_debounce_seconds=60.0)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    cache.clear()
    cache.flush()

    assert not cache._path.exists()
    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_ttl_override_is_instance_local(tmp_path):
    short_cache = CharacterCache(tmp_path / "short", ttl_seconds=1)
    default_cache = CharacterCache(tmp_path / "default")

    for cache in (short_cache, default_cache):
        cache._path.parent.mkdir(parents=True, exist_ok=True)
        cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    key = CharacterCache._key("Scout", "ravencrest", "EU", 71, "DAMAGER")
    stale_time = time.time() - 2
    short_cache._data[key].fetched_at = stale_time
    default_cache._data[key].fetched_at = stale_time

    assert short_cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None
    assert default_cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is not None
    assert CharacterCache.TTL_SECONDS == 12 * 60 * 60


@pytest.mark.parametrize("invalid_percentile", ["bad", pytest.param(10**400, id="oversized-integer")])
def test_character_cache_get_sanitizes_scalar_percentiles(tmp_path, invalid_percentile):
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        metric_preferences=MetricPreferences(),
    )
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    key = CharacterCache._key(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        MetricPreferences(),
    )
    ranks = raw["entries"][key]["ranks"]
    ranks.update(
        {
            "raid_normal": "88.5",
            "raid_heroic": True,
            "raid_mythic": "101",
            "raid_normal_median": float("nan"),
            "raid_heroic_median": invalid_percentile,
            "raid_mythic_median": "-1",
            "mplus_dps": "62",
            "mplus_hps": float("inf"),
            "mplus_dps_median": None,
            "mplus_hps_median": "0",
        }
    )
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)
    result = loaded.get(
        "Scout",
        "ravencrest",
        "EU",
        71,
        "DAMAGER",
        metric_preferences=MetricPreferences(),
    )

    assert result is not None
    assert result.raid_normal == pytest.approx(88.5)
    assert result.raid_heroic is None
    assert result.raid_mythic is None
    assert result.raid_normal_median is None
    assert result.raid_heroic_median is None
    assert result.raid_mythic_median is None
    assert result.mplus_dps == pytest.approx(62.0)
    assert result.mplus_hps is None
    assert result.mplus_dps_median is None
    assert result.mplus_hps_median == pytest.approx(0.0)
    assert raw["__version__"] == _CACHE_VERSION


def test_character_cache_ignores_non_utf8_cache_file(tmp_path):
    cache_file = tmp_path / "character-cache.json"
    cache_file.write_bytes(b"\xff\xfe\xfa")

    loaded = CharacterCache(tmp_path)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_clear_drops_memory_and_disk_entries(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    cache.clear()

    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None
    assert not cache._path.exists()


def test_character_cache_clear_rejects_stale_generation_put(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    old_generation = cache.generation

    cache.clear()
    stored = cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        expected_generation=old_generation,
    )

    assert stored is False
    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None
    assert not cache._path.exists()


def test_character_cache_clear_during_get_rejects_selected_stale_entry(
    monkeypatch, tmp_path
):
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
    )
    original_ranks_from_entry = cache._ranks_from_entry

    def clear_before_rebuild(entry):
        cache.clear()
        return original_ranks_from_entry(entry)

    monkeypatch.setattr(cache, "_ranks_from_entry", clear_before_rebuild)

    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_character_cache_put_accepts_current_generation_after_clear(tmp_path):
    cache = CharacterCache(tmp_path)
    old_generation = cache.generation

    cache.clear()
    current_generation = cache.generation
    stored = cache.put(
        "Scout",
        "ravencrest",
        "EU",
        71,
        _ranks(),
        role="DAMAGER",
        expected_generation=current_generation,
    )

    assert current_generation > old_generation
    assert stored is True
    assert cache.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is not None


def test_character_cache_get_discards_entries_missing_required_scalars(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    key = CharacterCache._key("Scout", "ravencrest", "EU", 71, "DAMAGER")
    del raw["entries"][key]["ranks"]["raid_heroic"]
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


@pytest.mark.parametrize("fetched_at", ["bad", pytest.param(10**400, id="oversized-integer")])
def test_character_cache_get_discards_entries_with_malformed_fetched_at(tmp_path, fetched_at):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    cache.put("Other", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    key = CharacterCache._key("Scout", "ravencrest", "EU", 71, "DAMAGER")
    raw["entries"][key]["fetched_at"] = fetched_at
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None
    assert loaded.get("Other", "ravencrest", "EU", 71, "DAMAGER") is not None


def test_character_cache_discards_v7_mixed_spec_raid_summary(tmp_path):
    prefs = MetricPreferences(mplus=False)
    cache = CharacterCache(tmp_path)
    cache.put(
        "Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER",
        metric_preferences=prefs,
    )
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    # The old cache already had spec IDs in its keys, but raid values inside
    # those entries were fetched for all specs and must not survive this fix.
    raw["__version__"] = 7
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path)

    assert loaded.get(
        "Scout", "ravencrest", "EU", 71, "DAMAGER", metric_preferences=prefs,
    ) is None


def test_character_cache_get_discards_entries_with_future_fetched_at(tmp_path):
    cache = CharacterCache(tmp_path)
    cache.put("Scout", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    raw = json.loads(cache._path.read_text(encoding="utf-8"))
    key = CharacterCache._key("Scout", "ravencrest", "EU", 71, "DAMAGER")
    raw["entries"][key]["fetched_at"] = time.time() + 365 * 24 * 60 * 60
    cache._path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = CharacterCache(tmp_path, ttl_seconds=1)

    assert loaded.get("Scout", "ravencrest", "EU", 71, "DAMAGER") is None


def test_fetch_character_ranks_rejects_non_dict_response():
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    client._http = _FakeHTTP(["not", "an", "object"])  # type: ignore[assignment]

    with pytest.raises(WCLApiError, match="Malformed WCL response"):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)


@pytest.mark.parametrize(
    "payload",
    [
        {"data": []},
        {"data": {"characterData": "oops"}},
        {},
        {"data": {"rateLimitData": {}}},
        {"data": {"characterData": {}}},
    ],
)
def test_fetch_character_ranks_rejects_malformed_nested_graphql_data(payload):
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match="Malformed WCL response") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)
    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_ranks_prioritizes_not_found_error_over_malformed_nested_data():
    payload = _wcl_payload(_character())
    payload["data"]["characterData"] = "oops"
    payload["errors"] = [{"message": "Could not find character"}]
    client, _http = _client_for_payload(payload)

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.not_found is True
    assert result.error == "Could not find character"
    assert client.last_quota is not None
    assert client.last_quota.points_spent == pytest.approx(10)


def test_fetch_character_ranks_prioritizes_graphql_error_over_malformed_nested_data():
    payload = _wcl_payload(_character())
    payload["data"]["characterData"] = "oops"
    payload["errors"] = [{"message": "proxy exploded"}]
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match="GraphQL error: proxy exploded") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL
    assert client.last_quota is not None
    assert client.last_quota.points_spent == pytest.approx(10)


def test_fetch_character_ranks_allows_explicit_character_null_as_not_found():
    client, _http = _client_for_payload(_wcl_payload(None))

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.not_found is True
    assert result.error == ""


def test_fetch_character_ranks_handles_graphql_error_without_data_as_not_found():
    client, _http = _client_for_payload(
        {"errors": [{"message": "Could not find character"}]}
    )

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.not_found is True
    assert result.error == "Could not find character"


def test_fetch_character_ranks_handles_graphql_error_without_data_as_graphql_error():
    client, _http = _client_for_payload({"data": None, "errors": [{"message": "boom"}]})

    with pytest.raises(WCLApiError, match="GraphQL error: boom") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL


def test_fetch_character_ranks_graphql_path_character_not_found_returns_not_found():
    client, _http = _client_for_payload(
        {
            "errors": [
                {
                    "message": "Not found",
                    "path": ["characterData", "character"],
                }
            ]
        }
    )

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.not_found is True
    assert result.error == "Not found"


@pytest.mark.parametrize(
    "message",
    [
        "Encounter not found",
        "Zone not found",
        "Server not found",
        "Could not find zone",
    ],
)
def test_fetch_character_ranks_graphql_non_character_not_found_raises_graphql(message):
    payload = _wcl_payload(_character())
    payload["errors"] = [{"message": message}]
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match=f"GraphQL error: {message}") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL
    assert client.last_quota is not None
    assert client.last_quota.points_spent == pytest.approx(10)


def test_fetch_character_ranks_graphql_non_character_not_found_without_data_raises_graphql():
    client, _http = _client_for_payload(
        {"data": None, "errors": [{"message": "Server not found"}]}
    )

    with pytest.raises(WCLApiError, match="GraphQL error: Server not found") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL


def test_fetch_character_ranks_mixed_graphql_errors_do_not_mask_config_error():
    payload = _wcl_payload(_character())
    payload["errors"] = [
        {"message": "Could not find character"},
        {"message": "Encounter not found"},
    ]
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match="GraphQL error: Encounter not found") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL


@pytest.mark.parametrize(
    ("errors", "expected_error", "not_found"),
    [
        (["boom"], "GraphQL error: boom", False),
        ([{"message": 123}], "GraphQL error: unknown error", False),
        ({"message": "proxy exploded"}, "GraphQL error: proxy exploded", False),
        ({"message": "could not find character"}, None, True),
    ],
)
def test_fetch_character_ranks_normalizes_malformed_graphql_errors(
    errors,
    expected_error,
    not_found,
):
    client, _http = _client_for_payload(_wcl_payload(None, errors=errors))

    if not_found:
        result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)
        assert result.not_found is True
        assert result.error == "could not find character"
        return

    with pytest.raises(WCLApiError, match=expected_error):
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)


def test_fetch_character_ranks_ignores_malformed_quota():
    payload = _wcl_payload(_character_with_empty_mplus())
    payload["data"]["rateLimitData"] = {
        "limitPerHour": "NaN",
        "pointsSpentThisHour": 10,
        "pointsResetIn": 300,
    }
    client, _http = _client_for_payload(payload)

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.not_found is False
    assert client.last_quota is None


def test_fetch_character_ranks_rejects_missing_enabled_raid_alias():
    character = _character_with_empty_mplus()
    del character["raidHeroic"]
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match="raidHeroic is missing") as exc:
        client.fetch_character_ranks(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=True,
                raid_mythic=False,
            ),
        )

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


@pytest.mark.parametrize(
    ("alias_value", "expected_message"),
    [
        (None, "raidHeroic is null"),
        ("bad", "raidHeroic is not an object"),
        ([], "raidHeroic is not an object"),
    ],
)
def test_fetch_character_ranks_rejects_malformed_enabled_raid_alias(
    alias_value,
    expected_message,
):
    character = _character_with_empty_mplus()
    character["raidHeroic"] = alias_value
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match=expected_message) as exc:
        client.fetch_character_ranks(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=True,
                raid_mythic=False,
            ),
        )

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_ranks_allows_empty_enabled_raid_alias_object():
    character = _character_with_empty_mplus()
    character["raidHeroic"] = {}
    client, _http = _client_for_payload(_wcl_payload(character))

    result = client.fetch_character_ranks(
        "Scout",
        "ravencrest",
        spec_id=71,
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=False,
        ),
    )

    assert result.error == ""
    assert result.raid_heroic is None
    assert result.raid_heroic_median is None


def test_fetch_character_ranks_allows_missing_disabled_raid_alias():
    character = _character_with_empty_mplus()
    del character["raidNormal"]
    client, _http = _client_for_payload(_wcl_payload(character))

    result = client.fetch_character_ranks(
        "Scout",
        "ravencrest",
        spec_id=71,
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=False,
        ),
    )

    assert result.error == ""
    assert result.raid_normal is None
    assert result.raid_heroic == pytest.approx(81.0)


def test_fetch_character_ranks_graphql_error_precedes_malformed_raid_alias():
    payload = _wcl_payload(
        _character_with_empty_mplus(raidHeroic=None),
        errors=[{"message": "Encounter not found"}],
    )
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match="GraphQL error: Encounter not found") as exc:
        client.fetch_character_ranks(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=True,
                raid_mythic=False,
            ),
        )

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL


def test_fetch_character_ranks_character_not_found_precedes_malformed_raid_alias():
    payload = _wcl_payload(
        _character_with_empty_mplus(raidHeroic=None),
        errors=[{"message": "Could not find character"}],
    )
    client, _http = _client_for_payload(payload)

    result = client.fetch_character_ranks(
        "Scout",
        "ravencrest",
        spec_id=71,
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=False,
        ),
    )

    assert result.not_found is True
    assert result.error == "Could not find character"


def test_fetch_character_raid_boss_details_graphql_error_without_data_raises_graphql():
    client, _http = _client_for_payload(
        {"data": None, "errors": [{"message": "Encounter not found"}]}
    )

    with pytest.raises(WCLApiError, match="GraphQL error: Encounter not found") as exc:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL


def test_fetch_character_raid_boss_details_character_not_found_without_data_returns_empty():
    client, _http = _client_for_payload(
        {"errors": [{"message": "Could not find character"}]}
    )

    result = client.fetch_character_raid_boss_details(
        "Scout",
        "ravencrest",
        spec_id=71,
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )

    assert result == {}


def test_fetch_character_raid_boss_details_rejects_missing_character_key():
    payload = _wcl_payload(None)
    del payload["data"]["characterData"]["character"]
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match="character key is missing") as exc:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
        )

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_raid_boss_details_allows_explicit_character_null():
    client, _http = _client_for_payload(_wcl_payload(None))

    result = client.fetch_character_raid_boss_details(
        "Scout",
        "ravencrest",
        spec_id=71,
        metric_preferences=MetricPreferences(mplus=False, raid_mythic=True),
    )

    assert result == {}


def test_fetch_character_raid_boss_details_rejects_missing_enabled_alias():
    character = _character_with_empty_raid_boss_details("M")
    del character["raid_m_nz_overall"]
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match="raid_m_nz_overall is missing") as exc:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=False,
                raid_mythic=True,
            ),
        )

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


@pytest.mark.parametrize(
    ("alias_value", "expected_message"),
    [
        (None, "raid_m_nz_ilvl is null"),
        ("bad", "raid_m_nz_ilvl is not an object"),
        ({"ranks": None}, "raid_m_nz_ilvl.ranks is not a list"),
        ({"ranks": "bad"}, "raid_m_nz_ilvl.ranks is not a list"),
        ({"error": "Provider failure", "ranks": []}, "raid_m_nz_ilvl.error is unexpected"),
        (
            {"error": "Provider failure", "ranks": [{"spec": "Arms", "rankPercent": 95}]},
            "raid_m_nz_ilvl.error is unexpected",
        ),
    ],
)
def test_fetch_character_raid_boss_details_rejects_malformed_enabled_alias(
    alias_value,
    expected_message,
):
    character = _character_with_empty_raid_boss_details(
        "M", raid_m_nz_ilvl=alias_value
    )
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match=expected_message) as exc:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=False,
                raid_mythic=True,
            ),
        )

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_raid_boss_details_allows_empty_enabled_boss_detail_ranks():
    client, _http = _client_for_payload(
        _wcl_payload(_character_with_empty_raid_boss_details("M"))
    )

    rows = client.fetch_character_raid_boss_details(
        "Scout",
        "ravencrest",
        spec_id=71,
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )

    assert rows == {}


def test_fetch_character_raid_boss_details_graphql_error_precedes_missing_detail_alias():
    character = _character_with_empty_raid_boss_details("M")
    del character["raid_m_nz_overall"]
    payload = _wcl_payload(character, errors=[{"message": "Encounter not found"}])
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match="GraphQL error: Encounter not found") as exc:
        client.fetch_character_raid_boss_details(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(
                mplus=False,
                raid_normal=False,
                raid_heroic=False,
                raid_mythic=True,
            ),
        )

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL


@pytest.mark.parametrize(
    ("alias_value", "expected_message"),
    [
        (None, "af is null"),
        ({}, "af.ranks is missing"),
        ({"ranks": None}, "af.ranks is not a list"),
        ({"ranks": "bad"}, "af.ranks is not a list"),
        ({"error": "Provider failure", "ranks": []}, "af.error is unexpected"),
        (
            {
                "error": "Provider failure",
                "ranks": [{"spec": "Arms", "rankPercent": 95, "bracketData": 10}],
            },
            "af.error is unexpected",
        ),
    ],
)
def test_fetch_character_ranks_rejects_malformed_mplus_alias_payload(
    alias_value,
    expected_message,
):
    character = _character_with_empty_mplus()
    character["af"] = alias_value
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match=expected_message) as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_ranks_classifies_private_rankings_as_restricted():
    character = _character_with_empty_mplus()
    private_payload = {
        "error": "You do not have permission to see this character's rankings."
    }
    for alias, _encounter_id, _dungeon_name in MPLUS_ENCOUNTERS:
        character[alias] = dict(private_payload)
    for alias in ("raidNormal", "raidHeroic", "raidMythic"):
        character[alias] = dict(private_payload)
    client, _http = _client_for_payload(_wcl_payload(character))

    result = client.fetch_character_ranks("Private", "antonidas", spec_id=62)

    assert result.not_found is False
    assert result.error == "Rankings are private on Warcraft Logs"
    assert result.error_kind == WCL_ERROR_RESTRICTED
    assert result.mplus_dps_breakdown == []


def test_fetch_character_ranks_classifies_prefixed_private_rankings_as_restricted():
    character = _character_with_empty_mplus()
    prefixed_payload = {
        "error": "Provider wrapper: You do not have permission to see this character's rankings."
    }
    for alias, _encounter_id, _dungeon_name in MPLUS_ENCOUNTERS:
        character[alias] = dict(prefixed_payload)
    for alias in ("raidNormal", "raidHeroic", "raidMythic"):
        character[alias] = dict(prefixed_payload)
    client, _http = _client_for_payload(_wcl_payload(character))

    result = client.fetch_character_ranks("Private", "antonidas", spec_id=62)

    assert result.not_found is False
    assert result.error == "Rankings are private on Warcraft Logs"
    assert result.error_kind == WCL_ERROR_RESTRICTED
    assert result.mplus_dps_breakdown == []


def test_fetch_character_ranks_does_not_hide_unknown_embedded_alias_error():
    character = _character_with_empty_mplus()
    character["af"] = {"error": "Unexpected provider failure"}
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match="af.ranks is missing") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_ranks_keeps_public_metrics_when_one_scope_is_private():
    character = _character_with_empty_mplus()
    character["af"] = {
        "error": "You do not have permission to see this character's rankings."
    }
    character["raidHeroic"] = {
        "bestPerformanceAverage": 81.0,
        "medianPerformanceAverage": 72.0,
    }
    client, _http = _client_for_payload(_wcl_payload(character))

    result = client.fetch_character_ranks(
        "Scout",
        "ravencrest",
        spec_id=71,
        metric_preferences=MetricPreferences(),
    )

    assert result.error == ""
    assert result.error_kind == ""
    assert result.raid_heroic == 81.0
    assert result.raid_heroic_median == 72.0
    assert result.mplus_dps_breakdown == []


def test_fetch_character_ranks_rejects_unknown_embedded_raid_error():
    character = _character_with_empty_mplus()
    character["raidHeroic"] = {"error": "Unexpected provider failure"}
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match="raidHeroic.error is unexpected") as exc:
        client.fetch_character_ranks(
            "Scout",
            "ravencrest",
            spec_id=71,
            metric_preferences=MetricPreferences(),
        )

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_ranks_rejects_missing_mplus_alias():
    character = _character_with_empty_mplus()
    del character["af"]
    client, _http = _client_for_payload(_wcl_payload(character))

    with pytest.raises(WCLApiError, match="af is missing") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_MALFORMED


def test_fetch_character_ranks_allows_empty_mplus_ranks_lists():
    client, _http = _client_for_payload(_wcl_payload(_character_with_empty_mplus()))

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.error == ""
    assert result.mplus_dps is None
    assert result.mplus_dps_breakdown == []


def test_fetch_character_ranks_graphql_error_precedes_malformed_mplus_alias():
    payload = _wcl_payload(
        _character_with_empty_mplus(aa={"ranks": "bad"}),
        errors=[{"message": "Encounter not found"}],
    )
    client, _http = _client_for_payload(payload)

    with pytest.raises(WCLApiError, match="GraphQL error: Encounter not found") as exc:
        client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert exc.value.error_kind == WCL_ERROR_GRAPHQL


def test_fetch_character_ranks_character_not_found_precedes_malformed_mplus_alias():
    payload = _wcl_payload(
        _character_with_empty_mplus(aa={"ranks": "bad"}),
        errors=[{"message": "Could not find character"}],
    )
    client, _http = _client_for_payload(payload)

    result = client.fetch_character_ranks("Scout", "ravencrest", spec_id=71)

    assert result.not_found is True
    assert result.error == "Could not find character"


def test_oauth_refresh_malformed_json_raises_wcl_auth_error(monkeypatch, tmp_path):
    oauth_http = _OAuthHTTP(_FakeResponse({}, json_error=ValueError("bad json")))
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="Malformed OAuth response"):
        auth.get_token()


def test_oauth_refresh_429_raises_retryable_rate_limited_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    oauth_http = _OAuthHTTP(_FakeResponse({"error": "slow down"}, status_code=429))
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="OAuth failed \\(HTTP 429\\)") as excinfo:
        auth.get_token()

    assert excinfo.value.error_kind == WCL_ERROR_RATE_LIMITED
    assert len(oauth_http.calls) == 1


def test_oauth_refresh_503_raises_retryable_server_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    oauth_http = _OAuthHTTP(_FakeResponse({"error": "unavailable"}, status_code=503))
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="OAuth failed \\(HTTP 503\\)") as excinfo:
        auth.get_token()

    assert excinfo.value.error_kind == WCL_ERROR_SERVER
    assert len(oauth_http.calls) == 1


def test_oauth_http_400_remains_non_retryable_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    oauth_http = _OAuthHTTP(_FakeResponse({"error": "bad client"}, status_code=400))
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="OAuth failed \\(HTTP 400\\)") as excinfo:
        auth.get_token()

    assert excinfo.value.error_kind == WCL_ERROR_AUTH
    assert str(excinfo.value) == "OAuth failed (HTTP 400)"


def test_oauth_malformed_200_is_classified_for_safe_status_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    oauth_http = _OAuthHTTP(_FakeResponse({}, json_error=ValueError("bad json")))
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="Malformed OAuth response") as excinfo:
        auth.get_token()

    assert excinfo.value.error_kind == WCL_ERROR_MALFORMED


def test_oauth_online_probe_bypasses_valid_cache_without_destroying_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    class _ProbeHTTP:
        def __init__(self):
            self.calls = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def post(self, *_args, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return _FakeResponse(
                    {"access_token": "cached-token", "expires_in": 3600}
                )
            raise httpx.ConnectError("offline")

    probe_http = _ProbeHTTP()
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: probe_http)
    auth = WCLAuth("client", "secret", tmp_path)

    assert auth.get_token() == "cached-token"
    with pytest.raises(httpx.ConnectError):
        auth.probe_online()

    assert auth.get_token() == "cached-token"
    assert probe_http.calls == 2


def test_oauth_http_503_preserves_existing_token_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    token_path = tmp_path / "token.json"
    token_path.write_text("old-token", encoding="utf-8")
    oauth_http = _OAuthHTTP(_FakeResponse({"error": "unavailable"}, status_code=503))
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError):
        auth.get_token()

    assert token_path.read_text(encoding="utf-8") == "old-token"


def test_oauth_http_503_status_wins_over_malformed_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    oauth_http = _OAuthHTTP(
        _FakeResponse({}, status_code=503, json_error=ValueError("bad json"))
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="OAuth failed \\(HTTP 503\\)") as excinfo:
        auth.get_token()

    assert excinfo.value.error_kind == WCL_ERROR_SERVER


def test_oauth_token_save_failure_preserves_previous_token_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    token_path = tmp_path / "token.json"
    token_path.write_text("old-token", encoding="utf-8")
    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "fresh-token", "expires_in": 3600})
    )

    def fail_replace(_src: object, _dst: object) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    monkeypatch.setattr(atomic_io.os, "replace", fail_replace)
    auth = WCLAuth("client", "secret", tmp_path)

    assert auth.get_token() == "fresh-token"
    assert token_path.read_text(encoding="utf-8") == "old-token"
    assert list(tmp_path.glob(".token.json.*.tmp")) == []


def test_oauth_token_delete_failure_logs_debug(tmp_path, monkeypatch, caplog):
    auth = WCLAuth("client", "secret", tmp_path)
    token_path = tmp_path / "token.json"
    token_path.write_text("stale-token", encoding="utf-8")

    def fail_unlink(*args, **kwargs):
        raise OSError("locked")

    monkeypatch.setattr(Path, "unlink", fail_unlink)

    with caplog.at_level(logging.DEBUG, logger="applicant_scout.wcl"):
        auth._delete_cached_token()

    assert "Could not delete cached OAuth token" in caplog.text
    assert token_path.exists()


def test_oauth_invalidate_after_parallel_refresh_forces_next_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    started = threading.Event()
    release = threading.Event()
    posts: list[int] = []
    results: list[str] = []

    class _OAuthClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def post(self, *args, **kwargs):
            call_index = len(posts)
            posts.append(call_index)
            if call_index == 0:
                started.set()
                assert release.wait(timeout=2.0)
                return _FakeResponse({"access_token": "refresh-token", "expires_in": 3600})
            return _FakeResponse({"access_token": "after-reset-token", "expires_in": 3600})

    monkeypatch.setattr(wcl_mod.httpx, "Client", _OAuthClient)
    auth = WCLAuth("client", "secret", tmp_path)

    refresh_thread = threading.Thread(target=lambda: results.append(auth.get_token()))
    refresh_thread.start()
    assert started.wait(timeout=2.0)

    try:
        invalidate_thread = threading.Thread(target=auth.invalidate)
        invalidate_thread.start()
        invalidate_thread.join(timeout=0.2)
        assert not invalidate_thread.is_alive()
    finally:
        release.set()
        refresh_thread.join(timeout=2.0)

    assert not refresh_thread.is_alive()
    assert results == ["refresh-token"]
    assert auth.get_token() == "after-reset-token"
    assert posts == [0, 1]


def test_retired_oauth_refresh_cannot_overwrite_new_owner_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    old_started = threading.Event()
    release_old = threading.Event()
    old_auth = WCLAuth("old-client", "old-secret", tmp_path)

    def old_request() -> wcl_mod._Token:
        old_started.set()
        assert release_old.wait(timeout=2.0)
        return wcl_mod._Token(
            "old-token",
            time.time() + 3600,
            wcl_mod._client_fingerprint("old-client", "old-secret"),
        )

    monkeypatch.setattr(old_auth, "_request_token", old_request)
    old_result: list[str] = []
    old_thread = threading.Thread(
        target=lambda: old_result.append(old_auth.get_token())
    )
    old_thread.start()
    assert old_started.wait(timeout=2.0)

    new_auth = WCLAuth("new-client", "new-secret", tmp_path)
    monkeypatch.setattr(
        new_auth,
        "_request_token",
        lambda: wcl_mod._Token(
            "new-token",
            time.time() + 3600,
            wcl_mod._client_fingerprint("new-client", "new-secret"),
        ),
    )
    assert new_auth.get_token() == "new-token"

    release_old.set()
    old_thread.join(timeout=2.0)
    assert not old_thread.is_alive()
    assert old_result == ["old-token"]
    saved = json.loads((tmp_path / "token.json").read_text(encoding="utf-8"))
    assert saved["access_token"] == "new-token"
    assert saved["client_fingerprint"] == wcl_mod._client_fingerprint(
        "new-client",
        "new-secret",
    )


def test_retired_oauth_invalidation_cannot_delete_new_owner_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    old_auth = WCLAuth("old-client", "old-secret", tmp_path)
    new_auth = WCLAuth("new-client", "new-secret", tmp_path)
    monkeypatch.setattr(
        new_auth,
        "_request_token",
        lambda: wcl_mod._Token(
            "new-token",
            time.time() + 3600,
            wcl_mod._client_fingerprint("new-client", "new-secret"),
        ),
    )
    assert new_auth.get_token() == "new-token"

    old_auth.invalidate()

    saved = json.loads((tmp_path / "token.json").read_text(encoding="utf-8"))
    assert saved["access_token"] == "new-token"


def test_new_oauth_owner_can_save_after_retired_owner_invalidates_in_flight(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    new_started = threading.Event()
    release_new = threading.Event()
    old_auth = WCLAuth("old-client", "old-secret", tmp_path)
    new_auth = WCLAuth("new-client", "new-secret", tmp_path)

    def new_request() -> wcl_mod._Token:
        new_started.set()
        assert release_new.wait(timeout=2.0)
        return wcl_mod._Token(
            "new-token",
            time.time() + 3600,
            wcl_mod._client_fingerprint("new-client", "new-secret"),
        )

    monkeypatch.setattr(new_auth, "_request_token", new_request)
    new_result: list[str] = []
    new_thread = threading.Thread(
        target=lambda: new_result.append(new_auth.get_token())
    )
    new_thread.start()
    assert new_started.wait(timeout=2.0)

    old_auth.invalidate()
    release_new.set()
    new_thread.join(timeout=2.0)

    assert not new_thread.is_alive()
    assert new_result == ["new-token"]
    saved = json.loads((tmp_path / "token.json").read_text(encoding="utf-8"))
    assert saved["access_token"] == "new-token"


def test_oauth_auth_applies_private_mode_to_existing_token_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps(
            {
                "access_token": "cached-token",
                "expires_at": time.time() + 3600,
                "client_fingerprint": wcl_mod._client_fingerprint("client", "secret"),
            }
        ),
        encoding="utf-8",
    )
    calls: list[tuple[object, int]] = []
    path_type = type(token_path)
    original_chmod = path_type.chmod

    def record_chmod(self, mode: int) -> None:
        calls.append((self, mode))
        original_chmod(self, mode)

    monkeypatch.setattr(path_type, "chmod", record_chmod)

    auth = WCLAuth("client", "secret", tmp_path)

    assert auth.get_token() == "cached-token"
    assert (token_path, stat.S_IRUSR | stat.S_IWUSR) in calls


def test_oauth_auth_private_mode_failure_does_not_break_cached_token_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps(
            {
                "access_token": "cached-token",
                "expires_at": time.time() + 3600,
                "client_fingerprint": wcl_mod._client_fingerprint("client", "secret"),
            }
        ),
        encoding="utf-8",
    )
    calls: list[object] = []

    def fail_chmod(self, _mode: int) -> None:
        calls.append(self)
        raise PermissionError("policy")

    monkeypatch.setattr(type(token_path), "chmod", fail_chmod)

    auth = WCLAuth("client", "secret", tmp_path)

    assert auth.get_token() == "cached-token"
    assert token_path in calls


def test_oauth_cached_token_ignored_for_different_client_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    token_path = tmp_path / "token.json"
    old_fingerprint = wcl_mod._client_fingerprint("old-client", "secret")
    token_path.write_text(
        json.dumps(
            {
                "access_token": "old-token",
                "expires_at": time.time() + 3600,
                "client_fingerprint": old_fingerprint,
            }
        ),
        encoding="utf-8",
    )

    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "fresh-token", "expires_in": 3600})
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("new-client", "secret", tmp_path)

    assert auth.get_token() == "fresh-token"


def test_oauth_new_owner_removes_retired_credential_token_without_refresh(tmp_path):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps(
            {
                "access_token": "old-token",
                "expires_at": time.time() + 3600,
                "client_fingerprint": wcl_mod._client_fingerprint(
                    "old-client",
                    "old-secret",
                ),
            }
        ),
        encoding="utf-8",
    )

    auth = WCLAuth("new-client", "new-secret", tmp_path)

    assert auth._token is None
    assert not token_path.exists()


def test_oauth_cached_token_ignored_for_same_client_different_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    token_path = tmp_path / "token.json"
    old_fingerprint = wcl_mod._client_fingerprint("client", "old-secret")
    token_path.write_text(
        json.dumps(
            {
                "access_token": "old-token",
                "expires_at": time.time() + 3600,
                "client_fingerprint": old_fingerprint,
            }
        ),
        encoding="utf-8",
    )

    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "fresh-token", "expires_in": 3600})
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "new-secret", tmp_path)

    assert auth.get_token() == "fresh-token"


def test_oauth_cached_token_without_fingerprint_is_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps({"access_token": "legacy-token", "expires_at": time.time() + 3600}),
        encoding="utf-8",
    )

    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "fresh-token", "expires_in": 3600})
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    assert auth.get_token() == "fresh-token"


@pytest.mark.parametrize(
    "access_token",
    [123, "", "   "],
)
def test_oauth_cached_token_invalid_access_token_is_ignored_and_refreshed(
    monkeypatch: pytest.MonkeyPatch, tmp_path, access_token
):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps(
            {
                "access_token": access_token,
                "expires_at": time.time() + 3600,
                "client_fingerprint": wcl_mod._client_fingerprint(
                    "client", "secret"
                ),
            }
        ),
        encoding="utf-8",
    )

    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "fresh-token", "expires_in": 3600})
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    assert auth.get_token() == "fresh-token"


@pytest.mark.parametrize(
    "expires_at",
    ["123", True, float("nan"), float("inf"), -1, pytest.param(10**400, id="oversized-integer")],
)
def test_oauth_cached_token_invalid_expires_at_is_ignored_and_refreshed(
    monkeypatch: pytest.MonkeyPatch, tmp_path, expires_at
):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps(
            {
                "access_token": "cached-token",
                "expires_at": expires_at,
                "client_fingerprint": wcl_mod._client_fingerprint(
                    "client", "secret"
                ),
            }
        ),
        encoding="utf-8",
    )

    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "fresh-token", "expires_in": 3600})
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    assert auth.get_token() == "fresh-token"


def test_oauth_refresh_invalid_expires_in_raises_wcl_auth_error(
    monkeypatch, tmp_path
):
    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "token", "expires_in": float("inf")})
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="invalid expires_in"):
        auth.get_token()


def test_oauth_refresh_huge_decimal_expires_in_raises_wcl_auth_error(
    monkeypatch, tmp_path
):
    oauth_http = _OAuthHTTP(
        _FakeResponse({"access_token": "token", "expires_in": "9" * 500})
    )
    monkeypatch.setattr(wcl_mod.httpx, "Client", lambda *args, **kwargs: oauth_http)
    auth = WCLAuth("client", "secret", tmp_path)

    with pytest.raises(WCLAuthError, match="invalid expires_in"):
        auth.get_token()
    assert not (tmp_path / "token.json").exists()


def test_dict_to_dungeon_perf_accepts_numeric_string_percentiles():
    result = _dict_to_dungeon_perf(
        {
            "name": "Pit of Saron",
            "parse_percent": "80.5",
            "median_percent": "62",
            "key_level": "14",
            "run_count": "3",
        }
    )

    assert result.name == "Pit of Saron"
    assert result.parse_percent == pytest.approx(80.5)
    assert result.median_percent == pytest.approx(62.0)
    assert result.key_level == 14
    assert result.run_count == 3


@pytest.mark.parametrize(
    ("bad_parse", "bad_median"),
    [
        (True, False),
        ("garbage", "101"),
        (float("nan"), float("inf")),
        (-1.0, 100.1),
    ],
)
def test_dict_to_dungeon_perf_rejects_malformed_percentiles(
    bad_parse,
    bad_median,
):
    result = _dict_to_dungeon_perf(
        {
            "name": "Skyreach",
            "parse_percent": bad_parse,
            "median_percent": bad_median,
            "key_level": 12,
            "run_count": 2,
        }
    )

    assert result.name == "Skyreach"
    assert result.parse_percent is None
    assert result.median_percent is None
    assert result.key_level == 12
    assert result.run_count == 2


def test_dict_to_dungeon_perf_malformed_key_run_fields_default_independently():
    result = _dict_to_dungeon_perf(
        {
            "name": "Bad Cache",
            "parse_percent": 75,
            "median_percent": 55,
            "key_level": "14.5",
            "run_count": True,
        }
    )

    assert result.parse_percent == pytest.approx(75.0)
    assert result.median_percent == pytest.approx(55.0)
    assert result.key_level == 0
    assert result.run_count == 0


def test_dict_to_dungeon_perf_rebuilds_nested_brackets_safely():
    result = _dict_to_dungeon_perf(
        {
            "name": "Skyreach",
            "parse_percent": 31,
            "median_percent": 31,
            "key_level": 20,
            "run_count": 1,
            "brackets": [
                {
                    "key_level": "16",
                    "parse_percent": "88",
                    "median_percent": "78",
                    "run_count": "2",
                },
                {
                    "key_level": "14.5",
                    "parse_percent": True,
                    "median_percent": 80,
                    "run_count": 1,
                },
            ],
        }
    )

    assert result.brackets == [
        KeyBracketPerf(
            key_level=16,
            parse_percent=88.0,
            median_percent=78.0,
            run_count=2,
        )
    ]


def test_headline_all_parse_none():
    breakdown = [
        DungeonPerf(
            name="A", parse_percent=None, median_percent=None, key_level=0, run_count=0
        )
    ]
    best, median = _compute_mplus_headline(breakdown)
    assert best is None
    assert median is None


def test_headline_all_runs_one_excludes_median():
    # All entries N=1 → median_avg None; best_avg still computed.
    breakdown = [
        _dp(best=80.0, median=80.0, runs=1),
        _dp(best=60.0, median=60.0, runs=1),
    ]
    best, median = _compute_mplus_headline(breakdown)
    assert best == pytest.approx(70.0)
    assert median is None


def test_headline_mixed_run_counts_keeps_median_unknown():
    # A headline pair must summarize the same dungeon population. The one
    # repeat-run dungeon cannot stand in for two single-run dungeons.
    breakdown = [
        DungeonPerf(
            name="A", parse_percent=80.0, median_percent=75.0, key_level=10, run_count=1
        ),
        DungeonPerf(
            name="B", parse_percent=90.0, median_percent=85.0, key_level=12, run_count=1
        ),
        DungeonPerf(
            name="C", parse_percent=70.0, median_percent=65.0, key_level=11, run_count=3
        ),
    ]
    best, median = _compute_mplus_headline(breakdown)
    assert best == pytest.approx((80.0 + 90.0 + 70.0) / 3)
    assert median is None


def test_headline_single_multi_run_entry():
    breakdown = [_dp(best=85.0, median=75.0, runs=2)]
    best, median = _compute_mplus_headline(breakdown)
    assert best == pytest.approx(85.0)
    assert median == pytest.approx(75.0)


def test_headline_default_constructed_dungeonperf_excluded():
    # Back-compat default DungeonPerf (run_count=0, median_percent=None) must
    # contribute to neither average. Pins behavior of the cache back-compat path.
    breakdown = [DungeonPerf(name="X", parse_percent=None)]
    best, median = _compute_mplus_headline(breakdown)
    assert best is None
    assert median is None


def test_current_raid_cache_preserves_spec_and_metric_role_isolation(tmp_path):
    broad = MetricPreferences(mplus=False)
    heroic = MetricPreferences(
        mplus=False, raid_normal=False, raid_heroic=True, raid_mythic=False,
    )
    cache = CharacterCache(tmp_path)
    entries = [(256, "HEALER", 46.2), (257, "HEALER", 99.0), (257, "DAMAGER", 30.0)]
    for spec_id, role, percentile in entries:
        cache.put(
            "Scout", "ravencrest", "EU", spec_id,
            replace(_ranks(), raid_heroic=percentile), role=role,
            metric_preferences=broad,
        )

    loaded = CharacterCache(tmp_path)
    for spec_id, role, percentile in entries:
        result = loaded.get(
            "Scout", "ravencrest", "EU", spec_id, role, metric_preferences=heroic,
        )
        assert result is not None
        assert result.raid_heroic == pytest.approx(percentile)
        assert result.raid_normal is None
        assert result.raid_mythic is None
    assert loaded.get(
        "Scout", "ravencrest", "EU", 258, "HEALER", metric_preferences=heroic,
    ) is None


def test_character_cache_load_caps_entries_with_oldest_eviction(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    now = 1_000_000.0
    monkeypatch.setattr(wcl_mod.time, "time", lambda: now)
    monkeypatch.setattr(CharacterCache, "MAX_ENTRIES", 3)
    entries = {
        CharacterCache._key(f"Name{i}", "ravencrest", "EU", 71, "DAMAGER"): {
            "fetched_at": now - (100 - i * 10),
            "ranks": _ranks().__dict__,
        }
        for i in range(5)
    }
    cache_file = tmp_path / "character-cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "__version__": _CACHE_VERSION,
                "__query_fingerprint__": wcl_mod._character_cache_query_fingerprint(),
                "entries": entries,
            }
        ),
        encoding="utf-8",
    )

    loaded = CharacterCache(tmp_path)

    assert len(loaded._data) == 3
    assert CharacterCache._key("Name0", "ravencrest", "EU", 71, "DAMAGER") not in loaded._data
    assert CharacterCache._key("Name1", "ravencrest", "EU", 71, "DAMAGER") not in loaded._data
    assert CharacterCache._key("Name4", "ravencrest", "EU", 71, "DAMAGER") in loaded._data


def test_character_cache_put_evicts_oldest_beyond_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    monkeypatch.setattr(CharacterCache, "MAX_ENTRIES", 2)
    cache = CharacterCache(tmp_path)

    cache.put("First", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    first_key = CharacterCache._key("First", "ravencrest", "EU", 71, "DAMAGER")
    cache._data[first_key].fetched_at -= 100
    cache.put("Second", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")
    cache.put("Third", "ravencrest", "EU", 71, _ranks(), role="DAMAGER")

    assert len(cache._data) == 2
    assert first_key not in cache._data


# ── P9 extracted seams: _resolve_raid_variables / _post_ranks_query /
# _ranks_from_graphql / wcl_cache_store ──────────────────────────────


def _raid_only_prefs() -> MetricPreferences:
    return MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=False,
    )


def test_resolve_raid_variables_includes_raid_keys_when_enabled():
    variables = _resolve_raid_variables(
        name="Name",
        server_slug="ravencrest",
        region_used="EU",
        raid_metric="dps",
        spec_name="Frost",
        metric_preferences=_raid_only_prefs(),
    )

    assert variables["name"] == "Name"
    assert variables["serverSlug"] == "ravencrest"
    assert variables["serverRegion"] == "EU"
    assert variables["raidMetric"] == "dps"
    assert variables["specName"] == "Frost"
    assert variables["raidZoneID"] == wcl_mod.CURRENT_RAID_ZONE_ID


def test_resolve_raid_variables_omits_raid_keys_when_disabled():
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=False,
    )
    variables = _resolve_raid_variables(
        name="Name",
        server_slug="ravencrest",
        region_used="US",
        raid_metric="dps",
        spec_name="Frost",
        metric_preferences=prefs,
    )

    assert variables == {
        "name": "Name",
        "serverSlug": "ravencrest",
        "serverRegion": "US",
    }


def test_post_ranks_query_returns_parsed_response_dict():
    payload = {"data": {"characterData": {"character": None}}}
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    client._http = _FakeHTTP(payload)  # type: ignore[assignment]

    data = client._post_ranks_query(
        client._auth,  # type: ignore[arg-type]
        0,
        {"query": "q", "variables": {}},
    )

    assert data == payload


def test_post_ranks_query_propagates_rate_limit_kind():
    client = WCLClient(_FakeAuth(), region="EU")  # type: ignore[arg-type]
    client._http.close()
    client._http = _FakeHTTP({"message": "slow down"}, 429)  # type: ignore[assignment]

    with pytest.raises(WCLApiError) as exc_info:
        client._post_ranks_query(
            client._auth,  # type: ignore[arg-type]
            0,
            {"query": "q", "variables": {}},
        )

    assert exc_info.value.error_kind == WCL_ERROR_RATE_LIMITED


def test_ranks_from_graphql_builds_raid_only_ranks():
    data = {
        "data": {
            "rateLimitData": {
                "limitPerHour": 3600,
                "pointsSpentThisHour": 10,
                "pointsResetIn": 300,
            },
            "characterData": {
                "character": {
                    "raidNormal": {
                        "bestPerformanceAverage": 80.0,
                        "medianPerformanceAverage": 70.0,
                    }
                }
            },
        },
        "errors": [],
    }

    ranks = _ranks_from_graphql(
        data,
        metric_preferences=_raid_only_prefs(),
        spec_name="Frost",
    )

    assert ranks.raid_normal == 80.0
    assert ranks.raid_normal_median == 70.0
    assert ranks.mplus_dps is None
    assert not ranks.not_found


def test_ranks_from_graphql_maps_explicit_null_character_to_not_found():
    ranks = _ranks_from_graphql(
        _wcl_payload(None),
        metric_preferences=_raid_only_prefs(),
        spec_name="Frost",
    )

    assert ranks.not_found


def test_ranks_from_graphql_rejects_missing_character_key():
    data = {"data": {"characterData": {}}, "errors": []}

    with pytest.raises(WCLApiError) as exc_info:
        _ranks_from_graphql(
            data,
            metric_preferences=_raid_only_prefs(),
            spec_name="Frost",
        )

    assert exc_info.value.error_kind == WCL_ERROR_MALFORMED


def test_ranks_from_graphql_classifies_private_raid_scope_as_restricted():
    data = {
        "data": {
            "characterData": {
                "character": {
                    "raidNormal": {"error": _PRIVATE_RANKINGS_PROVIDER_MESSAGE}
                }
            }
        },
        "errors": [],
    }

    ranks = _ranks_from_graphql(
        data,
        metric_preferences=_raid_only_prefs(),
        spec_name="Frost",
    )

    assert ranks.error_kind == WCL_ERROR_RESTRICTED
    assert not ranks.not_found


def _store_entry(
    fetched_at: float, ranks: dict | None = None
) -> wcl_store_mod._CacheEntry:
    return wcl_store_mod._CacheEntry(fetched_at=fetched_at, ranks=ranks)


def test_cache_store_put_and_get_round_trip_exact_scope():
    prefs = _raid_only_prefs()
    prefix = "EU:ravencrest:name:71:DPS"
    key = f"{prefix}:{prefs.cache_key()}"
    entries: dict[str, wcl_store_mod._CacheEntry] = {}
    entry = _store_entry(time.time(), {"mplus_dps": 77.0})
    wcl_store_mod.cache_put(
        entries,
        key=key,
        not_found_key="nf:EU:ravencrest:name",
        entry=entry,
        max_entries=10,
    )

    negative, candidates = wcl_store_mod.cache_get(
        entries,
        prefix=prefix,
        not_found_key="nf:EU:ravencrest:name",
        metric_preferences=prefs,
        ttl_seconds=12 * 60 * 60,
        not_found_ttl_seconds=30 * 60,
    )

    assert negative is None
    assert candidates == (entry,)


@pytest.mark.parametrize(
    "fetched_at",
    [pytest.param(1.0, id="expired"), pytest.param(10**400, id="oversized-integer")],
)
def test_cache_store_get_ignores_stale_or_invalid_entry(fetched_at):
    prefs = _raid_only_prefs()
    prefix = "EU:ravencrest:name:71:DPS"
    entries = {
        f"{prefix}:{prefs.cache_key()}": _store_entry(fetched_at),
    }

    negative, candidates = wcl_store_mod.cache_get(
        entries,
        prefix=prefix,
        not_found_key="nf:EU:ravencrest:name",
        metric_preferences=prefs,
        ttl_seconds=12 * 60 * 60,
        not_found_ttl_seconds=30 * 60,
    )

    assert negative is None
    assert candidates == ()


def test_cache_store_get_serves_broader_scope_for_narrow_request():
    narrow = MetricPreferences(
        mplus=True, raid_normal=False, raid_heroic=False, raid_mythic=False
    )
    broad = MetricPreferences(
        mplus=True, raid_normal=True, raid_heroic=True, raid_mythic=True
    )
    prefix = "EU:ravencrest:name:71:DPS"
    entry = _store_entry(time.time())
    entries = {f"{prefix}:{broad.cache_key()}": entry}

    negative, candidates = wcl_store_mod.cache_get(
        entries,
        prefix=prefix,
        not_found_key="nf:EU:ravencrest:name",
        metric_preferences=narrow,
        ttl_seconds=12 * 60 * 60,
        not_found_ttl_seconds=30 * 60,
    )

    assert negative is None
    assert candidates == (entry,)


def test_cache_store_get_returns_fresh_negative_candidate():
    prefs = _raid_only_prefs()
    negative_entry = _store_entry(time.time())
    entries = {"nf:EU:ravencrest:name": negative_entry}

    negative, candidates = wcl_store_mod.cache_get(
        entries,
        prefix="EU:ravencrest:name:71:DPS",
        not_found_key="nf:EU:ravencrest:name",
        metric_preferences=prefs,
        ttl_seconds=12 * 60 * 60,
        not_found_ttl_seconds=30 * 60,
    )

    assert negative is negative_entry
    assert candidates == ()


def test_cache_store_put_caps_oldest_beyond_max():
    entries: dict[str, wcl_store_mod._CacheEntry] = {}
    now = time.time()
    for idx in range(3):
        wcl_store_mod.cache_put(
            entries,
            key=f"k{idx}",
            not_found_key="nf:x",
            entry=_store_entry(now - (30 - idx * 10)),
            max_entries=2,
        )

    assert set(entries) == {"k1", "k2"}


def test_cache_store_evict_prunes_expired_and_reports_change():
    now = time.time()
    fresh = _store_entry(now)
    entries = {
        "fresh": fresh,
        "stale": _store_entry(now - 99_999.0),
    }

    changed = wcl_store_mod.cache_evict(
        entries,
        now=now,
        ttl_seconds=12 * 60 * 60,
        not_found_ttl_seconds=30 * 60,
    )

    assert changed is True
    assert entries == {"fresh": fresh}


def test_character_cache_quarantines_deeply_nested_file(tmp_path, caplog):
    # F3: json.loads raises RecursionError on deeply-nested input; _load must
    # quarantine it exactly like other corrupt cache files.
    cache_path = tmp_path / "character-cache.json"
    # 20000-deep nesting exceeds the JSON loader's recursion budget on every
    # supported interpreter (3.14 still parses 5000-deep iteratively).
    nested = "[" * 20000 + "]" * 20000
    cache_path.write_text(nested, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="applicant_scout.wcl"):
        cache = CharacterCache(tmp_path)

    assert cache._data == {}
    backups = list(tmp_path.glob("character-cache.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == nested
    assert not cache_path.exists()
    assert "corrupt" in caplog.text.lower()
