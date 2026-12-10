"""Per-evaluation dungeon normalization preserves complete scoring results."""

from copy import deepcopy
from dataclasses import asdict, replace

import pytest

import applicant_scout.scoring as scoring
from applicant_scout.wcl import CharacterCache, CharacterRanks, DungeonPerf, KeyBracketPerf
from test_scoring import MPLUS_DUNGEONS, _app, _dungeon, _listing


def _evidence(case):
    if case == "dense":
        return [
            _dungeon(name, [(key, 83, 66, 3) for key in range(2, 23)])
            for name in MPLUS_DUNGEONS
        ]
    if case == "aliases":
        return [
            _dungeon(name, [(12, 88, 70, 3)])
            for name in (" SKYREACH ", "Skyreach", "Algeth’ar Academy")
        ]
    if case == "gray":
        return [_dungeon("Skyreach", [(12, 8, 4, 1), (10, 12, 6, 0)])]
    if case == "invalid":
        return [
            None,
            {},
            {"name": 123},
            {"name": " "},
            {
                "name": "Skyreach",
                "brackets": [
                    None,
                    {},
                    {"key_level": -1, "parse_percent": 90},
                    {"key_level": 12, "parse_percent": float("nan")},
                ],
            },
        ]
    return []


@pytest.mark.parametrize("case", ["dense", "aliases", "gray", "invalid", "empty"])
@pytest.mark.parametrize("role", ["DAMAGER", "HEALER", "TANK"])
@pytest.mark.parametrize("matching_provenance", [False, True])
def test_complete_candidate_package_and_detail_keep_input_evidence_unchanged(
    case, role, matching_provenance,
):
    listing = _listing(key_level=12)
    evidence = _evidence(case)
    app = _app(
        role=role,
        dps_breakdown=deepcopy(evidence),
        hps_breakdown=deepcopy(evidence),
        rio_profile=True,
        rio_best_key=14,
        rio_best_dungeon_key=12,
        rio_summary_target_key=12,
        rio_summary_activity_id=listing.activity_id if matching_provenance else 999,
        rio_summary_dungeon_name=listing.dungeon_name
        if matching_provenance
        else "Other dungeon",
        rio_dungeons=[{"name": "Skyreach", "key_level": 12, "timed": True}],
    )
    partner = replace(app, applicant_id="1:2", name="Partner-Realm")
    before_inputs = deepcopy((app, partner, listing))

    scoring.candidate_fit(app, listing)
    scoring.package_fit([app, partner], listing)
    scoring.mplus_performance_rows(app, listing)
    assert (app, partner, listing) == before_inputs


def test_detail_rows_normalize_once_per_dungeon_across_all_brackets(monkeypatch):
    calls = []
    original = scoring.normalise_dungeon_name

    def counted(name):
        calls.append(name)
        return original(name)

    monkeypatch.setattr(scoring, "normalise_dungeon_name", counted)
    rows = scoring.mplus_performance_rows(
        _app(dps_breakdown=_evidence("dense")), _listing(key_level=12)
    )
    assert len(rows) == len(MPLUS_DUNGEONS)
    assert sorted(calls) == sorted(MPLUS_DUNGEONS)


def test_mutable_timed_input_rename_is_reflected_in_next_evaluation():
    listing = _listing(key_level=12)
    evidence = [{"name": "Skyreach", "key_level": 12}]
    app = _app(score=0, rio_dungeons=evidence)
    before = scoring.candidate_fit(app, listing)
    evidence[0]["name"] = "Pit of Saron"
    after = scoring.candidate_fit(app, listing)
    assert after != before
    assert before.same_dungeon_rio_key == 12
    assert after.same_dungeon_rio_key == 0
    assert after.score < before.score


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("with_target", [False, True])
def test_alias_rows_keep_best_contextual_or_highest_logged_bracket(reverse, with_target):
    evidence = [
        _dungeon(" SKYREACH ", [(12, 88, 70, 3)]),
        _dungeon("Skyreach", [(10, 20, 15, 3), (17, 100, 95, 4)]),
    ]
    if reverse:
        evidence.reverse()
    app = _app(dps_breakdown=evidence)
    target = _listing(key_level=12) if with_target else None
    expected_key, expected_best = (12, 88) if with_target else (17, 100)

    rows = scoring.mplus_performance_rows(app, target)

    assert len(rows) == 1
    assert (rows[0].key_level, rows[0].best_percent) == (expected_key, expected_best)
    if with_target:
        assert scoring.mplus_performance_summary(app, target).best == expected_best
        assert scoring.candidate_fit(app, target).same_dungeon_wcl_best == expected_best
        assert scoring.package_fit([app], target).parse_percentile == expected_best


def test_contextual_alias_prefers_nearby_bracket_to_stronger_distant_bracket():
    app = _app(dps_breakdown=[
        _dungeon(" SKYREACH ", [(12, 20, 15, 3)]),
        _dungeon("Skyreach", [(17, 100, 95, 4)]),
    ])
    target = _listing(key_level=12)

    [row] = scoring.mplus_performance_rows(app, target)

    assert (row.key_level, row.best_percent) == (12, 20)
    assert scoring.candidate_fit(app, target).wcl_dungeon_count == 1


@pytest.mark.parametrize("old_best", [0, 20, None])
def test_uncontextual_same_key_alias_breaks_ties_conservatively(old_best):
    weaker = _dungeon(" SKYREACH ", [(12, 20, 15, 3)])
    weaker["parse_percent"] = old_best
    app = _app(dps_breakdown=[
        weaker,
        _dungeon("Skyreach", [(12, 88, 70, 3)]),
        _dungeon("Pit of Saron", [(12, 94, 80, 3)]),
    ])

    rows = scoring.mplus_performance_rows(app, None)

    expected_best = 88 if old_best is None else old_best
    assert [(scoring.normalise_dungeon_name(row.dungeon_name), row.best_percent) for row in rows] == [
        (scoring.normalise_dungeon_name("Skyreach"), expected_best),
        (scoring.normalise_dungeon_name("Pit of Saron"), 94),
    ]


def test_contextual_same_key_alias_resolves_conflicting_parses_conservatively():
    app = _app(dps_breakdown=[
        _dungeon(" SKYREACH ", [(12, 20, 15, 3)]),
        _dungeon("Skyreach", [(12, 88, 70, 3)]),
    ])
    target = _listing(key_level=12)

    [row] = scoring.mplus_performance_rows(app, target)

    assert (row.key_level, row.best_percent) == (12, 20)
    assert scoring.candidate_fit(app, target).same_dungeon_wcl_best == 20


@pytest.mark.parametrize("stronger_first", [False, True])
def test_cached_dungeon_merges_conflicting_brackets_before_scoring(tmp_path, stronger_first):
    brackets = [KeyBracketPerf(12, 20, 20, 3), KeyBracketPerf(12, 99, 99, 3)]
    if stronger_first:
        brackets.reverse()
    ranks = replace(
        CharacterRanks.empty(),
        mplus_dps_breakdown=[DungeonPerf("Skyreach", 20, brackets=brackets)],
    )
    cache = CharacterCache(tmp_path)
    assert cache.put("Tester", "realm", "EU", 63, ranks)
    assert cache.flush()
    reloaded = CharacterCache(tmp_path).get("Tester", "realm", "EU", 63)
    assert reloaded is not None
    app = _app(dps_breakdown=[asdict(row) for row in reloaded.mplus_dps_breakdown])
    target = _listing(key_level=12)

    [fit_row] = scoring.mplus_dungeon_fit_rows(app, target)
    [display_row] = scoring.mplus_performance_rows(app, target)
    assert fit_row.best_percent == display_row.best_percent == 20
    assert scoring.candidate_fit(app, target).score == 20


def test_non_selected_key_still_constrains_conflicting_dungeon_alias():
    app = _app(dps_breakdown=[
        _dungeon(" SKYREACH ", [(12, 20, 20, 3), (13, 55, 55, 3)]),
        _dungeon("Skyreach", [(12, 99, 99, 3)]),
    ])
    target = _listing(key_level=12)

    [row] = scoring.mplus_performance_rows(app, target)
    assert (row.key_level, row.best_percent) == (13, 55)
    assert scoring.candidate_fit(app, target).score == 62


@pytest.mark.parametrize(("extra_bracket", "expected_key"), [
    (None, 12),
    ((11, 20, 20, 3), 12),
    ((13, 93, 93, 3), 13),
])
def test_contextual_score_tie_preserves_source_bracket_priority(extra_bracket, expected_key):
    evidence = [_dungeon("Skyreach", [(12, 100, 100, 3), (13, 93, 93, 3)])]
    if extra_bracket is not None:
        evidence.append(_dungeon("Skyreach", [extra_bracket]))
    app = _app(dps_breakdown=evidence)
    target = _listing(key_level=12)

    [row] = scoring.mplus_performance_rows(app, target)
    assert (row.key_level, row.score) == (expected_key, 100)
    assert scoring.candidate_fit(app, target).same_dungeon_wcl_key == expected_key
