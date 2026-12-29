"""Serve the registered next-gameweek challenger after a season-specific rollout."""

from django.core.cache import cache
from django.db.models import Exists, F
from django.utils import timezone

from rivals.models import ForecastObservation, GameweekForecast
from .calibrated_component_forecast import CalibratedComponentForecast
from .component_forecast import ComponentForecast
from .forecast_promotion_policy import promotion_policy
from .forecast_study.engine import VERSION, fingerprint, parameters
from .forecast_study.scoring import COMBINED
from .player_forecast import number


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


def injured_players(season, week):
    def read():
        players = (
            GameweekForecast.objects.filter(
                season=season,
                gameweek=week,
                version=VERSION,
                inputs__provenance="worker-pre-deadline",
                captured_at__lt=F("deadline"),
                deadline__lte=timezone.now(),
            )
            .values_list("inputs__players", flat=True)
            .first()
        )
        if players is not None:
            return {p["id"] for p in players if p.get("status") == "i"}

    return cache.get_or_set(f"injured-{VERSION}-{season}-{week}", read, 3600)


class LivePlayerForecast(CalibratedComponentForecast):
    def __init__(self, *args, season, **kwargs):
        super().__init__(*args, season=season, **kwargs)
        # Only the minutes estimate skips an injury spell. Keep all rate inputs intact.
        returns = {}
        injured = {}
        for pid, rows in self.histories.items():
            if pid not in self.players or not rows or not number(rows[-1]["minutes"]):
                continue
            end = len(rows) - 1
            while end > 0 and number(rows[end - 1]["minutes"]):
                end -= 1
            if not end or len(rows) - end >= 6:
                continue
            start = end
            while start and not number(rows[start - 1]["minutes"]):
                week = rows[start - 1].get("round")
                if not week:
                    break
                if week not in injured:
                    injured[week] = injured_players(season, week)
                # Require injury evidence at the end of the gap. Stop at a known fit week.
                flagged = injured[week]
                if (flagged is None and start == end) or (
                    flagged is not None and pid not in flagged
                ):
                    break
                start -= 1
            if 0 < start < end and any(number(r["minutes"]) for r in rows[:start]):
                returns[pid] = rows[:start] + rows[end:]
        self.return_model = ComponentForecast(
            self.players.values(),
            [],
            self.scoring_gameweek,
            histories=returns,
            season=season,
        )

    def minutes(self, pid, offset=0, double=False):
        if pid in self.return_model.histories:
            return self.return_model.minutes(pid, offset, double)
        return super().minutes(pid, offset, double)


class ReviewedPlayerForecast(LivePlayerForecast):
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
