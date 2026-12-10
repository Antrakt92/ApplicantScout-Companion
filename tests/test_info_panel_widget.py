"""Widget tests for the compact applicant scout-card panel."""

from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest
import shiboken6
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QFont, QHelpEvent, QImage, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QSizePolicy,
    QStyleOptionViewItem,
    QTableWidget,
    QWidget,
)

import applicant_scout.overlay as overlay_mod
import applicant_scout.overlay_rows as overlay_rows_mod
import applicant_scout.scoring as scoring_mod
from applicant_scout.compatibility import MINIMUM_ADDON_VERSION
from applicant_scout.constants import CURRENT_RAID_ENCOUNTERS, percentile_colour
from applicant_scout.overlay import (
    APPLICANT_ROW_HEIGHT,
    COL_FIT,
    COL_H,
    COL_ILVL,
    COL_M,
    COL_MPLUS,
    COL_NAME,
    COL_N,
    COL_RIO,
    COL_SPEC,
    DUNGEON_KEY_WIDTH,
    DUNGEON_METRIC_WIDTH,
    DUNGEON_NAME_WIDTH,
    DUNGEON_WCL_KEY_WIDTH,
    GAME_FOREGROUND_POLL_MS,
    INFO_PANEL_PREFERRED_HEIGHT,
    LAUNCHER_SIZE,
    MPLUS_INDIVIDUAL_BG_ROLE,
    MPLUS_INDIVIDUAL_TEXT_ROLE,
    MPLUS_PACKAGE_BG_ROLE,
    MPLUS_PACKAGE_TEXT_ROLE,
    RAID_KILL_WIDTH,
    RAID_METRIC_WIDTH,
    RAID_NAME_WIDTH,
    RAID_SINGLE_KILL_WIDTH,
    RAID_SINGLE_METRIC_WIDTH,
    ApplicantInfoPanel,
    OverlayWindow,
    _HoverHighlightDelegate,
    _RaidBossFetchTask,
    _mplus_group_cell,
)
from applicant_scout.metric_preferences import (
    DEFAULT_METRIC_PREFERENCES,
    MetricPreferences,
)
from applicant_scout.scoring import CONTEXT_MPLUS, PackageFit, package_fit
from applicant_scout.screenshot import DecodedListing, Snapshot
from applicant_scout.state import (
    WINDOW_GEOMETRY_LAYOUT_VERSION,
    AppState,
    Applicant,
    Listing,
    RosterMember,
    WindowGeometry,
    save_geometry,
)
from applicant_scout.wcl import (
    WCL_ERROR_MALFORMED,
    CharacterCache,
    WCLApiError,
    WCLAuth,
    WCLClient,
)


class _QueuedPool:
    def __init__(self) -> None:
        self.tasks = []

    def start(self, task) -> None:
        self.tasks.append(task)


def _app(**overrides) -> Applicant:
    base = Applicant(
        applicant_id="42",
        name="Drathmork-Twisting Nether",
        cls="WARRIOR",
        spec_id=71,
        ilvl=264,
        score=2443,
        role="DAMAGER",
        raid_normal=88.0,
        raid_normal_median=72.0,
        raid_heroic=91.0,
        raid_heroic_median=78.0,
        raid_mythic=34.0,
        raid_mythic_median=34.0,
        mplus_dps=80.0,
        mplus_dps_median=62.0,
        mplus_hps=None,
        mplus_hps_median=None,
        mplus_dps_breakdown=[
            {
                "name": "Pit of Saron",
                "parse_percent": 100.0,
                "median_percent": 80.0,
                "key_level": 14,
                "run_count": 3,
            },
            {
                "name": "Skyreach",
                "parse_percent": 70.0,
                "median_percent": None,
                "key_level": 12,
                "run_count": 1,
            },
        ],
        mplus_hps_breakdown=[],
        fetch_status="ready",
    )
    return replace(base, **overrides)


def _listing() -> Listing:
    return Listing(
        activity_id=401,
        dungeon_name="Skyreach",
        listing_name="+16 Skyreach",
        comment="",
        key_level=16,
        category_id=2,
        difficulty_id=8,
    )


def _timed_app(*, key: int = 14, dungeon: str = "Skyreach", **overrides) -> Applicant:
    overrides.setdefault("rio_dungeons", [{"name": dungeon, "key_level": key}])
    return _app(**overrides)


def _raid_listing(difficulty_id: int = 16) -> Listing:
    return Listing(
        activity_id=0,
        dungeon_name="",
        listing_name="Mythic Raid",
        comment="",
        key_level=0,
        category_id=3,
        difficulty_id=difficulty_id,
    )


def _member(applicant_id: str = "host-realm", name: str = "Host-Realm") -> RosterMember:
    return RosterMember(
        applicant_id=applicant_id,
        name=name,
        cls="WARRIOR",
        spec_id=71,
        ilvl=701,
        score=2443,
        role="TANK",
        fetch_status="ready",
    )


def _disable_background_fetches(window: OverlayWindow) -> None:
    window._launch_fetch = lambda _applicant: None
    window._launch_raid_boss_fetch_if_needed = lambda _applicant: False


def _request_visible_raid_boss_details(window: OverlayWindow) -> None:
    window._retry_visible_wcl_error()


def test_panel_reuses_child_labels_across_hover_updates(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    before = len(panel.findChildren(QLabel))
    panel.setApplicantData(_app(name="Drathmork-Twisting Nether"))
    panel.setApplicantData(_app(name="Second-Realm", cls="MAGE", spec_id=63))
    after = len(panel.findChildren(QLabel))

    assert after == before
    assert panel._name_label.text() == "Second"


def test_ready_panel_renders_identity_metrics_and_dungeons(qtbot):
    panel = ApplicantInfoPanel(None, MetricPreferences())
    qtbot.addWidget(panel)

    panel.setApplicantData(_app())

    assert panel._name_label.text() == "Drathmork"
    assert panel._realm_label.text() == "Twisting Nether"
    assert panel._spec_label.text() == "Arms"
    assert "DPS" in panel._role_label.text()
    assert panel._ilvl_label.text() == "ilvl 264"
    assert panel._rio_label.text() == "RIO 2443"
    assert panel._metric_labels["N"].text() == "Normal 88/72"
    assert percentile_colour(88.0) in panel._metric_labels["N"].styleSheet()
    assert panel._metric_labels["M+"].text() == "M+ DPS 80/62 +14"

    name_label, key_label, wcl_key_label, value_label = panel._dungeon_rows[0]
    assert name_label.text() == "Pit of Saron"
    assert key_label.text() == ""
    assert wcl_key_label.text() == "+14"
    assert value_label.text() == "100/80"
    assert name_label.width() == DUNGEON_NAME_WIDTH
    assert key_label.width() == DUNGEON_KEY_WIDTH
    assert wcl_key_label.width() == DUNGEON_WCL_KEY_WIDTH
    assert value_label.width() == DUNGEON_METRIC_WIDTH


def test_raid_listing_panel_shows_disabled_target_badge_with_estimated_fit(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)

    panel.setApplicantData(
        _app(
            raid_normal=None,
            raid_normal_median=None,
            raid_heroic=None,
            raid_heroic_median=None,
            raid_mythic=70.0,
            raid_mythic_median=60.0,
        ),
        _raid_listing(difficulty_id=15),
    )

    assert panel._metric_labels["N"].isHidden()
    assert panel._metric_labels["H"].isHidden()
    assert not panel._metric_labels["Fit"].isHidden()
    assert panel._metric_labels["Fit"].text().startswith("Fit · Heroic: Estimate ")
    assert panel._metric_labels["M"].text() == "Mythic 70/60"
    assert not panel._metric_labels["M"].isHidden()
    assert panel._status_label.text() != "No Warcraft Logs data"


@pytest.mark.real_display
def test_raid_listing_panel_defaults_to_raid_boss_rows(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)

    panel.setApplicantData(
        _app(
            rio_raid_progress={
                "M": {
                    "killed": 1,
                    "total": 9,
                    "boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [2, 0, 0, 0, 0, 0, 0, 0, 0],
                }
            },
            raid_boss_parses={
                "M": [
                    {
                        "encounter_id": 3470,
                        "name": "Nek'zali the Soulcoiler",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    }
                ]
            },
        ),
        _raid_listing(),
    )

    assert panel._detail_mode == "raid"
    name_label, rio_label, wcl_key_label, value_label = panel._dungeon_rows[0]
    assert name_label.text() == "Nek'zali the Soulcoiler"
    assert rio_label.text() == "M×2"
    assert "#ffe36a" in rio_label.styleSheet()
    assert wcl_key_label.text() == ""
    # A lone difficulty pair renders as a text-hugging RichText segment span
    # (same as multi-segment rows), never a full-rect label background.
    assert value_label.textFormat() == Qt.TextFormat.RichText
    assert "M 46 / 68" in value_label.text()
    assert value_label.styleSheet() == ""
    assert name_label.width() == RAID_NAME_WIDTH
    assert rio_label.width() == RAID_SINGLE_KILL_WIDTH
    assert wcl_key_label.width() == 0
    assert value_label.width() == RAID_SINGLE_METRIC_WIDTH
    assert value_label.width() <= 80
    assert value_label.alignment() & Qt.AlignmentFlag.AlignHCenter


@pytest.mark.real_display
def test_raid_panel_combines_enabled_difficulties_without_selector(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)

    panel.setApplicantData(
        _app(
            rio_raid_progress={
                "M": {
                    "killed": 1,
                    "total": 9,
                    "boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [2, 0, 0, 0, 0, 0, 0, 0, 0],
                },
                "H": {
                    "killed": 1,
                    "total": 9,
                    "boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [1, 0, 0, 0, 0, 0, 0, 0, 0],
                },
            },
            raid_boss_parses={
                "M": [
                    {
                        "encounter_id": 3470,
                        "name": "Nek'zali the Soulcoiler",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    },
                    {
                        "encounter_id": 3379,
                        "name": "Nymrissa Wavecaller",
                        "overall": 55.0,
                        "ilvl": 66.0,
                    },
                ],
                "H": [
                    {
                        "encounter_id": 3470,
                        "name": "Nek'zali the Soulcoiler",
                        "overall": 83.0,
                        "ilvl": 63.0,
                    }
                ],
            },
        ),
        _raid_listing(),
    )

    assert panel._detail_mode == "raid"
    assert panel._dungeon_rows[0][0].text() == "Nek'zali the Soulcoiler"
    assert panel._dungeon_rows[0][1].text() == "H×1 · M×2"
    assert panel._dungeon_rows[0][2].text() == ""
    assert panel._dungeon_rows[0][3].textFormat() == Qt.TextFormat.RichText
    assert "H 83 / 63" in panel._dungeon_rows[0][3].text()
    assert "M 46 / 68" in panel._dungeon_rows[0][3].text()
    assert panel._dungeon_rows[0][1].width() == RAID_KILL_WIDTH
    assert panel._dungeon_rows[0][3].width() == RAID_METRIC_WIDTH
    assert panel._dungeon_rows[1][0].text() == "Entombed Sentinels"
    assert panel._dungeon_rows[1][1].text() == ""
    assert panel._dungeon_rows[8][0].text() == "Nymrissa Wavecaller"
    assert panel._dungeon_rows[8][3].textFormat() == Qt.TextFormat.RichText
    assert "M 55 / 66" in panel._dungeon_rows[8][3].text()
    assert panel._dungeon_rows[8][3].styleSheet() == ""
    assert panel._visible_detail_rows == len(CURRENT_RAID_ENCOUNTERS)
    target_height = panel.target_height()
    assert target_height >= INFO_PANEL_PREFERRED_HEIGHT
    panel.resize(650, target_height)
    panel.show()
    QApplication.processEvents()
    last_name = panel._dungeon_rows[len(CURRENT_RAID_ENCOUNTERS) - 1][0]
    last_bottom = last_name.mapTo(panel, QPoint(0, 0)).y() + last_name.height()
    assert not last_name.isHidden()
    assert last_bottom <= panel.contentsRect().bottom()


@pytest.mark.real_display
def test_raid_panel_places_tidebound_progress_on_nymrissa(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)
    app = _app(
        rio_raid_progress={
            "H": {
                "boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [0] * 8 + [3],
                "raid_name": "The Tidebound Grotto",
            },
            "M": {
                "boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [0] * 8 + [4],
                "raid_name": "The Tidebound Grotto",
            },
        },
        raid_boss_parses={},
    )

    panel.setApplicantData(app, _raid_listing())

    assert panel._dungeon_rows[0][0].text() == "Nek'zali the Soulcoiler"
    assert panel._dungeon_rows[0][1].text() == ""
    assert panel._dungeon_rows[8][0].text() == "Nymrissa Wavecaller"
    assert panel._dungeon_rows[8][1].text() == "H×3 · M×4"


def test_raid_panel_colours_each_difficulty_parse_segment(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=True,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)
    app = _app(
        rio_raid_progress={
            "H": {"boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:1]], "boss_kills": [1]},
            "M": {"boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:1]], "boss_kills": [1]},
        },
        raid_boss_parses={
            "H": [
                {
                    "encounter_id": 3470,
                    "overall": 83.0,
                    "ilvl": 63.0,
                }
            ],
            "M": [
                {
                    "encounter_id": 3470,
                    "overall": 46.0,
                    "ilvl": 68.0,
                }
            ],
        },
    )

    panel.setApplicantData(app, _raid_listing())

    value_label = panel._dungeon_rows[0][3]
    assert value_label.textFormat() == Qt.TextFormat.RichText
    assert "H 83 / 63" in value_label.text()
    assert "M 46 / 68" in value_label.text()
    assert percentile_colour(83.0) in value_label.text()
    assert percentile_colour(46.0) in value_label.text()
    assert percentile_colour(83.0) not in value_label.styleSheet()


def test_raid_listing_panel_remembers_manual_mplus_detail_tab(qtbot):
    panel = ApplicantInfoPanel(None, MetricPreferences())
    qtbot.addWidget(panel)
    app = _app()
    listing = _raid_listing()

    panel.setApplicantData(app, listing)
    panel._on_detail_mode_clicked("mplus")
    panel.setApplicantData(app, listing)

    assert panel._detail_mode == "mplus"
    assert panel._dungeon_rows[0][0].text() == "Pit of Saron"


@pytest.mark.real_display
def test_mplus_detail_widths_restore_after_raid_detail(qtbot):
    panel = ApplicantInfoPanel(None, MetricPreferences())
    qtbot.addWidget(panel)
    app = _app(
        rio_raid_progress={
            "N": {"boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [5, 0, 0, 0, 0, 0, 0, 0, 0]},
            "H": {"boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [3, 0, 0, 0, 0, 0, 0, 0, 0]},
            "M": {"boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [1, 0, 0, 0, 0, 0, 2, 0, 0]},
        },
        raid_boss_parses={
            "N": [{"encounter_id": 3470, "overall": 91.0, "ilvl": 78.0}],
            "H": [{"encounter_id": 3470, "overall": 83.0, "ilvl": 63.0}],
            "M": [{"encounter_id": 3470, "overall": 46.0, "ilvl": 68.0}],
        },
    )

    panel.setApplicantData(app, _raid_listing())
    assert panel._dungeon_rows[0][1].text() == "N×5 · H×3 · M×1"
    assert panel._dungeon_rows[0][3].textFormat() == Qt.TextFormat.RichText
    assert "N 91 / 78" in panel._dungeon_rows[0][3].text()
    assert "H 83 / 63" in panel._dungeon_rows[0][3].text()
    assert "M 46 / 68" in panel._dungeon_rows[0][3].text()
    assert panel._dungeon_rows[0][3].width() > DUNGEON_METRIC_WIDTH

    panel._on_detail_mode_clicked("mplus")

    assert panel._dungeon_rows[0][0].text() == "Pit of Saron"
    assert panel._dungeon_rows[0][2].text() == "+14"
    assert panel._dungeon_rows[0][3].text() == "100/80"
    assert panel._dungeon_rows[0][1].width() == DUNGEON_KEY_WIDTH
    assert panel._dungeon_rows[0][3].width() == DUNGEON_METRIC_WIDTH


def test_overlay_offers_manual_raid_boss_fetch_without_auto_queueing(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={"M": []})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        window._raid_boss_fetches_in_flight.clear()

        window._panel._on_detail_mode_clicked("mplus")
        assert window._raid_boss_fetches_in_flight == {}

        app.raid_boss_parses = {}
        window._panel._on_detail_mode_clicked("raid")

        assert window._raid_boss_fetches_in_flight == {}
        assert window._panel._status_label.text() == "Boss details not loaded"
        assert window._panel._wcl_retry_button.text() == "Load boss details"
        assert not window._panel._wcl_retry_button.isHidden()
    finally:
        window.close()


def test_manual_raid_boss_detail_button_queues_fetch(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = _QueuedPool()
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()

        assert window._raid_boss_fetches_in_flight == {}

        window._panel._wcl_retry_button.click()

        assert window._raid_boss_fetches_in_flight
    finally:
        window.close()


def _raid_idle_window(qtbot, tmp_path):
    """Build a hovered raid window showing the idle boss-detail prompt."""
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(WCLAuth("client", "secret", tmp_path), metric_preferences=prefs)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    state.add_or_update(_app(name="Scout-Ravencrest", raid_boss_parses={}))
    window = OverlayWindow(
        state, client, CharacterCache(tmp_path), tmp_path, metric_preferences=prefs
    )
    qtbot.addWidget(window)
    window._pool = None
    window._refresh_table()
    window._hover_id = "42"
    window._sync_delegate_and_panel()
    window._raid_boss_fetches_in_flight.clear()
    window._panel._on_detail_mode_clicked("mplus")
    window._panel._on_detail_mode_clicked("raid")
    assert window._panel._status_label.text() == "Boss details not loaded"
    return window


def test_raid_idle_prompt_replaced_by_inline_load_button(qtbot, tmp_path):
    window = _raid_idle_window(qtbot, tmp_path)
    try:
        panel = window._panel
        button = panel._wcl_retry_button
        assert button.text() == "Load boss details"
        assert not button.isHidden()
        assert button.parentWidget() is panel._status_row
        assert not panel._status_row.isHidden()
        assert panel._status_label.isHidden()

        window._pool = _QueuedPool()
        button.click()

        assert window._raid_boss_fetches_in_flight
        assert panel._status_label.text() == "Fetching raid boss details…"
        assert not panel._status_label.isHidden()
        assert button.isHidden()
        assert not panel._status_row.isHidden()
    finally:
        window.close()


def test_inline_load_button_stays_compact_chip(qtbot, tmp_path):
    window = _raid_idle_window(qtbot, tmp_path)
    try:
        panel = window._panel
        button = panel._wcl_retry_button
        assert button.text() == "Load boss details"
        assert button.height() == 22
        assert button.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Fixed
        assert button.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Fixed
        # The cap hugs the caption (floored at the compact-chip width) so the
        # text never elides, while Fixed policy stops panel-wide stretch.
        assert button.maximumWidth() == max(200, button.sizeHint().width())
        layout = panel._status_row.layout()
        assert layout.itemAt(0).widget() is button
        assert layout.itemAt(0).alignment() & Qt.AlignmentFlag.AlignLeft

        window.show()
        QApplication.processEvents()
        assert button.width() >= button.sizeHint().width()
        assert button.mapTo(panel, QPoint()).x() <= 12
        assert (
            button.mapTo(panel, QPoint()).x() + button.width()
            <= panel.width() - 10
        )
    finally:
        window.close()


def test_summary_flow_combines_fit_metrics_and_history(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    panel.setApplicantData(
        _timed_app(rio_previous_score=3485, rio_previous_season=0),
        _listing(),
    )

    assert isinstance(panel._summary_row.layout(), overlay_mod._BadgeFlowLayout)
    flow = panel._summary_row.layout()
    assert [flow.itemAt(index).widget() for index in range(flow.count())] == [
        panel._metric_labels["Fit"],
        panel._rio_history_label,
        panel._rio_main_history_label,
        panel._rio_warband_history_label,
        panel._metric_labels["N"],
        panel._metric_labels["H"],
        panel._metric_labels["M"],
        panel._metric_labels["M+"],
    ]
    assert not panel._summary_row.isHidden()
    for key in ("N", "H", "M", "M+", "Fit"):
        assert not panel._metric_labels[key].isHidden()
    assert not panel._rio_history_label.isHidden()
    assert panel._rio_main_history_label.isHidden()
    assert panel._rio_warband_history_label.isHidden()

    panel.setPlaceholder()
    assert panel._summary_row.isHidden()


def test_single_segment_raid_parse_renders_text_hugging_span(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=True,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)
    panel.setApplicantData(
        _app(
            raid_normal=None,
            raid_normal_median=None,
            raid_heroic=None,
            raid_heroic_median=None,
            raid_mythic=70.0,
            raid_mythic_median=60.0,
            rio_raid_progress={
                "M": {
                    "killed": 1,
                    "total": 9,
                    "boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [2, 0, 0, 0, 0, 0, 0, 0, 0],
                }
            },
            raid_boss_parses={
                "M": [
                    {
                        "encounter_id": 3470,
                        "name": "Nek'zali the Soulcoiler",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    }
                ]
            },
        ),
        _raid_listing(),
    )

    _name_label, _rio_label, wcl_key_label, value_label = panel._dungeon_rows[0]
    assert wcl_key_label.text() == ""
    # Same rendering as multi-segment rows: per-segment spans hug the text,
    # so the lone pair never paints a full-rect label background.
    assert value_label.textFormat() == Qt.TextFormat.RichText
    assert "46" in value_label.text() and "68" in value_label.text()
    assert "background-color" in value_label.text()
    assert value_label.styleSheet() == ""
    assert value_label.width() == RAID_SINGLE_METRIC_WIDTH
    assert value_label.alignment() & Qt.AlignmentFlag.AlignHCenter


def test_raid_loading_and_cooldown_states_render_as_text_in_status_row(
    qtbot, tmp_path
):
    window = _raid_idle_window(qtbot, tmp_path)
    try:
        window._pool = _QueuedPool()
        _request_visible_raid_boss_details(window)
        panel = window._panel
        assert panel._status_label.text() == "Fetching raid boss details…"
        assert not panel._status_label.isHidden()
        assert panel._wcl_retry_button.isHidden()
        assert not panel._status_row.isHidden()

        failed = next(iter(window._raid_boss_fetches_in_flight.values()))
        window._on_raid_boss_fetch_done(
            failed, {}, "network", overlay_mod.WCL_ERROR_NETWORK
        )
        assert panel._status_label.text() == "Raid boss details on cooldown…"
        assert not panel._status_label.isHidden()
        assert panel._wcl_retry_button.isHidden()
        assert not panel._status_row.isHidden()
    finally:
        window.close()


def test_raid_unavailable_error_keeps_text_with_inline_retry(qtbot, tmp_path):
    window = _raid_idle_window(qtbot, tmp_path)
    try:
        window._pool = _QueuedPool()
        _request_visible_raid_boss_details(window)
        failed = next(iter(window._raid_boss_fetches_in_flight.values()))
        window._on_raid_boss_fetch_done(
            failed,
            {},
            "GraphQL error: Encounter not found",
            overlay_mod.WCL_ERROR_GRAPHQL,
        )
        panel = window._panel
        button = panel._wcl_retry_button
        assert panel._status_label.text() == "Raid boss details unavailable"
        assert not panel._status_label.isHidden()
        assert button.text() == "Retry WCL"
        assert not button.isHidden()
        assert button.parentWidget() is panel._status_row
        assert not panel._status_row.isHidden()

        button.click()

        assert window._raid_boss_fetches_in_flight
        assert panel._status_label.text() == "Fetching raid boss details…"
    finally:
        window.close()


def test_raid_auth_failure_hides_inline_action_but_keeps_text(qtbot, tmp_path):
    window = _raid_idle_window(qtbot, tmp_path)
    try:
        window._pool = _QueuedPool()
        _request_visible_raid_boss_details(window)
        failed = next(iter(window._raid_boss_fetches_in_flight.values()))
        window._on_raid_boss_fetch_done(
            failed, {}, "Authentication failed", overlay_mod.WCL_ERROR_AUTH
        )
        panel = window._panel
        assert panel._status_label.text() == "Raid boss details unavailable"
        assert not panel._status_label.isHidden()
        assert panel._wcl_retry_button.isHidden()
        assert not panel._status_row.isHidden()
    finally:
        window.close()


def test_inline_load_button_keeps_accessibility_and_header_balance(
    qtbot, tmp_path
):
    window = _raid_idle_window(qtbot, tmp_path)
    try:
        window.show()
        panel = window._panel
        button = panel._wcl_retry_button
        assert button.focusPolicy() == Qt.FocusPolicy.TabFocus
        assert button.accessibleName() == "Load boss details for Scout-Ravencrest"
        assert button.accessibleDescription() == button.toolTip()
        assert "boss-by-boss" in button.toolTip()
        assert button in window._accessibility_tab_controls()

        window._pool = _QueuedPool()
        button.setFocus()
        qtbot.keyClick(button, Qt.Key.Key_Return)
        assert window._raid_boss_fetches_in_flight

        header = panel._unpin_button.parentWidget()
        layout = header.layout()
        assert layout.count() == 4
        assert layout.itemAt(0).widget() is panel._name_label
        assert layout.itemAt(1).widget() is panel._realm_label
        assert layout.itemAt(2).widget() is None
        assert layout.itemAt(3).widget() is panel._unpin_button
        assert button.parentWidget() is panel._status_row
    finally:
        window.close()


@pytest.mark.parametrize("pinned", [False, True])
def test_narrow_raid_header_keeps_manual_action_readable(
    qtbot, tmp_path, pinned, monkeypatch
):
    save_geometry(tmp_path, WindowGeometry(w=300, h=800))
    prefs = MetricPreferences(
        mplus=True, raid_normal=False, raid_heroic=False, raid_mythic=True
    )
    client = WCLClient(WCLAuth("client", "secret", tmp_path), metric_preferences=prefs)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    applicant = _app(name="Двенадцатьхх-СвежевательДуш", raid_boss_parses={})
    state.add_or_update(applicant)
    window = OverlayWindow(
        state, client, CharacterCache(tmp_path), tmp_path, metric_preferences=prefs
    )
    qtbot.addWidget(window)
    try:
        window._pool = _QueuedPool()
        window._resolve_hover_from_cursor = lambda: None
        window._refresh_table()
        window.show()
        window._pinned_id = "42" if pinned else None
        window._hover_id = None if pinned else "42"
        window._sync_delegate_and_panel()
        panel = window._panel
        button = panel._wcl_retry_button
        for width in (300, 388, 650, 300):
            window.resize(width, 800)
            qtbot.wait(1)
            assert window.width() == max(window.minimumWidth(), min(width, window.maximumWidth()))
            assert button.text() == "Load boss details"
            assert button.width() >= button.sizeHint().width()
            assert button.mapTo(panel, QPoint()).x() + button.width() <= panel.width() - 10
            assert panel._name_label.text() == "Двенадцатьхх"
            assert panel._realm_label.text() == "СвежевательДуш"
            assert panel._name_label.toolTip() == "Двенадцатьхх"
            assert panel._realm_label.toolTip() == "СвежевательДуш"
            assert panel._name_label.accessibleName() == "Двенадцатьхх"
            assert panel._realm_label.accessibleName() == "СвежевательДуш"
            assert panel._name_label in panel.tooltip_widgets()
            assert panel._realm_label in panel.tooltip_widgets()
            assert window._raid_boss_fetches_in_flight == {}
        rendered = []

        def record_tooltip(parent_widget, tip, _global_pos):
            rendered.append((parent_widget, tip))
            return True

        monkeypatch.setattr(overlay_mod, "_render_tooltip", record_tooltip)
        for label in (panel._name_label, panel._realm_label):
            event = QHelpEvent(QEvent.Type.ToolTip, QPoint(2, 3), QPoint(70, 90))
            assert window.eventFilter(label, event)
        assert rendered == [
            (panel._name_label, "Двенадцатьхх"),
            (panel._realm_label, "СвежевательДуш"),
        ]

        state.party_members["friend"] = RosterMember(
            applicant_id="friend",
            name="Ally",
            cls="MONK",
            spec_id=270,
            ilvl=700,
            score=0,
            role="HEALER",
            fetch_status="error",
            error_message="Connection failed",
        )
        window._on_source_tab_changed("party")
        qtbot.wait(1)
        assert panel._name_label.text() == panel._name_label.toolTip() == "Ally"
        assert panel._realm_label.text() == panel._realm_label.toolTip() == ""
        assert panel._realm_label.accessibleName() == ""
        state.party_members["friend"].name = "Longcharname-Pozzo dell'Eternità"
        state.party_members["friend"].wcl_error_kind = WCL_ERROR_MALFORMED
        window._sync_delegate_and_panel()
        qtbot.wait(1)
        assert button.text() == "Retry WCL"
        assert not button.isHidden()
        assert button.width() >= button.sizeHint().width()
        assert panel._realm_label.toolTip() == "Pozzo dell'Eternità"
        assert window._raid_boss_fetches_in_flight == {}
        window._on_source_tab_changed("applicants")
        qtbot.wait(1)
        assert panel._name_label.text() == panel._name_label.toolTip() == "Двенадцатьхх"
        assert panel._realm_label.text() == panel._realm_label.toolTip() == "СвежевательДуш"
        qtbot.keyClick(button, Qt.Key.Key_Return)
        assert len(window._raid_boss_fetches_in_flight) == 1
        panel.setPlaceholder()
        for label in (panel._name_label, panel._realm_label):
            assert label.text() == label.toolTip() == label.accessibleName() == ""
    finally:
        window.close()
        client.close()


def test_raid_boss_fetch_done_preserves_existing_mplus_data(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest")
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        base_identity = window._current_fetch_identity_for(app)
        assert base_identity is not None
        detail_identity = replace(
            base_identity,
            metric_preferences=window._raid_detail_preferences(),
        )

        window._on_raid_boss_fetch_done(
            detail_identity,
            {
                "M": [
                    {
                        "encounter_id": 3176,
                        "name": "Imperator Averzian",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    }
                ]
            },
            "",
        )

        assert app.raid_boss_parses["M"][0]["overall"] == 46.0
        assert app.mplus_dps == 80.0
        assert app.mplus_dps_median == 62.0
        assert app.mplus_dps_breakdown
    finally:
        window.close()


def test_raid_boss_cache_hit_applies_without_queueing_worker(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    raid_rows = {
        "M": [
            {
                "encounter_id": 3176,
                "name": "Imperator Averzian",
                "overall": 46.0,
                "ilvl": 68.0,
            }
        ]
    }
    cache.put_raid_boss_details(
        "Scout",
        "ravencrest",
        "EU",
        71,
        raid_rows,
        role="DPS",
        metric_preferences=MetricPreferences(
            mplus=False,
            raid_normal=False,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)
    queued_pool = _QueuedPool()
    window._pool = queued_pool
    window._panel._set_detail_mode("raid")

    try:
        assert window._launch_raid_boss_fetch_if_needed(app) is True

        assert queued_pool.tasks == []
        assert app.raid_boss_parses == raid_rows
        assert window._raid_boss_fetches_in_flight == {}
        assert window._raid_boss_fetch_waiters_by_target == {}
    finally:
        window.close()


def test_raid_boss_fetch_task_started_before_clear_does_not_repopulate_cache(
    tmp_path,
):
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    cache = CharacterCache(tmp_path)
    identity = overlay_mod._FetchIdentity(
        applicant_id="42",
        charname_key="scout",
        server_slug="ravencrest",
        region="EU",
        spec_id=71,
        metric_role="DPS",
        metric_preferences=prefs,
    )

    class _Client:
        def fetch_character_raid_boss_details(self, *_args, **_kwargs):
            return {
                "M": [
                    {
                        "encounter_id": 3176,
                        "name": "Imperator Averzian",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    }
                ]
            }

    task = _RaidBossFetchTask(identity, "Scout", _Client(), cache)
    cache.clear()
    seen: list[tuple[object, object, object, object]] = []
    task.signals.done.connect(lambda *args: seen.append(args))

    task.run()

    assert seen
    assert seen[0][1]["M"][0]["overall"] == 46.0
    assert (
        cache.get_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DPS",
            metric_preferences=prefs,
        )
        is None
    )


def test_raid_boss_fetch_task_does_not_cache_malformed_character_response(
    tmp_path,
):
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    cache = CharacterCache(tmp_path)
    identity = overlay_mod._FetchIdentity(
        applicant_id="42",
        charname_key="scout",
        server_slug="ravencrest",
        region="EU",
        spec_id=71,
        metric_role="DPS",
        metric_preferences=prefs,
    )

    class _Client:
        def fetch_character_raid_boss_details(self, *_args, **_kwargs):
            raise WCLApiError(
                "Malformed WCL response: character key is missing",
                error_kind=WCL_ERROR_MALFORMED,
            )

    task = _RaidBossFetchTask(identity, "Scout", _Client(), cache)
    network_results: list[tuple[object, object, object, object]] = []
    done_results: list[tuple[object, object, object, object]] = []
    task.signals.networkDone.connect(lambda *args: network_results.append(args))
    task.signals.done.connect(lambda *args: done_results.append(args))

    task.run()

    expected = (
        identity,
        {},
        "Malformed WCL response: character key is missing",
        WCL_ERROR_MALFORMED,
    )
    assert network_results == [expected]
    assert done_results == [expected]
    assert (
        cache.get_raid_boss_details(
            "Scout",
            "ravencrest",
            "EU",
            71,
            "DPS",
            metric_preferences=prefs,
        )
        is None
    )


def test_raid_boss_fetch_coalesces_same_target_applicant_and_party_member(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    applicant = _app(
        applicant_id="42",
        name="Scout-Ravencrest",
        raid_boss_parses={},
    )
    member = _member(
        applicant_id="scout-ravencrest",
        name="Scout-Ravencrest",
    )
    state.add_or_update(applicant)
    state.add_or_update_party_member(member)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)
    queued_pool = _QueuedPool()
    window._pool = queued_pool
    window._panel._set_detail_mode("raid")

    try:
        assert window._launch_raid_boss_fetch_if_needed(applicant) is True
        assert window._launch_raid_boss_fetch_if_needed(member) is True

        assert len(queued_pool.tasks) == 1
        assert applicant.applicant_id in window._raid_boss_fetches_in_flight
        assert f"party:{member.applicant_id}" in window._raid_boss_fetches_in_flight

        window._on_raid_boss_fetch_done(
            queued_pool.tasks[0]._identity,
            {
                "M": [
                    {
                        "encounter_id": 3176,
                        "name": "Imperator Averzian",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    }
                ]
            },
            "",
        )

        assert applicant.raid_boss_parses["M"][0]["overall"] == 46.0
        assert member.raid_boss_parses["M"][0]["overall"] == 46.0
        assert window._raid_boss_fetches_in_flight == {}
        assert window._raid_boss_fetch_waiters_by_target == {}
    finally:
        window.close()


def test_raid_boss_fetch_coalesced_failure_records_each_waiter(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    applicant = _app(
        applicant_id="42",
        name="Scout-Ravencrest",
        raid_boss_parses={},
    )
    member = _member(
        applicant_id="scout-ravencrest",
        name="Scout-Ravencrest",
    )
    state.add_or_update(applicant)
    state.add_or_update_party_member(member)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)
    queued_pool = _QueuedPool()
    window._pool = queued_pool
    window._panel._set_detail_mode("raid")

    try:
        assert window._launch_raid_boss_fetch_if_needed(applicant) is True
        assert window._launch_raid_boss_fetch_if_needed(member) is True
        assert len(queued_pool.tasks) == 1

        window._on_raid_boss_fetch_done(
            queued_pool.tasks[0]._identity,
            {},
            "network",
            overlay_mod.WCL_ERROR_NETWORK,
        )

        assert len(window._raid_boss_fetch_failures) == 2
        assert window._raid_detail_status_for(applicant) == (
            "Raid boss details on cooldown…",
            False,
            False,
        )
        assert window._raid_detail_status_for(member) == (
            "Raid boss details on cooldown…",
            False,
            False,
        )
        assert window._raid_boss_fetches_in_flight == {}
        assert window._raid_boss_fetch_waiters_by_target == {}

        assert window._launch_raid_boss_fetch_if_needed(applicant) is False
        assert window._launch_raid_boss_fetch_if_needed(member) is False
        assert len(queued_pool.tasks) == 1
    finally:
        window.close()


def test_stale_raid_boss_fetch_does_not_apply_after_difficulty_change(
    qtbot, tmp_path
):
    initial_prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    updated_prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=initial_prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(
        state, client, cache, tmp_path, metric_preferences=initial_prefs
    )
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        base_identity = window._current_fetch_identity_for(app)
        assert base_identity is not None
        stale_detail_identity = replace(
            base_identity,
            metric_preferences=window._raid_detail_preferences(),
        )

        window.apply_metric_preferences(updated_prefs, refetch_missing=False)
        window._raid_boss_fetches_in_flight.clear()

        window._on_raid_boss_fetch_done(
            stale_detail_identity,
            {
                "M": [
                    {
                        "encounter_id": 3176,
                        "name": "Imperator Averzian",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    }
                ]
            },
            "",
        )

        assert app.raid_boss_parses == {}
        assert window._raid_boss_fetches_in_flight == {}
        assert window._panel._status_label.text() == "Boss details not loaded"

        _request_visible_raid_boss_details(window)

        assert window._raid_boss_fetches_in_flight
        queued = next(iter(window._raid_boss_fetches_in_flight.values()))
        assert queued.metric_preferences.raid_heroic
        assert queued.metric_preferences.raid_mythic
    finally:
        window.close()


def test_raid_boss_fetch_failure_is_scoped_to_metric_preferences(qtbot, tmp_path):
    initial_prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    updated_prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=initial_prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(
        state, client, cache, tmp_path, metric_preferences=initial_prefs
    )
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        base_identity = window._current_fetch_identity_for(app)
        assert base_identity is not None
        failed_detail_identity = replace(
            base_identity,
            metric_preferences=window._raid_detail_preferences(),
        )

        window._on_raid_boss_fetch_done(failed_detail_identity, {}, "quota")
        window._launch_raid_boss_fetch_if_needed(app)
        assert window._raid_boss_fetches_in_flight == {}

        window.apply_metric_preferences(updated_prefs, refetch_missing=False)

        assert window._raid_boss_fetches_in_flight == {}

        _request_visible_raid_boss_details(window)

        assert window._raid_boss_fetches_in_flight
        queued = next(iter(window._raid_boss_fetches_in_flight.values()))
        assert queued.metric_preferences.raid_heroic
        assert queued.metric_preferences.raid_mythic
    finally:
        window.close()


def test_raid_boss_fetch_failure_is_scoped_to_character_identity(qtbot, tmp_path):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        base_identity = window._current_fetch_identity_for(app)
        assert base_identity is not None
        failed_detail_identity = replace(
            base_identity,
            metric_preferences=window._raid_detail_preferences(),
        )

        window._on_raid_boss_fetch_done(failed_detail_identity, {}, "quota")
        window._launch_raid_boss_fetch_if_needed(app)
        assert window._raid_boss_fetches_in_flight == {}

        app.name = "Other-Ravencrest"
        app.raid_boss_parses = {}
        _request_visible_raid_boss_details(window)

        assert window._raid_boss_fetches_in_flight
        queued = next(iter(window._raid_boss_fetches_in_flight.values()))
        assert queued.charname_key == "other"
    finally:
        window.close()


def test_retryable_raid_boss_fetch_failure_expires(qtbot, tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now[0])
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        base_identity = window._current_fetch_identity_for(app)
        assert base_identity is not None
        failed_detail_identity = replace(
            base_identity,
            metric_preferences=window._raid_detail_preferences(),
        )

        window._on_raid_boss_fetch_done(
            failed_detail_identity,
            {},
            "network",
            overlay_mod.WCL_ERROR_NETWORK,
        )
        window._launch_raid_boss_fetch_if_needed(app)
        assert window._raid_boss_fetches_in_flight == {}

        now[0] += 2.0
        _request_visible_raid_boss_details(window)

        assert window._raid_boss_fetches_in_flight
    finally:
        window.close()


def test_raid_detail_loading_status_shows_without_changing_fetch_status(
    qtbot, tmp_path
):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)

        assert window._raid_boss_fetches_in_flight
        assert window._panel._status_label.text() == "Fetching raid boss details…"
        assert app.fetch_status == "ready"
    finally:
        window.close()


def test_party_raid_detail_completion_survives_listing_clear(qtbot, tmp_path):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    member = _member("party-scout", "Scout-Ravencrest")
    member.raid_boss_parses = {}
    state.add_or_update_party_member(member)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)
    queued_pool = _QueuedPool()

    try:
        window._pool = queued_pool
        window._select_tab_state("party")
        window._refresh_table()
        window._hover_id = member.applicant_id
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)

        assert len(queued_pool.tasks) == 1
        worker_identity = queued_pool.tasks[0]._identity
        assert isinstance(queued_pool.tasks[0], _RaidBossFetchTask)

        state.listing = None
        state.clear_all()
        window.on_listing_changed()
        window.on_cleared()
        window.on_cleared()

        assert len(queued_pool.tasks) == 1
        rebound_identity = window._raid_boss_fetches_in_flight[
            "party:party-scout"
        ]
        assert rebound_identity.listing_session_generation == 2
        assert worker_identity.network_key in window._raid_boss_fetch_waiters_by_target

        rows = {
            "M": [
                {
                    "boss_name": "Dimensius",
                    "rank_percent": 81.0,
                    "median_percent": 74.0,
                    "kills": 3,
                }
            ]
        }
        window._on_raid_boss_fetch_done(worker_identity, rows, "")

        assert member.raid_boss_parses == rows
        assert window._raid_boss_fetches_in_flight == {}
        assert window._raid_boss_fetch_waiters_by_target == {}
    finally:
        client.close()


def test_refresh_panel_renders_once_when_raid_detail_fetch_starts(
    qtbot, tmp_path, monkeypatch
):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)
    calls: list[object] = []
    original_set_data = window._panel.setApplicantData

    def record_set_data(*args, **kwargs):
        calls.append(args[0])
        return original_set_data(*args, **kwargs)

    monkeypatch.setattr(window._panel, "setApplicantData", record_set_data)
    monkeypatch.setattr(window, "_resolve_visible_id", lambda: app.applicant_id)
    monkeypatch.setattr(
        window,
        "_raid_detail_status_for",
        lambda _app: ("Fetching raid boss details…", False, False),
    )
    monkeypatch.setattr(window, "_launch_raid_boss_fetch_if_needed", lambda _app: True)

    try:
        window._refresh_panel()

        assert calls == [app]
        assert window._panel._status_label.text() == "Fetching raid boss details…"
    finally:
        window.close()


def test_raid_detail_retryable_failure_shows_cooldown_status_after_done(
    qtbot, tmp_path, monkeypatch
):
    now = [100.0]
    monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now[0])
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)
        failed_detail_identity = next(iter(window._raid_boss_fetches_in_flight.values()))

        window._on_raid_boss_fetch_done(
            failed_detail_identity,
            {},
            "network",
            overlay_mod.WCL_ERROR_NETWORK,
        )

        assert window._panel._status_label.text() == "Raid boss details on cooldown…"
        assert app.fetch_status == "ready"
        assert not hasattr(app, "raid_detail_status")
    finally:
        window.close()


def test_raid_detail_cooldown_rearms_for_later_visible_failure(qtbot, tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now[0])
    prefs = MetricPreferences(
        mplus=False, raid_normal=False, raid_heroic=False, raid_mythic=True,
    )
    client = WCLClient(WCLAuth("client", "secret", tmp_path), metric_preferences=prefs)
    state = AppState()
    state.listing = _raid_listing()
    first = _app(name="First-Ravencrest")
    second = _app(applicant_id="43", name="Second-Ravencrest")
    state.add_or_update(first)
    state.add_or_update(second)
    window = OverlayWindow(state, client, CharacterCache(tmp_path), tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)
    window._pool = None

    def failed(applicant):
        resolved = window._current_raid_boss_fetch_for(applicant)
        assert resolved is not None
        window._on_raid_boss_fetch_done(resolved[0], {}, "network", overlay_mod.WCL_ERROR_NETWORK)

    def fire_timer(at):
        now[0] = at
        window._raid_boss_retry_timer.stop()
        window._raid_boss_retry_timer.timeout.emit()

    try:
        window._refresh_table()
        failed(first)
        now[0] = 101.0
        window._hover_id = second.applicant_id
        failed(second)
        panel = window._panel
        assert panel._status_label.text() == "Raid boss details on cooldown…"
        assert panel._wcl_retry_button.isHidden()

        fire_timer(101.5)
        assert panel._status_label.text() == "Raid boss details on cooldown…"
        assert window._raid_boss_retry_timer.isActive()

        fire_timer(102.5)
        assert panel._status_label.text() == "Boss details not loaded"
        assert not panel._wcl_retry_button.isHidden()
        assert not window._raid_boss_retry_timer.isActive()
        assert window._raid_boss_fetches_in_flight == {}
    finally:
        window.shutdown_fetches()
        client.close()


def test_raid_detail_permanent_failure_shows_unavailable_without_requeue(
    qtbot, tmp_path
):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)
        failed_detail_identity = next(iter(window._raid_boss_fetches_in_flight.values()))

        window._on_raid_boss_fetch_done(
            failed_detail_identity,
            {},
            "auth",
            overlay_mod.WCL_ERROR_AUTH,
        )
        window._launch_raid_boss_fetch_if_needed(app)

        assert window._raid_boss_fetches_in_flight == {}
        assert window._panel._status_label.text() == "Raid boss details unavailable"
        assert app.fetch_status == "ready"
    finally:
        window.close()


def test_raid_detail_graphql_failure_shows_manual_retry_and_requeues_without_clearing_main_data(
    qtbot, tmp_path
):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(
        name="Scout-Ravencrest",
        raid_boss_parses={},
        fetch_status="ready",
        raid_mythic=74.0,
        mplus_dps=81.0,
    )
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)
        failed_detail_identity = next(iter(window._raid_boss_fetches_in_flight.values()))

        window._on_raid_boss_fetch_done(
            failed_detail_identity,
            {},
            "GraphQL error: Encounter not found",
            overlay_mod.WCL_ERROR_GRAPHQL,
        )

        assert window._panel._status_label.text() == "Raid boss details unavailable"
        assert not window._panel._wcl_retry_button.isHidden()
        assert app.fetch_status == "ready"
        assert app.raid_mythic == 74.0
        assert app.mplus_dps == 81.0
        assert window._raid_boss_fetches_in_flight == {}

        window._retry_visible_wcl_error()

        assert app.fetch_status == "ready"
        assert app.raid_mythic == 74.0
        assert app.mplus_dps == 81.0
        assert window._raid_boss_fetches_in_flight
        assert window._panel._status_label.text() == "Fetching raid boss details…"
    finally:
        window.close()


def test_raid_detail_auth_failure_hides_manual_retry(qtbot, tmp_path):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)
        failed_detail_identity = next(iter(window._raid_boss_fetches_in_flight.values()))

        window._on_raid_boss_fetch_done(
            failed_detail_identity,
            {},
            "Authentication failed",
            overlay_mod.WCL_ERROR_AUTH,
        )

        assert window._panel._status_label.text() == "Raid boss details unavailable"
        assert window._panel._wcl_retry_button.isHidden()

        window._retry_visible_wcl_error()

        assert window._raid_boss_fetches_in_flight == {}
    finally:
        window.close()


def test_raid_detail_status_restored_when_returning_to_raid_tab_with_inflight_fetch(
    qtbot, tmp_path
):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)
        assert window._panel._status_label.text() == "Fetching raid boss details…"

        window._panel._on_detail_mode_clicked("mplus")
        assert window._panel._active_detail_mode() == "mplus"

        window._panel._on_detail_mode_clicked("raid")

        assert window._panel._status_label.text() == "Fetching raid boss details…"
        assert app.fetch_status == "ready"
    finally:
        window.close()


def test_raid_detail_cooldown_expiry_exposes_manual_load_without_auto_fetch(
    qtbot, tmp_path, monkeypatch
):
    monkeypatch.setattr(overlay_mod, "WCL_RETRY_BATCH_DELAY_MS", 50)
    monkeypatch.setattr(overlay_mod, "WCL_RETRY_CUSHION_MS", 0)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        queued_pool = _QueuedPool()
        window._pool = queued_pool
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)
        assert len(queued_pool.tasks) == 1
        failed_detail_identity = next(iter(window._raid_boss_fetches_in_flight.values()))

        window._on_raid_boss_fetch_done(
            failed_detail_identity,
            {},
            "network",
            overlay_mod.WCL_ERROR_NETWORK,
        )
        assert window._raid_boss_fetches_in_flight == {}
        assert window._raid_boss_fetch_failures

        for key in list(window._raid_boss_fetch_failures):
            window._raid_boss_fetch_failures[key] = overlay_mod._RaidBossFetchFailure(
                expires_at=time.monotonic() - 1.0,
                error_kind=overlay_mod.WCL_ERROR_NETWORK,
                message="network",
            )
        window._raid_boss_retry_timer.stop()
        window._retry_ready_raid_boss_fetches()

        assert len(queued_pool.tasks) == 1
        assert window._raid_boss_fetches_in_flight == {}
        assert window._panel._status_label.text() == "Boss details not loaded"
        assert not window._panel._wcl_retry_button.isHidden()

        window._panel._wcl_retry_button.click()

        assert len(queued_pool.tasks) == 2
        assert window._raid_boss_fetches_in_flight
        assert app.fetch_status == "ready"
    finally:
        window.close()


def test_raid_detail_cooldown_status_restored_when_returning_to_raid_tab(
    qtbot, tmp_path, monkeypatch
):
    monkeypatch.setattr(overlay_mod, "WCL_RETRY_BATCH_DELAY_MS", 500)
    monkeypatch.setattr(overlay_mod, "WCL_RETRY_CUSHION_MS", 0)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.player.full_name = "Host-Ravencrest"
    state.listing = _raid_listing()
    app = _app(name="Scout-Ravencrest", raid_boss_parses={})
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._pool = None
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()
        _request_visible_raid_boss_details(window)
        failed_detail_identity = next(iter(window._raid_boss_fetches_in_flight.values()))
        window._on_raid_boss_fetch_done(
            failed_detail_identity,
            {},
            "network",
            overlay_mod.WCL_ERROR_NETWORK,
        )
        assert window._panel._status_label.text() == "Raid boss details on cooldown…"

        window._panel._on_detail_mode_clicked("mplus")
        assert window._panel._active_detail_mode() == "mplus"

        window._panel._on_detail_mode_clicked("raid")

        assert window._panel._status_label.text() == "Raid boss details on cooldown…"
    finally:
        window.close()


def test_panel_renders_current_and_better_main_score(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    panel.setApplicantData(_app(main_score=3468))

    assert panel._rio_label.text() == "RIO 2443 · main 3468"


def test_panel_shows_local_rio_history_only_when_present(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    panel.setApplicantData(_app(rio_previous_score=2876, rio_previous_season=2))
    assert panel._rio_label.text() == "RIO 2443"
    assert panel._rio_history_label.text() == "past S3 ~2876"

    panel.setApplicantData(_app(score=0, rio_previous_score=2876, rio_previous_season=2))
    assert panel._rio_label.text() == ""
    assert panel._rio_history_label.text() == "RIO past S3 ~2876"
    assert not panel._summary_row.isHidden()

    panel.setApplicantData(
        _app(
            rio_previous_score=3485,
            rio_previous_season=0,
            rio_main_previous_score=4020,
            rio_main_previous_season=0,
            rio_warband_previous_score=4024,
            rio_warband_previous_season=0,
        )
    )
    assert panel._rio_history_label.text() == "past S1 ~3485"
    assert panel._rio_main_history_label.text() == "main past S1 ~4020"
    assert panel._rio_warband_history_label.text() == "warband past S1 ~4024"
    assert not panel._summary_row.isHidden()
    for label in (
        panel._rio_history_label,
        panel._rio_main_history_label,
        panel._rio_warband_history_label,
    ):
        assert "color: #f2d08a" in label.styleSheet()
        assert "background-color: #29251b" in label.styleSheet()

    panel.setApplicantData(
        _app(rio_main_previous_score=4210, rio_main_previous_season=0)
    )
    assert panel._rio_history_label.text() == ""
    assert panel._rio_main_history_label.text() == "main past S1 ~4210"
    assert panel._rio_warband_history_label.text() == ""

    panel.setApplicantData(
        _app(score=0, rio_main_previous_score=4210, rio_main_previous_season=0)
    )
    assert panel._rio_label.text() == ""
    assert panel._rio_history_label.text() == ""
    assert panel._rio_main_history_label.text() == "RIO main past S1 ~4210"

    panel.setApplicantData(
        _app(rio_warband_previous_score=4024, rio_warband_previous_season=0)
    )
    assert panel._rio_history_label.text() == ""
    assert panel._rio_main_history_label.text() == ""
    assert panel._rio_warband_history_label.text() == "warband past S1 ~4024"

    panel.setApplicantData(
        _app(score=0, rio_warband_previous_score=4024, rio_warband_previous_season=0)
    )
    assert panel._rio_label.text() == ""
    assert panel._rio_warband_history_label.text() == "RIO warband past S1 ~4024"

    panel.setApplicantData(_app())
    assert panel._rio_label.text() == "RIO 2443"
    assert panel._rio_history_label.text() == ""
    assert panel._rio_main_history_label.text() == ""
    assert panel._rio_warband_history_label.text() == ""
    # No history chips, but metric badges remain: the merged summary flow
    # stays visible instead of collapsing.
    assert not panel._summary_row.isHidden()

    panel.setApplicantData(_app(rio_warband_previous_score=4024, rio_warband_previous_season=0))
    panel.setPlaceholder()
    assert panel._summary_row.isHidden()


@pytest.mark.real_display
def test_panel_history_and_current_score_fit_at_minimum_width(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    panel.setStyleSheet(overlay_mod._STYLESHEET)
    panel.setApplicantData(
        _app(
            main_score=3468,
            rio_previous_score=3485,
            rio_previous_season=0,
            rio_main_previous_score=4020,
            rio_main_previous_season=0,
            rio_warband_previous_score=4024,
            rio_warband_previous_season=0,
        )
    )
    font = panel._rio_label.font()
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3.0)
    panel._rio_label.setFont(font)
    panel._rio_history_label.setFont(font)
    panel._rio_main_history_label.setFont(font)
    panel._rio_warband_history_label.setFont(font)
    panel.show()
    panel.resize(overlay_mod.USER_MIN_WINDOW_WIDTH, panel.target_height())
    QApplication.processEvents()

    assert panel._rio_label.sizeHint().width() <= panel._rio_label.width()
    assert panel._rio_history_label.sizeHint().width() <= panel._rio_history_label.width()
    assert (
        panel._rio_main_history_label.sizeHint().width()
        <= panel._rio_main_history_label.width()
    )
    assert (
        panel._rio_warband_history_label.sizeHint().width()
        <= panel._rio_warband_history_label.width()
    )
    assert panel._summary_row.isVisibleTo(panel)
    # History chips share the merged summary flow with the metric badges, so
    # they sit on the same wrapping line(s) — history keeps its pre-merge
    # position ahead of the M+ badge in flow order.
    assert panel._rio_history_label.parentWidget() is panel._summary_row
    assert panel._metric_labels["M+"].parentWidget() is panel._summary_row
    assert panel._rio_history_label.mapTo(panel, QPoint(0, 0)).y() <= (
        panel._metric_labels["M+"].mapTo(panel, QPoint(0, 0)).y()
    )


def test_context_dungeon_rows_colour_the_printed_percentile(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = replace(_listing(), key_level=17, listing_name="+17 Skyreach")
    app = _app(
        mplus_dps_breakdown=[
            {
                "name": "Skyreach",
                "parse_percent": 83.0,
                "median_percent": 83.0,
                "key_level": 16,
                "run_count": 1,
            }
        ],
    )

    panel.setApplicantData(app, listing)

    _name_label, _rio_label, wcl_key_label, value_label = panel._dungeon_rows[0]
    assert wcl_key_label.text() == "+16"
    assert value_label.text() == "83"
    assert "1 logged run" in value_label.toolTip()
    assert value_label.accessibleDescription() == value_label.toolTip()
    assert percentile_colour(83.0) in value_label.styleSheet()


@pytest.mark.parametrize("context", ["mplus", "unknown"])
def test_single_run_value_tooltip_routes_and_clears_on_reuse(qtbot, tmp_path, monkeypatch, context):
    client = WCLClient(WCLAuth("client", "secret", tmp_path))
    window = OverlayWindow(AppState(), client, CharacterCache(tmp_path), tmp_path)
    qtbot.addWidget(window)
    panel = window._panel
    listing = _listing() if context == "mplus" else None
    entry = dict(name="Skyreach", parse_percent=44.0, median_percent=None, key_level=16, run_count=1)
    app = _app(mplus_dps_breakdown=[entry])
    rendered = []
    monkeypatch.setattr(
        overlay_mod, "_render_tooltip",
        lambda parent, text, pos: rendered.append((parent, text, pos)) or True,
    )
    try:
        panel.setApplicantData(app, listing)
        value = panel._dungeon_rows[0][3]
        assert value.text() == "44"
        assert "1 logged run" in value.toolTip()
        assert "no repeat-run median" in value.accessibleDescription()
        assert value in window._action_tooltip_widgets
        position = QPoint(70, 90)
        event = QHelpEvent(QEvent.Type.ToolTip, QPoint(4, 5), position)
        assert window.eventFilter(value, event)
        assert rendered == [(value, value.toolTip(), position)]

        for updates, expected in (
            (dict(parse_percent=79.0, median_percent=65.0, run_count=3), "79/65"),
            (dict(parse_percent=52.0, median_percent=None, run_count=0), "52"),
        ):
            panel.setApplicantData(_app(mplus_dps_breakdown=[entry | updates]), listing)
            assert value.text() == expected
            assert "1 logged run" not in value.toolTip()
            assert "selected logged key +16" in value.toolTip()
            assert value.accessibleDescription() == value.toolTip()

        panel.setApplicantData(app, listing)
        panel.setApplicantData(_app(), _raid_listing())
        assert value.toolTip() == ""
        assert value.accessibleDescription() == ""
        panel.setApplicantData(app, listing)
        panel.setPlaceholder()
        assert value.isHidden()
        assert value.toolTip() == ""
        assert value.accessibleDescription() == ""
    finally:
        window.close()
        client.close()


def test_panel_renders_rio_and_wcl_dungeon_rows_side_by_side(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    app = _app(
        rio_profile=True,
        rio_dungeons=[
            {"name": "Skyreach", "key_level": 15},
            {"name": "Pit of Saron", "key_level": 16},
        ],
        mplus_dps_breakdown=[
            {
                "name": "Skyreach",
                "parse_percent": 42.0,
                "median_percent": 38.0,
                "key_level": 12,
                "run_count": 2,
            },
            {
                "name": "Pit of Saron",
                "parse_percent": 71.0,
                "median_percent": 62.0,
                "key_level": 14,
                "run_count": 2,
            },
        ],
    )

    panel.setApplicantData(app, _listing())

    name_label, rio_label, wcl_key_label, wcl_label = panel._dungeon_rows[0]
    assert name_label.text() == "Skyreach"
    assert rio_label.text() == "+15"
    assert wcl_key_label.text() == "+12"
    assert wcl_label.text() == "42/38"

    name_label, rio_label, wcl_key_label, wcl_label = panel._dungeon_rows[1]
    assert name_label.text() == "Pit of Saron"
    assert rio_label.text() == "+16"
    assert wcl_key_label.text() == "+14"
    assert wcl_label.text() == "71/62"


def test_panel_prioritises_target_dungeon_by_activity_id_when_listing_name_is_localized(
    qtbot,
):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = replace(
        _listing(),
        activity_id=512,
        dungeon_name="Королевский Покой",
    )
    app = _app(
        rio_profile=True,
        rio_dungeons=[
            {"name": "Kings' Rest", "key_level": 15},
            {"name": "Ruby Life Pools", "key_level": 16},
        ],
        mplus_dps_breakdown=[
            {
                "name": "Kings' Rest",
                "parse_percent": 42.0,
                "median_percent": 38.0,
                "key_level": 12,
                "run_count": 2,
            },
            {
                "name": "Ruby Life Pools",
                "parse_percent": 71.0,
                "median_percent": 62.0,
                "key_level": 14,
                "run_count": 2,
            },
        ],
    )

    panel.setApplicantData(app, listing)

    name_label, rio_label, wcl_key_label, wcl_label = panel._dungeon_rows[0]
    assert name_label.text() == "Kings' Rest"
    assert rio_label.text() == "+15"
    assert wcl_key_label.text() == "+12"
    assert wcl_label.text() == "42/38"


def test_panel_merges_localized_rio_row_with_wcl_activity_id_mapping(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = replace(
        _listing(),
        activity_id=512,
        dungeon_name="Королевский Покой",
    )
    app = _app(
        rio_profile=True,
        rio_dungeons=[{"name": "Королевский Покой", "key_level": 15}],
        mplus_dps_breakdown=[
            {
                "name": "Kings' Rest",
                "parse_percent": 42.0,
                "median_percent": 38.0,
                "key_level": 12,
                "run_count": 2,
            }
        ],
    )

    panel.setApplicantData(app, listing)

    name_label, rio_label, wcl_key_label, wcl_label = panel._dungeon_rows[0]
    assert name_label.text() == "Kings' Rest"
    assert rio_label.text() == "+15"
    assert wcl_key_label.text() == "+12"
    assert wcl_label.text() == "42/38"
    assert panel._dungeon_rows[1][0].isHidden()


def test_panel_renders_rio_dungeon_rows_when_wcl_has_no_logs(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    app = _app(
        fetch_status="not_found",
        mplus_dps=None,
        mplus_dps_median=None,
        mplus_dps_breakdown=[],
        rio_profile=True,
        rio_dungeons=[
            {"name": "Skyreach", "key_level": 15},
            {"name": "Pit of Saron", "key_level": 16},
        ],
    )

    panel.setApplicantData(app, _listing())

    assert panel._status_label.text() == "Not found on Warcraft Logs · RaiderIO only"
    assert not panel._status_label.isHidden()
    assert panel._state_stage.isHidden()
    name_label, rio_label, wcl_key_label, wcl_label = panel._dungeon_rows[0]
    assert name_label.text() == "Skyreach"
    assert rio_label.text() == "+15"
    assert wcl_key_label.text() == ""
    assert wcl_label.text() == ""


def test_panel_renders_rio_fit_badge_when_wcl_has_no_logs(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = _listing()
    app = _app(
        fetch_status="not_found",
        mplus_dps=None,
        mplus_dps_median=None,
        mplus_dps_breakdown=[],
        rio_profile=True,
        rio_best_key=17,
        rio_best_dungeon_key=15,
        rio_timed_at_or_above=1,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
        rio_dungeons=[{"name": "Skyreach", "key_level": 15}],
    )

    panel.setApplicantData(app, listing)

    assert "Not found on Warcraft Logs" in panel._status_label.text()
    assert "RaiderIO only" in panel._status_label.text()
    assert panel._metric_labels["Fit"].text().startswith("Fit · +16:")
    fit = scoring_mod.candidate_fit(app, listing)
    assert panel._metric_labels["Fit"].text() == f"Fit · +16: ~{round(fit.score)} · timed 8/8 · no nearby WCL"
    assert "DPS" not in panel._metric_labels["Fit"].text()
    assert panel._metric_labels["M+"].isHidden()
    assert "RIO" not in panel._metric_labels["Fit"].text()


def test_panel_explains_solo_mplus_observed_coverage_and_source(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = _listing()
    app = _app(
        mplus_dps=None,
        mplus_dps_median=None,
        mplus_dps_breakdown=[],
        rio_profile=True,
        rio_best_key=16,
        rio_best_dungeon_key=16,
        rio_timed_at_or_above=8,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
        rio_summary_activity_id=listing.activity_id,
        rio_summary_dungeon_name=listing.dungeon_name,
    )

    panel.setApplicantData(app, listing)

    assert panel._metric_labels["Fit"].text().startswith("Fit · +16:")
    assert panel._status_label.isHidden()
    assert panel._mplus_fit_status_text(app, listing) in panel._metric_labels["Fit"].toolTip()
    evidence = panel._mplus_fit_status_text(app, listing)
    assert evidence.startswith("Target +16 · best nearby timed +16 · same dungeon RIO timed +16")
    assert "Source: RaiderIO in-time keys" in evidence
    assert "8/8 dungeons timed · 8 timed at +15 or higher" in evidence
    assert "No nearby WCL logs; timed keys only" in evidence
    assert "Timed experience component 55.0/89" in evidence
    assert "WCL logs and general rating do not affect Fit" not in evidence


def test_panel_hides_fit_when_rating_has_no_timed_history(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    app = _app(
        mplus_dps=None,
        mplus_dps_median=None,
        mplus_dps_breakdown=[],
        rio_profile=False,
        rio_best_key=0,
        rio_best_dungeon_key=0,
        rio_dungeons=[],
    )

    panel.setApplicantData(app, _listing())

    assert panel._metric_labels["Fit"].isHidden()
    assert panel._metric_labels["Fit"].toolTip() == ""
    assert panel._metric_labels["Fit"].accessibleDescription() == ""
    assert panel._rio_label.text() == "RIO 2443"


def test_fit_explanation_is_available_to_mouse_and_clears_with_context(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    panel.setApplicantData(_timed_app(), _listing())

    badge = panel._metric_labels["Fit"]
    assert badge.text().startswith("Fit · +16:")
    assert badge in panel.tooltip_widgets()
    assert "not a WCL parse percentile" in badge.toolTip()
    assert "success probability" in badge.accessibleDescription()
    assert "dungeons timed" in badge.toolTip()
    assert "Evidence strength" not in badge.toolTip()
    assert panel._status_label.isHidden()

    panel.setApplicantData(_app(), None)
    assert badge.toolTip() == ""
    assert badge.accessibleDescription() == ""
    panel.setPlaceholder()
    assert panel._status_label.toolTip() == ""


@pytest.mark.parametrize("role", ["DAMAGER", "TANK", "HEALER"])
def test_zero_fit_keeps_evidence_and_damage_metric_explanation(qtbot, role):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    applicant = _app(
        role=role,
        score=0,
        main_score=0,
        rio_profile=False,
        rio_dungeons=[{"name": "Skyreach", "key_level": 5}],
        rio_best_key=0,
        rio_best_dungeon_key=0,
        mplus_dps=20,
        mplus_dps_median=20,
        mplus_dps_breakdown=[{
            "name": "Skyreach", "key_level": 5, "parse_percent": 20,
            "median_percent": 20, "run_count": 3,
        }],
    )
    listing = _listing()
    assert scoring_mod.candidate_fit(applicant, listing).score == 0

    panel.setApplicantData(applicant, listing)

    assert panel._metric_labels["Fit"].text() == "Fit · +16: ~0 · timed 1/8 · no nearby WCL"
    assert panel._metric_labels["M+"].text() == "M+ DPS 20/20 +5"
    assert "same dungeon RIO timed +5" in panel._metric_labels["Fit"].toolTip()
    assert "same dungeon WCL" not in panel._metric_labels["Fit"].toolTip()
    assert "limit:" in panel._metric_labels["Fit"].toolTip()
    assert "measure damage" in panel._metric_labels["Fit"].toolTip()
    assert "healing, survival, or utility" in panel._metric_labels["Fit"].toolTip()


def test_group_explanation_uses_overlay_tooltip_routing(qtbot, tmp_path, monkeypatch):
    client = WCLClient(WCLAuth("client", "secret", tmp_path))
    window = OverlayWindow(AppState(), client, CharacterCache(tmp_path), tmp_path)
    qtbot.addWidget(window)
    package = PackageFit(score=73.0, display="G2 FIT 73", size=2,
                         is_complete=True, available_count=2)
    window._panel.setApplicantData(_app(), package=package)
    label = window._panel._package_label
    rendered = []
    monkeypatch.setattr(
        overlay_mod,
        "_render_tooltip",
        lambda parent, text, pos: rendered.append((parent, text, pos)) or True,
    )
    position = QPoint(70, 90)
    event = QHelpEvent(QEvent.Type.ToolTip, QPoint(4, 5), position)
    try:
        assert label in window._action_tooltip_widgets
        assert window.eventFilter(label, event)
        assert rendered == [(label, label.toolTip(), position)]
        assert "every member's target evidence" in label.toolTip()
        window._panel.setApplicantData(_app(), package=None)
        assert label.toolTip() == ""
    finally:
        window.close()
        client.close()


def test_panel_keeps_grey_same_dungeon_quality_visible(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    app = _timed_app(
        key=20,
        mplus_dps_breakdown=[
            {
                "name": "Skyreach",
                "key_level": 20,
                "parse_percent": 31.0,
                "median_percent": 31.0,
                "run_count": 1,
            }
        ]
    )

    panel.setApplicantData(app, _listing())

    text = panel._metric_labels["Fit"].toolTip()
    assert "no nearby timed key evidence" in text
    assert "same dungeon RIO timed +20" in text
    assert "same dungeon WCL" not in text
    assert "limit: no nearby WCL logs" in text
    assert "1/8 dungeons timed" in text
    assert "Nearby logged performance is primary" in text
    assert panel._dungeon_rows[0][3].text() == "31"
    assert "1 logged run" in panel._dungeon_rows[0][3].toolTip()
    assert panel._dungeon_rows[0][2].text() == "+20"


def test_panel_does_not_label_far_key_as_nearby_and_omits_generic_dungeon(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = replace(_listing(), activity_id=0, dungeon_name="Mythic+")
    app = _timed_app(
        key=20, dungeon="Pit of Saron",
        mplus_dps_breakdown=[
            {
                "name": "Pit of Saron",
                "key_level": 20,
                "parse_percent": 85.0,
                "median_percent": 78.0,
                "run_count": 2,
            }
        ]
    )

    panel.setApplicantData(app, listing)

    text = panel._metric_labels["Fit"].toolTip()
    assert "no nearby timed key evidence" in text
    assert "best evidence" not in text
    assert "same dungeon" not in text


def test_panel_accessibility_metadata_tracks_mplus_raid_and_error_status(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=True,
            raid_normal=True,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)

    panel.setApplicantData(_timed_app(), _listing())

    assert panel._status_label.accessibleName() == ""
    assert panel._status_label.isHidden()
    assert "Target +16" in panel._metric_labels["Fit"].toolTip()
    assert "not a WCL parse percentile or a success probability" in panel._metric_labels["Fit"].accessibleDescription()

    panel.setApplicantData(
        _app(),
        _raid_listing(),
        raid_detail_status="Raid boss details ready",
    )

    assert panel._status_label.text() == "Raid boss details ready"
    assert panel._status_label.accessibleDescription() == ""

    panel.setApplicantData(
        _app(fetch_status="error", error_message="quota exhausted"),
        _listing(),
    )

    assert "WCL error: quota exhausted" in panel._status_label.text()
    assert panel._status_label.accessibleDescription() == ""


def test_panel_omits_mplus_evidence_when_mplus_metric_is_disabled(qtbot):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(
            mplus=False,
            raid_normal=True,
            raid_heroic=False,
            raid_mythic=True,
        ),
    )
    qtbot.addWidget(panel)
    package = PackageFit(
        context=CONTEXT_MPLUS,
        score=73.0,
        label="fit",
        display="G2 fit 73",
        colour="#a335ee",
        size=2,
        is_complete=True, available_count=2,
        high_score=91.0,
        average_score=74.0,
        low_score=52.0,
    )

    panel.setApplicantData(_app(), _listing(), package=package)

    assert panel._metric_labels["M+"].isHidden()
    assert panel._status_label.text() == ""
    assert panel._status_label.isHidden()
    assert panel._package_label.text() == ""
    assert panel._package_label.isHidden()
    assert panel._package_label.accessibleDescription() == ""


def test_panel_evidence_copy_reflows_at_content_safe_width_with_eight_rows(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    app = _app(
        rio_dungeons=[{"name": f"Dungeon {index}", "key_level": 16} for index in range(8)],
        mplus_dps_breakdown=[
            {
                "name": f"Dungeon {index}",
                "key_level": 14 + (index % 5),
                "parse_percent": 80.0 - index,
                "median_percent": 70.0 - index,
                "run_count": 2,
            }
            for index in range(8)
        ]
    )
    panel.setApplicantData(app, _listing())
    target_height = panel.target_height()
    panel.setMinimumHeight(target_height)
    panel.setMaximumHeight(target_height)
    panel.show()
    compact_width = overlay_mod.USER_MIN_WINDOW_WIDTH

    for width in (650, compact_width, 650):
        panel.resize(width, target_height)
        QApplication.processEvents()
        target_height = panel.target_height()
        panel.setFixedHeight(target_height)
        QApplication.processEvents()
        assert panel.width() == width
        last_name = panel._dungeon_rows[7][0]
        last_bottom = last_name.mapTo(panel, QPoint(0, 0)).y() + last_name.height()
        assert not last_name.isHidden()
        assert panel._status_label.isHidden()
        assert "dungeons timed" in panel._metric_labels["Fit"].toolTip()
        assert last_bottom <= panel.contentsRect().bottom()
        assert panel.target_height() == target_height


def test_panel_renders_group_package_line(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    package = PackageFit(
        score=73.0,
        label="FIT",
        display="G2 FIT 73",
        colour="#a335ee",
        size=2,
        is_complete=True, available_count=2,
        high_score=91.0,
        average_score=74.0,
        low_score=52.0,
        tank_count=1,
        dps_count=1,
    )

    panel.setApplicantData(_app(), package=package)

    assert panel._package_label.text() == "Group (2) · Fit ~73"
    assert "1T/0H/1DPS" in panel._package_label.toolTip()
    assert "high 91 · avg 74 · low 52" in panel._package_label.toolTip()
    assert "2/2 members have target evidence" in panel._package_label.toolTip()
    assert panel._package_label.accessibleName() == ""
    assert "evidence strength" not in panel._package_label.accessibleDescription()
    assert "not a success probability" in (
        panel._package_label.accessibleDescription()
    )
    assert not panel._package_label.isHidden()

    panel.setApplicantData(_app(), package=None)

    assert panel._package_label.accessibleDescription() == ""


def test_panel_renders_real_mplus_package_without_blank_label(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = _listing()
    skyreach_log = {
        "name": "Skyreach",
        "key_level": 16,
        "parse_percent": 82.0,
        "median_percent": 74.0,
        "run_count": 3,
    }
    follower_log = {
        "name": "Skyreach",
        "key_level": 15,
        "parse_percent": 72.0,
        "median_percent": 68.0,
        "run_count": 3,
    }
    leader = _app(
        applicant_id="10:1",
        rio_dungeons=[{"name": "Skyreach", "key_level": 16}],
        mplus_dps_breakdown=[skyreach_log],
    )
    follower = _app(
        applicant_id="10:2",
        rio_dungeons=[{"name": "Skyreach", "key_level": 15}],
        mplus_dps_breakdown=[follower_log],
    )
    package = package_fit([leader, follower], listing)

    panel.setApplicantData(follower, listing, package=package)

    assert panel._package_label.text() == f"Group (2) · Fit ~{round(package.score)}"
    assert " · hi/avg/low " in panel._package_label.toolTip()
    assert " · 0T/0H/2DPS" in panel._package_label.toolTip()
    assert "2/2 members have target evidence" in panel._package_label.toolTip()
    assert " · this low" in panel._package_label.toolTip()
    assert "Group  " not in panel._package_label.text()
    assert not panel._package_label.isHidden()


def test_panel_explains_incomplete_group_member_statuses(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    package = PackageFit(
        context=CONTEXT_MPLUS,
        score=48.0,
        label="fit",
        display="G5 fit 48",
        colour="#1eff00",
        size=5,
        available_count=1, unavailable_count=4,
        high_score=82.0,
        average_score=51.0,
        low_score=0.0,
        tank_count=1,
        healer_count=1,
        dps_count=2,
        unknown_role_count=1,
        loading_count=2,
        error_count=1,
        not_found_count=1,
    )

    panel.setApplicantData(_app(fetch_status="loading"), _listing(), package=package)

    text = panel._package_label.toolTip()
    assert "1T/1H/2DPS" in text
    assert "unknown 1" in text
    assert "loading 2" in text
    assert "error 1" in text
    assert "not found 1" in text
    description = panel._package_label.accessibleDescription()
    assert "1 tank, 1 healer, 2 damage dealers, 1 unknown role" in description
    assert "2 members loading" in description
    assert "1 WCL error" in description
    assert "1 member not found on WCL" in description


def test_panel_hides_group_package_line_for_solo(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    panel.setApplicantData(_app(), package=PackageFit(size=1, score=80.0))

    assert panel._package_label.isHidden()


@pytest.mark.real_display
def test_healer_panel_uses_dps_breakdown_and_ignores_legacy_hps(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    healer = _app(
        role="HEALER",
        mplus_dps=99.0,
        mplus_dps_median=88.0,
        mplus_hps=85.0,
        mplus_hps_median=70.0,
        mplus_dps_breakdown=[
            {
                "name": "Damage Dungeon",
                "parse_percent": 99.0,
                "median_percent": 88.0,
                "key_level": 20,
                "run_count": 2,
            }
        ],
        mplus_hps_breakdown=[
            {
                "name": "Healing Dungeon",
                "parse_percent": 85.0,
                "median_percent": 70.0,
                "key_level": 12,
                "run_count": 2,
            }
        ],
    )

    panel.setApplicantData(healer)

    assert panel._metric_labels["M+"].text() == "M+ DPS 99/88 +20"
    assert panel._dungeon_rows[0][0].text() == "Damage Dungeon"


def test_malformed_mplus_breakdown_renders_safe_fallbacks(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    app = _app(
        mplus_dps_breakdown=[
            {
                "name": "Valid",
                "parse_percent": "72.5",
                "median_percent": "60",
                "key_level": "12",
                "run_count": "2",
            },
            {
                "name": "Bad Cache",
                "parse_percent": "nope",
                "median_percent": "101",
                "key_level": "14.5",
                "run_count": "x",
            },
        ]
    )

    panel.setApplicantData(app)

    assert panel._dungeon_rows[0][0].text() == "Valid"
    assert panel._dungeon_rows[0][1].text() == ""
    assert panel._dungeon_rows[0][2].text() == "+12"
    assert panel._dungeon_rows[0][3].text() == "72/60"
    assert panel._dungeon_rows[1][0].text() == "Bad Cache"
    assert panel._dungeon_rows[1][1].text() == ""
    assert panel._dungeon_rows[1][2].text() == ""
    assert panel._dungeon_rows[1][3].text() == ""


def test_status_states_hide_metrics_and_dungeons(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    panel.setApplicantData(_app(fetch_status="loading"))

    assert panel._status_label.text() == "Fetching from Warcraft Logs…"
    assert panel._status_label.isHidden()
    assert not panel._state_stage.isHidden()
    assert panel._state_text_label.text() == "Fetching from Warcraft Logs…"
    assert panel._state_icon_label.text() == "…"
    assert all(label.isHidden() for label in panel._metric_labels.values())
    assert panel._dungeon_widget.isHidden()
    assert panel.target_height() == INFO_PANEL_PREFERRED_HEIGHT

    panel.setApplicantData(_app(fetch_status="error", error_message="bad token"))
    assert panel._status_label.text() == "WCL error: bad token"
    assert not panel._state_stage.isHidden()
    assert panel._state_icon_label.text() == "!"

    panel.setApplicantData(_app(fetch_status="not_found"))
    assert panel._status_label.text() == "Not found on Warcraft Logs"
    assert not panel._state_stage.isHidden()
    assert panel._state_icon_label.text() == "○"


def test_centered_status_owns_remaining_panel_body(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    panel.setMinimumHeight(INFO_PANEL_PREFERRED_HEIGHT)
    panel.setMaximumHeight(INFO_PANEL_PREFERRED_HEIGHT)
    panel.resize(650, INFO_PANEL_PREFERRED_HEIGHT)
    panel.setApplicantData(_app(fetch_status="loading"))
    panel.show()
    QApplication.processEvents()

    stage_rect = panel._state_stage.rect()
    card_rect = panel._state_card.geometry()
    assert panel._bottom_filler.isHidden()
    assert panel._state_stage.geometry().bottom() >= panel.height() - 8
    assert stage_rect.height() > 100
    assert abs(card_rect.center().y() - stage_rect.center().y()) <= 2


def test_centered_long_error_is_bounded_with_full_tooltip(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    panel.setMinimumHeight(INFO_PANEL_PREFERRED_HEIGHT)
    panel.setMaximumHeight(INFO_PANEL_PREFERRED_HEIGHT)
    panel.resize(300, INFO_PANEL_PREFERRED_HEIGHT)
    raw_error = "GraphQL error: " + ("upstream proxy returned malformed data; " * 12)
    full_status = f"WCL error: {raw_error}"
    panel.setApplicantData(_app(fetch_status="error", error_message=raw_error))
    panel.show()
    QApplication.processEvents()

    assert not panel._state_stage.isHidden()
    assert panel._status_label.text() == full_status
    assert len(panel._state_text_label.text()) <= 120
    assert panel._state_text_label.text().endswith("…")
    assert panel._state_text_label.toolTip() == full_status
    assert panel._state_text_label.minimumSizeHint().height() <= (
        panel._state_text_label.height()
    )


def test_overlay_centered_long_error_does_not_expand_for_hidden_full_status(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    raw_error = "GraphQL error: " + ("upstream proxy returned malformed data; " * 12)
    full_status = f"WCL error: {raw_error}"
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="error",
            score=0,
            mplus_dps=None,
            mplus_dps_median=None,
            mplus_dps_breakdown=[],
            fetch_status="error",
            error_message=raw_error,
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.resize(300, window.height())
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        window._hover_id = "error"
        window._sync_delegate_and_panel()
        QApplication.processEvents()

        panel = window._panel
        assert panel._status_label.isHidden()
        assert panel._status_label.text() == full_status
        assert not panel._state_stage.isHidden()
        assert len(panel._state_text_label.text()) <= 120
        assert panel._state_text_label.toolTip() == full_status
        assert panel._state_text_label.heightForWidth(
            panel._state_text_label.width()
        ) <= panel._state_text_label.height()
        assert panel.target_height() == INFO_PANEL_PREFERRED_HEIGHT
        assert panel.height() == INFO_PANEL_PREFERRED_HEIGHT
    finally:
        client.close()


def test_centered_long_error_uses_overlay_tooltip_bypass(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    raw_error = "GraphQL error: " + ("upstream proxy returned malformed data; " * 12)
    full_status = f"WCL error: {raw_error}"
    window._panel.setApplicantData(_app(fetch_status="error", error_message=raw_error))
    label = window._panel._state_text_label
    rendered: list[tuple[QWidget, str, QPoint]] = []

    def record_tooltip(parent_widget, tip: str, global_pos: QPoint) -> bool:
        rendered.append((parent_widget, tip, global_pos))
        return True

    monkeypatch.setattr(overlay_mod, "_render_tooltip", record_tooltip)
    global_pos = QPoint(70, 90)
    event = QHelpEvent(QEvent.Type.ToolTip, QPoint(4, 5), global_pos)

    try:
        assert label in window._action_tooltip_widgets
        assert window.eventFilter(label, event) is True
        assert rendered == [(label, full_status, global_pos)]
    finally:
        client.close()


def test_wcl_retry_button_visibility_is_explicitly_gated(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    clicks: list[str] = []
    panel.wclRetryRequested.connect(lambda: clicks.append("retry"))

    panel.setApplicantData(
        _app(
            fetch_status="error",
            error_message="GraphQL error: proxy exploded",
            wcl_error_kind=overlay_mod.WCL_ERROR_GRAPHQL,
        ),
        wcl_retry_available=True,
    )

    assert not panel._wcl_retry_button.isHidden()
    panel._wcl_retry_button.click()
    assert clicks == ["retry"]

    panel.setApplicantData(
        _app(
            fetch_status="error",
            error_message="Authentication failed",
            wcl_error_kind=overlay_mod.WCL_ERROR_AUTH,
        ),
        wcl_retry_available=False,
    )
    assert panel._wcl_retry_button.isHidden()

    panel.setApplicantData(_app(fetch_status="loading"), wcl_retry_available=True)
    assert panel._wcl_retry_button.isHidden()

    panel.setPlaceholder()
    assert panel._wcl_retry_button.isHidden()


def test_panel_explains_private_wcl_rankings_without_retry(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    panel.setApplicantData(
        _app(
            fetch_status="restricted",
            error_message="Rankings are private on Warcraft Logs",
            wcl_error_kind="restricted",
        ),
        wcl_retry_available=True,
    )

    assert "Private Warcraft Logs rankings" in panel._state_text_label.text()
    assert panel._wcl_retry_button.isHidden()


def test_panel_explains_error_mplus_fit_uses_raiderio_only(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    listing = _listing()
    app = _app(
        fetch_status="error",
        error_message="bad token",
        mplus_dps=None,
        mplus_dps_median=None,
        mplus_dps_breakdown=[],
        rio_profile=True,
        rio_best_key=17,
        rio_best_dungeon_key=16,
        rio_timed_at_or_above=1,
        rio_timed_at_or_above_minus1=8,
        rio_timed_at_or_above_minus2=8,
        rio_completed_at_or_above_minus1=8,
        rio_dungeon_count=8,
        rio_summary_target_key=listing.key_level,
    )

    panel.setApplicantData(app, listing)

    assert panel._metric_labels["Fit"].text().startswith("Fit · +16:")
    assert panel._status_label.text() == "WCL error: bad token · RaiderIO only"
    assert not panel._status_label.isHidden()
    assert panel._state_stage.isHidden()


def test_ready_no_data_shows_compact_status(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    panel.setApplicantData(
        _app(
            raid_normal=None,
            raid_normal_median=None,
            raid_heroic=None,
            raid_heroic_median=None,
            raid_mythic=None,
            raid_mythic_median=None,
            mplus_dps=None,
            mplus_dps_median=None,
            mplus_dps_breakdown=[],
        )
    )

    assert panel._status_label.text() == "No Warcraft Logs data"
    assert panel._status_label.isHidden()
    assert not panel._state_stage.isHidden()
    assert panel._state_text_label.text() == "No Warcraft Logs data"
    assert panel._state_icon_label.text() == "—"
    assert panel._dungeon_widget.isHidden()
    assert panel.target_height() == INFO_PANEL_PREFERRED_HEIGHT


@pytest.mark.real_display
def test_panel_external_text_labels_use_plain_text(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)

    panel.setApplicantData(
        _app(
            name="<bad>-Realm",
            mplus_dps_breakdown=[
                {
                    "name": "<script>Dungeon",
                    "parse_percent": 50.0,
                    "median_percent": None,
                    "key_level": 12,
                    "run_count": 1,
                }
            ],
        )
    )

    assert panel._name_label.textFormat() == Qt.TextFormat.PlainText
    assert panel._name_label.text() == "<bad>"
    assert panel._dungeon_rows[0][0].textFormat() == Qt.TextFormat.PlainText
    assert panel._dungeon_rows[0][0].text() == "<script>Dungeon"


def test_overlay_window_minimum_size_preserves_saved_compact_resize(qtbot, tmp_path):
    save_geometry(tmp_path, WindowGeometry(w=320, h=240))
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        metric_preferences=MetricPreferences(),
    )
    qtbot.addWidget(window)

    try:
        assert window.minimumSize().width() <= 320
        assert window.minimumSize().height() <= 240

        window.resize(320, 240)
        QApplication.processEvents()

        assert window.width() == 320
        assert window.height() == 240
    finally:
        client.close()


@pytest.mark.real_display
def test_footer_chips_and_resize_grip_do_not_clip_or_overlap(qtbot, tmp_path):
    save_geometry(tmp_path, WindowGeometry(w=300, h=240))
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(), client, cache, tmp_path,
        metric_preferences=MetricPreferences(
            mplus=True, raid_normal=True, raid_heroic=True, raid_mythic=True,
        ),
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)
    footer = window._status_label.parentWidget()
    cases = (
        ("WCL 100%", "critical", "Auth offline", "warning", "Addon update", "warning"),
        ("WCL 12 active", "active", "Auth failed", "critical", "Shot failed", "critical"),
        ("WCL 12 active", "active", "Auth ready", "neutral", "Shot restored", "active"),
        ("WCL 12 active", "active", "Auth issue", "warning", "Shot partial", "warning"),
        ("WCL —/—", "neutral", "Auth —", "neutral", "Shot 99h ago", "neutral"),
    )

    try:
        assert footer is not None
        assert window.maximumWidth() >= overlay_mod.STATUS_ROW_SINGLE_LINE_MIN_WIDTH
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        for width in (
            window.minimumWidth(),
            overlay_mod.STATUS_ROW_SINGLE_LINE_MIN_WIDTH - 1,
            overlay_mod.STATUS_ROW_SINGLE_LINE_MIN_WIDTH,
            window.maximumWidth(),
            window.minimumWidth(),
        ):
            window.resize(width, 240)
            for (
                quota_text,
                quota_state,
                auth_text,
                auth_state,
                shot_text,
                shot_state,
            ) in cases:
                window._status_label.setText(quota_text)
                window._set_status_chip_state(window._status_label, quota_state)
                window._auth_label.setText(auth_text)
                window._set_status_chip_state(window._auth_label, auth_state)
                window._health_label.setText(shot_text)
                window._set_status_chip_state(window._health_label, shot_state)
                QApplication.processEvents()

                for label in (
                    window._status_label,
                    window._auth_label,
                    window._health_label,
                ):
                    text_width = label.fontMetrics().horizontalAdvance(label.text())
                    assert text_width <= label.contentsRect().width()
                    assert label.sizeHint().width() <= label.width()
                if window.width() < overlay_mod.STATUS_ROW_SINGLE_LINE_MIN_WIDTH:
                    assert window._status_row_compact is True
                    assert window._status_label.geometry().right() < (
                        window._health_label.geometry().left()
                    )
                    assert window._auth_label.geometry().right() < (
                        window._size_grip.geometry().left()
                    )
                else:
                    assert window._status_row_compact is False
                    assert window._status_label.geometry().right() < (
                        window._auth_label.geometry().left()
                    )
                    assert window._auth_label.geometry().right() < (
                        window._health_label.geometry().left()
                    )
                    assert window._health_label.geometry().right() < (
                        window._size_grip.geometry().left()
                    )
                grip_hint = window._size_grip.sizeHint()
                assert window._size_grip.width() <= grip_hint.width() + 2
                assert window._size_grip.height() <= grip_hint.height() + 2
                assert footer.rect().contains(window._size_grip.geometry())
                assert (
                    footer.rect().right() - window._size_grip.geometry().right()
                    <= 3
                )

        assert window._status_label.accessibleName() == "Warcraft Logs quota status"
        assert window._auth_label.accessibleName() == (
            "Warcraft Logs credential and API status"
        )
        assert window._health_label.accessibleName() == (
            "Screenshot freshness status"
        )
        assert window._size_grip.accessibleName() == "Resize ApplicantScout overlay"
    finally:
        try:
            window.shutdown_fetches()
        finally:
            client.close()


def test_compact_metric_table_exposes_horizontal_overflow_scrollbar(qtbot, tmp_path):
    save_geometry(tmp_path, WindowGeometry(w=320, h=240))
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        metric_preferences=prefs,
    )
    qtbot.addWidget(window)

    try:
        window.resize(320, 240)
        window.show()
        qtbot.waitUntil(lambda: window._table.viewport().width() > 0, timeout=1000)
        QApplication.processEvents()

        assert (
            window._table.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        scroll_bar = window._table.horizontalScrollBar()
        assert scroll_bar is not None
        assert scroll_bar.maximum() > 0
    finally:
        client.close()


def test_overlay_table_position_stays_fixed_when_panel_dungeon_rows_change(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.setGeometry(40, 40, 572, 440)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        QApplication.processEvents()

        compact = _app(
            applicant_id="compact",
            fetch_status="ready",
            mplus_dps=None,
            mplus_dps_median=None,
            mplus_dps_breakdown=[],
            rio_dungeons=[],
        )
        detailed = _app(
            applicant_id="detailed",
            fetch_status="ready",
            mplus_dps=90.0,
            mplus_dps_median=80.0,
            mplus_dps_breakdown=[
                {
                    "name": f"Dungeon {idx}",
                    "parse_percent": 80.0 + idx,
                    "median_percent": 70.0 + idx,
                    "key_level": 10 + idx,
                    "run_count": 2,
                }
                for idx in range(8)
            ],
        )

        window._panel.setApplicantData(compact, _listing())
        QApplication.processEvents()
        compact_table_y = window._table.geometry().y()

        window._panel.setApplicantData(detailed, _listing())
        QApplication.processEvents()

        assert window._table.geometry().y() == compact_table_y
    finally:
        client.close()


def test_compact_overlay_table_screen_position_stays_fixed_when_panel_expands_up(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    compact = _app(
        applicant_id="compact",
        fetch_status="ready",
        mplus_dps=None,
        mplus_dps_median=None,
        mplus_dps_breakdown=[],
        rio_dungeons=[],
    )
    detailed = _app(
        applicant_id="detailed",
        fetch_status="ready",
        mplus_dps=90.0,
        mplus_dps_median=80.0,
        mplus_dps_breakdown=[
            {
                "name": f"Dungeon {idx}",
                "parse_percent": 80.0 + idx,
                "median_percent": 70.0 + idx,
                "key_level": 10 + idx,
                "run_count": 2,
            }
            for idx in range(8)
        ],
    )
    state.add_or_update(compact)
    state.add_or_update(detailed)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        # Leave enough headroom for the full panel so the screen-edge clamp does
        # not mask the upward-anchor contract this test exercises.
        window.setGeometry(160, 400, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()
        window._table.setMouseTracking(False)
        viewport = window._table.viewport()
        if viewport is not None:
            viewport.setMouseTracking(False)

        window._hover_id = "compact"
        window._sync_delegate_and_panel()
        QApplication.processEvents()
        compact_table_top = window._table.mapToGlobal(QPoint(0, 0)).y()

        window._hover_id = "detailed"
        window._sync_delegate_and_panel()
        QApplication.processEvents()

        table_top = window._table.mapToGlobal(QPoint(0, 0)).y()
        # Qt's native Windows metrics can differ by a few pixels across hosted
        # runner images; the user-facing contract is no visible table jump.
        assert abs(table_top - compact_table_top) <= 4
        assert window._panel.height() > 80
        assert window.y() < 400
    finally:
        client.close()


def test_applicant_rows_use_compact_gap_free_sections(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="first", name="First-Realm"))
    state.add_or_update(_app(applicant_id="second", name="Second-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        assert window._table.rowHeight(0) == APPLICANT_ROW_HEIGHT
        assert window._table.rowHeight(1) == APPLICANT_ROW_HEIGHT
        assert window._table.rowViewportPosition(1) == (
            window._table.rowViewportPosition(0) + APPLICANT_ROW_HEIGHT
        )
        for y in range(
            window._table.rowViewportPosition(0),
            window._table.rowViewportPosition(1) + APPLICANT_ROW_HEIGHT,
        ):
            assert window._table.rowAt(y) in (0, 1)
    finally:
        client.close()


@pytest.mark.parametrize("class_name", ["DEATHKNIGHT", "DEMONHUNTER", "PRIEST"])
def test_spec_cell_text_uses_contrast_for_class_background(
    qtbot, tmp_path, class_name
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    applicant = _app(applicant_id="contrast", cls=class_name)
    state.add_or_update(applicant)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        item = window._table.item(window._row_for_id[applicant.applicant_id], COL_SPEC)
        class_colour = overlay_mod.CLASS_COLOURS[class_name]

        assert item.background().color() == QColor(class_colour)
        assert item.foreground().color() == QColor(
            overlay_mod._text_colour_for_bg(class_colour)
        )
    finally:
        client.close()


def test_overlay_stylesheet_keeps_data_driven_cell_backgrounds_visible(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    applicant = _app(applicant_id="visible-bg", cls="PRIEST", spec_id=258)
    state.add_or_update(applicant)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()
        item = window._table.item(window._row_for_id[applicant.applicant_id], COL_SPEC)
        item_rect = window._table.visualItemRect(item)
        viewport = window._table.viewport()
        assert viewport is not None

        rendered = viewport.grab().toImage()
        sample = rendered.pixelColor(item_rect.right() - 3, item_rect.center().y())

        assert sample.red() >= 245
        assert sample.green() >= 245
        assert sample.blue() >= 245
    finally:
        client.close()


def test_panel_height_does_not_shrink_between_hovered_applicants(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="first", name="First-Realm"))
    state.add_or_update(_app(applicant_id="second", name="Second-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.setGeometry(160, 400, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        def requested_height() -> int:
            current = window._panel._current_applicant
            if current is not None and current.applicant_id == "first":
                return 320
            return 238

        monkeypatch.setattr(window._panel, "target_height", requested_height)
        window._on_cell_entered(window._row_for_id["first"], COL_NAME)
        QApplication.processEvents()
        expanded_geometry = window.geometry()
        expanded_table_top = window._table.mapToGlobal(QPoint(0, 0)).y()

        window._on_cell_entered(window._row_for_id["second"], COL_NAME)
        QApplication.processEvents()

        assert window._hover_id == "second"
        assert window._panel.height() == 320
        assert window.geometry() == expanded_geometry
        assert window._table.mapToGlobal(QPoint(0, 0)).y() == expanded_table_top
    finally:
        client.close()


def test_panel_height_reservation_releases_after_pointer_leaves_table(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="tall", name="Tall-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.setGeometry(160, 400, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        monkeypatch.setattr(
            window._panel,
            "target_height",
            lambda: 320 if window._hover_id == "tall" else 238,
        )
        window._on_cell_entered(window._row_for_id["tall"], COL_NAME)
        QApplication.processEvents()
        table_top = window._table.mapToGlobal(QPoint(0, 0)).y()

        monkeypatch.setattr(window, "_resolve_hover_from_cursor", lambda: None)
        viewport = window._table.viewport()
        assert viewport is not None
        window.eventFilter(viewport, QEvent(QEvent.Type.Leave))
        QApplication.processEvents()

        assert window._hover_id is None
        assert window._hover_by_tab[window._active_tab] is None
        assert window._panel_reserved_height == INFO_PANEL_PREFERRED_HEIGHT
        assert window._panel.height() == INFO_PANEL_PREFERRED_HEIGHT
        assert window._table.mapToGlobal(QPoint(0, 0)).y() == table_top
    finally:
        client.close()


def test_panel_height_change_batches_window_updates_to_avoid_hover_jitter(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="detailed",
            fetch_status="ready",
            mplus_dps=90.0,
            mplus_dps_median=80.0,
            mplus_dps_breakdown=[
                {
                    "name": f"Dungeon {idx}",
                    "parse_percent": 80.0 + idx,
                    "median_percent": 70.0 + idx,
                    "key_level": 10 + idx,
                    "run_count": 2,
                }
                for idx in range(8)
            ],
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    update_states: list[bool] = []
    panel_mutations: list[bool] = []
    geometry_mutations: list[bool] = []
    original_updates = window.setUpdatesEnabled
    original_fixed = window._panel.setFixedHeight
    original_viewport = window._panel_scroll.setFixedHeight
    original_geometry = window._set_geometry_without_persist

    def record_updates(enabled: bool) -> None:
        update_states.append(enabled)
        original_updates(enabled)

    def record_fixed(height: int) -> None:
        panel_mutations.append(window.updatesEnabled())
        original_fixed(height)

    def record_viewport(height: int) -> None:
        panel_mutations.append(window.updatesEnabled())
        original_viewport(height)

    def record_geometry(x: int, y: int, w: int, h: int) -> None:
        geometry_mutations.append(window.updatesEnabled())
        original_geometry(x, y, w, h)

    monkeypatch.setattr(window, "setUpdatesEnabled", record_updates)
    monkeypatch.setattr(window._panel, "setFixedHeight", record_fixed)
    monkeypatch.setattr(window._panel_scroll, "setFixedHeight", record_viewport)
    monkeypatch.setattr(window, "_set_geometry_without_persist", record_geometry)

    try:
        window.setGeometry(160, 180, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        window._hover_id = "detailed"
        window._sync_delegate_and_panel()

        assert panel_mutations
        assert geometry_mutations
        assert not any(panel_mutations)
        assert not any(geometry_mutations)
        assert update_states[0] is False
        assert update_states[-1] is True
    finally:
        client.close()


def test_sync_delegate_repaints_rows_after_batched_panel_updates(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="row", fetch_status="pending"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    events: list[object] = []
    original_updates = window.setUpdatesEnabled

    def record_updates(enabled: bool) -> None:
        events.append(f"updates:{enabled}")
        original_updates(enabled)

    def record_row_repaint(rows: set[int]) -> None:
        events.append(("rows", tuple(sorted(rows)), window.updatesEnabled()))

    monkeypatch.setattr(window, "setUpdatesEnabled", record_updates)
    monkeypatch.setattr(window, "_update_table_interaction_rows", record_row_repaint)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()
        window._hover_id = None
        window._hover_by_tab[window._active_tab] = None
        window._delegate.set_rows(-1, -1)
        events.clear()

        window._hover_id = "row"
        window._sync_delegate_and_panel()

        assert events[:3] == [
            "updates:False",
            "updates:True",
            ("rows", (0,), True),
        ]
    finally:
        client.close()


def test_panel_content_swap_is_batched_with_height_change_to_avoid_one_frame_jump(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="detailed",
            fetch_status="ready",
            mplus_dps=90.0,
            mplus_dps_median=80.0,
            mplus_dps_breakdown=[
                {
                    "name": f"Dungeon {idx}",
                    "parse_percent": 80.0 + idx,
                    "median_percent": 70.0 + idx,
                    "key_level": 10 + idx,
                    "run_count": 2,
                }
                for idx in range(8)
            ],
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    content_mutations: list[bool] = []
    original_set_applicant_data = window._panel.setApplicantData
    original_set_placeholder = window._panel.setPlaceholder

    def record_set_applicant_data(*args, **kwargs) -> None:
        content_mutations.append(window.updatesEnabled())
        original_set_applicant_data(*args, **kwargs)

    def record_set_placeholder(*args, **kwargs) -> None:
        content_mutations.append(window.updatesEnabled())
        original_set_placeholder(*args, **kwargs)

    monkeypatch.setattr(window._panel, "setApplicantData", record_set_applicant_data)
    monkeypatch.setattr(window._panel, "setPlaceholder", record_set_placeholder)

    try:
        window.setGeometry(160, 180, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        window._hover_id = None
        window._sync_delegate_and_panel()
        content_mutations.clear()

        window._hover_id = "detailed"
        window._sync_delegate_and_panel()

        assert content_mutations == [False]
    finally:
        client.close()


def test_unrelated_row_refresh_does_not_rebuild_pinned_panel(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    pinned = _app(applicant_id="pinned", name="Pinned-Realm", score=2500)
    unrelated = _app(applicant_id="other", name="Other-Realm", score=2400)
    state.add_or_update(pinned)
    state.add_or_update(unrelated)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    renders: list[str] = []
    original_set_applicant_data = window._panel.setApplicantData

    def record_set_applicant_data(applicant, *args, **kwargs) -> None:
        renders.append(applicant.applicant_id)
        original_set_applicant_data(applicant, *args, **kwargs)

    try:
        window._refresh_table()
        window._pinned_id = pinned.applicant_id
        window._pinned_by_tab[window._active_tab] = pinned.applicant_id
        window._sync_delegate_and_panel()
        monkeypatch.setattr(
            window._panel,
            "setApplicantData",
            record_set_applicant_data,
        )

        unrelated.fetch_status = "ready"
        unrelated.mplus_dps = 99.0
        window._refresh_table()

        assert renders == []

        pinned.ilvl += 1
        window._refresh_table()

        assert renders == ["pinned"]
    finally:
        client.close()


def test_geometry_leave_event_keeps_hover_when_cursor_still_over_row(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    detailed = _app(
        applicant_id="detailed",
        fetch_status="ready",
        mplus_dps=90.0,
        mplus_dps_median=80.0,
        mplus_dps_breakdown=[
            {
                "name": f"Dungeon {idx}",
                "parse_percent": 80.0 + idx,
                "median_percent": 70.0 + idx,
                "key_level": 10 + idx,
                "run_count": 2,
            }
            for idx in range(8)
        ],
    )
    state.add_or_update(detailed)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.setGeometry(160, 180, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        window._on_cell_entered(0, 0)
        QApplication.processEvents()
        viewport = window._table.viewport()
        assert viewport is not None
        visible_row_y = min(
            window._table.rowViewportPosition(0) + window._table.rowHeight(0) // 2,
            viewport.rect().bottom(),
        )
        cursor_pos = viewport.mapToGlobal(
            QPoint(8, visible_row_y)
        )
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: cursor_pos)

        window.eventFilter(viewport, QEvent(QEvent.Type.Leave))
        QApplication.processEvents()

        assert window._hover_id == "detailed"
        assert window._panel.height() >= window._panel.target_height()
    finally:
        client.close()


def test_geometry_mouse_move_empty_local_pos_keeps_hover_when_cursor_still_over_row(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    detailed = _app(
        applicant_id="detailed",
        fetch_status="ready",
        mplus_dps=90.0,
        mplus_dps_median=80.0,
        mplus_dps_breakdown=[
            {
                "name": f"Dungeon {idx}",
                "parse_percent": 80.0 + idx,
                "median_percent": 70.0 + idx,
                "key_level": 10 + idx,
                "run_count": 2,
            }
            for idx in range(8)
        ],
    )
    state.add_or_update(detailed)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    class FakeMouseMove:
        def type(self):
            return QEvent.Type.MouseMove

        def position(self):
            return QPointF(8, window._table.viewport().height() + 12)

    try:
        window.setGeometry(160, 180, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        window._on_cell_entered(0, 0)
        QApplication.processEvents()
        viewport = window._table.viewport()
        assert viewport is not None
        cursor_pos = viewport.mapToGlobal(
            QPoint(8, window._table.rowViewportPosition(0) + window._table.rowHeight(0) // 2)
        )
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: cursor_pos)

        window.eventFilter(viewport, FakeMouseMove())
        QApplication.processEvents()

        assert window._hover_id == "detailed"
        assert window._panel.height() >= window._panel.target_height()
    finally:
        client.close()


def test_pinned_row_can_be_unpinned_from_info_panel(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="42", name="Pinned-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        row = window._row_for_id["42"]
        window._on_cell_clicked(row, 0)
        window._hover_id = None
        window._sync_delegate_and_panel()

        assert window._pinned_id == "42"
        assert window._pinned_by_tab["applicants"] == "42"
        assert window._panel._unpin_button.isVisible()

        qtbot.mouseClick(window._panel._unpin_button, Qt.MouseButton.LeftButton)

        assert window._pinned_id is None
        assert window._pinned_by_tab["applicants"] is None
        assert window._delegate._pinned_row == -1
        assert window._panel._current_applicant is not None
        assert window._panel._current_applicant.applicant_id == "42"
        assert window._panel._unpin_button.isHidden()
    finally:
        client.close()


def test_overlay_constructor_initializes_geometry_event_state_before_set_geometry(
    monkeypatch, qtbot, tmp_path
):
    original_set_geometry = overlay_mod.OverlayWindow.setGeometry

    def guarded_set_geometry(self, *args):
        required = (
            "_save_timer",
            "_row_for_id",
            "_id_by_row",
            "_group_size_by_raw",
            "_package_fit_by_raw",
            "_hover_id",
            "_pinned_id",
            "_role_filter",
            "_fetches_in_flight",
            "_listing_session_generation",
        )
        missing = [name for name in required if not hasattr(self, name)]
        assert missing == []
        return original_set_geometry(self, *args)

    monkeypatch.setattr(overlay_mod.OverlayWindow, "setGeometry", guarded_set_geometry)
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        assert window._save_timer.isSingleShot()
    finally:
        client.close()


def test_overlay_constructor_uses_safe_defaults_for_corrupt_window_json(
    qtbot, tmp_path
):
    (tmp_path / "window.json").write_text(
        json.dumps(
            {
                "x": "left",
                "y": None,
                "w": "wide",
                "h": False,
                "layout_version": "new-ish",
            }
        ),
        encoding="utf-8",
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        assert window.geometry().width() >= window.minimumWidth()
        assert window.geometry().height() >= window.minimumHeight()
    finally:
        client.close()


def test_overlay_constructor_clamps_oversized_saved_geometry_to_current_screen(
    qtbot, tmp_path
):
    (tmp_path / "window.json").write_text(
        json.dumps(
            {
                "x": 40,
                "y": 50,
                "w": 100000,
                "h": 100000,
                "layout_version": WINDOW_GEOMETRY_LAYOUT_VERSION,
            }
        ),
        encoding="utf-8",
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        screen = window.screen() or QApplication.primaryScreen()
        assert screen is not None
        available = screen.availableGeometry()
        assert window.geometry().width() <= available.width()
        assert window.geometry().height() <= available.height()
    finally:
        client.close()


def test_health_label_surfaces_latest_decode_failure(monkeypatch, qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: 100.0)
        window.note_decode_failed("WoWScrnShot_0001.jpg", "CRC mismatch")

        assert window._health_label.text() == "Shot failed"
        assert window._health_label.property("statusState") == "critical"
        assert "WoWScrnShot_0001.jpg" in window._health_label.toolTip()
        assert "CRC mismatch" in window._health_label.toolTip()
        assert "ago ago" not in window._health_label.toolTip()
        assert (
            window._health_label.accessibleDescription()
            == window._health_label.toolTip()
        )
    finally:
        client.close()


def test_footer_chips_use_overlay_tooltip_bypass(monkeypatch, qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    rendered: list[tuple[QWidget, str, QPoint]] = []

    def record_tooltip(parent_widget, tip: str, global_pos: QPoint) -> bool:
        rendered.append((parent_widget, tip, global_pos))
        return True

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: 100.0)
        window.note_decode_failed("WoWScrnShot_0001.jpg", "CRC mismatch")
        monkeypatch.setattr(overlay_mod, "_render_tooltip", record_tooltip)

        for index, widget in enumerate(
            (window._status_label, window._auth_label, window._health_label), start=1
        ):
            global_pos = QPoint(70 + index, 90 + index)
            event = QHelpEvent(QEvent.Type.ToolTip, QPoint(4, 5), global_pos)

            assert widget in window._action_tooltip_widgets
            assert window.eventFilter(widget, event) is True
            assert rendered[-1] == (widget, widget.toolTip(), global_pos)
    finally:
        client.close()


def test_restored_snapshot_health_label_is_provisional(monkeypatch, qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        now = {"value": 130.0}
        monkeypatch.setattr(overlay_mod.time, "time", lambda: now["value"])

        window.note_restored_snapshot(object(), saved_at=100.0, grace_seconds=30.0)

        assert window.restored_snapshot_pending()
        assert window._health_label.text() == "Shot restored"
        assert window._health_label.property("statusState") == "active"
        assert "waiting for a fresh QR" in window._health_label.toolTip()
        assert "Snapshot age: 30s" in window._health_label.toolTip()
        assert "clears in 30s" in window._health_label.toolTip()

        window.note_restored_snapshot_expired()

        assert not window.restored_snapshot_pending()
        assert window._health_label.text() == "Shot —"
        assert window._health_label.property("statusState") == "neutral"
        assert window._health_label.toolTip() == ""
    finally:
        client.close()


def test_restored_snapshot_suppresses_wcl_fetch_until_fresh_decode(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        launched: list[str] = []
        window._launch_fetch = lambda applicant: launched.append(applicant.applicant_id)
        applicant = _app(fetch_status="pending")
        state.add_or_update(applicant)

        window.note_restored_snapshot(object(), saved_at=100.0, grace_seconds=30.0)
        window.on_applicant_added(applicant)

        assert launched == []
        assert applicant.fetch_status == "pending"

        fresh = Snapshot(listing=None, version=None)
        window.note_decode(fresh)
        window.on_applicant_updated(applicant)

        assert launched == []

        window.note_snapshot_applied(fresh)

        assert launched == [applicant.applicant_id]
    finally:
        client.close()


@pytest.mark.parametrize("rebind_runtime", [False, True])
def test_wcl_settings_changes_wait_for_each_restored_surface(qtbot, tmp_path, rebind_runtime):
    client = WCLClient(WCLAuth("client", "secret", tmp_path))
    cache = CharacterCache(tmp_path)
    state = AppState()
    applicant = _app(fetch_status="pending")
    member = _member()
    member.fetch_status = "pending"
    state.add_or_update(applicant)
    state.add_or_update_party_member(member)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    pool = _QueuedPool()
    window._pool = pool

    try:
        window.note_restored_snapshot(
            Snapshot(listing=None, version=None), saved_at=100.0, grace_seconds=30.0
        )
        if rebind_runtime:
            window.bump_wcl_runtime_generation()
        else:
            window.apply_metric_preferences(MetricPreferences(mplus=True))

        assert pool.tasks == []
        assert applicant.fetch_status == member.fetch_status == "pending"

        roster_only = Snapshot(listing=None, version=None, lfg_unavailable=True)
        window.note_decode(roster_only)
        window.note_snapshot_applied(roster_only)
        assert [task._identity.row_source for task in pool.tasks] == ["party"]
        assert applicant.fetch_status == "pending"

        applicants_only = Snapshot(listing=None, version=None, roster_unavailable=True)
        window.note_decode(applicants_only)
        window.note_snapshot_applied(applicants_only)
        assert [task._identity.row_source for task in pool.tasks] == ["party", "applicants"]
    finally:
        window._pool = None
        client.close()


def test_raid_details_do_not_queue_for_provisional_applicant(qtbot, tmp_path):
    client = WCLClient(WCLAuth("client", "secret", tmp_path))
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _raid_listing()
    applicant = _app(fetch_status="ready")
    state.add_or_update(applicant)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    pool = _QueuedPool()
    window._pool = pool
    window._panel._set_detail_mode("raid")

    try:
        snapshot = Snapshot(listing=None, version=None)
        window.note_restored_snapshot(snapshot, saved_at=100.0, grace_seconds=30.0)
        assert not window._launch_raid_boss_fetch_if_needed(applicant)
        assert pool.tasks == []

        window.note_decode(snapshot)
        window.note_snapshot_applied(snapshot)
        assert window._launch_raid_boss_fetch_if_needed(applicant)
        assert len(pool.tasks) == 1
    finally:
        window._pool = None
        client.close()


def test_restored_identical_full_snapshot_reconciles_pending_rows_once(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    applicant = _app(fetch_status="pending")
    member = _member()
    member.fetch_status = "pending"
    state.add_or_update(applicant)
    state.add_or_update_party_member(member)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        launched: list[tuple[str, str]] = []

        def launch(row: Applicant) -> None:
            launched.append((type(row).__name__, row.applicant_id))
            row.fetch_status = "loading"

        window._launch_fetch = launch
        fresh = Snapshot(listing=None, version=None)

        window.note_restored_snapshot(fresh, saved_at=100.0, grace_seconds=30.0)
        window.on_applicant_added(applicant)
        window.on_roster_changed()

        assert launched == []

        window.note_decode(fresh)
        window.note_snapshot_applied(fresh)

        assert launched == [
            ("Applicant", applicant.applicant_id),
            ("RosterMember", member.applicant_id),
        ]
        assert not window.restored_snapshot_pending()

        window.note_decode(fresh)
        window.note_snapshot_applied(fresh)

        assert len(launched) == 2
    finally:
        client.close()


def test_restored_partial_snapshots_release_only_authoritative_surface(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    applicant = _app(fetch_status="pending")
    member = _member()
    member.fetch_status = "pending"
    state.add_or_update(applicant)
    state.add_or_update_party_member(member)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        launched: list[str] = []

        def launch(row: Applicant) -> None:
            launched.append(row.applicant_id)
            row.fetch_status = "loading"

        window._launch_fetch = launch
        restored = Snapshot(listing=None, version=None)
        window.note_restored_snapshot(
            restored,
            saved_at=100.0,
            grace_seconds=30.0,
        )

        unavailable = Snapshot(
            listing=None,
            version=None,
            lfg_unavailable=True,
            roster_unavailable=True,
        )
        window.note_decode(unavailable)
        window.note_snapshot_applied(unavailable)

        assert launched == []
        assert window.restored_snapshot_pending_surfaces() == (True, True)

        applicant_partial = Snapshot(
            listing=DecodedListing(
                activity_id=401,
                key_level=14,
                dungeon_name="Skyreach",
                listing_name="+14",
                comment="",
                category_id=2,
                difficulty_id=8,
            ),
            version=None,
            applicants_unavailable=True,
            roster_unavailable=True,
        )
        window.note_decode(applicant_partial)
        window.note_snapshot_applied(applicant_partial)

        assert launched == []
        assert not window.restored_snapshot_listing_pending()
        assert window.restored_snapshot_pending_surfaces() == (True, True)

        roster_only = Snapshot(
            listing=None,
            version=None,
            lfg_unavailable=True,
        )
        window.note_decode(roster_only)
        window.on_applicant_updated(applicant)
        window.on_roster_changed()

        assert launched == []

        window.note_snapshot_applied(roster_only)

        assert launched == [member.applicant_id]
        assert applicant.fetch_status == "pending"
        assert window.restored_snapshot_pending()

        applicants_only = Snapshot(
            listing=None,
            version=None,
            roster_unavailable=True,
        )
        window.note_decode(applicants_only)
        window.note_snapshot_applied(applicants_only)

        assert launched == [member.applicant_id, applicant.applicant_id]
        assert not window.restored_snapshot_pending()
    finally:
        client.close()


def test_restored_terminal_clear_retires_pending_rows_without_fetch(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(fetch_status="pending"))
    state.add_or_update_party_member(_member())
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        launched: list[str] = []
        window._launch_fetch = lambda row: launched.append(row.applicant_id)
        terminal = Snapshot(listing=None, version=None, terminal_clear=True)
        window.note_restored_snapshot(
            terminal,
            saved_at=100.0,
            grace_seconds=30.0,
        )
        state.clear_all()
        state.party_members.clear()

        window.note_decode(terminal)
        window.note_snapshot_applied(terminal)

        assert launched == []
        assert not window.restored_snapshot_pending()
    finally:
        client.close()


def test_successful_decode_clears_previous_health_failure(monkeypatch, qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        for timer in (
            window._quota_timer,
            window._foreground_timer,
            window._wcl_retry_timer,
            window._raid_boss_retry_timer,
        ):
            timer.stop()
        times = [100.0, 100.0, 105.0, 107.0]

        def _next_time():
            # Inexhaustible: a teardown timer event may squeeze in one extra
            # read after the window is gone; repeating the last stamp keeps
            # the assertions deterministic instead of raising StopIteration.
            if len(times) > 1:
                return times.pop(0)
            return times[0]

        monkeypatch.setattr(overlay_mod.time, "time", _next_time)
        window.note_decode_failed("WoWScrnShot_0001.jpg", "CRC mismatch")
        window.note_decode(object())
        assert window._health_label.text() == "Shot 2s ago"
        assert window._health_label.property("statusState") == "neutral"
        assert window._health_label.toolTip() == ""
    finally:
        client.close()


def test_flush_geometry_stops_pending_timer_and_persists_window_json(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.setGeometry(23, 31, 640, 420)
        window._save_timer.start()

        window.flush_geometry()

        assert not window._save_timer.isActive()
        saved = json.loads((tmp_path / "window.json").read_text(encoding="utf-8"))
        assert saved["x"] == window.geometry().x()
        assert saved["y"] == window.geometry().y()
        assert saved["w"] == window.geometry().width()
        assert saved["h"] == window.geometry().height()
    finally:
        client.close()


def test_flush_geometry_near_screen_top_persists_unexpanded_window_origin(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="detailed",
            fetch_status="ready",
            mplus_dps=90.0,
            mplus_dps_median=80.0,
            mplus_dps_breakdown=[
                {
                    "name": f"Dungeon {idx}",
                    "parse_percent": 80.0 + idx,
                    "median_percent": 70.0 + idx,
                    "key_level": 10 + idx,
                    "run_count": 2,
                }
                for idx in range(8)
            ],
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        screen = window.screen() or QApplication.primaryScreen()
        assert screen is not None
        top = screen.availableGeometry().top()
        original_y = top + 8
        window.setGeometry(160, original_y, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        window._on_cell_entered(0, 0)
        QApplication.processEvents()
        assert window.geometry().y() == top

        window._hover_id = None
        window._sync_delegate_and_panel()
        QApplication.processEvents()

        assert window._panel._current_applicant is not None
        assert window._panel._current_applicant.applicant_id == "detailed"
        assert window.geometry().y() == top
        assert window.geometry().height() > 240

        window.flush_geometry()

        saved = json.loads((tmp_path / "window.json").read_text(encoding="utf-8"))
        assert saved["y"] == original_y
        assert saved["h"] == 240
    finally:
        client.close()


def test_hidden_panel_refresh_preserves_unexpanded_geometry_for_quit_flush(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="detailed",
            fetch_status="ready",
            mplus_dps=90.0,
            mplus_dps_median=80.0,
            mplus_dps_breakdown=[
                {
                    "name": f"Dungeon {idx}",
                    "parse_percent": 80.0 + idx,
                    "median_percent": 70.0 + idx,
                    "key_level": 10 + idx,
                    "run_count": 2,
                }
                for idx in range(8)
            ],
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.setGeometry(160, 180, 360, 240)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()

        window._on_cell_entered(0, 0)
        QApplication.processEvents()
        assert window.geometry().y() < 180
        assert window.geometry().height() > 240

        window.collapse_to_launcher()
        assert not (tmp_path / "window.json").exists()

        window._sync_delegate_and_panel()
        window.flush_geometry()

        saved_after_hidden_refresh = json.loads(
            (tmp_path / "window.json").read_text(encoding="utf-8")
        )
        assert saved_after_hidden_refresh["y"] == 180
        assert saved_after_hidden_refresh["h"] == 240
    finally:
        client.close()


def test_screenshot_age_never_escalates_status_from_elapsed_time(
    monkeypatch, qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    now = {"value": 100.0}

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: now["value"])
        window.note_decode(object())

        for elapsed in (0.0, 60.0, 7200.0):
            now["value"] = 100.0 + elapsed
            window._refresh_health_label()

            assert window._health_label.property("statusState") == "neutral"
            assert "Last screenshot decoded" in (
                window._health_label.accessibleDescription()
            )
    finally:
        client.close()


def test_health_label_warns_when_paired_addon_is_outdated(
    monkeypatch, qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: 100.0)
        old_snapshot = type(
            "OldSnapshot",
            (),
            {
                "version": type("Version", (), {"addon_version": "0.5.1"})(),
                "roster_unavailable": False,
            },
        )()

        window.note_decode(old_snapshot)

        assert window._health_label.text() == "Addon update"
        assert window._health_label.property("statusState") == "warning"
        assert "0.5.1" in window._health_label.toolTip()
        assert MINIMUM_ADDON_VERSION in window._health_label.toolTip()
        assert "/reload" in window._health_label.toolTip()

        current_snapshot = type(
            "CurrentSnapshot",
            (),
            {
                "version": type(
                    "Version", (), {"addon_version": MINIMUM_ADDON_VERSION}
                )(),
                "roster_unavailable": False,
            },
        )()
        window.note_decode(current_snapshot)

        assert window._health_label.text() == "Shot 0s ago"
        assert window._health_label.property("statusState") == "neutral"
        assert window._health_label.toolTip() == ""
    finally:
        client.close()


def test_health_label_shows_pending_companion_update(monkeypatch, qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: 100.0)
        current_snapshot = type(
            "CurrentSnapshot",
            (),
            {
                "version": type(
                    "Version", (), {"addon_version": MINIMUM_ADDON_VERSION}
                )(),
                "roster_unavailable": False,
            },
        )()

        window.note_decode(current_snapshot)
        assert window._health_label.text() == "Shot 0s ago"

        window.set_update_available("0.21.0")

        assert window._health_label.text() == "App update"
        assert window._health_label.property("statusState") == "warning"
        assert "0.21.0" in window._health_label.toolTip()
        assert (
            window._health_label.accessibleDescription()
            == window._health_label.toolTip()
        )

        window.set_update_available(None)

        assert window._health_label.text() == "Shot 0s ago"
        assert window._health_label.property("statusState") == "neutral"
        assert window._health_label.toolTip() == ""
    finally:
        client.close()


def test_health_label_combines_addon_warning_with_pending_update(
    monkeypatch, qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: 100.0)
        old_snapshot = type(
            "OldSnapshot",
            (),
            {
                "version": type("Version", (), {"addon_version": "0.5.1"})(),
                "roster_unavailable": False,
            },
        )()

        window.note_decode(old_snapshot)
        window.set_update_available("0.21.0")

        assert window._health_label.text() == "Addon update"
        assert window._health_label.property("statusState") == "warning"
        assert "0.5.1" in window._health_label.toolTip()
        assert "0.21.0" in window._health_label.toolTip()
        assert "/reload" in window._health_label.toolTip()
    finally:
        client.close()


@pytest.mark.parametrize(
    ("category_id", "difficulty_id", "listing_name"),
    [
        pytest.param(2, 8, "+16 Skyreach", id="party"),
        pytest.param(3, 16, "Mythic Raid", id="raid"),
    ],
)
def test_partial_group_roster_decode_marks_party_count_as_last_known(
    monkeypatch,
    qtbot,
    tmp_path,
    category_id,
    difficulty_id,
    listing_name,
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: 100.0)
        window._tab_bar.set_counts(applicants=1, party=15)
        partial = Snapshot(
            listing=DecodedListing(
                activity_id=401 if category_id == 2 else 0,
                key_level=16 if category_id == 2 else 0,
                dungeon_name="Skyreach" if category_id == 2 else "",
                listing_name=listing_name,
                comment="",
                category_id=category_id,
                difficulty_id=difficulty_id,
            ),
            version=None,
            roster_unavailable=True,
        )

        window.note_decode(partial)

        party_button = window._tab_bar._buttons["party"]
        assert party_button.text() == "Party (15?)"
        assert "Party list unavailable" in party_button.toolTip()
        assert "last known count" in party_button.toolTip()
        assert window._health_label.text() == "Shot partial"
        assert window._health_label.property("statusState") == "warning"
        assert "complete Party data" in window._health_label.toolTip()
        assert "raid roster" not in party_button.toolTip()
        assert "raid roster" not in window._health_label.toolTip()

        window.note_decode(object())

        assert party_button.text() == "Party (15)"
        assert party_button.toolTip() == ""
        assert window._health_label.text() == "Shot 0s ago"
        assert window._health_label.property("statusState") == "neutral"
    finally:
        client.close()


def test_collapse_to_launcher_does_not_flush_geometry_on_click(
    qtbot, tmp_path, monkeypatch
):
    calls: list[object] = []
    monkeypatch.setattr(
        overlay_mod,
        "save_geometry",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._save_timer.start()

        window.collapse_to_launcher()

        assert calls == []
        assert window._save_timer.isActive()
        assert not window.isVisible()
        assert window._launcher.isVisible()
        assert window._collapsed_to_launcher
    finally:
        client.close()


def test_collapse_to_launcher_keeps_pending_geometry_save_async(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.setGeometry(188, 211, 430, 260)
        expected_width = window.width()
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._save_timer.setInterval(1)
        window._save_timer.start()

        window.collapse_to_launcher()

        assert not (tmp_path / "window.json").exists()
        qtbot.waitUntil(lambda: (tmp_path / "window.json").exists(), timeout=1000)
        saved = json.loads((tmp_path / "window.json").read_text(encoding="utf-8"))
        assert saved["x"] == 188
        assert saved["y"] == 211
        assert saved["w"] == expected_width
        assert saved["h"] == 260
    finally:
        client.close()


def test_overlay_starts_collapsed_with_launcher_visible(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        assert window._collapsed_to_launcher
        assert not window.isVisible()
    finally:
        client.close()


def test_overlay_launcher_waits_for_game_foreground(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": False}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        assert window._collapsed_to_launcher
        assert not window._launcher.isVisible()
        assert not window.isVisible()

        foreground["active"] = True
        window._sync_game_foreground_visibility()

        assert window._launcher.isVisible()
        assert not window.isVisible()
    finally:
        client.close()


def test_open_overlay_hides_outside_game_and_restores_when_game_returns(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    now = {"value": 50.0}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        foreground["active"] = False
        monkeypatch.setattr(window, "isActiveWindow", lambda: False)
        window._sync_game_foreground_visibility()

        assert window.isVisible()

        now["value"] += overlay_mod.OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S + 0.1
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert not window._collapsed_to_launcher

        foreground["active"] = True
        window._sync_game_foreground_visibility()

        # Persistent-badge behavior: a hidden overlay never auto-pops the
        # full window on game return, even without a prior collapse — the
        # badge owns the hidden state and the user restores via click
        # (see test_launcher_click_restores_hidden_overlay_without_collapse).
        assert not window.isVisible()
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_hidden_overlay_without_collapse_shows_badge_when_game_returns(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        # Plain hide() without collapse: the tray-hide / foreground-loss
        # path that used to leave no clickable in-game surface.
        window.hide()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)
        assert not window._collapsed_to_launcher

        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert not window._launcher.isVisible()

        foreground["active"] = True
        window._sync_game_foreground_visibility()

        assert window._launcher.isVisible()
        assert not window.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_maybe_show_prefers_badge_over_popping_hidden_overlay(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window.hide()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)
        assert not window._collapsed_to_launcher

        window._maybe_show()

        assert window._launcher.isVisible()
        assert not window.isVisible()
    finally:
        client.close()


def test_launcher_click_restores_hidden_overlay_without_collapse(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window.hide()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)
        window._launcher.show_at(window._default_launcher_position())
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        assert not window._collapsed_to_launcher

        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        # Toggle UX: the badge stays visible while the overlay is open.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_badge_stays_visible_when_overlay_open(qtbot, tmp_path):
    # Toggle UX (replaces the old hide-on-open assertion): the badge stays
    # visible while the overlay is open and works as a toggle.
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        badge_pos = window._launcher.pos()
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        assert window._launcher.isVisible()
        # No smart-repositioning on open: the badge keeps its saved position.
        assert window._launcher.pos() == badge_pos
        assert window._launcher.accessibleName() == "Hide ApplicantScout overlay"
        assert window._launcher.toolTip() == "Hide ApplicantScout overlay"
    finally:
        client.close()


def test_badge_toggle_open_close_open_cycle(qtbot, tmp_path):
    """Badge click toggles open → close → open without moving the badge."""
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(), client, cache, tmp_path, game_foreground_probe=lambda: True
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        assert window._collapsed_to_launcher
        assert not window.isVisible()
        assert window._launcher.accessibleName() == "Show ApplicantScout overlay"

        # Open via toggle.
        window._toggle_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        badge_pos = window._launcher.pos()
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert window._launcher.accessibleName() == "Hide ApplicantScout overlay"

        # Close via toggle: collapse semantics, badge stays, no reposition.
        window._toggle_from_launcher()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)
        assert window._launcher.isVisible()
        assert window._launcher.pos() == badge_pos
        assert window._collapsed_to_launcher
        assert window._launcher.accessibleName() == "Show ApplicantScout overlay"

        # Open again via toggle.
        window._toggle_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        assert window._launcher.isVisible()
        assert window._launcher.pos() == badge_pos
        assert not window._collapsed_to_launcher
        assert window._launcher.accessibleName() == "Hide ApplicantScout overlay"
    finally:
        client.close()


def test_badge_close_then_window_collapse_consistent(qtbot, tmp_path):
    """Badge-click close and hide-button close land in the same state."""
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(), client, cache, tmp_path, game_foreground_probe=lambda: True
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window._toggle_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        # Close via a real badge click.
        qtbot.mouseClick(window._launcher, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        assert window._collapsed_to_launcher
        assert window._launcher.accessibleName() == "Show ApplicantScout overlay"

        # Reopen, then close via the in-window collapse control.
        window._toggle_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        qtbot.mouseClick(
            window._title_bar.hide_button, Qt.MouseButton.LeftButton
        )
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        assert window._collapsed_to_launcher
        assert window._launcher.accessibleName() == "Show ApplicantScout overlay"

        # Both close paths reopen identically.
        window._toggle_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_foreground_hide_show_with_badge_present(qtbot, tmp_path, monkeypatch):
    """Foreground loss hides the open pair; return restores the badge only."""
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    now = {"value": 60.0}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window._toggle_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        assert window._launcher.isVisible()

        # Transient loss: grace holds both surfaces, fast polling continues.
        foreground["active"] = False
        monkeypatch.setattr(window, "isActiveWindow", lambda: False)
        window._sync_game_foreground_visibility()
        assert window.isVisible()
        assert window._launcher.isVisible()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_MS
        )

        # Confirmed loss: the pair hides together, watchdog drops to slow.
        now["value"] += overlay_mod.OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S + 0.1
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._foreground_timer.isActive()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_SLOW_MS
        )

        # Game return: badge comes back (fast poll), window stays hidden.
        foreground["active"] = True
        window._sync_game_foreground_visibility()
        assert window._launcher.isVisible()
        assert not window.isVisible()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_MS
        )

        # Toggle reopens the full pair from the restored badge.
        window._toggle_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_open_overlay_debounces_transient_foreground_loss(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    now = {"value": 100.0}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
        system_ui_foreground_probe=lambda: False,
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        foreground["active"] = False
        monkeypatch.setattr(window, "isActiveWindow", lambda: False)
        window._sync_game_foreground_visibility()

        assert window.isVisible()
        # Toggle UX: the badge stays up with the open window through the
        # anti-flicker grace and hides together with it on confirmed loss.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher

        now["value"] += overlay_mod.LAUNCHER_FOREGROUND_GRACE_S + 0.1
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_open_overlay_foreground_loss_stays_visible_while_cursor_is_over_overlay(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    now = {"value": 200.0}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        monkeypatch.setattr(
            overlay_mod.OverlayWindow,
            "_cursor_over_open_overlay",
            lambda _self: True,
            raising=False,
        )
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        foreground["active"] = False
        monkeypatch.setattr(window, "isActiveWindow", lambda: False)
        now["value"] += overlay_mod.LAUNCHER_FOREGROUND_GRACE_S + 10.0
        window._sync_game_foreground_visibility()

        assert window.isVisible()
        # Toggle UX: the badge stays up while the open window is held.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_launcher_click_during_foreground_grace_does_not_show_overlay_outside_game(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        assert window._game_foreground

        foreground["active"] = False
        window._launcher_foreground_grace_until = time.monotonic() + 10.0
        window._sync_game_foreground_visibility()
        assert window._game_foreground
        assert window._launcher.isVisible()

        monkeypatch.setattr(
            overlay_mod.OverlayLauncher, "isActiveWindow", lambda _self: True
        )
        window.restore_from_launcher()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._collapsed_to_launcher
        assert not window._game_foreground
    finally:
        client.close()


def test_launcher_restore_does_not_activate_overlay_window(qtbot, tmp_path, monkeypatch):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: True,
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)
    activated: list[bool] = []

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        monkeypatch.setattr(
            window,
            "activateWindow",
            lambda: activated.append(True),
        )

        window.restore_from_launcher()

        qtbot.waitUntil(window.isVisible, timeout=1000)
        # Toggle UX: the badge stays visible while the overlay is open.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert activated == []
    finally:
        client.close()


def test_launcher_mouse_click_restores_overlay_when_probe_sees_launcher(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        foreground["active"] = False
        monkeypatch.setattr(
            overlay_mod.OverlayLauncher, "isActiveWindow", lambda _self: False
        )
        qtbot.mouseClick(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6)
        )

        qtbot.waitUntil(window.isVisible, timeout=1000)
        # Toggle UX: the badge stays visible while the overlay is open.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert window._game_foreground
    finally:
        client.close()


def test_launcher_restore_survives_next_foreground_poll_during_grace(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        foreground["active"] = False
        monkeypatch.setattr(
            overlay_mod.OverlayLauncher, "isActiveWindow", lambda _self: False
        )
        monkeypatch.setattr(window, "isActiveWindow", lambda: False)
        monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)

        qtbot.mouseClick(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6)
        )
        qtbot.waitUntil(window.isVisible, timeout=1000)

        window._sync_game_foreground_visibility()

        assert window.isVisible()

        window._launcher_foreground_grace_until = time.monotonic() - 1.0
        window._open_overlay_foreground_loss_grace_until = time.monotonic() - 1.0
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
    finally:
        client.close()


def test_launcher_click_restore_skips_foreground_probe_on_hot_path(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    probe_calls = {"count": 0}

    def foreground_probe() -> bool:
        probe_calls["count"] += 1
        return True

    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=foreground_probe,
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        probe_calls["count"] = 0
        window._launcher._click_emit_active = True

        try:
            window.restore_from_launcher()
        finally:
            window._launcher._click_emit_active = False

        assert probe_calls["count"] == 0
        assert window.isVisible()
        # Toggle UX: the badge stays visible while the overlay is open.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_launcher_click_restores_overlay_when_launcher_has_foreground(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        foreground["active"] = False
        monkeypatch.setattr(
            overlay_mod.OverlayLauncher, "isActiveWindow", lambda _self: True
        )
        window.restore_from_launcher()

        qtbot.waitUntil(window.isVisible, timeout=1000)
        # Toggle UX: the badge stays visible while the overlay is open.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert window._game_foreground
    finally:
        client.close()


def test_tray_restore_shows_and_activates_overlay_outside_game_foreground(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    activated: list[bool] = []
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: False,
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        monkeypatch.setattr(
            window,
            "activateWindow",
            lambda: activated.append(True),
        )

        window.restore_from_tray()

        qtbot.waitUntil(window.isVisible, timeout=1000)
        # Toggle UX: tray restore brings back the full pair (window + badge).
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert activated == [True]
    finally:
        client.close()


def test_open_overlay_stays_visible_while_companion_window_is_active(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    now = {"value": 300.0}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)
        _disable_background_fetches(window)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        foreground["active"] = False
        monkeypatch.setattr(window, "isActiveWindow", lambda: True)
        window._sync_game_foreground_visibility()

        assert window.isVisible()
        # Toggle UX: the badge stays up while the open window is held.
        assert window._launcher.isVisible()
        assert window._open_overlay_foreground_loss_grace_until == pytest.approx(
            now["value"] + overlay_mod.OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S
        )

        window._state.add_or_update(_app(applicant_id="active-window-update"))
        window.on_applicant_added(window._state.applicants["active-window-update"])
        window._flush_overlay_refresh()

        assert window.isVisible()
        # Toggle UX: the badge stays up while the open window is held.
        assert window._launcher.isVisible()
        assert window._fetches_in_flight == {}
        assert window._raid_boss_fetches_in_flight == {}

        monkeypatch.setattr(window, "isActiveWindow", lambda: False)
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += overlay_mod.LAUNCHER_FOREGROUND_GRACE_S + 0.1
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
    finally:
        client.close()


def test_background_updates_do_not_show_overlay_outside_game(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    foreground = {"active": False}
    window = OverlayWindow(
        state,
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        _disable_background_fetches(window)
        state.add_or_update(_app(applicant_id="1"))
        window.on_applicant_added(state.applicants["1"])
        window._flush_overlay_refresh()

        assert window._collapsed_to_launcher
        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._fetches_in_flight == {}
        assert window._raid_boss_fetches_in_flight == {}

        foreground["active"] = True
        window._sync_game_foreground_visibility()

        assert window._launcher.isVisible()
        assert not window.isVisible()
    finally:
        client.close()


def test_title_bar_hide_button_collapses_to_launcher_without_shutdown(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        hide_button = window._title_bar.hide_button
        assert hide_button.text() == "—"
        assert hide_button.toolTip() == "Hide overlay"

        qtbot.mouseClick(hide_button, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        qtbot.mouseClick(window._launcher, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(window.isVisible, timeout=1000)
        # Toggle UX: the badge stays visible while the overlay is open.
        assert window._launcher.isVisible()

        assert window._state is state
        assert window._wcl_client is client
        assert not client._http.is_closed
    finally:
        client.close()


def test_overlay_close_collapses_and_tray_restore_reopens_fresh_state(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    state = AppState()
    window = OverlayWindow(
        state,
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        _disable_background_fetches(window)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        assert not window.close()

        assert not window.isVisible()
        assert window._launcher.isVisible()
        assert window._collapsed_to_launcher
        assert not window._closed
        assert window._foreground_timer.isActive()
        assert window._quota_timer.isActive()
        assert not window._launcher.is_dragging()
        assert QWidget.mouseGrabber() is not window._launcher

        state.add_or_update(_app(applicant_id="after-close"))
        window.on_applicant_added(state.applicants["after-close"])
        window._flush_overlay_refresh()
        window.restore_from_tray()

        qtbot.waitUntil(window.isVisible, timeout=1000)
        # Toggle UX: tray restore brings back the full pair (window + badge).
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert window._table.rowCount() == 1
        assert window._table.item(0, COL_NAME).text()
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_automatic_overlay_hide_returns_to_launcher(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="1"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        state.remove("1")
        window.on_applicant_removed("1")
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)

        assert window._launcher.isVisible()
        assert window._collapsed_to_launcher
    finally:
        client.close()


def test_launcher_drag_moves_without_restoring_overlay(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window.collapse_to_launcher()
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        original_pos = window._launcher.pos()
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(22, 18))
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(22, 18)
        )

        assert window._launcher.pos() != original_pos
        assert window._launcher.isVisible()
        assert not window.isVisible()
        saved = json.loads((tmp_path / "launcher.json").read_text(encoding="utf-8"))
        assert saved == {
            "x": window._launcher.pos().x(),
            "y": window._launcher.pos().y(),
        }
    finally:
        client.close()


def test_launcher_drag_keeps_mouse_grab_until_release(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))

        assert QWidget.mouseGrabber() is window._launcher

        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(22, 18)
        )
        assert QWidget.mouseGrabber() is None
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_survives_foreground_probe_drop(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))

        foreground["active"] = False
        window._sync_game_foreground_visibility()

        assert window._collapsed_to_launcher
        assert window._launcher.isVisible()
        assert not window.isVisible()
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_does_not_mutate_foreground_state(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        assert window._game_foreground
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        assert not window._foreground_timer.isActive()

        foreground["active"] = False
        window._sync_game_foreground_visibility()

        assert window._game_foreground
        assert window._launcher.isVisible()
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(28, 20)
        )
        assert window._foreground_timer.isActive()
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_release_stays_stable_through_foreground_poll(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))

        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert window._launcher.isVisible()

        qtbot.mouseMove(window._launcher, pos=QPoint(22, 18))
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(22, 18)
        )
        released_pos = window._launcher.pos()
        qtbot.wait(GAME_FOREGROUND_POLL_MS + 150)

        assert QWidget.mouseGrabber() is None
        assert window._collapsed_to_launcher
        assert window._launcher.isVisible()
        assert window._launcher.pos() == released_pos
        assert not window.isVisible()
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_ungrab_waits_for_stable_button_up_before_finishing(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        assert window._launcher.is_dragging()
        assert not window._foreground_timer.isActive()
        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.NoButton,
        )
        monkeypatch.setattr(
            overlay_mod, "_native_left_mouse_button_down", lambda: False
        )
        released_pos = window._launcher.pos()
        last_cursor_pos = window._launcher._press_global_pos
        assert last_cursor_pos is not None
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: last_cursor_pos)
        now = {"value": 10.0}
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])

        QApplication.sendEvent(
            window._launcher,
            QEvent(QEvent.Type.UngrabMouse),
        )
        window._launcher._poll_drag_cursor()

        assert window._launcher.is_dragging()
        assert not window._foreground_timer.isActive()

        now["value"] += 0.5
        window._launcher._poll_drag_cursor()
        assert window._launcher.is_dragging()

        now["value"] += 0.6
        window._launcher._poll_drag_cursor()
        assert not window._launcher.is_dragging()
        assert window._foreground_timer.isActive()
        assert QWidget.mouseGrabber() is None
        saved = json.loads((tmp_path / "launcher.json").read_text(encoding="utf-8"))
        assert saved == {
            "x": released_pos.x(),
            "y": released_pos.y(),
        }
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_click_fallback_restores_overlay_without_release_grace(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        assert window._launcher.is_dragging()
        assert not window._foreground_timer.isActive()
        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.NoButton,
        )
        monkeypatch.setattr(
            overlay_mod, "_native_left_mouse_button_down", lambda: False
        )
        now = {"value": 10.0}
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        press_global_pos = window._launcher._press_global_pos
        assert press_global_pos is not None
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: press_global_pos)

        window._launcher._poll_drag_cursor()

        assert not window._launcher.is_dragging()
        assert window._foreground_timer.isActive()
        assert window.isVisible()
        # Toggle UX: the click fallback restores the full pair (window + badge).
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_click_fallback_allows_threshold_cursor_jitter(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        assert window._launcher.is_dragging()
        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.NoButton,
        )
        monkeypatch.setattr(
            overlay_mod, "_native_left_mouse_button_down", lambda: False
        )
        press_global_pos = window._launcher._press_global_pos
        assert press_global_pos is not None
        monkeypatch.setattr(
            overlay_mod.QCursor,
            "pos",
            lambda: press_global_pos + QPoint(3, 0),
        )

        window._launcher._poll_drag_cursor()

        assert not window._launcher.is_dragging()
        assert window.isVisible()
        # Toggle UX: the click fallback restores the full pair (window + badge).
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert not (tmp_path / "launcher.json").exists()
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_ignores_cursor_motion_after_confirmed_button_release(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        press_global_pos = window._launcher._press_global_pos
        assert press_global_pos is not None
        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.NoButton,
        )
        monkeypatch.setattr(
            overlay_mod, "_native_left_mouse_button_down", lambda: False
        )
        now = {"value": 20.0}
        cursor_pos = {"value": press_global_pos}
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: cursor_pos["value"])

        original_pos = window._launcher.pos()
        cursor_pos["value"] = press_global_pos + QPoint(40, 25)
        window._launcher._poll_drag_cursor()
        now["value"] += 0.5
        cursor_pos["value"] = press_global_pos + QPoint(80, 50)
        window._launcher._poll_drag_cursor()
        assert window._launcher.is_dragging()
        assert not window._foreground_timer.isActive()
        assert window._launcher.pos() == original_pos

        now["value"] += 0.6
        cursor_pos["value"] = press_global_pos + QPoint(120, 75)
        window._launcher._poll_drag_cursor()
        assert not window._launcher.is_dragging()
        assert window._launcher.pos() == original_pos
        assert window._foreground_timer.isActive()
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_uses_native_left_button_when_qt_reports_no_button(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        last_cursor_pos = window._launcher._press_global_pos
        assert last_cursor_pos is not None
        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.NoButton,
        )
        monkeypatch.setattr(overlay_mod, "_native_left_mouse_button_down", lambda: True)
        cursor_pos = {"value": last_cursor_pos}
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: cursor_pos["value"])
        now = {"value": 40.0}
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])

        window._launcher._poll_drag_cursor()
        cursor_pos["value"] = last_cursor_pos + QPoint(22, 14)
        now["value"] += 2.0
        window._launcher._poll_drag_cursor()

        assert window._launcher.is_dragging()
        assert not window._foreground_timer.isActive()
        assert window._launcher.pos() != window._launcher._press_window_pos
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(34, 24)
        )
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_survives_transient_ungrab_while_button_held(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        position_after_first_move = window._launcher.pos()
        press_global_pos = window._launcher._press_global_pos
        assert press_global_pos is not None

        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.LeftButton,
        )
        QApplication.sendEvent(
            window._launcher,
            QEvent(QEvent.Type.UngrabMouse),
        )

        assert window._launcher.is_dragging()
        assert not window._foreground_timer.isActive()
        cursor_pos = press_global_pos + QPoint(56, 36)
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: cursor_pos)
        window._launcher._poll_drag_cursor()
        position_after_poll = window._launcher.pos()

        assert position_after_poll != position_after_first_move
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(34, 24)
        )
        saved = json.loads((tmp_path / "launcher.json").read_text(encoding="utf-8"))
        assert saved == {
            "x": position_after_poll.x(),
            "y": position_after_poll.y(),
        }
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_survives_foreground_drop_after_transient_ungrab(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        dragged_pos = window._launcher.pos()
        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.LeftButton,
        )

        QApplication.sendEvent(
            window._launcher,
            QEvent(QEvent.Type.UngrabMouse),
        )
        foreground["active"] = False
        window._sync_game_foreground_visibility()

        assert window._launcher.is_dragging()
        assert window._launcher.isVisible()
        assert window._launcher.pos() == dragged_pos
        assert not window._foreground_timer.isActive()
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(28, 20)
        )
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_poll_finishes_lost_release_and_persists_position(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        released_pos = window._launcher.pos()
        monkeypatch.setattr(
            overlay_mod.QApplication,
            "mouseButtons",
            lambda: Qt.MouseButton.NoButton,
        )
        monkeypatch.setattr(
            overlay_mod, "_native_left_mouse_button_down", lambda: False
        )
        last_cursor_pos = window._launcher._press_global_pos
        assert last_cursor_pos is not None
        monkeypatch.setattr(overlay_mod.QCursor, "pos", lambda: last_cursor_pos)
        now = {"value": 30.0}
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])

        window._launcher._poll_drag_cursor()
        now["value"] += 1.1
        window._launcher._poll_drag_cursor()

        assert not window._launcher.is_dragging()
        assert window._foreground_timer.isActive()
        saved = json.loads((tmp_path / "launcher.json").read_text(encoding="utf-8"))
        assert saved == {
            "x": released_pos.x(),
            "y": released_pos.y(),
        }
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_ignores_window_deactivate_event(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        position_after_first_move = window._launcher.pos()

        QApplication.sendEvent(
            window._launcher,
            QEvent(QEvent.Type.WindowDeactivate),
        )

        assert window._launcher.is_dragging()
        assert QWidget.mouseGrabber() is window._launcher
        assert not window._foreground_timer.isActive()
        qtbot.mouseMove(window._launcher, pos=QPoint(34, 24))
        position_after_second_move = window._launcher.pos()
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(34, 24)
        )
        assert window._foreground_timer.isActive()
        assert position_after_second_move != position_after_first_move
        saved = json.loads((tmp_path / "launcher.json").read_text(encoding="utf-8"))
        assert saved == {
            "x": position_after_second_move.x(),
            "y": position_after_second_move.y(),
        }
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_refresh_does_not_reposition_during_drag(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        dragged_pos = window._launcher.pos()

        window._maybe_show()
        window.show_launcher_only()

        assert window._launcher.isVisible()
        assert window._launcher.pos() == dragged_pos
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_refresh_does_not_hide_during_drag_after_foreground_drop(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        dragged_pos = window._launcher.pos()

        window.show_launcher_only()
        window._maybe_show()

        assert window._launcher.isVisible()
        assert window._launcher.pos() == dragged_pos
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_survives_applicant_refresh(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        _disable_background_fetches(window)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        dragged_pos = window._launcher.pos()

        applicant = _app(applicant_id="during-drag")
        state.add_or_update(applicant)
        window.on_applicant_added(applicant)
        window._flush_overlay_refresh()

        assert QWidget.mouseGrabber() is window._launcher
        assert window._collapsed_to_launcher
        assert window._launcher.isVisible()
        assert not window.isVisible()
        assert window._launcher.pos() == dragged_pos
        assert window._fetches_in_flight == {}
        assert window._raid_boss_fetches_in_flight == {}
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_survives_listing_refresh(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="existing"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        dragged_pos = window._launcher.pos()

        state.listing = _listing()
        window.on_listing_changed()
        window._flush_overlay_refresh()

        assert QWidget.mouseGrabber() is window._launcher
        assert window._collapsed_to_launcher
        assert window._launcher.isVisible()
        assert not window.isVisible()
        assert window._launcher.pos() == dragged_pos
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_delayed_roster_after_last_applicant_removed_keeps_open_listing_on_applicants(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    applicant = _app(applicant_id="42:1")
    state.add_or_update(applicant)
    state.listing = _listing()
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        state.remove("42:1")
        window.on_applicant_removed("42:1")
        window._flush_overlay_refresh()

        assert window.isVisible()
        # Toggle UX: a directly shown window keeps its badge up.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert window._active_tab == "applicants"

        state.add_or_update_party_member(_member())
        window.on_roster_changed()
        window._flush_overlay_refresh()

        assert window.isVisible()
        # Toggle UX: a directly shown window keeps its badge up.
        assert window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert window._active_tab == "applicants"
        assert window._source_tab_initialized
    finally:
        if QWidget.mouseGrabber() is window._launcher:
            window._launcher.releaseMouse()
        client.close()


def test_launcher_drag_position_is_clamped_to_visible_screen(qtbot, tmp_path):
    screen = QApplication.primaryScreen()
    assert screen is not None
    geometry = screen.geometry()
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        window._launcher._move_to_drag_position(
            QPoint(geometry.right() + 5000, geometry.bottom() + 5000)
        )
        pos = window._launcher.pos()

        assert geometry.x() <= pos.x() <= geometry.right() - LAUNCHER_SIZE + 1
        assert geometry.y() <= pos.y() <= geometry.bottom() - LAUNCHER_SIZE + 1
    finally:
        client.close()


def test_launcher_drag_near_screen_edge_clamps_without_recentering(qtbot, tmp_path):
    screen = QApplication.primaryScreen()
    assert screen is not None
    geometry = screen.geometry()
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        window._launcher._move_to_drag_position(
            QPoint(geometry.right() - 5, geometry.y() + 10)
        )

        assert window._launcher.pos() == QPoint(
            geometry.x() + geometry.width() - LAUNCHER_SIZE,
            geometry.y() + 10,
        )
    finally:
        client.close()


def test_launcher_clamp_uses_physical_screen_beyond_work_area(monkeypatch):
    class FakeScreen:
        def geometry(self) -> QRect:
            return QRect(0, 0, 1920, 1080)

        def availableGeometry(self) -> QRect:
            return QRect(0, 0, 1920, 1040)

    screen = FakeScreen()
    monkeypatch.setattr(overlay_mod.QGuiApplication, "screens", lambda: [screen])
    monkeypatch.setattr(overlay_mod.QGuiApplication, "primaryScreen", lambda: screen)

    _x, y, _w, _h = overlay_mod._clamp_geometry_to_screen(
        100,
        1030,
        LAUNCHER_SIZE,
        LAUNCHER_SIZE,
        min_visible_px=1,
        use_available_geometry=False,
    )
    _work_x, work_y, _work_w, _work_h = overlay_mod._clamp_geometry_to_screen(
        100,
        1030,
        LAUNCHER_SIZE,
        LAUNCHER_SIZE,
        min_visible_px=1,
    )

    assert y == 1030
    assert work_y == 1040 - LAUNCHER_SIZE


def test_default_launcher_tracks_overlay_until_user_drags_launcher(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        first_pos = window._launcher.pos()

        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window.setGeometry(240, 220, 360, 260)
        expected_after_move = window._default_launcher_position()
        assert expected_after_move != first_pos

        window.collapse_to_launcher()
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        assert window._launcher.pos() == expected_after_move
    finally:
        client.close()


def test_dragged_launcher_position_wins_over_overlay_default(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        qtbot.mousePress(window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(6, 6))
        qtbot.mouseMove(window._launcher, pos=QPoint(28, 20))
        qtbot.mouseRelease(
            window._launcher, Qt.MouseButton.LeftButton, pos=QPoint(28, 20)
        )
        dragged_pos = window._launcher.pos()

        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window.setGeometry(260, 260, 360, 260)
        assert window._default_launcher_position() == dragged_pos

        window.collapse_to_launcher()
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        assert window._launcher.pos() == dragged_pos
    finally:
        client.close()


def test_launcher_position_persists_across_overlay_restarts(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    first = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(first)
    qtbot.addWidget(first._launcher)

    try:
        qtbot.waitUntil(first._launcher.isVisible, timeout=1000)
        first._launcher.move(321, 234)
        first._persist_launcher_position()

        saved = json.loads((tmp_path / "launcher.json").read_text(encoding="utf-8"))
        assert saved == {"x": 321, "y": 234}

        second = OverlayWindow(AppState(), client, cache, tmp_path)
        qtbot.addWidget(second)
        qtbot.addWidget(second._launcher)
        qtbot.waitUntil(second._launcher.isVisible, timeout=1000)

        assert second._launcher.pos() == QPoint(321, 234)
    finally:
        client.close()


def test_saved_launcher_position_near_bottom_clamps_to_physical_screen_edge(qtbot, tmp_path):
    screen = QApplication.primaryScreen()
    assert screen is not None
    geometry = screen.geometry()
    saved_x = geometry.x() + max(0, (geometry.width() - LAUNCHER_SIZE) // 2)
    saved_y = geometry.y() + geometry.height() - 8
    (tmp_path / "launcher.json").write_text(
        json.dumps({"x": saved_x, "y": saved_y}),
        encoding="utf-8",
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        assert window._launcher.pos() == QPoint(
            saved_x,
            geometry.y() + geometry.height() - LAUNCHER_SIZE,
        )
    finally:
        client.close()


def test_default_launcher_position_uses_window_top_right_when_in_bounds(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        screen = QApplication.primaryScreen()
        assert screen is not None
        available = screen.availableGeometry()
        window.setGeometry(available.x() + 20, available.y() + 30, 320, 240)
        QApplication.processEvents()

        pos = window._default_launcher_position()

        assert pos == QPoint(window.geometry().right() + 1 - LAUNCHER_SIZE, window.geometry().y())
    finally:
        client.close()


@pytest.mark.parametrize(
    ("applicant_partial", "roster_partial", "expected_applicants", "expected_party"),
    [
        (True, False, "Applicants (3?)", "Party (5)"),
        (True, True, "Applicants (3?)", "Party (5?)"),
    ],
)
def test_partial_applicant_surface_marks_accessible_tab_and_health(
    qtbot,
    tmp_path,
    monkeypatch,
    applicant_partial,
    roster_partial,
    expected_applicants,
    expected_party,
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        monkeypatch.setattr(overlay_mod.time, "time", lambda: 100.0)
        window._tab_bar.set_counts(applicants=3, party=5)
        window.note_decode(
            Snapshot(
                listing=None,
                version=None,
                applicants_unavailable=applicant_partial,
                roster_unavailable=roster_partial,
            )
        )

        applicants_button = window._tab_bar._buttons["applicants"]
        party_button = window._tab_bar._buttons["party"]
        assert applicants_button.text() == expected_applicants
        assert party_button.text() == expected_party
        assert "last known count" in applicants_button.toolTip()
        assert "complete applicant list" in applicants_button.accessibleDescription()
        assert window._health_label.text() == "Shot partial"
        assert "Applicants" in window._health_label.toolTip()
    finally:
        client.close()


def test_overlay_table_mplus_column_consumes_right_edge(qtbot, tmp_path):
    save_geometry(tmp_path, WindowGeometry(w=320))
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(AppState(), client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        limit = window.maximumWidth()
        window.resize(limit - 8, window.height())
        window.show()
        qtbot.waitUntil(lambda: window._table.viewport().width() > 0, timeout=1000)
        QApplication.processEvents()

        widths = [
            window._table.columnWidth(col) for col in range(window._table.columnCount())
        ]
        assert sum(widths) == window._table.viewport().width()
        assert window._table.columnWidth(COL_MPLUS) > 88

        initial_mplus_width = window._table.columnWidth(COL_MPLUS)
        window.resize(limit, window.height())
        QApplication.processEvents()

        resized_widths = [
            window._table.columnWidth(col) for col in range(window._table.columnCount())
        ]
        assert sum(resized_widths) == window._table.viewport().width()
        assert window._table.columnWidth(COL_MPLUS) > initial_mplus_width

        window.resize(5000, window.height())
        window._refresh_table()
        QApplication.processEvents()
        assert window.width() == window.maximumWidth() == limit
        assert window._table.columnWidth(COL_MPLUS) == resized_widths[COL_MPLUS]
        assert window._table.horizontalScrollBar().maximum() == 0
    finally:
        client.close()


def test_overlay_panel_uses_group_package_fit_for_any_member(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="10:1", name="Leader-Realm"))
    state.add_or_update(_app(applicant_id="10:2", name="Follower-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._hover_id = "10:2"
        window._sync_delegate_and_panel()

        assert window._panel._package_label.text().startswith("Group ")
        assert "0T/0H/2DPS" in window._panel._package_label.toolTip()
        assert not window._panel._package_label.isHidden()
    finally:
        client.close()


def test_overlay_group_package_status_counts_follow_member_fetch_state(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(applicant_id="10:1", name="Tank-Realm", role="TANK")
    )
    state.add_or_update(
        _app(
            applicant_id="10:2",
            name="Healer-Realm",
            role="HEALER",
            fetch_status="loading",
        )
    )
    state.add_or_update(
        _app(
            applicant_id="10:3",
            name="Damage-Realm",
            role="DAMAGER",
            fetch_status="error",
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._hover_id = "10:1"
        window._sync_delegate_and_panel()

        text = window._panel._package_label.toolTip()
        assert "1T/1H/1DPS" in text
        assert "loading 1" in text
        assert "error 1" in text

        state.applicants["10:2"].fetch_status = "ready"
        window._refresh_table()
        window._sync_delegate_and_panel()

        text = window._panel._package_label.toolTip()
        assert "1T/1H/1DPS" in text
        assert "loading" not in text
        assert "error 1" in text
    finally:
        client.close()


def test_overlay_grouped_long_error_is_bounded_with_full_accessible_text(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    raw_error = "GraphQL error: " + ("upstream proxy returned malformed data; " * 12)
    full_status = f"WCL error: {raw_error}"
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _timed_app(applicant_id="10:1", name="Tank-Realm", role="TANK")
    )
    state.add_or_update(
        _timed_app(
            applicant_id="10:2",
            name="Healer-Realm",
            role="HEALER",
            fetch_status="error",
            error_message=raw_error,
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.resize(300, window.height())
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()
        window._hover_id = "10:2"
        window._sync_delegate_and_panel()
        window._panel.layout().activate()

        panel = window._panel
        assert not panel._package_label.isHidden()
        assert not panel._status_label.isHidden()
        assert len(panel._status_label.text()) <= 120
        assert panel._status_label.text().endswith("…")
        assert panel._status_label.toolTip() == full_status + " · RaiderIO only"
        assert panel._status_label.accessibleDescription() == full_status + " · RaiderIO only"
        assert panel._status_label in panel.tooltip_widgets()
        assert panel._status_label.heightForWidth(
            panel._status_label.width()
        ) <= panel._status_label.height()
        assert panel.target_height() >= INFO_PANEL_PREFERRED_HEIGHT
        assert panel.height() >= panel.target_height()
    finally:
        client.close()


def test_overlay_group_package_copy_wraps_without_clipping_at_supported_widths(
    qtbot, tmp_path
):
    save_geometry(tmp_path, WindowGeometry(w=300))
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="10:1",
            name="Leader-Realm",
            mplus_dps_breakdown=[
                {
                    "name": f"Dungeon {index}",
                    "key_level": 14 + (index % 5),
                    "parse_percent": 80.0 - index,
                    "median_percent": 70.0 - index,
                    "run_count": 2,
                }
                for index in range(8)
            ],
        )
    )
    state.add_or_update(_app(applicant_id="10:2", name="Follower-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    package = PackageFit(
        context=CONTEXT_MPLUS,
        score=73.0,
        label="fit",
        display="G2 fit 73",
        colour="#a335ee",
        size=2,
        is_complete=True, available_count=2,
        high_score=91.0,
        average_score=74.0,
        low_score=52.0,
        spread=39.0,
        tank_count=1,
        healer_count=1,
    )

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        window._package_fit_by_raw["10"] = package
        window._hover_id = "10:1"

        for width in (300, 650):
            window.resize(width, window.height())
            window._sync_delegate_and_panel()
            QApplication.processEvents()

            label = window._panel._package_label
            status = window._panel._status_label
            last_name = window._panel._dungeon_rows[7][0]
            last_bottom = (
                last_name.mapTo(window._panel, QPoint(0, 0)).y()
                + last_name.height()
            )
            assert window.width() == min(width, window.maximumWidth())
            assert window._panel.height() >= window._panel.target_height()
            assert label.wordWrap()
            assert label.text() == "Group (2) · Fit ~73"
            assert "1T/1H/0DPS" in label.toolTip()
            assert "2/2 members have target evidence" in label.toolTip()
            assert label.heightForWidth(label.width()) <= label.height()
            assert status.isHidden()
            assert label.geometry().bottom() < window._panel._dungeon_widget.y()
            assert last_bottom <= window._panel.contentsRect().bottom()
    finally:
        client.close()


def test_overlay_mplus_detail_rows_reflow_across_supported_widths(
    qtbot, tmp_path, monkeypatch
):
    save_geometry(tmp_path, WindowGeometry(w=300))
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    full_name = "Very Long Dungeon Name For Compact Geometry"
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="10:1",
            rio_profile=True,
            rio_dungeons=[{"name": full_name, "key_level": 18}],
            mplus_dps_breakdown=[
                {
                    "name": full_name,
                    "key_level": 17,
                    "parse_percent": 82.0,
                    "median_percent": 74.0,
                    "run_count": 2,
                }
            ],
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        window._pinned_id = "10:1"
        window._sync_delegate_and_panel()
        QApplication.processEvents()
        render_key = window._panel_render_key

        for width in (300, 650, 300):
            window.resize(width, window.height())
            QApplication.processEvents()
            window._panel.layout().activate()
            window._panel._dungeon_widget.layout().activate()
            QApplication.processEvents()

            panel = window._panel
            labels = panel._dungeon_rows[0]
            rects = [label.geometry() for label in labels]
            grid_rect = panel._dungeon_widget.contentsRect()
            assert window.width() == max(window.minimumWidth(), min(width, window.maximumWidth()))
            assert panel._dungeon_widget.width() == grid_rect.width()
            assert all(label.text() for label in labels)
            assert rects[0].left() >= grid_rect.left()
            assert all(
                previous.right() < current.left()
                for previous, current in zip(rects, rects[1:])
            )
            assert rects[-1].right() <= grid_rect.right()

            name_label = labels[0]
            expected_name = name_label.fontMetrics().elidedText(
                full_name,
                Qt.TextElideMode.ElideRight,
                name_label.contentsRect().width(),
            )
            assert name_label.text() == expected_name
            assert name_label.toolTip() == (
                full_name if expected_name != full_name else ""
            )
            if window.width() >= 650:
                assert [label.width() for label in labels] == [
                    DUNGEON_NAME_WIDTH,
                    DUNGEON_KEY_WIDTH,
                    DUNGEON_WCL_KEY_WIDTH,
                    DUNGEON_METRIC_WIDTH,
                ]
            else:
                assert 0 < name_label.width() < DUNGEON_NAME_WIDTH

        assert window._panel_render_key == render_key
        name_label = window._panel._dungeon_rows[0][0]
        window.resize(300, window.height())
        QApplication.processEvents()
        rendered: list[tuple[QWidget, str, QPoint]] = []

        def record_tooltip(parent_widget, tip: str, global_pos: QPoint) -> bool:
            rendered.append((parent_widget, tip, global_pos))
            return True

        monkeypatch.setattr(overlay_mod, "_render_tooltip", record_tooltip)
        global_pos = QPoint(70, 90)
        event = QHelpEvent(QEvent.Type.ToolTip, QPoint(4, 5), global_pos)
        assert name_label in window._action_tooltip_widgets
        assert window.eventFilter(name_label, event) is True
        assert rendered == [(name_label, full_name, global_pos)]
    finally:
        client.close()


def test_overlay_multi_raid_detail_rows_fit_supported_widths(qtbot, tmp_path):
    save_geometry(tmp_path, WindowGeometry(w=300))
    preferences = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=preferences)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _raid_listing()
    state.add_or_update(
        _app(
            applicant_id="10:1",
            rio_raid_progress={
                "H": {"boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [1, 0, 0, 0, 0, 0, 0, 0, 0]},
                "M": {"boss_encounter_ids": [row[1] for row in CURRENT_RAID_ENCOUNTERS[:9]], "boss_kills": [2, 0, 0, 0, 0, 0, 0, 0, 0]},
            },
            raid_boss_parses={
                "H": [
                    {
                        "encounter_id": 3176,
                        "name": "Imperator Averzian",
                        "overall": 83.0,
                        "ilvl": 63.0,
                    }
                ],
                "M": [
                    {
                        "encounter_id": 3176,
                        "name": "Imperator Averzian",
                        "overall": 46.0,
                        "ilvl": 68.0,
                    }
                ],
            },
        )
    )
    window = OverlayWindow(
        state,
        client,
        cache,
        tmp_path,
        metric_preferences=preferences,
    )
    qtbot.addWidget(window)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        window._pinned_id = "10:1"
        window._sync_delegate_and_panel()
        QApplication.processEvents()

        for width in (300, 650, 300):
            window.resize(width, window.height())
            QApplication.processEvents()
            window._panel.layout().activate()
            window._panel._dungeon_widget.layout().activate()
            QApplication.processEvents()

            labels = window._panel._dungeon_rows[0]
            populated = [label for label in labels if label.width() > 0]
            rects = [label.geometry() for label in populated]
            grid_rect = window._panel._dungeon_widget.contentsRect()
            assert rects[0].left() >= grid_rect.left()
            assert all(
                previous.right() < current.left()
                for previous, current in zip(rects, rects[1:])
            )
            assert rects[-1].right() <= grid_rect.right()
            assert labels[0].width() > 0
            assert window.width() == max(window.minimumWidth(), min(width, window.maximumWidth()))
            if window.width() >= 650:
                assert labels[0].width() == RAID_NAME_WIDTH
                assert labels[1].width() == RAID_KILL_WIDTH
                assert labels[3].width() == RAID_METRIC_WIDTH
            else:
                assert labels[0].width() < RAID_NAME_WIDTH
                assert labels[1].width() < RAID_KILL_WIDTH
                assert labels[3].width() < RAID_METRIC_WIDTH
    finally:
        client.close()


def test_overlay_sparse_ready_group_reflows_without_clipping_or_table_jump(
    qtbot, tmp_path
):
    save_geometry(tmp_path, WindowGeometry(w=300))
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _timed_app(applicant_id="10:1", name="Tank-Realm", role="TANK")
    )
    state.add_or_update(
        _timed_app(applicant_id="10:2", name="Healer-Realm", role="HEALER")
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        window._refresh_table()
        QApplication.processEvents()
        window._table.setMouseTracking(False)
        viewport = window._table.viewport()
        if viewport is not None:
            viewport.setMouseTracking(False)
        window._hover_id = None
        window._pinned_id = "10:1"

        table_top: int | None = None
        for width in (300, 650):
            window.resize(width, window.height())
            window._sync_delegate_and_panel()
            QApplication.processEvents()

            panel = window._panel
            package = panel._package_label
            status = panel._status_label
            last_name = panel._dungeon_rows[1][0]
            last_bottom = last_name.mapTo(panel, QPoint(0, 0)).y() + last_name.height()
            current_table_top = window._table.mapToGlobal(QPoint(0, 0)).y()
            if table_top is None:
                table_top = current_table_top
            else:
                assert abs(current_table_top - table_top) <= 4
            assert window.width() == min(width, window.maximumWidth())
            assert panel.height() >= panel.target_height()
            assert package.text().startswith("Group (2) · Fit ")
            assert "1T/1H/0DPS" in package.toolTip()
            assert "dungeons timed" in panel._metric_labels["Fit"].toolTip()
            assert status.isHidden()
            assert package.heightForWidth(package.width()) <= package.height()
            assert package.geometry().bottom() < panel._dungeon_widget.y()
            assert last_bottom <= panel.contentsRect().bottom()
    finally:
        client.close()


def test_metric_layout_refresh_does_not_expand_user_resized_window(qtbot, tmp_path):
    save_geometry(tmp_path, WindowGeometry(w=320, h=240))
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=DEFAULT_METRIC_PREFERENCES)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        metric_preferences=DEFAULT_METRIC_PREFERENCES,
    )
    qtbot.addWidget(window)

    try:
        window.resize(320, 240)
        QApplication.processEvents()

        window.apply_metric_preferences(MetricPreferences(mplus=True))
        QApplication.processEvents()

        assert window.width() == 320
        assert window.height() == 240
    finally:
        client.close()


def test_overlay_hover_wins_over_pin_when_tracking_enabled(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="Hover-Realm"))
    state.add_or_update(_app(applicant_id="10:2", name="Pinned-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        assert window._table.hasMouseTracking()
        assert window._table.viewport().hasMouseTracking()

        window._pinned_id = "10:2"
        window._hover_id = "10:1"
        window._sync_delegate_and_panel()

        assert window._panel._name_label.text() == "Hover"
    finally:
        client.close()


def test_overlay_hides_disabled_metric_columns_and_panel_badges(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            raid_normal=88.0,
            raid_heroic=77.0,
            raid_mythic=66.0,
            mplus_dps=55.0,
        )
    )
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._hover_id = "42"
        window._sync_delegate_and_panel()

        assert not window._table.isColumnHidden(COL_N)
        assert window._table.isColumnHidden(COL_H)
        assert not window._table.isColumnHidden(COL_M)
        assert window._table.isColumnHidden(COL_MPLUS)
        assert not window._panel._metric_labels["N"].isHidden()
        assert window._panel._metric_labels["H"].isHidden()
        assert not window._panel._metric_labels["M"].isHidden()
        assert window._panel._metric_labels["M+"].isHidden()
        assert window._panel._dungeon_widget.isHidden()
        applicant = state.applicants["42"]
        assert applicant.mplus_dps is None
        assert applicant.mplus_dps_breakdown == []
    finally:
        client.close()


def test_apply_metric_preferences_narrowing_prunes_without_refetch(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    app = _app(wcl_metric_preferences=MetricPreferences())
    state.add_or_update(app)
    window = OverlayWindow(
        state,
        client,
        cache,
        tmp_path,
        metric_preferences=MetricPreferences(),
    )
    window._pool = None
    qtbot.addWidget(window)
    prefs = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=True,
    )

    try:
        window.apply_metric_preferences(prefs)

        assert window._table.isColumnHidden(COL_MPLUS)
        assert window._table.isColumnHidden(COL_H)
        assert app.fetch_status == "ready"
        assert app.mplus_dps is None
        assert app.mplus_dps_breakdown == []
        assert app.raid_heroic is None
        assert app.wcl_metric_preferences == prefs
        assert app.applicant_id not in window._fetches_in_flight
    finally:
        client.close()


def test_apply_metric_preferences_broadening_refetches_missing_scope(qtbot, tmp_path):
    narrow = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=narrow)
    cache = CharacterCache(tmp_path)
    state = AppState()
    app = _app(
        mplus_dps=None,
        mplus_dps_breakdown=[],
        raid_heroic=None,
        raid_heroic_median=None,
        wcl_metric_preferences=narrow,
    )
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=narrow)
    window._pool = None
    qtbot.addWidget(window)

    try:
        window.apply_metric_preferences(MetricPreferences())

        assert not window._table.isColumnHidden(COL_MPLUS)
        assert not window._table.isColumnHidden(COL_H)
        assert app.fetch_status == "loading"
        assert app.wcl_metric_preferences is None
        assert app.applicant_id in window._fetches_in_flight
    finally:
        client.close()


def test_apply_metric_preferences_can_defer_refetch_when_runtime_client_stale(
    qtbot, tmp_path
):
    narrow = MetricPreferences(
        mplus=False,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=narrow)
    cache = CharacterCache(tmp_path)
    state = AppState()
    app = _app(
        mplus_dps=None,
        mplus_dps_breakdown=[],
        raid_heroic=None,
        raid_heroic_median=None,
        wcl_metric_preferences=narrow,
    )
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=narrow)
    window._pool = None
    qtbot.addWidget(window)

    try:
        window.apply_metric_preferences(MetricPreferences(), refetch_missing=False)

        assert not window._table.isColumnHidden(COL_MPLUS)
        assert not window._table.isColumnHidden(COL_H)
        assert app.fetch_status == "ready"
        assert app.wcl_metric_preferences is None
        assert app.applicant_id not in window._fetches_in_flight
    finally:
        client.close()


def test_package_cell_keeps_package_and_individual_mplus_for_every_group_member(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_timed_app(applicant_id="10:2", name="Second-Realm"))
    state.add_or_update(_timed_app(applicant_id="10:3", name="Third-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        owner_row = window._row_for_id["10:2"]
        follower_row = window._row_for_id["10:3"]
        owner_item = window._table.item(owner_row, COL_FIT)
        follower_item = window._table.item(follower_row, COL_FIT)

        assert owner_item.data(MPLUS_PACKAGE_TEXT_ROLE).startswith("G2 ")
        assert follower_item.data(MPLUS_PACKAGE_TEXT_ROLE).startswith("G2 ")
        assert owner_item.data(MPLUS_PACKAGE_BG_ROLE) == follower_item.data(
            MPLUS_PACKAGE_BG_ROLE
        )
        for row, item in ((owner_row, owner_item), (follower_row, follower_item)):
            app = state.applicants[window._id_by_row[row]]
            expected = overlay_mod._fit_cell_visuals(app, state.listing)[0]
            assert item.data(MPLUS_INDIVIDUAL_TEXT_ROLE) == expected
            assert window._table.item(row, COL_MPLUS).text() == "85 +12\u201314"
        assert owner_item.data(MPLUS_INDIVIDUAL_BG_ROLE)
        assert follower_item.data(MPLUS_INDIVIDUAL_BG_ROLE)
        assert window._delegate._group_marker_by_row[owner_row].first_visible
        assert window._delegate._group_marker_by_row[follower_row].last_visible
    finally:
        client.close()


@pytest.mark.parametrize("status, placeholder", [("error", "?"), ("loading", "…"), ("pending", "…")])
def test_package_cell_does_not_use_terminal_member_stale_mplus_for_group_score(
    qtbot, tmp_path, status, placeholder
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_timed_app(applicant_id="10:1", name="Ready-Realm"))
    state.add_or_update(
        _timed_app(applicant_id="10:2", name="Error-Realm", fetch_status=status)
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        error_row = window._row_for_id["10:2"]
        item = window._table.item(error_row, COL_FIT)

        assert window._table.item(error_row, COL_MPLUS).text() == placeholder
        assert item.data(MPLUS_INDIVIDUAL_TEXT_ROLE).startswith("~")
        assert scoring_mod.candidate_fit(state.applicants["10:2"], state.listing).evidence_count == 0
        assert item.data(MPLUS_PACKAGE_TEXT_ROLE).startswith("G2 ")
    finally:
        client.close()


def test_overlay_table_uses_monospace_only_for_metric_columns(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    applicant = _app()
    state.add_or_update(applicant)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        row = window._row_for_id[applicant.applicant_id]

        for column in (COL_ILVL, COL_RIO, COL_N, COL_H, COL_M, COL_MPLUS):
            font = window._table.item(row, column).font()
            assert font.fixedPitch()
            assert font.styleHint() == QFont.StyleHint.Monospace

        for column in (COL_SPEC, COL_NAME):
            font = window._table.item(row, column).font()
            assert not font.fixedPitch()
            assert font.styleHint() != QFont.StyleHint.Monospace

        assert window._table.item(row, COL_RIO).font().bold()
    finally:
        client.close()


def test_raid_listing_table_keeps_raw_evidence_coloured_and_fit_separate(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=False,
        raid_heroic=True,
        raid_mythic=True,
    )
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _raid_listing(difficulty_id=16)
    app = _app(
        applicant_id="20:1",
        raid_normal=None,
        raid_normal_median=None,
        raid_heroic=70.0,
        raid_heroic_median=64.0,
        raid_mythic=None,
        raid_mythic_median=None,
    )
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path, metric_preferences=prefs)
    qtbot.addWidget(window)

    try:
        _disable_background_fetches(window)
        window._refresh_table()
        row = window._row_for_id[app.applicant_id]
        heroic_item = window._table.item(row, COL_H)
        mythic_item = window._table.item(row, COL_M)

        assert heroic_item.text() == "70/64"
        assert heroic_item.background().color() == QColor(percentile_colour(70.0))
        assert mythic_item.text() == "—"
        assert mythic_item.background().style() == Qt.BrushStyle.NoBrush
        fit_item = window._table.item(row, COL_FIT)
        assert fit_item.text().startswith("~")
        assert fit_item.text()[1:].isdigit()
        assert fit_item.background().color().name() == percentile_colour(int(fit_item.text()[1:]))
        assert fit_item.background().style() != Qt.BrushStyle.NoBrush
        assert window._fetches_in_flight == {}
        assert window._raid_boss_fetches_in_flight == {}
    finally:
        client.close()


def test_group_fit_delegate_paints_full_cell_width(qtbot):
    table = QTableWidget(1, COL_FIT + 1)
    qtbot.addWidget(table)
    delegate = _HoverHighlightDelegate(table)
    table.setItem(
        0,
        COL_FIT,
        _mplus_group_cell(
            PackageFit(size=2, display="G2 OK 58", colour="#0070ff"),
            _app(),
            _listing(),
        ),
    )
    index = table.model().index(0, COL_FIT)
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 100, 24)
    option.widget = table
    image = QImage(option.rect.size(), QImage.Format.Format_ARGB32)
    image.fill(QColor("#000000"))
    painter = QPainter(image)
    try:
        delegate.paint(painter, option, index)
    finally:
        painter.end()

    assert image.pixelColor(
        option.rect.width() - 1, option.rect.height() // 2
    ) != QColor("#000000")


def test_delegate_paints_subtle_full_cell_interaction_wash(qtbot):
    table = QTableWidget(1, 1)
    qtbot.addWidget(table)
    table.setItem(0, 0, overlay_mod.QTableWidgetItem(""))
    delegate = _HoverHighlightDelegate(table)
    index = table.model().index(0, 0)
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 100, 24)
    option.widget = table

    def render_center() -> QColor:
        image = QImage(option.rect.size(), QImage.Format.Format_ARGB32)
        image.fill(QColor("#101116"))
        painter = QPainter(image)
        try:
            delegate.paint(painter, option, index)
        finally:
            painter.end()
        return image.pixelColor(70, option.rect.height() // 2)

    baseline = render_center()
    delegate.set_rows(-1, 0)
    pinned = render_center()

    assert pinned != baseline
    assert pinned.red() > baseline.red()
    assert pinned.green() > baseline.green()


def test_title_bar_drag_cursor_tracks_pointer_capture(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    window = OverlayWindow(AppState(), client, CharacterCache(tmp_path), tmp_path)
    qtbot.addWidget(window)

    try:
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        assert window._title_bar.cursor().shape() == Qt.CursorShape.OpenHandCursor

        qtbot.mousePress(
            window._title_bar,
            Qt.MouseButton.LeftButton,
            pos=QPoint(4, 4),
        )
        assert window._title_bar.cursor().shape() == Qt.CursorShape.ClosedHandCursor

        qtbot.mouseRelease(
            window._title_bar,
            Qt.MouseButton.LeftButton,
            pos=QPoint(4, 4),
        )
        assert window._title_bar.cursor().shape() == Qt.CursorShape.OpenHandCursor
    finally:
        client.close()


def test_delegate_set_rows_reports_only_changed_interaction_rows():
    delegate = _HoverHighlightDelegate()

    assert delegate.set_rows(2, -1) == {2}
    assert delegate.set_rows(5, -1) == {2, 5}
    assert delegate.set_rows(5, 7) == {7}
    assert delegate.set_rows(5, 7) == set()
    assert delegate.set_rows(-1, -1) == {5, 7}


def test_delegate_paint_with_missing_painter_returns_without_raising(qtbot):
    table = QTableWidget(1, 1)
    qtbot.addWidget(table)
    table.setItem(0, 0, overlay_mod.QTableWidgetItem(""))
    delegate = _HoverHighlightDelegate(table)
    index = table.model().index(0, 0)
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 100, 24)
    option.widget = table

    delegate.paint(None, option, index)


def test_delegate_set_rows_reports_changed_overlapping_hover_and_pin():
    delegate = _HoverHighlightDelegate()

    assert delegate.set_rows(2, 2) == {2}
    assert delegate.set_rows(2, -1) == {2}
    assert delegate.set_rows(3, 3) == {2, 3}
    assert delegate.set_rows(-1, 3) == {3}


def test_overlay_table_mplus_listing_status_precedes_stale_fit_for_solo_row(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    app = _app(applicant_id="20:1", fetch_status="error")
    state.add_or_update(app)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        row = window._row_for_id[app.applicant_id]

        assert window._table.item(row, COL_MPLUS).text() == "?"
    finally:
        client.close()


def test_role_filter_shows_whole_group_when_one_member_matches(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="Tank-Realm", role="TANK"))
    state.add_or_update(_app(applicant_id="10:2", name="Damage-Realm", role="DAMAGER"))
    state.add_or_update(_app(applicant_id="20:1", name="Healer-Realm", role="HEALER"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        qtbot.mouseClick(
            window._role_filter_bar._buttons["DAMAGER"],
            Qt.MouseButton.LeftButton,
        )

        visibility = {
            applicant_id: not window._table.isRowHidden(row)
            for applicant_id, row in window._row_for_id.items()
        }
        assert visibility == {
            "10:1": True,
            "10:2": True,
            "20:1": False,
        }
        assert window._role_filter_bar._status.text() == "showing 1 / 2 entries"
    finally:
        client.close()


def test_refresh_table_builds_group_markers_once(qtbot, tmp_path, monkeypatch):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="Tank-Realm", role="TANK"))
    state.add_or_update(_app(applicant_id="10:2", name="Damage-Realm", role="DAMAGER"))
    state.add_or_update(_app(applicant_id="20:1", name="Healer-Realm", role="HEALER"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    original = overlay_rows_mod.build_group_markers
    calls = 0

    def counted_build_group_markers(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(overlay_rows_mod, "build_group_markers", counted_build_group_markers)

    try:
        window._refresh_table()

        assert calls == 1
        assert set(window._delegate._group_marker_by_row) == {
            window._row_for_id["10:1"],
            window._row_for_id["10:2"],
        }
    finally:
        client.close()


def test_refresh_table_reuses_package_fit_from_sort(qtbot, tmp_path, monkeypatch):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(applicant_id="10:1", name="Tank-Realm", role="TANK", score=2400)
    )
    state.add_or_update(
        _app(applicant_id="10:2", name="Damage-Realm", role="DAMAGER", score=2300)
    )
    state.add_or_update(
        _app(applicant_id="20:1", name="Healer-Realm", role="HEALER", score=2200)
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    original = overlay_mod.package_fit
    calls = 0

    def counted_package_fit(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(overlay_mod, "package_fit", counted_package_fit)

    try:
        window._refresh_table()
        window._refresh_table()

        assert calls == 2
        assert set(window._package_fit_by_raw) == {"10"}
    finally:
        client.close()


def test_refresh_table_fit_cache_invalidates_changed_groups_and_context(
    qtbot,
    tmp_path,
    monkeypatch,
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(applicant_id="10:1", name="Tank-Realm", role="TANK", score=2400)
    )
    state.add_or_update(
        _app(applicant_id="10:2", name="Damage-Realm", role="DAMAGER", score=2300)
    )
    state.add_or_update(
        _app(applicant_id="20:1", name="Healer-Realm", role="HEALER", score=2200)
    )
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    original = overlay_mod.package_fit
    calls: list[tuple[str, ...]] = []

    def counted_package_fit(members, listing):
        member_list = list(members)
        calls.append(tuple(member.applicant_id for member in member_list))
        return original(member_list, listing)

    monkeypatch.setattr(overlay_mod, "package_fit", counted_package_fit)

    try:
        window._refresh_table()
        assert len(calls) == 2

        state.add_or_update(
            _app(
                applicant_id="20:1",
                name="Healer-Realm",
                role="HEALER",
                score=2250,
            )
        )
        window._refresh_table()

        assert calls[-1] == ("20:1",)
        assert len(calls) == 3

        state.listing = replace(state.listing, key_level=17)
        window._refresh_table()
        assert len(calls) == 5

        window._metric_preferences = MetricPreferences(
            mplus=True,
            raid_normal=True,
            raid_heroic=False,
            raid_mythic=False,
        )
        window._refresh_table()
        assert len(calls) == 7

        state.remove("20:1")
        window._refresh_table()
        assert set(window._package_fit_cache_by_raw) == {"10"}
    finally:
        client.close()


def test_refresh_table_reuses_member_fits_from_package_sort(
    qtbot,
    tmp_path,
    monkeypatch,
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    applicants = [
        _app(applicant_id="10:1", name="Tank-Realm", role="TANK", score=2400),
        _app(
            applicant_id="10:2",
            name="Damage-Realm",
            role="DAMAGER",
            score=2300,
        ),
        _app(applicant_id="20:1", name="Healer-Realm", role="HEALER", score=2200),
    ]
    for applicant in applicants:
        state.add_or_update(applicant)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    expected_individual_text = {
        applicant.applicant_id: overlay_mod._fit_cell_visuals(
            applicant,
            state.listing,
        )[0]
        for applicant in applicants
    }
    original_candidate_fit = scoring_mod.candidate_fit
    calls: list[str] = []

    def counted_candidate_fit(applicant, listing):
        calls.append(applicant.applicant_id)
        return original_candidate_fit(applicant, listing)

    monkeypatch.setattr(scoring_mod, "candidate_fit", counted_candidate_fit)
    monkeypatch.setattr(overlay_mod, "candidate_fit", counted_candidate_fit)

    try:
        window._refresh_table()

        assert sorted(calls) == sorted(expected_individual_text)
        assert window._candidate_fits_for_sync is None
        for applicant_id, expected_text in expected_individual_text.items():
            item = window._table.item(window._row_for_id[applicant_id], COL_FIT)
            assert item is not None
            if applicant_id.startswith("10:"):
                assert item.data(MPLUS_INDIVIDUAL_TEXT_ROLE) == expected_text
            else:
                assert item.text() == expected_text
    finally:
        client.close()


def test_refresh_table_reuses_member_fits_for_raid_rows(
    qtbot,
    tmp_path,
    monkeypatch,
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _raid_listing()
    applicants = [
        _app(applicant_id="10:1", name="Tank-Realm", role="TANK"),
        _app(applicant_id="20:1", name="Healer-Realm", role="HEALER"),
        _app(applicant_id="30:1", name="Damage-Realm", role="DAMAGER"),
    ]
    for applicant in applicants:
        state.add_or_update(applicant)
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    expected_text = {
        applicant.applicant_id: overlay_mod._fit_cell_visuals(
            applicant,
            state.listing,
        )[0]
        for applicant in applicants
    }
    original_candidate_fit = scoring_mod.candidate_fit
    calls: list[str] = []

    def counted_candidate_fit(applicant, listing):
        calls.append(applicant.applicant_id)
        return original_candidate_fit(applicant, listing)

    monkeypatch.setattr(scoring_mod, "candidate_fit", counted_candidate_fit)
    monkeypatch.setattr(overlay_mod, "candidate_fit", counted_candidate_fit)

    try:
        window._refresh_table()

        assert sorted(calls) == sorted(expected_text)
        for applicant_id, text in expected_text.items():
            item = window._table.item(window._row_for_id[applicant_id], COL_FIT)
            assert item is not None
            assert item.text() == text
    finally:
        client.close()


def test_refresh_table_noop_reuses_existing_rows_when_order_stable(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="One-Realm", score=2400))
    state.add_or_update(_app(applicant_id="20:1", name="Two-Realm", score=2300))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    rendered: list[str] = []
    original_render = window._render_row

    def counted_render(row, applicant, *, fit=None):
        rendered.append(applicant.applicant_id)
        original_render(row, applicant, fit=fit)

    try:
        window._refresh_table()
        monkeypatch.setattr(window, "_render_row", counted_render)

        window._refresh_table()

        assert rendered == []
    finally:
        client.close()


def test_metric_column_widths_skip_noop_but_measure_changed_parse_text(
    qtbot,
    tmp_path,
    monkeypatch,
):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=True,
        raid_heroic=True,
        raid_mythic=True,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="10:1", name="One-Realm"))
    window = OverlayWindow(
        state,
        client,
        cache,
        tmp_path,
        metric_preferences=prefs,
    )
    qtbot.addWidget(window)
    original = window._metric_column_required_width
    measured: list[int] = []
    visible_columns = [COL_SPEC, COL_NAME, COL_ILVL, COL_RIO, COL_N, COL_H, COL_M, COL_MPLUS, COL_FIT]

    def counted_width(column: int) -> int:
        measured.append(column)
        return original(column)

    monkeypatch.setattr(window, "_metric_column_required_width", counted_width)

    try:
        window._refresh_table()
        assert measured == visible_columns

        measured.clear()
        window._refresh_table()
        assert measured == []

        state.applicants["10:1"].mplus_dps = 91.0
        window._refresh_table()
        assert measured == []

        state.applicants["10:1"].mplus_dps_breakdown[0]["parse_percent"] = 91.0
        window._refresh_table()
        assert measured == visible_columns

        measured.clear()

        state.applicants["10:1"].raid_normal = 99.0
        window._refresh_table()
        assert measured == visible_columns
    finally:
        client.close()


def test_metric_column_width_shrinks_after_widest_row_is_removed(qtbot, tmp_path):
    prefs = MetricPreferences(
        mplus=True,
        raid_normal=True,
        raid_heroic=False,
        raid_mythic=False,
    )
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth, metric_preferences=prefs)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(
        _app(
            applicant_id="10:1",
            name="Wide-Realm",
            raid_normal=100.0,
            raid_normal_median=100.0,
        )
    )
    state.add_or_update(
        _app(
            applicant_id="20:1",
            name="Narrow-Realm",
            raid_normal=9.0,
            raid_normal_median=9.0,
        )
    )
    window = OverlayWindow(
        state,
        client,
        cache,
        tmp_path,
        metric_preferences=prefs,
    )
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        wide_item = window._table.item(window._row_for_id["10:1"], COL_N)
        # A direct test font override must update the renderer's font signature
        # and retire its prior measurement, just as a changed source row does.
        wide_font = wide_item.font()
        wide_font.setPointSizeF(18.0)
        wide_item.setFont(wide_font)
        overlay_mod._stamp_cell_font_sig(wide_item)
        window._metric_cell_width_cache.get(COL_N, {}).pop("10:1", None)
        window._metric_column_widths_dirty = True
        window._refresh_table()
        wide_width = window._table.columnWidth(COL_N)
        assert wide_width > overlay_mod.COLUMN_WIDTHS[COL_N]

        state.remove("10:1")
        window._refresh_table()

        assert window._table.columnWidth(COL_N) < wide_width
    finally:
        client.close()


def test_refresh_table_rerenders_only_changed_stable_order_row(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="One-Realm", score=2400))
    state.add_or_update(_app(applicant_id="20:1", name="Two-Realm", score=2300))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    rendered: list[str] = []
    original_render = window._render_row

    def counted_render(row, applicant, *, fit=None):
        rendered.append(applicant.applicant_id)
        original_render(row, applicant, fit=fit)

    try:
        window._refresh_table()
        monkeypatch.setattr(window, "_render_row", counted_render)
        state.add_or_update(
            _app(applicant_id="20:1", name="Two-Realm", score=2300, ilvl=489)
        )

        window._refresh_table()

        assert rendered == ["20:1"]
    finally:
        client.close()


def test_refresh_table_full_rebuilds_when_sorted_order_changes(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="One-Realm", score=2400))
    state.add_or_update(_app(applicant_id="20:1", name="Two-Realm", score=2300))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    rendered: list[str] = []
    original_render = window._render_row

    def counted_render(row, applicant, *, fit=None):
        rendered.append(applicant.applicant_id)
        original_render(row, applicant, fit=fit)

    try:
        window._refresh_table()
        monkeypatch.setattr(window, "_render_row", counted_render)
        state.add_or_update(_app(applicant_id="20:1", name="Two-Realm", score=2600))

        window._refresh_table()

        assert rendered == ["20:1", "10:1"]
        assert window._id_by_row == ["20:1", "10:1"]
    finally:
        client.close()


def test_group_package_change_rerenders_all_members_in_package(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="10:1", name="Tank-Realm", role="TANK"))
    state.add_or_update(_app(applicant_id="10:2", name="Damage-Realm", role="DAMAGER"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    rendered: list[str] = []
    original_render = window._render_row

    def counted_render(row, applicant, *, fit=None):
        rendered.append(applicant.applicant_id)
        original_render(row, applicant, fit=fit)

    try:
        window._refresh_table()
        monkeypatch.setattr(window, "_render_row", counted_render)
        state.add_or_update(
            _app(
                applicant_id="10:2",
                name="Damage-Realm",
                role="DAMAGER",
                fetch_status="error",
            )
        )

        window._refresh_table()

        assert set(rendered) == {"10:1", "10:2"}
    finally:
        client.close()


def test_raid_boss_detail_data_does_not_invalidate_table_rows(
    qtbot, tmp_path, monkeypatch
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _raid_listing(difficulty_id=16)
    state.add_or_update(_app(applicant_id="20:1", name="Raider-Realm", score=2400))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)
    rendered: list[str] = []
    original_render = window._render_row

    def counted_render(row, applicant, *, fit=None):
        rendered.append(applicant.applicant_id)
        original_render(row, applicant, fit=fit)

    try:
        window._refresh_table()
        monkeypatch.setattr(window, "_render_row", counted_render)
        state.applicants["20:1"].raid_boss_parses = {
            "M": [{"name": "Boss", "best": 90.0}]
        }

        window._refresh_table()

        assert rendered == []
    finally:
        client.close()


def test_role_filter_preserves_pin_when_pinned_group_stays_visible(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="Tank-Realm", role="TANK"))
    state.add_or_update(_app(applicant_id="10:2", name="Damage-Realm", role="DAMAGER"))
    state.add_or_update(_app(applicant_id="20:1", name="Healer-Realm", role="HEALER"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._pinned_id = "10:1"
        qtbot.mouseClick(
            window._role_filter_bar._buttons["DAMAGER"],
            Qt.MouseButton.LeftButton,
        )

        assert window._pinned_id == "10:1"
        assert window._panel._name_label.text() == "Tank"
    finally:
        client.close()


def test_role_filter_clears_pin_when_pinned_group_is_hidden(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="10:1", name="Tank-Realm", role="TANK"))
    state.add_or_update(_app(applicant_id="20:1", name="Damage-Realm", role="DAMAGER"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._pinned_id = "10:1"
        qtbot.mouseClick(
            window._role_filter_bar._buttons["DAMAGER"],
            Qt.MouseButton.LeftButton,
        )

        assert window._pinned_id is None
        assert window._panel._current_applicant is not None
        assert window._panel._current_applicant.applicant_id == "20:1"
    finally:
        client.close()


def test_role_update_clears_hidden_hover_and_pin_under_active_filter(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.add_or_update(_app(applicant_id="42", name="Damage-Realm", role="DAMAGER"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._on_role_filter_changed({"DAMAGER"})
        window._hover_id = "42"
        window._hover_by_tab["applicants"] = "42"
        window._pinned_id = "42"
        window._pinned_by_tab["applicants"] = "42"
        window._sync_delegate_and_panel()

        state.add_or_update(_app(applicant_id="42", name="Damage-Realm", role="TANK"))
        window.on_applicant_updated(state.applicants["42"])
        window._flush_overlay_refresh()

        assert window._hover_id is None
        assert window._hover_by_tab["applicants"] is None
        assert window._pinned_id is None
        assert window._pinned_by_tab["applicants"] is None
        assert window._delegate._hover_row == -1
        assert window._delegate._pinned_row == -1
        assert window._panel._status_label.text() == (
            "Select or hover a row for applicant details."
        )
    finally:
        client.close()


def test_applicant_tab_pin_cache_clears_when_listing_clears_while_viewing_party(
    qtbot, tmp_path
):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="42", name="Old-Realm"))
    state.add_or_update_party_member(_app(applicant_id="party", name="Party-Realm"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._on_cell_clicked(window._row_for_id["42"], 0)
        assert window._pinned_by_tab["applicants"] == "42"
        window._on_source_tab_changed("party")

        state.clear_all()
        state.listing = None
        window.on_cleared()
        window._flush_overlay_refresh()

        assert window._active_tab == "party"
        assert window._pinned_by_tab["applicants"] is None
        assert window._hover_by_tab["applicants"] is None

        state.listing = _listing()
        state.add_or_update(_app(applicant_id="42", name="New-Realm"))
        window._on_source_tab_changed("applicants")

        assert window._pinned_id is None
        assert window._panel._current_applicant is not None
        assert window._panel._current_applicant.applicant_id == "42"
        assert window._panel._name_label.text() == "New"
        assert window._panel._unpin_button.isHidden()
    finally:
        client.close()


def test_role_filter_title_count_uses_visible_group_applications(qtbot, tmp_path):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    state = AppState()
    state.listing = _listing()
    state.add_or_update(_app(applicant_id="10:1", name="Tank-Realm", role="TANK"))
    state.add_or_update(_app(applicant_id="10:2", name="Damage-Realm", role="DAMAGER"))
    state.add_or_update(_app(applicant_id="20:1", name="Healer-Realm", role="HEALER"))
    window = OverlayWindow(state, client, cache, tmp_path)
    qtbot.addWidget(window)

    try:
        window._refresh_table()
        window._update_title()
        qtbot.mouseClick(
            window._role_filter_bar._buttons["DAMAGER"],
            Qt.MouseButton.LeftButton,
        )

        assert window._title_bar.title_label.text().endswith("(1 / 2)")
    finally:
        client.close()


@pytest.mark.parametrize("width", [300, 650, 752])
@pytest.mark.real_display
def test_compact_detail_headers_align_and_follow_mode_changes(qtbot, width):
    panel = ApplicantInfoPanel(
        None,
        MetricPreferences(mplus=True, raid_normal=True, raid_heroic=True, raid_mythic=True),
    )
    qtbot.addWidget(panel)
    panel.setApplicantData(_app(), _raid_listing())
    panel.resize(width, 500)
    panel.show()
    QApplication.processEvents()

    for mode, titles in (
        ("raid", ("Boss", "Kills", "", "Parse")),
        ("mplus", ("Dungeon", "Best key", "Logged key", "DPS parse")),
        ("raid", ("Boss", "Kills", "", "Parse")),
    ):
        panel._on_detail_mode_clicked(mode)
        QApplication.processEvents()
        assert tuple(label.text() for label in panel._detail_headers) == titles
        assert panel._detail_legend.isHidden()
        for column, (header, body) in enumerate(
            zip(panel._detail_headers, panel._dungeon_rows[0], strict=True)
        ):
            if not titles[column]:
                assert header.isHidden()
                continue
            assert header.isVisible()
            assert header.x() == body.x()
            assert header.width() == body.width()
            assert header.geometry().bottom() < body.geometry().top()
            assert header.fontMetrics().horizontalAdvance(header.text()) <= header.contentsRect().width()
            if column == 0:
                assert header.toolTip() == ""
                assert header.accessibleDescription()
            else:
                assert header.toolTip() == header.accessibleDescription()
        if mode == "mplus":
            assert panel._dungeon_rows[0][2].text() == "+14"
            assert "RaiderIO" in panel._detail_headers[1].toolTip()
        else:
            assert "RaiderIO" not in panel._detail_headers[1].toolTip()
            assert "overall / item level" in panel._detail_headers[3].toolTip()

    panel.setPlaceholder()
    assert all(not header.isVisible() for header in panel._detail_headers)


def test_compact_fit_tooltips_replace_evidence_across_rows_errors_and_loading(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    first = _timed_app(
        key=18,
        name="First-Realm",
        mplus_dps_breakdown=[dict(
            name="Skyreach", key_level=18, parse_percent=80.0,
            median_percent=70.0, run_count=2,
        )],
    )
    panel.setApplicantData(first, _listing())
    badge = panel._metric_labels["Fit"]
    assert "same dungeon RIO timed +18" in badge.toolTip()
    assert panel._status_label.isHidden()

    second = _app(
        name="Second-Realm",
        fetch_status="error",
        error_message="quota exhausted",
        mplus_dps=None,
        mplus_dps_median=None,
        mplus_dps_breakdown=[],
        rio_profile=True,
        rio_dungeons=[dict(name="Skyreach", key_level=15)],
    )
    panel.setApplicantData(second, _listing())
    assert not badge.isHidden()
    assert "same dungeon RIO timed +15" in badge.toolTip()
    assert "WCL +18" not in badge.toolTip()
    assert badge.toolTip() == badge.accessibleDescription()
    assert "quota exhausted" in panel._status_label.text()
    assert not panel._status_label.isHidden()

    panel.setApplicantData(replace(second, fetch_status="loading"), _listing())
    assert not badge.isHidden()
    assert "same dungeon RIO timed +15" in badge.toolTip()
    assert "WCL +18" not in badge.toolTip()
    assert "quota exhausted" not in panel._status_label.text()

    panel.setApplicantData(first, _listing())
    assert "RIO timed +18" in badge.toolTip()
    assert "RIO timed +15" not in badge.toolTip()
    panel.setPlaceholder()
    assert badge.toolTip() == ""
    assert badge.accessibleDescription() == ""


def test_compact_group_summary_keeps_actionable_status_and_clears_old_tooltip(qtbot):
    panel = ApplicantInfoPanel(None)
    qtbot.addWidget(panel)
    partial = PackageFit(
        context=CONTEXT_MPLUS, score=48.0, display="G4 48", size=4,
        tank_count=1, healer_count=1, dps_count=2, loading_count=1, error_count=1,
        available_count=2, unavailable_count=2,
    )
    panel.setApplicantData(_app(), _listing(), package=partial)
    label = panel._package_label
    assert label.text() == "Group (4) · Partial target evidence · 1 loading · 1 error"
    assert "1T/1H/2DPS" in label.toolTip()
    assert "1 member loading" in label.accessibleDescription()

    ready = replace(partial, loading_count=0, error_count=0, is_complete=True,
                    available_count=4, unavailable_count=0)
    panel.setApplicantData(_app(name="Other-Realm"), _listing(), package=ready)
    assert label.text() == "Group (4) · Fit ~48"
    assert "loading" not in label.toolTip()
    assert "WCL error" not in label.accessibleDescription()
    panel.setApplicantData(_app(), _listing(), package=None)
    assert label.isHidden()
    assert label.toolTip() == ""
    assert label.accessibleDescription() == ""


def test_compact_headers_route_tooltips_and_hidden_legends_use_no_layout_space(
    qtbot, tmp_path, monkeypatch
):
    client = WCLClient(WCLAuth("client", "secret", tmp_path))
    window = OverlayWindow(AppState(), client, CharacterCache(tmp_path), tmp_path)
    qtbot.addWidget(window)
    for col in (overlay_mod.COL_SPEC, overlay_mod.COL_NAME, overlay_mod.COL_ILVL):
        assert window._table.horizontalHeaderItem(col).toolTip() == ""
    rendered = []
    monkeypatch.setattr(
        overlay_mod, "_render_tooltip",
        lambda parent, text, pos: rendered.append((parent, text, pos)) or True,
    )
    try:
        window.show()
        QApplication.processEvents()
        panel = window._panel
        panel.setApplicantData(
            _app(), _listing(),
            package=PackageFit(context=CONTEXT_MPLUS, score=42, display="G4 42", size=4),
        )
        QApplication.processEvents()
        visible_text = "\n".join(
            label.text() for label in panel.findChildren(QLabel) if label.isVisible()
        )
        assert "Evidence strength" not in visible_text
        assert "success probability" not in visible_text
        assert "RIO = completed key" not in visible_text
        assert panel._status_label.isHidden()
        for legend in (window._metric_legend, panel._detail_legend):
            assert legend.isHidden()
            layout = legend.parentWidget().layout()
            index = layout.indexOf(legend)
            assert index >= 0
            assert layout.itemAt(index).isEmpty()

        header = panel._detail_headers[1]
        assert header in window._action_tooltip_widgets
        assert header in panel.tooltip_widgets()
        position = QPoint(70, 90)
        event = QHelpEvent(QEvent.Type.ToolTip, QPoint(4, 5), position)
        assert window.eventFilter(header, event)
        assert rendered == [(header, header.toolTip(), position)]
        assert "RaiderIO" in header.toolTip()
    finally:
        window.close()
        client.close()


def test_destroyed_overlay_does_not_run_queued_widget_updates(qtbot, tmp_path):
    client = WCLClient(WCLAuth("client", "secret", tmp_path))
    window = OverlayWindow(AppState(), client, CharacterCache(tmp_path), tmp_path)
    launcher = window._launcher

    try:
        with qtbot.captureExceptions() as errors:
            window.show()
            window.resize(window.width() + 10, window.height() + 10)
            window._on_screen_topology_changed()
            shiboken6.delete(window)
            QApplication.processEvents()
        assert errors == []
    finally:
        launcher.close()
        client.close()


def test_alt_tab_roundtrip_restores_badge_with_no_new_data(qtbot, tmp_path):
    """Alt-tab out/in with zero snapshots must restore the badge.

    Regression for the alt-tab dead state: both surfaces hidden used to
    stop the foreground timer, so with no new data arriving nothing ever
    polled again and neither surface came back.
    """
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        assert window._foreground_timer.isActive()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_MS
        )

        # Alt-tab out: badge hides but the watchdog must stay alive slow.
        foreground["active"] = False
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._foreground_timer.isActive()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_SLOW_MS
        )

        # Still away, still no data: a further slow tick changes nothing
        # but proves detection is alive (timer did not stop).
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._foreground_timer.isActive()

        # Alt-tab back with ZERO new data: badge must return.
        foreground["active"] = True
        window._sync_game_foreground_visibility()

        assert window._launcher.isVisible()
        assert not window.isVisible()
        assert window._foreground_timer.isActive()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_MS
        )
    finally:
        client.close()


def test_alt_tab_roundtrip_open_overlay_restores_surface_with_no_new_data(
    qtbot, tmp_path, monkeypatch
):
    """Alt-tab out/in over an open overlay must restore a surface, data-free.

    The open window hides after its foreground-loss grace; the persistent
    badge then owns the hidden state, so game return shows the badge (never
    auto-pops the full window) — with no snapshot arriving in between.
    """
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    foreground = {"active": True}
    now = {"value": 500.0}
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)

    try:
        monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
        monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        # Alt-tab out: grace first keeps the window, expiry hides both —
        # and the watchdog must stay alive slow instead of stopping.
        foreground["active"] = False
        monkeypatch.setattr(window, "isActiveWindow", lambda: False)
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += overlay_mod.OPEN_OVERLAY_FOREGROUND_LOSS_GRACE_S + 0.1
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert not window._collapsed_to_launcher
        assert window._foreground_timer.isActive()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_SLOW_MS
        )

        # Alt-tab back with ZERO new data: badge owns the hidden state.
        foreground["active"] = True
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert window._launcher.isVisible()
        assert window._foreground_timer.isActive()
        assert (
            window._foreground_timer.interval()
            == overlay_mod.GAME_FOREGROUND_POLL_MS
        )
    finally:
        client.close()


def _make_open_overlay_for_loss_timing(qtbot, tmp_path, monkeypatch, now, foreground):
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)
    monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
    monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)
    monkeypatch.setattr(window, "isActiveWindow", lambda: False)
    qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
    window.restore_from_launcher()
    qtbot.waitUntil(window.isVisible, timeout=1000)
    return window, client


def test_open_overlay_loss_hides_within_short_anti_flicker_grace(
    qtbot, tmp_path, monkeypatch
):
    """Regression: alt-tab out hides fast (~0.4s), not ~5s.

    Absolute bounds (not the constant) lock the user-visible timing: the
    window stays up DURING the short grace (anti-flicker kept) and hides
    right after it.
    """
    foreground = {"active": True}
    now = {"value": 600.0}
    window, client = _make_open_overlay_for_loss_timing(
        qtbot, tmp_path, monkeypatch, now, foreground
    )
    try:
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += 0.2
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += 0.3  # 0.5s past loss: past the short grace
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert not window._collapsed_to_launcher
    finally:
        client.close()


def test_open_overlay_loss_grace_is_single_shot_not_rearmed(
    qtbot, tmp_path, monkeypatch
):
    """Repeated loss syncs must not push the hide deadline out."""
    foreground = {"active": True}
    now = {"value": 700.0}
    window, client = _make_open_overlay_for_loss_timing(
        qtbot, tmp_path, monkeypatch, now, foreground
    )
    try:
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        deadline = window._open_overlay_foreground_loss_grace_until
        assert deadline == pytest.approx(now["value"] + 0.4)

        now["value"] += 0.3
        window._sync_game_foreground_visibility()
        assert window.isVisible()
        assert window._open_overlay_foreground_loss_grace_until == pytest.approx(
            deadline
        )

        now["value"] += 0.2  # past the original deadline
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
    finally:
        client.close()


def test_open_overlay_loss_hides_despite_active_launcher_grace(
    qtbot, tmp_path, monkeypatch
):
    """A live launcher grace (recent click-restore/drag) must not hold the
    OPEN overlay over non-game apps."""
    foreground = {"active": True}
    now = {"value": 800.0}
    window, client = _make_open_overlay_for_loss_timing(
        qtbot, tmp_path, monkeypatch, now, foreground
    )
    try:
        window._launcher_foreground_grace_until = now["value"] + 10.0

        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += 1.0
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
    finally:
        client.close()


def test_open_overlay_loss_gain_loss_flicker_hides_promptly(
    qtbot, tmp_path, monkeypatch
):
    """A rapid loss/gain/loss flicker restarts one short grace; it must not
    stretch the hide into seconds."""
    foreground = {"active": True}
    now = {"value": 900.0}
    window, client = _make_open_overlay_for_loss_timing(
        qtbot, tmp_path, monkeypatch, now, foreground
    )
    try:
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += 0.1
        foreground["active"] = True
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += 0.1
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert window.isVisible()

        now["value"] += 0.5  # past the restarted short grace
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
    finally:
        client.close()


def _make_overlay_with_switcher_probes(
    qtbot, tmp_path, monkeypatch, now, foreground, system_ui
):
    """Open-overlay harness with an injectable task-switcher sighting probe."""
    auth = WCLAuth("client", "secret", tmp_path)
    client = WCLClient(auth)
    cache = CharacterCache(tmp_path)
    window = OverlayWindow(
        AppState(),
        client,
        cache,
        tmp_path,
        game_foreground_probe=lambda: foreground["active"],
        system_ui_foreground_probe=lambda: system_ui["active"],
    )
    qtbot.addWidget(window)
    qtbot.addWidget(window._launcher)
    monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: now["value"])
    monkeypatch.setattr(window, "_cursor_over_open_overlay", lambda: False)
    monkeypatch.setattr(window, "isActiveWindow", lambda: False)
    return window, client


def test_task_switcher_flap_keeps_surfaces_hidden_until_game_stable(
    qtbot, tmp_path, monkeypatch
):
    """Regression: Alt+Tab flap game→switcher→game→staging→game stays hidden.

    Live trace (2560x1440, WoW class "waApplication Window"): while Alt+Tab is
    held, foreground flaps roughly every second between game,
    XamlExplorerHostIslandWindow ("Task Switching"), ForegroundStaging, browser
    and NULL-hwnd transients. Every game flap used to show()+raise_() our
    topmost windows ABOVE the DWM-composited switcher. Surfaces must restore
    only after TASK_SWITCHER_SETTLE_S of stable game foreground (badge owns
    the hidden state, never auto-pops the full window).
    """
    assert overlay_mod.TASK_SWITCHER_SETTLE_MS == 800
    foreground = {"active": True}
    system_ui = {"active": False}
    now = {"value": 1000.0}
    window, client = _make_overlay_with_switcher_probes(
        qtbot, tmp_path, monkeypatch, now, foreground, system_ui
    )
    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        # t+0.0: switcher sighted → immediate hide, no 0.4s loss grace.
        system_ui["active"] = True
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._open_overlay_foreground_loss_grace_until == 0.0
        assert window._last_system_ui_sighting_monotonic == pytest.approx(1000.0)
        assert not window._game_foreground

        # t+0.3: flap back to game → suppressed (within settle).
        now["value"] += 0.3
        system_ui["active"] = False
        foreground["active"] = True
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert not window._game_foreground

        # t+0.5: ForegroundStaging sibling → hidden, sighting refreshed.
        now["value"] += 0.2
        system_ui["active"] = True
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._last_system_ui_sighting_monotonic == pytest.approx(1000.5)

        # t+0.7: game again → suppressed (0.2s since last sighting).
        now["value"] += 0.2
        system_ui["active"] = False
        foreground["active"] = True
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()

        # t+0.8: NULL-hwnd transient → treated as system UI, hidden.
        now["value"] += 0.1
        system_ui["active"] = True
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()

        # t+1.0: switcher again, then an immediate game flap → suppressed.
        now["value"] += 0.2
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()
        now["value"] += 0.1
        system_ui["active"] = False
        foreground["active"] = True
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert not window._launcher.isVisible()

        # t+1.9: 0.8s+ after the last sighting → stable, badge restores.
        now["value"] += 0.8
        window._sync_game_foreground_visibility()
        assert window._game_foreground
        assert not window.isVisible()
        assert window._launcher.isVisible()

        # Steady game keeps the badge without re-showing the full window.
        now["value"] += 0.5
        window._sync_game_foreground_visibility()
        assert not window.isVisible()
        assert window._launcher.isVisible()
        assert window._foreground_timer.isActive()
    finally:
        client.close()


def test_task_switcher_sighting_hides_immediately_without_loss_grace(
    qtbot, tmp_path, monkeypatch
):
    """A switcher sighting hides on the first sync (unlike browser loss)."""
    foreground = {"active": True}
    system_ui = {"active": False}
    now = {"value": 2000.0}
    window, client = _make_overlay_with_switcher_probes(
        qtbot, tmp_path, monkeypatch, now, foreground, system_ui
    )
    try:
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)
        window.restore_from_launcher()
        qtbot.waitUntil(window.isVisible, timeout=1000)

        system_ui["active"] = True
        foreground["active"] = False
        window._sync_game_foreground_visibility()

        assert not window.isVisible()
        assert not window._launcher.isVisible()
        assert window._open_overlay_foreground_loss_grace_until == 0.0
    finally:
        client.close()


def test_task_switcher_sighting_hides_visible_badge_until_stable(
    qtbot, tmp_path, monkeypatch
):
    """A collapsed-to-badge state also stays under the switcher."""
    foreground = {"active": False}
    system_ui = {"active": False}
    now = {"value": 3000.0}
    window, client = _make_overlay_with_switcher_probes(
        qtbot, tmp_path, monkeypatch, now, foreground, system_ui
    )
    try:
        foreground["active"] = True
        window._sync_game_foreground_visibility()
        qtbot.waitUntil(window._launcher.isVisible, timeout=1000)

        system_ui["active"] = True
        foreground["active"] = False
        window._sync_game_foreground_visibility()
        assert not window._launcher.isVisible()

        now["value"] += 0.3
        system_ui["active"] = False
        foreground["active"] = True
        window._sync_game_foreground_visibility()
        assert not window._launcher.isVisible()

        now["value"] += overlay_mod.TASK_SWITCHER_SETTLE_S
        window._sync_game_foreground_visibility()
        assert window._launcher.isVisible()
    finally:
        client.close()
