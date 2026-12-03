import math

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
        1: rows
        + [
            dict(rows[0], fixture=1),
            dict(rows[0], fixture=999, kickoff_time=f["deadline"]),
        ]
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


def test_team_stage_clean_sheets_weight_eligible_minutes():
    f = frame()
    f["histories"] = {
        str(pid): [
            dict(fixture=100 + i, kickoff_time=f"2026-10-0{i+1}T12:00:00Z", minutes=m)
            for i, m in enumerate(minutes)
        ]
        for pid, minutes in [(1, [60, 80]), (2, [90]), (3, [59])]
    }
    weekly = predict(freeze(f))["11"]
    for pid, expected in [
        (
            1,
            lambda mu: (0.75 * math.exp(-mu * 60 / 90) + math.exp(-mu * 80 / 90))
            / 1.75,
        ),
        (2, lambda mu: math.exp(-mu)),
        (3, lambda mu: 0),
    ]:
        leg = weekly["fixtures"][str(1 + pid % 5)]
        mu = leg["teams"]["venue"]["goals"][1]
        assert leg["models"]["venue"][str(pid)]["clean_sheet"] == pytest.approx(
            expected(mu)
        )


def test_zero_open_play_still_assigns_the_reserved_portion():
    from rivals.services.forecast_study.set_pieces import redistribute

    players = {"1": {}, "2": {"penalties_order": 1}}
    rows = {"1": {"minutes": 90, "goals": 1}, "2": {"minutes": 90, "goals": 0}}
    redistribute(
        list(rows),
        rows,
        players,
        {"1": {"penalty": 1}},
        "goals",
        "penalties_order",
        "penalty",
        0.8,
    )
    assert [r["goals"] for r in rows.values()] == pytest.approx([0.2, 0.8])


def test_penalty_and_direct_takers_keep_distinct_parts_of_original_budget():
    from rivals.services.forecast_study.set_pieces import redistribute

    rows = {
        pid: {"minutes": 90, "goals": goals}
        for pid, goals in zip("123", [0.3, 0.2, 0.5])
    }
    players = {"1": {"penalties_order": 1}, "2": {"direct_freekicks_order": 1}, "3": {}}
    for direct, expected in [(0.2, [0.4, 0.2, 0.4]), (0.9, [0.4, 0.6, 0])]:
        for pid, value in zip(rows, [0.3, 0.2, 0.5]):
            rows[pid]["goals"] = value
        redistribute(
            rows,
            rows,
            players,
            {"1": {"penalty": 1}, "2": {"direct": 1}},
            "goals",
            "penalties_order",
            "penalty",
            0.4,
            ("direct_freekicks_order", "direct", direct),
        )
        assert [r["goals"] for r in rows.values()] == pytest.approx(expected)


def test_fit_rejects_input_aliases_and_hashes_the_bytes_it_parses(
    tmp_path, monkeypatch
):
    import hashlib
    import json
    from pathlib import Path
    from django.core.management import call_command, CommandError

    paths = [tmp_path / f"{year}.csv" for year in (2022, 2023, 2024)]
    for year, path in zip((2022, 2023, 2024), paths):
        header = "GW,kickoff_time,fixture,team,was_home,minutes,team_h_score,team_a_score,own_goals"
        kickoff = f"{year}-10-01T12:00:00Z"
        path.write_text(
            f"{header}\n1,{kickoff},1,A,true,90,2,1,0\n1,{kickoff},1,B,false,90,2,1,0\n"
        )
    output = tmp_path / "params.json"
    args = (
        "fit_forecast_study",
        "--csv-2022",
        str(paths[0]),
        "--csv-2023",
        str(paths[1]),
        "--csv-2024",
        str(paths[2]),
    )
    for path in paths:
        alias = tmp_path / f"alias-{path.name}"
        alias.hardlink_to(path)
        with pytest.raises(CommandError, match="Output"):
            call_command(*args, "--output", str(alias))
    read = Path.read_bytes
    expected = [hashlib.sha256(read(p)).hexdigest() for p in paths[:2]]
    reads = []

    def read_once(path):
        assert path not in reads
        reads.append(path)
        snapshot = read(path)
        path.write_text("replaced during fitting")
        return snapshot

    monkeypatch.setattr(Path, "read_bytes", read_once)
    call_command(*args, "--output", str(output))
    result = json.loads(output.read_text())
    assert reads == paths
    assert result["base"] == [2, 1]
    assert result["source_sha256"] == expected


def test_strengths_use_explicit_club_identities_for_completed_lineups():
    from rivals.services.forecast_study.team_goals import live_strengths

    f = frame()
    history = {
        str(i): [
            dict(
                fixture=7,
                minutes=90,
                expected_goals=0.2,
                starts=1,
                was_home=i <= 11,
                opponent_team=2 if i <= 11 else 1,
                kickoff_time="2026-11-01T12:00:00Z",
            )
        ]
        for i in range(1, 23)
    }
    f["histories"] = history
    match = {"id": 7, "event": 10, "finished": True, "team_h": 1, "team_a": 2}
    for fixtures in ([match], [dict(match, team_a=None)], []):
        strengths = live_strengths(freeze(dict(f, fixtures=fixtures)))
        assert set(strengths.matches) == {1, 2}
        assert all(len(rows) == 1 for rows in strengths.matches.values())
    for rows in history.values():
        rows[0]["team"] = "Home" if rows[0]["was_home"] else "Away"
    assert set(live_strengths(freeze(dict(f, fixtures=[]))).matches) == {"Home", "Away"}
    for rows in history.values():
        rows[0].pop("team")
        rows[0].pop("opponent_team")
    assert not live_strengths(freeze(dict(f, fixtures=[]))).matches


def test_bonus_clean_sheets_follow_shared_goal_times_and_played_minutes(monkeypatch):
    from rivals.services.forecast_study import scoring

    # Exactly one goal per side. With only the clean-sheet BPS coefficient
    # nonzero, an early substitute can earn it while a full-match player cannot.
    players = {pid: {"team": 1, "element_type": 2} for pid in ("60", "90", "59")}
    histories = {pid: [{"starts": 1, "minutes": int(pid)}] for pid in players}
    rows = {
        pid: dict(
            start=1,
            play=1,
            minutes=int(pid),
            goals=0,
            assists=0,
            sixty=int(int(pid) >= 60),
        )
        for pid in players
    }
    monkeypatch.setattr(scoring, "poisson", lambda rng, mean: 1)
    monkeypatch.setattr(
        scoring,
        "distribution",
        lambda history, pos, starter: [(history[0]["minutes"], 1.0)],
    )
    draws = []
    monkeypatch.setattr(scoring, "awards", lambda scores: draws.append(scores) or {})
    scoring.match_bonus(
        {"season": "2026/27", "histories": histories},
        {"id": 1, "team_h": 1, "team_a": 2},
        players,
        rows,
        [1, 1],
        {2: ([0, 0, 0, 1, 0], {}, [0])},
    )
    assert {s["60"] for s in draws} == {0, 1}
    assert all(s["59"] == s["90"] == 0 for s in draws)


def test_shadow_attacker_controls_reproduce_v12_and_remove_only_combined_calibration():
    from rivals.services.calibrated_component_forecast import identity_parameters
    from rivals.services.forecast_study.engine import (
        FIXTURE_CONTROL,
        UNCALIBRATED_COMBINED,
    )

    f = frame()
    f["fixtures"].append(dict(f["fixtures"][0], id=99))
    frozen = freeze(f)
    control = CalibratedComponentForecast(
        f["players"],
        f["fixtures"],
        f["scoring_gameweek"],
        season=f["season"],
        parameters=identity_parameters(frozen["parameters"]["v12"]["strength_power"]),
    )
    predictions = predict(frozen)
    for week, target in predictions.items():
        assert target["scores"][FIXTURE_CONTROL] == pytest.approx(
            {str(i): control.points(i, int(week)) for i in control.players}
        )
        for p in f["players"]:
            pid = str(p["id"])
            raw = [
                r["models"]["combined"][pid]["components"]
                for r in target["fixtures"].values()
                if pid in r["models"]["combined"]
            ]
            assert target["scores"][UNCALIBRATED_COMBINED][pid] == pytest.approx(
                sum(
                    max(0, sum(v for k, v in c.items() if k != "calibration"))
                    for c in raw
                )
            )
    assert (
        predictions["11"]["scores"][FIXTURE_CONTROL]
        != predictions["11"]["scores"][REFERENCE]
    )


def test_completed_match_history_trains_replayable_bonus_and_defensive_projections():
    f = frame()
    f["fixtures"] = [dict(f["fixtures"][0], team_h=1, team_a=2)]
    f["histories"] = {}
    for p in f["players"]:
        p["team"] = 1 if p["id"] % 2 else 2
        f["histories"][p["id"]] = [
            dict(
                fixture=90,
                kickoff_time="2026-11-01T12:00:00Z",
                minutes=90,
                starts=1,
                team=p["team"],
                was_home=p["team"] == 1,
                bps=10 + p["id"],
                saves=2,
                defensive_contribution=12,
                expected_goals_conceded=1,
                goals_scored=0,
                assists=0,
                clean_sheets=0,
                expected_goals=0.1,
                saves_inside_box=1,
            )
        ]
    f["players"][-1].update(status="i")
    frozen = freeze(f)
    leg = predict(frozen)["11"]["fixtures"]["1"]
    replay = predict(frozen)["11"]["fixtures"]["1"]
    assert leg["bps_coverage"] == {
        "keeper_appearances": 2,
        "keepers_with_save_location": 2,
        "keepers_with_big_chance_saves": 0,
    }
    rows = leg["models"]["combined"]
    assert replay["models"]["combined"] == rows
    assert rows["15"]["bonus"] == rows["15"]["dc"] == 0
    assert rows["1"]["dc"] == rows["2"]["dc"] == 0
    assert any(0 < p["bonus"] <= 3 for p in rows.values())
    assert 0 < rows["3"]["dc"] <= rows["3"]["play"]
    for pid, row in rows.items():
        assert row["bonus"] == leg["models"]["match-bonus"][pid]["bonus"]
        assert row["components"]["bonus"] == row["bonus"]
        assert row["components"]["defensive_contribution"] == pytest.approx(
            2 * row["dc"]
        )


def test_goal_training_uses_only_completed_earlier_weeks_at_the_group_deadline():
    from rivals.services.forecast_study.team_goals import sample

    def match(fid, week, day, goals, xg):
        return dict(
            id=fid,
            event=week,
            team_h="A",
            team_a="B",
            goals=goals,
            xg=xg,
            kickoff_time=f"2026-10-{day:02d}T15:00:00Z",
        )

    prior = match(1, 1, 1, [3, 1], [3.0, 1.0])
    delayed = match(2, 1, 14, [9, 9], [8.0, 8.0])
    target = match(3, 2, 8, [2, 0], [1.5, 0.5])
    second_leg = match(4, 2, 16, [1, 1], [0.5, 0.5])
    rows = sample([prior, delayed, target, second_leg])
    expected = sample([prior, target])[-2:]
    assert rows[4:6] == expected
    assert [r[1] for r in rows[6:]] == [r[1] for r in expected]
    assert all(features[2] for _, features, _ in expected)
    assert sample([dict(prior, xg=[None, 1.0]), target])[-1][1][2] is False


def test_goal_archive_excludes_one_sided_fixtures_and_results_without_scores(tmp_path):
    from rivals.services.forecast_study.team_goals import (
        archive_matches,
        fit_team_goals,
    )

    archive = tmp_path / "season.csv"
    archive.write_text(
        "GW,kickoff_time,fixture,team,was_home,minutes,team_h_score,team_a_score,own_goals\n"
        "1,2026-10-01T12:00:00Z,1,A,true,90,3,1,0\n"
        "1,2026-10-01T12:00:00Z,2,A,true,90,,1,0\n"
        "1,2026-10-01T12:00:00Z,2,B,false,90,,1,0\n"
        "1,2026-10-01T12:00:00Z,3,A,true,90,2,1,1\n"
        "1,2026-10-01T12:00:00Z,3,B,false,90,2,1,0\n"
    )
    (match,) = archive_matches(archive)
    assert (match["id"], match["goals"], match["own"], match["xg"]) == (
        3,
        [2, 1],
        1,
        [None, None],
    )
    with pytest.raises(ValueError, match="2022/2023"):
        fit_team_goals(archive, archive, {})
