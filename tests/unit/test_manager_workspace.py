from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.urls import reverse

from rivals.models import (
    DecisionRecord,
    FplSnapshot,
    GameweekData,
    LeagueRankSnapshot,
    MiniLeague,
    Team,
    TrackedTeam,
    UserMiniLeague,
    SeasonRankGoal,
    SquadHistory,
    SyncState,
    TeamPlanningInput,
)
from rivals.services.decision_engine import DecisionEngine
from rivals.services.transfer_evidence import comparison
from rivals.services.weekly_briefing import player_review, explain_gap, weekly_reviews
from tests.unit.test_decision_engine import api, isolated, manager, NOW, form_data


def login(client, manager):
    manager.fpl_id = manager.team.fpl_team_id
    manager.is_verified = True
    manager.save(update_fields=["fpl_id", "is_verified"])
    client.force_login(manager)


def test_preview_save_roll_and_reselect(client, manager, api):
    login(client, manager)
    engine = DecisionEngine(manager, api).load()
    payload = dict(form_data(engine), out_1=8, in_1=18, out_2=3, in_2=17)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        preview = client.post(reverse("rivals:decisions.workspace"), payload)
        route = preview.context["outlook_route"]
        assert route["key"] == "3:17,8:18"
        assert not TeamPlanningInput.objects.get().active_decision_id
        for week, line in zip(
            preview.context["route_weeks"], route["lineups"], strict=True
        ):
            players = [p for row in week["rows"] for p in row["players"]] + week[
                "bench"
            ]
            assert {p["id"] for p in players if p["incoming"]} == {17, 18}
            assert {p["id"] for p in players} == set(route["ids"])
            assert week["points"] == round(line["points"], 1)
        assert "Use this plan" in preview.content.decode()
        confirm = client.post(
            reverse("rivals:decisions.save"), {"choice": route["save_token"]}
        )
        assert confirm.url == reverse("rivals:decisions")
        saved = TeamPlanningInput.objects.get().active_decision
        SyncState.objects.update_or_create(
            key="context",
            defaults={
                "kind": "context",
                "payload": {
                    "events": api.fetch_bootstrap_static.return_value["events"]
                },
            },
        )
        overview = client.get(
            reverse("rivals:decisions.overview"), {"surface": "squad"}
        )
        assert overview.context["window_summary"]["first"][
            "captain_name"
        ] == engine.name(route["lineups"][0]["captain"])
        assert (
            overview.context["window_summary"]["first"]["points"]
            == route["immediate"]["points"]
        )
        assert b"Saved plan" in overview.content
        assert (
            client.get(reverse("rivals:decisions.preview")).context["outlook_route"][
                "key"
            ]
            == route["key"]
        )
        summary = client.get(reverse("rivals:decisions.summary"))
        assert summary.context["outlook_route"]["key"] == route["key"]
        assert "Compare transfer paths" in summary.content.decode()
        recommended = summary.context["report"]["best"]
        if recommended["key"] == route["key"]:
            assert "Your plan matches the RivalSpy recommendation" in summary.content.decode()
        else:
            assert "RivalSpy recommendation</strong>" in summary.content.decode()
            for move in recommended["moves"]:
                assert f'{move["out_name"]} → {move["in_name"]}' in summary.content.decode()
        hold = preview.context["report"]["baseline"]
        client.post(reverse("rivals:decisions.save"), {"choice": hold["save_token"]})
        assert (
            client.get(reverse("rivals:decisions.summary")).context["outlook_route"][
                "key"
            ]
            == "hold"
        )
        held = client.get(reverse("rivals:decisions.preview")).context["route_weeks"][0]
        held_ids = [p["id"] for row in held["rows"] for p in row["players"]]
        assert set(held_ids) | {p["id"] for p in held["bench"]} == set(engine.public_ids)
        assert saved is not None
        client.post(reverse("rivals:decisions.select", args=[saved.pk]))
        assert TeamPlanningInput.objects.get().active_decision_id == saved.pk
        reopened = client.get(reverse("rivals:decisions.preview"))
        assert reopened.context["outlook_route"]["ids"] == route["ids"]
        assert DecisionRecord.objects.count() == 2


def test_saved_deferred_move_applies_at_its_deadline(client, manager, api):
    from rivals.services.saved_window import activate_record, selected_decision

    login(client, manager)
    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=10,
        fingerprint="transfer-for-gw11",
        snapshot={"chosen": {"deferred_week": 11, "moves": [{"out": 8, "in": 18}]}},
    )
    activate_record(record)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        preview = client.get(reverse("rivals:decisions.preview"))
        first = preview.context["route_weeks"][0]
        players = [p["id"] for row in first["rows"] for p in row["players"]] + [
            p["id"] for p in first["bench"]
        ]
        assert first["gameweek"] == 11 and 18 in players and 8 not in players
        assert client.post(
            reverse("rivals:decisions.select", args=[record.pk])
        ).url == reverse("rivals:decisions")
    assert TeamPlanningInput.objects.get(gameweek=11).active_decision_id == record.pk
    assert selected_decision(manager, record.season, 12) is None


def test_target_and_weekly_review(client, manager, api):
    login(client, manager)
    season = "2026/27"
    api.fetch_bootstrap_static.return_value["events"].append(
        {
            "id": 9,
            "deadline_time": "2026-11-01T12:00:00Z",
            "finished": True,
            "data_checked": True,
        }
    )
    league = MiniLeague.objects.create(fpl_league_id="7", name="Office league")
    UserMiniLeague.objects.create(user=manager, mini_league=league)
    LeagueRankSnapshot.objects.create(
        team=manager.team,
        season=season,
        gameweek=9,
        current_rank=5,
        previous_rank=7,
        total_points=485,
        mini_league=league,
    )
    rival = Team.objects.create(fpl_team_id="202", team_name="The Visitors")
    TrackedTeam.objects.create(user=manager, team=rival)
    GameweekData.objects.create(team=rival, season=season, gameweek=10, points=50)
    SyncState.objects.create(
        key="context",
        kind="context",
        payload={"events": api.fetch_bootstrap_static.return_value["events"]},
    )
    GameweekData.objects.create(
        team=manager.team, season=season, gameweek=9, overall_rank=220000
    )
    GameweekData.objects.create(
        team=manager.team,
        season=season,
        gameweek=10,
        overall_rank=200000,
        points=53,
        event_transfers_cost=4,
    )
    client.post(reverse("rivals:rank-goal"), {"rank": "250000", "season": season})
    assert SeasonRankGoal.objects.get().rank == 250000
    page = client.get(reverse("rivals:dashboard"))
    assert page.context["brief"]["goal_gap"] == -50000
    assert page.context["brief"]["mine"]["movement"] == 20000
    assert page.context["brief"]["mine"]["net"] == 49
    assert "50,000 places inside target" in page.content.decode()
    assert "GW10 pending" in page.content.decode()
    assert page.context["brief"]["rivals"][0]["gap"]["swing"] == -1
    previous = client.get(reverse("rivals:dashboard"), {"week": 9})
    assert previous.context["brief"]["final"] and previous.context["brief"]["week"] == 9
    assert previous.context["brief"]["leagues"][0][1].rank_change == 2


def test_weekly_review_uses_newer_live_points_for_provisional_picks(manager):
    team = manager.team
    week = dict(team=team, season="2026/27", gameweek=16)
    GameweekData.objects.create(**week, points=81, bench_points=19)
    positions = [1, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 1, 3, 2, 2]
    points = [6, 14, 6, 10, 2, 2, 8, 3, 2, 2, 13, 0, 16, 0, 3]
    SquadHistory.objects.bulk_create(
        [
            SquadHistory(
                **week,
                position=i,
                player_fpl_id=i,
                element_type=pos,
                player_cost=50,
                player_name={2: "De Cuyper", 5: "Gibbs-White", 13: "Gomez"}.get(
                    i, str(i)
                ),
                multiplier=2 if i == 11 else int(i <= 11),
                gameweek_points=0 if i in (2, 13, 15) else points[i - 1],
                gameweek_minutes=0 if i in (2, 13, 14, 15) else 90,
            )
            for i, pos in enumerate(positions, 1)
        ]
    )
    picks = SquadHistory.objects.filter(**week)
    picks.update(updated_at=NOW - timedelta(days=3))

    def overview():
        return weekly_reviews([team], "2026/27", 16, [])[0]

    pending = overview()
    assert pending["net"] == 81 and not pending["complete"]
    assert "bench_note" not in pending and "armband_gain" not in pending

    live = FplSnapshot.objects.create(
        key="live:2026/27:16",
        updated_at=NOW,
        expires_at=NOW + timedelta(minutes=2),
        payload={
            "elements": [
                {
                    "id": i,
                    "stats": {"total_points": score, "minutes": 90 if i != 14 else 0},
                }
                for i, score in enumerate(points, 1)
            ]
        },
    )
    review = overview()
    assert review["swap"] == ("Gomez", "Gibbs-White", 14, 1)
    assert review["contributors"][1] == ("De Cuyper", 14)
    assert review["armband_gain"] == 1
    assert sum(score for _, score in review["scores"].values()) == 81
    assert picks.get(position=13).gameweek_points == 0

    # The starting XI can already match the total while the bench is still stale.
    picks.filter(position=2).update(gameweek_points=14, gameweek_minutes=86)
    del live.payload["elements"][12]["stats"]["minutes"]
    live.save()
    assert not overview()["complete"]


def test_shared_captain_hits_and_bench_review():
    positions = [1, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 1, 2, 2, 3]
    rows = [
        SimpleNamespace(
            player_fpl_id=i,
            position=i + 1,
            points_final=True,
            player_name=f"P{i}",
            gameweek_points=1,
            gameweek_minutes=90,
            multiplier=int(i < 11),
            element_type=k,
            updated_at=NOW,
        )
        for i, k in enumerate(positions)
    ]
    rows[0].multiplier = 3
    rows[11].gameweek_points = 5
    mine = player_review(rows)
    assert mine["swap"] == ("P11", "P0", 12, 3)
    mine.update(net=9, history=SimpleNamespace(event_transfers_cost=4))
    rows[0].multiplier = 2
    rival = player_review(rows)
    rival.update(net=12, history=SimpleNamespace(event_transfers_cost=0))
    assert explain_gap(mine, rival) == {
        "swing": -3,
        "diffs": [("P0", 1, 3, 2)],
        "hits": -4,
    }
    for r in rows:
        r.multiplier = max(1, r.multiplier)
    assert player_review(rows)["bench_note"] == "All bench points counted."


def test_player_evidence_matches_published_history(client, manager, api):
    login(client, manager)
    for player in api.fetch_bootstrap_static.return_value["elements"]:
        player.update(starts=10, expected_goal_involvements="2.3", total_points=31)
    api.fetch_fixtures_data.return_value.append(
        {
            "id": 800,
            "event": 9,
            "finished": True,
            "team_h": 3,
            "team_a": 4,
            "team_h_score": 3,
            "team_a_score": 1,
        }
    )

    FplSnapshot.objects.create(
        key="element:2026/27:8",
        updated_at=NOW,
        expires_at=NOW + timedelta(hours=1),
        payload={
            "history": [
                {
                    "fixture": 800,
                    "opponent_team": 4,
                    "minutes": 77,
                    "total_points": 8,
                    "starts": 1,
                }
            ]
        },
    )
    engine = DecisionEngine(manager, api).load()
    engine.prepare(engine.inputs())
    outgoing, incoming = comparison(engine, 8, 18)
    match = outgoing["fixtures"][0]["matches"][0]
    assert (
        match["season"],
        match["recent"],
        match["appearances"],
        match["minutes"],
        match["returns"],
    ) == (3, 3, 1, 77, 8)
    assert incoming["history"] == []
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        page = client.get(reverse("rivals:decisions.players", args=[8, 18]))
        assert "77 min, 8 FPL pts" in page.content.decode()
        assert page.content.decode().count("<polygon") == 2
        solo = client.get(reverse("rivals:decisions.player", args=[8]))
        assert (
            solo.status_code == 200 and 'id="fixture-8-11-1"' in solo.content.decode()
        )
        assert len(solo.context["profiles"]) == 1


def test_saved_route_keeps_captain_and_bench_and_expires_on_squad_change(
    client, manager, api
):
    login(client, manager)
    engine = DecisionEngine(manager, api).load()
    lineup = {"xi": [1, 4, 5, 6, 8, 9, 10, 11, 13, 14, 15], "captain": 8, "vice": 1}
    planning = TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        squad_ids=engine.public_ids,
        planned_lineup=lineup,
    )
    payload = dict(
        form_data(engine), free_transfers=1, out_1=8, in_1=18, out_2=3, in_2=17
    )
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        preview = client.post(reverse("rivals:decisions.workspace"), payload)
        option = preview.context["outlook_route"]
        week = preview.context["route_weeks"][0]
        assert option["hits"] == 4 and option["lineups"][0]["captain"] == 18
        assert 17 in {p["id"] for p in week["bench"]}
        assert option["immediate"]["points"] == round(
            option["lineups"][0]["points"] - 4, 1
        )
        client.post(reverse("rivals:decisions.save"), {"choice": option["save_token"]})
        TeamPlanningInput.objects.filter(pk=planning.pk).update(
            squad_ids=[18 if pid == 8 else pid for pid in engine.public_ids]
        )
        reload = client.get(reverse("rivals:decisions.summary"))
        assert "no longer fits" in reload.content.decode()
        reopened = client.get(reverse("rivals:decisions.preview"))
        pitch = reopened.context["route_weeks"][0]
        assert {p["id"] for row in pitch["rows"] for p in row["players"]} == set(
            option["lineups"][0]["xi"]
        )
        assert {p["id"] for p in pitch["bench"]} == set(option["ids"]) - set(
            option["lineups"][0]["xi"]
        )
        assert DecisionRecord.objects.get().snapshot["chosen"]["key"] == option["key"]


def test_route_pitch_has_substitution_controls(client, manager, api):
    login(client, manager)
    engine = DecisionEngine(manager, api).load()
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        response = client.post(
            reverse("rivals:decisions.workspace"),
            dict(form_data(engine), out_1=8, in_1=18),
        )
        route = (
            response.content.decode()
            .split('<div class="route-pitch">')[1]
            .split('<div class="hold-pitch">')[0]
        )
        assert route.count("data-lineup-select") == 15
        assert 'data-lineup-player="18" data-lineup-slot="8"' in route
        assert 'form="route-planned-lineup-form"' in route
        line = response.context["outlook_route"]["lineups"][0]
        starters = list(line["xi"])
        keeper = next(pid for pid in starters if pid in (1, 2))
        other_keeper = 3 - keeper
        starters[starters.index(keeper)] = other_keeper
        if 18 not in starters:
            midfielder = next(
                pid for pid in starters if engine.players[pid]["element_type"] == 3
            )
            starters[starters.index(midfielder)] = 18
        payload = {
            "gameweek": 11,
            "season": "2026/27",
            "mode": "planned",
            "preview_route": "8:18",
            "starters": [8 if pid == 18 else pid for pid in starters],
            "captain": 8,
            "vice": other_keeper,
        }
        edited = client.post(reverse("rivals:decisions.lineup"), payload)
        chosen = edited.context["outlook_route"]
        assert set(chosen["lineups"][0]["xi"]) == set(starters)
        assert chosen["lineups"][0]["captain"] == 18
        assert chosen["lineups"][0]["vice"] == other_keeper
        assert not TeamPlanningInput.objects.get().active_decision_id
        assert "?results=1&amp;preview_route=8%3A18" in edited.content.decode()
        results = client.get(
            reverse("rivals:decisions.workspace"),
            {"results": "1", "preview_route": chosen["key"]},
        )
        assert "Use this plan" in results.content.decode()
        route = results.context["outlook_route"]
        assert route["key"] == chosen["key"]
        client.post(reverse("rivals:decisions.save"), {"choice": route["save_token"]})
        reopened = client.get(reverse("rivals:decisions.preview"))
        assert reopened.context["outlook_route"]["lineups"][0] == chosen["lineups"][0]


def test_edit_inactive_transfer_plan_stays_private_until_save(client, manager, api):
    login(client, manager)
    engine = DecisionEngine(manager, api).load()
    url = reverse("rivals:decisions.workspace")
    payload = dict(form_data(engine), out_1=8, in_1=18)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        report = client.post(url, payload).context["report"]
        route = report["manual"]
        client.post(reverse("rivals:decisions.save"), {"choice": route["save_token"]})
        source = TeamPlanningInput.objects.get().active_decision
        client.post(
            reverse("rivals:decisions.save"),
            {"choice": report["baseline"]["save_token"]},
        )
        active = TeamPlanningInput.objects.get().active_decision
        edit = client.get(url, {"editor": 1, "plan": source.pk})
        assert edit.context["form"]["out_1"].value() == 8
        assert edit.context["form"]["in_1"].value() == 18
        assert TeamPlanningInput.objects.get().active_decision_id == active.pk

        payload.update(
            plan=source.pk,
            revision=source.fingerprint,
            edit_state=edit.context["edit_state"],
            out_1=3,
            in_1=17,
        )
        preview = client.post(url, payload)
        assert preview.context["edit_preview"]["key"] == "3:17"
        assert TeamPlanningInput.objects.get().manual_moves == [[8, 18]]
        assert TeamPlanningInput.objects.get().active_decision_id == active.pk

        stale = client.post(url, {**payload, "revision": "old", "edit_action": "save"})
        assert "changed" in stale.context["decision_error"]
        assert TeamPlanningInput.objects.get().active_decision_id == active.pk
        saved = client.post(url, {**payload, "edit_action": "save"})
        assert saved.url == reverse("rivals:decisions")
        source.refresh_from_db()
        assert TeamPlanningInput.objects.get().active_decision_id == source.pk
        assert source.snapshot["chosen"]["key"] == "3:17"
        assert source.snapshot["revisions"][0]["chosen"]["key"] == "8:18"
        assert DecisionRecord.objects.count() == 2
        assert client.get(url, {"editor": 1, "plan": 999999}).status_code == 404
