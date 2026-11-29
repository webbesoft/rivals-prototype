"""Paired scoring on the same pre-deadline players, with a separate live promotion gate."""

import math
from collections import defaultdict
from statistics import mean

from ..forecast_evaluation import (
    bootstrap_paired,
    candidate_scores,
    select_xi,
    top_projected,
)
from ..forecast_diagnostics import calibration, groups_for_frame
from ..forecast_promotion_policy import promotion_policy
from ..player_forecast import number
from . import scoring, markets, team_goals
from .engine import REFERENCE, VERSION, UNCALIBRATED_COMBINED, FIXTURE_CONTROL

PREVIOUS = {
    UNCALIBRATED_COMBINED: scoring.COMBINED,
    "fixture-difficulty": "venue",
    "team-xg": "venue",
    "set-pieces": "club-minutes",
    scoring.DC: "set-pieces",
    scoring.BONUS: "set-pieces",
    scoring.COMBINED: scoring.DC,
    markets.NEWS: scoring.COMBINED,
    markets.MARKET: scoring.COMBINED,
}


def measure_pair(values, ref, labels, ids):
    if not ids:
        return None
    result = {}
    for key, pred in (("model", values), ("reference", ref)):
        row = candidate_scores(pred, labels, ids)
        result[key] = {
            k: row[k] for k in ("rmse", "poisson_deviance", "n", "poisson_n", "moments")
        }
    return result


def pair_summary(rows, *, interval=False):
    rows = [r for r in rows if r]
    if not rows:
        return {"weeks": 0, "n": 0}
    n = sum(r["model"]["n"] for r in rows)
    result = {
        "weeks": len(rows),
        "n": n,
        "calibration": calibration([r["model"]["moments"] for r in rows]),
    }
    for metric in ("rmse", "poisson_deviance"):
        delta = []
        for key in ("model", "reference"):
            vals = [r[key] for r in rows if r[key][metric] is not None]
            if metric == "rmse":
                value = math.sqrt(sum(r["n"] * r[metric] ** 2 for r in vals) / n)
            else:
                value = (
                    sum(r["poisson_n"] * r[metric] for r in vals)
                    / sum(r["poisson_n"] for r in vals)
                    if vals
                    else None
                )
            result[f"{key}_{metric}"] = value
        delta = [
            r["model"][metric] - r["reference"][metric]
            for r in rows
            if r["model"][metric] is not None and r["reference"][metric] is not None
        ]
        if delta:
            result[f"weekly_{metric}_difference"] = (
                bootstrap_paired(delta) if interval else {"mean": mean(delta)}
            )
    return result


def add_error(stats, name, pred, actual):
    acc = stats.setdefault(name, [0, 0.0, 0.0, 0.0, 0.0])
    diff = pred - actual
    for i, v in enumerate((1, pred, actual, abs(diff), diff * diff)):
        acc[i] += v


def source_coverage(weekly):
    legs = weekly["fixtures"].values()
    sources = [leg["teams"]["team-xg"]["source"] for leg in legs]
    joins = {}
    for leg in legs:
        joins.update(leg.get("set_piece_joins", {}))
    return {
        "fixtures": len(sources),
        "team_xg_fixtures": sources.count("xg"),
        "difficulty_fallback_fixtures": sources.count("fdr-fallback"),
        "market_fixtures": sum(markets.MARKET in leg["models"] for leg in legs),
        "set_piece_matched_fixtures": sum(
            bool(leg.get("set_piece_joins")) for leg in legs
        ),
        "set_piece_player_match_joins": sum(joins.values()),
        "overrides": sum(len(leg.get("overrides", {})) for leg in legs),
        "overrides_with_issued_forecast": sum(
            len(leg.get("before_news", {})) for leg in legs
        ),
    }


def fixture_errors(frame, weekly, labels):
    players = {str(p["id"]): p for p in frame["players"]}
    all_stats = defaultdict(dict)
    for fid, leg in weekly["fixtures"].items():
        actual = labels.get(fid, {})
        if not actual:
            continue
        scores = next(
            (
                r
                for r in actual.values()
                if r.get("team_h_score") not in (None, "")
                and r.get("team_a_score") not in (None, "")
            ),
            None,
        )
        xg_source = leg["teams"]["team-xg"]["source"]
        if scores:
            for model, env in leg["teams"].items():
                for mu, field in zip(env["goals"], ("team_h_score", "team_a_score")):
                    y = number(scores[field])
                    add_error(all_stats[model], "team_goals", mu, y)
                    if model in team_goals.STAGES.values():
                        add_error(all_stats[model], "team_goals_" + xg_source, mu, y)
                        add_error(
                            all_stats[model],
                            "team_clean_sheet_" + xg_source,
                            math.exp(-mu),
                            int(y == 0),
                        )
                    add_error(
                        all_stats[model], "team_clean_sheet", math.exp(-mu), int(y == 0)
                    )
        for model, rows in leg["models"].items():
            for pid in rows.keys() & actual.keys():
                r, y = rows[pid], actual[pid]
                pos = players[pid]["element_type"]
                for k, field in (
                    ("start", "starts"),
                    ("play", "minutes"),
                    ("sixty", "minutes"),
                    ("minutes", "minutes"),
                    ("bonus", "bonus"),
                    ("goals", "goals_scored"),
                    ("assists", "assists"),
                    ("dc", "defensive_contribution"),
                    ("clean_sheet", "clean_sheets"),
                    ("points", "total_points"),
                ):
                    if y.get(field) in ("", None):
                        continue
                    if k == "dc" and (pos == 1 or int(frame["season"][:4]) < 2025):
                        continue
                    if k == "clean_sheet" and pos == 4:
                        continue
                    obs = number(y[field], float("nan"))
                    if not math.isfinite(obs):
                        continue
                    if k == "clean_sheet" and number(y.get("minutes")) < 60:
                        obs = 0
                    if k == "play":
                        obs = int(obs > 0)
                    if k == "sixty":
                        obs = int(obs >= 60)
                    if k == "dc":
                        obs = int(obs >= (10 if pos == 2 else 12))
                    add_error(all_stats[model], k, r[k], obs)
                    if k in ("bonus", "dc", "minutes", "points"):
                        add_error(all_stats[model], f"{k}_position_{pos}", r[k], obs)
                    if k in ("start", "play", "sixty", "minutes") and model in (
                        REFERENCE,
                        "club-minutes",
                    ):
                        if y.get("starts") not in (None, "") and y.get(
                            "minutes"
                        ) not in (None, ""):
                            role = (
                                "starter"
                                if number(y["starts"])
                                else ("cameo" if number(y["minutes"]) else "unused")
                            )
                            add_error(all_stats[model], f"{k}_actual_{role}", r[k], obs)
                        fixed = leg.get("minutes_without_return", {}).get(pid)
                        if model == "club-minutes" and fixed is not None:
                            add_error(
                                all_stats["club-minutes-without-dated-return"],
                                f"{k}_dated_return_due",
                                fixed[k],
                                obs,
                            )
                        for group in leg.get("groups", {}).get(pid, []):
                            if group in (
                                "return",
                                "dated_return_due",
                                "replacement",
                                "double",
                            ):
                                add_error(all_stats[model], f"{k}_{group}", r[k], obs)
                    if k == "points":
                        if model in team_goals.STAGES.values():
                            add_error(
                                all_stats[model], "points_" + xg_source, r[k], obs
                            )
                        if model == "set-pieces" and pid in leg.get(
                            "set_piece_joins", {}
                        ):
                            add_error(
                                all_stats[model], "points_matched_set_piece", r[k], obs
                            )
                            add_error(
                                all_stats["assist-only"],
                                "points_matched_set_piece",
                                leg["assist_only_points"][pid],
                                obs,
                            )
                        if model == markets.NEWS and pid in leg.get("before_news", {}):
                            add_error(
                                all_stats["before-news"],
                                "points_issued_news_pair",
                                leg["before_news"][pid]["points"],
                                obs,
                            )
                            add_error(
                                all_stats[model], "points_issued_news_pair", r[k], obs
                            )
                        for group in leg.get("groups", {}).get(pid, []):
                            add_error(all_stats[model], "points_" + group, r[k], obs)
    return all_stats


def score_week(frame, weekly, target, outcome, *, decisions=True, policy=None):
    if policy is None:
        policy = promotion_policy(VERSION)
    cutoff = policy["primary_top_k"]
    actual = {
        int(i): value
        for i, y in outcome.get("actual", {}).items()
        if math.isfinite(value := number(y, float("nan")))
    }
    players = frame["players"]
    values = {
        name: {int(i): v for i, v in pred.items()}
        for name, pred in weekly["scores"].items()
        if pred
    }
    result = {
        "season": frame["season"],
        "origin": frame["gameweek"],
        "target": target,
        "pairs": {},
        "groups": {},
        "sensitivity": {},
        "component_errors": fixture_errors(frame, weekly, outcome.get("fixtures", {})),
        "source_coverage": source_coverage(weekly),
        "market_fixtures": sum(
            markets.MARKET in l["models"] for l in weekly["fixtures"].values()
        ),
        "fixtures": len(weekly["fixtures"]),
        "overrides": sum(
            len(l.get("overrides", {})) for l in weekly["fixtures"].values()
        ),
    }
    if not set(values[REFERENCE]) <= actual.keys():
        return result
    groups = groups_for_frame(players, frame["fixtures"], target, frame["histories"])
    cache = {}

    def xi(name, common):
        key = (name, frozenset(common))
        if key not in cache:
            choice = select_xi(players, {i: values[name][i] for i in common})
            cache[key] = (
                (sum(actual[i] for i in choice["ids"]), actual[choice["captain"]])
                if choice
                else None
            )
        return cache[key]

    for name, own in values.items():
        if name == REFERENCE:
            continue
        previous = PREVIOUS.get(name, REFERENCE)
        if name == "club-minutes":
            previous = team_goals.STAGES[frame["parameters"]["team"]["selected"]]
        for refname in dict.fromkeys((REFERENCE, previous)):
            ref = values[refname]
            common = own.keys() & ref.keys()
            a = {i: own[i] for i in common}
            b = {i: ref[i] for i in common}
            ids = top_projected(a, cutoff) | top_projected(b, cutoff)
            key = f"{name} vs {refname}"
            pair = measure_pair(own, ref, actual, ids)
            if not pair:
                continue
            result["pairs"][key] = pair
            if decisions:
                selections = [xi(m, common) for m in (name, refname)]
                if all(selections):
                    pair["xi_delta"], pair["captain_delta"] = [
                        a - b for a, b in zip(*selections)
                    ]
            if name != scoring.COMBINED or refname != REFERENCE:
                continue
            result["fallback"] = [len(ids & groups["history"]["fallback"]), len(ids)]
            for kind in ("position", "fixture"):
                for group, members in groups[kind].items():
                    result["groups"][f"{kind}:{group}"] = measure_pair(
                        own, ref, actual, ids & members
                    )
            for k in policy["sensitivity_top_k"]:
                result["sensitivity"][str(k)] = measure_pair(
                    own, ref, actual, top_projected(a, k) | top_projected(b, k)
                )
    return result


def summarize(weeks, *, live, policy=None):
    if policy is None:
        policy = promotion_policy(VERSION)
    key = f"{scoring.COMBINED} vs {REFERENCE}"
    horizon = {}
    for lead in range(1, 7):
        rows = [w for w in weeks if w["target"] - w["origin"] + 1 == lead]
        pairs = {}
        for name in sorted({k for w in rows for k in w["pairs"]}):
            ms = [w["pairs"][name] for w in rows if name in w["pairs"]]
            summary = pair_summary(
                ms,
                interval=lead == 1
                and name
                in (
                    key,
                    f"{FIXTURE_CONTROL} vs {REFERENCE}",
                    f"{UNCALIBRATED_COMBINED} vs {scoring.COMBINED}",
                ),
            )
            for k in ("xi_delta", "captain_delta"):
                values = [r[k] for r in ms if k in r]
                summary[k] = mean(values) if values else None
            pairs[name] = summary
        comp = {}
        for w in rows:
            for model, stats in w["component_errors"].items():
                acc = comp.setdefault(model, {})
                for metric, values in stats.items():
                    old = acc.setdefault(metric, [0] * 5)
                    for i, v in enumerate(values):
                        old[i] += v
        for model, stats in comp.items():
            for metric, (n, pred, act, ae, se) in stats.items():
                stats[metric] = {
                    "n": n,
                    "predicted": pred / n,
                    "actual": act / n,
                    "mae": ae / n,
                    "mse": se / n,
                    "rmse": math.sqrt(se / n),
                }
        horizon[str(lead)] = {
            "pairs": pairs,
            "components": comp,
            "source_coverage": {
                metric: sum(w["source_coverage"][metric] for w in rows)
                for metric in (rows[0]["source_coverage"] if rows else ())
            },
            "market_fixtures": sum(r["market_fixtures"] for r in rows),
            "fixtures": sum(r["fixtures"] for r in rows),
            "overrides": sum(r["overrides"] for r in rows),
        }
    primary = [w for w in weeks if w["target"] == w["origin"] and key in w["pairs"]]
    groups = {
        name: pair_summary([w["groups"].get(name) for w in primary], interval=True)
        for name in [f"position:{p}" for p in policy["calibration_positions"]]
        + [f"fixture:{b}" for b in policy["calibration_fixture_bands"]]
    }
    gates = {
        "prospective": live,
        "completed_gameweeks": len(primary)
        >= policy["minimum_completed_live_gameweeks"],
    }
    scores = horizon["1"]["pairs"].get(key, {})
    for metric in policy["primary_metrics"]:
        difference = scores.get(f"weekly_{metric}_difference", {})
        ci = difference.get("interval_95")
        gates[metric] = bool(
            ci
            and difference["mean"]
            < policy["primary_mean_weekly_difference_upper_bound_exclusive"]
            and ci[1] < policy["primary_interval_upper_bound_exclusive"]
            and scores[f"model_{metric}"] < scores[f"reference_{metric}"]
        )
    lo, hi = policy["calibration_slope_range_inclusive"]
    for group, stats in groups.items():
        slope = stats.get("calibration", {}).get("slope")
        gates[group] = (
            stats["weeks"] >= policy["minimum_gameweeks_per_position_or_fixture_group"]
            and stats["n"]
            >= policy["minimum_player_gameweeks_per_position_or_fixture_group"]
            and slope is not None
            and lo <= slope <= hi
        )
        if group.startswith("position"):
            ci = stats.get("weekly_rmse_difference", {}).get("interval_95")
            gates[group] = bool(
                gates[group]
                and ci
                and ci[1]
                <= policy["position_rmse_difference_interval_upper_bound_inclusive"]
            )
    fallback = (
        sum(w["fallback"][0] for w in primary) / sum(w["fallback"][1] for w in primary)
        if primary
        else None
    )
    gates["history_coverage"] = (
        fallback is not None
        and fallback <= policy["maximum_common_candidate_fallback_share"]
    )
    gates["xi_and_captain"] = all(
        scores.get(k) is not None
        and scores[k]
        > policy["xi_and_captain_sanity_mean_difference_minimum_exclusive"]
        for k in ("xi_delta", "captain_delta")
    )
    return {
        "live": live,
        "completed_primary_weeks": len(primary),
        "completed_primary_seasons": sorted({w["season"] for w in primary}),
        "primary_top_k": policy["primary_top_k"],
        "policy_hash": policy["sha256"],
        "verdict": (
            "eligible for rollout review"
            if all(gates.values())
            else "keep current model"
        ),
        "gates": gates,
        "outstanding": [k for k, v in gates.items() if not v],
        "policy": policy["id"],
        "fallback_share": fallback,
        "groups": groups,
        "sensitivity": {
            str(k): pair_summary([w["sensitivity"].get(str(k)) for w in primary])
            for k in policy["sensitivity_top_k"]
        },
        "horizons": horizon,
    }
