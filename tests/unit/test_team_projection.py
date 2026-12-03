import pytest

from rivals.models import GameweekData, MiniLeague, Team
from rivals.services.projection_service import ProjectionService


@pytest.mark.parametrize(
    ("points", "rank"),
    [(3000, 1), (2750, 250), (2700, 500), (1200, 10_500_000), (0, 11_500_000)],
)
def test_final_rank_interpolates_between_benchmarks_and_caps_extremes(points, rank):
    assert ProjectionService.points_to_overall_rank(points) == rank


@pytest.mark.parametrize(
    ("rank", "tier"),
    [
        (1000, "Top 1k"),
        (1001, "Top 10k"),
        (10_001, "Top 50k"),
        (50_001, "Top 100k"),
        (100_001, "Top 250k"),
        (250_001, "Top 500k"),
        (500_001, "Top 1M"),
        (1_000_001, "Top 2M"),
        (2_000_001, "Top 5M"),
        (5_000_001, "Top 10M"),
    ],
)
def test_rank_tier_boundaries(rank, tier):
    assert ProjectionService.get_rank_tier_label(rank) == tier


@pytest.mark.django_db
def test_season_projection_distinguishes_missing_context_preseason_and_final_points():
    team = Team.objects.create(fpl_team_id="42", current_season="2026/27")
    service = ProjectionService(context={"scoring_gameweek": None})
    assert service.project_team_finish(team) == {}
    preseason = service.project_team_finish(team, current_gw=1)
    assert preseason["projected_points"] == 52 * 38
    assert preseason["remaining_gameweeks"] == 38
    assert preseason["current_overall_rank"] is None

    team.current_total_points = 2180
    team.current_overall_rank = 500_000
    GameweekData.objects.bulk_create(
        [
            GameweekData(
                team=team, gameweek=week, season=team.current_season, points=50
            )
            for week in range(1, 39)
        ]
    )
    final = service.project_team_finish(team)
    assert final["season_completed"] and final["remaining_gameweeks"] == 0
    assert (
        final["projected_points_min"]
        == final["projected_points"]
        == final["projected_points_max"]
        == 2180
    )
    assert (
        final["projected_rank_min"]
        == final["projected_overall_rank"]
        == final["projected_rank_max"]
        == 500_000
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("rank", "trajectory"), [(1, "falling"), (11_500_000, "rising")]
)
def test_projection_blends_current_season_and_last_five_scores(rank, trajectory):
    team = Team.objects.create(
        fpl_team_id="42",
        current_season="2026/27",
        current_total_points=300,
        current_overall_rank=rank,
    )
    for week, score in enumerate([0, 60, 60, 60, 60, 60], 1):
        GameweekData.objects.create(
            team=team, season=team.current_season, gameweek=week, points=score
        )
    GameweekData.objects.create(team=team, season="2025/26", gameweek=38, points=120)
    result = ProjectionService().project_team_finish(team)
    assert result["completed_gameweeks"] == 6
    assert (result["season_ppg"], result["recent_ppg"], result["projected_ppg"]) == (
        50,
        60,
        54,
    )
    assert result["projected_points"] == 300 + 32 * 54
    assert (
        result["projected_rank_min"]
        <= result["projected_overall_rank"]
        <= result["projected_rank_max"]
    )
    assert result["rank_trajectory"] == trajectory


@pytest.mark.django_db
def test_summary_and_oversized_leagues_do_not_project_partial_standings(settings):
    settings.LEAGUE_FULL_IMPORT_LIMIT = 1
    league = MiniLeague.objects.create(name="Friends", fpl_league_id="77")
    teams = [Team.objects.create(fpl_team_id=str(n)) for n in (710, 720)]
    for rank, team in enumerate(teams, 1):
        league.mini_league_teams.create(team=team, current_rank=rank, total_points=50)
    service = ProjectionService(context={"season": "2026/27", "scoring_gameweek": 3})
    result = service.project_mini_league(league)
    assert (
        result["partial"] and result["total_teams"] is None and not result["standings"]
    )
    league.rank_count = 4_000
    result = service.project_mini_league(league)
    assert (
        result["partial"] and result["total_teams"] == 4_000 and not result["standings"]
    )
    assert service.get_team_mini_league_summary(teams[0], league) is None
    assert service.get_team_mini_league_summary(teams[0], league, standings=[]) is None


@pytest.mark.django_db
def test_before_the_first_gameweek_league_projection_is_empty():
    league = MiniLeague.objects.create(name="New League", fpl_league_id="78")
    team = Team.objects.create(fpl_team_id="711")
    service = ProjectionService(context={"season": "2026/27", "scoring_gameweek": None})
    assert service.project_mini_league(league) == {
        "league_id": league.pk,
        "standings": [],
        "total_teams": 0,
    }
    assert service.get_team_mini_league_summary(team, league) is None


@pytest.mark.django_db
def test_legacy_squad_uses_its_stored_scores_when_the_season_is_unknown():
    season_points = 60 * 38
    rank = ProjectionService.points_to_overall_rank(season_points)
    team = Team.objects.create(
        fpl_team_id="712", current_total_points=120, current_overall_rank=rank
    )
    for week in (1, 2):
        GameweekData.objects.create(team=team, gameweek=week, points=60)
    result = ProjectionService().project_team_finish(team)
    assert (
        result["completed_gameweeks"] == 2
        and result["projected_points"] == season_points
    )
    assert result["rank_trajectory"] == "steady" and result["rank_change"] == 0
