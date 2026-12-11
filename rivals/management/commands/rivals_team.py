import json
from django.core.management.base import BaseCommand
from rivals.services import rivals_team
from rivals.services.fpl_api_service import FplApiService


class Command(BaseCommand):
    help = "Publish the next Rivals team from current snapshots, collect comparisons, or settle results."

    def add_arguments(self, parser):
        parser.add_argument(
            "action", choices=["publish", "compare", "settle", "report"]
        )

    def handle(self, *args, **opts):
        from rivals.models import RivalsGameweek

        action = opts["action"]
        if action == "settle":
            rivals_team.settle(FplApiService())
            return
        if action == "report":
            rows = RivalsGameweek.objects.order_by("season", "gameweek")
            self.stdout.write(
                json.dumps(
                    [r.public_record() for r in rows], default=str, ensure_ascii=False
                )
            )
            return
        row = rivals_team.publish()
        if not row:
            self.stdout.write("No deadline ready for publication.")
            return
        if action == "compare":
            rivals_team.collect_scout(row)
            rivals_team.study_week(row)
        self.stdout.write(f"GW{row.gameweek} published {row.published_at.isoformat()}")
