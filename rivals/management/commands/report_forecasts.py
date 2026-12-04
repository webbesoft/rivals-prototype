import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.core.management.base import BaseCommand, CommandError

from rivals.models import GameweekForecast
from rivals.services.forecast_evaluation import evaluate_models, summarise_experiments
from rivals.services.gameweek_forecast_service import EXPERIMENT_VERSION
from rivals.services.forecast_promotion_policy import promotion_policy
from rivals.services.forecast_parameters import model_fingerprint
from rivals.services.calibrated_component_forecast import shadow_fingerprint


@contextmanager
def export_stream(destination):
    temp = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=Path(destination).parent, delete=False
    )
    path = Path(temp.name)
    try:
        with temp:
            yield temp
        path.replace(destination)
    finally:
        path.unlink(missing_ok=True)


class Command(BaseCommand):
    help = "Report saved Best XI accuracy or export pre-deadline inputs plus final labels for backtesting"

    def add_arguments(self, parser):
        parser.add_argument("--season")
        parser.add_argument(
            "--gameweek", type=int, help="Compare one frozen live study deadline"
        )
        parser.add_argument(
            "--player",
            type=int,
            action="append",
            default=[],
            help="Include an FPL player ID in the deadline comparison",
        )
        parser.add_argument("--export")
        parser.add_argument("--experiment-version", default=EXPERIMENT_VERSION)
        parser.add_argument("--summary", action="store_true")

    def handle(self, *args, **options):
        records = GameweekForecast.objects.filter(
            version=options["experiment_version"]
        ).order_by("season", "gameweek")
        if options["season"]:
            records = records.filter(season=options["season"])
        from rivals.services.forecast_study.engine import VERSION

        if options["gameweek"] is not None or options["player"]:
            if (
                options["experiment_version"] != VERSION
                or not options["season"]
                or not options["gameweek"]
                or options["export"]
            ):
                raise CommandError(
                    f"A deadline comparison requires --experiment-version {VERSION}, "
                    "--season and --gameweek, and cannot be combined with --export."
                )
            record = records.filter(gameweek=options["gameweek"]).first()
            if not record:
                raise CommandError("No frozen study forecast for this gameweek.")
            from rivals.services.forecast_study.report import deadline_comparison

            try:
                comparison = deadline_comparison(record, options["player"])
            except (ValueError, KeyError) as error:
                raise CommandError(str(error)) from error
            self.stdout.write(json.dumps(comparison, indent=2, allow_nan=False))
            return
        if options["experiment_version"] in (VERSION, "forecast-study-v1"):
            from rivals.services.forecast_study.report import (
                database_report,
                export_frames,
            )

            if options["export"]:
                with export_stream(options["export"]) as stream:
                    stream.write("[")
                    for idx, frame in enumerate(export_frames(records)):
                        if idx:
                            stream.write(",")
                        json.dump(frame, stream, allow_nan=False)
                    stream.write("]\n")
            else:
                self.stdout.write(
                    json.dumps(
                        database_report(
                            options["season"], version=options["experiment_version"]
                        ),
                        indent=2,
                        allow_nan=False,
                    )
                )
            return
        if options["summary"]:
            weeks = []
            policy = promotion_policy(options["experiment_version"])
            fingerprint = (
                shadow_fingerprint()
                if options["experiment_version"]
                in ("forecast-experiment-v4", EXPERIMENT_VERSION)
                else model_fingerprint()
            )
            excluded = []
            for r in records.exclude(outcomes={}):
                if (
                    r.inputs.get("provenance") != "worker-pre-deadline"
                    or r.inputs.get("model_fingerprint") != fingerprint
                    or r.inputs.get("promotion_policy", {}).get("sha256")
                    != policy["sha256"]
                ):
                    excluded.append(
                        {
                            "season": r.season,
                            "gameweek": r.gameweek,
                            "reason": "not current live model/policy cohort",
                        }
                    )
                    continue
                evaluated = evaluate_models(
                    r.inputs["players"],
                    {
                        model: {int(k): v for k, v in values.items()}
                        for model, values in r.predictions.items()
                    },
                    {int(k): v for k, v in r.outcomes["actual"].items()},
                    selections=r.selections,
                    fixtures=r.inputs["fixtures"],
                    week=r.gameweek,
                    frame={
                        **r.inputs,
                        "actual_clean_sheets": r.outcomes.get(
                            "actual_clean_sheets", {}
                        ),
                    },
                )
                weeks.append({"season": r.season, "gameweek": r.gameweek, **evaluated})
            self.stdout.write(
                json.dumps(
                    {
                        "experiment": options["experiment_version"],
                        "completed_gameweeks": len(weeks),
                        "promotion_policy": policy,
                        "model_fingerprint": fingerprint,
                        "excluded_completed_records": excluded,
                        "initial_review_window": "at least 10 completed live gameweeks",
                        "status": (
                            "collecting"
                            if len(weeks) < 10
                            else "initial review available; precision depends on interval width"
                        ),
                        **summarise_experiments(weeks),
                    },
                    indent=2,
                )
            )
        elif options["export"]:
            frames = [
                {
                    **r.inputs,
                    "actual": r.outcomes["actual"],
                    "actual_clean_sheets": r.outcomes.get("actual_clean_sheets", {}),
                }
                for r in records
                if r.outcomes
            ]
            with export_stream(options["export"]) as stream:
                json.dump(frames, stream, indent=2)
                stream.write("\n")
            self.stdout.write(f"Exported {len(frames)} finalised gameweeks")
        else:
            self.stdout.write(
                json.dumps(
                    [
                        {
                            "season": r.season,
                            "gameweek": r.gameweek,
                            "captured_at": r.captured_at.isoformat(),
                            "deadline": r.deadline.isoformat(),
                            "model_fingerprint": r.inputs.get("model_fingerprint"),
                            "history_coverage": r.inputs.get("history_coverage"),
                            "promotion_policy_hash": r.inputs.get(
                                "promotion_policy", {}
                            ).get("sha256"),
                            "selections": r.selections,
                            "outcomes": r.outcomes,
                        }
                        for r in records
                    ],
                    indent=2,
                )
            )
