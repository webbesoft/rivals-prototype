from copy import deepcopy
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.template.loader import render_to_string
from django.test import override_settings

from rivals.services.active_player_forecast import (
    active_model_name,
    build_player_forecast,
)
from rivals.services.calibrated_component_forecast import CalibratedComponentForecast
from rivals.services.decision_engine import DecisionEngine
from rivals.services.landing_data_service import LandingDataService
from rivals.services.team_analysis_service import TeamAnalysisService
from rivals.views.decision_views import planner_pitch_weeks
from tests.unit.test_component_validation import historical_frame
from tests.unit.test_decision_engine import api, confirmed, isolated, manager


@override_settings(FPL_PLAYER_MODEL="heuristic-v1")
def test_default_model_needs_no_history_database_and_unknown_model_fails():
    f = historical_frame()
    with patch(
        "rivals.services.active_player_forecast.read_histories",
        side_effect=AssertionError("standard model needs no histories"),
    ):
        model = build_player_forecast(f["players"], f["fixtures"], 10)
    assert model.version == "heuristic-v1"
    with override_settings(FPL_PLAYER_MODEL="typo"):
        with pytest.raises(ImproperlyConfigured, match="FPL_PLAYER_MODEL"):
            active_model_name()


@override_settings(FPL_PLAYER_MODEL="decision-v12-calibrated")
def test_opt_in_matches_revised_model_and_history_changes_invalidate_identity():
    f = historical_frame()
    histories = deepcopy(f["histories"])
    with patch(
        "rivals.services.active_player_forecast.read_histories", return_value=histories
    ):
        model = build_player_forecast(
            f["players"], f["fixtures"], 10, teams=f["teams"], season=f["season"]
        )
        expected = CalibratedComponentForecast(
            f["players"],
            f["fixtures"],
            10,
            teams=f["teams"],
            histories=histories,
            season=f["season"],
        )
        assert model.points(13, 11) == expected.points(13, 11)
        original_points = model.points(13, 11)
        histories[13][0]["minutes"] = 0
        changed = build_player_forecast(
            f["players"], f["fixtures"], 10, teams=f["teams"], season=f["season"]
        )
        assert changed.cache_identity != model.cache_identity
        assert changed.points(13, 11) != original_points
        next_deadline = build_player_forecast(
            f["players"], f["fixtures"], 11, teams=f["teams"], season=f["season"]
        )
        assert next_deadline.cache_identity != changed.cache_identity


@pytest.mark.django_db
def test_opt_in_recalculates_plans_and_consistently_updates_ui_consumers(manager, api):
    histories = {
        pid: [{"minutes": 90, "kickoff_time": "2026-11-01T12:00:00Z"}]
        for pid in range(1, 46)
    }
    with override_settings(FPL_PLAYER_MODEL="heuristic-v1"):
        standard = DecisionEngine(manager, api=api).load()
        inputs = confirmed(standard)
        original = standard.report(inputs)
    with (
        override_settings(FPL_PLAYER_MODEL="decision-v12-calibrated"),
        patch(
            "rivals.services.active_player_forecast.read_histories",
            return_value=histories,
        ) as reads,
    ):
        revised = DecisionEngine(manager, api=api).load()
        updated = revised.report(inputs)
        assert updated["fingerprint"] != original["fingerprint"]
        assert updated["baseline"]["points"] != original["baseline"]["points"]
        assert updated["model"]["experimental"] is True
        preview = revised.preview()
        assert preview["model"]["player_model"] == "decision-v12-calibrated"
        html = render_to_string(
            "partials/planner_pitch.html",
            {"report": preview, "planner_weeks": planner_pitch_weeks(preview)},
        )
        assert "Your gameweek outlook" in html
        assert preview["model"]["label"] not in html
        assert preview["model"]["player_model"] not in html
        landing = LandingDataService()
        landing.fpl_api = api
        best_xi = landing.get_best_xi()
        assert best_xi is not None
        assert best_xi["expected_points"] == pytest.approx(
            revised.best_xi(11)["points"]
        )
        analysis = TeamAnalysisService(api=api)
        assert analysis.refresh_data()
        before = reads.call_count
        for player in api.fetch_bootstrap_static.return_value["elements"][:15]:
            points = analysis.calculate_expected_points(player, weeks=3)
            assert points == pytest.approx(
                sum(
                    revised.projections[player["id"]][week]
                    for week in revised.weeks[:3]
                )
            )
        assert reads.call_count == before + 1


@pytest.mark.parametrize("configured", ["decision-v12-calibrated", "reviewed"])
def test_missing_strengths_use_completed_defence_then_fixture_rating(configured):
    player = dict(id=1, team=1, element_type=4, minutes=900, expected_goals=6)
    teams = [dict(id=i, strength_defence_home=0) for i in (1, 2, 3)]
    fixtures = [
        dict(id=i, event=11, team_h=i, team_a=1, team_a_difficulty=3) for i in (2, 3)
    ]

    def build(games):
        with (
            override_settings(FPL_PLAYER_MODEL=configured),
            patch(
                "rivals.services.active_player_forecast.read_histories", return_value={}
            ),
            patch("rivals.services.reviewed_player_forecast.approved_origin") as origin,
        ):
            origin.return_value.values_list.return_value.first.return_value = None
            return build_player_forecast(
                [player], games, 10, teams=teams, season="2026/27", decision_gameweek=11
            )

    weak, strong = fixtures
    easy = build([dict(weak, team_a_difficulty=2)])
    tough = build([dict(weak, team_a_difficulty=5)])
    assert easy.points(1, 11) > tough.points(1, 11)
    assert easy.cache_identity != tough.cache_identity
    results = [
        dict(
            id=i + 10,
            event=10,
            team_h=i,
            team_a=1,
            team_h_score=1,
            team_a_score=goals,
            finished=True,
            kickoff_time="2026-11-01T12:00:00Z",
        )
        for i, goals in [(2, 5), (3, 0)]
    ]
    porous = build(results + [weak])
    solid = build(results + [strong])
    assert porous.points(1, 11) > solid.points(1, 11)
    assert build(results + fixtures).points(1, 11) == pytest.approx(
        (porous.points(1, 11) + solid.points(1, 11)) * porous.config["double_rotation"]
    )
    assert build([dict(results[0], finished=False), weak]).points(1, 11) == build(
        [weak]
    ).points(1, 11)
    assert teams[1]["strength_defence_home"] == 0


@pytest.mark.django_db
@override_settings(FPL_PLAYER_MODEL="decision-v12-calibrated")
def test_live_minutes_distinguish_a_return_from_rotation_and_keep_new_flag():
    from datetime import timedelta
    from django.utils.timezone import now
    from rivals.models import GameweekForecast
    from rivals.services.forecast_study.engine import VERSION

    players = [
        dict(id=i, team=1, element_type=4, minutes=549, status="a") for i in (1, 2)
    ]
    fixtures = [dict(event=17, team_h=2, team_a=1)]
    rows = [
        dict(round=w, fixture=w, minutes=m, starts=int(m >= 60))
        for w, m in enumerate([90, 90, 90, 90, 0, 71, 90] + [0] * 8 + [28], 1)
    ]
    GameweekForecast.objects.create(
        season="2026/27",
        gameweek=15,
        version=VERSION,
        captured_at=now() - timedelta(days=8),
        deadline=now() - timedelta(days=7),
        inputs={
            "provenance": "worker-pre-deadline",
            "players": [dict(players[0], status="i"), players[1]],
        },
        predictions={},
        selections={},
    )

    def build():
        with patch(
            "rivals.services.active_player_forecast.read_histories",
            return_value={1: rows, 2: rows},
        ):
            return build_player_forecast(
                players, fixtures, 16, season="2026/27", decision_gameweek=17
            )

    model = build()
    assert model.minutes(1)["expected"] == pytest.approx(56.3463, abs=0.001)
    assert model.minutes(2)["expected"] == pytest.approx(8.51559, abs=0.001)
    assert model.histories[1] == rows
    players[0] = dict(players[0], status="d", chance_of_playing_next_round=75)
    assert build().minutes(1)["expected"] == pytest.approx(
        0.75 * model.minutes(1)["expected"]
    )
    with patch(
        "rivals.services.reviewed_player_forecast.injured_players",
        side_effect=lambda season, week: {1} if week == 15 else set(),
    ):
        # The missed GW14 was tactical, so it still counts towards recent minutes.
        assert build().return_model.histories[1] == rows[:14] + rows[15:]
