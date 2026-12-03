from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from rivals.models import GameweekData, PlannedTransfer, Player, Team, TransferPlan
from rivals.services.decision_engine import DecisionUnavailable
from tests.unit.test_decision_engine import api, isolated, manager


@pytest.fixture
def session(manager, api):
    manager.is_verified = True
    manager.save(update_fields=["is_verified"])
    client = APIClient()
    client.force_authenticate(manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        yield client


def test_saved_plan_lifecycle_keeps_moves_and_plans_scoped_to_the_owner(
    session, manager
):
    endpoint = reverse("api:plans_list_create")
    response = session.post(endpoint, {"team": manager.team_id, "name": "January"})
    assert response.status_code == 201, response.data
    plan = response.data
    assert (plan["season"], plan["user"]) == ("2026/27", manager.pk)
    detail = reverse("api:plan_detail", args=[plan["id"]])
    moves = reverse("api:plan_transfer_create", args=[plan["id"]])
    outgoing, incoming = [
        Player.objects.create(
            fpl_id=pid, season="2026/27", element_type=3, web_name=name
        )
        for pid, name in [(8, "Outgoing"), (18, "Incoming")]
    ]
    payload = {"gameweek": 11, "player_out": outgoing.pk, "player_in": incoming.pk}
    response = session.post(moves, payload)
    assert response.status_code == 201, response.data
    move_id = response.data["id"]
    remove = reverse("api:plan_transfer_delete", args=[move_id])
    assert session.get(detail).data["transfers"][0]["player_in_name"] == "Incoming"

    other = User.objects.create_user(
        username="other",
        email="other@example.test",
        team=manager.team,
        is_verified=True,
    )
    session.force_authenticate(other)
    assert session.get(endpoint).data["results"] == []
    assert session.get(detail).status_code == 404
    assert session.delete(remove).status_code == 404
    assert session.post(moves, payload).status_code == 404
    session.force_authenticate(manager)
    assert session.patch(detail, {"name": "February"}).data["name"] == "February"
    assert session.delete(remove).status_code == 204
    assert session.get(detail).data["transfers"] == []
    assert session.delete(detail).status_code == 204
    assert not TransferPlan.objects.exists()


def test_planner_limits_moves_per_week_and_per_season(session, manager):
    plan = TransferPlan.objects.create(
        team=manager.team, user=manager, season="2026/27"
    )
    add = reverse("api:plan_transfer_create", args=[plan.pk])
    for week in range(1, 39):
        if week != 11:
            PlannedTransfer.objects.bulk_create(
                [PlannedTransfer(plan=plan, gameweek=week) for _ in range(2)]
            )
    assert session.post(add, {"gameweek": 1}).status_code == 400
    assert plan.transfers.count() == 74
    assert session.post(add, {"gameweek": 11}).status_code == 201
    assert session.post(add, {"gameweek": 11}).status_code == 201
    result = session.post(add, {"gameweek": 11})
    assert result.status_code == 400 and "38 gameweeks" in str(result.data)
    assert plan.transfers.count() == 76


def test_projection_rejects_invalid_inputs_before_comparing(session, manager):
    url = reverse("api:projections", args=[manager.team_id])
    assert (
        session.get(reverse("api:projections", args=[manager.team_id + 1])).status_code
        == 403
    )
    assert session.get(url, {"plan_id": "bad"}).status_code == 400
    plan = TransferPlan.objects.create(
        team=manager.team, user=manager, season="2026/27"
    )
    PlannedTransfer.objects.create(plan=plan, gameweek=12)
    response = session.get(url, {"plan_id": plan.pk})
    assert response.status_code == 400 and "next deadline" in response.data["error"]
    PlannedTransfer.objects.bulk_create(
        [PlannedTransfer(plan=plan, gameweek=week) for week in (13, 14)]
    )
    response = session.get(url, {"plan_id": plan.pk})
    assert (
        response.status_code == 400 and "up to two transfers" in response.data["error"]
    )


@pytest.mark.parametrize(
    "query, message",
    [
        ({}, "position"),
        ({"position_type": 5}, "position"),
        ({"position_type": 2, "max_price": "abc"}, "price"),
        ({"position_type": 2, "max_price": "NaN"}, "price"),
        ({"position_type": 2, "max_price": "-1"}, "price"),
    ],
)
def test_suggestion_filters_reject_invalid_values(session, query, message):
    response = session.get(reverse("api:suggestions"), query)
    assert response.status_code == 400
    assert message in response.data["error"]


def test_suggestions_filter_by_position_and_budget_in_millions(session, api):
    url = reverse("api:suggestions")
    elements = {p["id"]: p for p in api.fetch_bootstrap_static.return_value["elements"]}
    options = session.get(url, {"position_type": 2, "max_price": "5.5"})
    assert options.status_code == 200 and options.data
    assert all(
        any(
            elements[m["in"]]["element_type"] == 2
            and elements[m["in"]]["now_cost"] <= 55
            for m in option["moves"]
        )
        for option in options.data
    )
    assert session.get(url, {"position_type": 2}).data == options.data
    assert session.get(url, {"position_type": 2, "max_price": "5.4"}).data == []


def test_engine_outages_return_actionable_errors(session, manager):
    with patch(
        "api.planning_views.DecisionEngine.load",
        side_effect=DecisionUnavailable("No published squad"),
    ):
        response = session.post(
            reverse("api:plans_list_create"),
            {"team": manager.team_id, "name": "Winter"},
        )
        assert response.status_code == 400 and "No published squad" in str(
            response.data
        )
        assert not TransferPlan.objects.exists()
    with patch(
        "api.planning_views.DecisionEngine.load",
        side_effect=RuntimeError("internal details"),
    ):
        for url, params in [
            (reverse("api:suggestions"), {"position_type": 1}),
            (reverse("api:projections", args=[manager.team_id]), {}),
        ]:
            response = session.get(url, params)
            assert response.status_code == 503
            assert "temporarily unavailable" in response.data["error"]


@pytest.mark.parametrize(
    "method, name",
    [
        ("get", "league_detail"),
        ("post", "league_sync"),
        ("get", "team_detail"),
        ("get", "team_gameweeks"),
        ("get", "team_squad"),
        ("get", "team_transfers"),
        ("post", "team_sync"),
        ("post", "team_track"),
        ("delete", "team_track"),
    ],
)
def test_unknown_team_or_league_returns_a_resource_error(session, method, name):
    response = getattr(session, method)(reverse("api:" + name, args=[99999]))
    assert response.status_code == 404
    assert response.data["error"] == (
        "League not found." if name.startswith("league") else "Team not found."
    )


def test_tracking_controls_refresh_and_tracked_team_listing(session):
    team = Team.objects.create(fpl_team_id="331", team_name="Rival")
    track = reverse("api:team_track", args=[team.pk])
    sync = reverse("api:team_sync", args=[team.pk])
    listing = reverse("api:tracked_teams")
    with patch("rivals.services.refresh_service.enqueue_team") as enqueue:
        assert session.post(sync).status_code == 403
        enqueue.assert_not_called()
        assert session.post(track).status_code == 200
        assert session.post(track).status_code == 200
        assert [t["id"] for t in session.get(listing).data] == [team.pk]
        assert session.post(sync).status_code == 202
        enqueue.assert_called_with(team.pk, force=True)
        assert session.delete(track).status_code == 200
        assert session.get(listing).data == []
        assert session.post(sync).status_code == 403


def test_gameweek_history_returns_latest_season_first_and_preserves_zero(
    session, manager
):
    for season, week, points in [
        ("2025/26", 38, 80),
        ("2026/27", 2, 0),
        ("2026/27", 1, 42),
    ]:
        GameweekData.objects.create(
            team=manager.team, season=season, gameweek=week, points=points
        )
    response = session.get(reverse("api:team_gameweeks", args=[manager.team_id]))
    assert response.status_code == 200
    assert [(row["gameweek"], row["points"]) for row in response.data["results"]] == [
        (2, 0),
        (1, 42),
        (38, 80),
    ]


@pytest.mark.django_db
def test_api_signup_validates_credentials_then_creates_an_unverified_profile(
    settings, mailoutbox
):
    from tests.unit.test_account_lifecycle import snapshot

    settings.PASSWORDLESS_AUTH_ENABLED = False
    settings.BACKGROUND_TASK_RUN_ASYNC = False
    client = APIClient()
    url = reverse("api:signup")
    form = {
        "email": "signup@example.test",
        "fpl_id": 123,
        "password1": "Uncommon.example28",
        "password2": "Uncommon.example28",
    }
    with patch(
        "accounts.forms.FplApiService.fetch_team_basic_info", return_value=snapshot()
    ) as lookup:
        invalid = client.post(url, {**form, "password2": "Mismatch.example42"})
        assert invalid.status_code == 400 and "password2" in invalid.data["errors"]
        lookup.assert_not_called()
        created = client.post(url, form)
        assert created.status_code == 201, created.data
        user = User.objects.get(pk=created.data["user"]["id"])
        assert not user.is_verified
        assert user.team is not None
        assert user.team.team_name == "Test XI"
        assert len(mailoutbox) == 1 and mailoutbox[0].to == [form["email"]]
        duplicate = client.post(url, form)
        assert duplicate.status_code == 400 and "email" in duplicate.data["errors"]
        lookup.assert_called_once()
        lookup.return_value = None
        missing = client.post(url, {**form, "email": "other@example.test"})
        assert missing.status_code == 400 and "fpl_id" in missing.data["errors"]
        assert not User.objects.filter(email="other@example.test").exists()
