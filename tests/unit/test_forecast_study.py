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
        1: rows + [dict(rows[0], fixture=1), dict(rows[0], kickoff_time=f["deadline"])]
    }
    frozen = freeze(f)
    assert frozen["histories"]["1"] == rows
    assert (
        predict(frozen)["11"]["fixtures"]["2"]["models"][REFERENCE]["1"]["minutes"] == 0
    )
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


def test_penalty_share_moves_to_deputy_without_adding_goals():
    from rivals.services.forecast_study.set_pieces import redistribute

    ids = ["1", "2", "3"]
    players = {pid: {"penalties_order": rank} for pid, rank in zip(ids, (1, 2, None))}
    rows = {
        "1": {"minutes": 0, "goals": 0.0},
        "2": {"minutes": 90, "goals": 0.2},
        "3": {"minutes": 90, "goals": 0.8},
    }
    redistribute(
        ids,
        rows,
        players,
        {"1": {"penalty": 0.5}},
        "goals",
        "penalties_order",
        "penalty",
        0.2,
    )
    assert rows["1"]["goals"] == 0
    assert rows["2"]["goals"] == pytest.approx(0.36)
    assert sum(r["goals"] for r in rows.values()) == pytest.approx(1)


def test_bonus_ties_and_dc_thresholds_are_fixture_specific():
    from rivals.services.forecast_study.scoring import awards, train

    assert awards({"1": 30, "2": 30, "3": 20, "4": 10}) == {"1": 3, "2": 3, "3": 1}
    assert awards({"1": 40, "2": 30, "3": 20, "4": 20}) == {
        "1": 3,
        "2": 2,
        "3": 1,
        "4": 1,
    }
    f = freeze(frame())
    players = {
        "1": {"element_type": 2},
        "2": {"element_type": 3},
        "3": {"element_type": 4},
    }
    f["histories"] = {
        pid: [
            {"minutes": 90, "expected_goals_conceded": 1, "defensive_contribution": n}
        ]
        for pid, n in (("1", 10), ("2", 11), ("3", 12))
    }
    cells = train(f, players)[0]
    assert [cells[pos, (2, 0)] for pos in (2, 3, 4)] == [[1, 1], [0, 1], [1, 1]]
