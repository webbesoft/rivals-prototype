import logging
import socket

from background_task import background
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from rivals.models import MiniLeague, SyncState, Team, TrackedTeam, UserMiniLeague
from rivals.services.decision_engine import SquadPending
from rivals.services.fpl_api_service import FplApiService
from rivals.services.gameweek_context_service import GameweekContextService

logger = logging.getLogger(__name__)


def check_refresh_owner(state):
    if (
        not SyncState.objects.select_for_update()
        .filter(pk=state.pk, generation=state.generation, status="running")
        .exists()
    ):
        raise RuntimeError("Refresh lease superseded")


@background(schedule=0)
def refresh_resource(key, generation, squad_waits=0):
    now = timezone.now()
    claimed = SyncState.objects.filter(
        key=key, generation=generation, status="queued"
    ).update(
        status="running",
        last_attempt_at=now,
        lease_until=now + timezone.timedelta(minutes=15),
    )
    if not claimed:
        return
    state = SyncState.objects.filter(
        key=key, generation=generation, status="running"
    ).first()
    if state is None:
        return
    try:
        continuation = {}
        try:
            payload = ingest(state)
        except SquadPending:
            # After three short waits, use the normal error backoff for a stalled fetch.
            if state.kind != "window_plan" or squad_waits >= 3:
                raise
            payload = None
            continuation["squad_waits"] = squad_waits + 1
        if (
            state.kind in ("forecast_study", "rivals_team", "rivals_team_study")
            and payload is not None
            and payload.get("captured") is False
        ):
            SyncState.objects.filter(
                pk=state.pk, generation=generation, status="running"
            ).update(
                status="pending",
                lease_until=None,
                failures=0,
                error="",
                next_attempt_at=None,
            )
            return
        if payload is None:
            # Checkpoint and continuation are separate from successful publication.
            # Queue insertion and lease handoff commit together.
            with transaction.atomic():
                continued = SyncState.objects.filter(
                    pk=state.pk, generation=generation, status="running"
                ).update(
                    status="queued",
                    generation=generation + 1,
                    failures=0,
                    error="",
                    next_attempt_at=None,
                    lease_until=timezone.now() + timezone.timedelta(minutes=15),
                )
                if continued:
                    refresh_resource(key, generation + 1, schedule=5, **continuation)
            return
    except Exception:
        # A bounded, generic error is sufficient for users; detailed trace stays in logs.
        logger.exception("FPL refresh failed for %s", key)
        failures = state.failures + 1
        SyncState.objects.filter(pk=state.pk, generation=generation).update(
            status="error",
            failures=failures,
            error="Refresh failed; saved data retained.",
            next_attempt_at=timezone.now()
            + timezone.timedelta(seconds=min(3600, 60 * 2 ** min(failures - 1, 6))),
            lease_until=None,
        )
        return
    context = (
        GameweekContextService.derive(payload["events"], payload["fixtures"])
        if state.kind == "context"
        else GameweekContextService.cached()
    )
    payload.setdefault(
        "stamp", f'{context.get("season")}:{context.get("scoring_gameweek")}'
    )
    from rivals.services.fpl_snapshot_service import publish_snapshots

    with transaction.atomic():
        owner = (
            SyncState.objects.select_for_update()
            .filter(pk=state.pk, generation=generation, status="running")
            .first()
        )
        if not owner:
            return
        publish_snapshots(payload.pop("_snapshots", {}))
        if state.kind == "context":
            from rivals.services.achievement_service import publish_events

            publish_events(context["season"], payload["events"])
        SyncState.objects.filter(pk=state.pk, generation=generation).update(
            status="ok",
            last_success_at=timezone.now(),
            failures=0,
            error="",
            next_attempt_at=None,
            lease_until=None,
            payload=payload,
        )
        team_kinds = ("profile", "history", "transfers")
        if state.kind in team_kinds:
            # Team syncs are split across jobs; keep the shared timestamp at
            # the oldest successful resource once the whole team is current.
            success_times = list(
                SyncState.objects.filter(
                    key__in=[f"{kind}:{state.object_id}" for kind in team_kinds],
                    status="ok",
                    payload__stamp=payload["stamp"],
                    last_success_at__isnull=False,
                ).values_list("last_success_at", flat=True)
            )
            if len(success_times) == len(team_kinds):
                synced_at = min(success_times)
                Team.objects.filter(
                    Q(last_synced_at__isnull=True) | Q(last_synced_at__lt=synced_at),
                    pk=state.object_id,
                ).update(last_synced_at=synced_at)
        if state.kind in ("profile", "history", "squad", "league", "league_page"):
            from rivals.services.achievement_service import queue_achievement_followups

            transaction.on_commit(
                lambda: queue_achievement_followups(
                    state.kind, state.object_id, context["season"]
                ),
                robust=True,
            )


def ingest(state):
    api = FplApiService()
    api.TIMEOUT = 5
    if state.kind == "context":
        bootstrap = api.fetch_bootstrap_static(force_refresh=True)
        if not bootstrap or not bootstrap.get("events"):
            raise RuntimeError("FPL events unavailable")
        fixtures = api.fetch_fixtures_data(force_refresh=True)
        if fixtures is None:
            raise RuntimeError("FPL fixtures unavailable")
        context = GameweekContextService.derive(bootstrap["events"], fixtures)
        if not context["season"]:
            raise RuntimeError("FPL deadlines unavailable")
        from django.core.cache import cache

        cache.set(api.SEASON_CACHE_KEY, context["season"], api.SEASON_CACHE_TIMEOUT)
        return {
            "events": bootstrap["events"],
            "fixtures": fixtures,
            "_snapshots": {"bootstrap": bootstrap, "fixtures": fixtures},
        }
    context = GameweekContextService.cached()
    if context["stale"] or not context["season"]:
        raise RuntimeError("Fresh season context required before ingestion")
    if state.kind.startswith("rivals_team"):
        from rivals.services import rivals_team

        guard = lambda: check_refresh_owner(state)
        if state.kind == "rivals_team_review":
            rivals_team.settle(api, guard)
        else:
            row = rivals_team.publish(guard)
            if row is None:
                return {"captured": False}
            if state.kind == "rivals_team_study":
                rivals_team.study_week(row, guard)
                rivals_team.collect_scout(row, guard)
                row.refresh_from_db(fields=["comparisons"])
                if (
                    not {
                        rivals_team.best_xi_study.VERSION,
                        "fixture-difficulty",
                        "scout",
                    }
                    <= row.comparisons.keys()
                ):
                    return {"captured": False}
        return {}
    if state.kind == "window_plan":
        from rivals.services.window_results import compute_window

        return compute_window(state.object_id, lambda: check_refresh_owner(state))
    if state.kind == "achievements":
        from rivals.services.achievement_service import evaluate_team

        return evaluate_team(
            Team.objects.get(pk=state.object_id),
            context["season"],
            publication_guard=lambda: check_refresh_owner(state),
        )
    if state.kind == "decisions":
        from rivals.services.decision_review_service import review_decisions

        return {"reviewed": review_decisions(api)}
    if state.kind in ("forecast_study", "forecast_sources", "forecast_labels"):
        from rivals.services.forecast_study import sources, worker

        guard = lambda: check_refresh_owner(state)
        if state.kind == "forecast_study":
            return {"captured": worker.capture(context, guard)}
        source = FplApiService(snapshot_only=True)
        bootstrap = source.fetch_bootstrap_static()
        if (
            not bootstrap
            or GameweekContextService.derive(bootstrap["events"])["season"]
            != context["season"]
        ):
            raise RuntimeError("Published study origin is unavailable")
        if state.kind == "forecast_labels":
            return {
                "reviewed": worker.collect_labels(
                    api,
                    bootstrap,
                    context["season"],
                    guard,
                    fixtures=source.fetch_fixtures_data() or [],
                )
            }
        return sources.collect(
            context["season"],
            bootstrap["teams"],
            source.fetch_fixtures_data() or [],
            guard,
        )
    if state.kind == "forecasts":
        from rivals.services.gameweek_forecast_service import (
            prepare_forecast,
            publish_forecast,
        )
        from rivals.services.forecast_history_service import read_histories

        from rivals.models import FplSnapshot

        # Read both payloads and their publication times in one database snapshot.
        now = timezone.now()
        snapshots = {
            r.key: r
            for r in FplSnapshot.objects.filter(
                key__in=("bootstrap", "fixtures"),
                updated_at__lte=now,
                expires_at__gt=now,
            )
        }
        if not {"bootstrap", "fixtures"} <= snapshots.keys():
            raise RuntimeError("Published forecast sources unavailable")
        bootstrap, fixtures = (
            snapshots["bootstrap"].payload,
            snapshots["fixtures"].payload,
        )
        season = GameweekContextService.derive(bootstrap.get("events", []))["season"]
        if season != context["season"]:
            raise RuntimeError("Forecast source season changed")
        times = {k: r.updated_at.isoformat() for k, r in snapshots.items()}
        prepared = prepare_forecast(
            bootstrap,
            fixtures,
            histories=read_histories(season, fixtures=fixtures, source_times=times),
        )
        if prepared:
            prepared["frame"]["source_times"] = times
        return {
            "captured": publish_forecast(
                prepared, publication_guard=lambda: check_refresh_owner(state)
            )
        }
    if state.kind == "forecast_reviews":
        from rivals.services.gameweek_forecast_service import review_forecasts

        return {
            "reviewed": review_forecasts(
                api, publication_guard=lambda: check_refresh_owner(state)
            )
        }
    if state.kind == "forecast_histories":
        from rivals.services.forecast_history_service import refresh_histories

        return {
            "_snapshots": refresh_histories(
                api, context, publication_guard=lambda: check_refresh_owner(state)
            )
        }
    if state.kind == "players":
        from rivals.services.player_sync_service import PlayerSyncService

        result = PlayerSyncService(
            api, publication_guard=lambda: check_refresh_owner(state)
        ).sync_all_players()
        if not result["success"]:
            raise RuntimeError("Player import failed")
        from rivals.services.transfer_player_association_service import (
            TransferPlayerAssociationService,
        )

        associated = TransferPlayerAssociationService().associate_all_transfers(
            season=context["season"],
            after_pk=state.payload.get("association_cursor", 0),
        )
        return {"association_cursor": associated["next_cursor"]}
    elif state.kind == "squad":
        from rivals.models import SquadRefresh
        from rivals.services.squad_history_service import SquadHistoryService

        target = SquadRefresh.objects.select_related("team").get(pk=state.object_id)
        if target.season != context["season"]:
            return {}

        rows, notice = SquadHistoryService(
            target.team, api, publication_guard=lambda: check_refresh_owner(state)
        ).load(target.season, target.gameweek, refresh_final=True)
        if len(rows) != 15 or notice:
            raise RuntimeError("Complete squad scores unavailable")
    elif state.kind == "league_page":
        from rivals.models import LeagueStandingsPage
        from rivals.services.league_summary_service import save_page

        page = LeagueStandingsPage.objects.select_related("mini_league").get(
            pk=state.object_id
        )
        if page.season != context["season"]:
            return {}
        data = api.fetch_mini_league_page(page.mini_league.fpl_league_id, page.number)
        with transaction.atomic():
            if (
                not SyncState.objects.select_for_update()
                .filter(pk=state.pk, generation=state.generation, status="running")
                .first()
            ):
                raise RuntimeError("Standings page lease superseded")
            save_page(page.mini_league, page.season, page.number, data)
    elif state.kind == "league":
        from rivals.services.league_import_service import LeagueImportService

        service = LeagueImportService(state, api, context)
        try:
            complete = service.run_batch()
        except Exception as exc:
            league = MiniLeague.objects.get(pk=state.object_id)
            raise RuntimeError(
                f"League import failed (FPL league {league.fpl_league_id}): {exc}"
            ) from exc
        if not complete:
            return None
        return {"stamp": service.stamp}
    else:
        from rivals.services.team_sync_service import TeamSyncService

        team = Team.objects.get(pk=state.object_id)
        service = TeamSyncService(team)
        service.fpl_api_service = api
        # Fetch before opening a write transaction, retaining saved data on failure.
        fetched_at = timezone.now()
        if state.kind == "profile":
            data = api.fetch_team_basic_info(team.fpl_team_id)
            if not data:
                raise RuntimeError("Profile unavailable")
        elif state.kind == "history":
            data = api.fetch_team_history(team.fpl_team_id)
            if not data or "current" not in data:
                raise RuntimeError("History unavailable")
            service._history_data = data
        else:
            data = api.fetch_team_transfers(team.fpl_team_id)
            if data is None:
                raise RuntimeError("Transfers unavailable")
        with transaction.atomic():
            if (
                not SyncState.objects.select_for_update()
                .filter(pk=state.pk, generation=state.generation, status="running")
                .exists()
            ):
                raise RuntimeError("Team refresh lease superseded")
            service.detect_and_handle_season_transition(live_season=context["season"])
            if state.kind == "profile":
                success = service.sync_basic_info(data=data)
            elif state.kind == "history":
                success = service.sync_history(include_picks=False) is not None
            else:
                success = service.sync_transfers(
                    transfers=data, sync_missing_players=False
                )
            if not success:
                raise RuntimeError("Team import failed")
        if state.kind == "profile" and isinstance(data.get("leagues"), dict):
            from django.contrib.auth import get_user_model

            from rivals.services.league_membership_service import reconcile_memberships

            for user in (
                get_user_model().objects.filter(team=team).select_related("team")
            ):
                reconcile_memberships(user, data)

            from rivals.services.league_summary_service import save_profile_ranks

            save_profile_ranks(team, data, context, fetched_at=fetched_at)

    return {
        "_snapshots": (
            {
                key: value
                for key, value in getattr(api, "snapshots", {}).items()
                if key not in ("bootstrap", "fixtures")
            }
            if isinstance(getattr(api, "snapshots", {}), dict)
            else {}
        )
    }


@background(schedule=0)
def refresh_tick():
    """One recurring dispatcher; normal tasks perform the network work."""
    from django.contrib.auth import get_user_model

    from rivals.services.refresh_service import enqueue_refresh, enqueue_team

    previous = SyncState.objects.filter(key="worker").first()
    cursors = dict(previous.payload) if previous else {}
    SyncState.objects.update_or_create(
        key="worker",
        defaults={
            "kind": "worker",
            "payload": {**cursors, "worker_id": socket.gethostname()},
            "status": "ok",
            "last_success_at": timezone.now(),
        },
    )
    from accounts.lifecycle import delete_expired_accounts

    # Account housekeeping must also run while FPL's upstream data is stale.
    delete_expired_accounts()
    context = GameweekContextService.cached()
    enqueue_refresh("context", context=context)
    from rivals.services.deadline_digest_service import dispatch_digests

    dispatch_digests()
    if context["stale"]:
        return
    enqueue_refresh("players", context=context)
    enqueue_refresh("decisions", context=context)
    enqueue_refresh("forecasts", context=context)
    for kind in ("forecast_sources", "forecast_study", "forecast_labels"):
        enqueue_refresh(kind, context=context)
    for kind in ("rivals_team", "rivals_team_study", "rivals_team_review"):
        enqueue_refresh(kind, context=context)
    enqueue_refresh("forecast_reviews", context=context)
    enqueue_refresh("forecast_histories", context=context)
    team_ids = list(
        Team.objects.filter(active=True, pk__gt=cursors.get("team_cursor", 0))
        .filter(
            Q(pk__in=get_user_model().objects.filter(is_active=True).values("team_id"))
            | Q(
                pk__in=TrackedTeam.objects.filter(
                    user__is_active=True, active=True
                ).values("team_id")
            )
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:101]
    )
    from rivals.models import AchievementEvent
    from rivals.services.achievement_service import queue_missing_squads

    final_event = (
        AchievementEvent.objects.filter(
            season=context["season"],
            finalised_at__isnull=False,
        )
        .order_by("-finalised_at")
        .first()
    )
    input_states = SyncState.objects.in_bulk(
        [f"{kind}:{pk}" for pk in team_ids[:100] for kind in ("history", "profile")],
        field_name="key",
    )
    from rivals.services.window_results import queue_window

    for user_id, team_id in (
        get_user_model()
        .objects.filter(is_active=True, team_id__in=team_ids[:100])
        .values_list("pk", "team_id")
    ):
        queue_window(user_id, team_id, context)
    for team_id in team_ids[:100]:
        enqueue_team(team_id, context=context)
        if final_event:
            for kind in ("history", "profile"):
                previous_input = input_states.get(f"{kind}:{team_id}")
                if (
                    not previous_input
                    or not previous_input.last_success_at
                    or (
                        final_event.finalised_at is not None
                        and previous_input.last_success_at < final_event.finalised_at
                    )
                ):
                    enqueue_refresh(kind, team_id, force=True, context=context)
        enqueue_refresh("achievements", team_id, context=context)
        queue_missing_squads(Team.objects.get(pk=team_id), context["season"])
    league_ids = list(
        MiniLeague.objects.filter(
            active=True,
            pk__gt=cursors.get("league_cursor", 0),
            pk__in=UserMiniLeague.objects.filter(
                active=True, user__is_active=True
            ).values("mini_league_id"),
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:101]
    )
    for league_id in league_ids[:100]:
        state = (
            SyncState.objects.filter(key=f"league:{league_id}").first()
            if final_event
            else None
        )
        needs_final = bool(
            final_event
            and (
                not state
                or not state.last_success_at
                or (
                    final_event.finalised_at is not None
                    and state.last_success_at < final_event.finalised_at
                )
            )
        )
        enqueue_refresh("league", league_id, context=context, force=needs_final)
    cursors.update(
        {
            "worker_id": socket.gethostname(),
            "team_cursor": team_ids[99] if len(team_ids) > 100 else 0,
            "league_cursor": league_ids[99] if len(league_ids) > 100 else 0,
        }
    )
    SyncState.objects.filter(key="worker").update(payload=cursors)


# Register reference-only Gemini work with the existing task worker.
from rivals.services.ai_briefing_service import prepare_briefing  # noqa: E402, F401
from rivals.services.deadline_digest_service import (  # noqa: E402, F401
    deliver_digest,
    generate_digest,
)


@background(schedule=0)
def deepen_window_search(search_id, publication_id=None):
    from rivals.models import WindowSearch
    from rivals.services.window_results import compute_paths, search_key

    row = (
        WindowSearch.objects.select_related("user")
        .filter(pk=search_id, complete=False, deadline__gt=timezone.now())
        .first()
    )
    if not row or row.user.team_id != row.team_id:
        return
    publication = WindowSearch.objects.filter(
        pk=publication_id,
        user_id=row.user_id,
        team_id=row.team_id,
        deadline=row.deadline,
        complete=True,
        pin={},
    ).first()
    if not publication or search_key(publication.frame, row.pin) != row.fingerprint:
        return
    result = compute_paths(
        publication.frame, row.pin, published_hold=publication.result["baseline"]
    )
    WindowSearch.objects.filter(
        pk=row.pk, complete=False, deadline__gt=timezone.now()
    ).update(complete=True, result=result, prepared_at=timezone.now())
