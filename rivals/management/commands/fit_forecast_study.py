import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from rivals.services.forecast_study.team_goals import fit_team_goals


class Command(BaseCommand):
    help = "Fit study parameters on 2022/23 and select on 2023/24; optional later CSVs are diagnostics."

    def add_arguments(self, parser):
        for year in (2022, 2023, 2024, 2025):
            parser.add_argument(f"--csv-{year}", type=Path, required=year < 2024)
        parser.add_argument("--output", type=Path, required=True)

    def handle(self, *args, **options):
        paths = {
            str(y): options[f"csv_{y}"]
            for y in (2022, 2023, 2024, 2025)
            if options[f"csv_{y}"]
        }
        if len(set(p.resolve() for p in paths.values())) != len(paths):
            raise CommandError("Seasons require distinct sources")
        output = options["output"]
        if any(
            output.resolve() == path.resolve()
            or (output.exists() and path.exists() and output.samefile(path))
            for path in paths.values()
        ):
            raise CommandError("Output must be separate from every input CSV")
        result = fit_team_goals(
            paths["2022"], paths["2023"], {k: p for k, p in paths.items() if k > "2023"}
        )
        output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
