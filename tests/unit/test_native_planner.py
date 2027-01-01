"""Check native planner results against the Python implementation."""

from random import Random

import pytest

from rivals.services import decision_engine, window_planner
from tests.unit.test_decision_engine import api, confirmed, isolated, manager
from tests.unit.test_window_planner import frame

native = pytest.importorskip("rivals.services._planner", exc_type=ModuleNotFoundError)


@pytest.mark.parametrize("club_change", [False, True])
def test_native_lineups_match_python(monkeypatch, manager, api, club_change):
    rng = Random(42)
    # A club change can leave a legal holding squad with four players at one club.
    if club_change:
        api.fetch_bootstrap_static.return_value["elements"][3]["team"] = 1
    engine = decision_engine.DecisionEngine(manager, api).load()
    assert engine.report()["baseline"]
    ids = engine.ids.copy()
    assert decision_engine._planner and window_planner._planner
    for _ in range(100):
        rng.shuffle(ids)
        data = frame(weeks=engine.weeks)
        for pid in ids:
            scores = [rng.choice([0, 2.5, rng.uniform(-1, 12)]) for _ in engine.weeks]
            engine.projections[pid] = dict(zip(engine.weeks, scores))
            data["players"][str(pid)]["scores"] = scores
        engine._evaluations.clear()
        expected = engine.evaluate(ids)
        planner = window_planner.WindowPlanner(data)
        ahead = [planner.line(tuple(ids), i) for i in range(len(engine.weeks))]
        with monkeypatch.context() as patch:
            patch.setattr(decision_engine, "_planner", None)
            patch.setattr(window_planner, "_planner", None)
            engine._evaluations.clear()
            assert engine.evaluate(ids) == expected
            fallback = window_planner.WindowPlanner(data)
            for i, week in enumerate(engine.weeks):
                python = fallback.line(tuple(ids), i)
                squad = [
                    (p, engine.players[p]["element_type"], engine.projections[p][week])
                    for p in ids
                ]
                xi, captain, _, points, bench = native.select(squad, True)
                assert ahead[i] == python == (tuple(xi), captain, points, bench)
                expected_bench = sum(score for pid, _, score in squad if pid not in xi)
                assert bench == expected_bench
                assert python[3] == expected_bench


def test_native_lineup_rejects_overfilled_position():
    with pytest.raises(ValueError, match="Invalid planner squad"):
        native.select([(pid, 2, 1.0) for pid in range(15)], True)


def test_native_transfer_rankings(monkeypatch, manager, api):
    engine = decision_engine.DecisionEngine(manager, api).load()
    engine.prepare(confirmed(engine, horizon=6))
    baseline = engine.evaluate(engine.ids)
    choices = engine.options(baseline)
    assert choices
    monkeypatch.setattr(decision_engine, "_planner", None)
    engine._evaluations.clear()
    assert engine.options(baseline) == choices


def expanded_market(data, seed):
    rng = Random(seed)
    players = data["players"]
    for pid in range(18, 48):
        players[str(pid)] = dict(
            players[str(pid % 15 + 1)],
            club=pid % 13 + 1,
            price=rng.randint(40, 60),
            scores=[rng.randint(0, 9) for _ in data["weeks"]],
        )
    return data


def test_wider_search_finds_a_better_six_week_plan():
    from rivals.services.window_results import compute_paths

    data = expanded_market(frame(range(14, 20)), 1)
    data["chips"] = []
    planner = window_planner.WindowPlanner(data, deep=True, confirmed_only=True)
    assert planner.report()["paths"][0]["total"] == 434
    assert compute_paths(data, {})["paths"][0]["total"] == 435


@pytest.mark.parametrize("deep", [False, True])
def test_native_window_paths(monkeypatch, deep):
    data = expanded_market(frame(), 97)
    data["sales"].pop("4")
    data["sales"]["8"] = 46
    data["players"]["4"]["buy"] = False
    pins = [
        {},
        {"week": 17, "move": "roll"},
        {"week": 18, "chip": "freehit"},
        {"week": 19, "move": "buy", "in": 16, "out": 9},
    ]

    def paths():
        solver = window_planner.WindowPlanner(data, deep=deep, confirmed_only=True)
        return [solver.search(pin) for pin in pins]

    actual = paths()
    assert all(actual)
    monkeypatch.setattr(window_planner, "_planner", None)
    assert paths() == actual


def test_native_component_forecasts(api):
    from rivals.services.planner_forecast import project
    from rivals.services.reviewed_player_forecast import ReviewedPlayerForecast

    players = api.fetch_bootstrap_static.return_value["elements"]
    history = [
        {
            "minutes": 90 - i * 5,
            "expected_goals": "0.3",
            "expected_assists": "" if i % 2 else 0.1,
            "yellow_cards": i % 2,
            "bonus": i % 3,
            "saves": i,
            "defensive_contribution": i * 3,
        }
        for i in range(8)
    ]
    fixtures = api.fetch_fixtures_data.return_value
    model = ReviewedPlayerForecast(
        players,
        fixtures + [fixtures[0]],
        10,
        season="2026/27",
        histories={p["id"]: history for p in players},
    )
    model.reviewed_week = 11
    model.reviewed_points = {1: 7.25}
    weeks = range(11, 17)
    assert project(model, weeks, native) == model.project(weeks)
