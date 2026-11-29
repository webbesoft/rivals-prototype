"""Free, optional worker-only sources. Observations are timestamped after retrieval."""

import csv
import io
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from django.db import transaction
from django.utils import timezone

from rivals.models import ForecastObservation

ODDS_URL = "https://www.football-data.co.uk/fixtures.csv"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer"
COMPETITIONS = (
    "eng.1",
    "eng.fa",
    "eng.league_cup",
    "uefa.champions",
    "uefa.europa",
    "uefa.europa.conf",
)


def normal(name):
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", name or "").casefold()
        if c.isalnum() and c.isascii()
    )


ALIASES = {
    "mancity": "manchestercity",
    "manutd": "manchesterunited",
    "manunited": "manchesterunited",
    "nottmforest": "nottinghamforest",
    "nottforest": "nottinghamforest",
    "spurs": "tottenhamhotspur",
    "tottenham": "tottenhamhotspur",
    "newcastle": "newcastleunited",
    "brighton": "brightonhovealbion",
    "afcbournemouth": "bournemouth",
    "leeds": "leedsunited",
    "wolves": "wolverhamptonwanderers",
    "westham": "westhamunited",
    "ipswich": "ipswichtown",
    "coventry": "coventrycity",
    "hull": "hullcity",
    "leicester": "leicestercity",
    "leicesterfc": "leicestercity",
}


def club_key(name):
    key = normal(name)
    return ALIASES.get(key, key)


def odds_rows(content, teams, fixtures):
    sides = {club_key(t["name"]): t["id"] for t in teams}
    schedule = {
        (
            f["team_h"],
            f["team_a"],
            datetime.fromisoformat(f["kickoff_time"].replace("Z", "+00:00"))
            .astimezone(ZoneInfo("Europe/London"))
            .date(),
        ): f
        for f in fixtures
        if f.get("kickoff_time") and not f.get("finished")
    }
    for row in csv.DictReader(io.StringIO(content.lstrip("\ufeff"))):
        if row.get("Div") != "E0":
            continue
        try:
            day = datetime.strptime(row["Date"], "%d/%m/%Y").date()
            fixture = schedule[
                sides[club_key(row["HomeTeam"])], sides[club_key(row["AwayTeam"])], day
            ]
            prices = [
                float(row["B365" + col]) for col in ("H", "D", "A", ">2.5", "<2.5")
            ]
            if all(1 < p < 1000 for p in prices):
                yield {
                    "fixture": fixture["id"],
                    "kickoff_time": fixture["kickoff_time"],
                    "prices": prices,
                    "source": ODDS_URL,
                }
        except (ValueError, KeyError, TypeError):
            continue


def event_rows(summary):
    comp = summary["header"]["competitions"][0]
    if not comp["status"]["type"]["completed"]:
        return []
    events = summary.get("keyEvents", [])
    end = (
        120 if any(e.get("period", {}).get("number") in (3, 4) for e in events) else 90
    )
    rows = []
    for squad in summary.get("rosters", []):
        for p in squad["roster"]:
            pid = p["athlete"]["id"]
            start = 0 if p.get("starter") else None
            stop = end
            penalties = direct_goals = deadball_assists = 0
            for e in events:
                actors = [
                    a.get("athlete", {}).get("id") for a in e.get("participants", [])
                ]
                if pid not in actors or e.get("period", {}).get("number", 0) > 4:
                    continue
                minute = min(
                    end,
                    int(
                        e.get("clock", {})
                        .get("displayValue", "0")
                        .split("+")[0]
                        .strip("'′")
                        or 0
                    ),
                )
                typ = e.get("type", {}).get("text", "").lower()
                description = e.get("text", "").lower()
                if e.get("scoringPlay"):
                    if (
                        actors[0] == pid
                        and "free kick" in description
                        and "assisted by" not in description
                    ):
                        direct_goals += 1
                    if (
                        len(actors) > 1
                        and actors[1] == pid
                        and any(
                            k in description
                            for k in ("corner", "set piece", "free kick")
                        )
                    ):
                        deadball_assists += 1
                if typ == "substitution" and len(actors) >= 2:
                    if actors[0] == pid:
                        start = minute
                    if actors[1] == pid:
                        stop = minute
                if "red card" in typ:
                    stop = minute
                if (
                    typ.startswith("penalty")
                    and ("scored" in typ or "missed" in typ or "saved" in typ)
                    and actors[0] == pid
                ):
                    penalties += 1
            minutes = (
                max(0, stop - start)
                if start is not None
                else (None if p.get("subbedIn") else 0)
            )
            rows.append(
                {
                    "name": p["athlete"].get("displayName", ""),
                    "team": squad["team"]["displayName"],
                    "minutes": minutes,
                    "direct_goals": direct_goals,
                    "deadball_assists": deadball_assists,
                    "penalty_attempts": penalties if events else None,
                }
            )
    return rows


def store(season, kind, identity, data, guard, *, observed_at=None):
    with transaction.atomic():
        if guard:
            guard()
        ForecastObservation.objects.get_or_create(
            season=season,
            kind=kind,
            identity=identity,
            defaults={"data": data, "observed_at": observed_at or timezone.now()},
        )


def collect(season, teams, fixtures, guard=None):
    now = timezone.now()
    stats = {"market": 0, "matches": 0, "unavailable": []}
    try:
        result = requests.get(ODDS_URL, timeout=5)
        result.raise_for_status()
        sampled_at = timezone.now()
        for quote in odds_rows(result.content.decode("utf-8-sig"), teams, fixtures):
            if (
                datetime.fromisoformat(quote["kickoff_time"].replace("Z", "+00:00"))
                <= sampled_at
            ):
                continue
            identity = f'{quote["fixture"]}/{sampled_at.isoformat()}'
            store(season, "market", identity, quote, guard, observed_at=sampled_at)
            stats["market"] += 1
    except (requests.RequestException, UnicodeError, ValueError):
        stats["unavailable"].append("market")
    clubs = {club_key(t["name"]) for t in teams}
    # ESPN soccer scoreboards accept a single date. Scan completed days newest first.
    days = [(now - timedelta(days=n)).strftime("%Y%m%d") for n in range(1, 11)]
    scanned = set(
        ForecastObservation.objects.filter(
            season=season, kind="source-day", observed_at__gte=now - timedelta(days=12)
        ).values_list("identity", flat=True)
    )
    retries = dict(
        ForecastObservation.objects.filter(
            season=season, kind="source-retry"
        ).values_list("identity", "observed_at")
    )
    for league in COMPETITIONS:
        retry_days = [
            key.split("/", 1)[1] for key in retries if key.startswith(league + "/")
        ]
        pending = [
            d
            for d in dict.fromkeys(days + retry_days)
            if f"{league}/{d}" not in scanned
        ]
        # Prefer an untried day, then the least recently failed day.
        day = min(
            pending,
            key=lambda d: (f"{league}/{d}" in retries, retries.get(f"{league}/{d}")),
            default=now.strftime("%Y%m%d"),
        )
        day_id = f"{league}/{day}"
        failed = False
        try:
            response = requests.get(
                f"{ESPN}/{league}/scoreboard",
                params={"dates": day},
                timeout=5,
            )
            response.raise_for_status()
            remaining = 2
            for event in sorted(
                response.json()["events"], key=lambda e: e["date"], reverse=True
            ):
                comp = event["competitions"][0]
                if not comp["status"]["type"]["completed"] or not any(
                    club_key(c["team"]["displayName"]) in clubs
                    for c in comp["competitors"]
                ):
                    continue
                identity = f"{league}/{event['id']}"
                if ForecastObservation.objects.filter(
                    season=season, kind="match", identity=identity
                ).exists():
                    continue
                if not remaining:
                    break
                remaining -= 1
                try:
                    response = requests.get(
                        f"{ESPN}/{league}/summary",
                        params={"event": event["id"]},
                        timeout=5,
                    )
                    response.raise_for_status()
                    rows = event_rows(response.json())
                except (
                    requests.RequestException,
                    ValueError,
                    KeyError,
                    IndexError,
                    TypeError,
                ):
                    rows = []
                if not rows:
                    failed = True
                    continue
                store(
                    season,
                    "match",
                    identity,
                    {
                        "competition": league,
                        "kickoff_time": event["date"],
                        "players": rows,
                        "source": identity,
                    },
                    guard,
                )
                stats["matches"] += 1
            else:
                if pending and not failed:
                    with transaction.atomic():
                        store(season, "source-day", day_id, {"date": day}, guard)
                        if day_id in retries:
                            ForecastObservation.objects.filter(
                                season=season, kind="source-retry", identity=day_id
                            ).delete()
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
            failed = True
        if failed:
            stats["unavailable"].append(league)
            if pending:
                with transaction.atomic():
                    if guard:
                        guard()
                    ForecastObservation.objects.update_or_create(
                        season=season,
                        kind="source-retry",
                        identity=day_id,
                        defaults={"observed_at": now, "data": {"date": day}},
                    )
    return stats
