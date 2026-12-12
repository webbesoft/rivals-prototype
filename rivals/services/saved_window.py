"""A manager's rolling transfer path and its pre-deadline journal history."""

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from rivals.models import DecisionRecord, TeamPlanningInput
from .decision_engine import digest


def covers_deadline(record, week):
    if window := record.snapshot.get("window"):
        rows = window["rows"]
        return rows[0]["gameweek"] <= week <= rows[-1]["gameweek"]
    due = record.snapshot.get("chosen", {}).get("deferred_week") or record.gameweek
    return record.gameweek <= week <= due


def selected_decision(user, season, week, *, window_only=False):
    selections = TeamPlanningInput.objects.filter(
        user=user,
        team_id=user.team_id,
        season=season,
        gameweek__range=(week - 5, week),
        active_decision__isnull=False,
    ).exclude(active_decision__status="skipped")
    if window_only:
        selections = selections.filter(active_decision__snapshot__window__isnull=False)
    for planning in (
        selections.select_related("active_decision")
        .order_by("-gameweek")
        .iterator(chunk_size=1)
    ):
        if covers_deadline(planning.active_decision, week):
            return planning.active_decision
    # Older journal entries may predate an explicit selection.
    records = DecisionRecord.objects.filter(
        user=user,
        team_id=user.team_id,
        season=season,
        status__in=("planned", "acted"),
        snapshot__window__rows__0__gameweek__gte=week - 5,
        snapshot__window__rows__0__gameweek__lte=week,
    ).order_by("-snapshot__window__rows__0__gameweek", "-pk")
    return next(
        (r for r in records if r.snapshot["window"]["rows"][-1]["gameweek"] >= week),
        None,
    )


def saved_squad_rows(record):
    """Read the weekly squads frozen in either kind of journal entry."""
    snapshot = record.snapshot
    if window := snapshot.get("window"):
        return window["rows"]
    chosen = snapshot.get("chosen", {})
    move_week = chosen.get("deferred_week") or record.gameweek
    report = snapshot.get("report", {})
    original_ids = report.get("inputs", {}).get("ids", [])
    names = {p["id"]: p["name"] for p in report.get("players", [])}
    names.update(
        {m["in"]: m["in_name"] for m in chosen.get("moves", []) if "in_name" in m}
    )
    rows = []
    for lineup in chosen.get("lineups", []):
        week = lineup["gameweek"]
        hit = chosen.get("hits") if week == move_week else 0
        rows.append(
            {
                **lineup,
                "ids": original_ids if week < move_week else chosen.get("ids", []),
                "captain_name": names.get(
                    lineup["captain"], f"Player #{lineup['captain']}"
                ),
                "hit": hit,
                "points": lineup["points"] - hit if hit is not None else None,
                "gross_points": lineup["points"],
                "chip_name": "",
                "chip": "",
                "moves": chosen.get("moves", []) if week == move_week else [],
            }
        )
    return rows


@transaction.atomic
def activate_record(record, gameweek=None):
    inputs = record.snapshot.get("report", {}).get("inputs", {})
    planning, _ = TeamPlanningInput.objects.get_or_create(
        user_id=record.user_id,
        team_id=record.team_id,
        season=record.season,
        gameweek=gameweek or record.gameweek,
        defaults={
            "horizon": inputs.get("horizon", 5),
            "strategy": inputs.get("strategy", "protect"),
            "target_league_id": inputs.get("league_id"),
            "target_rival_id": inputs.get("rival_id"),
        },
    )
    TeamPlanningInput.objects.filter(pk=planning.pk).update(active_decision=record)
    DecisionRecord.objects.filter(pk=record.pk, status="skipped").update(
        status="planned"
    )
    from .window_results import queue_window

    transaction.on_commit(
        lambda: queue_window(record.user_id, record.team_id, force=True)
    )


def _lineups(rows):
    return [
        {
            k: w[k]
            for k in (
                "gameweek",
                "xi",
                "captain",
                "vice",
                "selection",
                "ids",
                "chip",
                "hit",
            )
            if k in w
        }
        for w in rows
    ]


def scheduled_path(report, option):
    """Freeze a dated recommendation in the weekly format used by the plan editor."""
    inputs = report["inputs"]
    squad = list(inputs["ids"])
    bank = inputs["bank"]
    free = inputs["free_transfers"]
    names = {p["id"]: p["name"] for p in report["players"]}
    rows = []
    for line in option["lineups"]:
        week = line["gameweek"]
        moves = [m for m in option["moves"] if m["gameweek"] == week]
        for move in moves:
            squad[squad.index(move["out"])] = move["in"]
            names[move["in"]] = move["in_name"]
            if bank is not None:
                sale = move["selling_price"]
                bank = (
                    None
                    if sale is None
                    else bank + round(10 * (sale - move["buy_price"]))
                )
        free = min(5, free - len(moves) + 1)
        rows.append(
            {
                **line,
                "ids": squad.copy(),
                "moves": moves,
                "chip": "",
                "chip_name": "",
                "hit": 0,
                "free_next": free,
                "bank": None if bank is None else bank / 10,
                "captain_name": names[line["captain"]],
            }
        )
    return {"rows": rows, "total": sum(row["points"] for row in rows), "hits": 0}


def against_hold(route, baseline):
    return {
        **route,
        "gain": route["total"] - baseline["total"],
        "rows": [
            {**w, "gain": w["points"] - b["points"]}
            for w, b in zip(route["rows"], baseline["rows"], strict=True)
        ],
    }


@transaction.atomic
def save_path(user, frame, route, baseline, fingerprint, model, inputs, *, resume=None):
    deadline = parse_datetime(frame["deadline"])
    if deadline is None or deadline <= timezone.now():
        raise ValueError(
            "The deadline has passed. Open the planner for the next gameweek."
        )
    start = frame["weeks"][0]
    season = frame["season"]
    if resume:
        record = DecisionRecord.objects.select_for_update().get(
            pk=resume.pk, user=user, team_id=user.team_id, season=season
        )
        if record.fingerprint != resume.fingerprint:
            raise ValueError("Your saved path has changed. Review the latest version.")
    else:
        record = selected_decision(user, season, start)
        if record and not record.snapshot.get("window"):
            record = selected_decision(user, season, start, window_only=True)
        if record is None:
            # An explicit re-save can select an earlier skipped choice again.
            record = DecisionRecord.objects.filter(
                user=user,
                team_id=user.team_id,
                season=season,
                snapshot__choice=fingerprint,
                snapshot__window__rows__0__gameweek=start,
            ).first()
    if record and record.snapshot.get("choice", record.fingerprint) == fingerprint:
        activate_record(record, start)
        return record
    old = record.snapshot if record else {}
    history = list(old.get("locked_rows", []))
    revisions = list(old.get("revisions", []))
    if record:
        prior = old["window"]
        history.extend(r for r in prior["rows"] if r["gameweek"] < start)
        revisions.append(
            {
                "fingerprint": record.fingerprint,
                "status": record.status,
                "window": prior,
            }
        )
    else:
        record = DecisionRecord(
            user=user, team_id=user.team_id, season=season, gameweek=start
        )
    # A continued path can come from a different search pass than the published hold.
    route = against_hold(route, baseline)
    rows = [*history, *route["rows"]]
    past_baseline = [
        w
        for w in old.get("report", {}).get("baseline", {}).get("lineups", [])
        if w["gameweek"] < start
    ]
    record.snapshot = {
        "window": route,
        "locked_rows": history,
        "revisions": revisions,
        "choice": fingerprint,
        "saved_at": timezone.now().isoformat(),
        "report": {
            "weeks": [w["gameweek"] for w in rows],
            "horizon": len(rows),
            "model": model,
            "inputs": inputs,
            "baseline": {
                "lineups": [*past_baseline, *_lineups(baseline["rows"])],
                "points": sum(w["points"] - w["gain"] for w in history)
                + baseline["total"],
            },
        },
        "chosen": {
            "moves": [
                dict(m, gameweek=w["gameweek"]) for w in rows for m in w["moves"]
            ],
            "points": sum(w["points"] + w["hit"] for w in rows),
            "net_gain": sum(w["gain"] for w in history) + route["gain"],
            "hits": sum(w["hit"] for w in rows),
            "lineups": _lineups(rows),
        },
    }
    record.status = "planned"
    record.fingerprint = digest(
        ["window-revision", record.team_id, record.pk, fingerprint]
    )
    record.save()
    activate_record(record, start)
    return record


def revise_window_xi(engine, record, squad, lineup):
    """Replay the saved moves and chips, changing only the next deadline's XI."""
    from .window_planner import WindowPlanner, freeze_window

    frame = freeze_window(engine)
    solver = WindowPlanner(frame)
    start = frame["weeks"][0]
    rows = [r for r in record.snapshot["window"]["rows"] if r["gameweek"] >= start]
    if not rows or rows[0]["gameweek"] != start:
        raise ValueError("The deadline has changed. Reload your squad.")
    rows[0] = {**rows[0], **lineup, "selection": "planned"}
    path = solver.replay(rows, extend_window=False)
    if not path or set(path.rows[0].squad) != set(squad):
        raise ValueError(
            "Your saved transfers no longer fit. Review transfers before editing your XI."
        )

    baseline_rows = record.snapshot["report"]["baseline"]["lineups"]
    baseline_rows = [
        {**row, "moves": []}
        for row in baseline_rows
        if start <= row["gameweek"] <= rows[-1]["gameweek"]
    ]
    baseline = solver.replay(baseline_rows, extend_window=False)
    if baseline is None or len(baseline.rows) != len(path.rows):
        best_hold = solver.search(hold=True)[0]
        hold_rows = solver.describe(best_hold, best_hold)["rows"][: len(path.rows)]
        baseline = solver.replay(hold_rows, extend_window=False)
        if baseline is None:
            raise ValueError(
                "The hold forecast changed. Review transfers before editing your XI."
            )
    return (frame, solver.describe(path, baseline), solver.describe(baseline, baseline))
