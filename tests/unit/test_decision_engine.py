from copy import deepcopy
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from time import perf_counter
from unittest.mock import Mock, patch

from django import forms

import pytest
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.test import Client
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from rivals.forms import DecisionInputForm
from rivals.models import (
    DecisionRecord,
    GameweekData,
    MiniLeague,
    MiniLeagueTeam,
    PlannedTransfer,
    Player,
    SquadHistory,
    Team,
    TeamPlanningInput,
    Transfer,
    TransferPlan,
    UserMiniLeague,
)
from rivals.services.decision_engine import DecisionEngine, digest
from rivals.services.decision_review_service import calibration, review_decisions
from rivals.services.fpl_api_service import FplApiService
from rivals.services.player_forecast import PlayerForecast
from rivals.views.decision_views import planner_pitch_weeks

NOW = datetime(2026, 11, 10, 12, tzinfo=dt_timezone.utc)


@pytest.fixture(autouse=True)
def isolated():
    cache.clear()
    with (
        patch("django.utils.timezone.now", return_value=NOW),
        patch("requests.get", side_effect=AssertionError("Unexpected live HTTP")),
    ):
        yield
    cache.clear()


@pytest.fixture
def manager(db):
    team = Team.objects.create(
        fpl_team_id="101", team_name="My XI", current_season="2026/27", bank=10
    )
    user = get_user_model().objects.create_user(
        username="manager",
        email="manager@example.com",
        password="test123456",
        team=team,
    )
    types = [1, 1] + [2] * 5 + [3] * 5 + [4] * 3
    SquadHistory.objects.bulk_create(
        [
            SquadHistory(
                team=team,
                season="2026/27",
                gameweek=10,
                player_fpl_id=pid,
                position=pid,
                element_type=pos,
                multiplier=1 if pid <= 11 else 0,
                player_name=f"Player {pid}",
                player_cost=50,
            )
            for pid, pos in enumerate(types, 1)
        ]
    )
    return user


@pytest.fixture
def api():
    api = Mock(spec=FplApiService)
    events = [
        {"id": 1, "deadline_time": "2026-08-15T12:00:00Z", "finished": True},
        {"id": 10, "deadline_time": "2026-11-07T12:00:00Z", "finished": False},
    ]
    for week in range(11, 17):
        events.append(
            {
                "id": week,
                "deadline_time": (
                    NOW + timedelta(days=4 + (week - 11) * 7)
                ).isoformat(),
                "finished": False,
            }
        )
    types = [1, 1] + [2] * 5 + [3] * 5 + [4] * 3
    players = [
        {
            "id": pid,
            "web_name": f"Player {pid}",
            "element_type": types[pid - 1] if pid <= 15 else 1 + (pid - 16) % 4,
            "team": 1 + (pid - 1) // 3,
            "now_cost": 50 if pid <= 15 else 55,
            "minutes": 900,
            "form": "3.0" if pid <= 15 else "8.0",
            "points_per_game": "3.0" if pid <= 15 else "8.0",
            "status": "a",
            "chance_of_playing_next_round": 100,
            "selected_by_percent": "1.0",
        }
        for pid in range(1, 46)
    ]
    fixtures = [
        {
            "event": week,
            "team_h": home,
            "team_a": home + 1,
            "team_h_difficulty": 3,
            "team_a_difficulty": 3,
            "finished": False,
        }
        for week in range(11, 17)
        for home in range(1, 20, 2)
    ]
    api.fetch_bootstrap_static.return_value = {
        "events": events,
        "elements": players,
        "teams": [{"id": club, "short_name": f"Club {club}"} for club in range(1, 21)],
    }
    api.fetch_fixtures_data.return_value = fixtures
    return api


def confirmed(engine, **changes):
    data = engine.inputs()
    data.update(
        confirmed=True,
        bank=10,
        free_transfers=2,
        horizon=3,
        sales={str(pid): 50 for pid in engine.public_ids},
    )
    data.update(changes)
    return data


def form_data(engine):
    data = {
        "season": "2026/27",
        "gameweek": 11,
        "bank": "1.0",
        "free_transfers": 2,
        "horizon": 3,
        "strategy": "protect",
        "squad_confirmed": "on",
    }
    for index, pid in enumerate(engine.public_ids):
        data[f"owned_{index}"] = pid
        data[f"sell_{index}"] = "5.0"
    return data


@pytest.mark.django_db
def test_fixture_difficulty_uses_club_ratings_and_keeps_blanks_and_doubles(
    manager, api
):
    fixtures = api.fetch_fixtures_data.return_value
    fixtures[:] = [f for f in fixtures if not (f["event"] == 12 and f["team_h"] == 1)]
    fixtures[0].update(team_h_difficulty=2, team_a_difficulty=5)
    fixtures.append({"event": 13, "team_h": 3, "team_a": 1, "team_a_difficulty": 4})
    fixtures.append({"event": None, "team_h": 1, "team_a": 4})
    next(f for f in fixtures if f["event"] == 14 and f["team_h"] == 1).pop(
        "team_h_difficulty"
    )
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, horizon=3))
    schedule = engine.fixture_difficulty_schedule(1)
    assert [week["gameweek"] for week in schedule] == [11, 12, 13, 14, 15]
    assert schedule[0]["matches"] == [
        {"opponent": "Club 2", "venue": "H", "difficulty": 2}
    ]
    assert engine.fixture_difficulty_schedule(4)[0]["matches"] == [
        {"opponent": "Club 1", "venue": "A", "difficulty": 5}
    ]
    assert schedule[1]["matches"] == []
    assert [match["difficulty"] for match in schedule[2]["matches"]] == [3, 4]
    assert schedule[2]["matches"][1]["venue"] == "A"
    assert schedule[3]["matches"][0]["difficulty"] is None
    assert engine.weeks == [11, 12, 13]

    html = render_to_string(
        "partials/decision_fixtures.html",
        {
            "option": {
                "moves": [
                    {
                        "out_name": "Old <player>",
                        "in_name": "New player",
                        "out_fdr_schedule": schedule,
                        "in_fdr_schedule": schedule,
                    }
                ]
            }
        },
    )
    assert "Old &lt;player&gt;" in html
    assert "Blank" in html and "GW15" in html
    assert "decision-fdr--4" in html and "decision-fdr--unknown" in html
    assert 'aria-label="FPL difficulty unavailable"' in html
    assert "Club 3 (A)" in html


@pytest.mark.django_db
def test_all_displayed_transfer_routes_include_five_week_fdr(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine, horizon=3))
    options = report["options"] + [report["best"], report["short_term"]]
    options += [option for slot in report["alternatives"] for option in slot["options"]]
    moves = [move for option in options for move in option["moves"]]
    assert moves
    for move in moves:
        assert len(move["in_fdr_schedule"]) == len(move["out_fdr_schedule"]) == 5
    html = render_to_string("partials/decision_summary.html", {"report": report})
    assert "Fixture difficulty" in html and "GW15" in html
    route_html = render_to_string(
        "partials/decision_route.html", {"report": report, "option": report["best"]}
    )
    assert route_html.index("Fixture difficulty") < route_html.index("<details")


@pytest.mark.django_db
def test_horizon_counts_blanks_and_doubles_instead_of_next_five_matches(manager, api):
    engine = DecisionEngine(manager, api).load()
    api.fetch_fixtures_data.return_value[:] = [
        fixture
        for fixture in api.fetch_fixtures_data.return_value
        if not (fixture["event"] == 11 and fixture["team_h"] == 1)
    ]
    engine.load().prepare(confirmed(engine))
    assert engine.projections[1][11] == 0
    assert engine.projections[1][12] > 0
    double = {
        "event": 12,
        "team_h": 1,
        "team_a": 3,
        "team_h_difficulty": 3,
        "finished": False,
    }
    api.fetch_fixtures_data.return_value.append(double)
    engine.load().prepare(confirmed(engine))
    assert engine.projections[1][12] == pytest.approx(2 * engine.projections[1][13])


@pytest.mark.django_db
def test_planner_pitch_matches_weekly_forecast_and_keeps_all_squad_details(
    manager, api
):
    elements = api.fetch_bootstrap_static.return_value["elements"]
    elements[0].update(
        web_name='<script>alert("name")</script>',
        chance_of_playing_next_round=50,
        news='<img src=x onerror="alert(1)">',
    )
    elements[3]["minutes"] = 10
    api.fetch_fixtures_data.return_value[:] = [
        f
        for f in api.fetch_fixtures_data.return_value
        if not (f["event"] == 11 and f["team_h"] == 1)
    ]
    api.fetch_fixtures_data.return_value.append(
        {
            "event": 12,
            "team_h": 1,
            "team_a": 3,
            "team_h_difficulty": 3,
            "finished": False,
        }
    )
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine))
    weeks = planner_pitch_weeks(report)
    assert len(weeks) == 3
    for week, forecast in zip(weeks, report["baseline"]["lineups"]):
        starters = [p for row in week["rows"] for p in row["players"]]
        squad = starters + week["bench"]
        assert {p["id"] for p in starters} == set(forecast["xi"])
        assert len(squad) == len({p["id"] for p in squad}) == 15
        assert len(week["bench"]) == 4 and week["bench"][0]["element_type"] == 1
        assert all(p["fixture"]["gameweek"] == week["gameweek"] for p in squad)
        assert next(p["id"] for p in starters if p["is_captain"]) == forecast["captain"]
    first_squad = [p for row in weeks[0]["rows"] for p in row["players"]] + weeks[0][
        "bench"
    ]
    blank = next(p for p in first_squad if p["id"] == 1)
    assert blank["fixture"]["opponents"] == [] and blank["fixture"]["points"] == 0
    second_squad = [p for row in weeks[1]["rows"] for p in row["players"]] + weeks[1][
        "bench"
    ]
    assert (
        len(next(p for p in second_squad if p["id"] == 1)["fixture"]["opponents"]) == 2
    )
    html = render_to_string(
        "partials/planner_pitch.html", {"report": report, "planner_weeks": weeks}
    )
    assert html.count('class="planner-week-toggle"') == 3
    assert html.count('class="lineup-player-name"') == 45
    assert "Check news" in html and "Minutes risk" in html and "Blank" in html
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert "&lt;img" in html and "<img src=x" not in html
    assert "Full fixture schedule and player news" in html


@pytest.mark.django_db
def test_best_xi_is_legal_and_bench_is_not_added_to_forecast(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    result = engine.evaluate(engine.ids)
    for line in result["lineups"]:
        xi = line["xi"]
        assert len(xi) == len(set(xi)) == 11
        assert sum(engine.players[pid]["element_type"] == 1 for pid in xi) == 1
        assert sum(engine.players[pid]["element_type"] == 2 for pid in xi) >= 3
        expected = (
            sum(engine.projections[pid][line["gameweek"]] for pid in xi)
            + engine.projections[line["captain"]][line["gameweek"]]
        )
        assert line["points"] == pytest.approx(expected, abs=0.01)


@pytest.mark.django_db
def test_hit_cost_and_zero_free_transfers_are_applied_once(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, free_transfers=0))
    baseline = engine.evaluate(engine.ids)
    plan = engine.candidate([(8, 18), (3, 17)], baseline)
    assert plan["hits"] == 8
    assert plan["net_gain"] == pytest.approx(plan["gross_gain"] - 8, abs=0.11)
    assert plan["bank_after"] == 0
    assert plan["confirmed"]
    assert engine.candidate([], baseline)["hits"] == 0


@pytest.mark.django_db
def test_weekly_points_charge_the_hit_only_at_this_deadline(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(
        confirmed(engine, free_transfers=0), manual=[(8, 18), (3, 17)]
    )
    plan = report["manual"]
    assert [week["hits"] for week in plan["weekly"]] == [8, 0, 0]
    assert plan["immediate"]["points"] == pytest.approx(
        plan["lineups"][0]["points"] - 8, abs=0.05
    )
    assert plan["immediate"]["net_gain"] == pytest.approx(
        plan["lineups"][0]["points"] - report["baseline"]["lineups"][0]["points"] - 8,
        abs=0.05,
    )
    assert plan["weekly"][-1]["cumulative_gain"] == pytest.approx(
        plan["net_gain"], abs=0.1
    )
    assert plan["net_points"] == pytest.approx(plan["points"] - 8, abs=0.1)
    assert all(week["net_gain"] == 0 for week in report["baseline"]["weekly"])


@pytest.mark.django_db
def test_unknown_hit_cost_is_not_presented_as_an_immediate_net_gain(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, free_transfers=None))
    baseline = engine.evaluate(engine.ids)
    plan = engine.candidate([(3, 17)], baseline)
    assert plan["immediate"]["points"] is None
    assert plan["immediate"]["net_gain"] is None and plan["net_points"] is None
    weekly = engine.weekly_comparison(plan, baseline)
    assert weekly[0]["net_gain"] is None
    assert all(week["cumulative_gain"] is None for week in weekly)
    hold = engine.candidate([], baseline)
    assert hold["immediate"]["net_gain"] == 0 and hold["hits"] == 0


@pytest.mark.django_db
def test_shortlist_includes_a_one_week_option_outside_the_full_window_leaders(
    manager, api
):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    for pid, player in engine.players.items():
        value = 8.0 if pid > 15 and player["element_type"] == 2 else 3.0
        engine.projections[pid] = dict.fromkeys(engine.weeks, value)
    engine.projections[17] = dict(zip(engine.weeks, [20.0, 0.0, 0.0]))
    engine.players[17]["now_cost"] = 60
    choices = engine.options(engine.evaluate(engine.ids))
    assert any(choice["key"] == "3:17" for choice in choices)


def forecast_routes(engine, projections, moves):
    """Supply contrasting player forecasts while retaining real XI/captain scoring."""
    prepare = engine.prepare

    def with_forecasts(inputs):
        prepare(inputs)
        for pid in engine.projections:
            values = projections.get(pid, [3.0] * len(engine.weeks))
            engine.projections[pid] = dict(zip(engine.weeks, values))

    engine.prepare = with_forecasts
    engine.options = lambda baseline: [
        engine.candidate(move, baseline) for move in moves
    ]


@pytest.mark.django_db
def test_rolling_before_a_fixture_swing_beats_buying_early(manager, api):
    engine = DecisionEngine(manager, api).load()
    forecast_routes(
        engine,
        {17: [1, 12, 12], 21: [10, 1, 1]},
        [[(3, 17)], [(3, 21)]],
    )
    report = engine.report(confirmed(engine, free_transfers=0))
    best = report["best"]
    assert best["key"] == "3:17@12"
    assert best["immediate"]["net_gain"] == 0
    assert best["net_gain"] == pytest.approx(report["transfer_timing"]["now_gain"] + 4)
    assert best["net_gain"] == report["transfer_timing"]["later_gain"]
    assert best["free_next"] == 1 and best["hits"] == 0
    assert best["lineups"][0] == report["baseline"]["lineups"][0]
    assert 17 in best["lineups"][1]["xi"]
    assert report["short_term"]["key"] == "3:21"
    assert report["short_term"]["immediate"]["net_gain"] > 0
    html = render_to_string("partials/decision_summary.html", {"report": report})
    assert "Roll now · Buy for GW12" in html
    assert "Best for GW11" in html and "GW11–13" in html

    from rivals.views.decision_views import outlook_context, report_context

    report_context(report, manager)
    client = Client()
    client.force_login(manager)
    with patch.object(DecisionEngine, "report", return_value=report):
        response = client.post(
            reverse("rivals:decisions.save"), {"choice": best["save_token"]}
        )
    assert response.status_code == 302
    engine.saved = TeamPlanningInput.objects.get(user=manager, gameweek=11)
    outlook = outlook_context(engine, report)
    assert outlook["outlook_route"]["key"] == best["key"]
    for index, week in enumerate(outlook["route_weeks"]):
        squad = {p["id"] for row in week["rows"] for p in row["players"]} | {
            p["id"] for p in week["bench"]
        }
        assert len(squad) == 15
        assert (3 in squad, 17 in squad) == (index == 0, index > 0)


@pytest.mark.django_db
def test_free_transfer_now_can_beat_rolling_for_a_pair(manager, api):
    engine = DecisionEngine(manager, api).load()
    forecast_routes(engine, {17: [5, 8, 8], 18: [3, 9, 9]}, [[(3, 17), (8, 18)]])
    report = engine.report(confirmed(engine, free_transfers=1))
    best = report["best"]
    assert best["deferred_week"] is None
    assert [(m["in"], m["gameweek"]) for m in best["moves"]] == [(17, 11), (18, 12)]
    assert best["hits"] == 0 and best["immediate"]["net_gain"] > 0
    assert best["net_gain"] > report["transfer_timing"]["later_gain"]
    assert 17 in best["lineups"][0]["xi"] and 18 not in best["lineups"][0]["xi"]

    from rivals.views.decision_views import report_context

    report_context(report, manager)
    html = render_to_string(
        "partials/planner_recommendation.html", {"report": report, "option": best}
    )
    assert "GW11 · Player 3" in html and "GW12 · Player 8" in html
    client = Client()
    client.force_login(manager)
    with patch.object(DecisionEngine, "report", return_value=report):
        response = client.post(
            reverse("rivals:decisions.save"), {"choice": best["save_token"]}
        )
    assert response.status_code == 302
    rows = DecisionRecord.objects.get(user=manager).snapshot["window"]["rows"]
    assert [[m["in"] for m in row["moves"]] for row in rows] == [[17], [18], []]
    assert [row["free_next"] for row in rows] == [1, 1, 2]
    assert [row["bank"] for row in rows] == [0.5, 0.0, 0.0]
    assert 8 in rows[0]["ids"] and 18 in rows[1]["ids"]


@pytest.mark.django_db
def test_deferred_pair_costs_one_hit_only_in_its_purchase_week(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, free_transfers=0))
    base = engine.evaluate(engine.ids)
    moves = [(3, 17), (8, 18)]
    now = engine.candidate(moves, base)
    later = engine.candidate(moves, base, transfer_week=12)
    last = engine.candidate(moves, base, transfer_week=13)
    assert (now["hits"], later["hits"], last["hits"]) == (8, 4, 0)
    assert [w["hits"] for w in engine.weekly_comparison(later, base)] == [0, 4, 0]
    assert later["immediate"]["net_gain"] == 0
    assert engine.candidate(moves, base, transfer_week=14) is None
    engine.inputs_used["free_transfers"] = 5
    at_cap = engine.candidate(moves, base, transfer_week=13)
    assert at_cap["free_next"] == 5
    assert at_cap["free_after_window"] == 3

    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="scheduled-pair",
        snapshot={"chosen": later, "report": {"baseline": base, "weeks": engine.weeks}},
    )
    events = api.fetch_bootstrap_static.return_value["events"]
    next(e for e in events if e["id"] == 11).update(finished=True, data_checked=True)
    api.fetch_gameweek_live.return_value = {
        "elements": [
            {"id": pid, "stats": {"total_points": 2}} for pid in engine.players
        ]
    }
    review_decisions(api)
    record.refresh_from_db()
    assert record.outcomes["net_gain"] == 0
    next(e for e in events if e["id"] == 12).update(finished=True, data_checked=True)
    review_decisions(api)
    record.refresh_from_db()
    assert record.outcomes["net_gain"] == -4


@pytest.mark.django_db
def test_hold_can_beat_a_one_week_punt_and_punt_can_be_saved(manager, api):
    engine = DecisionEngine(manager, api).load()
    forecast_routes(engine, {3: [8, 8, 8], 17: [12, 0, 0]}, [[(3, 17)]])
    report = engine.report(confirmed(engine))
    assert report["best"]["key"] == "hold"
    assert report["short_term"]["key"] == "3:17"
    assert report["short_term"]["immediate"]["net_gain"] > 0
    assert report["short_term"]["net_gain"] < 0
    assert report["short_term_is_separate"]
    from rivals.views.decision_views import report_context

    report_context(report, manager)
    client = Client()
    client.force_login(manager)
    with patch.object(DecisionEngine, "report", return_value=report):
        response = client.post(
            reverse("rivals:decisions.save"),
            {"choice": report["short_term"]["save_token"]},
        )
    assert response.status_code == 302
    assert DecisionRecord.objects.get(user=manager).snapshot["chosen"]["key"] == "3:17"


@pytest.mark.django_db
def test_outlooks_separate_a_fixture_dip_from_weak_form_and_availability(manager, api):
    for fixture in api.fetch_fixtures_data.return_value:
        if fixture["team_h"] == 1:
            fixture["team_h_difficulty"] = 5 if fixture["event"] == 11 else 2
    engine = DecisionEngine(manager, api).load()
    engine.players[1].update(form="6", points_per_game="6")
    engine.players[8].update(form="1", points_per_game="5")
    engine.players[9].update(status="i", chance_of_playing_next_round=0)
    engine.prepare(confirmed(engine))
    outlooks = {item["id"]: item for item in engine.player_outlooks()}
    assert outlooks[1]["fixtures_improve"] and not outlooks[1]["weak_form"]
    assert outlooks[8]["weak_form"] and not outlooks[8]["fixtures_improve"]
    assert "FPL form 1.0 versus 5.0" in outlooks[8]["detail"]
    assert outlooks[9]["availability_risk"]
    assert "no recovery date is assumed" in outlooks[9]["detail"]


@pytest.mark.django_db
def test_points_window_ends_at_gw38_and_has_no_invented_later_outlook(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.context.update(decision_gameweek=38, scoring_gameweek=37)
    report = engine.report(confirmed(engine, horizon=6))
    assert report["weeks"] == [38]
    assert report["horizon"] == 1 and report["end_gameweek"] == 38
    assert len(report["best"]["weekly"]) == 1
    assert not any(player["fixtures_improve"] for player in report["player_outlooks"])
    assert engine.fixture_difficulty_schedule(1) == [{"gameweek": 38, "matches": []}]


@pytest.mark.django_db
def test_defaults_produce_usable_options_without_private_input(manager, api):
    report = DecisionEngine(manager, api).report()
    assert report["inputs"]["free_transfers"] == 1
    assert report["inputs"]["bank"] == 10
    assert len(report["inputs"]["sales"]) == 15
    assert report["best"]["moves"]
    assert all(option["hits"] is not None for option in report["options"])
    assert report["baseline"]["net_gain"] == 0


@pytest.mark.django_db
def test_actual_selling_price_is_used_instead_of_market_price(manager, api):
    engine = DecisionEngine(manager, api).load()
    data = confirmed(engine, bank=0)
    data["sales"]["8"] = 40
    engine.prepare(data)
    assert engine.candidate([(8, 18)], engine.evaluate(engine.ids)) is None
    data["bank"] = 15
    engine.prepare(data)
    assert engine.candidate([(8, 18)], engine.evaluate(engine.ids))["bank_after"] == 0


@pytest.mark.django_db
def test_funding_pair_can_be_affordable_when_single_upgrade_is_not(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.players[17]["now_cost"] = 40
    engine.players[18]["now_cost"] = 60
    engine.prepare(confirmed(engine, bank=0))
    baseline = engine.evaluate(engine.ids)
    assert engine.candidate([(8, 18)], baseline) is None
    route = engine.candidate([(3, 17), (8, 18)], baseline)
    assert route and route["bank_after"] == 0


@pytest.mark.django_db
def test_simultaneous_transfers_validate_final_club_counts(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.players[18]["team"] = 1
    engine.prepare(confirmed(engine))
    base = engine.evaluate(engine.ids)
    assert engine.candidate([(8, 18)], base) is None
    assert engine.candidate([(3, 17), (8, 18)], base)
    assert engine.candidate([(8, 18), (9, 18)], base) is None
    assert engine.candidate([(8, 17)], base) is None
    assert engine.candidate([(8, 9)], base) is None


@pytest.mark.django_db
def test_unavailable_and_zero_minutes_players_are_not_upgrades(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.players[18]["status"] = "i"
    engine.players[22]["minutes"] = 0
    report = engine.report(confirmed(engine))
    assert engine.projections[18][11] == engine.projections[22][11] == 0
    assert all(
        move["in"] not in (18, 22)
        for choice in report["options"]
        for move in choice["moves"]
    )


@pytest.mark.django_db
def test_roll_preserves_free_transfer_flexibility_and_cap(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, free_transfers=5))
    base = engine.evaluate(engine.ids)
    assert engine.candidate([], base)["free_next"] == 5
    assert engine.candidate([(8, 18), (3, 17)], base)["free_next"] == 4


@pytest.mark.django_db
def test_estimated_squad_does_not_block_a_positive_transfer_route(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine, confirmed=False))
    assert report["best"]["moves"]
    assert report["best"]["net_gain"] > 0


@pytest.mark.django_db
def test_manual_route_is_compared_with_hold_and_maximum_two_moves(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine, manual=[[8, 18], [3, 17]]))
    assert report["manual"]["key"] == "3:17,8:18"
    assert any(option["key"] == report["manual"]["key"] for option in report["options"])
    with pytest.raises(ValueError, match="at most two"):
        engine.report(confirmed(engine, manual=[[8, 18], [3, 17], [13, 19]]))


@pytest.mark.django_db
def test_protect_and_chase_change_risk_weight_without_rewarding_low_ownership(
    manager, api
):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, strategy="protect"))
    base = engine.evaluate(engine.ids)
    protect = engine.candidate([(8, 18)], base)
    engine.inputs_used["strategy"] = "chase"
    chase = engine.candidate([(8, 18)], base)
    assert chase["objective"] > protect["objective"]
    before = chase["net_gain"]
    engine.players[18]["selected_by_percent"] = "99.0"
    assert engine.candidate([(8, 18)], base)["net_gain"] == before


@pytest.mark.django_db
def test_rival_scenarios_require_subscription_and_use_current_season_squad(
    manager, api
):
    league = MiniLeague.objects.create(
        fpl_league_id="88", name="Target league", last_synced_at=NOW
    )
    UserMiniLeague.objects.create(user=manager, mini_league=league)
    rival = Team.objects.create(fpl_team_id="102", team_name="Rival")
    MiniLeagueTeam.objects.create(
        team=manager.team,
        mini_league=league,
        season="2026/27",
        current_rank=2,
        total_points=500,
    )
    MiniLeagueTeam.objects.create(
        team=rival,
        mini_league=league,
        season="2026/27",
        current_rank=1,
        total_points=520,
    )
    rows = list(manager.team.squad_histories.all())
    for row in rows:
        row.pk = None
        row.team = rival
        if row.player_fpl_id == 8:
            row.player_fpl_id = 18
    SquadHistory.objects.bulk_create(rows)
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine, league_id=league.pk, rival_id=rival.pk))
    assert report["rival"]["gap"] == 20 and report["rival"]["shared"] == 14
    assert report["rival"]["rival"] == "Rival"
    other_league = MiniLeague.objects.create(fpl_league_id="89", name="Private league")
    assert engine.report(confirmed(engine, league_id=other_league.pk))["rival"] is None


@pytest.mark.django_db
def test_editable_financial_estimates_carry_forward_but_stay_private(manager, api):
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=10,
        free_transfers=5,
        bank="20.0",
        squad_confirmed=True,
        squad_ids=list(range(1, 16)),
        selling_prices={"8": 50},
        strategy="chase",
        horizon=6,
    )
    engine = DecisionEngine(manager, api).load()
    data = engine.inputs()
    assert (
        data["free_transfers"] == 5
        and data["bank"] == 200
        and len(data["sales"]) == 15
        and data["confirmed"]
    )
    assert data["horizon"] == 6 and data["strategy"] == "chase"
    other = get_user_model().objects.create_user(
        username="other",
        email="other@example.com",
        password="test123456",
        team=manager.team,
    )
    assert DecisionEngine(other, api).load().inputs()["strategy"] == "protect"


@pytest.mark.django_db
def test_form_rejects_wrong_squad_prices_deadline_and_foreign_league(manager, api):
    engine = DecisionEngine(manager, api).load()
    data = form_data(engine)
    assert DecisionInputForm(data, engine=engine).is_valid()
    invalid = {**data, "owned_1": data["owned_0"], "sell_0": "9.0", "gameweek": 10}
    assert not DecisionInputForm(invalid, engine=engine).is_valid()
    league = MiniLeague.objects.create(fpl_league_id="99", name="Other")
    assert not DecisionInputForm(
        {**data, "target_league": league.pk}, engine=engine
    ).is_valid()


@pytest.mark.django_db
def test_workspace_renders_and_saves_confirmed_inputs_without_executing_transfers(
    manager, api
):
    client = Client()
    client.force_login(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        get = client.get(reverse("rivals:decisions.workspace"))
        assert get.status_code == 200 and "Compare transfers" in get.content.decode()
        engine = DecisionEngine(manager, api).load()
        response = client.post(reverse("rivals:decisions.workspace"), form_data(engine))
    assert response.status_code == 200
    assert "Estimated bank after moves" in response.content.decode()
    saved = TeamPlanningInput.objects.get(user=manager)
    assert saved.squad_confirmed and saved.bank is None and saved.free_transfers == 2
    assert saved.free_transfers_recorded_at == NOW
    assert saved.selling_prices == {}  # Unchanged estimates are not manual overrides.
    assert not DecisionRecord.objects.exists()


@pytest.mark.django_db
def test_journal_visual_review_shows_signed_gains_pending_weeks_and_escaped_moves(
    manager,
):
    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="visual-review",
        status="acted",
        snapshot={
            "report": {
                "weeks": [11, 12, 13, 14],
                "horizon": 4,
                "baseline": {"points": 100},
            },
            "chosen": {
                "moves": [
                    {
                        "out_name": "<script>bad</script>",
                        "in_name": "New player",
                        "buy_price": 5.5,
                        "selling_price": 5,
                    }
                ],
                "points": 108,
                "net_gain": 4,
                "gain_low": -1,
                "gain_high": 9,
                "hits": 4,
            },
        },
        outcomes={
            "weeks": {
                "11": {"plan": 36, "hold": 30},
                "12": {"plan": 27, "hold": 30},
                "13": {"plan": 0, "hold": 0},
            },
            "net_gain": -1,
            "complete": False,
        },
    )
    client = Client()
    client.force_login(manager)
    response = client.get(reverse("rivals:decisions.journal"))
    assert response.status_code == 200
    entry = response.context["decisions"][0]
    assert entry.pk == record.pk and entry.reviewed_count == 3
    assert [w["gain"] for w in entry.review_weeks] == [6, -3, 0, None]
    assert [w["bar_width"] for w in entry.review_weeks] == [50, 25, 0, 0]
    assert response.context["journal_stats"] == {
        "total": 1,
        "followed": 1,
        "complete": 0,
    }
    html = response.content.decode()
    assert "3 of 4 gameweeks reviewed" in html and "In progress" in html
    assert "Plan 0 · Hold 0" in html and "Awaiting final scores" in html
    assert "is-negative" in html and "is-zero" in html
    assert "&lt;script&gt;" in html and "<script>bad</script>" not in html


@pytest.mark.django_db
def test_journal_handles_empty_and_unconfirmed_costs_without_showing_zero(manager):
    client = Client()
    client.force_login(manager)
    assert (
        "No saved plans yet"
        in client.get(reverse("rivals:decisions.journal")).content.decode()
    )
    DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="unconfirmed-review",
        snapshot={
            "report": {"weeks": [11], "horizon": 1},
            "chosen": {"moves": [], "net_gain": None, "hits": None},
        },
        outcomes={
            "weeks": {"11": {"hold": 0, "plan": 0}},
            "net_gain": None,
            "complete": True,
        },
    )
    response = client.get(reverse("rivals:decisions.journal"))
    assert response.status_code == 200
    html = response.content.decode()
    assert "Keep your squad" in html and "Cost unconfirmed" in html
    assert "Full window reviewed" in html
    assert response.context["journal_stats"]["complete"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize("updated_at", [None, NOW.isoformat(), NOW])
def test_save_gw12_with_rival_timestamp_keeps_gw11_and_displays_both(
    manager, updated_at
):
    previous = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="previous-gameweek",
    )
    option = {"key": "hold", "moves": []}
    report = {
        "fingerprint": "current-gameweek",
        "season": "2026/27",
        "gameweek": 12,
        "weeks": [12],
        "horizon": 1,
        "options": [option],
        "short_term": option,
        "rival": {"updated_at": updated_at},
    }
    token = signing.dumps(
        {
            "user": manager.pk,
            "team": manager.team_id,
            "fingerprint": report["fingerprint"],
            "option": option["key"],
        },
        salt="decision",
    )
    client = Client()
    client.force_login(manager)
    with patch.object(DecisionEngine, "report", return_value=report):
        response = client.post(
            reverse("rivals:decisions.save"), {"choice": token}, follow=True
        )
        client.post(reverse("rivals:decisions.save"), {"choice": token})
    assert response.redirect_chain == [(reverse("rivals:decisions"), 302)]
    assert DecisionRecord.objects.filter(user=manager).count() == 2
    current = DecisionRecord.objects.get(user=manager, gameweek=12)
    saved_timestamp = current.snapshot["report"]["rival"]["updated_at"]
    assert (parse_datetime(saved_timestamp) if saved_timestamp else None) == (
        NOW if updated_at else None
    )
    assert current.snapshot["chosen"] == option
    assert (
        TeamPlanningInput.objects.get(user=manager, gameweek=12).active_decision
        == current
    )
    journal = client.get(reverse("rivals:decisions.journal"))
    assert list(journal.context["decisions"]) == [current, previous]
    assert "GW12" in journal.content.decode()
    assert "GW11" in journal.content.decode()
    assert "Plan saved and active." in response.content.decode()
    assert report["rival"]["updated_at"] == updated_at


@pytest.mark.django_db
def test_journal_signed_choices_are_private_idempotent_and_reviewable(manager, api):
    client = Client()
    client.force_login(manager)
    engine = DecisionEngine(manager, api).load()
    inputs = confirmed(engine)
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        free_transfers=2,
        bank="1.0",
        squad_confirmed=True,
        squad_ids=inputs["ids"],
        selling_prices=inputs["sales"],
        horizon=3,
    )
    engine.load()
    report = engine.report()
    option = next(option for option in report["options"] if option["moves"])
    token = signing.dumps(
        {
            "user": manager.pk,
            "team": manager.team_id,
            "fingerprint": report["fingerprint"],
            "option": option["key"],
        },
        salt="decision",
    )
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        assert (
            client.post(reverse("rivals:decisions.save"), {"choice": token}).status_code
            == 302
        )
        client.post(reverse("rivals:decisions.save"), {"choice": token})
    assert DecisionRecord.objects.count() == 1
    record = DecisionRecord.objects.get()
    assert record.snapshot["chosen"]["key"] == option["key"]
    assert client.get(reverse("rivals:decisions.journal")).status_code == 200
    other = get_user_model().objects.create_user(
        username="other",
        email="other@example.com",
        password="test123456",
        team=manager.team,
    )
    client.force_login(other)
    assert (
        client.post(
            reverse("rivals:decisions.status", args=[record.pk]), {"status": "acted"}
        ).status_code
        == 404
    )
    client.post(reverse("rivals:decisions.save"), {"choice": token})
    assert DecisionRecord.objects.count() == 1
    assert not client.get(reverse("rivals:decisions.journal")).context["decisions"]


@pytest.mark.django_db
def test_review_uses_frozen_lineups_and_only_final_scores(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine, manual=[[8, 18]]))
    chosen = report["manual"]
    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="frozen",
        snapshot={"report": report, "chosen": chosen},
    )
    for event in api.fetch_bootstrap_static.return_value["events"]:
        if event["id"] in report["weeks"]:
            event.update(finished=True, data_checked=True)
    api.fetch_gameweek_live.return_value = {
        "elements": [
            {"id": pid, "stats": {"total_points": pid % 7}} for pid in engine.players
        ]
    }
    assert review_decisions(api) == 1
    record.refresh_from_db()
    assert record.outcomes["complete"] and record.outcomes["completed"] == 3
    expected = 0
    for base, selected in zip(report["baseline"]["lineups"], chosen["lineups"]):
        expected += sum(pid % 7 for pid in selected["xi"]) + selected["captain"] % 7
        expected -= sum(pid % 7 for pid in base["xi"]) + base["captain"] % 7
    assert record.outcomes["net_gain"] == expected - chosen["hits"]
    assert calibration([record])["completed_plans"] == 1
    api.fetch_gameweek_live.reset_mock()
    review_decisions(api)
    api.fetch_gameweek_live.assert_not_called()


@pytest.mark.django_db
def test_review_does_not_query_another_season_or_make_up_missing_scores(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine))
    old = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2025/26",
        gameweek=11,
        fingerprint="old",
        snapshot={"report": report, "chosen": report["baseline"]},
    )
    review_decisions(api)
    api.fetch_gameweek_live.assert_not_called()
    old.refresh_from_db()
    assert old.outcomes == {}


@pytest.mark.django_db
def test_cache_is_input_sensitive_and_reports_correct_fixture_window(manager, api):
    engine = DecisionEngine(manager, api).load()
    first = engine.report(confirmed(engine))
    changed = engine.report(confirmed(engine, free_transfers=0))
    assert first["fingerprint"] != changed["fingerprint"]
    assert first["weeks"] == [11, 12, 13]
    assert first["baseline"]["net_gain"] == 0


@pytest.mark.django_db
def test_price_warnings_refresh_reports_without_changing_rankings(manager, api):
    engine = DecisionEngine(manager, api).load()
    data = confirmed(engine)
    first = engine.report(data)
    outgoing = first["best"]["moves"][0]["out"]
    incoming = first["best"]["moves"][0]["in"]
    for player in api.fetch_bootstrap_static.return_value["elements"]:
        if player["id"] == outgoing:
            player["price_change_percent"] = "-101"
        elif player["id"] == incoming:
            player["price_change_projections"] = [
                {"offset": 0, "projected_percent": "105", "likelihood": 5}
            ]
    updated = DecisionEngine(manager, api).load().report(data)
    assert first["fingerprint"] != updated["fingerprint"]
    assert first["best"]["key"] == updated["best"]["key"]
    assert first["best"]["points"] == updated["best"]["points"]
    assert updated["price_warnings"][0]["id"] == outgoing
    assert any("more expensive" in note for note in updated["best"]["price_notes"])
    forecast = next(p for p in updated["players"] if p["id"] == outgoing)
    assert forecast["price_warning"]["direction"] == "fall"
    html = render_to_string("partials/decision_summary.html", {"report": updated})
    assert "Price watch" in html and "Price timing" in html
    assert "Near price fall" in html
    route = render_to_string(
        "partials/decision_route.html", {"report": updated, "option": updated["best"]}
    )
    assert "more expensive" in route
    for template in ("emails/deadline_digest.html", "emails/deadline_digest.txt"):
        email = render_to_string(template, {"report": updated})
        assert "Near price fall" in email
        assert "more expensive" in email
    from rivals.services.ai_briefing_service import evidence_for

    evidence = evidence_for(updated)
    assert "Price timing" in evidence[0]["detail"]
    assert any(card["id"] == "prices" for card in evidence)


@pytest.mark.django_db
def test_dashboard_and_planner_shells_do_not_wait_for_fpl(manager):
    client = Client()
    client.force_login(manager)
    assert client.get(reverse("rivals:dashboard")).status_code == 200
    response = client.get(reverse("rivals:decisions"))
    assert (
        response.status_code == 200
        and "decision-workspace" in response.content.decode()
    )


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["rivals:decisions", "rivals:decisions.preview"])
def test_preview_renders_squad_without_running_transfer_search(manager, api, route):
    client = Client()
    client.force_login(manager)
    with (
        patch("rivals.services.decision_engine.FplApiService", return_value=api),
        patch.object(
            DecisionEngine,
            "options",
            side_effect=AssertionError("Preview must not search transfers"),
        ),
    ):
        response = client.get(reverse(route))
    html = response.content.decode()
    if route == "rivals:decisions":
        assert "Plan ahead" in html and "Transfer and chip planner" not in html
        assert (
            f'hx-get="{reverse("rivals:decisions.workspace")}" hx-trigger="load"'
            in html
        )
        assert "decision-results" not in html
    else:
        assert "Your gameweek outlook" in html and 'name="out_1"' in html
        assert 'name="starters"' in html and 'name="captain"' in html
        assert "?results=1" not in html and "Open planner controls" not in html
    assert "planner;dur=" in response["Server-Timing"]


@pytest.mark.django_db
def test_preview_forecast_matches_full_report(manager, api):
    engine = DecisionEngine(manager, api).load()
    with patch.object(
        PlayerForecast, "project", autospec=True, side_effect=PlayerForecast.project
    ) as project:
        preview = engine.preview()
        report = DecisionEngine(manager, api).report()
        assert project.call_count == 1
        api.fetch_bootstrap_static.return_value["elements"][0]["status"] = "i"
        refreshed = DecisionEngine(manager, api).load().preview()
        assert project.call_count == 2
        assert refreshed["players"] != preview["players"]
    assert preview["baseline"]["lineups"] == report["baseline"]["lineups"]
    assert preview["players"] == report["players"]


@pytest.mark.django_db
def test_comparison_fragment_does_not_duplicate_editor_and_can_be_compressed(
    manager, api
):
    import gzip

    client = Client()
    client.force_login(manager)
    with (
        patch("rivals.services.decision_engine.FplApiService", return_value=api),
        patch(
            "rivals.views.decision_views.DecisionInputForm",
            side_effect=AssertionError("Result update should not duplicate the editor"),
        ),
    ):
        response = client.get(
            reverse("rivals:decisions.workspace"),
            {"results": "1"},
            HTTP_ACCEPT_ENCODING="gzip",
        )
    assert response["Content-Encoding"] == "gzip"
    html = gzip.decompress(response.content).decode()
    assert "Transfer versus hold" in html and "?editor=1" not in html
    assert "<select" not in html and "planner-pitch-heading" not in html
    assert len(response.content) < len(html.encode()) / 2


@pytest.mark.django_db
def test_planner_controls_and_pitch_have_a_full_page_fallback(manager, api):
    client = Client()
    client.force_login(manager)
    with (
        patch("rivals.services.decision_engine.FplApiService", return_value=api),
        patch.object(
            DecisionEngine,
            "report",
            side_effect=AssertionError("Page ran transfer search"),
        ),
    ):
        response = client.get(reverse("rivals:decisions"), {"lineup": "1"})
    html = response.content.decode()
    assert response.status_code == 200 and "<!DOCTYPE html>" in html
    assert "css/matchday.css" in html and 'name="owned_14"' in html
    assert "Plan ahead" in html and "Your gameweek outlook" in html
    assert 'hx-trigger="click once"' not in html and "?editor=1" not in html


@pytest.mark.django_db
def test_editor_load_does_not_recompute_transfer_report(manager, api):
    client = Client()
    client.force_login(manager)
    with (
        patch("rivals.services.decision_engine.FplApiService", return_value=api),
        patch.object(
            DecisionEngine,
            "report",
            side_effect=AssertionError("Editor must not search transfers"),
        ),
    ):
        response = client.get(
            reverse("rivals:decisions.workspace"),
            {"editor": "1"},
            HTTP_HX_REQUEST="true",
        )
    html = response.content.decode()
    assert "Compare transfers" in html and 'name="owned_14"' in html
    assert "Transfer versus hold" not in html
    assert "<!DOCTYPE html>" not in html


@pytest.mark.django_db
def test_rival_selector_is_bounded_searchable_and_keeps_selected_rival(manager, api):
    from rivals.services.planner_rival_choices import rival_choices

    league = MiniLeague.objects.create(fpl_league_id="999", name="Large league")
    UserMiniLeague.objects.create(user=manager, mini_league=league)
    teams = Team.objects.bulk_create(
        [
            Team(
                fpl_team_id=str(1000 + n),
                team_name=f"Rival {n}",
                manager_name="Manager",
            )
            for n in range(75)
        ]
    )
    MiniLeagueTeam.objects.bulk_create(
        [
            MiniLeagueTeam(
                mini_league=league,
                team=team,
                season="2026/27",
                current_rank=n // 2 + 1,
                total_points=100,
            )
            for n, team in enumerate(teams)
        ]
    )
    # Other memberships must not affect ranks, consume the limit or duplicate
    # options. Equal ranks in the chosen league must still sort by team PK.
    for season, fpl_id in (("2025/26", "998"), ("2026/27", "997")):
        other_league = MiniLeague.objects.create(fpl_league_id=fpl_id, name="Other")
        MiniLeagueTeam.objects.bulk_create(
            [
                MiniLeagueTeam(
                    mini_league=other_league,
                    team=team,
                    season=season,
                    current_rank=len(teams) - n,
                    total_points=100,
                )
                for n, team in enumerate(teams)
            ]
        )
    previous_team = Team.objects.create(fpl_team_id="2000", team_name="Previous season")
    MiniLeagueTeam.objects.create(
        mini_league=league,
        team=previous_team,
        season="2025/26",
        current_rank=1,
        total_points=100,
    )
    engine = DecisionEngine(manager, api).load()
    data = {
        **form_data(engine),
        "target_league": league.pk,
        "target_rival": teams[-1].pk,
    }
    form = DecisionInputForm(data, engine=engine)
    assert form.is_valid(), form.errors
    rival_field = form.fields["target_rival"]
    assert isinstance(rival_field, forms.ModelChoiceField)
    assert isinstance(rival_field.widget, forms.Select)
    choices = list(rival_field.widget.choices)
    assert len(choices) == 52  # 50 matches, selected rival and automatic leader.
    assert choices == [
        ("", "Auto: league leader"),
        (teams[-1].pk, teams[-1].team_name),
        *((team.pk, team.team_name) for team in teams[:50]),
    ]
    assert (teams[-1].pk, teams[-1].team_name) in choices
    queryset = rival_field.queryset
    assert rival_choices(queryset, search="Rival 74") == [
        ("", "Auto: league leader"),
        (teams[-1].pk, "Rival 74"),
    ]
    client = Client()
    client.force_login(manager)
    with patch(
        "rivals.services.gameweek_context_service.GameweekContextService.cached",
        return_value={"season": "2026/27"},
    ):
        response = client.get(
            reverse("rivals:decisions.rivals"),
            {"target_league": league.pk, "rival_search": "Rival 74"},
        )
        assert response.status_code == 200 and "Rival 74" in response.content.decode()
        assert response.content.decode().count("<option") == 2
        empty = client.get(reverse("rivals:decisions.rivals"), {"target_league": ""})
        assert empty.status_code == 200 and empty.content.count(b"<option") == 1
        assert "requestSubmit" not in str(form["target_league"])
        assert (
            client.get(
                reverse("rivals:decisions.rivals"), {"target_league": league.pk + 999}
            ).status_code
            == 400
        )


@pytest.mark.django_db
def test_preview_failure_shows_retry_and_does_not_schedule_comparison(manager, api):
    api.fetch_bootstrap_static.return_value = None
    client = Client()
    client.force_login(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        response = client.get(reverse("rivals:decisions.preview"))
    html = response.content.decode()
    assert "Try again" in html and "decision-results" not in html


@pytest.mark.django_db
def test_progressive_payload_stays_small_with_800_players(manager, api):
    base = api.fetch_bootstrap_static.return_value["elements"][0]
    for pid in range(46, 801):
        api.fetch_bootstrap_static.return_value["elements"].append(
            {
                **base,
                "id": pid,
                "element_type": 1 + pid % 4,
                "team": 1 + pid % 20,
                "now_cost": 40 + pid % 50,
            }
        )
    client = Client()
    client.force_login(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        full = client.get(reverse("rivals:decisions.workspace"))
        preview = client.get(
            reverse("rivals:decisions.preview"), HTTP_ACCEPT_ENCODING="gzip"
        )
        results = client.get(
            reverse("rivals:decisions.workspace"),
            {"results": "1"},
            HTTP_ACCEPT_ENCODING="gzip",
        )
    assert "Transfer versus hold" in full.content.decode()
    assert preview["Content-Encoding"] == results["Content-Encoding"] == "gzip"
    initial_bytes = len(preview.content) + len(results.content)
    assert initial_bytes < len(full.content) / 4
    print(
        f"800 players: full HTML {len(full.content):,} bytes; compressed progressive forecast + comparison {initial_bytes:,} bytes"
    )


@pytest.mark.django_db
def test_representative_forecast_runtime(manager, api):
    base = api.fetch_bootstrap_static.return_value["elements"][0]
    for pid in range(46, 801):
        api.fetch_bootstrap_static.return_value["elements"].append(
            {
                **base,
                "id": pid,
                "element_type": 1 + pid % 4,
                "team": 1 + pid % 20,
                "form": str(3 + pid % 5),
                "now_cost": 40 + pid % 50,
            }
        )
    engine = DecisionEngine(manager, api).load()
    start = perf_counter()
    report = engine.report(confirmed(engine, horizon=6))
    elapsed = perf_counter() - start
    assert report["options"] and len(report["weeks"]) == 6
    print(f"800 players / six weeks: {elapsed * 1000:.1f} ms with mocked upstream data")


@pytest.mark.django_db
def test_source_failure_uses_plain_messages_and_keeps_saved_inputs(manager, api):
    TeamPlanningInput.objects.create(
        user=manager, team=manager.team, season="2026/27", gameweek=11, free_transfers=3
    )
    api.fetch_bootstrap_static.return_value = None
    client = Client()
    client.force_login(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        response = client.get(reverse("rivals:decisions.summary"))
    assert "try again" in response.content.decode()
    assert TeamPlanningInput.objects.get(user=manager).free_transfers == 3


@pytest.mark.django_db
def test_forms_require_csrf_and_journal_token_tampering_is_rejected(manager):
    client = Client(enforce_csrf_checks=True)
    client.force_login(manager)
    assert client.post(reverse("rivals:decisions.workspace"), {}).status_code == 403
    assert (
        client.post(reverse("rivals:decisions.save"), {"choice": "forged"}).status_code
        == 403
    )
    client = Client()
    client.force_login(manager)
    client.post(reverse("rivals:decisions.save"), {"choice": "forged"})
    assert not DecisionRecord.objects.exists()


@pytest.mark.django_db
def test_summary_cannot_reuse_a_revoked_league_from_cache(manager, api):
    league = MiniLeague.objects.create(fpl_league_id="88", name="Target")
    member = UserMiniLeague.objects.create(user=manager, mini_league=league)
    engine = DecisionEngine(manager, api).load()
    first = engine.report(confirmed(engine, league_id=league.pk))
    member.active = False
    member.save(update_fields=["active"])
    next_report = engine.report(confirmed(engine, league_id=league.pk))
    assert first["fingerprint"] != next_report["fingerprint"]
    assert next_report["rival"] is None


@pytest.mark.django_db
def test_backtest_waits_for_checked_scores_and_excludes_zero_error_holds(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine))
    hold = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="hold",
        snapshot={"report": report, "chosen": report["baseline"]},
    )
    for event in api.fetch_bootstrap_static.return_value["events"]:
        event["finished"] = True
        event["data_checked"] = False
    review_decisions(api)
    api.fetch_gameweek_live.assert_not_called()
    hold.outcomes = {"complete": True, "forecast_error": 0}
    assert calibration([hold])["completed_plans"] == 0


@pytest.mark.django_db
def test_partial_results_and_unknown_hits_never_invent_net_outcomes(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine, free_transfers=None))
    chosen = next(item for item in report["options"] if item["moves"])
    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="partial",
        snapshot={"report": report, "chosen": chosen},
    )
    event = next(
        event
        for event in api.fetch_bootstrap_static.return_value["events"]
        if event["id"] == 11
    )
    event.update(finished=True, data_checked=True)
    api.fetch_gameweek_live.return_value = {
        "elements": [
            {"id": pid, "stats": {"total_points": 2}} for pid in engine.players
        ]
    }
    review_decisions(api)
    record.refresh_from_db()
    assert record.outcomes["completed"] == 1 and not record.outcomes["complete"]
    assert (
        record.outcomes["net_gain"] is None
        and record.outcomes["forecast_error"] is None
    )


@pytest.mark.django_db
def test_plan_api_applies_owned_plan_and_checks_season_and_ownership(manager, api):
    manager.is_verified = True
    manager.save(update_fields=["is_verified"])
    outgoing = Player.objects.create(
        season="2026/27", fpl_id=8, web_name="Out", element_type=3
    )
    incoming = Player.objects.create(
        season="2026/27", fpl_id=18, web_name="In", element_type=3
    )
    plan = TransferPlan.objects.create(
        user=manager, team=manager.team, season="2026/27"
    )
    PlannedTransfer.objects.create(
        plan=plan, gameweek=11, player_out=outgoing, player_in=incoming
    )
    client = Client()
    client.force_login(manager)
    url = reverse("api:projections", args=[manager.team_id])
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        response = client.get(url, {"plan_id": plan.pk})
        assert (
            response.status_code == 200
            and response.json()["manual"]["moves"][0]["in"] == 18
        )
        plan.season = "2025/26"
        plan.save()
        assert client.get(url, {"plan_id": plan.pk}).status_code == 400
    other = get_user_model().objects.create_user(
        is_verified=True,
        username="other",
        email="other@example.com",
        password="test123456",
        team=manager.team,
    )
    client.force_login(other)
    assert client.get(url, {"plan_id": plan.pk}).status_code == 404


@pytest.mark.django_db
def test_api_cannot_create_a_plan_for_someone_elses_team(manager, api):
    manager.is_verified = True
    manager.save(update_fields=["is_verified"])
    other_team = Team.objects.create(fpl_team_id="999", team_name="Other")
    client = Client()
    client.force_login(manager)
    response = client.post(
        reverse("api:plans_list_create"),
        {"team": other_team.pk, "name": "Unauthorized"},
    )
    assert response.status_code == 400
    assert not TransferPlan.objects.exists()


@pytest.mark.django_db
def test_changing_current_holdings_clears_carried_over_confirmations(manager, api):
    engine = DecisionEngine(manager, api).load()
    data = form_data(engine)
    data["owned_7"] = 18
    data["sell_7"] = "5.5"
    form = DecisionInputForm(data, engine=engine)
    assert form.is_valid()
    assert form.cleaned_data["ids"][7] == 18
    assert form.cleaned_data["sales"]["18"] == 55
    assert "8" not in form.cleaned_data["sales"]
    assert "sell_7.value = ''" in form.fields["owned_7"].widget.attrs["onchange"]


@pytest.mark.django_db
def test_protecting_against_a_rival_rewards_reducing_shared_exposure(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, strategy="protect"))
    baseline = engine.evaluate(engine.ids)
    rival_ids = [pid if pid != 8 else 18 for pid in engine.ids]
    engine._rival_weights = engine.lineup_weights(engine.evaluate(rival_ids)["lineups"])
    match = engine.candidate([(8, 18)], baseline)
    assert match["relative_risk_change"] < 0
    assert match["objective"] > match["net_gain"]


@pytest.mark.django_db
def test_main_recommendations_cover_positions_and_never_repeat_the_same_outgoing_player(
    manager, api
):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine))
    outgoing = [move["out"] for option in report["options"] for move in option["moves"]]
    assert len(outgoing) == len(set(outgoing))
    assert {engine.players[pid]["element_type"] for pid in outgoing} == {1, 2, 3, 4}
    assert report["best"]["key"] in {option["key"] for option in report["options"]}
    slot_positions = {slot["position"] for slot in report["alternatives"]}
    assert slot_positions == {"GKP", "DEF", "MID", "FWD"}


@pytest.mark.django_db
def test_many_alternatives_for_one_poor_defender_are_grouped_as_one_recommendation(
    manager, api
):
    engine = DecisionEngine(manager, api).load()
    engine.players[3].update(status="i", form="0", points_per_game="0", minutes=0)

    def shortlist(baseline):
        return [
            engine.candidate([move], baseline)
            for move in ((3, 17), (3, 21), (3, 25), (8, 18))
        ]

    with patch.object(engine, "options", side_effect=shortlist):
        report = engine.report(confirmed(engine))
    defender_variants = [
        option
        for option in report["options"]
        if any(move["out"] == 3 for move in option["moves"])
    ]
    assert len(defender_variants) == 1
    grouped = next(
        slot for slot in report["alternatives"] if slot["player"] == engine.name(3)
    )
    assert len(grouped["options"]) == 3
    assert any(
        any(move["out"] == 8 for move in option["moves"])
        for option in report["options"]
    )


@pytest.mark.django_db
def test_diversity_does_not_force_a_points_losing_upgrade_of_an_injured_bench_player(
    manager, api
):
    engine = DecisionEngine(manager, api).load()
    for pid in range(1, 16):
        engine.players[pid].update(form="9.0", points_per_game="9.0")
    engine.players[3].update(status="i", form="0", points_per_game="0", minutes=0)
    report = engine.report(confirmed(engine))
    assert report["best"]["key"] == "hold"
    assert all(
        option["net_gain"] > 0 for option in report["options"] if option["moves"]
    )


@pytest.mark.django_db
def test_price_drop_invalidates_a_previously_confirmed_selling_price(manager, api):
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        bank="1.0",
        free_transfers=2,
        squad_confirmed=True,
        squad_ids=list(range(1, 16)),
        selling_prices={"8": 50},
    )
    api.fetch_bootstrap_static.return_value["elements"][7]["now_cost"] = 49
    engine = DecisionEngine(manager, api).load()
    assert engine.inputs()["sales"]["8"] == 49
    engine.prepare(engine.inputs())
    route = engine.candidate([(8, 18)], engine.evaluate(engine.ids))
    assert route and route["bank_after"] >= 0
    assert not route["unknown"]


@pytest.mark.django_db
def test_only_a_current_market_quote_can_reprice_a_recorded_sale(manager, api):
    manager.team.squad_histories.filter(player_fpl_id=8).update(
        player_cost=50, created_at=NOW - timedelta(days=2)
    )
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        selling_prices={"8": 56},
        selling_price_markets={"8": 58},
    )
    player = api.fetch_bootstrap_static.return_value["elements"][7]
    player["now_cost"] = None
    engine = DecisionEngine(manager, api).load()
    assert engine.inputs()["confirmed_sales"]["8"] == 56

    player["now_cost"] = 60
    assert engine.load().inputs()["confirmed_sales"]["8"] == 57


@pytest.mark.django_db
def test_restored_market_quote_only_estimates_sale_from_acquisition_cost(manager, api):
    Transfer.objects.create(
        team=manager.team,
        season="2026/27",
        gameweek=8,
        player_in_fpl_id=8,
        player_in_cost=46,
    )
    player = api.fetch_bootstrap_static.return_value["elements"][7]
    player["now_cost"] = None
    engine = DecisionEngine(manager, api).load()
    inputs = engine.inputs()
    assert inputs["sales"]["8"] == 48
    assert "8" not in inputs["confirmed_sales"]

    player["now_cost"] = 50
    assert engine.load().inputs()["confirmed_sales"]["8"] == 48


@pytest.mark.django_db
def test_sale_edit_with_a_missing_quote_does_not_record_a_market_price(manager, api):
    record = TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        selling_prices={"8": 49},
        selling_price_markets={"8": 50},
    )
    api.fetch_bootstrap_static.return_value["elements"][7]["now_cost"] = None
    client = Client()
    client.force_login(manager)
    url = reverse("rivals:decisions.workspace")
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        form = client.get(url).context["form"]
        response = client.post(url, {**initial_payload(form), "sell_7": "5.6"})
    assert not response.context["form"].errors
    record.refresh_from_db()
    assert record.selling_prices == {"8": 56}
    assert "8" not in record.selling_price_markets


def defaults_for(manager, api, target=11):
    from rivals.services.planning_defaults_service import PlanningDefaults

    from rivals.services.gameweek_context_service import GameweekContextService

    bootstrap = api.fetch_bootstrap_static()
    context = {
        **GameweekContextService.derive(bootstrap["events"]),
        "decision_gameweek": target,
        "events": bootstrap["events"],
    }
    return PlanningDefaults(
        manager, context, {p["id"]: p for p in bootstrap["elements"]}
    )


def initial_payload(form):
    return {
        key: value if value is not None else "" for key, value in form.initial.items()
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "count,used,expected", [(2, 0, 3), (2, 1, 2), (2, 2, 1), (2, 4, 1), (5, 0, 5)]
)
def test_seeded_free_transfers_roll_forward_and_account_for_each_move(
    manager, api, count, used, expected
):
    timestamp = NOW - timedelta(days=5)
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=10,
        free_transfers=count,
        free_transfers_recorded_at=timestamp,
    )
    for index in range(used):
        Transfer.objects.create(
            team=manager.team,
            season="2026/27",
            gameweek=10,
            transfer_time=timestamp + timedelta(hours=1),
            player_in_name=f"In {index}",
            player_out_name=f"Out {index}",
        )
    assert defaults_for(manager, api).free_transfers() == expected


@pytest.mark.django_db
def test_midweek_seed_does_not_deduct_moves_already_included_in_the_count(manager, api):
    timestamp = NOW - timedelta(days=5)
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=10,
        free_transfers=2,
        free_transfers_recorded_at=timestamp,
    )
    for when in (timestamp - timedelta(hours=1), timestamp + timedelta(hours=1)):
        Transfer.objects.create(
            team=manager.team,
            season="2026/27",
            gameweek=10,
            transfer_time=when,
            player_in_name="In",
            player_out_name="Out",
        )
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=10, event_transfers=2
    )
    assert defaults_for(manager, api).free_transfers() == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "chip,expected", [("wildcard", 3), ("freehit", 3), ("bboost", 2), ("3xc", 2)]
)
def test_chip_weeks_preserve_transfer_stock_or_use_normal_rules(
    manager, api, chip, expected
):
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=10,
        free_transfers=3,
        free_transfers_recorded_at=NOW - timedelta(days=5),
    )
    GameweekData.objects.create(
        team=manager.team,
        season="2026/27",
        gameweek=10,
        chip_name=chip,
        event_transfers=2,
    )
    for index in range(2):
        Transfer.objects.create(
            team=manager.team,
            season="2026/27",
            gameweek=10,
            transfer_time=NOW - timedelta(days=4),
            player_in_name=f"In {index}",
            player_out_name="Out",
        )
    assert defaults_for(manager, api).free_transfers() == expected


@pytest.mark.django_db
def test_unseeded_allowance_uses_recorded_gameweek_counts_and_not_initial_unlimited_moves(
    manager, api
):
    manager.team.started_event = 9
    manager.team.save()
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=9, event_transfers=15
    )
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=10, event_transfers=0
    )
    assert defaults_for(manager, api).free_transfers() == 2


@pytest.mark.django_db
def test_history_bank_is_default_and_newer_manual_correction_wins(manager, api):
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=10, bank=25
    )
    assert defaults_for(manager, api).bank() == 25
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        bank="1.7",
        bank_recorded_at=NOW,
    )
    assert defaults_for(manager, api).bank() == 17


@pytest.mark.django_db
def test_observed_transfers_adjust_bank_without_recounting_earlier_trades(manager, api):
    timestamp = NOW - timedelta(hours=2)
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        bank="2.0",
        bank_recorded_at=timestamp,
    )
    for when in (timestamp - timedelta(hours=1), timestamp + timedelta(hours=1)):
        Transfer.objects.create(
            team=manager.team,
            season="2026/27",
            gameweek=11,
            transfer_time=when,
            player_in_cost=60,
            player_out_cost=50,
            player_in_name="In",
            player_out_name="Out",
        )
    assert defaults_for(manager, api).bank() == 10


@pytest.mark.django_db
@pytest.mark.parametrize("current,expected", [(55, 52), (56, 53), (48, 48)])
def test_selling_prices_use_acquisition_cost_and_half_of_profit(
    manager, api, current, expected
):
    player = Player.objects.create(fpl_id=8, web_name="Owned", element_type=3)
    Transfer.objects.create(
        team=manager.team,
        season="2026/27",
        gameweek=8,
        player_in=player,
        player_in_cost=50,
        transfer_time=NOW - timedelta(days=20),
        player_out_name="Out",
    )
    api.fetch_bootstrap_static.return_value["elements"][7]["now_cost"] = current
    assert defaults_for(manager, api).selling_price(8) == expected
    Transfer.objects.create(
        team=manager.team,
        season="2026/27",
        gameweek=10,
        player_in=player,
        player_in_cost=None,
    )
    assert "8" not in defaults_for(manager, api).values([8])["confirmed_sales"]


@pytest.mark.django_db
def test_opening_price_change_estimates_sale_when_purchase_history_is_missing(
    manager, api
):
    api.fetch_bootstrap_static.return_value["elements"][7].update(
        now_cost=55, cost_change_start=5
    )
    assert defaults_for(manager, api).selling_price(8) == 52


@pytest.mark.django_db
def test_default_submission_does_not_create_financial_seeds_or_fifteen_price_overrides(
    manager, api
):
    client = Client()
    client.force_login(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        response = client.get(reverse("rivals:decisions.workspace"))
        form = response.context["form"]
        payload = initial_payload(form)
        client.post(reverse("rivals:decisions.workspace"), payload)
        client.post(reverse("rivals:decisions.workspace"), payload)
    saved = TeamPlanningInput.objects.get(user=manager)
    assert saved.free_transfers is None and saved.free_transfers_recorded_at is None
    assert saved.bank is None and saved.bank_recorded_at is None
    assert saved.selling_prices == {}


@pytest.mark.django_db
def test_user_correction_becomes_anchor_once_and_preferences_do_not_move_it(
    manager, api
):
    client = Client()
    client.force_login(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        form = client.get(reverse("rivals:decisions.workspace")).context["form"]
        payload = {**initial_payload(form), "free_transfers": 2, "bank": "2.3"}
        client.post(reverse("rivals:decisions.workspace"), payload)
        saved = TeamPlanningInput.objects.get(user=manager)
        assert saved.free_transfers == 2 and saved.bank == Decimal("2.3")
        original_time = saved.free_transfers_recorded_at
        with patch("django.utils.timezone.now", return_value=NOW + timedelta(hours=1)):
            form = client.get(reverse("rivals:decisions.workspace")).context["form"]
            client.post(
                reverse("rivals:decisions.workspace"),
                {**initial_payload(form), "strategy": "chase"},
            )
    saved.refresh_from_db()
    assert saved.free_transfers_recorded_at == original_time


@pytest.mark.django_db
def test_planner_opens_with_results_and_no_confirmation_tasks(manager, api):
    client = Client()
    client.force_login(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        response = client.get(reverse("rivals:decisions.workspace"))
    html = response.content.decode()
    assert (
        html.index("Suggested plan")
        < html.index("Use this plan")
        < html.index("Compare transfers")
    )
    assert "Needs confirmation" not in html and "Confirm your squad" not in html
    assert 'name="starters"' in html
    from html.parser import HTMLParser

    class CheckboxParser(HTMLParser):
        names = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "input" and attrs.get("type") == "checkbox":
                self.names.append(attrs.get("name"))

    parser = CheckboxParser()
    parser.feed(html)
    assert "squad_confirmed" not in parser.names
    assert len(response.context["report"]["inputs"]["sales"]) == 15


@pytest.mark.django_db
def test_free_hit_squad_reverts_to_permanent_players_for_next_plan(manager, api):
    previous = list(manager.team.squad_histories.all())
    for row in previous:
        row.pk = None
        row.gameweek = 9
    SquadHistory.objects.bulk_create(previous)
    manager.team.squad_histories.filter(gameweek=10, player_fpl_id=8).update(
        player_fpl_id=18
    )
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=10, chip_name="freehit", bank=0
    )
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=9, bank=10
    )
    engine = DecisionEngine(manager, api).load()
    assert 8 in engine.public_ids and 18 not in engine.public_ids
    assert engine.inputs()["bank"] == 10


@pytest.mark.django_db
def test_chip_advice_shows_extra_captain_points_and_best_future_week(manager, api):
    from rivals.services.chip_advice_service import chip_advice

    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    engine.projections[8].update({11: 12, 12: 18, 13: 9})
    advice = chip_advice(engine, engine.evaluate(engine.ids))[0]
    assert advice["chip"] == "Triple Captain"
    assert advice["status"] == "Plan ahead"
    assert advice["gameweek"] == 12
    assert "54.0 with Triple Captain" in advice["detail"]
    assert "extra 18.0 over baseline captaincy" in advice["detail"]


@pytest.mark.django_db
@pytest.mark.parametrize("risky", [False, True])
def test_triple_captain_requires_secure_minutes_and_availability(manager, api, risky):
    from rivals.services.chip_advice_service import chip_advice

    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    engine.projections[8][11] = 15
    if risky:
        engine.players[8]["chance_of_playing_next_round"] = 75
    advice = chip_advice(engine, engine.evaluate(engine.ids))[0]
    assert advice["status"] == ("Hold for now" if risky else "Consider now")


@pytest.mark.django_db
def test_bench_boost_requires_four_reliable_players_and_counts_only_bench(manager, api):
    from rivals.services.chip_advice_service import chip_advice

    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    for pid in engine.ids:
        engine.projections[pid] = {week: 5 for week in engine.weeks}
    advice = chip_advice(engine, engine.evaluate(engine.ids))[1]
    assert advice["status"] == "Consider now"
    assert "totals 20.0 points" in advice["detail"]
    # Two risky goalkeepers guarantee one risky substitute in every legal XI.
    for pid in (1, 2):
        engine.players[pid]["status"] = "d"
    advice = chip_advice(engine, engine.evaluate(engine.ids))[1]
    assert advice["status"] == "Hold for now"


@pytest.mark.django_db
@pytest.mark.parametrize("recovers", [True, False])
def test_free_hit_distinguishes_temporary_and_persistent_shortages(
    manager, api, recovers
):
    from rivals.services.chip_advice_service import chip_advice

    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    for pid in engine.ids:
        engine.projections[pid][11] = 0
        if not recovers:
            for week in engine.weeks:
                engine.projections[pid][week] = 0
    baseline = engine.evaluate(engine.ids)
    advice = chip_advice(engine, baseline)
    assert advice[2]["status"] in {"Review now", "Plan ahead"}
    assert advice[3]["status"] == ("Hold for now" if recovers else "Review now")


@pytest.mark.django_db
def test_report_renders_chip_advice_and_passes_it_to_ai_evidence(manager, api):
    from rivals.services.ai_briefing_service import evidence_for

    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine))
    assert len(report["chip_advice"]) == 4
    html = render_to_string("partials/decision_workspace.html", {"report": report})
    assert "Chip advice" in html and "Triple Captain" in html
    assert "checked against your squad ledger" in html
    assert "not included in its totals" in html
    evidence = evidence_for(report)
    assert len([item for item in evidence if item["id"].startswith("chip_")]) == 4


@pytest.mark.django_db
@pytest.mark.parametrize("current,expiry", [(18, 19), (19, 19), (20, 38), (38, 38)])
def test_chip_opportunities_respect_refresh_and_expiry(manager, api, current, expiry):
    from rivals.services.chip_advice_service import chip_advice

    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    mapping = {week: current + index for index, week in enumerate(engine.weeks)}
    engine.weeks = list(mapping.values())
    for pid in engine.players:
        engine.projections[pid] = {
            mapping[week]: points for week, points in engine.projections[pid].items()
        }
        engine.player_fixtures[pid] = [
            {
                **fixture,
                "gameweek": mapping.get(fixture["gameweek"], fixture["gameweek"]),
            }
            for fixture in engine.player_fixtures[pid]
        ]
        # Much stronger later weeks must not lure chips into the next half.
        engine.projections[pid] = {
            week: 3 + (week - current) * 20 for week in engine.weeks
        }
    advice = chip_advice(engine, engine.evaluate(engine.ids))
    assert all(current <= item["gameweek"] <= expiry for item in advice)
    assert all(item["expiry_gameweek"] == expiry for item in advice)
    assert all(item["deadlines_remaining"] == expiry - current + 1 for item in advice)
    if current == expiry:
        assert all(item["status"] != "Hold for now" for item in advice)
        assert all("final chance" in item["detail"] for item in advice)
        assert all("prioritise one" in item["detail"] for item in advice)
    if current == 18:
        assert advice[0]["gameweek"] == 19
        assert advice[1]["gameweek"] == 19
        assert all("Only 2 deadlines" in item["detail"] for item in advice)
    if current == 20:
        assert advice[0]["gameweek"] == 22
        assert advice[0]["status"] == advice[1]["status"] == "Hold for now"
        for p in engine.ids:
            engine.fixture_index[engine.players[p]["team"], 22] = [{}, {}]
        double = chip_advice(engine, engine.evaluate(engine.ids))
        assert double[0]["status"] == double[1]["status"] == "Plan ahead"
        assert all("final chance" not in item["detail"] for item in advice)
    html = render_to_string(
        "partials/chip_advice.html", {"report": {"chip_advice": advice, "horizon": 3}}
    )
    assert "a fresh set is available from GW20" in html
    assert "Unused chips do not carry over" in html


@pytest.mark.django_db
def test_chip_advice_knows_ledger_usage_and_refresh(manager, api):
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=8, chip_name="3xc"
    )
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine))
    assert report["chip_advice"][0]["status"] == "Used"
    assert report["chip_advice"][0]["used_gameweek"] == 8
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=9, chip_name="bboost"
    )
    refreshed = engine.report(confirmed(engine))
    assert refreshed["chip_advice"][1]["status"] == "Used"


@pytest.mark.django_db
def test_free_hit_flags_large_first_half_gap_without_zero_slots(manager, api):
    engine = DecisionEngine(manager, api).load()
    report = engine.report(confirmed(engine))
    advice = report["chip_advice"][2]
    assert advice["status"] in {"Review now", "Plan ahead"}
    assert advice["projected_gain"] >= 15
    assert "benchmark" in advice["detail"]


@pytest.mark.django_db
@pytest.mark.parametrize("chip", ["3xc", "bboost", "freehit", "wildcard"])
def test_first_half_chip_usage_does_not_block_refreshed_chips(manager, api, chip):
    from rivals.services.chip_advice_service import CHIP_NAMES, chip_advice

    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=8, chip_name=chip
    )
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    # Only the usage lookup needs the second-half window for this assertion.
    engine.weeks = [20]
    assert chip not in engine.chip_usage()
    engine.weeks = [11, 12, 13]
    item = next(
        a
        for a in chip_advice(engine, engine.evaluate(engine.ids))
        if CHIP_NAMES[a["chip"]] == chip
    )
    assert item["status"] == "Used"
    assert item["available"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("blank", [False, True])
def test_second_half_free_hit_requires_temporary_blank_week(manager, api, blank):
    from rivals.services.chip_advice_service import chip_advice

    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    engine.weeks = [21, 22, 23]
    for pid in engine.players:
        engine.projections[pid] = {
            week + 10: points for week, points in engine.projections[pid].items()
        }
        for fixture in engine.player_fixtures[pid]:
            fixture["gameweek"] += 10
    engine.fixture_index = {
        (club, week + 10): fixtures
        for (club, week), fixtures in engine.fixture_index.items()
    }
    if blank:
        owned_clubs = {engine.players[pid]["team"] for pid in engine.ids}
        engine.fixture_index = {
            (club, week): fixtures
            for (club, week), fixtures in engine.fixture_index.items()
            if week != 21 or club not in owned_clubs
        }
        for pid in engine.ids:
            engine.projections[pid][21] = 0
    advice = chip_advice(engine, engine.evaluate(engine.ids))[2]
    assert advice["status"] == ("Review now" if blank else "Hold for now")


@pytest.mark.django_db
def test_free_hit_holds_when_benchmark_gap_is_small(manager, api):
    from rivals.services.chip_advice_service import chip_advice

    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    for pid in engine.players:
        engine.projections[pid] = {week: 5 for week in engine.weeks}
    advice = chip_advice(engine, engine.evaluate(engine.ids))[2]
    assert advice["status"] == "Hold for now"
    assert advice["projected_gain"] == 0


def test_journal_status_updates_only_the_owners_record_and_accepts_known_choices(
    client, manager
):
    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="saved-plan",
    )
    url = reverse("rivals:decisions.status", args=[record.pk])
    client.force_login(manager)
    for choice, expected in [
        ("acted", "acted"),
        ("unknown", "acted"),
        ("held", "held"),
    ]:
        assert client.post(url, {"status": choice}).url == reverse(
            "rivals:decisions.journal"
        )
        record.refresh_from_db()
        assert record.status == expected
    other = get_user_model().objects.create_user(
        username="reader", email="reader@example.test"
    )
    client.force_login(other)
    assert client.post(url, {"status": "planned"}).status_code == 404
    record.refresh_from_db()
    assert record.status == "held"


def test_following_a_plan_updates_alternatives_for_the_same_team_and_deadline(
    client, manager
):
    from rivals.services.saved_window import activate_record, selected_decision

    def plan(name, **fields):
        defaults = dict(user=manager, team=manager.team, season="2026/27", gameweek=15)
        return DecisionRecord.objects.create(**(defaults | fields), fingerprint=name)

    def choose(record):
        return client.post(
            reverse("rivals:decisions.status", args=[record.pk]),
            {"status": "acted"},
            follow=True,
        )

    rolling = plan(
        "rolling", gameweek=14, snapshot={"window": {"rows": [{"gameweek": 15}]}}
    )
    previous = plan("previous", status="acted")
    alternative = plan("alternative")
    other_user = get_user_model().objects.create_user(
        username="reader", email="reader@example.test"
    )
    other_team = Team.objects.create(fpl_team_id="777", team_name="Other XI")
    unrelated = [
        plan("other manager", user=other_user, status="acted"),
        plan("other team", team=other_team, status="acted"),
        plan("last season", season="2025/26", status="acted"),
        plan("earlier week", gameweek=14, status="acted"),
        plan(
            "already rolled forward",
            gameweek=15,
            status="acted",
            snapshot={"window": {"rows": [{"gameweek": 16}]}},
        ),
    ]
    client.force_login(manager)
    response = choose(rolling)
    assert response.status_code == 200
    assert response.content.count(b'value="skipped" selected') == 2
    choose(rolling)
    assert DecisionRecord.objects.get(pk=rolling.pk).status == "acted"
    assert set(
        DecisionRecord.objects.filter(pk__in=[previous.pk, alternative.pk]).values_list(
            "status", flat=True
        )
    ) == {"skipped"}
    activate_record(rolling, 15)
    choose(alternative)
    assert DecisionRecord.objects.get(pk=alternative.pk).status == "acted"
    assert DecisionRecord.objects.get(pk=rolling.pk).status == "skipped"
    assert selected_decision(manager, rolling.season, 15, window_only=True) is None
    activate_record(rolling, 15)
    assert selected_decision(manager, rolling.season, 15).pk == rolling.pk
    assert DecisionRecord.objects.filter(
        pk__in=[p.pk for p in unrelated], status="acted"
    ).count() == len(unrelated)


def test_followed_choice_updates_only_archived_versions_for_that_deadline(
    client, manager
):
    def version(week):
        return {"window": {"rows": [{"gameweek": week}]}, "status": "acted"}

    rolling = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=13,
        fingerprint="revised",
        status="acted",
        snapshot={**version(15), "revisions": [version(13), version(14), version(15)]},
    )
    chosen = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=14,
        fingerprint="selected",
    )
    client.force_login(manager)
    for plan in (chosen, rolling):
        client.post(
            reverse("rivals:decisions.status", args=[plan.pk]), {"status": "acted"}
        )
    rolling.refresh_from_db()
    assert rolling.status == "acted"
    assert [r["status"] for r in rolling.snapshot["revisions"]] == [
        "acted",
        "skipped",
        "skipped",
    ]
    assert DecisionRecord.objects.get(pk=chosen.pk).status == "acted"


def test_planner_rejects_unusable_selections_and_explains_missing_forecasts(
    client, manager, api
):
    client.force_login(manager)
    assert client.put(reverse("rivals:decisions.workspace")).status_code == 400
    assert (
        client.get(
            reverse("rivals:decisions.rivals"), {"target_league": "invalid"}
        ).status_code
        == 400
    )
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        url = reverse("rivals:decisions.players", args=[1, 8])
        response = client.get(url)
        assert response.status_code == 400 and b"same position" in response.content
        api.fetch_bootstrap_static.return_value = None
        response = client.get(url)
        assert response.status_code == 200 and response.context["error"]


def test_shortlist_keeps_best_legal_full_horizon_when_top_club_is_full(manager, api):
    engine = DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine))
    for pid in (17, 21, 25, 29):
        engine.players[pid]["team"] = 2  # Selling player 3 frees a slot at club 1.
        engine.projections[pid] = dict.fromkeys(engine.weeks, 10.0)
    engine.projections[45] = dict.fromkeys(engine.weeks, 0.0)
    engine.projections[33] = dict.fromkeys(engine.weeks, 8.0)
    engine.projections[37] = dict(zip(engine.weeks, [11.0, 1.0, 1.0]))
    engine.projections[41] = dict(zip(engine.weeks, [1.0, 9.0, 9.0]))
    choices = engine.options(engine.evaluate(engine.ids))
    assert any(choice["key"] == "3:33" for choice in choices)


def test_workspace_shows_recommendation_before_loading_editor(client, manager, api):
    client.force_login(manager)
    url = reverse("rivals:decisions.workspace")
    api.fetch_bootstrap_static.return_value["elements"][0]["web_name"] = "<Keeper>"
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        with patch("rivals.views.decision_views.DecisionInputForm") as editor:
            response = client.get(url, HTTP_HX_REQUEST="true")
            editor.assert_not_called()
        html = response.content.decode()
        assert "Suggested plan" in html and "Transfer versus hold" in html
        assert f'hx-get="{url}?editor=1" hx-trigger="load"' in html
        assert 'name="owned_14"' not in html
        controls = client.get(url, {"editor": 1}, HTTP_HX_REQUEST="true")
        html = controls.content.decode()
        assert 'name="owned_14"' in html
        assert 'value="1" selected>&lt;Keeper&gt;' in html
        assert "<Keeper>" not in html
