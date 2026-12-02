"""Fit and evaluate match goal means using information from previous fixtures."""

import csv
import hashlib
import math
from collections import defaultdict
from datetime import datetime, timedelta
from io import BytesIO, TextIOWrapper
from itertools import groupby
from pathlib import Path
from statistics import mean
from typing import TypedDict

from ..component_forecast import poisson_floor
from ..forecast_parameters import COMPONENT_CONFIG
from ..historical_forecast_features import rolling_strengths, fixture_proxies
from ..player_forecast import number

STAGES = {"venue": "venue", "fdr": "fixture-difficulty", "xg": "team-xg"}


def archive_matches(path, *, source_hashes=None):
    by_fixture = defaultdict(list)
    snapshot = Path(path).read_bytes()
    if source_hashes is not None:
        source_hashes.append(hashlib.sha256(snapshot).hexdigest())
    with TextIOWrapper(BytesIO(snapshot), encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            by_fixture[int(row["fixture"])].append(row)
    matches = []
    for fid, rows in by_fixture.items():
        sides = [
            [r for r in rows if r["was_home"].lower() == home]
            for home in ("true", "false")
        ]
        if not all(sides):
            continue
        first = rows[0]
        if first["team_h_score"] == "" or first["team_a_score"] == "":
            continue
        matches.append(
            dict(
                id=fid,
                kickoff_time=first["kickoff_time"],
                event=int(first["GW"]),
                team_h=sides[0][0]["team"],
                team_a=sides[1][0]["team"],
                goals=[int(first["team_h_score"]), int(first["team_a_score"])],
                own=sum(int(r["own_goals"] or 0) for r in rows),
                xg=[side_xg(side) for side in sides],
            )
        )
    return sorted(matches, key=lambda m: m["kickoff_time"])


def side_xg(rows):
    played = [r for r in rows if number(r.get("minutes")) > 0]
    if sum(number(r.get("starts")) for r in played) != 11 or any(
        r.get("expected_goals") in (None, "") for r in played
    ):
        return None
    return sum(number(r["expected_goals"]) for r in played)


class Strengths:
    def __init__(self):
        self.matches = defaultdict(list)

    def rates(self, team):
        past = self.matches[team][-12:]
        return [(6 + sum(row[i] for row in past)) / (6 + len(past)) for i in (0, 1)]

    def observe(self, m):
        if None in m["xg"]:
            return
        home, away = m["team_h"], m["team_a"]
        a, d = self.rates(home)
        b, e = self.rates(away)
        x, y = m["xg"]
        self.matches[home].append((x / (1.5 * e), y / (1.2 * b)))
        self.matches[away].append((y / (1.2 * d), x / (1.5 * a)))

    def features(self, f):
        h, a = self.rates(f["team_h"]), self.rates(f["team_a"])
        usable = bool(self.matches[f["team_h"]] and self.matches[f["team_a"]])
        features = []
        for side, ratio in (("h", h[0] * a[1]), ("a", a[0] * h[1])):
            difficulty = number(f.get(f"team_{side}_difficulty"))
            features.append(
                (
                    3 - difficulty if difficulty in (1, 2, 3, 4, 5) else 0,
                    math.log(max(0.15, ratio)),
                    usable,
                )
            )
        return features


def live_strengths(frame):
    lookup = {f["id"]: f for f in frame["fixtures"]}
    sides = defaultdict(lambda: [[], []])
    for rows in frame["histories"].values():
        for r in rows:
            sides[int(r["fixture"])][
                0 if str(r.get("was_home")).lower() == "true" else 1
            ].append(r)
    strengths = Strengths()
    for fid, groups in sorted(
        sides.items(),
        key=lambda pair: next(
            (r["kickoff_time"] for side in pair[1] for r in side), ""
        ),
    ):
        f = lookup.get(fid, {})
        if not (f.get("team_h") and f.get("team_a")):
            clubs = [
                (
                    {f[key]}
                    if f.get(key)
                    else {r["team"] for r in groups[i] if r.get("team")}
                    or {
                        r["opponent_team"]
                        for r in groups[1 - i]
                        if r.get("opponent_team")
                    }
                )
                for i, key in enumerate(("team_h", "team_a"))
            ]
            if any(len(ids) != 1 for ids in clubs):
                continue
            f = {"team_h": clubs[0].pop(), "team_a": clubs[1].pop()}
        strengths.observe(dict(f, xg=[side_xg(side) for side in groups]))
    return strengths


def intensity(params, method, venue, features):
    if method == "xg" and not features[2]:
        method = "fdr"
    adjustment = {"venue": 0, "fdr": features[0], "xg": features[1]}[method]
    return max(
        0.1,
        min(
            5.5, params["base"][venue] * math.exp(params["slope"][method] * adjustment)
        ),
    )


def sample(matches):
    """Use a fixed origin for every fixture of a gameweek, including delayed fixtures."""
    samples = []
    for gw, group in groupby(
        sorted(matches, key=lambda m: m["event"]), key=lambda m: m["event"]
    ):
        current = list(group)
        cutoff = min(
            datetime.fromisoformat(m["kickoff_time"]) for m in current
        ) - timedelta(minutes=90)
        prior = [
            m
            for m in matches
            if m["event"] < gw
            and datetime.fromisoformat(m["kickoff_time"]) + timedelta(hours=3) < cutoff
        ]
        strengths = Strengths()
        evidence = []
        for m in prior:
            strengths.observe(m)
            for home, team in ((True, m["team_h"]), (False, m["team_a"])):
                evidence.append(
                    dict(
                        team=team,
                        fixture=m["id"],
                        kickoff_time=m["kickoff_time"],
                        was_home=home,
                        team_h_score=m["goals"][0],
                        team_a_score=m["goals"][1],
                    )
                )
        ratings = rolling_strengths(
            evidence, {m[k] for m in matches for k in ("team_h", "team_a")}
        )
        for m in current:
            f = fixture_proxies([dict(m)], ratings)[0]
            for venue, features in enumerate(strengths.features(f)):
                samples.append((venue, features, m["goals"][venue]))
    return samples


def deviance(observed, mu):
    return (
        2 * (mu - observed + observed * math.log(observed / mu)) if observed else 2 * mu
    )


def score(rows, params, method):
    return mean(deviance(y, intensity(params, method, v, f)) for v, f, y in rows)


def fit(rows):
    slopes: dict[str, float] = {"venue": 0}
    p = {
        "base": [mean(y for v, _, y in rows if v == idx) for idx in (0, 1)],
        "slope": slopes,
    }
    for method, grid in (
        ("fdr", (0.05, 0.1, 0.15, 0.2, 0.3)),
        ("xg", (0, 0.25, 0.5, 0.75, 1)),
    ):
        slopes[method] = min(
            grid,
            key=lambda s: score(rows, {**p, "slope": {**slopes, method: s}}, method),
        )
    return p


def fit_team_goals(train, selection, diagnostics):
    source_hashes = []
    earlier = archive_matches(train, source_hashes=source_hashes)
    validation = archive_matches(selection, source_hashes=source_hashes)

    def verify_season(matches, year):
        if not matches or any(
            not (f"{year}-07" <= m["kickoff_time"][:7] <= f"{year+1}-06")
            for m in matches
        ):
            raise ValueError(
                f"CSV does not contain only {year}/{year+1} league fixtures"
            )

    verify_season(earlier, 2022)
    verify_season(validation, 2023)
    a, b = sample(earlier), sample(validation)
    first = fit(a)
    scores = {m: score(b, first, m) for m in STAGES}
    final = fit(a + b)
    final.update(
        selected=min(scores, key=scores.__getitem__),
        selection_deviance=scores,
        own_share=sum(m["own"] for m in earlier + validation)
        / sum(sum(m["goals"]) for m in earlier + validation),
        diagnostic_deviance={},
    )
    for season, path in diagnostics.items():
        matches = archive_matches(path)
        verify_season(matches, int(season))
        rows = sample(matches)
        final["diagnostic_deviance"][season] = {
            m: score(rows, final, m) for m in STAGES
        }
    final["training_seasons"] = ["2022-23", "2023-24"]
    final["source_sha256"] = source_hashes
    return final


def reprice(row, player, frame):
    coeff = frame["parameters"]["v12"]["calibration"].get(
        str(player["element_type"]), {"slope": 1, "offset": 0}
    )
    comp = row["components"]
    raw = sum(v for k, v in comp.items() if k != "calibration")
    row["points"] = max(0, coeff["slope"] * raw + coeff["offset"] * row["play"])
    comp["calibration"] = row["points"] - raw


def weights(position, year):
    return (10 if year >= 2024 else 6, 6, 5, 4)[position - 1], (4, 4, 1, 0)[
        position - 1
    ]


def clean_sheet(row, history, opponent_mean):
    if not row["sixty"]:
        return 0.0
    eligible = [
        (min(90, minutes), COMPONENT_CONFIG["recency_weight"] ** i)
        for i, match in enumerate(reversed(history[-6:]))
        if (minutes := number(match["minutes"])) >= 60
    ]
    if not eligible:
        minutes = min(90, max(60, row["minutes"] / row["play"]))
        eligible = [(minutes, 1)]
    return (
        row["sixty"]
        * sum(
            weight * math.exp(-opponent_mean * minutes / 90)
            for minutes, weight in eligible
        )
        / sum(weight for _, weight in eligible)
    )


class PlayerLeg(TypedDict):
    points: float
    start: float
    play: float
    sixty: float
    minutes: float
    goals: float
    assists: float
    clean_sheet: float
    bonus: float
    dc: float
    components: dict[str, float]


def allocate(frame, fixture, rows: dict[str, PlayerLeg], players, means):

    result: dict[str, PlayerLeg] = {
        pid: {**r, "components": dict(r["components"])} for pid, r in rows.items()
    }
    reserve = []
    for i, club in enumerate((fixture["team_h"], fixture["team_a"])):
        ids = [pid for pid in result if players[pid]["team"] == club]
        mins = sum(result[pid]["minutes"] for pid in ids)
        unlisted = max(0, 1 - min(990, mins) / 990)
        assigned = (
            means[i] * (1 - frame["parameters"]["team"]["own_share"]) * (1 - unlisted)
        )
        total = sum(result[pid]["goals"] for pid in ids)
        reserve.append(means[i] - (assigned if total else 0))
        for pid in ids:
            r = result[pid]
            goal, cs = weights(players[pid]["element_type"], int(frame["season"][:4]))
            r["goals"] = assigned * r["goals"] / total if total else 0
            r["clean_sheet"] = clean_sheet(
                r, frame["histories"].get(pid, []), means[1 - i]
            )
            r["components"].update(
                goals=goal * r["goals"], clean_sheet=cs * r["clean_sheet"]
            )
            if players[pid]["element_type"] in (1, 2) and r["play"]:
                r["components"]["conceded"] = -r["play"] * poisson_floor(
                    means[1 - i] * r["minutes"] / (90 * r["play"]), 2
                )
            reprice(r, players[pid], frame)
    return result, reserve
