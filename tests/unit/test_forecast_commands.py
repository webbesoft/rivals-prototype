import csv
import hashlib
import json
from datetime import date, timedelta

import pytest
from django.core.management import call_command, CommandError

from tests.unit.test_forecast_evaluation import frame


def write_archive(root, season, weeks, filename="merged_gw.csv"):
    path = root / "data" / season / "gws" / filename
    path.parent.mkdir(parents=True)
    players = frame()["players"]
    start = date(int(season[:4]), 8, 1)
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            [
                "element",
                "GW",
                "kickoff_time",
                "minutes",
                "total_points",
                "position",
                "team",
                "fixture",
                "was_home",
                "team_h_score",
                "team_a_score",
                "expected_goals",
                "expected_assists",
                "clean_sheets",
            ]
        )
        for week in range(1, weeks + 1):
            kickoff = (start + timedelta(weeks=week - 1)).isoformat() + "T15:00:00Z"
            for player in players:
                pid = player["id"]
                club = pid % 6
                writer.writerow(
                    [
                        pid,
                        week,
                        kickoff,
                        90,
                        2 + pid % 5,
                        ["GK", "DEF", "MID", "FWD"][player["element_type"] - 1],
                        f"Club {club}",
                        week * 10 + club // 2,
                        club % 2 == 0,
                        1,
                        0,
                        0.2,
                        0.1,
                        int(club % 2 == 0),
                    ]
                )
    return path


def test_fit_challenger_writes_reproducible_parameters_and_separate_diagnostics(
    tmp_path,
):
    seasons = ["2022-23", "2023-24", "2024-25"]
    paths = [
        write_archive(tmp_path, season, weeks)
        for season, weeks in zip(seasons, [11, 2, 2])
    ]
    params, selection, diagnostics = [
        tmp_path / f"{name}.json" for name in ("params", "selection", "diagnostics")
    ]
    call_command(
        "fit_component_challenger",
        "--vaastav-root",
        str(tmp_path),
        "--parameters-output",
        str(params),
        "--selection-output",
        str(selection),
        "--diagnostics-output",
        str(diagnostics),
    )
    fitted, selected, report = [
        json.loads(p.read_text()) for p in (params, selection, diagnostics)
    ]
    sources = [
        {"season": season, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for season, path in zip(seasons[:2], paths[:2])
    ]
    assert fitted["training_seasons"] == seasons[:2]
    assert fitted["sources"] == selected["sources"] == sources
    assert fitted["strength_power"] == selected["selected_strength_power"]
    assert {w["season"] for s in selected["scores"] for w in s["weeks"]} == {seasons[1]}
    assert report["parameters"] == fitted
    assert {row["season"] for row in report["coverage_audit"]} == {seasons[2]}
    assert report["summary"]["diagnostic"]["40"]["models"]["decision-v12-calibrated"]


@pytest.mark.parametrize("source", ["archive", "snapshots"])
def test_validation_reports_the_evaluated_input_and_split(tmp_path, source):
    f = frame()
    if source == "archive":
        season = "2024-25"
        path = write_archive(tmp_path, season, 2, "merged_gws.csv")
        args = ["--vaastav-root", str(tmp_path)]
    else:
        season = f["season"]
        path = tmp_path / "weeks.jsonl"
        path.write_text(json.dumps(f) + "\n\n")
        args = ["--snapshots", str(path)]
    output = tmp_path / "report.json"
    call_command(
        "validate_components",
        *args,
        "--evaluation-seasons",
        season,
        "--top-k",
        "3",
        "--output",
        str(output),
    )
    report = json.loads(output.read_text())
    assert (
        report["sources"][0]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    assert report["requested_splits"] == {"development": [], "evaluation": [season]}
    assert report["matches_registered_protocol"] is False
    assert report["summary"]["evaluation"]["3"]["models"]["decision-v11"]
    assert report["clean_sheet_calibration"][season]["labelled_players"] == (
        7 if source == "archive" else 0
    )


@pytest.mark.parametrize(
    "command,args",
    [
        (
            "validate_components",
            ["--evaluation-seasons", "2024-25", "--output", "validation.json"],
        ),
        (
            "fit_component_challenger",
            [
                "--parameters-output",
                "params.json",
                "--selection-output",
                "selection.json",
            ],
        ),
    ],
)
def test_missing_archive_is_reported_without_writing_results(
    tmp_path, monkeypatch, command, args
):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(CommandError, match="merged_gws?.csv"):
        call_command(command, "--vaastav-root", str(tmp_path), *args)
    assert list(tmp_path.iterdir()) == []


def test_backtest_fits_only_on_training_weeks_and_reports_holdout_separately(tmp_path):
    write_archive(tmp_path, "2022-23", 11)
    write_archive(tmp_path, "2023-24", 2)
    output = tmp_path / "backtest.json"
    call_command(
        "backtest_forecasts",
        "--vaastav-root",
        str(tmp_path),
        "--train-seasons",
        "2022-23",
        "--holdout-seasons",
        "2023-24",
        "--fit-ridge",
        "--output",
        str(output),
    )
    result = json.loads(output.read_text())
    model = result["ridge_artifact"]
    assert model["training_seasons"] == ["2022-23"] and not model["live_enabled"]
    assert result["summary"]["train"][model["version"]]["gameweeks"] == 10
    assert result["summary"]["holdout"][model["version"]]["gameweeks"] == 1
    assert result["weeks"][-1]["split"] == "holdout"


@pytest.mark.django_db
def test_warmup_owns_a_lease_and_releases_it_after_failure_and_retry():
    from io import StringIO
    from unittest.mock import patch
    from rivals.models import FplSnapshot, SyncState
    from rivals.services.fpl_snapshot_service import publish_snapshots
    from tests.unit.test_forecast_evaluation import bootstrap, NOW
    from tests.unit.test_forecast_history_priority import history_api

    f = frame()
    api = history_api()
    with patch("django.utils.timezone.now", return_value=NOW):
        publish_snapshots({"bootstrap": bootstrap(f), "fixtures": f["fixtures"]})
        command = "rivals.management.commands.check_forecast_history"
        with patch(
            command + ".refresh_histories", side_effect=RuntimeError("Feed unavailable")
        ):
            with pytest.raises(CommandError, match="Feed unavailable"):
                call_command("check_forecast_history", warm_batches=1)
        lease = SyncState.objects.get(key="manual:forecast-history-warmup")
        assert (lease.status, lease.failures, lease.lease_until) == ("error", 1, None)
        assert not FplSnapshot.objects.filter(key__startswith="element:").exists()
        with patch(command + ".FplApiService", return_value=api):
            out = StringIO()
            call_command(
                "check_forecast_history", warm_batches=1, capture=True, stdout=out
            )
        result = json.loads(out.getvalue())
        assert 0 < result["refreshed_histories"] <= 20
        assert result["forecast_captured"]
        assert (
            FplSnapshot.objects.filter(key__startswith="element:").count()
            == result["refreshed_histories"]
        )
        lease.refresh_from_db()
        assert (lease.status, lease.failures, lease.lease_until) == ("ok", 0, None)


@pytest.mark.django_db
def test_report_exports_finalized_labels_and_explains_excluded_origins(tmp_path):
    from datetime import timedelta
    from io import StringIO
    from rivals.models import GameweekForecast
    from rivals.services.gameweek_forecast_service import EXPERIMENT_VERSION
    from tests.unit.test_forecast_evaluation import NOW

    for week, outcomes in [(1, {"actual": {"1": 0}}), (2, {})]:
        GameweekForecast.objects.create(
            season="2026/27",
            version=EXPERIMENT_VERSION,
            gameweek=week,
            captured_at=NOW,
            deadline=NOW + timedelta(days=1),
            inputs={"gameweek": week, "provenance": "archive"},
            selections={},
            predictions={},
            outcomes=outcomes,
        )
    output = StringIO()
    call_command("report_forecasts", season="2026/27", stdout=output)
    assert [r["gameweek"] for r in json.loads(output.getvalue())] == [1, 2]
    path = tmp_path / "published.json"
    call_command("report_forecasts", season="2026/27", export=str(path))
    (saved,) = json.loads(path.read_text())
    assert saved["gameweek"] == 1 and saved["actual"] == {"1": 0}
    summary = StringIO()
    call_command("report_forecasts", summary=True, season="2026/27", stdout=summary)
    report = json.loads(summary.getvalue())
    assert report["completed_gameweeks"] == 0
    assert [r["gameweek"] for r in report["excluded_completed_records"]] == [1]
