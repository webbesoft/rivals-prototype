"""Compare both lineup policies on the same squads, including tied scores."""

from random import Random

import pytest

from rivals.services import decision_engine, window_planner
from tests.unit.test_decision_engine import api, isolated, manager
from tests.unit.test_window_planner import frame

pytest.importorskip("rivals.services._planner", exc_type=ModuleNotFoundError)


def test_native_lineups_match_python(monkeypatch, manager, api):
    rng = Random(42)
    engine = decision_engine.DecisionEngine(manager, api).load()
    engine.prepare(engine.inputs())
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
        ahead = window_planner.WindowPlanner(data).line(tuple(ids), 0)
        with monkeypatch.context() as patch:
            patch.setattr(decision_engine, "_planner", None)
            patch.setattr(window_planner, "_planner", None)
            engine._evaluations.clear()
            assert engine.evaluate(ids) == expected
            assert window_planner.WindowPlanner(data).line(tuple(ids), 0) == ahead
