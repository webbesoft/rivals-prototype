import json
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command

from rivals.models import ForecastObservation, GameweekForecast, SyncState
from rivals.services.achievement_service import publish_events
from rivals.services.forecast_study import markets, report as study_report, worker
from rivals.services.forecast_study.engine import VERSION, REFERENCE, freeze, predict
from rivals.services.forecast_study.evaluation import score_week, summarize
from rivals.services.forecast_study.report import database_report
from rivals.services.gameweek_forecast_service import prepare_forecast, publish_forecast
from rivals.services.refresh_service import enqueue_refresh
from rivals.tasks import refresh_resource
from tests.unit.test_forecast_evaluation import NOW, bootstrap, frame


def test_paired_odds_and_capture_cutoff_are_enforced():
    prices = [2.4, 3.2, 2.4, 2.0, 2.0]
    h, a = markets.goal_means(prices)
    assert h == pytest.approx(a)
    assert markets.win_balance(h, a) == pytest.approx(0)
    f = frame()
    f["fixtures"][0]["kickoff_time"] = f["deadline"]
    observations = [
        dict(
            kind="market",
            fixture=1,
            kickoff_time=f["deadline"],
            observed_at=f["captured_at"],
            prices=prices,
        ),
        dict(
            kind="market",
            fixture=1,
            kickoff_time=f["deadline"],
            observed_at=f["deadline"],
            prices=[6, 3, 1.5, 3, 2],
        ),
    ]
    study = freeze(f, observations)
    weekly = predict(study)["11"]
    assert weekly["fixtures"]["1"]["teams"]["market"]["goals"] == pytest.approx([h, a])
    assert set(weekly["scores"]["market"]) == {
        str(p["id"]) for p in f["players"] if p["team"] == 1
    }
    assert not predict(freeze(f))["11"]["scores"]["market"]


def test_coverage_and_promotion_when_labels_missing():
    f = freeze(frame())
    forecasts = predict(f)["11"]
    week = score_week(f, forecasts, 11, {"actual": {"1": 2}, "fixtures": {}})
    report = summarize([week], live=True)
    assert not report["completed_primary_weeks"]
    assert "completed_gameweeks" in report["outstanding"]
    assert report["verdict"] == "keep current model"


def test_double_rest_and_on_pitch_clean_sheet():
    f = frame()
    for p in f["players"]:
        p["team"] = 1
    earlier = dict(f["fixtures"][0], kickoff_time="2026-11-16T18:00:00Z")
    later = dict(earlier, id=99, kickoff_time="2026-11-18T18:00:00Z")
    f["fixtures"] = [earlier, later]
    f["histories"] = {
        "3": [
            dict(minutes=70, starts=1, fixture=101, kickoff_time="2026-11-05T18:00:00Z")
        ]
    }
    r = predict(freeze(f))["11"]["fixtures"]
    first = r["1"]["models"]["club-minutes"]["3"]
    import math

    conceded = r["1"]["teams"]["club-minutes"]["goals"][1]
    assert first["clean_sheet"] > first["sixty"] * math.exp(-conceded)
    assert r["99"]["models"]["club-minutes"]["3"]["start"] != pytest.approx(
        first["start"]
    )


@pytest.mark.django_db
def test_capture_export_and_later_news_leave_frozen_predictions_intact(tmp_path):
    f = frame()
    f["deadline"] = (NOW + timedelta(hours=1)).isoformat()
    for fixture in f["fixtures"]:
        fixture["kickoff_time"] = (NOW + timedelta(hours=2)).isoformat()
    f["fixtures"].append(dict(f["fixtures"][0], id=99, event=12))
    source = bootstrap(f)
    context = {"season": f["season"], "decision_gameweek": 11}

    def refresh():
        assert enqueue_refresh("forecast_study")
        state = SyncState.objects.get(key="forecast_study")
        refresh_resource.now(state.key, state.generation)

    SyncState.objects.create(
        key="context", payload={"events": source["events"]}, last_success_at=NOW
    )
    ForecastObservation.objects.create(
        season=f["season"],
        kind="market",
        identity="quote",
        observed_at=NOW,
        data={
            "fixture": 1,
            "kickoff_time": f["fixtures"][0]["kickoff_time"],
            "prices": [2, 3, 4, 2, 2],
        },
    )
    with patch("django.utils.timezone.now", return_value=NOW):
        refresh()
        assert SyncState.objects.get(key="forecast_study").last_success_at is None
        assert publish_forecast(prepare_forecast(source, f["fixtures"]))
        refresh()
    record = GameweekForecast.objects.get(version=VERSION)
    baseline = worker.unpack(record.predictions)
    player = f["players"][0]
    fixture = next(v for v in f["fixtures"] if v["team_h"] == player["team"])
    with patch("django.utils.timezone.now", return_value=NOW + timedelta(minutes=5)):
        call_command(
            "record_forecast_news",
            season=f["season"],
            fixture=fixture["id"],
            player=player["id"],
            availability=0,
            source="club update",
            stdout=StringIO(),
        )
    with patch("django.utils.timezone.now", return_value=NOW + timedelta(minutes=10)):
        refresh()
    record.refresh_from_db()
    later = worker.unpack(record.predictions)
    assert baseline["11"]["scores"]["combined"] == later["11"]["scores"]["combined"]
    leg = later["11"]["fixtures"][str(fixture["id"])]
    issued = baseline["11"]["fixtures"][str(fixture["id"])]["models"]["with-news"]["1"][
        "points"
    ]
    assert leg["before_news"]["1"]["points"] == issued
    outcome = {
        "actual": f["actual"],
        "fixtures": {str(fixture["id"]): {"1": {"total_points": 2}}},
    }
    scored = score_week(record.inputs, later["11"], 11, outcome)["component_errors"]
    assert scored["before-news"]["points_issued_news_pair"][:2] == [1, issued]
    assert scored["with-news"]["points_issued_news_pair"][:2] == [1, 0]
    assert (
        record.inputs["source_coverage_by_target"]["11"][
            "overrides_with_issued_forecast"
        ]
        == 1
    )
    assert later["11"]["scores"]["with-news"]["1"] == 0
    assert later["11"]["scores"]["combined"]["1"] > 0
    with patch("django.utils.timezone.now", return_value=record.deadline):
        assert not worker.capture(context)
    events = [{"id": 11, "finished": True, "data_checked": True}]
    fixtures = [dict(v, finished=(v["event"] == 11)) for v in f["fixtures"]]
    api = Mock()
    api.fetch_gameweek_live.return_value = {
        "elements": [
            {"id": pid, "stats": {"total_points": points}}
            for pid, points in f["actual"].items()
        ]
    }
    with patch(
        "django.utils.timezone.now", return_value=record.deadline + timedelta(days=3)
    ):
        publish_events(f["season"], events)
        fixtures[0]["finished"] = False
        assert (
            worker.collect_labels(
                api, {"events": events}, f["season"], fixtures=fixtures
            )
            == 0
        )
        assert not ForecastObservation.objects.filter(kind="results").exists()
        assert database_report(f["season"])["completed_primary_weeks"] == 0
        fixtures[0]["finished"] = True
        assert (
            worker.collect_labels(
                api, {"events": events}, f["season"], fixtures=fixtures
            )
            == 1
        )
    with (
        patch.object(
            study_report, "promotion_policy", wraps=study_report.promotion_policy
        ) as load,
        patch(
            "rivals.services.forecast_study.evaluation.promotion_policy",
            side_effect=AssertionError("policy reloaded"),
        ),
    ):
        report = database_report(f["season"])
        load.assert_called_once_with(VERSION)
    assert report["policy_hash"] == record.inputs["promotion_policy"]["sha256"]
    assert report["completed_primary_weeks"] == 1 and len(report["pending"]) == 5
    path = tmp_path / "frames.json"
    call_command(
        "report_forecasts",
        experiment_version=VERSION,
        export=str(path),
        stdout=StringIO(),
    )
    exported = json.loads(path.read_text())[0]
    assert later["11"]["scores"]["market"]

    def replay(frozen):
        predictions = predict(frozen)
        assert {w: row["scores"] for w, row in predictions.items()} == {
            w: row["scores"] for w, row in later.items()
        }
        assert {w: row["fixtures"] for w, row in predictions.items()} == {
            w: row["fixtures"] for w, row in later.items()
        }
        return predictions

    with patch.object(study_report, "predict", side_effect=replay):
        assert study_report.archive_report([exported])["completed_primary_weeks"] == 1


def test_archive_selects_latest_market_before_validating_its_prices():
    f = frame()
    fixture = f["fixtures"][0]
    fixture["kickoff_time"] = f["deadline"]
    quote = dict(kind="market", fixture=fixture["id"], kickoff_time=f["deadline"])
    f["observations"] = [
        dict(quote, observed_at=(NOW - timedelta(minutes=1)).isoformat(), prices=[2]),
        dict(quote, observed_at=NOW.isoformat(), prices=[2, 3, 4, 2, 2]),
    ]
    assert study_report.archive_report([f])["horizons"]["1"]["market_fixtures"] == 1
    with pytest.raises(ValueError, match="Incomplete"):
        study_report.archive_report([dict(f, observations=f["observations"][:1])])


@pytest.mark.django_db
def test_export_failure_preserves_previous_file(tmp_path):
    path = tmp_path / "archive.json"
    path.write_text("previous")
    with patch.object(
        study_report, "export_frames", return_value=iter([{}, {"x": float("nan")}])
    ):
        with pytest.raises(ValueError):
            call_command(
                "report_forecasts", experiment_version=VERSION, export=str(path)
            )
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text() == "previous"


def test_study_uses_one_policy_for_pools_and_strict_gates():
    f = frame()
    frozen = freeze(f)
    policy = dict(
        study_report.promotion_policy(VERSION),
        primary_top_k=3,
        sensitivity_top_k=[1, 5],
    )
    scores = {str(p["id"]): 2.0 for p in f["players"]}
    weekly = predict(frozen)["11"]
    for name, predictions in weekly["scores"].items():
        if predictions:
            weekly["scores"][name] = scores
    weekly["scores"][REFERENCE] = dict.fromkeys(scores, 4.0)
    outcome = {"actual": dict.fromkeys(scores, 2)}
    week = score_week(frozen, weekly, 11, outcome, policy=policy)
    weeks = [week, dict(week, target=12, origin=12)]
    report = summarize(weeks, live=True, policy=policy)
    assert report["horizons"]["1"]["pairs"][f"combined vs {REFERENCE}"]["n"] == 6
    assert {k: v["n"] for k, v in report["sensitivity"].items()} == {"1": 2, "5": 10}
    assert report["gates"]["rmse"]
    for key in [
        "primary_mean_weekly_difference_upper_bound_exclusive",
        "primary_interval_upper_bound_exclusive",
    ]:
        assert not summarize(weeks, live=True, policy={**policy, key: -2})["gates"][
            "rmse"
        ]


def test_backtest_requires_registered_cutoff_and_completed_week_per_season(tmp_path):
    from django.core.management.base import CommandError

    f = frame()
    season = f["season"]
    path, output = tmp_path / "frames.json", tmp_path / "report.json"
    options = {
        "holdout_seasons": [season, season],
        "study": True,
        "output": str(output),
        "stdout": StringIO(),
    }
    path.write_text(json.dumps([f, dict(f, season="2025/26", actual={})]))
    with pytest.raises(CommandError, match="top-k 40"):
        call_command("backtest_forecasts", snapshots=str(path), top_k=3, **options)
    with pytest.raises(CommandError, match="2025/26"):
        call_command(
            "backtest_forecasts",
            snapshots=str(path),
            **{**options, "holdout_seasons": [season, "2025/26"]},
        )
    assert not output.exists()
    call_command("backtest_forecasts", snapshots=str(path), top_k=40, **options)
    snapshot = json.loads(output.read_text())
    assert snapshot["completed_primary_weeks"] == 1
    with patch(
        "rivals.management.commands.backtest_forecasts.vaastav_frames", return_value=[f]
    ) as load:
        call_command("backtest_forecasts", vaastav_root=str(tmp_path), **options)
    load.assert_called_once()
    assert json.loads(output.read_text()) == snapshot
    assert "top 40" in options["stdout"].getvalue()


def test_return_and_source_diagnostics_only_score_observed_pairs_at_each_horizon():
    from rivals.services.forecast_study.evaluation import source_coverage

    f = frame()
    player = f["players"][0]
    player.update(
        status="i", news="Ankle injury - Expected back 20 Nov", web_name="Keeper"
    )
    f["teams"] = [{"id": player["team"], "name": "Club"}]
    first = next(x for x in f["fixtures"] if x["team_h"] == player["team"])
    first["kickoff_time"] = "2026-11-19T19:00:00Z"
    second = dict(first, id=110, event=12, kickoff_time="2026-11-23T19:00:00Z")
    f["fixtures"] = [first, second]
    date = "2026-11-01T12:00:00Z"
    f["histories"] = {
        "1": [
            dict(minutes=90, starts=1, fixture=90, kickoff_time=date, expected_goals=0)
        ]
    }
    obs = dict(
        kind="match",
        observed_at=f["captured_at"],
        competition="eng.1",
        kickoff_time=date,
        players=[dict(team="Club", name="Keeper", penalty_attempts=0, minutes=90)],
    )
    study = freeze(f, [obs])
    predictions = predict(study)
    assert (
        predictions["11"]["fixtures"][str(first["id"])]["models"]["club-minutes"]["1"][
            "start"
        ]
        == 0
    )
    weekly = predictions["12"]
    assert source_coverage(weekly) == dict(
        fixtures=1,
        team_xg_fixtures=0,
        difficulty_fallback_fixtures=1,
        market_fixtures=0,
        set_piece_matched_fixtures=1,
        set_piece_player_match_joins=1,
        overrides=0,
        overrides_with_issued_forecast=0,
    )
    labels = {
        "actual": f["actual"],
        "fixtures": {
            "110": {
                "1": dict(
                    starts=1, minutes=90, total_points=2, team_h_score=1, team_a_score=0
                )
            }
        },
    }
    result = summarize([score_week(study, weekly, 12, labels)], live=False)
    assert result["completed_primary_weeks"] == 0
    stats = result["horizons"]["2"]["components"]
    current = stats["club-minutes"]["minutes_dated_return_due"]
    assert current["predicted"] > 0
    assert (
        stats["club-minutes-without-dated-return"]["minutes_dated_return_due"][
            "predicted"
        ]
        == 0
    )
    assert stats[REFERENCE]["minutes_actual_starter"]["n"] == current["n"] == 1
    assert (
        stats["assist-only"]["points_matched_set_piece"]["n"]
        == stats["set-pieces"]["points_matched_set_piece"]["n"]
        == 1
    )
    for method in ("venue", "team-xg", "fixture-difficulty"):
        assert stats[method]["team_goals_fdr-fallback"]["n"] == 2


@pytest.mark.django_db
def test_deadline_comparison_uses_same_frozen_candidates_and_checked_labels():
    from math import sqrt
    from statistics import mean
    from types import SimpleNamespace
    from rivals.services.forecast_study.report import deadline_comparison
    from rivals.services.forecast_study.scoring import COMBINED

    players = frame()["players"]
    models = {
        name: {str(p["id"]): i % period + p["id"] / 100 for i, p in enumerate(players)}
        for name, period in ((REFERENCE, 7), (COMBINED, 5))
    }
    record = SimpleNamespace(
        season="2026/27",
        gameweek=11,
        captured_at=NOW,
        deadline=NOW + timedelta(days=1),
        inputs={
            "provenance": "worker-pre-deadline",
            "promotion_policy": {"primary_top_k": 4},
            "players": players,
        },
        predictions=worker.pack({"11": {"scores": models}}),
    )
    for late in (record.deadline, record.deadline + timedelta(seconds=1)):
        with pytest.raises(ValueError, match="pre-deadline"):
            deadline_comparison(
                SimpleNamespace(**{**vars(record), "captured_at": late})
            )
    report = deadline_comparison(record, [1, 999])
    assert report["status"] == "awaiting checked scores"
    assert [(p["id"], p["actual"]) for p in report["players"]] == [(1, None)]

    # Omit one selected keeper, then supply him. Player 1 is outside both XIs and top fours.
    actual = {str(p["id"]): p["id"] - 4 for p in players if p["id"] not in (1, 2)}
    obs = ForecastObservation.objects.create(
        season=record.season,
        kind="results",
        identity="11",
        observed_at=NOW,
        data={"actual": actual},
    )
    assert deadline_comparison(record)["status"] == "awaiting checked scores"
    actual["2"] = -2
    obs.save()
    report = deadline_comparison(record)
    candidates = {6, 7, 13, 14} | {5, 10, 14, 15}
    assert report["status"] == "final" and report["common_candidates"] == len(
        candidates
    )
    for name, ids, captain in [
        (REFERENCE, {2, 3, 4, 5, 6, 7, 10, 11, 12, 13, 14}, 14),
        (COMBINED, {2, 3, 4, 5, 8, 9, 10, 12, 13, 14, 15}, 15),
    ]:
        model = report["models"][name]
        assert set(map(int, model["xi"])) == ids and int(model["captain"]) == captain
        errors = [models[name][str(p)] - actual[str(p)] for p in candidates]
        assert model["candidate_rmse"] == pytest.approx(
            sqrt(mean(e * e for e in errors))
        )
        assert model["candidate_mae"] == pytest.approx(mean(map(abs, errors)))
        assert model["xi_points"] == sum(actual[str(p)] for p in ids)
        assert model["captain_bonus"] == actual[str(captain)]
        assert model["total"] == model["xi_points"] + model["captain_bonus"]

    from rivals.services.forecast_study.engine import UNCALIBRATED_COMBINED

    assert "tuning_diagnostics" not in report
    models[UNCALIBRATED_COMBINED] = models[COMBINED]
    record.predictions = worker.pack({"11": {"scores": models}})
    tuned = deadline_comparison(record)["tuning_diagnostics"]
    assert (
        tuned[UNCALIBRATED_COMBINED]["rmse"]
        == report["models"][COMBINED]["candidate_rmse"]
    )
    blend = tuned["equal-weight-v12-and-uncalibrated-combined"]
    assert set(blend["ids"]) == candidates
    assert blend["rmse"] == pytest.approx(
        sqrt(
            mean(
                (
                    (models[REFERENCE][str(p)] + models[COMBINED][str(p)]) / 2
                    - actual[str(p)]
                )
                ** 2
                for p in candidates
            )
        )
    )


@pytest.mark.django_db
def test_deadline_command_compares_minutes_and_defence_on_checked_candidates():
    f = frame()
    scores = predict(freeze(f))["11"]["scores"]
    scores["club-minutes"] = dict.fromkeys(scores[REFERENCE], 2)
    scores["set-pieces"] = dict.fromkeys(scores[REFERENCE], 5)
    scores["defensive-contribution"] = dict.fromkeys(scores[REFERENCE], 6)
    args = {"season": f["season"], "gameweek": 11}
    record = GameweekForecast.objects.create(
        **args,
        version=VERSION,
        captured_at=NOW,
        deadline=NOW + timedelta(days=1),
        inputs={
            **f,
            "provenance": "worker-pre-deadline",
            "promotion_policy": {"primary_top_k": 4},
        },
        predictions=worker.pack({"11": {"scores": scores}}),
        selections={},
    )

    def report():
        out = StringIO()
        call_command("report_forecasts", experiment_version=VERSION, stdout=out, **args)
        return json.loads(out.getvalue()).get("tuning_diagnostics", {})

    assert not report()
    ForecastObservation.objects.create(
        season=f["season"],
        kind="results",
        identity="11",
        observed_at=NOW,
        data={"actual": dict.fromkeys(scores[REFERENCE], 3)},
    )
    name = "club-minutes-with-defensive-contribution"
    tuned = report()
    assert (
        tuned[name]["ids"] == tuned["equal-weight-v12-and-uncalibrated-combined"]["ids"]
    )
    assert tuned[name]["rmse"] == 0
    del scores["set-pieces"][str(tuned[name]["ids"][0])]
    record.predictions = worker.pack({"11": {"scores": scores}})
    record.save(update_fields=["predictions"])
    assert name not in report()


@pytest.mark.django_db
def test_deadline_command_reports_invalid_arguments_and_records():
    from django.core.management.base import CommandError

    args = {"season": "2026/27", "gameweek": 11}
    with pytest.raises(CommandError, match=VERSION):
        call_command("report_forecasts", **args)
    record = GameweekForecast.objects.create(
        **args,
        version=VERSION,
        captured_at=NOW,
        deadline=NOW,
        inputs={},
        predictions={},
        selections={},
    )
    with pytest.raises(CommandError, match="pre-deadline") as caught:
        call_command("report_forecasts", experiment_version=VERSION, **args)
    assert isinstance(caught.value.__cause__, ValueError)
    record.deadline += timedelta(hours=1)
    record.inputs = {"provenance": "worker-pre-deadline"}
    record.save()
    with pytest.raises(CommandError, match="11") as caught:
        call_command("report_forecasts", experiment_version=VERSION, **args)
    assert isinstance(caught.value.__cause__, KeyError)
