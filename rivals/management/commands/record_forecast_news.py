from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from rivals.models import ForecastObservation, GameweekForecast
from rivals.services.gameweek_forecast_service import EXPERIMENT_VERSION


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
        at = timezone.now()
        if at >= origin.deadline:
            raise CommandError("Origin deadline passed")
        ForecastObservation.objects.create(
            season=origin.season,
            kind="override",
            identity=f'{options["fixture"]}/{options["player"]}/{at.isoformat()}',
            observed_at=at,
            data={
                k: options[k] for k in ("fixture", "player", "availability", "source")
            },
        )
        self.stdout.write("Recorded for the next pre-deadline study capture.")
