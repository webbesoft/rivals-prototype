"""A prospective four-match experiment with correlated fixture outcomes."""

import random
from collections import Counter, defaultdict

from .forecast_evaluation import select_xi
from .forecast_study.lineups import distribution
from .forecast_study.scoring import awards, poisson
from .forecast_study.team_goals import weights
from .xi_benchmark import best_projected_xi

VERSION = "four-matches-v1"
DRAWS = 256


def minute_distributions(frame):
    histories = frame.get("histories", {})
    return {
        (p["id"], starter): tuple(
            zip(
                *distribution(
                    histories.get(str(p["id"]), histories.get(p["id"], [])),
                    p["element_type"],
                    starter,
                )
            )
        )
        for p in frame["players"]
        for starter in (True, False)
    }


def draw_points(frame, target, rng, minute_draws=None):
    if minute_draws is None:
        minute_draws = minute_distributions(frame)
    players = {p["id"]: p for p in frame["players"]}
    totals = dict.fromkeys(players, 0)
    season = int(frame["season"][:4])
    fixtures = {str(f["id"]): f for f in frame["fixtures"]}
    for fid, leg in target["fixtures"].items():
        fixture = fixtures[fid]
        rows = {int(k): r for k, r in leg["models"]["combined"].items()}
        means = leg["teams"]["club-minutes"]["goals"]
        goals = [[rng.random() * 90 for _ in range(poisson(rng, mu))] for mu in means]
        bonus_scores = {}
        for side, club in enumerate((fixture["team_h"], fixture["team_a"])):
            played = [
                p
                for p, r in rows.items()
                if players[p]["team"] == club and rng.random() < r["play"]
            ]
            if not played:
                continue
            scorers = Counter()
            assists = Counter()
            windows = {}
            for p in played:
                starter = rng.random() < rows[p]["start"] / rows[p]["play"]
                minutes = rng.choices(*minute_draws[p, starter])[0]
                windows[p] = (0, minutes) if starter else (90 - minutes, 90)
            for time in goals[side]:
                on_pitch = [p for p in played if windows[p][0] <= time < windows[p][1]]
                scorers_weights = [
                    rows[p]["goals"] * 90 / rows[p]["minutes"] for p in on_pitch
                ]
                assist_weights = [
                    rows[p]["assists"] * 90 / rows[p]["minutes"] for p in on_pitch
                ]
                scorer = rng.choices(
                    [*on_pitch, None],
                    [*scorers_weights, max(0.001, means[side] - sum(scorers_weights))],
                )[0]
                scorers[scorer] += 1
                choices = [
                    w if p != scorer else 0 for p, w in zip(on_pitch, assist_weights)
                ]
                assist = rng.choices(
                    [*on_pitch, None],
                    [*choices, max(0.001, means[side] - sum(choices))],
                )[0]
                assists[assist] += 1
            for p in played:
                row, pos = rows[p], players[p]["element_type"]
                goal, sheet = weights(pos, season)
                start, end = windows[p]
                sixty = end - start >= 60
                conceded = sum(start <= time < end for time in goals[1 - side])
                clean = sixty and conceded == 0
                saves = (
                    poisson(rng, 3 * row["components"].get("saves", 0) / row["play"])
                    if pos == 1
                    else 0
                )
                dc = rng.random() < row["dc"] / row["play"]
                cards = rng.random() < -row["components"].get("cards", 0) / row["play"]
                points = (
                    1
                    + int(sixty)
                    + goal * scorers[p]
                    + 3 * assists[p]
                    + sheet * clean
                    + 2 * dc
                    + saves // 3
                    - cards
                )
                if pos <= 2:
                    points -= conceded // 2
                totals[p] += points
                bonus_scores[p] = points + rng.random() * 4
        for pid, bonus in awards(bonus_scores).items():
            totals[pid] += bonus
    return totals


def choose_for_overlap(players, outcomes, expected):
    """Use complete sampled XIs and improve legal squads against the joint hit count."""
    memberships = defaultdict(int)
    for n, ids in enumerate(outcomes):
        for pid in ids:
            memberships[pid] |= 1 << n
    pool = {p["id"]: p for p in players}

    def match_levels(ids):
        # Bit k of each level marks simulations with at least that many matches.
        levels = [0] * 4
        for pid in ids:
            mask = memberships[pid]
            for j in (3, 2, 1):
                levels[j] |= levels[j - 1] & mask
            levels[0] |= mask
        return levels

    seed = best_projected_xi(
        [dict(p, expected_points=memberships[p["id"]].bit_count()) for p in players]
    )
    seeds = [seed["ids"], select_xi(players, expected)["ids"], *outcomes[:8]]
    best = None
    for origin in seeds:
        ids = tuple(sorted(origin))
        while True:
            score = match_levels(ids)[3].bit_count(), sum(
                expected[p] for p in ids
            ) + max(expected[p] for p in ids)
            winner = ids
            for old in ids:
                others = tuple(p for p in ids if p != old)
                pos = Counter(pool[p]["element_type"] for p in others)
                clubs = Counter(pool[p]["team"] for p in others)
                # Only draws with exactly three hits among the retained ten can change sides.
                levels = match_levels(others)
                three = levels[2] & ~levels[3]
                already = levels[3].bit_count()
                base, cap = sum(expected[p] for p in others), max(
                    expected[p] for p in others
                )
                for p, r in pool.items():
                    if p in ids or clubs[r["team"]] >= 3:
                        continue
                    k = r["element_type"]
                    bounds = ((1, 1), (3, 5), (2, 5), (1, 3))
                    if not all(
                        lo <= pos[t] + (t == k) <= hi
                        for t, (lo, hi) in enumerate(bounds, 1)
                    ):
                        continue
                    value = already + (
                        three & memberships[p]
                    ).bit_count(), base + expected[p] + max(cap, expected[p])
                    if value[0] > score[0] or (
                        value[0] == score[0] and value[1] > score[1] + 1e-8
                    ):
                        winner, score = tuple(sorted((*others, p))), value
            if winner == ids:
                break
            ids = winner
        if best is None or score > best[0]:
            best = score, ids
    if best is None:
        raise ValueError("No simulated XI to evaluate")
    score, ids = best
    return dict(
        ids=list(ids),
        captain=max(ids, key=lambda p: (expected[p], -p)),
        draws=len(outcomes),
        four_match_draws=score[0],
    )


def experiment(frame, target):
    players = frame["players"]
    expected = {int(p): v for p, v in target["scores"]["fixture-difficulty"].items()}
    rng = random.Random(f"{VERSION}/{frame['season']}/{frame['gameweek']}")
    minutes = minute_distributions(frame)
    outcomes = [
        select_xi(players, draw_points(frame, target, rng, minutes))["ids"]
        for _ in range(DRAWS)
    ]
    return {**choose_for_overlap(players, outcomes, expected), "simulation_revision": 2}
