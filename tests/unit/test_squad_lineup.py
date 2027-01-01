from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from rivals.models import DecisionRecord, SyncState, Team, TeamPlanningInput
from rivals.services.decision_engine import DecisionEngine
from rivals.services.saved_window import save_path
from rivals.services.window_planner import BOOST, FREE_HIT, WindowPlanner, freeze_window
from rivals.services.window_results import compute_window
from tests.unit.test_decision_engine import api, isolated, manager
from tests.unit.test_manager_workspace import login
from tests.unit.test_planned_lineup import lineup_post, planned
from tests.unit.test_window_planner import current_history


def test_my_squad_defaults_and_history_links(client, manager, api):
    login(client, manager)
    events = deepcopy(api.fetch_bootstrap_static.return_value["events"])
    live = next(e for e in events if e["id"] == 10)
    live["finished"] = False
    state = SyncState.objects.create(
        key="context", kind="context", payload={"events": events}
    )
    url = reverse("rivals:teams.show", args=[manager.team_id])
    assert client.get(url).context["squad_view"] == "points"
    assert client.get(url, {"view": "next"}).context["squad_view"] == "next"
    live["finished"] = True
    state.save()
    assert client.get(url).context["squad_view"] == "next"
    assert (
        client.get(url, {"gameweek": 10, "view": "next"}).context["squad_view"]
        == "points"
    )
    assert client.get(url, {"view": "points"}).context["squad_view"] == "points"
    state.payload = {"events": [live]}
    state.save()
    assert client.get(url).context["squad_view"] == "points"
    rival = Team.objects.create(fpl_team_id="777", team_name="Rival")
    html = client.get(
        reverse("rivals:teams.show", args=[rival.pk]), {"view": "next"}
    ).content
    assert b"squad-history-panel" in html and b"squad-next" not in html


@pytest.mark.parametrize("chip", ["", BOOST, FREE_HIT])
def test_saved_xi_survives_plan_revision_and_worker_replay(
    client, manager, api, current_history, chip
):
    login(client, manager)
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        selling_prices={str(p): 50 for p in range(1, 16)},
    )
    hx = {"HTTP_HX_REQUEST": "true"}
    url = reverse("rivals:teams.next_xi")
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        engine = DecisionEngine(manager).load()
        frame = freeze_window(engine)
        solver = WindowPlanner(frame)
        hold = solver.search(hold=True)[0]
        rows = [
            {"gameweek": w, "moves": [], "chip": "", "ids": frame["ids"]}
            for w in frame["weeks"]
        ]
        ids = [18 if p == 8 else p for p in frame["ids"]]
        rows[0].update(
            ids=ids, chip=chip, moves=[] if chip == FREE_HIT else [{"out": 8, "in": 18}]
        )
        option = solver.describe(solver.replay(rows), hold)
        record = save_path(
            manager,
            frame,
            option,
            solver.describe(hold, hold),
            "initial",
            engine.model_info(),
            engine.inputs(),
        )
        before = client.get(url, **hx)
        assert before.content.count(b"data-lineup-select") == 15
        assert (
            b'data-lineup-player="18"' in before.content
            and b'data-lineup-player="8"' not in before.content
        )
        pick = planned()
        pick.update(xi=[18 if p == 8 else p for p in pick["xi"]], captain=18)
        post = lineup_post(pick, squad_revision=before.context["squad_revision"])
        saved = client.post(url, post, **hx)
        assert b"Lineup saved to RivalSpy." in saved.content
        record.refresh_from_db()
        assert len(record.snapshot["revisions"]) == 1
        row = record.snapshot["window"]["rows"][0]
        assert (row["xi"], row["captain"], row["vice"]) == (pick["xi"], 18, 13)
        assert [(r["moves"], r["chip"]) for r in record.snapshot["window"]["rows"]] == [
            (r["moves"], r["chip"]) for r in option["rows"]
        ]
        assert not TeamPlanningInput.objects.get(user=manager).planned_lineup
        assert not client.get(url, **hx).context.get("lineup_error")
        stale = client.post(url, post, **hx)
        assert b"Review the current XI" in stale.content
        assert compute_window(manager.pk, lambda: None)
        pitch = client.get(reverse("rivals:decisions.preview"))
        assert pitch.context["active_week"]["xi"] == pick["xi"]
        assert pitch.context["active_week"]["vice"] == 13
        assert (
            pitch.context["route_weeks"][0]["points"]
            == saved.context["planner_weeks"][0]["points"]
        )
        assert b"Edit GW11 XI" in pitch.content


def test_unsaved_and_legacy_hold_lineups_have_separate_saves(client, manager, api):
    login(client, manager)
    url = reverse("rivals:teams.next_xi")
    hx = {"HTTP_HX_REQUEST": "true"}
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        response = client.get(url, **hx)
        post = lineup_post(squad_revision=response.context["squad_revision"])
        response = client.post(url, post, **hx)
        assert b"Lineup saved to RivalSpy." in response.content
        workspace = client.get(reverse("rivals:decisions.workspace"))
        choice = next(
            r for r in workspace.context["report"]["options"] if not r["moves"]
        )
        client.post(reverse("rivals:decisions.save"), {"choice": choice["save_token"]})
        assert b"Review the current XI" in client.post(url, post, **hx).content
        before = client.get(url, **hx)
        response = client.post(
            url,
            {**post, "captain": 1, "squad_revision": before.context["squad_revision"]},
            **hx,
        )
        assert b"Lineup saved to RivalSpy." in response.content
        assert (
            DecisionRecord.objects.get().snapshot["chosen"]["lineups"][0]["captain"]
            == 1
        )
        assert (
            TeamPlanningInput.objects.get().planned_lineup["captain"]
            == planned()["captain"]
        )
        assert client.get(url, **hx).context["lineup_form"].initial["captain"] == 1
        old = client.get(url, **hx).context["squad_revision"]
        api.fetch_team_picks.return_value = {
            "picks": [{"element": p} for p in range(1, 16)]
        }
        with patch(
            "django.utils.timezone.now", return_value=timezone.now() + timedelta(days=8)
        ):
            later = client.post(url, {**post, "squad_revision": old}, **hx)
            assert b"Lineup saved to RivalSpy." not in later.content
        assert (
            DecisionRecord.objects.get().snapshot["chosen"]["lineups"][0]["captain"]
            == 1
        )


def test_legacy_transfer_edits_and_rejects_a_conflicting_plan(client, manager, api):
    from tests.unit.test_decision_engine import form_data

    login(client, manager)
    hx = {"HTTP_HX_REQUEST": "true"}
    url = reverse("rivals:teams.next_xi")
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        engine = DecisionEngine(manager, api).load()
        compared = client.post(
            reverse("rivals:decisions.workspace"),
            dict(form_data(engine), out_1=8, in_1=18),
        )
        client.post(
            reverse("rivals:decisions.save"),
            {"choice": compared.context["outlook_route"]["save_token"]},
        )
        old = client.get(url, **hx)
        assert b'data-lineup-player="18" data-lineup-slot="18"' in old.content
        pick = planned()
        pick.update(xi=[18 if p == 8 else p for p in pick["xi"]], captain=18)
        post = lineup_post(pick, squad_revision=old.context["squad_revision"])
        invalid = client.post(url, {**post, "captain": 8}, **hx)
        assert (
            b"Lineup not saved" in invalid.content
            and not DecisionRecord.objects.get().snapshot.get("picked_gameweek")
        )
        saved = client.post(url, post, **hx)
        assert b"Lineup saved to RivalSpy." in saved.content
        expected = saved.context["planner_weeks"][0]
        refreshed = client.get(reverse("rivals:decisions.preview")).context[
            "route_weeks"
        ][0]
        assert refreshed["points"] == expected["points"]
        assert [
            p["id"]
            for row in refreshed["rows"]
            for p in row["players"]
            if p["is_captain"]
        ] == [18]
        TeamPlanningInput.objects.update(
            squad_ids=[18 if p == 8 else p for p in engine.public_ids]
        )
        stale = client.get(url, **hx)
        assert (
            b"Review transfers" in stale.content
            and b"data-lineup-select" not in stale.content
        )
        assert b"Player 18" in stale.content


def test_full_page_save_and_forecast_outages(client, manager, api):
    login(client, manager)
    url = reverse("rivals:teams.next_xi")
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        page = client.get(url)
        response = client.post(
            url, lineup_post(squad_revision=page.context["squad_revision"]), follow=True
        )
        assert response.context["squad_view"] == "next"
        assert b"Lineup saved to RivalSpy." in response.content
        for error, expected in [
            (ValueError("Waiting for player data."), b"Waiting for player data"),
            (TimeoutError(), b"temporarily unavailable"),
        ]:
            with patch.object(DecisionEngine, "preview", side_effect=error):
                assert expected in client.get(url, HTTP_HX_REQUEST="true").content
        assert TeamPlanningInput.objects.get(user=manager).planned_lineup == planned()


@pytest.mark.parametrize("change", ["deadline", "revision"])
def test_a_legacy_plan_changing_while_the_forecast_runs_is_not_overwritten(
    client, manager, api, change
):
    login(client, manager)
    url = reverse("rivals:teams.next_xi")
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        workspace = client.get(reverse("rivals:decisions.workspace"))
        hold = next(r for r in workspace.context["report"]["options"] if not r["moves"])
        client.post(reverse("rivals:decisions.save"), {"choice": hold["save_token"]})
        original = DecisionRecord.objects.get().snapshot
        page = client.get(url, HTTP_HX_REQUEST="true")
        report = DecisionEngine.report

        def changed(engine):
            value = report(engine)
            if change == "deadline":
                engine.context["next_deadline"] = timezone.now()
            else:
                DecisionRecord.objects.update(fingerprint="replacement")
            return value

        with patch.object(DecisionEngine, "report", changed):
            response = client.post(
                url,
                lineup_post(squad_revision=page.context["squad_revision"]),
                HTTP_HX_REQUEST="true",
            )
        assert (
            b"deadline has passed" if change == "deadline" else b"plan changed"
        ) in response.content
        assert DecisionRecord.objects.get().snapshot == original


def test_changing_chip_availability_reprices_hold_and_protects_an_invalid_plan(
    client, manager, api, current_history
):
    from rivals.services.saved_window import revise_window_xi

    login(client, manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        engine = DecisionEngine(manager).load()
        frame = freeze_window(engine)
        solver = WindowPlanner(frame)
        rows = [
            {"gameweek": w, "moves": [], "chip": "", "ids": frame["ids"]}
            for w in frame["weeks"]
        ]
        path = solver.replay(rows)
        hold = solver.replay([{**rows[0], "chip": BOOST}, *rows[1:]])
        record = save_path(
            manager,
            frame,
            solver.describe(path, hold),
            solver.describe(hold, hold),
            "original",
            engine.model_info(),
            engine.inputs(),
        )
        current_history.chip_name = BOOST
        current_history.save(update_fields=["chip_name"])
        _, revised, baseline = revise_window_xi(engine, record, frame["ids"], planned())
        assert revised["rows"][0]["vice"] == planned()["vice"]
        assert all(row["chip"] != BOOST for row in baseline["rows"])
        record.snapshot["window"]["rows"][0]["chip"] = BOOST
        with pytest.raises(ValueError, match="no longer fit"):
            revise_window_xi(engine, record, frame["ids"], planned())


@pytest.mark.parametrize("refreshed", [False, True])
def test_next_xi_ignores_stale_players_from_an_old_plan(
    client, manager, api, current_history, refreshed
):
    login(client, manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        engine = DecisionEngine(manager).load()
        frame = freeze_window(engine)
        frame["ids"] = [18 if p == 8 else p for p in frame["ids"]]
        solver = WindowPlanner(frame)
        hold = solver.search(hold=True)[0]
        rows = solver.describe(hold, hold)["rows"]
        previous = [17 if p == 3 else p for p in rows[0]["ids"]]
        rows.insert(0, {**rows[0], "gameweek": 10, "ids": previous})
        rows[1]["moves"] = [{"out": 17, "in": 3}]
        DecisionRecord.objects.create(
            user=manager,
            team=manager.team,
            season="2026/27",
            gameweek=10,
            snapshot={"window": {"rows": rows}},
        )
        if refreshed:
            assert compute_window(manager.pk, lambda: None)
        response = client.get(reverse("rivals:teams.next_xi"), HTTP_HX_REQUEST="true")
        assert b"squad-plan-source" not in response.content
        pitch = response.context["planner_weeks"][0]
        players = [p for row in pitch["rows"] for p in row["players"]] + pitch["bench"]
        assert {p["id"] for p in players} == set(engine.public_ids)
        assert b"Review transfers" in response.content
        assert b"data-lineup-select" not in response.content
