"""Season-specific DC hit probabilities and simulated within-match BPS ranks."""

import math
import random
from collections import defaultdict

from ..forecast_ridge import solve
from ..player_forecast import number
from .lineups import distribution
from .team_goals import reprice

DC = "defensive-contribution"
BONUS = "match-bonus"
COMBINED = "combined"


def dc_cell(minutes, workload):
    return min(2, int(minutes // 30)), int(workload >= 1.6)


def train(frame, players):
    cells = defaultdict(lambda: [0, 0])
    individuals = defaultdict(lambda: [0, 0])
    bps = defaultdict(list)
    coverage = {
        "keepers_with_save_location": 0,
        "keepers_with_big_chance_saves": 0,
        "keeper_appearances": 0,
    }
    for pid, history in frame["histories"].items():
        if pid not in players:
            continue
        pos = players[pid]["element_type"]
        for row in history:
            m = number(row["minutes"])
            if not m:
                continue
            if (
                pos != 1
                and row.get("defensive_contribution") not in (None, "")
                and row.get("expected_goals_conceded") not in (None, "")
            ):
                cell = dc_cell(m, 90 * number(row["expected_goals_conceded"]) / m)
                hit = number(row["defensive_contribution"]) >= (10 if pos == 2 else 12)
                for table, key in ((cells, (pos, cell)), (individuals, (pid, cell))):
                    table[key][0] += int(hit)
                    table[key][1] += 1
            if pos == 1:
                coverage["keeper_appearances"] += 1
                coverage["keepers_with_save_location"] += row.get(
                    "saves_inside_box"
                ) not in (None, "")
                coverage["keepers_with_big_chance_saves"] += row.get(
                    "big_chances_saved"
                ) not in (None, "")
            if row.get("bps") in (None, ""):
                continue
            x = [m / 90] + [
                number(row.get(k))
                for k in ("goals_scored", "assists", "clean_sheets", "saves")
            ]
            bps[pos].append((pid, x, number(row["bps"])))
    fitted = {}
    for pos, records in bps.items():
        prior = [
            10,
            (12, 12, 18, 24)[pos - 1],
            9,
            12 if pos <= 2 else 0,
            2 if pos == 1 else 0,
        ]
        n = len(prior)
        mat = [[15.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
        target = [15 * v for v in prior]
        for _, x, b in records:
            for i in range(n):
                target[i] += x[i] * b
                for j in range(n):
                    mat[i][j] += x[i] * x[j]
        coeff = solve(mat, target)
        residuals = defaultdict(list)
        errors = []
        for pid, x, b in records:
            err = b - sum(w * v for w, v in zip(coeff, x))
            residuals[pid].append(err)
            errors.append(err)
        fitted[pos] = (
            coeff,
            {pid: sum(o) / (len(o) + 8) for pid, o in residuals.items()},
            errors,
        )
    return cells, individuals, fitted, coverage


def dc_probability(frame, pid, pos, row, workload, fit):
    if pos == 1 or int(frame["season"][:4]) < 2025:
        return 0.0
    cells, individuals = fit[:2]
    if not cells:
        return row["dc"]
    prob = 0.0
    for starter, chance in ((True, row["start"]), (False, row["play"] - row["start"])):
        for m, weight in distribution(frame["histories"].get(pid, []), pos, starter):
            cell = dc_cell(m, workload)
            h, n = cells.get((pos, cell), (0, 0))
            base = (h + 4 * (0.15 if pos == 2 else 0.04)) / (n + 4)
            h, n = individuals.get((pid, cell), (0, 0))
            prob += chance * weight * (h + 7 * base) / (n + 7)
    return prob


def awards(values):
    remaining = 3
    result = {}
    for score in sorted(set(values.values()), reverse=True):
        tied = [pid for pid, v in values.items() if v == score]
        for pid in tied:
            result[pid] = remaining
        remaining -= len(tied)
        if remaining <= 0:
            break
    return result


def poisson(rng, mu):
    cutoff = math.exp(-min(15, mu))
    product = rng.random()
    n = 0
    while product > cutoff:
        n += 1
        product *= rng.random()
    return n


def match_bonus(frame, f, players, rows, means, fit):
    if not fit:
        return {pid: r["bonus"] for pid, r in rows.items()}
    rng = random.Random(f"{frame['season']}/{f['id']}/bps")
    draws = 96
    sums = dict.fromkeys(rows, 0)
    sides = [
        [pid for pid in sorted(rows) if players[pid]["team"] == club]
        for club in (f["team_h"], f["team_a"])
    ]
    save_rates = {}
    for pid in rows:
        if players[pid]["element_type"] == 1:
            history = frame["histories"].get(pid, [])
            save_rates[pid] = (sum(number(h.get("saves")) for h in history) + 15) / (
                sum(number(h["minutes"]) for h in history) / 90 + 5
            )
    assigned_share = [
        min(1, sum(rows[pid]["goals"] for pid in ids) / mu)
        for ids, mu in zip(sides, means)
    ]
    minute_draws = {
        (pid, starter): tuple(
            zip(
                *distribution(
                    frame["histories"].get(pid, []),
                    players[pid]["element_type"],
                    starter,
                )
            )
        )
        for pid in rows
        for starter in (True, False)
    }
    for _ in range(draws):
        goal_times = [
            [rng.random() * 90 for _ in range(poisson(rng, mu))] for mu in means
        ]
        scores = {}
        for side, ids in enumerate(sides):
            played = [pid for pid in ids if rng.random() < rows[pid]["play"]]
            if not played:
                continue
            scorers = defaultdict(int)
            assists = defaultdict(int)
            gw = [rows[pid]["goals"] / max(0.001, rows[pid]["play"]) for pid in played]
            aw = [
                rows[pid]["assists"] / max(0.001, rows[pid]["play"]) for pid in played
            ]
            assist_rate = min(1, sum(rows[pid]["assists"] for pid in ids) / means[side])
            for _ in goal_times[side]:
                scorer = (
                    rng.choices(played, gw)[0]
                    if sum(gw) > 0 and rng.random() < assigned_share[side]
                    else None
                )
                scorers[scorer] += 1
                weights = [w if pid != scorer else 0 for pid, w in zip(played, aw)]
                if sum(weights) > 0 and rng.random() < assist_rate:
                    assists[rng.choices(played, weights)[0]] += 1
            for pid in played:
                r = rows[pid]
                pos = players[pid]["element_type"]
                starter = rng.random() < r["start"] / r["play"]
                minutes = rng.choices(*minute_draws[pid, starter])[0]
                exposure = min(1, r["minutes"] / (90 * r["play"]))
                start = 0 if starter else 90 - minutes
                coeff, offset, errors = fit.get(pos, ([10, 15, 9, 4, 0], {}, [0]))
                cs = minutes >= 60 and not any(
                    start <= t < start + minutes for t in goal_times[1 - side]
                )
                saves = (
                    poisson(rng, save_rates.get(pid, 0) * exposure) if pos == 1 else 0
                )
                x = [exposure, scorers[pid], assists[pid], int(cs), saves]
                scores[pid] = round(
                    sum(c * v for c, v in zip(coeff, x))
                    + offset.get(pid, 0)
                    + rng.choice(errors)
                )
        for pid, b in awards(scores).items():
            sums[pid] += b
    return {pid: s / draws for pid, s in sums.items()}


def variants(frame, f, players, rows, means, fit):
    bonus = match_bonus(frame, f, players, rows, means, fit[2])
    result = {name: {} for name in (DC, BONUS, COMBINED)}
    for pid, base in rows.items():
        p = players[pid]
        dc = dc_probability(
            frame,
            pid,
            p["element_type"],
            base,
            means[int(p["team"] == f["team_h"])],
            fit,
        )
        for name, values in result.items():
            r = {**base, "components": dict(base["components"])}
            if name != BONUS:
                r["dc"] = dc
                r["components"]["defensive_contribution"] = 2 * dc
            if name != DC:
                r["bonus"] = bonus[pid]
                r["components"]["bonus"] = r["bonus"]
            reprice(r, p, frame)
            values[pid] = r
    return result
