import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command

from rivals.models import ForecastObservation, GameweekForecast
from rivals.services.forecast_study import markets, worker
from rivals.services.forecast_study.engine import VERSION, REFERENCE, freeze, predict
from rivals.services.forecast_study.evaluation import score_week, summarize
from rivals.services.forecast_study.report import database_report
from rivals.services.gameweek_forecast_service import prepare_forecast, publish_forecast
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
    source = bootstrap(f)
    with patch("django.utils.timezone.now", return_value=NOW):
        assert publish_forecast(prepare_forecast(source, f["fixtures"]))
        assert worker.capture({"season": f["season"], "decision_gameweek": 11})
    record = GameweekForecast.objects.get(version=VERSION)
    baseline = worker.unpack(record.predictions)
    player = f["players"][0]
    fixture = next(v for v in f["fixtures"] if v["team_h"] == player["team"])
    with patch("django.utils.timezone.now", return_value=NOW + timedelta(minutes=1)):
        call_command(
            "record_forecast_news",
            season=f["season"],
            fixture=fixture["id"],
            player=player["id"],
            availability=0,
            source="club update",
            stdout=StringIO(),
        )
        assert worker.capture({"season": f["season"], "decision_gameweek": 11})
    record.refresh_from_db()
    later = worker.unpack(record.predictions)
    assert baseline["11"]["scores"]["combined"] == later["11"]["scores"]["combined"]
    assert later["11"]["scores"]["with-news"]["1"] == 0
    assert later["11"]["scores"]["combined"]["1"] > 0
    with patch("django.utils.timezone.now", return_value=record.deadline):
        assert not worker.capture({"season": f["season"], "decision_gameweek": 11})
    ForecastObservation.objects.create(
        season=f["season"],
        kind="results",
        identity="11",
        observed_at=record.deadline + timedelta(days=3),
        data={"actual": f["actual"], "fixtures": {}},
    )
    report = database_report(f["season"])
    assert report["completed_primary_weeks"] == 1 and len(report["pending"]) == 5
    path = tmp_path / "frames.json"
    call_command(
        "report_forecasts",
        experiment_version=VERSION,
        export=str(path),
        stdout=StringIO(),
    )
    exported = json.loads(path.read_text())[0]
    assert (
        predict(freeze(exported, exported["observations"]))["11"]["scores"]
        == later["11"]["scores"]
    )
