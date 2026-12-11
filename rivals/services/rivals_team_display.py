"""Public rendering of frozen decisions. All reads are local."""

from rivals.models import RivalsGameweek
from .best_xi_study import VERSION
from .gameweek_context_service import GameweekContextService
from .rivals_team_planner import CHIPS


def rank_text(band, expired=False, provisional=False):
    if not band:
        return "Unavailable" if expired else "Pending"
    lo, hi = band
    label = f"{lo:,}" if lo == hi else f"{lo:,}–{hi:,}"
    return f"{label} (provisional)" if provisional else label


def team_history():
    context = GameweekContextService.cached()
    season = context["season"]
    records = (
        RivalsGameweek.objects.filter(season=season)
        .defer("best_xi")
        .order_by("-gameweek")
    )
    weeks = []
    trackers = {}
    paired_weeks = 0
    labels = {
        "published": "Published Best XI",
        "fixture-difficulty": "Fixture-adjusted XI",
        VERSION: "Four-match selector",
        "scout": "FPL Scout",
    }
    for row in records:
        d = row.decision
        names = d["players"]

        def player(p):
            return dict(
                **names[str(p)],
                captain=p == d["captain"],
                vice=p == d["vice"],
                points=row.result.get("points", {}).get(str(p)),
                counted=p in row.result.get("counted", []),
            )

        lineup = [player(p) for p in d["xi"]]
        comparisons = []
        outcomes = row.result.get("comparisons", {})
        paired = {"published", VERSION, "fixture-difficulty"} <= outcomes.keys()
        if paired:
            paired_weeks += 1
        for key, entry in outcomes.items():
            if paired:
                trackers.setdefault(key, []).append(entry)
            comparisons.append(dict(label=labels.get(key, key), **entry))
        ranks_expired = row.gameweek < (context["scoring_gameweek"] or 0)
        provisional = row.ranks.get("provisional", {})
        weeks.append(
            dict(
                gw=row.gameweek,
                decision=d,
                published=row.published_at,
                deadline=row.deadline,
                settled=bool(row.result),
                result=row.result,
                bank=d["bank"] / 10,
                temporary_bank=(
                    d["temporary_bank"] / 10
                    if d.get("temporary_bank") is not None
                    else None
                ),
                chip=CHIPS.get(d["chip"], "None"),
                captain=names[str(d["captain"])]["name"],
                scoring_captain=(
                    names[str(row.result["captain"])]["name"]
                    if row.result.get("captain")
                    else None
                ),
                lineup=[[p for p in lineup if p["pos"] == pos] for pos in (1, 2, 3, 4)],
                bench=[player(p) for p in d["bench"]],
                moves=[
                    (names[str(a)]["name"], names[str(b)]["name"])
                    for a, b in (d.get("temporary_moves") or d["moves"])
                ],
                subs=[
                    (names[str(a)]["name"], names[str(b)]["name"])
                    for a, b in row.result.get("subs", [])
                ],
                same_start=rank_text(
                    row.ranks.get("same_start"),
                    ranks_expired,
                    provisional.get("same_start"),
                ),
                overall=rank_text(
                    row.ranks.get("overall"), ranks_expired, provisional.get("overall")
                ),
                comparisons=comparisons,
                scout_source=row.comparisons.get("scout", {}).get("source"),
            )
        )
    settled = next((w for w in weeks if w["settled"]), None)
    return dict(
        season=season,
        weeks=weeks,
        latest=weeks[0] if weeks else None,
        settled=settled,
        paired_weeks=paired_weeks,
        study=[
            dict(
                label=labels[k],
                weeks=len(v),
                success=sum(x["matches"] >= 4 for x in v),
                mean=sum(x["matches"] for x in v) / len(v),
                points=sum(x["points"] for x in v),
            )
            for k, v in trackers.items()
        ],
    )
