"""Deadline-frozen, fixture-level forecasts. The v12 reference is kept intact."""

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from ..calibrated_component_forecast import (
    CalibratedComponentForecast,
    load_parameters,
    shadow_fingerprint,
)
from . import team_goals, lineups, set_pieces, scoring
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
    for path in sorted(ROOT.glob("*.py")):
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
            fid = int(row["fixture"])
            if timestamp(row["kickoff_time"]) >= at:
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
        observations=[o for o in observations if timestamp(o["observed_at"]) <= at],
        provenance=frame.get("provenance", "reconstruction"),
    )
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


def weights(position, year):
    return (10 if year >= 2024 else 6, 6, 5, 4)[position - 1], (4, 4, 1, 0)[
        position - 1
    ]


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
                    goal, cs = weights(p["element_type"], model.season_year)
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
                leg["teams"][name] = {"goals": means, "unassigned": reserve}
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
            weekscores[name] = scores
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
    ]
