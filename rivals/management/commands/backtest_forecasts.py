import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from rivals.services.forecast_backtest import load_frames, run_backtest, vaastav_frames


class Command(BaseCommand):
    help = "Evaluate frozen snapshots or lag-only vaastav reconstructions; never fit on held-out seasons"

    def add_arguments(self, parser):
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--snapshots")
        source.add_argument("--vaastav-root")
        parser.add_argument("--train-seasons", nargs="*", default=[])
        parser.add_argument("--holdout-seasons", nargs="+", required=True)
        parser.add_argument("--output", required=True)
        parser.add_argument(
            "--study", action="store_true", help="Evaluate the six-epoch forecast study"
        )
        parser.add_argument("--fit-ridge", action="store_true")
        parser.add_argument("--top-k", type=int)

    def handle(self, *args, **options):
        try:
            audit = []
            holdouts = list(dict.fromkeys(options["holdout_seasons"]))
            if options["study"]:
                from rivals.services.forecast_promotion_policy import promotion_policy
                from rivals.services.forecast_study.engine import VERSION
                from rivals.services.forecast_study.report import archive_report

                if options["train_seasons"] or options["fit_ridge"]:
                    raise ValueError(
                        "Use fit_forecast_study for training; --study evaluates frozen models"
                    )
                policy = promotion_policy(VERSION)
                cutoff = policy["primary_top_k"]
                if options["top_k"] not in (None, cutoff):
                    raise ValueError(f"The registered study uses --top-k {cutoff}")
                if options["snapshots"]:
                    frames = (
                        f
                        for f in load_frames(options["snapshots"])
                        if f["season"] in holdouts
                    )
                else:
                    frames = (
                        f
                        for season in holdouts
                        for f in vaastav_frames(
                            options["vaastav_root"], season, audit=audit, study=True
                        )
                    )
                report = archive_report(frames, policy=policy)
                missing = set(holdouts) - set(report["completed_primary_seasons"])
                if missing:
                    raise ValueError(
                        "No complete evaluation weeks for " + ", ".join(sorted(missing))
                    )
                report["coverage_audit"] = audit
                Path(options["output"]).write_text(
                    json.dumps(report, indent=2, allow_nan=False) + "\n"
                )
                self.stdout.write(
                    f'{report["completed_primary_weeks"]} evaluated origins (top {cutoff})'
                )
                return
            frames = (
                load_frames(options["snapshots"])
                if options["snapshots"]
                else [
                    f
                    for season in options["train_seasons"] + holdouts
                    for f in vaastav_frames(
                        options["vaastav_root"], season, audit=audit
                    )
                ]
            )
            allowed = set(options["train_seasons"] + options["holdout_seasons"])
            frames = [f for f in frames if f["season"] in allowed]
            if not frames or any(
                not any(f["season"] == season for f in frames) for season in allowed
            ):
                raise ValueError("Every requested season must contain evaluable frames")
            result = run_backtest(
                frames,
                train_seasons=options["train_seasons"],
                holdout_seasons=options["holdout_seasons"],
                fit=options["fit_ridge"],
                top_k=40 if options["top_k"] is None else options["top_k"],
            )
            result["coverage_audit"] = audit
            Path(options["output"]).write_text(
                json.dumps(result, indent=2, allow_nan=False) + "\n"
            )
        except (ValueError, KeyError, OSError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            json.dumps(
                {
                    "ep_next_status": result["ep_next_status"],
                    "decision_evaluation": result["decision_evaluation"],
                },
                indent=2,
            )
        )
