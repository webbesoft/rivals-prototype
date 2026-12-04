from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from core.rate_limits import rate_limit
from rivals.models import DecisionRecord, TeamPlanningInput, WindowSearch, SyncState
from rivals.services.decision_engine import DecisionEngine, DecisionUnavailable, digest
from rivals.services.window_planner import BOOST, FREE_HIT, freeze_window
from rivals.services.window_results import (
    published,
    queue_window,
    request_pin,
    search_key,
    window_overview,
)
from .decision_views import activate_record


def read_pin(params, frame):
    move, chip = params.get("move", ""), params.get("chip", "")
    if not move and not chip:
        return {}
    if move not in ("", "buy", "keep", "roll") or chip not in (
        "",
        "none",
        BOOST,
        FREE_HIT,
        "save-boost",
        "save-freehit",
    ):
        raise ValueError("Choose a listed transfer and chip option.")
    week = params.get("week") or frame["weeks"][0]
    if week == "all":
        if move or chip not in ("none", "save-boost", "save-freehit"):
            raise ValueError("Choose one deadline for that decision.")
    else:
        week = int(week)
        if week not in frame["weeks"]:
            raise ValueError("Choose a deadline in the forecast window.")
    result = {"week": week, "move": move, "chip": chip}
    if move == "keep" or (move == "buy" and params.get("out")):
        pid = int(params.get("out") or 0)
        if pid not in frame["ids"]:
            raise ValueError("Choose a player from your permanent squad.")
        result["out"] = pid
    if move == "buy":
        pid = int(params.get("in") or 0)
        p = frame["players"].get(str(pid))
        if not p or not p["buy"] or pid in frame["ids"]:
            raise ValueError("Choose an available replacement.")
        if (
            result.get("out")
            and p["pos"] != frame["players"][str(result["out"])]["pos"]
        ):
            raise ValueError("Choose a replacement in the same position.")
        result["in"] = pid
    return result


def named_route(route, frame, query):
    moves = {
        m[side] for row in route["rows"] for m in row["moves"] for side in ("out", "in")
    }
    if query:
        moves.add(query)
    trail = []
    for p in sorted(moves):
        player = frame["players"][str(p)]
        cells = []
        for i, row in enumerate(route["rows"]):
            role = (
                "XI"
                if p in row["xi"]
                else "Bench" if p in row["ids"] else "Outside squad"
            )
            if role == "Bench" and row["chip"] == BOOST:
                role = "Bench Boost"
            cells.append(
                {
                    "role": role,
                    "fixtures": ", ".join(player["fixtures"][i]) or "Blank",
                    "score": player["scores"][i],
                }
            )
        trail.append({"name": player["name"], "weeks": cells})
    return {**route, "trail": trail}


def window_context(request):
    user = request.user
    if not user.team_id:
        return {"error": "Connect an FPL team to see its plan."}
    base = published(user)
    from django.utils import timezone

    if not base or base.prepared_at <= timezone.now() - timezone.timedelta(hours=4):
        queue_window(user.pk, user.team_id)
    status = (
        SyncState.objects.filter(key=f"window_plan:{user.pk}")
        .values_list("status", flat=True)
        .first()
    )
    if not base:
        return {"waiting": True, "retrying": status == "error"}
    frame = base.frame
    pin_error = ""
    try:
        pin = read_pin(request.GET, frame)
    except ValueError as error:
        pin = {}
        pin_error = str(error)
    row = request_pin(base, pin) if pin else base
    routes: list[dict] = []

    def add(record, route, label=None):
        shown = named_route(route, frame, pin.get("in") or pin.get("out"))
        if label:
            shown["label"] = label
        shown["token"] = signing.dumps(
            [user.pk, record.pk, digest(route)], salt="window-plan"
        )
        routes.append(shown)

    if pin:
        if row.complete and row.result["paths"]:
            add(row, row.result["paths"][0], "Your pinned decision")
        add(base, base.result["paths"][0], "Best without pins")
    else:
        for route in base.result["paths"]:
            add(base, route)
    active = (
        TeamPlanningInput.objects.filter(
            user=user,
            team_id=user.team_id,
            season=frame["season"],
            gameweek=frame["weeks"][0],
        )
        .values_list("active_decision_id", flat=True)
        .first()
    )
    warning = ""
    if active:
        if base.result.get("saved_id") == active:
            if base.result.get("saved"):
                routes.append(
                    named_route(
                        {**base.result["saved"], "label": "Your saved plan"},
                        frame,
                        None,
                    )
                )
            else:
                warning = (
                    "Your saved plan no longer fits the current squad, chips or budget."
                )
        else:
            saved = (
                DecisionRecord.objects.filter(
                    pk=active, user=user, team_id=user.team_id
                )
                .values_list("snapshot__window", flat=True)
                .first()
            )
            if saved:
                # The snapshot has move names and scores from its own deadline.
                # Current player forecasts may have changed or disappeared.
                routes.append({**saved, "label": "Your saved plan · at save time"})
            else:
                warning = (
                    "Your saved transfers will appear with the next worker update."
                )
    baseline = base.result["baseline"]
    latest = [r for r in routes if r["label"] != "Your saved plan · at save time"]
    for route in latest:
        route["gain"] = route["total"] - baseline["total"]
        route["gap"] = max(r["total"] for r in latest) - route["total"]
        route["rows"] = [
            {**r, "gain": r["points"] - b["points"]}
            for r, b in zip(route["rows"], baseline["rows"], strict=True)
        ]
    return {
        "routes": routes,
        "baseline": baseline,
        "pin": pin,
        "weeks": frame["weeks"],
        "week": frame["weeks"][0],
        "end": frame["weeks"][-1],
        "model": frame["model"],
        "timings": base.result.get("timings", []),
        "prepared": base.prepared_at,
        "retrying": status == "error",
        "pending": not row.complete or status in ("queued", "running", "error"),
        "pin_pending": bool(pin and not row.complete),
        "no_match": row.complete and not row.result["paths"],
        "warning": warning,
        "pin_error": pin_error,
        "query": urlencode(pin),
        "owned": [(p, frame["players"][str(p)]["name"]) for p in frame["ids"]],
        "pool": sorted(
            (
                (int(p), v["name"])
                for p, v in frame["players"].items()
                if v["buy"] and int(p) not in frame["ids"]
            ),
            key=lambda x: (x[1], x[0]),
        ),
    }


@login_required
@require_GET
@never_cache
def overview(request):
    return render(
        request,
        "partials/window_overview.html",
        {
            "window_summary": (
                window_overview(request.user) if request.user.team_id else None
            ),
            "surface": request.GET.get("surface", "dashboard"),
        },
    )


@login_required
@require_GET
@never_cache
@rate_limit("analysis", methods=("GET",))
def window(request):
    template = (
        "partials/window_results.html"
        if request.GET.get("partial")
        else "partials/window_planner.html"
    )
    return render(request, template, window_context(request))


@login_required
@require_POST
def save_window(request):
    try:
        uid, key, route_hash = signing.loads(
            request.POST.get("choice", ""), salt="window-plan", max_age=3600
        )
        if uid != request.user.pk:
            raise ValueError("This plan belongs to another manager.")
        row = WindowSearch.objects.get(
            pk=key, user=request.user, team=request.user.team
        )
        engine = DecisionEngine(request.user).load()
        frame = freeze_window(engine)
        if search_key(frame, row.pin) != row.fingerprint:
            queue_window(request.user.pk, request.user.team_id, force=True)
            raise ValueError(
                "Your forecast changed. Compare the latest paths before saving."
            )
        route = next((r for r in row.result["paths"] if digest(r) == route_hash), None)
        if not route:
            raise ValueError(
                "The search updated. Review the latest path before saving."
            )
        baseline = row.result["baseline"]

        def lineups(r):
            return [
                {
                    "gameweek": w["gameweek"],
                    "xi": w["xi"],
                    "captain": w["captain"],
                    "ids": w["ids"],
                    "chip": w["chip"],
                    "hit": w["hit"],
                }
                for w in r["rows"]
            ]

        chosen = {
            "moves": [
                dict(m, gameweek=w["gameweek"])
                for w in route["rows"]
                for m in w["moves"]
            ],
            "points": route["total"] + route["hits"],
            "net_gain": route["gain"],
            "hits": route["hits"],
            "lineups": lineups(route),
        }
        report = {
            "weeks": frame["weeks"],
            "horizon": len(frame["weeks"]),
            "model": engine.model_info(),
            "inputs": engine.inputs(),
            "baseline": {"lineups": lineups(baseline), "points": baseline["total"]},
        }
        with transaction.atomic():
            record, _ = DecisionRecord.objects.get_or_create(
                user=request.user,
                fingerprint=digest([row.fingerprint, route_hash]),
                defaults={
                    "season": frame["season"],
                    "team": engine.team,
                    "gameweek": frame["weeks"][0],
                    "snapshot": {"window": route, "chosen": chosen, "report": report},
                },
            )
            activate_record(record)
        messages.success(request, "Six-gameweek plan saved.")
        return redirect("rivals:decisions")
    except (
        signing.BadSignature,
        WindowSearch.DoesNotExist,
        DecisionUnavailable,
        ValueError,
    ) as error:
        return HttpResponseBadRequest(
            str(error)
            if isinstance(error, ValueError)
            else "Review your latest plan before saving."
        )
