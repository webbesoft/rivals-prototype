from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from rivals.models import ForecastObservation
from rivals.services.forecast_study.report import database_report


class Command(BaseCommand):
    help = "Approve the studied next-gameweek points for planners using the reviewed setting."

    def add_arguments(self, parser):
        parser.add_argument("--season", required=True)

    def handle(self, *args, **options):
        season = options["season"]
        report = database_report(season)
        if report["verdict"] != "eligible for rollout review":
            raise CommandError(
                f"Keep Decision v12 for {season}. "
                f"{report['completed_primary_weeks']} completed live gameweeks. "
                f"Outstanding criteria: {', '.join(report['outstanding'])}."
            )
        ForecastObservation.objects.update_or_create(
            season=season,
            kind="planner-rollout",
            identity=report["fingerprint"],
            defaults={
                "observed_at": timezone.now(),
                "data": {
                    key: report[key]
                    for key in ("policy_hash", "completed_primary_weeks", "gates")
                },
            },
        )
        self.stdout.write(f"Approved the combined next-gameweek forecast for {season}.")
