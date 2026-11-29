from copy import deepcopy

import pytest

from rivals.services.forecast_study.engine import REFERENCE, freeze, predict
from rivals.services.calibrated_component_forecast import CalibratedComponentForecast
from tests.unit.test_forecast_evaluation import frame


def test_replay_preserves_single_double_and_blank_reference():
    f = frame()
    f["fixtures"].append(dict(f["fixtures"][0], id=99))
    frozen = freeze(f)
    expected = CalibratedComponentForecast(
        f["players"], f["fixtures"], f["scoring_gameweek"], season=f["season"]
    )
    forecast = predict(frozen)
    assert list(forecast) == ["11", "12", "13", "14", "15", "16"]
    assert len(forecast["11"]["fixtures"]) == 6
    assert forecast["11"]["scores"][REFERENCE] == pytest.approx(
        {str(p["id"]): expected.points(p["id"], 11) for p in f["players"]}
    )
    assert not any(forecast["12"]["scores"][REFERENCE].values())


def test_cutoff_and_complete_history_are_shared():
    f = frame()
    rows = [
        {"kickoff_time": f"2026-10-{i:02d}T14:00:00Z", "fixture": 100 + i, "minutes": 0}
        for i in range(1, 11)
    ]
    f["histories"] = {
        "1": rows
        + [dict(rows[0], fixture=1), dict(rows[0], kickoff_time=f["deadline"])]
    }
    assert freeze(f)["histories"]["1"] == rows
    assert not freeze(f, [{"kind": "market", "observed_at": f["deadline"]}])[
        "observations"
    ]
    with pytest.raises(ValueError):
        freeze(dict(f, captured_at=f["deadline"]))


def test_fixture_difficulty_and_reconciliation_without_strength_fields():
    f = frame()
    f["fixtures"][0]["team_h_difficulty"] = 5
    frozen = freeze(f)
    legs = predict(frozen)["11"]["fixtures"]
    assert (
        legs["1"]["teams"]["fixture-difficulty"]["goals"][0]
        < legs["2"]["teams"]["fixture-difficulty"]["goals"][0]
    )
    for fixture in f["fixtures"]:
        leg = legs[str(fixture["id"])]
        for side, club in enumerate((fixture["team_h"], fixture["team_a"])):
            ids = [str(p["id"]) for p in f["players"] if p["team"] == club]
            for name, env in leg["teams"].items():
                assert sum(leg["models"][name][i]["goals"] for i in ids) + env[
                    "unassigned"
                ][side] == pytest.approx(env["goals"][side])
