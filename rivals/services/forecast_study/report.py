"""Streaming study reports keep one origin's six-horizon payload in memory."""

from rivals.models import ForecastObservation, GameweekForecast
from ..forecast_promotion_policy import promotion_policy
from .engine import VERSION, fingerprint, freeze, parameters, predict
from .evaluation import score_week, summarize
from .worker import unpack


def database_report(season=None, *, version=VERSION):
    records = GameweekForecast.objects.filter(version=version).order_by(
        "season", "gameweek"
    )
    if season:
        records = records.filter(season=season)
    weeks = []
    excluded = []
    pending = []
    origins = []
    current = version == VERSION
    model = (
        fingerprint(parameters())
        if current
        else (
            records.filter(inputs__provenance="worker-pre-deadline")
            .order_by("-captured_at")
            .values_list("inputs__model_fingerprint", flat=True)
            .first()
        )
    )
    policy = promotion_policy(version)
    for record in records.iterator(chunk_size=1):
        frame = record.inputs
        if (
            frame.get("provenance") != "worker-pre-deadline"
            or frame.get("model_fingerprint") != model
            or frame.get("promotion_policy", {}).get("sha256") != policy["sha256"]
            or record.captured_at >= record.deadline
        ):
            excluded.append([record.season, record.gameweek])
            continue
        labels = {
            r.identity: r.data
            for r in ForecastObservation.objects.filter(
                season=record.season,
                kind="results",
                identity__in=[
                    str(i) for i in range(record.gameweek, min(39, record.gameweek + 6))
                ],
            )
        }
        forecasts = unpack(record.predictions)
        origins.append(
            {
                "season": record.season,
                "gameweek": record.gameweek,
                "captured_at": record.captured_at.isoformat(),
                "club_coverage": frame["coverage"],
                "fpl_observed_at": frame.get("fpl_observed_at"),
                "match_observations": sum(
                    o["kind"] == "match" for o in frame["observations"]
                ),
                "source_coverage_by_target": frame.get("source_coverage_by_target"),
                "market_by_target": {
                    w: [
                        sum(
                            "market" in leg["models"]
                            for leg in row["fixtures"].values()
                        ),
                        len(row["fixtures"]),
                    ]
                    for w, row in forecasts.items()
                },
            }
        )
        for target, weekly in forecasts.items():
            if target in labels:
                w = score_week(
                    frame, weekly, int(target), labels[target], policy=policy
                )
                weeks.append(w)
                if w["pairs"]:
                    continue
            pending.append([record.season, record.gameweek, int(target)])
    return {
        **summarize(weeks, live=current, policy=policy),
        "fingerprint": model,
        "excluded_origins": excluded,
        "pending": pending,
        "origins": origins,
    }


def archive_report(frames, *, policy=None):
    if policy is None:
        policy = promotion_policy(VERSION)
    weeks = []
    for f in frames:
        if int(f["season"][:4]) <= 2023:
            raise ValueError("Study parameters require evaluation after 2023/24")
        frozen = freeze(f, f.get("observations", []))
        if "parameters" in f:
            frozen["parameters"] = f["parameters"]
        if (
            f.get("model_fingerprint")
            and fingerprint(frozen["parameters"]) != f["model_fingerprint"]
        ):
            raise ValueError(
                "Exact replay requires the captured study source and fitted parameters"
            )
        result = predict(frozen)
        if f.get("study_labels") is not None:
            for target, outcome in f["study_labels"].items():
                if target in result:
                    weeks.append(
                        score_week(
                            frozen, result[target], int(target), outcome, policy=policy
                        )
                    )
        else:
            week = f["gameweek"]
            labels = {}
            for r in f.get("fixture_labels", []):
                labels.setdefault(str(r["fixture"]), {})[str(r["element"])] = r
            weeks.append(
                score_week(
                    frozen,
                    result[str(week)],
                    week,
                    {"actual": f["actual"], "fixtures": labels},
                    policy=policy,
                )
            )
    return summarize(weeks, live=False, policy=policy)


def export_frames(records):
    for r in records.iterator(chunk_size=1):
        labels = {
            v.identity: v.data
            for v in ForecastObservation.objects.filter(
                season=r.season,
                kind="results",
                identity__in=[
                    str(w) for w in range(r.gameweek, min(39, r.gameweek + 6))
                ],
            )
        }
        yield {**r.inputs, "study_labels": labels}
