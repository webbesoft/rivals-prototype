"""Shared forecast presentation for the planner and deadline emails."""

from typing import TypedDict


class PitchRow(TypedDict):
    label: str
    position: int
    players: list[dict]


def pitch_layout(players, xi):
    starters = [p for p in players if p["id"] in xi]
    rows: list[PitchRow] = [
        {
            "label": label,
            "position": kind,
            "players": [p for p in starters if p["element_type"] == kind],
        }
        for kind, label in (
            (1, "Goalkeeper"),
            (2, "Defenders"),
            (3, "Midfielders"),
            (4, "Forwards"),
        )
    ]
    return {
        "rows": rows,
        "formation": "-".join(str(len(row["players"])) for row in rows[1:]),
        "bench": sorted(
            (p for p in players if p["id"] not in xi),
            key=lambda p: (p["element_type"] != 1, -p["fixture"]["points"], p["id"]),
        ),
    }


def saved_pitch_weeks(engine, rows, frame=None):
    gameweeks = frame["weeks"] if frame else engine.weeks
    rows = [row for row in rows if row["gameweek"] in gameweeks]
    ids = {pid for row in rows for pid in row["ids"]}
    forecasts = {
        p["id"]: p for p in engine.player_forecasts(ids & engine.players.keys())
    }
    weeks = []
    for row in rows:
        week = row["gameweek"]
        index = gameweeks.index(week)
        # A missing player in a later week must not hide the opening squad.
        if not row["ids"] or any(pid not in forecasts for pid in row["ids"]):
            break
        players = []
        for pid in row["ids"]:
            player = frame["players"].get(str(pid)) if frame else None
            if player:
                fixture = {
                    "gameweek": week,
                    "opponents": player["fixtures"][index],
                    "points": round(player["scores"][index], 1),
                }
            else:
                fixture = next(
                    (f for f in forecasts[pid]["schedule"] if f["gameweek"] == week),
                    None,
                )
                if fixture is None:
                    return weeks
            players.append(
                {
                    **forecasts[pid],
                    "is_captain": pid == row["captain"],
                    "is_vice_captain": pid == row.get("vice"),
                    "fixture": fixture,
                }
            )
        points = (
            row["gross_points"] if row["hit"] is None else row["points"] + row["hit"]
        )
        weeks.append(
            {
                **pitch_layout(players, row["xi"]),
                "gameweek": week,
                "chip_name": row["chip_name"],
                "points": round(points, 1),
                "net_points": (
                    round(row["points"], 1) if row["points"] is not None else None
                ),
                "hit": row["hit"],
            }
        )
    return weeks


def planner_pitch_weeks(report, route=None, forecasts=None):
    weeks = []
    slots = {move["in"]: move["out"] for move in route["moves"]} if route else {}
    deferred_week = route.get("deferred_week") if route else None
    for lineup in (route or report["baseline"])["lineups"]:
        points = round(lineup["points"], 1)
        benchmark = report.get("benchmarks", {}).get(lineup["gameweek"])
        comparison = None
        if benchmark and benchmark["points"] > 0:
            benchmark_points = round(benchmark["points"], 1)
            comparison = {
                "points": benchmark_points,
                "gap": round(max(0, benchmark_points - points), 1),
            }
        players: list[dict] = []
        for player in (forecasts if forecasts is not None else report["players"]):
            if deferred_week:
                missing = (
                    slots if lineup["gameweek"] < deferred_week else slots.values()
                )
                if player["id"] in missing:
                    continue
            fixture = next(
                f for f in player["schedule"] if f["gameweek"] == lineup["gameweek"]
            )
            players.append(
                {
                    **player,
                    "player_name": player["name"],
                    "incoming": player["id"] in slots,
                    "lineup_slot": slots.get(player["id"], player["id"]),
                    "fixture": fixture,
                    "is_captain": player["id"] == lineup["captain"]
                    and (lineup.get("selection") == "planned" or fixture["points"] > 0),
                    "is_vice_captain": player["id"] == lineup["vice"]
                    and (lineup.get("selection") == "planned" or fixture["points"] > 0),
                }
            )
        weeks.append(
            {
                **pitch_layout(players, lineup["xi"]),
                "gameweek": lineup["gameweek"],
                "selection": lineup.get("selection", "optimised"),
                "points": points,
                "benchmark": comparison,
            }
        )
    return weeks
