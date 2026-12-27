"""Independent boundary cases for the evidence shared by Fit and the raw rows."""

from dataclasses import asdict, replace

import pytest

from applicant_scout.constants import MPLUS_ENCOUNTERS
from applicant_scout.scoring import (
    candidate_fit,
    mplus_performance_rows,
    mplus_performance_summary,
    package_fit,
)
from applicant_scout.state import Applicant, Listing
from applicant_scout.wcl_performance import (
    _dict_to_dungeon_perf,
    _process_encounter_ranks,
)


def _member(rows):
    return Applicant(
        "1:1",
        "Example-Realm",
        "MAGE",
        63,
        280,
        0,
        "DAMAGER",
        fetch_status="ready",
        mplus_dps_breakdown=rows,
    )


def _target(key):
    return Listing(0, "Skyreach", "", "", key_level=key, category_id=2)


def _bracket(level, value):
    return dict(key_level=level, parse_percent=value, median_percent=value, run_count=3)


@pytest.mark.parametrize("target", [2, 3])
@pytest.mark.parametrize("separate", [False, True])
def test_unusable_level_cannot_displace_comparable_output(target, separate):
    bad, valid = _bracket(1, 100), _bracket(target, 10)
    rows = (
        [dict(name="Skyreach", **bad), dict(name=" SKYREACH ", **valid)]
        if separate
        else [dict(name="Skyreach", brackets=[bad, valid])]
    )
    applicant = _member(rows)
    listing = _target(target)
    [row] = mplus_performance_rows(applicant, listing)
    assert (row.key_level, row.best_percent) == (target, 10)
    fit = candidate_fit(applicant, listing)
    assert fit.wcl_score == 10
    assert package_fit([applicant], listing).parse_percentile == 10


@pytest.mark.parametrize("name", [123, True, ["Other"], {"id": 42}])
def test_malformed_cache_name_does_not_invent_an_extra_dungeon(name):
    rows = [
        dict(name="Skyreach", **_bracket(10, 0)),
        dict(name=name, **_bracket(10, 100)),
    ]
    for breakdown in (rows, [asdict(_dict_to_dungeon_perf(row)) for row in rows]):
        member = _member(breakdown)
        fit = candidate_fit(member, _target(10))
        assert fit.wcl_dungeon_count == 1
        assert fit.wcl_score == 0
        assert mplus_performance_summary(member, _target(10)).best == 0
        [unfiltered] = mplus_performance_rows(member, None)
        assert (unfiltered.dungeon_name, unfiltered.best_percent) == ("Skyreach", 0)


@pytest.mark.parametrize("threshold", [25, 50, 75, 95, 99, 100])
@pytest.mark.parametrize("target", [None, _target(10)])
def test_fractional_parse_text_does_not_cross_raw_colour_boundary(threshold, target):
    value = threshold - 0.1
    member = _member([dict(name="Skyreach", **_bracket(10, value))])
    [row] = mplus_performance_rows(member, target)
    assert row.text == f"{threshold - 1}/{threshold - 1}"
    assert row.best_percent == value


@pytest.mark.parametrize("spec", ["  ", 17])
def test_unresolved_spec_cannot_match_an_untagged_run(spec):
    data = {"ranks": [dict(bracketData=8, rankPercent=99)]}
    assert _process_encounter_ranks(data, spec, "Skyreach") is None


def test_restricted_logs_do_not_mask_timed_zero_or_complete_an_unknown_package():
    stale = _member([dict(name="Skyreach", **_bracket(12, 100))])
    stale.wcl_availability = {"mplus": "restricted"}
    stale.rio_dungeons = [
        dict(name=name, key_level=2, timed=True) for _, _, name in MPLUS_ENCOUNTERS
    ]
    target = _target(12)
    unknown = replace(stale, applicant_id="1:2", rio_dungeons=[])
    observed = candidate_fit(stale, target)
    assert observed.is_available and observed.score == 0
    assert observed.wcl_score is None
    package = package_fit([stale, unknown], target)
    assert not package.is_complete and package.available_count == 1
    assert package.parse_percentile is None


@pytest.mark.parametrize("cached", [False, True])
def test_plain_summary_uses_only_displayable_dungeons_for_highest_key(cached):
    entries = [
        dict(name="Skyreach", **_bracket(10, 45)),
        dict(name=123, **_bracket(30, 99)),
    ]
    if cached:
        entries = [asdict(_dict_to_dungeon_perf(row)) for row in entries]
    member = replace(_member(entries), mplus_dps=45)
    summary = mplus_performance_summary(member, None)
    assert (summary.best, summary.key_min, summary.key_max) == (45, 10, 10)
