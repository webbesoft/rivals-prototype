from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from rivals.forms import DecisionInputForm
from rivals.models import ForecastObservation, GameweekForecast
from rivals.services.active_player_forecast import build_player_forecast
from rivals.services.decision_engine import DecisionEngine
from rivals.services.forecast_study import worker
from rivals.services.forecast_study.engine import REFERENCE, VERSION
from rivals.services.gameweek_forecast_service import prepare_forecast, publish_forecast
from rivals.services.landing_data_service import LandingDataService
from rivals.services.reviewed_player_forecast import study_identity
from rivals.services.team_analysis_service import TeamAnalysisService
from tests.unit.test_decision_engine import api, isolated, manager
from tests.unit.test_forecast_evaluation import NOW, bootstrap, frame


@pytest.mark.django_db
@override_settings(FPL_PLAYER_MODEL="reviewed")
def test_live_review_controls_visible_points_and_preserves_v12_fallbacks():
    f = frame()
    week = f["gameweek"]
    season = f["season"]
    pid = f["players"][0]["id"]

    def build():
        return build_player_forecast(
            f["players"],
            f["fixtures"],
            f["scoring_gameweek"],
            season=season,
            decision_gameweek=week,
        )

    def approve():
        call_command("promote_forecast_study", season=season, stdout=StringIO())

    with patch("django.utils.timezone.now", return_value=NOW):
        assert publish_forecast(prepare_forecast(bootstrap(f), f["fixtures"]))
        assert worker.capture({"season": season, "decision_gameweek": week})
        with pytest.raises(CommandError, match="0 completed live gameweeks"):
            approve()
        assert not ForecastObservation.objects.filter(kind="planner-rollout").exists()
        fallback = build()
        assert fallback.version == REFERENCE

        origin = GameweekForecast.objects.get(season=season, version=VERSION)
        expected = worker.unpack(origin.predictions)[str(week)]["scores"]["combined"][
            str(pid)
        ]
        model_hash, policy_hash = study_identity()
        # Exercise the operator rollout separately from the statistical evaluation.
        with patch(
            "rivals.management.commands.promote_forecast_study.database_report",
            return_value=dict(
                verdict="eligible for rollout review",
                fingerprint=model_hash,
                policy_hash=policy_hash,
                completed_primary_weeks=10,
                gates={"prospective": True},
            ),
        ):
            approve()
        model = build()
        assert model.version == VERSION
        assert model.project([week])[pid][week] == expected
        assert expected != fallback.points(pid, week)
        assert model.cache_identity != fallback.cache_identity
        assert model.points(pid, week + 1) == fallback.points(pid, week + 1)
        f["players"][0]["status"] = "i"
        assert build().points(pid, week) == 0
        f["players"][0]["status"] = "a"
        f["fixtures"][0]["event"] += 1
        assert build().version == REFERENCE
        f["fixtures"][0]["event"] -= 1
        del origin.predictions["planner"]
        origin.save(update_fields=["predictions"])
        assert build().points(pid, week) == expected
        ForecastObservation.objects.filter(kind="planner-rollout").update(
            data={"policy_hash": "old"}
        )
        assert build().version == REFERENCE
        ForecastObservation.objects.filter(kind="planner-rollout").update(
            data={"policy_hash": policy_hash}
        )
    with patch("django.utils.timezone.now", return_value=origin.deadline):
        assert build().version == REFERENCE


@pytest.mark.django_db
@override_settings(FPL_PLAYER_MODEL="reviewed")
def test_planner_landing_and_transfer_form_share_the_reviewed_points(manager, api):
    bootstrap_data = api.fetch_bootstrap_static.return_value
    fixtures = api.fetch_fixtures_data.return_value
    for fid, fixture in enumerate(fixtures, 1):
        fixture["id"] = fid
    engine = DecisionEngine(manager, api=api).load()
    assert publish_forecast(prepare_forecast(bootstrap_data, fixtures))
    assert worker.capture(engine.context)
    model_hash, policy_hash = study_identity()
    ForecastObservation.objects.create(
        season=engine.context["season"],
        kind="planner-rollout",
        identity=model_hash,
        observed_at=NOW,
        data={"policy_hash": policy_hash},
    )
    preview = engine.preview()
    assert preview["model"]["player_model"] == VERSION
    assert preview["model"]["label"] == "Reviewed next-gameweek model"
    landing = LandingDataService()
    landing.fpl_api = api
    week = engine.context["decision_gameweek"]
    best_xi = landing.get_best_xi()
    assert best_xi is not None
    assert best_xi["expected_points"] == pytest.approx(engine.best_xi(week)["points"])
    analysis = TeamAnalysisService(api=api)
    assert analysis.refresh_data()
    transfers = DecisionInputForm(engine=engine).transfer_players
    for row in transfers:
        pid = row["id"]
        assert row["points"][0] == engine.projections[pid][week]
        assert (
            analysis.calculate_expected_points(engine.players[pid], weeks=1)
            == row["points"][0]
        )
