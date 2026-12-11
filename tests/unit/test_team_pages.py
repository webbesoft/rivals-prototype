from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from rivals.models import Team, TrackedTeam


@pytest.fixture
def team_pages(client, db):
    team = Team.objects.create(fpl_team_id="48291", team_name="Page United")
    user = get_user_model().objects.create_user(
        username="pages", email="pages@example.com", password="test123456", team=team
    )
    client.force_login(user)
    with (
        patch("rivals.views.team_views.enqueue_team"),
        patch("requests.get", side_effect=AssertionError("Unexpected HTTP request")),
        patch(
            "rivals.views.team_views.ProjectionService.project_team_finish",
            return_value=None,
        ) as projection,
    ):
        yield team, projection


@pytest.mark.django_db
@pytest.mark.parametrize(
    "section,expected,excluded",
    [
        (
            "show",
            "Lineup & squad history",
            [
                "Mini-League Standings",
                "Recent gameweek results",
                "Recent transfers",
                "Previous seasons",
            ],
        ),
        (
            "performance",
            "Recent gameweek results",
            ["squad-history-panel", "Recent transfers", "Previous seasons"],
        ),
        (
            "transfers",
            "Recent transfers",
            ["squad-history-panel", "Recent gameweek results", "Previous seasons"],
        ),
        (
            "history",
            "Previous seasons",
            ["squad-history-panel", "Recent gameweek results", "Recent transfers"],
        ),
    ],
)
def test_team_sections_have_separate_content_and_navigation(
    client, team_pages, section, expected, excluded
):
    team, projection = team_pages
    response = client.get(reverse(f"rivals:teams.{section}", args=[team.pk]))
    assert response.status_code == 200
    html = response.content.decode()
    assert expected in html
    for heading in excluded:
        assert heading not in html
    for page in ("show", "performance", "transfers", "history"):
        assert reverse(f"rivals:teams.{page}", args=[team.pk]) in html
    assert html.count('aria-current="page"') >= 1
    if section == "performance":
        projection.assert_called_once()
    else:
        projection.assert_not_called()
    if section == "show":
        assert html.index('aria-label="My squad"') < html.index("squad-history-panel")


@pytest.mark.django_db
@pytest.mark.parametrize("section", ["show", "performance", "transfers", "history"])
def test_team_sections_require_login_and_existing_team(client, team_pages, section):
    url = reverse(f"rivals:teams.{section}", args=[999999])
    assert client.get(url).status_code == 404
    client.logout()
    assert client.get(url).status_code == 302


@pytest.mark.django_db
def test_teams_index_opens_own_squad(client, team_pages):
    team, _ = team_pages
    response = client.get(reverse("rivals:teams.index"))
    assert response.status_code == 302
    assert response.url == reverse("rivals:teams.show", args=[team.pk])


@pytest.mark.django_db
def test_rival_sync_requires_tracking_and_denial_stays_in_the_site(client, team_pages):
    own_team, _ = team_pages
    user = get_user_model().objects.get(team=own_team)
    rival = Team.objects.create(fpl_team_id="48292", team_name="Rival United")
    sync_url = reverse("rivals:teams.sync", args=[rival.pk])
    show_url = reverse("rivals:teams.show", args=[rival.pk])
    html = client.get(show_url).content.decode()
    assert sync_url not in html
    assert "Track rival" in html

    with patch("rivals.views.team_views.enqueue_team") as enqueue:
        response = client.post(sync_url, follow=True)
        enqueue.assert_called_once_with(rival.pk)  # Viewing the redirect only.
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/html")
    assert "Track this rival first to request updates." in response.content.decode()

    tracking = TrackedTeam.objects.create(user=user, team=rival)
    assert sync_url in client.get(show_url).content.decode()
    tracking.active = False
    tracking.save(update_fields=["active"])
    assert sync_url not in client.get(show_url).content.decode()
    assert (
        reverse("rivals:teams.sync", args=[own_team.pk])
        in client.get(reverse("rivals:teams.show", args=[own_team.pk])).content.decode()
    )


@pytest.mark.parametrize("quick", [True, False])
def test_comparison_of_own_team_explains_how_to_select_a_rival(
    client, team_pages, quick
):
    team, _ = team_pages
    name = "rivals:teams.compare.quick" if quick else "rivals:teams.compare"
    response = client.get(reverse(name, args=[team.pk]))
    if quick:
        assert response.status_code == 200
        assert b"Cannot compare your team with itself" in response.content
    else:
        assert response.url == reverse("rivals:teams.show", args=[team.pk])


def test_full_comparison_can_render_a_stored_week_when_live_data_is_missing(
    client, team_pages
):
    own, _ = team_pages
    rival = Team.objects.create(fpl_team_id="23", team_name="Rival")
    url = reverse("rivals:teams.compare", args=[rival.pk])
    with patch(
        "rivals.views.team_views.TeamAnalysisService.compare_teams",
        return_value={"error": "Data unavailable"},
    ), patch("rivals.services.weekly_briefing.briefing") as briefing:
        briefing.return_value = None
        assert client.get(url).url == reverse("rivals:teams.show", args=[rival.pk])
        briefing.return_value = {"gameweek": 8}
        response = client.get(url, {"week": "8"})
        assert response.status_code == 200
        assert response.context["brief"]["gameweek"] == 8
        assert response.context["my_team"] == own
        assert response.context["rival_team"] == rival


def test_recent_transfer_news_is_limited_to_relevant_players_and_last_week(
    client, team_pages
):
    from datetime import timedelta
    from django.utils import timezone
    from rivals.models import Player, Transfer

    own, _ = team_pages

    def player(pid, days):
        return Player.objects.create(
            fpl_id=pid,
            web_name=f"P{pid}",
            element_type=3,
            news="Injury update",
            news_added=timezone.now() - timedelta(days=days),
        )

    bought, sold, expired, unrelated = [
        player(pid, days) for pid, days in enumerate((1, 0, 8, 0), 1)
    ]
    Transfer.objects.create(team=own, gameweek=4, player_in=bought, player_out=sold)
    Transfer.objects.create(team=own, gameweek=3, player_in=expired)
    result = client.get(reverse("rivals:teams.transfers", args=[own.pk]))
    assert result.status_code == 200
    assert result.context["recent_news"] == [sold, bought]


def test_week_link_selects_both_historical_squads(client, team_pages):
    from rivals.services.team_analysis_service import TeamAnalysisService
    from unittest.mock import Mock, call

    own, _ = team_pages
    rival = Team.objects.create(fpl_team_id="23", team_name="Rival")
    api = Mock()
    api.fetch_team_picks.return_value = {"picks": [], "entry_history": {"bank": 0}}
    api.fetch_team_basic_info.return_value = {}
    service = TeamAnalysisService(api=api)
    service.bootstrap = {"elements": []}
    service.current_gw = 14
    ctx = dict(season="2026/27", scoring_gameweek=14, latest_checked_gameweek=13)
    with (
        patch("rivals.views.team_views.TeamAnalysisService", return_value=service),
        patch(
            "rivals.views.team_views.GameweekContextService.cached", return_value=ctx
        ),
        patch("rivals.services.weekly_briefing.enqueue_squad"),
    ):
        for query, week in [({"week": 12}, 12), ({}, 14)]:
            response = client.get(
                reverse("rivals:teams.compare", args=[rival.pk]), query
            )
            assert (
                response.context["brief"]["week"]
                == response.context["comparison"]["current_gameweek"]
                == week
            )
            assert api.fetch_team_picks.call_args_list[-2:] == [
                call(int(own.fpl_team_id), week),
                call(23, week),
            ]
