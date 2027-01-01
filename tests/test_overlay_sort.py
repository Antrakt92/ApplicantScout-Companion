"""Unit tests for grouped applicant ordering in overlay_rows.py — multi-member group
adjacency that preserves prior solo sort semantics.

Pure data tests; no QApplication required (sort fn touches no Qt symbols)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

import pytest

from applicant_scout import scoring
from applicant_scout.constants import MPLUS_ENCOUNTERS, group_id_colour
from applicant_scout.overlay_rows import (
    _SUNK_STATES,
    build_group_markers,
    sort_applicants_grouped_with_package_fits,
    split_composite,
)
from applicant_scout.state import Applicant, Listing


def sort_applicants_grouped(
    applicants: Iterable[Applicant], listing: Listing | None = None
) -> list[Applicant]:
    sorted_apps, _package_fits, _candidate_fits = (
        sort_applicants_grouped_with_package_fits(applicants, listing)
    )
    return sorted_apps


def _app(
    *,
    aid: int,
    m: int = 1,
    score: int,
    main_score: int = 0,
    name: str = "X-R",
    spec_id: int = 71,
    cls: str = "MAGE",
    ilvl: int = 480,
    role: str = "DAMAGER",
    fetch_status: str = "ready",
    dps_breakdown: list[dict] | None = None,
    rio_profile: bool = False,
    rio_best_key: int = 0,
    rio_best_dungeon_key: int = 0,
    rio_timed_at_or_above: int = 0,
    rio_timed_at_or_above_minus1: int = 0,
    rio_timed_at_or_above_minus2: int = 0,
    rio_completed_at_or_above_minus1: int = 0,
    rio_dungeon_count: int = 0,
    rio_summary_target_key: int = 0,
    rio_dungeons: list[dict] | None = None,
) -> Applicant:
    return Applicant(
        applicant_id=f"{aid}:{m}",
        name=name,
        cls=cls,
        spec_id=spec_id,
        ilvl=ilvl,
        score=score,
        main_score=main_score,
        role=role,
        fetch_status=fetch_status,
        mplus_dps_breakdown=dps_breakdown or [],
        mplus_dps=80.0 if dps_breakdown else None,
        mplus_dps_median=60.0 if dps_breakdown else None,
        rio_profile=rio_profile,
        rio_best_key=rio_best_key,
        rio_best_dungeon_key=rio_best_dungeon_key,
        rio_timed_at_or_above=rio_timed_at_or_above,
        rio_timed_at_or_above_minus1=rio_timed_at_or_above_minus1,
        rio_timed_at_or_above_minus2=rio_timed_at_or_above_minus2,
        rio_completed_at_or_above_minus1=rio_completed_at_or_above_minus1,
        rio_dungeon_count=rio_dungeon_count,
        rio_summary_target_key=rio_summary_target_key,
        rio_dungeons=rio_dungeons or [],
    )


def test_build_group_markers_adds_caps_for_visible_groups():
    markers = build_group_markers(
        [
            (0, "10:1"),
            (1, "10:2"),
            (2, "20:1"),
            (4, "30:1"),
            (5, "30:2"),
            (6, "30:3"),
        ]
    )

    assert set(markers) == {0, 1, 4, 5, 6}
    assert markers[0].colour == group_id_colour("10")
    assert markers[0].first_visible
    assert not markers[0].last_visible
    assert markers[0].position == 1
    assert markers[0].size == 2
    assert markers[1].last_visible
    assert markers[1].position == 2
    assert markers[1].size == 2
    assert markers[4].first_visible
    assert not markers[5].first_visible
    assert not markers[5].last_visible
    assert markers[5].position == 2
    assert markers[5].size == 3
    assert markers[6].last_visible


# ─── split_composite ───────────────────────────────────────────────────────


def test_split_composite_normal():
    assert split_composite("42:1") == ("42", 1)
    assert split_composite("99:5") == ("99", 5)


def test_split_composite_missing_colon_defaults_to_one():
    """Defensive: pre-v2 ids without ':m' suffix should fall back to member 1.
    Current code never produces such ids; the fallback keeps the helper total."""
    assert split_composite("42") == ("42", 1)


def test_split_composite_malformed_member_idx():
    assert split_composite("42:bogus") == ("42", 1)


def test_split_composite_empty_member_idx():
    """Trailing colon with no member_idx number."""
    assert split_composite("42:") == ("42", 1)


def test_split_composite_empty_input():
    """Empty composite id (defensive — should never happen but no raise)."""
    assert split_composite("") == ("", 1)


# ─── _SUNK_STATES sentinel ──────────────────────────────────────────────────


def test_sunk_states_contents():
    """Sentinel: pin the set contents. Anti-drift guard — adding a new fetch
    status to state.py without considering its sort behaviour should be a
    deliberate decision that updates this test in lockstep."""
    assert _SUNK_STATES == frozenset({"error", "not_found", "restricted"})


# ─── empty input ────────────────────────────────────────────────────────────


def test_sort_empty_returns_empty_list():
    assert sort_applicants_grouped([]) == []


# ─── solo behaviour preserved (regression guards) ───────────────────────────


def test_solo_applicants_sort_by_rio_desc_unchanged():
    apps = [_app(aid=1, score=1500), _app(aid=2, score=2200), _app(aid=3, score=800)]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == ["2:1", "1:1", "3:1"]


def test_zero_rio_solo_sinks_to_bottom():
    apps = [_app(aid=1, score=0), _app(aid=2, score=2200)]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == ["2:1", "1:1"]


def test_solo_sort_uses_effective_rio_score():
    apps = [
        _app(aid=1, score=1500, main_score=3400),
        _app(aid=2, score=3000),
        _app(aid=3, score=3600, main_score=1200),
    ]

    sorted_apps = sort_applicants_grouped(apps)

    assert [a.applicant_id for a in sorted_apps] == ["3:1", "1:1", "2:1"]


def test_two_solos_same_rio_ready_before_sunk():
    """[B-1] Regression guard: equal-RIO solos must sort ready BEFORE sunk
    status, regardless of raw_aid. Without the all_group_sunk axis, raw_aid
    string compare wins on tie and arbitrary aid ordering swaps ready/sunk."""
    apps = [
        _app(aid=99, score=2000, fetch_status="ready"),
        _app(aid=42, score=2000, fetch_status="error"),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    # Without the fix, raw_aid "42" < "99" puts the error-row first. With it,
    # all_group_sunk True > False sinks the error-row regardless of aid.
    assert [a.applicant_id for a in sorted_apps] == ["99:1", "42:1"]


def test_two_solos_same_rio_both_ready_aid_tiebreak():
    """When sunk status is equal (both ready), raw_aid string sort glues
    determinism across renders."""
    apps = [
        _app(aid=99, score=2000, fetch_status="ready"),
        _app(aid=42, score=2000, fetch_status="ready"),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == ["42:1", "99:1"]


def test_two_solos_same_rio_both_sunk_aid_tiebreak():
    apps = [
        _app(aid=99, score=2000, fetch_status="error"),
        _app(aid=42, score=2000, fetch_status="not_found"),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == ["42:1", "99:1"]


def test_loading_status_treated_as_ready_for_sort():
    """`loading` is NOT in _SUNK_STATES — in-flight fetches don't get pushed
    down vs `ready` rows of the same RIO. Pin this contract."""
    apps = [
        _app(aid=42, score=2000, fetch_status="loading"),
        _app(aid=99, score=2000, fetch_status="error"),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    # loading > error on all_group_sunk axis → loading first
    assert [a.applicant_id for a in sorted_apps] == ["42:1", "99:1"]


# ─── group adjacency ────────────────────────────────────────────────────────


def test_two_member_group_sorts_adjacent_at_max_rio_position():
    """Group of 2 (max=2200) outranks solo (1500) but loses to solo (2400).
    Within group: leader (m=1, score=800) FIRST despite lower RIO."""
    apps = [
        _app(aid=10, score=2400),  # solo, top
        _app(aid=20, m=1, score=800),  # group leader (low RIO)
        _app(aid=20, m=2, score=2200),  # group follower (high RIO)
        _app(aid=30, score=1500),  # solo, below group
    ]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == [
        "10:1",
        "20:1",
        "20:2",
        "30:1",
    ]


def test_group_max_uses_effective_rio_without_splitting_group():
    apps = [
        _app(aid=10, score=3300),  # solo, top
        _app(aid=20, m=1, score=800, main_score=3200),
        _app(aid=20, m=2, score=2200),
        _app(aid=30, score=3000),  # below group because group effective max=3200
    ]

    sorted_apps = sort_applicants_grouped(apps)

    assert [a.applicant_id for a in sorted_apps] == [
        "10:1",
        "20:1",
        "20:2",
        "30:1",
    ]


def test_two_groups_sort_adjacent_within_their_buckets():
    apps = [
        _app(aid=11, m=1, score=2500),
        _app(aid=11, m=2, score=1200),
        _app(aid=22, m=1, score=1800),
        _app(aid=22, m=2, score=900),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == [
        "11:1",
        "11:2",
        "22:1",
        "22:2",
    ]


def test_groups_with_identical_max_tiebreak_on_aid():
    """Deterministic across renders: identical gmax+all_sunk groups tiebreak
    by raw_aid string sort."""
    apps = [
        _app(aid=99, m=1, score=2000),
        _app(aid=99, m=2, score=1500),
        _app(aid=42, m=1, score=2000),
        _app(aid=42, m=2, score=1800),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == [
        "42:1",
        "42:2",
        "99:1",
        "99:2",
    ]


def test_five_member_group_orders_by_member_idx():
    """Max LFG group size: all 5 sort adjacent in member_idx order regardless
    of the score variation across members."""
    apps = [_app(aid=7, m=m, score=1000 + m * 100) for m in (3, 1, 5, 2, 4)]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == [
        "7:1",
        "7:2",
        "7:3",
        "7:4",
        "7:5",
    ]


def test_non_contiguous_member_idx_sorts_correctly():
    """Edge case — addon could emit members 1 and 3 with member 2 nil (one-frame
    transient). Member ordering must still be by member_idx ascending."""
    apps = [_app(aid=7, m=3, score=2000), _app(aid=7, m=1, score=1500)]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == ["7:1", "7:3"]


def test_mixed_solo_and_group_interleaved_by_group_max():
    apps = [
        _app(aid=1, score=2800),  # solo top
        _app(aid=2, m=1, score=1200),
        _app(aid=2, m=2, score=2400),  # group max=2400
        _app(aid=3, score=2000),  # solo mid
        _app(aid=4, m=1, score=1900),
        _app(aid=4, m=2, score=600),
        _app(aid=4, m=3, score=1500),  # group max=1900
    ]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == [
        "1:1",
        "2:1",
        "2:2",
        "3:1",
        "4:1",
        "4:2",
        "4:3",
    ]


# ─── group_all_sunk axis ────────────────────────────────────────────────────


def test_mixed_status_group_stays_adjacent():
    """[B-2] Group with one ready + one error member at same gmax must NOT
    be split apart by an external solo applicant of the same RIO. The
    group_all_sunk flag is False (group has a ready member) — this prevents
    sunk-axis from sinking the errored member below external rows."""
    apps = [
        _app(aid=10, m=1, score=2000, fetch_status="ready"),
        _app(aid=10, m=2, score=2000, fetch_status="error"),
        _app(aid=20, score=2000, fetch_status="ready"),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    # Group A members adjacent (10:1 ready, 10:2 error), then solo B.
    # raw_aid "10" < "20" wins the deterministic tiebreak.
    assert [a.applicant_id for a in sorted_apps] == ["10:1", "10:2", "20:1"]


def test_all_sunk_group_sinks_below_ready_solo_at_same_gmax():
    """Group with all members in error/not_found state should sink BELOW a
    same-RIO ready solo (group_all_sunk=True > False)."""
    apps = [
        _app(aid=10, m=1, score=2000, fetch_status="error"),
        _app(aid=10, m=2, score=2000, fetch_status="error"),
        _app(aid=20, score=2000, fetch_status="ready"),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    # Solo B (ready) first, then group A's members adjacent.
    assert [a.applicant_id for a in sorted_apps] == ["20:1", "10:1", "10:2"]


def test_all_sunk_group_keeps_members_adjacent():
    """Even when sinking, group members stay adjacent (ordered by member_idx)."""
    apps = [
        _app(aid=10, m=2, score=2000, fetch_status="error"),
        _app(aid=10, m=1, score=2000, fetch_status="not_found"),
    ]
    sorted_apps = sort_applicants_grouped(apps)
    assert [a.applicant_id for a in sorted_apps] == ["10:1", "10:2"]


def test_equal_mplus_best_parses_use_context_fit_before_rio():
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    relevant = _app(
        aid=1,
        score=3300,
        rio_dungeons=[{"name": "Skyreach", "key_level": 16}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 20,
                "parse_percent": 31,
                "median_percent": 31,
                "run_count": 1,
                "brackets": [
                    {
                        "key_level": 16,
                        "parse_percent": 88,
                        "median_percent": 78,
                        "run_count": 2,
                    },
                    {
                        "key_level": 20,
                        "parse_percent": 31,
                        "median_percent": 31,
                        "run_count": 1,
                    },
                ],
            }
        ],
    )
    higher_rio_farm = _app(
        aid=2,
        score=3600,
        rio_dungeons=[{"name": "Skyreach", "key_level": 10}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 10,
                "parse_percent": 99,
                "median_percent": 95,
                "run_count": 3,
            }
        ],
    )

    sorted_apps = sort_applicants_grouped([higher_rio_farm, relevant], listing)

    assert [a.applicant_id for a in sorted_apps] == ["1:1", "2:1"]


def test_equal_mplus_best_parses_use_package_fit_not_best_member_only():
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    strong_group_member = _app(
        aid=10,
        m=1,
        score=3600,
        rio_dungeons=[{"name": "Skyreach", "key_level": 20}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 20,
                "parse_percent": 92,
                "median_percent": 88,
                "run_count": 3,
            }
        ],
    )
    weak_group_member = _app(
        aid=10,
        m=2,
        score=3300,
        rio_dungeons=[{"name": "Skyreach", "key_level": 10}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 10,
                "parse_percent": 99,
                "median_percent": 95,
                "run_count": 3,
            }
        ],
    )
    solid_solo = _app(
        aid=20,
        score=3300,
        rio_dungeons=[{"name": "Skyreach", "key_level": 16}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 16,
                "parse_percent": 82,
                "median_percent": 74,
                "run_count": 3,
            }
        ],
    )

    sorted_apps = sort_applicants_grouped(
        [strong_group_member, weak_group_member, solid_solo], listing
    )

    assert [a.applicant_id for a in sorted_apps] == ["20:1", "10:1", "10:2"]


def test_mplus_same_displayed_fit_sorts_by_observed_coverage_before_hidden_decimal(
    monkeypatch: pytest.MonkeyPatch,
):
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    stronger_evidence = _app(aid=10, score=0)
    higher_hidden_score = _app(aid=20, score=0)

    # Keep the sorting contract independent of evidence calibration coefficients.
    fits = {
        "10:1": scoring.CandidateFit(
            context="mplus", score=51.6, display="52 +16", is_available=True,
            relevant_dungeon_count=8, evidence_count=4,
        ),
        "20:1": scoring.CandidateFit(
            context="mplus", score=52.4, display="52 +16", is_available=True,
            relevant_dungeon_count=1, evidence_count=1,
        ),
    }
    monkeypatch.setattr(
        scoring, "candidate_fit", lambda applicant, _listing: fits[applicant.applicant_id]
    )

    for applicants in (
        [higher_hidden_score, stronger_evidence],
        [stronger_evidence, higher_hidden_score],
    ):
        sorted_apps = sort_applicants_grouped(applicants, listing)
        assert [a.applicant_id for a in sorted_apps] == ["10:1", "20:1"]


@pytest.mark.parametrize(("dungeons", "runs"), [(8, 3), (1, 6)])
def test_equal_displayed_fit_uses_real_logged_coverage_before_decimals(dungeons, runs):
    listing = Listing(0, "Mythic+", "", "", key_level=10, category_id=2)

    def applicant(aid, count, samples, percentile):
        return _app(aid=aid, score=0, dps_breakdown=[
            dict(name=name, key_level=10, parse_percent=percentile,
                 median_percent=percentile, run_count=samples)
            for _, _, name in MPLUS_ENCOUNTERS[:count]
        ])

    wider = applicant(20, dungeons, runs, 51.6)
    narrower = applicant(10, 1, 3, 52.4)
    assert scoring.candidate_fit(wider, listing).display == "52"
    assert scoring.candidate_fit(narrower, listing).display == "52"
    for pair in ([wider, narrower], [narrower, wider]):
        assert sort_applicants_grouped(pair, listing) == [wider, narrower]


def test_mplus_mixed_wave_orders_comparable_output_and_keeps_groups():
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    target_ace = _app(
        aid=10,
        score=3300,
        rio_profile=True,
        rio_best_key=16,
        rio_best_dungeon_key=16,
        rio_timed_at_or_above=4,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 16,
                "parse_percent": 88,
                "median_percent": 78,
                "run_count": 2,
            },
        ],
    )
    no_wcl_main = _app(
        aid=20,
        score=3200,
        main_score=3600,
        fetch_status="not_found",
        rio_profile=True,
        rio_best_key=17,
        rio_best_dungeon_key=15,
        rio_timed_at_or_above=1,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
    )
    carry_leader = _app(
        aid=30,
        m=1,
        score=3900,
        rio_dungeons=[{"name": "Skyreach", "key_level": 22}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 22,
                "parse_percent": 99,
                "median_percent": 95,
                "run_count": 3,
            }
        ],
    )
    weak_friend = _app(
        aid=30,
        m=2,
        score=2500,
        rio_dungeons=[{"name": "Skyreach", "key_level": 12}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 12,
                "parse_percent": 45,
                "median_percent": 40,
                "run_count": 3,
            }
        ],
    )
    broader_below = _app(
        aid=40,
        score=3270,
        rio_profile=True,
        rio_best_key=15,
        rio_best_dungeon_key=15,
        rio_timed_at_or_above=0,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
        dps_breakdown=[
            {
                "name": "Pit of Saron",
                "key_level": 15,
                "parse_percent": 80,
                "median_percent": 74,
                "run_count": 2,
            },
            {
                "name": "Skyreach",
                "key_level": 15,
                "parse_percent": 70,
                "median_percent": 65,
                "run_count": 2,
            },
        ],
    )
    farm_parse = _app(
        aid=50,
        score=3400,
        rio_dungeons=[{"name": "Skyreach", "key_level": 10}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 10,
                "parse_percent": 99,
                "median_percent": 95,
                "run_count": 3,
            }
        ],
    )
    sunk_high = _app(
        aid=60,
        score=3900,
        fetch_status="error",
        rio_dungeons=[{"name": "Skyreach", "key_level": 22}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 22,
                "parse_percent": 99,
                "median_percent": 95,
                "run_count": 3,
            }
        ],
    )

    sorted_apps = sort_applicants_grouped(
        [
            weak_friend,
            farm_parse,
            no_wcl_main,
            sunk_high,
            target_ace,
            carry_leader,
            broader_below,
        ],
        listing,
    )

    assert [a.applicant_id for a in sorted_apps] == [
        "10:1",
        "40:1",
        "20:1",
        "60:1",
        "30:1",
        "30:2",
        "50:1",
    ]


def test_mplus_unusable_wcl_keeps_timed_fallback_without_ranking_stale_output():
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    sunk_high_fit = _app(
        aid=10,
        score=3600,
        fetch_status="error",
        rio_dungeons=[{"name": "Skyreach", "key_level": 20}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 20,
                "parse_percent": 99,
                "median_percent": 95,
                "run_count": 3,
            }
        ],
    )
    ready_lower_fit = _app(
        aid=20,
        score=2500,
        fetch_status="ready",
        rio_dungeons=[{"name": "Skyreach", "key_level": 16}],
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 16,
                "parse_percent": 60,
                "median_percent": 55,
                "run_count": 2,
            }
        ],
    )

    sorted_apps = sort_applicants_grouped([sunk_high_fit, ready_lower_fit], listing)

    assert [a.applicant_id for a in sorted_apps] == ["20:1", "10:1"]
    fallback = scoring.candidate_fit(sunk_high_fit, listing)
    assert fallback.evidence_count == 0
    assert fallback.evidence_source == "RIO in-time keys"
    assert fallback.wcl_score is None
    assert fallback.source == "mplus_timed_only"
    assert fallback.score == scoring.candidate_fit(
        replace(sunk_high_fit, mplus_dps_breakdown=[], mplus_dps=None), listing,
    ).score
    assert scoring.candidate_fit(ready_lower_fit, listing).wcl_score is not None


def test_mplus_comparable_wcl_output_can_precede_timed_only_experience():
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    no_wcl_strong_rio = _app(
        aid=10,
        score=3200,
        fetch_status="not_found",
        rio_profile=True,
        rio_best_key=17,
        rio_best_dungeon_key=15,
        rio_timed_at_or_above=1,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
    )
    ready_lower_fit = _app(
        aid=20,
        score=2500,
        fetch_status="ready",
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 16,
                "parse_percent": 55,
                "median_percent": 50,
                "run_count": 2,
            }
        ],
    )

    sorted_apps = sort_applicants_grouped([ready_lower_fit, no_wcl_strong_rio], listing)

    assert [a.applicant_id for a in sorted_apps] == ["20:1", "10:1"]
    output_fit = scoring.candidate_fit(ready_lower_fit, listing)
    timed_fit = scoring.candidate_fit(no_wcl_strong_rio, listing)
    assert output_fit.wcl_score is not None and timed_fit.wcl_score is None
    assert output_fit.timed_experience_score is None
    assert timed_fit.dungeon_count == 8
    assert output_fit.score > timed_fit.score


def test_mplus_known_rio_experience_can_rank_while_wcl_is_loading():
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    loading_strong_rio = _app(
        aid=10,
        score=3300,
        fetch_status="loading",
        rio_profile=True,
        rio_best_key=18,
        rio_best_dungeon_key=16,
        rio_timed_at_or_above=8,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
    )
    ready_visible_fit = _app(
        aid=20,
        score=0,
        fetch_status="ready",
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 16,
                "parse_percent": 50,
                "median_percent": 50,
                "run_count": 3,
            }
        ],
    )

    sorted_apps = sort_applicants_grouped([loading_strong_rio, ready_visible_fit], listing)

    assert [a.applicant_id for a in sorted_apps] == ["10:1", "20:1"]


def test_mplus_observed_below_target_zero_precedes_unavailable_fit():
    listing = Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )
    all_sunk_no_fit = _app(aid=10, score=0, fetch_status="error")
    ready_no_fit = _app(aid=20, score=0, fetch_status="ready", dps_breakdown=[
        dict(name="Skyreach", key_level=5, parse_percent=0, median_percent=0, run_count=1),
    ])

    sorted_apps = sort_applicants_grouped([all_sunk_no_fit, ready_no_fit], listing)

    assert [a.applicant_id for a in sorted_apps] == ["20:1", "10:1"]


def test_mplus_unknown_key_sorts_by_visible_mplus_headline_before_rio():
    listing = Listing(
        activity_id=401,
        dungeon_name="Mythic+",
        listing_name="Mythic+",
        comment="",
        key_level=0,
        category_id=2,
        difficulty_id=8,
    )
    better_wcl_lower_rio = _app(
        aid=20,
        score=3291,
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 14,
                "parse_percent": 47,
                "median_percent": 22,
                "run_count": 2,
            }
        ],
    )
    better_wcl_lower_rio.mplus_dps = 47.0
    better_wcl_lower_rio.mplus_dps_median = 22.0
    weaker_wcl_higher_rio = _app(
        aid=10,
        score=3413,
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 14,
                "parse_percent": 40,
                "median_percent": 39,
                "run_count": 2,
            }
        ],
    )
    weaker_wcl_higher_rio.mplus_dps = 40.0
    weaker_wcl_higher_rio.mplus_dps_median = 39.0
    wcl_error_higher_rio = _app(aid=30, score=3399, fetch_status="error")

    sorted_apps = sort_applicants_grouped(
        [weaker_wcl_higher_rio, wcl_error_higher_rio, better_wcl_lower_rio],
        listing,
    )

    assert [a.applicant_id for a in sorted_apps] == ["20:1", "10:1", "30:1"]


def test_mplus_unknown_key_prioritises_percentile_before_highest_key():
    listing = Listing(
        activity_id=401,
        dungeon_name="Mythic+",
        listing_name="Mythic+",
        comment="",
        key_level=0,
        category_id=2,
        difficulty_id=8,
    )
    low_key_high_percent = _app(
        aid=10,
        score=3098,
        dps_breakdown=[
            {
                "name": "Magisters' Terrace",
                "key_level": 12,
                "parse_percent": 91,
                "median_percent": 91,
                "run_count": 1,
            },
            {
                "name": "Windrunner Spire",
                "key_level": 10,
                "parse_percent": 81,
                "median_percent": 81,
                "run_count": 1,
            },
        ],
    )
    low_key_high_percent.mplus_dps = 84.0
    low_key_high_percent.mplus_dps_median = None
    higher_key_lower_percent = _app(
        aid=20,
        score=3231,
        dps_breakdown=[
            {
                "name": "Maisara Caverns",
                "key_level": 14,
                "parse_percent": 78,
                "median_percent": 78,
                "run_count": 1,
            }
        ],
    )
    higher_key_lower_percent.mplus_dps = 78.0
    higher_key_lower_percent.mplus_dps_median = None

    sorted_apps = sort_applicants_grouped(
        [low_key_high_percent, higher_key_lower_percent],
        listing,
    )

    assert [a.applicant_id for a in sorted_apps] == ["10:1", "20:1"]


def test_mplus_unknown_key_group_uses_weakest_member_headline():
    listing = Listing(
        activity_id=401,
        dungeon_name="Mythic+",
        listing_name="Mythic+",
        comment="",
        key_level=0,
        category_id=2,
        difficulty_id=8,
    )
    superstar = _app(
        aid=10,
        m=1,
        score=3000,
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 20,
                "parse_percent": 99,
                "median_percent": 95,
                "run_count": 3,
            }
        ],
    )
    weak_friend = _app(
        aid=10,
        m=2,
        score=1000,
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 2,
                "parse_percent": 10,
                "median_percent": 10,
                "run_count": 3,
            }
        ],
    )
    solid_solo = _app(
        aid=20,
        score=2800,
        dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 15,
                "parse_percent": 70,
                "median_percent": 65,
                "run_count": 3,
            }
        ],
    )

    superstar.mplus_dps = 99.0
    weak_friend.mplus_dps = 10.0
    solid_solo.mplus_dps = 70.0

    sorted_apps = sort_applicants_grouped([weak_friend, solid_solo, superstar], listing)

    assert [a.applicant_id for a in sorted_apps] == ["20:1", "10:1", "10:2"]


# An explicit parse-column sort ranks the percentile the table displays.
def sort_parse_column(applicants, listing):
    rows = sorted(applicants, key=lambda app: split_composite(app.applicant_id))
    from applicant_scout.overlay_rows import sort_rows_by_value
    return sort_rows_by_value(
        rows, value_for=lambda app: scoring.listing_parse_percentile(app, listing),
        descending=True, grouped=True,
    )
def _parse_listing(context):
    raid = isinstance(context, int)
    return Listing(
        activity_id=0,
        dungeon_name="Raid" if raid else "Mythic+",
        listing_name="Raid" if raid else "Mythic+",
        comment="",
        key_level=0 if raid or context == "mplus_unknown" else 16,
        category_id=3 if raid else 2,
        difficulty_id=context if raid else 8,
    )


def _parse_row(aid, best, context, *, member=1, score=0, status="ready", median=50):
    app = _app(
        aid=aid, m=member, score=score, fetch_status=status,
        dps_breakdown=[dict(
            name="Skyreach", key_level=16, parse_percent=90,
            median_percent=80, run_count=3,
        )],
    )
    if isinstance(context, int):
        field = {14: "raid_normal", 15: "raid_heroic", 16: "raid_mythic"}[context]
        return replace(app, **{field: best, field + "_median": median})
    return replace(
        app, mplus_dps=best, mplus_dps_median=median,
        mplus_dps_breakdown=[dict(
            name="Skyreach", key_level=16, parse_percent=best,
            median_percent=median, run_count=3,
        )],
    )


@pytest.mark.parametrize("role", ["DAMAGER", "TANK", "HEALER"])
def test_manual_mplus_parse_sort_can_override_target_fit_and_rio(role):
    listing = _parse_listing("mplus")
    high_parse_low_fit = replace(
        _parse_row(10, 95.0, "mplus", median=10), role=role, mplus_hps=1,
        mplus_dps_breakdown=[dict(
            name="Skyreach", key_level=6, parse_percent=95,
            median_percent=10, run_count=2,
        )],
        rio_dungeons=[{"name": "Skyreach", "key_level": 6}],
    )
    lower_parse_high_fit = replace(
        _parse_row(20, 45.0, "mplus", score=3500, median=45), role=role, mplus_hps=99,
        mplus_dps_breakdown=[dict(
            name="Skyreach", key_level=16, parse_percent=75,
            median_percent=70, run_count=8,
        )],
        rio_dungeons=[{"name": "Skyreach", "key_level": 16}],
    )
    assert scoring.candidate_fit(high_parse_low_fit, listing).score < (
        scoring.candidate_fit(lower_parse_high_fit, listing).score
    )

    result = sort_parse_column([lower_parse_high_fit, high_parse_low_fit], listing)

    assert [app.applicant_id for app in result] == ["10:1", "20:1"]


@pytest.mark.parametrize("difficulty", [14, 15, 16])
def test_manual_raid_parse_sort_uses_best_percentile_not_context_fit(difficulty):
    listing = _parse_listing(difficulty)
    high_best = replace(
        _parse_row(10, 90.0, difficulty, median=0),
        raid_normal=10.0, raid_normal_median=10.0,
        raid_heroic=10.0, raid_heroic_median=10.0,
        raid_mythic=10.0, raid_mythic_median=10.0,
    )
    low_best = replace(
        _parse_row(20, 70.0, difficulty, score=3500, median=70),
        raid_normal=100.0, raid_normal_median=100.0,
        raid_heroic=100.0, raid_heroic_median=100.0,
        raid_mythic=100.0, raid_mythic_median=100.0,
    )
    field = {14: "raid_normal", 15: "raid_heroic", 16: "raid_mythic"}[difficulty]
    high_best = replace(high_best, **{field: 90.0, field + "_median": 0.0})
    low_best = replace(low_best, **{field: 70.0, field + "_median": 70.0})
    assert scoring.candidate_fit(high_best, listing).score < (
        scoring.candidate_fit(low_best, listing).score
    )

    result = sort_parse_column([low_best, high_best], listing)

    assert [app.applicant_id for app in result] == ["10:1", "20:1"]


@pytest.mark.parametrize("context", ["mplus", "mplus_unknown", 14, 15, 16])
@pytest.mark.parametrize("invalid", [None, -1, 101, float("nan"), float("inf"), True, "bad"])
def test_valid_zero_best_parse_precedes_missing_or_invalid_best(context, invalid):
    zero = _parse_row(20, 0.0, context, median=0)
    missing = _parse_row(10, invalid, context, score=4000, median=100)

    result = sort_parse_column([missing, zero], _parse_listing(context))

    assert [app.applicant_id for app in result] == ["20:1", "10:1"]


@pytest.mark.parametrize("context", ["mplus", "mplus_unknown", 15])
@pytest.mark.parametrize("status", ["pending", "loading", "error", "not_found", "restricted"])
def test_hidden_stale_parse_cannot_outrank_visible_ready_zero(context, status):
    stale = _parse_row(10, 100.0, context, status=status, score=4000, median=100)
    zero = _parse_row(20, 0.0, context, median=0)

    result = sort_parse_column([stale, zero], _parse_listing(context))

    assert [app.applicant_id for app in result] == ["20:1", "10:1"]


@pytest.mark.parametrize("context", ["mplus", "mplus_unknown", 14, 15, 16])
def test_parse_sorted_groups_use_weakest_best_and_keep_member_order(context):
    superstar = _parse_row(10, 99.0, context, member=1, score=3500)
    weak_friend = _parse_row(10, 10.0, context, member=2, score=3500)
    balanced_lead = _parse_row(20, 60.0, context, member=1)
    balanced_friend = _parse_row(20, 50.0, context, member=2)
    solo = _parse_row(30, 55.0, context)

    result = sort_parse_column(
        [weak_friend, balanced_friend, solo, superstar, balanced_lead],
        _parse_listing(context),
    )

    assert [app.applicant_id for app in result] == ["30:1", "20:1", "20:2", "10:1", "10:2"]


@pytest.mark.parametrize("context", ["mplus", "mplus_unknown", 15])
@pytest.mark.parametrize("status,best", [("ready", None), ("loading", 100), ("error", 100)])
def test_one_unknown_member_makes_package_parse_unknown_without_splitting(context, status, best):
    leader = _parse_row(10, 100.0, context, member=1, score=4000)
    unknown_friend = _parse_row(10, best, context, member=2, status=status, score=4000)
    solo_zero = _parse_row(20, 0.0, context, median=0)

    result = sort_parse_column([unknown_friend, leader, solo_zero], _parse_listing(context))

    assert [app.applicant_id for app in result] == ["20:1", "10:1", "10:2"]
