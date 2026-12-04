"""A manager's rolling transfer path and its pre-deadline journal history."""

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from rivals.models import DecisionRecord, TeamPlanningInput
from .decision_engine import digest


def overlapping_window(user, season, week):
    # Older journal entries can have several alternatives for the same deadline.
    previous = (
        TeamPlanningInput.objects.filter(
            user=user,
            team_id=user.team_id,
            season=season,
            gameweek__range=(week - 5, week),
            active_decision__snapshot__window__isnull=False,
        )
        .order_by("-gameweek")
        .select_related("active_decision")
        .first()
    )
    selected = previous.active_decision if previous else None
    if selected and selected.snapshot["window"]["rows"][-1]["gameweek"] >= week:
        return selected
    records = DecisionRecord.objects.filter(
        user=user,
        team_id=user.team_id,
        season=season,
        snapshot__window__rows__0__gameweek__gte=week - 5,
        snapshot__window__rows__0__gameweek__lte=week,
    ).order_by("-snapshot__window__rows__0__gameweek", "-pk")
    return next(
        (r for r in records if r.snapshot["window"]["rows"][-1]["gameweek"] >= week),
        None,
    )


def selected_decision(user, season, week):
    planning = (
        TeamPlanningInput.objects.filter(
            user=user, team_id=user.team_id, season=season, gameweek=week
        )
        .select_related("active_decision")
        .first()
    )
    if planning and planning.active_decision_id:
        return planning.active_decision
    return overlapping_window(user, season, week)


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
    from .window_results import queue_window

    transaction.on_commit(
        lambda: queue_window(record.user_id, record.team_id, force=True)
    )


def _lineups(rows):
    return [
        {k: w[k] for k in ("gameweek", "xi", "captain", "ids", "chip", "hit")}
        for w in rows
    ]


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
            record = overlapping_window(user, season, start)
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
    route = {
        **route,
        "gain": route["total"] - baseline["total"],
        "rows": [
            {**w, "gain": w["points"] - b["points"]}
            for w, b in zip(route["rows"], baseline["rows"], strict=True)
        ],
    }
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
