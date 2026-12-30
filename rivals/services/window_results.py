"""Share the same forecast and route publication between planner surfaces."""

from django.core import signing
from django.db import transaction
from django.utils import timezone

from rivals.models import WindowSearch, SyncState, TeamPlanningInput
from .saved_window import against_hold, saved_squad_rows, selected_decision
from .decision_engine import DecisionEngine, digest
from .window_planner import (
    CHIP_NAMES,
    FREE_HIT,
    VERSION,
    WindowPlanner,
    _planner,
    window_sale_prices,
)


def search_key(frame, pin):
    return digest([frame, pin])


def window_choice_token(publication, choice_hash):
    return signing.dumps(
        [publication.user_id, publication.pk, choice_hash], salt="window-plan"
    )


def planning_revision(user_id, team_id):
    # Earlier deadlines supply financial anchors. Selecting a plan changes its
    # active decision even when the input row's updated_at stays the same.
    rows = TeamPlanningInput.objects.filter(user_id=user_id, team_id=team_id)
    inputs = rows.order_by("pk").values_list(
        "pk", "updated_at", "active_decision_id", "active_decision__fingerprint"
    )
    return digest([VERSION, list(inputs)])


def current_publications(user):
    return WindowSearch.objects.filter(
        user=user,
        team_id=user.team_id,
        pin={},
        frame__version=VERSION,
        complete=True,
        deadline__gt=timezone.now(),
        prepared_at__isnull=False,
    ).order_by("-prepared_at", "-pk")


def published(user):
    return current_publications(user).first()


def saved_route(publication, active):
    """Prefer the worker's replay, or show the newly selected path while it refreshes."""
    if (
        publication.result.get("saved_id") == active.pk
        and publication.result.get("saved_fingerprint") == active.fingerprint
    ):
        if route := publication.result.get("saved"):
            return route, True, ""
        frame = publication.frame
        unpriced = set(frame["ids"]).difference(window_sale_prices(frame))
        for row in saved_squad_rows(active):
            week = row["gameweek"]
            if week not in frame["weeks"]:
                continue
            for move in row["moves"]:
                incoming = frame["players"].get(str(move["in"]))
                if move["out"] in unpriced and incoming:
                    seller = frame["players"][str(move["out"])]["name"]
                    buyer = incoming["name"]
                    return (
                        None,
                        True,
                        f"The saved GW{week} transfer {seller} → {buyer} cannot be "
                        f"priced because there is no price on record for {seller}.",
                    )
        return (
            None,
            True,
            "Your saved plan no longer fits the current squad, chips or budget.",
        )
    route = active.snapshot.get("window")
    if route and route["rows"][0]["gameweek"] == publication.frame["weeks"][0]:
        return route, False, ""
    return None, False, "Your saved transfers will appear when the plan updates."


def saved_free_hit_token(publication, active, route, current):
    rows = route["rows"]
    if not any(row["chip"] == FREE_HIT for row in rows):
        return None
    if not current and (
        rows[-1]["gameweek"] > publication.frame["weeks"][-1]
        or WindowPlanner(publication.frame).replay(rows, extend_window=False) is None
    ):
        return None
    return window_choice_token(publication, active.fingerprint)


def window_overview(user, context=None, *, squad=False):
    """Read the opening decision without loading the forecast or alternative paths."""
    from django.db.models import F, FloatField
    from django.db.models.functions import Coalesce

    saved_fields = (
        {
            "season": F("frame__season"),
            "saved_id": F("result__saved_id"),
            "saved_version": F("result__saved_fingerprint"),
            "saved_first": F("result__saved__rows__0"),
        }
        if squad
        else {}
    )
    summary = (
        current_publications(user)
        .values(
            "prepared_at",
            weeks=F("frame__weeks"),
            first=Coalesce("result__personal__rows__0", "result__paths__0__rows__0"),
            gain=Coalesce(
                "result__personal__gain",
                "result__paths__0__gain",
                output_field=FloatField(),
            ),
            **saved_fields,
        )
        .first()
    )
    if summary:
        if summary["prepared_at"] <= timezone.now() - timezone.timedelta(hours=4):
            queue_window(user.pk, user.team_id, context)
        week = summary["weeks"][0]
        season = summary.get("season")
    else:
        from .gameweek_context_service import GameweekContextService

        context = context if context is not None else GameweekContextService.cached()
        week = context.get("decision_gameweek")
        season = context.get("season")
        if not week:
            return None
        queue_window(user.pk, user.team_id, context)
        summary = {"waiting": True}
    active = selected_decision(user, season, week) if squad and season else None
    if not active:
        return summary
    if (
        summary.get("saved_id") == active.pk
        and summary.get("saved_version") == active.fingerprint
    ):
        if not summary.get("saved_first"):
            return {"first": None, "saved": True, "rejected": True}
        if active.snapshot.get("window"):
            return {"first": summary["saved_first"], "saved": True}
    first = next((r for r in saved_squad_rows(active) if r["gameweek"] == week), None)
    return {"first": first, "saved": True, "at_save_time": True}


def queue_window(user_id, team_id, context=None, *, force=False):
    from .refresh_service import enqueue_refresh
    from .gameweek_context_service import GameweekContextService

    context = context or GameweekContextService.cached()
    if not team_id or not context.get("decision_gameweek"):
        return False
    state = (
        SyncState.objects.filter(key=f"window_plan:{user_id}")
        .only("payload", "last_success_at")
        .first()
    )
    if state and state.last_success_at:
        force = (
            force
            or state.payload.get("team") != team_id
            or state.payload.get("week") != context["decision_gameweek"]
            or state.payload.get("revision") != planning_revision(user_id, team_id)
        )
    return enqueue_refresh("window_plan", user_id, force=force, context=context)


def compute_window(user_id, guard):
    from accounts.models import User
    from .window_planner import freeze_window

    user = (
        User.objects.select_related("team").filter(pk=user_id, is_active=True).first()
    )
    if not user or not user.team_id:
        return {}
    revision = planning_revision(user.pk, user.team_id)
    engine = DecisionEngine(user).load(require_current_history=True)
    stamp = f'{engine.context.get("season")}:{engine.context.get("scoring_gameweek")}'
    frame = freeze_window(engine)
    fingerprint = search_key(frame, {})
    result = compute_paths(frame, {})
    active = selected_decision(user, frame["season"], frame["weeks"][0])
    if active:
        result["saved_id"] = active.pk
        result["saved_fingerprint"] = active.fingerprint
        solver = WindowPlanner(frame, deep=True)
        baseline = solver.search(hold=True)[0]
        if active.snapshot.get("window"):
            route = solver.replay(active.snapshot["window"]["rows"])
            if route:
                result["saved"] = solver.describe(route, baseline)
        else:
            chosen = active.snapshot["chosen"]
            moves = [(m["out"], m["in"]) for m in chosen["moves"]]
            week = chosen.get("deferred_week") or frame["weeks"][0]
            if week in frame["weeks"] and all(
                a in frame["ids"]
                and b not in frame["ids"]
                and (player := frame["players"].get(str(b)))
                and player["buy"]
                and player["pos"] == frame["players"][str(a)]["pos"]
                for a, b in moves
            ):
                if active.snapshot.get("picked_gameweek") == frame["weeks"][0]:
                    saved = solver.replay(saved_squad_rows(active))
                else:
                    paths = solver.search({"week": week, "fixed_moves": moves})
                    saved = paths[0] if paths else None
                if saved:
                    result["saved"] = solver.describe(saved, baseline)
    # Recheck the live input identity after searching outside the write transaction.
    latest = (
        User.objects.select_related("team")
        .filter(pk=user.pk, is_active=True, team_id=user.team_id)
        .first()
    )
    if not latest:
        return {}
    current = DecisionEngine(latest).load(require_current_history=True)
    if (
        search_key(freeze_window(current), {}) != fingerprint
        or planning_revision(user.pk, user.team_id) != revision
    ):
        return None
    with transaction.atomic():
        guard()
        if planning_revision(user.pk, user.team_id) != revision:
            return None
        WindowSearch.objects.update_or_create(
            user=user,
            team=user.team,
            fingerprint=fingerprint,
            defaults={
                "pin": {},
                "deadline": frame["deadline"],
                "complete": True,
                "frame": frame,
                "result": result,
                "prepared_at": timezone.now(),
            },
        )
        WindowSearch.objects.filter(user=user, deadline__lte=timezone.now()).delete()
    return {
        "team": user.team_id,
        "week": frame["weeks"][0],
        "revision": revision,
        "stamp": stamp,
    }


def compute_paths(frame, pin, *, published_hold=None):
    quick = WindowPlanner(frame, confirmed_only=not pin)
    deep = WindowPlanner(frame, deep=True, confirmed_only=not pin)
    reports = [quick.report(pin), deep.report(pin)]
    if _planner is not None and len(frame["players"]) > 19:
        # Wider pruning can lose a good early move, so keep both searches.
        wide = WindowPlanner(frame, deep=True, confirmed_only=not pin)
        wide.width = 60
        reports.append(wide.report(pin))
    dates = [
        (chip, week, start, end)
        for chip, start, end in frame["chips"]
        for week in frame["weeks"]
        if not pin and start <= week <= end
    ]
    comparisons = {}
    for chip, week, _, _ in dates:
        report = quick.report({"week": week, "chip": chip})
        if (chip, week) in quick.reserved:
            comparisons[chip, week] = report["paths"]
        else:
            reports.append(report)
    if (
        not pin
        and len(frame["weeks"]) > 1
        and any(r["paths"][0]["rows"][0]["moves"] for r in reports if r["paths"])
    ):
        reports.append(deep.report({"week": frame["weeks"][0], "move": "roll"}))
    result = merge_results(*reports, dates=dates, comparisons=comparisons)
    if frame.get("fpl_team_id") and result["paths"]:
        leader = result["paths"][0]
        if any(row["chip"] == FREE_HIT for row in leader["rows"]):
            highest, personal, baseline = quick.free_hit_routes(
                leader, result["baseline"]
            )
            reports.append({"paths": [highest], "baseline": baseline})
            result = merge_results(*reports, dates=dates, comparisons=comparisons)
            if personal:
                result["personal"] = {**personal, "label": "Your Free Hit squad"}
    if published_hold is not None:
        result["baseline"] = published_hold
        result["paths"] = [
            against_hold(path, published_hold) for path in result["paths"]
        ]
        if personal := result.get("personal"):
            result["personal"] = against_hold(personal, published_hold)
    return result


def request_pin(publication, pin):
    from background_task.models import Task
    from rivals.tasks import deepen_window_search

    lookup = {
        "user_id": publication.user_id,
        "team_id": publication.team_id,
        "fingerprint": search_key(publication.frame, pin),
    }
    existing = WindowSearch.objects.filter(**lookup, complete=True).first()
    if existing is not None:
        return existing
    with transaction.atomic():
        row, created = WindowSearch.objects.select_for_update().get_or_create(
            **lookup, defaults={"pin": pin, "deadline": publication.deadline}
        )
        if created or (
            not row.complete
            and not Task.objects.get_task(
                deepen_window_search.name, args=(row.pk, publication.pk)
            )
            .filter(failed_at__isnull=True)
            .exists()
        ):
            deepen_window_search(row.pk, publication.pk)
    return row


def first_action(route):
    row = route["rows"][0]
    return row["chip"], tuple((m["out"], m["in"]) for m in row["moves"])


def merge_results(*reports, dates=(), comparisons=None):
    """Compare quick, broad and user-discovered feasible paths on one baseline."""
    baseline = max((r["baseline"] for r in reports), key=lambda p: p["total"])
    routes = [p for r in reports for p in r["paths"]]
    if not routes:
        return {"baseline": baseline, "paths": [], "timings": []}
    routes.sort(key=lambda p: p["total"], reverse=True)
    best = routes[0]
    # Each date gets the strongest reported path before we narrow the display choices.
    timings = []
    for chip, week, start, end in dates:
        # A forced renewed chip can inflate an unrelated first-half comparison.
        forced = (comparisons or {}).get((chip, week), ())
        path = max(
            (
                p
                for p in (*routes, *forced)
                if any(w["gameweek"] == week and w["chip"] == chip for w in p["rows"])
            ),
            key=lambda p: p["total"],
            default=None,
        )
        if path:
            other = next(
                (
                    w
                    for w in path["rows"]
                    if w["chip"] and w["chip"] != chip and start <= w["gameweek"] <= end
                ),
                None,
            )
            timings.append(
                {
                    "week": week,
                    "chip": chip,
                    "name": CHIP_NAMES[chip],
                    "total": path["total"],
                    "gap": best["total"] - path["total"],
                    "difference": path["total"] - best["total"],
                    "other": other["gameweek"] if other else None,
                    "other_name": other["chip_name"] if other else "",
                }
            )
    choices = [("Suggested plan" if comparisons else "Highest projected points", best)]
    alt = next((p for p in routes if first_action(p) != first_action(best)), None)
    chase = max(routes, key=lambda p: p["chase_score"])
    if alt:
        choices.append(
            (
                (
                    "Different first decision · Chase"
                    if alt["rows"] == chase["rows"]
                    else "Different first decision"
                ),
                alt,
            )
        )
    if chase["rows"] != best["rows"] and (not alt or alt["rows"] != chase["rows"]):
        choices.append(("Chase alternative", chase))
    if best["rows"][0]["moves"]:
        wait = next(
            (
                p
                for p in routes
                if not p["rows"][0]["moves"] and p["rows"][0]["chip"] != FREE_HIT
            ),
            None,
        )
        if wait and all(p["rows"] != wait["rows"] for _, p in choices):
            choices.append(("Wait to transfer", wait))

    return {
        "baseline": baseline,
        "paths": [
            {**against_hold(p, baseline), "label": label} for label, p in choices
        ],
        "timings": timings,
    }
