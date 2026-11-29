"""Serve the registered next-gameweek challenger after a season-specific rollout."""

from django.core.cache import cache
from django.db.models import Exists
from django.utils import timezone

from rivals.models import ForecastObservation, GameweekForecast
from .calibrated_component_forecast import CalibratedComponentForecast
from .forecast_promotion_policy import promotion_policy
from .forecast_study.engine import VERSION, fingerprint, parameters
from .forecast_study.scoring import COMBINED


def study_identity():
    return fingerprint(parameters()), promotion_policy(VERSION)["sha256"]


def fixture_schedule(fixtures, week):
    schedule = [
        [f.get("id"), f["team_h"], f["team_a"], f.get("kickoff_time")]
        for f in fixtures
        if f.get("event") == week and not f.get("finished")
    ]
    if any(row[0] is None for row in schedule):
        return None
    return sorted(schedule, key=lambda row: row[0])


def player_state(p):
    return [
        p.get(k)
        for k in ("team", "element_type", "status", "chance_of_playing_next_round")
    ]


def planner_projection(frame, predictions):
    """Index only the horizon and variant covered by the rollout decision."""
    from .forecast_study.worker import unpack

    week = frame["gameweek"]
    scores = unpack(predictions)[str(week)]["scores"][COMBINED]
    return {
        "schedule": fixture_schedule(frame["fixtures"], week),
        "players": {
            str(p["id"]): [player_state(p), scores[str(p["id"])]]
            for p in frame["players"]
        },
    }


def approved_origin(season, week):
    model, policy = study_identity()
    now = timezone.now()
    approval = ForecastObservation.objects.filter(
        season=season,
        kind="planner-rollout",
        identity=model,
        data__policy_hash=policy,
        observed_at__lte=now,
    )
    return GameweekForecast.objects.filter(
        Exists(approval),
        season=season,
        gameweek=week,
        version=VERSION,
        captured_at__lte=now,
        deadline__gt=now,
        inputs__provenance="worker-pre-deadline",
        inputs__model_fingerprint=model,
        inputs__promotion_policy__sha256=policy,
    )


class ReviewedPlayerForecast(CalibratedComponentForecast):
    """Use the published study score where the current FPL inputs still match."""

    def load_reviewed_points(self, season, week, fixtures):
        self.reviewed_week = week
        self.reviewed_points = {}
        origin = approved_origin(season, week)
        record = origin.values_list("pk", "captured_at", "predictions__planner").first()
        if not record:
            return
        pk, at, projection = record
        if projection is None:
            # Older captures predate the compact points index.
            cache_key = f"reviewed-points-{pk}-{at.timestamp()}"
            projection = cache.get(cache_key)
            if projection is None:
                archive = (
                    origin.filter(pk=pk, captured_at=at)
                    .values_list("inputs__fixtures", "inputs__players", "predictions")
                    .first()
                )
                if not archive:
                    return
                old_fixtures, players, predictions = archive
                projection = planner_projection(
                    {"gameweek": week, "fixtures": old_fixtures, "players": players},
                    predictions,
                )
                cache.set(cache_key, projection, 3600)
        schedule = fixture_schedule(fixtures, week)
        if not projection or schedule is None or projection["schedule"] != schedule:
            return
        self.reviewed_points = {
            pid: row[1]
            for pid, player in self.players.items()
            if (row := projection["players"].get(str(pid)))
            and not player.get("removed")
            and row[0] == player_state(player)
        }
        if self.reviewed_points:
            self.version = VERSION
            self.display_name = "Reviewed next-gameweek model"
            self.method = (
                f"GW{week} uses the reviewed combined forecast. Players with updated "
                "availability or missing coverage and later gameweeks use Decision v12."
            )
            self.cache_identity += f"-{VERSION}-{at.timestamp()}"

    def points(self, pid, week):
        if week == self.reviewed_week and pid in self.reviewed_points:
            return self.reviewed_points[pid]
        return super().points(pid, week)
