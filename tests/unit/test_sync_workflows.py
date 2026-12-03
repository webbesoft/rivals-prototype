from io import StringIO
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command, CommandError

from rivals.models import (
    GameweekData,
    MiniLeague,
    Player,
    SeasonHistory,
    Team,
    Transfer,
)
from rivals.services.fpl_api_service import FplApiService
from rivals.services.mini_league_sync_service import MiniLeagueSyncService
from rivals.services.team_sync_service import TeamSyncService
from rivals.services.transfer_player_association_service import (
    TransferPlayerAssociationService,
)
from tests.unit.test_architecture_epoch10 import full_player
from tests.unit.test_epoch3_squads import (
    api,
    manager,
    isolated_time_cache_and_network,
    NOW,
)


def test_sync_players_links_multiple_batches_without_overwriting_old_names(
    manager, api, monkeypatch
):
    season = manager.team.current_season
    api.fetch_bootstrap_static.return_value["elements"] = [full_player("New signing")]
    transfers = [
        Transfer.objects.create(
            team=manager.team,
            season=season,
            gameweek=gw,
            player_in_name="Player #1",
            player_out_name="Unresolved",
            player_out_fpl_id=9,
        )
        for gw in [1, 2]
    ]
    monkeypatch.setattr(TransferPlayerAssociationService, "BATCH_SIZE", 1)
    output = StringIO()
    with patch.object(
        FplApiService, "fetch_bootstrap_static", api.fetch_bootstrap_static
    ):
        assert call_command("sync_players", stdout=output) == "0"
        second = StringIO()
        assert call_command("sync_players", stdout=second) == "0"
    assert "New players: 1" in output.getvalue()
    assert "Associated 2 transfer records" in output.getvalue()
    assert "2 transfers couldn't be matched" in output.getvalue()
    assert "Updated players: 1" in second.getvalue()
    assert "Associated 0 transfer records" in second.getvalue()
    for transfer in transfers:
        transfer.refresh_from_db()
        assert transfer.player_in is not None
        assert transfer.player_in_name == transfer.player_in.web_name == "New signing"
        assert transfer.player_out is None and transfer.player_out_name == "Unresolved"


def test_sync_commands_surface_unavailable_upstream_data(manager):
    with patch.object(FplApiService, "fetch_bootstrap_static", return_value=None):
        output = StringIO()
        assert call_command("sync_players", stdout=output) == "1"
        assert "Player season unavailable" in output.getvalue()
        with pytest.raises(CommandError, match="final gameweek scores"):
            call_command("review_decisions")
    assert not Player.objects.exists()


def test_review_command_reports_empty_history_without_inventing_errors(manager, api):
    import json

    with patch.object(
        FplApiService, "fetch_bootstrap_static", api.fetch_bootstrap_static
    ):
        output = StringIO()
        call_command("review_decisions", stdout=output)
    assert json.loads(output.getvalue()) == {
        "completed_plans": 0,
        "updated_plans": 0,
        "mean_absolute_error": None,
        "mean_error": None,
    }


@pytest.mark.parametrize(
    "old_season, last_sync", [("2025/26", NOW), (None, NOW), (None, None)]
)
def test_first_sync_backfills_unclassified_records_without_changing_known_history(
    manager, api, old_season, last_sync
):
    team = manager.team
    team.current_season, team.last_synced_at = None, last_sync
    team.save()
    if old_season:
        SeasonHistory.objects.create(
            team=team, season_name=old_season, total_points=2100
        )
    legacy = GameweekData.objects.create(team=team, gameweek=8)
    move = Transfer.objects.create(team=team, gameweek=8)
    archived = GameweekData.objects.create(team=team, season="2024/25", gameweek=7)
    service = TeamSyncService(team)
    service.fpl_api_service = api
    assert not service.detect_and_handle_season_transition()
    for row in (legacy, move, archived, team):
        row.refresh_from_db()
    assert archived.season == "2024/25" and team.current_season == "2026/27"
    assert legacy.season == move.season == (old_season or "2026/27")


@pytest.mark.parametrize(
    "failed", [None, "profile", "history", "transfers", "picks", "exception"]
)
def test_full_team_sync_only_marks_complete_after_all_resources_succeed(
    manager, api, failed
):
    team = manager.team
    for p in api.fetch_bootstrap_static.return_value["elements"]:
        Player.objects.create(
            season=team.current_season,
            fpl_id=p["id"],
            web_name=p["web_name"],
            element_type=p["element_type"],
            now_cost=p["now_cost"],
        )
    if failed == "exception":
        api.fetch_team_basic_info.side_effect = ValueError("bad profile")
    elif failed:
        {
            "profile": api.fetch_team_basic_info,
            "history": api.fetch_team_history,
            "transfers": api.fetch_team_transfers,
            "picks": api.fetch_team_picks,
        }[failed].return_value = None
    service = TeamSyncService(team)
    service.fpl_api_service = api
    assert service.sync_full_data() == (failed is None)
    team.refresh_from_db()
    if failed:
        assert team.last_synced_at is None
    else:
        assert team.last_synced_at == NOW
        assert team.squad_histories.count() == 15
        assert team.gameweek_data.get().captain_name == "Player 1"
        assert team.gameweek_data.get().chip_name == "3xc"
        api.fetch_team_picks.assert_called_once()
        assert service.sync_full_data()
        assert team.squad_histories.count() == 15


@pytest.mark.parametrize(
    "payload, season, error",
    [
        (None, "2026/27", "League standings unavailable"),
        (
            {"is_complete": False, "incomplete_reason": "Missing page"},
            "2026/27",
            "Missing page",
        ),
        ({"is_complete": False}, "2026/27", "Incomplete league standings"),
        (
            {"league_info": {"name": "Unavailable season"}},
            None,
            "Current FPL season unavailable",
        ),
        (
            {
                "league_info": {"name": "Partial rename"},
                "standings": [
                    {
                        "entry": 4,
                        "entry_name": "New",
                        "player_name": "Manager",
                        "total": 100,
                        "rank": 1,
                    },
                    {"rank": 2},
                ],
            },
            "2026/27",
            "League contains unresolved teams",
        ),
    ],
)
def test_incomplete_league_sync_preserves_the_published_standings(
    db, payload, season, error
):
    league = MiniLeague.objects.create(
        fpl_league_id="12", name="Published", last_synced_at=NOW
    )
    own = Team.objects.create(fpl_team_id="9", team_name="Existing")
    league.mini_league_teams.create(team=own, current_rank=3, total_points=90)
    service = MiniLeagueSyncService(league)
    service.fpl_api_service = Mock(spec=FplApiService)
    service.fpl_api_service.fetch_mini_league.return_value = payload
    service.fpl_api_service.fetch_current_season.return_value = season
    assert not service.sync(require_complete=True)
    assert service.last_error == error
    league.refresh_from_db()
    assert (league.name, league.last_synced_at) == ("Published", NOW)
    assert list(league.mini_league_teams.values_list("team_id", "current_rank")) == [
        (own.pk, 3)
    ]
    assert not Team.objects.filter(fpl_team_id="4").exists()


@pytest.mark.parametrize(
    "events,fixtures,message",
    [
        ([], [], "events unavailable"),
        ([{"id": 1}], None, "fixtures unavailable"),
        ([{"id": 1}], [], "deadlines unavailable"),
    ],
)
def test_context_refresh_keeps_the_last_success_when_remote_inputs_are_incomplete(
    manager, api, events, fixtures, message, caplog
):
    from rivals.models import SyncState
    from rivals.tasks import refresh_resource

    state = SyncState.objects.get(key="context")
    state.status = "queued"
    state.save(update_fields=["status"])
    prior = state.payload
    api.fetch_bootstrap_static.return_value = {"events": events}
    api.fetch_fixtures_data.return_value = fixtures
    with patch("rivals.tasks.FplApiService", return_value=api):
        refresh_resource.now(state.key, state.generation)
    state.refresh_from_db()
    assert message in caplog.text and state.status == "error"
    assert state.last_success_at == NOW and state.payload == prior


@pytest.mark.parametrize(
    "kind", ["forecast_study", "forecast_labels", "forecast_sources"]
)
def test_forecast_jobs_wait_for_their_inputs_before_publishing(manager, api, kind):
    from rivals.models import SyncState
    from rivals.tasks import refresh_resource
    from rivals.services.fpl_snapshot_service import publish_snapshots

    state = SyncState.objects.create(key=kind, kind=kind, generation=1, status="queued")
    refresh_resource.now(kind, 1)
    state.refresh_from_db()
    if kind == "forecast_study":
        assert state.status == "pending" and state.failures == 0
        assert not state.last_success_at
        return
    assert state.status == "error" and state.failures == 1
    assert state.next_attempt_at is not None and state.next_attempt_at > NOW
    publish_snapshots({"bootstrap": api.fetch_bootstrap_static(), "fixtures": []})
    state.status = "queued"
    state.save(update_fields=["status"])
    with (
        patch("rivals.services.forecast_study.sources.COMPETITIONS", ()),
        patch("rivals.services.forecast_study.sources.requests.get") as fetch,
    ):
        fetch.return_value.content = b"Div,HomeTeam,AwayTeam\n"
        refresh_resource.now(kind, 1)
    state.refresh_from_db()
    assert state.status == "ok" and state.last_success_at == NOW and state.failures == 0
    if kind == "forecast_labels":
        assert state.payload["reviewed"] == 0
        fetch.assert_not_called()
    else:
        assert state.payload["market"] == 0 and state.payload["unavailable"] == []
        fetch.assert_called_once()
