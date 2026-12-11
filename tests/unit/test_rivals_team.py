from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.test import Client
from django.utils.html import strip_tags

from rivals.models import FplSnapshot, RivalsGameweek, SyncState
from rivals.services import rivals_team, scout_selection
from rivals.services.best_xi_study import choose_for_overlap, draw_points
from rivals.services.forecast_evaluation import select_xi
from rivals.services.rivals_team_planner import TeamPlanner, choose_team
from rivals.services.rivals_team_results import (
    RankBand,
    rank_band,
    score_team,
    settled_ranks,
)

NOW = datetime(2026, 12, 11, 11, tzinfo=timezone.utc)
DEADLINE = datetime(2026, 12, 12, 13, 30, tzinfo=timezone.utc)
RECEIPT = json.loads(
    (
        Path(rivals_team.__file__).parents[1] / "data/opening_team_2026_27.json"
    ).read_text()
)


def stats_for(d):
    return {
        p: dict(total_points=2, minutes=90, red_cards=0, yellow_cards=0)
        for p in d["xi"] + d["bench"]
    }


def test_launch_and_carried_positions_are_legal():
    d = RECEIPT["decision"]
    roster = d["xi"] + d["bench"]
    assert len(set(roster)) == 15 and len(d["xi"]) == 11
    assert Counter(d["players"][str(p)]["pos"] for p in roster) == {
        1: 2,
        2: 5,
        3: 5,
        4: 3,
    }
    assert max(Counter(d["players"][str(p)]["club"] for p in roster).values()) <= 3
    assert sum(d["purchases"].values()) + d["bank"] == 1000
    assert {d["captain"], d["vice"]} <= set(d["xi"]) and d["captain"] != d["vice"]
    assert d["start"] == 15 and d["ft"] == 1 and not d["moves"]


@pytest.mark.parametrize(
    "chip,extra,bench_points",
    [
        ("", 1, 0),
        ("freehit", 1, 0),
        ("wildcard", 1, 0),
        ("3xc", 2, 0),
        ("bboost", 1, 8),
    ],
)
def test_settlement_applies_chip_captain_and_hit(chip, extra, bench_points):
    d = {**RECEIPT["decision"], "chip": chip, "hit": 4}
    stats = stats_for(d)
    stats[d["captain"]]["total_points"] = 8
    score = score_team(d, stats)
    assert score["gross"] == 28 + 8 * extra + bench_points
    assert score["net"] == score["gross"] - 4
    assert score_team(d, {}) is None


def test_lone_absent_defender_preserves_three_defender_minimum():
    d = {**RECEIPT["decision"], "chip": ""}
    defenders = [p for p in d["xi"] if d["players"][str(p)]["pos"] == 2]
    assert len(defenders) == 3
    keeper, first_def, second_def, midfielder = d["bench"]
    d["bench"] = [keeper, midfielder, first_def, second_def]
    stats = stats_for(d)
    stats[defenders[0]].update(minutes=0, total_points=0)

    score = score_team(d, stats)
    assert score["subs"] == [[defenders[0], first_def]]
    assert midfielder not in score["counted"]


def test_substitutions_bench_priority_formation_cards_and_vice():
    d = {**RECEIPT["decision"], "chip": "3xc"}
    stats = stats_for(d)
    keeper = d["xi"][0]
    absent_def = next(p for p in d["xi"] if d["players"][str(p)]["pos"] == 2)
    gk, def1, def2, mid = d["bench"]
    d["bench"] = [gk, mid, def1, def2]
    for pid in (d["captain"], keeper, absent_def):
        stats[pid].update(minutes=0, total_points=0)
    stats[d["vice"]]["total_points"] = 9
    stats[mid].update(minutes=0, yellow_cards=1, total_points=-1)
    s = score_team(d, stats)
    assert s["subs"] == [[keeper, gk], [d["captain"], mid], [absent_def, def1]]
    assert s["captain"] == d["vice"]
    stats[d["vice"]].update(minutes=0, total_points=0)
    assert score_team(d, stats)["captain"] is None


def test_scout_matches_historical_frozen_rows():
    data = json.loads((Path(__file__).parent / "data/scout_gw12_14.json").read_text())
    assert [w["gw"] for w in data] == [12, 13, 14]
    for w, expected in zip(
        data, [(0, 58, 0, 51), (1, 57, 2, 55), (0, 32, 2, 64)], strict=True
    ):
        actual = {int(p): v for p, v in w["actual"].items()}
        ours = scout_selection.compare(w["published"], w["target"], actual)
        pick = scout_selection.archived("2026/27", w["gw"])
        scout = scout_selection.compare(pick, w["target"], actual)
        assert (
            ours["matches"],
            ours["points"],
            scout["matches"],
            scout["points"],
        ) == expected
        assert "premierleague.com" in pick["source"]
    assert scout_selection.archived("2027/28", 15) is None


def test_rank_lookup_interior_tie_bounds_and_edges():
    rows = [(10, 1, 1), (8, 2, 2), (8, 2, 2), (8, 4, 4), (7, 1, 5), (4, 2, 6)]

    def page(n):
        batch = [
            {"entry": i, "total": p, "rank": rank}
            for i, (p, _, rank) in enumerate(rows)
        ][(n - 1) * 2 : n * 2]
        return {"standings": {"page": n, "results": batch}}

    counts = lambda i, _: rows[i][1]
    assert rank_band(page, 11, 1, counts, 6) == RankBand([1, 1])
    assert rank_band(page, 0, 1, counts, 6) == RankBand([7, 7])
    assert rank_band(page, 8, 2, counts, 6) == RankBand([2, 4])
    assert rank_band(page, 8, 3, counts, 6) == RankBand([4, 4])
    assert rank_band(page, 8, 3, lambda *_: None, 6) == RankBand(
        [2, 5], provisional=True
    )
    with pytest.raises(ValueError):
        rank_band(lambda n: None, 8, 1, counts, 6)


def make_frame():
    pos = [1] * 3 + [2] * 6 + [3] * 6 + [4] * 4
    return {
        i: dict(
            name=f"P{i}",
            pos=k,
            club=i % 9,
            price=50,
            buy=True,
            scores=[float(i % 7 + 1)] * 2,
        )
        for i, k in enumerate(pos, 1)
    }


def test_transfer_market_and_wildcard_restore():
    players = make_frame()
    d = choose_team(players, [15, 16], [], None, 1000)
    old = d["xi"][0]
    previous = deepcopy(d)
    d["purchases"][str(old)] = 41
    players[old]["price"] = 52
    frame = dict(
        weeks=[16, 17],
        players=players,
        chips=[("wildcard", 16, 17), ("freehit", 16, 17)],
        ids=list(map(int, d["purchases"])),
        bank=d["bank"],
        sales={
            int(k): min(players[int(k)]["price"], (players[int(k)]["price"] + v) // 2)
            for k, v in d["purchases"].items()
        },
        ft=2,
        last_fh=-1,
        lineup=None,
        rival=[],
    )
    planner = TeamPlanner(frame)
    assert planner.sale[old] == 46
    for i, p in players.items():
        if i not in planner.root.squad:
            p["scores"] = [20.0, 20.0]
    planner = TeamPlanner(frame)
    items = list(planner.choices(planner.root, 0, False))
    wc = next(p for p in items if p.rows[0].chip == "wildcard")
    assert wc.rows[0].hit == 0 and wc.ft == 2 and wc.squad == wc.rows[0].squad
    fh = next(p for p in items if p.rows[0].chip == "freehit")
    assert (
        fh.squad == planner.root.squad and fh.bank == planner.root.bank and fh.ft == 2
    )
    assert all(p.rows[1].chip != "freehit" for p in planner.choices(fh, 1, False))
    assert previous["purchases"] != d["purchases"]
    players[old]["price"] = 35
    with patch.object(TeamPlanner, "decision", return_value=fh.rows[0]):
        kept = choose_team(
            players,
            [16, 17],
            [{"name": "freehit", "start_event": 2, "stop_event": 19}],
            d,
            1000,
        )
    assert kept["permanent"] == d["permanent"] and kept["purchases"] == d["purchases"]
    assert kept["temporary_bank"] is not None


def test_four_match_selection_scores_joint_draws():
    data = make_frame()
    pool = [dict(id=i, team=p["club"], element_type=p["pos"]) for i, p in data.items()]
    means = {i: p["scores"][0] for i, p in data.items()}
    labels = select_xi(pool, means)["ids"]
    pick = choose_for_overlap(pool, [labels] * 6, means)
    assert pick["four_match_draws"] == 6 and set(pick["ids"]) == set(labels)


@pytest.mark.django_db
def test_deadline_publication_carry_and_final_results():
    events = [
        dict(id=1, deadline_time="2026-08-01T12:00:00Z"),
        dict(id=15, deadline_time=DEADLINE.isoformat()),
        dict(id=16, deadline_time=(DEADLINE + timedelta(days=7)).isoformat()),
    ]
    bootstrap = {"events": events}
    for key, payload in [("bootstrap", bootstrap), ("fixtures", [])]:
        FplSnapshot.objects.create(
            key=key,
            payload=payload,
            updated_at=NOW - timedelta(minutes=1),
            expires_at=DEADLINE + timedelta(days=14),
        )
    SyncState.objects.create(key="context", kind="context", payload={"events": events})
    with patch("django.utils.timezone.now", return_value=NOW):
        row = rivals_team.publish()
        assert (
            row.pk == rivals_team.publish().pk
            and row.best_xi["ids"] == RECEIPT["best_xi"]["ids"]
        )
        assert "scout" in row.comparisons
        response = Client().get("/rivals-team/")
        assert response.status_code == 200
        page = response.content.decode()
        assert "Haaland" in page and row.scout_source in page
        assert "Goalkeeper Dubravka 1st sub Diop 2nd sub Greaves 3rd sub Hughes" in (
            " ".join(strip_tags(page).split())
        )
    with patch(
        "django.utils.timezone.now", return_value=DEADLINE + timedelta(seconds=1)
    ):
        rivals_team.add_comparisons(row, {"late": {"ids": []}}, None)
        assert not rivals_team.publish()
        row.refresh_from_db()
        assert "late" not in row.comparisons
    events[1].update(finished=True, data_checked=True)
    api = Mock()
    api.fetch_bootstrap_static.return_value = bootstrap
    api.make_request.return_value = {}
    stats = [
        dict(
            id=player["id"],
            stats=dict(minutes=90, total_points=2, yellow_cards=0, red_cards=0),
        )
        for player in row.best_xi["pool"]
    ]
    api.fetch_gameweek_live.return_value = {"elements": stats}
    with patch("django.utils.timezone.now", return_value=DEADLINE + timedelta(days=1)):
        rivals_team.settle(api)
        rivals_team.settle(api)
        api.fetch_gameweek_live.assert_called_once()
        row.refresh_from_db()
        assert row.result["net"] == 26 and row.result["total"] == 26
        assert row.public_result == {
            "total_actual": 24,
            "total_predicted": row.best_xi["expected_points"],
            "hindsight_total": row.result["hindsight"],
            "xi_overlap": row.result["comparisons"]["published"]["matches"],
            "hindsight_xi": row.result["hindsight_ids"],
        }
        page = Client().get("/rivals-team/").content.decode()
        assert "Goalkeeper Dubravka 2 pts 1st sub Diop 2 pts" in " ".join(
            strip_tags(page).split()
        )
        assert "FPL Scout" in page and "Published Best XI" in page
        assert "Four-match" not in page and "4+ matches" not in page
        record = Client().get("/rivals-team/2026/15/record.json").json()
        assert set(record["comparisons"]) == {"fixture-difficulty", "scout"}
        assert set(record["result"]["comparisons"]) == {
            "published",
            "fixture-difficulty",
            "scout",
        }
    with patch("django.utils.timezone.now", return_value=DEADLINE + timedelta(days=8)):
        rivals_team.publish()
        carried = RivalsGameweek.objects.get(gameweek=16)
        assert carried.decision["carried"] and carried.decision["chip"] == ""
        assert carried.decision["ft"] == 2 and carried.best_xi == {}


@pytest.mark.django_db
def test_deadline_passed_during_commit_and_no_backdated_launch():
    assert rivals_team.opening_receipt("2026/27", 15, DEADLINE, DEADLINE) is None
    with patch("django.utils.timezone.now", side_effect=[NOW, DEADLINE]):
        assert (
            rivals_team.commit_week(
                "2026/27", 15, DEADLINE, dict(decision={}, best_xi={}), None
            )
            is None
        )
    assert not RivalsGameweek.objects.exists()


def test_scout_reader_resolves_club_and_single_name_and_requires_eleven():
    ids = scout_selection.archived("2026/27", 15)["ids"]
    names = [
        "Antonin Kinsky",
        "Gabriel",
        "Maxim De Cuyper",
        "Jair Cunha",
        "Bruno Fernandes",
        "Morgan Gibbs-White",
        "Florian Wirtz",
        "Harvey Barnes",
        "Jack Rudoni",
        "Erling Haaland",
        "Jean-Philippe Mateta",
    ]
    ps = [
        dict(
            id=p, first_name=n.split()[0], second_name=n.split()[-1], web_name=n, team=1
        )
        for p, n in zip(ids, names)
    ]
    ps.append(
        dict(
            id=999,
            first_name="Gabriel",
            second_name="Martinelli",
            web_name="Martinelli",
            team=1,
        )
    )
    teams = [{"id": 1, "name": "Arsenal"}]
    headings = "".join(f"<h5>{name} (Arsenal) £5.0m</h5>" for name in names)
    html = headings + "<p>Erling Haaland (£15.8m) is named captain.</p>"
    assert scout_selection.parse_article(html, ps, teams) == {
        "ids": ids,
        "captain": 411,
    }
    assert not scout_selection.parse_article(headings, ps, teams)
    for wording in (
        "retains the armband",
        "continues as captain",
        "is handed the armband",
    ):
        article_html = html.replace("is named captain", wording)
        assert scout_selection.parse_article(article_html, ps, teams) == {
            "ids": ids,
            "captain": 411,
        }
        assert not scout_selection.parse_article(
            article_html + "<p>Barnes retains the armband.</p>", ps, teams
        )
    assert not scout_selection.parse_article(
        html.replace("Jair Cunha", "Unknown"), ps, teams
    )
    assert not scout_selection.parse_article(html.replace("£5.0m", ""), ps, teams)
    article = "https://www.premierleague.com/en/news/99/scout-selection-best-fantasy-team-for-gameweek-16"
    feed = f"<urlset><url><loc>{article}</loc><lastmod>{NOW.date().isoformat()}</lastmod></url></urlset>"
    with patch(
        "rivals.services.scout_selection.requests.get",
        side_effect=[Mock(content=feed.encode()), Mock(content=html.encode())],
    ):
        assert (
            scout_selection.discover("2026/27", 16, DEADLINE, ps, teams)["source"]
            == article
        )


def test_fixture_draws_share_clean_sheets_and_count_both_legs():
    from random import Random

    ps = [
        {"id": 1, "team": 1, "element_type": 2},
        {"id": 2, "team": 1, "element_type": 2},
        {"id": 3, "team": 2, "element_type": 3},
    ]
    f = {
        "season": "2026/27",
        "players": ps,
        "fixtures": [{"id": a, "team_h": 1, "team_a": 2} for a in (1, 2)],
    }
    row = dict(
        play=1, start=1, minutes=80, sixty=1, goals=0, assists=0, dc=0, components={}
    )
    leg = {
        "models": {"combined": {str(p["id"]): row for p in ps}},
        "teams": {"club-minutes": {"goals": [0, 0]}},
    }
    assert draw_points(f, {"fixtures": {}}, Random(1)) == {1: 0, 2: 0, 3: 0}
    with patch("rivals.services.best_xi_study.awards", return_value={}):
        assert draw_points(f, {"fixtures": {"1": leg}}, Random(1)) == {1: 6, 2: 6, 3: 3}
        assert draw_points(f, {"fixtures": {"1": leg, "2": leg}}, Random(1)) == {
            1: 12,
            2: 12,
            3: 6,
        }
        with patch("rivals.services.best_xi_study.poisson", side_effect=[0, 1]):
            assert draw_points(f, {"fixtures": {"1": leg}}, Random(1)) == {
                1: 2,
                2: 2,
                3: 3,
            }


@pytest.mark.django_db
def test_next_open_deadline_uses_current_forecast_and_persists_prices(settings):
    from rivals.services import rivals_team_display

    settings.FPL_PLAYER_MODEL = "heuristic-v1"
    now = DEADLINE + timedelta(days=6, hours=4)
    events = [
        dict(id=1, deadline_time="2026-08-01T12:00:00Z"),
        dict(id=15, deadline_time=DEADLINE.isoformat()),
        dict(id=16, deadline_time=(DEADLINE + timedelta(days=7)).isoformat()),
        dict(id=17, deadline_time=(DEADLINE + timedelta(days=14)).isoformat()),
    ]
    pool = make_frame()
    elements = [
        dict(
            id=i,
            team=p["club"],
            element_type=p["pos"],
            web_name=p["name"],
            now_cost=50,
            minutes=1400,
            form=i + 1,
            points_per_game=3,
        )
        for i, p in pool.items()
    ]
    b = {
        "events": events,
        "teams": [dict(id=i, short_name=f"T{i}") for i in range(9)],
        "elements": elements,
        "game_settings": {"squad_total_spend": 1000},
        "chips": [],
    }
    fs = [
        dict(id=100 * w + i, event=w, team_h=i, team_a=(i + 1) % 9)
        for w in (16, 17)
        for i in range(0, 9, 2)
    ]

    def store(key, payload, at):
        FplSnapshot.objects.update_or_create(
            key=key,
            defaults=dict(
                payload=payload, updated_at=at, expires_at=at + timedelta(hours=1)
            ),
        )

    store("bootstrap", b, now)
    store("fixtures", fs, now)
    SyncState.objects.create(key="context", kind="context", payload={"events": events})
    with patch("django.utils.timezone.now", return_value=now):
        row = rivals_team.publish()
        assert row.gameweek == 16 and row.decision["start"] == 16
        assert row.best_xi["model"] == "heuristic-v1" and len(row.best_xi["ids"]) == 11
        before = deepcopy(row.decision)
        assert rivals_team.publish().pk == row.pk and not row.result
        assert rivals_team_display.team_history()["latest"]["gw"] == 16
    old = before["xi"][0]
    for p in elements:
        if p["id"] == old:
            p["removed"] = True
            p["now_cost"] = 42
    later = now + timedelta(days=7)
    store("bootstrap", b, later)
    store("fixtures", fs, later)
    with patch("django.utils.timezone.now", return_value=later):
        row2 = rivals_team.publish()
        assert row2.gameweek == 17 and row2.decision["start"] == 16
        assert old not in {p["id"] for p in row2.best_xi["pool"]}
        row.refresh_from_db()
        assert row.decision == before


@pytest.mark.django_db
def test_commit_keeps_first_public_record_and_comparison():
    with patch("django.utils.timezone.now", return_value=NOW):
        v = rivals_team.opening_receipt("2026/27", 15, DEADLINE, NOW)
        row = rivals_team.commit_week("2026/27", 15, DEADLINE, v, None)
        changed = deepcopy(v)
        changed["decision"]["bank"] = 999
        assert (
            rivals_team.commit_week("2026/27", 15, DEADLINE, changed, None).decision[
                "bank"
            ]
            == 3
        )
        rivals_team.add_comparisons(row, {"scout": {"ids": []}}, None)
        row.refresh_from_db()
        assert len(row.comparisons["scout"]["ids"]) == 11
        rivals_team.study_week(row)
        rivals_team.collect_scout(row)


def test_settled_rank_uses_correct_cohort_and_verified_transfer_profiles():
    from rivals.services.fpl_api_service import FplApiService

    api = FplApiService()
    api.make_request = Mock()
    api.fetch_mini_league_page = Mock()
    revision = "2026-12-15T12:00:00Z"
    api.BASE_URL = "https://example.org/api"
    profile: dict = dict(
        current_event=15,
        leagues={
            "classic": [
                {"id": 276, "short_name": "event-1"},
                {"id": 314, "short_name": "overall", "rank_count": 3},
            ]
        },
    )

    def get(url):
        if url.endswith("/entry/1/"):
            return profile
        return dict(
            last_updated_data=revision,
            current_event=15,
            summary_overall_points=50,
            last_deadline_total_transfers=2,
        )

    api.make_request.side_effect = get

    def page(lid, n):
        assert lid in (289, 314)
        return {
            "last_updated_data": revision,
            "league": {"name": "Overall" if lid == 314 else "Gameweek 14", "id": lid},
            "standings": {
                "page": n,
                "results": (
                    [
                        dict(total=60, rank=1, entry=8),
                        dict(total=50, rank=2, entry=6),
                        dict(total=50, rank=2, entry=9),
                    ]
                    if n == 1
                    else []
                ),
            },
        }

    api.fetch_mini_league_page.side_effect = page
    assert settled_ranks(api, 15, 14, 50, 2, 3) == {
        "overall": RankBand([2, 4]),
        "same_start": RankBand([2, 4]),
    }
    assert {call.args[0] for call in api.fetch_mini_league_page.call_args_list} == {
        289,
        314,
    }
    assert settled_ranks(api, 13, 14, 50, 2, 3) == {}
    profile["leagues"]["classic"] = []
    assert settled_ranks(api, 15, 14, 50, 2, 3) == {}


@pytest.mark.django_db
def test_prospective_study_requires_matching_pool_and_freezes_before_deadline():
    from rivals.models import GameweekForecast
    from rivals.services import best_xi_study
    from rivals.services.forecast_study.worker import pack

    players = [
        dict(id=i, team=p["club"], element_type=p["pos"])
        for i, p in make_frame().items()
    ]
    row = RivalsGameweek.objects.create(
        season="2026/27",
        gameweek=15,
        deadline=DEADLINE,
        published_at=NOW,
        best_xi={"pool": players},
        decision={},
    )
    guard = Mock()
    with patch("django.utils.timezone.now", return_value=NOW):
        rivals_team.study_week(row, guard)
        guard.assert_not_called()
        frame = dict(
            season=row.season,
            gameweek=15,
            provenance="worker-pre-deadline",
            model_fingerprint="test",
            players=players[:-1],
            fixtures=[],
        )
        target = {
            "scores": {"fixture-difficulty": {str(p["id"]): p["id"] for p in players}},
            "fixtures": {},
        }
        origin = GameweekForecast.objects.create(
            season=row.season,
            gameweek=15,
            version=rivals_team.STUDY,
            captured_at=NOW,
            deadline=DEADLINE,
            inputs=frame,
            predictions=pack({"15": target}),
            selections={},
        )
        rivals_team.study_week(row, guard)
        guard.assert_not_called()
        origin.inputs["players"] = players
        origin.save(update_fields=["inputs"])
        with patch.object(best_xi_study, "DRAWS", 8):
            rivals_team.study_week(row, guard)
        row.refresh_from_db()
        pair = row.comparisons
        assert pair[best_xi_study.VERSION]["four_match_draws"] == 8
        assert pair[best_xi_study.VERSION]["origin"] == NOW.isoformat()
        assert pair["fixture-difficulty"]["fingerprint"] == "test"
        assert len(set(pair["fixture-difficulty"]["ids"])) == 11
        guard.assert_called_once()
    with patch("django.utils.timezone.now", side_effect=[NOW, DEADLINE]):
        rivals_team.add_comparisons(row, {"late": {"ids": []}}, None)
    row.refresh_from_db()
    assert row.comparisons == pair


@pytest.mark.django_db
def test_scout_captured_only_with_fresh_bootstrap_and_eligible_eleven():
    pick = scout_selection.archived("2026/27", 15)
    row = RivalsGameweek.objects.create(
        season="2026/27",
        gameweek=15,
        deadline=DEADLINE,
        published_at=NOW,
        best_xi={"pool": [{"id": p} for p in pick["ids"]]},
        decision={},
    )
    with patch("django.utils.timezone.now", return_value=NOW):
        rivals_team.collect_scout(row)
        FplSnapshot.objects.create(
            key="bootstrap",
            payload={"elements": [], "teams": []},
            updated_at=NOW,
            expires_at=DEADLINE,
        )
        with patch.object(
            scout_selection, "discover", return_value={**pick, "ids": [9999]}
        ):
            rivals_team.collect_scout(row)
        row.refresh_from_db()
        assert row.comparisons == {}
        rivals_team.collect_scout(row)
        row.refresh_from_db()
        assert row.comparisons["scout"] == {**pick, "captured_at": NOW.isoformat()}


@pytest.mark.django_db
def test_partial_settlement_retries_labels_and_preserves_the_rank_at_the_time():
    from rivals.services.rivals_team_display import rank_text
    from rivals.services.landing_data_service import LandingDataService

    api = Mock()
    guard = Mock()
    events = [
        dict(id=1, deadline_time="2026-08-01T12:00:00Z"),
        dict(
            id=15, deadline_time=DEADLINE.isoformat(), finished=True, data_checked=True
        ),
        dict(id=16, deadline_time=(DEADLINE + timedelta(days=7)).isoformat()),
    ]
    api.fetch_bootstrap_static.return_value = dict(
        events=events, total_players=11_000_000
    )
    api.make_request.return_value = dict(
        leagues="Updated", status=[{"event": 15, "points": "r", "bonus_added": True}]
    )
    api.fetch_gameweek_live.return_value = {}
    SyncState.objects.create(key="context", kind="context", payload={"events": events})
    with patch("django.utils.timezone.now", return_value=NOW):
        assert rivals_team.publish() is None
        row = rivals_team.commit_week(
            "2026/27",
            15,
            DEADLINE,
            rivals_team.opening_receipt("2026/27", 15, DEADLINE, NOW),
            guard,
        )
    later = DEADLINE + timedelta(days=1)
    with patch("django.utils.timezone.now", return_value=later):
        assert rivals_team.commit_week("2026/27", 15, DEADLINE, {}, guard) is None
        rivals_team.settle(api, guard)
        row.refresh_from_db()
        assert not row.result and not row.ranks
        stats = stats_for(row.decision)

        def live():
            return {"elements": [{"id": p, "stats": s} for p, s in stats.items()]}

        api.fetch_gameweek_live.return_value = live()
        with patch.object(
            rivals_team, "settled_ranks", return_value={"same_start": RankBand([1, 1])}
        ):
            rivals_team.settle(api, guard)
        row.refresh_from_db()
        assert row.result["net"] == 26 and not row.public_result
        assert row.ranks == {"same_start": [1, 1], "provisional": {"same_start": False}}
        with patch.object(rivals_team, "settled_ranks", return_value={}):
            rivals_team.settle(api, guard)
        reference_stats = next(iter(stats.values()))
        for p in row.best_xi["pool"]:
            stats.setdefault(p["id"], reference_stats)
        api.fetch_gameweek_live.return_value = live()
        with patch.object(
            rivals_team, "settled_ranks", return_value={"overall": RankBand([300, 304])}
        ):
            rivals_team.settle(api, guard)
        row.refresh_from_db()
        assert row.public_result["total_actual"] == 24
        assert rank_text(row.ranks["overall"]) == "300–304"
        assert rank_text(row.ranks["same_start"]) == "1"
        assert rank_text(None, expired=True) == "Unavailable"
        history = LandingDataService().get_forecast_history()
        assert (
            history[0].scout["points"] == 24
            and history[0].selection_label == row.best_xi["model"]
        )
        detail = Client().get("/rivals-team/2026/15/record.json")
        assert (
            detail.json()["decision"] == row.decision
            and detail.json()["ranks"] == row.ranks
        )
        assert Client().get("/rivals-team/2025/15/record.json").status_code == 404
        page = Client().get("/rivals-team/").content.decode()
        assert "300–304" in page and "/rivals-team/2026/15/record.json" in page
        assert guard.call_count >= 5


@pytest.mark.django_db
def test_command_and_scheduled_team_jobs_share_one_record():
    from django.core.management import call_command
    from io import StringIO
    from types import SimpleNamespace
    from rivals.tasks import ingest

    out = StringIO()
    with patch("django.utils.timezone.now", return_value=NOW):
        call_command("rivals_team", "publish", stdout=out)
        assert "No deadline ready" in out.getvalue()
        for key, payload in [
            (
                "bootstrap",
                {"events": [dict(id=15, deadline_time=DEADLINE.isoformat())]},
            ),
            ("fixtures", []),
        ]:
            FplSnapshot.objects.create(
                key=key, payload=payload, updated_at=NOW, expires_at=DEADLINE
            )
        call_command("rivals_team", "compare", stdout=out)
        assert "GW15 published" in out.getvalue()
        report = StringIO()
        call_command("rivals_team", "report", stdout=report)
        reported = json.loads(report.getvalue())[0]
        assert reported["best_xi"]["ids"] == RECEIPT["best_xi"]["ids"]
        assert "four-matches-v1" in reported["comparisons"]
        with (
            patch(
                "rivals.services.gameweek_context_service.GameweekContextService.cached",
                return_value={"season": "2026/27", "stale": False},
            ),
            patch.object(rivals_team, "settle") as settle,
        ):
            for kind in ("rivals_team", "rivals_team_study", "rivals_team_review"):
                assert ingest(SimpleNamespace(kind=kind)) == {}
            call_command("rivals_team", "settle")
            assert settle.call_count == 2
        assert RivalsGameweek.objects.count() == 1


def test_opening_chip_inventory_resets_at_the_half_and_respects_budget():
    pool = make_frame()
    chips = [
        {"name": name, "start_event": start, "stop_event": end}
        for name in ["3xc", "freehit", "wildcard", "bboost"]
        for start, end in [(1, 19), (20, 38)]
    ]
    with pytest.raises(ValueError, match="affordable opening squad"):
        choose_team(pool, [19], chips, None, 50)
    # The opening week cannot use a transfer chip. With a depleted bench the armband is best.
    for p in pool.values():
        p["scores"] = [1.0, 1.0]
    pool[19]["scores"] = [20.0, 30.0]
    a = choose_team(pool, [19], chips, None, 1000)
    assert a["used"] == [["3xc", 19]] and a["forecast"] >= 60
    b = choose_team(pool, [20], chips, a, 1000)
    assert b["used"] == [["3xc", 19], ["3xc", 38]]
    assert b["bank"] == a["bank"] and b["ft"] == 2


@pytest.mark.django_db
def test_landing_history_uses_a_single_shared_hindsight_xi_per_week():
    from rivals.models import GameweekForecast
    from rivals.services.gameweek_forecast_service import EXPERIMENT_VERSION
    from rivals.services.landing_data_service import LandingDataService

    sample = json.loads((Path(__file__).parent / "data/scout_gw12_14.json").read_text())
    events = [{"id": 1, "deadline_time": "2026-08-01T12:00:00Z"}]
    SyncState.objects.create(key="context", kind="context", payload={"events": events})
    for week in sample:
        row = dict(
            season="2026/27",
            gameweek=week["gw"],
            deadline=DEADLINE,
            captured_at=NOW,
            inputs={},
            selections={},
            predictions={},
            outcomes={
                "metrics": {"heuristic-v1": {"hindsight_xi": week["target"]}},
                "actual": week["actual"],
            },
        )
        GameweekForecast.objects.create(version=EXPERIMENT_VERSION, **row)
        GameweekForecast.objects.create(version="forecast-experiment-v4", **row)
    history = LandingDataService().get_forecast_history()
    assert [(r.gameweek, r.scout["matches"], r.scout["points"]) for r in history] == [
        (14, 2, 64),
        (13, 2, 55),
        (12, 0, 51),
    ]
    assert all(r.selection_label == "Original heuristic" for r in history)
    assert not LandingDataService().get_best_xi(published_only=True)


def test_scout_feed_ignores_old_and_unmatched_articles():
    from rivals.services.scout_selection import discover

    slug = "https://www.premierleague.com/en/news/99/scout-selection-best-fantasy-team-for-gameweek-16"
    feed = (
        "<urlset>"
        + "".join(
            f"<url><loc>{url}</loc><lastmod>{at}</lastmod></url>"
            for url, at in [
                (slug.replace("16", "13"), "2026-12-11"),
                (slug, "2025-12-11"),
                (slug, "2026-12-11"),
            ]
        )
        + "</urlset>"
    )
    with patch.object(
        scout_selection.requests,
        "get",
        side_effect=[
            Mock(content=feed.encode()),
            Mock(content=b"<h4>Upcoming fixtures</h4>"),
        ],
    ) as get:
        assert discover("2026/27", 16, DEADLINE, [], []) is None
        assert get.call_count == 2


def test_missing_pages_and_stale_transfer_profiles_widen_or_defer_rank():
    from rivals.services.fpl_api_service import FplApiService

    api = FplApiService()
    api.make_request = Mock()
    api.fetch_mini_league_page = Mock()
    api.BASE_URL = "https://example.org/api"
    api.make_request.side_effect = lambda url: (
        dict(
            current_event=15,
            leagues={
                "classic": [
                    {"id": 276, "short_name": "event-1"},
                    {"id": 314, "short_name": "overall"},
                ]
            },
        )
        if url.endswith("entry/1/")
        else dict(current_event=14)
    )

    def page(lid, n):
        if lid == 314:
            return {"league": {"id": lid, "name": "Overall"}}
        if n > 1:
            return None
        return {
            "last_updated_data": "2026-12-15T12:00:00Z",
            "league": {"id": lid, "name": "Gameweek 15"},
            "standings": {
                "page": n,
                "results": [{"entry": 32, "total": 45, "rank": 1}],
            },
        }

    api.fetch_mini_league_page.side_effect = page
    assert settled_ranks(api, 15, 15, 45, 3, 2) == {}
    assert settled_ranks(api, 15, 15, 45, 3, 1) == {
        "same_start": RankBand([1, 2], provisional=True)
    }
    assert (
        rank_band(lambda n: {"standings": {"page": n, "results": []}}, 0, 0, None, 2)
        is None
    )


def test_an_absent_goalkeeper_cannot_be_replaced_by_an_outfielder():
    d = {**RECEIPT["decision"], "chip": ""}
    stats = stats_for(d)
    for pid in (d["xi"][0], d["bench"][0]):
        stats[pid].update(minutes=0, total_points=0)
    res = score_team(d, stats)
    assert res["subs"] == [] and res["gross"] == 22


@pytest.mark.django_db
def test_receipt_publishes_each_comparison_at_its_capture_time():
    frozen = datetime.fromisoformat(RECEIPT["published_at"])
    events = [{"id": 15, "deadline_time": DEADLINE.isoformat()}]
    for key, payload in [("bootstrap", {"events": events}), ("fixtures", [])]:
        FplSnapshot.objects.create(
            key=key, payload=payload, updated_at=frozen, expires_at=DEADLINE
        )
    FplSnapshot.objects.update(updated_at=frozen - timedelta(seconds=1))
    with patch("django.utils.timezone.now", return_value=frozen - timedelta(seconds=1)):
        assert rivals_team.publish() is None and not RivalsGameweek.objects.exists()
    with patch("django.utils.timezone.now", return_value=frozen):
        row = rivals_team.publish()
        assert row.decision == RECEIPT["decision"] and not row.comparisons
        rivals_team.collect_scout(row)
        rivals_team.study_week(row)
        row.refresh_from_db()
        assert not row.comparisons
    # The fixture snapshot can expire while the scheduled comparison is unfinished.
    FplSnapshot.objects.filter(key="fixtures").update(expires_at=frozen)
    eligible = {}
    for key, pick in sorted(
        RECEIPT["comparisons"].items(), key=lambda kv: kv[1]["captured_at"]
    ):
        eligible[key] = pick
        with patch(
            "django.utils.timezone.now",
            return_value=datetime.fromisoformat(pick["captured_at"]),
        ):
            retry = rivals_team.publish()
            assert retry.pk == row.pk and retry.published_at == frozen
            assert retry.comparisons == eligible and retry.decision == row.decision


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["rivals_team", "rivals_team_study"])
def test_missing_snapshot_can_retry_at_next_tick_before_noon(kind):
    from rivals.services.gameweek_context_service import GameweekContextService
    from rivals.services.refresh_service import enqueue_refresh
    from rivals.tasks import refresh_resource

    deadline = DEADLINE
    attempt = deadline - timedelta(seconds=90)
    events = [
        dict(id=14, deadline_time=(deadline - timedelta(days=7)).isoformat()),
        dict(id=15, deadline_time=deadline.isoformat()),
    ]
    context = GameweekContextService.derive(events, now=attempt)
    SyncState.objects.create(
        key="context",
        kind="context",
        payload={"events": events},
        last_success_at=attempt,
    )
    SyncState.objects.create(key=kind, kind=kind, status="queued", generation=1)
    with patch("django.utils.timezone.now", return_value=attempt):
        refresh_resource.now(kind, 1)
    state = SyncState.objects.get(key=kind)
    assert state.status == "pending" and state.last_success_at is None
    with patch(
        "django.utils.timezone.now", return_value=attempt + timedelta(minutes=1)
    ):
        for key, data in [("bootstrap", {"events": events}), ("fixtures", [])]:
            FplSnapshot.objects.create(
                key=key,
                payload=data,
                updated_at=deadline - timedelta(seconds=30),
                expires_at=deadline,
            )
        assert enqueue_refresh(kind, context=context)
        refresh_resource.now(kind, 2)
        state.refresh_from_db()
        assert (
            state.status == "ok" and RivalsGameweek.objects.filter(gameweek=15).exists()
        )


def test_late_goals_count_only_for_players_on_the_pitch():
    from random import Random

    players = [dict(id=i, team=1, element_type=2) for i in (1, 2, 3)]
    frame = dict(
        season="2026/27", players=players, fixtures=[dict(id=1, team_h=1, team_a=2)]
    )
    rows = {
        str(i): dict(
            start=int(i != 3),
            play=1,
            minutes=minutes,
            goals=0,
            assists=0,
            dc=0,
            components={},
        )
        for i, minutes in [(1, 65), (2, 90), (3, 20)]
    }
    minutes = {(i, i != 3): ([n], [1]) for i, n in [(1, 65), (2, 90), (3, 20)]}
    target = {
        "fixtures": {
            "1": {
                "models": {"combined": rows},
                "teams": {"club-minutes": {"goals": [0, 2]}},
            }
        }
    }
    rng = Random(1)
    # Two shared goals at minute 75. The first defender was subbed off at 65.
    with (
        patch.object(rng, "random", return_value=75 / 90),
        patch("rivals.services.best_xi_study.poisson", side_effect=[0, 2]),
        patch("rivals.services.best_xi_study.awards", return_value={}),
    ):
        assert draw_points(frame, target, rng, minutes) == {1: 6, 2: 1, 3: 0}


def test_rank_rejects_a_short_nonfinal_page_but_accepts_the_final_page():
    def page(number):
        results = [
            {"entry": i, "total": 10, "rank": 1} for i in range(2 if number == 1 else 1)
        ]
        return {
            "standings": {
                "page": number,
                "has_next": number == 1 or more,
                "results": results,
            }
        }

    more = True
    with pytest.raises(ValueError, match="Incomplete standings page"):
        rank_band(page, 5, 0, lambda *_: 0, 4, page_size=2)
    more = False
    assert rank_band(page, 5, 0, lambda *_: 0, 4, page_size=2) == RankBand([4, 4])
    with pytest.raises(ValueError, match="Incomplete standings page"):
        rank_band(page, 5, 0, lambda *_: 0, 4, page_size=3)


@pytest.mark.django_db
def test_settlement_retries_only_provisional_ranks_and_checks_cutoff_under_lock():
    events = [
        dict(
            id=15, deadline_time=DEADLINE.isoformat(), finished=True, data_checked=True
        ),
        dict(id=16, deadline_time=(DEADLINE + timedelta(days=7)).isoformat()),
    ]
    cutoff = DEADLINE + timedelta(days=7)
    api = Mock()
    api.fetch_bootstrap_static.return_value = dict(events=events, total_players=500)
    api.make_request.return_value = dict(
        leagues="Updated", status=[{"event": 15, "points": "r", "bonus_added": True}]
    )
    row = RivalsGameweek.objects.create(
        season="2026/27",
        gameweek=15,
        deadline=DEADLINE,
        published_at=NOW,
        decision=RECEIPT["decision"],
        result={"net": 25, "total": 25},
        ranks={
            "same_start": [5, 7],
            "overall": [100, 125],
            "provisional": {"same_start": False, "overall": True},
        },
    )
    at = cutoff - timedelta(seconds=1)

    def lock_delayed():
        nonlocal at
        at = cutoff

    with (
        patch("django.utils.timezone.now", side_effect=lambda: at),
        patch.object(
            rivals_team, "settled_ranks", return_value={"overall": RankBand([110, 113])}
        ) as lookup,
    ):
        rivals_team.settle(api, lock_delayed)
        row.refresh_from_db()
        assert lookup.call_args.kwargs["cohorts"] == {"overall"}
        assert (
            row.ranks["overall"] == [100, 125] and row.ranks["provisional"]["overall"]
        )
        at = cutoff - timedelta(microseconds=1)
        rivals_team.settle(api, lambda: None)
        row.refresh_from_db()
        assert row.ranks == {
            "same_start": [5, 7],
            "overall": [110, 113],
            "provisional": {"same_start": False, "overall": False},
        }
        rivals_team.settle(api)
        assert lookup.call_count == 2


@pytest.mark.django_db
def test_only_confirmed_absentees_receive_zero_and_later_weeks_settle():
    d = deepcopy(RECEIPT["decision"])
    left, unavailable = d["xi"][:2]
    other_week = DEADLINE + timedelta(days=7)
    events = [
        dict(id=w, deadline_time=t.isoformat(), finished=True, data_checked=True)
        for w, t in [(15, DEADLINE), (16, other_week)]
    ]
    first = RivalsGameweek.objects.create(
        season="2026/27", gameweek=15, published_at=NOW, deadline=DEADLINE, decision=d
    )
    second = RivalsGameweek.objects.create(
        season="2026/27",
        gameweek=16,
        published_at=DEADLINE,
        deadline=other_week,
        decision=d,
    )
    stats = stats_for(d)

    def live(w, *args, **kwargs):
        return {
            "elements": [
                {"id": p, "stats": s} for p, s in stats.items() if p != left or w == 16
            ]
        }

    api = Mock()
    api.fetch_bootstrap_static.return_value = dict(
        events=events,
        elements=[{"id": left, "removed": True}, {"id": unavailable, "status": "i"}],
    )
    api.fetch_gameweek_live.side_effect = live
    summary = {
        "history": [
            dict(round=15, total_points=5, minutes=90, yellow_cards=0, red_cards=0),
            dict(round=15, total_points=2, minutes=80, yellow_cards=0, red_cards=0),
        ]
    }
    api.make_request.side_effect = lambda url: (
        summary if "element-summary" in url else {}
    )
    with patch(
        "django.utils.timezone.now", return_value=other_week + timedelta(days=1)
    ):
        full = stats.pop(unavailable)
        rivals_team.settle(api)
        second.refresh_from_db()
        assert not second.result
        stats[unavailable] = full
        rivals_team.settle(api)
        first.refresh_from_db()
        second.refresh_from_db()
        assert (
            first.result["points"][str(left)] == 7 and left in first.result["counted"]
        )
        assert second.result["points"][str(left)] == 2
        assert second.result["total"] == first.result["net"] + second.result["net"]


def test_unchanged_points_do_not_certify_tie_break_transfers():
    from rivals.services.fpl_api_service import FplApiService

    api = FplApiService()
    profile = {
        "current_event": 15,
        "leagues": {
            "classic": [
                {"short_name": "event-1", "id": 276},
                {"short_name": "overall", "id": 314},
            ]
        },
    }
    revision = "2026-12-15T12:00:00Z"
    profiles = {2: 4, 3: 3}

    def read(url):
        entry = int(url.rstrip("/").split("/")[-1])
        if entry == 1:
            return profile
        return dict(
            current_event=15,
            summary_overall_points=50,
            last_deadline_total_transfers=profiles[entry],
            last_updated_data=revision,
        )

    board = {
        "league": {"id": 314, "name": "Overall"},
        "standings": {
            "page": 1,
            "has_next": False,
            "results": [
                {"entry": 2, "total": 50, "rank": 1},
                {"entry": 3, "total": 50, "rank": 2},
            ],
        },
        "last_updated_data": "2026-12-14T12:00:00Z",
    }
    with (
        patch.object(api, "make_request", side_effect=read),
        patch.object(api, "fetch_mini_league_page", return_value=board),
    ):
        assert settled_ranks(api, 15, 14, 50, 3, 2, cohorts=["overall"]) == {
            "overall": RankBand([1, 3], provisional=True)
        }
        board["last_updated_data"] = revision
        board["standings"]["results"] = [
            {"entry": 3, "total": 50, "rank": 1},
            {"entry": 2, "total": 50, "rank": 2},
        ]
        assert settled_ranks(api, 15, 14, 50, 3, 2, cohorts=["overall"]) == {
            "overall": RankBand([1, 2])
        }


@pytest.mark.django_db
def test_reclaimed_worker_cannot_load_the_next_generation_as_its_own():
    from django.db.models.query import QuerySet
    from rivals.tasks import refresh_resource, check_refresh_owner

    kind = "rivals_team"
    old = SyncState.objects.create(key=kind, kind=kind, status="queued", generation=1)
    update = QuerySet.update

    def reclaim(query, **values):
        changed = update(query, **values)
        if values.get("status") == "running":
            update(
                SyncState.objects.filter(pk=old.pk),
                generation=2,
                status="running",
                lease_until=NOW + timedelta(minutes=15),
            )
        return changed

    with (
        patch.object(QuerySet, "update", reclaim),
        patch("rivals.tasks.ingest") as ingest,
    ):
        refresh_resource.now(kind, 1)
        ingest.assert_not_called()
    with pytest.raises(RuntimeError, match="superseded"):
        check_refresh_owner(old)
