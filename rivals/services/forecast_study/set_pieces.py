"""Reassign only the identifiable set-piece portion of a club's existing forecast."""

from collections import defaultdict
from datetime import datetime

from ..player_forecast import number
from .team_goals import reprice

NAME = "set-pieces"
PENALTY_XG = 0.79


def assist_factors(frame, players):
    # All rows come from the origin season, so a scoring-rule change resets the fit.
    totals = defaultdict(lambda: [25.0, 25.0])
    for pid, history in frame["histories"].items():
        if pid not in players:
            continue
        position = players[pid]["element_type"]
        for row in history:
            if row.get("expected_assists") not in (None, "") and row.get(
                "assists"
            ) not in (None, ""):
                totals[position][0] += number(row["assists"])
                totals[position][1] += number(row["expected_assists"])
    return {pos: a / b for pos, (a, b) in totals.items()}


def splits(frame, events, players):
    """Join match events to the same player's FPL xG by fixture kickoff."""
    result = {}
    for pid, matches in events.items():
        history = {
            datetime.fromisoformat(h["kickoff_time"]): h
            for h in frame["histories"].get(pid, [])
        }
        total_xg = attempts = direct_goals = corner_assists = assists = goals = 0.0
        covered = set()
        for kickoff, competition, stats in matches:
            h = history.get(datetime.fromisoformat(kickoff))
            if (
                competition != "eng.1"
                or not h
                or stats.get("penalty_attempts") is None
                or h.get("expected_goals") in (None, "")
            ):
                continue
            if not number(h["minutes"]):
                continue
            if kickoff in covered:
                continue
            covered.add(kickoff)
            total_xg += number(h["expected_goals"])
            attempts += stats["penalty_attempts"]
            goals += number(h.get("goals_scored"))
            assists += number(h.get("assists"))
            direct_goals += number(stats.get("direct_goals"))
            corner_assists += number(stats.get("deadball_assists"))
        if covered:
            result[pid] = {
                "kickoffs": covered,
                "penalty": min(1, PENALTY_XG * attempts / max(0.01, total_xg)),
                "direct": min(1, direct_goals / max(1, goals)),
                "corner": min(1, corner_assists / max(1, assists)),
            }
    return result


def taker_shares(ids, players, rows, order):
    # A lower-ranked taker has a chance only during minutes when all earlier ranks are absent.
    by_rank = defaultdict(list)
    for pid in ids:
        rank = players[pid].get(order)
        if rank is not None and number(rank) > 0:
            by_rank[int(rank)].append(pid)
    remaining = 1.0
    shares = {}
    for rank, group in sorted(by_rank.items()):
        exposure = {pid: rows[pid]["minutes"] / 90 for pid in group}
        total = sum(exposure.values())
        if not total:
            continue
        assigned = remaining * min(1, total)
        shares.update({pid: assigned * exposure[pid] / total for pid in group})
        remaining -= assigned
    return shares


def redistribute(
    ids, rows, players, components, rate, order, kind, team_portion, *others
):
    original = {pid: rows[pid][rate] for pid in ids}
    remaining = total = sum(original.values())
    if not total:
        return
    allocated = dict.fromkeys(ids, 0.0)
    kinds = []
    for taker_order, component, portion in ((order, kind, team_portion), *others):
        shares = taker_shares(ids, players, rows, taker_order)
        weight = sum(shares.values())
        if not weight or not portion:
            continue
        pot = min(remaining, min(portion, total) * weight)
        remaining -= pot
        for pid, share in shares.items():
            allocated[pid] += pot * share / weight
        kinds.append(component)
    if not kinds:
        return
    if remaining:
        base = {
            pid: value
            * max(0, 1 - sum(components.get(pid, {}).get(k, 0) for k in kinds))
            for pid, value in original.items()
        }
        subtotal = sum(base.values())
        if not subtotal:
            base, subtotal = original, total
        for pid in ids:
            allocated[pid] += remaining * base[pid] / subtotal
    for pid in ids:
        rows[pid][rate] = allocated[pid]


def apply(frame, fixture, rows, players, observed, assist, events):
    from .team_goals import weights

    changed = {
        pid: {**r, "components": dict(r["components"])} for pid, r in rows.items()
    }
    for club in (fixture["team_h"], fixture["team_a"]):
        ids = [pid for pid in rows if players[pid]["team"] == club]
        # One team opportunity is counted once across its fetched match rosters.
        matches = defaultdict(lambda: [0, 0, 0])
        for pid in ids:
            for date, competition, event in events.get(pid, []):
                if (
                    competition != "eng.1"
                    or event.get("penalty_attempts") is None
                    or date not in observed.get(pid, {}).get("kickoffs", ())
                ):
                    continue
                totals = matches[date]
                totals[0] += event["penalty_attempts"]
                totals[1] += number(event.get("direct_goals"))
                totals[2] += number(event.get("deadball_assists"))
        if matches:
            n = len(matches)
            rates = [sum(r[i] for r in matches.values()) / n for i in range(3)]
            redistribute(
                ids,
                changed,
                players,
                observed,
                "goals",
                "penalties_order",
                "penalty",
                rates[0] * PENALTY_XG,
                ("direct_freekicks_order", "direct", rates[1]),
            )
            redistribute(
                ids,
                changed,
                players,
                observed,
                "assists",
                "corners_and_indirect_freekicks_order",
                "corner",
                rates[2],
            )
        for pid in ids:
            r = changed[pid]
            p = players[pid]
            r["assists"] *= assist.get(p["element_type"], 1)
            goal, _ = weights(p["element_type"], int(frame["season"][:4]))
            r["components"].update(goals=r["goals"] * goal, assists=r["assists"] * 3)
            reprice(r, p, frame)
    return changed
