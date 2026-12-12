from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from core.rate_limits import rate_limit
from rivals.forms import FreeHitForm
from rivals.models import DecisionRecord, WindowSearch, SyncState
from rivals.services.decision_engine import DecisionEngine, DecisionUnavailable, digest
from rivals.services.window_planner import (
    BOOST,
    FREE_HIT,
    WindowPlanner,
    freeze_window,
    window_sale_prices,
)
from rivals.services.window_results import (
    current_publications,
    published,
    queue_window,
    request_pin,
    saved_free_hit_token,
    saved_route,
    search_key,
    window_choice_token,
    window_overview,
)
from rivals.services.saved_window import (
    covers_deadline,
    save_path,
    selected_decision,
)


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
        player = frame["players"].get(str(p))
        if not player:
            continue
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
                    "fixtures": (
                        (", ".join(player["fixtures"][i]) or "Blank")
                        if i < len(player["fixtures"])
                        else "Unavailable"
                    ),
                    "score": (
                        player["scores"][i] if i < len(player["scores"]) else None
                    ),
                }
            )
        trail.append({"name": player["name"], "weeks": cells})
    return {**route, "trail": trail}


def editing_window(request, frame):
    plan_id = request.GET.get("plan", request.POST.get("plan"))
    if plan_id is None:
        return None
    if not plan_id.isascii() or not plan_id.isdecimal() or len(plan_id) > 19:
        raise ValueError("Open the plan from Saved plans.")
    record = DecisionRecord.objects.filter(
        pk=plan_id,
        user=request.user,
        team_id=request.user.team_id,
        season=frame["season"],
        snapshot__window__isnull=False,
    ).first()
    if not record or not covers_deadline(record, frame["weeks"][0]):
        raise ValueError("This saved plan is unavailable for the next deadline.")
    revision = request.GET.get("revision", request.POST.get("revision"))
    if (
        request.method == "POST" or revision is not None
    ) and revision != record.fingerprint:
        raise ValueError("This plan changed or expired. Reopen it from Saved plans.")
    return record


def week_fields(row, frame):
    fields = {"week": str(row["gameweek"]), "chip": row["chip"] or "none"}
    if not row["moves"] and row["chip"] != FREE_HIT:
        fields["move"] = "roll"
    if len(row["moves"]) == 1:
        transfer = row["moves"][0]
        incoming = frame["players"].get(str(transfer["in"]), {})
        if incoming.get("buy") and transfer["in"] not in frame["ids"]:
            fields.update({"move": "buy", "in": str(transfer["in"])})
            if transfer["out"] in frame["ids"]:
                fields["out"] = str(transfer["out"])
    return fields


def window_context(request):
    user = request.user
    if not user.team_id:
        return {"error": "Connect your FPL team to plan transfers.", "needs_team": True}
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
        return {
            "waiting": True,
            "retrying": status == "error",
            "query": request.GET.urlencode(),
        }
    frame = base.frame
    try:
        edit_plan = editing_window(request, frame)
    except ValueError as error:
        return {"error": str(error)}
    edit_params = (
        {"plan": edit_plan.pk, "revision": edit_plan.fingerprint} if edit_plan else {}
    )
    stale = request.session.get("stale_window") == [
        base.pk,
        base.prepared_at.isoformat(),
    ]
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
        if not stale:
            shown["token"] = window_choice_token(record, digest(route))
        routes.append(shown)

    pinned = bool(pin and row.complete and row.result["paths"])
    recommendation = row if pinned else base
    if personal := recommendation.result.get("personal"):
        add(recommendation, personal)

        def changed_starters(xi, other):
            return [frame["players"][str(p)]["name"] for p in xi if p not in other]

        comparisons = []
        for chosen, best in zip(
            personal["rows"], recommendation.result["paths"][0]["rows"], strict=True
        ):
            if chosen["chip"] != FREE_HIT or chosen["xi"] == best["xi"]:
                continue
            comparisons.append(
                {
                    "week": chosen["gameweek"],
                    "starters": changed_starters(chosen["xi"], best["xi"]),
                    "replaced": changed_starters(best["xi"], chosen["xi"]),
                    "points": chosen["points"],
                    "best": best["points"],
                    "gap": best["points"] - chosen["points"],
                }
            )
        routes[-1]["free_hit_comparisons"] = comparisons
    if pin:
        if pinned:
            label = "Best score with your choices" if personal else "Your choices"
            add(row, row.result["paths"][0], label)
        if (
            not pinned
            or row.result["paths"][0]["rows"] != base.result["paths"][0]["rows"]
        ):
            add(base, base.result["paths"][0], "Best score without your choices")
    else:
        for route in base.result["paths"]:
            add(base, route)
    selected = selected_decision(user, frame["season"], frame["weeks"][0])
    active = edit_plan or selected
    warning = ""
    if active:
        saved, current, warning = saved_route(base, active)
        if edit_plan and not saved:
            saved, current = edit_plan.snapshot["window"], False
        if saved and current:
            add(base, saved, "Your saved plan")
            if not active.snapshot.get("window"):
                routes[-1].pop("token", None)
            else:
                last_week = active.snapshot["window"]["rows"][-1]["gameweek"]
                if last_week < frame["weeks"][-1]:
                    routes[-1]["extended_after"] = last_week
        elif saved:
            routes.append({**saved, "label": "Your saved plan · at save time"})
            if not stale:
                routes[-1]["free_hit_token"] = saved_free_hit_token(
                    base, active, saved, current
                )
        if saved and selected and active.pk == selected.pk:
            routes[-1]["active_week"] = frame["weeks"][0]
        if edit_plan and saved:
            if current and not stale:
                routes[-1]["free_hit_token"] = window_choice_token(
                    base, edit_plan.fingerprint
                )
            routes[-1]["editing_saved"] = True
            if not pin:
                routes.insert(0, routes.pop())
    baseline = base.result["baseline"]
    latest = [r for r in routes if r["label"] != "Your saved plan · at save time"]
    for route in latest:
        route["gain"] = route["total"] - baseline["total"]
        route["gap"] = max(r["total"] for r in latest) - route["total"]
        route["rows"] = [
            {**r, "gain": r["points"] - b["points"]}
            for r, b in zip(route["rows"], baseline["rows"], strict=True)
        ]
    editor = {"week": str(frame["weeks"][0])}
    for route in routes:
        rows = []
        for week_row in route["rows"]:
            week = week_row["gameweek"]
            if week not in frame["weeks"]:
                rows.append(week_row)
                continue
            fields = week_fields(week_row, frame)
            if route.get("editing_saved") and week == frame["weeks"][0]:
                editor = fields
            rows.append(
                {
                    **week_row,
                    "edit_query": urlencode(
                        {
                            **edit_params,
                            **{f"edit_{k}": v for k, v in fields.items()},
                        }
                    ),
                }
            )
        route["editor_rows"] = rows
    if any(k in request.GET for k in ("edit_week", "week", "move", "chip")):
        prefix = "edit_" if "edit_week" in request.GET else ""
        editor = {
            k: request.GET.get(f"{prefix}{k}", "")
            for k in ("week", "move", "chip", "in", "out")
        }
    if editor["week"] != "all" and editor["week"] not in map(str, frame["weeks"]):
        if editor["week"]:
            pin_error = "That gameweek is outside the current forecast. Choose another gameweek."
            editor = {}
        editor["week"] = str(frame["weeks"][0])
    no_match = bool(pin and row.complete and not row.result["paths"])
    unpriced_sale = ""
    if (
        no_match
        and pin.get("move") == "buy"
        and (out := pin.get("out"))
        and out not in window_sale_prices(frame)
    ):
        unpriced_sale = frame["players"][str(out)]["name"]
    return {
        "edit_plan": edit_plan,
        "edit_query": urlencode(edit_params),
        "editor": editor,
        "editor_first": bool(
            edit_plan or "edit_week" in request.GET or pin or pin_error
        ),
        "routes": routes,
        "has_window_plan": bool(
            active
            and (
                active.snapshot.get("window")
                or selected_decision(
                    user, frame["season"], frame["weeks"][0], window_only=True
                )
            )
        ),
        "baseline": baseline,
        "pin": pin,
        "weeks": frame["weeks"],
        "week": frame["weeks"][0],
        "end": frame["weeks"][-1],
        "timings": base.result.get("timings", []),
        "prepared": base.prepared_at,
        "retrying": status == "error",
        "pending": not row.complete or status in ("queued", "running", "error"),
        "pin_pending": bool(pin and not row.complete),
        "no_match": no_match,
        "unpriced_sale": unpriced_sale,
        "warning": warning,
        "pin_error": pin_error,
        "query": urlencode({**edit_params, **pin}),
        "owned": [
            (p, frame["players"][str(p)]["name"], frame["players"][str(p)]["pos"])
            for p in frame["ids"]
        ],
        "pool": sorted(
            (
                (int(p), v["name"], v["pos"])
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
    surface = request.GET.get("surface", "dashboard")
    return render(
        request,
        "partials/window_overview.html",
        {
            "window_summary": (
                window_overview(request.user, squad=surface == "squad")
                if request.user.team_id
                else None
            ),
            "surface": surface,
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
    response = render(request, template, window_context(request))
    if (
        request.headers.get("HX-Request") == "true"
        and request.GET.get("ahead") == "1"
        and not request.GET.get("partial")
    ):
        response["HX-Push-Url"] = reverse(
            "rivals:decisions", query=request.GET, fragment="window-results"
        )
    return response


def free_hit_draft(data, frame, route, baseline, week, clubs):
    if week not in frame["weeks"]:
        raise ValueError("Choose a Free Hit week in this plan.")
    i = frame["weeks"].index(week)
    rows = route["rows"]
    if i >= len(rows) or rows[i]["chip"] != FREE_HIT:
        raise ValueError("This path has no Free Hit in that gameweek.")
    solver = WindowPlanner(frame)
    original = solver.replay(rows)
    hold = solver.replay(baseline["rows"])
    state = solver.replay(rows[:i], extend_window=False) if i else solver.root
    if original is None or hold is None or state is None:
        raise ValueError("Review the updated path before editing its Free Hit.")
    route = solver.describe(original, hold)
    form = FreeHitForm(
        data, planner=solver, state=state, row=route["rows"][i], clubs=clubs
    )
    if form.is_valid():
        edited = rows.copy()
        edited[i] = {**rows[i], **form.cleaned_data["selection"]}
        if edited[i].get("vice") not in set(edited[i]["xi"]) - {edited[i]["captain"]}:
            edited[i].pop("vice", None)
            edited[i].pop("selection", None)
        path = solver.replay(edited)
        if path is None:
            raise ValueError("Review the updated path before editing its Free Hit.")
        route = solver.describe(path, hold)
    return route, {
        "form": form,
        "week": week,
        "points": route["rows"][i]["points"],
        "difference": route["rows"][i]["points"] - original.rows[i].points,
        "total": route["total"],
        "weeks": frame["weeks"],
    }


@login_required
@require_POST
@never_cache
def save_window(request, free_hit_week=None):
    pin = {}
    try:
        uid, key, route_hash = signing.loads(
            request.POST.get("choice", ""), salt="window-plan", max_age=3600
        )
        if uid != request.user.pk:
            raise ValueError("This plan belongs to another manager.")
        row = WindowSearch.objects.get(
            pk=key, user=request.user, team=request.user.team
        )
        pin = row.pin
        engine = DecisionEngine(request.user).load(require_current_history=True)
        frame = freeze_window(engine)
        if search_key(frame, row.pin) != row.fingerprint:
            base = (
                current_publications(request.user)
                .only("fingerprint", "prepared_at")
                .first()
            )
            if not base or base.fingerprint != search_key(frame, {}):
                if base:
                    request.session["stale_window"] = [
                        base.pk,
                        base.prepared_at.isoformat(),
                    ]
                queue_window(
                    request.user.pk, request.user.team_id, engine.context, force=True
                )
            raise ValueError(
                "Your forecast changed. Review the refreshed paths before saving."
            )
        edit_plan = editing_window(request, frame)
        choices = row.result["paths"]
        if personal := row.result.get("personal"):
            choices = [personal, *choices]
        route = next((r for r in choices if digest(r) == route_hash), None)
        source_record = None
        if (
            not route
            and (saved := row.result.get("saved"))
            and digest(saved) == route_hash
        ):
            active = selected_decision(request.user, frame["season"], frame["weeks"][0])
            if active and active.fingerprint == row.result.get("saved_fingerprint"):
                route = saved
                source_record = active
        if not route and free_hit_week is not None and not row.pin:
            active = edit_plan or selected_decision(
                request.user, frame["season"], frame["weeks"][0]
            )
            if active and active.fingerprint == route_hash:
                if edit_plan:
                    solver = WindowPlanner(frame)
                    replayed = solver.replay(active.snapshot["window"]["rows"])
                    baseline = solver.replay(row.result["baseline"]["rows"])
                    if replayed and baseline:
                        route = solver.describe(replayed, baseline)
                else:
                    route, _, _ = saved_route(row, active)
                source_record = active
        if not route:
            raise ValueError(
                "The search updated. Review the latest path before saving."
            )
        baseline = row.result["baseline"]

        if free_hit_week is not None:
            action = request.POST.get("action")
            route, editor = free_hit_draft(
                request.POST if action else None,
                frame,
                route,
                baseline,
                free_hit_week,
                engine.club_names,
            )
            if action != "save" or not editor["form"].is_valid():
                return render(
                    request,
                    "pages/free_hit.html",
                    {
                        **editor,
                        "choice": request.POST["choice"],
                        "query": request.GET.urlencode() or urlencode(pin),
                    },
                )
            route_hash = digest(route)

        save_path(
            request.user,
            frame,
            route,
            baseline,
            digest([row.fingerprint, route_hash]),
            engine.model_info(),
            engine.inputs(),
            resume=edit_plan or (source_record if free_hit_week is not None else None),
        )
        messages.success(request, "Transfer and chip plan saved.")
        return redirect("rivals:decisions")
    except (
        signing.BadSignature,
        WindowSearch.DoesNotExist,
        DecisionUnavailable,
        ValueError,
    ) as error:
        messages.error(
            request,
            (
                str(error)
                if isinstance(error, ValueError)
                else "Review your latest plan before saving."
            ),
        )
        return redirect(
            reverse(
                "rivals:decisions",
                query={**(request.GET.dict() or pin), "ahead": 1},
                fragment="window-planner",
            )
        )
