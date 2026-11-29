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


def test_injured_keeper_is_replaced_and_missing_roster_is_explicit():
    f = frame()
    for p in f["players"]:
        p["team"] = 1
    f["players"][0].update(status="i")
    f["fixtures"] = f["fixtures"][:1]
    leg = predict(freeze(f))["11"]["fixtures"]["1"]
    r = leg["models"]["club-minutes"]
    assert r["1"]["start"] == 0
    assert r["2"]["start"] == pytest.approx(1)
    assert sum(p["start"] for p in r.values()) == pytest.approx(11)
    assert leg["teams"]["club-minutes"]["unlisted_starts"]["100"] == {
        "keeper": 1,
        "outfield": 10,
    }
    for p in r.values():
        assert 0 <= p["sixty"] <= p["play"] + 1e-10
