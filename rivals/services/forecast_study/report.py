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


def deadline_comparison(record, player_ids=()):
    """Compare the issued combined and v12 forecasts using checked outcomes only."""
    from math import isfinite
    from statistics import mean
    from ..forecast_evaluation import candidate_scores, select_xi, top_projected
    from .engine import REFERENCE, UNCALIBRATED_COMBINED
    from .scoring import COMBINED

    if (
        record.captured_at >= record.deadline
        or record.inputs.get("provenance") != "worker-pre-deadline"
    ):
        raise ValueError("A pre-deadline capture is required.")
    week = record.gameweek
    raw = unpack(record.predictions)[str(week)]["scores"]
    pool = set(raw[COMBINED]) & set(raw[REFERENCE])
    models = {
        name: {int(p): raw[name][p] for p in pool} for name in (REFERENCE, COMBINED)
    }
    actual_data = (
        ForecastObservation.objects.filter(
            season=record.season, kind="results", identity=str(week)
        )
        .values_list("data__actual", flat=True)
        .first()
        or {}
    )
    actual = {
        int(p): v
        for p, v in actual_data.items()
        if isinstance(v, (int, float)) and isfinite(v)
    }
    players = record.inputs["players"]
    names = {p["id"]: p.get("web_name") or str(p["id"]) for p in players}
    result: dict = {
        "season": record.season,
        "gameweek": week,
        "captured": record.captured_at.isoformat(),
        "status": "awaiting checked scores",
        "players": [
            {
                "id": p,
                "name": names[p],
                "forecasts": {k: v[p] for k, v in models.items()},
                "actual": actual.get(p),
            }
            for p in player_ids
            if str(p) in pool
        ],
    }
    if not pool:
        return result
    top_k = record.inputs["promotion_policy"]["primary_top_k"]
    candidates = set.union(
        *(top_projected(scores, top_k) for scores in models.values())
    )
    if not candidates.issubset(actual):
        return result
    selections = {name: select_xi(players, scores) for name, scores in models.items()}
    for xi in selections.values():
        if not xi:
            raise ValueError("The frozen forecasts do not contain a legal starting XI.")
        if not set(xi["ids"]).issubset(actual) or xi["captain"] not in actual:
            return result
    result.update(status="final", common_candidates=len(candidates), models={})
    # Compare tuning variants on the registered pair's candidates, without reranking the pool.
    uncalibrated = raw.get(UNCALIBRATED_COMBINED, {})
    if all(str(p) in uncalibrated for p in candidates):
        uncal = {p: uncalibrated[str(p)] for p in candidates}
        halfway = {p: (uncal[p] + models[REFERENCE][p]) / 2 for p in candidates}
        result["tuning_diagnostics"] = {
            name: candidate_scores(values, actual, candidates)
            for name, values in (
                (UNCALIBRATED_COMBINED, uncal),
                ("equal-weight-v12-and-uncalibrated-combined", halfway),
            )
        }
    for name, scores in models.items():
        xi = selections[name]
        errors = candidate_scores(scores, actual, candidates)
        result["models"][name] = {
            "candidate_rmse": errors["rmse"],
            "candidate_poisson_deviance": errors["poisson_deviance"],
            "candidate_mae": mean(abs(scores[p] - actual[p]) for p in candidates),
            "xi": [names[p] for p in xi["ids"]],
            "captain": names[xi["captain"]],
            "xi_points": sum(actual[p] for p in xi["ids"]),
            "captain_bonus": actual[xi["captain"]],
            "total": sum(actual[p] for p in xi["ids"]) + actual[xi["captain"]],
        }
    return result
