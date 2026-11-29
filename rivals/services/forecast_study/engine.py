"""Deadline-frozen, fixture-level forecasts. The v12 reference is kept intact."""

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from ..calibrated_component_forecast import (
    CalibratedComponentForecast,
    load_parameters,
    shadow_fingerprint,
)
from . import team_goals, lineups, set_pieces, scoring, markets
from ..historical_forecast_features import usable_history
from ..player_forecast import PlayerForecast, number

VERSION = "forecast-study-v1"
REFERENCE = CalibratedComponentForecast.version
ROOT = Path(__file__).parent
LABEL_FIELDS = (
    "starts",
    "minutes",
    "goals_scored",
    "assists",
    "saves",
    "clean_sheets",
    "bonus",
    "defensive_contribution",
    "total_points",
)


def timestamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Study timestamps require a timezone")
    return dt


def fingerprint(parameters):
    digest = hashlib.sha256(shadow_fingerprint(parameters["v12"]).encode())
    dependencies = [
        "forecast_evaluation.py",
        "forecast_diagnostics.py",
        "forecast_ridge.py",
        "xi_benchmark.py",
    ]
    for path in [
        *sorted(ROOT.glob("*.py")),
        *(ROOT.parent / name for name in dependencies),
    ]:
        digest.update(path.read_bytes())
    digest.update(json.dumps(parameters, sort_keys=True, allow_nan=False).encode())
    return digest.hexdigest()


def parameters():
    return {
        "v12": load_parameters(),
        "team": json.loads(
            (ROOT.parents[2] / "docs/forecast-study-team.json").read_text()
        ),
    }


def freeze(frame, observations=()):
    at = timestamp(frame["captured_at"])
    if at >= timestamp(frame["deadline"]):
        raise ValueError("Capture must precede its origin deadline")
    fixtures = {f["id"]: f for f in frame["fixtures"] if f.get("id") is not None}
    history = {}
    for pid, rows in frame.get("histories", {}).items():
        completed = {}
        for row in usable_history(rows):
            try:
                fid = int(row["fixture"])
                kickoff = timestamp(row["kickoff_time"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if kickoff >= at or (
                fid not in fixtures and kickoff + timedelta(hours=3) >= at
            ):
                continue
            if fid in fixtures and not fixtures[fid].get("finished"):
                continue
            completed[fid] = row
        history[str(pid)] = sorted(
            completed.values(), key=lambda r: timestamp(r["kickoff_time"])
        )
    result = {
        key: frame[key]
        for key in (
            "season",
            "gameweek",
            "scoring_gameweek",
            "captured_at",
            "deadline",
            "players",
            "fixtures",
        )
    }
    result.update(
        teams=frame.get("teams", []),
        histories=history,
        parameters=parameters(),
        changed_takers=frame.get("changed_takers", []),
        observations=[o for o in observations if timestamp(o["observed_at"]) <= at],
        provenance=frame.get("provenance", "reconstruction"),
    )
    if "reference_forecasts" in frame:
        result["reference_forecasts"] = frame["reference_forecasts"]
    result["coverage"] = {
        str(team): {
            "listed": len(ids),
            "with_history": sum(bool(history.get(str(pid))) for pid in ids),
        }
        for team, ids in by_club(frame["players"]).items()
    }
    return result


def by_club(players):
    clubs = defaultdict(list)
    for p in players:
        clubs[p["team"]].append(p["id"])
    return clubs


class FixtureReference(CalibratedComponentForecast):
    """Evaluate one leg while preserving the original weekly rotation factor."""

    def minutes(self, pid, offset=0, double=False):
        return super().minutes(
            pid, offset, self.double_clubs.get(self.players[pid]["team"], False)
        )


def predict(frame):
    origin = frame["gameweek"]
    players = frame["players"]
    clubs = by_club(players)
    player_map = {str(p["id"]): p for p in players}
    strengths = team_goals.live_strengths(frame)
    events = lineups.player_events(frame)
    fit = scoring.train(frame, player_map)
    previous = defaultdict(list)
    news_previous = defaultdict(list)
    observed = set_pieces.splits(frame, events, player_map)
    assist = set_pieces.assist_factors(frame, player_map)
    model = FixtureReference(
        players,
        frame["fixtures"],
        frame["scoring_gameweek"],
        teams=frame["teams"],
        histories=frame["histories"],
        season=frame["season"],
        parameters=frame["parameters"]["v12"],
    )
    heuristic = PlayerForecast(players, frame["fixtures"], frame["scoring_gameweek"])
    result = {}
    for week in range(origin, min(39, origin + 6)):
        fixtures = [
            f
            for f in frame["fixtures"]
            if f.get("event") == week
            and not f.get("finished")
            and f.get("id") is not None
        ]
        counts = Counter(t for f in fixtures for t in (f["team_h"], f["team_a"]))
        model.double_clubs = {t: n > 1 for t, n in counts.items()}
        legs = {}
        for f in sorted(fixtures, key=lambda v: (v.get("kickoff_time") or "", v["id"])):
            rows = {}
            for home, club in ((True, f["team_h"]), (False, f["team_a"])):
                model.fixtures[club, week] = [(f, home)]
                for pid in clubs[club]:
                    p = model.players[pid]
                    details = model.components(pid, week)
                    m, c = details["minutes"], details["components"]
                    goal, cs = team_goals.weights(p["element_type"], model.season_year)
                    rows[str(pid)] = dict(
                        points=details["points"],
                        start=m["start"],
                        play=m["play"],
                        sixty=m["sixty"],
                        minutes=m["expected"],
                        goals=c["goals"] / goal,
                        assists=c["assists"] / 3,
                        clean_sheet=c["clean_sheet"] / cs if cs else 0,
                        bonus=c["bonus"],
                        dc=c["defensive_contribution"] / 2,
                        components=c,
                    )
            legs[str(f["id"])] = {"fixture": f["id"], "models": {REFERENCE: rows}}
            leg = legs[str(f["id"])]
            leg["teams"] = {}
            features = strengths.features(f)
            for method, name in team_goals.STAGES.items():
                means = [
                    team_goals.intensity(frame["parameters"]["team"], method, i, side)
                    for i, side in enumerate(features)
                ]
                changed, reserve = team_goals.allocate(
                    frame, f, rows, player_map, means
                )
                leg["models"][name] = changed
                leg["teams"][name] = {
                    "goals": means,
                    "unassigned": reserve,
                    "source": (
                        "fdr-fallback"
                        if method == "xg" and not features[0][2]
                        else method
                    ),
                }
            selected = team_goals.STAGES[frame["parameters"]["team"]["selected"]]
            means = leg["teams"][selected]["goals"]
            lineup, env = lineups.adjust(
                frame, f, rows, player_map, means, events, previous
            )
            leg["models"][lineups.NAME] = lineup
            leg["teams"][lineups.NAME] = env
            leg["models"][set_pieces.NAME] = set_pieces.apply(
                frame, f, lineup, player_map, observed, assist, events
            )
            leg["models"].update(
                scoring.variants(
                    frame, f, player_map, leg["models"][set_pieces.NAME], means, fit
                )
            )
            leg["bps_coverage"] = fit[3]
            market, overrides = markets.latest_inputs(frame, f)
            leg["overrides"] = overrides
            groups = defaultdict(list)
            for pid, r in lineup.items():
                p = player_map[pid]
                if model.double_clubs[p["team"]]:
                    groups[pid].append("double")
                if r["start"] - rows[pid]["start"] >= 0.2:
                    groups[pid].append("replacement")
                if p.get("news") and (
                    p.get("status") == "d"
                    or "return" in p["news"].lower()
                    or "expected back" in p["news"].lower()
                ):
                    groups[pid].append("return")
                if (
                    p.get("penalties_order")
                    or p.get("direct_freekicks_order")
                    or p.get("corners_and_indirect_freekicks_order")
                ):
                    groups[pid].append("ranked_taker")
                    if any(
                        other.get("penalties_order") == 1 and lineup[q]["play"] < 0.5
                        for q, other in ((q, player_map[q]) for q in rows)
                        if other["team"] == p["team"]
                    ):
                        groups[pid].append("taker_absence")
                if pid in frame.get("changed_takers", []):
                    groups[pid].append("taker_change")
                if pid in overrides:
                    groups[pid].append("news_override")
            leg["groups"] = dict(groups)
            if market:
                base, market_env = lineups.adjust(
                    frame, f, rows, player_map, market, events, previous
                )
                roles = set_pieces.apply(
                    frame, f, base, player_map, observed, assist, events
                )
                leg["models"][markets.MARKET] = scoring.variants(
                    frame, f, player_map, roles, market, fit
                )[scoring.COMBINED]
                leg["teams"][markets.MARKET] = market_env
            if overrides or any(pid in news_previous for pid in rows):
                pending = {
                    pid: news_previous.get(pid, previous.get(pid, [])) for pid in rows
                }
                revised, _ = lineups.adjust(
                    frame, f, rows, player_map, means, events, pending, overrides
                )
                roles = set_pieces.apply(
                    frame, f, revised, player_map, observed, assist, events
                )
                leg["models"][markets.NEWS] = scoring.variants(
                    frame, f, player_map, roles, means, fit
                )[scoring.COMBINED]
                if f.get("kickoff_time"):
                    for pid, r in revised.items():
                        news_previous[pid] = [
                            *pending[pid],
                            (f["kickoff_time"], r["minutes"]),
                        ]
            else:
                leg["models"][markets.NEWS] = leg["models"][scoring.COMBINED]
            if f.get("kickoff_time"):
                for pid, r in lineup.items():
                    previous[pid].append((f["kickoff_time"], r["minutes"]))
        weekscores = {
            heuristic.version: {
                str(p["id"]): heuristic.points(p["id"], week) for p in players
            }
        }
        if week == origin:
            weekscores["ep_next"] = {
                str(p["id"]): number(p["ep_next"])
                for p in players
                if p.get("ep_next") not in ("", None)
            }
        for name in model_names():
            scores = dict.fromkeys((str(p["id"]) for p in players), 0.0)
            for leg in legs.values():
                for pid, row in leg["models"].get(name, {}).items():
                    scores[pid] += row["points"]
            if name == markets.MARKET:
                incomplete = {
                    str(p["id"])
                    for f in fixtures
                    if name not in legs[str(f["id"])]["models"]
                    for p in players
                    if p["team"] in (f["team_h"], f["team_a"])
                }
                scores = {
                    pid: v
                    for pid, v in scores.items()
                    if pid not in incomplete and counts[player_map[pid]["team"]]
                }
            weekscores[name] = scores
        for club, count in counts.items():
            if count > 1:
                model.fixtures[club, week] = heuristic.fixtures[club, week]
                for pid in clubs[club]:
                    weekscores[REFERENCE][str(pid)] = model.points(pid, week)
        if str(week) in frame.get("reference_forecasts", {}):
            weekscores[REFERENCE] = frame["reference_forecasts"][str(week)]
        result[str(week)] = {"fixtures": legs, "scores": weekscores}
    return result


def model_names():
    return [
        REFERENCE,
        *team_goals.STAGES.values(),
        lineups.NAME,
        set_pieces.NAME,
        scoring.DC,
        scoring.BONUS,
        scoring.COMBINED,
        markets.MARKET,
        markets.NEWS,
    ]
