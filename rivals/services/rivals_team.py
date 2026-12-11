"""Deadline publication and settlement of the public Rivals entry."""

import json
from pathlib import Path
from copy import deepcopy
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from rivals.models import FplSnapshot, GameweekForecast, RivalsGameweek
from . import best_xi_study, scout_selection
from .active_player_forecast import build_player_forecast
from .forecast_evaluation import select_xi
from .forecast_study.engine import VERSION as STUDY
from .forecast_study.worker import unpack
from .gameweek_context_service import GameweekContextService
from .rivals_team_planner import TeamPlayer, choose_team
from .rivals_team_results import SCORE_FIELDS, pending_ranks, score_team, settled_ranks

POSITIONS = ("Goalkeeper", "Defenders", "Midfielders", "Forwards")


OPENING_WEEK = ("2026/27", 15)


def opening_receipt(season, week, deadline, now):
    """Return the frozen entry, an empty dict while waiting, or None for an unrelated deadline."""
    if (season, week) != OPENING_WEEK:
        return None
    path = Path(__file__).resolve().parents[1] / "data" / "opening_team_2026_27.json"
    try:
        receipt = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    frozen = timezone.datetime.fromisoformat(receipt["published_at"])
    if (
        now >= deadline
        or timezone.datetime.fromisoformat(receipt["deadline"]) != deadline
    ):
        return None
    if now < frozen:
        return {}
    best = receipt["best_xi"]
    best["pool"] = [
        dict(id=pid, team=club, element_type=pos)
        for pid, club, pos in receipt["eligible_players"]
    ]
    return dict(
        decision=receipt["decision"],
        best_xi=best,
        comparisons={
            key: pick
            for key, pick in receipt["comparisons"].items()
            if timezone.datetime.fromisoformat(pick["captured_at"]) <= now
        },
    )


def sync_opening_comparisons(row, now, guard):
    if {"scout", "fixture-difficulty", best_xi_study.VERSION} <= row.comparisons.keys():
        return False
    receipt = opening_receipt(row.season, row.gameweek, row.deadline, now)
    if not receipt or row.decision != receipt["decision"]:
        return False
    missing = {
        k: v for k, v in receipt["comparisons"].items() if k not in row.comparisons
    }
    if missing:
        add_comparisons(row, missing, guard)
        row.refresh_from_db(fields=["comparisons"])
    return True


def commit_week(season, week, deadline, values, guard):
    with transaction.atomic(durable=True):
        if guard:
            guard()
        now = timezone.now()
        if now >= deadline:
            return None
        row, _ = RivalsGameweek.objects.get_or_create(
            season=season,
            gameweek=week,
            defaults=dict(deadline=deadline, published_at=now, **values),
        )
        if timezone.now() >= deadline:
            transaction.set_rollback(True)
            return None
    return row


def carry(previous, event, deadline, guard):
    decision = deepcopy(previous.decision)
    decision.update(
        decision["permanent"],
        moves=[],
        hit=0,
        chip="",
        forecast=None,
        ft=min(5, decision["ft"] + 1),
        carried=True,
        temporary_moves=[],
        temporary_bank=None,
    )
    with transaction.atomic():
        if guard:
            guard()
        row, _ = RivalsGameweek.objects.get_or_create(
            season=previous.season,
            gameweek=event,
            defaults=dict(
                published_at=timezone.now(), deadline=deadline, decision=decision
            ),
        )
    return row


def publish(guard=None):
    now = timezone.now()
    snapshots = {
        r.key: r
        for r in FplSnapshot.objects.filter(
            key__in=("bootstrap", "fixtures"), updated_at__lte=now, expires_at__gt=now
        )
    }
    if len(snapshots) != 2:
        # Comparisons can still use their own sources after the decision is frozen.
        row = (
            RivalsGameweek.objects.filter(published_at__lte=now, deadline__gt=now)
            .order_by("deadline")
            .first()
        )
        if row:
            sync_opening_comparisons(row, now, guard)
        return row
    b, fixtures = snapshots["bootstrap"].payload, snapshots["fixtures"].payload
    ctx = GameweekContextService.derive(b["events"], now=now)
    season, week, deadline = (
        ctx["season"],
        ctx["decision_gameweek"],
        ctx["next_deadline"],
    )
    records = RivalsGameweek.objects.filter(season=season)
    previous = records.order_by("-gameweek").first()
    if previous:
        if previous.gameweek == week:
            sync_opening_comparisons(previous, now, guard)
            return previous
        for e in sorted(b["events"], key=lambda e: e["id"]):
            at = timezone.datetime.fromisoformat(e["deadline_time"])
            if previous.gameweek < e["id"] and at <= now:
                previous = carry(previous, e["id"], at, guard)
    if not week or (previous and deadline - now > timedelta(hours=24)):
        return None
    if (
        not previous
        and (receipt := opening_receipt(season, week, deadline, now)) is not None
    ):
        return commit_week(season, week, deadline, receipt, guard) if receipt else None
    clubs = {t["id"]: t["short_name"] for t in b["teams"]}
    players = [
        p
        for p in b["elements"]
        if not p.get("removed")
        and p.get("element_type") in (1, 2, 3, 4)
        and p.get("team") in clubs
    ]
    weeks = sorted(e["id"] for e in b["events"] if e["id"] >= week)[:6]
    model = build_player_forecast(
        players,
        fixtures,
        ctx["scoring_gameweek"],
        teams=b["teams"],
        season=season,
        decision_gameweek=week,
    )
    data: dict[int, TeamPlayer] = {
        p["id"]: {
            "name": p["web_name"],
            "pos": p["element_type"],
            "club": p["team"],
            "team": clubs[p["team"]],
            "price": p["now_cost"],
            "buy": p.get("status", "a") in ("a", "d"),
            "scores": [model.points(p["id"], w) for w in weeks],
        }
        for p in players
    }
    pool = [
        {"id": pid, "team": p["club"], "element_type": p["pos"]}
        for pid, p in data.items()
    ]
    expected = {pid: p["scores"][0] for pid, p in data.items()}
    selection = select_xi(pool, expected)
    if not selection or selection["points"] <= 0:
        return None
    # An owned, removed player remains sellable at the listed price.
    if previous:
        listed = {p["id"]: p for p in b["elements"]}
        for key in previous.decision["purchases"]:
            pid = int(key)
            if pid not in data:
                old = previous.decision["players"][key]
                data[pid] = {
                    **old,
                    "price": listed.get(pid, {}).get("now_cost", old["price"]),
                    "buy": False,
                    "scores": [0] * len(weeks),
                }
    decision = choose_team(
        data,
        weeks,
        b["chips"],
        previous.decision if previous else None,
        b["game_settings"]["squad_total_spend"],
    )
    ids = (
        set(decision["xi"] + decision["bench"])
        | {int(k) for k in decision["purchases"]}
        | {a for a, _ in decision["moves"]}
    )
    decision["players"] = {
        str(pid): {k: v for k, v in data[pid].items() if k not in ("scores", "buy")}
        for pid in ids
    }
    if previous:
        for pid in ids:
            if listed.get(pid, {}).get("removed"):
                decision["players"][str(pid)]["removed"] = True
    decision.update(
        model=model.version,
        model_identity=model.cache_identity,
        start=previous.decision["start"] if previous else week,
        source_at=snapshots["bootstrap"].updated_at.isoformat(),
    )
    rows = []
    for pos, label in enumerate(POSITIONS, 1):
        rows.append(
            {
                "label": label,
                "players": [
                    {
                        "id": pid,
                        "name": data[pid]["name"],
                        "team": data[pid]["team"],
                        "cost": data[pid]["price"] / 10,
                        "expected_points": expected[pid],
                        "captain": pid == selection["captain"],
                    }
                    for pid in selection["ids"]
                    if data[pid]["pos"] == pos
                ],
            }
        )
    best = dict(
        ids=list(selection["ids"]),
        captain=selection["captain"],
        expected_points=selection["points"],
        model=model.version,
        formation="–".join(str(v) for v in selection["shape"][1:]),
        rows=rows,
        cost=sum(data[p]["price"] for p in selection["ids"]) / 10,
        pool=pool,
    )
    return commit_week(
        season, week, deadline, dict(decision=decision, best_xi=best), guard
    )


def add_comparisons(row, picks, guard):
    with transaction.atomic():
        if guard:
            guard()
        locked = RivalsGameweek.objects.select_for_update().get(pk=row.pk)
        now = timezone.now()
        additions = {
            key: {"captured_at": now.isoformat(), **pick}
            for key, pick in picks.items()
            if key not in locked.comparisons
        }
        if now >= locked.deadline or not additions:
            return
        locked.comparisons.update(additions)
        locked.save(update_fields=["comparisons"])
        if timezone.now() >= locked.deadline:
            transaction.set_rollback(True)


def study_week(row, guard=None):
    if (
        not row
        or row.deadline <= timezone.now()
        or not row.best_xi
        or best_xi_study.VERSION in row.comparisons
        or sync_opening_comparisons(row, timezone.now(), guard)
    ):
        return
    origin = GameweekForecast.objects.filter(
        season=row.season,
        gameweek=row.gameweek,
        version=STUDY,
        deadline=row.deadline,
        captured_at__lt=row.deadline,
        inputs__provenance="worker-pre-deadline",
    ).first()
    if not origin:
        return
    f = origin.inputs
    if {(p["id"], p["team"], p["element_type"]) for p in f["players"]} != {
        (p["id"], p["team"], p["element_type"]) for p in row.best_xi["pool"]
    }:
        return
    target = unpack(origin.predictions)[str(row.gameweek)]
    scores = {int(k): v for k, v in target["scores"]["fixture-difficulty"].items()}
    pick = select_xi(f["players"], scores)
    provenance = dict(
        origin=origin.captured_at.isoformat(), fingerprint=f["model_fingerprint"]
    )
    fixture_pick = {"ids": list(pick["ids"]), "captain": pick["captain"], **provenance}
    overlap = best_xi_study.experiment(f, target)
    add_comparisons(
        row,
        {
            "fixture-difficulty": fixture_pick,
            best_xi_study.VERSION: {**overlap, **provenance},
        },
        guard,
    )


def collect_scout(row, guard=None):
    if (
        not row
        or not row.best_xi
        or row.deadline <= timezone.now()
        or "scout" in row.comparisons
        or sync_opening_comparisons(row, timezone.now(), guard)
    ):
        return
    snapshot = FplSnapshot.objects.filter(
        key="bootstrap", expires_at__gt=timezone.now()
    ).first()
    if not snapshot:
        return
    b = snapshot.payload
    pick = scout_selection.discover(
        row.season, row.gameweek, row.deadline, b["elements"], b["teams"]
    )
    if pick and set(pick["ids"]) <= {p["id"] for p in row.best_xi["pool"]}:
        add_comparisons(row, {"scout": pick}, guard)


def final_stats(api, row, removed):
    live = api.fetch_gameweek_live(row.gameweek, row.season, force_refresh=True) or {}
    elements = {p["id"]: p for p in live.get("elements", [])}
    stats = {pid: p["stats"] for pid, p in elements.items() if p.get("stats")}
    if not stats:
        return stats
    roster = row.decision["players"]
    pool = {p["id"] for p in row.best_xi.get("pool", [])}
    needed = pool.union(row.decision["xi"], row.decision["bench"])
    for pid in needed.difference(elements):
        if not roster.get(str(pid), {}).get("removed"):
            if pid not in removed:
                continue
            # A later removal cannot erase an appearance in a historical gameweek.
            # An owned player excluded from the published pool had already left it.
            if not pool or pid in pool:
                history = (
                    api.make_request(f"{api.BASE_URL}/element-summary/{pid}/") or {}
                ).get("history")
                if not isinstance(history, list) or any(
                    h.get("round") is None for h in history
                ):
                    continue
                legs = [h for h in history if h["round"] == row.gameweek]
                if any(
                    type(h.get(field)) is not int
                    for h in legs
                    for field in SCORE_FIELDS
                ):
                    continue
                stats[pid] = {
                    field: sum(h[field] for h in legs) for field in SCORE_FIELDS
                }
                continue
        stats[pid] = dict.fromkeys(SCORE_FIELDS, 0)
    return stats


def settle(api, guard=None):
    b = api.fetch_bootstrap_static() or {}
    ctx = GameweekContextService.derive(b.get("events", []))
    finished = {
        e["id"]
        for e in b.get("events", [])
        if e.get("finished") and e.get("data_checked")
    }
    removed = {p["id"] for p in b.get("elements", []) if p.get("removed")}
    rows = RivalsGameweek.objects.filter(
        season=ctx["season"], gameweek__in=finished
    ).order_by("gameweek")
    total = 0
    previous_week = None
    for row in rows:
        if row.gameweek != (
            row.decision["start"] if previous_week is None else previous_week + 1
        ):
            break
        previous_week = row.gameweek
        needs_comparison = row.best_xi and "comparisons" not in row.result
        if not row.result or needs_comparison:
            stats = final_stats(api, row, removed)
            result = row.result.copy() or score_team(row.decision, stats)
            if result is None:
                break
            result["total"] = total + result["net"]
            if needs_comparison:
                pool = row.best_xi["pool"]
                if all(
                    stats.get(p["id"], {}).get("total_points") is not None for p in pool
                ):
                    actual = {p["id"]: stats[p["id"]]["total_points"] for p in pool}
                    hindsight = select_xi(pool, actual)
                    picks = {"published": row.best_xi, **row.comparisons}
                    result.update(
                        hindsight=hindsight["points"],
                        hindsight_ids=list(hindsight["ids"]),
                        comparisons={
                            key: scout_selection.compare(pick, hindsight["ids"], actual)
                            for key, pick in picks.items()
                        },
                    )
            if result != row.result:
                with transaction.atomic():
                    if guard:
                        guard()
                    RivalsGameweek.objects.filter(pk=row.pk, result=row.result).update(
                        result=result
                    )
                row.refresh_from_db(fields=["result"])
        total = row.result["total"]
        if row.gameweek == ctx["scoring_gameweek"] and (
            pending := pending_ranks(row.ranks)
        ):
            status = api.make_request(f"{api.BASE_URL}/event-status/") or {}
            updates = status.get("status") or []
            if (
                status.get("leagues", "").lower() != "updated"
                or not updates
                or not all(
                    s.get("event") == row.gameweek
                    and s.get("points") == "r"
                    and s.get("bonus_added") is True
                    for s in updates
                )
            ):
                continue
            ranks = settled_ranks(
                api,
                row.gameweek,
                row.decision["start"],
                total,
                row.decision["transfers"],
                b["total_players"],
                cohorts=pending,
            )
            if (
                ranks
                and api.make_request(f"{api.BASE_URL}/event-status/") == status
                and (not ctx["next_deadline"] or timezone.now() < ctx["next_deadline"])
            ):
                with transaction.atomic():
                    if guard:
                        guard()
                    locked = RivalsGameweek.objects.select_for_update().get(pk=row.pk)
                    for key in pending_ranks(locked.ranks) & ranks.keys():
                        band = ranks[key]
                        locked.ranks[key] = band.bounds
                        locked.ranks.setdefault("provisional", {})[
                            key
                        ] = band.provisional
                    if ctx["next_deadline"] and timezone.now() >= ctx["next_deadline"]:
                        continue
                    locked.save(update_fields=["ranks"])
