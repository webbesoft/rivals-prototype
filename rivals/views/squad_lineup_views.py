"""The owner's editable lineup for the next deadline."""

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from core.rate_limits import rate_limit
from rivals.forms import LineupInputForm
from rivals.models import TeamPlanningInput
from rivals.services.decision_engine import DecisionEngine, digest
from rivals.services.planner_presentation import planner_pitch_weeks
from rivals.services.saved_window import revise_window_xi, save_path, selected_decision
from rivals.services.window_planner import FREE_HIT
from .decision_views import (
    outlook_context,
    save_base_lineup,
    saved_transfer_option,
    save_edited_transfer,
)
from .team_views import team_show

logger = logging.getLogger(__name__)


def pitch_context(engine):
    report = engine.preview()
    outlook = outlook_context(engine, report)
    active = outlook.get("active_plan")
    week = report["gameweek"]
    row = outlook.get("active_week")
    option = outlook.get("outlook_route")
    if option:
        row = {
            **option["lineups"][0],
            "ids": engine.ids if option["deferred_week"] else option["ids"],
            "moves": [] if option["deferred_week"] else option["moves"],
        }
    weeks = outlook.get("route_weeks", []) if active else planner_pitch_weeks(report)
    context = {
        **outlook,
        "active_week": row,
        "squad_pitch": True,
        "report": report,
        "planner_weeks": weeks[:1],
        "window_pitch": bool(active),
        "decision_deadline": parse_datetime(report["deadline"]),
    }
    if active and active.snapshot.get("window") and row and row["chip"] != FREE_HIT:
        outgoing = {move["out"] for move in row["moves"]}
        incoming = {move["in"] for move in row["moves"]}
        if set(row["ids"]) != (set(engine.ids) - outgoing) | incoming:
            context.update(
                planner_weeks=planner_pitch_weeks(report)[:1],
                active_week=None,
                window_pitch=False,
                route_warning="Showing your current squad. Review your saved plan because it no longer matches your players.",
            )
            return context
    if not weeks or (active and (outlook.get("route_warning") or not row)):
        return context
    line = row or report["baseline"]["lineups"][0]
    squad = row["ids"] if row else engine.ids
    # Earlier saved windows recorded only the captain.
    vice = line.get("vice") or max(
        (p for p in line["xi"] if p != line["captain"]),
        key=lambda p: (engine.projections[p][week], -p),
    )
    for group in weeks[0]["rows"]:
        for player in group["players"]:
            player["is_vice_captain"] = player["id"] == vice
            player["is_captain"] = player["id"] == line["captain"]
    context["lineup_form"] = LineupInputForm(
        engine=engine,
        initial_lineup={**line, "vice": vice},
        plan_squad=squad if active else None,
    )
    context["squad_revision"] = digest(
        [
            engine.team.pk,
            engine.context["season"],
            week,
            sorted(squad),
            (active.pk, active.fingerprint) if active else engine.planned_lineup,
            str(engine.saved.updated_at) if engine.saved else None,
        ]
    )
    return context


def load_pitch(user):
    try:
        return pitch_context(DecisionEngine(user).load())
    except ValueError as error:
        return {"pitch_error": str(error)}
    except Exception:
        logger.exception("Next lineup unavailable for user %s", user.pk)
        return {
            "pitch_error": "Your next XI is temporarily unavailable. Reload to try again."
        }


def save_xi(engine, data, context):
    active = context.get("active_plan")
    current_form = context.get("lineup_form")
    if not current_form or data.get("squad_revision") != context["squad_revision"]:
        raise ValueError(
            "Your squad or plan changed. Review the current XI before saving."
        )
    form = LineupInputForm(
        data,
        engine=engine,
        initial_lineup={},
        plan_squad=current_form.squad if active else None,
    )
    if not form.is_valid():
        raise ValueError(
            " ".join(
                str(message) for errors in form.errors.values() for message in errors
            )
        )
    lineup = form.cleaned_data["lineup"]
    expected_update = engine.saved.updated_at if engine.saved else None
    if active:
        if active.snapshot.get("window"):
            engine.load(require_current_history=True)
            if (engine.context["season"], engine.context["decision_gameweek"]) != (
                form.cleaned_data["season"],
                form.cleaned_data["gameweek"],
            ):
                raise ValueError(
                    "The deadline has changed. Reload before choosing your XI."
                )
            frame, route, hold = revise_window_xi(
                engine, active, current_form.squad, lineup
            )
        else:
            report = engine.report()
            option = saved_transfer_option(engine, active, lineup)
            if option is None:
                raise ValueError(
                    "Your saved transfers no longer fit. Review transfers before editing your XI."
                )
    with transaction.atomic():
        if engine.context["next_deadline"] <= timezone.now():
            raise ValueError(
                "The deadline has passed. Open the next gameweek to edit your XI."
            )
        latest = selected_decision(
            engine.user, engine.context["season"], engine.context["decision_gameweek"]
        )
        current_input = (
            TeamPlanningInput.objects.filter(
                user=engine.user,
                team=engine.team,
                season=engine.context["season"],
                gameweek=engine.context["decision_gameweek"],
            )
            .values_list("updated_at", flat=True)
            .first()
        )
        if ((latest.pk, latest.fingerprint) if latest else None) != (
            (active.pk, active.fingerprint) if active else None
        ) or current_input != expected_update:
            raise ValueError(
                "Your squad or plan changed. Review the current XI before saving."
            )
        if active and active.snapshot.get("window"):
            save_path(
                engine.user,
                frame,
                route,
                hold,
                digest([frame, route]),
                engine.model_info(),
                engine.inputs(),
                resume=active,
            )
        elif active:
            save_edited_transfer(engine, active, report, option, picked=True)
        elif save_base_lineup(engine, lineup) is None:
            raise ValueError("Your squad changed. Review the current XI before saving.")


@login_required
@require_http_methods(["GET", "POST"])
@never_cache
@rate_limit("analysis", methods=("GET", "POST"))
def next_xi(request):
    if not request.user.team_id:
        return redirect("rivals:dashboard")
    error = None
    saved = False
    if request.method == "POST":
        try:
            engine = DecisionEngine(request.user).load()
            save_xi(engine, request.POST, pitch_context(engine))
            saved = True
        except ValueError as exc:
            error = str(exc)
    context = {**load_pitch(request.user), "lineup_error": error, "lineup_saved": saved}
    if request.headers.get("HX-Request") == "true":
        return render(request, "partials/squad_next_xi.html", context)
    if saved:
        messages.success(request, "Lineup saved to RivalSpy.")
        return redirect("rivals:teams.next_xi")
    return team_show(request, request.user.team_id, next_pitch=context)
