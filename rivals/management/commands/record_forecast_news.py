from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from rivals.models import ForecastObservation, GameweekForecast
from rivals.services.gameweek_forecast_service import EXPERIMENT_VERSION
from rivals.services.forecast_study.engine import VERSION, fingerprint, parameters
from rivals.services.forecast_study.markets import NEWS
from rivals.services.forecast_study.worker import unpack


class Command(BaseCommand):
    help = "Record a sourced pre-deadline availability estimate for one fixture in the shadow study."

    def add_arguments(self, parser):
        for name in ("player", "fixture"):
            parser.add_argument("--" + name, type=int, required=True)
        parser.add_argument("--availability", type=float, required=True)
        parser.add_argument("--source", required=True)
        parser.add_argument("--season", required=True)

    @transaction.atomic
    def handle(self, *args, **options):
        cap = options["availability"]
        if not 0 <= cap <= 1 or not options["source"].strip():
            raise CommandError("Supply availability in [0,1] and a source")
        now = timezone.now()
        origin = (
            GameweekForecast.objects.filter(
                version=EXPERIMENT_VERSION,
                season=options["season"],
                captured_at__lte=now,
                deadline__gt=now,
            )
            .order_by("deadline")
            .first()
        )
        if not origin:
            raise CommandError("A current pre-deadline FPL origin is required")
        p = next(
            (p for p in origin.inputs["players"] if p["id"] == options["player"]), {}
        )
        f = next(
            (f for f in origin.inputs["fixtures"] if f.get("id") == options["fixture"]),
            {},
        )
        if (
            not p
            or not f
            or f.get("event")
            not in range(origin.gameweek, min(39, origin.gameweek + 6))
            or f.get("finished")
            or p["team"] not in (f["team_a"], f["team_h"])
        ):
            raise CommandError(
                "Player and fixture must be in the frozen planning horizon"
            )
        data = {k: options[k] for k in ("fixture", "player", "availability", "source")}
        model_hash = fingerprint(parameters())
        study = (
            GameweekForecast.objects.filter(
                version=VERSION,
                season=origin.season,
                gameweek=origin.gameweek,
                deadline=origin.deadline,
                captured_at__lte=now,
                inputs__model_fingerprint=model_hash,
            )
            .values_list("captured_at", "inputs__fixtures", "predictions")
            .first()
        )
        if study:
            captured, schedule, predictions = study
            same_fixture = any(
                all(
                    v.get(k) == f.get(k)
                    for k in ("id", "event", "team_h", "team_a", "kickoff_time")
                )
                for v in schedule
            )
            leg = (
                unpack(predictions)
                .get(str(f["event"]), {})
                .get("fixtures", {})
                .get(str(f["id"]), {})
            )
            before = leg.get("models", {}).get(NEWS, {}).get(str(p["id"]))
            if same_fixture and before:
                data["before_override"] = {
                    "origin": origin.gameweek,
                    "captured_at": captured.isoformat(),
                    "kickoff_time": f.get("kickoff_time"),
                    "points": before["points"],
                    "model_fingerprint": model_hash,
                }
        at = timezone.now()
        if at >= origin.deadline:
            raise CommandError("Origin deadline passed")
        ForecastObservation.objects.create(
            season=origin.season,
            kind="override",
            identity=f'{options["fixture"]}/{options["player"]}/{at.isoformat()}',
            observed_at=at,
            data=data,
        )
        self.stdout.write("Recorded for the next pre-deadline study capture.")
