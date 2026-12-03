from datetime import datetime, timezone
from collections import Counter
from itertools import combinations
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import RequestFactory

from core.views import index
from rivals.services.landing_data_service import LandingDataService


@pytest.fixture
def service():
    with patch("rivals.services.landing_data_service.cache") as mock_cache:
        mock_cache.get.return_value = None
        service = LandingDataService()
        service.fpl_api = Mock()
        with patch(
            "django.utils.timezone.now",
            return_value=datetime(2026, 11, 10, tzinfo=timezone.utc),
        ):
            service.fpl_api.fetch_fixtures_data.return_value = [
                {"event": 11, "team_h": club, "team_a": 100, "team_h_difficulty": 3}
                for club in range(1, 7)
            ]
            yield service


def snapshot():
    # Strong players across positions at club 1 make greedy selection suboptimal.
    players = []
    for position, scores in enumerate(
        ([80, 79], [100, 99, 98, 60, 59, 58], [120, 119, 80, 79, 78], [110, 70, 69]),
        start=1,
    ):
        for offset, score in enumerate(scores):
            player_id = len(players) + 1
            players.append(
                {
                    "id": player_id,
                    "web_name": f"Player {player_id}",
                    "team": 1 if offset == 0 else offset + 1,
                    "element_type": position,
                    "minutes": 900,
                    "total_points": 200 - score,
                    "ep_next": str(score / 10),
                    "form": score / 10 / 1.04,
                    "points_per_game": score / 10 / 1.04,
                    "now_cost": 55 + player_id,
                }
            )
    return {
        "events": [
            {"id": 1, "deadline_time": "2026-08-01T12:00:00Z"},
            {"id": 10, "deadline_time": "2026-11-07T12:00:00Z"},
            {"id": 11, "deadline_time": "2026-11-14T12:00:00Z"},
        ],
        "elements": players,
        "teams": [{"id": i, "short_name": f"T{i}"} for i in range(1, 7)],
    }


def test_best_xi_matches_exhaustive_optimum(service):
    data = snapshot()
    service.fpl_api.fetch_bootstrap_static.return_value = data
    result = service.get_best_xi()
    valid_totals = []
    for xi in combinations(data["elements"], 11):
        positions = Counter(p["element_type"] for p in xi)
        clubs = Counter(p["team"] for p in xi)
        if (
            positions[1] == 1
            and 3 <= positions[2] <= 5
            and 2 <= positions[3] <= 5
            and 1 <= positions[4] <= 3
            and max(clubs.values()) <= 3
        ):
            valid_totals.append(
                sum(float(p["ep_next"]) for p in xi)
                + max(float(p["ep_next"]) for p in xi)
            )
    assert float(result["expected_points"]) == pytest.approx(max(valid_totals))
    selected = [p for row in result["rows"] for p in row["players"]]
    assert len({p["id"] for p in selected}) == 11
    assert max(Counter(p["team"] for p in selected).values()) <= 3
    assert (
        result["cost"]
        == sum(
            p["now_cost"]
            for p in data["elements"]
            if p["id"] in {p["id"] for p in selected}
        )
        / 10
    )


@pytest.mark.parametrize("data", [None, {}, {"elements": [], "teams": []}])
def test_missing_data_does_not_produce_a_partial_xi(service, data):
    service.fpl_api.fetch_bootstrap_static.return_value = data
    assert service.get_best_xi() is None


def test_zero_projections_do_not_show_a_zero_point_xi(service):
    data = snapshot()
    for player in data["elements"]:
        player["form"] = player["points_per_game"] = "0.0"
    service.fpl_api.fetch_bootstrap_static.return_value = data
    assert service.get_best_xi() is None


def test_cached_xi_avoids_api_call(service):
    with patch("rivals.services.landing_data_service.cache") as mock_cache:
        mock_cache.get.return_value = {"expected_points": 12.3}
        assert service.get_best_xi() == {"expected_points": 12.3}
    service.fpl_api.fetch_bootstrap_static.assert_not_called()


@pytest.mark.parametrize("projection", [None, "", "invalid", "NaN", "Infinity"])
def test_invalid_shared_inputs_do_not_fall_back_to_season_points(service, projection):
    data = snapshot()
    for player in data["elements"]:
        player["form"] = player["points_per_game"] = projection
    service.fpl_api.fetch_bootstrap_static.return_value = data
    assert service.get_best_xi() is None


def test_shared_minutes_discount_applies_to_public_xi(service):
    data = snapshot()
    for player in data["elements"]:
        player["minutes"] = 0
    service.fpl_api.fetch_bootstrap_static.return_value = data
    assert service.get_best_xi() is None


def test_landing_renders_xi_and_methodology(service):
    service.fpl_api.fetch_bootstrap_static.return_value = snapshot()
    best_xi = service.get_best_xi()
    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    # Disable context processors so this public template check needs no database.
    html = render_to_string(
        "pages/index.html", {"best_xi": best_xi, "user": request.user}
    )
    assert "Team of the week" in html
    assert "No budget cap" in html
    assert "Next gameweek · RivalSpy expected points" in html
    assert "xPts" in html
    assert "season-to-date" not in html
    for row in best_xi["rows"]:
        for player in row["players"]:
            assert player["name"] in html
    empty_html = render_to_string("pages/index.html", {"user": request.user})
    assert "The best XI will appear" in empty_html


def test_landing_view_passes_xi_to_template():
    with (
        patch("core.views.LandingDataService") as service_class,
        patch("core.views.render") as render,
    ):
        index(RequestFactory().get("/"))
    assert (
        render.call_args.args[2]["best_xi"]
        == service_class.return_value.get_best_xi.return_value
    )


def test_captain_and_transfer_lists_use_public_stats_and_reuse_cached_results():
    from django.core.cache import cache

    service = LandingDataService()
    data = snapshot()
    a, b = data["elements"][:2]
    a.update(selected_by_percent="20", transfers_in_event=50, transfers_out_event=2)
    b.update(selected_by_percent="9", transfers_in_event=1, transfers_out_event=60)
    service.fpl_api = Mock()
    api = service.fpl_api
    api.fetch_elements.return_value = [a, b]
    api.fetch_bootstrap_static.return_value = data
    api.fetch_teams.return_value = data["teams"]
    api.fetch_fixtures_data.return_value = [
        {"event": 11, "team_h": a["team"], "team_a": b["team"]}
    ]
    cache.clear()
    try:
        with patch(
            "django.utils.timezone.now",
            return_value=datetime(2026, 11, 10, tzinfo=timezone.utc),
        ):
            picks = service.get_top_captain_picks(1)
            assert picks[0]["name"] == a["web_name"]
            assert picks[0]["expected_points"] > 0
            trends = service.get_transfer_trends(1)
            assert trends["transfers_in"][0] == {
                "name": a["web_name"],
                "team": "T1",
                "cost": a["now_cost"] / 10,
                "transfers_in_delta": 50,
            }
            assert trends["transfers_out"][0]["name"] == b["web_name"]
            api.fetch_elements.side_effect = AssertionError(
                "Fresh landing lists should be reused"
            )
            assert service.get_top_captain_picks(1) == picks
            assert service.get_transfer_trends(1) == trends
    finally:
        cache.clear()


def test_fixture_highlights_use_only_unplayed_matches_in_the_next_scheduled_week(
    service,
):
    service.fpl_api.fetch_teams.return_value = [
        {"id": 1, "name": "Home FC", "short_name": "HOM"},
        {"id": 2, "name": "Away FC", "short_name": "AWY"},
    ]
    fixture = {
        "event": 18,
        "team_h": 1,
        "team_a": 2,
        "team_h_difficulty": 1,
        "team_a_difficulty": 5,
    }
    ignored = [
        dict(fixture, event=17, started=True),
        dict(fixture, event=None),
        dict(fixture, finished=True),
    ]
    service.fpl_api.fetch_fixtures_data.return_value = ignored
    assert service.get_fixture_difficulty_highlights() == {
        "best_fixtures": [],
        "worst_fixtures": [],
    }
    service.fpl_api.fetch_fixtures_data.return_value = [
        *ignored,
        fixture,
        dict(fixture, event=19),
    ]
    result = service.get_fixture_difficulty_highlights()
    easy = {"team": "Home FC", "opponent": "AWY", "difficulty": 1}
    hard = {"team": "Away FC", "opponent": "HOM", "difficulty": 5}
    assert result == {"best_fixtures": [easy, hard], "worst_fixtures": [hard, easy]}


def test_demo_team_shows_the_last_five_weeks_and_converts_prices(service):
    service.fpl_api.fetch_team_basic_info.return_value = {
        "name": "Demo",
        "player_first_name": "A",
        "player_last_name": "Manager",
        "last_deadline_bank": 0,
        "last_deadline_value": 1013,
        "summary_event_points": 0,
    }
    weeks = [{"event": n} for n in range(1, 8)]
    service.fpl_api.fetch_team_history.return_value = {"current": weeks}
    result = service.get_demo_team_data(42)
    assert result["team_name"] == "Demo" and result["manager_name"] == "A Manager"
    assert (result["value"], result["bank"], result["gameweek_points"]) == (101.3, 0, 0)
    assert result["recent_performance"] == weeks[-5:]
