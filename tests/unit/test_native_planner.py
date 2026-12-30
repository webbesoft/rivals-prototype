"""Compare both lineup policies on the same squads, including tied scores."""

from random import Random

import pytest

from rivals.services import decision_engine, window_planner
from tests.unit.test_decision_engine import api, isolated, manager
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
