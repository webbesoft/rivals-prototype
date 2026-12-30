from decimal import Decimal
from itertools import combinations
from unittest.mock import patch

import pytest
from django.urls import reverse

from rivals.models import DecisionRecord, WindowSearch
from rivals.services.window_planner import WindowPlanner, BOOST, FREE_HIT, VERSION
from rivals.services.window_results import compute_paths
from rivals.tasks import deepen_window_search
from rivals.views.window_views import read_pin
from tests.unit.test_decision_engine import manager, api, isolated
from tests.unit.test_manager_workspace import login


def frame(weeks=(17, 18, 19)):
    positions = [1, 1] + [2] * 5 + [3] * 5 + [4] * 3 + [3, 2]
    players = {}
    for pid, pos in enumerate(positions, 1):
        players[str(pid)] = {
            "pos": pos,
            "club": pid,
            "name": f"P{pid}",
            "price": 50,
            "buy": True,
            "scores": [1 + (pid * w) % 7 for w in weeks],
            "fixtures": [["A (H)"] for w in weeks],
            "risk": 0.3,
        }
    return {
        "version": VERSION,
        "weeks": list(weeks),
        "players": players,
        "ids": list(range(1, 16)),
        "sales": {str(p): 50 for p in range(1, 16)},
        "ft": 1,
        "bank": 0,
        "chips": [[BOOST, 1, 19], [FREE_HIT, 2, 19]],
        "last_fh": 0,
        "lineup": {},
        "rival": [],
    }


def oracle(f):
    """Independently enumerate every permanent squad, chip and legal starting XI."""
    from functools import lru_cache

    ids = set(map(int, f["players"]))
    squads = []
    root = frozenset(f["ids"])
    for m in list(range(8, 13)) + [16]:
        for d in list(range(3, 8)) + [17]:
            squads.append(frozenset(ids - {m, d}))

    @lru_cache(None)
    def score(squad, i, boost):
        pts = lambda p: f["players"][str(p)]["scores"][i]
        legal = []
        for xi in combinations(squad, 11):
            pos = [f["players"][str(p)]["pos"] for p in xi]
            if (
                pos.count(1) == 1
                and pos.count(2) >= 3
                and pos.count(3) >= 2
                and pos.count(4) >= 1
            ):
                legal.append(sum(map(pts, squad if boost else xi)) + max(map(pts, xi)))
        return max(legal)

    @lru_cache(None)
    def solve(i, squad, ft, boost, fh, prior_fh):
        if i == len(f["weeks"]):
            return 0
        best = 0
        if fh and not prior_fh:
            best = max(score(temp, i, False) for temp in squads) + solve(
                i + 1, squad, ft, boost, False, True
            )
        for new in squads:
            transfers = len(new - squad)
            hit = 4 * max(0, transfers - ft)
            after = min(5, max(0, ft - transfers) + 1)
            for use in (False, True) if boost else (False,):
                best = max(
                    best,
                    score(new, i, use)
                    - hit
                    + solve(i + 1, new, after, boost and not use, fh, False),
                )
        return best

    return solve(0, root, f["ft"], True, True, False)


def test_small_pool_matches_all_legal_paths_and_weekly_totals():
    f = frame((18, 19))
    planner = WindowPlanner(f, deep=True)
    result = planner.report()
    assert result["paths"][0]["total"] == oracle(f)
    assert planner.search(exhaustive=True)[0].total == oracle(f)
    for route in result["paths"]:
        assert route["total"] == sum(w["points"] for w in route["rows"])
        assert route["gain"] == sum(w["gain"] for w in route["rows"])
        assert planner.replay(route["rows"]).total == route["total"]


def test_split_free_moves_and_better_later_bench_boost():
    f = frame()
    for p in f["players"].values():
        p["scores"] = [1, 2, 4]
    f["players"]["16"]["scores"] = [2, 5, 8]
    f["players"]["17"]["scores"] = [2, 5, 8]
    f["chips"] = [[BOOST, 1, 19]]
    r = WindowPlanner(f, deep=True).report()["paths"][0]
    assert [len(w["moves"]) for w in r["rows"]][:2] == [1, 1]
    assert r["rows"][-1]["chip"] == BOOST and r["hits"] == 0


def test_wait_beats_buying_and_one_week_punt_with_exit_cost():
    f = frame()
    for p in f["players"].values():
        p["scores"] = [4, 4, 4]
    f["chips"] = [[BOOST, 17, 17]]
    # Two transfers next week have equal opening value if we wait. The pair costs four this week.
    f["players"]["16"]["scores"] = [0, 9, 9]
    f["players"]["17"]["scores"] = [0, 9, 9]
    planner = WindowPlanner(f, deep=True)
    best = planner.report()["paths"][0]
    assert not best["rows"][0]["moves"] and len(best["rows"][1]["moves"]) == 2
    f["players"]["16"]["scores"] = [6, 0, 0]
    f["players"]["8"]["scores"] = [4, 12, 12]
    f["players"]["1"]["scores"] = [15, 15, 15]
    # The punt wins GW17 but loses at later deadlines unless we spend a transfer undoing it.
    planner = WindowPlanner(f, deep=True)
    fixed = planner.report({"week": 17, "move": "buy", "in": 16, "out": 8})["paths"][0]
    best = planner.report()["paths"][0]
    hold = planner.report()["baseline"]
    assert fixed["rows"][0]["points"] > hold["rows"][0]["points"]
    assert fixed["total"] < best["total"]


def test_fh_restore_sale_basis_expiry_and_unaffordable_players():
    f = frame((19, 20, 21))
    f["chips"] = [[FREE_HIT, 2, 19], [FREE_HIT, 20, 38]]
    f["players"]["16"]["scores"] = [50, 50, 50]
    f["players"]["16"]["price"] = 51
    f["sales"]["12"] = 46
    solver = WindowPlanner(f, deep=True)
    paths = solver.search({"week": 19, "chip": FREE_HIT})
    assert paths
    for path in paths:
        first, next_week = path.rows[:2]
        assert first.ft == f["ft"] and first.bank == 0 and first.hit == 0
        assert 16 not in first.squad and next_week.chip != FREE_HIT
        if not next_week.moves:
            assert set(next_week.squad) == set(f["ids"])
    f["last_fh"] = 18
    assert not WindowPlanner(f).report({"week": 19, "chip": FREE_HIT})["paths"]
    f["last_fh"] = 0
    assert all(
        w["chip"] != FREE_HIT
        for w in WindowPlanner(f).report({"week": "all", "chip": "save-freehit"})[
            "paths"
        ][0]["rows"]
    )


def test_free_hit_varies_by_team_and_repeats_across_publications_and_pins():
    f = frame((14,))
    f.update(season="2026/27", chips=[[FREE_HIT, 14, 14]])
    for p in f["players"].values():
        p["scores"] = [1]
    # Both new players start. Several equally good pairs can make way for them.
    f["players"]["16"]["scores"] = [10]
    f["players"]["17"]["scores"] = [10]
    picks = set()
    for team_id in range(8):
        f["fpl_team_id"] = str(team_id + 1)
        report = compute_paths(f, {})
        leader = report["paths"][0]["rows"][0]
        pick = report["personal"]["rows"][0]
        assert pick["chip"] == leader["chip"] == FREE_HIT
        assert len(set(leader["xi"]) - set(pick["xi"])) == 2
        assert pick["points"] == leader["points"]
        assert report["timings"][0]["total"] == report["paths"][0]["total"]
        pinned = compute_paths(f, {"week": 14, "chip": FREE_HIT})
        assert pinned["personal"] == report["personal"]
        picks.add(frozenset(pick["xi"]))
    assert len(picks) > 1


def test_chip_timing_uses_a_route_pruned_from_the_display():
    f = frame((14, 15))
    f["chips"] = [[BOOST, 15, 15]]

    def candidate(total, chip):
        return {
            "total": total,
            "chase_score": total,
            "rows": [
                {
                    "gameweek": w,
                    "points": total / 2,
                    "moves": [],
                    "chip": chip if w == 15 else "",
                    "chip_name": "Bench Boost" if chip else "",
                }
                for w in f["weeks"]
            ],
        }

    leader = candidate(100, "")
    hidden = candidate(95, BOOST)
    broad = {"paths": [leader, hidden], "baseline": leader}
    constrained = {"paths": [candidate(85, BOOST)], "baseline": leader}
    with patch.object(WindowPlanner, "report", side_effect=[broad, broad, constrained]):
        result = compute_paths(f, {})
    assert [r["total"] for r in result["paths"]] == [100]
    assert result["timings"][0]["total"] == 95 and result["timings"][0]["gap"] == 5


def test_refined_free_hit_leader_sets_hold_and_chip_date_scores():
    f = frame((14,))
    f.update(season="2026/27", fpl_team_id="101", chips=[[FREE_HIT, 14, 14]], ft=0)
    for p in f["players"].values():
        p["scores"] = [1]
    f["players"]["17"]["scores"] = [10]
    f["players"]["16"]["scores"] = [2.25]
    # Model a bounded first pass which found the defender and missed the midfielder.
    shortlist = [tuple(sorted(set(f["ids"]) - {3} | {17}))]
    with patch.object(WindowPlanner, "free_hit_candidates", return_value=shortlist):
        report = compute_paths(f, {})
    best = report["paths"][0]
    assert {16, 17}.issubset(best["rows"][0]["xi"])
    assert best["total"] == report["baseline"]["total"] == report["timings"][0]["total"]
    assert best["gain"] == report["timings"][0]["gap"] == 0


def test_free_hits_across_chip_windows_each_get_their_own_squad():
    f = frame((19, 20, 21))
    f.update(
        season="2026/27",
        fpl_team_id="101",
        chips=[[FREE_HIT, 19, 19], [FREE_HIT, 21, 21]],
    )
    for player in f["players"].values():
        player["scores"] = [1, 1, 1]
    planner = WindowPlanner(f)
    hold = planner.search(hold=True)[0]
    rows = [
        {
            "gameweek": w,
            "moves": [],
            "chip": FREE_HIT if w != 20 else "",
            "ids": f["ids"],
        }
        for w in f["weeks"]
    ]
    original = planner.describe(planner.replay(rows), hold)
    best, personal, _ = planner.free_hit_routes(original, planner.describe(hold, hold))
    for i in (0, 2):
        assert len(set(best["rows"][i]["xi"]) - set(personal["rows"][i]["xi"])) == 2
    assert best["rows"][1] == personal["rows"][1] == original["rows"][1]
    assert planner.replay(personal["rows"]).total == best["total"]


@pytest.mark.parametrize(
    "score, leader, personal",
    [(10, 1, 16), (9.5, 1, 16), (9.49999, 1, 1), (10.4, 16, 1), (11, 16, 16)],
)
def test_free_hit_choices_use_best_found_and_unrounded_margin(score, leader, personal):
    f = frame((14,))
    f.update(season="2026/27", fpl_team_id="101")
    del f["players"]["17"]
    for p in f["players"].values():
        p["scores"] = [1]
    f["players"]["1"]["scores"] = [10]
    f["players"]["8"]["scores"] = [20]  # Keep the armband on a midfielder.
    f["players"]["16"].update(pos=1, scores=[score])
    planner = WindowPlanner(f)
    best, pick = planner.free_hit_choices(planner.root, 0, planner.root.squad)
    for squad, keeper in ((best, leader), (pick, personal)):
        xi, captain, *_ = planner.line(squad, 0)
        assert keeper in xi and captain == 8
    if leader == personal:
        result = compute_paths(f, {"week": 14, "chip": FREE_HIT})
        assert "personal" not in result


def test_future_free_hit_uses_that_weeks_sale_prices_budget_and_club_limit():
    f = frame((13, 14, 15))
    f.update(season="2026/27", fpl_team_id="101", chips=[[FREE_HIT, 14, 14]])
    for p in f["players"].values():
        p["scores"] = [1, 1, 1]
    f["players"]["1"].update(price=60, scores=[1, 25, 1])
    f["sales"]["1"] = 45
    for pid, points in ((16, 10), (17, 9.8), (18, 30), (19, 30)):
        f["players"][str(pid)] = {
            **f["players"]["1"],
            "price": 45,
            "club": pid,
            "scores": [1, points, 1],
        }
    f["players"]["18"]["buy"] = False
    for pid in (3, 4, 5, 19):
        f["players"][str(pid)]["club"] = 90
    f["players"]["8"]["scores"][1] = 40
    planner = WindowPlanner(f)
    hold = planner.search(hold=True)[0]
    rows = [
        {"gameweek": 13, "moves": [{"out": 1, "in": 16}], "chip": ""},
        {"gameweek": 14, "moves": [], "chip": FREE_HIT, "ids": [*range(2, 16), 16]},
        {"gameweek": 15, "moves": [], "chip": ""},
    ]
    route = planner.describe(planner.replay(rows), hold)
    highest, personal, _ = planner.free_hit_routes(route, planner.describe(hold, hold))
    assert 16 in highest["rows"][1]["xi"] and 17 in personal["rows"][1]["xi"]
    for candidate in (highest, personal):
        first, chip, last = candidate["rows"]
        assert not {1, 18, 19}.intersection(chip["ids"])
        assert chip["bank"] == first["bank"] == 0
        assert chip["free_next"] == first["free_next"] and chip["hit"] == 0
        assert last["ids"] == first["ids"] and 16 in last["ids"]
        assert planner.replay(candidate["rows"]).total == candidate["total"]
    assert highest["rows"][1]["chip_gain"] - personal["rows"][1][
        "chip_gain"
    ] == pytest.approx(0.2)


def test_price_repurchase_and_frozen_weekly_squad_validity():
    f = frame()
    f["bank"] = 10
    f["sales"]["8"] = 46
    solver = WindowPlanner(f)
    sold = solver.transfer(solver.root, ((8, 16),))
    assert sold.bank == 6
    back = solver.transfer(sold, ((16, 8),))
    assert back.bank == 6 and 8 not in back.discounts
    assert solver.transfer(back, ((8, 16),)).bank == 6
    f["players"]["16"]["pos"] = 2
    assert not WindowPlanner(f).replay(
        [
            {"moves": [{"in": 16, "out": 8}], "gameweek": w, "chip": ""}
            for w in f["weeks"]
        ]
    )


def test_saved_lineup_chip_and_both_pins():
    f = frame()
    xi = [1, 3, 4, 5, 8, 9, 10, 11, 13, 14, 15]
    f["lineup"] = {"xi": xi, "captain": 8, "vice": 1}
    p = WindowPlanner(f)
    pin = read_pin({"week": "17", "move": "keep", "out": "8", "chip": "save-boost"}, f)
    r = p.report(pin)["paths"][0]
    assert 8 in r["rows"][0]["ids"] and r["rows"][0]["chip"] != BOOST
    row = p.report({"week": 17, "move": "buy", "out": 8, "in": 16, "chip": BOOST})[
        "paths"
    ][0]["rows"][0]
    assert row["captain"] == 16 and 16 in row["xi"]
    assert (
        row["points"]
        == sum(f["players"][str(pid)]["scores"][0] for pid in row["ids"] + [16])
        - row["hit"]
    )
    with pytest.raises(ValueError):
        read_pin({"move": "buy", "out": "8", "in": "17"}, f)
    with pytest.raises(ValueError):
        read_pin({"week": "all", "chip": BOOST}, f)


@pytest.fixture
def current_history(manager, api):
    from rivals.models import GameweekData

    row = GameweekData.objects.create(team=manager.team, season="2026/27", gameweek=10)
    api.fetch_team_history.return_value = {"current": [{"event": 10}], "chips": []}
    return row


def test_worker_publication_pin_save_and_stale_inputs(
    client, manager, api, current_history
):
    from django.utils import timezone
    from rivals.models import SyncState
    from rivals.tasks import refresh_resource
    from rivals.services.window_results import published, queue_window
    from datetime import timedelta

    login(client, manager)
    SyncState.objects.create(
        key="context",
        kind="context",
        last_success_at=timezone.now(),
        payload={"events": api.fetch_bootstrap_static.return_value["events"]},
    )
    url = reverse("rivals:decisions.window")
    key = f"window_plan:{manager.pk}"
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        with patch.object(
            WindowPlanner, "report", side_effect=AssertionError("page ran search")
        ):
            assert client.get(url).context["waiting"]
            assert client.get(url).context["waiting"]
        state = SyncState.objects.get(key=key)
        assert state.generation == 1
        refresh_resource.now(key, state.generation)
        base = published(manager)
        assert base and base.complete
        with patch(
            "rivals.services.window_results.DecisionEngine.load",
            side_effect=AssertionError("page loaded engine"),
        ):
            for endpoint in (url, reverse("rivals:decisions", query={"ahead": 1})):
                response = client.get(endpoint)
                assert (
                    b"Weekly transfers and chips" in response.content
                    and b"Calculated" in response.content
                )
                assert base.frame["model"].encode() not in response.content
                assert not response.context["pending"]
            for page, heading in (
                (reverse("rivals:dashboard"), "Transfer outlook"),
                (reverse("rivals:decisions.overview"), "Transfer outlook"),
            ):
                response = client.get(page)
                html = response.content.decode()
                assert heading in html and 'class="plan-overview-link"' in html
                assert (
                    "Weekly transfers and chips" not in html
                    and "Compare paths" not in html
                )
                assert reverse("rivals:decisions.window") not in html
                summary = response.context["window_summary"]
                assert summary["first"] == base.result["paths"][0]["rows"][0]
                assert summary["gain"] == base.result["paths"][0]["gain"]
            assert not queue_window(manager.pk, manager.team_id)
            assert client.get(
                url, {"move": "keep", "out": 1, "chip": "save-boost"}
            ).context["pin_pending"]
        row = WindowSearch.objects.exclude(pin={}).get()
        deepen_window_search.now(row.pk, base.pk)
        pinned = client.get(url, {"move": "keep", "out": 1, "chip": "save-boost"})
        assert pinned.context["routes"][0]["label"] == "Your choices"
        token = pinned.context["routes"][0]["token"]
        assert (
            client.post(
                reverse("rivals:decisions.window.save"), {"choice": token}
            ).status_code
            == 302
        )
        saved = DecisionRecord.objects.get()
        assert saved.snapshot["window"]["total"] == pinned.context["routes"][0]["total"]
        assert saved.snapshot["window"]["gain"] == pinned.context["routes"][0]["gain"]
        DecisionRecord.objects.filter(pk=saved.pk).update(status="skipped")
        again = client.post(reverse("rivals:decisions.window.save"), {"choice": token})
        saved.refresh_from_db()
        assert again.url == reverse("rivals:decisions") and saved.status == "planned"
        assert DecisionRecord.objects.count() == 1
        assert any(
            r["label"].startswith("Your saved plan")
            for r in client.get(url).context["routes"]
        )
        assert (
            client.post(reverse("rivals:decisions.select", args=[saved.pk])).status_code
            == 302
        )
        api.fetch_bootstrap_static.return_value["elements"][0]["now_cost"] += 1
        original_fingerprint = saved.fingerprint
        stale = client.post(
            reverse("rivals:decisions.window.save"), {"choice": token}, follow=True
        )
        assert stale.status_code == 200
        assert b"Your forecast changed" in stale.content
        assert b"Transfer and chip planner" in stale.content
        assert b'class="app-notice app-notice-error"' in stale.content
        assert stale.context["pin"] == row.pin
        assert not any(r.get("token") for r in stale.context["routes"])
        saved.refresh_from_db()
        assert saved.fingerprint == original_fingerprint
        state.refresh_from_db()
        assert state.status == "queued" and state.generation > 1
        with patch(
            "rivals.services.window_results.compute_paths",
            side_effect=RuntimeError("worker failed"),
        ) as search:
            refresh_resource.now(key, state.generation)
        search.assert_called_once()
        state.refresh_from_db()
        assert state.status == "error" and state.failures == 1
        failed = client.get(url)
        assert (
            failed.context["retrying"]
            and failed.context["routes"][0]["total"] == base.result["paths"][0]["total"]
        )
        state.refresh_from_db()
        state.last_success_at = timezone.now() - timedelta(hours=4)
        state.next_attempt_at = None
        state.save()
        assert queue_window(manager.pk, manager.team_id)
        state.refresh_from_db()
        refresh_resource.now(key, state.generation)
        assert published(manager).pk != base.pk
        refreshed = client.get(url, {"move": "keep", "out": 1, "chip": "save-boost"})
        assert refreshed.context["pin_pending"]
        pin_search = WindowSearch.objects.get(pin=row.pin, complete=False)
        deepen_window_search.now(pin_search.pk, published(manager).pk)
        choice = client.get(url, row.pin).context["routes"][0]["token"]
        updated = client.post(
            reverse("rivals:decisions.window.save"), {"choice": choice}, follow=True
        )
        assert b"Transfer and chip plan saved" in updated.content
        assert DecisionRecord.objects.get().fingerprint != original_fingerprint


@pytest.mark.parametrize(
    "params",
    [
        {"move": "wildcard"},
        {"chip": "invalid"},
        {"week": 20, "move": "roll"},
        {"move": "keep", "out": "0"},
        {"move": "buy", "in": "1"},
        {"week": "all", "move": "roll"},
    ],
)
def test_invalid_pins(params):
    with pytest.raises(ValueError):
        read_pin(params, frame())


def test_edit_future_free_hit_preview_save_and_reopen(
    client, manager, api, current_history
):
    from django.utils import timezone
    from rivals.models import TeamPlanningInput
    from rivals.services.decision_engine import DecisionEngine
    from rivals.services.window_planner import freeze_window
    from rivals.services.window_results import search_key

    api.fetch_bootstrap_static.return_value["elements"][22]["team"] = 2
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        selling_prices={str(p): 50 for p in range(2, 16) if p != 13},
    )
    login(client, manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        f = freeze_window(DecisionEngine(manager).load())
        planner = WindowPlanner(f)
        rows = [{"gameweek": w, "moves": [], "chip": ""} for w in f["weeks"]]
        rows[0]["moves"] = [{"out": 3, "in": 17}]
        permanent = [17 if p == 3 else p for p in f["ids"]]
        rows[1].update(chip=FREE_HIT, ids=permanent)
        hold = planner.search(hold=True)[0]
        route = planner.describe(planner.replay(rows), hold)
        route["label"] = "Highest projected points"
        result = {"paths": [route], "baseline": planner.describe(hold, hold)}
        pin = {"week": 12, "move": "", "chip": FREE_HIT}
        for params in ({}, pin):
            WindowSearch.objects.create(
                user=manager,
                team=manager.team,
                complete=True,
                pin=params,
                frame={} if params else f,
                deadline=f["deadline"],
                prepared_at=timezone.now(),
                result=result,
                fingerprint=search_key(f, params),
            )
        window = reverse("rivals:decisions.window")
        url = reverse("rivals:decisions.window.free_hit", args=[12])
        page = client.get(window, pin)
        assert url.encode() in page.content
        choice = page.context["routes"][0]["token"]
        editor = client.post(url, {"choice": choice})
        assert editor.status_code == 200 and b"Edit Free Hit" in editor.content
        form = editor.context["form"]
        assert form.remaining == 0.5 and not form.fields["player_1"].disabled
        assert form.initial["captain"] == route["rows"][1]["captain"]
        assert form.initial["starters"] == route["rows"][1]["xi"]
        assert not form.fields["player_13"].disabled

        data = {f"player_{p}": p for p in permanent}
        data.update(
            choice=choice,
            action="preview",
            player_13=19,
            captain=8,
            starters=[1, 17, 4, 5, 8, 9, 10, 11, 13, 14, 15],
        )
        preview = client.post(url, data)
        xi = [19 if p == 13 else p for p in data["starters"]]
        expected = sum(planner.scores[1][p] for p in [*xi, 8])
        assert preview.context["points"] == pytest.approx(expected)
        assert (
            preview.context["form"].remaining == 0
            and not DecisionRecord.objects.exists()
        )
        for invalid, error in (
            ({"player_14": 27}, "over budget"),
            ({"player_13": 23}, "at most 3 from each club"),
            ({"player_14": 19}, "15 different players"),
            ({"captain": 12}, "captain from the starting XI"),
            ({"starters": [*data["starters"][:-1], 2]}, "one goalkeeper"),
            ({"player_13": 18}, "Select a valid choice"),
        ):
            rejected = client.post(url, {**data, **invalid, "action": "save"})
            assert error.encode() in rejected.content
            assert not DecisionRecord.objects.exists()
        wrong_week = reverse("rivals:decisions.window.free_hit", args=[11])
        assert client.post(wrong_week, data).status_code == 302
        assert not DecisionRecord.objects.exists()
        assert client.post(url, {**data, "action": "save"}).url == reverse(
            "rivals:decisions"
        )
        record = DecisionRecord.objects.get()
        saved = record.snapshot["window"]
        week = saved["rows"][1]
        assert (
            week["xi"] == xi
            and week["captain"] == 8
            and week["points"] == pytest.approx(expected)
        )
        assert week["ids"] == sorted((set(permanent) - {13}) | {19})
        assert week["bank"] == route["rows"][0]["bank"] and week["hit"] == 0
        assert (
            saved["rows"][:1] + saved["rows"][2:]
            == route["rows"][:1] + route["rows"][2:]
        )
        assert saved["total"] == pytest.approx(
            route["total"] + preview.context["difference"]
        )
        assert (
            record.snapshot["report"]["baseline"]["points"]
            == result["baseline"]["total"]
        )

        # The saved pitch is editable even before the worker republishes this choice.
        pitch = client.get(reverse("rivals:decisions.preview"))
        token = pitch.context["free_hit_token"]
        assert token and url.encode() in pitch.content
        reopened = client.post(url, {"choice": token}).context["form"]
        assert reopened.initial["captain"] == 8 and 19 in reopened.initial["starters"]
        card = client.get(window).context["routes"][-1]
        assert card["label"] == "Your saved plan · at save time"
        reopened = client.post(url, {"choice": card["free_hit_token"]}).context["form"]
        assert reopened.initial["captain"] == 8 and 19 in reopened.initial["starters"]

        # Opening a saved week fills its controls without creating a new search.
        edit = client.get(window, {"plan": record.pk})
        assert edit.context["editor"] == {
            "week": "11",
            "chip": "none",
            "move": "buy",
            "out": "3",
            "in": "17",
        }
        assert b"Saved for GW11" in edit.content and b"Player 3" in edit.content
        saved_rows = edit.context["routes"][0]["editor_rows"]
        link = (
            reverse("rivals:decisions")
            + "?ahead=1&"
            + saved_rows[1]["edit_query"]
            + "#window-editor"
        )
        from django.utils.html import escape

        assert escape(link).encode() in edit.content
        with patch(
            "rivals.views.window_views.request_pin",
            side_effect=AssertionError("edit started a search"),
        ):
            target = client.get(link)
        assert target.context["editor"]["week"] == "12"
        assert target.context["editor"]["chip"] == FREE_HIT
        assert target.context["edit_plan"].pk == record.pk
        assert target.context["edit_plan"].fingerprint == record.fingerprint
        assert (
            "error"
            in client.get(window, {"plan": record.pk, "revision": "expired"}).context
        )
        assert "error" in client.get(window, {"plan": "invalid"}).context
        past = client.get(window, {"edit_week": "9", "edit_move": "buy"})
        assert past.context["pin_error"] and past.context["editor"] == {"week": "11"}

        # A later publication can lose a temporary signing before replaying the save.
        f["players"]["19"]["buy"] = False
        WindowSearch.objects.filter(pin={}).update(
            frame=f, fingerprint=search_key(f, {})
        )
        card = client.get(window).context["routes"][-1]
        assert card["rows"] == saved["rows"] and not card["free_hit_token"]
        pitch = client.get(reverse("rivals:decisions.preview"))
        assert not pitch.context["free_hit_token"] and url.encode() not in pitch.content
        api.fetch_bootstrap_static.return_value["elements"][18]["now_cost"] += 1
        stale = client.post(url, {**data, "action": "save"}, follow=True)
        assert b"Your forecast changed" in stale.content
        record.refresh_from_db()
        assert record.snapshot["window"] == saved


@pytest.mark.parametrize("select_personal", [True, False])
def test_gameweek_outlook_follows_saved_free_hit_path(
    client, manager, api, current_history, select_personal
):
    from django.utils import timezone
    from rivals.models import TeamPlanningInput
    from rivals.services.decision_engine import DecisionEngine
    from rivals.services.window_planner import freeze_window
    from rivals.services.window_results import search_key

    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        selling_prices={str(p): 50 for p in range(1, 16)},
    )
    login(client, manager)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        f = freeze_window(DecisionEngine(manager).load())
        assert f["fpl_team_id"] == manager.team.fpl_team_id
        solver = WindowPlanner(f)
        hold = solver.search(hold=True)[0]
        baseline = solver.describe(hold, hold)
        rows = [
            {"gameweek": w, "moves": [], "chip": "", "ids": f["ids"]}
            for w in f["weeks"]
        ]
        rows[0].update(chip=FREE_HIT, ids=[16, *f["ids"][1:]])
        rows[1].update(chip=BOOST)
        rows[2].update(moves=[{"out": 8, "in": 18}])
        original = solver.describe(solver.replay(rows), hold)
        highest, personal, baseline = solver.free_hit_routes(original, baseline)
        assert highest["total"] > original["total"]
        route = personal if select_personal else highest
        WindowSearch.objects.create(
            user=manager,
            team=manager.team,
            fingerprint=search_key(f, {}),
            deadline=f["deadline"],
            prepared_at=timezone.now(),
            complete=True,
            frame=f,
            result={
                "baseline": baseline,
                "paths": [dict(highest, label="Highest projected points")],
                "personal": dict(personal, label="Your Free Hit squad"),
            },
        )
        displayed = client.get(reverse("rivals:decisions.window"))
        options = displayed.context["routes"]
        assert [r["label"] for r in options] == [
            "Your Free Hit squad",
            "Highest projected points",
        ]
        comparison = options[0]["free_hit_comparisons"][0]
        assert comparison["starters"] and comparison["replaced"]
        assert comparison["points"] == personal["rows"][0]["points"]
        assert comparison["best"] == highest["rows"][0]["points"]
        assert comparison["starters"][0].encode() in displayed.content
        overview = client.get(reverse("rivals:decisions.overview"))
        assert comparison["starters"][0].encode() in overview.content
        summary = overview.context["window_summary"]
        assert (
            summary["first"] == personal["rows"][0]
            and summary["gain"] == personal["gain"]
        )
        token = options[0 if select_personal else 1]["token"]
        editor = client.post(
            reverse("rivals:decisions.window.free_hit", args=[11]), {"choice": token}
        )
        assert editor.context["form"].initial["starters"] == route["rows"][0]["xi"]
        assert editor.context["points"] == route["rows"][0]["points"]
        response = client.post(
            reverse("rivals:decisions.window.save"), {"choice": token}
        )
        assert response.url == reverse("rivals:decisions")
        squad = client.get(reverse("rivals:teams.next_xi"))
        assert squad.context["active_week"] == route["rows"][0]
        assert (
            b"Play Free Hit" in squad.content
            and squad.content.count(b"data-lineup-select") == 15
        )
        linked = client.get(reverse("rivals:decisions"), {"lineup": "1"})
        assert linked.context["route_weeks"][0]["chip_name"] == "Free Hit"
        preview = client.get(reverse("rivals:decisions.preview"))
        path_pitch, hold_pitch = preview.content.split(b'class="hold-pitch"')
        assert preview.content.count(b'name="defaults_token"') == 1
        assert b'id="outlook-route" name="outlook" checked' in path_pitch
        assert "GW11 · Free Hit".encode() in path_pitch
        assert "GW12 · Bench Boost".encode() in path_pitch
        assert b"data-lineup-pitch-editor" not in path_pitch
        assert b"data-lineup-pitch-editor" not in hold_pitch
        assert b"Edit GW11 XI" in path_pitch
        weeks = preview.context["route_weeks"]
        assert len(weeks) == len(rows)
        for week, row in zip(weeks, route["rows"], strict=True):
            starters = [p for line in week["rows"] for p in line["players"]]
            assert {p["id"] for p in starters} == set(row["xi"])
            assert {p["id"] for p in week["bench"]} == set(row["ids"]) - set(row["xi"])
            assert [p["id"] for p in starters if p["is_captain"]] == [row["captain"]]
            assert week["points"] == round(row["points"] + row["hit"], 1)
        WindowSearch.objects.update(complete=False)
        before_refresh = client.get(reverse("rivals:decisions.preview"))
        assert before_refresh.context["route_weeks"][0] == weeks[0]
        from rivals.services.decision_review_service import review_decisions

        next(
            e
            for e in api.fetch_bootstrap_static.return_value["events"]
            if e["id"] == 11
        ).update(finished=True, data_checked=True)
        api.fetch_gameweek_live.return_value = {
            "elements": [
                {"id": int(p), "stats": {"total_points": int(p)}} for p in f["players"]
            ]
        }
        assert review_decisions(api) == 1
        saved = DecisionRecord.objects.get()
        chosen = route["rows"][0]
        assert (
            saved.outcomes["weeks"]["11"]["plan"]
            == sum(chosen["xi"]) + chosen["captain"]
        )


def test_replay_checks_every_free_hit_player_and_purchase_week():
    f = frame((19,))
    planner = WindowPlanner(f)
    row = planner.report({"week": 19, "chip": FREE_HIT})["paths"][0]["rows"][0]
    assert planner.replay([row])
    bench = next(p for p in row["ids"] if p not in row["xi"])
    f["players"][str(bench)]["scores"] = [100]
    updated = WindowPlanner(f)
    rerun = updated.replay([row]).rows[0]
    assert bench in updated.line(tuple(row["ids"]), 0)[0]
    assert list(rerun.xi) == row["xi"] and rerun.captain == row["captain"]
    assert rerun.points == row["points"]
    assert not updated.replay([{**row, "captain": bench}])
    assert not updated.replay([{**row, "xi": row["xi"][:-1]}])
    assert not planner.replay([])
    assert not planner.replay([{**row, "ids": [-1, *row["ids"][1:]]}])
    assert not planner.replay([{**row, "ids": row["ids"][1:]}])
    temp = list(f["ids"])
    temp[temp.index(8)] = 16
    f["players"]["16"]["price"] = 61
    assert not WindowPlanner(f).replay([{**row, "ids": temp}])
    f["players"]["16"]["price"] = 50
    for p in [1, 2, 3, 16]:
        f["players"][str(p)]["club"] = 1
    assert not WindowPlanner(f).replay([{**row, "ids": temp}])
    f["chips"] = []
    assert not WindowPlanner(f).replay([{**row, "ids": f["ids"]}])


def test_legacy_saved_plan_and_worker_update_use_same_deadlines(
    client, manager, api, current_history
):
    from rivals.services.window_results import compute_window, published
    from rivals.views.decision_views import activate_record
    from rivals.tasks import refresh_resource
    from django.core import signing

    login(client, manager)
    url = reverse("rivals:decisions.window")
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        decision = DecisionRecord.objects.create(
            user=manager,
            team=manager.team,
            season="2026/27",
            gameweek=11,
            fingerprint="legacy",
            snapshot={
                "chosen": {"deferred_week": 12, "moves": [{"out": 8, "in": 18}]},
                "report": {},
            },
        )
        activate_record(decision)
        compute_window(manager.pk, lambda: None)
        base = published(manager)
        assert base.result["saved_id"] == decision.pk
        assert not base.result["saved"]["rows"][0]["moves"]
        saved_move = base.result["saved"]["rows"][1]["moves"][0]
        assert saved_move["in"] == 18 and saved_move["estimated_sale"] == 5.0
        decision.snapshot["window"] = base.result["saved"]
        decision.save()
        compute_window(manager.pk, lambda: None)
        assert published(manager).result["saved"]["rows"][1]["moves"][0]["in"] == 18
        from copy import deepcopy

        archived = deepcopy(decision.snapshot["window"])
        archived["rows"][1]["moves"][0].update({"in": 999, "in_name": "Former player"})
        previous = DecisionRecord.objects.create(
            user=manager,
            team=manager.team,
            season="2026/27",
            gameweek=11,
            fingerprint="older-frame",
            snapshot={"window": archived},
        )
        activate_record(previous)
        response = client.get(url)
        assert response.status_code == 200 and b"Your saved plan" in response.content
        assert b"Former player" in response.content
        activate_record(decision)
        api.fetch_bootstrap_static.return_value["elements"][17]["removed"] = True
        compute_window(manager.pk, lambda: None)
        assert "saved" not in published(manager).result
        assert b"Choose a listed" in client.get(url, {"chip": "fake"}).content
        assert b"no longer fits" in client.get(url).content
        preview = client.get(reverse("rivals:decisions.preview"))
        assert b"no longer fits" in preview.content
        assert preview.context["route_weeks"][0]["gameweek"] == 11
        squad_url = reverse("rivals:decisions.overview")
        squad = client.get(squad_url, {"surface": "squad"})
        assert squad.context["window_summary"]["first"] is None
        assert b"no longer fits" in squad.content
        decision.fingerprint = "unevaluated-version"
        decision.save(update_fields=["fingerprint"])
        assert client.get(squad_url, {"surface": "squad"}).context["window_summary"][
            "at_save_time"
        ]
        for token in [
            signing.dumps([manager.pk + 1, base.pk, "0"], salt="window-plan"),
            signing.dumps(
                [manager.pk, published(manager).pk, "wrong"], salt="window-plan"
            ),
            "bad",
        ]:
            response = client.post(
                reverse("rivals:decisions.window.save"), {"choice": token}, follow=True
            )
            assert response.redirect_chain == [
                (
                    reverse(
                        "rivals:decisions",
                        query={"ahead": 1},
                        fragment="window-planner",
                    ),
                    302,
                )
            ]
            assert b'class="app-notice app-notice-error"' in response.content
        assert compute_window(manager.pk + 100, lambda: None) == {}


def test_review_includes_boost_and_hits_only_in_reviewed_weeks(manager, api):
    from rivals.services.decision_review_service import review_decisions

    events = api.fetch_bootstrap_static.return_value["events"]
    for week in (11, 12):
        week_data = next(e for e in events if e["id"] == week)
        week_data.update(finished=True, data_checked=(week == 11))
    api.fetch_gameweek_live.return_value = {
        "elements": [{"id": p, "stats": {"total_points": 1}} for p in range(1, 16)]
    }
    xi = [1, *range(3, 13)]

    def line(w, chip, hit):
        return {
            "gameweek": w,
            "chip": chip,
            "ids": list(range(1, 16)),
            "xi": xi,
            "captain": 1,
            "hit": hit,
        }

    obj = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        fingerprint="chip-review",
        snapshot={
            "window": {"rows": [1, 2]},
            "report": {
                "weeks": [11, 12],
                "baseline": {"lineups": [line(11, "", 0), line(12, BOOST, 0)]},
            },
            "chosen": {
                "lineups": [line(11, BOOST, 0), line(12, "", 4)],
                "hits": 4,
                "net_gain": 0,
            },
        },
    )
    assert review_decisions(api) == 1
    obj.refresh_from_db()
    assert obj.outcomes["net_gain"] == 4 and not obj.outcomes["complete"]
    next(e for e in events if e["id"] == 12)["data_checked"] = True
    assert review_decisions(api) == 1
    obj.refresh_from_db()
    assert obj.outcomes["net_gain"] == -4 and obj.outcomes["complete"]


def test_overview_serves_latest_until_deadline_and_polls_only_during_season(
    manager, client
):
    from datetime import timedelta
    from django.utils import timezone
    from rivals.services.window_results import window_overview

    now = timezone.now()
    context = {"decision_gameweek": 14}
    first = {
        "gameweek": 14,
        "chip": "",
        "moves": [],
        "captain_name": "Captain",
        "points": 50,
    }
    row = WindowSearch.objects.create(
        user=manager,
        team=manager.team,
        fingerprint="published",
        prepared_at=now - timedelta(hours=5),
        deadline=now + timedelta(days=1),
        frame={"version": VERSION, "weeks": [14, 15]},
        complete=True,
        result={"paths": [{"rows": [first], "gain": 0.0}]},
    )
    login(client, manager)
    with patch("rivals.services.window_results.queue_window") as enqueue:
        summary = window_overview(manager, context)
        assert summary["first"] == first and summary["gain"] == 0
        enqueue.assert_called_once_with(manager.pk, manager.team_id, context)
        WindowSearch.objects.filter(pk=row.pk).update(prepared_at=now)
        html = client.get(
            reverse("rivals:decisions.overview"), {"surface": "squad"}
        ).content.decode()
        assert "Captain to captain" in html and "50.0 projected team points" in html
        assert "load delay:" not in html
        enqueue.assert_called_once()
        WindowSearch.objects.filter(pk=row.pk).update(deadline=now)
        assert window_overview(manager, context) == {"waiting": True}
        assert window_overview(manager, {"decision_gameweek": None}) is None
        assert enqueue.call_count == 2


def test_free_hit_can_retain_unbuyable_player_but_cannot_buy_him_back():
    f = frame((18,))
    f["players"]["1"].update(buy=False, scores=[25])
    f["players"]["16"]["scores"] = [30]
    f["players"]["18"] = {**f["players"]["2"], "club": 18, "scores": [1]}
    solver = WindowPlanner(f)
    original = solver.root
    temp = solver.free_hit(original.squad, original.discounts, original.bank, 0)
    assert {1, 16} <= set(temp)
    sold = solver.transfer(original, [(1, 18)])
    temp = solver.free_hit(sold.squad, sold.discounts, sold.bank, 0)
    assert 1 not in temp
    assert 1 not in solver.by_pos[1]


def test_free_hit_beats_permanent_transfers_with_an_unpriced_reserve_keeper():
    f = frame((19,))
    f.update(chips=[[FREE_HIT, 2, 19]], ft=0, fpl_team_id="101", season="2026/27")
    del f["sales"]["1"]
    for player in f["players"].values():
        player["scores"] = [2]
    f["players"]["1"].update(price=55, scores=[0])
    f["players"]["2"]["scores"] = [5]
    f["players"]["16"]["scores"] = [10]
    f["players"]["17"]["scores"] = [8]
    f["players"]["18"] = {**f["players"]["2"], "club": 18, "price": 40}
    for pid in range(19, 39):
        f["players"][str(pid)] = {**f["players"]["8"], "club": pid}

    report = compute_paths(f, {})
    row = report["paths"][0]["rows"][0]
    assert row["chip"] == FREE_HIT
    assert 1 in row["ids"] and 1 not in row["xi"]
    assert {16, 17}.issubset(row["xi"])
    assert row["hit"] == 0 and row["points"] == 49


def test_large_free_hit_pool_can_replace_an_owned_defender_to_fit_both_keepers():
    f = frame((18,))
    for pid in (1, 2, 3, 4):
        f["players"][str(pid)].update(club=1, scores=[100])
    for pid in range(18, 35):
        f["players"][str(pid)] = {**f["players"]["16"], "club": pid}
    f["players"]["17"]["price"] = 51
    f["sales"] = {"3": 50}
    solver = WindowPlanner(f, confirmed_only=True)
    expected = tuple(sorted(set(f["ids"]) - {3} | {17}))
    assert expected in solver.free_hit_candidates(0, ())
    # A shortlist miss must still reach the legal, affordable fallback.
    with patch.object(solver, "fh_candidates", return_value=[]):
        assert solver.free_hit(solver.root.squad, solver.root.discounts, 0, 0) is None
        assert (
            solver.free_hit(solver.root.squad, solver.root.discounts, 1, 0) == expected
        )
    # All four at the same club are now locked until a sale price is supplied.
    f["sales"] = {}
    solver = WindowPlanner(f, confirmed_only=True)
    assert solver.free_hit(solver.root.squad, solver.root.discounts, 1, 0) is None


def test_free_hit_cannot_keep_an_illegal_club_allocation():
    f = frame((18,))
    for pid in (1, 2, 3, 4):
        f["players"][str(pid)]["club"] = 1
    for pid in (16, 17):
        f["players"][str(pid)]["price"] = 150
    solver = WindowPlanner(f)
    assert not solver.search({"week": 18, "chip": FREE_HIT})
    assert solver.search({"week": 18, "chip": "none"}, hold=True)
    f["players"]["17"]["price"] = 50
    f["players"]["17"]["scores"] = [0]
    row = WindowPlanner(f).search({"week": 18, "chip": FREE_HIT})[0].rows[0]
    assert 17 in row.squad


def test_publication_waits_for_rollover_history_then_restores_permanent_inputs(
    manager, api, current_history
):
    from rivals.models import GameweekData, SquadHistory, TeamPlanningInput, Transfer
    from rivals.services.decision_engine import DecisionUnavailable
    from rivals.services.window_results import compute_window, published

    season = current_history.season
    prior = list(manager.team.squad_histories.all())
    for pick in prior:
        pick.pk = None
        pick.gameweek = 9
    SquadHistory.objects.bulk_create(prior)
    manager.team.squad_histories.filter(gameweek=10, player_fpl_id=8).update(
        player_fpl_id=18
    )
    GameweekData.objects.create(team=manager.team, gameweek=9, season=season, bank=20)
    Transfer.objects.create(
        team=manager.team,
        season=season,
        gameweek=8,
        player_in_fpl_id=8,
        player_in_cost=50,
    )
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season=season,
        gameweek=10,
        squad_ids=[18 if p == 8 else p for p in range(1, 16)],
        selling_prices={"8": 30},
        planned_lineup={"captain": 18},
    )
    # A club change leaves four permanent players at one club. Holding remains possible.
    api.fetch_bootstrap_static.return_value["elements"][3]["team"] = 1
    current_history.delete()
    api.fetch_team_history.return_value = {"current": [{"event": 9}], "chips": []}
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        with (
            pytest.raises(DecisionUnavailable),
            patch(
                "rivals.services.window_results.compute_paths",
                side_effect=AssertionError("search ran before chip history"),
            ) as search,
        ):
            compute_window(manager.pk, lambda: None)
        search.assert_not_called()
        assert published(manager) is None
        api.fetch_team_history.return_value = {
            "current": [{"event": 10}],
            "chips": [{"event": 10, "name": "freehit"}],
        }
        gw = GameweekData.objects.create(
            team=manager.team, season=season, gameweek=10, bank=0
        )
        with pytest.raises(DecisionUnavailable):
            compute_window(manager.pk, lambda: None)
        gw.chip_name = "freehit"
        gw.save()
        Transfer.objects.create(
            team=manager.team,
            season=season,
            gameweek=10,
            player_in_fpl_id=8,
            player_in_cost=30,
        )
        compute_window(manager.pk, lambda: None)
        frozen = published(manager).frame
        assert 8 in frozen["ids"] and 18 not in frozen["ids"]
        assert frozen["bank"] == 20 and frozen["last_fh"] == 10
        assert frozen["sales"]["8"] == 50 and "18" not in frozen["sales"]
        assert not frozen["lineup"]


def test_pin_uses_its_own_publication_and_recovers_abandoned_job(manager, client):
    from datetime import timedelta
    from background_task.models import Task
    from django.utils import timezone
    from rivals.services.window_results import request_pin, search_key

    now = timezone.now()
    f = frame((18,))
    f.update(fpl_team_id=manager.team.fpl_team_id, season="2026/27")
    base = WindowSearch.objects.create(
        user=manager,
        team=manager.team,
        fingerprint=search_key(f, {}),
        frame=f,
        deadline=now + timedelta(days=1),
        complete=True,
        prepared_at=now,
        result=compute_paths(f, {}),
    )
    pin = {"week": 18, "chip": BOOST}
    row = request_pin(base, pin)
    jobs = Task.objects.get_task(deepen_window_search.name, args=(row.pk, base.pk))
    jobs.update(locked_at=now)
    request_pin(base, pin)
    assert jobs.count() == 1
    jobs.delete()
    request_pin(base, pin)
    assert jobs.count() == 1
    WindowSearch.objects.create(
        user=manager,
        team=manager.team,
        fingerprint="other",
        frame={**f, "bank": 5},
        deadline=base.deadline,
        complete=True,
        prepared_at=now,
    )
    deepen_window_search.now(row.pk, base.pk)
    row.refresh_from_db()
    assert row.complete and row.result["paths"][0]["rows"][0]["chip"] == BOOST
    login(client, manager)
    params = {"week": 18, "chip": FREE_HIT}
    pin = read_pin(params, f)
    pinned = request_pin(base, pin)
    deepen_window_search.now(pinned.pk, base.pk)
    pinned.refresh_from_db()
    WindowSearch.objects.filter(pk=base.pk).update(
        prepared_at=now + timedelta(seconds=1)
    )
    response = client.get(reverse("rivals:decisions.window"), params)
    choices = response.context["routes"]
    assert choices[0]["label"] == "Your Free Hit squad"
    assert choices[0]["rows"][0]["ids"] == pinned.result["personal"]["rows"][0]["ids"]
    assert choices[1]["label"] == "Best score with your choices"
    assert choices[0]["token"] != choices[1]["token"]


def test_window_comparison_warns_when_no_plan_fits_and_survives_refresh(
    manager, client
):
    from django.utils import timezone
    from rivals.services.window_results import search_key

    login(client, manager)
    now = timezone.now()
    f = frame((15,))
    f.update(season="2026/27")
    del f["sales"]["10"]
    f["players"]["10"]["price"] = 55
    f["players"]["16"]["price"] = 55
    f["players"]["8"]["price"] = 60
    f["players"]["10"]["scores"] = [0]
    f["players"]["9"]["scores"] = [50]
    f["players"]["16"]["scores"] = [50]
    f["chips"] = [[FREE_HIT, 15, 15]]
    f["players"]["9"]["price"] = f["sales"]["9"] = 60
    base = WindowSearch.objects.create(
        user=manager,
        team=manager.team,
        fingerprint=search_key(f, {}),
        frame=f,
        deadline=now + timezone.timedelta(days=1),
        prepared_at=now,
        complete=True,
        result=compute_paths(f, {}),
    )
    params = {
        "ahead": "1",
        "week": "15",
        "move": "buy",
        "out": "8",
        "in": "16",
        "chip": "none",
    }
    url = reverse("rivals:decisions.window")
    pending = client.get(url, params, HTTP_HX_REQUEST="true")
    assert pending.context["pin_pending"]
    assert b"Comparing plans" in pending.content
    row = WindowSearch.objects.get(pin=read_pin(params, f))
    deepen_window_search.now(row.pk, base.pk)

    poll = client.get(url, {**params, "partial": 1}, HTTP_HX_REQUEST="true")
    assert poll.context["no_match"]
    assert "HX-Push-Url" not in poll.headers
    assert b'role="status" class="app-notice app-notice-warning ' in poll.content
    assert b"No plan fits these choices" in poll.content
    assert b"Best score without your choices" in poll.content
    assert not DecisionRecord.objects.exists()

    refreshed = client.get(pending.headers["HX-Push-Url"])
    assert refreshed.context["editor"]["out"] == "8"
    assert refreshed.content.index(b'id="window-editor"') < refreshed.content.index(
        b"No plan fits these choices"
    )

    params["out"] = "10"
    pending = client.get(url, params)
    row = WindowSearch.objects.get(pin=pending.context["pin"])
    deepen_window_search.now(row.pk, base.pk)
    estimated = client.get(url, params)
    assert not estimated.context["no_match"]
    row.refresh_from_db()
    assert row.result["baseline"] == base.result["baseline"]
    week = estimated.context["routes"][0]["rows"][0]
    assert 16 in week["ids"] and 10 not in week["ids"]
    assert week["bank"] == 0
    assert "Estimated sale £5.5m" in estimated.content.decode()

    params["out"] = "9"
    valid = client.get(url, params)
    row = WindowSearch.objects.get(pin=valid.context["pin"])
    deepen_window_search.now(row.pk, base.pk)
    result = client.get(url, params)
    assert not result.context["no_match"]
    choice = result.context["routes"][0]
    assert choice["label"] == "Your choices" and choice["token"]
    assert [(move["out"], move["in"]) for move in choice["rows"][0]["moves"]] == [
        (9, 16)
    ]
    assert not DecisionRecord.objects.exists()

    reset = client.get(url, {"ahead": "1"}, HTTP_HX_REQUEST="true")
    assert not client.get(reset.headers["HX-Push-Url"]).context["pin"]


def test_window_explains_a_missing_saved_sale_alongside_a_valid_edit(manager, client):
    from django.utils import timezone
    from rivals.services.window_results import search_key

    login(client, manager)
    now = timezone.now()
    f = frame((15,))
    f.update(season="2026/27")
    f["players"]["8"]["name"] = "Rogers"
    f["players"]["9"]["name"] = "Doku"
    f["players"]["16"]["name"] = "Barnes"
    original = {"week": 15, "move": "buy", "out": 8, "in": 16, "chip": "none"}
    route = compute_paths(f, original)["paths"][0]
    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season=f["season"],
        gameweek=15,
        fingerprint="saved-with-confirmed-price",
        snapshot={"window": route},
    )

    del f["sales"]["8"]
    assert WindowPlanner(f).replay(route["rows"]) is not None
    f["players"]["8"]["price"] = 0
    assert WindowPlanner(f).replay(route["rows"]) is None
    base = WindowSearch.objects.create(
        user=manager,
        team=manager.team,
        fingerprint=search_key(f, {}),
        frame=f,
        deadline=now + timezone.timedelta(days=1),
        prepared_at=now,
        complete=True,
        result={
            **compute_paths(f, {}),
            "saved_id": record.pk,
            "saved_fingerprint": record.fingerprint,
        },
    )
    url = reverse("rivals:decisions.window")
    params = {**original, "out": 9, "plan": record.pk, "revision": record.fingerprint}
    pending = client.get(url, params)
    row = WindowSearch.objects.get(pin=pending.context["pin"])
    deepen_window_search.now(row.pk, base.pk)

    compared = client.get(url, {**params, "partial": 1})
    assert not compared.context["no_match"]
    assert "Your choices" == compared.context["routes"][0]["label"]
    assert compared.context["routes"][0]["token"]
    assert (
        "The saved GW15 transfer Rogers → Barnes cannot be priced because there is no price on record for Rogers."
        in compared.content.decode()
    )
    assert b"no longer fits" not in compared.content


def test_window_waits_for_earlier_chip_and_accepts_corrected_holdings(
    manager, api, current_history
):
    from rivals.models import GameweekData, TeamPlanningInput
    from rivals.services.decision_engine import DecisionEngine, DecisionUnavailable
    from rivals.services.window_planner import freeze_window

    api.fetch_team_history.return_value["chips"] = [{"event": 8, "name": FREE_HIT}]
    corrected = [17 if pid == 4 else pid for pid in range(1, 16)]
    api.fetch_bootstrap_static.return_value["elements"][16]["team"] = 1
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        squad_ids=corrected,
        squad_confirmed=True,
    )
    with pytest.raises(DecisionUnavailable):
        DecisionEngine(manager, api).load(require_current_history=True)
    GameweekData.objects.create(
        team=manager.team, season="2026/27", gameweek=8, chip_name=FREE_HIT
    )
    engine = DecisionEngine(manager, api).load(require_current_history=True)
    frozen = freeze_window(engine)
    assert frozen["ids"] == corrected and FREE_HIT not in [
        chip for chip, _, _ in frozen["chips"]
    ]
    with pytest.raises(ValueError, match="3 players"):
        engine.validate_squad(corrected)


def test_changed_gw12_budget_hands_off_to_a_fresh_worker(manager, api, current_history):
    from datetime import timedelta
    from background_task.models import Task
    from django.utils import timezone
    from rivals.models import SyncState, TeamPlanningInput
    from rivals.services.window_results import published, queue_window
    from rivals.tasks import refresh_resource
    from tests.unit.test_decision_engine import NOW

    events = api.fetch_bootstrap_static.return_value["events"]
    api.fetch_team_history.return_value = {"current": [{"event": 11}], "chips": []}
    manager.team.squad_histories.update(gameweek=11)
    current_history.gameweek = 11
    current_history.save()
    key = f"window_plan:{manager.pk}"
    with (
        patch("django.utils.timezone.now", return_value=NOW + timedelta(days=5)),
        patch("rivals.services.decision_engine.FplApiService", return_value=api),
    ):
        SyncState.objects.create(
            key="context",
            kind="context",
            last_success_at=timezone.now(),
            payload={"events": events},
        )
        inputs = TeamPlanningInput.objects.create(
            user=manager, team=manager.team, season="2026/27", gameweek=12, bank="1.0"
        )
        assert queue_window(manager.pk, manager.team_id)
        state = SyncState.objects.get(key=key)
        original = state.generation

        def edit_during_search(frame, pin):
            assert frame["weeks"][0] == 12 and frame["bank"] == 10
            result = compute_paths(frame, pin)
            inputs.bank = Decimal("2.3")
            inputs.save()
            return result

        with patch("rivals.services.window_results.compute_paths", edit_during_search):
            refresh_resource.now(key, original)
        state.refresh_from_db()
        assert state.status == "queued" and state.generation == original + 1
        assert state.last_success_at is None and published(manager) is None
        assert Task.objects.get_task(
            refresh_resource.name, args=(key, state.generation)
        ).exists()
        refresh_resource.now(key, state.generation)
        state.refresh_from_db()
        assert state.status == "ok" and state.payload["stamp"] == "2026/27:11"
        assert state.payload["week"] == 12 and published(manager).frame["bank"] == 23
        assert not queue_window(manager.pk, manager.team_id)
        with patch("rivals.services.window_results.VERSION", VERSION + 1):
            assert published(manager) is None
            assert queue_window(manager.pk, manager.team_id)


def test_window_reprices_estimated_sales_and_rechecks_revision_at_publication(
    client, manager, api, current_history
):
    from datetime import timedelta
    from rivals.models import TeamPlanningInput
    from rivals.services.window_results import compute_window, published
    from tests.unit.test_decision_engine import initial_payload

    login(client, manager)
    api.fetch_bootstrap_static.return_value["elements"][7]["now_cost"] = 54
    url = reverse("rivals:decisions.workspace")
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        compute_window(manager.pk, lambda: None)
        first = published(manager)
        assert first.frame["sales"] == {}
        solver = WindowPlanner(first.frame)
        assert solver.transfer(solver.root, [(8, 18)]).bank == 9

        form = client.get(url).context["form"]
        payload = initial_payload(form)
        assert (
            not payload["sell_7"]
            and form.fields["sell_7"].widget.attrs["placeholder"] == "5.4"
        )
        client.post(url, {**payload, "sell_7": "5.4"})
        inputs = TeamPlanningInput.objects.get(user=manager, gameweek=11)
        assert inputs.selling_prices == {"8": 54}

        def edit_before_publish():
            TeamPlanningInput.objects.filter(pk=inputs.pk).update(
                bank=Decimal("1.5"), updated_at=inputs.updated_at + timedelta(seconds=1)
            )

        assert compute_window(manager.pk, edit_before_publish) is None
        assert published(manager).pk == first.pk
        compute_window(manager.pk, lambda: None)
        latest = published(manager)
        assert latest.frame["sales"] == {"8": 54} and latest.frame["bank"] == 15
        solver = WindowPlanner(latest.frame)
        assert solver.transfer(solver.root, [(8, 18)]).bank == 14


def test_missing_market_quotes_use_the_latest_recorded_price_in_the_season(
    manager, api
):
    from datetime import timedelta
    from rivals.models import Player
    from rivals.services.decision_engine import DecisionEngine
    from rivals.services.window_planner import freeze_window
    from tests.unit.test_decision_engine import NOW

    elements = api.fetch_bootstrap_static.return_value["elements"]
    for pid in (8, 9, 10, 16):
        elements[pid - 1]["now_cost"] = None
    for pid in (8, 9):
        player = Player.objects.create(
            fpl_id=pid,
            season="2026/27",
            web_name=f"P{pid}",
            element_type=3,
            now_cost=54,
        )
        recorded = NOW + timedelta(minutes=1 if pid == 8 else -1)
        Player.objects.filter(pk=player.pk).update(updated_at=recorded)
    Player.objects.create(
        fpl_id=10,
        season="2025/26",
        web_name="Previous season",
        element_type=3,
        now_cost=89,
    )

    frame = freeze_window(DecisionEngine(manager, api).load())
    solver = WindowPlanner(frame)
    assert frame["sales"] == {}
    assert [solver.sale[pid] for pid in (8, 9, 10)] == [54, 50, 50]
    assert solver.transfer(solver.root, [(8, 18)]).bank == 9
    assert not frame["players"]["16"]["buy"]


def test_edit_between_publication_and_success_requests_refresh(
    manager, api, current_history
):
    from datetime import timedelta
    from django.utils import timezone
    from rivals.models import TeamPlanningInput, SyncState
    from rivals.services.window_results import compute_window, queue_window
    from rivals.services.gameweek_context_service import GameweekContextService

    ctx = GameweekContextService.derive(
        api.fetch_bootstrap_static.return_value["events"]
    )
    settings = TeamPlanningInput.objects.create(
        user=manager, team=manager.team, season=ctx["season"], gameweek=11
    )
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        payload = compute_window(manager.pk, lambda: None)
    success_at = timezone.now() + timedelta(seconds=2)
    SyncState.objects.create(
        key=f"window_plan:{manager.pk}",
        kind="window_plan",
        object_id=manager.pk,
        last_success_at=success_at,
        status="ok",
        payload=payload,
    )
    assert not queue_window(manager.pk, manager.team_id, ctx)
    TeamPlanningInput.objects.filter(pk=settings.pk).update(
        bank=10, updated_at=success_at - timedelta(seconds=1)
    )
    assert queue_window(manager.pk, manager.team_id, ctx)


def test_saved_window_revises_one_journal_entry_and_can_resume_an_older_path(
    client, manager
):
    from django.core import signing
    from django.utils import timezone
    from datetime import timedelta
    from rivals.models import TeamPlanningInput
    from rivals.services.decision_engine import digest
    from rivals.services.window_results import search_key

    login(client, manager)
    deadline = timezone.now() + timedelta(days=1)

    def publication(start):
        f = frame(range(start, start + 6))
        f.update(season="2026/27", deadline=deadline.isoformat())
        solver = WindowPlanner(f)
        hold = solver.search(hold=True)[0]
        baseline = solver.describe(hold, hold)
        paths = []
        for chip in (BOOST, FREE_HIT):
            rows = [
                {
                    "gameweek": w,
                    "moves": [],
                    "chip": chip if i == 0 else "",
                    "ids": f["ids"],
                }
                for i, w in enumerate(f["weeks"])
            ]
            paths.append(solver.describe(solver.replay(rows), hold))
        row = WindowSearch.objects.create(
            user=manager,
            team=manager.team,
            fingerprint=search_key(f, {}),
            pin={},
            frame=f,
            complete=True,
            deadline=deadline,
            prepared_at=timezone.now(),
            result={"baseline": baseline, "paths": paths},
        )
        return f, row

    def save(row, index):
        token = signing.dumps(
            [manager.pk, row.pk, digest(row.result["paths"][index])], salt="window-plan"
        )
        response = client.post(
            reverse("rivals:decisions.window.save"), {"choice": token}
        )
        assert response.status_code == 302

    with (
        patch("rivals.views.window_views.DecisionEngine") as engine,
        patch("rivals.views.window_views.freeze_window") as freeze,
    ):
        engine.return_value.load.return_value.team = manager.team
        engine.return_value.load.return_value.model_info.return_value = {}
        engine.return_value.load.return_value.inputs.return_value = {}
        f, first = publication(14)
        freeze.return_value = f
        save(first, 0)
        record = DecisionRecord.objects.get()
        select = reverse("rivals:decisions.select", args=[record.pk])
        original = record.fingerprint
        edited_choice = signing.dumps(
            [manager.pk, first.pk, digest(first.result["paths"][1])], salt="window-plan"
        )
        client.post(
            reverse("rivals:decisions.window.save"),
            {"plan": record.pk, "revision": "stale", "choice": edited_choice},
        )
        record.refresh_from_db()
        assert record.fingerprint == original
        assert (
            TeamPlanningInput.objects.get(gameweek=14).active_decision_id == record.pk
        )
        original_week = record.snapshot["chosen"]["lineups"][0]
        original_hold = record.snapshot["report"]["baseline"]["lineups"][0]
        record.outcomes = {"weeks": {"14": {"plan": 66, "hold": 60}}, "complete": False}
        record.status = "acted"
        record.save(update_fields=["outcomes", "status"])
        f, next_week = publication(15)
        freeze.return_value = f
        client.post(
            reverse("rivals:decisions.window.save"),
            {
                "plan": record.pk,
                "revision": original,
                "choice": signing.dumps(
                    [manager.pk, next_week.pk, digest(next_week.result["paths"][1])],
                    salt="window-plan",
                ),
            },
        )
        assert DecisionRecord.objects.get(pk=record.pk).fingerprint != original
        save(next_week, 1)
        assert DecisionRecord.objects.count() == 1
        from rivals.services.saved_window import save_path

        route = next_week.result["paths"][0]
        with pytest.raises(ValueError, match="saved path has changed"):
            save_path(
                manager,
                f,
                route,
                next_week.result["baseline"],
                original,
                {},
                {},
                resume=record,
            )
        with pytest.raises(ValueError, match="deadline has passed"):
            save_path(
                manager,
                {**f, "deadline": timezone.now().isoformat()},
                route,
                next_week.result["baseline"],
                original,
                {},
                {},
            )
        record.refresh_from_db()
        assert record.snapshot["chosen"]["lineups"][0] == original_week
        assert record.snapshot["report"]["baseline"]["lineups"][0] == original_hold
        assert record.snapshot["report"]["weeks"] == list(range(14, 21))
        assert [r["gameweek"] for r in record.snapshot["window"]["rows"]] == list(
            range(15, 21)
        )
        assert record.outcomes["weeks"]["14"]["plan"] == 66
        assert (
            TeamPlanningInput.objects.get(gameweek=15).active_decision_id == record.pk
        )
        assert record.status == "planned"
        assert record.snapshot["revisions"][0]["status"] == "acted"
        assert len(record.snapshot["revisions"]) == 1
        assert record.snapshot["window"]["rows"][0]["chip"] == FREE_HIT
        # After the one-week deviation, resume the original choices from GW16.
        f, _ = publication(16)
        upcoming = {"season": "2026/27", "decision_gameweek": 16}
        with patch(
            "rivals.services.gameweek_context_service.GameweekContextService.cached",
            return_value=upcoming,
        ):
            journal = client.get(reverse("rivals:decisions.journal"))
        assert journal.context["journal_stats"]["total"] == 1
        assert b"Use this plan" in journal.content and b"Version 1" in journal.content
        from rivals.services.saved_window import selected_decision

        assert selected_decision(manager, "2026/27", 16).pk == record.pk
        assert selected_decision(manager, "2026/27", 21) is None
        assert selected_decision(manager, "2027/28", 16) is None
        with (
            patch("rivals.views.decision_views.DecisionEngine") as current,
            patch("rivals.services.window_planner.freeze_window", return_value=f),
        ):
            current.return_value.load.return_value = (
                engine.return_value.load.return_value
            )
            current.return_value.load.return_value.context = upcoming
            assert client.post(select, {"revision": "unknown"}).url == reverse(
                "rivals:decisions.journal"
            )
            with patch.dict(upcoming, season="2027/28"):
                assert client.post(select, {"revision": original}).url == reverse(
                    "rivals:decisions.journal"
                )
            with patch(
                "rivals.services.window_planner.WindowPlanner.replay", return_value=None
            ):
                assert client.post(select, {"revision": original}).url == reverse(
                    "rivals:decisions.journal"
                )
            response = client.post(select, {"revision": original})
            assert response.url == reverse("rivals:decisions")
        record.refresh_from_db()
        assert record.snapshot["window"]["rows"][0]["chip"] == ""
        assert record.snapshot["chosen"]["lineups"][0] == original_week
        assert record.snapshot["chosen"]["lineups"][1]["chip"] == FREE_HIT
        assert record.snapshot["window"]["rows"][-1]["gameweek"] == 21
        assert record.snapshot["report"]["weeks"] == list(range(14, 22))
        assert [w["gameweek"] for w in record.snapshot["locked_rows"]] == [14, 15]
        assert DecisionRecord.objects.count() == 1


def test_journal_rounds_forecast_gain(manager, client):
    login(client, manager)
    DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=14,
        fingerprint="precision",
        snapshot={"chosen": {"net_gain": 7.502760196872316}},
    )
    html = client.get(reverse("rivals:decisions.journal")).content.decode()
    assert "+7.5<small>" in html and "7.502760" not in html


def test_worker_carries_legacy_window_into_next_deadline(
    client, manager, api, current_history
):
    from rivals.models import TeamPlanningInput
    from rivals.services.saved_window import activate_record
    from rivals.services.window_results import compute_window, published

    login(client, manager)
    old = frame(range(10, 16))
    old["chips"] = []
    old["ids"][7] = 16
    old["sales"]["16"] = 50
    solver = WindowPlanner(old)
    hold = solver.search(hold=True)[0]
    decisions = [{"gameweek": w, "moves": [], "chip": ""} for w in old["weeks"]]
    decisions[0]["moves"] = [{"out": 16, "in": 8}]
    decisions[2]["moves"] = [{"out": 3, "in": 17}]
    route = solver.describe(solver.replay(decisions), hold)
    TeamPlanningInput.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=11,
        selling_prices={"3": 50},
    )
    record = DecisionRecord.objects.create(
        user=manager,
        team=manager.team,
        season="2026/27",
        gameweek=10,
        fingerprint="legacy-hold-window",
        snapshot={
            "window": route,
            "chosen": {"lineups": route["rows"]},
            "report": {"weeks": old["weeks"], "baseline": {"lineups": route["rows"]}},
        },
    )
    activate_record(record)
    with patch("rivals.services.decision_engine.FplApiService", return_value=api):
        preview = client.get(reverse("rivals:decisions.preview"))
        opening = preview.context["route_weeks"][0]
        assert opening["gameweek"] == 11
        assert opening["net_points"] == round(route["rows"][1]["points"], 1)
        compute_window(manager.pk, lambda: None)
        result = published(manager).result
        assert result["saved_id"] == record.pk
        rows = result["saved"]["rows"]
        assert [w["gameweek"] for w in rows] == list(range(11, 17))
        assert 8 in rows[0]["ids"] and not rows[0]["moves"]
        assert rows[1]["moves"][0]["out"] == 3 and rows[1]["moves"][0]["in"] == 17
        assert all(not (w["chip"] or w["moves"]) for w in rows[2:-1])
        response = client.get(reverse("rivals:decisions.window"))
        saved = next(
            r for r in response.context["routes"] if r["label"] == "Your saved plan"
        )
        assert saved["extended_after"] == 15
        preview = client.get(reverse("rivals:decisions.preview"))
        assert preview.content.count(b">Suggested XI</span>") == 1
        assert preview.content.count(b">Saved path XI</span>") == 5
        outlook = preview.context["route_weeks"]
        assert [week["gameweek"] for week in outlook] == list(range(11, 17))
        assert [week["net_points"] for week in outlook] == [
            round(row["points"], 1) for row in rows
        ]
        # A separate single-deadline choice can temporarily be active.
        legacy = DecisionRecord.objects.create(
            user=manager,
            team=manager.team,
            season="2026/27",
            gameweek=11,
            fingerprint="editor-choice",
            snapshot={"chosen": {"moves": []}},
        )
        activate_record(legacy)
        response = client.get(reverse("rivals:decisions.window"))
        assert response.context["has_window_plan"]
        rejected = client.post(
            reverse("rivals:decisions.window.save"),
            {"choice": saved["token"]},
            follow=True,
        )
        assert b"The search updated" in rejected.content
        choice = response.context["routes"][0]["token"]
        assert (
            client.post(
                reverse("rivals:decisions.window.save"), {"choice": choice}
            ).status_code
            == 302
        )
        # Refresh the continuation against the newly active version.
        compute_window(manager.pk, lambda: None)
        response = client.get(reverse("rivals:decisions.window"))
        saved = next(
            r for r in response.context["routes"] if r["label"] == "Your saved plan"
        )
        assert (
            client.post(
                reverse("rivals:decisions.window.save"), {"choice": saved["token"]}
            ).status_code
            == 302
        )
    record.refresh_from_db()
    assert DecisionRecord.objects.filter(snapshot__window__isnull=False).count() == 1
    assert record.snapshot["report"]["weeks"] == list(range(10, 17))
    assert record.snapshot["locked_rows"] == route["rows"][:1]


@pytest.mark.parametrize("chip", ["", BOOST, FREE_HIT])
def test_replay_keeps_the_managers_opening_xi_and_captains(chip):
    f = frame((17, 18))
    solver = WindowPlanner(f)
    ids = [16 if pid == 8 else pid for pid in f["ids"]]
    moves = [] if chip == FREE_HIT else [{"out": 8, "in": 16}]
    xi = [2, 3, 4, 5, 16, 9, 10, 11, 13, 14, 15]
    row = dict(
        gameweek=17,
        chip=chip,
        moves=moves,
        ids=ids,
        xi=xi,
        captain=16,
        vice=2,
        selection="planned",
    )
    path = solver.replay([row], extend_window=False)
    result = solver.describe(path, path)["rows"][0]
    assert result["xi"] == xi
    assert (result["captain"], result["vice"]) == (16, 2)
    scoring = ids if chip == BOOST else xi
    assert result["points"] == sum(solver.scores[0][pid] for pid in [*scoring, 16])
    assert solver.replay([{**row, "vice": 16}]) is None


def test_renewed_chips_stay_available_for_later_but_manual_dates_still_work():
    f = frame((19, 20, 21))
    f["chips"] = [[BOOST, 1, 19], [BOOST, 20, 38], [FREE_HIT, 20, 38]]
    for p in f["players"].values():
        p["scores"] = [5, 5, 5]
    f["players"]["16"]["scores"][1] = 30
    f["players"]["16"]["price"] = 51
    f["players"]["17"]["price"] = 49
    result = compute_paths(f, {})
    for route in [*result["paths"], result["baseline"]]:
        assert not any(row["chip"] for row in route["rows"][1:])
    assert result["paths"][0]["rows"][0]["chip"] == BOOST
    assert next(t for t in result["timings"] if t["week"] == 19)["gap"] == 0
    assert any(t["week"] == 20 and t["chip"] == BOOST for t in result["timings"])
    for chip in (BOOST, FREE_HIT):
        pinned = compute_paths(f, {"week": 20, "chip": chip})["paths"][0]
        assert pinned["rows"][1]["chip"] == chip
        assert WindowPlanner(f).replay(pinned["rows"]) is not None


def test_bench_boost_accepts_exactly_15_points_with_fractional_xi():
    f = frame((20,))
    f["chips"] = [[BOOST, 20, 38]]
    for player in f["players"].values():
        player["scores"] = [3.75]
    f["players"]["1"]["scores"] = [7]
    f["players"]["3"]["scores"] = [4.1]
    f["players"]["2"]["fixtures"] = [["A (H)", "B (A)"]]
    assert WindowPlanner(f).search(hold=True)[0].rows[0].chip == BOOST


def test_automatic_renewed_chips_recognise_doubles_blanks_and_expiry():
    f = frame((20, 21))
    f["chips"] = [[BOOST, 20, 38], [FREE_HIT, 20, 38]]
    for p in f["players"].values():
        p["fixtures"][0] = ["A (H)", "B (A)"]
        p["scores"] = [7, 6]
    assert WindowPlanner(f).search(hold=True)[0].rows[0].chip == BOOST
    for i in f["ids"]:
        f["players"][str(i)]["fixtures"][0] = []
        f["players"][str(i)]["scores"][0] = 0
    for i in ("16", "17"):
        f["players"][i]["scores"][0] = 12
    assert WindowPlanner(f).search(hold=True)[0].rows[0].chip == FREE_HIT
    end = frame((37, 38))
    end["chips"] = [[BOOST, 20, 38]]
    assert any(r.chip == BOOST for r in WindowPlanner(end).search(hold=True)[0].rows)


def test_selling_now_is_compared_with_waiting_one_deadline():
    f = frame((20, 21))
    f["chips"] = []
    for p in f["players"].values():
        p["scores"] = [3, 3]
    f["players"]["16"]["scores"] = [5, 10]
    result = compute_paths(f, {})
    assert result["paths"][0]["rows"][0]["moves"]
    wait = next(r for r in result["paths"] if not r["rows"][0]["moves"])
    assert wait["rows"][1]["moves"]
    assert wait["total"] < result["paths"][0]["total"]


@pytest.mark.parametrize("outcome", ["published", "failed", "stalled"])
def test_missing_squad_refresh_dependency(
    client, manager, api, current_history, outcome
):
    from background_task.models import Task
    from django.utils import timezone

    from rivals.models import SyncState
    from rivals.services.fpl_snapshot_service import publish_snapshots
    from rivals.services.window_results import published, queue_window
    from rivals.tasks import refresh_resource

    login(client, manager)
    bootstrap = api.fetch_bootstrap_static.return_value
    SyncState.objects.create(
        key="context",
        kind="context",
        last_success_at=timezone.now(),
        payload={"events": bootstrap["events"]},
    )
    publish_snapshots(
        {
            "bootstrap": bootstrap,
            "fixtures": api.fetch_fixtures_data.return_value,
            "history:2026/27:101": api.fetch_team_history.return_value,
        }
    )
    manager.team.squad_histories.all().delete()
    assert queue_window(manager.pk, manager.team_id)
    job = SyncState.objects.get(key=f"window_plan:{manager.pk}")
    generation = job.generation
    refresh_resource.now(job.key, generation)
    job.refresh_from_db()
    assert SyncState.objects.filter(kind="squad", status="queued").count() == 1
    assert job.status == "queued" and job.generation == generation + 1
    assert job.failures == 0 and published(manager) is None

    def resume():
        args, kwargs = (
            Task.objects.filter(task_name=refresh_resource.name).latest("pk").params()
        )
        assert args[:2] == [job.key, job.generation]
        refresh_resource.now(*args, **kwargs)
        job.refresh_from_db()

    if outcome == "failed":
        squad = SyncState.objects.get(kind="squad")
        with patch(
            "rivals.services.squad_history_service.SquadHistoryService.load",
            return_value=([], "unavailable"),
        ):
            refresh_resource.now(squad.key, squad.generation)
        squad.refresh_from_db()
        assert squad.status == "error" and squad.failures == 1
        resume()
    elif outcome == "stalled":
        for _ in range(3):
            resume()
    if outcome != "published":
        assert job.status == "error" and job.failures == 1
        assert job.next_attempt_at > timezone.now()
        assert published(manager) is None
        return

    url = reverse("rivals:decisions.workspace")
    response = client.get(url, HTTP_HX_REQUEST="true")
    assert b"retry=1" in response.content
    assert (
        b"retry=4"
        not in client.get(url, {"retry": "3"}, HTTP_HX_REQUEST="true").content
    )
    assert b"retry=1" not in client.post(url, HTTP_HX_REQUEST="true").content

    publish_snapshots(
        {"picks:2026/27:101:10": {"picks": [{"element": pid} for pid in range(1, 16)]}}
    )
    resume()
    assert job.status == "ok" and published(manager) is not None
    assert client.get(url, {"retry": "1"}, HTTP_HX_REQUEST="true").context["report"]
