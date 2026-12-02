"""Allocate starting places with availability caps, then model minutes given the role."""

import math
import re
from collections import defaultdict
from datetime import datetime

from ..component_forecast import ComponentForecast, poisson_floor
from ..player_forecast import number
from .sources import club_key, normal
from .team_goals import PlayerLeg, allocate, reprice

NAME = "club-minutes"


def player_events(frame):
    team_names = {t["id"]: club_key(t.get("name", "")) for t in frame["teams"]}
    names = defaultdict(set)
    for p in frame["players"]:
        for name in (
            p.get("web_name"),
            p.get("known_name"),
            " ".join(filter(None, (p.get("first_name"), p.get("second_name")))),
        ):
            if name:
                names[team_names.get(p["team"]), normal(name)].add(str(p["id"]))
    events = defaultdict(list)
    for o in frame["observations"]:
        if o["kind"] != "match":
            continue
        for player in o["players"]:
            ids = names.get((club_key(player["team"]), normal(player["name"])), set())
            if len(ids) == 1:
                events[next(iter(ids))].append(
                    (o["kickoff_time"], o["competition"], player)
                )
    return events


def availability(p, fixture, frame, *, use_return_date=True):
    cap = (
        min(1, max(0, number(p.get("chance_of_playing_next_round"), 100) / 100))
        if p.get("status", "a") in ("a", "d")
        else 0.0
    )
    if p.get("availability_source") == "recent-match-proxy":
        # Archive proxies describe previous usage; role evidence already includes that usage.
        return 1.0
    return max(cap, 0.75) if use_return_date and return_due(p, fixture, frame) else cap


def return_due(p, fixture, frame):
    """The target kickoff falls on or after a dated return known at capture."""
    match = re.search(r"expected back (\d{1,2} [a-z]{3})", p.get("news") or "", re.I)
    if not match or not fixture.get("kickoff_time"):
        return False
    capture = datetime.fromisoformat(frame["captured_at"]).date()
    try:
        date = datetime.strptime(f"{capture.year} {match[1]}", "%Y %d %b").date()
        if (date - capture).days < -180:
            date = date.replace(year=date.year + 1)
    except ValueError:
        return False
    return capture <= date <= datetime.fromisoformat(fixture["kickoff_time"]).date()


def allocate_slots(scores, caps, slots):
    """Tilt starting odds until their sum equals the number of fillable places."""
    target = min(slots, sum(caps.values()))
    if target == sum(caps.values()):
        return caps.copy(), slots - target

    def probability(pid, tilt):
        odds = scores[pid] * tilt
        return caps[pid] * odds / (1 + odds)

    low, high = -30.0, 30.0
    for _ in range(55):
        mid = (low + high) / 2
        if sum(probability(pid, math.exp(mid)) for pid in caps) < target:
            low = mid
        else:
            high = mid
    return {
        pid: probability(pid, math.exp((low + high) / 2)) for pid in caps
    }, slots - target


def distribution(history, position, starter):
    """Smoothed empirical minute distribution conditional on a start or cameo."""
    typical = (
        (90 if position == 1 else 80) if starter else (15 if position == 1 else 20)
    )
    observations = [
        (number(r["minutes"]), 0.75**i)
        for i, r in enumerate(reversed(history[-6:]))
        if number(r["minutes"]) > 0
        and bool(number(r.get("starts"), number(r["minutes"]) >= 60)) == starter
    ]
    observations.append((typical, 1.0))
    total = sum(w for _, w in observations)
    return [(min(90, m), w / total) for m, w in observations]


def rest_load(pid, f, history, events, prior_legs):
    if not f.get("kickoff_time"):
        return 0.0
    kickoff = datetime.fromisoformat(f["kickoff_time"])
    played = [(r["kickoff_time"], number(r["minutes"])) for r in history[-6:]]
    played.extend(
        (date, p["minutes"])
        for date, comp, p in events
        if comp != "eng.1" and p["minutes"] is not None
    )
    played.extend(prior_legs.get(pid, []))
    return max(
        (
            m / 90 * (1 - days / 5)
            for date, m in played
            if 0
            < (days := (kickoff - datetime.fromisoformat(date)).total_seconds() / 86400)
            < 5
        ),
        default=0,
    )


def adjust(
    frame,
    f,
    rows: dict[str, PlayerLeg],
    players,
    means,
    events,
    previous,
    overrides=None,
    *,
    use_return_date=True,
):
    from .team_goals import weights

    changed: dict[str, PlayerLeg] = {}
    reserves = {}
    for i, club in enumerate((f["team_h"], f["team_a"])):
        ids = [pid for pid in rows if players[pid]["team"] == club]
        caps, scores = {}, {}
        for pid in ids:
            p = players[pid]
            cap = availability(p, f, frame, use_return_date=use_return_date)
            if overrides and pid in overrides:
                cap = overrides[pid]
            history = frame["histories"].get(pid, [])
            history_starts = sum(
                number(r.get("starts"), number(r["minutes"]) >= 60)
                for r in history[-6:]
            )
            season_starts = number(
                p.get("starts"), number(p.get("minutes")) / 85
            ) / max(1, frame["scoring_gameweek"])
            prob = min(
                0.99,
                max(
                    0.01,
                    (history_starts + 2 * min(1, season_starts) + 0.05)
                    / (len(history[-6:]) + 2.1),
                ),
            )
            caps[pid] = cap
            scores[pid] = (
                prob
                / (1 - prob)
                * math.exp(
                    -1.6 * rest_load(pid, f, history, events.get(pid, []), previous)
                )
            )
        starts = {}
        reserves[str(club)] = {}
        for keeper, slots in ((True, 1), (False, 10)):
            group = {
                pid: caps[pid]
                for pid in ids
                if (players[pid]["element_type"] == 1) == keeper
            }
            portion, missing = allocate_slots(scores, group, slots)
            starts.update(portion)
            reserves[str(club)]["keeper" if keeper else "outfield"] = missing
        for pid in ids:
            old = rows[pid]
            p = players[pid]
            pos = p["element_type"]
            hist = frame["histories"].get(pid, [])
            bench = [
                r
                for r in hist[-6:]
                if not number(r.get("starts"), number(r["minutes"]) >= 60)
            ]
            cameo_rate = (
                sum(number(r.get("minutes")) > 0 for r in bench)
                + (0.01 if pos == 1 else 0.25) * 3
            ) / (len(bench) + 3)
            start = starts[pid]
            cameo = (caps[pid] - start) * cameo_rate
            dist = [
                (m, prob * w)
                for flag, prob in ((True, start), (False, cameo))
                for m, w in distribution(hist, pos, flag)
            ]
            minutes = sum(m * w for m, w in dist)
            sixty = sum(w for m, w in dist if m >= 60)
            cs = sum(w * math.exp(-means[1 - i] * m / 90) for m, w in dist if m >= 60)
            goal, cs_points = weights(pos, int(frame["season"][:4]))
            scale = minutes / old["minutes"] if old["minutes"] else 0
            g = (
                old["goals"] * scale
                if old["minutes"]
                else ComponentForecast.priors[pos][0] * minutes / 90
            )
            a = (
                old["assists"] * scale
                if old["minutes"]
                else ComponentForecast.priors[pos][1] * minutes / 90
            )
            comp = {k: v * scale for k, v in old["components"].items()}
            comp.update(
                appearance=start + cameo + sixty,
                goals=g * goal,
                assists=a * 3,
                clean_sheet=cs * cs_points,
            )
            changed[pid] = {
                **old,
                "start": start,
                "play": start + cameo,
                "sixty": sixty,
                "minutes": minutes,
                "goals": g,
                "assists": a,
                "components": comp,
                "clean_sheet": cs,
                "bonus": comp["bonus"],
                "dc": comp["defensive_contribution"] / 2,
            }
            if pos in (1, 2):
                comp["conceded"] = -sum(
                    w * poisson_floor(means[1 - i] * m / 90, 2) for m, w in dist
                )
    assigned, goal_reserve = allocate(frame, f, changed, players, means)
    for pid, r in assigned.items():
        r["clean_sheet"] = changed[pid]["clean_sheet"]
        for key in ("clean_sheet", "conceded"):
            r["components"][key] = changed[pid]["components"][key]
        reprice(r, players[pid], frame)
    return assigned, {
        "goals": means,
        "unassigned": goal_reserve,
        "unlisted_starts": reserves,
    }
