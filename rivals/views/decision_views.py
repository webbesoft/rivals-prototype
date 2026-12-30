import logging
from contextlib import nullcontext
from functools import wraps
from time import perf_counter

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.gzip import gzip_page

from rivals.forms import DecisionInputForm, LineupInputForm
from core.rate_limits import rate_limit
from rivals.services.saved_window import (
    activate_record,
    covers_deadline,
    save_path,
    scheduled_path,
    saved_squad_rows,
    selected_decision,
)
from rivals.services.window_results import published, saved_free_hit_token, saved_route
from rivals.services.planner_presentation import planner_pitch_weeks, saved_pitch_weeks
from rivals.services.ai_credentials import configured
from rivals.models import DecisionRecord, Team, TeamPlanningInput
from rivals.services.decision_engine import (
    DecisionEngine,
    DecisionUnavailable,
    SquadPending,
    digest,
)
from rivals.services.planned_lineup import (
    remap_squad_lineup,
    replace_lineup,
    validate_lineup,
)

logger = logging.getLogger(__name__)


def planner_timing(view):
    @wraps(view)
    def measured(request, *args, **kwargs):
        started = perf_counter()
        response = view(request, *args, **kwargs)
        duration = (perf_counter() - started) * 1000
        response["Server-Timing"] = f"planner;dur={duration:.1f}"
        if duration > 10000:
            logger.warning("Slow planner response: %s %.0fms", request.path, duration)
        return response

    return measured


def report_context(report, user):
    for option in report["options"] + [report["short_term"]]:
        option["save_token"] = signing.dumps(
            {
                "user": user.pk,
                "team": user.team_id,
                "fingerprint": report["fingerprint"],
                "option": option["key"],
            },
            salt="decision",
        )
    return {
        "report": report,
        "planner_weeks": planner_pitch_weeks(report),
        "decision_deadline": parse_datetime(report["deadline"]),
        "decision_prepared": parse_datetime(report["created_at"]),
    }


def saved_transfer_option(engine, saved, opening_lineup=None):
    chosen = saved.snapshot["chosen"]
    if (
        opening_lineup is None
        and saved.snapshot.get("picked_gameweek") == engine.weeks[0]
    ):
        line = chosen["lineups"][0]
        opening_lineup = {k: line[k] for k in ("xi", "captain", "vice")}
    return engine.candidate(
        [(move["out"], move["in"]) for move in chosen["moves"]],
        engine.evaluate(engine.ids),
        transfer_week=chosen.get("deferred_week"),
        opening_lineup=opening_lineup,
    )


def outlook_context(engine, report, manual=None):
    option = manual
    saved = None
    if not option:
        week = report["gameweek"]
        season = engine.context["season"]
        saved = selected_decision(engine.user, season, week)
        if not saved:
            return {}
        if saved.snapshot.get("window"):
            rows = saved_squad_rows(saved)
            frame = None
            warning = ""
            current = False
            free_hit_token = None
            route = saved.snapshot["window"]
            base = published(engine.user)
            if (
                base
                and base.frame["season"] == season
                and base.frame["weeks"][0] == week
            ):
                route, current, warning = saved_route(base, saved)
                frame = base.frame
                if route and current:
                    rows = route["rows"]
                if route:
                    free_hit_token = saved_free_hit_token(base, saved, route, current)
                if not current:
                    warning = ""
            first = next((row for row in rows if row["gameweek"] == week), None)
            baseline = base.result["baseline"]["rows"][0] if current and base else None
            weeks = saved_pitch_weeks(engine, rows, frame)
            return {
                "active_plan": saved,
                "window_outlook": True,
                "active_week": first,
                "window_gain": (
                    sum(row["gain"] for row in rows if row["gameweek"] >= week)
                    if route
                    and not warning
                    and all(row.get("gain") is not None for row in rows)
                    else None
                ),
                "window_end": rows[-1]["gameweek"] if rows else week,
                "active_gain": (
                    first["points"] - baseline["points"]
                    if first
                    and baseline
                    and first.get("points") is not None
                    and not warning
                    else None
                ),
                "free_hit_token": free_hit_token,
                "outlook_at_save_time": not current or bool(warning),
                "route_weeks": weeks,
                "route_warning": (
                    warning
                    if weeks
                    else "Player details for your saved lineup are unavailable."
                ),
            }
        option = saved_transfer_option(engine, saved)
        if not option:
            rows = saved_squad_rows(saved)
            return {
                "active_week": next((r for r in rows if r["gameweek"] == week), None),
                "route_warning": "Your saved route no longer fits the current squad or budget. Revise it in the planner.",
                "active_plan": saved,
                "window_outlook": True,
                "outlook_at_save_time": True,
                "route_weeks": saved_pitch_weeks(engine, rows),
            }
    baseline = engine.evaluate(engine.ids)
    best = report.get("best")
    recommended_weeks = None
    if best and best["key"] != option["key"]:
        recommended_weeks = best.get("weekly") or engine.weekly_comparison(
            best, baseline
        )
    ids = option["ids"]
    lineup = option["lineups"][0]
    if option.get("deferred_week"):
        ids = list(dict.fromkeys([*engine.ids, *ids]))
    else:
        lineup = replace_lineup(lineup, [(m["in"], m["out"]) for m in option["moves"]])
    return {
        "active_plan": saved,
        "route_lineup_form": (
            None
            if saved
            else LineupInputForm(
                engine=engine,
                auto_id="route_lineup_%s",
                initial_lineup=lineup,
            )
        ),
        "gain_weeks": option.get("weekly")
        or engine.weekly_comparison(option, baseline),
        "recommended_weeks": recommended_weeks,
        "outlook_route": option,
        "saved_outlook": not manual,
        "route_weeks": planner_pitch_weeks(
            report, option, engine.player_forecasts(ids)
        ),
    }


def lineup_context(engine, report):
    return {
        "lineup_form": LineupInputForm(
            engine=engine, initial_lineup=report["baseline"]["lineups"][0]
        ),
    }


def planning_record(engine, inputs):
    record, _ = TeamPlanningInput.objects.get_or_create(
        user=engine.user,
        team=engine.team,
        season=engine.context["season"],
        gameweek=engine.context["decision_gameweek"],
        defaults={
            "horizon": inputs["horizon"],
            "strategy": inputs["strategy"],
            "target_league_id": inputs["league_id"],
            "target_rival_id": inputs["rival_id"],
        },
    )
    return record


def update_planning_record(record, values):
    # A single conditional UPDATE also works on SQLite, where row locks are unavailable.
    updated = TeamPlanningInput.objects.filter(
        pk=record.pk,
        updated_at=record.updated_at,
        squad_ids=record.squad_ids,
        planned_lineup=record.planned_lineup,
    ).update(**values, updated_at=timezone.now())
    if updated:
        from rivals.services.window_results import queue_window

        transaction.on_commit(
            lambda: queue_window(record.user_id, record.team_id, force=True)
        )
        record.refresh_from_db()
    return bool(updated)


def lineup_preview_response(
    request,
    engine,
    *,
    template_name="partials/decision_preview.html",
    form=None,
    error=None,
    preview_route=None,
    page_context=None,
):
    report = engine.preview()
    manual = None
    if preview_route and engine.saved.manual_moves:
        draft = engine.candidate(engine.saved.manual_moves, report["baseline"])
        if draft and draft["key"] == preview_route:
            manual = draft
    return render(
        request,
        template_name,
        {
            **(page_context or {}),
            "report": report,
            "form": DecisionInputForm(engine=engine),
            "refresh_comparison": request.method == "POST"
            and form is None
            and not error,
            "planner_weeks": planner_pitch_weeks(report),
            "decision_deadline": parse_datetime(report["deadline"]),
            "lineup_form": form
            or LineupInputForm(
                engine=engine, initial_lineup=report["baseline"]["lineups"][0]
            ),
            "lineup_error": error,
            **(
                outlook_context(engine, report, manual)
                if form is None and not error
                else {}
            ),
        },
    )


def planning_conflict_response(request, engine):
    engine.load()
    return lineup_preview_response(
        request,
        engine,
        error="Your squad or lineup changed while this plan was being saved. Review the current XI and try again. No changes were saved.",
    )


def financial_defaults(engine, data):
    record = engine.saved
    result = {}
    for field in ("free_transfers", "bank"):
        timestamp = f"{field}_recorded_at"
        if field in data["financial_overrides"]:
            result[field] = data["financial_overrides"][field]
            result[timestamp] = timezone.now()
        elif record and getattr(record, field) is not None:
            result[field] = getattr(record, field)
            result[timestamp] = getattr(record, timestamp) or record.updated_at
    prices = dict(record.selling_prices) if record else {}
    markets = dict(record.selling_price_markets) if record else {}
    for pid, price in data["price_overrides"].items():
        prices[pid] = price
        markets[pid] = engine.defaults_service.current_market_price(int(pid))
    result["selling_prices"] = {
        pid: price for pid, price in prices.items() if int(pid) in data["ids"]
    }
    result["selling_price_markets"] = {
        pid: value
        for pid, value in markets.items()
        if pid in result["selling_prices"] and value is not None
    }
    return result


@login_required
@require_GET
@never_cache
@rate_limit("analysis", methods=("GET",))
def summary(request):
    try:
        engine = DecisionEngine(request.user)
        report = engine.report()
        return render(
            request,
            "partials/decision_summary.html",
            {**report_context(report, request.user), **outlook_context(engine, report)},
        )
    except (DecisionUnavailable, ValueError) as error:
        return render(
            request, "partials/decision_summary.html", {"decision_error": str(error)}
        )
    except Exception:
        logger.exception("Decision summary unavailable for user %s", request.user.pk)
        return render(
            request,
            "partials/decision_summary.html",
            {
                "decision_error": "Your transfer outlook is temporarily unavailable. Please try again."
            },
        )


@planner_timing
@login_required
@never_cache
@require_GET
@gzip_page
@rate_limit("analysis", methods=("GET",))
def planner(request, template_name="pages/decisions.html"):
    page_context = {}
    if template_name == "pages/decisions.html":
        from .window_views import window_context

        if any(key in request.GET for key in ("ahead", "move", "chip", "week", "plan")):
            return render(
                request,
                template_name,
                {**window_context(request), "show_window": True, "ahead": True},
            )
        if request.GET.get("lineup") != "1":
            return render(request, template_name, page_context)
    try:
        engine = DecisionEngine(request.user).load()
        return lineup_preview_response(
            request, engine, template_name=template_name, page_context=page_context
        )
    except DecisionUnavailable as error:
        message = str(error)
    except Exception:
        logger.exception("Squad forecast unavailable for user %s", request.user.pk)
        message = "We couldn't prepare your squad forecast. Please try again."
    return render(request, template_name, {**page_context, "decision_error": message})


@login_required
@require_GET
@never_cache
def rival_search(request):
    from rivals.services.gameweek_context_service import GameweekContextService
    from rivals.services.planner_rival_choices import rival_choices

    if request.GET.get("target_league") == "":
        return render(
            request,
            "partials/planner_rival_options.html",
            {
                "choices": rival_choices(Team.objects.none()),
                "selected": "",
            },
        )
    try:
        league_id = int(request.GET.get("target_league", ""))
    except (ValueError, TypeError):
        return HttpResponseBadRequest("Choose a mini-league first.")
    if not request.user.customminileagues.filter(
        mini_league_id=league_id, active=True, mini_league__active=True
    ).exists():
        return HttpResponseBadRequest("Choose one of your active mini-leagues.")
    season = GameweekContextService.cached().get("season")
    if not season:
        return HttpResponseBadRequest(
            "Current season is unavailable. Please try again."
        )
    rivals = Team.objects.filter(
        mini_league_teams__mini_league_id=league_id,
        mini_league_teams__season=season,
    ).exclude(pk=request.user.team_id)
    return render(
        request,
        "partials/planner_rival_options.html",
        {
            "choices": rival_choices(
                rivals,
                search=request.GET.get("rival_search", ""),
                selected=request.GET.get("target_rival"),
            ),
            "selected": request.GET.get("target_rival", ""),
        },
    )


def edited_option(engine, edit_plan, report, moves):
    due = edit_plan.snapshot["chosen"].get("deferred_week")
    if not moves or not due:
        return report["manual"] or report["baseline"]
    option = engine.candidate(moves, engine.evaluate(engine.ids), transfer_week=due)
    if not option:
        raise ValueError(
            f"The transfers do not fit GW{due}. Review the players and forecast window."
        )
    return option


def save_edited_transfer(engine, edit_plan, report, option, *, picked=False):
    if engine.context["next_deadline"] <= timezone.now():
        raise DecisionUnavailable(
            "The deadline has passed. Open the planner for the next gameweek."
        )
    updated_snapshot = {"report": report, "chosen": option}
    if picked:
        updated_snapshot["picked_gameweek"] = report["gameweek"]
    # Preserve a past deadline's frozen lineup when editing a deferred move.
    if edit_plan.gameweek < report["gameweek"]:
        identity = [report["fingerprint"], option["key"]]
        if picked:
            identity.append(option["lineups"][0])
        record, _ = DecisionRecord.objects.get_or_create(
            user=engine.user,
            fingerprint=digest(identity),
            defaults={
                "team": engine.team,
                "season": report["season"],
                "gameweek": report["gameweek"],
                "snapshot": updated_snapshot,
            },
        )
    else:
        prior = dict(edit_plan.snapshot)
        versions = list(prior.pop("revisions", []))
        versions.append(
            {"fingerprint": edit_plan.fingerprint, "status": edit_plan.status, **prior}
        )
        updated_snapshot.update(revisions=versions, saved_at=timezone.now().isoformat())
        updated = DecisionRecord.objects.filter(
            pk=edit_plan.pk, fingerprint=edit_plan.fingerprint
        ).update(
            snapshot=updated_snapshot,
            status="planned",
            fingerprint=digest(
                [
                    edit_plan.pk,
                    edit_plan.fingerprint,
                    report["fingerprint"],
                    option["key"],
                ]
            ),
        )
        if not updated:
            raise DecisionUnavailable("This plan changed. Reopen it from Saved plans.")
        record = edit_plan
    activate_record(record, report["gameweek"])


@planner_timing
@login_required
@never_cache
@gzip_page
@rate_limit("analysis", methods=("GET", "POST"))
def workspace(request):
    if request.method not in ("GET", "POST"):
        return HttpResponseBadRequest("Use the transfer planner to review your squad.")
    try:
        engine = DecisionEngine(request.user).load()
        params = request.POST if request.method == "POST" else request.GET
        edit_plan = None
        if "plan" in params:
            if (
                not params["plan"].isascii()
                or not params["plan"].isdecimal()
                or len(params["plan"]) > 19
            ):
                raise Http404
            edit_plan = get_object_or_404(
                DecisionRecord, pk=params["plan"], user=request.user, team=engine.team
            )
            if (
                edit_plan.season != engine.context["season"]
                or edit_plan.snapshot.get("window")
                or not covers_deadline(edit_plan, engine.context["decision_gameweek"])
            ):
                raise DecisionUnavailable(
                    "This plan no longer covers the next deadline. Open Saved plans to choose another."
                )
            current_inputs = engine.inputs()
            engine.prepare(current_inputs)
            edit_state = digest(
                [
                    edit_plan.fingerprint,
                    current_inputs,
                    engine.source_hash,
                    engine.forecast.cache_identity,
                    engine.chip_usage(),
                ]
            )

            def edit_response(form, preview=None):
                context = {
                    "form": form,
                    "editor_form": form,
                    "edit_plan": edit_plan,
                    "edit_state": edit_state,
                    "edit_preview": preview,
                }
                template = (
                    "partials/decision_form.html"
                    if request.headers.get("HX-Request") == "true"
                    else "pages/decisions.html"
                )
                return render(request, template, context)

        results_only = request.method == "GET" and request.GET.get("results") == "1"
        if request.method == "GET" and request.GET.get("editor") == "1":
            form = DecisionInputForm(engine=engine, edit_plan=edit_plan)
            if edit_plan:
                return edit_response(form)
            if request.headers.get("HX-Request") != "true":
                return render(request, "pages/decisions.html", {"editor_form": form})
            return render(
                request,
                "partials/decision_form.html",
                {"form": form},
            )
        defer_editor = (
            request.method == "GET"
            and request.headers.get("HX-Request") == "true"
            and request.GET.keys() <= {"retry"}
        )
        form = (
            None
            if results_only or defer_editor
            else DecisionInputForm(
                request.POST if request.method == "POST" else None, engine=engine
            )
        )
        report = None
        if (
            edit_plan
            and request.method == "POST"
            and (
                params.get("revision") != edit_plan.fingerprint
                or params.get("edit_state") != edit_state
            )
        ):
            raise DecisionUnavailable(
                "The plan or forecast changed. Reopen the plan from Saved plans to review it."
            )
        if request.method == "POST" and form is not None and form.is_valid():
            data = form.cleaned_data
            original = engine.inputs()
            inputs = {
                "ids": data["ids"],
                "sales": data["sales"],
                "confirmed": data["squad_confirmed"],
                "bank": int(data["bank"] * 10) if data["bank"] is not None else None,
                "free_transfers": data["free_transfers"],
                "horizon": data["horizon"],
                "strategy": data["strategy"],
                "league_id": (
                    data["target_league"].pk if data["target_league"] else None
                ),
                "rival_id": data["target_rival"].pk if data["target_rival"] else None,
                "manual": data["manual"],
                "lineup": remap_squad_lineup(
                    original["lineup"], original["ids"], data["ids"], engine.players
                ),
            }
            try:
                report = engine.report(inputs)
                if edit_plan:
                    option = edited_option(engine, edit_plan, report, data["manual"])
                    if params.get("edit_action") != "save":
                        return edit_response(form, option)
            except ValueError as error:
                form.add_error(None, str(error))
            else:
                with transaction.atomic() if edit_plan else nullcontext():
                    record = planning_record(engine, inputs)
                    if (
                        edit_plan
                        and engine.saved
                        and engine.saved.updated_at != record.updated_at
                    ):
                        raise DecisionUnavailable(
                            "Your squad or plan changed. Reopen the plan from Saved plans."
                        )
                    current_ids = record.squad_ids or engine.public_ids
                    if set(current_ids) != set(original["ids"]):
                        return planning_conflict_response(request, engine)
                    engine.saved = record
                    values = {
                        **financial_defaults(engine, data),
                        "squad_ids": data["ids"],
                        "squad_confirmed": data["squad_confirmed"],
                        "horizon": data["horizon"],
                        "strategy": data["strategy"],
                        "target_league": data["target_league"],
                        "target_rival": data["target_rival"],
                        "manual_moves": data["manual"],
                    }
                    if set(data["ids"]) != set(original["ids"]):
                        latest_lineup = record.planned_lineup
                        try:
                            validate_lineup(latest_lineup, current_ids, engine.players)
                        except (ValueError, KeyError):
                            latest_lineup = {}
                        values["planned_lineup"] = remap_squad_lineup(
                            latest_lineup, current_ids, data["ids"], engine.players
                        )
                    if not update_planning_record(record, values):
                        return planning_conflict_response(request, engine)
                    engine.__dict__.pop("default_values", None)
                    report = engine.report()
                    if edit_plan:
                        save_edited_transfer(
                            engine,
                            edit_plan,
                            report,
                            edited_option(engine, edit_plan, report, data["manual"]),
                        )
                        messages.success(request, "Plan saved and active.")
                        if request.headers.get("HX-Request") == "true":
                            return HttpResponse(
                                headers={"HX-Redirect": reverse("rivals:decisions")}
                            )
                        return redirect("rivals:decisions")
        elif request.method == "GET":
            report = engine.report()
        if edit_plan and request.method == "POST":
            return edit_response(form)
        context: dict = {
            "form": form,
            "ai_enabled": configured(),
            "results_only": results_only,
        }
        if report:
            context.update(report_context(report, request.user))
            context.update(lineup_context(engine, report))
            manual = None
            if report["manual"] and (
                request.method == "POST"
                or request.GET.get("preview_route") == report["manual"]["key"]
            ):
                manual = next(
                    o for o in report["options"] if o["key"] == report["manual"]["key"]
                )
            context.update(outlook_context(engine, report, manual))
            shown = context.get("outlook_route") or report["best"]
            context["plan_captain"] = engine.name(shown["lineups"][0]["captain"])
        full_page = (
            request.GET.get("page") == "1"
            and request.headers.get("HX-Request") != "true"
        )
        response = render(
            request,
            "pages/decisions.html" if full_page else "partials/decision_workspace.html",
            {**context, "full_workspace": full_page},
        )
        if request.method == "POST" and report:
            response["HX-Trigger"] = "planning-updated"
        return response
    except Http404:
        raise
    except SquadPending as error:
        retry = request.GET.get("retry", "0")
        if (
            request.method == "GET"
            and request.headers.get("HX-Request") == "true"
            and request.GET.keys() <= {"retry"}
            and retry in ("0", "1", "2")
        ):
            return render(
                request,
                "partials/decision_workspace.html",
                {"squad_retry": int(retry) + 1},
            )
        message = str(error)
    except DecisionUnavailable as error:
        message = str(error)
    except Exception:
        logger.exception("Decision workspace unavailable for user %s", request.user.pk)
        message = "We couldn't prepare your plan. Please try again."
    editing_failed = "plan" in request.GET or "plan" in request.POST
    full_page = request.headers.get("HX-Request") != "true" and (
        editing_failed or request.GET.get("page") == "1"
    )
    return render(
        request,
        "pages/decisions.html" if full_page else "partials/decision_workspace.html",
        {"decision_error": message, "editing_failed": editing_failed},
    )


def save_base_lineup(engine, lineup):
    inputs = engine.inputs()
    engine.validate_squad(inputs["ids"], holding=True)
    record = planning_record(engine, inputs)
    if set(record.squad_ids or engine.public_ids) != set(inputs["ids"]):
        return None
    values = {"planned_lineup": lineup}
    for amount, timestamp in (
        ("bank", "bank_recorded_at"),
        ("free_transfers", "free_transfers_recorded_at"),
    ):
        if getattr(record, amount) is not None and getattr(record, timestamp) is None:
            values[timestamp] = record.updated_at
    if not update_planning_record(record, values):
        return None
    return record


@planner_timing
@login_required
@require_POST
@never_cache
@gzip_page
@rate_limit("analysis", methods=("POST",))
def update_lineup(request):
    try:
        engine = DecisionEngine(request.user).load()
        form = LineupInputForm(request.POST, engine=engine)
        if not form.is_valid():
            return lineup_preview_response(request, engine, form=form)
        record = save_base_lineup(engine, form.cleaned_data["lineup"])
        if record is None:
            return planning_conflict_response(request, engine)
    except (DecisionUnavailable, ValueError) as error:
        return render(
            request, "partials/decision_workspace.html", {"decision_error": str(error)}
        )
    engine.saved = record
    try:
        response = lineup_preview_response(
            request, engine, preview_route=request.POST.get("preview_route")
        )
        response["HX-Trigger"] = "planning-updated"
        return response
    except Exception:
        logger.exception(
            "Could not refresh the pitch after saving the lineup for user %s",
            request.user.pk,
        )
        return render(
            request,
            "partials/decision_workspace.html",
            {
                "decision_error": "Your lineup was saved. Reload the planner to refresh your forecast."
            },
        )


@login_required
@require_POST
@never_cache
def save_decision(request):
    try:
        token = signing.loads(
            request.POST.get("choice", ""), salt="decision", max_age=3600
        )
        if token["user"] != request.user.pk or token["team"] != request.user.team_id:
            raise signing.BadSignature("Different manager")
        report = DecisionEngine(request.user).report()
        if report["fingerprint"] != token["fingerprint"]:
            raise ValueError(
                "Your options have changed. Review your latest plan before saving."
            )
        option = next(
            (
                item
                for item in report["options"] + [report["short_term"]]
                if item["key"] == token["option"]
            ),
            None,
        )
        if not option:
            raise ValueError("Review your latest options before saving.")
        if any(m.get("gameweek") for m in option["moves"]):
            save_path(
                request.user,
                report,
                scheduled_path(report, option),
                scheduled_path(report, report["baseline"]),
                digest([report["fingerprint"], option["key"]]),
                report["model"],
                report["inputs"],
            )
        else:
            with transaction.atomic():
                record, _ = DecisionRecord.objects.get_or_create(
                    user=request.user,
                    fingerprint=digest([report["fingerprint"], option["key"]]),
                    defaults={
                        "team": request.user.team,
                        "season": report["season"],
                        "gameweek": report["gameweek"],
                        "snapshot": {"report": report, "chosen": option},
                    },
                )
                activate_record(record)
        messages.success(
            request,
            "Plan saved and active.",
        )
        return redirect("rivals:decisions")
    except (signing.BadSignature, ValueError, KeyError) as error:
        messages.error(
            request,
            (
                str(error)
                if isinstance(error, ValueError)
                and not isinstance(error, signing.BadSignature)
                else "Please review your plan again before saving."
            ),
        )
    except Exception:
        logger.exception("Could not save decision for user %s", request.user.pk)
        messages.error(request, "We couldn't save your plan. Please try again.")
    return redirect("rivals:decisions.journal")


@login_required
@require_POST
def select_decision(request, decision_id):
    record = get_object_or_404(
        DecisionRecord, pk=decision_id, user=request.user, team=request.user.team
    )
    try:
        engine = DecisionEngine(request.user).load(
            require_current_history=bool(record.snapshot.get("window"))
        )
        week = engine.context["decision_gameweek"]
        if record.season != engine.context["season"]:
            raise ValueError("Choose a plan for the upcoming deadline.")
        if record.snapshot.get("window"):
            from rivals.services.window_planner import WindowPlanner, freeze_window

            frame = freeze_window(engine)
            selected = record.snapshot["window"]
            revision = request.POST.get("revision", record.fingerprint)
            if revision != record.fingerprint:
                selected = next(
                    (
                        r["window"]
                        for r in record.snapshot.get("revisions", [])
                        if r["fingerprint"] == revision
                    ),
                    None,
                )
            if not selected or not any(r["gameweek"] == week for r in selected["rows"]):
                raise ValueError(
                    "Choose a saved path that covers the upcoming deadline."
                )
            solver = WindowPlanner(frame)
            route = solver.replay(selected["rows"])
            if not route:
                raise ValueError(
                    "This plan no longer fits your squad, chips or budget."
                )
            if (
                revision == record.fingerprint
                and week == selected["rows"][0]["gameweek"]
            ):
                activate_record(record, week)
            else:
                baseline = solver.search(hold=True)[0]
                updated = solver.describe(route, baseline)
                save_path(
                    request.user,
                    frame,
                    updated,
                    solver.describe(baseline, baseline),
                    digest([frame, updated]),
                    engine.model_info(),
                    engine.inputs(),
                    resume=record,
                )
            messages.success(request, f"Your saved path is active from GW{week}.")
            return redirect("rivals:decisions")
        if not covers_deadline(record, week):
            raise ValueError("Choose a plan for the upcoming deadline.")
        engine.prepare(engine.inputs())
        moves = [(m["out"], m["in"]) for m in record.snapshot["chosen"]["moves"]]
        if not engine.candidate(
            moves,
            engine.evaluate(engine.ids),
            transfer_week=record.snapshot["chosen"].get("deferred_week"),
        ):
            raise ValueError("This route no longer fits your squad or budget.")
        activate_record(record, week)
        messages.success(request, "Your outlook now uses this saved plan.")
        return redirect("rivals:decisions")
    except (DecisionUnavailable, ValueError, KeyError) as error:
        messages.error(request, str(error))
        return redirect("rivals:decisions.journal")


@login_required
@never_cache
def journal(request):
    from rivals.services.gameweek_context_service import GameweekContextService

    upcoming = GameweekContextService.cached()
    week = upcoming.get("decision_gameweek")
    records = DecisionRecord.objects.filter(user=request.user)
    rows = Paginator(records, 10).get_page(request.GET.get("page"))
    active = (
        selected_decision(request.user, upcoming.get("season"), week) if week else None
    )
    for record in rows:
        record.is_active = bool(active and active.pk == record.pk)
        record.review_weeks = journal_review_weeks(record)
        record.reviewed_count = sum(w["reviewed"] for w in record.review_weeks)
        record.revised_at = (
            parse_datetime(record.snapshot["saved_at"])
            if record.snapshot.get("revisions")
            else None
        )
        window = record.snapshot.get("window")
        record.can_select_transfer = bool(
            not window
            and week
            and record.team_id == request.user.team_id
            and record.season == upcoming.get("season")
            and covers_deadline(record, week)
        )
        if (
            window
            and week
            and record.team_id == request.user.team_id
            and record.season == upcoming.get("season")
        ):
            record.can_edit_window = covers_deadline(record, week)
            versions = [
                *record.snapshot.get("revisions", []),
                {
                    "fingerprint": record.fingerprint,
                    "window": window,
                    "status": record.status,
                },
            ]
            record.available_versions = [
                {
                    "number": number,
                    "fingerprint": version["fingerprint"],
                    "status": version.get("status"),
                    "first": version["window"]["rows"][0],
                    "last": version["window"]["rows"][-1]["gameweek"],
                }
                for number, version in reversed(list(enumerate(versions, 1)))
                if any(row["gameweek"] == week for row in version["window"]["rows"])
            ]
    stats = records.aggregate(
        total=Count("pk"),
        followed=Count("pk", filter=Q(status="acted")),
        complete=Count("pk", filter=Q(outcomes__complete=True)),
    )
    return render(
        request,
        "pages/decision_journal.html",
        {
            "decisions": rows,
            "journal_stats": stats,
            "upcoming": upcoming,
        },
    )


def journal_review_weeks(record):
    weeks = []
    results = record.outcomes.get("weeks", {})
    for gameweek in record.snapshot.get("report", {}).get("weeks", []):
        scores = results.get(str(gameweek))
        weeks.append(
            {
                "gameweek": gameweek,
                "reviewed": scores is not None,
                "hold": scores["hold"] if scores else None,
                "plan": scores["plan"] if scores else None,
                "gain": scores["plan"] - scores["hold"] if scores else None,
            }
        )
    scale = (
        max((abs(w["gain"]) for w in weeks if w["gain"] is not None), default=0) or 1
    )
    for week in weeks:
        week["bar_width"] = (
            round(abs(week["gain"]) / scale * 50, 2) if week["gain"] is not None else 0
        )
    return weeks


@login_required
@require_POST
@transaction.atomic
def journal_status(request, decision_id):
    record = get_object_or_404(DecisionRecord, pk=decision_id, user=request.user)
    status = request.POST.get("status")
    if status == "acted":
        window = record.snapshot.get("window")
        week = window["rows"][0]["gameweek"] if window else record.gameweek
        plans = DecisionRecord.objects.filter(
            user_id=record.user_id, team_id=record.team_id, season=record.season
        )
        plans.filter(
            Q(snapshot__window__rows__0__gameweek=week)
            | Q(snapshot__window__isnull=True, gameweek=week)
        ).exclude(pk=record.pk).exclude(status="skipped").update(status="skipped")

        # A rolling plan can also contain an earlier choice for this deadline.
        for plan in plans.filter(
            gameweek__lte=week,
            snapshot__window__rows__0__gameweek__gte=week,
            snapshot__revisions__0__isnull=False,
        ).only("snapshot"):
            alternatives = [
                r
                for r in plan.snapshot["revisions"]
                if r["window"]["rows"][0]["gameweek"] == week
                and r.get("status") != "skipped"
            ]
            if alternatives:
                for revision in alternatives:
                    revision["status"] = "skipped"
                plan.save(update_fields=["snapshot"])

    if status in {"planned", "acted", "held", "skipped"}:
        record.status = status
        record.save(update_fields=["status"])
    return redirect("rivals:decisions.journal")


@login_required
@require_GET
@never_cache
@rate_limit("analysis", methods=("GET",))
def player_comparison(request, outgoing, incoming=None):
    from rivals.services.transfer_evidence import comparison

    try:
        engine = DecisionEngine(request.user).load()
        if outgoing not in engine.players or (
            incoming is not None
            and (
                incoming not in engine.players
                or engine.players[outgoing]["element_type"]
                != engine.players[incoming]["element_type"]
            )
        ):
            return HttpResponseBadRequest("Choose two players in the same position.")
        engine.prepare(engine.inputs())
        profiles = comparison(engine, outgoing, incoming)
        return render(
            request,
            "pages/player_comparison.html",
            {
                "profiles": profiles,
                "axis_rows": list(
                    zip(*(profile["axes"] for profile in profiles), strict=True)
                ),
            },
        )
    except DecisionUnavailable as error:
        return render(request, "pages/player_comparison.html", {"error": str(error)})
